"""`ai eval`: every task's check rejects the starting files and accepts the reference solution; the runner drives
the real agent loop and records metrics; failure injection exercises retries; the CLI reports and exits."""
import json
import subprocess
import sys

import pytest
from test_agent import Scripted, reply

from baalebos_ai.agent.sandbox import HostRunner
from baalebos_ai.cli import main as ai_main
from baalebos_ai.evals import TASKS, run_all, run_task
from baalebos_ai.evals.runner import ANSWER_FILE, CHECK_FILE, prepare, write_check
from baalebos_ai.evals.tasks import get


def check(root):
    return subprocess.run([sys.executable, CHECK_FILE], cwd=str(root), capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("name", sorted(TASKS))
def test_check_fails_before_and_passes_with_the_solution(name, tmp_path):
    task = TASKS[name]
    root = prepare(task, tmp_path)
    write_check(root, task, "")
    before = check(root)
    assert before.returncode != 0, f"{name}: the check passes without any work"
    for rel, text in task.solution.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    write_check(root, task, (root / ANSWER_FILE).read_text())
    after = check(root)
    assert after.returncode == 0, f"{name}: the reference solution fails its check:\n{after.stderr}"


def test_task_selection():
    assert len(TASKS) == 15 and sum(t.read_only for t in TASKS.values()) == 1
    assert [t.name for t in get(["fix-*"])] == ["fix-failing-test", "fix-import", "fix-regex", "fix-sql-injection"]
    with pytest.raises(KeyError):
        get(["nope"])


def solver(task, model="m1"):
    """A scripted model that solves the task the way an agent would: write the files, then summarise."""
    if task.read_only:
        return [reply(calls=[("read_file", {"path": next(iter(task.files))})], model=model),
                reply(task.solution[ANSWER_FILE], model=model)]
    writes = [("write_file", {"path": p, "content": c}) for p, c in task.solution.items()]
    return [reply(calls=[("read_file", {"path": "missing.txt"})], model=model),   # one tool error
            reply(calls=writes, model=model), reply("Done.", model=model)]


def test_run_task_records_metrics(tmp_path):
    task = TASKS["off-by-one"]
    result = run_task(task, Scripted(*solver(task)), HostRunner, python=sys.executable, base=tmp_path)
    assert result.passed and result.check_output.strip() == "ok"
    assert (result.steps, result.requests, result.tokens) == (3, 3, 30)
    assert (result.tool_calls, result.tool_errors, result.model, result.stopped) == (2, 1, "m1", "")
    assert list(tmp_path.iterdir()) == []   # the task folder is removed afterwards


def test_read_only_task_answer_is_checked_and_edits_are_refused(tmp_path):
    task = TASKS["answer-question"]
    edit = reply(calls=[("write_file", {"path": "shipping.py", "content": "hacked"})])
    result = run_task(task, Scripted(edit, reply("shipping_cost: 11 euros")), HostRunner, python=sys.executable,
                      base=tmp_path)
    assert result.passed and result.tool_errors == 1
    result = run_task(task, Scripted(reply("I don't know")), HostRunner, python=sys.executable, base=tmp_path)
    assert not result.passed and "AssertionError" in result.check_output


def test_failure_injection_and_keep(tmp_path):
    task = TASKS["off-by-one"]
    backend = Scripted(*solver(task))
    result = run_task(task, backend, HostRunner, python=sys.executable, inject_429=2, retries=2, keep=True,
                      base=tmp_path)
    assert result.passed and result.workdir and (tmp_path / result.workdir).is_dir()
    assert "complete" not in backend.__dict__        # the injection is undone afterwards
    # the injected 429s say "retry after 0.01s", so they are waited out without using up `retries` ...
    result = run_task(task, Scripted(*solver(task)), HostRunner, python=sys.executable, inject_429=5, retries=0,
                      base=tmp_path)
    assert result.passed
    # ... until the wait budget is spent; then `retries` applies, and the run stops when they run out
    result = run_task(task, Scripted(*solver(task)), HostRunner, python=sys.executable, inject_429=3, retries=2,
                      rate_limit_wait=0, base=tmp_path)
    assert not result.passed and result.stopped == "provider_error" and "injected" in result.error


def test_report_summary_and_table(tmp_path):
    tasks = get(["off-by-one", "handle-none"])
    backend = Scripted(*solver(tasks[0]), reply("I give up."))
    report = run_all(tasks, backend, HostRunner, sandboxed=False, base=tmp_path)
    s = report.summary()
    assert (s["tasks"], s["passed"], s["pass_rate"], s["tool_calls"], s["tool_errors"]) == (2, 1, 0.5, 2, 1)
    assert s["runner"] == "this machine"
    table = report.table()
    assert "off-by-one" in table and "PASS" in table and "FAIL" in table and "Passed 1/2 (50%)" in table
    data = json.loads(report.to_json())
    assert data["summary"]["passed"] == 1 and data["results"][1]["name"] == "handle-none"


# ---- the CLI -----------------------------------------------------------------------------------------------
@pytest.fixture
def cli(monkeypatch):
    monkeypatch.setattr("baalebos_ai.cli.evals.docker_status", lambda: (False, "not installed"))

    def use(*script):
        monkeypatch.setattr("baalebos_ai.cli.evals.backend_for", lambda *a, **k: Scripted(*script))
    return use


def test_cli_needs_docker_or_allow_host(cli, capsys):
    assert ai_main(["eval", "--task", "off-by-one"]) == 2
    assert "--allow-host" in capsys.readouterr().err
    assert ai_main(["eval", "--task", "nope"]) == 2
    assert ai_main(["eval", "--list"]) == 0
    assert "answer-question" in capsys.readouterr().out


def test_cli_runs_and_reports(cli, capsys):
    cli(*solver(TASKS["off-by-one"]))
    assert ai_main(["eval", "--allow-host", "--task", "off-by-one", "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["summary"]["pass_rate"] == 1.0 and "PASS  off-by-one" in err and "THIS machine" in err
    cli(reply("No idea."))
    assert ai_main(["eval", "--allow-host", "--task", "handle-none"]) == 1
    assert "Passed 0/1" in capsys.readouterr().out
    cli(reply("No idea."))
    assert ai_main(["eval", "--allow-host", "--task", "handle-none", "--fail-under", "0"]) == 0
