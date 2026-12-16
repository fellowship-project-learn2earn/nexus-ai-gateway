"""Context the CLI attaches to a prompt: files named with ``@path``, git diffs, a repository outline, and the
project's own conventions (``AGENTS.md`` / ``.ai.md``).

Everything here is local and read-only. Sizes are capped, and a cut is always marked in the text sent, so the
model (and you, with ``--show-context``) can see that something was left out.
"""
from __future__ import annotations

import glob as _glob
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

__all__ = [
    "Attachment",
    "Context",
    "MAX_FILE_CHARS",
    "MAX_TOTAL_CHARS",
    "expand_references",
    "git_diff",
    "git_root",
    "project_instructions",
    "repo_tree",
]

MAX_FILE_CHARS = 60_000
MAX_TOTAL_CHARS = 150_000
MAX_GLOB_FILES = 50
MAX_TREE_LINES = 400
PROJECT_FILES = ("AGENTS.md", ".ai.md")

# @path, @path:10-40, @"path with spaces", @src/**/*.py. An e-mail address (x@y.z) is not a reference: the
# @ must start the word.
_REF = re.compile(r'(?<![\w@])@(?:"([^"]+)"|([^\s"\'`,;()]+))')
_RANGE = re.compile(r"^(.*?):(\d+)(?:-(\d+))?$")


@dataclass
class Attachment:
    label: str
    text: str
    truncated: bool = False

    def render(self) -> str:
        note = "\n[... truncated: the rest of this item was left out to fit the size limit ...]" \
            if self.truncated else ""
        return f"<attachment name={self.label!r}>\n{self.text}{note}\n</attachment>"


@dataclass
class Context:
    attachments: List[Attachment] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def add(self, label: str, text: str, limit: int = MAX_FILE_CHARS) -> None:
        used = sum(len(a.text) for a in self.attachments)
        room = max(0, min(limit, MAX_TOTAL_CHARS - used))
        if room == 0:
            self.warnings.append(f"skipped {label}: the total attachment limit ({MAX_TOTAL_CHARS:,} chars) is used up")
            return
        self.attachments.append(Attachment(label, text[:room], truncated=len(text) > room))
        if len(text) > room:
            self.warnings.append(f"{label} was truncated to {room:,} characters")

    def render(self) -> str:
        return "\n\n".join(a.render() for a in self.attachments)

    def __bool__(self) -> bool:
        return bool(self.attachments)


# ---- files ----------------------------------------------------------------------------------------------
def _is_binary(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return b"\0" in fh.read(4096)
    except OSError:
        return False


def _read_text(path: Path, start: Optional[int], end: Optional[int]) -> str:
    text = path.read_text(encoding="utf-8", errors="replace")
    if start is None:
        return text
    lines = text.splitlines()
    end = end or start
    return "\n".join(f"{n:>5}  {line}" for n, line in enumerate(lines[start - 1:end], start))


def _split_range(ref: str, cwd: Path) -> Tuple[str, Optional[int], Optional[int]]:
    m = _RANGE.match(ref)
    if m and not (cwd / ref).exists():
        start = int(m.group(2))
        end = int(m.group(3)) if m.group(3) else None
        if start >= 1 and (end is None or end >= start):
            return m.group(1), start, end
    return ref, None, None


def _attach_path(ctx: Context, ref: str, cwd: Path) -> bool:
    """Attach one @reference. False when it names nothing (so the text is left as typed)."""
    name, start, end = _split_range(ref, cwd)
    path = Path(os.path.expanduser(name))
    if not path.is_absolute():
        path = cwd / path
    if any(ch in name for ch in "*?["):
        matches = sorted(p for p in _glob.glob(str(path), recursive=True) if Path(p).is_file())
        if not matches:
            return False
        for m in matches[:MAX_GLOB_FILES]:
            _attach_file(ctx, Path(m), cwd, None, None)
        if len(matches) > MAX_GLOB_FILES:
            ctx.warnings.append(f"@{name} matched {len(matches)} files; attached the first {MAX_GLOB_FILES}")
        return True
    if path.is_dir():
        ctx.add(_label(path, cwd) + "/", _list_dir(path))
        return True
    if path.is_file():
        _attach_file(ctx, path, cwd, start, end)
        return True
    return False


def _label(path: Path, cwd: Path) -> str:
    try:
        return str(path.resolve().relative_to(cwd.resolve()))
    except ValueError:
        return str(path)


def _attach_file(ctx: Context, path: Path, cwd: Path, start, end) -> None:
    label = _label(path, cwd) + (f":{start}-{end or start}" if start else "")
    if _is_binary(path):
        ctx.warnings.append(f"skipped {label}: binary file")
        return
    try:
        ctx.add(label, _read_text(path, start, end))
    except OSError as exc:
        ctx.warnings.append(f"skipped {label}: {exc.strerror or exc}")


def _list_dir(path: Path) -> str:
    entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    return "\n".join(p.name + ("/" if p.is_dir() else "") for p in entries[:MAX_TREE_LINES])


def expand_references(prompt: str, ctx: Context, cwd: Optional[Path] = None) -> str:
    """Attach every ``@reference`` in the prompt that names a file, directory or glob. The reference stays in
    the prompt text (so the model knows which attachment you mean); unknown ones are left untouched."""
    cwd = cwd or Path.cwd()
    for m in _REF.finditer(prompt):
        ref = (m.group(1) or m.group(2)).rstrip(".:!?")
        if not _attach_path(ctx, ref, cwd) and ref:
            if "/" in ref or "." in ref:  # looked like a path: say so, rather than silently sending nothing
                ctx.warnings.append(f"@{ref}: no such file")
    return prompt


# ---- git ------------------------------------------------------------------------------------------------
def _git(args: List[str], cwd: Path) -> Optional[str]:
    try:
        out = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout if out.returncode == 0 else None


def git_root(cwd: Optional[Path] = None) -> Optional[Path]:
    out = _git(["rev-parse", "--show-toplevel"], cwd or Path.cwd())
    return Path(out.strip()) if out else None


def git_diff(which: str = "staged", cwd: Optional[Path] = None) -> Optional[str]:
    """``staged`` (git diff --staged), ``all`` (staged and unstaged, against HEAD) or a revision range."""
    cwd = cwd or Path.cwd()
    if which == "staged":
        args = ["diff", "--staged"]
    elif which == "all":
        args = ["diff", "HEAD"]
    else:
        args = ["diff", which]
    return _git(["--no-pager", *args, "--no-color", "--no-ext-diff"], cwd)


def repo_tree(cwd: Optional[Path] = None) -> Optional[str]:
    """The tracked files (git ls-files), or a shallow listing outside git."""
    cwd = cwd or Path.cwd()
    out = _git(["ls-files"], cwd)
    if out is None:
        files = []
        for root, dirs, names in os.walk(cwd):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__"))
            files.extend(os.path.relpath(os.path.join(root, n), cwd) for n in sorted(names))
            if len(files) > MAX_TREE_LINES:
                break
    else:
        files = out.splitlines()
    shown = files[:MAX_TREE_LINES]
    more = f"\n... and {len(files) - len(shown)} more files" if len(files) > len(shown) else ""
    return "\n".join(shown) + more


def project_instructions(cwd: Optional[Path] = None) -> Optional[Tuple[Path, str]]:
    """The nearest AGENTS.md or .ai.md, searching from cwd up to the repository root (or the home directory)."""
    cwd = (cwd or Path.cwd()).resolve()
    stop = git_root(cwd) or Path.home()
    for folder in [cwd, *cwd.parents]:
        for name in PROJECT_FILES:
            path = folder / name
            if path.is_file():
                try:
                    return path, path.read_text(encoding="utf-8", errors="replace")[:MAX_FILE_CHARS]
                except OSError:
                    return None
        if folder == stop:
            break
    return None
