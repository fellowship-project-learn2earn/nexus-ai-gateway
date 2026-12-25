"""Pieces every `ai` command shares: merging settings, building the conversation, and turning errors into a
message and an exit code."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Callable, List, Optional

from .. import config as config_mod
from ..context import Context, expand_references, git_diff, project_instructions, repo_tree
from ..exceptions import (
    BaalebosAuthError,
    BaalebosConfigError,
    BaalebosConnectionError,
    BaalebosError,
    BaalebosRateLimitError,
    BaalebosRequestError,
    BaalebosUnavailableError,
)
from ..profiles import Backend, Options, active_profile, build_backend
from ..render import Renderer

# exit codes (documented in docs/CLI.md)
EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_INTERRUPTED = 0, 1, 2, 130


def add_generation_flags(p: argparse.ArgumentParser) -> None:
    """Flags that pick the model and shape the request; shared by the prompt, `chat` and `agent`."""
    g = p.add_argument_group("model")
    g.add_argument("-p", "--profile", help="use a named profile from config.toml (model, system prompt, endpoint)")
    g.add_argument("--mode", default=None,
                   help="auto (default) tries providers in order; also manual, fanout, fallback. "
                        "Unknown values behave like auto")
    g.add_argument("--model", help='the gateway\'s provider id (e.g. "groq-llama-3.3-70b"), or with -p a model of that '
                   'provider (e.g. -p groq --model openai/gpt-oss-20b). Default: auto')
    g.add_argument("--models", help="comma-separated provider ids to try in this order (with --mode fallback)")
    g.add_argument("-t", "--temperature", type=float, default=None, help="0 to 1 (default 0.7)")
    g.add_argument("-s", "--system", help="instructions for the model, sent as a system message")
    g.add_argument("--api", choices=("auto", "v1", "legacy"), default=None,
                   help="gateway API: auto (default; /v1, or the legacy API where there is no /v1), v1 or "
                        "legacy. Also settable as BAALEBOS_API_STYLE")


def add_context_flags(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("context")
    g.add_argument("--diff", nargs="?", const="staged", metavar="WHICH",
                   help="attach a git diff: staged (default), all (staged and unstaged), or a revision range")
    g.add_argument("--tree", action="store_true", help="attach the repository's file list")
    g.add_argument("--no-project", action="store_true",
                   help="don't load the project's AGENTS.md / .ai.md as instructions")
    g.add_argument("--show-context", action="store_true",
                   help="print what would be sent (system prompt, attachments) and exit without sending")


def add_output_flags(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("output")
    g.add_argument("--plain", action="store_true", help="plain text, even on a terminal (also: NO_COLOR=1)")
    g.add_argument("--no-history", action="store_true",
                   help="don't save this conversation (also: BAALEBOS_NO_HISTORY=1)")


def load_config() -> config_mod.Config:
    return config_mod.load()


def resolve_options(args: argparse.Namespace, cfg: config_mod.Config) -> Options:
    """flag > environment > profile > [defaults] > built-in default. Also settles which profile is in effect
    (-p, $BAALEBOS_PROFILE, defaults.profile) and records it on args for backend_for()."""
    args.profile = active_profile(cfg, getattr(args, "profile", None))
    profile = cfg.profile(args.profile) if args.profile else {}

    def pick(flag, key, env=None):
        if flag is not None:
            return flag
        if env and os.getenv(env):
            return os.getenv(env)
        if key in profile:
            return profile[key]
        return cfg.default(key)

    models = getattr(args, "models", None)
    model_list = [m.strip() for m in models.split(",") if m.strip()] if models else list(profile.get("models") or [])
    temperature = getattr(args, "temperature", None)
    if temperature is None:
        temperature = profile.get("temperature", (cfg.data.get("defaults") or {}).get("temperature", 0.7))
    render = "plain" if getattr(args, "plain", False) else pick(None, "render")
    api = getattr(args, "api", None)
    if api is None and not os.getenv("BAALEBOS_API_STYLE"):  # the SDK itself reads the env var
        api = profile.get("api") or cfg.default("api")
    if api == "auto":
        api = None
    return Options(
        model=pick(getattr(args, "model", None), "model"),
        models=model_list,
        model_flag=getattr(args, "model", None),
        mode=pick(getattr(args, "mode", None), "mode") or "auto",
        temperature=temperature,
        system=pick(getattr(args, "system", None), "system") or "",
        render=render or "auto",
        api=api or None,
    )


def history_enabled(args: argparse.Namespace, cfg: config_mod.Config) -> bool:
    if getattr(args, "no_history", False) or os.getenv("BAALEBOS_NO_HISTORY"):
        return False
    return bool(cfg.default("history"))


def backend_for(args: argparse.Namespace, cfg: config_mod.Config, opts: Options, ui: Renderer) -> Backend:
    def switched(old, new, exc) -> None:
        ui.warn(f"{old.name}: {exc} — switching to {new.name}")
    return build_backend(cfg, opts, getattr(args, "profile", None), on_switch=switched)


def system_messages(opts: Options, args: argparse.Namespace, cwd: Optional[Path] = None) -> List[dict]:
    out = []
    if opts.system:
        out.append({"role": "system", "content": opts.system})
    if not getattr(args, "no_project", False):
        found = project_instructions(cwd)
        if found:
            path, text = found
            out.append({"role": "system",
                        "content": f"Project instructions (from {path.name}); follow them:\n\n{text}"})
    return out


def gather_context(prompt: str, args: argparse.Namespace, ui: Renderer) -> str:
    """The user message: the prompt, then any @files, diff and tree as tagged attachments."""
    ctx = Context()
    expand_references(prompt, ctx)
    if getattr(args, "diff", None):
        diff = git_diff(args.diff)
        if diff is None:
            ui.warn("--diff: not a git repository, or git failed")
        elif not diff.strip():
            ui.warn(f"--diff: the {args.diff} diff is empty")
        else:
            ctx.add(f"git diff ({args.diff})", diff)
    if getattr(args, "tree", False):
        tree = repo_tree()
        if tree:
            ctx.add("repository files", tree)
    for w in ctx.warnings:
        ui.warn(w)
    return prompt + ("\n\n" + ctx.render() if ctx else "")


def show_context(messages: List[dict], out=None) -> None:
    out = out or sys.stdout
    for m in messages:
        out.write(f"----- {m['role']} -----\n{m.get('content') or ''}\n")
    out.write("----- (not sent: --show-context) -----\n")


def run_safely(ui: Renderer, fn: Callable[[], int]) -> int:
    """Call fn; map every SDK error to a one-line explanation on stderr and exit code 1."""
    try:
        return fn()
    except KeyboardInterrupt:
        ui.warn("Interrupted.")
        return EXIT_INTERRUPTED
    except BaalebosRateLimitError as exc:
        ui.error(f"Limit reached: {exc}")
        ui.note("Tip: a profile with your own provider key can take over: see `ai config` and docs/CLI.md.")
    except BaalebosAuthError as exc:
        ui.error(f"Authentication problem: {exc}")
    except BaalebosRequestError as exc:
        ui.error(f"Bad request: {exc}")
    except (BaalebosConnectionError, BaalebosUnavailableError) as exc:
        ui.error(f"Unavailable: {exc}")
        ui.note("Run `ai doctor` to check the gateway and your profiles, or try another with -p (see `ai setup`).")
    except BaalebosConfigError as exc:
        ui.error(f"Configuration problem: {exc}")
    except BaalebosError as exc:
        ui.error(f"Error: {exc}")
    return EXIT_ERROR


def stdin_text() -> str:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        return sys.stdin.read().strip()
    except (OSError, ValueError):
        return ""


def interactive() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False
