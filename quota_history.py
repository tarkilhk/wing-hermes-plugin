"""Profile-local quota and credit history for Wing's Usage -> Providers view.

Captures snapshots passively from Hermes's in-memory ``account_usage_cache`` on
turn/session hooks and optionally polls configured providers on a 30-minute
background interval (read-only, respecting Hermes's own credential helpers).
All data stays in the active profile's ``plugin-data/wing/quota_history.db``
SQLite database and auto-prunes to a rolling retention window.
"""

from __future__ import annotations

import contextvars
import logging
import math
import os
import re
import sys
import threading
import time
import types
from collections.abc import Iterable
from contextlib import closing
from datetime import datetime
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

CONTRACT_VERSION = 1
DEFAULT_DAYS = 7
RETENTION_DAYS = 30
DEFAULT_POLL_INTERVAL_S = 1800  # 30 minutes
MIN_POLL_INTERVAL_S = 300  # 5 minutes floor when enabled
MIN_SAMPLE_INTERVAL_S = 300  # dedupe flat readings within 5 minutes
MIN_FRACTION_DELTA = 0.001  # record immediately if used% moved by >= 0.1%
MIN_CREDIT_DELTA_USD = 0.01  # record immediately if balance moved by >= $0.01
INITIAL_POLL_DELAY_S = 5  # quick first poll without blocking request startup
MAX_POINTS_PER_SERIES = 400
CREDITS_WINDOW_LABEL = "__credits__"

_BALANCE_PATTERNS = (
    re.compile(
        r"(?:credits?\s+balance|remaining\s+credits?|credits?\s+left)\s*:\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)",
        re.I,
    ),
    re.compile(r"balance\s*:\s*\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)", re.I),
    re.compile(r"remaining\s*:\s*\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)", re.I),
)
_TODAY_PATTERNS = (
    re.compile(
        r"(?:today|spend\s+today|used\s+today)\s*:\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]+)?)", re.I
    ),
    re.compile(r"\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s+today\b", re.I),
)


class QuotaSample(NamedTuple):
    ts: float
    provider: str
    account_id: str
    account_label: str
    window_label: str
    scope: str
    used_fraction: float | None
    resets_at_ms: int | None
    credits_remaining_usd: float | None
    credits_today_usd: float | None
    plan: str


def _shared_poller_state() -> types.ModuleType:
    # `__init__.py` and `dashboard/plugin_api.py` load this module under distinct
    # names; share one poller lock/registry across the Hermes process.
    holder = sys.modules.get("_wing_quota_history_state_v1")
    if holder is None:
        holder = types.ModuleType("_wing_quota_history_state_v1")
        vars(holder).update(lock=threading.Lock(), pollers={})
        holder = sys.modules.setdefault(holder.__name__, holder)
    return holder


_state = vars(_shared_poller_state())
_poller_lock: threading.Lock = _state["lock"]
_pollers: dict[str, tuple[threading.Thread, threading.Event]] = _state["pollers"]


def configured_poll_interval_seconds() -> int:
    """Poll interval in seconds (`0` disables active background polling)."""
    raw = os.environ.get("WING_QUOTA_POLL_INTERVAL_S")
    if raw is None or not raw.strip():
        return DEFAULT_POLL_INTERVAL_S
    try:
        value = int(raw.strip())
    except ValueError:
        return DEFAULT_POLL_INTERVAL_S
    if value <= 0:
        return 0
    return max(MIN_POLL_INTERVAL_S, value)


def _database():
    from plugins.plugin_storage import plugin_db

    db = plugin_db("wing", "quota_history.db")
    _init_schema(db)
    return db


def _init_schema(db) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS quota_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            provider TEXT NOT NULL,
            account_id TEXT NOT NULL DEFAULT '',
            account_label TEXT NOT NULL DEFAULT '',
            window_label TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'account',
            used_fraction REAL,
            resets_at_ms INTEGER,
            credits_remaining_usd REAL,
            credits_today_usd REAL,
            plan TEXT NOT NULL DEFAULT ''
        )"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_quota_samples_series
           ON quota_samples(provider, account_id, window_label, ts)"""
    )
    db.execute(
        """CREATE INDEX IF NOT EXISTS idx_quota_samples_ts
           ON quota_samples(ts)"""
    )


def _canonical_provider(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"codex", "openai-codex", "chatgpt", "openai_codex"}:
        return "openai-codex"
    if raw in {"claude", "anthropic"}:
        return "anthropic"
    if raw in {"nous", "nous-portal", "nous_portal"}:
        return "nous"
    if raw in {"openrouter", "open-router"}:
        return "openrouter"
    if raw in {
        "google-ai-ultra",
        "google_ai_ultra",
        "google-account",
        "solstice",
        "solstice-oauth",
    }:
        return "google-ai-ultra"
    return raw


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _reset_at_ms(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        try:
            return int(round(value.timestamp() * 1000))
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, (int, float)):
        f = _finite_float(value)
        if f is None or f <= 0:
            return None
        return int(round(f if f > 1e11 else f * 1000))
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return int(round(datetime.fromisoformat(text).timestamp() * 1000))
        except ValueError:
            return None
    return None


def _parse_dollar(text: str, patterns: tuple[re.Pattern[str], ...]) -> float | None:
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            try:
                value = float(match.group(1).replace(",", ""))
                if math.isfinite(value) and value >= 0:
                    return value
            except ValueError:
                continue
    return None


def parse_credit_details(details: Iterable[Any]) -> tuple[float | None, float | None]:
    """Extract (remaining_usd, today_usd) from Hermes account-usage detail lines."""
    remaining: float | None = None
    today: float | None = None
    for item in details or ():
        line = str(item or "").strip()
        if not line:
            continue
        if remaining is None:
            remaining = _parse_dollar(line, _BALANCE_PATTERNS)
        if today is None:
            today = _parse_dollar(line, _TODAY_PATTERNS)
    return remaining, today


def _snapshot_ts(snapshot: Any, fallback_now: float) -> float:
    fetched = getattr(snapshot, "fetched_at", None)
    if isinstance(fetched, datetime):
        try:
            ts = fetched.timestamp()
            if math.isfinite(ts) and ts > 0:
                return ts
        except (OSError, OverflowError, ValueError):
            pass
    return fallback_now


def samples_from_snapshot(
    snapshot: Any,
    *,
    provider_override: str | None = None,
    account_id: str = "",
    account_label: str = "",
    now: float | None = None,
) -> list[QuotaSample]:
    """Convert one Hermes AccountUsageSnapshot into normalized QuotaSample rows."""
    if snapshot is None:
        return []
    if getattr(snapshot, "unavailable_reason", None):
        return []
    provider = _canonical_provider(provider_override or getattr(snapshot, "provider", ""))
    if not provider:
        return []
    fallback_now = time.time() if now is None else float(now)
    ts = _snapshot_ts(snapshot, fallback_now)
    ident = str(account_id or getattr(snapshot, "identity", None) or "").strip()
    label = str(account_label or "").strip()
    plan = str(getattr(snapshot, "plan", None) or "").strip()
    details = getattr(snapshot, "details", ()) or ()
    remaining_usd, today_usd = parse_credit_details(details)

    out: list[QuotaSample] = []
    for window in getattr(snapshot, "windows", ()) or ():
        wlabel = str(getattr(window, "label", "") or "").strip()
        used_pct = _finite_float(getattr(window, "used_percent", None))
        if not wlabel or used_pct is None:
            continue
        used_fraction = max(0.0, min(1.0, used_pct / 100.0))
        scope = str(getattr(window, "scope", "account") or "account").strip() or "account"
        resets_ms = _reset_at_ms(getattr(window, "reset_at", None))
        out.append(
            QuotaSample(
                ts=ts,
                provider=provider,
                account_id=ident,
                account_label=label,
                window_label=wlabel,
                scope=scope,
                used_fraction=used_fraction,
                resets_at_ms=resets_ms,
                credits_remaining_usd=None,
                credits_today_usd=None,
                plan=plan,
            )
        )

    if remaining_usd is not None:
        out.append(
            QuotaSample(
                ts=ts,
                provider=provider,
                account_id=ident,
                account_label=label,
                window_label=CREDITS_WINDOW_LABEL,
                scope="account",
                used_fraction=None,
                resets_at_ms=None,
                credits_remaining_usd=remaining_usd,
                credits_today_usd=today_usd,
                plan=plan,
            )
        )
    return out


def _should_record(last_row: tuple | None, sample: QuotaSample) -> bool:
    if last_row is None:
        return True
    last_ts, last_used, last_resets, last_credits = last_row
    if sample.ts <= last_ts:
        return False
    if sample.resets_at_ms != last_resets:
        return True
    if sample.used_fraction is not None and last_used is not None:
        if abs(sample.used_fraction - last_used) >= MIN_FRACTION_DELTA:
            return True
    elif sample.used_fraction != last_used:
        return True
    if sample.credits_remaining_usd is not None and last_credits is not None:
        if abs(sample.credits_remaining_usd - last_credits) >= MIN_CREDIT_DELTA_USD:
            return True
    elif sample.credits_remaining_usd != last_credits:
        return True
    return (sample.ts - last_ts) >= MIN_SAMPLE_INTERVAL_S


def record_samples(samples: Iterable[QuotaSample], *, now: float | None = None) -> int:
    """Persist samples with dedupe/throttle and rolling retention pruning."""
    items = [s for s in samples if s.provider and s.window_label]
    if not items:
        return 0
    cutoff = (time.time() if now is None else float(now)) - (RETENTION_DAYS * 86400)
    inserted = 0
    with closing(_database()) as db, db:
        for sample in items:
            last_row = db.execute(
                """SELECT ts, used_fraction, resets_at_ms, credits_remaining_usd
                   FROM quota_samples
                   WHERE provider = ? AND account_id = ? AND window_label = ?
                   ORDER BY ts DESC LIMIT 1""",
                (sample.provider, sample.account_id, sample.window_label),
            ).fetchone()
            if not _should_record(last_row, sample):
                continue
            db.execute(
                """INSERT INTO quota_samples (
                       ts, provider, account_id, account_label, window_label,
                       scope, used_fraction, resets_at_ms,
                       credits_remaining_usd, credits_today_usd, plan
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    sample.ts,
                    sample.provider,
                    sample.account_id,
                    sample.account_label,
                    sample.window_label,
                    sample.scope,
                    sample.used_fraction,
                    sample.resets_at_ms,
                    sample.credits_remaining_usd,
                    sample.credits_today_usd,
                    sample.plan,
                ),
            )
            inserted += 1
        db.execute("DELETE FROM quota_samples WHERE ts < ?", (cutoff,))
    return inserted


def _current_home_key() -> str | None:
    try:
        from hermes_constants import hermes_home_key

        return str(hermes_home_key())
    except Exception:
        return None


def record_from_cache(*_, now: float | None = None, **__) -> int:
    """Fail-open hook: snapshot current profile's Hermes account_usage_cache."""
    try:
        from agent import account_usage_cache as cache
    except Exception:
        return 0
    home = _current_home_key()
    if home is None:
        return 0

    try:
        with cache._lock:
            entries = [
                (key, snap)
                for key, snap in cache._snapshots.items()
                if isinstance(key, tuple) and len(key) >= 3 and key[0] == home
            ]
    except Exception:
        return 0

    samples: list[QuotaSample] = []
    # Deduplicate when Hermes stores the same snapshot under both legacy (identity_id='')
    # and identity slots: record all named slots for multi-account providers, otherwise
    # prefer the legacy slot when present.
    by_provider_legacy: dict[str, Any] = {}
    by_provider_ident: dict[str, list[tuple[str, Any]]] = {}
    for key, snap in entries:
        provider = _canonical_provider(key[1])
        ident = str(key[2] or "").strip()
        if not provider or snap is None:
            continue
        if ident:
            by_provider_ident.setdefault(provider, []).append((ident, snap))
        else:
            by_provider_legacy[provider] = snap

    all_providers = set(by_provider_legacy) | set(by_provider_ident)
    for provider in sorted(all_providers):
        ident_rows = by_provider_ident.get(provider, [])
        if len(ident_rows) > 1:
            for ident, snap in ident_rows:
                samples.extend(
                    samples_from_snapshot(
                        snap, provider_override=provider, account_id=ident, now=now
                    )
                )
        elif provider in by_provider_legacy:
            samples.extend(
                samples_from_snapshot(
                    by_provider_legacy[provider],
                    provider_override=provider,
                    account_id="",
                    now=now,
                )
            )
        elif ident_rows:
            ident, snap = ident_rows[0]
            samples.extend(
                samples_from_snapshot(snap, provider_override=provider, account_id=ident, now=now)
            )

    try:
        return record_samples(samples, now=now)
    except Exception:
        logger.debug("wing quota_history cache record failed", exc_info=True)
        return 0


def _discover_poll_targets() -> list[dict[str, Any]]:
    """Return read-only fetch targets for signed-in providers in this profile,
    including on-demand plugin providers such as ``google-ai-ultra``."""
    targets: list[dict[str, Any]] = []
    seen_single: set[str] = set()
    pooled_slugs: set[str] = set()

    try:
        from hermes_cli.auth import read_credential_pool

        pools = read_credential_pool() or {}
    except Exception:
        pools = {}

    try:
        from agent.account_usage_cache import _identity_id_for
    except Exception:
        _identity_id_for = None

    try:
        from agent.account_usage_cache import has_account_usage
        from hermes_cli.model_picker_usage import _signed_in_for_usage
        from hermes_cli.models import _provider_has_credentials
        from providers import list_providers

        for profile in list_providers():
            raw_slug = str(getattr(profile, "name", "") or "").strip().lower()
            slug = _canonical_provider(raw_slug)
            if not raw_slug or not has_account_usage(raw_slug):
                continue
            pool_entries = list(pools.get(raw_slug) or ())
            if len(pool_entries) >= 2 and _identity_id_for is not None:
                pooled_slugs.add(raw_slug)
                for entry in pool_entries:
                    api_key = str(getattr(entry, "runtime_api_key", "") or "").strip()
                    if not api_key:
                        continue
                    ident = _identity_id_for(raw_slug, entry)
                    label = str(
                        getattr(entry, "label", "") or getattr(entry, "id", "") or ""
                    ).strip()
                    targets.append(
                        {
                            "provider": raw_slug,
                            "canonical": slug,
                            "identity_id": ident,
                            "account_label": label,
                            "base_url": getattr(entry, "base_url", None),
                            "api_key": api_key,
                            "pooled": True,
                        }
                    )
            elif raw_slug not in seen_single:
                if _signed_in_for_usage(profile, raw_slug, _provider_has_credentials):
                    seen_single.add(raw_slug)
                    targets.append(
                        {
                            "provider": raw_slug,
                            "canonical": slug,
                            "identity_id": "",
                            "account_label": "",
                            "base_url": None,
                            "api_key": None,
                            "pooled": False,
                        }
                    )
    except Exception:
        logger.debug("wing quota_history provider discovery failed", exc_info=True)

    # Also consult Hermes's authoritative on-demand provider list so plugin
    # providers with `fetch_mode: on_demand` (such as `google-ai-ultra`) are
    # polled even when another discovery helper above is unavailable.
    try:
        from hermes_cli.model_picker_usage import on_demand_usage_providers

        for raw_slug in on_demand_usage_providers():
            norm_slug = str(raw_slug or "").strip().lower()
            if not norm_slug or norm_slug in seen_single or norm_slug in pooled_slugs:
                continue
            seen_single.add(norm_slug)
            targets.append(
                {
                    "provider": norm_slug,
                    "canonical": _canonical_provider(norm_slug),
                    "identity_id": "",
                    "account_label": "",
                    "base_url": None,
                    "api_key": None,
                    "pooled": False,
                }
            )
    except Exception:
        logger.debug("wing quota_history on-demand discovery failed", exc_info=True)

    return targets


def poll_profile_once(*, now: float | None = None) -> int:
    """Poll configured providers once (read-only) and record snapshots."""
    try:
        from agent.account_usage import fetch_account_usage
    except Exception:
        return record_from_cache(now=now)

    targets = _discover_poll_targets()
    if not targets:
        return record_from_cache(now=now)

    collected: list[QuotaSample] = []
    for target in targets:
        try:
            if target["pooled"]:
                snap = fetch_account_usage(
                    target["provider"],
                    base_url=target["base_url"],
                    api_key=target["api_key"],
                    read_only=True,
                    identity_id=target["identity_id"],
                )
            else:
                snap = fetch_account_usage(target["provider"], read_only=True)
        except Exception:
            continue
        if snap is not None and getattr(snap, "available", False):
            collected.extend(
                samples_from_snapshot(
                    snap,
                    provider_override=target["canonical"],
                    account_id=target["identity_id"] if target["pooled"] else "",
                    account_label=target["account_label"],
                    now=now,
                )
            )

    inserted = 0
    if collected:
        try:
            inserted = record_samples(collected, now=now)
        except Exception:
            logger.debug("wing quota_history poll record failed", exc_info=True)
    # Also sweep any snapshots already populated in account_usage_cache.
    inserted += record_from_cache(now=now)
    return inserted


def ensure_poller_started(interval_seconds: int | None = None) -> bool:
    """Start at most one daemon poller thread per Hermes profile home."""
    interval = (
        configured_poll_interval_seconds()
        if interval_seconds is None
        else (0 if interval_seconds <= 0 else max(MIN_POLL_INTERVAL_S, int(interval_seconds)))
    )
    if interval <= 0:
        return False
    home = _current_home_key()
    if not home:
        return False

    with _poller_lock:
        existing = _pollers.get(home)
        if existing is not None and existing[0].is_alive():
            return False
        stop_event = threading.Event()
        ctx = contextvars.copy_context()

        def _loop() -> None:
            # First tick waits a brief moment so startup/request latency stays zero.
            if stop_event.wait(min(INITIAL_POLL_DELAY_S, interval)):
                return
            while not stop_event.is_set():
                try:
                    poll_profile_once()
                except Exception:
                    logger.debug("wing quota_history poller tick failed", exc_info=True)
                if stop_event.wait(interval):
                    return

        thread = threading.Thread(
            target=ctx.run,
            args=(_loop,),
            name=f"wing-quota-history-{abs(hash(home)) % 10000}",
            daemon=True,
        )
        _pollers[home] = (thread, stop_event)
        thread.start()
        return True


def stop_all_pollers() -> None:
    """Stop active background pollers (primarily for tests/shutdown)."""
    with _poller_lock:
        items = list(_pollers.values())
        _pollers.clear()
    for _, event in items:
        event.set()


def _evenly_spaced(indices: list[int], count: int) -> list[int]:
    """Select `count` evenly spaced items from `indices` (`0 < count < len(indices)`)."""
    total = len(indices)
    return [indices[((2 * j + 1) * total) // (2 * count)] for j in range(count)]


def _downsample(
    points: list[dict[str, Any]], max_points: int = MAX_POINTS_PER_SERIES
) -> list[dict[str, Any]]:
    if max_points <= 0:
        return []
    n = len(points)
    if n <= max_points:
        return points
    if max_points == 1:
        return [points[-1]]

    keep: set[int] = {0, n - 1}
    for i in range(1, n):
        if points[i - 1].get("resets_at_ms") != points[i].get("resets_at_ms"):
            keep.add(i - 1)
            keep.add(i)

    if len(keep) > max_points:
        interior = sorted(keep - {0, n - 1})
        slots = max_points - 2
        selected = {0, n - 1}
        if slots > 0:
            selected.update(_evenly_spaced(interior, slots))
        keep = selected
    elif len(keep) < max_points:
        remaining_budget = max_points - len(keep)
        candidates = [i for i in range(1, n - 1) if i not in keep]
        keep.update(_evenly_spaced(candidates, remaining_budget))

    return [points[i] for i in sorted(keep)]


def query_history(
    *,
    days: int = DEFAULT_DAYS,
    provider: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Return profile-local quota & credit history grouped by provider/account/window."""
    clamped_days = max(1, min(RETENTION_DAYS, int(days)))
    current = time.time() if now is None else float(now)
    cutoff = current - (clamped_days * 86400)
    canonical_filter = _canonical_provider(provider) if provider else None

    with closing(_database()) as db:
        if canonical_filter:
            rows = db.execute(
                """SELECT ts, provider, account_id, account_label, window_label,
                          scope, used_fraction, resets_at_ms,
                          credits_remaining_usd, credits_today_usd, plan
                   FROM quota_samples
                   WHERE ts >= ? AND provider = ?
                   ORDER BY provider, account_id, window_label, ts ASC""",
                (cutoff, canonical_filter),
            ).fetchall()
        else:
            rows = db.execute(
                """SELECT ts, provider, account_id, account_label, window_label,
                          scope, used_fraction, resets_at_ms,
                          credits_remaining_usd, credits_today_usd, plan
                   FROM quota_samples
                   WHERE ts >= ?
                   ORDER BY provider, account_id, window_label, ts ASC""",
                (cutoff,),
            ).fetchall()

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for (
        ts,
        prov,
        acc_id,
        acc_label,
        win_label,
        scope,
        used_fraction,
        resets_at_ms,
        credits_remaining_usd,
        credits_today_usd,
        plan,
    ) in rows:
        key = (prov, acc_id, win_label)
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "provider": prov,
                "account_id": acc_id,
                "account_label": acc_label,
                "window_label": win_label,
                "scope": scope,
                "plan": plan,
                "points": [],
            }
            grouped[key] = entry
        else:
            if acc_label:
                entry["account_label"] = acc_label
            if plan:
                entry["plan"] = plan
        entry["points"].append(
            {
                "ts_ms": int(round(ts * 1000)),
                "used_fraction": used_fraction,
                "resets_at_ms": resets_at_ms,
                "credits_remaining_usd": credits_remaining_usd,
                "credits_today_usd": credits_today_usd,
            }
        )

    series = []
    for entry in grouped.values():
        entry["points"] = _downsample(entry["points"])
        series.append(entry)

    return {
        "contractVersion": CONTRACT_VERSION,
        "days": clamped_days,
        "pollIntervalSeconds": configured_poll_interval_seconds(),
        "retentionDays": RETENTION_DAYS,
        "series": series,
    }
