"""
sim/api.py — S2b: FastAPI backend wrapping ONE Simulator instance.

The web layer owns no banking logic. It holds a single Simulator and exposes
HTTP handles onto its methods. FastAPI serves on the main thread; the sim loop
runs on its own background thread inside the Simulator. They meet only through
the Simulator's already-lock-guarded methods.

Run:  uvicorn api:app --host 0.0.0.0 --port 8090   (from the sim/ folder)
"""
import pathlib
from fastapi.responses import HTMLResponse
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Optional, Dict

from simulator import Simulator

app = FastAPI(title="CDC Ledger Simulator")
sim = Simulator(verbose=False)   # one instance, lives for the server's lifetime


# ---- request body shapes (validation for free) ----
class ConfigPatch(BaseModel):
    arrival_rate:  Optional[float] = None
    speed_factor:  Optional[float] = None
    expiry_rate:   Optional[float] = None
    sweep_every_s: Optional[float] = None
    fee_amount:    Optional[float] = None
    hot_fraction:  Optional[float] = None
    type_weights:  Optional[Dict[str, float]] = None


# ---- lifecycle ----
@app.post("/start")
def start():
    ok = sim.start()
    return {"ok": ok, "state": sim.state(),
            "msg": "started" if ok else "already running"}

@app.post("/stop")
def stop():
    sim.stop()
    return {"ok": True, "state": sim.state()}

@app.post("/pause")
def pause():
    sim.pause()
    return {"ok": True, "state": sim.state()}

@app.post("/resume")
def resume():
    sim.resume()
    return {"ok": True, "state": sim.state()}


# ---- read surfaces ----
@app.get("/stats")
def stats():
    return sim.get_stats()

@app.get("/recent")
def recent(n: int = 30):
    return {"lines": sim.get_recent(n)}

@app.get("/config")
def get_config():
    return sim.get_config()


# ---- live config change ----
@app.post("/config")
def set_config(patch: ConfigPatch):
    # drop the None fields so we only apply what was actually sent
    changes = {k: v for k, v in patch.model_dump().items() if v is not None}
    applied = sim.update_config(**changes)
    return {"applied": applied, "config": sim.get_config()}


@app.get("/")
def root():
    return JSONResponse({"service": "cdc-ledger-simulator",
                         "state": sim.state(),
                         "endpoints": ["/start", "/stop", "/pause", "/resume",
                                       "/stats", "/recent", "/config"]})

@app.get("/ui", response_class=HTMLResponse)
def ui():
    # read the panel fresh each request, so editing panel.html needs no restart
    return (pathlib.Path(__file__).parent / "panel.html").read_text(encoding="utf-8")