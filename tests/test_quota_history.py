import importlib.util
import sqlite3
import sys
import threading
from datetime import UTC, datetime, timedelta
from types import ModuleType, SimpleNamespace

from conftest import PROFILE, ROOT, make_app
from fastapi.testclient import TestClient

_spec = importlib.util.spec_from_file_location("wing_quota_history_test", ROOT / "quota_history.py")
qh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(qh)


def _wire_profile_db(tmp_path, monkeypatch, api=None):
    def db():
        conn = sqlite3.connect(tmp_path / f"{PROFILE.get()}_quota.db")
        qh._init_schema(conn)
        return conn

    monkeypatch.setattr(qh, "_database", db)
    if api is not None:
        monkeypatch.setattr(api._quota_history, "_database", db)
        monkeypatch.setattr(api._quota_history, "ensure_poller_started", lambda *a, **k: False)


def test_records_dedupes_captures_resets_and_prunes_rolling_window(tmp_path, monkeypatch):
    _wire_profile_db(tmp_path, monkeypatch)
    base = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    reset_1 = int((base + timedelta(days=3)).timestamp() * 1000)
    reset_2 = int((base + timedelta(days=10)).timestamp() * 1000)

    old_ts = (base - timedelta(days=35)).timestamp()
    t0 = base.timestamp()
    t1 = (base + timedelta(seconds=60)).timestamp()  # within 5m & flat -> deduped
    t2 = (base + timedelta(seconds=90)).timestamp()  # within 5m but +2% jump -> kept
    t3 = (base + timedelta(seconds=120)).timestamp()  # reset boundary -> kept
    t4 = (base + timedelta(minutes=10)).timestamp()  # after 5m -> kept

    def mk(ts, used, reset_ms):
        return qh.QuotaSample(
            ts=ts,
            provider="openai-codex",
            account_id="",
            account_label="",
            window_label="Weekly",
            scope="account",
            used_fraction=used,
            resets_at_ms=reset_ms,
            credits_remaining_usd=None,
            credits_today_usd=None,
            plan="Plus",
        )

    assert qh.record_samples([mk(old_ts, 0.20, reset_1)], now=old_ts) == 1
    assert qh.record_samples([mk(t0, 0.40, reset_1)], now=t0) == 1
    assert qh.record_samples([mk(t1, 0.402, reset_1)], now=t1) == 0
    assert qh.record_samples([mk(t2, 0.42, reset_1)], now=t2) == 1
    assert qh.record_samples([mk(t3, 0.01, reset_2)], now=t3) == 1
    assert qh.record_samples([mk(t4, 0.01, reset_2)], now=t4) == 1

    result = qh.query_history(days=7, now=t4 + 60)
    assert result["contractVersion"] == 1
    assert result["days"] == 7
    assert len(result["series"]) == 1
    series = result["series"][0]
    assert series["provider"] == "openai-codex"
    assert series["window_label"] == "Weekly"
    assert series["plan"] == "Plus"
    # Old 35-day sample was pruned; flat t1 was deduped; 4 points remain.
    assert [round(p["used_fraction"], 2) for p in series["points"]] == [0.40, 0.42, 0.01, 0.01]
    assert series["points"][2]["resets_at_ms"] == reset_2


def test_samples_from_snapshot_extracts_windows_and_credits():
    now = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
    snap = SimpleNamespace(
        provider="openrouter",
        plan=None,
        fetched_at=now,
        identity=None,
        unavailable_reason=None,
        windows=[
            SimpleNamespace(
                label="Key limit",
                used_percent=25.0,
                reset_at=None,
                scope="account",
            )
        ],
        details=[
            "Credits balance: $14.50",
            "Spend today: $1.25",
        ],
    )
    samples = qh.samples_from_snapshot(snap)
    assert len(samples) == 2
    assert samples[0].window_label == "Key limit"
    assert samples[0].used_fraction == 0.25
    assert samples[1].window_label == qh.CREDITS_WINDOW_LABEL
    assert samples[1].credits_remaining_usd == 14.50
    assert samples[1].credits_today_usd == 1.25


def test_record_from_cache_isolates_current_profile_home(tmp_path, monkeypatch):
    _wire_profile_db(tmp_path, monkeypatch)
    now = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)

    hermes_constants = ModuleType("hermes_constants")
    hermes_constants.hermes_home_key = lambda: "/homes/alice"
    monkeypatch.setitem(sys.modules, "hermes_constants", hermes_constants)

    agent = ModuleType("agent")
    cache = ModuleType("agent.account_usage_cache")
    cache._lock = threading.Lock()
    alice_snap = SimpleNamespace(
        provider="openai-codex",
        plan="Plus",
        fetched_at=now,
        identity="codex:alice",
        unavailable_reason=None,
        windows=[
            SimpleNamespace(
                label="Session",
                used_percent=58.0,
                reset_at=now + timedelta(hours=3),
                scope="account",
            )
        ],
        details=[],
    )
    bob_snap = SimpleNamespace(
        provider="anthropic",
        plan="Max",
        fetched_at=now,
        identity="claude:bob",
        unavailable_reason=None,
        windows=[
            SimpleNamespace(
                label="Current week",
                used_percent=91.0,
                reset_at=now + timedelta(days=2),
                scope="account",
            )
        ],
        details=[],
    )
    cache._snapshots = {
        ("/homes/alice", "openai-codex", "", ""): alice_snap,
        ("/homes/alice", "openai-codex", "codex:alice", ""): alice_snap,
        ("/homes/bob", "anthropic", "", ""): bob_snap,
    }
    agent.account_usage_cache = cache
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.account_usage_cache", cache)

    assert qh.record_from_cache(now=now.timestamp()) == 1
    res = qh.query_history(days=7, now=now.timestamp() + 10)
    assert len(res["series"]) == 1
    assert res["series"][0]["provider"] == "openai-codex"
    assert res["series"][0]["points"][0]["used_fraction"] == 0.58


def test_dashboard_route_returns_profile_scoped_history_and_filters_provider(
    api, tmp_path, monkeypatch
):
    _wire_profile_db(tmp_path, monkeypatch, api=api)
    now = datetime.now(UTC).timestamp()

    def write_for(profile_name, provider, used):
        token = PROFILE.set(profile_name)
        try:
            api._quota_history.record_samples(
                [
                    qh.QuotaSample(
                        ts=now - 120,
                        provider=provider,
                        account_id="",
                        account_label="",
                        window_label="Weekly",
                        scope="account",
                        used_fraction=used,
                        resets_at_ms=int((now + 86400) * 1000),
                        credits_remaining_usd=None,
                        credits_today_usd=None,
                        plan="Pro",
                    )
                ],
                now=now,
            )
        finally:
            PROFILE.reset(token)

    write_for("alice", "openai-codex", 0.35)
    write_for("alice", "anthropic", 0.60)
    write_for("bob", "openai-codex", 0.90)

    with TestClient(make_app(api)) as client:
        alice_all = client.get("/api/plugins/wing/quota-history/v1", params={"profile": "alice"})
        assert alice_all.status_code == 200
        body = alice_all.json()
        assert body["days"] == 7
        assert {s["provider"] for s in body["series"]} == {"openai-codex", "anthropic"}

        alice_codex = client.get(
            "/api/plugins/wing/quota-history/v1",
            params={"profile": "alice", "provider": "codex", "days": 7},
        )
        assert alice_codex.status_code == 200
        assert [s["provider"] for s in alice_codex.json()["series"]] == ["openai-codex"]

        bob = client.get("/api/plugins/wing/quota-history/v1", params={"profile": "bob"})
        assert bob.status_code == 200
        assert bob.json()["series"][0]["points"][0]["used_fraction"] == 0.90


def test_configured_poll_interval_defaults_clamps_and_allows_disable(monkeypatch):
    monkeypatch.delenv("WING_QUOTA_POLL_INTERVAL_S", raising=False)
    assert qh.configured_poll_interval_seconds() == 1800

    monkeypatch.setenv("WING_QUOTA_POLL_INTERVAL_S", "0")
    assert qh.configured_poll_interval_seconds() == 0

    monkeypatch.setenv("WING_QUOTA_POLL_INTERVAL_S", "10")
    assert qh.configured_poll_interval_seconds() == qh.MIN_POLL_INTERVAL_S

    monkeypatch.setenv("WING_QUOTA_POLL_INTERVAL_S", "3600")
    assert qh.configured_poll_interval_seconds() == 3600
