"""`ai config`, `ai history`, `ai models`, `ai doctor` and `ai completion`."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from typing import Callable, Dict, List

from .. import __version__
from .. import config as config_mod
from ..client import BaalebosAI, check_status
from ..exceptions import BaalebosConfigError, BaalebosError
from ..render import Renderer, rich_available
from ..sessions import Store
from .common import EXIT_ERROR, EXIT_OK, EXIT_USAGE, run_safely


# ---- ai config -------------------------------------------------------------------------------------------
def _config(argv: List[str], ui: Renderer) -> int:
    p = argparse.ArgumentParser(prog="ai config", description="Show and change settings in config.toml.")
    sub = p.add_subparsers(dest="action", metavar="ACTION")
    s = sub.add_parser("get", help="print one setting")
    s.add_argument("key")
    s = sub.add_parser("set", help='change a setting, e.g. `ai config set defaults.model mistral-small`')
    s.add_argument("key")
    s.add_argument("value", help='TOML syntax is understood: true, 0.2, ["a", "b"]; anything else is text')
    s = sub.add_parser("unset", help="remove a setting")
    s.add_argument("key")
    s = sub.add_parser("list", help="every setting in the file (default)")
    s.add_argument("--all", action="store_true", help="also show built-in defaults that are not in the file")
    sub.add_parser("path", help="print where config.toml lives")
    sub.add_parser("edit", help="open config.toml in $EDITOR")
    args = p.parse_args(argv)

    def go() -> int:
        cfg = config_mod.load()
        action = args.action or "list"
        if action == "path":
            print(cfg.path)
        elif action == "get":
            value = cfg.get(args.key)
            if value is None:
                value = _builtin_default(args.key)
            if value is None:
                ui.error(f"{args.key} is not set")
                return EXIT_ERROR
            print(json.dumps(value) if not isinstance(value, str) else value)
        elif action == "set":
            cfg.set(args.key, config_mod.parse_value(args.value))
            cfg.save()
            ui.note(f"{args.key} = {config_mod.dumps({'v': cfg.get(args.key)}).split('=', 1)[1].strip()}")
        elif action == "unset":
            if not cfg.unset(args.key):
                ui.warn(f"{args.key} was not set")
            cfg.save()
        elif action == "list":
            shown = dict(cfg.items())
            if args.all:
                for k, v in config_mod.DEFAULTS.items():
                    shown.setdefault(f"defaults.{k}", v)
                for k, v in config_mod.AGENT_DEFAULTS.items():
                    shown.setdefault(f"agent.{k}", v)
            if not shown:
                ui.note(f"No settings yet ({cfg.path}). Example: ai config set defaults.model mistral-small")
            for k in sorted(shown):
                print(f"{k} = {json.dumps(shown[k], ensure_ascii=False)}")
        elif action == "edit":
            cfg.path.parent.mkdir(parents=True, exist_ok=True)
            if not cfg.path.exists():
                cfg.save()
            editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or ("notepad" if os.name == "nt" else "vi")
            subprocess.call([*editor.split(), str(cfg.path)])
            config_mod.load()  # report a syntax error right away
        return EXIT_OK
    return run_safely(ui, go)


def _builtin_default(key: str):
    section, _, name = key.partition(".")
    return {"defaults": config_mod.DEFAULTS, "agent": config_mod.AGENT_DEFAULTS}.get(section, {}).get(name)


# ---- ai history ------------------------------------------------------------------------------------------
def export_markdown(messages: List[Dict]) -> str:
    out = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content") or ""
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        if m.get("tool_calls"):
            calls = ", ".join(c.get("function", {}).get("name", "?") for c in m["tool_calls"])
            content = (content + "\n\n" if content else "") + f"_(tool calls: {calls})_"
        out.append(f"## {role.capitalize()}\n\n{content}\n")
    return "\n".join(out)


def _history(argv: List[str], ui: Renderer) -> int:
    p = argparse.ArgumentParser(prog="ai history", description="Saved conversations (chat, -c and agent runs).")
    sub = p.add_subparsers(dest="action", metavar="ACTION")
    s = sub.add_parser("list", help="recent conversations (default)")
    s.add_argument("-n", type=int, default=20, help="how many (default 20)")
    s.add_argument("--kind", choices=("chat", "agent"))
    s = sub.add_parser("show", help="print a conversation")
    s.add_argument("id", type=int)
    s = sub.add_parser("export", help="write a conversation as Markdown (stdout, or -o FILE)")
    s.add_argument("id", type=int)
    s.add_argument("-o", "--output")
    s = sub.add_parser("rm", help="delete a conversation")
    s.add_argument("id", type=int)
    sub.add_parser("clear", help="delete every conversation")
    args = p.parse_args(argv)

    def go() -> int:
        with Store() as store:
            action = args.action or "list"
            if action == "list":
                rows = store.list(getattr(args, "n", 20), getattr(args, "kind", None))
                if not rows:
                    ui.note("No conversations yet.")
                for s in rows:
                    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(s.updated_at))
                    print(f"{s.id:>5}  {when}  {s.kind:<5}  {s.messages:>3} msgs  {s.title}")
                return EXIT_OK
            if action == "clear":
                print(f"Deleted {store.clear()} conversation(s).")
                return EXIT_OK
            if store.get(args.id) is None:
                ui.error(f"No conversation {args.id} (see `ai history`).")
                return EXIT_ERROR
            if action == "rm":
                store.delete(args.id)
                ui.note(f"Deleted conversation {args.id}.")
            elif action in ("show", "export"):
                text = export_markdown(store.messages(args.id))
                if getattr(args, "output", None):
                    with open(args.output, "w", encoding="utf-8") as fh:
                        fh.write(text)
                    ui.note(f"Wrote {args.output}.")
                else:
                    sys.stdout.write(text)
            return EXIT_OK
    return run_safely(ui, go)


# ---- ai models -------------------------------------------------------------------------------------------
def _models(argv: List[str], ui: Renderer) -> int:
    p = argparse.ArgumentParser(prog="ai models", description="List the models the active profile (default: the "
                                "gateway) or a named profile offers.")
    p.add_argument("-p", "--profile", help="list a profile's or built-in provider's models (e.g. groq, ollama); "
                   "`-p gateway` lists the gateway's. Default: the active profile")
    p.add_argument("--json", action="store_true", help="print the raw list")
    args = p.parse_args(argv)

    def go() -> int:
        from ..profiles import active_profile

        models = _models_for(active_profile(config_mod.load(), args.profile))
        if args.json:
            print(json.dumps(models, indent=2))
            return EXIT_OK
        for m in models:
            print(m.get("id", "?") + (f"  ({m['owned_by']})" if m.get("owned_by") else ""))
        return EXIT_OK
    return run_safely(ui, go)


def _models_for(profile_name):
    """The model list of the gateway, or of one direct profile (a chain lists its first direct member)."""
    from ..profiles import DirectBackend, FallbackBackend, Options, build_backend

    if not profile_name or profile_name == "gateway":
        with BaalebosAI(api_style="v1") as client:
            return client.list_models()
    backend = build_backend(config_mod.load(), Options(), profile_name)
    try:
        members = backend.backends if isinstance(backend, FallbackBackend) else [backend]
        direct = next((b for b in members if isinstance(b, DirectBackend)), None)
        if direct is None:
            with BaalebosAI(api_style="v1") as client:
                return client.list_models()
        return direct.list_models()
    finally:
        backend.close()


def profile_checks(cfg) -> List[tuple]:
    """(name, ok, detail) for the active profile and every profile it uses: is its key set?"""
    from ..profiles import active_profile
    from ..providers import PROVIDERS

    active = active_profile(cfg)
    out: List[tuple] = [("active profile", True, active or "gateway (shared, no key needed)")]
    names = sorted(set(cfg.profiles()) | ({active} if active else set()))
    for name in names:
        try:
            prof = cfg.profile(name)
        except BaalebosError as exc:
            out.append((f"profile '{name}'", False, str(exc)))
            continue
        if prof.get("chain"):
            out.append((f"profile '{name}'", True, "chain: " + " -> ".join(map(str, prof["chain"]))))
            continue
        preset = PROVIDERS.get(str(prof.get("provider") or ""))
        if prof.get("provider") and preset is None:
            out.append((f"profile '{name}'", False, f"unknown provider '{prof['provider']}'"))
            continue
        base = prof.get("base_url") or (preset.base_url if preset else "")
        if not base:
            out.append((f"profile '{name}'", True, "gateway"))
            continue
        envs = prof.get("api_key_env") or (preset.key_env if preset else [])
        envs = [envs] if isinstance(envs, str) else list(envs)
        model = prof.get("model") or (preset.model if preset else "?")
        if envs and not any(os.getenv(e) for e in envs):
            out.append((f"profile '{name}'", False, f"{model} at {base}: ${' or $'.join(envs)} is not set"))
        else:
            out.append((f"profile '{name}'", True, f"{model} at {base}"))
    return out


# ---- ai doctor -------------------------------------------------------------------------------------------
def doctor_checks() -> List[tuple]:
    """(name, ok, detail) for everything `ai` depends on. ok is True, False, or None for "optional, missing"."""
    from ..auth import credentials_file
    from ..client import _resolve_url

    out: List[tuple] = [("baalebos-ai", True, f"{__version__} on Python {sys.version.split()[0]}")]
    try:
        out.append(("gateway URL", True, _resolve_url(None)))
    except BaalebosError as exc:
        out.append(("gateway URL", False, str(exc)))
    try:
        started = time.time()
        status = check_status(timeout=8)
        took = int((time.time() - started) * 1000)
        out.append(("gateway health", True, f"{status.get('status', 'ok')} in {took} ms"))
    except BaalebosError as exc:
        out.append(("gateway health", False, str(exc)))
    key = "BAALEBOS_API_KEY (env)" if os.getenv("BAALEBOS_API_KEY") else (
        str(credentials_file()) if credentials_file().exists() else "none yet: one is registered on first use")
    out.append(("API key", True, key))
    try:
        cfg = config_mod.load()
        out.append(("config", True, f"{cfg.path}" + ("" if cfg.path.exists() else " (not created yet)")))
        servers = cfg.mcp_servers()
        out.extend(profile_checks(cfg))
    except BaalebosConfigError as exc:
        out.append(("config", False, str(exc)))
        servers = {}
    out.append(("rich (formatted output)", True if rich_available() else None,
                "installed" if rich_available() else 'optional: pip install "baalebos-ai[cli]"'))
    from ..agent.sandbox import docker_status
    ok, detail = docker_status()
    out.append(("docker (agent sandbox)", True if ok else None, detail))
    out.append(("git", True if shutil.which("git") else None, shutil.which("git") or "not found (needed for --diff)"))
    for name, server in servers.items():
        cmd = (server.get("command") or [""])[0]
        out.append((f"mcp server '{name}'", True if shutil.which(cmd) else False,
                    shutil.which(cmd) or f"{cmd!r} not found on PATH"))
    return out


def _doctor(argv: List[str], ui: Renderer) -> int:
    argparse.ArgumentParser(prog="ai doctor", description="Check the gateway, key, config and tools.").parse_args(argv)
    failed = False
    for name, ok, detail in doctor_checks():
        mark = {True: "ok  ", False: "FAIL", None: "--  "}[ok]
        failed |= ok is False
        print(f"[{mark}] {name}: {detail}")
    return EXIT_ERROR if failed else EXIT_OK


# ---- ai completion ---------------------------------------------------------------------------------------
_WORDS = "chat agent setup commit review explain test-fix eval config history models mcp doctor completion"
_FLAGS = ("-c --continue -x --exec --print -p --profile --model --models --mode -t --temperature -s --system "
          "--diff --tree --no-project --show-context --plain --no-history --no-stream --raw --no-stdin --status "
          "--api --version -h --help")
COMPLETIONS = {
    "bash": f"""# ai completion for bash: add `eval "$(ai completion bash)"` to ~/.bashrc
_ai_complete() {{
    local cur="${{COMP_WORDS[COMP_CWORD]}}"
    if [[ $COMP_CWORD -eq 1 && $cur != -* && $cur != @* ]]; then
        COMPREPLY=( $(compgen -W "{_WORDS}" -- "$cur") )
    elif [[ $cur == @* ]]; then
        COMPREPLY=( $(compgen -f -P @ -- "${{cur#@}}") )
    else
        COMPREPLY=( $(compgen -W "{_FLAGS}" -- "$cur") )
    fi
}}
complete -o default -F _ai_complete ai
""",
    "zsh": f"""# ai completion for zsh: add `eval "$(ai completion zsh)"` to ~/.zshrc
_ai() {{
    if (( CURRENT == 2 )) && [[ $PREFIX != -* ]]; then
        compadd -- {_WORDS}
    fi
    compadd -- {_FLAGS}
    _files
}}
compdef _ai ai
""",
    "fish": "# ai completion for fish: `ai completion fish > ~/.config/fish/completions/ai.fish`\n"
            + "".join(f"complete -c ai -n '__fish_use_subcommand' -a {w}\n" for w in _WORDS.split())
            + "".join(f"complete -c ai -l {f[2:]}\n" for f in _FLAGS.split() if f.startswith("--")),
}


def _completion(argv: List[str], ui: Renderer) -> int:
    p = argparse.ArgumentParser(prog="ai completion", description="Print a shell completion script.")
    p.add_argument("shell", choices=sorted(COMPLETIONS))
    args = p.parse_args(argv)
    sys.stdout.write(COMPLETIONS[args.shell])
    return EXIT_OK


HANDLERS: Dict[str, Callable[[List[str], Renderer], int]] = {
    "config": _config, "history": _history, "models": _models, "doctor": _doctor, "completion": _completion,
}


def main(command: str, argv: List[str]) -> int:
    handler = HANDLERS.get(command)
    if handler is None:
        print(f"Unknown command: {command}", file=sys.stderr)
        return EXIT_USAGE
    return handler(argv, Renderer("auto"))
