"""The coding agent: tools and their confinement, permissions, the loop (native and JSON protocols, budgets,
provider pinning, compaction, interrupts), the sandbox command line, MCP and profile backends."""
import io
import json
import os
import sys
from pathlib import Path

import pytest
import requests
from conftest import FakeResponse

from baalebos_ai import BaalebosConfigError, BaalebosRateLimitError, BaalebosRequestError
from baalebos_ai.agent import Agent, DockerSandbox, HostRunner, Permissions, Toolbox, Workspace, pick_image
from baalebos_ai.agent.loop import _compact, strip_private
from baalebos_ai.agent.sandbox import CommandResult, make_runner, truncate_output
from baalebos_ai.config import Config
from baalebos_ai.mcp import MCPError, MCPManager, MCPServer
from baalebos_ai.profiles import Backend, DirectBackend, FallbackBackend, GatewayBackend, Options, build_backend
from baalebos_ai.render import Renderer

FIXTURE = str(Path(__file__).parent / "fixtures" / "mcp_echo_server.py")


def ui():
    return Renderer("plain", out=io.StringIO(), err=io.StringIO())


class Answers:
    """Scripted answers for permission prompts; records the questions."""

    def __init__(self, *answers):
        self.answers, self.questions = list(answers), []

    def __call__(self, question):
        self.questions.append(question)
        return self.answers.pop(0) if self.answers else "n"


class FakeRunner:
    sandboxed = False
    description = "fake"

    def __init__(self):
        self.commands = []

    def run(self, command, timeout):
        self.commands.append((command, timeout))
        return CommandResult(0, f"ran {command}")


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "README.md").write_text("# demo\n")
    (tmp_path / "secret.txt").write_text("TOP SECRET")
    return root


def toolbox(root, *answers, allow=(), auto=False, providers=None):
    perms = Permissions(ui(), Answers(*answers) if answers else None, allow=allow, auto=auto)
    return Toolbox(Workspace(root), FakeRunner(), perms, providers=providers)


# ---- workspace and tools --------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["../secret.txt", "/etc/passwd", "src/../../secret.txt", "link/secret.txt"])
def test_paths_outside_the_project_are_refused(project, path):
    os.symlink(project.parent, project / "link")
    tb = toolbox(project)
    out = tb.call("read_file", {"path": path})
    assert out.startswith("error:") and "outside the project" in out
    assert "TOP SECRET" not in out


def test_search_does_not_follow_symlinks_out(project):
    os.symlink(project.parent / "secret.txt", project / "escape.txt")
    tb = toolbox(project)
    assert "TOP SECRET" not in tb.call("grep", {"pattern": "SECRET"})
    assert "escape.txt" not in tb.call("glob", {"pattern": "*.txt"})


def test_read_list_glob_grep(project):
    tb = toolbox(project)
    assert "     2      return a - b" in tb.call("read_file", {"path": "src/app.py"})
    assert tb.call("read_file", {"path": "src/app.py", "start_line": 2, "end_line": 2}).count("\n") == 0
    assert tb.call("list_dir", {}).splitlines() == ["src/", "README.md"]
    assert tb.call("glob", {"pattern": "**/*.py"}) == "src/app.py"
    assert tb.call("grep", {"pattern": "RETURN", "ignore_case": True}) == "src/app.py:2: return a - b"
    assert tb.call("grep", {"pattern": "("}).startswith("error: invalid regular expression")
    assert tb.call("glob", {"pattern": "../*"}).startswith("error:")


def test_bad_calls_come_back_as_text(project):
    tb = toolbox(project)
    assert tb.call("nope", {}).startswith("error: unknown tool 'nope'")
    assert "not valid JSON" in tb.call("read_file", "{oops")
    assert tb.call("read_file", {"wrong": 1}).startswith("error: bad arguments")
    assert tb.call("read_file", {"path": "missing.py"}) == "error: missing.py is not a file"


def test_edit_needs_approval_and_a_unique_match(project):
    tb = toolbox(project, "n", "y")
    edit = {"path": "src/app.py", "old_text": "a - b", "new_text": "a + b"}
    assert tb.call("edit_file", edit).startswith("denied")
    assert "a - b" in (project / "src" / "app.py").read_text()
    assert tb.call("edit_file", edit) == "edited src/app.py (+0 lines)"
    assert "a + b" in (project / "src" / "app.py").read_text()
    assert tb.activity.edited == {"src/app.py": 0} and tb.activity.denied == ["edited src/app.py"]
    assert "appears 2 times" in tb.call("edit_file", {"path": "src/app.py", "old_text": "b", "new_text": "x"})
    assert "was not found" in tb.call("edit_file", {"path": "src/app.py", "old_text": "zzz", "new_text": "x"})


def test_always_and_auto_approve_edits(project):
    tb = toolbox(project, "a")
    assert tb.call("write_file", {"path": "new/one.txt", "content": "1\n"}) == "created new/one.txt (+1 lines)"
    assert tb.call("write_file", {"path": "new/two.txt", "content": "2\n"}).startswith("created")
    assert len(tb.permissions.ask.questions) == 1
    assert toolbox(project, auto=True).call("write_file", {"path": "x.txt", "content": ""}) == "x.txt: no change"


def test_without_a_terminal_everything_is_refused(project):
    tb = toolbox(project)  # ask=None
    assert tb.call("write_file", {"path": "x.txt", "content": "x"}).startswith("denied")
    assert tb.call("run_command", {"command": "ls"}).startswith("denied")
    assert tb.runner.commands == []


def test_commands_allowlist_always_and_timeouts(project):
    tb = toolbox(project, "a", "n", allow=["pytest*"])
    assert tb.call("run_command", {"command": "pytest -q"}) == "exit code 0\nran pytest -q"
    assert tb.call("run_command", {"command": "make", "timeout": 9999}).endswith("ran make")
    assert tb.call("run_command", {"command": "make"}).endswith("ran make")  # "always" for that command
    assert tb.call("run_command", {"command": "rm -rf build"}).startswith("denied")
    assert tb.runner.commands == [("pytest -q", 120), ("make", 600), ("make", 120)]
    assert tb.activity.commands == ["pytest -q", "make", "make"]


def test_host_runner_and_output_truncation(tmp_path):
    result = HostRunner(tmp_path).run("echo hi; exit 3", 10)
    assert (result.code, result.output) == (3, "hi\n")
    slow = HostRunner(tmp_path).run("sleep 5", 1)
    assert slow.timed_out and slow.render().startswith("[timed out]")
    text = "a" * 10_000 + "b" * 10_000
    cut = truncate_output(text, 1000)
    assert cut.startswith("a" * 500) and cut.endswith("b" * 500) and "omitted" in cut


# ---- sandbox --------------------------------------------------------------------------------------------
def test_sandbox_command_line_is_hardened(tmp_path):
    box = DockerSandbox(tmp_path, "python:3.12-slim")
    args = box.run_args()
    joined = " ".join(args)
    for flag in ("--network none", "--cap-drop ALL", "--security-opt no-new-privileges", "--pids-limit 256",
                 "--memory 2g", "--cpus 2", f"-v {tmp_path}:/workspace", "-w /workspace", "--rm"):
        assert flag in joined
    assert args[-3:] == ["python:3.12-slim", "sleep", "infinity"]
    if hasattr(os, "getuid"):
        assert f"--user {os.getuid()}:{os.getgid()}" in joined
    assert "--network bridge" in " ".join(DockerSandbox(tmp_path, "img", network=True).run_args())
    ex = box.exec_args("pytest -q", 30)
    assert ex[:5] == ["docker", "exec", "-w", "/workspace", box.name] and ex[-1] == "pytest -q"
    assert "timeout -s KILL 30" in ex[-2]


@pytest.mark.parametrize("files, image", [
    (["pyproject.toml"], "python:3.12-slim"), (["package.json"], "node:22-slim"), (["go.mod"], "golang:1.23"),
    (["Cargo.toml"], "rust:1-slim"), (["pom.xml"], "eclipse-temurin:21-jdk"), ([], "debian:bookworm-slim"),
])
def test_pick_image(tmp_path, files, image):
    for f in files:
        (tmp_path / f).write_text("")
    assert pick_image(tmp_path) == image


def test_make_runner_without_docker(monkeypatch, tmp_path):
    monkeypatch.setattr("baalebos_ai.agent.sandbox.docker_status", lambda: (False, "not installed"))
    assert isinstance(make_runner(tmp_path, "auto", None, False), HostRunner)
    assert isinstance(make_runner(tmp_path, "off", None, False), HostRunner)
    with pytest.raises(RuntimeError, match="needs Docker"):
        make_runner(tmp_path, "docker", None, False)
    monkeypatch.setattr("baalebos_ai.agent.sandbox.docker_status", lambda: (True, "server 27"))
    runner = make_runner(tmp_path, "auto", None, True)
    assert isinstance(runner, DockerSandbox) and runner.network and runner.image == "debian:bookworm-slim"


# ---- the loop -------------------------------------------------------------------------------------------
def reply(content=None, calls=None, model="groq-llama-3.3-70b", tokens=10):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = [{"id": f"call_{i}", "type": "function",
                                  "function": {"name": name, "arguments": json.dumps(args)}}
                                 for i, (name, args) in enumerate(calls)]
    return {"model": model, "choices": [{"message": message}], "usage": {"total_tokens": tokens}}


class Scripted(GatewayBackend):
    """A gateway backend whose completions come from a script; records every request."""

    def __init__(self, *script, chat_script=()):
        self.name = "gateway"
        self.script, self.chat_script = list(script), list(chat_script)
        self.requests, self.chats = [], []

    def complete(self, messages, **options):
        self.requests.append((json.loads(json.dumps(messages)), options))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def chat(self, messages):
        self.chats.append(messages)
        item = self.chat_script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        pass


def test_native_loop_edits_verifies_and_pins_the_provider(project):
    backend = Scripted(
        reply(calls=[("read_file", {"path": "src/app.py"})]),
        reply("Fixing the operator.", calls=[("edit_file", {"path": "src/app.py", "old_text": "a - b",
                                                            "new_text": "a + b"}),
                                             ("run_command", {"command": "pytest -q"})]),
        reply("Fixed `add` and the tests pass."),
    )
    tb = toolbox(project, "y", allow=["pytest*"])
    steps = []
    result = Agent(backend, tb, on_step=lambda kind, text: steps.append(kind)).run("fix add()")
    assert result.final == "Fixed `add` and the tests pass."
    assert (result.steps, result.requests, result.tokens, result.stopped) == (3, 3, 30, "")
    assert "a + b" in (project / "src" / "app.py").read_text()
    first, second = backend.requests[0][1], backend.requests[1][1]
    assert "model" not in first and second["model"] == "groq-llama-3.3-70b"  # pinned after the first answer
    assert {t["function"]["name"] for t in first["tools"]} >= {"read_file", "edit_file", "run_command"}
    roles = [m["role"] for m in backend.requests[2][0]]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "tool", "tool"]
    assert steps.count("tool") == 3 and "thought" in steps


def test_pinned_provider_is_released_on_429(project):
    backend = Scripted(reply(calls=[("list_dir", {})]), BaalebosRateLimitError("slow down", 429),
                       reply("done", model="other"))
    result = Agent(backend, toolbox(project)).run("look around")
    assert result.final == "done"
    assert backend.requests[1][1]["model"] == "groq-llama-3.3-70b" and "model" not in backend.requests[2][1]


def test_falls_back_to_the_json_protocol(project):
    backend = Scripted(BaalebosRequestError("no tools", 400, code="unsupported_feature"), chat_script=[
        'Sure! {"tool": "read_file", "arguments": {"path": "README.md"}}',
        "not json at all {",
        '{"final": "It is a demo project."}',
    ])
    result = Agent(backend, toolbox(project)).run("what is this?")
    assert result.final == "It is a demo project." and result.protocol == "json"
    system = backend.chats[0][0]["content"]
    assert "reply with exactly ONE JSON object" in system and "read_file" in system
    assert "Result of read_file:\n     1  # demo" in backend.chats[1][-1]["content"]
    assert "Reply with one JSON object" in backend.chats[2][-1]["content"]
    assert all(m["role"] in ("system", "user", "assistant") for m in backend.chats[-1])


def test_legacy_only_gateway_also_uses_json(project):
    backend = Scripted(BaalebosConfigError("needs /v1"), chat_script=["A plain answer."])
    result = Agent(backend, toolbox(project)).run("hi")
    assert (result.final, result.protocol) == ("A plain answer.", "json")


def test_other_request_errors_propagate(project):
    backend = Scripted(BaalebosRequestError("bad", 400, code="invalid_request"))
    with pytest.raises(BaalebosRequestError):
        Agent(backend, toolbox(project)).run("hi")


@pytest.mark.parametrize("limits, reason", [
    ({"max_steps": 2}, "max_steps"), ({"max_requests": 1}, "max_requests"), ({"max_tokens": 15}, "max_tokens"),
])
def test_budgets_stop_the_run(project, limits, reason):
    backend = Scripted(*[reply(calls=[("list_dir", {})]) for _ in range(5)])
    saved = []
    result = Agent(backend, toolbox(project), on_messages=lambda m: saved.append(len(m)), **limits).run("loop")
    assert result.stopped == reason and result.final == ""
    assert saved  # the transcript is saved even when a budget stops the run


def test_interrupt_closes_open_calls_and_can_continue(project):
    class Interrupting(FakeRunner):
        def run(self, command, timeout):
            raise KeyboardInterrupt

    backend = Scripted(reply(calls=[("run_command", {"command": "make"}), ("list_dir", {})]), reply("stopped."))
    tb = Toolbox(Workspace(project), Interrupting(), Permissions(ui(), None, auto=True))
    result = Agent(backend, tb, confirm_continue=lambda: True).run("build")
    assert result.final == "stopped."
    sent = backend.requests[1][0]
    assert [m.get("tool_call_id") for m in sent if m["role"] == "tool"] == ["call_0", "call_1"]
    assert all(m["content"] == "interrupted by the user" for m in sent if m["role"] == "tool")

    backend = Scripted(reply(calls=[("run_command", {"command": "make"})]))
    tb = Toolbox(Workspace(project), Interrupting(), Permissions(ui(), None, auto=True))
    assert Agent(backend, tb).run("build").stopped == "interrupted"


def test_compaction_shortens_old_results_and_is_not_sent():
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
    for i in range(6):
        messages.append({"role": "assistant", "content": None, "tool_calls": [{"id": str(i)}]})
        messages.append({"role": "tool", "tool_call_id": str(i), "content": "x" * 1000})
    _compact(messages)
    tool = [m for m in messages if m["role"] == "tool"]
    assert [m.get("_compacted", False) for m in tool] == [True, True, False, False, False, False]
    assert "compacted" in tool[0]["content"] and len(tool[0]["content"]) < 500
    assert all("_compacted" not in m for m in strip_private(messages))


def test_history_is_continued_without_its_system_prompt(project):
    backend = Scripted(reply("ok"))
    history = [{"role": "system", "content": "old"}, {"role": "user", "content": "before"},
               {"role": "assistant", "content": "earlier answer"}]
    Agent(backend, toolbox(project)).run("next", history=history)
    sent = backend.requests[0][0]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[0]["content"] != "old"


# ---- MCP ------------------------------------------------------------------------------------------------
@pytest.fixture
def mcp():
    manager = MCPManager({"echo": {"command": [sys.executable, FIXTURE], "timeout": 2},
                          "broken": {"command": ["definitely-not-a-command-xyz"]},
                          "bad": {"command": "not a list"}})
    manager.start()
    yield manager
    manager.stop()


def test_mcp_tools_are_listed_and_callable(mcp):
    assert set(mcp.errors) == {"broken", "bad"}
    names = [s["function"]["name"] for s in mcp.specs()]
    assert names == ["mcp__echo__echo", "mcp__echo__fail", "mcp__echo__slow", "mcp__echo__data"]  # both pages
    assert mcp.specs()[0]["function"]["parameters"]["required"] == ["text"]
    yes = Permissions(ui(), Answers("y", "n"))
    assert mcp.call("mcp__echo__echo", {"text": "hi"}, yes) == "echo: hi"
    assert mcp.call("mcp__echo__echo", {"text": "hi"}, yes).startswith("denied")
    auto = Permissions(ui(), None, auto=True)
    assert mcp.call("mcp__echo__fail", {}, auto) == "error: boom"
    assert mcp.call("mcp__echo__data", {}, auto) == '{"n": 1}'
    with pytest.raises(MCPError, match="did not answer tools/call within 2s"):
        mcp.call("mcp__echo__slow", {}, auto)


def test_mcp_tools_reach_the_agent_through_the_toolbox(project, mcp):
    tb = toolbox(project, "y", "y", providers=[mcp])
    assert "mcp__echo__echo" in tb.names()
    assert tb.call("mcp__echo__echo", {"text": "via toolbox"}) == "echo: via toolbox"
    assert tb.call("mcp__echo__slow", {}).startswith("error: mcp server 'echo' did not answer")


def test_trusted_server_and_stopped_server(tmp_path):
    server = MCPServer("echo", [sys.executable, FIXTURE], trust=True, timeout=5)
    server.start()
    assert server.server_info["name"] == "echo"
    server.stop()
    with pytest.raises(MCPError, match="not running"):
        server.call("echo", {"text": "x"})


# ---- profiles -------------------------------------------------------------------------------------------
class Down(Backend):
    def __init__(self, name, exc):
        self.name, self.exc = name, exc

    def stream(self, messages):
        raise self.exc
        yield  # pragma: no cover

    def chat(self, messages):
        raise self.exc

    def complete(self, messages, **options):
        raise self.exc


class Up(Backend):
    def __init__(self, name):
        self.name = name

    def stream(self, messages):
        yield "fine"

    def chat(self, messages):
        return "fine"

    def complete(self, messages, **options):
        return reply("fine")


def test_fallback_switches_on_rate_limit_only():
    switches = []
    fb = FallbackBackend([Down("gateway", BaalebosRateLimitError("quota", 429)), Up("mine")],
                         on_switch=lambda a, b, exc: switches.append((a.name, b.name)))
    assert fb.chat([]) == "fine" and list(fb.stream([])) == ["fine"]
    assert fb.complete([])["choices"][0]["message"]["content"] == "fine"
    assert switches == [("gateway", "mine")] * 3 and fb.name == "mine"
    with pytest.raises(BaalebosRequestError):
        FallbackBackend([Down("a", BaalebosRequestError("bad", 400)), Up("b")]).chat([])
    with pytest.raises(BaalebosRateLimitError):
        FallbackBackend([Down("a", BaalebosRateLimitError("q", 429))]).chat([])


def test_build_backend_follows_the_chain_and_detects_loops():
    cfg = Config({"profiles": {
        "mine": {"base_url": "https://api.example.com/v1", "model": "m", "api_key_env": "MY_KEY",
                 "fallback": "gateway"},
        "fast": {"model": "groq-llama-3.3-70b"},
        "a": {"fallback": "b"}, "b": {"fallback": "a"},
    }})
    opts = Options()
    chain = build_backend(cfg, opts, "mine")
    assert isinstance(chain, FallbackBackend)
    assert [type(b).__name__ for b in chain.backends] == ["DirectBackend", "GatewayBackend"]
    assert isinstance(build_backend(cfg, opts, "fast"), GatewayBackend)
    assert isinstance(build_backend(cfg, opts, None), GatewayBackend)
    with pytest.raises(BaalebosConfigError, match="loop"):
        build_backend(cfg, opts, "a")
    with pytest.raises(BaalebosConfigError, match="No profile named"):
        build_backend(cfg, opts, "nope")


def test_direct_backend_sends_the_env_key(monkeypatch):
    sent = {}

    def post(self, url, json=None, headers=None, timeout=None, stream=False):
        sent.update(url=url, json=json, headers=headers)
        return FakeResponse(200, reply("direct answer", model="m"))

    monkeypatch.setattr(requests.Session, "post", post)
    backend = DirectBackend("mine", "https://api.example.com/v1/", "m", "MY_KEY", temperature=0.3)
    with pytest.raises(BaalebosConfigError, match=r"\$MY_KEY"):
        backend.chat([{"role": "user", "content": "hi"}])
    monkeypatch.setenv("MY_KEY", "sk-test")
    assert backend.chat([{"role": "user", "content": "hi"}]) == "direct answer"
    assert sent["url"] == "https://api.example.com/v1/chat/completions"
    assert sent["headers"]["Authorization"] == "Bearer sk-test"
    assert sent["json"]["model"] == "m" and sent["json"]["temperature"] == 0.3
    backend.complete([], tools=[{"type": "function"}], model="auto", models=["x"])
    assert "models" not in sent["json"] and sent["json"]["model"] == "m" and sent["json"]["tools"]
    with pytest.raises(BaalebosConfigError, match="needs a model"):
        DirectBackend("x", "https://h/v1", "")


# ---- `ai agent` ------------------------------------------------------------------------------------------
from baalebos_ai.cli import main as ai_main  # noqa: E402
from baalebos_ai.sessions import Store  # noqa: E402


@pytest.fixture
def no_docker(monkeypatch):
    monkeypatch.setattr("baalebos_ai.agent.sandbox.docker_status", lambda: (False, "not installed"))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))


def use_backend(monkeypatch, backend):
    monkeypatch.setattr("baalebos_ai.cli.agent.backend_for", lambda *a, **k: backend)


def test_agent_refuses_home_and_unsafe_yes(monkeypatch, project, no_docker, capsys):
    monkeypatch.setenv("HOME", str(project))
    assert ai_main(["agent", "--root", str(project), "do it"]) == 2
    assert "Refusing to work on" in capsys.readouterr().err
    sub = project / "src"
    assert ai_main(["agent", "--root", str(sub), "--yes", "do it"]) == 2
    assert "--yes approves everything" in capsys.readouterr().err
    assert ai_main(["agent", "--root", str(sub), "--sandbox", "do it"]) == 1
    assert "needs Docker" in capsys.readouterr().err
    assert ai_main(["agent"]) == 2


def test_agent_run_is_saved_and_can_be_resumed(monkeypatch, project, no_docker, capsys):
    backend = Scripted(reply(calls=[("read_file", {"path": "src/app.py"})]), reply("It subtracts."))
    use_backend(monkeypatch, backend)
    assert ai_main(["agent", "--root", str(project), "what does add do?"]) == 0
    out, err = capsys.readouterr()
    assert "It subtracts." in out
    assert "No sandbox" in err and "Not a terminal" in err and "→ read_file" in err and "2 steps" in err
    with Store() as store:
        (session,) = store.list(kind="agent")
        saved = store.messages(session.id)
    assert [m["role"] for m in saved] == ["user", "assistant", "tool", "assistant"]

    backend = Scripted(reply("Still subtracts."))
    use_backend(monkeypatch, backend)
    assert ai_main(["agent", "--root", str(project), "--resume", str(session.id), "and now?"]) == 0
    sent = backend.requests[0][0]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool", "assistant", "user"]
    with Store() as store:
        assert len(store.messages(session.id)) == 6
    assert ai_main(["agent", "--root", str(project), "--resume", "99", "x"]) == 1


def test_agent_edits_are_refused_without_a_terminal_and_budget_stop_exits_1(monkeypatch, project, no_docker,
                                                                             capsys):
    edit = ("edit_file", {"path": "src/app.py", "old_text": "a - b", "new_text": "a + b"})
    use_backend(monkeypatch, Scripted(*[reply(calls=[edit]) for _ in range(3)]))
    assert ai_main(["agent", "--root", str(project), "--max-steps", "2", "--no-history", "fix"]) == 1
    err = capsys.readouterr().err
    assert "a - b" in (project / "src" / "app.py").read_text()
    assert "--max-steps (2)" in err and "Not approved: edited src/app.py" in err


def test_ai_mcp_add_list_test_remove(capsys):
    assert ai_main(["mcp"]) == 0
    assert ai_main(["mcp", "add", "echo", "--trust", "--", sys.executable, FIXTURE]) == 0
    assert ai_main(["mcp", "add", "broken", "--", "definitely-not-a-command-xyz"]) == 0
    capsys.readouterr()
    assert ai_main(["mcp", "test", "echo"]) == 0
    assert capsys.readouterr().out.strip() == "ok: echo 0.1, 4 tools"
    assert ai_main(["mcp", "list"]) == 1  # one server fails to start
    out = capsys.readouterr().out
    assert "echo (trusted): 4 tools" in out and "    echo: Echo the text back" in out
    assert "broken: FAILED" in out
    assert ai_main(["mcp", "test", "broken"]) == 1
    assert ai_main(["mcp", "remove", "broken"]) == 0
    assert ai_main(["mcp", "remove", "broken"]) == 1
    assert ai_main(["mcp", "add", "empty"]) == 1
