"""What the agent may do without asking.

* Reading (files, listings, search, git status/diff) never asks.
* Editing or creating a file shows the diff and asks: yes, no, or always (for the rest of this run).
* A shell command asks, unless it matches an `agent.allow` pattern from config.toml (shell-style wildcards,
  e.g. "pytest*"), or you answered "always" for that exact command.
* MCP tools ask unless their server is marked `trust = true`.

`--yes` approves everything, and is accepted only with the Docker sandbox, where commands cannot reach the rest of
your machine. Without a terminal to ask on (and without --yes), every edit and command is refused and the agent
is told so.
"""
from __future__ import annotations

import fnmatch
from typing import Callable, Iterable, List, Optional, Set

from ..render import Renderer

__all__ = ["Permissions"]


class Permissions:
    def __init__(self, ui: Renderer, ask: Optional[Callable[[str], str]], allow: Iterable[str] = (),
                 auto: bool = False):
        self.ui = ui
        self.ask = ask  # None: nobody to ask (not a terminal)
        self.allow: List[str] = [str(a) for a in allow]
        self.auto = auto
        self.always_edit = False
        self.always_commands: Set[str] = set()
        self.always_tools: Set[str] = set()

    def _question(self, prompt: str) -> str:
        if self.ask is None:
            return "n"
        try:
            return (self.ask(prompt) or "").strip().lower()[:1]
        except (EOFError, KeyboardInterrupt):
            return "n"

    def edit(self, path: str, diff: str) -> bool:
        if self.auto or self.always_edit:
            self.ui.note(f"edit {path}")
            return True
        self.ui.out.write(diff if diff.endswith("\n") else diff + "\n")
        answer = self._question(f"Apply this change to {path}? [y]es / [n]o / [a]lways: ")
        if answer == "a":
            self.always_edit = True
        return answer in ("y", "a")

    def command(self, command: str) -> bool:
        if self.auto or command in self.always_commands:
            return True
        if any(fnmatch.fnmatchcase(command, pattern) for pattern in self.allow):
            self.ui.note(f"$ {command}   (allowed by agent.allow)")
            return True
        answer = self._question(f"Run `{command}`? [y]es / [n]o / [a]lways this command: ")
        if answer == "a":
            self.always_commands.add(command)
        return answer in ("y", "a")

    def tool(self, name: str, summary: str, trusted: bool = False) -> bool:
        if self.auto or trusted or name in self.always_tools:
            return True
        answer = self._question(f"Call {name}({summary})? [y]es / [n]o / [a]lways this tool: ")
        if answer == "a":
            self.always_tools.add(name)
        return answer in ("y", "a")
