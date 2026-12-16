"""`ai -x "task"`: turn a description into one shell command, explain it, and let you run, edit or copy it.

Nothing runs without an explicit choice at an interactive prompt. With stdin not a terminal, or with --print,
the command is only printed.
"""
from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
from typing import Callable, Dict, List, Optional

from ..config import Config
from ..profiles import Options
from ..render import Renderer
from ..structured import parse_structured_response
from .common import EXIT_ERROR, EXIT_OK, backend_for, interactive

# patterns worth a second look before running; matched on the whole command
DANGEROUS = [
    (re.compile(r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+"), "deletes files recursively or forcibly"),
    (re.compile(r"\b(mkfs|fdisk|parted|wipefs)\b"), "formats or repartitions a disk"),
    (re.compile(r"\bdd\b.*\bof="), "writes raw data to a device or file"),
    (re.compile(r"(curl|wget)[^|;&]*\|\s*(sudo\s+)?(ba|z|)sh\b"), "runs a script straight from the internet"),
    (re.compile(r"\bgit\s+push\b.*(--force|-f\b)"), "force-pushes, rewriting remote history"),
    (re.compile(r"\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f)"), "discards local changes"),
    (re.compile(r"\bchmod\s+(-R\s+)?777\b"), "makes files writable by everyone"),
    (re.compile(r"\bsudo\b"), "runs with administrator rights"),
    (re.compile(r">\s*/dev/sd[a-z]"), "overwrites a disk device"),
    (re.compile(r":\(\)\s*\{\s*:\|:&\s*\};:"), "a fork bomb"),
    (re.compile(r"\b(shutdown|reboot|halt|poweroff)\b"), "stops the machine"),
    (re.compile(r"\bDROP\s+(TABLE|DATABASE)\b", re.I), "drops database objects"),
]

SYSTEM = """You turn a task into ONE shell command for the user's machine.
Environment: OS={os}; shell={shell}; working directory={cwd}.
Reply with ONLY a JSON object: {{"command": "...", "explanation": "...", "risk": "low|medium|high"}}
- command: a single line, ready to paste. Combine steps with && or pipes. Prefer standard, portable tools.
  Never invent paths; use placeholders like <FILE> only when the task does not say.
- explanation: one short sentence per flag or step, plain language.
- risk: high if it deletes, overwrites, changes permissions, needs sudo or touches the network; low if read-only."""


def warnings_for(command: str) -> List[str]:
    return [why for pattern, why in DANGEROUS if pattern.search(command)]


def _shell() -> str:
    if os.name == "nt":
        return os.environ.get("COMSPEC", "cmd.exe")
    return os.environ.get("SHELL") or "/bin/sh"


def propose(backend, task: str) -> Dict[str, str]:
    system = SYSTEM.format(os=f"{platform.system()} {platform.release()}", shell=os.path.basename(_shell()),
                           cwd=os.getcwd())
    messages = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    last = None
    for _ in range(2):  # another provider may answer the second time
        try:
            data = parse_structured_response(backend.chat(messages), ["command"])
            command = str(data["command"]).strip()
            if command:
                return {"command": command, "explanation": str(data.get("explanation") or "").strip(),
                        "risk": str(data.get("risk") or "").strip().lower()}
        except Exception as exc:  # noqa: BLE001 - BaalebosStructuredOutputError and friends: ask again
            last = exc
    raise last if last else RuntimeError("no command proposed")


def copy_to_clipboard(text: str) -> bool:
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-b", "-i"], ["clip"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text, text=True, check=True, timeout=5)
                return True
            except (OSError, subprocess.SubprocessError):
                continue
    return False


def _edit(command: str, read: Callable[[str], str]) -> str:
    try:
        import readline
        readline.set_startup_hook(lambda: readline.insert_text(command))
    except ImportError:
        readline = None
    try:
        return read("edit> ").strip() or command
    finally:
        if readline is not None:
            readline.set_startup_hook()


def run_command(command: str) -> int:
    if os.name == "nt":
        return subprocess.call(command, shell=True)
    return subprocess.call([_shell(), "-c", command])


def show(proposal: Dict[str, str], ui: Renderer) -> None:
    ui.out.write(f"\n  {proposal['command']}\n\n")
    if proposal["explanation"]:
        ui.note(proposal["explanation"])
    for why in warnings_for(proposal["command"]):
        ui.error(f"⚠ careful: this {why}")
    if proposal["risk"] == "high":
        ui.warn("The model rates this command high-risk.")


def run_shell(task: str, args: argparse.Namespace, cfg: Config, opts: Options, ui: Renderer,
              read: Callable[[str], str] = input, can_ask: Optional[bool] = None) -> int:
    backend = backend_for(args, cfg, opts, ui)
    try:
        proposal = propose(backend, task)
    finally:
        backend.close()
    if args.print_only:
        sys.stdout.write(proposal["command"] + "\n")
        return EXIT_OK
    show(proposal, ui)
    if not (interactive() if can_ask is None else can_ask):
        ui.note("Not a terminal, so nothing was run.")
        return EXIT_OK
    command = proposal["command"]
    while True:
        try:
            choice = read("[r]un, [e]dit, [c]opy or [q]uit? ").strip().lower()[:1]
        except (EOFError, KeyboardInterrupt):
            ui.out.write("\n")
            return EXIT_OK
        if choice == "r":
            if warnings_for(command):
                try:
                    sure = read("This command can do damage. Type 'yes' to run it: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    return EXIT_OK
                if sure != "yes":
                    continue
            code = run_command(command)
            return EXIT_OK if code == 0 else EXIT_ERROR
        if choice == "e":
            command = _edit(command, read)
            show({**proposal, "command": command, "explanation": ""}, ui)
        elif choice == "c":
            if copy_to_clipboard(command):
                ui.note("Copied to the clipboard.")
            else:
                ui.warn("No clipboard tool found (pbcopy, wl-copy, xclip, xsel); here it is:")
                sys.stdout.write(command + "\n")
            return EXIT_OK
        elif choice in ("q", ""):
            return EXIT_OK
