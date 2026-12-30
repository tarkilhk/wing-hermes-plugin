"""Asynchronous A2A remote-agent delegation runtime for Wing Companion."""

from __future__ import annotations

from pathlib import Path

SKILL_NAME = "async"
SKILL_PATH = Path(__file__).parent / "guide" / "SKILL.md"
SKILL_DESCRIPTION = "Delegate work to a configured asynchronous A2A peer and handle its report."

__all__ = [
    "DELEGATE_SCHEMA",
    "HostBroker",
    "Ledger",
    "SKILL_DESCRIPTION",
    "SKILL_NAME",
    "SKILL_PATH",
    "call_broker",
    "delegate_async",
    "receiver_status",
    "start_broker_if_default",
]


def __getattr__(name: str):
    if name in ("DELEGATE_SCHEMA", "delegate_async"):
        from . import tool

        return getattr(tool, name)
    if name in ("HostBroker", "call_broker", "receiver_status", "start_broker_if_default"):
        from . import broker

        return getattr(broker, name)
    if name == "Ledger":
        from . import ledger

        return ledger.Ledger
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
