"""SQLite storage for users' sticker packs and preferences."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Pack:
    id: int
    user_id: int
    name: str  # Telegram's short name, used in t.me/addstickers/<name>
    title: str

    @property
    def link(self) -> str:
        return f"https://t.me/addstickers/{self.name}"


class Storage:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS packs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    user_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS packs_user ON packs(user_id);
                CREATE TABLE IF NOT EXISTS settings (
                    user_id INTEGER PRIMARY KEY,
                    fit TEXT NOT NULL
                );
                """
            )

    def add_pack(self, user_id: int, name: str, title: str) -> Pack:
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT INTO packs (name, user_id, title) VALUES (?, ?, ?)",
                (name, user_id, title),
            )
        return Pack(cur.lastrowid, user_id, name, title)

    def list_packs(self, user_id: int) -> list[Pack]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, user_id, name, title FROM packs WHERE user_id = ? ORDER BY id",
                (user_id,),
            ).fetchall()
        return [Pack(*row) for row in rows]

    def get_pack(self, user_id: int, pack_id: int) -> Pack | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, user_id, name, title FROM packs WHERE user_id = ? AND id = ?",
                (user_id, pack_id),
            ).fetchone()
        return Pack(*row) if row else None

    def find_pack_by_name(self, user_id: int, name: str) -> Pack | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, user_id, name, title FROM packs WHERE user_id = ? AND name = ?",
                (user_id, name),
            ).fetchone()
        return Pack(*row) if row else None

    def remove_pack(self, user_id: int, pack_id: int) -> bool:
        with self._lock, self._db:
            cur = self._db.execute(
                "DELETE FROM packs WHERE user_id = ? AND id = ?", (user_id, pack_id)
            )
        return cur.rowcount > 0

    def get_fit(self, user_id: int, default: str) -> str:
        with self._lock:
            row = self._db.execute(
                "SELECT fit FROM settings WHERE user_id = ?", (user_id,)
            ).fetchone()
        return row[0] if row else default

    def set_fit(self, user_id: int, fit: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO settings (user_id, fit) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET fit = excluded.fit",
                (user_id, fit),
            )

    def close(self) -> None:
        self._db.close()
