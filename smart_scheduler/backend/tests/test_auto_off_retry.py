"""Lenh "Tu tat sau khi bat" bi loi (vd HA vua khoi dong) phai duoc thu lai."""
import asyncio

from app import auto_off, crud, homeassistant
from tests.test_reliability import reset_ha_health, run  # noqa: F401


def test_failed_auto_off_is_retried(fake_ha, monkeypatch):
    calls = []

    async def flaky(domain, service, targets, data):
        calls.append(targets)
        if len(calls) == 1:
            raise RuntimeError("HA dang khoi dong")

    monkeypatch.setattr(homeassistant, "call_service", flaky)
    monkeypatch.setattr(auto_off, "RETRY_DELAYS", (0.01,))
    schedule = {"id": "a1", "name": "Tu tat"}
    rule_map = {"switch.a": (60, schedule)}
    monkeypatch.setattr(auto_off, "rules", lambda schedules=None: rule_map)
    monkeypatch.setattr(crud, "list_auto_off_state", lambda: {"switch.a": "2026-01-01T00:00:00+00:00"})
    monkeypatch.setitem(auto_off._states, "switch.a", "on")

    async def scenario():
        try:
            await auto_off._settle("switch.a", auto_off._now(), rule_map)
            await asyncio.sleep(0.1)
        finally:
            auto_off._cancel("switch.a")
            auto_off._sent.discard("switch.a")
            auto_off._fails.clear()

    run(scenario())
    assert len(calls) == 2
