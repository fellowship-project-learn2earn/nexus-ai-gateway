"""Conversation history for the CLI: one SQLite file at ``$XDG_DATA_HOME/baalebos_ai/history.db``
(``~/.local/share/baalebos_ai/history.db``; ``$BAALEBOS_DATA_DIR`` moves it).

A session is a titled conversation (``ai chat``, ``ai -c``, ``ai agent``). Messages are stored as OpenAI chat
messages, so a session can be replayed to /v1 as-is. Nothing leaves the machine except what you send.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = ["Session", "Store", "data_dir", "trim_messages"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL DEFAULT 'chat',
    cwd        TEXT NOT NULL DEFAULT '',
    model      TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    message    TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages (session_id, id);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions (updated_at);
"""


def data_dir() -> Path:
    override = os.getenv("BAALEBOS_DATA_DIR")
    if override:
        return Path(override)
    base = os.getenv("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "baalebos_ai"


@dataclass
class Session:
    id: int
    title: str
    kind: str
    cwd: str
    model: str
    created_at: float
    updated_at: float
    messages: int = 0


def _title(text: str) -> str:
    line = " ".join(str(text).split())
    return line[:60] + ("…" if len(line) > 60 else "")


class Store:
    def __init__(self, path: Optional[Path] = None):
        self.path = path or data_dir() / "history.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        new = not self.path.exists()
        self._db = sqlite3.connect(str(self.path))
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(_SCHEMA)
        columns = {r["name"] for r in self._db.execute("PRAGMA table_info(sessions)")}
        if "meta" not in columns:  # added in 1.4.0 (checkpoints); older files are upgraded in place
            with self._db:
                self._db.execute("ALTER TABLE sessions ADD COLUMN meta TEXT NOT NULL DEFAULT '{}'")
        if new:
            try:
                os.chmod(self.path, 0o600)  # conversations are private
            except OSError:
                pass

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- sessions ----
    def create(self, kind: str = "chat", title: str = "", cwd: str = "", model: str = "") -> int:
        now = time.time()
        with self._db:
            cur = self._db.execute(
                "INSERT INTO sessions (title, kind, cwd, model, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (_title(title), kind, cwd or os.getcwd(), model, now, now))
        return int(cur.lastrowid)

    def _row(self, row) -> Session:
        return Session(row["id"], row["title"], row["kind"], row["cwd"], row["model"], row["created_at"],
                       row["updated_at"], row["n"] if "n" in row.keys() else 0)

    def get(self, session_id: int) -> Optional[Session]:
        row = self._db.execute(
            "SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS n "
            "FROM sessions s WHERE s.id = ?", (session_id,)).fetchone()
        return self._row(row) if row else None

    def latest(self, kind: Optional[str] = None) -> Optional[Session]:
        sql = "SELECT id FROM sessions" + (" WHERE kind = ?" if kind else "") + " ORDER BY updated_at DESC, id DESC"
        row = self._db.execute(sql + " LIMIT 1", (kind,) if kind else ()).fetchone()
        return self.get(row["id"]) if row else None

    def list(self, limit: int = 20, kind: Optional[str] = None) -> List[Session]:
        sql = ("SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS n FROM sessions s"
               + (" WHERE s.kind = ?" if kind else "") + " ORDER BY s.updated_at DESC, s.id DESC LIMIT ?")
        params = (kind, limit) if kind else (limit,)
        return [self._row(r) for r in self._db.execute(sql, params)]

    def delete(self, session_id: int) -> bool:
        with self._db:
            return self._db.execute("DELETE FROM sessions WHERE id = ?", (session_id,)).rowcount > 0

    def clear(self) -> int:
        with self._db:
            return self._db.execute("DELETE FROM sessions").rowcount

    def rename(self, session_id: int, title: str) -> None:
        with self._db:
            self._db.execute("UPDATE sessions SET title = ? WHERE id = ?", (_title(title), session_id))

    # ---- per-session metadata (e.g. the agent's checkpoint) ----
    def meta(self, session_id: int) -> Dict[str, Any]:
        row = self._db.execute("SELECT meta FROM sessions WHERE id = ?", (session_id,)).fetchone()
        try:
            return dict(json.loads(row["meta"] or "{}")) if row else {}
        except ValueError:
            return {}

    def set_meta(self, session_id: int, **values: Any) -> None:
        merged = {**self.meta(session_id), **values}
        with self._db:
            self._db.execute("UPDATE sessions SET meta = ? WHERE id = ?", (json.dumps(merged), session_id))

    def find(self, kind: str, cwd: str, meta_key: str) -> Optional[Session]:
        """The newest session of this kind, started in cwd, whose metadata has meta_key."""
        for row in self._db.execute("SELECT id, meta FROM sessions WHERE kind = ? AND cwd = ? ORDER BY id DESC",
                                    (kind, cwd)):
            try:
                if meta_key in json.loads(row["meta"] or "{}"):
                    return self.get(row["id"])
            except ValueError:
                continue
        return None

    # ---- messages ----
    def append(self, session_id: int, *messages: Dict[str, Any]) -> None:
        now = time.time()
        with self._db:
            self._db.executemany("INSERT INTO messages (session_id, message, created_at) VALUES (?, ?, ?)",
                                 [(session_id, json.dumps(m, ensure_ascii=False), now) for m in messages])
            self._db.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            first_user = next((m for m in messages if m.get("role") == "user"), None)
            if first_user:
                self._db.execute("UPDATE sessions SET title = ? WHERE id = ? AND title = ''",
                                 (_title(_text(first_user.get("content"))), session_id))

    def messages(self, session_id: int) -> List[Dict[str, Any]]:
        rows = self._db.execute("SELECT message FROM messages WHERE session_id = ? ORDER BY id", (session_id,))
        return [json.loads(r["message"]) for r in rows]


def _text(content: Any) -> str:
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return "" if content is None else str(content)


def trim_messages(messages: List[Dict[str, Any]], max_chars: int = 60_000) -> List[Dict[str, Any]]:
    """Keep the system messages and the most recent turns that fit in max_chars. The newest message is always
    kept, and a tool result is never kept without the assistant message that asked for it."""
    system = [m for m in messages if m.get("role") == "system"]
    rest = [m for m in messages if m.get("role") != "system"]
    budget = max_chars - sum(len(_text(m.get("content"))) for m in system)
    kept: List[Dict[str, Any]] = []
    for m in reversed(rest):
        size = len(_text(m.get("content"))) + len(json.dumps(m.get("tool_calls") or ""))
        if kept and size > budget:
            break
        kept.append(m)
        budget -= size
    kept.reverse()
    while kept and kept[0].get("role") == "tool":  # orphaned tool results confuse every provider
        kept.pop(0)
    return system + kept
