"""Profile-scoped voice startup using native Hermes context and credentials."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import subprocess
import sys
import traceback
import uuid
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator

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


MODEL = "gpt-live-1.1-codex"
ENDPOINT = (
    "https://chatgpt.com/backend-api/codex/realtime/calls?intent=quicksilver&architecture=avas"
)
MAX_SDP_BYTES = 128 * 1024
# Codex enforces 8,192 estimated tokens across all initial_items; ChatGPT's
# realtime backend silently drops startup context beyond that ceiling while
# still returning HTTP 201. Keep combined initial_items safely below it.
INITIAL_ITEMS_TOKEN_BUDGET = 7000
MIN_HISTORY_TOKEN_RESERVE = 2000

_SKILLS_BLOCK_RE = re.compile(
    r"(?ms)(?:^## Skills\s*\n.*?)?<available_skills\b[^>]*>.*?</available_skills>"
    r"(?:\s*Only proceed without loading a skill[^\n]*)?\s*"
)
_BACKEND_XML_BLOCKS_RE = re.compile(
    r"(?ms)<(?P<tag>tool_persistence|mandatory_tool_use|act_dont_ask|prerequisite_checks|"
    r"verification|external_state_verification|literal_preservation|missing_context)"
    r"\b[^>]*>.*?</(?P=tag)>\s*"
)
_BACKEND_MD_SECTIONS_RE = re.compile(
    r"(?ms)^(?:#{1,2} (?:Finishing the job|Parallel tool calls|Mid-turn user steering|"
    r"Tool-use enforcement|Execution discipline)|"
    r"Client surface: the user is chatting from the Wing Android app[^\n]*)"
    r"\n.*?(?=^(?:#{1,2} |═{5,}|<[a-zA-Z_-]+>)|\Z)"
)
_BACKEND_TOOL_PARAGRAPHS_RE = re.compile(
    r"(?m)^(?:You have persistent memory, carried across sessions|"
    r"You are a coding agent pairing with the user inside their codebase\.|"
    r"Gather context first:|"
    r"Make changes through the tools, not the chat:|"
    r"Verify, and know when to stop:|"
    r"Respect the user's repo:|"
    r"Workspace \(snapshot at session start|"
    r"You are chatting inside the Hermes desktop app,)"
    r"[^\n]*(?:\n(?!\n)[^\n]*)*\n*"
)
_HISTORY_MARKER = "Conversation history (context only):\n"

# Hermes supplies persona/delegation instructions. Only this subscription wire
# contract and Wing's explicit separation of speech/task interruption live here.
DELEGATION_WIRE = """Delegate the user's actual request as plain text to the client.
Quoted conversation is context, not a new request. Talking over speech does not
cancel Hermes work. Delegate explicit requests to stop the task or check task
status using the user's words. Do not execute tools yourself.
"""


# Bind the live speaker to Hermes-owned identity/memory without parsing names or
# inventing a second persona. Sent in startup context before audio can begin.
VOICE_HANDOFF = """Voice handoff from Hermes:
You are the live voice agent speaking directly with the user for the Hermes profile above. Use its identity from your first reply. If its memory records a voice name, use that name when introducing yourself or answering who you are.
Answer questions about the user from the supplied profile, memory and chat history; delegate to Hermes when deeper memory, missing context, current facts, files or tool work are needed, and say when a fact is missing.
Follow the existing voice and delegation policies for speaking and delegated work."""


def valid_sdp(value: str) -> bool:
    lines = value.splitlines()
    return (
        len(value.encode("utf-8")) <= MAX_SDP_BYTES
        and bool(lines)
        and lines[0] == "v=0"
        and any(line.startswith("m=audio ") for line in lines)
        and any(line.startswith("m=application ") for line in lines)
    )


SUBSCRIPTION_VOICES = (
    "arbor",
    "breeze",
    "cove",
    "ember",
    "juniper",
    "maple",
    "sol",
    "spruce",
    "vale",
)


class SessionOffer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    system_prompt: str | None = Field(max_length=512 * 1024)
    cwd: str = Field(max_length=4096)
    history: str = Field(default="", max_length=24000)
    offer: str = Field(min_length=1, max_length=MAX_SDP_BYTES)
    voice: str = Field(min_length=1, max_length=64)

    @field_validator("voice")
    @classmethod
    def validate_voice(cls, value: str) -> str:
        if value not in SUBSCRIPTION_VOICES:
            raise ValueError("Choose a supported ChatGPT subscription voice.")
        return value

    @field_validator("offer")
    @classmethod
    def validate_sdp(cls, value: str) -> str:
        if not valid_sdp(value):
            raise ValueError("Expected an audio and data-channel SDP offer.")
        return value  # Never strip SDP: preserve its terminating CRLF.


def host_services():
    from hermes_cli import plugin_provider_requests
    from speech.voice.live import live_instructions

    return plugin_provider_requests, live_instructions


@router.get("/voice/v3/status")
def status():
    """Transport capability, not proof of account sign-in or voice entitlement."""
    available = False
    voices = []
    try:
        provider, instructions = host_services()
        voices = list(SUBSCRIPTION_VOICES)
        available = callable(provider.credentialed_provider_request) and callable(instructions)
    except ImportError:
        pass
    return {
        "contractVersion": 3,
        "available": available,
        "authOwner": "hermes-profile",
        "authProvider": "openai-codex",
        "model": MODEL,
        "voices": voices,
        "handoff": "client",
        "capabilities": {"profileContext": True, "historyAppend": False},
    }


def profile_prompt(body: SessionOffer) -> str:
    """Use an exact native snapshot, or isolate Hermes's fresh-profile inspector."""
    from hermes_cli.config import load_config
    from hermes_cli.personality import resolve_ephemeral_system_prompt

    config = load_config()
    prompt = body.system_prompt
    if not prompt:
        import hermes_cli
        from hermes_constants import get_hermes_home
        from terminal_backends.local import served_profile_child_env

        configured = (config.get("terminal") or {}).get("cwd")
        if not isinstance(configured, str) or not configured.strip():
            raise HTTPException(
                424, "Configure this Hermes profile's terminal.cwd for fresh voice context."
            )
        cwd = Path(configured).expanduser().resolve(strict=True)
        if not cwd.is_dir():
            raise HTTPException(424, "This Hermes profile's terminal.cwd must be a directory.")
        if Path(body.cwd).expanduser().resolve() != cwd:
            raise HTTPException(
                403,
                "Fresh voice context is limited to this profile's configured working directory.",
            )
        env = served_profile_child_env(target_home=get_hermes_home(), inherit_credentials=True)
        root = str(Path(hermes_cli.__file__).resolve().parent.parent)
        # This child runs Hermes itself, not a user terminal command. Preserve
        # managed-runtime dependency paths that the terminal env helper scrubs.
        paths = [root, *(p for p in sys.path if p and Path(p).is_absolute())]
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(paths))
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("context_worker.py"))],
            input=json.dumps({"cwd": str(cwd)}),
            text=True,
            capture_output=True,
            env=env,
            timeout=30,
            check=True,
        )
        result = json.loads(result.stdout)
        if "error" in result:
            raise HTTPException(
                424, {"message": "Hermes profile inspection failed.", **result["error"]}
            )
        prompt = result["system_prompt"]
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Hermes returned no profile prompt")
    overlay = resolve_ephemeral_system_prompt(config)
    return prompt + ("\n\n" + overlay if overlay else "")


def _approx_tokens(text: str) -> int:
    if not text:
        return 0
    return (len(text.encode("utf-8")) + 3) // 4


def _trim_utf8_prefix(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _trim_utf8_suffix(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[-max_bytes:].decode("utf-8", errors="ignore")


def _strip_backend_tool_guidance(base_prompt: str) -> str:
    """Remove Hermes backend tool, skill, coding and desktop-UI instructions.

    GPT-Live has no tools of its own and delegates all actions to Hermes; keeping
    Hermes-internal tool/skill/surface instructions wastes startup token budget
    and conflicts with the live voice delegation policy.
    """
    text = base_prompt
    for pattern in (
        _SKILLS_BLOCK_RE,
        _BACKEND_XML_BLOCKS_RE,
        _BACKEND_MD_SECTIONS_RE,
        _BACKEND_TOOL_PARAGRAPHS_RE,
    ):
        text = pattern.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _compact_prompt_for_voice(base_prompt: str, max_tokens: int) -> str:
    """Fit the voice-scoped profile prompt within max_tokens, keeping head and tail."""
    text = base_prompt
    if _approx_tokens(text) <= max_tokens:
        return text
    max_bytes = max_tokens * 4
    marker = "\n…\n"
    marker_bytes = len(marker.encode("utf-8"))
    if max_bytes <= marker_bytes:
        return _trim_utf8_prefix(text, max_bytes)
    head_bytes = int((max_bytes - marker_bytes) * 0.6)
    tail_bytes = max_bytes - marker_bytes - head_bytes
    return (
        _trim_utf8_prefix(text, head_bytes).rstrip()
        + marker
        + _trim_utf8_suffix(text, tail_bytes).lstrip()
    )


def _trim_history_to_budget(history: str, max_tokens: int) -> str:
    if not history or _approx_tokens(history) <= max_tokens:
        return history
    max_bytes = max_tokens * 4
    idx = history.find(_HISTORY_MARKER)
    if idx != -1:
        prefix = history[: idx + len(_HISTORY_MARKER)]
        prefix_bytes = len(prefix.encode("utf-8"))
        if prefix_bytes < max_bytes:
            body = history[idx + len(_HISTORY_MARKER) :]
            return prefix + _trim_utf8_suffix(body, max_bytes - prefix_bytes)
    return _trim_utf8_suffix(history, max_bytes)


def _budget_initial_items(base_prompt: str, history: str) -> tuple[str, str]:
    voice_base = _strip_backend_tool_guidance(base_prompt) or base_prompt
    full_prompt = voice_base + "\n\n" + VOICE_HANDOFF
    if _approx_tokens(full_prompt) + _approx_tokens(history) <= INITIAL_ITEMS_TOKEN_BUDGET:
        return full_prompt, history

    handoff_overhead = _approx_tokens("\n\n" + VOICE_HANDOFF)
    history_reserve = min(_approx_tokens(history), MIN_HISTORY_TOKEN_RESERVE) if history else 0
    base_budget = max(1, INITIAL_ITEMS_TOKEN_BUDGET - handoff_overhead - history_reserve)
    compacted_base = _compact_prompt_for_voice(voice_base, base_budget)
    prompt = compacted_base + "\n\n" + VOICE_HANDOFF
    history_budget = max(0, INITIAL_ITEMS_TOKEN_BUDGET - _approx_tokens(prompt))
    return prompt, _trim_history_to_budget(history, history_budget)


def startup_context(body):
    try:
        prompt = profile_prompt(body)
    except HTTPException:
        raise
    except Exception as error:
        # Frame names and error types identify integration failures without
        # returning native exception messages, prompts, env or credentials.
        frames = traceback.extract_tb(error.__traceback__)
        raise HTTPException(
            424,
            {
                "message": "Hermes could not prepare this profile's voice context.",
                "kind": type(error).__name__,
                "location": frames[-1].name if frames else "profile_prompt",
            },
        ) from None
    return prompt


def negotiate(body: SessionOffer):
    try:
        provider, instructions = host_services()
    except ImportError:
        raise HTTPException(
            503, "This Hermes installation lacks Wing's voice dependencies."
        ) from None

    try:
        # Built by Hermes in the request's profile scope. This is its native
        # voice policy/config, not a claim to export the agent's full context.
        base_prompt = startup_context(body)
        prompt, bounded_history = _budget_initial_items(base_prompt, body.history)
        policy = instructions() + "\n\n" + DELEGATION_WIRE
        history = (
            [{"role": "user", "content": [{"type": "input_text", "text": bounded_history}]}]
            if bounded_history
            else []
        )
        response = provider.credentialed_provider_request(
            "openai-codex",
            "POST",
            ENDPOINT,
            json={
                "sdp": body.offer,
                "session": {
                    "model": MODEL,
                    "instructions": policy,
                    # Codex subscription uses initial_items, not the API's
                    # input field. Preserve the Hermes prompt as developer data.
                    "initial_items": [
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [{"type": "input_text", "text": prompt}],
                        },
                        *[{"type": "message", **item} for item in history],
                    ],
                    "audio": {"output": {"voice": body.voice}},
                    "delegation": {"type": "client"},
                },
            },
            headers={
                "OpenAI-Alpha": "quicksilver=v2",
                "originator": "hermes-agent",
                **{
                    name: str(uuid.uuid4())
                    for name in ("session-id", "thread-id", "x-session-id", "voice-session-id")
                },
            },
            timeout=30,
        )
    except HTTPException:
        raise
    except provider.ProviderNotSignedIn:
        raise HTTPException(401, "Sign in to OpenAI Codex in this Hermes profile.") from None
    except httpx.TimeoutException:
        raise HTTPException(
            504, "ChatGPT voice negotiation timed out. Try starting a new call."
        ) from None
    except Exception:
        # Never propagate provider exception text, headers or credential-bearing
        # request objects. The host owns refresh, origin checks and redirects.
        raise HTTPException(502, "Hermes could not negotiate subscription voice.") from None

    if response.status not in (200, 201):
        code = response.status if response.status in (400, 401, 403, 429) else 502
        raise HTTPException(
            code, "ChatGPT refused voice. Check this profile's sign-in and voice access."
        )
    try:
        answer = response.body.decode("utf-8")
        if not valid_sdp(answer):
            raise ValueError("Invalid SDP")
    except (UnicodeError, AttributeError, ValueError):
        raise HTTPException(502, "ChatGPT returned an invalid audio answer.") from None
    return connection_result(body, answer)


def connection_result(body, answer):
    return {
        "ok": True,
        "contractVersion": 3,
        "answer": answer,
        "protocol": "codex-live-v3",
        "handoff": "client",
        "model": MODEL,
        "voice": body.voice,
    }


@router.post("/voice/v3/session")
async def session(body: SessionOffer):
    # to_thread preserves Hermes's ContextVar profile scope. Never mutate
    # HERMES_HOME or serialize profiles behind a process-global lock.
    return await asyncio.to_thread(negotiate, body)
