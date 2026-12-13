"""Profile-local index of Hermes sessions created by Wing."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import closing


def _database():
    from plugins.plugin_storage import plugin_db

    db = plugin_db("wing", "sessions.db")
    db.execute(
        """CREATE TABLE IF NOT EXISTS wing_sessions (
            session_id TEXT PRIMARY KEY
        )"""
    )
    return db


def _creator_client():
    try:
        from hermes_cli.plugin_session import session_client

        return session_client()
    except Exception:
        return None


def _valid_session_id(value) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= 256 and len(value) <= 256


def record_session_open(session_id=None, **_):
    client = _creator_client()
    if not isinstance(client, dict) or client.get("name") != "wing":
        return
    if not _valid_session_id(session_id):
        return
    with closing(_database()) as db, db:
        db.execute(
            "INSERT OR IGNORE INTO wing_sessions(session_id) VALUES (?)",
            (session_id,),
        )


def record_session_delete(session_id=None, deleted_ids=None, **_):
    candidates = []
    if _valid_session_id(session_id):
        candidates.append(session_id)
    if isinstance(deleted_ids, Iterable) and not isinstance(deleted_ids, (str, bytes)):
        for item in deleted_ids:
            if _valid_session_id(item):
                candidates.append(item)
    ids = list(dict.fromkeys(candidates))
    if not ids:
        return
    with closing(_database()) as db, db:
        db.executemany(
            "DELETE FROM wing_sessions WHERE session_id = ?",
            [(sid,) for sid in ids],
        )


def list_session_ids() -> list[str]:
    with closing(_database()) as db:
        return [
            row[0]
            for row in db.execute(
                "SELECT session_id FROM wing_sessions ORDER BY session_id"
            ).fetchall()
        ]
