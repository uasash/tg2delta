"""Состояние моста в SQLite: маппинг чатов, курсоры, дедупликация."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_map (
    tg_chat_id INTEGER PRIMARY KEY,
    dc_chat_id INTEGER NOT NULL UNIQUE,
    title      TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tg_cursor (
    tg_chat_id      INTEGER PRIMARY KEY,
    last_message_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dc_seen (
    dc_msg_id INTEGER PRIMARY KEY,
    seen_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts (
    tg_user_id   INTEGER PRIMARY KEY,
    display_name TEXT,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS email_quota (
    day  TEXT PRIMARY KEY,
    sent INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS msg_map (
    tg_chat_id INTEGER NOT NULL,
    tg_msg_id  INTEGER NOT NULL,
    dc_msg_id  INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (tg_chat_id, tg_msg_id)
);
CREATE INDEX IF NOT EXISTS msg_map_dc ON msg_map (dc_msg_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class BridgeDB:
    """Потокобезопасная обёртка над SQLite.

    К базе обращаются и поток событий Delta Chat, и воркер TDLib,
    поэтому все операции сериализованы одним замком.
    """

    def __init__(self, path) -> None:
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- chat_map ---

    def get_dc_chat(self, tg_chat_id: int) -> Optional[int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT dc_chat_id FROM chat_map WHERE tg_chat_id = ?", (tg_chat_id,)
            ).fetchone()
        return row[0] if row else None

    def get_tg_chat(self, dc_chat_id: int) -> Optional[int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT tg_chat_id FROM chat_map WHERE dc_chat_id = ?", (dc_chat_id,)
            ).fetchone()
        return row[0] if row else None

    def map_chats(self, tg_chat_id: int, dc_chat_id: int, title: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO chat_map (tg_chat_id, dc_chat_id, title, created_at)"
                " VALUES (?, ?, ?, ?)",
                (tg_chat_id, dc_chat_id, title, _now()),
            )

    def all_mappings(self) -> list:
        with self._lock:
            rows = self._conn.execute(
                "SELECT tg_chat_id, dc_chat_id, title FROM chat_map"
            ).fetchall()
        return rows

    # --- tg_cursor ---

    def get_cursor(self, tg_chat_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_message_id FROM tg_cursor WHERE tg_chat_id = ?", (tg_chat_id,)
            ).fetchone()
        return row[0] if row else 0

    def advance_cursor(self, tg_chat_id: int, message_id: int) -> None:
        """Сдвинуть курсор вперёд; назад курсор не двигается."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO tg_cursor (tg_chat_id, last_message_id) VALUES (?, ?)"
                " ON CONFLICT(tg_chat_id) DO UPDATE SET last_message_id = excluded.last_message_id"
                " WHERE excluded.last_message_id > tg_cursor.last_message_id",
                (tg_chat_id, message_id),
            )

    # --- dc_seen ---

    def is_dc_seen(self, dc_msg_id: int) -> bool:
        """Было ли сообщение Delta Chat уже обработано."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM dc_seen WHERE dc_msg_id = ?", (dc_msg_id,)
            ).fetchone()
        return row is not None

    def mark_dc_seen(self, dc_msg_id: int) -> None:
        """Отметить сообщение Delta Chat обработанным.

        Вызывать только ПОСЛЕ успешной отправки в Telegram: если пометить
        раньше и упасть между пометкой и отправкой, сообщение потеряется
        (дедуп молча пропустит его после рестарта).
        """
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO dc_seen (dc_msg_id, seen_at) VALUES (?, ?)",
                (dc_msg_id, _now()),
            )

    # --- email_quota ---

    def emails_sent_today(self) -> int:
        day = datetime.now(timezone.utc).date().isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT sent FROM email_quota WHERE day = ?", (day,)
            ).fetchone()
        return row[0] if row else 0

    def record_email_sent(self) -> None:
        day = datetime.now(timezone.utc).date().isoformat()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO email_quota (day, sent) VALUES (?, 1)"
                " ON CONFLICT(day) DO UPDATE SET sent = sent + 1",
                (day,),
            )

    # --- msg_map: соответствие сообщений для точных reply ---
    # Запись создаётся ТОЛЬКО для сообщений, ушедших отдельным письмом /
    # отдельным телеграм-сообщением (не в дайджесте) — reply без догадок.

    def save_msg_map(self, tg_chat_id: int, tg_msg_id: int, dc_msg_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO msg_map (tg_chat_id, tg_msg_id, dc_msg_id, created_at)"
                " VALUES (?, ?, ?, ?)",
                (tg_chat_id, tg_msg_id, dc_msg_id, _now()),
            )

    def get_dc_msg(self, tg_chat_id: int, tg_msg_id: int) -> Optional[int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT dc_msg_id FROM msg_map WHERE tg_chat_id = ? AND tg_msg_id = ?",
                (tg_chat_id, tg_msg_id),
            ).fetchone()
        return row[0] if row else None

    def get_tg_msg(self, dc_msg_id: int) -> Optional[tuple]:
        """(tg_chat_id, tg_msg_id) для письма Delta Chat или None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT tg_chat_id, tg_msg_id FROM msg_map WHERE dc_msg_id = ?",
                (dc_msg_id,),
            ).fetchone()
        return (row[0], row[1]) if row else None

    def update_tg_msg_id(self, tg_chat_id: int, old_msg_id: int, new_msg_id: int) -> None:
        """TDLib заменил временный id отправленного сообщения на настоящий."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE msg_map SET tg_msg_id = ? WHERE tg_chat_id = ? AND tg_msg_id = ?",
                (new_msg_id, tg_chat_id, old_msg_id),
            )

    def prune_msg_map(self, keep_days: int = 14) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM msg_map WHERE created_at < ?", (cutoff,))

    # --- settings ---

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return row[0] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )

    # --- contacts ---

    def get_contact_name(self, tg_user_id: int) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT display_name FROM contacts WHERE tg_user_id = ?", (tg_user_id,)
            ).fetchone()
        return row[0] if row else None

    def save_contact_name(self, tg_user_id: int, display_name: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO contacts (tg_user_id, display_name, updated_at)"
                " VALUES (?, ?, ?)",
                (tg_user_id, display_name, _now()),
            )
