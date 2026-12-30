"""v0.6.2 - HA khoi dong lai: thiet bi unavailable/chua duoc nap luc toi gio Tat
van phai duoc tat khi ket noi lai."""
from datetime import datetime, timedelta

from app import crud, homeassistant, scheduler_engine
from tests.test_backend import TZ
from tests.test_reliability import make_pair, ran_on, reset_ha_health, run  # noqa: F401

NOW = datetime(2026, 10, 2, 8, 0, tzinfo=TZ)


def _open_range():
    on, off = make_pair("20:00:00", "22:00:00")
    ran_on(on, datetime(2026, 10, 1, 20, 0, tzinfo=TZ))
    return on, off


def _open_recent_range():
    """Khung vua ket thuc 1 tieng truoc (theo gio that, on_device_back dung dong ho that)."""
    start = datetime.now(TZ).replace(microsecond=0) - timedelta(hours=2)
    on, off = make_pair(start.strftime("%H:%M:%S"), (start + timedelta(hours=1)).strftime("%H:%M:%S"))
    ran_on(on, start)
    return on, off


def _state(value):
    return [{"entity_id": "switch.a", "state": value}]


def test_entity_not_loaded_yet_keeps_range(fake_ha):
    on, _ = _open_range()
    fake_ha.states = []  # HA vua khoi dong, tich hop chua nap xong
    assert run(scheduler_engine.recover_ranges(NOW)) == []
    assert len(crud.list_ranges()) == 1
    fake_ha.states = _state("on")
    assert run(scheduler_engine.recover_ranges(NOW)) == [on["id"]]


def test_device_back_event_turns_off(fake_ha):
    _open_recent_range()
    fake_ha.states = _state("unavailable")
    run(scheduler_engine.recover_ranges(datetime.now(TZ)))
    assert fake_ha.calls == []
    fake_ha.states = _state("on")
    run(scheduler_engine.on_device_back("switch.a", {"state": "unavailable"}, {"state": "on"}))
    assert fake_ha.calls == [("homeassistant", "turn_off", ["switch.a"])]
    assert crud.list_ranges() == []


def test_scheduled_off_while_unavailable_is_caught_up(fake_ha):
    now = datetime.now(TZ)
    start, end = now - timedelta(minutes=10), now - timedelta(seconds=5)
    on, off = make_pair(start.strftime("%H:%M:%S"), end.strftime("%H:%M:%S"))
    ran_on(on, start.replace(microsecond=0))
    fake_ha.states = _state("unavailable")
    run(scheduler_engine._process_schedule(crud.get_schedule(off["id"]), "skip"))
    assert len(crud.list_ranges()) == 1
    fake_ha.calls.clear()
    fake_ha.states = _state("on")
    run(scheduler_engine.on_device_back("switch.a", {"state": "unavailable"}, {"state": "on"}))
    assert fake_ha.calls == [("homeassistant", "turn_off", ["switch.a"])]
    assert crud.list_ranges() == []


def test_failed_off_is_retried(fake_ha, monkeypatch):
    _open_recent_range()
    fake_ha.states = _state("on")
    monkeypatch.setattr(scheduler_engine, "RETRY_DELAYS", (0,))
    real = fake_ha.call_service
    attempts = []

    async def flaky(*args):
        attempts.append(1)
        if len(attempts) == 1:
            raise TimeoutError("HA starting")
        await real(*args[:4])

    async def stable():
        return True

    monkeypatch.setattr(homeassistant, "call_service", flaky)
    monkeypatch.setattr(homeassistant, "ensure_stable", stable)

    async def scenario():
        await scheduler_engine.recover_ranges(datetime.now(TZ))
        await scheduler_engine._retry_task

    run(scenario())
    assert len(attempts) == 2 and crud.list_ranges() == []
