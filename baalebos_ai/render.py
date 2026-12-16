"""Terminal output. Markdown and highlighted code through `rich` when stdout is a terminal and `rich` is installed
(``pip install "baalebos-ai[cli]"``); plain text otherwise, so ``ai ... | cat`` and scripts never see escape codes.

``render`` setting: ``auto`` (default), ``rich`` or ``plain``. ``NO_COLOR`` (https://no-color.org) and
``--plain`` force plain text.
"""
from __future__ import annotations

import contextlib
import os
import sys
from typing import IO, Iterable, Iterator, Optional

__all__ = ["Renderer", "rich_available", "use_rich"]

RENDER_MODES = ("auto", "rich", "plain")


def rich_available() -> bool:
    try:
        import rich  # noqa: F401
    except ImportError:
        return False
    return True


def use_rich(mode: str = "auto", stream: Optional[IO[str]] = None) -> bool:
    stream = stream or sys.stdout
    if mode == "plain" or os.getenv("NO_COLOR"):
        return False
    try:
        tty = stream.isatty()
    except (AttributeError, ValueError):
        tty = False
    if not tty:  # never decorate a pipe or a file, even when asked: `ai ... > out.md` must stay clean
        return False
    return rich_available()


class Renderer:
    """Prints answers (whole or streamed), notes and errors."""

    def __init__(self, mode: str = "auto", out: Optional[IO[str]] = None, err: Optional[IO[str]] = None):
        self.out = out or sys.stdout
        self.err = err or sys.stderr
        self.rich = use_rich(mode, self.out)
        self._console = None
        if self.rich:
            from rich.console import Console
            self._console = Console(file=self.out, highlight=False, soft_wrap=False)

    # ---- answers ----
    def answer(self, text: str) -> None:
        if self._console is not None:
            from rich.markdown import Markdown
            self._console.print(Markdown(text, code_theme="monokai"))
            return
        self.out.write("\n" + text + "\n\n")
        self.out.flush()

    def stream(self, pieces: Iterable[str]) -> str:
        """Show the answer as it arrives and return it whole. If the answer breaks off, what arrived stays
        on screen and the exception propagates."""
        if self._console is not None:
            return self._stream_rich(pieces)
        out, started, parts = self.out, False, []
        try:
            for piece in pieces:
                if not started:
                    out.write("\n")
                    started = True
                out.write(piece)
                out.flush()
                parts.append(piece)
        finally:
            if started:
                out.write("\n\n")
                out.flush()
        return "".join(parts)

    def _stream_rich(self, pieces: Iterable[str]) -> str:
        from rich.live import Live
        from rich.markdown import Markdown
        parts = []
        with Live(Markdown(""), console=self._console, refresh_per_second=10, vertical_overflow="visible") as live:
            for piece in pieces:
                parts.append(piece)
                live.update(Markdown("".join(parts), code_theme="monokai"))
        return "".join(parts)

    @contextlib.contextmanager
    def status(self, text: str) -> Iterator[None]:
        """A spinner on stderr while something slow runs (rich on a terminal only; nothing otherwise)."""
        if self.rich and use_rich("auto", self.err):
            from rich.console import Console
            with Console(file=self.err).status(text, spinner="dots"):
                yield
        else:
            yield

    # ---- everything else goes to stderr, so stdout carries only the answer ----
    def note(self, text: str) -> None:
        self._err(text, "dim")

    def warn(self, text: str) -> None:
        self._err(text, "yellow")

    def error(self, text: str) -> None:
        self._err(text, "red")

    def _err(self, text: str, style: str) -> None:
        if self.rich and use_rich("auto", self.err):
            from rich.console import Console
            Console(file=self.err, highlight=False).print(text, style=style, markup=False)
        else:
            self.err.write(text + "\n")
            self.err.flush()
