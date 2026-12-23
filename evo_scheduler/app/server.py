"""Evo Scheduler backend — FastAPI served through Home Assistant ingress."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import aiohttp
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

from evohomeasync2 import exceptions as evo_exc
from engine import EvoEngine
from ramses_engine import RamsesEngine

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
_LOGGER = logging.getLogger("evo.server")

OPTIONS = Path("/data/options.json")
LIBRARY = Path("/data/library.json")
SHORTCUTS = Path("/data/shortcuts.json")
STATE = Path("/data/state.json")
STATIC = Path(__file__).parent / "static"

engine = None          # EvoEngine (cloud) or RamsesEngine (local)
BACKEND = "cloud"

# ---- presence-simulation -> Away plan (with auto-revert) -------------------
HA_API = "http://supervisor/core/api"
PRESENCE_STATE = Path("/data/presence_state.json")
PRESENCE_WATCH = True
PRESENCE_ENTITY = "switch.presence_simulation"
AWAY_PLAN = "pl_away"
_ha_session = None     # aiohttp session for reading HA entity states


def load_options() -> dict:
    if OPTIONS.is_file():
        return json.loads(OPTIONS.read_text())
    return {"username": os.getenv("EVO_USER", ""), "password": os.getenv("EVO_PASS", ""),
            "location_idx": int(os.getenv("EVO_LOC", "0"))}


def _read(path: Path, default):
    if path.is_file():
        try:
            return json.loads(path.read_text())
        except ValueError:
            _LOGGER.warning("%s unreadable; using default", path.name)
    return default


def _write(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2))


@asynccontextmanager
async def lifespan(app: FastAPI):
    global engine, BACKEND, PRESENCE_WATCH, PRESENCE_ENTITY, AWAY_PLAN
    opt = load_options()
    BACKEND = (opt.get("backend") or "cloud").lower()
    PRESENCE_WATCH = bool(opt.get("presence_watch", True))
    PRESENCE_ENTITY = opt.get("presence_entity") or "switch.presence_simulation"
    AWAY_PLAN = opt.get("away_plan") or "pl_away"
    if BACKEND == "local":
        engine = RamsesEngine(int(opt.get("location_idx", 0)))
        src = "ramses_cc (local RF)"
    else:
        engine = EvoEngine(opt.get("username", ""), opt.get("password", ""),
                           int(opt.get("location_idx", 0)))
        src = "TCC cloud"
    try:
        await engine.start()
        _LOGGER.info("Connected via %s — %d zone(s)", src, len(await engine.zones()))
    except Exception as err:
        _LOGGER.error("Startup: could not connect via %s: %s", src, err)
    asyncio.create_task(_dayoff_watch())
    asyncio.create_task(_presence_watch())
    yield
    if engine:
        await engine.close()
    if _ha_session:
        await _ha_session.close()


app = FastAPI(lifespan=lifespan, title="Evo Scheduler")


def _ready():
    if engine is None or not engine.connected:
        if BACKEND == "local":
            raise HTTPException(503, "Not connected to ramses_cc yet — check the add-on log and that the RAMSES RF integration is loaded.")
        raise HTTPException(503, "Not connected to Evohome yet — check the add-on log and credentials.")
    return engine


def _lib() -> list:
    return _read(LIBRARY, [])


def _lib_entry(lib_id: str) -> dict:
    for e in _lib():
        if e.get("id") == lib_id:
            return e
    raise HTTPException(404, "Unknown plan")


def _seed_shortcuts(zones: list[dict]) -> list:
    by_name = {z["name"].lower(): z["id"] for z in zones}
    def ids(*names):
        return [by_name[n.lower()] for n in names if n.lower() in by_name]
    seeds = [{"id": "sc_lounge", "name": "Lounge + Kitchen", "zoneIds": ids("Living Room", "Kitchen"), "temp": 21, "minutes": 120},
             {"id": "sc_bed", "name": "Bedroom", "zoneIds": ids("Bedroom"), "temp": 21, "minutes": 60}]
    return [s for s in seeds if s["zoneIds"]]


# ---- everyday --------------------------------------------------------------
@app.get("/status")
async def status():
    if not (engine and engine.connected):
        return {"connected": False, "backend": BACKEND, "plan": None, "zones": []}
    try:
        zones = await engine.snapshot()
    except Exception as err:
        _LOGGER.warning("snapshot failed: %s", err)
        zones = []
    return {"connected": True, "backend": BACKEND,
            "plan": _read(STATE, {}).get("plan"), "zones": zones}


async def _do_apply(entry: dict, zone_ids=None) -> dict:
    """Push a library plan's schedules to the controller and record it as loaded.

    Shared by the /apply endpoint and the presence watcher. Per-zone failures
    are captured (not raised) so a partial RF failure still records what stuck.
    """
    eng = _ready()
    zone_ids = zone_ids or list(entry.get("schedules", {}).keys())
    results = []
    for zid in zone_ids:
        sched = entry.get("schedules", {}).get(zid)
        if not sched:
            results.append({"zone": zid, "status": "skipped"})
            continue
        try:
            await eng.push(zid, sched)
            results.append({"zone": zid, "status": "ok"})
        except (evo_exc.BadScheduleUploadedError, evo_exc.InvalidScheduleError) as err:
            results.append({"zone": zid, "status": f"rejected: {err}"})
        except evo_exc.ApiRateLimitExceededError:
            results.append({"zone": zid, "status": "rate-limited"})
        except Exception as err:
            results.append({"zone": zid, "status": f"error: {err}"})
    applied = [r["zone"] for r in results if r["status"] == "ok"]
    plan = {"name": entry.get("name"), "libraryId": entry.get("id"),
            "zoneIds": applied, "zoneCount": len(applied),
            "appliedAt": datetime.now(timezone.utc).isoformat()}
    if applied:
        _write(STATE, {"plan": plan})
    return {"ok": bool(applied), "results": results, "plan": plan}


@app.post("/apply")
async def apply(payload: dict = Body(...)):
    _ready()
    entry = _lib_entry(payload.get("libraryId", ""))
    return await _do_apply(entry, payload.get("zoneIds"))


@app.post("/boost")
async def boost(payload: dict = Body(...)):
    eng = _ready()
    zone_ids = payload.get("zoneIds") or []
    if not zone_ids:
        raise HTTPException(400, "No rooms given")
    if "temp" not in payload:
        raise HTTPException(400, "Need temp")
    if not payload.get("minutes") and not payload.get("until"):
        raise HTTPException(400, "Need minutes or until")
    try:
        return await eng.boost(zone_ids, float(payload["temp"]),
                               minutes=payload.get("minutes"), until_iso=payload.get("until"))
    except evo_exc.ApiRateLimitExceededError:
        raise HTTPException(429, "TCC rate limit — wait a minute and retry")
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(502, f"Boost failed: {err}")


@app.post("/cancel")
async def cancel(payload: dict = Body(...)):
    return await _ready().cancel(payload.get("zoneIds") or [])


@app.get("/shortcuts")
async def get_shortcuts():
    sc = _read(SHORTCUTS, None)
    if sc is None:
        try:
            sc = _seed_shortcuts(await _ready().zones())
        except Exception:
            sc = []
        _write(SHORTCUTS, sc)
    return sc


@app.put("/shortcuts")
async def put_shortcuts(sc: list = Body(...)):
    _write(SHORTCUTS, sc)
    return {"ok": True}


# ---- editor ----------------------------------------------------------------
@app.get("/zones")
async def get_zones():
    return await _ready().zones()


@app.post("/pull")
async def pull(payload: dict = Body(default=None)):
    """Load schedules from the controller into the ramses entities (local backend only)."""
    eng = _ready()
    if BACKEND != "local" or not hasattr(eng, "pull"):
        raise HTTPException(400, "Load-from-controller is only available on the local (ramses) backend")
    zone_ids = (payload or {}).get("zoneIds")
    try:
        return await eng.pull(zone_ids)
    except Exception as err:
        raise HTTPException(502, f"Load from controller failed: {err}")


@app.get("/zones/{zone_id}/live")
async def get_live(zone_id: str):
    try:
        return await _ready().get_live(zone_id)
    except KeyError:
        raise HTTPException(404, "Unknown zone")
    except evo_exc.InvalidScheduleError:
        raise HTTPException(404, "No schedule available for this zone")
    except evo_exc.ApiRateLimitExceededError:
        raise HTTPException(429, "TCC rate limit — wait a minute and retry")
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(502, f"Couldn't read schedule: {err}")


@app.post("/zones/{zone_id}/push")
async def push(zone_id: str, payload: dict = Body(...)):
    sched = payload.get("schedule")
    if not isinstance(sched, dict):
        raise HTTPException(400, "Body must be {\"schedule\": {...}}")
    try:
        return await _ready().push(zone_id, sched)
    except KeyError:
        raise HTTPException(404, "Unknown zone")
    except (evo_exc.BadScheduleUploadedError, evo_exc.InvalidScheduleError) as err:
        raise HTTPException(422, f"Evohome rejected the schedule: {err}")
    except evo_exc.ApiRateLimitExceededError:
        raise HTTPException(429, "TCC rate limit — wait a minute and retry")
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(502, f"Couldn't save schedule: {err}")


@app.get("/library")
async def get_library():
    return _lib()


@app.put("/library")
async def put_library(lib: list = Body(...)):
    try:
        _write(LIBRARY, lib)
    except OSError as err:
        raise HTTPException(500, f"Could not save library: {err}")
    return {"ok": True}


# ---- day off ---------------------------------------------------------------
DAYOFF_CONFIG = Path("/data/dayoff_config.json")
DAYOFF_STATE = Path("/data/dayoff_state.json")


def _dayoff_default_cfg():
    return {"planId": None, "sourceDay": "Sat", "zoneIds": []}


@app.get("/dayoff/config")
async def dayoff_get_config():
    return _read(DAYOFF_CONFIG, _dayoff_default_cfg())


@app.put("/dayoff/config")
async def dayoff_put_config(cfg: dict = Body(...)):
    _write(DAYOFF_CONFIG, {"planId": cfg.get("planId"),
                           "sourceDay": cfg.get("sourceDay", "Sat"),
                           "zoneIds": cfg.get("zoneIds") or []})
    return {"ok": True}


@app.get("/dayoff")
async def dayoff_status():
    st = _read(DAYOFF_STATE, {}) or {}
    if not st.get("active"):
        return {"active": False}
    return {"active": True, "revertAt": st.get("revertAt"), "planName": st.get("planName"),
            "sourceDay": st.get("sourceDay"), "zoneCount": len(st.get("zones", {}))}


@app.post("/dayoff/activate")
async def dayoff_activate():
    eng = _ready()
    cfg = _read(DAYOFF_CONFIG, _dayoff_default_cfg())
    if not cfg.get("planId") or not cfg.get("zoneIds"):
        raise HTTPException(400, "Day off isn't set up yet")
    plan = _lib_entry(cfg["planId"])
    src_day = cfg.get("sourceDay", "Sat")
    dow = eng.today_dow()
    saved = {}
    for zid in cfg["zoneIds"]:
        src = (plan.get("schedules", {}).get(zid) or {}).get(src_day)
        if not src:
            continue
        try:
            live = await eng.get_live(zid)
        except Exception as err:
            _LOGGER.warning("day-off get_live %s failed: %s", zid, err)
            continue
        saved[zid] = live.get(dow, [])
        newsched = dict(live)
        newsched[dow] = src
        try:
            await eng.push(zid, newsched)
        except Exception as err:
            _LOGGER.warning("day-off push %s failed: %s", zid, err)
            saved.pop(zid, None)
    if not saved:
        raise HTTPException(422, "Nothing applied — check the plan covers those rooms")
    state = {"active": True, "revertAt": eng.next_midnight_iso(), "dow": dow, "zones": saved,
             "planName": plan.get("name"), "sourceDay": src_day, "zoneCount": len(saved)}
    _write(DAYOFF_STATE, state)
    return {"active": True, "revertAt": state["revertAt"], "planName": state["planName"],
            "sourceDay": src_day, "zoneCount": len(saved)}


@app.post("/dayoff/cancel")
async def dayoff_cancel():
    await _revert_dayoff()
    return {"ok": True}


async def _revert_dayoff():
    st = _read(DAYOFF_STATE, None)
    if not st or not st.get("active"):
        return
    dow = st.get("dow")
    for zid, orig in (st.get("zones") or {}).items():
        try:
            live = await engine.get_live(zid)
            live[dow] = orig
            await engine.push(zid, live)
        except Exception as err:
            _LOGGER.warning("day-off revert %s failed: %s", zid, err)
    _write(DAYOFF_STATE, {"active": False})
    _LOGGER.info("Day off reverted to normal schedule")


async def _dayoff_watch():
    while True:
        try:
            st = _read(DAYOFF_STATE, None)
            if st and st.get("active") and engine and engine.connected:
                if engine.now_ge(st.get("revertAt")):
                    _LOGGER.info("Day off reached midnight — reverting")
                    await _revert_dayoff()
        except Exception as err:
            _LOGGER.warning("day-off watch error: %s", err)
        await asyncio.sleep(300)


# ---- presence simulation -> Away, with revert ------------------------------
async def _ha_get_state(entity_id: str):
    """Read a Home Assistant entity's state via the Supervisor proxy."""
    global _ha_session
    token = os.getenv("SUPERVISOR_TOKEN", "")
    if not token:
        return None
    if _ha_session is None:
        _ha_session = aiohttp.ClientSession(headers={"Authorization": f"Bearer {token}"})
    try:
        async with _ha_session.get(f"{HA_API}/states/{entity_id}") as r:
            if r.status != 200:
                return None
            return await r.json()
    except Exception as err:
        _LOGGER.warning("presence: could not read %s: %s", entity_id, err)
        return None


async def _apply_plan_id(plan_id: str) -> None:
    if not plan_id:
        return
    try:
        entry = _lib_entry(plan_id)
    except HTTPException:
        _LOGGER.warning("presence: plan '%s' not in library — skipping", plan_id)
        return
    try:
        res = await _do_apply(entry)
        _LOGGER.info("presence: applied '%s' (%d zone(s))",
                     entry.get("name"), res.get("plan", {}).get("zoneCount", 0))
    except Exception as err:
        _LOGGER.warning("presence: apply '%s' failed: %s", plan_id, err)


async def _presence_watch():
    """Load the Away plan while presence simulation is on; revert when it ends.

    On an off->on edge of PRESENCE_ENTITY the currently-loaded plan is recorded
    and the Away plan is applied. On an on->off edge the recorded plan is
    re-applied. State is persisted so a restart mid-away keeps the memory and
    does not re-trigger. Unknown/unavailable readings are ignored.
    """
    await asyncio.sleep(10)  # let the engine connect first
    while True:
        try:
            if PRESENCE_WATCH and engine and engine.connected:
                st = await _ha_get_state(PRESENCE_ENTITY)
                state_val = (st or {}).get("state")
                if state_val in ("on", "off"):
                    cur_on = state_val == "on"
                    pst = _read(PRESENCE_STATE, {}) or {}
                    last = pst.get("simOn")
                    if last is None:
                        # first observation — sync without acting
                        _write(PRESENCE_STATE, {"simOn": cur_on,
                                                "prevPlanId": pst.get("prevPlanId")})
                    elif cur_on and not last:
                        loaded = (_read(STATE, {}) or {}).get("plan") or {}
                        prev = loaded.get("libraryId")
                        if prev == AWAY_PLAN:            # already Away — keep earlier memory
                            prev = pst.get("prevPlanId")
                        _write(PRESENCE_STATE, {"simOn": True, "prevPlanId": prev})
                        _LOGGER.info("presence: ON — loading Away (previous plan: %s)", prev)
                        await _apply_plan_id(AWAY_PLAN)
                    elif last and not cur_on:
                        prev = pst.get("prevPlanId")
                        _write(PRESENCE_STATE, {"simOn": False, "prevPlanId": None})
                        if prev:
                            _LOGGER.info("presence: OFF — reverting to %s", prev)
                            await _apply_plan_id(prev)
                        else:
                            _LOGGER.info("presence: OFF — no previous plan recorded")
        except Exception as err:
            _LOGGER.warning("presence watch error: %s", err)
        await asyncio.sleep(30)


app.mount("/", StaticFiles(directory=str(STATIC), html=True), name="spa")
