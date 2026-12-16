"""`ai agent "task"`: the coding agent. See docs/AGENT.md for the security model."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Optional

from ..agent.loop import Agent, strip_private
from ..agent.permissions import Permissions
from ..agent.sandbox import make_runner
from ..agent.tools import Toolbox, Workspace
from ..context import git_root
from ..render import Renderer
from ..sessions import Store
from .common import (
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_USAGE,
    add_generation_flags,
    backend_for,
    history_enabled,
    interactive,
    load_config,
    resolve_options,
    run_safely,
    stdin_text,
)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ai agent",
        description="A coding agent: it reads, searches and edits files in this project and runs commands, asking "
                    "before every edit and command unless you allow them. With Docker, commands run in a "
                    "throwaway sandbox container.",
        epilog='Examples:  ai agent "make the failing test pass"  |  ai agent --sandbox --yes "add type hints to '
               'utils.py and run mypy"  |  ai agent --resume 12 "now update the README"',
    )
    p.add_argument("task", nargs="*", help="what to do; piped text is appended")
    add_generation_flags(p)
    s = p.add_argument_group("sandbox and permissions")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--sandbox", dest="sandbox", action="store_const", const="docker",
                      help="run commands in a Docker container (required: fail if Docker is unavailable)")
    mode.add_argument("--no-sandbox", dest="sandbox", action="store_const", const="off",
                      help="run commands on this machine (each one still needs your approval)")
    s.add_argument("--image", help="sandbox image (default: chosen from the project, or agent.image)")
    s.add_argument("--network", action="store_true", help="give the sandbox network access (off by default)")
    s.add_argument("--allow", action="append", default=[], metavar="PATTERN",
                   help="run commands matching this shell-style pattern without asking (repeatable; adds to "
                        "agent.allow)")
    s.add_argument("-y", "--yes", action="store_true",
                   help="approve every edit and command without asking; only allowed with the Docker sandbox")
    b = p.add_argument_group("limits and session")
    b.add_argument("--max-steps", type=int, help="most tool-calling steps (default 25, or agent.max_steps)")
    b.add_argument("--root", help="project folder the agent may touch (default: the git repository, or here)")
    b.add_argument("--resume", type=int, metavar="ID", help="continue agent session ID (see `ai history --kind agent`)")
    b.add_argument("--no-mcp", action="store_true", help="don't start the MCP servers from config.toml")
    b.add_argument("--json-tools", action="store_true",
                   help="describe tools in the prompt instead of native tool calling (for models without it)")
    b.add_argument("--plain", action="store_true", help="plain output")
    b.add_argument("--no-history", action="store_true", help="don't save this run")
    return p


def _summary(ui: Renderer, result, toolbox: Toolbox, runner_desc: str) -> None:
    act = toolbox.activity
    lines = [f"— {result.steps} steps, {result.requests} requests"
             + (f", {result.tokens:,} tokens" if result.tokens else "")
             + (f", model {result.model}" if result.model else "") + f"; commands ran on {runner_desc}"]
    if act.edited:
        lines.append("Files changed: " + ", ".join(f"{p} ({'+' if d >= 0 else ''}{d})" for p, d in act.edited.items()))
    if act.commands:
        lines.append(f"Commands run: {len(act.commands)}")
    if act.denied:
        lines.append("Not approved: " + "; ".join(act.denied))
    for line in lines:
        ui.note(line)


def main(argv: List[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config()
    opts = resolve_options(args, cfg)
    ui = Renderer("plain" if args.plain else opts.render)

    task = " ".join(args.task).strip()
    piped = stdin_text()
    if piped:
        task = (task + "\n\n" + piped).strip()
    if not task:
        parser.print_usage(sys.stderr)
        print('Describe the task, e.g.  ai agent "make the failing test pass"', file=sys.stderr)
        return EXIT_USAGE

    root = Path(args.root).expanduser() if args.root else (git_root() or Path.cwd())
    if not root.is_dir():
        ui.error(f"--root {root} is not a directory")
        return EXIT_USAGE
    if root.resolve() == Path.home().resolve() or root.resolve() == Path(root.resolve().anchor):
        ui.error(f"Refusing to work on {root}: point the agent at a project folder (--root), not your whole "
                 "home directory or disk.")
        return EXIT_USAGE

    sandbox_mode = args.sandbox or str(cfg.agent("sandbox") or "auto")
    can_ask = interactive()

    def go() -> int:
        try:
            runner = make_runner(root, sandbox_mode, args.image or cfg.agent("image") or None,
                                 args.network or bool(cfg.agent("network")))
        except RuntimeError as exc:
            ui.error(str(exc))
            return EXIT_ERROR
        if args.yes and not runner.sandboxed:
            ui.error("--yes approves everything, so it needs the Docker sandbox (use --sandbox). Without it, "
                     "allow specific commands with `ai config set agent.allow '[\"pytest*\"]'`.")
            return EXIT_USAGE
        if not runner.sandboxed:
            ui.warn("No sandbox: commands run on this machine. You will be asked before each edit and command.")
        if not can_ask and not args.yes:
            ui.warn("Not a terminal: edits and commands will be refused (use --sandbox --yes to allow them).")

        permissions = Permissions(ui, input if can_ask else None, [*(cfg.agent("allow") or []), *args.allow],
                                  auto=args.yes)
        store = Store() if (history_enabled(args, cfg) or args.resume) else None
        history: Optional[List[dict]] = None
        session_id = None
        if args.resume:
            if store is None or store.get(args.resume) is None:
                ui.error(f"No session {args.resume} (see `ai history --kind agent`).")
                if store is not None:
                    store.close()
                return EXIT_ERROR
            session_id, history = args.resume, store.messages(args.resume)
        saved = {"count": len(history or [])}

        def event(kind: str, text: str) -> None:
            if kind == "tool":
                ui.note(f"→ {text}")
            elif kind == "result":
                ui.note("  " + text.replace("\n", "\n  ")[:2000])
            elif kind == "thought":
                ui.out.write(text.strip() + "\n")
                ui.out.flush()
            else:
                ui.warn(text)

        def persist(messages: List[dict]) -> None:
            nonlocal session_id
            if store is None or not history_enabled(args, cfg):
                return
            clean = [m for m in strip_private(messages) if m.get("role") != "system"]
            if session_id is None:
                session_id = store.create("agent", title=task, cwd=str(root), model=opts.model or "")
                saved["count"] = 0
            new = clean[saved["count"]:]
            if new:
                store.append(session_id, *new)
                saved["count"] = len(clean)

        def keep_going() -> bool:
            if not can_ask:
                return False
            try:
                return input("\nInterrupted. Continue the agent? [y/N] ").strip().lower().startswith("y")
            except (EOFError, KeyboardInterrupt):
                return False

        backend = mcp = None
        try:  # everything started from here on is stopped in `finally`, whatever happens
            backend = backend_for(args, cfg, opts, ui)
            providers = []
            if not args.no_mcp and cfg.mcp_servers():
                from ..mcp import MCPManager
                mcp = MCPManager(cfg.mcp_servers(), on_error=lambda n, m: ui.warn(f"MCP server {n}: {m}"))
                mcp.start()
                providers.append(mcp)
            toolbox = Toolbox(Workspace(root), runner, permissions, providers,
                              command_timeout=int(cfg.agent("command_timeout") or 120))
            max_steps = args.max_steps or int(cfg.agent("max_steps") or 25)
            agent = Agent(backend, toolbox, max_steps=max_steps, max_requests=int(cfg.agent("max_requests") or 60),
                          max_tokens=int(cfg.agent("max_tokens") or 0),
                          protocol="json" if args.json_tools else "auto",
                          where="inside a Docker sandbox" if runner.sandboxed else "on the user's machine",
                          network="on" if (not runner.sandboxed or runner.network) else "OFF (no internet access)",
                          on_step=event, on_messages=persist, confirm_continue=keep_going)
            ui.note(f"Agent working in {root} — commands run on {runner.description}.")
            try:
                with runner:
                    result = agent.run(task, history)
            except RuntimeError as exc:  # the sandbox could not start (image pull, daemon error)
                ui.error(str(exc))
                return EXIT_ERROR
        finally:
            if backend is not None:
                backend.close()
            if mcp is not None:
                mcp.stop()
            if store is not None:
                store.close()

        if result.final:
            ui.answer(result.final)
        if result.stopped:
            reason = {"max_steps": f"it reached --max-steps ({max_steps})",
                      "max_requests": "it reached agent.max_requests", "max_tokens": "it reached agent.max_tokens",
                      "interrupted": "you interrupted it"}.get(result.stopped, result.stopped)
            ui.warn(f"The agent stopped because {reason}."
                    + (f" Continue with: ai agent --resume {session_id} \"continue\"" if session_id else ""))
        _summary(ui, result, toolbox, runner.description)
        if result.stopped == "interrupted":
            return EXIT_INTERRUPTED
        return EXIT_OK if not result.stopped else EXIT_ERROR

    return run_safely(ui, go)
