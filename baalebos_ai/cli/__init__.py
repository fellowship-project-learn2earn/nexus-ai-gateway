"""`ai`: the Baalebos AI command line.

    ai "explain recursion"                   one question (piped text is appended)
    ai -c "and in Go?"                       continue the last conversation
    ai @src/app.py "review this"             attach files (@path, @path:10-40, @src/**/*.py)
    ai --diff "write a commit message"       attach the staged diff
    ai -x "find files over 100MB"            propose a shell command, then run/edit/copy it
    ai chat                                  interactive session (also: `ai` alone on a terminal)
    ai agent "make the tests pass"           coding agent with tools, optionally in a Docker sandbox
    ai config | history | models | mcp | doctor | completion

A command word is recognised only as the first argument; `ai -- agent ...` sends it as a prompt instead.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from .. import __version__
from ..client import check_status
from ..exceptions import BaalebosConnectionError, BaalebosUnavailableError
from ..render import Renderer
from .common import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    add_context_flags,
    add_generation_flags,
    add_output_flags,
    backend_for,
    gather_context,
    history_enabled,
    interactive,
    load_config,
    resolve_options,
    run_safely,
    show_context,
    stdin_text,
    system_messages,
)

COMMANDS = ("chat", "agent", "setup", "commit", "review", "explain", "test-fix", "eval", "config", "history",
            "models", "mcp", "doctor", "completion")

__all__ = ["main", "build_parser", "COMMANDS"]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ai",
        description="Ask the Baalebos AI gateway (9 free-tier LLM providers, automatic failover). "
                    f"Commands: {', '.join(COMMANDS)} (run `ai <command> -h`).",
        epilog=(
            'Examples:  ai "explain recursion"  |  cat error.log | ai "what went wrong?"  |  '
            'ai @app.py "review this"  |  ai --diff "commit message"  |  ai -x "list open ports"  |  '
            "ai chat  |  ai agent \"fix the failing test\"  |  ai commit  |  ai review  |  ai test-fix"
        ),
    )
    p.add_argument("prompt", nargs="*", help="the prompt; text piped on stdin is appended to it")
    add_generation_flags(p)
    add_context_flags(p)
    add_output_flags(p)
    g = p.add_argument_group("conversation and shell")
    g.add_argument("-c", "--continue", dest="cont", action="store_true",
                   help="continue the most recent conversation")
    g.add_argument("-x", "--exec", dest="shell", action="store_true",
                   help="ask for a shell command for the prompt, explain it, then offer to run, edit or copy it")
    g.add_argument("--print", dest="print_only", action="store_true",
                   help="with -x: print only the command (for scripts); never runs it")
    o = p.add_argument_group("other")
    o.add_argument("--no-stream", action="store_true",
                   help="wait for the whole answer instead of printing it as it arrives")
    o.add_argument("--raw", action="store_true", help="print the gateway's full JSON response")
    o.add_argument("--no-stdin", action="store_true", help="never read piped input")
    o.add_argument("--status", action="store_true", help="check that the gateway is up, then exit")
    o.add_argument("--version", action="version", version=f"baalebos-ai {__version__}")
    return p


def _status(ui: Renderer) -> int:
    try:
        print(json.dumps(check_status()))
        return EXIT_OK
    except (BaalebosConnectionError, BaalebosUnavailableError) as exc:
        ui.error(f"Gateway unreachable: {exc}")
        return EXIT_ERROR


def _ask(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    cfg = load_config()
    opts = resolve_options(args, cfg)
    ui = Renderer(opts.render)

    parts = [" ".join(args.prompt).strip()] if args.prompt else []
    if not args.no_stdin:
        piped = stdin_text()
        if piped:
            parts.append(piped)
    prompt = "\n\n".join(p for p in parts if p)

    if args.shell:
        from .shell import run_shell
        if not prompt:
            ui.error('Describe the task, e.g.  ai -x "find files over 100MB"')
            return EXIT_USAGE
        return run_safely(ui, lambda: run_shell(prompt, args, cfg, opts, ui))

    if not prompt:
        if not args.cont and interactive():  # `ai` alone on a terminal: open a session
            from .chat import run_chat
            return run_chat(args, cfg, opts, ui)
        parser.print_usage(sys.stderr)
        print('Give a prompt, e.g.  ai "explain recursion"', file=sys.stderr)
        return EXIT_USAGE

    def go() -> int:
        from ..sessions import Store, trim_messages

        content = gather_context(prompt, args, ui)
        save = history_enabled(args, cfg)
        store = Store() if (save or args.cont) else None
        session_id, earlier = None, []
        try:
            if args.cont:
                last = store.latest(kind="chat") if store else None
                if last is None:
                    ui.warn("No earlier conversation to continue; starting a new one.")
                else:
                    session_id, earlier = last.id, store.messages(last.id)
            system = [] if earlier else system_messages(opts, args)
            if earlier and opts.system and args.system:  # a new -s while continuing replaces the old one
                earlier = [m for m in earlier if m.get("role") != "system"]
                system = [{"role": "system", "content": opts.system}]
            user = {"role": "user", "content": content}
            messages = trim_messages(system + earlier + [user])
            if args.show_context:
                show_context(messages)
                return EXIT_OK

            backend = backend_for(args, cfg, opts, ui)
            try:
                if args.raw:
                    print(json.dumps(_raw(backend, messages), indent=2))
                    return EXIT_OK
                answer = backend.chat(messages) if args.no_stream else None
                if answer is not None:
                    ui.answer(answer)
                else:
                    answer = ui.stream(backend.stream(messages))
            finally:
                backend.close()
            if save and store is not None:
                if session_id is None:
                    session_id = store.create("chat", title=prompt, model=opts.model or "")
                    store.append(session_id, *system)
                store.append(session_id, user, {"role": "assistant", "content": answer})
            return EXIT_OK
        finally:
            if store is not None:
                store.close()

    return run_safely(ui, go)


def _raw(backend, messages):
    client = getattr(backend, "client", None)
    if client is not None:  # the gateway: its full response (routing summary, provider, usage)
        opts = backend.opts
        return client.chat_raw(mode=opts.mode, temperature=opts.temperature, model=backend._model(),
                               models=opts.models or None, messages=messages)
    return backend.complete(messages)


def main(argv: Optional[List[str]] = None) -> int:
    # Errors raised while reading config or resolving options (before a command's own handler takes over)
    # still end in a one-line message and exit code 1, never a traceback.
    return run_safely(Renderer("auto"), lambda: _main(argv))


def _main(argv: Optional[List[str]]) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--":
        argv = argv[1:]
    elif argv and argv[0] in COMMANDS:
        command, rest = argv[0], argv[1:]
        if command == "chat":
            from .chat import main as chat_main
            return chat_main(rest)
        if command == "agent":
            from .agent import main as agent_main
            return agent_main(rest)
        if command in ("commit", "review", "explain", "test-fix"):
            from . import dev
            return {"commit": dev.commit_main, "review": dev.review_main, "explain": dev.explain_main,
                    "test-fix": dev.testfix_main}[command](rest)
        if command == "eval":
            from .evals import main as eval_main
            return eval_main(rest)
        if command == "setup":
            from .setup import main as setup_main
            return setup_main(rest)
        if command == "mcp":
            from .mcp import main as mcp_main
            return mcp_main(rest)
        from . import commands
        return commands.main(command, rest)

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.status:
        return _status(Renderer("plain"))
    if args.print_only and not args.shell:
        parser.error("--print goes with -x")
    return _ask(args, parser)
