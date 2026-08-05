"""Registro de llamadas y transcripciones en SQLite."""
from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
_db_path: Path | None = None


def init(data_dir: Path) -> None:
    global _conn, _db_path
    data_dir.mkdir(parents=True, exist_ok=True)
    _db_path = data_dir / "calls.sqlite3"
    _conn = sqlite3.connect(str(_db_path), check_same_thread=False)
    _conn.execute("""
        CREATE TABLE IF NOT EXISTS calls (
            call_sid   TEXT PRIMARY KEY,
            direction  TEXT NOT NULL,
            from_number TEXT DEFAULT '',
            to_number  TEXT DEFAULT '',
            status     TEXT DEFAULT 'iniciada',
            started_at REAL NOT NULL,
            ended_at   REAL
        )""")
    _conn.execute("""
        CREATE TABLE IF NOT EXISTS transcripts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_sid TEXT NOT NULL,
            role     TEXT NOT NULL,
            text     TEXT NOT NULL,
            ts       REAL NOT NULL
        )""")
    _conn.commit()


def _db() -> sqlite3.Connection:
    if _conn is None:
        raise RuntimeError("calllog.init() no fue llamado")
    return _conn


def record_call_start(call_sid: str, direction: str, from_number: str, to_number: str) -> None:
    with _lock:
        _db().execute(
            "INSERT OR IGNORE INTO calls (call_sid, direction, from_number, to_number, started_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (call_sid, direction, from_number, to_number, time.time()),
        )
        _db().commit()


def record_call_end(call_sid: str, status: str) -> None:
    with _lock:
        _db().execute(
            "UPDATE calls SET status = ?, ended_at = COALESCE(ended_at, ?) WHERE call_sid = ?",
            (status, time.time(), call_sid),
        )
        _db().commit()


def add_utterance(call_sid: str, role: str, text: str) -> None:
    if not text.strip():
        return
    with _lock:
        _db().execute(
            "INSERT INTO transcripts (call_sid, role, text, ts) VALUES (?, ?, ?, ?)",
            (call_sid, role, text.strip(), time.time()),
        )
        _db().commit()


def list_calls(limit: int = 100) -> list[dict]:
    with _lock:
        rows = _db().execute(
            "SELECT call_sid, direction, from_number, to_number, status, started_at, ended_at "
            "FROM calls ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    keys = ("call_sid", "direction", "from_number", "to_number", "status", "started_at", "ended_at")
    return [dict(zip(keys, r)) for r in rows]


def get_transcript(call_sid: str) -> list[dict]:
    with _lock:
        rows = _db().execute(
            "SELECT role, text, ts FROM transcripts WHERE call_sid = ? ORDER BY id",
            (call_sid,),
        ).fetchall()
    return [{"role": r[0], "text": r[1], "ts": r[2]} for r in rows]
