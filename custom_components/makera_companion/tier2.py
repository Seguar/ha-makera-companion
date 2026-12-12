"""Tier 2: read-only status over TCP. Off unless the user switches it on in the options.

Sends exactly one thing, protocol.STATUS_QUERY (the '?' frame), and only while the beacon is
fresh. Whether the machine tolerates a second client next to Makera Studio was not known when
this was written; see docs/PROTOCOL.md and the README before enabling it.
"""
import asyncio
import logging
import time

from .protocol import PTYPE_STATUS_RES, STATUS_QUERY, FrameReader, parse_status

_LOGGER = logging.getLogger(__name__)

CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 3.0
BACKOFF_S = 600.0
FRESH_BEACON_S = 10.0


async def query_status(ip: str, port: int, allowed=lambda: True):
    """Open a connection, send the '?' frame once, return (parsed dict, raw line). Closes always.
    `allowed` is checked before connecting and again before writing."""
    if not allowed():
        return None, None
    reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), CONNECT_TIMEOUT)
    try:
        if not allowed():
            return None, None
        writer.write(STATUS_QUERY)
        await writer.drain()
        frames = FrameReader()
        deadline = time.monotonic() + READ_TIMEOUT
        while (left := deadline - time.monotonic()) > 0:
            chunk = await asyncio.wait_for(reader.read(1024), left)
            if not chunk:
                break
            for ptype, data in frames.feed(chunk):
                if ptype != PTYPE_STATUS_RES:
                    continue
                for line in data.decode("ascii", "replace").splitlines():
                    parsed = parse_status(line)
                    if parsed:
                        return parsed, line
        return None, None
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
        while True:
            t = self.hub.tracker
            await asyncio.sleep(self.interval_job_s if t.job_active else self.interval_idle_s)
            ip, port = self.hub.ip, self.hub.port
            if not ip or not self.hub.tier2_allowed() or time.time() - t.last_seen > FRESH_BEACON_S:
                continue
            try:
                async with self.hub.net_lock:
                    parsed, _line = await query_status(ip, port, self.hub.tier2_allowed)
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
                self.hub.set_status(parsed)
                continue
            self.failures += 1
            if self.failures >= 2:
                _LOGGER.warning("Tier 2 status failed twice; backing off for %d min", BACKOFF_S // 60)
                self.hub.set_status(None)
                await asyncio.sleep(BACKOFF_S)
                self.failures = 0
