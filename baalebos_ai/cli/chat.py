"""`ai chat`: an interactive conversation, saved to history as you go.

Slash commands: /help /new /model /system /profile /attach /diff /history /save /clear /exit.
Ctrl-C stops an answer and returns to the prompt; Ctrl-D (or /exit) leaves.
"""
from __future__ import annotations

import argparse
import shlex
from typing import Callable, List, Optional

from ..config import Config
from ..context import Context, expand_references, git_diff
from ..exceptions import BaalebosError
from ..profiles import Backend, Options
from ..render import Renderer
from ..sessions import Store, data_dir, trim_messages
from .common import (
    EXIT_OK,
    add_context_flags,
    add_generation_flags,
    add_output_flags,
    backend_for,
    history_enabled,
    load_config,
    resolve_options,
    run_safely,
    system_messages,
)

HELP = """Commands:
  /new                 start a new conversation (the current one stays in history)
  /model [id]          show or set the model (auto = any provider)
  /system [text]       show or replace the system prompt
  /profile [name]      switch to a profile from config.toml (none = the gateway)
  /attach <@paths>     attach files to your next message
  /diff [which]        attach a git diff (staged, all, or a range) to your next message
  /history             list recent conversations;  /resume <id> to switch to one
  /save <file>         write this conversation to a Markdown file
  /clear               clear the screen
  /exit                leave (or Ctrl-D)
Prefix a line with \\ to send it as text even if it starts with /."""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai chat", description="Interactive conversation with the gateway.")
    add_generation_flags(p)
    add_context_flags(p)
    add_output_flags(p)
    p.add_argument("--resume", type=int, metavar="ID", help="continue conversation ID (see `ai history`)")
    p.add_argument("-c", "--continue", dest="cont", action="store_true", help="continue the most recent conversation")
    return p


def _readline_setup() -> None:
    try:
        import readline
    except ImportError:  # Windows without pyreadline: plain input() still works
        return
    path = data_dir() / "chat_history"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        readline.read_history_file(str(path))
    except OSError:
        pass
    readline.set_history_length(1000)
    import atexit

    def save() -> None:
        try:
            readline.write_history_file(str(path))
        except OSError:
            pass
    atexit.register(save)


class ChatSession:
    def __init__(self, args: argparse.Namespace, cfg: Config, opts: Options, ui: Renderer,
                 read: Callable[[str], str] = input, store: Optional[Store] = None):
        self.args, self.cfg, self.opts, self.ui, self.read = args, cfg, opts, ui, read
        self.save = history_enabled(args, cfg)
        self.store = store if store is not None else (Store() if self.save or args.cont or args.resume else None)
        self.backend: Backend = backend_for(args, cfg, opts, ui)
        self.session_id: Optional[int] = None
        self.messages: List[dict] = []
        self.pending = Context()
        self._load_initial()

    def _load_initial(self) -> None:
        sid = None
        if self.args.resume and self.store:
            sid = self.args.resume if self.store.get(self.args.resume) else None
            if sid is None:
                self.ui.warn(f"No conversation {self.args.resume}; starting a new one.")
        elif self.args.cont and self.store:
            last = self.store.latest(kind="chat")
            sid = last.id if last else None
        if sid is not None:
            self.session_id = sid
            self.messages = self.store.messages(sid)
            self.ui.note(f"Continuing conversation {sid} ({len(self.messages)} messages).")
        else:
            self.messages = system_messages(self.opts, self.args)

    # ---- slash commands ----
    def command(self, line: str) -> bool:
        """Run a /command. False means leave."""
        name, _, rest = line[1:].partition(" ")
        rest = rest.strip()
        if name in ("exit", "quit", "q"):
            return False
        if name in ("help", "h", "?"):
            self.ui.note(HELP)
        elif name == "new":
            self.session_id = None
            self.messages = system_messages(self.opts, self.args)
            self.ui.note("New conversation.")
        elif name == "model":
            if rest:
                self.opts.model = rest
                self._rebuild()
            self.ui.note(f"model: {self.opts.model or 'auto'}")
        elif name == "system":
            if rest:
                self.opts.system = rest
                self.messages = [m for m in self.messages if m.get("role") != "system"]
                self.messages.insert(0, {"role": "system", "content": rest})
            self.ui.note("system: " + (self.opts.system or "(none)"))
        elif name == "profile":
            if rest:
                self.cfg.profile(rest)  # an unknown name raises a clear error and keeps the current backend
            self.args.profile = rest or None
            self._rebuild()
            self.ui.note(f"profile: {rest or '(none: the gateway)'}")
        elif name == "attach":
            for ref in shlex.split(rest):
                expand_references(ref if ref.startswith("@") else "@" + ref, self.pending)
            self._flush_warnings()
            self.ui.note(f"{len(self.pending.attachments)} attachment(s) will go with your next message.")
        elif name == "diff":
            diff = git_diff(rest or "staged")
            if diff and diff.strip():
                self.pending.add(f"git diff ({rest or 'staged'})", diff)
                self.ui.note("The diff will go with your next message.")
            else:
                self.ui.warn("No diff (empty, or not a git repository).")
        elif name == "history":
            if self.store:
                for s in self.store.list(10):
                    self.ui.note(f"{s.id:>5}  {s.messages:>3} msgs  {s.title}")
        elif name == "resume":
            if self.store and rest.isdigit() and self.store.get(int(rest)):
                self.session_id = int(rest)
                self.messages = self.store.messages(self.session_id)
                self.ui.note(f"Switched to conversation {rest}.")
            else:
                self.ui.warn("Usage: /resume <id> (see /history)")
        elif name == "save":
            if not rest:
                self.ui.warn("Usage: /save <file.md>")
            else:
                from .commands import export_markdown
                with open(rest, "w", encoding="utf-8") as fh:
                    fh.write(export_markdown(self.messages))
                self.ui.note(f"Saved to {rest}.")
        elif name == "clear":
            self.ui.out.write("\033[2J\033[H" if self.ui.rich else "\n" * 3)
        else:
            self.ui.warn(f"Unknown command /{name}. Type /help.")
        return True

    def _rebuild(self) -> None:
        backend = backend_for(self.args, self.cfg, self.opts, self.ui)
        self.backend.close()
        self.backend = backend

    def _flush_warnings(self) -> None:
        for w in self.pending.warnings:
            self.ui.warn(w)
        self.pending.warnings.clear()

    # ---- one turn ----
    def turn(self, text: str) -> None:
        ctx = self.pending
        expand_references(text, ctx)
        self._flush_warnings()
        content = text + ("\n\n" + ctx.render() if ctx else "")
        self.pending = Context()
        user = {"role": "user", "content": content}
        convo = trim_messages(self.messages + [user])
        try:
            answer = self.ui.stream(self.backend.stream(convo))
        except KeyboardInterrupt:
            self.ui.warn("(stopped)")
            return
        self.messages += [user, {"role": "assistant", "content": answer}]
        if self.save and self.store:
            if self.session_id is None:
                self.session_id = self.store.create("chat", title=text, model=self.opts.model or "")
                self.store.append(self.session_id, *[m for m in self.messages[:-2] if m.get("role") == "system"])
            self.store.append(self.session_id, user, self.messages[-1])

    def loop(self) -> int:
        self.ui.note("Baalebos AI chat. /help for commands, Ctrl-D to leave.")
        while True:
            try:
                line = self.read("› ").strip()
            except EOFError:
                self.ui.out.write("\n")
                return EXIT_OK
            except KeyboardInterrupt:
                self.ui.out.write("\n")
                continue
            if not line:
                continue
            if line.startswith("/"):
                try:
                    if not self.command(line):
                        return EXIT_OK
                except (BaalebosError, OSError) as exc:
                    self.ui.error(str(exc))
                continue
            if line.startswith("\\"):
                line = line[1:]
            try:
                self.turn(line)
            except BaalebosError as exc:  # report and keep the session open
                self.ui.error(f"{type(exc).__name__.replace('Baalebos', '')}: {exc}")

    def close(self) -> None:
        self.backend.close()
        if self.store:
            self.store.close()


def run_chat(args: argparse.Namespace, cfg: Config, opts: Options, ui: Renderer) -> int:
    for name, default in (("resume", None), ("cont", False), ("profile", None)):
        if not hasattr(args, name):
            setattr(args, name, default)

    def go() -> int:
        _readline_setup()
        session = ChatSession(args, cfg, opts, ui)
        try:
            return session.loop()
        finally:
            session.close()
    return run_safely(ui, go)


def main(argv: List[str]) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config()
    opts = resolve_options(args, cfg)
    return run_chat(args, cfg, opts, Renderer(opts.render))
