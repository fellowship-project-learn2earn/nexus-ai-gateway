"""`ai commit`, `ai review`, `ai explain` and `ai test-fix`, against real git repositories and a scripted model."""
import io
import json
import subprocess
import sys

import pytest

from baalebos_ai.cli import dev, main
from baalebos_ai.render import Renderer


class FakeBackend:
    name = "fake"

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests = []
        self.closed = False

    def chat(self, messages):
        self.requests.append(messages)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def stream(self, messages):
        yield from self.chat(messages).split(" ")

    def close(self):
        self.closed = True


@pytest.fixture
def model(monkeypatch):
    holder = {}

    def use(*answers):
        holder["backend"] = FakeBackend(answers)
        monkeypatch.setattr(dev, "make_model", lambda args: (Renderer("plain"), holder["backend"], []))
        return holder["backend"]
    return use


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    for k, v in {"GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "T",
                 "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": str(tmp_path / ".gitconfig"),
                 "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a + b\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "feat: first")
    return tmp_path


# ---- helpers ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw, message", [
    ("Fix the thing", "Fix the thing"),
    ("```\nFix it\n\nBecause.\n```", "Fix it\n\nBecause."),
    ('"Add tests"', "Add tests"),
    ("<think>hmm</think>\nCommit message:\nfeat: add x", "feat: add x"),
])
def test_clean_message(raw, message):
    assert dev.clean_message(raw) == message


def test_parse_findings_sorts_and_normalises():
    text = ('Here you go:\n{"summary": "Risky.", "findings": [{"severity": "low", "file": "b.py", "line": "3", '
            '"title": "nit"}, {"severity": "CRITICAL", "file": "a.py", "line": 9, "title": "sql injection"}, '
            '{"severity": "weird", "file": "c.py", "line": null, "title": "x"}]}')
    review = dev.parse_findings(text)
    assert review["summary"] == "Risky."
    assert [(f["severity"], f["file"], f["line"]) for f in review["findings"]] == [
        ("critical", "a.py", 9), ("low", "b.py", 3), ("low", "c.py", None)]
    assert dev.parse_findings("[]") == {"summary": "", "findings": []}
    assert dev.parse_findings("looks fine to me") is None


def test_literal_pattern_matches_only_itself():
    import fnmatch
    pat = dev._literal("pytest tests/[a]*.py -k 'x?'")
    assert fnmatch.fnmatchcase("pytest tests/[a]*.py -k 'x?'", pat)
    assert not fnmatch.fnmatchcase("pytest tests/a1.py -k 'xy'", pat)
    assert not fnmatch.fnmatchcase("pytest; rm -rf /", dev._literal("pytest"))


# ---- ai commit -------------------------------------------------------------------------------------------
def test_commit_needs_staged_changes(repo, model, capsys):
    model("unused")
    assert main(["commit", "--yes"]) == 2
    assert "Nothing is staged" in capsys.readouterr().err


def test_commit_yes_commits_with_hooks_and_style(repo, model):
    backend = model("```\nfeat: support subtraction\n```")
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n")
    hook = repo / ".git" / "hooks" / "commit-msg"
    hook.write_text("#!/bin/sh\necho hooked >> \"$(git rev-parse --git-dir)/hook.log\"\n")
    hook.chmod(0o755)
    assert main(["commit", "-a", "--yes", "-m", "for the calculator"]) == 0
    assert git(repo, "log", "-1", "--format=%B").strip() == "feat: support subtraction"
    assert (repo / ".git" / "hook.log").read_text() == "hooked\n"
    sent = backend.requests[0][-1]["content"]
    assert "feat: first" in sent and "def sub" in sent and "for the calculator" in sent and "app.py" in sent
    assert backend.closed


def test_commit_print_and_no_terminal(repo, model, capsys):
    model("Add notes")
    (repo / "notes.md").write_text("hi\n")
    git(repo, "add", "notes.md")
    assert main(["commit", "--print"]) == 0
    assert capsys.readouterr().out.strip() == "Add notes"
    assert main(["commit"]) == 2                      # nobody to confirm with
    assert "--yes" in capsys.readouterr().err
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "1"


def test_commit_interactive_regenerate_then_commit(repo, model, monkeypatch):
    model("first try", "Add notes file")
    monkeypatch.setattr(dev, "interactive", lambda: True)
    (repo / "notes.md").write_text("hi\n")
    git(repo, "add", "notes.md")
    answers = iter(["r", "c"])
    assert dev.commit_main([], read=lambda prompt: next(answers)) == 0
    assert git(repo, "log", "-1", "--format=%s").strip() == "Add notes file"


def test_commit_interactive_quit_and_edit(repo, model, monkeypatch):
    model("Add notes")
    monkeypatch.setattr(dev, "interactive", lambda: True)
    (repo / "notes.md").write_text("hi\n")
    git(repo, "add", "notes.md")
    assert dev.commit_main([], read=lambda prompt: "q") == 0
    assert git(repo, "rev-list", "--count", "HEAD").strip() == "1"
    monkeypatch.setenv("GIT_EDITOR", "sed -i 's/Add/Create/'")
    assert dev.commit_main([], read=lambda prompt: "e") == 0
    assert git(repo, "log", "-1", "--format=%s").strip() == "Create notes"


def test_commit_outside_git(tmp_path, monkeypatch, model, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    model("x")
    assert main(["commit"]) == 2
    assert "Not a git repository" in capsys.readouterr().err


# ---- ai review -------------------------------------------------------------------------------------------
FINDINGS = json.dumps({"summary": "Adds division.", "findings": [
    {"severity": "medium", "file": "app.py", "line": 6, "title": "unused import", "detail": "remove it"},
    {"severity": "high", "file": "app.py", "line": 5, "title": "division by zero", "detail": "check b"}]})


def test_review_text_is_sorted_by_severity(repo, model, capsys):
    backend = model(FINDINGS)
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n")
    assert main(["review"]) == 0
    out = capsys.readouterr().out
    assert out.index("HIGH     app.py:5  division by zero") < out.index("MEDIUM   app.py:6  unused import")
    assert "def div" in backend.requests[0][-1]["content"]


def test_review_json_and_fail_on(repo, model, capsys):
    model(FINDINGS)
    (repo / "app.py").write_text("changed\n")
    assert main(["review", "--json", "--fail-on", "high"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["reviewed"] == "uncommitted changes" and data["findings"][0]["severity"] == "high"
    assert main(["review", "--fail-on", "critical"]) == 0


def test_review_ranges(repo, model, capsys):
    backend = model('{"summary": "", "findings": []}')
    assert main(["review"]) == 0
    assert "Nothing to review" in capsys.readouterr().err and backend.requests == []
    git(repo, "checkout", "-q", "-b", "topic")
    (repo / "new.py").write_text("x = 1\n")
    git(repo, "add", "new.py")
    assert main(["review", "--staged"]) == 0
    git(repo, "commit", "-q", "-m", "add new")
    assert main(["review", "--base", "main"]) == 0
    assert "No problems found." in capsys.readouterr().out
    assert "new.py" in backend.requests[-1][-1]["content"]
    assert main(["review", "nope..HEAD"]) == 2


def test_review_unparseable_answer(repo, model, capsys):
    model("It looks fine overall.")
    (repo / "app.py").write_text("changed\n")
    assert main(["review"]) == 0
    assert "It looks fine overall." in capsys.readouterr().out
    assert main(["review", "--json"]) == 1


# ---- ai explain ------------------------------------------------------------------------------------------
def test_explain_path_range_and_symbol(repo, model, capsys):
    backend = model("It adds numbers.")
    (repo / "lib.py").write_text("\n".join(f"x{i} = {i}" for i in range(100)) + "\n\nclass Store:\n"
                                 "    def trim(self):\n        pass\n")
    assert main(["explain", "app.py:1-2", "--no-stream"]) == 0
    assert "It adds numbers." in capsys.readouterr().out
    assert "    1  def add(a, b):" in backend.requests[-1][-1]["content"]
    assert main(["explain", "Store.trim", "-q", "what does it do?"]) == 0
    sent = backend.requests[-1][-1]["content"]
    assert "lib.py:103" in sent and "def trim" in sent and "what does it do?" in sent
    assert "x10 = 10" not in sent        # only ±40 lines around the definition
    assert main(["explain", "no_such_symbol"]) == 2


def test_explain_piped_error(repo, model, monkeypatch):
    backend = model("Missing module.")
    monkeypatch.setattr("sys.stdin", io.StringIO("ModuleNotFoundError: No module named 'foo'"))
    assert main(["explain", "--no-stream"]) == 0
    assert "No module named 'foo'" in backend.requests[0][-1]["content"]


def test_explain_needs_something(repo, model):
    model("x")
    assert main(["explain"]) == 2


def test_find_symbol_outside_git(tmp_path):
    (tmp_path / "m.js").write_text("const helper = (x) => x\nfunction other() {}\n")
    assert dev.find_symbol("helper", tmp_path) == [("m.js", 1)]
    assert dev.find_symbol("other", tmp_path) == [("m.js", 2)]


# ---- ai test-fix -----------------------------------------------------------------------------------------
def test_detect_test_command(tmp_path):
    assert dev.detect_test_command(tmp_path) is None
    (tmp_path / "go.mod").write_text("module x\n")
    assert dev.detect_test_command(tmp_path) == ["go", "test", "./..."]
    (tmp_path / "package.json").write_text('{"scripts": {"test": "jest"}}')
    assert dev.detect_test_command(tmp_path) == ["npm", "test", "--silent"]


def test_test_fix_passing_tests_need_no_agent(repo):
    def agent(argv):
        raise AssertionError("the agent should not run")
    assert dev.testfix_main(["--", sys.executable, "-c", "pass"], run_agent=agent) == 0


def test_test_fix_runs_agent_then_verifies(repo):
    check = [sys.executable, "-c", "import app, sys; sys.exit(0 if app.add(2, 2) == 4 else 1)"]
    (repo / "app.py").write_text("def add(a, b):\n    return a - b\n")
    calls = []

    def agent(argv):
        calls.append(argv)
        (repo / "app.py").write_text("def add(a, b):\n    return int(a + b)\n")  # new size: no stale .pyc
        return 0
    assert dev.testfix_main(["--sandbox", "--yes", "-p", "groq", "--", *check], run_agent=agent) == 0
    (argv,) = calls
    assert argv[:2] == ["--allow", dev._literal(" ".join(__import__("shlex").quote(c) for c in check))]
    assert "--sandbox" in argv and "--yes" in argv and argv[argv.index("-p") + 1] == "groq"
    assert argv[-2] == "--" and "fails (exit code 1)" in argv[-1]


def test_test_fix_reports_when_still_failing(repo, capsys):
    assert dev.testfix_main(["--", sys.executable, "-c", "raise SystemExit(3)"], run_agent=lambda a: 0) == 1
    assert "still fails (exit 3)" in capsys.readouterr().err
    assert dev.testfix_main(["--", "definitely-not-a-command-xyz"], run_agent=lambda a: 0) == 1


def test_agent_allow_flag_reaches_permissions():
    from baalebos_ai.cli.agent import build_parser
    args = build_parser().parse_args(["--allow", "pytest*", "--allow", "ruff check", "task"])
    assert args.allow == ["pytest*", "ruff check"]
