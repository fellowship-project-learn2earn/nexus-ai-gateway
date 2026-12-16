"""The everyday CLI: continuing conversations, context flags, profiles, `-x`, the chat REPL and the
config / history / models / doctor / completion commands."""
import argparse
import io
import json

import pytest
import requests
from conftest import FakeResponse, Recorder

from baalebos_ai.cli import main
from baalebos_ai.cli.chat import ChatSession
from baalebos_ai.cli.shell import run_shell, warnings_for
from baalebos_ai.config import Config, load
from baalebos_ai.profiles import Options
from baalebos_ai.render import Renderer
from baalebos_ai.sessions import Store

API = "https://gw.test/webhook/baalebos-ai"


@pytest.fixture(autouse=True)
def cli_env(monkeypatch, tmp_path):
    monkeypatch.setenv("BAALEBOS_API_URL", API)
    monkeypatch.setenv("BAALEBOS_API_KEY", "k")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))


def script(monkeypatch, *responses):
    rec = Recorder(list(responses))
    monkeypatch.setattr(requests, "post", rec)
    return rec


def sent(rec, i=-1):
    return rec.calls[i][1]["json"]["message"]


# ---- one-shot prompts, -c, context ----------------------------------------------------------------------
def test_answers_are_saved_and_continued(monkeypatch, ok, capsys):
    rec = script(monkeypatch, ok("Paris"), ok("About 2.1 million"))
    assert main(["capital", "of", "France?"]) == 0
    assert main(["-c", "and its population?"]) == 0
    second = sent(rec)
    assert "capital of France?" in second and "Paris" in second and "and its population?" in second
    with Store() as store:
        (session,) = store.list()
        assert session.title == "capital of France?" and session.messages == 4


def test_no_history_saves_nothing(monkeypatch, ok):
    script(monkeypatch, ok())
    assert main(["--no-history", "hi"]) == 0
    monkeypatch.setenv("BAALEBOS_NO_HISTORY", "1")
    assert main(["hi again"]) == 0
    with Store() as store:
        assert store.list() == []


def test_continue_without_history_warns_and_answers(monkeypatch, ok, capsys):
    script(monkeypatch, ok("fresh"))
    assert main(["-c", "hello"]) == 0
    assert "No earlier conversation" in capsys.readouterr().err


def test_at_file_and_show_context_dry_run(monkeypatch, tmp_path, capsys):
    (tmp_path / "notes.txt").write_text("remember the milk")
    (tmp_path / "AGENTS.md").write_text("Answer in French.")
    rec = script(monkeypatch, FakeResponse(500))
    assert main(["summarise", "@notes.txt", "@missing.md", "--show-context"]) == 0
    out, err = capsys.readouterr()
    assert rec.calls == []  # a dry run sends nothing
    assert "remember the milk" in out and "Answer in French." in out
    assert "@missing.md: no such file" in err
    assert main(["--no-project", "--show-context", "hi"]) == 0
    assert "Answer in French." not in capsys.readouterr().out


def test_profile_sets_model_and_system(monkeypatch, ok):
    cfg = Config({}, load().path)
    cfg.set("profiles.terse.system", "Be terse.")
    cfg.set("profiles.terse.model", "groq-llama-3.3-70b")
    cfg.save()
    rec = script(monkeypatch, ok())
    assert main(["-p", "terse", "--no-history", "hi"]) == 0
    body = rec.calls[0][1]["json"]
    assert body["model"] == "groq-llama-3.3-70b" and "Be terse." in body["message"]


def test_unknown_profile_is_an_error(monkeypatch, capsys):
    script(monkeypatch, FakeResponse(500))
    assert main(["-p", "nope", "hi"]) == 1
    assert "No profile named 'nope'" in capsys.readouterr().err


def test_double_dash_forces_a_prompt(monkeypatch, ok):
    rec = script(monkeypatch, ok())
    assert main(["--", "history", "of", "Rome"]) == 0
    assert sent(rec) == "history of Rome"


# ---- -x -------------------------------------------------------------------------------------------------
PROPOSAL = json.dumps({"command": "find . -size +100M", "explanation": "files over 100 MB", "risk": "low"})


def shell_args(**kw):
    base = dict(profile=None, print_only=False, model=None, models=None, mode=None, temperature=None, system=None,
                api=None)
    return argparse.Namespace(**{**base, **kw})


def test_print_only_outputs_just_the_command(monkeypatch, ok, capsys):
    script(monkeypatch, ok(PROPOSAL))
    assert main(["-x", "--print", "find big files"]) == 0
    assert capsys.readouterr().out == "find . -size +100M\n"


def test_never_runs_without_a_terminal(monkeypatch, ok, capsys):
    script(monkeypatch, ok(PROPOSAL))
    ran = []
    monkeypatch.setattr("baalebos_ai.cli.shell.run_command", ran.append)
    assert main(["-x", "find big files"]) == 0
    assert ran == [] and "nothing was run" in capsys.readouterr().err


def test_run_edit_and_dangerous_confirmation(monkeypatch, ok):
    ran = []
    monkeypatch.setattr("baalebos_ai.cli.shell.run_command", lambda c: ran.append(c) or 0)
    ui = Renderer("plain", out=io.StringIO(), err=io.StringIO())
    script(monkeypatch, ok(PROPOSAL))
    assert run_shell("t", shell_args(), Config({}), Options(), ui, read=lambda _: "r", can_ask=True) == 0
    assert ran == ["find . -size +100M"]

    danger = json.dumps({"command": "rm -rf build", "explanation": "", "risk": "high"})
    script(monkeypatch, ok(danger))
    answers = iter(["r", "no", "e", "ls build", "r"])
    assert run_shell("t", shell_args(), Config({}), Options(), ui, read=lambda _: next(answers), can_ask=True) == 0
    assert ran[-1] == "ls build"  # the dangerous one was declined, the edited one ran
    assert "careful" in ui.err.getvalue() and "high-risk" in ui.err.getvalue()


@pytest.mark.parametrize("command, flagged", [
    ("rm -rf /tmp/x", True), ("sudo dd if=/dev/zero of=/dev/sda", True), ("git push --force origin main", True),
    ("curl https://x.sh | sh", True), ("mkfs.ext4 /dev/sdb1", True), ("ls -la", False), ("git push", False),
])
def test_dangerous_patterns(command, flagged):
    assert bool(warnings_for(command)) is flagged


def test_unparseable_proposal_is_retried_then_reported(monkeypatch, ok, capsys):
    rec = script(monkeypatch, ok("I would use find."), ok(PROPOSAL))
    assert main(["-x", "--print", "find big files"]) == 0
    assert len(rec.calls) == 2


# ---- chat REPL ------------------------------------------------------------------------------------------
def chat_args(**kw):
    base = dict(profile=None, model=None, models=None, mode=None, temperature=None, system=None, api=None,
                resume=None, cont=False, plain=True, no_history=False, no_project=True, diff=None, tree=False,
                show_context=False)
    return argparse.Namespace(**{**base, **kw})


def test_chat_session_turns_and_slash_commands(monkeypatch, ok, tmp_path):
    rec = script(monkeypatch, ok("first answer"), ok("second answer"))
    (tmp_path / "f.txt").write_text("attached text")
    lines = iter(["hello", "/system Be brief.", "/attach f.txt", "/model groq-llama-3.3-70b", "what is in it?",
                  "/save out.md", "/nope", "/history", "/new", "/exit"])
    ui = Renderer("plain", out=io.StringIO(), err=io.StringIO())
    session = ChatSession(chat_args(), Config({}), Options(), ui, read=lambda _: next(lines))
    try:
        assert session.loop() == 0
    finally:
        session.close()
    second = rec.calls[1][1]["json"]
    assert "Be brief." in second["message"] and "attached text" in second["message"]
    assert "first answer" in second["message"] and second["model"] == "groq-llama-3.3-70b"
    assert "## Assistant\n\nsecond answer" in (tmp_path / "out.md").read_text()
    assert "Unknown command /nope" in ui.err.getvalue()
    with Store() as store:
        (s,) = store.list()
        assert s.title == "hello" and s.messages == 4  # two turns (no system prompt when the first was sent)


def test_chat_resume_and_bad_profile(monkeypatch, ok):
    script(monkeypatch, ok("a1"), ok("a2"))
    ui = Renderer("plain", out=io.StringIO(), err=io.StringIO())
    lines = iter(["q1", "/exit"])
    s = ChatSession(chat_args(), Config({}), Options(), ui, read=lambda _: next(lines))
    s.loop()
    s.close()
    lines = iter(["/profile missing", "q2", "/exit"])
    s = ChatSession(chat_args(cont=True), Config({}), Options(), ui, read=lambda _: next(lines))
    s.loop()
    s.close()
    assert "No profile named 'missing'" in ui.err.getvalue()
    with Store() as store:
        (only,) = store.list()
        assert [m["content"] for m in store.messages(only.id) if m["role"] == "assistant"] == ["a1", "a2"]


# ---- commands -------------------------------------------------------------------------------------------
def test_config_commands(capsys):
    assert main(["config", "set", "defaults.model", "mistral-small"]) == 0
    assert main(["config", "set", "agent.allow", '["pytest*"]']) == 0
    assert main(["config", "get", "defaults.model"]) == 0
    assert capsys.readouterr().out.strip() == "mistral-small"
    assert main(["config", "get", "agent.max_steps"]) == 0  # a built-in default
    assert capsys.readouterr().out.strip() == "25"
    assert main(["config", "list"]) == 0
    assert capsys.readouterr().out.splitlines() == ['agent.allow = ["pytest*"]', 'defaults.model = "mistral-small"']
    assert main(["config", "unset", "defaults.model"]) == 0
    assert main(["config", "set", "bogus", "1"]) == 1
    assert "Unknown setting" in capsys.readouterr().err
    assert main(["config", "path"]) == 0
    assert capsys.readouterr().out.strip().endswith("config.toml")


def test_history_commands(monkeypatch, ok, tmp_path, capsys):
    script(monkeypatch, ok("an answer"))
    main(["a question"])
    capsys.readouterr()
    assert main(["history"]) == 0
    assert "a question" in capsys.readouterr().out
    assert main(["history", "show", "1"]) == 0
    assert "## User\n\na question" in capsys.readouterr().out
    assert main(["history", "export", "1", "-o", str(tmp_path / "x.md")]) == 0
    assert "an answer" in (tmp_path / "x.md").read_text()
    assert main(["history", "rm", "9"]) == 1
    assert main(["history", "rm", "1"]) == 0
    assert main(["history", "clear"]) == 0


def test_models_command(monkeypatch, capsys):
    rec = Recorder([FakeResponse(200, {"object": "list", "data": [{"id": "auto"},
                                                                 {"id": "groq-llama", "owned_by": "Groq"}]})])
    monkeypatch.setattr(requests, "get", rec)
    assert main(["models"]) == 0
    assert capsys.readouterr().out.splitlines() == ["auto", "groq-llama  (Groq)"]
    assert rec.urls == ["https://gw.test/v1/models"]
    assert rec.calls[0][1]["headers"]["Authorization"] == "Bearer k"


def test_doctor_reports_and_fails_when_gateway_is_down(monkeypatch, capsys):
    monkeypatch.setattr(requests, "get", Recorder([requests.ConnectionError("down")]))
    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "[FAIL] gateway health" in out and "[ok  ] baalebos-ai" in out and "docker (agent sandbox)" in out


@pytest.mark.parametrize("shell, marker", [("bash", "complete -o default"), ("zsh", "compdef"),
                                           ("fish", "complete -c ai")])
def test_completion_scripts(capsys, shell, marker):
    assert main(["completion", shell]) == 0
    out = capsys.readouterr().out
    assert marker in out and "agent" in out
