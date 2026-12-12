"""Height map: read once at start-up, re-read during a job until the machine has a new grid,
then the image, the sensor and the job event 'height_map'."""
import asyncio
import os
import time
from unittest.mock import patch

import pytest
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import heightmap as HM

from test_controls import FakeMachine, beacons, frame, setup

OLD = open(os.path.join(os.path.dirname(__file__), "..", "data", "m375_1.txt")).read()
NEW = OLD.replace("-0.1141", " 0.0101").replace("-0.0910", " 0.0302").replace("-0.0871", " 0.0291")


class _Tap:
    def __init__(self, reader, writer, m):
        self.reader, self.writer, self.m = reader, writer, m

    async def read(self, n):
        chunk = await self.reader.read(n)
        if b"M375.1" in chunk:
            for line in self.m.grid.splitlines(keepends=True):
                self.writer.write(frame(0x90, line.encode()))
        return chunk


class GridMachine(FakeMachine):
    grid = OLD

    async def handle(self, reader, writer):
        await super().handle(_Tap(reader, writer, self), writer)


@pytest.fixture
async def machine(socket_enabled):
    m = GridMachine()
    server = await asyncio.start_server(m.handle, "127.0.0.1", 0)
    m.port = server.sockets[0].getsockname()[1]
    async with server:
        yield m


async def wait_for(cond, s=5.0):
    for _ in range(int(s / 0.05)):
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


async def test_height_map(hass, machine, tmp_path):
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "POLL_S", 0.1), \
         patch.object(HM, "START_DELAY_S", 0):
        entry, hub = await setup(hass, machine, heightmap=True)
        hub.heightmap.root = str(tmp_path)
        events = []
        async_dispatcher_connect(hass, hub.signal_event, callback(lambda et, a: events.append((et, a))))
        t = beacons(hub, "Idle", 2, time.time())
        hub.heightmap.start()
        assert await wait_for(lambda: hub.heightmap.info is not None)
        await hass.async_block_till_done()
        st = hass.states.get("sensor.makera_z1p_height_map_range")
        assert float(st.state) == pytest.approx(0.152, abs=1e-3)
        assert len(st.attributes["outliers"]) == 3
        assert hass.states.get("image.makera_z1p_height_map").state not in ("unavailable", "unknown")
        assert events == []                         # start-up read is not announced

        machine.grid = NEW                          # the job probes a new grid
        machine.state = "Run"
        beacons(hub, "Run", 40, t)
        assert await wait_for(lambda: any(e == "height_map" for e, _ in events))
        attrs = [a for e, a in events if e == "height_map"][0]
        assert attrs["outliers"] == 0 and os.path.exists(attrs["path"])
        assert "M375.1" in machine.sent()
