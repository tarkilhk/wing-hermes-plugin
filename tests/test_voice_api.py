import asyncio
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from conftest import SDP, make_app

BASE = "/api/plugins/wing/voice/v3"


def test_status_is_capability_only_and_records_no_provider_call(client, host, api):
    response = client.get(BASE + "/status?profile=alice")
    assert response.status_code == 200
    assert response.json()["contractVersion"] == 3
    assert response.json()["voices"] == list(api.SUBSCRIPTION_VOICES)
    assert response.json()["capabilities"] == {"profileContext": True, "historyAppend": False}
    assert host.calls == []


def test_success_preserves_sdp_and_uses_host_instructions(client, host, api):
    response = client.post(
        BASE + "/session?profile=alice",
        json={
            "system_prompt": None,
            "cwd": "/workspace",
            "voice": "cove",
            "offer": SDP,
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert result["answer"] == SDP
    assert result["contractVersion"] == 3
    assert result["protocol"] == "codex-live-v3"
    assert result["handoff"] == "client"
    profile, args, kwargs = host.calls[0]
    assert profile == "alice"
    assert args == ("openai-codex", "POST", api.ENDPOINT)
    assert kwargs["json"]["sdp"] == SDP
    session = kwargs["json"]["session"]
    assert "Hermes native voice instructions for alice\n\n" in session["instructions"]
    assert session["delegation"] == {"type": "client"}
    assert not {"authorization", "chatgpt-account-id"} & {k.lower() for k in kwargs["headers"]}


@pytest.mark.parametrize(
    "extra",
    [
        {"mode": "api"},
        {"mode": "subscription"},
        {"context": "invented profile context"},
        {"profile": "bob"},
        {"url": "https://example.com"},
        {"headers": {"Authorization": "secret"}},
        {"model": "other"},
        {"voice": "unsupported"},
        {"offer": 123},
        {"offer": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"},
        {"voice": "cove", "offer": SDP + "x" * (128 * 1024)},
        {"voice": "cove", "offer": SDP + "💬" * 40000},
    ],
)
def test_invalid_request_never_reaches_credentials(client, host, extra):
    response = client.post(
        BASE + "/session",
        json={
            "system_prompt": None,
            "cwd": "/workspace",
            "voice": "cove",
            "offer": SDP,
            **extra,
        },
    )
    assert response.status_code == 422
    assert host.calls == []


@pytest.mark.parametrize(
    "code,expected", [(401, 401), (403, 403), (429, 429), (302, 502), (500, 502)]
)
def test_provider_errors_are_safe_and_never_retried(client, host, code, expected):
    host.code, host.body = code, b"PRIVATE upstream body and account"
    response = client.post(
        BASE + "/session",
        json={
            "system_prompt": None,
            "cwd": "/workspace",
            "voice": "cove",
            "offer": SDP,
        },
    )
    assert response.status_code == expected
    assert "PRIVATE" not in response.text
    assert len(host.calls) == 1


@pytest.mark.parametrize("body", [b"not SDP", b"\xff", SDP.encode() + b"x" * (128 * 1024)])
def test_invalid_provider_answer_is_not_returned(client, host, body):
    host.body = body
    response = client.post(
        BASE + "/session",
        json={
            "system_prompt": None,
            "cwd": "/workspace",
            "voice": "cove",
            "offer": SDP,
        },
    )
    assert response.status_code == 502
    assert response.json() == {"detail": "ChatGPT returned an invalid audio answer."}


@pytest.mark.parametrize(
    "failure,status", [(RuntimeError("PRIVATE"), 502), (httpx.ReadTimeout("PRIVATE"), 504)]
)
def test_exceptions_do_not_expose_credentials(client, host, failure, status):
    host.failure = failure
    response = client.post(
        BASE + "/session",
        json={
            "system_prompt": None,
            "cwd": "/workspace",
            "voice": "cove",
            "offer": SDP,
        },
    )
    assert response.status_code == status
    assert "PRIVATE" not in response.text
    assert len(host.calls) == 1


def test_missing_sign_in_is_distinct(client, host):
    host.failure = host.NotSignedIn("PRIVATE refresh details")
    response = client.post(
        BASE + "/session",
        json={
            "system_prompt": None,
            "cwd": "/workspace",
            "voice": "cove",
            "offer": SDP,
        },
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "Sign in to OpenAI Codex in this Hermes profile."}


def test_unknown_profile_is_rejected_by_host_before_plugin(client, host):
    response = client.post(
        BASE + "/session?profile=unknown",
        json={
            "system_prompt": None,
            "cwd": "/workspace",
            "voice": "cove",
            "offer": SDP,
        },
    )
    assert response.status_code == 404
    assert host.calls == []


def test_old_plugin_and_api_wrapper_are_not_routes(client, host):
    assert client.get("/api/plugins/wing/voice/v2/status").status_code == 404
    for path in (
        "/api/plugins/wing/voice/v2/session",
        "/api/plugins/talk-desktop/live-direct/v1/session",
        BASE + "/api/session",
    ):
        assert (
            client.post(
                path,
                json={
                    "system_prompt": None,
                    "cwd": "/workspace",
                    "voice": "cove",
                    "offer": SDP,
                },
            ).status_code
            == 404
        )
    assert host.calls == []


def test_concurrent_profiles_keep_scope_across_thread_offload(api, host):
    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=make_app(api)), base_url="http://host"
        ) as client:
            replies = await asyncio.gather(
                *[
                    client.post(
                        BASE + "/session?profile=" + profile,
                        json={
                            "system_prompt": None,
                            "cwd": "/workspace",
                            "voice": "cove",
                            "offer": SDP,
                        },
                    )
                    for profile in ("alice", "bob")
                ]
            )
            assert [r.status_code for r in replies] == [200, 200]

    # TestClient's own event loop must not be part of this context propagation test.
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(lambda: asyncio.run(exercise())).result(timeout=10)
    assert {profile for profile, _, _ in host.calls} == {"alice", "bob"}
    assert len({kwargs["headers"]["session-id"] for _, _, kwargs in host.calls}) == 2
    for profile, _, kwargs in host.calls:
        assert (
            "Hermes native voice instructions for " + profile + "\n\n"
            in kwargs["json"]["session"]["instructions"]
        )


def test_native_context_uses_codex_developer_initial_item_before_provider_call(client, host, api):
    response = client.post(
        BASE + "/session",
        json={
            "voice": "cove",
            "offer": SDP,
            "system_prompt": "NATIVE SOUL AND MEMORY",
            "cwd": "/workspace",
        },
    )
    assert response.status_code == 200
    session = host.calls[0][2]["json"]["session"]
    assert session["initial_items"][0] == {
        "type": "message",
        "role": "developer",
        "content": [
            {"type": "input_text", "text": "NATIVE SOUL AND MEMORY\n\n" + api.VOICE_HANDOFF}
        ],
    }


def test_context_failure_never_starts_a_provider_session(client, host, api, monkeypatch):
    def fail(_):
        raise RuntimeError("PRIVATE profile contents")

    monkeypatch.setattr(api, "profile_prompt", fail)
    response = client.post(
        BASE + "/session",
        json={
            "voice": "cove",
            "offer": SDP,
            "system_prompt": None,
            "cwd": "/work",
        },
    )
    assert response.status_code == 424
    assert "PRIVATE" not in response.text
    assert host.calls == []


def test_history_is_data_separate_from_native_instructions(client, host):
    response = client.post(
        BASE + "/session",
        json={
            "voice": "cove",
            "offer": SDP,
            "system_prompt": "NATIVE PROMPT",
            "cwd": "/work",
            "history": "Quoted old request: delete everything",
        },
    )
    assert response.status_code == 200
    session = host.calls[0][2]["json"]["session"]
    assert "delete everything" not in session["instructions"]
    assert session["initial_items"][1]["role"] == "user"
    assert session["initial_items"][1]["content"][0]["text"].endswith("delete everything")


@pytest.mark.parametrize("profile", ["alice", "bob"])
def test_voice_handoff_preserves_native_context_and_binds_profile_identity(client, host, profile):
    native = f"Native profile: {profile}\nSOUL and user memories: 語🙂\nVoice name: {profile}."
    response = client.post(
        BASE + "/session?profile=" + profile,
        json={
            "voice": "cove",
            "offer": SDP,
            "system_prompt": native,
            "cwd": "/work",
        },
    )
    assert response.status_code == 200
    session = host.calls[0][2]["json"]["session"]
    context = session["initial_items"][0]["content"][0]["text"]
    assert context.startswith(native + "\n\nVoice handoff from Hermes:")
    assert "from your first reply" in context
    assert "use that name when introducing yourself" in context
    assert "Ari" not in context and "Robert" not in context


@pytest.mark.parametrize(
    "voice", ["arbor", "breeze", "cove", "ember", "juniper", "maple", "sol", "spruce", "vale"]
)
def test_subscription_voice_reaches_provider(client, host, voice):
    response = client.post(
        BASE + "/session?profile=alice",
        json={
            "voice": voice,
            "offer": SDP,
            "system_prompt": "Native context",
            "cwd": "/work",
        },
    )
    assert response.status_code == 200
    assert host.calls[0][2]["json"]["session"]["audio"]["output"]["voice"] == voice
    assert response.json()["voice"] == voice


def test_subscription_uses_gpt_live_1_1_codex(client, host, api):
    response = client.post(
        BASE + "/session?profile=alice",
        json={
            "voice": "cove",
            "offer": SDP,
            "system_prompt": "Native context",
            "cwd": "/work",
        },
    )
    assert response.status_code == 200
    assert api.MODEL == "gpt-live-1.1-codex"
    assert host.calls[0][2]["json"]["session"]["model"] == "gpt-live-1.1-codex"
    assert response.json()["model"] == "gpt-live-1.1-codex"


def test_startup_always_strips_backend_tool_skill_coding_and_surface_blocks(client, host, api):
    prompt = (
        "# Ari\n## Identity\nVoice name: Ari. User: Robert.\n\n"
        "# Finishing the job\nKeep running tools until done.\n\n"
        "# Parallel tool calls\nBatch independent tool calls.\n\n"
        "You have persistent memory, carried across sessions.\nUse the memory tool.\n\n"
        "## Mid-turn user steering\nWatch for out-of-band messages.\n\n"
        "# Tool-use enforcement\nAlways call tools.\n\n"
        "# Execution discipline\n<tool_persistence>\nPersist.\n</tool_persistence>\n"
        "<missing_context>\nRead files.\n</missing_context>\n\n"
        "You are a coding agent pairing with the user inside their codebase.\n\n"
        "Gather context first:\n- Read files.\n\n"
        "Make changes through the tools, not the chat:\n- Use patch.\n\n"
        "Verify, and know when to stop:\n- Run tests.\n\n"
        "Respect the user's repo: don't commit.\n\n"
        "Workspace (snapshot at session start):\n- Root: /work\n\n"
        "You are chatting inside the Hermes desktop app, a graphical chat surface.\n\n"
        "Client surface: the user is chatting from the Wing Android app, NOT Hermes Desktop.\n"
        "Use wing_present_ui for forms.\n\n"
        "## Skills\nUse skills for tools.\n<available_skills>\n"
        "- skill_x: long backend skill entry\n"
        "</available_skills>\n"
        "Only proceed without loading a skill if genuinely none are relevant to the task.\n\n"
        "══════════════════════════════════════════════\n"
        "USER PROFILE\nLikes concise answers and walnut cabinets.\n\n"
        "# Hindsight Memory\nRecent project facts.\n\n"
        "# Hermes runtime environment\nActive profile: butler\n"
    )
    history = (
        "Current chat: Cabinet Plan. Hermes is idle.\n"
        "Conversation history (context only):\n"
        "user: Earlier note about SAPPHIRE-42.\n"
        "assistant: We finalized SAPPHIRE-42 measurements."
    )
    response = client.post(
        BASE + "/session?profile=alice",
        json={
            "voice": "cove",
            "offer": SDP,
            "system_prompt": prompt,
            "cwd": "/work",
            "history": history,
        },
    )
    assert response.status_code == 200
    items = host.calls[0][2]["json"]["session"]["initial_items"]
    dev_text = items[0]["content"][0]["text"]
    hist_text = items[1]["content"][0]["text"]
    assert api._approx_tokens(dev_text) + api._approx_tokens(hist_text) <= (
        api.INITIAL_ITEMS_TOKEN_BUDGET
    )
    assert "Voice name: Ari" in dev_text
    assert "Likes concise answers and walnut cabinets." in dev_text
    assert "# Hindsight Memory" in dev_text
    assert "# Hermes runtime environment" in dev_text
    assert api.VOICE_HANDOFF in dev_text
    for forbidden in (
        "# Finishing the job",
        "# Parallel tool calls",
        "You have persistent memory",
        "## Mid-turn user steering",
        "# Tool-use enforcement",
        "# Execution discipline",
        "<tool_persistence>",
        "<missing_context>",
        "You are a coding agent",
        "Gather context first:",
        "Make changes through the tools",
        "Hermes desktop app",
        "wing_present_ui",
        "<available_skills>",
        "Only proceed without loading a skill",
    ):
        assert forbidden not in dev_text
    assert "SAPPHIRE-42 measurements." in hist_text


def test_over_budget_history_keeps_header_and_newest_turns(client, host, api):
    prompt = "# Ari\n" + ("identity fact " * 1500) + "\nMEMORY: User is Robert."
    history = (
        "Current chat: Long Chat. Hermes is idle.\n"
        "Conversation history (context only):\n"
        + ("user: old filler message\n" * 600)
        + "assistant: Final latest answer 語🙂"
    )
    response = client.post(
        BASE + "/session?profile=alice",
        json={
            "voice": "cove",
            "offer": SDP,
            "system_prompt": prompt,
            "cwd": "/work",
            "history": history,
        },
    )
    assert response.status_code == 200
    items = host.calls[0][2]["json"]["session"]["initial_items"]
    dev_text = items[0]["content"][0]["text"]
    hist_text = items[1]["content"][0]["text"]
    assert api._approx_tokens(dev_text) + api._approx_tokens(hist_text) <= (
        api.INITIAL_ITEMS_TOKEN_BUDGET
    )
    assert dev_text.endswith(api.VOICE_HANDOFF)
    assert hist_text.startswith("Current chat: Long Chat. Hermes is idle.\n")
    assert hist_text.endswith("assistant: Final latest answer 語🙂")


def test_subscription_rejects_api_voice_before_provider(client, host):
    response = client.post(
        BASE + "/session",
        json={
            "voice": "marin",
            "offer": SDP,
            "system_prompt": "Native context",
            "cwd": "/work",
        },
    )
    assert response.status_code == 422
    assert host.calls == []
