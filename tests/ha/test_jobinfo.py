"""Job details: the playing file and its tool names at job start, the wanted tool at a tool change."""
import asyncio
import time
from unittest.mock import patch

import pytest

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import jobinfo as JI

from test_controls import FakeMachine, beacons, frame, setup

HEAD = [b"(PCB-MILL-LG12 left)\r\n(Machine)\r\n", b"(T1: V-bit 10 deg x 0.1 mm)\r\n(T2: V-bit 30 deg x 0.1 mm)\r\n",
        b"T1M6\r\n"]


class _Tap:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    async def read(self, n):
        chunk = await self.reader.read(n)
        if b"progress" in chunk:
            self.writer.write(frame(0x90, b"file: /sd/gcodes/lg12-left.cnc, 12 % complete, elapsed time: 00:01:00\r\n"))
        if b"cat /sd/gcodes/lg12-left.cnc 80" in chunk:
            for part in HEAD:
                self.writer.write(frame(0x90, part))
        return chunk


class InfoMachine(FakeMachine):
    async def handle(self, reader, writer):
        await super().handle(_Tap(reader, writer), writer)


@pytest.fixture
async def machine(socket_enabled):
    m = InfoMachine()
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


async def test_job_file_tools_and_wanted_tool(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(JI, "TOOL_READ_DELAY_S", 0):
        entry, hub = await setup(hass, machine)
        hub.monitor.on_state = lambda state: None        # this fake has no SD listing (test_monitor.py)
        t = beacons(hub, "Idle", 2, time.time())
        machine.state = "Run"
        t = beacons(hub, "Run", 40, t)          # job started
        assert await wait_for(lambda: hub.jobinfo.file)
        await hass.async_block_till_done()
        st = hass.states.get("sensor.makera_z1p_job_file")
        assert st.state == "lg12-left.cnc"
        assert machine.sent()[:1] == ["progress"]

        machine.state = "Tool"
        beacons(hub, "Tool", 1, t)
        assert await wait_for(lambda: hub.jobinfo.wanted == 2)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.makera_z1p_tool_wanted").state == "T2"
        hub.jobinfo.tools = {2: "V-bit 30 deg x 0.1 mm"}          # names, once known, are shown
        hub.notify()
        await hass.async_block_till_done()
        assert hass.states.get("sensor.makera_z1p_tool_wanted").state == "T2: V-bit 30 deg x 0.1 mm"
        assert set(machine.sent()) <= {"progress", "?"}


async def test_no_job_info_without_controls(hass, machine):
    entry, hub = await setup(hass, machine, controls=False)
    assert hub.jobinfo is None and hass.states.get("sensor.makera_z1p_job_file") is None


def test_cat_only_gcode_files():
    for bad in ["/sd/config.txt", "/sd/gcodes/../config.txt", "/sd/gcodes/a b.nc", "x.nc"]:
        with pytest.raises(ValueError):
            CL.cat_frame(bad)
