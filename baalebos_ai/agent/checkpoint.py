"""Checkpoints: the state of the project before an agent run, so `ai agent --undo` can put it back.

* **In a git repository** the whole working tree (tracked and untracked, ignored files excluded) is saved as a
  commit object under ``refs/baalebos/checkpoints/<id>``, built through a temporary index: your index, HEAD,
  branches and stash are never touched. Undo restores every file that differs from the checkpoint, including
  changes made by commands the agent ran, and deletes files created since.
* **Elsewhere** the agent's file tools save each file's previous content (or "did not exist") under the data
  directory before the first change to it. Undo restores those files; changes made by commands are not covered.

Undoing first takes a new checkpoint of the current state, so an undo can itself be undone.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

__all__ = ["Checkpoint", "CheckpointError", "create", "changes", "restore"]

REF_PREFIX = "refs/baalebos/checkpoints/"


class CheckpointError(Exception):
    pass


@dataclass
class Checkpoint:
    id: str
    kind: str                 # "git" or "files"
    root: str
    created_at: float
    commit: str = ""          # git: the snapshot commit
    backup_dir: str = ""      # files: where the previous versions are kept
    saved: Dict[str, Optional[str]] = field(default_factory=dict)  # files: rel path -> backup name, None = absent

    def to_meta(self) -> dict:
        return asdict(self)

    @classmethod
    def from_meta(cls, data: dict) -> "Checkpoint":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    # ---- files kind: called by the toolbox before each write ----
    def before_write(self, path: Path) -> None:
        if self.kind != "files":
            return
        rel = os.path.relpath(str(path), self.root)
        if rel in self.saved:
            return
        if path.is_file():
            name = f"{len(self.saved):05d}-{path.name}"
            Path(self.backup_dir).mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(path), str(Path(self.backup_dir) / name))
            self.saved[rel] = name
        else:
            self.saved[rel] = None
        self._write_manifest()

    def _write_manifest(self) -> None:
        Path(self.backup_dir).mkdir(parents=True, exist_ok=True)
        (Path(self.backup_dir) / "manifest.json").write_text(json.dumps(self.to_meta(), indent=1), encoding="utf-8")


def _git(root: Path, *args: str, env: Optional[dict] = None, check: bool = True) -> str:
    try:
        out = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, timeout=120,
                             env={**os.environ, **(env or {})})
    except (OSError, subprocess.SubprocessError) as exc:
        raise CheckpointError(f"git {args[0]} failed: {exc}") from exc
    if check and out.returncode != 0:
        raise CheckpointError(f"git {args[0]} failed: {out.stderr.strip()[:300]}")
    return out.stdout


def _is_git(root: Path) -> bool:
    try:
        return _git(root, "rev-parse", "--show-toplevel").strip() == str(root.resolve())
    except CheckpointError:
        return False


def _snapshot(root: Path, message: str) -> str:
    """A commit object holding the working tree as it is now (untracked files included, ignored excluded)."""
    index = _git(root, "rev-parse", "--git-path", "index").strip()
    index_path = Path(index) if os.path.isabs(index) else root / index
    fd, tmp = tempfile.mkstemp(prefix="baalebos-index-")
    os.close(fd)
    try:
        if index_path.is_file():
            shutil.copy2(str(index_path), tmp)   # a copy of your index: same stat cache, so this stays fast
        else:
            os.unlink(tmp)
        env = {"GIT_INDEX_FILE": tmp}
        _git(root, "add", "-A", "--", ".", env=env)
        tree = _git(root, "write-tree", env=env).strip()
        head = _git(root, "rev-parse", "-q", "--verify", "HEAD^{commit}", check=False).strip()
        ident = {"GIT_AUTHOR_NAME": "baalebos-ai", "GIT_AUTHOR_EMAIL": "agent@baalebos.invalid",
                 "GIT_COMMITTER_NAME": "baalebos-ai", "GIT_COMMITTER_EMAIL": "agent@baalebos.invalid"}
        return _git(root, "commit-tree", tree, *(["-p", head] if head else []), "-m", message, env=ident).strip()
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def create(root: Path, data_dir: Path, label: str = "agent run") -> Checkpoint:
    root = root.resolve()
    cid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    if _is_git(root):
        commit = _snapshot(root, f"baalebos checkpoint: {label}")
        _git(root, "update-ref", REF_PREFIX + cid, commit)
        return Checkpoint(cid, "git", str(root), time.time(), commit=commit)
    cp = Checkpoint(cid, "files", str(root), time.time(), backup_dir=str(data_dir / "checkpoints" / cid))
    cp._write_manifest()
    return cp


def changes(cp: Checkpoint) -> List[Tuple[str, str]]:
    """(status, path) for what undoing would change: M modified, A created since (will be deleted),
    D deleted since (will be restored)."""
    root = Path(cp.root)
    if cp.kind == "git":
        now = _snapshot(root, "baalebos: compare")
        parts = _git(root, "diff", "--no-renames", "--name-status", "-z", cp.commit, now).split("\0")
        return [(parts[i][0], parts[i + 1]) for i in range(0, len(parts) - 1, 2) if parts[i]]
    result = []
    for rel, backup in cp.saved.items():
        exists = (root / rel).is_file()
        if backup is None:
            if exists:
                result.append(("A", rel))
        elif not exists:
            result.append(("D", rel))
        elif (root / rel).read_bytes() != (Path(cp.backup_dir) / backup).read_bytes():
            result.append(("M", rel))
    return result


def restore(cp: Checkpoint, data_dir: Path) -> Tuple[Checkpoint, List[Tuple[str, str]]]:
    """Put the project back to cp. Returns a checkpoint of the state just before (to redo) and what changed."""
    root = Path(cp.root)
    todo = changes(cp)
    if cp.kind == "git":
        redo = create(root, data_dir, "before undo")
        restore_paths = [p for s, p in todo if s != "A"]
        for chunk in range(0, len(restore_paths), 200):
            _git(root, "restore", "--source", cp.commit, "--worktree", "--", *restore_paths[chunk:chunk + 200])
        for s, p in todo:
            if s == "A":
                try:
                    (root / p).unlink()
                except FileNotFoundError:
                    pass
        return redo, todo
    redo_id = cp.id + "-redo-" + uuid.uuid4().hex[:4]
    redo = Checkpoint(redo_id, "files", str(root), time.time(), backup_dir=str(data_dir / "checkpoints" / redo_id))
    for _status, rel in todo:
        path = root / rel
        redo.before_write(path)
        backup = cp.saved[rel]
        if backup is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(Path(cp.backup_dir) / backup), str(path))
    return redo, todo
