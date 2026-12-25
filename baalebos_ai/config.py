"""The CLI's settings file: ``~/.config/baalebos_ai/config.toml`` (``$BAALEBOS_CONFIG_DIR`` moves it).

Layout::

    [defaults]            # applied to every `ai` call unless a flag or env var says otherwise
    model = "auto"
    mode = "auto"
    system = ""
    api = "auto"          # auto | v1 | legacy
    stream = true
    render = "auto"       # auto (rich on a terminal when installed) | rich | plain
    history = true

    [profiles.review]     # `ai -p review ...`
    system = "You are a strict code reviewer."
    model = "groq-llama-3.3-70b"
    temperature = 0.2
    base_url = "https://api.groq.com/openai/v1"   # optional: any OpenAI-compatible endpoint
    api_key_env = "GROQ_API_KEY"                  # the key is read from this env var, never stored
    fallback = "local"                            # profile to use when this one is rate-limited or down

    [agent]
    max_steps = 25
    sandbox = "auto"      # auto (Docker when available) | docker | off
    image = ""            # sandbox image; empty = chosen from the project
    allow = ["pytest*", "ruff *"]   # commands that run without asking

    [mcp.servers.files]
    command = ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]
    trust = false

Precedence for any setting: command-line flag > environment variable > profile > [defaults] > built-in default.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .auth import config_dir
from .exceptions import BaalebosConfigError

if sys.version_info >= (3, 11):  # pragma: no cover - depends on the interpreter
    import tomllib as _toml  # novermin - guarded; tomli is used below 3.11
else:  # pragma: no cover
    import tomli as _toml

__all__ = ["Config", "config_file", "load", "parse_value", "dumps"]

DEFAULTS: Dict[str, Any] = {
    "model": "auto",
    "mode": "auto",
    "system": "",
    "api": "auto",
    "stream": True,
    "render": "auto",
    "history": True,
    "profile": "",
}
AGENT_DEFAULTS: Dict[str, Any] = {
    "max_steps": 25,
    "max_requests": 60,
    "max_tokens": 0,
    "sandbox": "auto",
    "image": "",
    "network": False,
    "allow": [],
    "command_timeout": 120,
    "context_chars": 120_000,
    "retries": 2,
    "rate_limit_wait": 120,
}
PROFILE_KEYS = ("provider", "model", "models", "mode", "system", "temperature", "render", "base_url", "api_key_env",
                "fallback", "chain", "api")
MCP_SERVER_KEYS = ("command", "env", "cwd", "trust", "timeout")

# key paths `ai config set` accepts; <name> matches any single profile/server name
_SETTABLE = (
    [("defaults", k) for k in DEFAULTS]
    + [("agent", k) for k in AGENT_DEFAULTS]
    + [("profiles", "<name>", k) for k in PROFILE_KEYS]
    + [("mcp", "servers", "<name>", k) for k in MCP_SERVER_KEYS]
)
_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
_BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def config_file() -> Path:
    return config_dir() / "config.toml"


def parse_value(raw: str) -> Any:
    """A value typed on the command line: TOML syntax when it parses (true, 3, 0.2, ["a", "b"], "quoted"),
    otherwise the text itself."""
    try:
        return _toml.loads(f"v = {raw}")["v"]
    except Exception:  # noqa: BLE001 - anything that isn't a TOML value is a plain string
        return raw


def _check_path(parts: List[str]) -> None:
    for pattern in _SETTABLE:
        if len(pattern) != len(parts):
            continue
        if all(p == q or (p == "<name>" and _NAME.match(q)) for p, q in zip(pattern, parts)):
            return
    sections = "defaults.<key>, agent.<key>, profiles.<name>.<key>, mcp.servers.<name>.<key>"
    raise BaalebosConfigError(f"Unknown setting '{'.'.join(parts)}'. Settings look like {sections}; "
                              "see `ai config list --all`.")


# ---- writing ----------------------------------------------------------------------------------------------
def _key(k: str) -> str:
    return k if _BARE_KEY.match(k) else json.dumps(k)


def _value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)  # a JSON string is a valid TOML basic string
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_value(x)}" for k, x in v.items()) + " }"
    raise BaalebosConfigError(f"Cannot store a value of type {type(v).__name__} in config.toml.")


def dumps(data: Dict[str, Any]) -> str:
    """Serialise nested dicts as TOML tables. Enough for this file's shapes (scalars, lists, tables)."""
    lines: List[str] = []

    def table(prefix: Tuple[str, ...], d: Dict[str, Any]) -> None:
        scalars = [(k, v) for k, v in d.items() if not isinstance(v, dict) or (k == "env" and prefix)]
        tables = [(k, v) for k, v in d.items() if isinstance(v, dict) and not (k == "env" and prefix)]
        if prefix and (scalars or not tables):
            if lines:
                lines.append("")
            lines.append("[" + ".".join(_key(p) for p in prefix) + "]")
        for k, v in scalars:
            lines.append(f"{_key(k)} = {_value(v)}")
        for k, v in tables:
            table(prefix + (k,), v)

    table((), data)
    return "\n".join(lines) + "\n"


class Config:
    """The parsed config file. Missing file = empty config; a malformed one raises BaalebosConfigError."""

    def __init__(self, data: Optional[Dict[str, Any]] = None, path: Optional[Path] = None):
        self.data: Dict[str, Any] = data or {}
        self.path = path or config_file()

    # ---- reading ----
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def default(self, key: str) -> Any:
        return (self.data.get("defaults") or {}).get(key, DEFAULTS.get(key))

    def agent(self, key: str) -> Any:
        return (self.data.get("agent") or {}).get(key, AGENT_DEFAULTS.get(key))

    def profile(self, name: str) -> Dict[str, Any]:
        """A profile from the file; otherwise a built-in provider preset (``groq``, ``ollama``, ...) used as is,
        or ``gateway`` (the shared gateway, no overrides)."""
        from .providers import PROVIDERS

        profiles = self.data.get("profiles") or {}
        if name in profiles:
            return dict(profiles[name])
        if name in PROVIDERS:
            return {"provider": name}
        if name == "gateway":
            return {}
        known = ", ".join(sorted(profiles)) or "none defined"
        raise BaalebosConfigError(f"No profile named '{name}' (profiles: {known}; built-in providers: "
                                  f"{', '.join(PROVIDERS)}, gateway). Run `ai setup`, or create one with "
                                  f"`ai config set profiles.{name}.provider groq`.")

    def profiles(self) -> Dict[str, Dict[str, Any]]:
        return {k: dict(v) for k, v in (self.data.get("profiles") or {}).items()}

    def mcp_servers(self) -> Dict[str, Dict[str, Any]]:
        return {k: dict(v) for k, v in ((self.data.get("mcp") or {}).get("servers") or {}).items()}

    def items(self) -> Iterator[Tuple[str, Any]]:
        def walk(prefix: str, node: Any) -> Iterator[Tuple[str, Any]]:
            if isinstance(node, dict) and not prefix.endswith(".env"):
                for k, v in node.items():
                    yield from walk(f"{prefix}.{k}" if prefix else k, v)
            else:
                yield prefix, node
        yield from walk("", self.data)

    # ---- writing ----
    def set(self, dotted: str, value: Any) -> None:
        parts = dotted.split(".")
        _check_path(parts)
        node = self.data
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value

    def unset(self, dotted: str) -> bool:
        parts = dotted.split(".")
        chain = [self.data]
        for part in parts[:-1]:
            nxt = chain[-1].get(part)
            if not isinstance(nxt, dict):
                return False
            chain.append(nxt)
        if parts[-1] not in chain[-1]:
            return False
        del chain[-1][parts[-1]]
        for depth in range(len(chain) - 1, 0, -1):  # drop tables left empty
            if not chain[depth]:
                del chain[depth - 1][parts[depth - 1]]
        return True

    def save(self) -> None:
        """Write atomically, readable by the owner only (profiles and MCP env entries may be sensitive)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".config-", suffix=".toml")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(dumps(self.data))
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def load(path: Optional[Path] = None) -> Config:
    path = path or config_file()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Config({}, path)
    except OSError as exc:
        raise BaalebosConfigError(f"Cannot read {path}: {exc}") from exc
    try:
        data = _toml.loads(text)
    except Exception as exc:  # noqa: BLE001 - tomllib.TOMLDecodeError / tomli's equivalent
        raise BaalebosConfigError(f"{path} is not valid TOML: {exc}. Fix it, or run `ai config edit`.") from exc
    return Config(data, path)
