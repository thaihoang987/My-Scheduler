"""'Bat cuong che' + tu tat sau X phut - KHONG phai Schedule: bat NGAY
lap tuc qua HA, tuy chon hen 1 lan tu tat sau bao lau. Hen co moc tu tat
duoc luu rieng trong SQLite de khoi phuc qua restart App, khong ghi vao
bang `schedules`. Dung service `homeassistant.turn_on`/
`turn_off` (umbrella service cua HA, hoat dong dung cho hau het domain -
light/switch/fan/climate/cover/media_player...) thay vi service rieng tung
domain, giu logic don gian vi day chi la bat/tat tho, khong dat che
do/nhiet do/do sang gi (muon chi tiet thi dung Schedule "Chay ngay" thay).
"""
import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

from app import crud, homeassistant, sources
from app.ws import manager
from app.i18n import tr

log = logging.getLogger("ha_smart_scheduler.manual_timer")

_active: dict[str, dict] = {}  # id -> {entity_ids, off_at (iso|None), task[, pending]}
# pending = da qua gio tat nhung thiet bi mat ket noi / lenh khong toi duoc HA:
# giu hen, tat khi thiet bi/HA tro lai (v0.6.4). Qua PENDING_MAX_AGE thi bo.
NO_STATE = ("unavailable", "unknown", None)
PENDING_MAX_AGE = timedelta(hours=48)
RETRY_SECONDS = 30
MAX_RETRIES = 2


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_active() -> list[dict]:
    return [
        {"id": tid, "entity_ids": t["entity_ids"], "started_at": t["started_at"], "off_at": t["off_at"]}
        for tid, t in _active.items()
    ]


async def restore_active() -> None:
    """Nap lai hen tat sau restart; hen qua han duoc xu ly ngay lap tuc."""
    restored = 0
    now = datetime.now(timezone.utc)
    for record in crud.list_manual_timers():
        try:
            off_at = datetime.fromisoformat(record["off_at"])
            if off_at.tzinfo is None:
                off_at = off_at.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            log.warning("Xoa manual timer %s vi off_at khong hop le", record["id"])
            crud.delete_manual_timer(record["id"])
            continue
        delay_seconds = max(0.0, (off_at - now).total_seconds())
        task = asyncio.create_task(_auto_off(record["id"], record["entity_ids"], delay_seconds))
        _active[record["id"]] = {**record, "task": task}
        restored += 1
    if restored:
        log.info("Khoi phuc %d hen tat cuong che tu SQLite", restored)


async def start(entity_ids: list[str], auto_off_minutes: float | None) -> dict:
    with sources.acting_as("forced", tr("Bật cưỡng chế", "Forced on")):
        await homeassistant.call_service("homeassistant", "turn_on", entity_ids, {})
    started_at = _now_iso()
    await _forget_pending(entity_ids)  # bat lai roi thi hen tat cu khong con ap dung
    wait = tr(f", tự tắt sau {auto_off_minutes:g} phút", f", auto-off in {auto_off_minutes:g} min") if auto_off_minutes and auto_off_minutes > 0 else ""
    crud.add_history(None, tr("Bật cưỡng chế", "Forced on"), None, "success", tr(f"Đã bật {', '.join(entity_ids)}{wait}", f"Turned on {', '.join(entity_ids)}{wait}"), manual=True)
    if not auto_off_minutes or auto_off_minutes <= 0:
        return {"id": None, "entity_ids": entity_ids, "started_at": started_at, "off_at": None}

    tid = str(uuid.uuid4())
    off_at = (datetime.fromisoformat(started_at) + timedelta(minutes=auto_off_minutes)).isoformat()
    record = {"id": tid, "entity_ids": entity_ids, "started_at": started_at, "off_at": off_at}
    crud.save_manual_timer(record)
    task = asyncio.create_task(_auto_off(tid, entity_ids, auto_off_minutes * 60))
    _active[tid] = {**record, "task": task}
    await manager.broadcast("manual_timer_started", record)
    return record


async def _auto_off(tid: str, entity_ids: list[str], delay_seconds: float) -> None:
    error: Exception | None = None
    gone: list[str] = []
    try:
        await asyncio.sleep(delay_seconds)
        # "Loi" = lenh tat khong toi duoc HA (mat ket noi, HA tra loi loi), KHONG
        # phai thiet bi dang tat. Moi lan gui deu doc lai trang thai: thiet bi da
        # tat/bi nguoi dung bat lai thi khong gui gi. Toi da 1 + MAX_RETRIES lan
        # (v0.5.94), het thi ghi loi va cho thiet bi/HA tro lai (v0.6.4).
        for attempt in range(1 + MAX_RETRIES):
            if attempt:
                await asyncio.sleep(RETRY_SECONDS)
            try:
                gone = await _turn_off_live(entity_ids)
                error = None
                break
            except Exception as exc:  # noqa: BLE001
                error = exc
                log.warning("Manual timer %s tu tat that bai (lan %d/%d): %s", tid, attempt + 1, 1 + MAX_RETRIES, exc)
    except asyncio.CancelledError:
        return  # shutdown giu DB; cancel() chu dong se xoa DB truoc khi huy task
    if error is not None:
        crud.add_history(None, tr("Bật cưỡng chế", "Forced on"), None, "error",
                         tr(f"Hẹn tự tắt thất bại sau {1 + MAX_RETRIES} lần thử, sẽ tắt khi kết nối lại: {error}",
                            f"Auto-off failed after {1 + MAX_RETRIES} attempts, will retry when reconnected: {error}"), manual=True)
        _keep_pending(tid, entity_ids)
    elif gone:
        crud.add_history(None, tr("Bật cưỡng chế", "Forced on"), None, "warning",
                         tr(f"Đang mất kết nối, sẽ tắt khi kết nối lại: {', '.join(gone)}",
                            f"Unavailable, will turn off when back: {', '.join(gone)}"), manual=True)
        _keep_pending(tid, gone)
    else:
        await _finish(tid, entity_ids)


async def _turn_off_live(entity_ids: list[str]) -> list[str]:
    """Tat thiet bi dang bat, tra ve cac thiet bi mat ket noi/chua duoc HA nap."""
    states = {s["entity_id"]: s.get("state") for s in await homeassistant.get_states()}
    gone = [e for e in entity_ids if states.get(e) in NO_STATE]
    live = [e for e in entity_ids if e not in gone and states.get(e) not in ("off", "closed")]
    if live:
        with sources.acting_as("forced", tr("Bật cưỡng chế", "Forced on")):
            await homeassistant.call_service("homeassistant", "turn_off", live, {})
    return gone


def _keep_pending(tid: str, entity_ids: list[str]) -> None:
    entry = _active.get(tid)
    if not entry:
        return
    entry["entity_ids"] = list(entity_ids)
    entry["pending"] = True
    crud.save_manual_timer({k: entry[k] for k in ("id", "entity_ids", "started_at", "off_at")})


async def _finish(tid: str, entity_ids: list[str]) -> None:
    _active.pop(tid, None)
    crud.delete_manual_timer(tid)
    crud.add_history(None, tr("Bật cưỡng chế", "Forced on"), None, "success", tr("Tự tắt theo hẹn giờ thủ công", "Automatically turned off by manual timer"), manual=True)
    await manager.broadcast("manual_timer_finished", {"id": tid, "entity_ids": entity_ids, "status": "success"})


async def retry_pending(entity_id: str | None = None) -> None:
    """Thiet bi vua tro lai (entity_id) hoac HA vua ket noi lai (None)."""
    for tid, entry in list(_active.items()):
        if not entry.get("pending") or (entity_id and entity_id not in entry["entity_ids"]):
            continue
        off_at = datetime.fromisoformat(entry["off_at"])
        if off_at.tzinfo is None:
            off_at = off_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - off_at > PENDING_MAX_AGE:
            _active.pop(tid, None)
            crud.delete_manual_timer(tid)
            await manager.broadcast("manual_timer_finished", {"id": tid, "entity_ids": entry["entity_ids"], "status": "error"})
            continue
        entry["pending"] = False  # chan 2 su kien cung gui lenh
        try:
            gone = await _turn_off_live(entry["entity_ids"])
        except Exception as exc:  # noqa: BLE001
            entry["pending"] = True
            log.warning("Manual timer %s tat bu that bai: %s", tid, exc)
            continue
        if tid not in _active:
            continue  # vua bi huy
        if gone:
            _keep_pending(tid, gone)
        else:
            await _finish(tid, entry["entity_ids"])


async def on_device_back(eid: str, old: dict | None, new: dict | None) -> None:
    if (old or {}).get("state") in NO_STATE and (new or {}).get("state") not in NO_STATE:
        await retry_pending(eid)


async def _forget_pending(entity_ids: list[str]) -> None:
    for tid, entry in list(_active.items()):
        if not entry.get("pending"):
            continue
        rest = [e for e in entry["entity_ids"] if e not in entity_ids]
        if rest == entry["entity_ids"]:
            continue
        if rest:
            _keep_pending(tid, rest)
        else:
            _active.pop(tid, None)
            crud.delete_manual_timer(tid)
            await manager.broadcast("manual_timer_finished", {"id": tid, "entity_ids": entry["entity_ids"], "status": "cancelled"})


def replace_entity(old_id: str, new_id: str) -> None:
    """Doi entity trong cac hen dang chay (DB da duoc crud.replace_entity
    cap nhat) - task cu da dong entity_ids trong closure nen phai huy va tao
    lai voi thoi gian con lai, giu nguyen moc off_at."""
    now = datetime.now(timezone.utc)
    for tid, entry in list(_active.items()):
        if old_id not in entry["entity_ids"]:
            continue
        ids: list[str] = []
        for i in entry["entity_ids"]:
            j = new_id if i == old_id else i
            if j not in ids:
                ids.append(j)
        entry.pop("pending", None)  # task moi tu kiem lai
        entry["task"].cancel()  # CancelledError -> return, khong xoa DB
        off_at = datetime.fromisoformat(entry["off_at"])
        if off_at.tzinfo is None:
            off_at = off_at.replace(tzinfo=timezone.utc)
        delay_seconds = max(0.0, (off_at - now).total_seconds())
        entry["entity_ids"] = ids
        entry["task"] = asyncio.create_task(_auto_off(tid, ids, delay_seconds))


async def cancel(tid: str) -> bool:
    """Huy hen bat cuong che - phan hoi 2026-09-23: "huỷ xong là tắt thiết
    bị bật cưỡng chế luôn" (truoc day Huy chi dung hen gio, KHONG tat thiet
    bi - hanh vi cu de lai thiet bi dang bat vo thoi han, gay hieu lam)."""
    entry = _active.pop(tid, None)
    if not entry:
        return False
    crud.delete_manual_timer(tid)
    entry["task"].cancel()
    try:
        with sources.acting_as("forced", tr("Bật cưỡng chế", "Forced on")):
            await homeassistant.call_service("homeassistant", "turn_off", entry["entity_ids"], {})
        crud.add_history(None, tr("Bật cưỡng chế", "Forced on"), None, "success", tr("Huỷ hẹn, đã tắt thiết bị", "Timer cancelled, device turned off"), manual=True)
    except Exception as exc:  # noqa: BLE001 - huy van coi la thanh cong, chi log loi tat
        log.warning("Huy hen bat cuong che %s nhung tat thiet bi that bai: %s", tid, exc)
        crud.add_history(None, tr("Bật cưỡng chế", "Forced on"), None, "error", tr(f"Huỷ hẹn nhưng không tắt được thiết bị: {exc}", f"Timer cancelled but the device could not be turned off: {exc}"), manual=True)
    await manager.broadcast("manual_timer_finished", {"id": tid, "entity_ids": entry["entity_ids"], "status": "cancelled"})
    return True
