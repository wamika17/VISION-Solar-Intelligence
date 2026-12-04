"""SuryaNidaan backend.

Run:  uvicorn api:app --host 0.0.0.0 --port 8000
The ESP32 (and virtual_node.py) POST sweeps to  http://<laptop-ip>:8000/sweeps
Interactive docs: http://localhost:8000/docs
"""
import json
import os
import sqlite3
import threading
import time
from typing import List, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from sn import alerts, assistant as ASSISTANT, communication as COMM, config as C, engine, i18n, maint as MAINT, model_service as MODEL, providers as PROVIDERS, resolve as RESOLVE

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("SN_DB") or os.path.join(ROOT, "data", "suryanidaan.db")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
_lock = threading.Lock()


def db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.execute("""CREATE TABLE IF NOT EXISTS sweeps (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, node_id TEXT, source TEXT, seq INTEGER,
        payload TEXT, result TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, sweep_id INTEGER, text TEXT, sent INTEGER)""")
    con.execute("""CREATE TABLE IF NOT EXISTS bench_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, node_id TEXT, kind TEXT, data TEXT)""")
    MAINT.init(con)
    con.execute("""CREATE TABLE IF NOT EXISTS tickets (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, site TEXT, label TEXT, sweep_id INTEGER, status TEXT)""")
    RESOLVE.init(con)
    return con


class Sweep(BaseModel):
    node_id: str = Field("SN-001", description="Unique node ID")
    seq: int = Field(0, description="Sweep sequence number from the node")
    source: str = Field("real", description='"real" from the ESP32, "sim" from the simulator')
    temp_c: float = Field(..., description="Panel temperature, deg C")
    ref_isc_ma: float = Field(..., description="Reference cell short-circuit current, mA")
    points: List[List[float]] = Field(..., description="[[volts, milliamps], ...] incl. the Voc point")
    mid_v: Optional[List[float]] = Field(None, description="Optional: volts across panel A (ground side) at "
                                         "each sweep point, from a divider on the junction between the panels. "
                                         "Lets the engine say WHICH panel is shaded or bypassed.")
    fw: Optional[str] = None
    kwp: float = C.DEFAULT_KWP
    yield_kwh_per_kwp_day: float = C.DEFAULT_YIELD
    tariff: float = C.DEFAULT_TARIFF


app = FastAPI(title="SuryaNidaan diagnostic API", version="0.1")


@app.on_event("startup")
def _warm():
    engine.bundle()  # loads (or trains) the model once
    _fleet(1.0, C.DEFAULT_YIELD, C.DEFAULT_TARIFF)  # pre-compute the simulated fleet so the tab opens instantly


def _retry_pending(con):
    for aid, text in con.execute("SELECT id, text FROM alerts WHERE sent = 0 ORDER BY id").fetchall():
        if alerts.send(text):
            con.execute("UPDATE alerts SET sent = 1 WHERE id = ?", (aid,))
        else:
            break
    con.commit()


def _store(payload, res):
    with _lock:
        con = db()
        cur = con.execute("INSERT INTO sweeps (ts, node_id, source, seq, payload, result) VALUES (?,?,?,?,?,?)",
                          (time.time(), payload["node_id"], payload["source"], payload.get("seq", 0),
                           json.dumps(payload), json.dumps(res)))
        sweep_id = cur.lastrowid
        alert_state = "none"
        if res["label"] != "healthy" or res["status"] != "ok":
            text = alerts.format_alert(payload["node_id"], payload["source"], res, _settings()["lang"])
            con.execute("INSERT INTO alerts (ts, sweep_id, text, sent) VALUES (?,?,?,0)",
                        (time.time(), sweep_id, text))
            con.commit()
            _retry_pending(con)
            sent = con.execute("SELECT sent FROM alerts WHERE sweep_id = ?", (sweep_id,)).fetchone()[0]
            alert_state = "sent" if sent else ("queued" if alerts.load_cfg() else "not configured")
        con.commit()
        con.close()
    return sweep_id, alert_state


SETTINGS_PATH = os.path.join(ROOT, "data", "settings.json")


def _settings():
    try:
        return {"lang": "en", **json.load(open(SETTINGS_PATH))}
    except (OSError, ValueError):
        return {"lang": "en"}


class Settings(BaseModel):
    lang: str = "en"


@app.get("/settings")
def get_settings():
    return _settings()


@app.post("/settings")
def set_settings(s: Settings):
    """Console language; Telegram alerts are sent in the same language."""
    if s.lang not in i18n.LANGS:
        raise HTTPException(422, "unknown language")
    json.dump({"lang": s.lang}, open(SETTINGS_PATH, "w"))
    return _settings()


@app.get("/i18n")
def get_i18n():
    return dict(langs=i18n.LANGS, strings=i18n.STRINGS)


def _led(res):
    if res["label"] == "healthy" and res["status"] == "ok":
        return "green"
    return "amber" if res["status"] != "ok" else "red"


@app.post("/sweeps")
def post_sweep(s: Sweep):
    if len(s.points) < 10:
        raise HTTPException(422, "need at least 10 points")
    payload = s.model_dump() if hasattr(s, "model_dump") else s.dict()
    res = engine.diagnose(payload, kwp=s.kwp, yld=s.yield_kwh_per_kwp_day, tariff=s.tariff)
    sweep_id, alert_state = _store(payload, res)
    return dict(id=sweep_id, led=_led(res), label=res["label"], headline=res["headline"],
                confidence=res["confidence"], loss_pct=res["loss_pct"], action=res["action"],
                alert=alert_state)


def _rows(sql, args=()):
    con = db()
    rows = con.execute(sql, args).fetchall()
    con.close()
    return rows


@app.get("/latest")
def latest(node_id: Optional[str] = None):
    if node_id:
        rows = _rows("SELECT id, ts, node_id, source, payload, result FROM sweeps WHERE node_id = ? "
                     "ORDER BY id DESC LIMIT 1", (node_id,))
    else:
        rows = _rows("SELECT id, ts, node_id, source, payload, result FROM sweeps ORDER BY id DESC LIMIT 1")
    if not rows:
        return {}
    i, ts, node, src, p, r = rows[0]
    return dict(id=i, ts=ts, node_id=node, source=src, payload=json.loads(p), result=json.loads(r))


@app.get("/history")
def history(limit: int = 50):
    out = []
    for i, ts, node, src, r in _rows("SELECT id, ts, node_id, source, result FROM sweeps ORDER BY id DESC LIMIT ?",
                                     (limit,)):
        res = json.loads(r)
        out.append(dict(id=i, ts=ts, node_id=node, source=src, headline=res["headline"], label=res["label"],
                        status=res["status"], location=res.get("location"),
                        confidence=res["confidence"], loss_pct=res["loss_pct"], inr_day=res["money"]["inr_day"],
                        rule_label=res["rule_label"]))
    return out


@app.get("/sweep/{sweep_id}")
def one(sweep_id: int):
    rows = _rows("SELECT id, ts, node_id, source, payload, result FROM sweeps WHERE id = ?", (sweep_id,))
    if not rows:
        raise HTTPException(404, "not found")
    i, ts, node, src, p, r = rows[0]
    return dict(id=i, ts=ts, node_id=node, source=src, payload=json.loads(p), result=json.loads(r))


@app.get("/health")
def health():
    return dict(ok=True, telegram=bool(alerts.load_cfg()))


# ---------------------------------------------------------------- live telemetry (in memory)
import collections

from sn import bench


class Telemetry(BaseModel):
    node_id: str = "SN-001"
    source: str = Field("real", description='"real" from the sensor, "sim" if simulated')
    v: Optional[float] = Field(None, description="Bus voltage in V (null if the node does not report it)")
    ma: float = Field(..., description="Current in mA")
    raw: Optional[str] = Field(None, description="The raw serial line this reading came from")
    state: Optional[str] = Field(None, description="short / open / load / dark, from the 3 s rolling average")
    settled: bool = Field(False, description="True once the state has been stable for 2 s")
    v_avg: Optional[float] = None
    ma_avg: Optional[float] = None
    spread: Optional[float] = Field(None, description="Std-dev of the current over the 3 s window, mA")
    ldr: Optional[List[Optional[float]]] = Field(None, description="Raw ADC value of each LDR, in the order of data/sensors.json")
    temp_c: Optional[float] = Field(None, description="Panel temperature, only if a sensor really reports it")


_telemetry = {}       # node_id -> deque of the last 900 readings (15 min at 1 Hz)
_tele_meta = {}       # node_id -> latest raw line / state / rolling average


def _rate(rows, now):
    recent = [r["ts"] for r in rows if now - r["ts"] <= 10]
    return round((len(recent) - 1) / (recent[-1] - recent[0]), 2) if len(recent) > 2 and recent[-1] > recent[0] else 0.0


@app.post("/telemetry")
def post_telemetry(t: Telemetry):
    with _lock:
        _telemetry.setdefault(t.node_id, collections.deque(maxlen=900)).append(
            dict(ts=time.time(), source=t.source, v=t.v, ma=t.ma, state=t.state, ldr=t.ldr, temp_c=t.temp_c))
        _tele_meta[t.node_id] = dict(raw=t.raw, state=t.state, settled=t.settled, v_avg=t.v_avg,
                                     ma_avg=t.ma_avg, spread=t.spread, ts=time.time())
    return dict(ok=True)


@app.get("/telemetry")
def get_telemetry(node_id: str = "SN-001"):
    with _lock:
        rows = list(_telemetry.get(node_id, ()))
        meta = dict(_tele_meta.get(node_id, {}))
    now = time.time()
    return dict(node_id=node_id, now=now, readings=rows, meta=meta, rate=_rate(rows, now))


# ---------------------------------------------------------------- real bench (Isc / Voc against a baseline)
_bench = {}           # node_id -> {"short": pt, "open": pt, "load": pt, "dark": pt, "last_state", "last_ts", "fresh": set()}
STALE_S = 600         # a point older than this cannot be used to set a baseline


class BenchPoint(BaseModel):
    node_id: str = "SN-001"
    state: str = Field(..., description="short / open / load / dark")
    v: float
    ma: float
    spread: float = 0.0
    n: int = 0


class BaselineReq(BaseModel):
    node_id: str = "SN-001"


def _event(node, kind, data, ts=None):
    with _lock:
        con = db()
        cur = con.execute("INSERT INTO bench_events (ts, node_id, kind, data) VALUES (?,?,?,?)",
                          (ts or time.time(), node, kind, json.dumps(data)))
        con.commit()
        eid = cur.lastrowid
        con.close()
    return eid


def _baseline(node):
    rows = _rows("SELECT ts, data FROM bench_events WHERE node_id = ? AND kind = 'baseline' "
                 "ORDER BY id DESC LIMIT 1", (node,))
    if not rows:
        return None
    return dict(ts=rows[0][0], **json.loads(rows[0][1]))


def _bench_eval(node, kwp=C.DEFAULT_KWP, yld=C.DEFAULT_YIELD, tariff=C.DEFAULT_TARIFF):
    """Latest settled points, baseline, % changes, approximate loss and the rule-based finding."""
    st = _bench.get(node, {})
    sh, op, base = st.get("short"), st.get("open"), _baseline(node)
    out = dict(node_id=node, now=time.time(), source="real", approx=True, short=sh, open=op,
               load=st.get("load"), dark=st.get("dark"), baseline=base, isc_pct=None, voc_pct=None,
               loss_pct=None, money=None, finding=None, status="pending")
    out["assumptions"] = dict(kwp=kwp, yield_kwh_per_kwp_day=yld, tariff=tariff)
    if not base:
        out["finding"] = dict(key="finding.nobase")
        return out
    if not sh or not op:
        out["finding"] = dict(key="finding.needpts")
        return out
    out["isc_pct"] = bench.pct_change(sh["ma"], base["isc_ma"])
    out["voc_pct"] = bench.pct_change(op["v"], base["voc_v"])
    loss = bench.approx_loss(sh["ma"], op["v"], base["isc_ma"], base["voc_v"])
    out["loss_pct"] = round(loss * 100.0, 1)
    out["money"] = engine.money(loss, kwp, yld, tariff)
    out["finding"] = dict(key=bench.finding(out["isc_pct"], out["voc_pct"]))
    out["status"] = "ok"
    return out


@app.post("/bench/point")
def bench_point(p: BenchPoint):
    """A settled reading from serial_bridge.py (state stable for 2 s). Keeps the latest per state."""
    if p.state not in ("short", "open", "load", "dark"):
        raise HTTPException(422, "state must be short, open, load or dark")
    now = time.time()
    with _lock:
        st = _bench.setdefault(p.node_id, dict(fresh=set(), last_state=None, last_ts=0.0))
        new_instance = st["last_state"] != p.state or now - st["last_ts"] > 5
        st[p.state] = dict(v=p.v, ma=p.ma, spread=p.spread, n=p.n, ts=now)
        st["last_state"], st["last_ts"] = p.state, now
        if new_instance and p.state in ("short", "open"):
            st["fresh"].add(p.state)
        complete = {"short", "open"} <= st["fresh"]
    if complete and _baseline(p.node_id):
        ev = _bench_eval(p.node_id)
        if ev["status"] == "ok":              # one finding per completed measurement round
            with _lock:
                _bench[p.node_id]["fresh"].clear()
            m = ev["money"]
            _event(p.node_id, "finding", dict(key=ev["finding"]["key"], isc_ma=ev["short"]["ma"],
                   voc_v=ev["open"]["v"], isc_pct=ev["isc_pct"], voc_pct=ev["voc_pct"],
                   loss_pct=ev["loss_pct"], inr_day=m["inr_day"]))
    return dict(ok=True)


def _ldr_mean(node, now, secs=3.0):
    """Mean raw value of each LDR over the last few seconds (None where a sensor reported nothing)."""
    with _lock:
        rows = [r for r in _telemetry.get(node, ()) if now - r["ts"] <= secs and r.get("ldr")]
    if not rows:
        return None
    n = max(len(r["ldr"]) for r in rows)
    out = []
    for i in range(n):
        vals = [r["ldr"][i] for r in rows if i < len(r["ldr"]) and r["ldr"][i] is not None]
        out.append(sum(vals) / len(vals) if vals else None)
    return out


@app.post("/bench/baseline")
def bench_baseline(r: BaselineReq):
    """Store the latest settled Isc (jumper on) and Voc (jumper off) as the healthy baseline."""
    st = _bench.get(r.node_id, {})
    now = time.time()
    sh, op = st.get("short"), st.get("open")
    if not sh or not op or now - sh["ts"] > STALE_S or now - op["ts"] > STALE_S:
        raise HTTPException(409, "need_points")
    data = dict(isc_ma=sh["ma"], voc_v=op["v"], ldr_base=_ldr_mean(r.node_id, now))
    eid = _event(r.node_id, "baseline", data, now)
    with _lock:
        st["fresh"].clear()
    return dict(ok=True, id=eid, ts=now, **data)


@app.get("/bench/status")
def bench_status(node_id: str = "SN-001", kwp: float = C.DEFAULT_KWP,
                 yield_kwh_per_kwp_day: float = C.DEFAULT_YIELD, tariff: float = C.DEFAULT_TARIFF):
    """Latest values, baseline, % change and an APPROXIMATE loss, from real readings only."""
    return _bench_eval(node_id, kwp, yield_kwh_per_kwp_day, tariff)


@app.get("/bench/events")
def bench_events(node_id: Optional[str] = None, limit: int = 100):
    sql = "SELECT id, ts, node_id, kind, data FROM bench_events"
    args = ()
    if node_id:
        sql, args = sql + " WHERE node_id = ?", (node_id,)
    rows = _rows(sql + " ORDER BY id DESC LIMIT ?", args + (limit,))
    return [dict(id=i, ts=ts, node_id=n, kind=k, source="real", data=json.loads(d)) for i, ts, n, k, d in rows]


@app.get("/bench/curves")
def bench_curves(node_id: str = "SN-001"):
    """Physics-model curves (pvlib single diode) through the measured Isc and Voc. Models, not measurements."""
    ev = _bench_eval(node_id)
    base, sh, op = ev["baseline"], ev["short"], ev["open"]
    out = dict(baseline=None, now=None, loss_curve_pct=None, whatif=None,
               load=ev["load"] and dict(v=ev["load"]["v"], ma=ev["load"]["ma"]))
    if base:
        out["baseline"] = bench.anchored_curve(base["isc_ma"], base["voc_v"])
    if sh and op and op["v"] > 0.05 and sh["ma"] > 0:
        out["now"] = bench.anchored_curve(sh["ma"], op["v"])
    if out["baseline"] and out["now"]:
        loss = 1.0 - out["now"]["pmax_mw"] / out["baseline"]["pmax_mw"]
        out["loss_curve_pct"] = round(max(0.0, loss) * 100.0, 1)
        if out["loss_curve_pct"] >= 2.0:
            out["whatif"] = bench.whatif(int(round(min(out["loss_curve_pct"], 90))))
    return out


def _bench_row(kwp, yld, tariff):
    """Fleet row for the real bench node SN-001, from telemetry + bench state (never from a simulated sweep)."""
    ev = _bench_eval("SN-001", kwp, yld, tariff)
    rows = _telemetry.get("SN-001")
    last = rows[-1] if rows else None
    key = ev["finding"]["key"]
    label = {"finding.ok": "healthy", "finding.light": "less_light", "finding.voltage": "voltage_loss",
             "finding.unclear": "unclear"}.get(key, "no_baseline")
    m = ev["money"] or dict(inr_day=0.0, inr_year=0)
    return dict(site="SN-001", locality=BENCH_SITE[0], lat=BENCH_SITE[1], lon=BENCH_SITE[2], kwp=kwp, source="real",
                label=label, headline="", status="ok" if ev["status"] == "ok" else "pending", confidence=1.0,
                loss_pct=ev["loss_pct"] or 0.0, inr_day=m["inr_day"], inr_year=m["inr_year"], location=None,
                verdict=None, minutes_ago=int((time.time() - last["ts"]) / 60) if last else 0, ticket="",
                live=True, bench=True, finding=ev["finding"],
                power_mw=(last["v"] * last["ma"]) if last and last["v"] is not None else None,
                seconds_ago=int(time.time() - last["ts"]) if last else None)


# ---------------------------------------------------------------- web console
import functools

import numpy as np
from fastapi.responses import FileResponse

from sn import pv_sim as S
from sn.model import BENCH_PATH

WEB = os.path.join(ROOT, "web")


@app.get("/", include_in_schema=False)
def owner_page():
    """Owner view: Digital Twin & Health."""
    return FileResponse(os.path.join(WEB, "twin.html"))


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    from fastapi.responses import Response
    return Response(status_code=204)


@app.get("/console", include_in_schema=False)
def console():
    """Installer view: the diagnostic console."""
    return FileResponse(os.path.join(WEB, "index.html"))


from fastapi.staticfiles import StaticFiles
os.makedirs(os.path.join(WEB, "vendor"), exist_ok=True)
app.mount("/vendor", StaticFiles(directory=os.path.join(WEB, "vendor")), name="vendor")


@app.get("/static/plotly.min.js", include_in_schema=False)
def plotly_js():
    import plotly
    return FileResponse(os.path.join(os.path.dirname(plotly.__file__), "package_data", "plotly.min.js"),
                        media_type="application/javascript")


@app.get("/static/assist_voice.js", include_in_schema=False)
def assist_voice_js():
    return FileResponse(os.path.join(WEB, "assist_voice.js"), media_type="application/javascript")


class SimReq(BaseModel):
    light: float = 0.9
    temp: float = 38.0
    shade: float = 0.0
    soil: float = 0.0
    rx: float = 0.0
    short: bool = False
    noise: bool = True
    panel: int = 1          # which panel the shade / shorted diode is on: 0 = A, 1 = B
    mid: bool = True        # include the mid-point sensor reading
    seed: int = 1
    store: bool = False
    kwp: float = C.DEFAULT_KWP
    yield_kwh_per_kwp_day: float = C.DEFAULT_YIELD
    tariff: float = C.DEFAULT_TARIFF


@app.post("/simulate")
def simulate(r: SimReq):
    """SIMULATED test-bench sweep: physics twin + injected faults (never presented as a measurement)."""
    scn = dict(g=r.light, temp_c=r.temp, iph_scale=[1.0, 1.0], rs_scale=[1.0, 1.0], soiling=r.soil,
               shade=r.shade, shade_panel=r.panel, extra_r=r.rx, shorted=r.panel if r.short else None)
    p = S.simulate(scn, np.random.default_rng(r.seed), noise=r.noise)
    if not r.mid:
        p.pop("mid_v", None)
    p.update(node_id="SN-SIM-01", seq=r.seed, source="sim", fw="test-bench")
    res = engine.diagnose(p, kwp=r.kwp, yld=r.yield_kwh_per_kwp_day, tariff=r.tariff)
    out = dict(payload=p, result=res, ts=time.time())
    if r.store:
        sweep_id, alert_state = _store(p, res)
        out.update(id=sweep_id, alert=alert_state, led=_led(res))
    return out


@app.get("/benchmark")
def benchmark():
    b = json.load(open(BENCH_PATH)) if os.path.exists(BENCH_PATH) else {}
    bun = engine.bundle()
    b["importances"] = bun.get("importances", {})
    b["n_train"] = bun.get("n_train")
    b["trained_on"] = bun.get("trained_on")
    return b


# ---------------------------------------------------------------- owner view: Digital Twin & Health
from sn import calib, health, livemode, profile as PROFILE, realdx, sensors as SENSORS, twin as TWIN

_session = collections.deque(maxlen=3600)      # (ts, score, light_pct) sampled by the watcher, for trend and session chart
_alert_log = {}                                # level -> last alert time (max one per 60 s per level)
_level = dict(shown=None)                      # state currently shown (hysteresis is applied against it)
_tracker = livemode.Tracker()                  # simple live mode: green/amber/red, a new state must hold hold_s seconds
NODE = "SN-001"
_latest_twin_sim = None
_latest_twin_engine_result = None
_latest_twin_sig = None
_latest_twin_episode = 0


def _twin_ctx(tariff=C.DEFAULT_TARIFF, yld=C.DEFAULT_YIELD, kwp=C.DEFAULT_KWP):
    now = time.time()
    with _lock:
        rows = list(_telemetry.get(NODE, ()))
        meta = dict(_tele_meta.get(NODE, {}))
    return dict(now=now, readings=rows, meta=meta, bst=_bench_eval(NODE, kwp, yld, tariff), cal=calib.load(),
                profile=PROFILE.get(), sensors_cfg=SENSORS.load(), rate=_rate(rows, now), kwp=kwp, yld=yld, tariff=tariff,
                hist=[(t, sc) for t, sc, _ in _session], prev_state=_level["shown"],
                live_cfg=livemode.load_cfg(), tracker=_tracker.snapshot())


@app.get("/twin/state")
def twin_state(tariff: float = C.DEFAULT_TARIFF, yield_kwh_per_kwp_day: float = C.DEFAULT_YIELD):
    """REAL data only: telemetry + bench points + calibration + LDRs + profile -> everything the owner page shows."""
    return TWIN.live(_twin_ctx(tariff, yield_kwh_per_kwp_day))


@app.post("/twin/sim")
def twin_sim(r: SimReq):
    """SIMULATED: the existing /simulate (physics twin + injected faults), shaped like the live view."""
    out = simulate(r)
    v = TWIN.sim(r.model_dump() if hasattr(r, "model_dump") else r.dict(), out["payload"], dict(out["result"], ts=out["ts"]),
                 PROFILE.get(), None)
    v["now"] = out["ts"]
    v["sweep"] = dict(points=out["payload"]["points"], expected=out["result"]["expected_points"])
    global _latest_twin_sim, _latest_twin_engine_result, _latest_twin_sig, _latest_twin_episode
    diagnosis = v.get("diagnosis") or {}
    sig = diagnosis.get("top") if diagnosis.get("top") in MAINT.FAULT_CLASSES else None
    if sig != _latest_twin_sig:
        _latest_twin_episode += 1
        _latest_twin_sig = sig
    _latest_twin_sim = v
    _latest_twin_engine_result = out["result"]
    return v


@app.get("/twin/history")
def twin_history(seconds: int = 900):
    now = time.time()
    return [dict(ts=t, score=sc, light=li) for t, sc, li in _session if now - t <= seconds]


@app.get("/twin/alerts")
def twin_alerts(limit: int = 20):
    rows = _rows("SELECT id, ts, text, sent FROM alerts WHERE sweep_id = 0 ORDER BY id DESC LIMIT ?", (limit,))
    return [dict(id=i, ts=ts, text=t, sent=bool(sn)) for i, ts, t, sn in rows]


class AssistReq(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)
    language: str = "auto"
    context: dict = Field(default_factory=dict)
    history: List[dict] = Field(default_factory=list)


def _assistant_latest_diagnostic(asset_id):
    """Fetch the selected asset's latest engine result from backend-owned state."""
    if not asset_id:
        return None
    if (asset_id == "SN-SIM-01" and _latest_twin_sim
            and _latest_twin_sim.get("node_id") == asset_id
            and isinstance(_latest_twin_engine_result, dict)):
        return {"asset_id": asset_id, "source": "SIMULATED", "result": _latest_twin_engine_result}
    stored = latest(asset_id)
    if stored and isinstance(stored.get("result"), dict):
        raw_source = str(stored.get("source", "")).lower()
        source = "SIMULATED" if raw_source in ("sim", "simulated") else "PHYSICAL" if raw_source in ("real", "physical") else "UNKNOWN"
        return {"asset_id": asset_id, "source": source, "result": stored["result"],
                "ts": stored.get("ts"), "sweep_id": stored.get("id")}
    # The simulated fleet is generated by the same diagnostic engine and cached
    # backend-side; do not reconstruct any values from browser-provided context.
    if str(asset_id).startswith("SIM-"):
        hit = _fleet(1.0, C.DEFAULT_YIELD, C.DEFAULT_TARIFF).get(asset_id)
        if hit:
            return {"asset_id": asset_id, "source": "SIMULATED", "result": hit[2]}
    return None


@app.post("/assistant/chat")
def assistant_chat(r: AssistReq):
    """Contextual Community Assist using the configured cloud model with explicit offline fallback."""
    if r.language not in ("en", "hi", "hinglish", "auto"):
        raise HTTPException(422, "language must be en, hi, hinglish, or auto")
    if len(r.history) > 12:
        raise HTTPException(422, "conversation history is limited to 12 turns")
    ctx = dict(r.context or {})
    # Add current queue priority only when its asset matches the active dashboard asset.
    try:
        for item in _queue_items():
            if item.get("node") == ctx.get("asset_id"):
                ctx["maintenance_score"] = item.get("score")
                ctx["maintenance_kind"] = item.get("kind")
                ctx["maintenance_factors"] = item.get("factors")
                break
    except Exception:
        pass
    detected = ASSISTANT.selected_language(r.message, r.language)
    # Always retrieve diagnostics from backend engine state before composing an
    # answer. Repair and diagnosis requests bypass generative text entirely.
    selected_asset = ctx.get("asset_id") or ctx.get("node_id")
    diagnostic = _assistant_latest_diagnostic(selected_asset)
    wants_diagnosis = ASSISTANT.is_diagnostic_request(r.message)
    wants_repair = ASSISTANT.is_repair_request(r.message, r.history)
    if wants_diagnosis or wants_repair:
        result = ASSISTANT.diagnostic_answer(diagnostic, detected, repair=wants_repair and not wants_diagnosis)
        result["fault_id"] = ctx.get("fault_id")
        if diagnostic:
            result["diagnostic_sweep_id"] = diagnostic.get("sweep_id")
        return result
    result = None
    fallback_reason = None
    if MODEL.configured():
        # Expose only the selected diagnosis, evidence, provenance, estimates,
        # priority and directory summaries; contact details never go to the model.
        try:
            with _lock:
                con = db()
                directory = RESOLVE.contacts(con)
                recent_communications = RESOLVE.notification_history(con, limit=8)
                con.close()
            safe_contacts = [{"id": c["id"], "name": c["name"], "category": c["category"],
                              "area": c["area"], "capabilities": c["capabilities"], "active": c["active"],
                              "is_demo": c["is_demo"], "consent_status": c["consent_status"],
                              "channels": c["channels"]} for c in directory if c["active"]]
            model_context = {k: ctx.get(k) for k in ("asset_id", "node_id", "source", "timestamp", "diagnosis",
                            "money", "loss_pct", "health", "recommendations", "connection", "maintenance_score",
                            "maintenance_kind", "maintenance_factors", "ticket", "fault_id", "open_alerts") if k in ctx}
            engine_result = diagnostic.get("result") if diagnostic else None
            model_context["backend_latest_diagnostic"] = ({
                "asset_id": diagnostic.get("asset_id"), "source": diagnostic.get("source"),
                "sweep_id": diagnostic.get("sweep_id"),
                "result": {k: engine_result.get(k) for k in ("label", "headline", "status", "confidence", "probs",
                          "measured", "expected", "ev", "evidence", "action", "act", "loss_pct", "loss_mw", "money", "assumptions")}
            } if diagnostic else None)
            # Never let browser context act as an alternate source of diagnostic
            # classifications when the selected asset has no backend result.
            model_context["diagnosis"] = model_context["backend_latest_diagnostic"]["result"] if diagnostic else None
            model_context["source"] = diagnostic.get("source") if diagnostic else "UNKNOWN"
            # Resolve the selected active issue against backend state, rather than
            # treating browser-supplied fault details as authoritative.
            if ctx.get("fault_id"):
                backend_items = _queue_items()
                twin_item = _current_twin_fault(PLAN.load_config())
                if twin_item:
                    backend_items.append(twin_item)
                backend_item = next((item for item in backend_items
                                     if RESOLVE.fault_id(item["key"]) == ctx.get("fault_id")
                                     and item.get("node") == ctx.get("asset_id")), None)
                if backend_item:
                    try:
                        evidence = _fault_evidence(backend_item)
                    except Exception:
                        evidence = []
                    model_context["backend_selected_issue"] = {
                        "asset_id": backend_item.get("node"),
                        "source": "PHYSICAL" if str(backend_item.get("source")).upper() == "REAL" else backend_item.get("source"),
                        "suspected_fault": backend_item.get("kind"),
                        "fault_id": RESOLVE.fault_id(backend_item["key"]),
                        "evidence": evidence,
                        "estimated_loss_pct": backend_item.get("loss_pct"),
                        "estimated_money_per_day": backend_item.get("inr_day"),
                        "maintenance_priority": backend_item.get("category"),
                        "priority_score": backend_item.get("score"),
                    }
            model_context["registered_contacts"] = safe_contacts
            model_context["recent_communication_history"] = [
                {k: row.get(k) for k in ("id", "fault_id", "recipient", "channel", "message_type", "language",
                                          "message", "source", "ts", "status", "error")}
                for row in recent_communications]
            cloud = MODEL.respond(r.message, detected, model_context, r.history[-12:])
            provenance = str(ctx.get("source") or "UNKNOWN").upper()
            if provenance == "REAL":
                provenance = "PHYSICAL"
            asset = str(ctx.get("asset_id") or ctx.get("node_id") or "—")[:80]
            if provenance not in cloud["answer"].upper():
                cloud["answer"] = "Asset %s · source %s. %s" % (asset, provenance, cloud["answer"])
            result = dict(language=detected, intent=cloud["intent"], answer=cloud["answer"],
                          source=provenance, workflow=cloud["workflow"],
                          suggestions=cloud["suggestions"], mode="cloud")
        except Exception as exc:
            fallback_reason = str(exc)[:240]
    if result is None:
        try:
            result = ASSISTANT.answer(r.message, r.language, ctx, r.history[-12:])
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        result["mode"] = "offline_fallback" if fallback_reason else "offline"
        if fallback_reason:
            result["notice"] = "Cloud assistant unavailable; using the local evidence-based assistant. " + fallback_reason
        elif not MODEL.configured():
            result["notice"] = "Cloud assistant is not configured; using the local evidence-based assistant."
    result["fault_id"] = ctx.get("fault_id")
    return result


def _health_alert(v, prev, level):
    """Telegram + alerts list when REAL health moves to amber/red or recovers. Max one per 60 s per level."""
    now = time.time()
    if now - _alert_log.get(level, 0) < 60:
        return
    _alert_log[level] = now
    lang = _settings()["lang"]
    m = v.get("money") or {}
    top = (v.get("diagnosis") or {}).get("top")
    key = "tg.recovered" if level == "healthy" else "tg." + level
    text = i18n.t(lang, key, dict(node=NODE, drop=m.get("loss_pct", 0), inr=m.get("inr_day", 0), kwp=m.get("kwp", ""),
                                  cause=dict(key="f." + top, p={}) if top else "", score=(v.get("health") or {}).get("score", "")))
    sent = alerts.send(text)
    with _lock:
        con = db()
        con.execute("INSERT INTO alerts (ts, sweep_id, text, sent) VALUES (?,?,?,?)", (now, 0, text, int(sent)))
        con.commit()
        con.close()
    _event(NODE, "health", dict(level=level, previous=prev, score=(v.get("health") or {}).get("score"), text=text))


_live_info = dict(state=None, since=None, avg=None, drop=None)     # current REAL simple-mode episode (amber / red)
LIVE_KEY = "real:SN-001:live"


def _live_episode(prev, state, avg, drop, now):
    """Keep the real SN-001 maintenance item in step with the live state; a new amber/red episode counts as a recurrence."""
    with _lock:
        con = db()
        if state in ("amber", "red"):
            if prev in (None, "green"):
                MAINT.note_episode(con, LIVE_KEY, "new %s episode" % state)
                _live_info.update(since=now)
            _live_info.update(state=state, avg=avg, drop=drop, green_since=None)
        else:
            _live_info.update(green_since=now)
            if _live_info.get("state"):
                MAINT.set_status(con, LIVE_KEY, "resolved", "state returned to green (automatic)")
            _live_info.update(state=None, since=None, avg=None, drop=None)
        con.close()


def _live_alert(prev, state, avg, drop):
    """Telegram + alerts list when the simple live state goes AMBER/RED or returns to GREEN. Max one per 30 s per state."""
    now = time.time()
    gap = livemode.load_cfg()["alert_gap_s"]
    if now - _alert_log.get("live-" + state, 0) < gap:
        return
    _alert_log["live-" + state] = now
    prof = PROFILE.get()
    m = engine.money((drop or 0) / 100.0, prof.get("kwp") or C.DEFAULT_KWP, C.DEFAULT_YIELD, C.DEFAULT_TARIFF)
    text = i18n.t(_settings()["lang"], "tg.live." + state,
                  dict(node=NODE, ma=round(avg, 2) if avg is not None else "-", drop=round(drop or 0), inr=m["inr_day"], kwp=prof.get("kwp") or C.DEFAULT_KWP))
    sent = alerts.send(text)
    with _lock:
        con = db()
        con.execute("INSERT INTO alerts (ts, sweep_id, text, sent) VALUES (?,?,?,?)", (now, 0, text, int(sent)))
        con.commit()
        con.close()


def _watch():
    cand, streak, level, last_health, last_rec = None, 0, None, 0.0, 0.0
    while True:
        time.sleep(0.2)                       # the simple state is re-evaluated 5 times a second
        try:
            cfg = livemode.load_cfg()
            now = time.time()
            if cfg["mode"] == "simple":
                with _lock:
                    rows = list(_telemetry.get(NODE, ()))
                online = bool(rows and now - rows[-1]["ts"] <= TWIN.OFFLINE_S)
                avg, _ = livemode.window_avg(rows, now, cfg["avg_s"]) if online else (None, 0)
                committed, changed, prev = _tracker.update(livemode.classify(avg, cfg), now, cfg["hold_s"])
                if changed:
                    _live_episode(prev, committed, avg, livemode.drop_pct(avg, cfg), now)
                if changed and prev is not None:
                    _live_alert(prev, committed, avg, livemode.drop_pct(avg, cfg))
                if now - last_rec >= 1.0:
                    _verify_tick(avg, now)
                if now - last_rec >= 2.0:
                    last_rec = now
                    _session.append((now, None, livemode.light_pct(avg, cfg) if online else None))
                continue
            if now - last_health < 2.0:
                continue
            last_health = now
            v = TWIN.live(_twin_ctx())
            h = v.get("health")
            _session.append((v["now"], h["score"] if h else None, (v["sensors"] or {}).get("light_pct") if v["online"] else None))
            st = v["state"] if v["state"] in ("healthy", "attention", "critical") else None
            if st is None:
                continue                      # offline / no data / no baseline: keep the last level, never alert
            _level["shown"] = st
            cand, streak = (st, streak + 1) if st == cand else (st, 1)
            if streak >= 3 and st != level:   # must hold for ~6 s
                prev, level = level, st
                if prev is not None:
                    _health_alert(v, prev, st)
        except Exception:
            pass


threading.Thread(target=_watch, daemon=True, name="health-watch").start()


class CalVerify(BaseModel):
    meter_ma: float = Field(..., description="Multimeter reading in series, mA, taken at the same moment")


@app.get("/calibration")
def get_calibration():
    now = time.time()
    with _lock:
        rows = [r["ma"] for r in _telemetry.get(NODE, ()) if now - r["ts"] <= 10]
    return dict(calibration=calib.load(), live=dict(n=len(rows), ina_avg_ma=(sum(rows) / len(rows)) if rows else None,
                                                    spread=(float(np.std(rows)) if rows else None)))


@app.post("/calibration/verify")
def verify_calibration(c: CalVerify):
    """gain = multimeter / INA219 average over the last 10 s. Nothing ever auto-adjusts."""
    now = time.time()
    with _lock:
        rows = [r["ma"] for r in _telemetry.get(NODE, ()) if now - r["ts"] <= 10]
    if len(rows) < 5:
        raise HTTPException(422, "cal.err.nodata")
    try:
        return calib.verify(c.meter_ma, sum(rows) / len(rows))
    except ValueError as exc:
        raise HTTPException(422, str(exc))


@app.post("/calibration/reset")
def reset_calibration():
    return calib.reset()


@app.get("/sensors")
def get_sensors():
    with _lock:
        rows = list(_telemetry.get(NODE, ()))
    last = rows[-1] if rows else None
    base = _baseline(NODE)
    live = SENSORS.normalise(last.get("ldr") if last and time.time() - last["ts"] <= 10 else None, base.get("ldr_base") if base else None)
    return dict(sensors=live, temperature_fitted=bool(last and last.get("temp_c") is not None))


@app.get("/profile")
def get_profile():
    return dict(active=PROFILE.active_id(), profiles=PROFILE.all_profiles(), fields=PROFILE.FIELDS)


class ProfileReq(BaseModel):
    id: str = "custom"
    fields: dict


@app.post("/profile")
def save_profile(r: ProfileReq):
    p = PROFILE.save(r.id, r.fields)
    if PROFILE.has_datasheet(p):
        try:
            PROFILE.fit(p)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
    return p


class ProfileActive(BaseModel):
    id: str


@app.post("/profile/active")
def set_profile_active(r: ProfileActive):
    try:
        PROFILE.set_active(r.id)
    except KeyError:
        raise HTTPException(404, "unknown profile")
    return PROFILE.get()


# ---------------------------------------------------------------- solar farm planner (PLANNING / SIMULATED) and maintenance queue
from sn import farmsim as FARMSIM, planner as PLAN

_farm_sim = dict(result=None, plan=None, ts=None)
PLAN_KEYS = ("farm", "grid", "node", "lora", "gateways", "budget_inr", "obstacles", "prices_inr", "kwp_per_block")


def _planner_cfg(posted=None):
    cfg = PLAN.load_config()
    if posted:
        for k in PLAN_KEYS:
            if k in posted:
                cfg[k] = posted[k]
    g = cfg["grid"]
    if not (1 <= int(g["rows"]) <= 60 and 1 <= int(g["cols"]) <= 60 and int(g["rows"]) * int(g["cols"]) <= PLAN.MAX_BLOCKS_TOTAL):
        raise HTTPException(422, "grid must be at most %d blocks" % PLAN.MAX_BLOCKS_TOTAL)
    if cfg["farm"].get("mode", "area") == "area" and float(cfg["farm"]["acres"]) <= 0:
        raise HTTPException(422, "acres must be positive")
    return cfg


@app.get("/planner/config")
def planner_config():
    return PLAN.load_config()


class PlannerReq(BaseModel):
    config: Optional[dict] = None
    save: bool = True


@app.post("/planner/plan")
def planner_plan(r: PlannerReq):
    """A dense, B optimised, C budget-limited plans with illustrative costs. PLANNING only: nothing here is measured."""
    cfg = _planner_cfg(r.config)
    if r.save and r.config:
        PLAN.save_config(cfg)
    s = PLAN.scenarios(cfg)
    _farm_sim.update(result=None, plan=None)        # a new plan invalidates the previous simulation
    return dict(config=cfg, scenarios=s, label="PLANNING")


class FarmSimReq(BaseModel):
    seed: int = 1
    config: Optional[dict] = None


@app.post("/planner/simulate")
def planner_simulate(r: FarmSimReq):
    """SIMULATED telemetry for the optimised plan's nodes (reuses the fleet simulation) feeding the maintenance queue."""
    cfg = _planner_cfg(r.config)
    p = PLAN.plan(cfg, "optimised")
    res = FARMSIM.simulate(p, cfg, engine, r.seed, C.DEFAULT_YIELD, C.DEFAULT_TARIFF)
    _farm_sim.update(result=res, plan=p, ts=time.time())
    with _lock:
        con = db()
        for it in _farm_items():
            MAINT.note_episode(con, it["key"], "simulated farm run %d" % r.seed)
        con.close()
    return dict(label="SIMULATED", plan=p, nodes=res["nodes"], zones=res["zones"], seed=r.seed)


def _farm_items():
    """Maintenance items from the simulated farm: one per faulty node, one per zone (zones replace their member nodes)."""
    sim = _farm_sim["result"]
    if not sim:
        return []
    zone_nodes = {n for z in sim["zones"] for n in z["nodes"]}
    items = []
    for z in sim["zones"]:
        items.append(dict(key="farm:zone:%s:%s" % (z["id"], z["family"]), kind="zone_issue", source="SIMULATED", node=z["id"], severity=min(1.0, 0.5 + z["loss_pct"] / 80.0),
                          minutes_ago=z["minutes_ago"], inr_day=z["inr_day"], evidence_strength=min(1.0, 0.4 + 0.1 * len(z["nodes"])), loss_pct=z["loss_pct"],
                          n_blocks=z["n_blocks"], n_nodes=len(z["nodes"]), conf=None))
    for nid, v in sim["nodes"].items():
        if nid in zone_nodes:
            continue
        if v["status"] == "offline":
            items.append(dict(key="farm:%s:offline" % nid, kind="node_offline", source="SIMULATED", node=nid, severity=0.9, minutes_ago=v["minutes_ago"],
                              inr_day=0.0, evidence_strength=0.9, loss_pct=None, conf=None))
        elif v["status"] in ("warn", "bad") and v["label"] in MAINT.FAULT_CLASSES:
            items.append(dict(key="farm:%s:%s" % (nid, v["label"]), kind=v["label"], source="SIMULATED", node=nid, severity=min(1.0, v["loss_pct"] / 50.0),
                              minutes_ago=v["minutes_ago"], inr_day=v["inr_day"], evidence_strength=v["conf"], loss_pct=v["loss_pct"], conf=v["conf"]))
    return items


def _queue_items():
    items = []
    for row in fleet(C.DEFAULT_YIELD, C.DEFAULT_TARIFF)["rows"]:             # the EXISTING service queue (simulated fleet + bench rows)
        if row.get("bench"):
            continue
        odd = row["status"] != "ok"                                              # uncertain / unknown readings: the reading itself may be wrong
        if not odd and (row["label"] == "healthy" or row["label"] not in MAINT.FAULT_CLASSES):
            continue
        items.append(dict(key="fleet:%s:%s" % (row["site"], "unexpected" if odd else row["label"]), kind="unexpected_readings" if odd else row["label"], source="REAL" if row["source"] == "real" else "SIMULATED",
                          node=row["site"], severity=0.4 if odd else min(1.0, row["loss_pct"] / 50.0), minutes_ago=row["minutes_ago"], inr_day=row["inr_day"],
                          evidence_strength=row["confidence"] if row["status"] == "ok" else 0.4, loss_pct=row["loss_pct"], conf=row["confidence"],
                          ticket=row.get("ticket") or None, locality=row["locality"]))
    if _live_info.get("state") and _live_info.get("since"):                  # the REAL SN-001 live episode (alerts feed this)
        st = _live_info["state"]
        prof = PROFILE.get()
        m = engine.money((_live_info["drop"] or 0) / 100.0, prof.get("kwp") or C.DEFAULT_KWP, C.DEFAULT_YIELD, C.DEFAULT_TARIFF)
        items.append(dict(key=LIVE_KEY, kind="live_" + st, source="REAL", node="SN-001", severity=1.0 if st == "red" else 0.6,
                          minutes_ago=(time.time() - _live_info["since"]) / 60.0, inr_day=m["inr_day"], evidence_strength=0.5,
                          loss_pct=_live_info["drop"], avg_ma=_live_info["avg"], conf=None))
    return items + _farm_items()


@app.get("/maint/queue")
def maint_queue(include_closed: bool = True):
    cfg = PLAN.load_config()
    items = _queue_items()
    out = []
    with _lock:
        con = db()
        now = time.time()
        for it in items:
            r = con.execute("SELECT status, occurrences, first_ts FROM maint_state WHERE key=?", (it["key"],)).fetchone()
            if not r:
                con.execute("INSERT INTO maint_state VALUES (?,?,?,?,?,?)", (it["key"], "pending", 1, now, now, ""))
                MAINT._hist(con, it["key"], "pending", "first seen")
                r = ("pending", 1, now)
            else:
                con.execute("UPDATE maint_state SET last_seen=? WHERE key=?", (now, it["key"]))
            it["status"], it["occurrences"] = r[0], r[1]
            sc, cat, fac = MAINT.score(it, r[1], cfg)
            it.update(score=sc, category=cat, factors=fac, badge=it["source"], card=MAINT.card(it))
            it["fault_id"] = RESOLVE.fault_id(it["key"])
            it["incident_key"] = "%s:%s" % (it["key"], it["occurrences"])
            out.append(it)
        con.commit()
        con.close()
    twin_issue = _current_twin_fault(cfg)
    if twin_issue:
        out = [i for i in out if i.get("key") != twin_issue["key"]]
        out.append(twin_issue)
    out.sort(key=lambda x: -x["score"])
    closed = [i for i in out if i["status"] in ("resolved", "false_alarm")]
    _run_notification_automation([i for i in out if i not in closed])
    return dict(items=[i for i in out if i not in closed] + (closed if include_closed else []), open=len(out) - len(closed), closed=len(closed),
                weights=cfg["maintenance"]["weights"], categories=cfg["maintenance"]["categories"])


def _current_twin_fault(cfg):
    twin = _latest_twin_sim
    diagnosis = (twin or {}).get("diagnosis") or {}
    kind = diagnosis.get("top")
    if not twin or kind not in MAINT.FAULT_CLASSES:
        return None
    key = "twin:%s:%s" % (twin.get("node_id", "SN-SIM-01"), kind)
    probs = diagnosis.get("probs") or {}
    money = twin.get("money") or {}
    loss = money.get("loss_pct", twin.get("loss_pct"))
    item = dict(key=key, kind=kind, source="SIMULATED", node=twin.get("node_id", "SN-SIM-01"),
                severity=min(1.0, max(0.1, float(loss or 0) / 50.0)), minutes_ago=0,
                inr_day=money.get("inr_day", 0), evidence_strength=float(probs.get(kind, 0.0)), loss_pct=loss,
                conf=probs.get(kind), locality="", occurrences=1,
                diagnostic_evidence=(diagnosis.get("evidence") or {}).get(kind, []),
                diagnostic_features=diagnosis.get("features") or {})
    score, category, factors = MAINT.score(item, 1, cfg)
    item.update(score=score, category=category, factors=factors, badge="SIMULATED", status="pending",
                card=MAINT.card(item), fault_id=RESOLVE.fault_id(key),
                incident_key="%s:sim-%s" % (key, _latest_twin_episode))
    return item


class MaintStatus(BaseModel):
    key: str
    status: str
    note: str = ""


@app.post("/maint/status")
def maint_set_status(s: MaintStatus):
    if s.status not in MAINT.STATUSES:
        raise HTTPException(422, "status must be one of %s" % MAINT.STATUSES)
    with _lock:
        con = db()
        MAINT.set_status(con, s.key, s.status, s.note)
        con.close()
    return dict(ok=True)


@app.get("/maint/history")
def maint_history(key: str):
    with _lock:
        con = db()
        h = MAINT.history(con, key)
        con.close()
    return h


# ---------------------------------------------------------------- fault resolution and reports (extends tickets, alerts, the service queue)
import json as _json

from fastapi.responses import HTMLResponse

from sn import faultkb as KB, report as REPORT


def _lang(lang):
    return lang if lang in i18n.LANGS else _settings()["lang"]


def _loc(item):
    if item.get("key", "").startswith("twin:"):
        return ""
    if item["node"] == "SN-001":
        return BENCH_SITE[0]
    if item["key"].startswith("farm:"):
        return "Simulated farm (schematic layout)"
    return item.get("locality") or item["node"]


def _all_fault_items():
    items = maint_queue(True)["items"]
    keys = {i["key"] for i in items}
    with _lock:
        con = db()
        rows = con.execute("SELECT fault_key, snapshot FROM tickets WHERE fault_key IS NOT NULL AND stage != 'resolved' AND snapshot IS NOT NULL").fetchall()
        con.close()
    for key, snap in rows:                       # a fault that has cleared but is not verified yet stays visible
        if key not in keys:
            it = _json.loads(snap)
            it.update(cleared=True, card=MAINT.card(it), status=it.get("status", "inspection"))
            items.append(it)
    keys = {i["key"] for i in items}
    for i in items:
        i["fault_id"] = RESOLVE.fault_id(i["key"])
    return items


def _find_fault(fid):
    for i in _all_fault_items():
        if i["fault_id"] == fid:
            return i
    raise HTTPException(404, "unknown fault")


def _fault_view(item, con):
    kb = KB.id_for_kind(item["kind"])
    e = KB.entry(kb)
    t = RESOLVE.ticket_get(con, key=item["key"])
    cm = RESOLVE.match(con, e["service_category"], _loc(item))
    return dict(fault_id=item["fault_id"], key=item["key"], kind=item["kind"], kb=kb, entry=e, level=e["evidence_level"], service_category=e["service_category"],
                node=item["node"], source=item["source"], score=item.get("score"), priority=item.get("category"), maint_status=item.get("status"),
                location=_loc(item), cleared=bool(item.get("cleared")), card=item["card"], minutes_ago=item.get("minutes_ago"), loss_pct=item.get("loss_pct"),
                inr_day=item.get("inr_day"), ticket=t, contacts=cm[:3], n_contacts=len(cm))


def _hhmm(ts):
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _fault_evidence(item):
    """Readings with units and timestamps + a chart input, tagged REAL or SIMULATED. Nothing is invented."""
    now = time.time()
    src = item["source"]
    R_ = lambda label, v, unit, ts=None, s=None: dict(label=label, value=v, unit=unit, time=_hhmm(ts or now), source=s or src)
    kind, key = item["kind"], item["key"]
    if key == LIVE_KEY:
        with _lock:
            rows = [r for r in _telemetry.get(NODE, ()) if now - r["ts"] <= 300]
        cfg = livemode.load_cfg()
        avg, n = livemode.window_avg(rows, now, cfg["avg_s"])
        since = _live_info.get("since") or (now - (item.get("minutes_ago") or 0) * 60)
        if item.get("cleared"):          # the condition has gone: show the values from the time of the fault, and 'now' separately
            ev = [R_("ev.row.current", round(item["avg_ma"], 2) if item.get("avg_ma") is not None else "-", "mA", since), R_("ev.row.drop", round(item.get("loss_pct") or 0), "%", since),
                  R_("ev.row.state", kind.replace("live_", "").upper(), "", since), R_("ev.row.current_now", round(avg, 2) if avg is not None else "-", "mA")]
        else:
            ev = [R_("ev.row.current", round(avg, 2) if avg is not None else "-", "mA"), R_("ev.row.drop", round(item.get("loss_pct") or 0), "%"),
                  R_("ev.row.state", kind.replace("live_", "").upper(), "", since)]
        if rows and rows[-1]["v"] is not None:
            ev.insert(1, R_("ev.row.voltage", round(rows[-1]["v"], 2), "V", rows[-1]["ts"]))
        return dict(source="REAL", rows=ev, chart=dict(type="line", series=[(r["ts"] - now, calib.apply(r["ma"])) for r in rows], xlabel="s", ylabel="mA", caption="rpt.chart.current") if len(rows) > 2 else None)
    if key.startswith("fleet:"):
        site = key.split(":")[1]
        hit = _fleet(1.0, C.DEFAULT_YIELD, C.DEFAULT_TARIFF).get(site)
        if hit:
            row, payload, res = hit
            t0 = now - row["minutes_ago"] * 60
            ev = [R_("ev.row.isc", res["measured"]["isc_ma"], "mA", t0), R_("ev.row.isc_exp", res["expected"]["isc_ma"], "mA", t0), R_("ev.row.voc", res["measured"]["voc_v"], "V", t0),
                  R_("ev.row.voc_exp", res["expected"]["voc_v"], "V", t0), R_("ev.row.pmax", res["measured"]["pmax_mw"], "mW", t0), R_("ev.row.pmax_exp", res["expected"]["pmax_mw"], "mW", t0),
                  R_("ev.row.loss", res["loss_pct"], "%", t0), R_("ev.row.conf", round(res["confidence"] * 100), "%", t0)]
            return dict(source="SIMULATED", rows=ev, chart=dict(type="iv", measured=[tuple(p) for p in payload["points"]], expected=[tuple(p) for p in res["expected_points"]], caption="rpt.chart.iv"))
    sim = _farm_sim["result"]
    if key.startswith("farm:zone:") and sim:
        z = next((z for z in sim["zones"] if z["id"] == item["node"]), None)
        if z:
            return dict(source="SIMULATED", rows=[R_("ev.row.nodes", len(z["nodes"]), ""), R_("ev.row.blocks", z["n_blocks"], ""), R_("ev.row.loss", z["loss_pct"], "%"), R_("ev.row.money", z["inr_day"], "₹/day")],
                        chart=dict(type="bars", labels=z["nodes"], values=[sim["nodes"][n]["loss_pct"] for n in z["nodes"]], unit="%", caption="rpt.chart.bars"))
    if key.startswith("farm:") and sim and item["node"] in sim["nodes"]:
        v = sim["nodes"][item["node"]]
        if v["status"] == "offline":
            return dict(source="SIMULATED", rows=[R_("ev.row.nodata", v["minutes_ago"], "min")], chart=None)
        return dict(source="SIMULATED", rows=[R_("ev.row.loss", v["loss_pct"], "%"), R_("ev.row.money", v["inr_day"], "₹/day"), R_("ev.row.conf", round((v["conf"] or 0) * 100), "%")],
                    chart=dict(type="bars", labels=[item["node"]], values=[v["loss_pct"]], unit="%", caption="rpt.chart.bars"))
    return dict(source=src, rows=[R_("ev.row.loss", item.get("loss_pct") or 0, "%"), R_("ev.row.nodata", round(item.get("minutes_ago") or 0), "min")], chart=None)


def _draft_ctx(item, lang, report_id=None):
    kb = KB.entry(KB.id_for_kind(item["kind"]))
    c = item["card"]
    t = lambda k, p=None: i18n.t(lang, k, p)
    return dict(node=item["node"], fault=t(kb["name"]), when=time.strftime("%d %b %Y %H:%M", time.localtime(time.time() - (item.get("minutes_ago") or 0) * 60)),
                obs=t(c["what"]["key"], c["what"]["p"]), steps="\n".join("%d. %s" % (n + 1, t(s)) for n, s in enumerate(kb["steps"])), loc=_loc(item),
                report_id=report_id, source=item["source"])


class ContactReq(BaseModel):
    name: str
    category: str
    phone: str = ""
    email: str = ""
    area: str = ""
    website: str = ""
    hours: str = ""
    notes: str = ""
    preferred: str = "either"
    active: bool = True
    consent_status: str = "not_given"
    consent_note: str = ""
    consent_verified: bool = False
    is_demo: bool = False
    channels: List[str] = Field(default_factory=list)
    language_pref: str = "en"
    role: str = ""
    capabilities: str = ""
    organization: str = ""


@app.get("/kb")
def get_kb():
    return KB.load()


@app.get("/contacts")
def list_contacts():
    with _lock:
        con = db()
        out = RESOLVE.contacts(con)
        for c in out:
            c["last_notification_ts"] = con.execute("SELECT MAX(ts) FROM notifications WHERE contact_id=? AND status IN ('Sent','Delivered')", (c["id"],)).fetchone()[0]
        con.close()
    return out


@app.post("/contacts")
def add_contact(c: ContactReq):
    try:
        with _lock:
            con = db()
            cid = RESOLVE.contact_add(con, c.model_dump() if hasattr(c, "model_dump") else c.dict())
            con.close()
    except ValueError as exc:
        raise HTTPException(422, "invalid " + str(exc))
    return dict(id=cid)


@app.put("/contacts/{cid}")
def edit_contact(cid: int, c: ContactReq):
    try:
        with _lock:
            con = db()
            changed = RESOLVE.contact_update(con, cid, c.model_dump() if hasattr(c, "model_dump") else c.dict())
            if not changed:
                con.close()
                raise HTTPException(404, "unknown contact")
            con.close()
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(422, "invalid " + str(exc))
    return dict(ok=True)


@app.delete("/contacts/{cid}")
def remove_contact(cid: int):
    with _lock:
        con = db()
        if not con.execute("SELECT 1 FROM contacts WHERE id=?", (cid,)).fetchone():
            con.close()
            raise HTTPException(404, "unknown contact")
        RESOLVE.contact_delete(con, cid)
        con.close()
    return dict(ok=True)


@app.get("/faults")
def list_faults():
    """Active issues: the existing maintenance queue + their KB card, ticket stage and matching service contacts."""
    items = _all_fault_items()
    with _lock:
        con = db()
        out = [_fault_view(i, con) for i in items]
        con.close()
    out.sort(key=lambda f: (f["ticket"] is not None and f["ticket"]["stage"] == "resolved", -(f["score"] or 0)))
    return out


@app.get("/faults/{fid}")
def get_fault(fid: str):
    it = _find_fault(fid)
    with _lock:
        con = db()
        v = _fault_view(it, con)
        con.close()
    return v


@app.post("/faults/{fid}/ticket")
def fault_ticket(fid: str):
    it = _find_fault(fid)
    snap = {k: it.get(k) for k in ("key", "kind", "source", "node", "severity", "minutes_ago", "inr_day", "evidence_strength", "loss_pct", "conf", "avg_ma", "n_blocks", "n_nodes", "locality", "score", "category")}
    snap["status"] = it.get("status")
    with _lock:
        con = db()
        t = RESOLVE.ticket_get(con, key=it["key"])
        if not t or t["stage"] == "resolved":
            t = RESOLVE.ticket_create(con, it["key"], it["node"], it["kind"])
            con.execute("UPDATE tickets SET snapshot=? WHERE id=?", (_json.dumps(snap), t["id"]))
            con.commit()
            t = RESOLVE.ticket_get(con, tid=t["id"])
        con.close()
    return t


@app.get("/faults/{fid}/draft")
def fault_draft(fid: str, recipient: Optional[str] = None, contact_id: Optional[int] = None, lang: Optional[str] = None):
    """A DRAFT only: recipient, subject and body for the person's own mail app. SuryaNidaan never sends it."""
    lg = _lang(lang)
    it = _find_fault(fid)
    kb = KB.entry(KB.id_for_kind(it["kind"]))
    rec = recipient or kb["service_category"]
    with _lock:
        con = db()
        c = next((x for x in RESOLVE.contacts(con) if x["id"] == contact_id), None) if contact_id else None
        t = RESOLVE.ticket_get(con, key=it["key"])
        con.close()
    return RESOLVE.draft(lg, rec, _draft_ctx(it, lg, t["report_id"] if t else None), c)


class NotificationDraftReq(BaseModel):
    contact_id: int
    channel: str
    message_type: str = "maintenance"
    language: str = "auto"
    message: Optional[str] = None
    follow_up: bool = False


class NotificationAutomationReq(BaseModel):
    enabled: bool = False
    severity_levels: List[str] = Field(default_factory=lambda: ["high", "critical"])
    contact_ids: List[int] = Field(default_factory=list)
    cooldown_seconds: int = 3600


def _contact(con, cid):
    return next((c for c in RESOLVE.contacts(con) if c["id"] == cid), None)


def _notification_view(row, contact):
    (nid, fault_id, fault_key, ticket_id, contact_id, channel, kind, language, message, source, ts, status,
     provider_ref, error, follow_up) = row
    return dict(id=nid, fault_id=fault_id, fault_key=fault_key, ticket_id=ticket_id, contact_id=contact_id,
                recipient=contact["name"] if contact else "Deleted contact", phone=RESOLVE._mask(contact.get("phone")) if contact else "",
                email=RESOLVE._mask_email(contact.get("email")) if contact else "", channel=channel, message_type=kind,
                language=language, message=message, ts=ts, status=status,
                provider_ref=provider_ref, error=error, follow_up=bool(follow_up), consent_status=contact.get("consent_status") if contact else "unknown",
                source="PHYSICAL" if str(source).upper() == "REAL" else source,
                consent_recorded=bool(contact and contact.get("consent_note")))


@app.get("/notifications/providers")
def notification_providers():
    states = PROVIDERS.configured()
    return dict(channels=states, demo_mode=not any(states.values()),
                note="Messages are only sent after explicit approval. Provider acceptance is Sent; delivery requires a verified provider callback.")


def _automation_contact_reasons(contact):
    reasons = []
    if not contact:
        return ["contact_missing"]
    if contact.get("is_demo"):
        reasons.append("demo_contact_blocked")
    if not contact.get("active"):
        reasons.append("contact_inactive")
    if contact.get("consent_status") != "granted":
        reasons.append("consent_required")
    if not contact.get("consent_verified"):
        reasons.append("consent_not_verified")
    if not (contact.get("consent_note") or "").strip():
        reasons.append("consent_record_required")
    if "whatsapp" not in (contact.get("channels") or []):
        reasons.append("whatsapp_not_enabled")
    allowed, reason = COMM.can_send(contact, "whatsapp")
    if not allowed and reason not in reasons:
        reasons.append(reason)
    if not PROVIDERS.configured().get("whatsapp"):
        reasons.append("whatsapp_provider_not_configured")
    if not PROVIDERS.whatsapp_automation_ready():
        reasons.append("approved_template_not_confirmed")
    return sorted(set(reasons))


@app.get("/notifications/automation")
def get_notification_automation():
    with _lock:
        con = db()
        settings = RESOLVE.notification_automation(con)
        contacts = RESOLVE.contacts(con)
        con.close()
    return dict(settings=settings,
                admin_activation_available=bool(os.getenv("VISION_AUTOMATION_ADMIN_TOKEN")),
                provider_ready=PROVIDERS.whatsapp_automation_ready(),
                contacts=[dict(id=c["id"], name=c["name"], organization=c.get("organization"),
                               category=c["category"], area=c["area"], active=c["active"],
                               is_demo=c["is_demo"], channels=c["channels"],
                               consent_status=c["consent_status"], consent_verified=c["consent_verified"],
                               eligible=not _automation_contact_reasons(c),
                               blockers=_automation_contact_reasons(c)) for c in contacts])


@app.put("/notifications/automation")
def set_notification_automation(r: NotificationAutomationReq,
                                admin_token: Optional[str] = Header(None, alias="X-VISION-ADMIN-TOKEN")):
    valid_levels = {"low", "medium", "high", "critical"}
    levels = sorted(set(r.severity_levels))
    contact_ids = sorted(set(r.contact_ids))
    if not levels or not set(levels).issubset(valid_levels):
        raise HTTPException(422, "select one or more supported severity levels")
    if len(contact_ids) != len(r.contact_ids):
        raise HTTPException(422, "duplicate contact selection")
    if r.cooldown_seconds < 60 or r.cooldown_seconds > 604800:
        raise HTTPException(422, "cooldown must be between 60 seconds and 7 days")
    if r.enabled:
        expected = os.getenv("VISION_AUTOMATION_ADMIN_TOKEN")
        if not expected:
            raise HTTPException(503, "set VISION_AUTOMATION_ADMIN_TOKEN before administrator activation")
        import hmac
        if not admin_token or not hmac.compare_digest(admin_token, expected):
            raise HTTPException(403, "administrator activation token is missing or invalid")
        if not PROVIDERS.configured().get("whatsapp"):
            raise HTTPException(409, "WhatsApp credentials, phone-number ID, API version, and template are required")
        if not PROVIDERS.whatsapp_automation_ready():
            raise HTTPException(409, "set VISION_WA_TEMPLATE_APPROVED=true only after confirming the configured template is approved")
        if not contact_ids:
            raise HTTPException(422, "select at least one registered service contact")
        with _lock:
            con = db()
            all_contacts = {c["id"]: c for c in RESOLVE.contacts(con)}
            con.close()
        for cid in contact_ids:
            contact = all_contacts.get(cid)
            reasons = _automation_contact_reasons(contact)
            if reasons:
                raise HTTPException(409, {"contact_id": cid, "reasons": reasons})
    with _lock:
        con = db()
        RESOLVE.notification_automation_save(con, r.enabled, levels, contact_ids, r.cooldown_seconds)
        settings = RESOLVE.notification_automation(con)
        con.close()
    return dict(ok=True, settings=settings, notice="Automatic WhatsApp maintenance notifications are enabled." if r.enabled else "Automatic WhatsApp notifications are disabled.")


@app.get("/notifications/automation/events")
def notification_automation_events(limit: int = 100):
    with _lock:
        con = db()
        out = RESOLVE.notification_automation_events(con, limit)
        con.close()
    return out


def _auto_event(con, event_key, incident_key, item, contact_id, severity, outcome, reason, notification_id=None):
    con.execute("""INSERT OR IGNORE INTO notification_automation_events(ts,incident_key,fault_key,fault_id,
        contact_id,severity,source,outcome,reason,notification_id,event_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (time.time(), incident_key, item.get("key"), item.get("fault_id"), contact_id, severity,
         "PHYSICAL" if str(item.get("source")).upper() == "REAL" else item.get("source", "UNKNOWN"),
         outcome, reason, notification_id, event_key))


def _auto_message(item, contact):
    language = contact.get("language_pref") if contact.get("language_pref") in ("en", "hi") else "en"
    body = COMM.build_message(item, language, "maintenance")
    return language, body


def _auto_preview(item, contact_id, contact, severity, incident_key, reason):
    """Persist a reviewable preview and an idempotent audit event; never call a provider here."""
    event_key = "preview:%s:%s:%s" % (incident_key, contact_id if contact_id is not None else "none", reason)
    with _lock:
        con = db()
        if con.execute("SELECT 1 FROM notification_automation_events WHERE event_key=?", (event_key,)).fetchone():
            con.close()
            return
        notification_id = None
        if contact:
            language, body = _auto_message(item, contact)
            ticket = RESOLVE.ticket_get(con, key=item["key"])
            if not ticket:
                ticket = RESOLVE.ticket_create(con, item["key"], item["node"], item["kind"])
            source = "PHYSICAL" if str(item.get("source")).upper() == "REAL" else item.get("source", "UNKNOWN")
            cur = con.execute("""INSERT INTO notifications(fault_key,fault_id,ticket_id,contact_id,channel,message_type,
                language,message,source,ts,status,provider_ref,error,follow_up) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0)""",
                (item["key"], item.get("fault_id") or RESOLVE.fault_id(item["key"]), ticket["id"], contact["id"],
                 "whatsapp", "auto_maintenance", language, body, source, time.time(), "Draft", None,
                 "Automatic sending skipped: " + reason))
            notification_id = cur.lastrowid
        _auto_event(con, event_key, incident_key, item, contact_id, severity, "Preview", reason, notification_id)
        con.commit()
        con.close()


def _auto_claim(item, contact_id, severity, incident_key, cooldown):
    """Atomically reserve one incident/contact attempt across concurrent API workers."""
    now = time.time()
    with _lock:
        con = db()
        ticket = RESOLVE.ticket_get(con, key=item["key"])
        if not ticket:
            ticket = RESOLVE.ticket_create(con, item["key"], item["node"], item["kind"])
        con.execute("BEGIN IMMEDIATE")
        cfg = RESOLVE.notification_automation(con)
        cooldown = cfg["cooldown_seconds"]
        contact = _contact(con, contact_id)
        if (not cfg["enabled"] or contact_id not in cfg["contact_ids"]
                or severity not in cfg["severity_levels"]
                or item.get("source") not in ("REAL", "PHYSICAL")):
            con.rollback(); con.close(); return None, "automation_disabled"
        reasons = _automation_contact_reasons(contact)
        if reasons:
            con.rollback(); con.close(); return None, ";".join(reasons)
        state = con.execute("SELECT last_attempt_ts,attempt_no,last_notification_id FROM notification_automation_state WHERE incident_key=? AND contact_id=?",
                            (incident_key, contact_id)).fetchone()
        if state:
            if now - state[0] < cooldown:
                bucket = int(state[0] // max(1, cooldown))
                _auto_event(con, "cooldown:%s:%s:%s" % (incident_key, contact_id, bucket), incident_key, item,
                            contact_id, severity, "Skipped", "cooldown_active", None)
                con.commit(); con.close(); return None, "cooldown_active"
            _auto_event(con, "incident-dedup:%s:%s" % (incident_key, contact_id), incident_key, item,
                        contact_id, severity, "Skipped", "incident_already_attempted", state[2])
            con.commit(); con.close(); return None, "incident_already_attempted"
        recent = con.execute("SELECT incident_key,last_attempt_ts FROM notification_automation_state WHERE contact_id=? AND last_attempt_ts>? ORDER BY last_attempt_ts DESC LIMIT 1",
                             (contact_id, now - cooldown)).fetchone()
        if recent:
            bucket = int(recent[1] // max(1, cooldown))
            _auto_event(con, "cooldown:%s:%s:%s" % (incident_key, contact_id, bucket), incident_key, item,
                        contact_id, severity, "Skipped", "contact_cooldown_active:%s" % recent[0], None)
            con.commit(); con.close(); return None, "cooldown_active"
        attempt_no = (state[1] + 1) if state else 1
        language, body = _auto_message(item, contact)
        if len(body) > 1024:
            con.rollback(); con.close(); return None, "message_exceeds_whatsapp_template_limit"
        source = "PHYSICAL" if str(item.get("source")).upper() == "REAL" else item.get("source", "UNKNOWN")
        cur = con.execute("""INSERT INTO notifications(fault_key,fault_id,ticket_id,contact_id,channel,message_type,
            language,message,source,ts,status,follow_up) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)""",
            (item["key"], item.get("fault_id") or RESOLVE.fault_id(item["key"]), ticket["id"], contact_id,
             "whatsapp", "auto_maintenance", language, body, source, now, "Sending"))
        notification_id = cur.lastrowid
        con.execute("""INSERT INTO notification_automation_state(incident_key,contact_id,last_attempt_ts,attempt_no,
            last_notification_id,outcome) VALUES(?,?,?,?,?,'Sending') ON CONFLICT(incident_key,contact_id) DO UPDATE SET
            last_attempt_ts=excluded.last_attempt_ts,attempt_no=excluded.attempt_no,
            last_notification_id=excluded.last_notification_id,outcome='Sending'""",
            (incident_key, contact_id, now, attempt_no, notification_id))
        _auto_event(con, "attempt:%s:%s:%s" % (incident_key, contact_id, attempt_no), incident_key, item,
                    contact_id, severity, "Sending", "provider_attempt_started", notification_id)
        con.commit()
        contact_copy = dict(contact)
        con.close()
    return (notification_id, incident_key, contact_copy, language, body, item["key"], attempt_no,
            severity, item.get("source", "UNKNOWN"), item.get("fault_id")), None


def _finish_auto_send(claim):
    notification_id, incident_key, contact, language, body, fault_key, attempt_no, severity, source, fault_id = claim
    try:
        # Recheck disable, consent, selected recipient, template attestation, and provider immediately before sending.
        with _lock:
            con = db()
            cfg = RESOLVE.notification_automation(con)
            live_contact = _contact(con, contact["id"])
            con.close()
        reasons = []
        if not cfg["enabled"] or contact["id"] not in cfg["contact_ids"]:
            reasons.append("automation_disabled_before_provider_call")
        reasons.extend(_automation_contact_reasons(live_contact))
        if reasons:
            status, provider_ref, error = "Draft", None, "Automatic sending skipped: " + ";".join(sorted(set(reasons)))
        else:
            outcome = PROVIDERS.send_whatsapp(live_contact, body, language)
            if not outcome.get("configured"):
                status, provider_ref, error = "Draft", None, "Automatic sending skipped: WhatsApp provider is not configured"
            else:
                status, provider_ref, error = outcome.get("status", "Sent"), outcome.get("provider_ref"), None
    except Exception as exc:
        status, provider_ref, error = "Failed", None, str(exc)[:500]
    with _lock:
        con = db()
        con.execute("UPDATE notifications SET status=?,provider_ref=?,error=?,ts=? WHERE id=?",
                    (status, provider_ref, error, time.time(), notification_id))
        con.execute("UPDATE notification_automation_state SET outcome=? WHERE incident_key=? AND contact_id=?",
                    (status, incident_key, contact["id"]))
        outcome = "Sent" if status == "Sent" else "Failed" if status == "Failed" else "Skipped"
        _auto_event(con, "result:%s:%s:%s" % (incident_key, contact["id"], attempt_no), incident_key,
                    {"key": fault_key, "fault_id": fault_id, "source": source}, contact["id"],
                    severity, outcome, error or ("provider_accepted_not_delivery_confirmation" if status == "Sent" else status), notification_id)
        MAINT._hist(con, fault_key, "pending", "Automatic WhatsApp notification %s%s" % (status.lower(), (": " + error) if error else ""))
        con.commit(); con.close()


def _run_notification_automation(items):
    with _lock:
        con = db()
        settings = RESOLVE.notification_automation(con)
        contacts = {c["id"]: c for c in RESOLVE.contacts(con)}
        con.close()
    if not settings["enabled"]:
        return
    for item in items:
        if item.get("status") in ("resolved", "false_alarm"):
            continue
        severity = item.get("category") or "low"
        incident_key = item.get("incident_key") or "%s:%s" % (item["key"], item.get("occurrences", 1))
        if severity not in settings["severity_levels"]:
            continue
        if item.get("source") not in ("REAL", "PHYSICAL"):
            for cid in settings["contact_ids"]:
                _auto_preview(item, cid, contacts.get(cid), severity, incident_key,
                              "simulated_source_preview_only" if item.get("source") == "SIMULATED" else "source_not_verified_physical")
            continue
        for cid in settings["contact_ids"]:
            contact = contacts.get(cid)
            reasons = _automation_contact_reasons(contact)
            if reasons:
                _auto_preview(item, cid, contact, severity, incident_key, ";".join(reasons))
                continue
            claim, reason = _auto_claim(item, cid, severity, incident_key, settings["cooldown_seconds"])
            if reason == "cooldown_active":
                continue
            if reason:
                _auto_preview(item, cid, contact, severity, incident_key, reason)
            elif claim:
                threading.Thread(target=_finish_auto_send, args=(claim,), daemon=True,
                                 name="vision-whatsapp-auto").start()


@app.get("/notifications/history")
def notification_history(limit: int = 100):
    with _lock:
        con = db()
        out = RESOLVE.notification_history(con, limit)
        con.close()
    return out


@app.get("/notifications/{nid}")
def notification_detail(nid: int):
    with _lock:
        con = db()
        row = con.execute("SELECT id,fault_id,fault_key,ticket_id,contact_id,channel,message_type,language,message,source,ts,status,provider_ref,error,follow_up FROM notifications WHERE id=?", (nid,)).fetchone()
        if not row:
            con.close()
            raise HTTPException(404, "unknown notification")
        contact = _contact(con, row[4])
        result = _notification_view(row, contact)
        result["provider_configured"] = PROVIDERS.configured().get(row[5], False)
        result["demo_mode"] = not result["provider_configured"]
        result["can_send"] = bool(contact and COMM.can_send(contact, row[5])[0] and result["provider_configured"])
        con.close()
    return result


@app.get("/notifications/recommend/{fid}")
def notification_recommend(fid: str, category: Optional[str] = None):
    item = _find_fault(fid)
    kb = KB.entry(KB.id_for_kind(item["kind"]))
    category = category or kb["service_category"]
    if category not in RESOLVE.CATEGORIES:
        raise HTTPException(422, "unsupported contact category")
    with _lock:
        con = db()
        contacts = RESOLVE.contacts(con)
        con.close()
    return [dict(id=c["id"], name=c["name"], category=c["category"], role=c["role"], area=c["area"],
                 capabilities=c["capabilities"], channels=c["channels"], consent_status=c["consent_status"],
                 consent_verified=c["consent_verified"], is_demo=c["is_demo"], active=c["active"])
            for c in COMM.recommend(contacts, category, _loc(item), item["kind"])]


@app.post("/notifications/drafts/{fid}")
def create_notification_draft(fid: str, r: NotificationDraftReq):
    if r.channel not in ("whatsapp", "email") or r.message_type not in ("technician", "operator", "inspection", "maintenance", "follow_up", "checklist"):
        raise HTTPException(422, "unsupported channel or message type")
    if r.language not in ("en", "hi", "auto"):
        raise HTTPException(422, "language must be en, hi, or auto")
    item = _find_fault(fid)
    with _lock:
        con = db()
        contact = _contact(con, r.contact_id)
        if not contact:
            con.close()
            raise HTTPException(404, "unknown contact")
        if r.channel not in contact["channels"]:
            con.close()
            raise HTTPException(422, "channel is not enabled for this contact")
        lang = (contact["language_pref"] if contact["language_pref"] in ("en", "hi") else "en") if r.language == "auto" else r.language
        existing = con.execute("""SELECT id FROM notifications WHERE fault_key=? AND contact_id=? AND channel=? AND message_type=?
            AND status IN ('Draft','Sending','Sent','Delivered','Copied','Failed') ORDER BY id DESC LIMIT 1""",
                                (item["key"], r.contact_id, r.channel, r.message_type)).fetchone()
        if existing and not r.follow_up:
            con.close()
            raise HTTPException(409, "notification already exists for this unresolved issue; request an explicit follow-up")
        ticket = RESOLVE.ticket_get(con, key=item["key"])
        if not ticket:
            ticket = RESOLVE.ticket_create(con, item["key"], item["node"], item["kind"])
        body = (r.message or COMM.build_message(item, lang, r.message_type)).strip()
        if not body or len(body) > 12000:
            con.close()
            raise HTTPException(422, "message must be 1 to 12000 characters")
        cur = con.execute("""INSERT INTO notifications(fault_key,fault_id,ticket_id,contact_id,channel,message_type,language,message,
            source,ts,status,follow_up) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (item["key"], fid, ticket["id"], r.contact_id, r.channel, r.message_type, lang, body,
                           "PHYSICAL" if str(item["source"]).upper() == "REAL" else item["source"], time.time(), "Draft", int(r.follow_up)))
        con.commit()
        row = con.execute("SELECT id,fault_id,fault_key,ticket_id,contact_id,channel,message_type,language,message,source,ts,status,provider_ref,error,follow_up FROM notifications WHERE id=?", (cur.lastrowid,)).fetchone()
        result = _notification_view(row, contact)
        result["consent_status"] = contact["consent_status"]
        result["can_send"] = COMM.can_send(contact, r.channel)[0] and PROVIDERS.configured().get(r.channel, False)
        result["provider_configured"] = PROVIDERS.configured().get(r.channel, False)
        result["demo_mode"] = not PROVIDERS.configured().get(r.channel, False)
        con.close()
    return result


@app.put("/notifications/{nid}")
def edit_notification(nid: int, body: dict):
    if not isinstance(body, dict):
        raise HTTPException(422, "message or language is required")
    language = body.get("language")
    translated = language in ("en", "hi")
    if language is not None and not translated:
        raise HTTPException(422, "language must be en or hi")
    if translated:
        with _lock:
            con = db()
            source_row = con.execute("SELECT fault_id,message_type,status FROM notifications WHERE id=?", (nid,)).fetchone()
            con.close()
        if not source_row or source_row[2] not in ("Draft", "Copied", "Failed"):
            raise HTTPException(404, "editable draft not found")
        issue = _find_fault(source_row[0])
        message = COMM.build_message(issue, language, source_row[1])
    else:
        message = body.get("message")
    if not isinstance(message, str) or not message.strip() or len(message) > 12000:
        raise HTTPException(422, "message must be 1 to 12000 characters")
    with _lock:
        con = db()
        if translated:
            cur = con.execute("UPDATE notifications SET message=?,language=?,status='Draft',error=NULL WHERE id=? AND status IN ('Draft','Copied','Failed')", (message.strip(), language, nid))
        else:
            cur = con.execute("UPDATE notifications SET message=?,status='Draft',error=NULL WHERE id=? AND status IN ('Draft','Copied','Failed')", (message.strip(), nid))
        if not cur.rowcount:
            con.close()
            raise HTTPException(404, "draft not found or no longer editable")
        row = con.execute("SELECT id,fault_id,fault_key,ticket_id,contact_id,channel,message_type,language,message,source,ts,status,provider_ref,error,follow_up FROM notifications WHERE id=?", (nid,)).fetchone()
        contact = _contact(con, row[4])
        result = _notification_view(row, contact)
        result["can_send"], result["consent_status"] = COMM.can_send(contact, row[5])[0] and PROVIDERS.configured().get(row[5], False), contact["consent_status"]
        result["provider_configured"] = PROVIDERS.configured().get(row[5], False)
        result["demo_mode"] = not result["provider_configured"]
        con.close()
    return result


@app.post("/notifications/{nid}/copy")
def copy_notification(nid: int):
    with _lock:
        con = db()
        row = con.execute("SELECT fault_key,status FROM notifications WHERE id=?", (nid,)).fetchone()
        if not row:
            con.close()
            raise HTTPException(404, "unknown notification")
        if row[1] not in ("Draft", "Copied"):
            con.close()
            raise HTTPException(409, "only a draft can be copied")
        con.execute("UPDATE notifications SET status='Copied',error=NULL WHERE id=?", (nid,))
        MAINT._hist(con, row[0], "pending", "Notification %d copied by user; not sent" % nid)
        con.commit()
        saved = con.execute("SELECT id,fault_id,fault_key,ticket_id,contact_id,channel,message_type,language,message,source,ts,status,provider_ref,error,follow_up FROM notifications WHERE id=?", (nid,)).fetchone()
        contact = _contact(con, saved[4])
        result = _notification_view(saved, contact)
        result["provider_configured"] = PROVIDERS.configured().get(saved[5], False)
        result["demo_mode"] = not result["provider_configured"]
        result["can_send"] = bool(contact and COMM.can_send(contact, saved[5])[0] and result["provider_configured"])
        con.close()
    return result


@app.post("/notifications/{nid}/approve")
def approve_notification(nid: int):
    """Explicit user approval is the only path to an external provider."""
    with _lock:
        con = db()
        row = con.execute("SELECT id,fault_id,fault_key,ticket_id,contact_id,channel,message_type,language,message,source,ts,status,provider_ref,error,follow_up FROM notifications WHERE id=?", (nid,)).fetchone()
        contact = _contact(con, row[4]) if row else None
        if not row or row[11] not in ("Draft", "Copied", "Failed"):
            con.close()
            raise HTTPException(404, "editable draft not found")
        allowed, reason = COMM.can_send(contact, row[5])
        if not allowed:
            con.close()
            raise HTTPException(409, reason)
        if not PROVIDERS.configured().get(row[5], False):
            result = _notification_view(row, contact)
            result["provider_configured"] = False
            result["demo_mode"] = True
            result["can_send"] = False
            con.close()
            result["message_notice"] = "Messaging provider is not configured. Copy the message to use it outside VISION."
            return result
        contact_copy = dict(contact)
        con.execute("UPDATE notifications SET status='Sending',error=NULL WHERE id=?", (nid,))
        con.commit()
        con.close()
    try:
        outcome = PROVIDERS.send(row[5], contact_copy, row[8], row[7], subject="VISION maintenance request")
        if not outcome.get("configured"):
            with _lock:
                con = db()
                con.execute("UPDATE notifications SET status='Draft',error=NULL WHERE id=? AND status='Sending'", (nid,))
                con.commit()
                saved = con.execute("SELECT id,fault_id,fault_key,ticket_id,contact_id,channel,message_type,language,message,source,ts,status,provider_ref,error,follow_up FROM notifications WHERE id=?", (nid,)).fetchone()
                contact = _contact(con, saved[4])
                result = _notification_view(saved, contact)
                result["provider_configured"] = False
                result["demo_mode"] = True
                result["can_send"] = False
                result["message_notice"] = "Messaging provider is not configured. Copy the message to use it outside VISION."
                con.close()
            return result
        status, provider_ref, error = outcome.get("status", "Sent"), outcome.get("provider_ref"), None
    except Exception as exc:
        status, provider_ref, error = "Failed", None, str(exc)[:500]
    with _lock:
        con = db()
        con.execute("UPDATE notifications SET status=?,provider_ref=?,error=?,ts=? WHERE id=?",
                    (status, provider_ref, error, time.time(), nid))
        MAINT._hist(con, row[2], "pending", "Notification %d %s%s" % (nid, status.lower(), (": " + error) if error else ""))
        con.commit()
        saved = con.execute("SELECT id,fault_id,fault_key,ticket_id,contact_id,channel,message_type,language,message,source,ts,status,provider_ref,error,follow_up FROM notifications WHERE id=?", (nid,)).fetchone()
        contact = _contact(con, saved[4])
        result = _notification_view(saved, contact)
        result["provider_configured"] = PROVIDERS.configured().get(saved[5], False)
        result["demo_mode"] = False
        result["can_send"] = bool(contact and COMM.can_send(contact, saved[5])[0] and result["provider_configured"])
        result["sent"] = status == "Sent"
        result["delivered"] = status == "Delivered"
        con.close()
    return result


@app.get("/notifications/whatsapp/webhook")
def whatsapp_webhook_verify(mode: Optional[str] = Query(None, alias="hub.mode"), token: Optional[str] = Query(None, alias="hub.verify_token"), challenge: Optional[str] = Query(None, alias="hub.challenge")):
    if mode == "subscribe" and token and token == os.getenv("VISION_WA_VERIFY_TOKEN") and challenge:
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(challenge)
    raise HTTPException(403, "webhook verification failed")


@app.post("/notifications/whatsapp/webhook")
async def whatsapp_webhook(request: Request):
    import hashlib
    import hmac
    raw = await request.body()
    secret = os.getenv("VISION_WA_APP_SECRET")
    signature = request.headers.get("X-Hub-Signature-256", "")
    expected = "sha256=" + hmac.new((secret or "").encode(), raw, hashlib.sha256).hexdigest()
    if not secret or not hmac.compare_digest(signature, expected):
        raise HTTPException(403, "invalid webhook signature")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "invalid JSON")
    updates = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for stat in (change.get("value") or {}).get("statuses", []):
                provider_ref = stat.get("id")
                status = stat.get("status")
                if provider_ref and status in ("delivered", "failed"):
                    updates.append(("Delivered" if status == "delivered" else "Failed", provider_ref,
                                    (stat.get("errors") or [{}])[0].get("title", "")[:500] if status == "failed" else ""))
    with _lock:
        con = db()
        for status, provider_ref, error in updates:
            rows = con.execute("SELECT id,fault_key,fault_id,source,contact_id,message_type FROM notifications WHERE provider_ref=? AND channel='whatsapp'", (provider_ref,)).fetchall()
            con.execute("UPDATE notifications SET status=?,error=? WHERE provider_ref=? AND channel='whatsapp'", (status, error, provider_ref))
            for nid, fault_key, fault_id, source, contact_id, message_type in rows:
                if message_type != "auto_maintenance":
                    continue
                state = con.execute("SELECT incident_key,attempt_no FROM notification_automation_state WHERE contact_id=? AND last_notification_id=?",
                                    (contact_id, nid)).fetchone()
                prior = con.execute("SELECT severity FROM notification_automation_events WHERE notification_id=? AND outcome='Sending' ORDER BY id DESC LIMIT 1", (nid,)).fetchone()
                if state:
                    item = {"key": fault_key, "fault_id": fault_id, "source": source}
                    delivery_outcome = "Delivered" if status == "Delivered" else "Failed"
                    _auto_event(con, "delivery:%s:%s" % (nid, status), state[0], item, contact_id,
                                prior[0] if prior else "", delivery_outcome, error or "verified_delivery_callback", nid)
                    con.execute("UPDATE notification_automation_state SET outcome=? WHERE incident_key=? AND contact_id=?",
                                (delivery_outcome, state[0], contact_id))
        con.commit()
        con.close()
    return dict(ok=True, updated=len(updates))


@app.get("/report/{fid}", response_class=HTMLResponse)
def fault_report(fid: str, recipient: str = "technician", lang: Optional[str] = None):
    """Print-ready A4 HTML report (use the browser's Save as PDF). Opening it advances the ticket to 'report generated'."""
    if recipient not in KB.recipients():
        raise HTTPException(422, "recipient must be one of %s" % KB.recipients())
    lg = _lang(lang)
    it = _find_fault(fid)
    ev = _fault_evidence(it)
    now = time.time()
    with _lock:
        con = db()
        t = RESOLVE.ticket_get(con, key=it["key"])
        con.close()
    if not t:
        t = fault_ticket(fid)
    with _lock:
        con = db()
        rid = RESOLVE.new_report_id(con)
        con.execute("INSERT INTO reports (id, ts, fault_id, fault_key, ticket_id, recipient, lang, snapshot) VALUES (?,?,?,?,?,?,?,?)",
                    (rid, now, fid, it["key"], t["id"], recipient, lg, _json.dumps(dict(evidence=ev, item=dict(node=it["node"], kind=it["kind"], loss_pct=it.get("loss_pct"))), default=str)))
        if t["stage"] in ("detected", "reopened"):
            RESOLVE.set_stage(con, t["id"], "report_generated", "report %s for %s" % (rid, recipient), report_id=rid)
        else:
            con.execute("UPDATE tickets SET report_id=? WHERE id=?", (rid, t["id"]))
        con.commit()
        t = RESOLVE.ticket_get(con, tid=t["id"])
        con.close()
    fault = dict(fault_id=fid, node=it["node"], location=_loc(it), kb=KB.id_for_kind(it["kind"]), card=it["card"])
    fault["draft"] = RESOLVE.draft(lg, recipient, _draft_ctx(it, lg, rid), None)
    return HTMLResponse(REPORT.build(lg, recipient, fault, ev, rid, now, t))


@app.get("/reports")
def list_reports():
    with _lock:
        con = db()
        out = RESOLVE.reports(con)
        con.close()
    return out


class StageReq(BaseModel):
    stage: str
    note: str = ""
    contact_id: Optional[int] = None


@app.post("/tickets/{tid}/stage")
def ticket_stage(tid: int, s: StageReq):
    """Manual status change with history. Syncs the maintenance-queue status. 'resolved' here is NOT 'verified'."""
    with _lock:
        con = db()
        t = RESOLVE.ticket_get(con, tid=tid)
        if not t:
            con.close()
            raise HTTPException(404, "unknown ticket")
        try:
            RESOLVE.set_stage(con, tid, s.stage, s.note, contact_id=s.contact_id, verified=0 if s.stage in ("reopened", "resolved") else None,
                              verify=False if s.stage in ("reopened", "inspection", "contacted") else None)
        except ValueError:
            con.close()
            raise HTTPException(422, "unknown stage")
        if t["fault_key"]:
            MAINT.set_status(con, t["fault_key"], RESOLVE.STAGE_TO_MAINT[s.stage], "ticket " + s.stage + (": " + s.note if s.note else ""))
        t = RESOLVE.ticket_get(con, tid=tid)
        con.close()
    return t


@app.get("/tickets/{tid}/history")
def ticket_history(tid: int):
    with _lock:
        con = db()
        h = RESOLVE.history(con, tid)
        con.close()
    return h


@app.get("/resolution/history")
def resolution_history(limit: int = 60):
    with _lock:
        con = db()
        h = RESOLVE.history(con, None, limit)
        con.close()
    return h


def _live_state_now(now):
    """Committed live state and the 2 s average current. Deliberately takes NO lock: callers already hold the global lock."""
    snap = _tracker.snapshot()
    try:
        rows = list(_telemetry.get(NODE, ()))
    except RuntimeError:                      # the deque changed while it was being copied: take the copy again
        rows = list(_telemetry.get(NODE, ()))
    cfg = livemode.load_cfg()
    avg, _ = livemode.window_avg(rows, now, cfg["avg_s"]) if rows and now - rows[-1]["ts"] <= TWIN.OFFLINE_S else (None, 0)
    return snap["committed"], avg


def _verify_decide(t, now):
    v = t["verify"]
    state, avg = _live_state_now(now)
    return RESOLVE.verify_decision(v, now, state, _live_info.get("green_since"), avg)


def _verify_finish(con, t, status, info, now):
    if status == "verified":
        RESOLVE.set_stage(con, t["id"], "resolved", "Verified by measurement: 2 s average current %.2f mA (was %.2f mA), normal (green) for %d s" % (info["after_ma"] or 0, info["before_ma"] or 0, info["green_s"]),
                          verified=1, verify=dict(t["verify"], status="verified", **info))
        if t["fault_key"]:
            MAINT.set_status(con, t["fault_key"], "resolved", "verified by measurement")
    elif status == "not_verified" and (t["verify"] or {}).get("status") != "not_verified":
        RESOLVE.set_stage(con, t["id"], "awaiting_verification", "Not verified: the output did not stay normal (green) for %d s within %d s. Further inspection is recommended." % (info["green_s"], info["window_s"]),
                          verify=dict(t["verify"], status="not_verified", **info))


def _verify_tick(avg, now):
    """Called by the watcher: finish live verifications as soon as the current has stayed in the normal (green) state long enough."""
    try:
        with _lock:
            con = db()
            ids = [r[0] for r in con.execute("SELECT id FROM tickets WHERE stage='awaiting_verification' AND verify_json LIKE '%\"mode\": \"live\"%' AND verify_json NOT LIKE '%not_verified%'")]
            for tid in ids:
                t = RESOLVE.ticket_get(con, tid=tid)
                if t and t["verify"] and t["verify"].get("status") in (None, "waiting"):
                    st, info = _verify_decide(t, now)
                    if st != "waiting":
                        _verify_finish(con, t, st, info, now)
            con.close()
    except Exception:
        pass


@app.post("/tickets/{tid}/verify")
def start_verify(tid: int):
    """Live SN-001: compare the 2 s average current before and after the fix; 'Verified by measurement' needs green for 10 s.
    Simulated faults: re-measure on a healthy simulated node, labelled SIMULATED."""
    now = time.time()
    cfg = livemode.load_cfg()
    with _lock:
        con = db()
        t = RESOLVE.ticket_get(con, tid=tid)
        if not t:
            con.close()
            raise HTTPException(404, "unknown ticket")
        if t["fault_key"] == LIVE_KEY:
            if cfg["mode"] != "simple":
                con.close()
                raise HTTPException(409, "live verification needs the simple live mode")
            _, avg = _live_state_now(now)
            snap = con.execute("SELECT snapshot FROM tickets WHERE id=?", (tid,)).fetchone()[0]
            before = (_json.loads(snap) if snap else {}).get("avg_ma")              # the 2 s average recorded when the fault was ticketed
            v = dict(mode="live", started=now, before_ma=before if before is not None else (_live_info.get("avg") if _live_info.get("state") else avg),
                     green_s=cfg.get("verify_green_s", 10), window_s=cfg.get("verify_window_s", 120), status="waiting")
            RESOLVE.set_stage(con, tid, "awaiting_verification", "verification started: waiting for the output to stay normal (green) for %d s" % v["green_s"], verify=v)
            if t["fault_key"]:
                MAINT.set_status(con, t["fault_key"], "inspection", "awaiting verification")
            out = dict(mode="live", status="waiting")
        else:
            rng = np.random.default_rng(int(now) % 100000)
            s_ = S.make_scenario("healthy", rng)
            res = engine.diagnose({**S.simulate(s_, rng), "node_id": t["site"], "source": "sim", "seq": 0, "fw": "verify-sim"}, kwp=C.DEFAULT_KWP, yld=C.DEFAULT_YIELD, tariff=C.DEFAULT_TARIFF)
            ok = res["loss_pct"] < 5.0
            v = dict(mode="sim", status="verified_sim" if ok else "not_verified", after_loss_pct=res["loss_pct"])
            if ok:
                RESOLVE.set_stage(con, tid, "resolved", "Verified in SIMULATION: simulated re-measurement shows %.1f%% loss (SIMULATED, not a real measurement)" % res["loss_pct"], verified=2, verify=v)
                if t["fault_key"]:
                    MAINT.set_status(con, t["fault_key"], "resolved", "verified in simulation")
            else:
                RESOLVE.set_stage(con, tid, "awaiting_verification", "Not verified in simulation (%.1f%% loss). Further inspection is recommended." % res["loss_pct"], verify=v)
            out = v
        con.close()
    return out


@app.get("/tickets/{tid}/verify")
def verify_status(tid: int):
    now = time.time()
    with _lock:
        con = db()
        t = RESOLVE.ticket_get(con, tid=tid)
        con.close()
    if not t or not t["verify"]:
        return dict(status="none")
    v = t["verify"]
    if v.get("mode") == "live" and v.get("status") in (None, "waiting"):
        st, info = _verify_decide(t, now)
        return dict(mode="live", status=st, **info)
    return v


# Simulated fleet: approximate coordinates of Bengaluru localities (for the schematic site map only).
LOCALITIES = [("Jayanagar", 12.925, 77.594), ("Koramangala", 12.935, 77.624), ("Whitefield", 12.970, 77.750),
              ("Indiranagar", 12.972, 77.641), ("HSR Layout", 12.912, 77.645), ("Malleshwaram", 13.003, 77.570),
              ("Rajajinagar", 12.991, 77.553), ("Banashankari", 12.925, 77.547), ("Yelahanka", 13.101, 77.596),
              ("Hebbal", 13.036, 77.597), ("BTM Layout", 12.917, 77.610), ("Basavanagudi", 12.941, 77.575),
              ("JP Nagar", 12.907, 77.586), ("Electronic City", 12.845, 77.660), ("Marathahalli", 12.957, 77.701),
              ("Vijayanagar", 12.972, 77.535), ("RR Nagar", 12.927, 77.519), ("Bellandur", 12.926, 77.676),
              ("Kengeri", 12.914, 77.483), ("Sahakara Nagar", 13.062, 77.587), ("Frazer Town", 12.998, 77.613),
              ("Banaswadi", 13.014, 77.652), ("Ulsoor", 12.982, 77.620), ("Domlur", 12.961, 77.638)]
BENCH_SITE = ("Test bench, Dr. AIT", 12.964, 77.506)


def _row(site, locality, lat, lon, kwp, source, res, minutes_ago, ticket, **extra):
    return dict(site=site, locality=locality, lat=lat, lon=lon, kwp=kwp, source=source, label=res["label"],
                headline=res["headline"], status=res["status"], confidence=res["confidence"],
                loss_pct=res["loss_pct"], inr_day=res["money"]["inr_day"], inr_year=res["money"]["inr_year"],
                location=res["location"], verdict=res["verdict"], minutes_ago=minutes_ago, ticket=ticket, **extra)


@functools.lru_cache(maxsize=8)
def _fleet(kwp_scale, yld, tariff):
    """24 SIMULATED sites. Returns {site: (row, payload, result)}."""
    rng = np.random.default_rng(47)
    weights = dict(healthy=0.6, soiling=0.18, partial_shade=0.1, series_resistance=0.08, bypass_short=0.04)
    out = {}
    for i, (loc, lat, lon) in enumerate(LOCALITIES):
        fault = rng.choice(list(weights), p=list(weights.values()))
        s = S.make_scenario(fault, rng, hard=bool(rng.random() < 0.6))  # mostly mild faults, like a real fleet
        s["g"] = rng.uniform(0.6, 1.0)
        kwp = float(np.round(rng.uniform(2, 6) * 2) / 2)
        payload = S.simulate(s, rng)
        site = f"SIM-{101 + i}"
        payload.update(node_id=site, source="sim", seq=0, fw="fleet-sim")
        res = engine.diagnose(payload, kwp=kwp, yld=yld, tariff=tariff)
        faulty = res["label"] != "healthy" or res["status"] != "ok"
        row = _row(site, loc, lat, lon, kwp, "sim", res, int(rng.integers(2, 180)),
                   ("Open" if faulty and rng.random() < 0.6 else ("Assigned" if faulty else "")))
        out[site] = (row, payload, res)
    return out


def _last_ticket(site):
    rows = _rows("SELECT id FROM tickets WHERE site = ? ORDER BY id DESC LIMIT 1", (site,))
    return f"T-{rows[0][0]:04d}" if rows else ""


@app.get("/fleet")
def fleet(yield_kwh_per_kwp_day: float = C.DEFAULT_YIELD, tariff: float = C.DEFAULT_TARIFF,
          kwp: float = C.DEFAULT_KWP):
    kwp_arg = kwp
    rows = []
    for row, _, _ in _fleet(1.0, yield_kwh_per_kwp_day, tariff).values():
        row = dict(row)
        row["ticket"] = _last_ticket(row["site"]) or row["ticket"]
        rows.append(row)
    if _telemetry.get("SN-001"):
        rows.append(_bench_row(1.0 * kwp_arg, yield_kwh_per_kwp_day, tariff))
    for node in (("SN-SIM-01",) if _telemetry.get("SN-001") else ("SN-001", "SN-SIM-01")):
        lat = latest(node)
        if lat:
            res = lat["result"]
            if "location" not in res:      # sweep stored by an older version of the engine
                continue
            rows.append(_row(node, BENCH_SITE[0], BENCH_SITE[1], BENCH_SITE[2] + (0.012 if node == "SN-SIM-01" else 0),
                             res["assumptions"]["kwp"], lat["source"], res, int((time.time() - lat["ts"]) / 60),
                             _last_ticket(node), live=True, sweep_id=lat["id"]))
    rows.sort(key=lambda r: (not r.get("bench"), -r["inr_day"]))
    dist = {}
    for r in rows:
        dist[r["label"]] = dist.get(r["label"], 0) + 1
    return dict(rows=rows, total=len(rows), healthy=dist.get("healthy", 0),
                attention=len(rows) - dist.get("healthy", 0) - dist.get("no_baseline", 0),
                inr_day_at_risk=round(sum(r["inr_day"] for r in rows), 1), distribution=dist)


@app.get("/fleet/site/{site}")
def fleet_site(site: str, yield_kwh_per_kwp_day: float = C.DEFAULT_YIELD, tariff: float = C.DEFAULT_TARIFF):
    """Full sweep and diagnosis of one SIMULATED fleet site (for the drill-down)."""
    hit = _fleet(1.0, yield_kwh_per_kwp_day, tariff).get(site)
    if not hit:
        raise HTTPException(404, "unknown site")
    row, payload, res = hit
    return dict(site=site, locality=row["locality"], source="sim", payload=payload, result=res,
                ts=time.time() - row["minutes_ago"] * 60)


class TicketReq(BaseModel):
    site: str
    label: str = ""
    sweep_id: Optional[int] = None


@app.post("/tickets")
def create_ticket(t: TicketReq):
    with _lock:
        con = db()
        cur = con.execute("INSERT INTO tickets (ts, site, label, sweep_id, status) VALUES (?,?,?,?,?)",
                          (time.time(), t.site, t.label, t.sweep_id, "open"))
        con.commit()
        tid = cur.lastrowid
        con.close()
    return dict(id=f"T-{tid:04d}", site=t.site, status="open")
