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
    b.add_argument("--plan", action="store_true",
                   help="read and plan first (no edits or commands), then ask before carrying the plan out")
    b.add_argument("--undo", nargs="?", type=int, const=0, metavar="ID",
                   help="put the files back as they were before the last agent run here (or session ID); "
                        "run it again to redo")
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
        lines.append("Files changed: " + ", ".join(f"{p} (+{a} -{r})" for p, (a, r) in act.edited.items()))
    if act.commands:
        lines.append(f"Commands run: {len(act.commands)}")
    if act.denied:
        lines.append("Not approved: " + "; ".join(act.denied))
    for line in lines:
        ui.note(line)


PLAN_TASK = """Plan only: do not change anything yet. Read and search what you need, then reply with a short numbered
plan: what is wrong or needed, which files you will change and how, and how you will verify the result. The user
will review the plan before you carry it out.

The task: {task}"""

STOP_REASONS = {"max_steps": "it reached --max-steps ({max_steps})", "max_requests": "it reached agent.max_requests",
                "max_tokens": "it reached agent.max_tokens", "interrupted": "you interrupted it",
                "provider_error": "the model provider kept failing: {error}"}


def _undo(args: argparse.Namespace, ui: Renderer, root: Path, can_ask: bool) -> int:
    from ..agent import checkpoint
    from ..sessions import data_dir

    with Store() as store:
        session = store.get(args.undo) if args.undo else store.find("agent", str(root), "checkpoint")
        meta = store.meta(session.id) if session else {}
        if not session or "checkpoint" not in meta:
            where = f"session {args.undo}" if args.undo else f"an agent run in {root}"
            ui.error(f"No checkpoint for {where}. Checkpoints are saved for agent runs with history on "
                     "(see `ai history --kind agent`).")
            return EXIT_ERROR
        cp = checkpoint.Checkpoint.from_meta(meta["checkpoint"])
        try:
            todo = checkpoint.changes(cp)
        except (checkpoint.CheckpointError, OSError) as exc:
            ui.error(f"Cannot read checkpoint {cp.id}: {exc}")
            return EXIT_ERROR
        if not todo:
            ui.note(f"Nothing to undo: {cp.root} already matches the checkpoint of session {session.id}.")
            return EXIT_OK
        verbs = {"M": "restore", "A": "delete ", "D": "recreate"}
        redoing = bool(meta.get("undone"))     # the checkpoint holds the agent's own changes: this is a redo
        action = "Redo" if redoing else "Undo"
        ui.note(f"{action} session {session.id} ({session.title}) in {cp.root}:")
        for status, path in todo:
            ui.out.write(f"  {verbs.get(status, status)}  {path}\n")
        if cp.kind == "files":
            ui.note("(Not a git repository: only files changed by the agent's edit tools are restored.)")
        if not args.yes:
            if not can_ask:
                ui.error("Not a terminal: add --yes to undo without asking.")
                return EXIT_USAGE
            if not input(f"{action} these changes? [y/N] ").strip().lower().startswith("y"):
                ui.note("Nothing changed.")
                return EXIT_OK
        try:
            redo, done = checkpoint.restore(cp, data_dir())
        except (checkpoint.CheckpointError, OSError) as exc:
            ui.error(f"{action} failed: {exc}")
            return EXIT_ERROR
        store.set_meta(session.id, checkpoint=redo.to_meta(), undone=not redoing)
        files = f"{len(done)} file{'' if len(done) == 1 else 's'}"
        again = "undo" if redoing else "redo"
        ui.note(f"{'Redone' if redoing else 'Undone'} ({files}). To {again}, run `ai agent --undo {session.id}` again.")
        return EXIT_OK


def main(argv: List[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config()
    opts = resolve_options(args, cfg)
    ui = Renderer("plain" if args.plain else opts.render)

    root = Path(args.root).expanduser() if args.root else (git_root() or Path.cwd())
    if not root.is_dir():
        ui.error(f"--root {root} is not a directory")
        return EXIT_USAGE
    root = root.resolve()
    if root == Path.home().resolve() or root == Path(root.anchor):
        ui.error(f"Refusing to work on {root}: point the agent at a project folder (--root), not your whole "
                 "home directory or disk.")
        return EXIT_USAGE
    can_ask = interactive()
    if args.undo is not None:
        return run_safely(ui, lambda: _undo(args, ui, root, can_ask))

    task = " ".join(args.task).strip()
    piped = stdin_text()
    if piped:
        task = (task + "\n\n" + piped).strip()
    if not task:
        parser.print_usage(sys.stderr)
        print('Describe the task, e.g.  ai agent "make the failing test pass"', file=sys.stderr)
        return EXIT_USAGE

    sandbox_mode = args.sandbox or str(cfg.agent("sandbox") or "auto")

    def go() -> int:
        from ..agent import checkpoint
        from ..agent.loop import AgentResult
        from ..sessions import data_dir

        try:
            runner = make_runner(root, sandbox_mode, args.image or cfg.agent("image") or None,
                                 args.network or bool(cfg.agent("network")))
        except RuntimeError as exc:
            ui.error(str(exc))
            return EXIT_ERROR
        if args.yes and not runner.sandboxed:
            ui.error("--yes approves everything, so it needs the Docker sandbox (use --sandbox). Without it, "
                     "allow specific commands with --allow or `ai config set agent.allow '[\"pytest*\"]'`.")
            return EXIT_USAGE
        if not runner.sandboxed:
            ui.warn("No sandbox: commands run on this machine. You will be asked before each edit and command.")
        if not can_ask and not args.yes and not args.plan:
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
        state: dict = {"checkpoint": None}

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
            if state["checkpoint"] is not None:
                store.set_meta(session_id, checkpoint=state["checkpoint"].to_meta(), undone=False)

        def take_checkpoint() -> None:
            if store is None or not history_enabled(args, cfg):
                return  # nowhere to record it, so nothing could undo it
            try:
                state["checkpoint"] = checkpoint.create(root, data_dir(), task)
            except (checkpoint.CheckpointError, OSError) as exc:
                ui.warn(f"Could not save a checkpoint ({exc}); `ai agent --undo` won't be able to undo this run.")

        def keep_going() -> bool:
            if not can_ask:
                return False
            try:
                return input("\nInterrupted. Continue the agent? [y/N] ").strip().lower().startswith("y")
            except (EOFError, KeyboardInterrupt):
                return False

        def before_write(path: Path) -> None:
            if state["checkpoint"] is not None:
                state["checkpoint"].before_write(path)

        backend = mcp = None
        planned = False
        try:  # everything started from here on is stopped in `finally`, whatever happens
            backend = backend_for(args, cfg, opts, ui)
            providers = []
            if not args.no_mcp and cfg.mcp_servers():
                from ..mcp import MCPManager
                mcp = MCPManager(cfg.mcp_servers(), on_error=lambda n, m: ui.warn(f"MCP server {n}: {m}"))
                mcp.start()
                providers.append(mcp)
            toolbox = Toolbox(Workspace(root), runner, permissions, providers,
                              command_timeout=int(cfg.agent("command_timeout") or 120),
                              before_write=before_write, read_only=args.plan)
            max_steps = args.max_steps or int(cfg.agent("max_steps") or 25)
            agent = Agent(backend, toolbox, max_steps=max_steps, max_requests=int(cfg.agent("max_requests") or 60),
                          max_tokens=int(cfg.agent("max_tokens") or 0),
                          protocol="json" if args.json_tools else "auto",
                          where="inside a Docker sandbox" if runner.sandboxed else "on the user's machine",
                          network="on" if (not runner.sandboxed or runner.network) else "OFF (no internet access)",
                          on_step=event, on_messages=persist, confirm_continue=keep_going,
                          retries=int(cfg.agent("retries") if cfg.agent("retries") is not None else 2),
                          rate_limit_wait=float(cfg.agent("rate_limit_wait")),
                          context_chars=int(cfg.agent("context_chars") or 120_000),
                          busy=lambda: ui.status("Thinking…"))
            ui.note(f"Agent {'planning' if args.plan else 'working'} in {root} — commands run on "
                    f"{runner.description}.")
            try:
                with runner:
                    if not args.plan:
                        take_checkpoint()
                        result = agent.run(task, history)
                    else:
                        result = agent.run(PLAN_TASK.format(task=task), history)
                        if not result.stopped and result.final:
                            ui.answer(result.final)
                            planned = True
                            go_on = False
                            if can_ask:
                                try:
                                    go_on = input("Execute this plan? [y/N] ").strip().lower().startswith("y")
                                except (EOFError, KeyboardInterrupt):
                                    go_on = False
                            if go_on:
                                toolbox.read_only = False
                                take_checkpoint()
                                previous = [m for m in result.messages if m.get("role") != "system"]
                                agent.result = AgentResult()
                                result = agent.run("The plan is approved. Carry it out now, then verify it, and "
                                                   "finish with a short summary.", previous)
                                planned = False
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

        if planned:
            if session_id:
                ui.note(f"Not executed. Carry the plan out later with: ai agent --resume {session_id} "
                        "\"execute the plan\"")
            return EXIT_OK
        if result.final:
            ui.answer(result.final)
        if result.stopped:
            reason = STOP_REASONS.get(result.stopped, result.stopped).format(max_steps=max_steps,
                                                                              error=result.error)
            ui.warn(f"The agent stopped because {reason}."
                    + (f" Continue with: ai agent --resume {session_id} \"continue\"" if session_id else ""))
        _summary(ui, result, toolbox, runner.description)
        if state["checkpoint"] is not None and session_id and (toolbox.activity.edited or toolbox.activity.commands):
            ui.note(f"Undo this run with: ai agent --undo {session_id}")
        if result.stopped == "interrupted":
            return EXIT_INTERRUPTED
        return EXIT_OK if not result.stopped else EXIT_ERROR

    return run_safely(ui, go)
