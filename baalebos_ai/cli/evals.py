"""`ai eval`: run the built-in agent tasks against the configured model and report how it did."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List

from ..agent.sandbox import DockerSandbox, HostRunner, docker_status
from ..evals import TASKS, run_all
from ..evals.tasks import get
from ..render import Renderer
from .common import (
    EXIT_ERROR,
    EXIT_OK,
    EXIT_USAGE,
    add_generation_flags,
    backend_for,
    load_config,
    resolve_options,
    run_safely,
)

EVAL_IMAGE = "python:3.12-slim"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ai eval", description="Measure the coding agent on built-in tasks: pass rate, steps, tokens, "
                                    "tool-call validity and time. Every task runs in a throwaway copy.",
        epilog="Examples:  ai eval --list  |  ai eval -p groq  |  ai eval --task 'fix-*' --json > report.json  |  "
               "ai eval --inject-429 2")
    add_generation_flags(p)
    p.add_argument("--list", action="store_true", help="list the tasks and exit")
    p.add_argument("--task", action="append", default=[], metavar="NAME",
                   help="run only this task (a name or pattern such as 'fix-*'; repeatable)")
    p.add_argument("--max-steps", type=int, default=15, help="most agent steps per task (default 15)")
    p.add_argument("--inject-429", type=int, default=0, metavar="N",
                   help="make the first N model calls of each task fail with a rate limit, to test recovery")
    p.add_argument("--json-tools", action="store_true", help="use the JSON tool protocol instead of native calls")
    p.add_argument("--image", default=EVAL_IMAGE, help=f"sandbox image (default {EVAL_IMAGE})")
    p.add_argument("--allow-host", action="store_true",
                   help="run without Docker: the model's code and commands then run on THIS machine")
    p.add_argument("--keep", action="store_true", help="keep each task's folder (printed) for inspection")
    p.add_argument("--fail-under", type=float, default=100.0, metavar="PCT",
                   help="exit 1 when the pass rate is below PCT percent (default 100)")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    p.add_argument("-v", "--verbose", action="store_true", help="show each tool call as it happens")
    p.add_argument("--plain", action="store_true", help="plain output")
    return p


def main(argv: List[str]) -> int:
    args = build_parser().parse_args(argv)
    if args.list:
        for task in TASKS.values():
            kind = "read-only" if task.read_only else ", ".join(task.tags)
            print(f"{task.name:<22} {kind:<12} {task.prompt}")
        return EXIT_OK
    try:
        tasks = get(args.task)
    except KeyError as exc:
        print(f"No task matches {exc}. See `ai eval --list`.", file=sys.stderr)
        return EXIT_USAGE
    cfg = load_config()
    opts = resolve_options(args, cfg)
    ui = Renderer("plain" if args.plain else opts.render)

    ok, detail = docker_status()
    if not ok and not args.allow_host:
        ui.error(f"ai eval runs the model's code in a Docker sandbox, and Docker is {detail}. Start Docker, or "
                 "pass --allow-host to run it on this machine instead.")
        return EXIT_USAGE
    sandboxed = ok and not args.allow_host

    def factory(root: Path):
        return DockerSandbox(root, args.image, network=False) if sandboxed else HostRunner(root)

    def go() -> int:
        backend = backend_for(args, cfg, opts, ui)
        ui.note(f"Running {len(tasks)} task(s) on {'the Docker sandbox' if sandboxed else 'THIS machine'} with "
                f"profile {args.profile or 'gateway'}…")

        def show(r) -> None:
            ui.note(f"{'PASS' if r.passed else 'FAIL'}  {r.name}  ({r.steps} steps, {r.seconds:.1f}s)"
                    + (f"  {r.stopped or r.error}" if (r.stopped or r.error) and not r.passed else "")
                    + (f"  kept in {r.workdir}" if r.workdir else ""))
            if not r.passed and args.verbose and r.check_output:
                ui.note("    " + r.check_output.strip().replace("\n", "\n    "))

        try:
            report = run_all(tasks, backend, factory, sandboxed=sandboxed, on_result=show,
                             max_steps=args.max_steps, protocol="json" if args.json_tools else "auto",
                             retries=int(cfg.agent("retries") if cfg.agent("retries") is not None else 2),
                             rate_limit_wait=float(cfg.agent("rate_limit_wait")),
                             inject_429=args.inject_429, keep=args.keep,
                             on_step=(lambda k, t: ui.note(f"    {k}: {t[:160]}")) if args.verbose else None)
        finally:
            backend.close()
        if args.json:
            print(report.to_json())
        else:
            print(report.table())
        rate = 100.0 * report.passed / max(1, len(report.results))
        return EXIT_OK if rate >= args.fail_under else EXIT_ERROR

    return run_safely(ui, go)
