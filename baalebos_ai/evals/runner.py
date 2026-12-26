"""Run evaluation tasks with the real agent loop and collect metrics.

Each task gets a fresh temporary git repository. The agent runs with every edit and command approved, so its
commands (and the check that follows) run in the Docker sandbox unless the caller explicitly chose this machine.
"""
from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..agent.loop import Agent
from ..agent.permissions import Permissions
from ..agent.tools import Toolbox, Workspace
from ..exceptions import BaalebosError, BaalebosRateLimitError
from ..profiles import Backend
from ..render import Renderer
from .tasks import EvalTask

__all__ = ["TaskResult", "Report", "run_task", "run_all"]

ANSWER_FILE = ".eval_answer.txt"
CHECK_FILE = ".eval_check.py"
# Checks import the code under test. Stale bytecode from the agent's own test runs could hide an edit made within
# the same second (Python compares only mtime in seconds and size), so checks never read or write .pyc files.
CHECK_PRELUDE = "import os, sys\nos.environ['PYTHONDONTWRITEBYTECODE'] = '1'\nsys.dont_write_bytecode = True\n"


def write_check(root: Path, task: EvalTask, answer: str) -> None:
    for cache in root.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    (root / ANSWER_FILE).write_text(answer, encoding="utf-8")
    (root / CHECK_FILE).write_text(CHECK_PRELUDE + task.check, encoding="utf-8")


@dataclass
class TaskResult:
    name: str
    passed: bool
    steps: int = 0
    requests: int = 0
    tokens: int = 0
    seconds: float = 0.0
    tool_calls: int = 0
    tool_errors: int = 0
    protocol: str = ""
    model: Optional[str] = None
    stopped: str = ""
    error: str = ""
    check_output: str = ""
    workdir: str = ""


@dataclass
class Report:
    results: List[TaskResult] = field(default_factory=list)
    runner: str = ""
    injected_failures: int = 0

    @property
    def passed(self) -> int:
        return sum(r.passed for r in self.results)

    def summary(self) -> Dict[str, Any]:
        n = len(self.results) or 1
        calls = sum(r.tool_calls for r in self.results)
        errors = sum(r.tool_errors for r in self.results)
        return {"tasks": len(self.results), "passed": self.passed, "pass_rate": round(self.passed / n, 3),
                "avg_steps": round(sum(r.steps for r in self.results) / n, 2),
                "requests": sum(r.requests for r in self.results), "tokens": sum(r.tokens for r in self.results),
                "tool_calls": calls, "tool_errors": errors,
                "tool_call_validity": round(1 - errors / calls, 3) if calls else None,
                "seconds": round(sum(r.seconds for r in self.results), 1),
                "stopped": {s: sum(r.stopped == s for r in self.results)
                            for s in sorted({r.stopped for r in self.results if r.stopped})},
                "runner": self.runner, "injected_failures": self.injected_failures}

    def to_json(self) -> str:
        return json.dumps({"summary": self.summary(), "results": [asdict(r) for r in self.results]}, indent=2)

    def table(self) -> str:
        rows = [f"{'task':<22} {'result':<6} {'steps':>5} {'reqs':>5} {'tokens':>8} {'secs':>6} {'tool err':>9}  stop"]
        for r in self.results:
            rows.append(f"{r.name:<22} {'PASS' if r.passed else 'FAIL':<6} {r.steps:>5} {r.requests:>5} "
                        f"{r.tokens:>8,} {r.seconds:>6.1f} {f'{r.tool_errors}/{r.tool_calls}':>9}  "
                        f"{r.stopped or r.error[:40]}")
        s = self.summary()
        validity = "n/a" if s["tool_call_validity"] is None else f"{s['tool_call_validity']:.0%}"
        rows.append("")
        rows.append(f"Passed {s['passed']}/{s['tasks']} ({s['pass_rate']:.0%}) · {s['avg_steps']} steps on average · "
                    f"{s['tokens']:,} tokens · tool calls valid {validity} · {s['seconds']} s · {self.runner}")
        return "\n".join(rows)


def _git(root: Path, *args: str) -> None:
    try:
        subprocess.run(["git", *args], cwd=str(root), capture_output=True, timeout=30, check=False,
                       env={**os.environ, "GIT_AUTHOR_NAME": "eval", "GIT_AUTHOR_EMAIL": "eval@baalebos.invalid",
                            "GIT_COMMITTER_NAME": "eval", "GIT_COMMITTER_EMAIL": "eval@baalebos.invalid"})
    except (OSError, subprocess.SubprocessError):
        pass  # git is a convenience for the agent here, not a requirement


def prepare(task: EvalTask, base: Optional[Path] = None) -> Path:
    root = Path(tempfile.mkdtemp(prefix=f"baalebos-eval-{task.name}-", dir=str(base) if base else None))
    for rel, text in task.files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / ".gitignore").write_text(f"{ANSWER_FILE}\n{CHECK_FILE}\n__pycache__/\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "task")
    return root


class _Flaky:
    """Makes a backend fail its first `n` calls with a 429, to exercise retries (restored by `undo`)."""

    def __init__(self, backend: Backend, n: int):
        self.backend, self.left = backend, n
        self.patched = n > 0
        if self.patched:
            for name in ("complete", "chat"):
                setattr(backend, name, self._wrap(getattr(backend, name)))

    def _wrap(self, fn: Callable) -> Callable:
        def call(*args: Any, **kwargs: Any) -> Any:
            if self.left > 0:
                self.left -= 1
                exc = BaalebosRateLimitError("injected failure (ai eval --inject-429)", 429)
                exc.retry_after = 0.01  # type: ignore[attr-defined]
                raise exc
            return fn(*args, **kwargs)
        return call

    def undo(self) -> None:
        if self.patched:
            for name in ("complete", "chat"):
                self.backend.__dict__.pop(name, None)


def run_task(task: EvalTask, backend: Backend, runner_factory: Callable[[Path], Any], *, python: str,
             max_steps: int = 15, protocol: str = "auto", retries: int = 2, inject_429: int = 0,
             rate_limit_wait: float = 120.0,
             keep: bool = False, base: Optional[Path] = None,
             on_step: Optional[Callable[[str, str], None]] = None) -> TaskResult:
    root = prepare(task, base)
    counts = {"tool": 0, "errors": 0}

    def step(kind: str, text: str) -> None:
        if kind == "tool":
            counts["tool"] += 1
        elif kind == "result" and text.lstrip().startswith("error:"):
            counts["errors"] += 1
        elif kind == "note" and text.startswith("The provider rejected a tool call"):
            counts["tool"] += 1            # the model made a call; the provider refused it before we saw it
            counts["errors"] += 1
        if on_step:
            on_step(kind, text)

    quiet = Renderer("plain", out=io.StringIO(), err=io.StringIO())
    runner = runner_factory(root)
    toolbox = Toolbox(Workspace(root), runner, Permissions(quiet, None, auto=True), read_only=task.read_only)
    flaky = _Flaky(backend, inject_429)
    agent = Agent(backend, toolbox, max_steps=max_steps, max_requests=max_steps * 3, protocol=protocol,
                  where="inside a Docker sandbox" if getattr(runner, "sandboxed", False) else "on this machine",
                  network="OFF (no internet access)" if getattr(runner, "sandboxed", False) else "on",
                  on_step=step, retries=retries, rate_limit_wait=rate_limit_wait, sleep=time.sleep)
    result = TaskResult(task.name, False, workdir=str(root) if keep else "")
    started = time.monotonic()
    try:
        with runner:
            try:
                outcome = agent.run(task.prompt)
            except BaalebosError as exc:
                outcome = agent.result
                result.error = str(exc)
            except Exception as exc:  # noqa: BLE001 - one broken task must not end the whole evaluation
                outcome = agent.result
                result.error = f"{type(exc).__name__}: {exc}"
            result.seconds = round(time.monotonic() - started, 2)
            write_check(root, task, outcome.final or "")
            check = runner.run(f"{python} {CHECK_FILE}", 120)
            result.passed = check.code == 0
            result.check_output = check.output[-2000:]
    except RuntimeError as exc:  # the sandbox could not start
        result.error = str(exc)
        outcome = agent.result
    finally:
        flaky.undo()
        if not keep:
            shutil.rmtree(root, ignore_errors=True)
    result.steps, result.requests, result.tokens = outcome.steps, outcome.requests, outcome.tokens
    result.protocol, result.model, result.stopped = outcome.protocol, outcome.model, outcome.stopped
    result.error = result.error or outcome.error
    result.tool_calls, result.tool_errors = counts["tool"], counts["errors"]
    return result


def run_all(tasks: List[EvalTask], backend: Backend, runner_factory: Callable[[Path], Any], *, sandboxed: bool,
            on_result: Optional[Callable[[TaskResult], None]] = None, **kwargs: Any) -> Report:
    python = "python" if sandboxed else shlex.quote(sys.executable)
    report = Report(runner="Docker sandbox" if sandboxed else "this machine",
                    injected_failures=int(kwargs.get("inject_429") or 0))
    for task in tasks:
        r = run_task(task, backend, runner_factory, python=python, **kwargs)
        report.results.append(r)
        if on_result:
            on_result(r)
    return report
