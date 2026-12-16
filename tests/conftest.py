import io
import json
from types import SimpleNamespace

import pytest
import requests

import baalebos_ai.client as client_module


class FakeResponse:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def iter_lines(self):
        for line in self.text.split("\n"):
            yield line.encode()

    def close(self):
        pass


class Recorder:
    """Stands in for requests.post/get. Each entry in `script` is a FakeResponse or an exception,
    consumed in order; a callable entry is called with (url, kwargs)."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if callable(step):
            step = step(url, kwargs)
        if isinstance(step, Exception):
            raise step
        return step

    @property
    def urls(self):
        return [c[0] for c in self.calls]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("BAALEBOS_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("BAALEBOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("BAALEBOS_NO_HISTORY", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("BAALEBOS_API_KEY", raising=False)
    monkeypatch.delenv("BAALEBOS_API_URL", raising=False)
    # These suites script the legacy one-prompt protocol. The /v1 protocol and the auto-detection between the
    # two are covered in test_v1.py, which overrides this.
    monkeypatch.setenv("BAALEBOS_API_STYLE", "legacy")
    state = SimpleNamespace(sleeps=[], async_sleeps=[])

    async def fake_async_sleep(delay):
        state.async_sleeps.append(delay)

    # The sync client sends through a pooled requests.Session. Route Session calls to the module-level
    # functions so tests can keep scripting responses with monkeypatch.setattr(requests, "post", ...).
    monkeypatch.setattr(requests.Session, "post", lambda self, url, **kw: requests.post(url, **kw))
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: requests.get(url, **kw))
    monkeypatch.setattr(client_module, "_sleep", state.sleeps.append)
    monkeypatch.setattr(client_module, "_async_sleep", fake_async_sleep)
    return state


@pytest.fixture
def sleeps(isolated):
    return isolated.sleeps


@pytest.fixture
def async_sleeps(isolated):
    return isolated.async_sleeps


@pytest.fixture
def ok():
    return lambda text="hello": FakeResponse(200, {"text": text, "success": True})


# ---- agent fixtures (test_agent.py, test_agent_reliability.py) -------------------------------------------
@pytest.fixture
def project(tmp_path):
    """A small project, with a secret file next to it (outside the root) that the agent must not reach."""
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "README.md").write_text("# demo\n")
    (tmp_path / "secret.txt").write_text("TOP SECRET")
    return root


@pytest.fixture
def no_docker(monkeypatch):
    monkeypatch.setattr("baalebos_ai.agent.sandbox.docker_status", lambda: (False, "not installed"))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
