"""Task tracking and authenticated reply delivery. No network I/O in transactions."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

LIFETIME = 24 * 60 * 60
STATES = {
    "TASK_STATE_COMPLETED": "completed",
    "TASK_STATE_FAILED": "failed",
    "TASK_STATE_INPUT_REQUIRED": "needs_input",
}

_SCHEMA = """CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY,
    origin_profile TEXT NOT NULL,
    agent TEXT NOT NULL,
    origin TEXT NOT NULL,
    session TEXT NOT NULL,
    callback TEXT NOT NULL,
    request TEXT,
    delivery_status TEXT NOT NULL,
    report_outcome TEXT,
    parent_id TEXT,
    superseded_by TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    task_id TEXT,
    task_preview TEXT,
    summary_preview TEXT,
    question TEXT,
    report TEXT,
    report_hash BLOB
);
CREATE INDEX IF NOT EXISTS idx_requests_profile_session
    ON requests (origin_profile, session, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_requests_status
    ON requests (delivery_status, updated_at DESC);
"""


class Refusal(Exception):
    def __init__(self, status: int):
        super().__init__(f"Refused with HTTP {status}")
        self.status = status


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _preview(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def parse_report(event: object) -> tuple[str, str, str, str, str, str | None]:
    """Project a terminal A2A Task onto the closed v3 report schema used in chat."""
    if not isinstance(event, dict) or set(event) != {"task"}:
        raise ValueError()
    task = event["task"]
    if not isinstance(task, dict):
        raise ValueError()
    key, task_id = task["contextId"], task["id"]
    status = task["status"]
    if not isinstance(status, dict):
        raise ValueError()
    outcome = STATES[status["state"]]
    message = status["message"]
    if not isinstance(message, dict):
        raise ValueError()
    parts = message["parts"]
    if (
        not isinstance(key, str)
        or not isinstance(task_id, str)
        or not task_id
        or message["role"] != "ROLE_AGENT"
        or not isinstance(message["messageId"], str)
        or not message["messageId"]
        or message.get("contextId", key) != key
        or message.get("taskId", task_id) != task_id
        or not isinstance(parts, list)
        or len(parts) != 1
        or not isinstance(parts[0], dict)
        or set(parts[0]) != {"data"}
    ):
        raise ValueError()
    data = parts[0]["data"]
    fields = {"summary", "evidence"}
    if outcome == "needs_input":
        fields.add("question")
    if (
        not isinstance(data, dict)
        or set(data) != fields
        or any(not isinstance(data[k], str) or not data[k].strip() for k in fields - {"evidence"})
        or not isinstance(data["evidence"], list)
        or any(not isinstance(x, str) for x in data["evidence"])
    ):
        raise ValueError()
    report = json.dumps(
        {"outcome": outcome, "context_id": key, **data},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(report.encode("utf-8")) > 8192:
        raise ValueError()
    summary_preview = _preview(data["summary"], 240)
    question = data["question"].strip()[:500] if outcome == "needs_input" else None
    return key, task_id, report, outcome, summary_preview, question


class Ledger:
    def __init__(self, directory: Path | str):
        directory_path = Path(directory)
        directory_path.mkdir(mode=0o700, exist_ok=True, parents=True)
        self.path = directory_path / "tasks.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        with self.open() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
        self.expire()

    @contextmanager
    def open(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        try:
            with db:
                yield db
        finally:
            db.close()

    def expire(self) -> None:
        now = time.time()
        now_int = int(now)
        with self.open() as db:
            db.execute(
                """UPDATE requests
                   SET request=NULL, delivery_status='expired', updated_at=?
                   WHERE expires<=? AND delivery_status IN ('accepted', 'uncertain')""",
                (now_int, now),
            )

    def prepare(
        self,
        origin_profile: str,
        agent: str,
        origin: str,
        callback: str,
        session: str,
        task: str,
        follow_up_to: str,
        retry_id: str,
    ) -> tuple[str, str]:
        if not isinstance(origin_profile, str) or not origin_profile.strip():
            raise ValueError("Missing origin profile.")
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            now_int = int(now)
            if retry_id or follow_up_to:
                row = db.execute(
                    """SELECT * FROM requests
                       WHERE id=? AND origin_profile=? AND agent=? AND origin=? AND session=?""",
                    (retry_id or follow_up_to, origin_profile, agent, origin, session),
                ).fetchone()
                if retry_id:
                    if (
                        task
                        or follow_up_to
                        or not row
                        or row["delivery_status"] != "uncertain"
                        or row["callback"] != callback
                        or row["expires"] <= now
                        or not row["request"]
                    ):
                        raise ValueError(
                            "Retry an unexpired uncertain request from this chat without changing it."
                        )
                    return retry_id, row["request"]
                if not row or row["delivery_status"] != "delivered":
                    raise ValueError("Follow up on a delivered request from this chat.")
            if not isinstance(task, str) or not task.strip() or len(task.encode("utf-8")) > 8192:
                raise ValueError("Supply a nonempty task up to 8192 UTF-8 bytes.")
            body = {"task": task}
            if follow_up_to:
                body["follow_up_to"] = follow_up_to
            key = str(uuid4())
            message = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            task_preview = _preview(task, 200)
            db.execute(
                """INSERT INTO requests (
                       id, origin_profile, agent, origin, session, callback, request,
                       delivery_status, report_outcome, parent_id, superseded_by,
                       created_at, updated_at, expires, task_preview
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, 'uncertain', NULL, ?, NULL, ?, ?, ?, ?)""",
                (
                    key,
                    origin_profile,
                    agent,
                    origin,
                    session,
                    callback,
                    message,
                    follow_up_to or None,
                    now_int,
                    now_int,
                    now_int + LIFETIME,
                    task_preview,
                ),
            )
            if follow_up_to:
                db.execute(
                    """UPDATE requests
                       SET superseded_by=?, updated_at=?
                       WHERE id=? AND origin_profile=? AND agent=? AND origin=? AND session=?""",
                    (key, now_int, follow_up_to, origin_profile, agent, origin, session),
                )
            return key, message

    def sent(self, key: str, status: str, task_id: str | None = None) -> str:
        now_int = int(time.time())
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            if status != "uncertain":
                cur = db.execute(
                    """UPDATE requests
                       SET delivery_status=?, task_id=?, request=NULL, updated_at=?
                       WHERE id=? AND delivery_status='uncertain'""",
                    (status, task_id, now_int, key),
                )
                if status == "rejected" and cur.rowcount > 0:
                    db.execute(
                        """UPDATE requests
                           SET superseded_by=NULL, updated_at=?
                           WHERE superseded_by=?""",
                        (now_int, key),
                    )
            # A callback may have committed before the acknowledgement reached us.
            row = db.execute("SELECT delivery_status FROM requests WHERE id=?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            current = row[0]
            return "accepted" if current in ("pending", "delivered", "undeliverable") else current

    def receive(self, signature: str, body: bytes, secrets: dict[str, str]) -> str | None:
        try:
            event = json.loads(body.decode("utf-8"))
            key = event["task"]["contextId"]
            if not isinstance(key, str):
                raise ValueError()
        except (KeyError, TypeError, ValueError, RecursionError, UnicodeDecodeError):
            raise Refusal(400) from None
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = db.execute(
                "SELECT * FROM requests WHERE id=? AND expires>?",
                (key, now),
            ).fetchone()
            secret = secrets.get(row["agent"]) if row else None
            if (
                not secret
                or not isinstance(signature, str)
                or not hmac.compare_digest(
                    signature,
                    "sha256=" + hmac.digest(secret.encode("utf-8"), body, "sha256").hex(),
                )
            ):
                raise Refusal(401)
            try:
                _, task_id, report, outcome, summary_preview, question = parse_report(event)
            except (KeyError, TypeError, ValueError, RecursionError):
                raise Refusal(400) from None
            if secret in report:
                raise Refusal(400)
            # Until the acknowledgement arrives the only predictable task ID
            # is the request UUID. Other peers must retry after acknowledgement.
            if task_id != (row["task_id"] or key):
                raise Refusal(409 if row["task_id"] else 503)
            if row["report_hash"] is not None:
                if digest(report) != row["report_hash"]:
                    raise Refusal(409)
                return None
            if row["delivery_status"] not in ("accepted", "uncertain"):
                raise Refusal(409)
            now_int = int(now)
            db.execute(
                """UPDATE requests
                   SET report=?, report_hash=?, report_outcome=?,
                       summary_preview=?, question=?, delivery_status='pending',
                       request=NULL, task_id=?, updated_at=?
                   WHERE id=?""",
                (
                    report,
                    digest(report),
                    outcome,
                    summary_preview,
                    question,
                    task_id,
                    now_int,
                    key,
                ),
            )
            return key

    def pending(self, request_id: str | None = None):
        with self.open() as db:
            return db.execute(
                """SELECT id, origin_profile, agent, session, report
                   FROM requests
                   WHERE delivery_status='pending'
                     AND (? IS NULL OR id=?)
                   ORDER BY rowid""",
                (request_id, request_id),
            ).fetchall()

    def finish(self, request_id: str, status: str) -> None:
        if status not in ("delivered", "undeliverable"):
            raise ValueError(f"Unsupported finish status: {status}")
        now_int = int(time.time())
        with self.open() as db:
            db.execute(
                """UPDATE requests
                   SET delivery_status=?,
                       report=CASE WHEN ?='delivered' THEN NULL ELSE report END,
                       updated_at=?
                   WHERE id=? AND delivery_status='pending'""",
                (status, status, now_int, request_id),
            )

    def list_requests(
        self,
        *,
        origin_profile: str | None = None,
        session_id: str | None = None,
        agent: str | None = None,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict]:
        self.expire()
        bounded_limit = max(1, min(int(limit), 500))
        clauses: list[str] = []
        params: list[object] = []
        if origin_profile is not None:
            clauses.append("origin_profile=?")
            params.append(origin_profile)
        if session_id is not None:
            clauses.append("session=?")
            params.append(session_id)
        if agent is not None:
            clauses.append("agent=?")
            params.append(agent)
        if active_only:
            now = int(time.time())
            cutoff_24h = now - 24 * 60 * 60
            cutoff_6h = now - 6 * 60 * 60
            clauses.append(
                """(
                    delivery_status IN ('uncertain', 'accepted', 'pending')
                    OR (
                        delivery_status='delivered'
                        AND report_outcome='needs_input'
                        AND superseded_by IS NULL
                        AND expires>?
                    )
                    OR (
                        delivery_status IN ('undeliverable', 'expired')
                        AND updated_at>=?
                    )
                    OR (
                        delivery_status='delivered'
                        AND report_outcome='failed'
                        AND updated_at>=?
                        AND superseded_by IS NULL
                    )
                )"""
            )
            params.extend([now, cutoff_24h, cutoff_6h])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"""SELECT id, origin_profile, agent, session, delivery_status,
                           report_outcome, superseded_by, created_at, updated_at,
                           expires, task_preview, summary_preview, question
                    FROM requests
                    {where}
                    ORDER BY updated_at DESC, created_at DESC, rowid DESC
                    LIMIT ?"""
        params.append(bounded_limit)
        with self.open() as db:
            rows = db.execute(query, params).fetchall()
        return [
            {
                "id": row["id"],
                "origin_profile": row["origin_profile"],
                "agent": row["agent"],
                "session_id": row["session"],
                "delivery_status": row["delivery_status"],
                "report_outcome": row["report_outcome"],
                "superseded_by": row["superseded_by"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "expires": row["expires"],
                "task_preview": row["task_preview"],
                "summary_preview": row["summary_preview"],
                "question": row["question"],
            }
            for row in rows
        ]
