"""The agent's tools, as OpenAI function definitions plus their implementations.

Every path is resolved (symlinks and ``..`` included) and must stay inside the project root; anything else is
refused before it is touched. Results are plain text, capped in size, because they go back to the model.
"""
from __future__ import annotations

import difflib
import fnmatch
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from .permissions import Permissions
from .sandbox import truncate_output

__all__ = ["ToolError", "Toolbox", "ToolProvider", "Workspace"]

MAX_READ_LINES = 2_000
MAX_READ_CHARS = 40_000
MAX_LIST = 300
MAX_MATCHES = 200
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", "dist",
             "build", ".tox", ".ruff_cache", "target"}


class ToolError(Exception):
    """A tool could not do what was asked; the message goes back to the model."""


class ToolProvider(Protocol):
    """Extra tools (e.g. MCP servers): definitions in OpenAI format, and a way to call them."""

    def specs(self) -> List[dict]: ...

    def owns(self, name: str) -> bool: ...

    def call(self, name: str, arguments: Dict[str, Any], permissions: Permissions) -> str: ...


class Workspace:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def resolve(self, path: str) -> Path:
        if not isinstance(path, str) or not path.strip():
            raise ToolError("path is required")
        candidate = Path(path.strip())
        if not candidate.is_absolute():
            candidate = self.root / candidate
        resolved = candidate.resolve()
        if resolved != self.root and self.root not in resolved.parents:
            raise ToolError(f"{path} is outside the project folder ({self.root}); only files inside it are allowed")
        return resolved

    def rel(self, path: Path) -> str:
        try:
            return str(path.relative_to(self.root)) or "."
        except ValueError:
            return str(path)


def _schema(props: Dict[str, dict], required: List[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def _str(desc: str) -> dict:
    return {"type": "string", "description": desc}


def _int(desc: str) -> dict:
    return {"type": "integer", "description": desc}


SPECS: List[dict] = [
    {"name": "read_file", "description": "Read a text file (line-numbered). Use start_line/end_line for big files.",
     "parameters": _schema({"path": _str("file path, relative to the project root"),
                            "start_line": _int("first line, from 1"), "end_line": _int("last line, inclusive")},
                           ["path"])},
    {"name": "list_dir", "description": "List a directory's entries (directories end with /).",
     "parameters": _schema({"path": _str("directory, default the project root")}, [])},
    {"name": "glob", "description": "Find files by glob pattern, e.g. 'src/**/*.py'.",
     "parameters": _schema({"pattern": _str("glob pattern relative to the project root")}, ["pattern"])},
    {"name": "grep", "description": "Search file contents with a regular expression. Returns path:line: text.",
     "parameters": _schema({"pattern": _str("Python regular expression"),
                            "path": _str("file or directory to search, default the whole project"),
                            "include": _str("only files matching this glob, e.g. '*.py'"),
                            "ignore_case": {"type": "boolean"}}, ["pattern"])},
    {"name": "edit_file",
     "description": "Replace old_text with new_text in a file. old_text must appear exactly once (include enough "
                    "surrounding lines to make it unique) unless replace_all is true.",
     "parameters": _schema({"path": _str("file to edit"), "old_text": _str("exact text to replace"),
                            "new_text": _str("replacement text"), "replace_all": {"type": "boolean"}},
                           ["path", "old_text", "new_text"])},
    {"name": "apply_patch",
     "description": "Apply a unified diff (as `git diff` or `diff -u` prints it) to one or more files, all or "
                    "nothing. Best for several changes at once. Use '--- /dev/null' to create a file and "
                    "'+++ /dev/null' to delete one. Hunks need a few unchanged context lines; line numbers may be "
                    "approximate.",
     "parameters": _schema({"patch": _str("the unified diff")}, ["patch"])},
    {"name": "write_file", "description": "Create a file, or overwrite one completely, with the given content.",
     "parameters": _schema({"path": _str("file to write"), "content": _str("the whole new content")},
                           ["path", "content"])},
    {"name": "run_command",
     "description": "Run a shell command in the project root (tests, linters, builds). Output is truncated.",
     "parameters": _schema({"command": _str("the command line"),
                            "timeout": _int("seconds, default 120, at most 600")}, ["command"])},
    {"name": "git_status", "description": "git status --short --branch.", "parameters": _schema({}, [])},
    {"name": "git_diff", "description": "The uncommitted changes (git diff), optionally only staged ones.",
     "parameters": _schema({"staged": {"type": "boolean"}, "path": _str("limit to this path")}, [])},
]
READ_ONLY = {"read_file", "list_dir", "glob", "grep", "git_status", "git_diff"}


@dataclass
class Activity:
    """What the run changed, for the closing summary."""
    edited: Dict[str, List[int]] = field(default_factory=dict)   # path -> [lines added, lines removed]
    commands: List[str] = field(default_factory=list)
    denied: List[str] = field(default_factory=list)


def line_changes(before: str, after: str) -> Tuple[int, int]:
    """(lines added, lines removed) between two versions of a text, as a diff counts them."""
    added = removed = 0
    matcher = difflib.SequenceMatcher(None, before.splitlines(), after.splitlines(), autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op != "equal":
            removed += i2 - i1
            added += j2 - j1
    return added, removed


def _is_binary(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return b"\0" in fh.read(4096)
    except OSError:
        return False


class Toolbox:
    def __init__(self, workspace: Workspace, runner, permissions: Permissions,
                 providers: Optional[List[ToolProvider]] = None, command_timeout: int = 120,
                 on_event: Optional[Callable[[str, str], None]] = None,
                 before_write: Optional[Callable[[Path], None]] = None, read_only: bool = False):
        self.ws = workspace
        self.before_write = before_write or (lambda path: None)  # e.g. a checkpoint saving the old version
        self.read_only = read_only                                 # --plan: only the READ_ONLY tools
        self.runner = runner
        self.permissions = permissions
        self.providers = providers or []
        self.command_timeout = command_timeout
        self.activity = Activity()
        self.on_event = on_event or (lambda kind, text: None)

    def specs(self) -> List[dict]:
        tools = [{"type": "function", "function": spec} for spec in SPECS
                 if not self.read_only or spec["name"] in READ_ONLY]
        if self.read_only:
            return tools
        for provider in self.providers:
            tools.extend(provider.specs())
        return tools

    def names(self) -> List[str]:
        return [t["function"]["name"] for t in self.specs()]

    def call(self, name: str, arguments: Any) -> str:
        """Run one tool. Never raises for a tool-level problem: the error text is the result, so the model can
        correct itself."""
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except ValueError:
                return f"error: the arguments for {name} are not valid JSON"
        if not isinstance(arguments, dict):
            return f"error: the arguments for {name} must be a JSON object"
        if self.read_only and name not in READ_ONLY:
            return (f"error: {name} is not available while planning; only reading tools are. Finish the plan, "
                    "and it can be executed after the user approves it.")
        for provider in self.providers:
            if provider.owns(name):
                try:
                    return provider.call(name, arguments, self.permissions)
                except Exception as exc:  # noqa: BLE001 - an external tool's failure is the model's to handle
                    return f"error: {exc}"
        handler = getattr(self, f"_t_{name}", None)
        if handler is None:
            return f"error: unknown tool {name!r}. Available: {', '.join(self.names())}"
        try:
            return handler(**arguments)
        except ToolError as exc:
            return f"error: {exc}"
        except TypeError as exc:
            return f"error: bad arguments for {name}: {exc}"
        except OSError as exc:
            return f"error: {exc.strerror or exc}"

    # ---- reading ----
    def _t_read_file(self, path: str, start_line: Optional[int] = None, end_line: Optional[int] = None) -> str:
        p = self.ws.resolve(path)
        if not p.is_file():
            raise ToolError(f"{path} is not a file")
        if _is_binary(p):
            raise ToolError(f"{path} is a binary file")
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(start_line or 1))
        end = min(len(lines), int(end_line or start + MAX_READ_LINES - 1))
        body = "\n".join(f"{n:>6}  {lines[n - 1]}" for n in range(start, end + 1))
        more = f"\n[{len(lines) - end} more lines; read on with start_line={end + 1}]" if end < len(lines) else ""
        if len(body) > MAX_READ_CHARS:
            body = body[:MAX_READ_CHARS] + "\n[... cut at the size limit; read a smaller line range ...]"
        return (body or "(empty file)") + more

    def _t_list_dir(self, path: str = ".") -> str:
        p = self.ws.resolve(path or ".")
        if not p.is_dir():
            raise ToolError(f"{path} is not a directory")
        entries = sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
        names = [e.name + ("/" if e.is_dir() else "") for e in entries if e.name != ".git"]
        extra = f"\n[{len(names) - MAX_LIST} more]" if len(names) > MAX_LIST else ""
        return "\n".join(names[:MAX_LIST]) + extra or "(empty)"

    def _files(self, base: Path) -> List[Path]:
        """Files under base, honouring .gitignore inside a git repository."""
        if base.is_file():
            return [base]
        try:
            out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=str(base), capture_output=True,
                                 text=True, timeout=30)
            if out.returncode == 0:
                return [base / f for f in out.stdout.splitlines() if f]
        except (OSError, subprocess.SubprocessError):
            pass
        found = []
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            found.extend(Path(root) / f for f in files)
        return found

    def _inside(self, path: Path) -> bool:
        """False for a symlink that leads out of the project (it would let a search read files elsewhere)."""
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return resolved == self.ws.root or self.ws.root in resolved.parents

    def _t_glob(self, pattern: str) -> str:
        if not pattern or pattern.startswith("/") or ".." in Path(pattern).parts:
            raise ToolError("use a pattern relative to the project root, without '..'")
        matches = [p for p in self._files(self.ws.root)
                   if (fnmatch.fnmatch(self.ws.rel(p), pattern) or fnmatch.fnmatch(p.name, pattern))
                   and self._inside(p)]
        rels = sorted(self.ws.rel(p) for p in matches)
        extra = f"\n[{len(rels) - MAX_LIST} more]" if len(rels) > MAX_LIST else ""
        return "\n".join(rels[:MAX_LIST]) + extra if rels else "no matches"

    def _t_grep(self, pattern: str, path: str = ".", include: Optional[str] = None,
                ignore_case: bool = False) -> str:
        try:
            rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            raise ToolError(f"invalid regular expression: {exc}") from exc
        base = self.ws.resolve(path or ".")
        hits: List[str] = []
        for f in sorted(self._files(base)):
            if include and not fnmatch.fnmatch(f.name, include):
                continue
            if not f.is_file() or not self._inside(f) or _is_binary(f):
                continue
            try:
                for n, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{self.ws.rel(f)}:{n}: {line.strip()[:240]}")
                        if len(hits) >= MAX_MATCHES:
                            return "\n".join(hits) + f"\n[stopped at {MAX_MATCHES} matches; narrow the search]"
            except OSError:
                continue
        return "\n".join(hits) if hits else "no matches"

    # ---- editing ----
    def _write(self, p: Path, before: str, after: str, action: str) -> str:
        rel = self.ws.rel(p)
        diff = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                            f"a/{rel}", f"b/{rel}"))
        if not diff:
            return f"{rel}: no change"
        if not self.permissions.edit(rel, diff):
            self.activity.denied.append(f"{action} {rel}")
            return f"denied: the user did not approve this change to {rel}. Ask them, or try a different approach."
        self.before_write(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(after, encoding="utf-8")
        added, removed = self._record(rel, before, after)
        self.on_event("edit", rel)
        return f"{action} {rel} (+{added} -{removed} lines)"

    def _record(self, rel: str, before: str, after: str) -> Tuple[int, int]:
        added, removed = line_changes(before, after)
        total = self.activity.edited.setdefault(rel, [0, 0])
        total[0] += added
        total[1] += removed
        return added, removed

    def _t_edit_file(self, path: str, old_text: str, new_text: str, replace_all: bool = False) -> str:
        p = self.ws.resolve(path)
        if not p.is_file():
            raise ToolError(f"{path} does not exist; use write_file to create it")
        before = p.read_text(encoding="utf-8")
        if not old_text:
            raise ToolError("old_text is empty")
        count = before.count(old_text)
        if count == 0:
            raise ToolError(f"old_text was not found in {path}. Read the file again and copy the text exactly "
                            "(whitespace included)")
        if count > 1 and not replace_all:
            raise ToolError(f"old_text appears {count} times in {path}; include more surrounding text, "
                            "or set replace_all")
        after = before.replace(old_text, new_text) if replace_all else before.replace(old_text, new_text, 1)
        return self._write(p, before, after, "edited")

    def _t_write_file(self, path: str, content: str) -> str:
        p = self.ws.resolve(path)
        if p.is_dir():
            raise ToolError(f"{path} is a directory")
        before = p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""
        return self._write(p, before, content, "wrote" if p.exists() else "created")

    def _t_apply_patch(self, patch: str) -> str:
        files = parse_patch(patch)
        changes = []  # (path, before or None, after or None)
        for f in files:
            target = f.new if f.new is not None else f.old
            p = self.ws.resolve(target)
            exists = p.is_file()
            if f.old is None:  # a new file
                if exists:
                    raise ToolError(f"{target} already exists; patch it instead of creating it")
                changes.append((p, None, apply_hunks("", f.hunks, target, f.starts)))
                continue
            src = self.ws.resolve(f.old)
            if not src.is_file():
                raise ToolError(f"{f.old} does not exist")
            before = src.read_text(encoding="utf-8")
            if f.new is None:
                changes.append((src, before, None))
                continue
            after = apply_hunks(before, f.hunks, f.old, f.starts)
            if src != p:  # a rename
                changes.append((src, before, None))
                changes.append((p, None, after))
            else:
                changes.append((p, before, after))
        rels = [self.ws.rel(p) for p, _, _ in changes]
        diff = "".join("".join(difflib.unified_diff((b or "").splitlines(True), (a or "").splitlines(True),
                                                    "/dev/null" if b is None else f"a/{r}",
                                                    "/dev/null" if a is None else f"b/{r}"))
                       for (_, b, a), r in zip(changes, rels))
        if not diff:
            return "the patch changes nothing"
        label = rels[0] if len(rels) == 1 else f"{len(rels)} files ({', '.join(rels)})"
        if not self.permissions.edit(label, diff):
            self.activity.denied.append(f"patch {label}")
            return f"denied: the user did not approve this patch to {label}. Ask them, or try a different approach."
        for (p, before, after), rel in zip(changes, rels):
            self.before_write(p)
            if after is None:
                p.unlink()
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(after, encoding="utf-8")
            self._record(rel, before or "", after or "")
            self.on_event("edit", rel)
        summary = ", ".join(f"{r} ({'deleted' if a is None else 'created' if b is None else 'patched'})"
                            for (_, b, a), r in zip(changes, rels))
        return f"applied: {summary}"

    # ---- commands ----
    def _t_run_command(self, command: str, timeout: Optional[int] = None) -> str:
        command = (command or "").strip()
        if not command:
            raise ToolError("command is empty")
        if not self.permissions.command(command):
            self.activity.denied.append(f"run {command}")
            return "denied: the user did not approve this command. Ask them, or try something else."
        seconds = max(1, min(int(timeout or self.command_timeout), 600))
        self.on_event("command", command)
        self.activity.commands.append(command)
        return self.runner.run(command, seconds).render()

    def _git(self, *args: str) -> str:
        try:
            out = subprocess.run(["git", "--no-pager", *args], cwd=str(self.ws.root), capture_output=True, text=True,
                                 timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ToolError(f"git failed: {exc}") from exc
        if out.returncode != 0:
            raise ToolError(out.stderr.strip()[:500] or "not a git repository")
        return truncate_output(out.stdout) or "(no output)"

    def _t_git_status(self) -> str:
        return self._git("status", "--short", "--branch")

    def _t_git_diff(self, staged: bool = False, path: Optional[str] = None) -> str:
        args = ["diff", "--no-color", "--no-ext-diff"] + (["--staged"] if staged else [])
        if path:
            args += ["--", self.ws.rel(self.ws.resolve(path))]
        return self._git(*args)


# ---- unified diffs ------------------------------------------------------------------------------------------
@dataclass
class FilePatch:
    old: Optional[str]                  # None: the file is created
    new: Optional[str]                  # None: the file is deleted
    hunks: List[List[str]] = field(default_factory=list)   # lines starting with ' ', '-' or '+'
    starts: List[int] = field(default_factory=list)        # each hunk's old start line, 0 when unknown


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")


def _patch_path(line: str) -> Optional[str]:
    path = line[4:].split("\t")[0].strip()
    if path == "/dev/null":
        return None
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return path[2:] if path[:2] in ("a/", "b/") else path


def parse_patch(text: str) -> List[FilePatch]:
    """The files and hunks of a unified diff. Headers other than ---/+++/@@ (diff --git, index) are ignored."""
    files: List[FilePatch] = []
    lines = (text or "").replace("\r\n", "\n").split("\n")
    i = 0
    current: Optional[FilePatch] = None
    while i < len(lines):
        line = lines[i]
        if line.startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ "):
            current = FilePatch(_patch_path(line), _patch_path(lines[i + 1]))
            files.append(current)
            i += 2
            continue
        m = _HUNK.match(line)
        if m and current is not None:
            current.hunks.append([])
            current.starts.append(int(m.group(1)))
        elif line.startswith("@@") and current is not None:  # "@@" without numbers: position unknown
            current.hunks.append([])
            current.starts.append(0)
        elif current is not None and current.hunks and line[:1] in (" ", "-", "+"):
            current.hunks[-1].append(line)
        elif current is not None and current.hunks and line == "" and i + 1 < len(lines) \
                and lines[i + 1][:1] in (" ", "-", "+") and not lines[i + 1].startswith(("--- ", "+++ ")):
            current.hunks[-1].append(" ")  # an empty context line whose leading space was lost
        i += 1
    if not files:
        raise ToolError("no file headers found: the patch needs '--- a/path' and '+++ b/path' lines")
    for f in files:
        if not f.hunks or not any(f.hunks):
            if f.new is None and f.old is not None:
                continue  # a deletion may come without hunks
            raise ToolError(f"no hunks for {f.new or f.old}: each change needs an '@@ ... @@' header and lines")
    return files


def _find(lines: List[str], block: List[str], hint: int, loose: bool) -> int:
    """Where block occurs in lines: at the hinted line if it matches there, else its only occurrence; -1 if none
    or ambiguous."""
    norm = (lambda s: s.rstrip()) if loose else (lambda s: s)
    want = [norm(b) for b in block]
    n = len(block)

    def at(i: int) -> bool:
        return all(norm(lines[i + k]) == want[k] for k in range(n))
    if 0 <= hint <= len(lines) - n and at(hint):
        return hint
    found = [i for i in range(len(lines) - n + 1) if at(i)]
    return found[0] if len(found) == 1 else (-2 if found else -1)


def apply_hunks(text: str, hunks: List[List[str]], name: str, starts: Optional[List[int]] = None) -> str:
    """text with every hunk applied, or ToolError naming the hunk that does not fit. Nothing is written here."""
    newline = text.endswith("\n") or not text
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    offset = 0
    for h, hunk in enumerate(hunks):
        old = [ln[1:] for ln in hunk if ln[:1] in (" ", "-")]
        new = [ln[1:] for ln in hunk if ln[:1] in (" ", "+")]
        raw = (starts or [0] * len(hunks))[h]
        hint = max(raw - 1, 0) + offset
        if not old:  # pure insertion: "@@ -N,0 ..." inserts after line N
            pos = max(0, min(len(lines), raw + offset)) if raw or not lines else len(lines)
        else:
            pos = _find(lines, old, hint, loose=False)
            if pos < 0:
                pos = _find(lines, old, hint, loose=True)
            if pos == -2:
                raise ToolError(f"hunk {h + 1} for {name} matches several places; add more context lines")
            if pos < 0:
                raise ToolError(f"hunk {h + 1} for {name} does not match the file: its context and '-' lines "
                                "must be copied exactly. Read the file again, or use edit_file")
        lines[pos:pos + len(old)] = new
        offset += len(new) - len(old)
    return "\n".join(lines) + ("\n" if newline and lines else "")
