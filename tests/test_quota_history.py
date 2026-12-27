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
    t1 = (base + timedelta(seconds=60)).timestamp()  # within 5m & flat (<0.1%) -> deduped
    t2 = (base + timedelta(seconds=90)).timestamp()  # within 5m & +0.2% jump -> kept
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
    assert qh.record_samples([mk(t1, 0.4004, reset_1)], now=t1) == 0
    assert qh.record_samples([mk(t2, 0.402, reset_1)], now=t2) == 1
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
    assert [round(p["used_fraction"], 3) for p in series["points"]] == [0.40, 0.402, 0.01, 0.01]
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


def test_poll_profile_once_collects_on_demand_google_ai_ultra(tmp_path, monkeypatch):
    _wire_profile_db(tmp_path, monkeypatch)
    now = datetime(2026, 12, 15, 0, 50, tzinfo=UTC)
    reset = now + timedelta(days=17, hours=15)

    hermes_cli = ModuleType("hermes_cli")
    picker_usage = ModuleType("hermes_cli.model_picker_usage")
    picker_usage.on_demand_usage_providers = lambda: {"google-ai-ultra": "Google AI Ultra plan"}
    hermes_cli.model_picker_usage = picker_usage
    monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.model_picker_usage", picker_usage)

    # Simulate partial imports (e.g. providers/auth absent) so on_demand_usage_providers
    # still discovers google-ai-ultra on its own.
    monkeypatch.setitem(sys.modules, "providers", None)

    agent = ModuleType("agent")
    account_usage = ModuleType("agent.account_usage")
    fetched = []

    def fake_fetch(provider, **kwargs):
        fetched.append((provider, kwargs))
        return SimpleNamespace(
            provider="google-ai-ultra",
            available=True,
            plan=None,
            fetched_at=now,
            identity=None,
            unavailable_reason=None,
            windows=[
                SimpleNamespace(
                    label="Monthly allowance",
                    used_percent=45.0,
                    reset_at=reset,
                    scope="account",
                )
            ],
            details=[],
        )

    account_usage.fetch_account_usage = fake_fetch
    agent.account_usage = account_usage
    monkeypatch.setitem(sys.modules, "agent", agent)
    monkeypatch.setitem(sys.modules, "agent.account_usage", account_usage)

    inserted = qh.poll_profile_once(now=now.timestamp())
    assert inserted == 1
    assert fetched == [("google-ai-ultra", {"read_only": True})]

    history = qh.query_history(days=7, provider="google-account", now=now.timestamp() + 10)
    assert len(history["series"]) == 1
    series = history["series"][0]
    assert series["provider"] == "google-ai-ultra"
    assert series["window_label"] == "Monthly allowance"
    assert series["points"][0]["used_fraction"] == 0.45


def test_shared_poller_registry_matches_across_module_reloads(api):
    assert api._quota_history._pollers is qh._pollers
    assert api._quota_history._poller_lock is qh._poller_lock


def test_downsample_enforces_max_points_across_all_sizes_and_resets():
    def make_points(count, *, reset_at=()):
        reset_set = set(reset_at)
        reset_val = 1_000_000
        pts = []
        for i in range(count):
            if i in reset_set:
                reset_val += 100_000
            pts.append(
                {"ts_ms": i * 1000, "used_fraction": i / max(1, count), "resets_at_ms": reset_val}
            )
        return pts

    # Inputs at or below max_points are returned unchanged.
    small = make_points(400)
    assert qh._downsample(small, 400) == small

    # Inputs between max_points + 1 and 2 * max_points, as well as larger series,
    # must strictly obey max_points while keeping endpoints in chronological order.
    for size in (401, 500, 700, 795, 796, 1000, 1440):
        pts = make_points(size)
        reduced = qh._downsample(pts, 400)
        assert len(reduced) == 400
        assert reduced[0] == pts[0]
        assert reduced[-1] == pts[-1]
        timestamps = [p["ts_ms"] for p in reduced]
        assert timestamps == sorted(set(timestamps))

    # Reset transition pairs (i - 1, i) are preserved when they fit within max_points.
    pts_with_resets = make_points(1000, reset_at=(123, 456, 789))
    reduced_resets = qh._downsample(pts_with_resets, 400)
    assert len(reduced_resets) == 400
    kept_ts = {p["ts_ms"] for p in reduced_resets}
    for boundary in (123, 456, 789):
        assert pts_with_resets[boundary - 1]["ts_ms"] in kept_ts
        assert pts_with_resets[boundary]["ts_ms"] in kept_ts

    # Even when reset transitions alone exceed max_points, the cap is still enforced.
    noisy = make_points(600, reset_at=range(1, 600))
    reduced_noisy = qh._downsample(noisy, 400)
    assert len(reduced_noisy) == 400
    assert reduced_noisy[0] == noisy[0]
    assert reduced_noisy[-1] == noisy[-1]
    assert [p["ts_ms"] for p in reduced_noisy] == sorted({p["ts_ms"] for p in reduced_noisy})

    # Boundary values for max_points.
    sample_10 = make_points(10, reset_at=(3, 7))
    assert qh._downsample(sample_10, 0) == []
    assert qh._downsample(sample_10, 1) == [sample_10[-1]]
    assert qh._downsample(sample_10, 2) == [sample_10[0], sample_10[-1]]


def test_query_history_bounds_returned_points_to_max_points_per_series(tmp_path, monkeypatch):
    _wire_profile_db(tmp_path, monkeypatch)
    base = datetime(2026, 12, 10, 0, 0, tzinfo=UTC).timestamp()
    reset_ms = int((base + 86400 * 7) * 1000)
    samples = [
        qh.QuotaSample(
            ts=base + i * 600,
            provider="openai-codex",
            account_id="",
            account_label="",
            window_label="Weekly",
            scope="account",
            used_fraction=(i % 100) / 100.0,
            resets_at_ms=reset_ms,
            credits_remaining_usd=None,
            credits_today_usd=None,
            plan="Plus",
        )
        for i in range(500)
    ]
    assert qh.record_samples(samples, now=base + 500 * 600) == 500
    history = qh.query_history(days=7, now=base + 500 * 600 + 60)
    assert len(history["series"]) == 1
    points = history["series"][0]["points"]
    assert len(points) == qh.MAX_POINTS_PER_SERIES
    assert points[0]["ts_ms"] == int(round(samples[0].ts * 1000))
    assert points[-1]["ts_ms"] == int(round(samples[-1].ts * 1000))
