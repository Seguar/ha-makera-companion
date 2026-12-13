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


class _Hub:
    """Just what JobInfo reads: a Tier 2 status, the tracker's state and job flag."""
    def __init__(self, status=None, state="Idle", job=False):
        from types import SimpleNamespace
        self.status = status or {}
        self.tier2 = SimpleNamespace(fresh=lambda: bool(self.status))
        self.tracker = SimpleNamespace(state=state, job_active=job)
        self.monitor = None

    def notify(self):
        pass

    def save_soon(self):
        pass


def _info(status, state="Run", job=True, leveling="5x9", at_start=3):
    hub = _Hub(status, state, job)
    ji = JI.JobInfo(hub)
    ji.file = "/sd/gcodes/board.cnc"
    ji.set_tools("board.cnc", {3: "V-bit 30 deg", 1: "flat 0.8"}, [(5, 3), (40, 3), (90, 1)])
    ji.set_start(leveling, at_start)
    return hub, ji


def test_current_tool_and_plan():
    hub, ji = _info({"tool": 0, "tool_offset": -5.123, "target_tool": 0, "played_lines": 2})
    assert ji.current()[0] == "T0: wired Z probe (measured -5.123)"
    text, info = ji.plan()
    assert text == "> T0: wired Z probe (leveling 5x9) -> T3: V-bit 30 deg (cut) -> T1: flat 0.8 (cut)"
    assert [s["status"] for s in info["steps"]] == ["current", "next", "next"]
    assert info["next"] == "T3: V-bit 30 deg" and info["warning"] is None

    hub.status = {"tool": 0, "tool_offset": -5.123, "target_tool": 3, "played_lines": 5}
    assert ji.current()[0] == "Changing T0: wired Z probe -> T3: V-bit 30 deg: measuring on the tool sensor"
    hub.tracker.state, ji.wanted = "Tool", 3
    assert ji.current()[0] == "Changing T0: wired Z probe -> T3: V-bit 30 deg: fit it and confirm"
    assert ji.current()[1]["changing"] is True

    hub.tracker.state = "Run"
    hub.status = {"tool": 3, "tool_offset": -9.989, "target_tool": 3, "played_lines": 60}
    text, info = ji.plan()
    assert text.startswith("T0: wired Z probe (leveling 5x9) -> > T3: V-bit 30 deg (cut)")
    assert info["step"] == 1 and info["next"] == "T1: flat 0.8"

    hub.status = {"tool": -1, "tool_offset": 0.0, "target_tool": -1}
    assert ji.current()[0] == "none / not measured"
    hub.status = {}
    assert ji.current()[0] == "unknown (needs Tier 2 status)"
    hub.tracker.job_active = False
    assert ji.plan()[1]["step"] is None                      # outside a job: no current step


def test_same_tool_warning():
    hub, ji = _info({"tool": 3, "tool_offset": -9.9, "target_tool": 3}, leveling=None, at_start=3)
    text, info = ji.plan()
    assert text.startswith("> T3: V-bit 30 deg (cut)")
    assert info["warning"] == "T3 is already active: NO prompt, NO measurement - is the right tool in?"
    ji.set_start(None, 2)                                    # another tool was in: it will ask
    assert ji.plan()[1]["warning"] is None
    ji.set_start("5x9", 3)                                   # leveling probes first, then asks
    assert ji.plan()[1]["warning"] is None
    ji.on_event("finished")
    assert ji.leveling is None and ji.tool_at_start is None
