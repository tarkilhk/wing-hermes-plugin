"""Profile-scoped Wing Companion dashboard API routes."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

router = APIRouter()
# Hermes imports dashboard APIs as standalone files, outside the plugin package.
_spec = importlib.util.spec_from_file_location(
    "wing_email_drafts_api", Path(__file__).resolve().parent.parent / "drafts.py"
)
_drafts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_drafts)


@router.get("/drafts/v1/{draft_id}/versions/{version}")
def email_draft(draft_id: str, version: int):
    try:
        return _drafts.DraftStore().read(draft_id, version)
    except _drafts.DraftError as exc:
        raise HTTPException(exc.code, str(exc)) from None


_answer_spec = importlib.util.spec_from_file_location(
    "wing_interactive_answers_api",
    Path(__file__).resolve().parent.parent / "interactive_answers.py",
)
_answers = importlib.util.module_from_spec(_answer_spec)
_answer_spec.loader.exec_module(_answers)


@router.get("/answers/v1/{session_id}/{surface_id}")
def interactive_answer(session_id: str, surface_id: str):
    try:
        return _answers.read_answer(session_id, surface_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None


@router.post("/answers/v1/{session_id}/{surface_id}/action")
def submit_answer(session_id: str, surface_id: str, message: dict):
    try:
        return _answers.record_action(session_id, surface_id, message)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)[:600]) from None


class AnswerReceipt(BaseModel):
    admission_id: str = Field(min_length=1, max_length=256)


@router.post("/answers/v1/{session_id}/{surface_id}/receipt")
def confirm_answer(session_id: str, surface_id: str, receipt: AnswerReceipt):
    try:
        return _answers.confirm_delivery(session_id, surface_id, receipt.admission_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


_sessions_spec = importlib.util.spec_from_file_location(
    "wing_sessions_api",
    Path(__file__).resolve().parent.parent / "wing_sessions.py",
)
_sessions = importlib.util.module_from_spec(_sessions_spec)
_sessions_spec.loader.exec_module(_sessions)


@router.get("/sessions/v1")
def wing_sessions():
    return {"session_ids": _sessions.list_session_ids()}


_quota_history_spec = importlib.util.spec_from_file_location(
    "wing_quota_history_api",
    Path(__file__).resolve().parent.parent / "quota_history.py",
)
_quota_history = importlib.util.module_from_spec(_quota_history_spec)
_quota_history_spec.loader.exec_module(_quota_history)


@router.get("/quota-history/v1")
def wing_quota_history(
    days: int = Query(7, ge=1, le=30),
    provider: str | None = None,
):
    _quota_history.ensure_poller_started()
    _quota_history.record_from_cache()
    return _quota_history.query_history(days=days, provider=provider)


_a2a_api_spec = importlib.util.spec_from_file_location(
    "wing_a2a_api",
    Path(__file__).resolve().parent.parent / "a2a" / "api.py",
)
_a2a_api = importlib.util.module_from_spec(_a2a_api_spec)
_a2a_api_spec.loader.exec_module(_a2a_api)
router.routes.extend(_a2a_api.router.routes)

_connection_icons_spec = importlib.util.spec_from_file_location(
    "wing_connection_icons_api",
    Path(__file__).resolve().parent.parent / "connection_icons.py",
)
_connection_icons = importlib.util.module_from_spec(_connection_icons_spec)
_connection_icons_spec.loader.exec_module(_connection_icons)
router.routes.extend(_connection_icons.router.routes)
