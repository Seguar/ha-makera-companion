"""Tier 2: read-only status over TCP. Off unless the user switches it on in the options.

Sends exactly one thing, the status query: protocol.STATUS_QUERY (the '?' frame) to a Z1, and only
while the beacon is fresh. A Carvera Air (experimental) speaks frames on new firmware and plain
text on older or community firmware: the first poll sends the plain '?' (a framed firmware skips
it) and only if no status line comes back, the '?' frame; this order never puts frame bytes into a
v1.0.3 firmware's text buffer. The wire that answered is kept, so later polls send only that one,
and a plain reply to a frame switches the kept wire to plain. Whether the machine tolerates a second client next to Makera Studio was not known when
this was written; see docs/PROTOCOL.md and the README before enabling it.
"""
import asyncio
import logging
import time

from .protocol import PTYPE_STATUS_RES, STATUS_QUERY, STATUS_QUERY_PLAIN, FrameReader, parse_status

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 3.0
BACKOFF_S = 600.0
AIR_BACKOFF_S = 60.0
FIRST_AIR_S = 3.0        # the Air's state comes only from here: retry sooner
FRESH_BEACON_S = 10.0
PROBE_S = 3.0               # Air, wire unknown: wait this long for a plain reply before the frame
WIRES = ("framed", "plain")
MAX_PLAIN = 4096


async def _read_status(reader, wire, seconds):
    """Read until a status line arrives, the peer closes or time runs out. Returns
    (parsed, line, wire it came on). After a frame, a plain line counts too: v1.0.3 firmware
    answers the '?' inside a frame with plain text."""
    frames, text = FrameReader(), bytearray()
    deadline = time.monotonic() + seconds
    while (left := deadline - time.monotonic()) > 0:
        try:
            chunk = await asyncio.wait_for(reader.read(1024), left)
        except asyncio.TimeoutError:
            break
        if not chunk:
            break
        found = []
        if wire == "framed":
            found += [("framed", line) for ptype, data in frames.feed(chunk) if ptype == PTYPE_STATUS_RES
                      for line in data.decode("ascii", "replace").splitlines()]
        text += chunk
        *done, rest = text.split(b"\n")
        text = bytearray(rest[-MAX_PLAIN:])
        found += [("plain", line.decode("ascii", "replace").strip("\r")) for line in done]
        for w, line in found:
            parsed = parse_status(line)
            if parsed:
                return parsed, line, w
    return None, None, None


async def query_status(ip: str, port: int, allowed=lambda: True, wire="framed"):
    """Open a connection, send the status query once, return (parsed dict, raw line, wire).
    wire is 'framed', 'plain' or None (unknown: plain first, then framed). Closes always.
    `allowed` is checked before connecting and again before every write."""
    if not allowed():
        return None, None, wire
    reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), CONNECT_TIMEOUT)
    try:
        for w in ([wire] if wire in WIRES else ["plain", "framed"]):
            if not allowed():
                return None, None, wire
            writer.write(STATUS_QUERY if w == "framed" else STATUS_QUERY_PLAIN)
            await writer.drain()
            parsed, line, got = await _read_status(reader, w, READ_TIMEOUT if wire in WIRES else PROBE_S)
            if parsed:
                return parsed, line, got
        return None, None, wire
    finally:
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), 2)
        except Exception:  # noqa: BLE001 - closing is best effort
            pass


class Tier2Poller:
    def __init__(self, hub, interval_job_s, interval_idle_s):
        self.hub = hub
        self.interval_job_s = interval_job_s
        self.interval_idle_s = interval_idle_s
        self.task = None
        self.failures = 0
        self.last_ok = 0.0

    def start(self):
        self.task = self.hub.hass.async_create_background_task(self._run(), "makera_companion tier2")

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def fresh(self):
        return self.last_ok and time.time() - self.last_ok < 3 * max(self.interval_job_s, self.interval_idle_s)

    async def _run(self):
        first = True
        while True:
            t = self.hub.tracker
            # The Air's state comes only from this poll: ask soon after start (once a beacon came).
            wait = FIRST_AIR_S if first and self.hub.air else None
            first = False
            await asyncio.sleep(wait or (self.interval_job_s if t.job_active else self.interval_idle_s))
            ip, port = self.hub.ip, self.hub.port
            if not ip or not self.hub.tier2_allowed() or time.time() - self.hub.last_beacon > FRESH_BEACON_S:
                continue
            try:
                async with self.hub.net_lock:
                    parsed, _line, wire = await query_status(ip, port, self.hub.tier2_allowed, self.hub.wire)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - a bad reply is a failed poll, never a dead poller
                parsed = None
                _LOGGER.debug("status query failed: %s", err)
            if not self.hub.tier2_allowed():
                continue
            if parsed:
                self.failures = 0
                self.last_ok = time.time()
                self.hub.set_wire(wire)
                self.hub.set_status(parsed)
                continue
            self.failures += 1
            if self.failures >= 2:
                # In a job the tool and Z readings matter: ask again after a minute, not ten.
                backoff = AIR_BACKOFF_S if self.hub.air or t.job_active else BACKOFF_S
                if self.hub.air:
                    self.hub.set_wire(None)      # e.g. a firmware update: find the wire again
                _LOGGER.warning("Tier 2 status failed twice; backing off for %d s", backoff)
                self.hub.set_status(None)
                await asyncio.sleep(backoff)
                self.failures = 0
