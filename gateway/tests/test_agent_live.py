"""End to end: the baalebos-ai SDK's complete() and the coding agent, against the real gateway on a real port, with
scripted providers. Covers native tool calling through the router, and the agent's switch to its JSON protocol
when the chosen model cannot call tools (400 unsupported_feature)."""
import io
import json

import pytest
from baalebos_ai import BaalebosAI, BaalebosRequestError
from baalebos_ai.agent import Agent, HostRunner, Permissions, Toolbox, Workspace
from baalebos_ai.profiles import GatewayBackend, Options
from baalebos_ai.render import Renderer
from conftest import MASTER, openai_reply

TOOLS = [{"type": "function", "function": {"name": "read_file", "description": "read",
                                            "parameters": {"type": "object", "properties": {}}}}]


@pytest.fixture
def client(live_gateway, monkeypatch):
    base, upstream, _ = live_gateway
    monkeypatch.delenv("BAALEBOS_API_STYLE", raising=False)
    with BaalebosAI(base, MASTER, api_style="v1", max_retries=0) as c:
        yield c, upstream


def test_complete_round_trips_tool_calls(client):
    c, upstream = client
    upstream.handlers["groq"] = lambda r: openai_reply(None, tool_calls=[
        {"id": "t1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}])
    out = c.complete([{"role": "user", "content": "read a.py"}], tools=TOOLS, tool_choice="auto")
    call = out["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "read_file" and json.loads(call["function"]["arguments"]) == {"path": "a.py"}
    sent = json.loads(upstream.calls[-1].content)
    assert sent["tools"] == TOOLS and sent["tool_choice"] == "auto"


def test_tools_on_a_model_without_them_is_unsupported_feature(client):
    c, _ = client
    with pytest.raises(BaalebosRequestError) as e:
        c.complete([{"role": "user", "content": "x"}], tools=TOOLS, model="hf-qwen2.5-7b")
    assert e.value.code == "unsupported_feature" and e.value.status_code == 400
    assert [m["id"] for m in c.list_models()][0] == "auto"


def agent_for(c, tmp_path, model=None):
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a - b\n")
    ui = Renderer("plain", out=io.StringIO(), err=io.StringIO())
    toolbox = Toolbox(Workspace(tmp_path), HostRunner(tmp_path), Permissions(ui, None, auto=True))
    return Agent(GatewayBackend(Options(model=model), client=c), toolbox, max_steps=6)


def test_agent_fixes_a_file_through_the_gateway(client, tmp_path):
    c, upstream = client
    replies = iter([
        openai_reply(None, tool_calls=[{"id": "1", "type": "function", "function": {
            "name": "read_file", "arguments": '{"path": "app.py"}'}}]),
        openai_reply(None, tool_calls=[{"id": "2", "type": "function", "function": {
            "name": "edit_file", "arguments": json.dumps({"path": "app.py", "old_text": "a - b",
                                                          "new_text": "a + b"})}}]),
        openai_reply("Fixed add()."),
    ])
    upstream.handlers["groq"] = lambda r: next(replies)
    result = agent_for(c, tmp_path).run("fix add")
    assert (result.final, result.stopped, result.protocol) == ("Fixed add().", "", "native")
    assert "a + b" in (tmp_path / "app.py").read_text()
    bodies = [json.loads(r.content) for r in upstream.calls]
    assert all(b["tools"] for b in bodies)
    assert [m["role"] for m in bodies[-1]["messages"]][-4:] == ["assistant", "tool", "assistant", "tool"]
    assert result.model == "groq-llama-3.3-70b"


def test_agent_switches_to_json_protocol_on_a_model_without_tools(client, tmp_path):
    c, upstream = client
    replies = iter([openai_reply('{"tool": "read_file", "arguments": {"path": "app.py"}}'),
                    openai_reply('{"final": "add() subtracts."}')])
    upstream.handlers["hf"] = lambda r: next(replies)
    result = agent_for(c, tmp_path, model="hf-qwen2.5-7b").run("what does add do?")
    assert (result.final, result.protocol) == ("add() subtracts.", "json")
    last = json.loads(upstream.calls[-1].content)
    assert "tools" not in last and "Result of read_file" in last["messages"][-1]["content"]
