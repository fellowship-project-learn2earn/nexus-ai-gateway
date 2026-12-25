"""`ai setup`: find every model source you can use right now (the shared gateway, provider keys in your
environment, a local Ollama), check that each one answers, and save them as a fallback chain that `ai` and
`ai agent` use by default. Re-run it any time; it only adds or updates the profiles it manages."""
from __future__ import annotations

import argparse
from typing import Callable, List, Optional, Tuple

from .. import config as config_mod
from ..client import check_status
from ..exceptions import BaalebosError
from ..profiles import DirectBackend
from ..providers import PREFERENCE, PROVIDERS, Provider, detect, ollama_models, pick_model
from ..render import Renderer
from .common import EXIT_ERROR, EXIT_OK, interactive, run_safely

FREE_KEYS = ["groq", "gemini", "cerebras", "openrouter", "mistral"]


def _short(text: str, limit: int) -> str:
    """text on one line, cut at a word boundary to at most `limit` characters, with an ellipsis if cut."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1].rsplit(" ", 1)[0] if " " in text[:limit - 1] else text[:limit - 1]
    return cut.rstrip(" ,;:(") + "…"


def _check_gateway() -> Tuple[bool, str]:
    try:
        status = check_status(timeout=6)
        return True, str(status.get("status", "ok"))
    except BaalebosError as exc:
        return False, _short(str(exc), 120)


def _check_provider(p: Provider, model: str) -> Tuple[bool, str]:
    backend = DirectBackend(p.name, p.base_url, model, p.key_env, temperature=0, timeout=30, max_retries=0)
    try:
        answer = backend.chat([{"role": "user", "content": "Reply with the single word OK."}])
        return True, f"answered ({_short(answer, 20) or 'empty'})"
    except BaalebosError as exc:
        return False, _short(str(exc), 160)
    finally:
        backend.close()


def _offered_model(p: Provider) -> Tuple[Optional[str], str]:
    """(model, note) for a keyed provider: its default model if it still offers it, else a listed alternative.
    (None, why) when the provider offers none of them; (default, "") when its model list cannot be read."""
    backend = DirectBackend(p.name, p.base_url, p.model, p.key_env, timeout=15, max_retries=0)
    try:
        offered = [str(m.get("id")) for m in backend.list_models()]
    except BaalebosError:
        return p.model, ""
    finally:
        backend.close()
    model = pick_model(p, offered)
    if model is None:
        return None, f"{p.model} is no longer offered; pick one from `ai models -p {p.name}`"
    return model, "" if model == p.model else f"{p.model} is no longer offered"


def _ollama_model(installed: List[str]) -> Optional[str]:
    preset = PROVIDERS["ollama"].model
    if preset in installed:
        return preset
    coders = [m for m in installed if "coder" in m]
    return (coders or installed or [None])[0]


def main(argv: List[str], read: Callable[[str], str] = input) -> int:
    p = argparse.ArgumentParser(prog="ai setup", description="Detect and configure the models `ai` can use.")
    p.add_argument("-y", "--yes", action="store_true", help="accept the detected setup without asking")
    p.add_argument("--no-check", action="store_true", help="don't send a test request to each provider")
    p.add_argument("--name", default="default", help="name of the chain profile to create (default: default)")
    args = p.parse_args(argv)
    ui = Renderer("auto")

    def go() -> int:
        cfg = config_mod.load()
        ui.note("Looking for model sources…")
        sources: List[Tuple[str, Optional[str]]] = []  # (profile name, model override)
        gw_ok, gw_detail = _check_gateway()
        print(f"  gateway        {'ok' if gw_ok else 'unavailable'}  ({gw_detail})")
        if gw_ok:
            sources.append(("gateway", None))
        for prov in detect():
            model = prov.model
            if prov.name == "ollama":
                model = _ollama_model(ollama_models() or []) or ""
                if not model:
                    print("  ollama         running, but no models pulled (try: ollama pull qwen2.5-coder:7b)")
                    continue
            where = f"${prov.key()}" if not prov.local else prov.base_url
            if not prov.local and not args.no_check:
                offered, why = _offered_model(prov)
                if offered is None:
                    print(f"  {prov.name:<14} FAILED  via {where}  ({why})")
                    continue
                if why:
                    print(f"  {prov.name:<14} note    {why}; using {offered}")
                model = offered
            if args.no_check:
                ok, detail = True, "not checked"
            else:
                ok, detail = _check_provider(prov, model)
            print(f"  {prov.name:<14} {'ok' if ok else 'FAILED'}  {model} via {where}  ({detail})")
            if ok:
                sources.append((prov.name, model if model != prov.model else None))

        if not sources:
            ui.error("Nothing usable found.")
            ui.note("Get a free API key from one of these, export it (e.g. export GROQ_API_KEY=...), "
                    "and run `ai setup` again:")
            for name in FREE_KEYS:
                prov = PROVIDERS[name]
                ui.note(f"  {name:<11} {prov.signup}  -> ${prov.key_env[0]}")
            ui.note(f"Or run models locally with Ollama: {PROVIDERS['ollama'].signup}")
            return EXIT_ERROR

        order = [name for name, _ in sources]
        if interactive() and not args.yes:
            answer = read(f"Use {' -> '.join(order)} (first available answers)? "
                          "[Y]es / [n]o / or type an order, e.g. groq,ollama: ").strip()
            if answer.lower() in ("n", "no"):
                ui.note("Nothing saved.")
                return EXIT_OK
            if answer and answer.lower() not in ("y", "yes"):
                chosen = [n.strip() for n in answer.split(",") if n.strip()]
                unknown = [n for n in chosen if n not in order]
                if unknown:
                    ui.error(f"Not among the working sources: {', '.join(unknown)}")
                    return EXIT_ERROR
                order = chosen

        overrides = dict(sources)
        for name in order:
            if name == "gateway":
                continue
            existing = cfg.profiles().get(name, {})
            if not existing.get("provider") and not existing.get("base_url"):
                cfg.set(f"profiles.{name}.provider", name)
            if overrides.get(name) and not existing.get("model"):
                cfg.set(f"profiles.{name}.model", overrides[name])
        cfg.set(f"profiles.{args.name}.chain", order)
        cfg.set("defaults.profile", args.name)
        cfg.save()
        ui.note(f"Saved profile '{args.name}' = {' -> '.join(order)} as the default ({cfg.path}).")
        ui.note('Try it:  ai "hello"   ·   ai agent "explain this project"   ·   override once with -p <name>')
        return EXIT_OK

    return run_safely(ui, go)


__all__ = ["main", "PREFERENCE"]
