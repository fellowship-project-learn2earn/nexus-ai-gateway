"""Built-in presets for OpenAI-compatible providers, so a profile needs one line (``provider = "groq"``) and
``ai -p groq`` works with nothing in config.toml but the key in your environment.

Keys are only ever read from environment variables (the first of ``key_env`` that is set); nothing here stores
one. Every field can be overridden in a profile (``base_url``, ``model``, ``api_key_env``).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import requests

__all__ = ["PROVIDERS", "Provider", "detect", "ollama_models", "pick_model"]


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    model: str
    key_env: List[str] = field(default_factory=list)   # empty: no key needed (local servers)
    tools: bool = True                                   # native tool calling works with the default model
    signup: str = ""                                     # where to get a (free) key
    alternatives: List[str] = field(default_factory=list)  # tried in order when the provider drops `model`

    def key(self) -> Optional[str]:
        for env in self.key_env:
            if os.getenv(env):
                return env
        return None

    @property
    def local(self) -> bool:
        return not self.key_env


PROVIDERS: Dict[str, Provider] = {p.name: p for p in [
    # qwen3.8-27b passed 15/15 `ai eval` tasks on Groq's free tier; gpt-oss models call tools they weren't given
    Provider("groq", "https://api.groq.com/openai/v1", "qwen/qwen3.8-27b", ["GROQ_API_KEY"],
             signup="https://console.groq.com/keys",
             alternatives=["openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.3-70b-versatile"]),
    Provider("cerebras", "https://api.cerebras.ai/v1", "llama-3.3-70b", ["CEREBRAS_API_KEY"],
             signup="https://cloud.cerebras.ai"),
    Provider("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash",
             ["GEMINI_API_KEY", "GOOGLE_API_KEY"], signup="https://aistudio.google.com/apikey"),
    Provider("mistral", "https://api.mistral.ai/v1", "mistral-small-latest", ["MISTRAL_API_KEY"],
             signup="https://console.mistral.ai/api-keys"),
    Provider("openrouter", "https://openrouter.ai/api/v1", "meta-llama/llama-3.3-70b-instruct:free",
             ["OPENROUTER_API_KEY"], signup="https://openrouter.ai/keys"),
    Provider("openai", "https://api.openai.com/v1", "gpt-4o-mini", ["OPENAI_API_KEY"],
             signup="https://platform.openai.com/api-keys"),
    Provider("ollama", "http://localhost:11434/v1", "qwen2.5-coder:7b", [], signup="https://ollama.com/download"),
]}

# the order `ai setup` chains detected providers in: fast free tiers first, paid and local last
PREFERENCE = ["groq", "cerebras", "gemini", "mistral", "openrouter", "openai", "ollama"]


def pick_model(provider: Provider, offered: List[str]) -> Optional[str]:
    """The model to use from what the provider offers now: its default, else its first listed alternative that
    is still offered, else None. Providers retire models, so a preset's default can disappear."""
    if provider.model in offered:
        return provider.model
    return next((m for m in provider.alternatives if m in offered), None)


def ollama_models(base_url: str = "http://localhost:11434", timeout: float = 1.5) -> Optional[List[str]]:
    """The models a local Ollama has pulled, or None when no Ollama answers."""
    try:
        resp = requests.get(base_url.rstrip("/") + "/api/tags", timeout=timeout)
        if resp.status_code != 200:
            return None
        return [m.get("name", "") for m in (resp.json() or {}).get("models") or [] if m.get("name")]
    except (requests.RequestException, ValueError):
        return None


def detect() -> List[Provider]:
    """Providers usable right now: a key in the environment, or a local server that answers."""
    found = [p for p in PROVIDERS.values() if not p.local and p.key()]
    if ollama_models() is not None:
        found.append(PROVIDERS["ollama"])
    return sorted(found, key=lambda p: PREFERENCE.index(p.name))
