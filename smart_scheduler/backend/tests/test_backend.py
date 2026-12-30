import json
import asyncio
import sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import crud, db, presence, scheduler_engine
from app.scheduler_engine import compute_next_run, condition_ok

TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def run(coro):
    return asyncio.run(coro)


def make_schedule(**over):
    data = {
        "name": "Test",
        "target_entities": ["switch.a"],
        "action": {"domain": "switch", "service": "turn_on", "service_data": {}},
        "time": "06:00:00",
        "timezone": "Asia/Ho_Chi_Minh",
        "card_enabled": None,
    }
    data.update(over)
    return crud.create_schedule(data)


# ---- migration card_enabled ----

def test_card_enabled_migration_from_group_off(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    db._local.conn.close()
    db._local.conn = None
    old_schema = db.SCHEMA.replace("    card_enabled INTEGER NOT NULL DEFAULT 1,\n", "")
    conn = sqlite3.connect(path)
    conn.executescript(old_schema)
    conn.execute("INSERT INTO schedules(id,name,enabled,time,group_off,created_at,updated_at) VALUES('a','A',0,'10:00',1,'x','x')")
    conn.execute("INSERT INTO schedules(id,name,enabled,time,group_off,created_at,updated_at) VALUES('b','B',0,'10:00',0,'x','x')")
    conn.commit()
    conn.close()
    db.init_db()
    db.init_db()  # chay lai khong duoc chuyen du lieu lan 2
    rows = {s["id"]: (s["enabled"], s["card_enabled"]) for s in crud.list_schedules()}
    assert rows == {"a": (True, False), "b": (False, True)}


def test_group_toggle_keeps_child_state():
    a = make_schedule()
    b = make_schedule()
    crud.set_enabled(b["id"], False)
    crud.set_group_enabled([a["id"], b["id"]], False)
    crud.set_group_enabled([a["id"], b["id"]], True)
    got = {s["id"]: (s["enabled"], s["card_enabled"]) for s in crud.list_schedules()}
    assert got[a["id"]] == (True, True)
    assert got[b["id"]] == (False, True)


def test_update_without_card_enabled_keeps_it():
    s = make_schedule()
    crud.set_group_enabled([s["id"]], False)
    assert crud.update_schedule(s["id"], {"name": "x", "card_enabled": None})["card_enabled"] is False


def test_card_disabled_has_no_next_run():
    s = make_schedule()
    crud.set_group_enabled([s["id"]], False)
    assert compute_next_run(crud.get_schedule(s["id"]), pause=None) is None


# ---- dieu kien ----

@pytest.mark.parametrize(
    "actual,op,expected,ok",
    [
        ("on", "eq", "on", True),
        ("off", "eq", "on", False),
        ("off", "ne", "on", True),
        (None, "ne", "on", False),
        ("55.2", "lt", "60", True),
        ("65", "lt", "60", False),
        ("30", "gte", "30", True),
        ("31", "gt", "30", True),
        ("unavailable", "gt", "30", False),
    ],
)
def test_condition_ok(actual, op, expected, ok):
    assert condition_ok(actual, {"entity_id": "sensor.x", "state": expected, "operator": op}) is ok


def test_condition_default_operator_is_eq():
    assert condition_ok("cool", {"entity_id": "climate.x", "state": "cool"})


# ---- tam dung ----

def test_pause_moves_next_run_after_pause():
    s = make_schedule(time="06:00:00")
    now = datetime(2026, 9, 24, 5, 0, tzinfo=TZ)
    assert compute_next_run(s, now, pause=None).startswith("2026-09-24T06:00")
    pause_end = datetime(2026, 9, 26, 12, 0, tzinfo=TZ)
    assert compute_next_run(s, now, pause=pause_end).startswith("2026-09-27T06:00")


def test_paused_until_parses_setting():
    assert scheduler_engine.paused_until({"pause_until": ""}) is None
    assert scheduler_engine.paused_until({"pause_until": "2026-09-30T08:00"}).tzinfo is not None


def test_process_schedule_skips_while_paused(fake_ha):
    now = datetime.now(TZ)
    s = make_schedule(time=(now - timedelta(seconds=5)).strftime("%H:%M:%S"))
    run(scheduler_engine._process_schedule(s, "skip", None, now + timedelta(days=1)))
    assert fake_ha.calls == []
    assert crud.get_schedule(s["id"])["last_status"] == "skipped_paused"


def test_process_schedule_runs_when_not_paused(fake_ha):
    now = datetime.now(TZ)
    s = make_schedule(time=(now - timedelta(seconds=5)).strftime("%H:%M:%S"))
    run(scheduler_engine._process_schedule(s, "skip", None, None))
    assert fake_ha.calls and fake_ha.calls[0][2] == ["switch.a"]


# ---- lo gio ----

@pytest.fixture
def engine_clock(monkeypatch):
    """Dong ho CO DINH cho engine (khong phu thuoc gio chay test): sat nua dem
    (00:00-00:30) thi dat ve 00:30 de "10 phut truoc" khong lui sang hom qua.
    Truoc day cac test nay tu bo qua trong 15 phut dau moi ngay."""
    real = datetime.now(TZ).replace(microsecond=0)
    fixed = real if real.hour or real.minute >= 30 else real.replace(minute=30, second=0)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    monkeypatch.setattr(scheduler_engine, "datetime", Clock)
    return fixed


def _ten_minutes_ago():
    return (scheduler_engine.datetime.now(TZ) - timedelta(minutes=10)).strftime("%H:%M:%S")


def test_slot_before_schedule_created_is_not_missed(fake_ha, engine_clock):
    # Tao khung 23:30->02:30 luc 22:12: moc 02:30 hom nay qua truoc khi lich ton tai.
    s = make_schedule(time=_ten_minutes_ago())
    s["updated_at"] = scheduler_engine.datetime.now(TZ).isoformat()  # vua tao "bay gio"
    run(scheduler_engine._process_schedule(s, "skip", None, None))
    assert fake_ha.calls == []
    assert crud.get_schedule(s["id"])["last_status"] == "skipped_inactive"
    assert crud.list_history(50) == []


def test_slot_after_schedule_saved_is_missed(fake_ha, engine_clock):
    s = make_schedule(time=_ten_minutes_ago())
    s["updated_at"] = (scheduler_engine.datetime.now(TZ) - timedelta(days=1)).isoformat()
    run(scheduler_engine._process_schedule(s, "skip", None, None))
    assert fake_ha.calls == []
    assert [h["status"] for h in crud.list_history(50)] == ["skipped_missed"]


# ---- sao luu ----

def test_backup_roundtrip_keeps_groups_and_category():
    group = crud.create_group("Phòng Hoàng")
    crud.upsert_alias("switch.a", "switch", {"alias": "A", "icon": "mdi:sprinkler", "added": True, "category_id": group["id"]})
    s = make_schedule(conditions=[{"entity_id": "switch.b", "state": "on", "operator": "eq"}])
    crud.set_group_enabled([s["id"]], False)
    dump = crud.export_all()
    crud.import_all({"schedules": [], "entity_aliases": [], "groups": []})
    assert crud.list_groups() == []
    crud.import_all(dump)
    assert [g["name"] for g in crud.list_groups()] == ["Phòng Hoàng"]
    alias = crud.list_aliases()["switch.a"]
    assert alias["category_id"] == group["id"] and alias["icon"] == "mdi:sprinkler"
    restored = crud.get_schedule(s["id"])
    assert restored["card_enabled"] is False
    assert restored["conditions"][0]["entity_id"] == "switch.b"


def test_import_v1_backup_keeps_existing_groups():
    crud.create_group("Giữ lại")
    crud.import_all({"schedules": [], "entity_aliases": []})
    assert [g["name"] for g in crud.list_groups()] == ["Giữ lại"]


# ---- gia lap co nguoi ----

def test_presence_window_overnight():
    cfg = {**presence.DEFAULT_CONFIG, "start": "20:00", "end": "01:00", "days": [3]}  # Thu 5
    thu_2130 = datetime(2026, 9, 24, 21, 30, tzinfo=TZ)
    fri_0030 = datetime(2026, 9, 25, 0, 30, tzinfo=TZ)
    fri_2130 = datetime(2026, 9, 25, 21, 30, tzinfo=TZ)
    assert presence.window_end(cfg, thu_2130) == datetime(2026, 9, 25, 1, 0, tzinfo=TZ)
    assert presence.window_end(cfg, fri_0030) is not None  # khung bat dau tu Thu 5
    assert presence.window_end(cfg, fri_2130) is None


def test_presence_turns_devices_on_one_at_a_time(fake_ha, presence_reset):
    presence.save_config({"enabled": True, "entity_ids": ["light.a", "light.b"], "start": "18:00", "end": "23:00",
                          "on_min": 10, "on_max": 20, "gap_min": 2, "gap_max": 5, "max_concurrent": 1})
    t = datetime(2026, 9, 24, 18, 0, tzinfo=TZ)
    run(presence.tick(t))  # vua vao khung -> hen luot dau sau 2 phut
    assert fake_ha.calls == []
    run(presence.tick(t + timedelta(minutes=2)))
    assert len(fake_ha.calls) == 1 and fake_ha.calls[0][1] == "turn_on"
    first = fake_ha.calls[0][2][0]
    run(presence.tick(t + timedelta(minutes=5)))  # van dang sang, chua bat them
    assert len(fake_ha.calls) == 1
    run(presence.tick(t + timedelta(minutes=12)))  # het 10 phut -> tat
    assert fake_ha.calls[-1] == ("homeassistant", "turn_off", [first])
    run(presence.tick(t + timedelta(minutes=14)))  # nghi 2 phut -> bat thiet bi KHAC
    assert fake_ha.calls[-1][1] == "turn_on" and fake_ha.calls[-1][2][0] != first


def test_presence_turns_off_at_window_end_and_when_disabled(fake_ha, presence_reset):
    presence.save_config({"enabled": True, "entity_ids": ["light.a"], "start": "18:00", "end": "18:10",
                          "on_min": 30, "on_max": 30, "gap_min": 0, "gap_max": 0, "cooldown_minutes": 0})
    t = datetime(2026, 9, 24, 18, 0, tzinfo=TZ)
    run(presence.tick(t))
    assert fake_ha.calls[-1][1] == "turn_on"
    assert presence._on["light.a"] == datetime(2026, 9, 24, 18, 10, tzinfo=TZ)  # cat theo cuoi khung
    run(presence.tick(t + timedelta(minutes=10)))
    assert fake_ha.calls[-1] == ("homeassistant", "turn_off", ["light.a"])
    presence.save_config({"end": "23:00"})
    run(presence.tick(t + timedelta(minutes=11)))
    assert fake_ha.calls[-1][1] == "turn_on"
    presence.save_config({"enabled": False})
    run(presence.tick(t + timedelta(minutes=12)))
    assert fake_ha.calls[-1] == ("homeassistant", "turn_off", ["light.a"])
    assert presence.status()["active"] is False


def test_presence_runtime_survives_restart(fake_ha, presence_reset):
    presence.save_config({"enabled": True, "entity_ids": ["light.a"], "gap_min": 0, "gap_max": 0})
    t = datetime(2026, 9, 24, 18, 0, tzinfo=TZ)
    run(presence.tick(t))
    presence._on.clear()  # gia lap restart: mat bo nho
    run(presence.restore())
    assert "light.a" in presence._on


# ---- tat lich / card khi thiet bi dang bat do khung gio ----

def make_range(now, before_min=10, after_min=10, ran="success"):
    on_t = (now - timedelta(minutes=before_min)).strftime("%H:%M:%S")
    off_t = (now + timedelta(minutes=after_min)).strftime("%H:%M:%S")
    on = make_schedule(time=on_t, group_id="g1")
    off = make_schedule(time=off_t, group_id="g1", action={"domain": "switch", "service": "turn_off", "service_data": {}})
    if ran:
        start = datetime.combine(now.date(), datetime.strptime(on_t, "%H:%M:%S").time(), TZ)
        if start > now:  # khung qua dem: moc Bat la hom qua
            start -= timedelta(days=1)
        crud.mark_executed(on["id"], start.isoformat(), ran)
    return on, off


def test_turn_off_running_window_when_schedule_disabled(fake_ha):
    now = datetime.now(TZ)
    on, off = make_range(now)
    targets = run(scheduler_engine.turn_off_running([on["id"]], "tắt lịch"))
    assert targets == ["switch.a"]
    assert fake_ha.calls == [("homeassistant", "turn_off", ["switch.a"])]
    # tat bang dong Tat cua cap cung phat hien duoc
    fake_ha.calls.clear()
    assert run(scheduler_engine.turn_off_running([off["id"]], "tắt lịch")) == ["switch.a"]


def test_turn_off_running_skips_when_on_was_skipped(fake_ha):
    now = datetime.now(TZ)
    on, _ = make_range(now, ran="skipped_condition")
    assert run(scheduler_engine.turn_off_running([on["id"]], "tắt lịch")) == []
    assert fake_ha.calls == []


def test_turn_off_running_skips_outside_window(fake_ha):
    now = datetime.now(TZ)
    on, _ = make_range(now, before_min=-30, after_min=60, ran=None)  # khung chua bat dau
    assert run(scheduler_engine.turn_off_running([on["id"]], "tắt lịch")) == []


def test_turn_off_running_ignores_point_schedules(fake_ha):
    s = make_schedule(time=(datetime.now(TZ) - timedelta(minutes=5)).strftime("%H:%M:%S"))
    assert run(scheduler_engine.turn_off_running([s["id"]], "tắt lịch")) == []


# ---- v0.5.35 ----

def test_timezone_always_follows_ha(monkeypatch):
    """v0.5.54: bo o chon mui gio rieng - gia tri cu/moi gui len deu bi bo qua."""
    from app import config
    monkeypatch.setattr(config, "HA_TIMEZONE", "Asia/Tokyo")
    s = make_schedule(time="06:00:00")
    crud.update_settings({"timezone": "Europe/Berlin"})
    got = crud.get_schedule(s["id"])
    assert got["timezone"] == "Asia/Tokyo" and crud.get_settings()["timezone"] == "Asia/Tokyo"
    now = datetime(2026, 9, 24, 5, 0, tzinfo=ZoneInfo("Asia/Tokyo"))
    assert compute_next_run(got, now, pause=None) == "2026-09-24T06:00:00+09:00"


def test_legacy_timezone_cleared_on_startup(fake_ha, monkeypatch):
    from app import config, main
    db.get_conn().execute("INSERT INTO settings (key, value) VALUES ('timezone', '\"Europe/Berlin\"')")
    db.get_conn().commit()

    async def cfg():
        return {"time_zone": "Asia/Ho_Chi_Minh"}
    from app import homeassistant
    monkeypatch.setattr(homeassistant, "get_core_config", cfg)
    monkeypatch.setattr(config, "HA_TIMEZONE", None)
    run(main._load_ha_timezone())
    assert crud.settings_timezone() == "Asia/Ho_Chi_Minh"
    assert db.get_conn().execute("SELECT 1 FROM settings WHERE key='timezone'").fetchone() is None
    assert crud.list_history(5)[0]["status"] == "warning"


def test_split_conditions_migration_clears_copied_off_conditions(tmp_path, monkeypatch):
    cond = [{"entity_id": "sensor.h", "state": "60", "operator": "lt"}]
    on = make_schedule(group_id="g", conditions=cond)
    off = make_schedule(group_id="g", conditions=cond, action={"domain": "switch", "service": "turn_off", "service_data": {}})
    other_off = make_schedule(group_id="h", conditions=[{"entity_id": "x", "state": "on"}],
                              action={"domain": "switch", "service": "turn_off", "service_data": {}})
    db.get_conn().execute("DELETE FROM settings WHERE key='migrated_split_conditions'")
    db.init_db()
    assert crud.get_schedule(on["id"])["conditions"] == cond
    assert crud.get_schedule(off["id"])["conditions"] == []
    assert crud.get_schedule(other_off["id"])["conditions"] != []  # dieu kien rieng cua dong Tat -> giu
    # chay lai khong xoa dieu kien dong Tat nguoi dung vua dat moi
    crud.update_schedule(off["id"], {"conditions": cond, "card_enabled": None})
    db.init_db()
    assert crud.get_schedule(off["id"])["conditions"] == cond


def test_verify_state_resends_then_reports(fake_ha):
    crud.update_settings({"verify_state": True})  # gui lai chi khi tuy chon chung dang bat
    s = make_schedule()
    action = {"domain": "homeassistant", "service": "turn_off", "service_data": {}}
    fake_ha.states = [{"entity_id": "switch.a", "state": "on"}]
    wrong = run(scheduler_engine.verify_state(s, action, ["switch.a"], delay=0))
    assert wrong == ["switch.a"]
    assert fake_ha.calls == [("homeassistant", "turn_off", ["switch.a"])]  # gui lai 1 lan
    assert crud.list_history(1)[0]["status"] == "verify_failed"


def test_verify_state_ok_does_nothing(fake_ha):
    s = make_schedule()
    fake_ha.states = [{"entity_id": "switch.a", "state": "on"}]
    action = {"domain": "homeassistant", "service": "turn_on", "service_data": {}}
    assert run(scheduler_engine.verify_state(s, action, ["switch.a"], delay=0)) == []
    assert fake_ha.calls == []


def test_pause_turns_off_running_windows(fake_ha):
    from app.api import settings as settings_api
    from app.models import SettingsIn

    now = datetime.now(TZ)
    make_range(now)
    run(settings_api.update_settings(SettingsIn(pause_until=(now + timedelta(days=3)).isoformat())))
    assert fake_ha.calls == [("homeassistant", "turn_off", ["switch.a"])]
    # doi moc tam dung khi dang tam dung -> khong gui them lenh
    run(settings_api.update_settings(SettingsIn(pause_until=(now + timedelta(days=5)).isoformat())))
    assert len(fake_ha.calls) == 1


def test_settings_api_ignores_timezone():
    from app.api import settings as settings_api
    from app.models import SettingsIn
    out = run(settings_api.update_settings(SettingsIn(timezone="Asia/Ho")))
    assert out["timezone"] == crud.default_timezone()


def test_delete_card_turns_off_devices(fake_ha):
    from app.api import schedules as schedules_api
    from app.models import ScheduleIds

    a = make_schedule()
    b = make_schedule(action={"domain": "switch", "service": "turn_off", "service_data": {}})
    res = run(schedules_api.delete_card(ScheduleIds(schedule_ids=[a["id"], b["id"]])))
    assert res["turned_off"] == ["switch.a"]
    assert fake_ha.calls == [("homeassistant", "turn_off", ["switch.a"])]
    assert crud.list_schedules() == []


def test_delete_row_in_running_window_turns_off(fake_ha):
    from app.api import schedules as schedules_api

    now = datetime.now(TZ)
    on, off = make_range(now)
    run(schedules_api.delete_schedule(on["id"]))
    assert fake_ha.calls == [("homeassistant", "turn_off", ["switch.a"])]


# ---- doi entity (v0.5.27-v0.5.28, gop v0.5.36) ----

def test_replace_entity_moves_everything():
    crud.upsert_alias("switch.a", "switch", {"alias": "Bơm giếng", "icon": "mdi:water-well", "favorite": True, "added": True})
    target = make_schedule()
    other = make_schedule(
        target_entities=["light.b"],
        action={"domain": "light", "service": "turn_on", "service_data": {}},
        conditions=[{"entity_id": "switch.a", "state": "off", "operator": "eq"}],
    )
    crud.save_manual_timer({"id": "t1", "entity_ids": ["switch.a"], "started_at": "x", "off_at": "2099-01-01T00:00:00+00:00"})
    crud.update_settings({"presence": {**presence.DEFAULT_CONFIG, "entity_ids": ["switch.a", "light.b"]}})

    result = crud.replace_entity("switch.a", "switch.new", "switch")

    assert result == {"schedules": 1, "conditions": 1, "manual_timers": 1, "presence": 1}
    by_id = {s["id"]: s for s in crud.list_schedules()}
    assert by_id[target["id"]]["target_entities"] == ["switch.new"]
    assert by_id[other["id"]]["conditions"] == [{"entity_id": "switch.new", "state": "off", "operator": "eq"}]
    aliases = crud.list_aliases()
    assert "switch.a" not in aliases
    assert (aliases["switch.new"]["alias"], aliases["switch.new"]["icon"], aliases["switch.new"]["favorite"]) == ("Bơm giếng", "mdi:water-well", 1)
    assert crud.list_manual_timers()[0]["entity_ids"] == ["switch.new"]
    assert crud.get_settings()["presence"]["entity_ids"] == ["switch.new", "light.b"]


def test_replace_entity_rejects_other_domain():
    s = make_schedule()
    with pytest.raises(crud.ReplaceEntityError):
        crud.replace_entity("switch.a", "climate.ac", "climate")
    assert crud.get_schedule(s["id"])["target_entities"] == ["switch.a"]


def test_replace_entity_dedupes_when_target_already_listed():
    s = make_schedule(target_entities=["switch.a", "switch.new"])
    crud.replace_entity("switch.a", "switch.new", "switch")
    assert crud.get_schedule(s["id"])["target_entities"] == ["switch.new"]


# ---- tu tat sau khi bat (auto_off, theo su kien HA) ----

from app import auto_off  # noqa: E402

UTC = ZoneInfo("UTC")


def _utc(h, m=0, day=1, s=0):
    return datetime(2026, 10, day, h, m, s, tzinfo=UTC)


def make_auto_off(duration="03:00:00", entity="light.ngu", **over):
    for name in ("_states", "_changed", "_tasks"):
        getattr(auto_off, name).clear()
    auto_off._sent.clear()
    s = make_schedule(
        target_entities=[entity], time=duration, trigger_type="auto_off",
        action={"domain": "homeassistant", "service": "turn_off", "service_data": {}}, **over,
    )
    # lich tao tu truoc, khong anh huong moc bat
    db.get_conn().execute("UPDATE schedules SET updated_at=? WHERE id=?", (_utc(0, day=1).isoformat(), s["id"]))
    db.get_conn().commit()
    return s


def _st(state, changed, entity="light.ngu"):
    return {"entity_id": entity, "state": state, "last_changed": changed.isoformat()}


def _connect(state, changed, now, entity="light.ngu"):
    """HA (re)connect: snapshot states 1 lan."""
    return run(auto_off.sync(now, [_st(state, changed, entity)]))


def _event(old, new, now, entity="light.ngu"):
    return run(auto_off.on_change(entity, _st(old, now, entity) if old else None, _st(new, now, entity), now))


def test_auto_off_not_scheduled_by_engine(fake_ha):
    s = make_auto_off(duration="00:00:05")
    assert compute_next_run(s) is None
    run(scheduler_engine._process_schedule(crud.get_schedule(s["id"]), "run_once", None, None))
    assert fake_ha.calls == []


def test_auto_off_turns_off_once_after_duration(fake_ha):
    make_auto_off("00:30:00")
    assert _connect("on", _utc(10), _utc(10, 5)) == []
    assert run(auto_off.sync(_utc(10, 29))) == []
    assert run(auto_off.sync(_utc(10, 30))) == ["light.ngu"]
    assert fake_ha.calls == [("homeassistant", "turn_off", ["light.ngu"])]
    assert crud.list_history(10)[0]["status"] == "success"
    assert run(auto_off.sync(_utc(10, 31))) == []  # khong gui lai
    assert len(fake_ha.calls) == 1


def test_auto_off_survives_backup_restart(fake_ha):
    """Den ngu bat 23:00, tat sau 3h. 01:00 VM tat de backup, 01:30 bat lai:
    HA bao last_changed=01:30 nhung moc 23:00 da luu -> van tat luc 02:00."""
    make_auto_off("03:00:00")
    _connect("on", _utc(23, 0, day=1), _utc(23, 0, day=1))
    assert fake_ha.calls == []
    # may len lai: entity dang khoi dong (unavailable) -> giu moc
    _connect("unavailable", _utc(1, 31, day=2), _utc(1, 31, day=2))
    # restore lai "on", last_changed moi
    assert _event("unavailable", "on", _utc(1, 35, day=2)) == []
    assert fake_ha.calls == []
    assert run(auto_off.sync(_utc(2, 0, day=2))) == ["light.ngu"]


def test_auto_off_overdue_after_reconnect_turns_off_immediately(fake_ha):
    make_auto_off("03:00:00")
    _connect("on", _utc(23, 0, day=1), _utc(23, 0, day=1))
    # may tat tu 01:00 toi 02:30 -> qua han 02:00, ket noi lai thay van bat: tat ngay
    assert _connect("on", _utc(2, 29, day=2), _utc(2, 30, day=2)) == ["light.ngu"]


def test_auto_off_overdue_but_already_off_sends_nothing(fake_ha):
    make_auto_off("03:00:00")
    _connect("on", _utc(23, 0, day=1), _utc(23, 0, day=1))
    assert _connect("off", _utc(1, 0, day=2), _utc(2, 30, day=2)) == []
    assert fake_ha.calls == [] and crud.list_auto_off_state() == {}


def test_auto_off_quick_off_on_restarts_count(fake_ha):
    """Tat roi bat lai trong vai giay (dashboard): dem lai tu luc bat moi."""
    make_auto_off("00:10:00")
    _connect("on", _utc(8), _utc(8, 1))
    _event("on", "off", _utc(8, 5))
    assert crud.list_auto_off_state() == {}
    _event("off", "on", _utc(8, 5, s=3))
    assert run(auto_off.sync(_utc(8, 12))) == []  # moc cu 08:00 se het 08:10
    assert run(auto_off.sync(_utc(8, 15, s=3))) == ["light.ngu"]


def test_auto_off_unavailable_at_deadline_waits_for_device(fake_ha):
    make_auto_off("00:30:00")
    _connect("on", _utc(10), _utc(10, 1))
    _event("on", "unavailable", _utc(10, 10))
    assert run(auto_off.sync(_utc(10, 40))) == [] and fake_ha.calls == []
    assert _event("unavailable", "on", _utc(10, 45)) == ["light.ngu"]  # co con, thiet bi bat -> tat 1 lan


def test_auto_off_device_off_by_deadline_sends_nothing(fake_ha):
    make_auto_off("00:30:00")
    _connect("on", _utc(10), _utc(10, 1))
    _event("on", "off", _utc(10, 20))
    assert run(auto_off.sync(_utc(10, 40))) == [] and fake_ha.calls == []


def test_auto_off_failed_send_not_repeated_until_reconnect(fake_ha, monkeypatch):
    from app import homeassistant
    make_auto_off("00:30:00")
    calls = []

    async def boom(domain, service, entity_ids, data):
        calls.append(entity_ids)
        raise RuntimeError("HA offline")

    monkeypatch.setattr(homeassistant, "call_service", boom)
    _connect("on", _utc(10), _utc(10, 1))
    assert run(auto_off.sync(_utc(10, 31))) == []
    assert run(auto_off.sync(_utc(10, 32))) == [] and len(calls) == 1
    assert crud.list_history(10)[0]["status"] == "error"
    # HA ket noi lai, thiet bi van bat, co con: thu lai 1 lan
    _connect("on", _utc(10), _utc(10, 40))
    assert len(calls) == 2


def test_auto_off_new_rule_counts_from_creation(fake_ha):
    s = make_auto_off("00:10:00")
    # dat lich luc 9:00 cho thiet bi da bat tu 7:00 -> dem tu 9:00
    db.get_conn().execute("UPDATE schedules SET updated_at=? WHERE id=?", (_utc(9).isoformat(), s["id"]))
    db.get_conn().commit()
    assert _connect("on", _utc(7), _utc(9, 1)) == []
    assert run(auto_off.sync(_utc(9, 10))) == ["light.ngu"]


def test_auto_off_disabled_card_clears_state(fake_ha):
    s = make_auto_off("00:10:00")
    _connect("on", _utc(8), _utc(8, 1))
    crud.set_group_enabled([s["id"]], False)
    assert run(auto_off.sync(_utc(9))) == []
    assert crud.list_auto_off_state() == {}
    assert fake_ha.calls == []


def test_auto_off_active_list(fake_ha):
    make_auto_off("00:30:00")
    _connect("on", _utc(10), _utc(10, 1))
    [a] = auto_off.list_active()
    assert a["source"] == "auto_off" and a["off_at"] == _utc(10, 30).isoformat()


def test_auto_off_timer_fires_by_itself_once(fake_ha):
    """Khong co vong lap nao: hen 1 lan tu danh thuc dung moc."""
    make_auto_off("00:00:01")
    now = datetime.now(UTC)

    async def scenario():
        await auto_off.sync(now, [_st("on", now)])
        assert fake_ha.calls == []
        await asyncio.sleep(1.5)
        assert fake_ha.calls == [("homeassistant", "turn_off", ["light.ngu"])]
        await asyncio.sleep(0.5)
        assert len(fake_ha.calls) == 1
    run(scenario())


# ---- khung gio binh minh/hoang hon ca 2 moc (v0.5.51) ----

def test_range_sunset_to_sunrise_ends_next_morning(monkeypatch):
    from astral import Observer
    monkeypatch.setattr(scheduler_engine, "_observer", Observer(latitude=10.8, longitude=106.6))
    on = make_schedule(time="18:00:00", trigger_type="sunset", group_id="g1")
    off = make_schedule(time="06:00:00", trigger_type="sunrise", group_id="g1",
                        action={"domain": "switch", "service": "turn_off", "service_data": {}})
    start = scheduler_engine._scheduled_dt_for_date(on, datetime(2026, 10, 1).date(), TZ)
    end = scheduler_engine._window_end(on, start, [on, off])
    assert start.hour in (17, 18) and end.date() == datetime(2026, 10, 2).date() and end.hour in (5, 6)
    assert compute_next_run(off) is not None


def test_next_run_skips_slot_just_executed():
    """Frontend reload cung giay voi moc vua chay khong duoc thay lai chinh moc do."""
    now = datetime.now(TZ).replace(microsecond=0)
    s = make_schedule(time=now.strftime("%H:%M:%S"))
    assert compute_next_run(s, now=now) == now.isoformat()  # chua chay: dung hen
    s["last_scheduled_for"] = now.isoformat()
    nxt = datetime.fromisoformat(compute_next_run(s, now=now))
    assert nxt > now and nxt.date() > now.date()


# ---- kiem tra tong the tung che do (v0.5.52) ----

def _due_now(**over):
    """Lich den han vua dung luc nay (trong GRACE), tao tu hom qua -> khong bi coi la tao sau moc."""
    now = scheduler_engine.datetime.now(TZ)
    s = make_schedule(time=(now - timedelta(seconds=2)).strftime("%H:%M:%S"), **over)
    s["updated_at"] = (now - timedelta(days=1)).isoformat()
    return s


def _run(s, policy="skip", expires=None):
    run(scheduler_engine._process_schedule(s, policy, expires, None))


def test_point_turn_on_off_toggle_dispatch(fake_ha, engine_clock):
    for svc in ("turn_on", "turn_off", "toggle"):
        _run(_due_now(target_entities=[f"switch.{svc}"], action={"domain": "switch", "service": svc, "service_data": {}}))
    # bat/tat tho -> homeassistant.*, toggle giu nguyen domain
    assert fake_ha.calls == [("homeassistant", "turn_on", ["switch.turn_on"]), ("homeassistant", "turn_off", ["switch.turn_off"]),
                             ("switch", "toggle", ["switch.toggle"])]


def test_idempotent_same_slot_runs_once(fake_ha, engine_clock):
    s = _due_now()
    _run(s)
    _run(crud.get_schedule(s["id"]) | {"updated_at": s["updated_at"]})
    assert len(fake_ha.calls) == 1


def test_skip_once_skips_then_clears(fake_ha, engine_clock):
    s = _due_now()
    crud.set_skip(s["id"], True) if hasattr(crud, "set_skip") else db.get_conn().execute("UPDATE schedules SET skip_once=1 WHERE id=?", (s["id"],))
    db.get_conn().commit()
    _run(crud.get_schedule(s["id"]) | {"updated_at": s["updated_at"]})
    got = crud.get_schedule(s["id"])
    assert fake_ha.calls == [] and got["last_status"] == "skipped_once" and not got["skip_once"]


def test_conditions_block_or_allow(fake_ha, engine_clock):
    fake_ha.states = [{"entity_id": "sensor.do_am", "state": "55"}]
    ok = _due_now(target_entities=["switch.ok"], conditions=[{"entity_id": "sensor.do_am", "state": "60", "operator": "lt"}])
    no = _due_now(target_entities=["switch.no"], conditions=[{"entity_id": "sensor.do_am", "state": "50", "operator": "lt"}])
    _run(ok)
    _run(no)
    assert fake_ha.calls == [("homeassistant", "turn_on", ["switch.ok"])]
    assert crud.get_schedule(no["id"])["last_status"] == "skipped_condition"


def test_disabled_schedule_and_card_do_not_run(fake_ha, engine_clock):
    a = _due_now(enabled=False)
    b = _due_now(card_enabled=False)
    _run(a)
    _run(b)
    assert fake_ha.calls == []


def test_days_and_date_range_respected(fake_ha, engine_clock):
    today = engine_clock.weekday()
    _run(_due_now(days=[(today + 1) % 7]))
    tomorrow = (engine_clock + timedelta(days=1)).date().isoformat()
    _run(_due_now(start_date=tomorrow))
    assert fake_ha.calls == []
    _run(_due_now(days=[today], start_date=engine_clock.date().isoformat(), end_date=tomorrow))
    assert len(fake_ha.calls) == 1


def _missed(**over):
    now = scheduler_engine.datetime.now(TZ)
    s = make_schedule(time=(now - timedelta(minutes=10)).strftime("%H:%M:%S"), **over)
    s["updated_at"] = (now - timedelta(days=1)).isoformat()
    return s


def test_missed_policy_run_once_catches_up(fake_ha, engine_clock):
    _run(_missed(), policy="run_once")
    assert len(fake_ha.calls) == 1


def test_on_not_replayed_after_off_deadline(fake_ha, engine_clock):
    s = _missed()
    _run(s, policy="run_once", expires=scheduler_engine.datetime.now(TZ) - timedelta(minutes=1))
    assert fake_ha.calls == [] and crud.get_schedule(s["id"])["last_status"] == "skipped_expired"


def test_force_on_timer_cancel_and_restore(fake_ha, monkeypatch):
    from app import manual_timer

    fake_ha.states = [{"entity_id": f"switch.{x}", "state": "on"} for x in "fgh"]

    async def scenario():
        rec = await manual_timer.start(["switch.f"], 0.02)  # ~1.2s
        assert fake_ha.calls[-1] == ("homeassistant", "turn_on", ["switch.f"])
        assert crud.list_manual_timers()
        await asyncio.sleep(1.6)
        assert fake_ha.calls[-1] == ("homeassistant", "turn_off", ["switch.f"]) and not crud.list_manual_timers()
        rec2 = await manual_timer.start(["switch.g"], 10)
        assert await manual_timer.cancel(rec2["id"])
        assert fake_ha.calls[-1] == ("homeassistant", "turn_off", ["switch.g"]) and not crud.list_manual_timers()
        # restore sau restart: hen da qua han -> tat ngay
        crud.save_manual_timer({"id": "x", "entity_ids": ["switch.h"], "started_at": "2026-01-01T00:00:00+00:00",
                                "off_at": "2026-01-01T00:01:00+00:00"})
        manual_timer._active.clear()
        await manual_timer.restore_active()
        await asyncio.sleep(0.2)
        assert fake_ha.calls[-1] == ("homeassistant", "turn_off", ["switch.h"])
    run(scenario())


def test_force_on_with_timer_overrides_auto_off(fake_ha):
    from app import manual_timer
    make_auto_off("00:00:10", entity="switch.m")
    manual_timer._active["t"] = {"id": "t", "entity_ids": ["switch.m"], "started_at": _utc(8).isoformat(), "off_at": _utc(9).isoformat(), "task": None}
    try:
        assert _connect("on", _utc(8), _utc(8, 5), entity="switch.m") == []
    finally:
        manual_timer._active.pop("t", None)
    assert run(auto_off.sync(_utc(8, 6))) == ["switch.m"]


def test_reset_devices_on_startup_only_turns_off_on_devices(fake_ha):
    from app import main
    crud.update_settings({"reset_devices_on_startup": True})
    make_schedule(target_entities=["switch.on1"])
    make_schedule(target_entities=["switch.off1"])
    fake_ha.states = [{"entity_id": "switch.on1", "state": "on"}, {"entity_id": "switch.off1", "state": "off"}]
    run(main._reset_devices_on_startup())
    assert fake_ha.calls == [("homeassistant", "turn_off", ["switch.on1"])]


# ---- mui gio theo Home Assistant (v0.5.53) ----

def test_timezone_defaults_to_ha(monkeypatch):
    from app import config
    monkeypatch.setattr(config, "HA_TIMEZONE", "Europe/Berlin")
    st = crud.get_settings()
    assert st["timezone"] == "Europe/Berlin" and st["ha_timezone"] == "Europe/Berlin"
    s = make_schedule(time="23:30:00")
    assert compute_next_run(crud.get_schedule(s["id"])).endswith(("23:30:00+02:00", "23:30:00+01:00"))


def test_backup_does_not_freeze_default_timezone(monkeypatch):
    from app import config
    monkeypatch.setattr(config, "HA_TIMEZONE", "Europe/Berlin")
    data = crud.export_all()
    assert "timezone" not in data["settings"] and "ha_timezone" not in data["settings"]
    crud.import_all(data)
    monkeypatch.setattr(config, "HA_TIMEZONE", "Asia/Tokyo")
    assert crud.settings_timezone() == "Asia/Tokyo"


# ---- lich su trang thai cho card timeline (v0.5.55) ----

def test_state_history_parses_minimal_response(monkeypatch):
    from app import homeassistant

    seen = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return [[
                {"entity_id": "switch.a", "state": "on", "last_changed": "2026-10-01T00:00:00+00:00"},
                {"state": "off", "last_changed": "2026-10-01T01:00:00+00:00"},
            ]]

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def get(self, url, headers=None, params=None):
            seen["url"], seen["params"] = url, params
            return Resp()

    monkeypatch.setattr(homeassistant, "_client", lambda timeout: Client())
    monkeypatch.setattr(homeassistant, "_effective_token", lambda: "t")
    out = run(homeassistant.get_state_history(["switch.a", "switch.b"], "2026-10-01T07:00:00+07:00", "2026-10-01T09:00:00+07:00"))
    assert out == {"switch.a": [{"s": "on", "t": "2026-10-01T00:00:00+00:00"}, {"s": "off", "t": "2026-10-01T01:00:00+00:00"}], "switch.b": []}
    assert seen["url"].endswith("/history/period/2026-10-01T07%3A00%3A00%2B07%3A00")  # "+" phai duoc encode
    assert seen["params"]["filter_entity_id"] == "switch.a,switch.b"


# ---- sao luu v3 (v0.5.56) ----

def test_backup_v3_skips_runtime_settings_and_replaces_settings():
    crud.update_settings({"theme": "dark", "presence": {"enabled": True}, "presence_runtime": {"switch.a": "x"}, "pause_until": "2099-01-01T00:00:00+07:00"})
    dump = crud.export_all()
    assert dump["version"] == crud.BACKUP_VERSION
    assert dump["settings"]["theme"] == "dark" and dump["settings"]["presence"] == {"enabled": True}
    for k in ("presence_runtime", "timezone", "migrated_split_conditions"):
        assert k not in dump["settings"]
    assert dump["settings"]["pause_until"] == "2099-01-01T00:00:00+07:00"  # v0.5.90: co sao luu
    crud.update_settings({"theme": "light", "time_format": "12h"})
    restored = crud.import_all(dump)
    st = crud.get_settings()
    assert st["theme"] == "dark"
    assert st["time_format"] == "24h"  # khoa khong co trong file v3 -> ve mac dinh
    assert st["presence_runtime"] == {"switch.a": "x"}  # trang thai chay khong bi dong toi
    assert restored["settings"] == len(dump["settings"])


def test_backup_import_rejects_non_backup_before_wiping():
    from fastapi import HTTPException
    from app.api.backup import _validate
    make_schedule()
    for bad in ({}, {"schedules": "x"}, {"schedules": [{"id": "1"}]}, {"schedules": [], "version": 99}):
        with pytest.raises(HTTPException):
            _validate(bad)
    assert crud.list_schedules()  # khong bi xoa
    _validate(crud.export_all())


# ---- entity khong con trong HA (v0.5.62) ----

def test_missing_flag_only_for_entities_absent_from_ha(fake_ha, monkeypatch):
    """Entity lich dang dung ma khong con trong HA -> missing; offline tam thoi
    (van co trong states, state unavailable) va entity con trong HA nhung chua
    "them" (scope=added bo qua) -> KHONG bi danh dau mat."""
    from app import homeassistant
    from app.api import entities

    async def no_registries():
        return {}

    monkeypatch.setattr(homeassistant, "get_registries", no_registries)
    fake_ha.states = [
        {"entity_id": "switch.offline", "state": "unavailable", "attributes": {}},
        {"entity_id": "switch.not_added", "state": "off", "attributes": {}},
    ]
    for eid in ("switch.offline", "switch.not_added", "switch.gone"):
        make_schedule(target_entities=[eid])
    crud.upsert_alias("switch.offline", "switch", {"alias": "Offline", "added": True})

    out = {e.entity_id: e for e in run(entities.build_entities(added_only=True))}
    assert out["switch.gone"].missing is True
    assert not out["switch.offline"].missing
    assert "switch.not_added" not in out


def test_auto_off_one_rule_per_device(fake_ha):
    import pytest
    from fastapi import HTTPException
    from app.api import schedules as schedules_api
    first = make_auto_off("00:05:00", entity="switch.tuoi")
    data = {"trigger_type": "auto_off", "target_entities": ["switch.tuoi"]}
    with pytest.raises(HTTPException):
        schedules_api._check_auto_off_unique(data)
    schedules_api._check_auto_off_unique(data, first["id"])  # sua chinh no thi duoc
    schedules_api._check_auto_off_unique({**data, "target_entities": ["switch.khac"]})
    schedules_api._check_auto_off_unique({**data, "trigger_type": "time"})


# ---- cong tac nhom + Bo qua cua nhom (v0.5.85) ----

def _in_group(entity="switch.a"):
    g = crud.create_group("Tuoi cay")
    crud.upsert_alias(entity, "switch", {"category_id": g["id"]})
    return g


def test_group_off_blocks_without_touching_card_toggle(fake_ha):
    now = datetime.now(TZ)
    g = _in_group()
    s = make_schedule(time=(now - timedelta(seconds=5)).strftime("%H:%M:%S"))
    crud.set_group_state(g["id"], enabled=False)
    fresh = crud.get_schedule(s["id"])
    assert fresh["card_enabled"] is True and fresh["group_paused"] is True
    assert compute_next_run(fresh) is None
    run(scheduler_engine._process_schedule(fresh, "skip", None, None))
    assert fake_ha.calls == []
    crud.set_group_state(g["id"], enabled=True)
    assert compute_next_run(crud.get_schedule(s["id"])) is not None


def test_group_skip_blocks_on_but_runs_off(fake_ha):
    now = datetime.now(TZ)
    g = _in_group()
    t = (now - timedelta(seconds=5)).strftime("%H:%M:%S")
    on = make_schedule(time=t)
    off = make_schedule(time=t, action={"domain": "switch", "service": "turn_off", "service_data": {}})
    crud.set_group_state(g["id"], skip_until=(now + timedelta(hours=1)).isoformat())
    run(scheduler_engine._process_schedule(crud.get_schedule(on["id"]), "skip", None, None))
    assert fake_ha.calls == []
    assert crud.get_schedule(on["id"])["last_status"] == "skipped_group"
    run(scheduler_engine._process_schedule(crud.get_schedule(off["id"]), "skip", None, None))
    assert fake_ha.calls and fake_ha.calls[0][1] == "turn_off"
    nxt = datetime.fromisoformat(compute_next_run(crud.get_schedule(on["id"])))
    assert nxt > now + timedelta(hours=1)


def test_group_skip_expired_is_ignored():
    g = _in_group()
    crud.set_group_state(g["id"], skip_until=(datetime.now(TZ) - timedelta(minutes=1)).isoformat())
    assert crud.list_groups()[0]["skip_until"] is None
    assert crud.get_schedule(make_schedule()["id"])["group_skip_until"] is None


def test_auto_off_not_part_of_group():
    g = _in_group("light.ngu")
    crud.set_group_state(g["id"], enabled=False)
    s = make_auto_off()
    assert crud.get_schedule(s["id"])["group_paused"] is False


# ---- sua lich khong duoc doi vi tri (sort_order/favorite) ----

def _api_payload(**over):
    from app.models import ScheduleIn
    data = {"name": "T", "target_entities": ["switch.a"], "time": "06:00:00",
            "action": {"domain": "switch", "service": "turn_on", "service_data": {}}}
    data.update(over)
    return ScheduleIn(**data)


def test_api_create_appends_and_edit_keeps_position():
    from app.api import schedules as schedules_api
    a = run(schedules_api.create_schedule(_api_payload(time="06:00:00")))
    b = run(schedules_api.create_schedule(_api_payload(time="07:00:00")))
    c = run(schedules_api.create_schedule(_api_payload(time="08:00:00")))
    crud.reorder_schedules([c["id"], a["id"], b["id"]])
    crud.set_favorite(b["id"], True)
    run(schedules_api.update_schedule(b["id"], _api_payload(time="05:00:00")))
    order = [s["id"] for s in crud.list_schedules()]
    assert order == [c["id"], a["id"], b["id"]]
    assert crud.get_schedule(b["id"])["favorite"] is True
    d = run(schedules_api.create_schedule(_api_payload(time="04:00:00")))
    assert [s["id"] for s in crud.list_schedules()][-1] == d["id"]


# ---- kieu xem rieng tung tai khoan HA (v0.5.87) ----

def _req(uid=None):
    from starlette.requests import Request
    headers = [(b"x-remote-user-id", uid.encode())] if uid else []
    return Request({"type": "http", "headers": headers})


def test_display_mode_per_ha_user():
    from app.api import settings as settings_api
    from app.models import SettingsIn
    run(settings_api.update_settings(SettingsIn(display_mode="list"), _req("u1")))
    run(settings_api.update_settings(SettingsIn(display_mode="timeline"), _req("u2")))
    assert run(settings_api.get_settings(_req("u1")))["display_mode"] == "list"
    assert run(settings_api.get_settings(_req("u2")))["display_mode"] == "timeline"
    # tai khoan chua chon / mo khong qua Ingress -> kieu dung chung
    assert run(settings_api.get_settings(_req("admin")))["display_mode"] == "compact"
    assert run(settings_api.get_settings(_req()))["display_mode"] == "compact"
    assert "user_display_modes" not in run(settings_api.get_settings(_req("u1")))
    run(settings_api.update_settings(SettingsIn(display_mode="agenda"), _req()))
    assert run(settings_api.get_settings(_req("admin")))["display_mode"] == "agenda"
    assert run(settings_api.get_settings(_req("u1")))["display_mode"] == "list"


def test_backup_roundtrip_keeps_group_state():
    off = crud.create_group("Lights")
    rain = crud.create_group("Garden")
    crud.set_group_state(off["id"], enabled=False)
    until = (datetime.now(TZ) + timedelta(days=1)).isoformat()
    crud.set_group_state(rain["id"], skip_until=until)
    crud.upsert_alias("switch.a", "switch", {"category_id": rain["id"], "added": True})
    s = make_schedule()
    data = json.loads(json.dumps(crud.export_all()))
    crud.import_all({"version": 3, "schedules": [], "entity_aliases": [], "groups": [], "settings": {}})
    assert crud.list_groups() == []
    crud.import_all(data)
    got = {g["name"]: g for g in crud.list_groups()}
    assert got["Lights"]["enabled"] is False and got["Lights"]["skip_until"] is None
    assert got["Garden"]["enabled"] is True and got["Garden"]["skip_until"] == until
    assert crud.get_schedule(s["id"])["group_skip_until"] == until


def test_backup_import_old_file_without_group_state():
    crud.import_all({"version": 2, "schedules": [], "entity_aliases": [],
                     "groups": [{"id": "g1", "name": "Old", "sort_order": 0}], "settings": {}})
    g = crud.list_groups()[0]
    assert g["enabled"] is True and g["skip_until"] is None


def test_backup_import_drops_expired_group_skip():
    past = (datetime.now(TZ) - timedelta(hours=1)).isoformat()
    crud.import_all({"version": 3, "schedules": [], "entity_aliases": [], "settings": {},
                     "groups": [{"id": "g1", "name": "Garden", "enabled": 1, "sort_order": 0, "skip_until": past}]})
    raw = db.get_conn().execute("SELECT skip_until FROM groups WHERE id='g1'").fetchone()[0]
    assert raw is None


def test_backup_roundtrip_keeps_all_ordering():
    a, b, c = make_schedule(time="06:00:00"), make_schedule(time="07:00:00"), make_schedule(time="08:00:00")
    crud.reorder_schedules([c["id"], a["id"], b["id"]])
    g1, g2 = crud.create_group("A"), crud.create_group("B")
    crud.reorder_groups([g2["id"], g1["id"]])
    crud.update_settings({"detail_row_order": {"entity:switch.a": [b["id"], c["id"], a["id"]]},
                          "auto_off_section_index": 2})
    data = json.loads(json.dumps(crud.export_all()))
    crud.import_all({"version": 3, "schedules": [], "entity_aliases": [], "groups": [], "settings": {}})
    crud.import_all(data)
    assert [s["id"] for s in crud.list_schedules()] == [c["id"], a["id"], b["id"]]
    assert [g["name"] for g in crud.list_groups()] == ["B", "A"]
    st = crud.get_settings()
    assert st["detail_row_order"] == {"entity:switch.a": [b["id"], c["id"], a["id"]]}
    assert st["auto_off_section_index"] == 2


def test_collapsed_sections_per_user_and_in_backup():
    from app.api import settings as settings_api
    from app.models import SettingsIn
    run(settings_api.update_settings(SettingsIn(collapsed_sections=["g1", "__auto_off__"]), _req("u1")))
    assert run(settings_api.get_settings(_req("u1")))["collapsed_sections"] == ["g1", "__auto_off__"]
    assert run(settings_api.get_settings(_req("u2")))["collapsed_sections"] == []
    data = json.loads(json.dumps(crud.export_all()))
    crud.import_all({"version": 3, "schedules": [], "entity_aliases": [], "groups": [], "settings": {}})
    assert run(settings_api.get_settings(_req("u1")))["collapsed_sections"] == []
    crud.import_all(data)
    assert run(settings_api.get_settings(_req("u1")))["collapsed_sections"] == ["g1", "__auto_off__"]


def test_backup_pause_restored_only_if_still_active():
    future = (datetime.now(TZ) + timedelta(days=2)).isoformat()
    crud.update_settings({"pause_until": future})
    data = json.loads(json.dumps(crud.export_all()))
    assert data["settings"]["pause_until"] == future
    crud.import_all(data)
    assert crud.get_settings()["pause_until"] == future
    data["settings"]["pause_until"] = (datetime.now(TZ) - timedelta(hours=1)).isoformat()
    crud.import_all(data)
    assert crud.get_settings()["pause_until"] == ""
