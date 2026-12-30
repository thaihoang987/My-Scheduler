"""v0.6.4 - 4 duong lam thiet bi khong duoc tat: Bat cuong che + Thiet bi mo cung
khi mat ket noi/lenh loi, va sua gio Tat ve qua khu khi khung dang chay."""
from datetime import datetime, timedelta

import pytest

from app import companion, crud, homeassistant, manual_timer
from app.api import schedules as schedules_api
from app.models import ScheduleIn
from tests.test_backend import TZ
from tests.test_companion import PUMP, VALVES, fresh_companion, ha, make_rule, run, settle  # noqa: F401
from tests.test_reliability import make_pair, ran_on, reset_ha_health  # noqa: F401

OFF_CALL = ("homeassistant", "turn_off", ["switch.a"])


@pytest.fixture(autouse=True)
def fresh_timers():
    manual_timer._active.clear()
    yield
    manual_timer._active.clear()


def _state(value):
    return [{"entity_id": "switch.a", "state": value}]


def test_forced_on_expiring_while_unavailable_turns_off_when_back(fake_ha):
    async def go():
        await manual_timer.start(["switch.a"], 0.0005)
        fake_ha.calls.clear()
        fake_ha.states = _state("unavailable")
        await settle(0.1)
        assert fake_ha.calls == [] and len(crud.list_manual_timers()) == 1
        fake_ha.states = _state("on")
        await manual_timer.on_device_back("switch.a", {"state": "unavailable"}, {"state": "on"})

    run(go())
    assert fake_ha.calls == [OFF_CALL]
    assert crud.list_manual_timers() == [] and manual_timer.list_active() == []


def test_forced_on_expiring_while_ha_unreachable_is_kept(fake_ha, monkeypatch):
    monkeypatch.setattr(manual_timer, "RETRY_SECONDS", 0)
    real = fake_ha.get_states

    async def down():
        raise RuntimeError("HA down")

    async def go():
        await manual_timer.start(["switch.a"], 0.0005)
        fake_ha.calls.clear()
        monkeypatch.setattr(homeassistant, "get_states", down)
        await settle(0.1)
        assert len(crud.list_manual_timers()) == 1
        monkeypatch.setattr(homeassistant, "get_states", real)
        fake_ha.states = _state("on")
        await manual_timer.retry_pending()

    run(go())
    assert fake_ha.calls == [OFF_CALL] and crud.list_manual_timers() == []


def test_forced_on_again_drops_old_pending_off(fake_ha):
    async def go():
        await manual_timer.start(["switch.a"], 0.0005)
        fake_ha.states = _state("unavailable")
        await settle(0.1)
        await manual_timer.start(["switch.a"], None)
        fake_ha.calls.clear()
        fake_ha.states = _state("on")
        await manual_timer.retry_pending()

    run(go())
    assert fake_ha.calls == [] and crud.list_manual_timers() == []


def test_companion_turns_off_when_pump_comes_back(ha):
    make_rule()

    async def go():
        await companion.sync()
        await ha.set(VALVES[0], "on")
        await settle()
        await ha.set(PUMP, "unavailable")
        await ha.set(VALVES[0], "off")
        await settle(0.1)
        ha.calls.clear()
        await ha.set(PUMP, "on")
        await settle(0.15)

    run(go())
    assert [c[1] for c in ha.calls] == ["turn_off"]


def test_companion_failed_off_is_retried(ha, monkeypatch):
    make_rule()
    monkeypatch.setattr(companion, "RETRY_DELAYS", (0, 0))
    real = homeassistant.call_service
    offs = []

    async def flaky(domain, service, entity_ids, data):
        if service == "turn_off" and entity_ids == [PUMP]:
            offs.append(1)
            if len(offs) < 3:
                raise RuntimeError("HA busy")
        await real(domain, service, entity_ids, data)

    monkeypatch.setattr(homeassistant, "call_service", flaky)

    async def go():
        await companion.sync()
        await ha.set(VALVES[0], "on")
        await settle()
        await ha.set(VALVES[0], "off")
        await settle(0.2)

    run(go())
    assert len(offs) == 3 and ha.calls[-1][1] == "turn_off"


def _running_range():
    now = datetime.now(TZ).replace(microsecond=0)
    start = now - timedelta(minutes=30)
    on, off = make_pair(start.strftime("%H:%M:%S"), (now + timedelta(minutes=30)).strftime("%H:%M:%S"))
    ran_on(on, start)
    return now, on, off


def _save(schedule, **changes):
    run(schedules_api.update_schedule(schedule["id"], ScheduleIn(**{**schedule, **changes})))


def test_moving_end_into_past_turns_off_now(fake_ha):
    now, on, off = _running_range()
    fake_ha.states = _state("on")
    _save(on)
    _save(off, time=(now - timedelta(minutes=10)).strftime("%H:%M:%S"))
    assert fake_ha.calls == [OFF_CALL] and crud.list_ranges() == []


def test_moving_end_later_keeps_catch_up(fake_ha):
    now, on, off = _running_range()
    fake_ha.states = _state("on")
    later = now + timedelta(minutes=45)
    _save(off, time=later.strftime("%H:%M:%S"))
    assert fake_ha.calls == []
    assert [r["deadline"] for r in crud.list_ranges()] == [later.isoformat()]


def test_moving_end_into_past_while_unavailable_keeps_range(fake_ha):
    now, on, off = _running_range()
    fake_ha.states = _state("unavailable")
    _save(off, time=(now - timedelta(minutes=10)).strftime("%H:%M:%S"))
    assert len(crud.list_ranges()) == 1
    fake_ha.calls.clear()
    fake_ha.states = _state("on")
    from app import scheduler_engine
    run(scheduler_engine.on_device_back("switch.a", {"state": "unavailable"}, {"state": "on"}))
    assert fake_ha.calls == [OFF_CALL] and crud.list_ranges() == []
