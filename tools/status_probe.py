#!/usr/bin/env python3
"""Supervised Tier 2 test (see docs/PROTOCOL.md). Opens ONE TCP connection to the machine,
sends the read-only '?' frame once, prints every frame that comes back, and closes.

Refuses to run unless the machine's own beacon says Idle, and unless --yes is given. Run it
only with someone at the machine, no job loaded, and Makera Studio in the state the test step
calls for.

  python3 tools/status_probe.py --yes [--name Makera_Z1P_xxxxxx]
"""
import argparse, os, select, socket, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _load import load

P = load("protocol")


def wait_beacon(name, seconds=5):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.bind(("", P.UDP_PORT))
    end = time.time() + seconds
    while time.time() < end:
        r, _, _ = select.select([s], [], [], 0.5)
        if r:
            data, addr = s.recvfrom(512)
            b = P.parse_beacon(data)
            if b and b.ip == addr[0] and (not name or b.name == name):
                return b
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--yes", action="store_true", help="I am at the machine, it is idle, no job is loaded")
    ap.add_argument("--name", default="")
    ap.add_argument("--timeout", type=float, default=3.0)
    a = ap.parse_args()
    b = wait_beacon(a.name)
    if not b:
        sys.exit("no beacon heard in 5 s; not connecting")
    print(f"beacon: {b.name} {b.ip}:{b.port} flag={b.flag} state={b.state}")
    if b.state != "Idle":
        sys.exit(f"machine is {b.state}, not Idle; not connecting")
    if not a.yes:
        sys.exit("add --yes once someone is at the machine and it is idle")
    frames = P.FrameReader()
    with socket.create_connection((b.ip, b.port), timeout=a.timeout) as c:
        c.sendall(P.STATUS_QUERY)
        print("sent", P.STATUS_QUERY.hex(" "))
        end = time.time() + a.timeout
        raw = bytearray()
        while time.time() < end:
            c.settimeout(max(end - time.time(), 0.05))
            try:
                chunk = c.recv(1024)
            except socket.timeout:
                break
            if not chunk:
                print("connection closed by the machine")
                break
            raw += chunk
            for t, data in frames.feed(chunk):
                text = data.decode("ascii", "replace")
                print(f"frame type 0x{t:02x}: {text!r}")
                for line in text.splitlines():
                    if P.parse_status(line):
                        print("parsed:", P.parse_status(line))
    print(f"{len(raw)} bytes received, {frames.bad} bad frames; first bytes: {bytes(raw[:32]).hex(' ')}")
    after = wait_beacon(b.name, 3)
    print("beacon after:", after and f"flag={after.flag} state={after.state}")


if __name__ == "__main__":
    main()
