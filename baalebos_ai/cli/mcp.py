"""`ai mcp`: inspect the MCP servers configured in config.toml."""
from __future__ import annotations

import argparse
from typing import List

from ..mcp import MCPError, MCPManager, MCPServer
from ..render import Renderer
from .common import EXIT_ERROR, EXIT_OK, load_config, run_safely


def main(argv: List[str]) -> int:
    p = argparse.ArgumentParser(prog="ai mcp", description="MCP servers the agent can use (config.toml).")
    sub = p.add_subparsers(dest="action", metavar="ACTION")
    sub.add_parser("list", help="start each server and list its tools (default)")
    t = sub.add_parser("test", help="start one server and report whether it answers")
    t.add_argument("name")
    a = sub.add_parser("add", help='add a server, e.g. `ai mcp add files -- npx -y @modelcontextprotocol/'
                                   'server-filesystem .`')
    a.add_argument("name")
    a.add_argument("--trust", action="store_true", help="call its tools without asking")
    a.add_argument("command", nargs="*", help="the server command, after --")
    r = sub.add_parser("remove", help="remove a server")
    r.add_argument("name")
    # Everything after `--` is the server's own command line, options included: keep it away from argparse.
    command: List[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    args = p.parse_args(argv)
    if command and args.action != "add":
        p.error("only `ai mcp add` takes a command after --")
    ui = Renderer("auto")

    def go() -> int:
        cfg = load_config()
        action = args.action or "list"
        if action == "add":
            server_command = command or list(args.command)
            if not server_command:
                ui.error("Give the command after --, e.g. ai mcp add files -- npx -y "
                         "@modelcontextprotocol/server-filesystem .")
                return EXIT_ERROR
            cfg.set(f"mcp.servers.{args.name}.command", server_command)
            if args.trust:
                cfg.set(f"mcp.servers.{args.name}.trust", True)
            cfg.save()
            ui.note(f"Added MCP server '{args.name}'. Check it with: ai mcp test {args.name}")
            return EXIT_OK
        if action == "remove":
            if not cfg.unset(f"mcp.servers.{args.name}"):
                ui.error(f"No MCP server '{args.name}'.")
                return EXIT_ERROR
            cfg.save()
            ui.note(f"Removed MCP server '{args.name}'.")
            return EXIT_OK
        servers = cfg.mcp_servers()
        if action == "test":
            conf = servers.get(args.name)
            if conf is None:
                ui.error(f"No MCP server '{args.name}' in {cfg.path}.")
                return EXIT_ERROR
            server = MCPServer(args.name, conf.get("command") or [], conf.get("env"), conf.get("cwd"),
                               conf.get("timeout", 60))
            try:
                server.start()
                info = server.server_info
                print(f"ok: {info.get('name', args.name)} {info.get('version', '')}".rstrip()
                      + f", {len(server.tools)} tools")
                return EXIT_OK
            except MCPError as exc:
                ui.error(str(exc))
                return EXIT_ERROR
            finally:
                server.stop()
        if not servers:
            ui.note("No MCP servers configured. Add one with: ai mcp add <name> -- <command ...>")
            return EXIT_OK
        manager = MCPManager(servers)
        try:
            manager.start()
            for name in servers:
                if name in manager.errors:
                    print(f"{name}: FAILED — {manager.errors[name]}")
                    continue
                srv = manager.servers[name]
                print(f"{name}{' (trusted)' if srv.trust else ''}: {len(srv.tools)} tools")
                for tool in srv.tools:
                    first = (tool.get("description") or "").strip().splitlines()[:1]
                    print(f"    {tool['name']}" + (f": {first[0][:100]}" if first else ""))
        finally:
            manager.stop()
        return EXIT_ERROR if manager.errors else EXIT_OK

    return run_safely(ui, go)

