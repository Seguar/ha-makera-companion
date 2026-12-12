#!/usr/bin/env python3
"""Passive watcher: listens to the Makera UDP beacon and prints state changes and the job events
the integration would fire. Sends nothing. Safe while a job runs.

  python3 tools/watch.py [--name Makera_Z1P_xxxxxx] [--start-s 30] [--end-s 180] [--offline-s 60]
"""
import argparse, os, select, socket, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _load import load

P, J = load("protocol"), load("jobs")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default="")
    ap.add_argument("--start-s", type=float, default=30)
    ap.add_argument("--end-s", type=float, default=180)
    ap.add_argument("--offline-s", type=float, default=60)
    ap.add_argument("--for", dest="duration", type=float, default=0, help="stop after N seconds (0 = forever)")
    a = ap.parse_args()
    t = J.Tracker(start_s=a.start_s, end_s=a.end_s, offline_s=a.offline_s)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.bind(("", P.UDP_PORT))
    name, t0 = a.name, time.time()
    say = lambda m: print(time.strftime("%H:%M:%S"), m, flush=True)
    say(f"listening on UDP {P.UDP_PORT}")
    while not a.duration or time.time() - t0 < a.duration:
        r, _, _ = select.select([s], [], [], 1.0)
        now = time.time()
        ev = []
        if r:
            data, addr = s.recvfrom(512)
            b = P.parse_beacon(data)
            if b and b.ip == addr[0] and (not name or b.name == name):
                if not name:
                    name = b.name
                    say(f"following {b.name} at {b.ip}:{b.port}")
                prev = t.state
                ev += t.beacon(b.state, now)
                if t.state != prev:
                    say(f"state {prev} -> {t.state}")
        prev = t.state
        ev += t.tick(now)
        if t.state != prev:
            say(f"state {prev} -> {t.state} (no beacon for {a.offline_s:.0f} s)")
        for e, d in ev:
            say(f"EVENT {e} {d}")
    say(f"run hours this session {t.run_seconds/3600:.3f}, job active {t.job_active}")


if __name__ == "__main__":
    main()
