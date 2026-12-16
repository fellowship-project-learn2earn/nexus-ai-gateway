"""config.toml handling, @file context, git context, sessions and the renderer."""
import io
import os
import stat
import subprocess

import pytest

from baalebos_ai import BaalebosConfigError
from baalebos_ai.config import AGENT_DEFAULTS, DEFAULTS, Config, dumps, load, parse_value
from baalebos_ai.context import (
    MAX_FILE_CHARS,
    MAX_TOTAL_CHARS,
    Context,
    expand_references,
    git_diff,
    git_root,
    project_instructions,
    repo_tree,
)
from baalebos_ai.render import Renderer, use_rich
from baalebos_ai.sessions import Store, data_dir, trim_messages


# ---- config ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw, value", [
    ("true", True), ("3", 3), ("0.2", 0.2), ('["a", "b"]', ["a", "b"]), ('"quoted"', "quoted"),
    ("plain words", "plain words"), ("groq-llama", "groq-llama"),
])
def test_parse_value(raw, value):
    assert parse_value(raw) == value


def test_missing_file_is_an_empty_config(tmp_path):
    cfg = load(tmp_path / "nope.toml")
    assert cfg.data == {}
    assert cfg.default("model") == DEFAULTS["model"]
    assert cfg.agent("max_steps") == AGENT_DEFAULTS["max_steps"]


def test_invalid_toml_raises_a_helpful_error(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[defaults\nmodel = ")
    with pytest.raises(BaalebosConfigError, match="not valid TOML"):
        load(path)


def test_set_save_load_round_trip_and_mode(tmp_path):
    path = tmp_path / "cfg" / "config.toml"
    cfg = Config({}, path)
    cfg.set("defaults.model", "groq-llama-3.3-70b")
    cfg.set("defaults.stream", False)
    cfg.set("agent.allow", ["pytest*", "ruff *"])
    cfg.set("profiles.local.base_url", "http://localhost:11434/v1")
    cfg.set("profiles.local.temperature", 0.1)
    cfg.set("mcp.servers.fs.command", ["npx", "-y", "server-filesystem", "."])
    cfg.set("mcp.servers.fs.env", {"TOKEN_ENV": "x", "weird key": "y"})
    cfg.save()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    again = load(path)
    assert again.data == cfg.data
    assert again.profile("local")["temperature"] == 0.1
    assert again.mcp_servers()["fs"]["env"] == {"TOKEN_ENV": "x", "weird key": "y"}
    assert ("defaults.model", "groq-llama-3.3-70b") in list(again.items())


def test_dumps_quotes_awkward_strings():
    text = dumps({"defaults": {"system": 'say "hi"\nthen \\ stop'}})
    cfg_text = text.split("=", 1)[1].strip()
    assert parse_value(cfg_text) == 'say "hi"\nthen \\ stop'


@pytest.mark.parametrize("key", ["model", "defaults.nope", "profiles.a b.model", "profiles.x.secret", "agent"])
def test_set_rejects_unknown_paths(key):
    with pytest.raises(BaalebosConfigError, match="Unknown setting"):
        Config({}).set(key, "x")


def test_unset_prunes_empty_tables():
    cfg = Config({})
    cfg.set("profiles.fast.model", "m")
    assert cfg.unset("profiles.fast.model") is True
    assert cfg.data == {}
    assert cfg.unset("profiles.fast.model") is False


def test_unknown_profile_names_the_known_ones():
    cfg = Config({"profiles": {"fast": {}, "local": {}}})
    with pytest.raises(BaalebosConfigError, match="fast, local"):
        cfg.profile("missing")


# ---- context --------------------------------------------------------------------------------------------
def test_at_file_attaches_and_keeps_prompt(tmp_path):
    (tmp_path / "a.py").write_text("print('a')\n")
    ctx = Context()
    out = expand_references("explain @a.py please, mail me at x@y.com", ctx, tmp_path)
    assert out.startswith("explain @a.py")
    assert [a.label for a in ctx.attachments] == ["a.py"]
    assert "print('a')" in ctx.render()
    assert ctx.warnings == []


def test_line_ranges_and_quoted_paths(tmp_path):
    (tmp_path / "with space.txt").write_text("\n".join(f"line {i}" for i in range(1, 11)))
    ctx = Context()
    expand_references('see @"with space.txt" and @"with space.txt:3-4"', ctx, tmp_path)
    assert ctx.attachments[0].label == "with space.txt"
    ranged = ctx.attachments[1]
    assert ranged.label == "with space.txt:3-4"
    assert "line 3" in ranged.text and "line 4" in ranged.text and "line 5" not in ranged.text


def test_globs_directories_binaries_and_missing(tmp_path):
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "one.py").write_text("1")
    (tmp_path / "src" / "pkg" / "two.py").write_text("2")
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02")
    ctx = Context()
    expand_references("@src/**/*.py @src @blob.bin @missing.txt @someone", ctx, tmp_path)
    labels = [a.label for a in ctx.attachments]
    assert labels[:2] == ["src/one.py", "src/pkg/two.py"]
    assert "src/" in labels
    assert any("binary" in w for w in ctx.warnings)
    assert any("@missing.txt: no such file" in w for w in ctx.warnings)
    assert not any("someone" in w for w in ctx.warnings)  # a bare @word is not a path


def test_size_caps_are_visible():
    ctx = Context()
    ctx.add("big", "x" * (MAX_FILE_CHARS + 10))
    assert ctx.attachments[0].truncated
    assert "truncated" in ctx.render()
    ctx.add("big2", "y" * MAX_FILE_CHARS)
    ctx.add("big3", "z" * MAX_FILE_CHARS)
    assert sum(len(a.text) for a in ctx.attachments) == MAX_TOTAL_CHARS
    ctx.add("one-more", "w")
    assert any("total attachment limit" in w for w in ctx.warnings)


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    (tmp_path / "app.py").write_text("x = 1\n")
    (tmp_path / "AGENTS.md").write_text("Use tabs.")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def test_git_diff_tree_and_project_file(repo):
    (repo / "app.py").write_text("x = 2\n")
    assert git_root(repo) == repo.resolve()
    assert git_diff("staged", repo) == ""
    assert "+x = 2" in git_diff("all", repo)
    _git(repo, "add", "app.py")
    assert "+x = 2" in git_diff("staged", repo)
    assert repo_tree(repo).splitlines() == ["AGENTS.md", "app.py"]
    (repo / "sub").mkdir()
    path, text = project_instructions(repo / "sub")
    assert path.name == "AGENTS.md" and text == "Use tabs."


def test_outside_git(tmp_path):
    (tmp_path / "f.txt").write_text("")
    assert git_diff("staged", tmp_path) is None
    assert "f.txt" in repo_tree(tmp_path)


# ---- sessions -------------------------------------------------------------------------------------------
def test_store_round_trip(tmp_path):
    with Store(tmp_path / "h.db") as store:
        sid = store.create("chat", cwd="/w", model="m")
        store.append(sid, {"role": "system", "content": "s"}, {"role": "user", "content": "How do I list files?"},
                     {"role": "assistant", "content": "ls"})
        assert store.get(sid).title == "How do I list files?"
        assert [m["role"] for m in store.messages(sid)] == ["system", "user", "assistant"]
        other = store.create("agent")
        assert store.latest("chat").id == sid
        assert store.latest().id == other
        assert [s.id for s in store.list(kind="agent")] == [other]
        store.rename(sid, "listing")
        assert store.get(sid).title == "listing"
        assert store.delete(sid) and store.get(sid) is None
        assert store.clear() == 1
    assert stat.S_IMODE(os.stat(tmp_path / "h.db").st_mode) == 0o600


def test_data_dir_follows_env(monkeypatch, tmp_path):
    monkeypatch.setenv("BAALEBOS_DATA_DIR", str(tmp_path / "d"))
    assert data_dir() == tmp_path / "d"


def test_trim_keeps_system_newest_and_drops_orphan_tool_results():
    msgs = [{"role": "system", "content": "S"}]
    msgs += [{"role": "user", "content": "u" * 50}, {"role": "assistant", "content": "a" * 50}]
    msgs += [{"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
             {"role": "tool", "content": "t" * 50, "tool_call_id": "1"},
             {"role": "user", "content": "last"}]
    kept = trim_messages(msgs, max_chars=60)
    assert kept[0]["role"] == "system" and kept[-1]["content"] == "last"
    assert all(m["role"] != "tool" for m in kept[:2])
    assert trim_messages(msgs, max_chars=10)[-1]["content"] == "last"  # the newest message always survives
    assert trim_messages(msgs) == msgs


# ---- rendering ------------------------------------------------------------------------------------------
class TTY(io.StringIO):
    def isatty(self):
        return True


def test_plain_when_piped_or_no_color(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert use_rich("auto", io.StringIO()) is False
    assert use_rich("plain", TTY()) is False
    monkeypatch.setenv("NO_COLOR", "1")
    assert use_rich("auto", TTY()) is False


def test_plain_renderer_streams_text_without_ansi():
    out, err = io.StringIO(), io.StringIO()
    ui = Renderer("auto", out=out, err=err)
    assert ui.stream(iter(["**he", "llo**"])) == "**hello**"
    ui.warn("careful")
    assert out.getvalue() == "\n**hello**\n\n"  # same spacing as 1.2
    assert "careful" in err.getvalue() and "\x1b[" not in out.getvalue() + err.getvalue()
