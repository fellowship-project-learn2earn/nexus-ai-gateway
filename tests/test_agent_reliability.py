"""Agent reliability: apply_patch, checkpoints and `--undo`, `--plan`, retries on provider errors, and keeping
requests inside the context budget."""
import io
import subprocess

import pytest
from test_agent import Answers, FakeRunner, Scripted, reply, toolbox, ui, use_backend

from baalebos_ai import BaalebosRateLimitError, BaalebosRequestError, BaalebosUnavailableError
from baalebos_ai.agent import Agent, Permissions, Toolbox, Workspace
from baalebos_ai.agent import checkpoint as cpmod
from baalebos_ai.agent.loop import fit_messages
from baalebos_ai.agent.tools import ToolError, apply_hunks, parse_patch
from baalebos_ai.cli import main as ai_main
from baalebos_ai.sessions import Store

# ---- apply_patch -----------------------------------------------------------------------------------------
PATCH = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,2 +1,5 @@
 def add(a, b):
-    return a - b
+    return a + b
+
+def sub(a, b):
+    return a - b
--- /dev/null
+++ b/src/util.py
@@ -0,0 +1,2 @@
+def double(x):
+    return 2 * x
--- a/README.md
+++ /dev/null
@@ -1 +0,0 @@
-# demo
"""


def test_apply_patch_edits_creates_and_deletes_with_one_prompt(project):
    answers = Answers("y")
    tb = Toolbox(Workspace(project), FakeRunner(), Permissions(ui(), answers))
    out = tb.call("apply_patch", {"patch": PATCH})
    assert out == "applied: src/app.py (patched), src/util.py (created), README.md (deleted)"
    assert len(answers.questions) == 1 and "3 files" in answers.questions[0]
    assert (project / "src" / "app.py").read_text() == ("def add(a, b):\n    return a + b\n\ndef sub(a, b):\n"
                                                        "    return a - b\n")
    assert (project / "src" / "util.py").read_text() == "def double(x):\n    return 2 * x\n"
    assert not (project / "README.md").exists()


def test_apply_patch_is_all_or_nothing(project):
    bad = PATCH.replace("-    return a - b", "-    return a * b")
    tb = toolbox(project, "y")
    assert "hunk 1 for src/app.py does not match" in tb.call("apply_patch", {"patch": bad})
    assert not (project / "src" / "util.py").exists() and (project / "README.md").exists()
    assert "denied" in toolbox(project, "n").call("apply_patch", {"patch": PATCH})
    assert (project / "README.md").exists()
    assert "no file headers" in toolbox(project, "y").call("apply_patch", {"patch": "just text"})
    assert "outside the project" in toolbox(project, "y").call(
        "apply_patch", {"patch": "--- a/../secret.txt\n+++ b/../secret.txt\n@@ -1 +1 @@\n-TOP SECRET\n+x\n"})


def test_hunks_tolerate_wrong_line_numbers_and_trailing_space():
    text = "".join(f"line {i}\n" for i in range(1, 21))
    hunk = parse_patch("--- a/f\n+++ b/f\n@@ -3,3 +3,3 @@\n line 11  \n-line 12\n+LINE 12\n line 13\n")[0]
    assert "LINE 12\n" in apply_hunks(text, hunk.hunks, "f", hunk.starts)   # found away from line 3, loosely
    dup = "x\ny\nx\ny\n"
    h = parse_patch("--- a/f\n+++ b/f\n@@ -9,2 +9,2 @@\n x\n-y\n+z\n")[0]
    with pytest.raises(ToolError, match="several places"):
        apply_hunks(dup, h.hunks, "f", h.starts)
    h = parse_patch("--- a/f\n+++ b/f\n@@ -3,2 +3,2 @@\n x\n-y\n+z\n")[0]
    assert apply_hunks(dup, h.hunks, "f", h.starts) == "x\ny\nx\nz\n"     # the stated position breaks the tie
    h = parse_patch("--- a/f\n+++ b/f\n@@ -1,0 +2 @@\n+inserted\n")[0]
    assert apply_hunks("a\nb\n", h.hunks, "f", h.starts) == "a\ninserted\nb\n"


def test_read_only_toolbox_offers_and_runs_only_reading_tools(project):
    tb = toolbox(project, "y")
    tb.read_only = True
    names = {t["function"]["name"] for t in tb.specs()}
    assert "read_file" in names and not names & {"edit_file", "apply_patch", "write_file", "run_command"}
    assert "not available while planning" in tb.call("run_command", {"command": "ls"})
    assert "# demo" in tb.call("read_file", {"path": "README.md"})


# ---- the loop: retries and context ------------------------------------------------------------------------
def test_provider_errors_are_retried_then_stop_cleanly(project):
    slept, saved = [], []
    backend = Scripted(BaalebosUnavailableError("busy", 503), reply("done"))
    result = Agent(backend, toolbox(project), sleep=slept.append).run("x")
    assert result.final == "done" and slept == [2.0]
    backend = Scripted(*[BaalebosUnavailableError("down", 503)] * 3)
    result = Agent(backend, toolbox(project), retries=2, sleep=slept.append,
                   on_messages=lambda m: saved.append(len(m))).run("x")
    assert result.stopped == "provider_error" and "down" in result.error and saved


def limited(seconds):
    exc = BaalebosRateLimitError("Rate limit reached on tokens per minute", 429)
    exc.retry_after = seconds
    return exc


def test_rate_limits_with_a_wait_are_waited_out_without_using_retries(project):
    slept = []
    # a free tier's per-minute limit: four in a row, each saying how long to wait; retries=0 doesn't matter
    backend = Scripted(*[limited(8.0)] * 4, reply("done"))
    result = Agent(backend, toolbox(project), retries=0, sleep=slept.append).run("x")
    assert result.final == "done" and slept == [8.5] * 4
    # the waits stop at the budget; then the plain retries apply, and the run stops cleanly
    slept.clear()
    backend = Scripted(*[limited(50.0)] * 5)
    result = Agent(backend, toolbox(project), retries=1, rate_limit_wait=120, sleep=slept.append).run("x")
    assert result.stopped == "provider_error" and slept == [50.5, 50.5, 30.0]


def test_long_or_unknown_rate_limits_are_not_waited_for(project):
    slept = []
    backend = Scripted(limited(3600.0), limited(None), limited(3600.0))   # a daily cap, or no hint at all
    result = Agent(backend, toolbox(project), retries=2, sleep=slept.append).run("x")
    assert result.stopped == "provider_error" and slept == [30.0, 4.0]


def test_errors_still_save_the_transcript(project):
    saved = []
    backend = Scripted(reply(calls=[("list_dir", {})]), BaalebosRequestError("bad", 400))
    with pytest.raises(BaalebosRequestError):
        Agent(backend, toolbox(project), on_messages=lambda m: saved.append(len(m))).run("x")
    assert saved[-1] == 4  # system, user, assistant, tool


def test_fit_keeps_system_task_and_latest_and_notes_the_cut():
    msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "TASK"}]
    for i in range(10):
        msgs.append({"role": "assistant", "content": None, "tool_calls": [{"id": f"c{i}", "function": {
            "name": "read_file", "arguments": "{}"}}]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"result {i} " + "x" * 1000})
    assert fit_messages(msgs, 10**6) is msgs
    sent = fit_messages(msgs, 1500)
    assert sent[0]["content"] == "S" and sent[1]["content"] == "TASK" and "left out" in sent[2]["content"]
    assert sent[-1]["content"].startswith("result 9")         # the newest result is complete
    ids = [m.get("tool_call_id") for m in sent if m["role"] == "tool"]
    calls = [m["tool_calls"][0]["id"] for m in sent if m.get("tool_calls")]
    assert ids == calls                                        # no orphaned tool results
    assert len(msgs) == 22 and len(msgs[3]["content"]) > 1000  # the transcript itself is untouched


def test_context_overflow_halves_the_budget_once(project):
    backend = Scripted(BaalebosRequestError("This model's maximum context length is 8192 tokens", 400),
                       reply("ok"))
    agent = Agent(backend, toolbox(project), context_chars=100_000)
    assert agent.run("x").final == "ok" and agent.context_chars == 50_000
    backend = Scripted(*[BaalebosRequestError("context_length_exceeded", 400, code="context_length_exceeded")] * 2)
    with pytest.raises(BaalebosRequestError):
        Agent(backend, toolbox(project)).run("x")


# ---- checkpoints ------------------------------------------------------------------------------------------
def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(project, monkeypatch, tmp_path):
    for k, v in {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "T",
                 "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": str(tmp_path / ".gitconfig"),
                 "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)
    git(project, "init", "-q")
    (project / ".gitignore").write_text("*.log\n")
    git(project, "add", ".")
    git(project, "commit", "-q", "-m", "init")
    return project


def test_git_checkpoint_restores_everything_and_can_redo(repo, tmp_path):
    (repo / "wip.txt").write_text("uncommitted work\n")          # untracked work from before the run
    git(repo, "add", "-N", "wip.txt")
    index_before = git(repo, "diff", "--cached", "--stat")
    cp = cpmod.create(repo, tmp_path / "data")
    assert cp.kind == "git" and git(repo, "rev-parse", f"refs/baalebos/checkpoints/{cp.id}").strip() == cp.commit
    (repo / "src" / "app.py").write_text("changed\n")
    (repo / "new.py").write_text("new\n")
    (repo / "README.md").unlink()
    (repo / "debug.log").write_text("ignored\n")
    assert sorted(cpmod.changes(cp)) == [("A", "new.py"), ("D", "README.md"), ("M", "src/app.py")]
    redo, done = cpmod.restore(cp, tmp_path / "data")
    assert (repo / "src" / "app.py").read_text() == "def add(a, b):\n    return a - b\n"
    assert not (repo / "new.py").exists() and (repo / "README.md").exists()
    assert (repo / "wip.txt").read_text() == "uncommitted work\n" and (repo / "debug.log").exists()
    assert git(repo, "diff", "--cached", "--stat") == index_before       # the index was never touched
    cpmod.restore(redo, tmp_path / "data")
    assert (repo / "src" / "app.py").read_text() == "changed\n" and (repo / "new.py").exists()


def test_file_checkpoint_outside_git(project, tmp_path):
    cp = cpmod.create(project, tmp_path / "data")
    assert cp.kind == "files"
    tb = toolbox(project, "y", "y")
    tb.before_write = cp.before_write
    tb.call("edit_file", {"path": "src/app.py", "old_text": "a - b", "new_text": "a + b"})
    tb.call("write_file", {"path": "notes.md", "content": "hi\n"})
    assert sorted(cpmod.changes(cp)) == [("A", "notes.md"), ("M", "src/app.py")]
    restored = cpmod.Checkpoint.from_meta(cp.to_meta())
    redo, _ = cpmod.restore(restored, tmp_path / "data")
    assert "a - b" in (project / "src" / "app.py").read_text() and not (project / "notes.md").exists()
    cpmod.restore(redo, tmp_path / "data")
    assert "a + b" in (project / "src" / "app.py").read_text() and (project / "notes.md").exists()


def test_agent_run_then_undo_and_redo(monkeypatch, repo, no_docker, capsys):
    monkeypatch.setattr("baalebos_ai.cli.agent.interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    edit = ("edit_file", {"path": "src/app.py", "old_text": "a - b", "new_text": "a + b"})
    use_backend(monkeypatch, Scripted(reply(calls=[edit]), reply("Fixed.")))
    assert ai_main(["agent", "--root", str(repo), "fix add"]) == 0
    err = capsys.readouterr().err
    with Store() as store:
        (session,) = store.list(kind="agent")
        assert store.meta(session.id)["checkpoint"]["kind"] == "git"
    assert f"ai agent --undo {session.id}" in err
    assert ai_main(["agent", "--root", str(repo), "--undo"]) == 0
    out, err = capsys.readouterr()
    assert "restore  src/app.py" in out and "Undone (1 file). To redo" in err
    assert "a - b" in (repo / "src" / "app.py").read_text()
    assert ai_main(["agent", "--root", str(repo), "--undo", str(session.id), "--yes"]) == 0   # redo
    err = capsys.readouterr().err
    assert f"Redo session {session.id}" in err and "Redone (1 file). To undo" in err
    assert "a + b" in (repo / "src" / "app.py").read_text()
    assert ai_main(["agent", "--root", str(repo), "--undo", "--yes"]) == 0                    # and undo again
    assert "Undone (1 file)" in capsys.readouterr().err
    assert "a - b" in (repo / "src" / "app.py").read_text()


def test_undo_without_checkpoint_or_terminal(monkeypatch, repo, no_docker, capsys):
    assert ai_main(["agent", "--root", str(repo), "--undo"]) == 1
    assert "No checkpoint" in capsys.readouterr().err
    edit = ("edit_file", {"path": "src/app.py", "old_text": "a - b", "new_text": "a + b"})
    monkeypatch.setattr("baalebos_ai.cli.agent.interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    use_backend(monkeypatch, Scripted(reply(calls=[edit]), reply("Fixed.")))
    assert ai_main(["agent", "--root", str(repo), "fix"]) == 0
    monkeypatch.setattr("baalebos_ai.cli.agent.interactive", lambda: False)
    assert ai_main(["agent", "--root", str(repo), "--undo"]) == 2
    assert "a + b" in (repo / "src" / "app.py").read_text()


# ---- --plan -----------------------------------------------------------------------------------------------
def test_plan_then_execute(monkeypatch, repo, no_docker, capsys):
    monkeypatch.setattr("baalebos_ai.cli.agent.interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    edit = ("edit_file", {"path": "src/app.py", "old_text": "a - b", "new_text": "a + b"})
    backend = Scripted(reply(calls=[("read_file", {"path": "src/app.py"})]), reply("1. Change - to + in add."),
                       reply(calls=[edit]), reply("Done."))
    use_backend(monkeypatch, backend)
    assert ai_main(["agent", "--root", str(repo), "--plan", "fix add"]) == 0
    out = capsys.readouterr().out
    assert "1. Change - to + in add." in out and "Done." in out
    planning_tools = {t["function"]["name"] for t in backend.requests[0][1]["tools"]}
    assert "edit_file" not in planning_tools and "edit_file" in {t["function"]["name"]
                                                                 for t in backend.requests[2][1]["tools"]}
    assert "Plan only" in backend.requests[0][0][1]["content"]
    assert "a + b" in (repo / "src" / "app.py").read_text()


def test_plan_declined_changes_nothing(monkeypatch, repo, no_docker, capsys):
    monkeypatch.setattr("baalebos_ai.cli.agent.interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    use_backend(monkeypatch, Scripted(reply("1. Do it.")))
    assert ai_main(["agent", "--root", str(repo), "--plan", "fix add"]) == 0
    assert "Carry the plan out later with: ai agent --resume" in capsys.readouterr().err
    assert "a - b" in (repo / "src" / "app.py").read_text()


def test_plan_without_terminal_just_prints_it(monkeypatch, repo, no_docker, capsys):
    use_backend(monkeypatch, Scripted(reply("1. Do it.")))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert ai_main(["agent", "--root", str(repo), "--plan", "--no-history", "fix add"]) == 0
    out, err = capsys.readouterr()
    assert "1. Do it." in out and "Not a terminal" not in err


# ---- tool calls the provider rejects ----------------------------------------------------------------------
def rejected(message="tool call validation failed: attempted to call tool 'open_file' which was not in "
                     "request.tools"):
    return BaalebosRequestError(message, 400, "tool_use_failed")


def test_a_rejected_tool_call_is_explained_to_the_model_and_retried(project):
    notes = []
    backend = Scripted(rejected(), reply(calls=[("list_dir", {})]), reply("done"))
    result = Agent(backend, toolbox(project), on_step=lambda k, t: notes.append((k, t))).run("x")
    assert result.final == "done" and not result.stopped and result.protocol == "native"
    note = backend.requests[1][0][-1]
    assert note["role"] == "user" and "open_file" in note["content"] and "list_dir" in note["content"]
    assert any(k == "note" and t.startswith("The provider rejected a tool call") for k, t in notes)


@pytest.mark.parametrize("message", [
    "Failed to parse tool call arguments as JSON",
    "Parsing failed. The model generated output that could not be parsed. Please adjust your prompt. "
    "See 'failed_generation' for more details.",
])
def test_groq_rejections_without_a_code_are_recognised(project, message):
    backend = Scripted(BaalebosRequestError(message, 400), reply("done"))
    assert Agent(backend, toolbox(project)).run("x").final == "done"


def test_repeated_rejections_switch_to_the_json_protocol(project):
    backend = Scripted(rejected(), rejected(), rejected(), chat_script=['{"final": "done"}'])
    result = Agent(backend, toolbox(project)).run("x")
    assert result.final == "done" and result.protocol == "json"
    assert "JSON" in backend.chats[0][0]["content"]          # the system prompt now describes the JSON protocol


def test_other_bad_requests_still_stop_the_run(project):
    backend = Scripted(BaalebosRequestError("The model `x` does not exist", 400, "model_not_found"))
    with pytest.raises(BaalebosRequestError):
        Agent(backend, toolbox(project)).run("x")


def test_eval_counts_a_rejected_call_as_an_invalid_tool_call(tmp_path):
    import sys

    from test_evals import solver

    from baalebos_ai.agent.sandbox import HostRunner
    from baalebos_ai.evals import TASKS, run_task
    task = TASKS["off-by-one"]
    result = run_task(task, Scripted(rejected(), *solver(task)), HostRunner, python=sys.executable, base=tmp_path)
    assert result.passed and result.tool_errors >= 1 and result.tool_calls >= 1
