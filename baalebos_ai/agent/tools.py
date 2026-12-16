"""The agent's tools, as OpenAI function definitions plus their implementations.

Every path is resolved (symlinks and ``..`` included) and must stay inside the project root; anything else is
refused before it is touched. Results are plain text, capped in size, because they go back to the model.
"""
from __future__ import annotations

import difflib
import fnmatch
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol

from .permissions import Permissions
from .sandbox import truncate_output

__all__ = ["ToolError", "Toolbox", "ToolProvider", "Workspace"]

MAX_READ_LINES = 2_000
MAX_READ_CHARS = 40_000
MAX_LIST = 300
MAX_MATCHES = 200
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", "dist",
             "build", ".tox", ".ruff_cache", "target"}


class ToolError(Exception):
    """A tool could not do what was asked; the message goes back to the model."""


class ToolProvider(Protocol):
    """Extra tools (e.g. MCP servers): definitions in OpenAI format, and a way to call them."""

    def specs(self) -> List[dict]: ...

    def owns(self, name: str) -> bool: ...

    def call(self, name: str, arguments: Dict[str, Any], permissions: Permissions) -> str: ...


class Workspace:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def resolve(self, path: str) -> Path:
        if not isinstance(path, str) or not path.strip():
            raise ToolError("path is required")
        candidate = Path(path.strip())
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()
        if resolved != self.root and self.root not in resolved.parents:
            raise ToolError(f"{path} is outside the project folder ({self.root}); only files inside it are allowed")
        return resolved

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root)) or "."
        except ValueError:
            return str(path)


def _schema(props: Dict[str, dict], required: List[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def _str(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _int(desc: str) -> dict:
    return {"type": "integer", "description": desc}


SPECS: List[dict] = [
    {"name": "read_file", "description": "Read a text file (line-numbered). Use start_line/end_line for big files.",
     "parameters": _schema({"path": _str("file path, relative to the project root"),
                            "start_line": _int("first line, from 1"), "end_line": _int("last line, inclusive")},
                           ["path"])},
    {"name": "list_dir", "description": "List a directory's entries (directories end with /).",
     "parameters": _schema({"path": _str("directory, default the project root")}, [])},
    {"name": "glob", "description": "Find files by glob pattern, e.g. 'src/**/*.py'.",
     "parameters": _schema({"pattern": _str("glob pattern relative to the project root")}, ["pattern"])},
    {"name": "grep", "description": "Search file contents with a regular expression. Returns path:line: text.",
     "parameters": _schema({"pattern": _str("Python regular expression"),
                            "path": _str("file or directory to search, default the whole project"),
                            "include": _str("only files matching this glob, e.g. '*.py'"),
                            "ignore_case": {"type": "boolean"}}, ["pattern"])},
    {"name": "edit_file",
     "description": "Replace old_text with new_text in a file. old_text must appear exactly once (include enough "
                    "surrounding lines to make it unique) unless replace_all is true.",
     "parameters": _schema({"path": _str("file to edit"), "old_text": _str("exact text to replace"),
                            "new_text": _str("replacement text"), "replace_all": {"type": "boolean"}},
                           ["path", "old_text", "new_text"])},
    {"name": "write_file", "description": "Create a file, or overwrite one completely, with the given content.",
     "parameters": _schema({"path": _str("file to write"), "content": _str("the whole new content")},
                           ["path", "content"])},
    {"name": "run_command",
     "description": "Run a shell command in the project root (tests, linters, builds). Output is truncated.",
     "parameters": _schema({"command": _str("the command line"),
                            "timeout": _int("seconds, default 120, at most 600")}, ["command"])},
    {"name": "git_status", "description": "git status --short --branch.", "parameters": _schema({}, [])},
    {"name": "git_diff", "description": "The uncommitted changes (git diff), optionally only staged ones.",
     "parameters": _schema({"staged": {"type": "boolean"}, "path": _str("limit to this path")}, [])},
]
READ_ONLY = {"read_file", "list_dir", "glob", "grep", "git_status", "git_diff"}


@dataclass
class Activity:
    """What the run changed, for the closing summary."""
    edited: Dict[str, int] = field(default_factory=dict)   # path -> net lines changed (+/-)
    commands: List[str] = field(default_factory=list)
    denied: List[str] = field(default_factory=list)


def _is_binary(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return b"\0" in fh.read(4096)
    except OSError:
        return False


class Toolbox:
    def __init__(self, workspace: Workspace, runner, permissions: Permissions,
                 providers: Optional[List[ToolProvider]] = None, command_timeout: int = 120,
                 on_event: Optional[Callable[[str, str], None]] = None):
        self.ws = workspace
        self.runner = runner
        self.permissions = permissions
        self.providers = providers or []
        self.command_timeout = command_timeout
        self.activity = Activity()
        self.on_event = on_event or (lambda kind, text: None)

    def specs(self) -> List[dict]:
        tools = [{"type": "function", "function": spec} for spec in SPECS]
        for provider in self.providers:
            tools.extend(provider.specs())
        return tools

    def names(self) -> List[str]:
        return [t["function"]["name"] for t in self.specs()]

    def call(self, name: str, arguments: Any) -> str:
        """Run one tool. Never raises for a tool-level problem: the error text is the result, so the model can
        correct itself."""
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except ValueError:
                return f"error: the arguments for {name} are not valid JSON"
        if not isinstance(arguments, dict):
            return f"error: the arguments for {name} must be a JSON object"
        for provider in self.providers:
            if provider.owns(name):
                try:
                    return provider.call(name, arguments, self.permissions)
                except Exception as exc:  # noqa: BLE001 - an external tool's failure is the model's to handle
                    return f"error: {exc}"
        handler = getattr(self, f"_t_{name}", None)
        if handler is None:
            return f"error: unknown tool {name!r}. Available: {', '.join(self.names())}"
        try:
            return handler(**arguments)
        except ToolError as exc:
            return f"error: {exc}"
        except TypeError as exc:
            return f"error: bad arguments for {name}: {exc}"
        except OSError as exc:
            return f"error: {exc.strerror or exc}"

    # ---- reading ----
    def _t_read_file(self, path: str, start_line: Optional[int] = None, end_line: Optional[int] = None) -> str:
        p = self.ws.resolve(path)
        if not p.is_file():
            raise ToolError(f"{path} is not a file")
        if _is_binary(p):
            raise ToolError(f"{path} is a binary file")
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(start_line or 1))
        end = min(len(lines), int(end_line or start + MAX_READ_LINES - 1))
        body = "\n".join(f"{n:>6}  {lines[n - 1]}" for n in range(start, end + 1))
        more = f"\n[{len(lines) - end} more lines; read on with start_line={end + 1}]" if end < len(lines) else ""
        if len(body) > MAX_READ_CHARS:
            body = body[:MAX_READ_CHARS] + "\n[... cut at the size limit; read a smaller line range ...]"
        return (body or "(empty file)") + more

    def _t_list_dir(self, path: str = ".") -> str:
        p = self.ws.resolve(path or ".")
        if not p.is_dir():
            raise ToolError(f"{path} is not a directory")
        entries = sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
        names = [e.name + ("/" if e.is_dir() else "") for e in entries if e.name != ".git"]
        extra = f"\n[{len(names) - MAX_LIST} more]" if len(names) > MAX_LIST else ""
        return "\n".join(names[:MAX_LIST]) + extra or "(empty)"

    def _files(self, base: Path) -> List[Path]:
        """Files under base, honouring .gitignore inside a git repository."""
        if base.is_file():
            return [base]
        try:
            out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=str(base), capture_output=True,
                                 text=True, timeout=30)
            if out.returncode == 0:
                return [base / f for f in out.stdout.splitlines() if f]
        except (OSError, subprocess.SubprocessError):
            pass
        found = []
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            found.extend(Path(root) / f for f in files)
        return found

    def _inside(self, path: Path) -> bool:
        """False for a symlink that leads out of the project (it would let a search read files elsewhere)."""
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return resolved == self.ws.root or self.ws.root in resolved.parents

    def _t_glob(self, pattern: str) -> str:
        if not pattern or pattern.startswith("/") or ".." in Path(pattern).parts:
            raise ToolError("use a pattern relative to the project root, without '..'")
        matches = [p for p in self._files(self.ws.root)
                   if (fnmatch.fnmatch(self.ws.rel(p), pattern) or fnmatch.fnmatch(p.name, pattern))
                   and self._inside(p)]
        rels = sorted(self.ws.rel(p) for p in matches)
        extra = f"\n[{len(rels) - MAX_LIST} more]" if len(rels) > MAX_LIST else ""
        return "\n".join(rels[:MAX_LIST]) + extra if rels else "no matches"

    def _t_grep(self, pattern: str, path: str = ".", include: Optional[str] = None,
                ignore_case: bool = False) -> str:
        try:
            rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            raise ToolError(f"invalid regular expression: {exc}") from exc
        base = self.ws.resolve(path or ".")
        hits: List[str] = []
        for f in sorted(self._files(base)):
            if include and not fnmatch.fnmatch(f.name, include):
                continue
            if not f.is_file() or not self._inside(f) or _is_binary(f):
                continue
            try:
                for n, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{self.ws.rel(f)}:{n}: {line.strip()[:240]}")
                        if len(hits) >= MAX_MATCHES:
                            return "\n".join(hits) + f"\n[stopped at {MAX_MATCHES} matches; narrow the search]"
            except OSError:
                continue
        return "\n".join(hits) if hits else "no matches"

    # ---- editing ----
    def _write(self, p: Path, before: str, after: str, action: str) -> str:
        rel = self.ws.rel(p)
        diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                            f"a/{rel}", f"b/{rel}"))
        if not diff:
            return f"{rel}: no change"
        if not self.permissions.edit(rel, diff):
            self.activity.denied.append(f"{action} {rel}")
            return f"denied: the user did not approve this change to {rel}. Ask them, or try a different approach."
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(after, encoding="utf-8")
        delta = after.count("\n") - before.count("\n")
        self.activity.edited[rel] = self.activity.edited.get(rel, 0) + delta
        self.on_event("edit", rel)
        return f"{action} {rel} ({'+' if delta >= 0 else ''}{delta} lines)"

    def _t_edit_file(self, path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
        p = self.ws.resolve(path)
        if not p.is_file():
            raise ToolError(f"{path} does not exist; use write_file to create it")
        before = p.read_text(encoding="utf-8")
        if not old_text:
            raise ToolError("old_text is empty")
        count = before.count(old_text)
        if count == 0:
            raise ToolError(f"old_text was not found in {path}. Read the file again and copy the text exactly "
                            "(whitespace included)")
        if count > 1 and not replace_all:
            raise ToolError(f"old_text appears {count} times in {path}; include more surrounding text, "
                            "or set replace_all")
        after = before.replace(old_text, new_text) if replace_all else before.replace(old_text, new_text, 1)
        return self._write(p, before, after, "edited")

    def _t_write_file(self, path: str, content: str) -> str:
        p = self.ws.resolve(path)
        if p.is_dir():
            raise ToolError(f"{path} is a directory")
        before = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
        return self._write(p, before, content, "wrote" if p.exists() else "created")

    # ---- commands ----
    def _t_run_command(self, command: str, timeout: Optional[int] = None) -> str:
        command = (command or "").strip()
        if not command:
            raise ToolError("command is empty")
        if not self.permissions.command(command):
            self.activity.denied.append(f"run {command}")
            return "denied: the user did not approve this command. Ask them, or try something else."
        seconds = max(1, min(int(timeout or self.command_timeout), 600))
        self.on_event("command", command)
        self.activity.commands.append(command)
        return self.runner.run(command, seconds).render()

    def _git(self, *args: str) -> str:
        try:
            out = subprocess.run(["git", "--no-pager", *args], cwd=str(self.ws.root), capture_output=True, text=True,
                                 timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ToolError(f"git failed: {exc}") from exc
        if out.returncode != 0:
            raise ToolError(out.stderr.strip()[:500] or "not a git repository")
        return truncate_output(out.stdout) or "(no output)"

    def _t_git_status(self) -> str:
        return self._git("status", "--short", "--branch")

    def _t_git_diff(self, staged: bool = False, path: Optional[str] = None) -> str:
        args = ["diff", "--no-color", "--no-ext-diff"] + (["--staged"] if staged else [])
        if path:
            args += ["--", self.ws.rel(self.ws.resolve(path))]
        return self._git(*args)
