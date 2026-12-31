"""Durable A2A task tracking, standard A2A result projection, and authenticated push intake."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets as py_secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import hermes_bridge

log = logging.getLogger(__name__)

LIFETIME = 24 * 60 * 60
_MAX_REPORT_BYTES = 8192
_MAX_EVIDENCE_ITEMS = 12
_SIG_RE = re.compile(r"sha256=[0-9a-f]{64}")

_OUTCOME_MAP = {
    hermes_bridge.STATE_COMPLETED: "completed",
    hermes_bridge.STATE_INPUT_REQUIRED: "needs_input",
    hermes_bridge.STATE_AUTH_REQUIRED: "needs_input",
    hermes_bridge.STATE_FAILED: "failed",
    hermes_bridge.STATE_REJECTED: "failed",
    hermes_bridge.STATE_CANCELED: "failed",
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
    report_hash BLOB,
    remote_context_id TEXT,
    rpc_url TEXT,
    tenant TEXT,
    push_token TEXT,
    push_registered INTEGER NOT NULL DEFAULT 0,
    status_text TEXT,
    delivery_mode TEXT,
    poll_state TEXT,
    last_checked_at INTEGER,
    poll_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_profile_session
    ON requests (origin_profile, session, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_requests_status
    ON requests (delivery_status, updated_at DESC);
"""

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("remote_context_id", "TEXT"),
    ("rpc_url", "TEXT"),
    ("tenant", "TEXT"),
    ("push_token", "TEXT"),
    ("push_registered", "INTEGER NOT NULL DEFAULT 0"),
    ("status_text", "TEXT"),
    ("delivery_mode", "TEXT"),
    ("poll_state", "TEXT"),
    ("last_checked_at", "INTEGER"),
    ("poll_error", "TEXT"),
    ("artifacts_json", "TEXT"),
    ("protocol_version", "TEXT"),
)

_MAX_ARTIFACTS_JSON_BYTES = 192 * 1024


def _merge_stored_artifact(
    existing_json: str | None,
    artifact: Any,
    *,
    append: bool = False,
) -> str | None:
    """Merge an incoming A2A artifactUpdate artifact into bounded JSON storage."""
    if not isinstance(artifact, dict):
        return existing_json
    items: list[dict[str, Any]] = []
    if isinstance(existing_json, str) and existing_json.strip():
        try:
            decoded = json.loads(existing_json)
            if isinstance(decoded, list):
                items = [item for item in decoded if isinstance(item, dict)]
        except Exception:
            items = []

    artifact_id = artifact.get("artifactId") or artifact.get("id")
    matched_index: int | None = None
    if isinstance(artifact_id, str) and artifact_id.strip():
        for idx, existing in enumerate(items):
            existing_id = existing.get("artifactId") or existing.get("id")
            if existing_id == artifact_id:
                matched_index = idx
                break

    if matched_index is not None and append:
        merged = dict(items[matched_index])
        prev_parts = merged.get("parts") if isinstance(merged.get("parts"), list) else []
        new_parts = artifact.get("parts") if isinstance(artifact.get("parts"), list) else []
        merged["parts"] = [*prev_parts, *new_parts]
        items[matched_index] = merged
    elif matched_index is not None:
        items[matched_index] = dict(artifact)
    else:
        items.append(dict(artifact))

    encoded = json.dumps(items, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > _MAX_ARTIFACTS_JSON_BYTES:
        return existing_json
    return encoded


def _attach_stored_artifacts(event: dict[str, Any], stored_json: str | None) -> dict[str, Any]:
    """Attach previously received artifactUpdate payloads onto a terminal status event."""
    if not isinstance(stored_json, str) or not stored_json.strip():
        return event
    try:
        stored = json.loads(stored_json)
    except Exception:
        return event
    if not isinstance(stored, list) or not stored:
        return event
    stored_dicts = [item for item in stored if isinstance(item, dict)]
    if not stored_dicts:
        return event

    if isinstance(event.get("task"), dict):
        task_copy = dict(event["task"])
        existing = (
            task_copy.get("artifacts") if isinstance(task_copy.get("artifacts"), list) else []
        )
        if not existing:
            task_copy["artifacts"] = stored_dicts
            out = dict(event)
            out["task"] = task_copy
            return out
        return event

    if isinstance(event.get("statusUpdate"), dict):
        su_copy = dict(event["statusUpdate"])
        existing = su_copy.get("artifacts") if isinstance(su_copy.get("artifacts"), list) else []
        if not existing:
            su_copy["artifacts"] = stored_dicts
            out = dict(event)
            out["statusUpdate"] = su_copy
            return out
        return event

    existing = event.get("artifacts") if isinstance(event.get("artifacts"), list) else []
    if not existing:
        out = dict(event)
        out["artifacts"] = stored_dicts
        return out
    return event


class Refusal(Exception):
    def __init__(self, status: int):
        super().__init__(f"Refused with HTTP {status}")
        self.status = status


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _preview(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def _truncate_utf8(text: str, max_bytes: int, suffix: str = " …[truncated]") -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    suffix_bytes = suffix.encode("utf-8")
    budget = max(0, max_bytes - len(suffix_bytes))
    trimmed = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    return trimmed + suffix if trimmed else suffix.strip()


def _collect_evidence_from_parts(parts: Any, evidence: list[str], seen: set[str]) -> None:
    if not isinstance(parts, list):
        return
    for part in parts:
        if len(evidence) >= _MAX_EVIDENCE_ITEMS or not isinstance(part, dict):
            continue
        url = part.get("url")
        if isinstance(url, str) and url.strip():
            label = str(part.get("filename") or part.get("name") or "").strip()
            entry = f"{label}: {url.strip()}" if label else url.strip()
            if entry not in seen:
                seen.add(entry)
                evidence.append(entry[:300])
            continue
        file_obj = part.get("file")
        if isinstance(file_obj, dict) and isinstance(file_obj.get("fileWithUri"), str):
            uri = file_obj["fileWithUri"].strip()
            if uri:
                label = str(file_obj.get("name") or "").strip()
                entry = f"{label}: {uri}" if label else uri
                if entry not in seen:
                    seen.add(entry)
                    evidence.append(entry[:300])


def _extract_prose_from_parts(payload: Any) -> str:
    """Extract text/data parts (excluding file-URI parts already captured in evidence)."""
    if not isinstance(payload, dict):
        return ""
    msg = payload.get("message", payload)
    parts = msg.get("parts") if isinstance(msg, dict) else None
    if not isinstance(parts, list):
        return ""
    non_uri_parts = [
        p
        for p in parts
        if isinstance(p, dict)
        and not (
            (isinstance(p.get("url"), str) and p["url"].strip())
            or (isinstance(p.get("file"), dict) and isinstance(p["file"].get("fileWithUri"), str))
        )
    ]
    if not non_uri_parts:
        return ""
    return hermes_bridge.extract_text({"parts": non_uri_parts}).strip()


_ERROR_FIELD_KEYS = (
    "message",
    "error_message",
    "errorMessage",
    "error",
    "reason",
    "failure_reason",
    "failureReason",
    "detail",
    "details",
    "description",
    "summary",
)
_AGENT_ROLES = frozenset({"role_agent", "agent", "assistant"})


def _extract_error_text(value: Any, *, depth: int = 0) -> str:
    """Extract a clean human-readable error message from a string or structured error dict."""
    if depth > 4 or value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        pieces = [_extract_error_text(item, depth=depth + 1) for item in value[:5]]
        joined = "; ".join(p for p in pieces if p)
        return joined.strip()
    if not isinstance(value, dict):
        return ""

    code_val = value.get("code")
    if code_val is None:
        code_val = value.get("status_code") or value.get("http_status")
    code_str = (
        str(code_val).strip()
        if isinstance(code_val, (int, str))
        and not isinstance(code_val, bool)
        and str(code_val).strip()
        else ""
    )

    found = ""
    for key in _ERROR_FIELD_KEYS:
        if key not in value:
            continue
        candidate = _extract_error_text(value.get(key), depth=depth + 1)
        if candidate:
            found = candidate
            break
    if found:
        if code_str and code_str not in found:
            return f"{found} (code {code_str})"
        return found
    if code_str:
        return f"Error code {code_str}"
    return ""


def _extract_structured_data_part(message: Any) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return None
    parts = message.get("parts")
    if not isinstance(parts, list) or len(parts) != 1:
        return None
    part = parts[0]
    if not isinstance(part, dict) or not isinstance(part.get("data"), dict):
        return None
    data = part["data"]
    if isinstance(data.get("summary"), str) and data["summary"].strip():
        return data
    extracted = _extract_error_text(data)
    if extracted:
        normalized = dict(data)
        normalized["summary"] = extracted
        return normalized
    return None


def _extract_message_text(message: Any) -> str:
    """Extract readable text from an A2A Message dict, plain string, or simplified error object."""
    if isinstance(message, str):
        return message.strip()
    if not isinstance(message, dict):
        return ""
    prose = _extract_prose_from_parts(message)
    if prose:
        return prose
    for key in ("text", "content"):
        raw = message.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return _extract_error_text(message)


def _extract_failure_fallback_text(
    inner: dict[str, Any],
    status_obj: dict[str, Any] | None,
) -> str:
    """Extract failure details from alternate A2A fields (error/reason/metadata/history)."""
    candidates: list[Any] = []
    if isinstance(status_obj, dict):
        for key in (
            "error",
            "reason",
            "failure_reason",
            "failureReason",
            "detail",
            "details",
            "errorMessage",
            "error_message",
            "description",
        ):
            if key in status_obj:
                candidates.append(status_obj.get(key))
        if isinstance(status_obj.get("metadata"), dict):
            candidates.append(status_obj["metadata"])
    for key in (
        "error",
        "reason",
        "failure_reason",
        "failureReason",
        "detail",
        "details",
        "errorMessage",
        "error_message",
    ):
        if key in inner:
            candidates.append(inner.get(key))
    if isinstance(inner.get("metadata"), dict):
        candidates.append(inner["metadata"])
    for candidate in candidates:
        text = _extract_error_text(candidate)
        if text:
            return text

    history = inner.get("history")
    if isinstance(history, list):
        for item in reversed(history):
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "").strip().lower()
            if role not in _AGENT_ROLES:
                continue
            structured = _extract_structured_data_part(item)
            if structured is not None:
                return str(structured.get("summary") or "").strip()
            text = _extract_message_text(item)
            if text:
                return text
    return ""


def _parse_iso_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _format_elapsed(seconds: float) -> str:
    if seconds < 1:
        return "<1s"
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    minutes, rem_s = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {rem_s}s" if rem_s else f"{minutes}m"
    hours, rem_m = divmod(minutes, 60)
    return f"{hours}h {rem_m}m" if rem_m else f"{hours}h"


def _default_summary_for(outcome: str, state: str) -> str:
    if outcome == "needs_input":
        if state == hermes_bridge.STATE_AUTH_REQUIRED:
            return "Remote agent requested authentication."
        return "Remote agent requested additional input."
    if outcome == "failed":
        if state == hermes_bridge.STATE_CANCELED:
            return "Remote agent canceled the task without providing a reason."
        if state == hermes_bridge.STATE_REJECTED:
            return "Remote agent rejected the task without providing a reason."
        return "Remote agent reported task failure without an error message."
    return "Remote agent completed."


def _build_bounded_report(
    *,
    outcome: str,
    context_id: str,
    summary: str,
    evidence: list[str],
    question: str | None = None,
    state: str = "",
) -> tuple[str, str, str | None]:
    clean_summary = summary.strip() or _default_summary_for(outcome, state)
    clean_question = (question.strip()[:500] if isinstance(question, str) else "") or None
    if outcome == "needs_input" and not clean_question:
        clean_question = clean_summary[:500]

    clean_evidence = [
        item.strip()[:300] for item in evidence if isinstance(item, str) and item.strip()
    ]
    clean_evidence = clean_evidence[:_MAX_EVIDENCE_ITEMS]

    def _serialize(sum_text: str, ev_list: list[str], q_text: str | None) -> str:
        payload: dict[str, Any] = {
            "outcome": outcome,
            "context_id": context_id,
            "summary": sum_text,
            "evidence": ev_list,
        }
        if outcome == "needs_input" and q_text:
            payload["question"] = q_text
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    report = _serialize(clean_summary, clean_evidence, clean_question)
    if len(report.encode("utf-8")) > _MAX_REPORT_BYTES:
        # First trim evidence list, then fit summary cleanly inside _MAX_REPORT_BYTES.
        ev_list = list(clean_evidence)
        while (
            ev_list
            and len(_serialize(clean_summary, ev_list, clean_question).encode("utf-8"))
            > _MAX_REPORT_BYTES
        ):
            ev_list.pop()
        overhead = len(_serialize("", ev_list, clean_question).encode("utf-8"))
        budget = max(256, _MAX_REPORT_BYTES - overhead - 64)
        clean_summary = _truncate_utf8(clean_summary, budget)
        report = _serialize(clean_summary, ev_list, clean_question)
        while len(report.encode("utf-8")) > _MAX_REPORT_BYTES and budget > 64:
            budget = max(64, budget - 256)
            clean_summary = _truncate_utf8(clean_summary, budget)
            report = _serialize(clean_summary, ev_list, clean_question)

    return report, _preview(clean_summary, 240), clean_question


def project_a2a_result(
    payload: Any,
    request_id: str,
    *,
    secret_to_scrub: str | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> tuple[str, str, str, str | None]:
    """Project a standard A2A Task, statusUpdate, or Message onto Wing's chat report JSON."""
    if not isinstance(payload, dict):
        raise ValueError("Invalid A2A result payload.")

    inner = payload
    if isinstance(payload.get("task"), dict):
        inner = payload["task"]
    elif isinstance(payload.get("statusUpdate"), dict):
        inner = payload["statusUpdate"]
    elif isinstance(payload.get("message"), dict) and "status" not in payload:
        inner = payload["message"]

    status_obj = inner.get("status") if isinstance(inner.get("status"), dict) else None
    state = ""
    raw_status_message: Any = None
    if status_obj is not None:
        state = hermes_bridge.normalize_state(status_obj.get("state"))
        outcome = _OUTCOME_MAP.get(state)
        if outcome is None:
            raise ValueError(f"Non-deliverable A2A state: {status_obj.get('state')}")
        raw_status_message = status_obj.get("message")
        status_message = raw_status_message if isinstance(raw_status_message, dict) else None
        artifacts = inner.get("artifacts") if isinstance(inner.get("artifacts"), list) else []
    elif isinstance(inner.get("parts"), list):
        outcome = "completed"
        status_message = inner
        raw_status_message = inner
        artifacts = []
    else:
        raise ValueError("Unrecognized A2A payload.")

    summary = ""
    evidence: list[str] = []
    seen_evidence: set[str] = set()
    question: str | None = None

    def _add_evidence(item: str) -> None:
        cleaned = item.strip()
        if cleaned and cleaned not in seen_evidence and len(evidence) < _MAX_EVIDENCE_ITEMS:
            seen_evidence.add(cleaned)
            evidence.append(cleaned)

    structured = _extract_structured_data_part(status_message)
    if structured is not None:
        summary = str(structured.get("summary") or "").strip()
        raw_ev = structured.get("evidence")
        if isinstance(raw_ev, list):
            for item in raw_ev:
                if isinstance(item, str):
                    _add_evidence(item)
        if isinstance(structured.get("question"), str) and structured["question"].strip():
            question = structured["question"].strip()
    else:
        text_blocks: list[str] = []
        seen_blocks: set[str] = set()
        for art in artifacts:
            if not isinstance(art, dict):
                continue
            _collect_evidence_from_parts(art.get("parts"), evidence, seen_evidence)
            art_text = _extract_prose_from_parts(art)
            if art_text and art_text not in seen_blocks:
                seen_blocks.add(art_text)
                text_blocks.append(art_text)
        if raw_status_message is not None:
            if isinstance(raw_status_message, dict):
                _collect_evidence_from_parts(
                    raw_status_message.get("parts"), evidence, seen_evidence
                )
            msg_text = _extract_message_text(raw_status_message)
            if outcome == "needs_input" and msg_text:
                question = msg_text
            if msg_text and msg_text not in seen_blocks:
                seen_blocks.add(msg_text)
                text_blocks.append(msg_text)
        summary = "\n\n".join(text_blocks).strip()

    if not summary:
        fallback_text = _extract_failure_fallback_text(inner, status_obj)
        if fallback_text:
            summary = hermes_bridge.redact_outbound(fallback_text)

    if outcome == "failed":
        diag = diagnostics if isinstance(diagnostics, dict) else {}
        remote_task_id = str(
            diag.get("remote_task_id") or inner.get("id") or inner.get("taskId") or ""
        ).strip()
        if state:
            _add_evidence(f"A2A state: {state}")
        source = str(diag.get("source") or "").strip()
        if source:
            _add_evidence(f"Received via: {source}")
        if remote_task_id and remote_task_id != request_id:
            _add_evidence(f"Remote task ID: {remote_task_id}")
        last_progress = str(diag.get("last_status_text") or "").strip()
        if last_progress and last_progress not in summary:
            _add_evidence(f"Last progress: {hermes_bridge.redact_outbound(last_progress)}")
        last_poll_error = str(diag.get("last_poll_error") or "").strip()
        if last_poll_error and last_poll_error not in summary:
            _add_evidence(f"Last poll error: {hermes_bridge.redact_outbound(last_poll_error)}")
        elapsed: float | None = None
        raw_elapsed = diag.get("elapsed_seconds")
        if isinstance(raw_elapsed, (int, float)) and raw_elapsed >= 0:
            elapsed = float(raw_elapsed)
        else:
            created_at = diag.get("created_at")
            status_ts = (
                _parse_iso_timestamp(status_obj.get("timestamp"))
                if isinstance(status_obj, dict)
                else None
            )
            if isinstance(created_at, (int, float)) and status_ts is not None:
                diff = status_ts - float(created_at)
                if 0 <= diff <= LIFETIME * 2:
                    elapsed = diff
        if elapsed is not None:
            _add_evidence(f"Duration: {_format_elapsed(elapsed)}")

    if secret_to_scrub and secret_to_scrub.strip():
        needle = secret_to_scrub.strip()
        summary = summary.replace(needle, "[REDACTED]")
        evidence = [item.replace(needle, "[REDACTED]") for item in evidence]
        if question:
            question = question.replace(needle, "[REDACTED]")

    report, summary_preview, final_question = _build_bounded_report(
        outcome=outcome,
        context_id=request_id,
        summary=summary,
        evidence=evidence,
        question=question,
        state=state,
    )
    return report, outcome, summary_preview, final_question


def _payload_shape_hint(payload: Any) -> str:
    """Return non-sensitive top-level and status key names for operator diagnostics."""
    if not isinstance(payload, dict):
        return type(payload).__name__
    inner = payload
    wrapper = ""
    if isinstance(payload.get("task"), dict):
        wrapper = "task"
        inner = payload["task"]
    elif isinstance(payload.get("statusUpdate"), dict):
        wrapper = "statusUpdate"
        inner = payload["statusUpdate"]
    keys = sorted(str(k) for k in inner.keys())[:10]
    status = inner.get("status")
    status_keys = sorted(str(k) for k in status.keys())[:10] if isinstance(status, dict) else []
    prefix = f"{wrapper}." if wrapper else ""
    return f"{prefix}keys={keys} status_keys={status_keys}"


def _extract_event_envelope(event: Any) -> tuple[str, str, str, str, str, dict[str, Any]]:
    """Parse an A2A StreamResponse or Task into (kind, task_id, context_id, state, status_text, inner).

    ``kind`` is ``"task"``, ``"statusUpdate"``, or ``"artifactUpdate"``.
    """
    if not isinstance(event, dict):
        raise ValueError("Callback payload must be a JSON object.")

    if isinstance(event.get("task"), dict):
        task = event["task"]
        status = task.get("status") if isinstance(task.get("status"), dict) else {}
        task_id = str(task.get("id") or "").strip()
        context_id = str(task.get("contextId") or "").strip()
        state = hermes_bridge.normalize_state(status.get("state"))
        status_text = hermes_bridge.extract_text(status.get("message") or {})
        return "task", task_id, context_id, state, status_text, task

    if isinstance(event.get("statusUpdate"), dict):
        upd = event["statusUpdate"]
        status = upd.get("status") if isinstance(upd.get("status"), dict) else {}
        task_id = str(upd.get("taskId") or upd.get("id") or "").strip()
        context_id = str(upd.get("contextId") or "").strip()
        state = hermes_bridge.normalize_state(status.get("state"))
        status_text = hermes_bridge.extract_text(status.get("message") or {})
        return "statusUpdate", task_id, context_id, state, status_text, upd

    if isinstance(event.get("artifactUpdate"), dict):
        upd = event["artifactUpdate"]
        task_id = str(upd.get("taskId") or upd.get("id") or "").strip()
        context_id = str(upd.get("contextId") or "").strip()
        art_text = hermes_bridge.extract_text(upd.get("artifact") or {})
        return "artifactUpdate", task_id, context_id, hermes_bridge.STATE_WORKING, art_text, upd

    if isinstance(event.get("status"), dict) and (event.get("id") or event.get("contextId")):
        status = event["status"]
        task_id = str(event.get("id") or "").strip()
        context_id = str(event.get("contextId") or "").strip()
        state = hermes_bridge.normalize_state(status.get("state"))
        status_text = hermes_bridge.extract_text(status.get("message") or {})
        return "task", task_id, context_id, state, status_text, event

    raise ValueError("Unrecognized A2A callback payload.")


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
            existing_cols = {
                row["name"] for row in db.execute("PRAGMA table_info(requests)").fetchall()
            }
            for col_name, col_def in _MIGRATION_COLUMNS:
                if col_name not in existing_cols:
                    db.execute(f"ALTER TABLE requests ADD COLUMN {col_name} {col_def}")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_requests_remote_ctx "
                "ON requests (remote_context_id, updated_at DESC)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_requests_task_id "
                "ON requests (task_id, updated_at DESC)"
            )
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
    ) -> tuple[str, str, str, str, str]:
        """Prepare a delegation row and return (request_id, remote_context_id, parent_task_id, push_token, task_text)."""
        if not isinstance(origin_profile, str) or not origin_profile.strip():
            raise ValueError("Missing origin profile.")
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            now_int = int(now)
            remote_context_id = ""
            parent_task_id = ""
            if retry_id or follow_up_to:
                target_id = retry_id or follow_up_to
                row = db.execute(
                    """SELECT * FROM requests
                       WHERE id=? AND origin_profile=? AND agent=? AND session=?""",
                    (target_id, origin_profile, agent, session),
                ).fetchone()
                if retry_id:
                    if task or follow_up_to:
                        raise ValueError(
                            "Cannot retry: pass only retry_id without changing task or follow_up_to."
                        )
                    if not row:
                        other = db.execute(
                            "SELECT origin_profile, agent, session FROM requests WHERE id=?",
                            (retry_id,),
                        ).fetchone()
                        if not other:
                            raise ValueError(f"Cannot retry: request {retry_id} was not found.")
                        if (
                            other["origin_profile"] == origin_profile
                            and other["session"] == session
                        ):
                            raise ValueError(
                                f"Cannot retry: request {retry_id} belongs to agent "
                                f"'{other['agent']}', not '{agent}'."
                            )
                        raise ValueError(
                            f"Cannot retry: request {retry_id} belongs to a different chat."
                        )
                    if row["delivery_status"] != "uncertain":
                        raise ValueError(
                            f"Cannot retry request {retry_id}: status is '{row['delivery_status']}' "
                            "(only 'uncertain' requests can be retried)."
                        )
                    if row["expires"] <= now:
                        raise ValueError(
                            f"Cannot retry request {retry_id}: it has expired (start a new request instead)."
                        )
                    if not row["request"]:
                        raise ValueError(
                            f"Cannot retry request {retry_id}: original task payload is unavailable."
                        )
                    return (
                        retry_id,
                        row["remote_context_id"] or retry_id,
                        "",
                        row["push_token"] or "",
                        row["request"],
                    )
                if not row:
                    other = db.execute(
                        "SELECT origin_profile, agent, session FROM requests WHERE id=?",
                        (follow_up_to,),
                    ).fetchone()
                    if not other:
                        raise ValueError(
                            f"Cannot follow up: request {follow_up_to} was not found "
                            "(start a new request instead)."
                        )
                    if other["origin_profile"] == origin_profile and other["session"] == session:
                        raise ValueError(
                            f"Cannot follow up: request {follow_up_to} belongs to agent "
                            f"'{other['agent']}', not '{agent}'."
                        )
                    raise ValueError(
                        f"Cannot follow up: request {follow_up_to} belongs to a different chat."
                    )
                if row["delivery_status"] != "delivered":
                    st = row["delivery_status"]
                    if st in ("accepted", "pending", "uncertain"):
                        raise ValueError(
                            f"Cannot follow up on request {follow_up_to} yet because its status "
                            f"is '{st}' (wait for delivery, or start a new request)."
                        )
                    raise ValueError(
                        f"Cannot follow up on request {follow_up_to} because it was '{st}' "
                        "(start a new request instead)."
                    )
                remote_context_id = row["remote_context_id"] or row["id"]
                if row["report_outcome"] == "needs_input" and row["task_id"]:
                    parent_task_id = row["task_id"]

            if not isinstance(task, str) or not task.strip() or len(task.encode("utf-8")) > 16384:
                raise ValueError("Supply a nonempty task up to 16384 UTF-8 bytes.")

            key = str(uuid4())
            if not remote_context_id:
                remote_context_id = key
            push_token = py_secrets.token_urlsafe(32)
            task_preview = _preview(task, 200)
            db.execute(
                """INSERT INTO requests (
                       id, origin_profile, agent, origin, session, callback, request,
                       delivery_status, report_outcome, parent_id, superseded_by,
                       created_at, updated_at, expires, task_preview,
                       remote_context_id, push_token, push_registered
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, 'uncertain', NULL, ?, NULL, ?, ?, ?, ?, ?, ?, 0)""",
                (
                    key,
                    origin_profile,
                    agent,
                    origin,
                    session,
                    callback,
                    task,
                    follow_up_to or None,
                    now_int,
                    now_int,
                    now_int + LIFETIME,
                    task_preview,
                    remote_context_id,
                    push_token,
                ),
            )
            if follow_up_to:
                db.execute(
                    """UPDATE requests
                       SET superseded_by=?, updated_at=?
                       WHERE id=? AND origin_profile=? AND agent=? AND session=?""",
                    (key, now_int, follow_up_to, origin_profile, agent, session),
                )
            return key, remote_context_id, parent_task_id, push_token, task

    def sent(
        self,
        key: str,
        status: str,
        task_id: str | None = None,
        *,
        remote_context_id: str | None = None,
        rpc_url: str | None = None,
        tenant: str | None = None,
        push_registered: bool = False,
        delivery_mode: str | None = None,
        poll_state: str | None = None,
        protocol_version: str | None = None,
        error_summary: str | None = None,
    ) -> str:
        now_int = int(time.time())
        cleaned_error = _preview(error_summary, 240) if error_summary else None
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            if status != "uncertain":
                cur = db.execute(
                    """UPDATE requests
                       SET delivery_status=?,
                           task_id=COALESCE(?, task_id),
                           remote_context_id=COALESCE(?, remote_context_id),
                           rpc_url=COALESCE(?, rpc_url),
                           tenant=COALESCE(?, tenant),
                           push_registered=CASE WHEN ? THEN 1 ELSE push_registered END,
                           delivery_mode=COALESCE(?, delivery_mode),
                           poll_state=COALESCE(?, poll_state),
                           protocol_version=COALESCE(?, protocol_version),
                           summary_preview=COALESCE(?, summary_preview),
                           request=CASE WHEN ? IN ('accepted', 'rejected') THEN NULL ELSE request END,
                           updated_at=?
                       WHERE id=? AND delivery_status IN ('uncertain', 'accepted')""",
                    (
                        status,
                        task_id,
                        remote_context_id,
                        rpc_url,
                        tenant,
                        1 if push_registered else 0,
                        delivery_mode,
                        poll_state,
                        protocol_version,
                        cleaned_error,
                        status,
                        now_int,
                        key,
                    ),
                )
                if status == "rejected" and cur.rowcount > 0:
                    db.execute(
                        """UPDATE requests
                           SET superseded_by=NULL, updated_at=?
                           WHERE superseded_by=?""",
                        (now_int, key),
                    )
            row = db.execute("SELECT delivery_status FROM requests WHERE id=?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            current = row[0]
            return "accepted" if current in ("pending", "delivered", "undeliverable") else current

    def update_progress(self, key: str, status_text: str) -> None:
        cleaned = _preview(status_text, 240)
        if not cleaned:
            return
        now_int = int(time.time())
        with self.open() as db:
            db.execute(
                """UPDATE requests
                   SET status_text=?, updated_at=?
                   WHERE id=? AND delivery_status IN ('accepted', 'uncertain')""",
                (cleaned, now_int, key),
            )

    def record_poll_tick(
        self,
        key: str,
        *,
        status_text: str | None = None,
        poll_state: str | None = None,
        poll_error: str | None = None,
        clear_error: bool = False,
    ) -> int:
        now_int = int(time.time())
        cleaned_status = _preview(status_text, 240) if status_text else None
        cleaned_error = _preview(poll_error, 200) if poll_error else None
        with self.open() as db:
            db.execute(
                """UPDATE requests
                   SET last_checked_at=?,
                       status_text=COALESCE(?, status_text),
                       poll_state=COALESCE(?, poll_state),
                       poll_error=CASE
                           WHEN ? THEN NULL
                           WHEN ? IS NOT NULL THEN ?
                           ELSE poll_error
                       END,
                       updated_at=?
                   WHERE id=? AND delivery_status IN ('accepted', 'uncertain')""",
                (
                    now_int,
                    cleaned_status,
                    poll_state,
                    1 if clear_error else 0,
                    cleaned_error,
                    cleaned_error,
                    now_int,
                    key,
                ),
            )
        return now_int

    def record_result(
        self,
        key: str,
        payload: dict[str, Any],
        *,
        task_id: str | None = None,
        remote_context_id: str | None = None,
        secret_to_scrub: str | None = None,
        source: str | None = None,
    ) -> bool:
        """Idempotently commit a terminal or needs_input A2A payload into the ledger."""
        now_int = int(time.time())
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM requests WHERE id=?", (key,)).fetchone()
            if row is None:
                return False
            if row["report_hash"] is not None:
                return False
            if row["delivery_status"] not in ("accepted", "uncertain"):
                return False
            elapsed_seconds = (
                max(0, now_int - int(row["created_at"])) if row["created_at"] else None
            )
            diagnostics: dict[str, Any] = {
                "source": source or "",
                "remote_task_id": task_id or row["task_id"] or "",
                "last_status_text": row["status_text"] or "",
                "last_poll_error": row["poll_error"] or "",
                "elapsed_seconds": elapsed_seconds,
            }
            report, outcome, summary_preview, question = project_a2a_result(
                payload,
                key,
                secret_to_scrub=secret_to_scrub,
                diagnostics=diagnostics,
            )
            db.execute(
                """UPDATE requests
                   SET report=?, report_hash=?, report_outcome=?,
                       summary_preview=?, question=?, delivery_status='pending',
                       poll_state='stopped', poll_error=NULL,
                       request=NULL, artifacts_json=NULL,
                       task_id=COALESCE(?, task_id),
                       remote_context_id=COALESCE(?, remote_context_id),
                       updated_at=?
                   WHERE id=?""",
                (
                    report,
                    digest(report),
                    outcome,
                    summary_preview,
                    question,
                    task_id,
                    remote_context_id,
                    now_int,
                    key,
                ),
            )
            if outcome == "failed":
                log.warning(
                    "A2A task failed agent=%s request=%s remote_task=%s source=%s summary=%r shape=%s",
                    row["agent"],
                    key,
                    task_id or row["task_id"] or "",
                    source or "unknown",
                    summary_preview,
                    _payload_shape_hint(payload),
                )
            return True

    def record_failure(self, key: str, message: str, *, source: str | None = None) -> bool:
        """Record a transport/background failure as a failed report so the chat is notified."""
        return self.record_result(
            key,
            {
                "id": key,
                "contextId": key,
                "status": {
                    "state": hermes_bridge.STATE_FAILED,
                    "message": hermes_bridge.text_message(hermes_bridge.ROLE_AGENT, message),
                },
            },
            source=source,
        )

    def receive(
        self,
        body: bytes,
        *,
        token: str = "",
        signature: str = "",
        secrets: dict[str, str] | None = None,
    ) -> tuple[str, str | None]:
        """Authenticate and process an inbound A2A push notification webhook."""
        try:
            event = json.loads(body.decode("utf-8"))
            kind, task_id, context_id, state, status_text, _inner = _extract_event_envelope(event)
        except (KeyError, TypeError, ValueError, RecursionError, UnicodeDecodeError):
            raise Refusal(400) from None

        if not task_id and not context_id:
            raise Refusal(400)

        secrets_map = secrets or {}
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = None
            if task_id:
                row = db.execute(
                    """SELECT * FROM requests
                       WHERE task_id=? AND expires>?
                       ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                    (task_id, now),
                ).fetchone()
            if row is None and context_id:
                row = db.execute(
                    """SELECT * FROM requests
                       WHERE (id=? OR remote_context_id=?) AND expires>?
                       ORDER BY
                         CASE WHEN delivery_status IN ('accepted', 'uncertain') THEN 0 ELSE 1 END,
                         created_at DESC, rowid DESC
                       LIMIT 1""",
                    (context_id, context_id, now),
                ).fetchone()
            if row is None and task_id:
                row = db.execute(
                    "SELECT * FROM requests WHERE id=? AND expires>?",
                    (task_id, now),
                ).fetchone()

            if row is None:
                raise Refusal(401)

            # Authenticate via standard A2A X-A2A-Notification-Token OR Hermes HMAC X-A2A-Signature.
            authed = False
            stored_token = row["push_token"] or ""
            if token and stored_token and hmac.compare_digest(token, stored_token):
                authed = True
            secret = secrets_map.get(row["agent"])
            if (
                not authed
                and signature
                and secret
                and _SIG_RE.fullmatch(signature)
                and hmac.compare_digest(
                    signature,
                    "sha256=" + hmac.digest(secret.encode("utf-8"), body, "sha256").hex(),
                )
            ):
                authed = True
            if not authed:
                raise Refusal(401)

            if row["task_id"] and task_id and task_id != row["task_id"]:
                raise Refusal(409)

            if kind == "artifactUpdate" or state in hermes_bridge.ACTIVE_STATES:
                if row["delivery_status"] in ("accepted", "uncertain"):
                    cleaned = _preview(status_text, 240)
                    merged_artifacts = row["artifacts_json"]
                    if kind == "artifactUpdate" and isinstance(_inner, dict):
                        merged_artifacts = _merge_stored_artifact(
                            merged_artifacts,
                            _inner.get("artifact"),
                            append=bool(_inner.get("append")),
                        )
                    db.execute(
                        """UPDATE requests
                           SET status_text=COALESCE(NULLIF(?, ''), status_text),
                               artifacts_json=?,
                               task_id=COALESCE(task_id, NULLIF(?, '')),
                               updated_at=?
                           WHERE id=?""",
                        (cleaned, merged_artifacts, task_id, int(now), row["id"]),
                    )
                return "progress", None

            if state not in hermes_bridge.DELIVERABLE_STATES:
                raise Refusal(400)

            event_with_artifacts = _attach_stored_artifacts(event, row["artifacts_json"])
            diagnostics: dict[str, Any] = {
                "source": "push callback",
                "remote_task_id": task_id or row["task_id"] or "",
                "last_status_text": row["status_text"] or "",
                "created_at": row["created_at"],
            }
            try:
                report, outcome, summary_preview, question = project_a2a_result(
                    event_with_artifacts,
                    row["id"],
                    secret_to_scrub=secret,
                    diagnostics=diagnostics,
                )
            except (KeyError, TypeError, ValueError, RecursionError):
                raise Refusal(400) from None

            if row["report_hash"] is not None:
                if digest(report) != row["report_hash"]:
                    raise Refusal(409)
                return "duplicate", None
            if row["delivery_status"] not in ("accepted", "uncertain"):
                raise Refusal(409)

            now_int = int(now)
            db.execute(
                """UPDATE requests
                   SET report=?, report_hash=?, report_outcome=?,
                       summary_preview=?, question=?, delivery_status='pending',
                       poll_state='stopped', poll_error=NULL,
                       request=NULL, artifacts_json=NULL,
                       task_id=COALESCE(task_id, NULLIF(?, '')),
                       remote_context_id=COALESCE(NULLIF(?, ''), remote_context_id),
                       updated_at=?
                   WHERE id=?""",
                (
                    report,
                    digest(report),
                    outcome,
                    summary_preview,
                    question,
                    task_id,
                    context_id,
                    now_int,
                    row["id"],
                ),
            )
            if outcome == "failed":
                log.warning(
                    "A2A push failed agent=%s request=%s remote_task=%s state=%s summary=%r shape=%s",
                    row["agent"],
                    row["id"],
                    task_id or row["task_id"] or "",
                    state,
                    summary_preview,
                    _payload_shape_hint(event),
                )
            return "accepted", row["id"]

    def cancel(
        self,
        request_id: str,
        *,
        origin_profile: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Mark an active delegation as canceled and return its metadata for peer cancellation."""
        now_int = int(time.time())
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            clauses = ["id=?"]
            params: list[Any] = [request_id]
            if origin_profile is not None:
                clauses.append("origin_profile=?")
                params.append(origin_profile)
            if session_id is not None:
                clauses.append("session=?")
                params.append(session_id)
            row = db.execute(
                f"SELECT * FROM requests WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()
            if row is None:
                return None
            if row["delivery_status"] not in ("accepted", "uncertain"):
                return None
            db.execute(
                """UPDATE requests
                   SET delivery_status='canceled', poll_state='stopped',
                       request=NULL, artifacts_json=NULL, updated_at=?
                   WHERE id=?""",
                (now_int, request_id),
            )
            db.execute(
                """UPDATE requests
                   SET superseded_by=NULL, updated_at=?
                   WHERE superseded_by=?""",
                (now_int, request_id),
            )
            return dict(row)

    def get_request(self, request_id: str) -> dict[str, Any] | None:
        with self.open() as db:
            row = db.execute("SELECT * FROM requests WHERE id=?", (request_id,)).fetchone()
            return dict(row) if row is not None else None

    def rename_agent(self, old_agent: str, new_agent: str) -> int:
        """Update agent name across delegation ledger rows when an agent is renamed."""
        if old_agent == new_agent:
            return 0
        with self.open() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute(
                "UPDATE requests SET agent=? WHERE agent=?",
                (new_agent, old_agent),
            )
            return int(cur.rowcount or 0)

    def pollable(self) -> list[dict[str, Any]]:
        now = time.time()
        with self.open() as db:
            rows = db.execute(
                """SELECT id, agent, task_id, remote_context_id, rpc_url, tenant,
                          push_registered, delivery_mode, poll_state, expires
                   FROM requests
                   WHERE delivery_status='accepted'
                     AND (poll_state IS NULL OR poll_state='active')
                     AND task_id IS NOT NULL
                     AND task_id != ''
                     AND rpc_url IS NOT NULL
                     AND rpc_url != ''
                     AND expires>?
                   ORDER BY rowid""",
                (now,),
            ).fetchall()
            return [dict(row) for row in rows]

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
    ) -> list[dict[str, Any]]:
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
                           expires, task_preview, summary_preview, question, status_text,
                           delivery_mode, poll_state, last_checked_at, poll_error, task_id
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
                "status_text": row["status_text"],
                "delivery_mode": row["delivery_mode"],
                "poll_state": row["poll_state"],
                "last_checked_at": row["last_checked_at"],
                "poll_error": row["poll_error"],
                "remote_task_id": row["task_id"],
                "can_check": bool(
                    row["delivery_status"] == "accepted"
                    and row["task_id"]
                    and row["delivery_mode"] != "sync"
                ),
            }
            for row in rows
        ]
