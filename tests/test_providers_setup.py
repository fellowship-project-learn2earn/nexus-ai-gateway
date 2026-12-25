"""Working without the gateway: provider presets, the active profile, `chain` profiles, DirectBackend retries,
`ai setup`, `ai models -p` and the doctor's profile checks."""
import io

import pytest
import requests
from conftest import FakeResponse, Recorder

import baalebos_ai.profiles as profiles_mod
import baalebos_ai.providers as providers_mod
from baalebos_ai.cli import main
from baalebos_ai.cli import setup as setup_mod
from baalebos_ai.cli.commands import profile_checks
from baalebos_ai.config import Config, load
from baalebos_ai.exceptions import BaalebosConfigError, BaalebosConnectionError, BaalebosRateLimitError
from baalebos_ai.profiles import (
    DirectBackend,
    FallbackBackend,
    GatewayBackend,
    Options,
    active_profile,
    build_backend,
    retry_after,
)
from baalebos_ai.providers import PROVIDERS, pick_model

PROVIDER_KEYS = ["GROQ_API_KEY", "CEREBRAS_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "MISTRAL_API_KEY",
                 "OPENROUTER_API_KEY", "OPENAI_API_KEY", "BAALEBOS_PROFILE"]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for k in PROVIDER_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(profiles_mod, "_sleep", lambda s: None)
    monkeypatch.setattr(providers_mod, "ollama_models", lambda *a, **k: None)  # no local Ollama in tests
    monkeypatch.setattr(requests, "get", Recorder([requests.ConnectionError("no network in tests")]))


def completion(text="hi"):
    return FakeResponse(200, {"choices": [{"message": {"role": "assistant", "content": text}}]})


# ---- presets and the active profile -----------------------------------------------------------------------
def test_preset_profile_needs_no_config(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    backend = build_backend(Config({}), Options(), "groq")
    assert isinstance(backend, DirectBackend)
    assert backend.url == "https://api.groq.com/openai/v1/chat/completions"
    assert backend.model == "qwen/qwen3.8-27b"
    assert backend._headers()["Authorization"] == "Bearer gk"


def test_profile_overrides_preset_and_auto_model(monkeypatch):
    cfg = Config({"profiles": {"fast": {"provider": "gemini", "model": "auto"},
                               "big": {"provider": "groq", "model": "llama-3.1-8b-instant"}}})
    monkeypatch.setenv("GOOGLE_API_KEY", "g2")   # the second of gemini's key variables
    fast = build_backend(cfg, Options(), "fast")
    assert fast.model == "gemini-2.5-flash" and fast._headers()["Authorization"] == "Bearer g2"
    assert build_backend(cfg, Options(), "big").model == "llama-3.1-8b-instant"


def test_unknown_provider_and_unknown_profile():
    cfg = Config({"profiles": {"x": {"provider": "nope"}}})
    with pytest.raises(BaalebosConfigError, match="unknown provider 'nope'"):
        build_backend(cfg, Options(), "x")
    with pytest.raises(BaalebosConfigError, match="ai setup"):
        build_backend(cfg, Options(), "missing")


def test_active_profile_precedence(monkeypatch):
    cfg = Config({"defaults": {"profile": "fromfile"}})
    assert active_profile(cfg) == "fromfile"
    monkeypatch.setenv("BAALEBOS_PROFILE", "fromenv")
    assert active_profile(cfg) == "fromenv"
    assert active_profile(cfg, "flag") == "flag"
    assert active_profile(cfg, "gateway") is None
    monkeypatch.delenv("BAALEBOS_PROFILE")
    assert active_profile(Config({})) is None
    assert isinstance(build_backend(cfg, Options(), "gateway"), GatewayBackend)


def test_chain_profile_tries_each_in_turn(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    monkeypatch.setenv("MISTRAL_API_KEY", "mk")
    cfg = Config({"profiles": {"default": {"chain": ["groq", "mistral", "gateway"]}}})
    backend = build_backend(cfg, Options(), "default")
    assert isinstance(backend, FallbackBackend)
    assert [b.name for b in backend.backends] == ["groq", "mistral", "gateway"]
    rec = Recorder([FakeResponse(429, {"error": {"message": "slow down"}}), completion("from mistral")])
    monkeypatch.setattr(requests, "post", rec)
    assert backend.chat([{"role": "user", "content": "q"}]) == "from mistral"
    assert "groq" in rec.urls[0] and "mistral" in rec.urls[1]


def test_chain_cannot_name_itself():
    with pytest.raises(BaalebosConfigError, match="itself"):
        build_backend(Config({"profiles": {"d": {"chain": ["d"]}}}), Options(), "d")


def test_default_profile_is_used_by_plain_ai(monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    cfg = load()
    cfg.set("defaults.profile", "groq")
    cfg.save()
    rec = Recorder([completion("direct answer")])
    monkeypatch.setattr(requests, "post", rec)
    assert main(["--no-history", "--no-stream", "hello"]) == 0
    assert "direct answer" in capsys.readouterr().out
    assert rec.urls == ["https://api.groq.com/openai/v1/chat/completions"]


# ---- DirectBackend retries --------------------------------------------------------------------------------
def test_direct_backend_retries_transient_failures(monkeypatch):
    slept = []
    monkeypatch.setattr(profiles_mod, "_sleep", slept.append)
    rec = Recorder([requests.ConnectionError("reset"), FakeResponse(503, {"error": {"message": "busy"}}),
                    completion("third time")])
    monkeypatch.setattr(requests, "post", rec)
    b = DirectBackend("local", "http://x/v1", "m")
    assert b.chat([{"role": "user", "content": "q"}]) == "third time"
    assert len(rec.calls) == 3 and slept == [0.5, 1.0]


def test_direct_backend_does_not_retry_429_or_timeouts(monkeypatch):
    monkeypatch.setattr(requests, "post", Recorder([FakeResponse(429, {"error": {"message": "limit"}})]))
    with pytest.raises(BaalebosRateLimitError):
        DirectBackend("l", "http://x/v1", "m").chat([{"role": "user", "content": "q"}])
    rec = Recorder([requests.Timeout("slow")])
    monkeypatch.setattr(requests, "post", rec)
    with pytest.raises(BaalebosConnectionError, match="timed out"):
        DirectBackend("l", "http://x/v1", "m").chat([{"role": "user", "content": "q"}])
    assert len(rec.calls) == 1


def test_retry_after_reads_the_header_or_the_message():
    assert retry_after({"Retry-After": "12"}, "") == 12.0
    assert retry_after({"Retry-After": "Wed, 21 Oct 2099 07:28:00 GMT"}, "") > 1e6
    msg = "Rate limit reached ... on tokens per minute (TPM): Limit 8000. Please try again in {}. Need more tokens?"
    assert retry_after({}, msg.format("7.98s")) == 7.98
    assert retry_after(None, msg.format("802.5ms")) == 0.8025
    assert retry_after({}, msg.format("1m2.5s")) == 62.5
    assert retry_after({}, "Daily request limit reached; it resets at 00:00 UTC.") is None


def test_direct_backend_attaches_the_wait_to_a_429(monkeypatch):
    body = {"error": {"message": "Rate limit reached. Please try again in 7.98s."}}
    monkeypatch.setattr(requests, "post", Recorder([FakeResponse(429, body)]))
    with pytest.raises(BaalebosRateLimitError) as info:
        DirectBackend("l", "http://x/v1", "m").chat([{"role": "user", "content": "q"}])
    assert info.value.retry_after == 7.98


def test_model_flag_beats_the_preset_but_not_the_fallbacks(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    monkeypatch.setenv("MISTRAL_API_KEY", "mk")
    assert build_backend(Config({}), Options(model_flag="openai/gpt-oss-20b"), "groq").model == "openai/gpt-oss-20b"
    cfg = Config({"profiles": {"mine": {"provider": "groq", "model": "qwen/qwen3.8-27b", "fallback": "mistral"}}})
    fb = build_backend(cfg, Options(model_flag="openai/gpt-oss-20b"), "mine")
    assert [b.model for b in fb.backends] == ["openai/gpt-oss-20b", PROVIDERS["mistral"].model]
    assert build_backend(cfg, Options(model="auto"), "mine").backends[0].model == "qwen/qwen3.8-27b"


def test_main_passes_model_flag_through(monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    rec = Recorder([completion("OK")])
    monkeypatch.setattr(requests, "post", rec)
    assert main(["-p", "groq", "--model", "openai/gpt-oss-20b", "--no-stream", "hi"]) == 0
    assert rec.calls[0][1]["json"]["model"] == "openai/gpt-oss-20b"


def test_pick_model_survives_a_retired_default():
    groq = PROVIDERS["groq"]
    assert pick_model(groq, [groq.model, "x"]) == groq.model
    assert pick_model(groq, ["x", groq.alternatives[1]]) == groq.alternatives[1]
    assert pick_model(groq, ["x"]) is None


# ---- ai models -p, doctor -------------------------------------------------------------------------------
def test_models_for_a_provider(monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    rec = Recorder([FakeResponse(200, {"data": [{"id": "llama-a", "owned_by": "Meta"}, {"id": "b"}]})])
    monkeypatch.setattr(requests, "get", rec)
    assert main(["models", "-p", "groq"]) == 0
    assert capsys.readouterr().out.splitlines() == ["llama-a  (Meta)", "b"]
    assert rec.urls == ["https://api.groq.com/openai/v1/models"]


def test_models_follows_the_active_profile(monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    import baalebos_ai.cli.commands as commands_mod
    monkeypatch.setattr(commands_mod.config_mod, "load", lambda: Config({"defaults": {"profile": "groq"}}))
    rec = Recorder([FakeResponse(200, {"data": [{"id": "llama-a"}]})])
    monkeypatch.setattr(requests, "get", rec)
    assert main(["models"]) == 0                                 # no -p: the default profile, not the gateway
    assert capsys.readouterr().out.splitlines() == ["llama-a"]
    assert rec.urls == ["https://api.groq.com/openai/v1/models"]


def test_short_cuts_at_a_word_boundary():
    msg = "Could not reach the gateway (https://example.test/health): could not connect (is the URL right?)"
    out = setup_mod._short(msg, 80)
    assert len(out) <= 80 and out.endswith("…") and msg.startswith(out[:-1])
    assert out[:-1].rstrip() == out[:-1] and msg[len(out) - 1] in " ,;:("   # ends on a whole word
    assert setup_mod._short("  two\n lines ", 20) == "two lines"


def test_profile_checks_report_missing_keys(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    cfg = Config({"defaults": {"profile": "default"},
                  "profiles": {"default": {"chain": ["groq", "mistral"]}, "groq": {"provider": "groq"},
                               "mistral": {"provider": "mistral"}}})
    checks = {name: (ok, detail) for name, ok, detail in profile_checks(cfg)}
    assert checks["active profile"] == (True, "default")
    assert checks["profile 'default'"] == (True, "chain: groq -> mistral")
    assert checks["profile 'groq'"][0] is True
    assert checks["profile 'mistral'"][0] is False and "$MISTRAL_API_KEY" in checks["profile 'mistral'"][1]


# ---- ai setup ---------------------------------------------------------------------------------------------
def gateway(up: bool):
    def check(timeout=6):
        if not up:
            raise BaalebosConnectionError("unreachable")
        return {"status": "ok"}
    return check


def test_setup_detects_checks_and_saves_a_chain(monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    monkeypatch.setenv("GEMINI_API_KEY", "ge")
    monkeypatch.setattr(setup_mod, "check_status", gateway(False))
    rec = Recorder([completion("OK"), FakeResponse(401, {"error": {"message": "bad key"}})])
    monkeypatch.setattr(requests, "post", rec)
    assert main(["setup", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "groq           ok" in out and "gemini         FAILED" in out
    cfg = load()
    assert cfg.get("defaults.profile") == "default"
    assert cfg.get("profiles.default.chain") == ["groq"]
    assert cfg.get("profiles.groq.provider") == "groq"
    assert cfg.get("profiles.gemini") is None


def test_setup_uses_an_alternative_when_the_default_model_is_retired(monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    monkeypatch.setattr(setup_mod, "check_status", gateway(False))
    alt = PROVIDERS["groq"].alternatives[0]
    monkeypatch.setattr(requests, "get", Recorder([FakeResponse(200, {"data": [{"id": alt}, {"id": "whisper"}]})]))
    rec = Recorder([completion("OK")])
    monkeypatch.setattr(requests, "post", rec)
    assert main(["setup", "--yes"]) == 0
    out = capsys.readouterr().out
    assert f"{PROVIDERS['groq'].model} is no longer offered; using {alt}" in out and "groq           ok" in out
    assert rec.calls[0][1]["json"]["model"] == alt          # the check request used the model that exists
    assert load().get("profiles.groq.model") == alt


def test_setup_skips_a_provider_that_offers_none_of_its_models(monkeypatch, capsys):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    monkeypatch.setattr(setup_mod, "check_status", gateway(False))
    monkeypatch.setattr(requests, "get", Recorder([FakeResponse(200, {"data": [{"id": "whisper"}]})]))
    assert main(["setup", "--yes"]) == 1
    assert "groq           FAILED" in capsys.readouterr().out


def test_setup_keeps_existing_profiles_and_adds_gateway(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "mk")
    cfg = load()
    cfg.set("profiles.mistral.base_url", "https://proxy.example/v1")
    cfg.set("profiles.mistral.model", "custom")
    cfg.save()
    monkeypatch.setattr(setup_mod, "check_status", gateway(True))
    assert main(["setup", "--yes", "--no-check", "--name", "work"]) == 0
    cfg = load()
    assert cfg.get("profiles.work.chain") == ["gateway", "mistral"]
    assert cfg.get("profiles.mistral") == {"base_url": "https://proxy.example/v1", "model": "custom"}
    assert cfg.get("defaults.profile") == "work"


def test_setup_with_nothing_found_explains_how_to_get_a_key(monkeypatch, capsys):
    monkeypatch.setattr(setup_mod, "check_status", gateway(False))
    assert main(["setup", "--yes"]) == 1
    err = capsys.readouterr().err
    assert "console.groq.com" in err and "GROQ_API_KEY" in err and "ollama" in err.lower()
    assert not load().path.exists()


def test_setup_interactive_order_and_decline(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    monkeypatch.setenv("OPENAI_API_KEY", "ok")
    monkeypatch.setattr(setup_mod, "check_status", gateway(True))
    monkeypatch.setattr(setup_mod, "interactive", lambda: True)
    answers = iter(["openai,groq"])
    assert setup_mod.main(["--no-check"], read=lambda prompt: next(answers)) == 0
    assert load().get("profiles.default.chain") == ["openai", "groq"]
    assert setup_mod.main(["--no-check"], read=lambda prompt: "n") == 0
    assert setup_mod.main(["--no-check"], read=lambda prompt: "anthropic") == 1


def test_setup_picks_an_installed_ollama_model(monkeypatch):
    monkeypatch.setattr(providers_mod, "ollama_models", lambda *a, **k: ["llama3.2:3b", "deepseek-coder:6.7b"])
    monkeypatch.setattr(setup_mod, "ollama_models", lambda *a, **k: ["llama3.2:3b", "deepseek-coder:6.7b"])
    monkeypatch.setattr(setup_mod, "check_status", gateway(False))
    assert main(["setup", "--yes", "--no-check"]) == 0
    cfg = load()
    assert cfg.get("profiles.default.chain") == ["ollama"]
    assert cfg.get("profiles.ollama.model") == "deepseek-coder:6.7b"
