"""
sim/run_sim.py — S2a driver: prove the Simulator runs standalone.
Same foreground feel as engine.py, plus a stats heartbeat every 10s so you can
see the pollable surface the UI will use. Ctrl+C stops.
"""
import time
from simulator import Simulator

sim = Simulator(verbose=True)
sim.start()
print("Simulator started on a background thread. Ctrl+C to stop.\n")
try:
    while True:
        time.sleep(10)
        s = sim.get_stats()
        print(f"\n[stats] state={s['state']} up={s['uptime_s']}s events={s['events']} "
              f"posted={s['posted']} pending={s['pending_now']} declined={s['declined']} "
              f"expired={s['expired']} reversed={s['reversed']}  mix={dict(s['by_type'])}\n")
except KeyboardInterrupt:
    print("\nstopping...")
    sim.stop()
    print("stopped.")