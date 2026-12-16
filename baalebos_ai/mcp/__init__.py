"""A small Model Context Protocol (MCP) client for stdio servers, so the agent can use tools from any MCP server
(file systems, databases, browsers, issue trackers...). No SDK dependency: the official one needs Python 3.10+.

Configure servers in config.toml::

    [mcp.servers.files]
    command = ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]
    env = { LOG_LEVEL = "warn" }   # optional; added to your environment
    trust = false                  # true: call its tools without asking
    timeout = 60                   # seconds per call

Their tools reach the agent as ``mcp__<server>__<tool>``.
"""
from __future__ import annotations

import itertools
import json
import os
import queue
import subprocess
import threading
from collections import deque
from typing import Any, Deque, Dict, List, Optional

__all__ = ["MCPError", "MCPManager", "MCPServer", "PROTOCOL_VERSION"]

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "baalebos-ai", "version": "1"}
MAX_RESULT_CHARS = 20_000


class MCPError(Exception):
    pass


class MCPServer:
    """One stdio server process speaking newline-delimited JSON-RPC 2.0."""

    def __init__(self, name: str, command: List[str], env: Optional[Dict[str, str]] = None, cwd: Optional[str] = None,
                 timeout: float = 60.0, trust: bool = False):
        if not command or not isinstance(command, list):
            raise MCPError(f"mcp server '{name}': command must be a list, e.g. [\"npx\", \"-y\", \"...\"]")
        self.name, self.command, self.env, self.cwd = name, [str(c) for c in command], env or {}, cwd
        self.timeout, self.trust = float(timeout), bool(trust)
        self._proc: Optional[subprocess.Popen] = None
        self._ids = itertools.count(1)
        self._pending: Dict[int, "queue.Queue[dict]"] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._stderr: Deque[str] = deque(maxlen=20)
        self.tools: List[dict] = []
        self.server_info: Dict[str, Any] = {}

    # ---- process ----
    def start(self) -> None:
        if self._proc is not None:
            return
        try:
            self._proc = subprocess.Popen(
                self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=self.cwd, env={**os.environ, **{k: str(v) for k, v in self.env.items()}},
                text=True, encoding="utf-8", bufsize=1)
        except OSError as exc:
            raise MCPError(f"mcp server '{self.name}' could not start ({self.command[0]}): {exc}") from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        init = self.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                           "clientInfo": CLIENT_INFO})
        self.server_info = init.get("serverInfo") or {}
        self.notify("notifications/initialized")
        self.tools = self._list_tools()

    def _read_stdout(self) -> None:
        assert self._proc and self._proc.stdout
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # servers sometimes log to stdout; ignore what isn't JSON-RPC
            if isinstance(msg, dict) and "id" in msg and ("result" in msg or "error" in msg):
                with self._lock:
                    waiter = self._pending.pop(msg["id"], None)
                if waiter:
                    waiter.put(msg)
            elif isinstance(msg, dict) and "id" in msg and "method" in msg:
                # a request from the server (sampling, roots, ...): we offer none of those capabilities
                self._send({"jsonrpc": "2.0", "id": msg["id"],
                            "error": {"code": -32601, "message": "method not supported by this client"}})
        with self._lock:  # the process ended: release everyone still waiting
            for waiter in self._pending.values():
                waiter.put({"error": {"message": "the server exited"}})
            self._pending.clear()

    def _read_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        for line in self._proc.stderr:
            self._stderr.append(line.rstrip())

    def _send(self, msg: dict) -> None:
        if not self._proc or not self._proc.stdin or self._proc.poll() is not None:
            raise MCPError(f"mcp server '{self.name}' is not running{self._last_err()}")
        try:
            with self._write_lock:  # the reader thread answers server requests too
                self._proc.stdin.write(json.dumps(msg) + "\n")
                self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise MCPError(f"mcp server '{self.name}' closed its input{self._last_err()}") from exc

    def _last_err(self) -> str:
        return f": {self._stderr[-1]}" if self._stderr else ""

    def request(self, method: str, params: Optional[dict] = None, timeout: Optional[float] = None) -> dict:
        rid = next(self._ids)
        waiter: "queue.Queue[dict]" = queue.Queue(maxsize=1)
        with self._lock:
            self._pending[rid] = waiter
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params else {})})
        try:
            msg = waiter.get(timeout=timeout or self.timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(rid, None)
            wait = timeout or self.timeout
            raise MCPError(f"mcp server '{self.name}' did not answer {method} within {wait:g}s") from None
        if "error" in msg:
            err = msg["error"] or {}
            raise MCPError(f"mcp server '{self.name}': {err.get('message', 'error')}{self._last_err()}")
        return msg.get("result") or {}

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})})

    def _list_tools(self) -> List[dict]:
        tools, cursor = [], None
        for _ in range(50):  # pagination, bounded
            result = self.request("tools/list", {"cursor": cursor} if cursor else None)
            tools.extend(t for t in result.get("tools") or [] if isinstance(t, dict) and t.get("name"))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def call(self, tool: str, arguments: Dict[str, Any]) -> str:
        result = self.request("tools/call", {"name": tool, "arguments": arguments})
        parts = []
        for item in result.get("content") or []:
            if item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif item.get("type") == "resource":
                res = item.get("resource") or {}
                parts.append(res.get("text") or f"[resource {res.get('uri', '')}]")
            else:
                parts.append(f"[{item.get('type', 'content')} omitted]")
        if result.get("structuredContent") is not None and not parts:
            parts.append(json.dumps(result["structuredContent"]))
        text = "\n".join(parts) or "(no output)"
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + "\n[... truncated ...]"
        return ("error: " + text) if result.get("isError") else text

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass


def _tool_name(server: str, tool: str) -> str:
    # OpenAI function names: letters, digits, _ and -, at most 64 characters
    safe = "".join(c if c.isalnum() or c in "_-" else "_" for c in f"mcp__{server}__{tool}")
    return safe[:64]


class MCPManager:
    """All configured servers, as one tool provider for the agent (see agent.tools.ToolProvider)."""

    def __init__(self, servers: Dict[str, Dict[str, Any]], on_error=None):
        self.servers: Dict[str, MCPServer] = {}
        self._names: Dict[str, tuple] = {}
        self.errors: Dict[str, str] = {}
        for name, conf in servers.items():
            try:
                self.servers[name] = MCPServer(name, conf.get("command") or [], conf.get("env"), conf.get("cwd"),
                                               conf.get("timeout", 60), conf.get("trust", False))
            except MCPError as exc:
                self.errors[name] = str(exc)
        self.on_error = on_error or (lambda name, msg: None)

    def start(self) -> None:
        for name, server in list(self.servers.items()):
            try:
                server.start()
            except MCPError as exc:
                self.errors[name] = str(exc)
                self.on_error(name, str(exc))
                server.stop()
                del self.servers[name]
                continue
            for tool in server.tools:
                self._names[_tool_name(name, tool["name"])] = (name, tool["name"])

    def specs(self) -> List[dict]:
        out = []
        for full, (server, tool) in self._names.items():
            info = next(t for t in self.servers[server].tools if t["name"] == tool)
            schema = info.get("inputSchema") or {"type": "object", "properties": {}}
            out.append({"type": "function", "function": {
                "name": full,
                "description": f"[{server} MCP server] {info.get('description') or tool}"[:1024],
                "parameters": schema}})
        return out

    def owns(self, name: str) -> bool:
        return name in self._names

    def call(self, name: str, arguments: Dict[str, Any], permissions) -> str:
        server, tool = self._names[name]
        srv = self.servers[server]
        summary = json.dumps(arguments, ensure_ascii=False)
        if not permissions.tool(name, summary[:200], trusted=srv.trust):
            return f"denied: the user did not approve calling {tool} on the {server} MCP server."
        return srv.call(tool, arguments)

    def stop(self) -> None:
        for server in self.servers.values():
            server.stop()

    def __enter__(self) -> "MCPManager":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()
