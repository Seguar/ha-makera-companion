"""Agent job steps (services, manual option): upload to SD, work origin, start with Studio's
Z probe + leveling line, confirm a manual tool change. A fake machine plays the Wi-Fi module's
side of the upload (asks B2, then B3 1..N, then B4)."""
import asyncio
import hashlib
import time
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import jobplan as J
from custom_components.makera_companion import protocol as P

from test_controls import FakeMachine, beacons, frame
from test_manual import setup

GCODE = "G21 G90\nG0 X0 Y0 Z5\nG1 Z-0.1 F100\nG1 X10 Y20\nG2 X110 Y170 I50 J75\nG0 X200 Y200\nM30\n"


AREA = (-30.1388, 0.0, 110.0, 185.1388)          # GCODE's cutting area, the arc's swing included
LEVEL = "buffer M495 X-30.1388Y0O0F0A140.1388B185.1388I5J9H5"
STAMP = "20261214120000"


class UploadMachine(FakeMachine):
    def __init__(self):
        super().__init__()
        self.files, self.functions = {}, 1
        self.stamps = {}                          # path -> the time the SD card lists, if not STAMP
        self.lines = []                           # A2 console lines
        self.playing, self.abort_works = True, True
        self.pos = ""                             # '|MPos:..|WPos:..' for the motion guard tests
        self.tool = "2,-9.989,2"                  # T: active, offset, target
        self.spindle = "0,0"                      # S: measured, commanded rpm

    async def handle(self, reader, writer):
        r, up = P.FrameReader(), None
        r.max_len = 0xFFFF
        try:
            while chunk := await reader.read(65536):
                for t, d in r.feed(chunk):
                    self.received.append((t, d))
                    if (t, d) == (0xA1, b"?"):
                        line = (f"<{self.state}|F:0.0,0.0,100.0|S:{self.spindle},100.0,1,38.0,25.0,0,1,0,0"
                                f"{self.pos}|T:{self.tool}|C:4,{self.functions},0,1>\n")
                        writer.write(frame(0x81, line.encode()))
                    elif t == 0xA2:
                        if not d.startswith(b"ls "):          # a listing changes nothing: kept out of lines
                            self.lines.append(d.decode())
                        if d == b"abort" and self.abort_works:
                            self.playing = False
                        elif d == b"progress":
                            text = (b"Not currently playing\r\n" if not self.playing else
                                    b"file: /sd/gcodes/board.cnc, 40 % complete, elapsed time: 00:01:00")
                            writer.write(frame(0x90, text))
                        elif d == b"ls -s /sd/gcodes":
                            for path, data in self.files.items():
                                line = f"{path.rsplit('/', 1)[1]} {len(data)} {self.stamps.get(path, STAMP)}"
                                writer.write(frame(0x83, line.encode()))
                            writer.write(frame(0x84, b"Load directory finished."))
                    elif t == 0xB0:
                        up = {"path": d.decode().split(" ", 1)[1], "blocks": {}}
                    elif t == 0xB1:
                        up["md5"] = d.decode()
                        writer.write(frame(0xB2, b""))
                    elif t == 0xB2:
                        up["n"], up["size"] = int.from_bytes(d[:4], "big"), int.from_bytes(d[4:6], "big")
                        writer.write(frame(0xB3, (1).to_bytes(4, "big")))
                    elif t == 0xB3:
                        k = int.from_bytes(d[:4], "big")
                        up["blocks"][k] = d[4:]
                        if k < up["n"]:
                            writer.write(frame(0xB3, (k + 1).to_bytes(4, "big")))
                        else:
                            data = b"".join(up["blocks"][i] for i in range(1, up["n"] + 1))
                            if hashlib.md5(data).hexdigest() == up["md5"]:
                                self.files[up["path"]] = data
                                writer.write(frame(0xB4, b""))
                            else:
                                writer.write(frame(0xB5, b""))
                    await writer.drain()
        except ConnectionResetError:
            pass
        writer.close()

    def sent(self):                               # a listing changes nothing: not a command
        return [c for c in super().sent() if not c.startswith("ls ")]


@pytest.fixture
async def machine(socket_enabled):
    m = UploadMachine()
    server = await asyncio.start_server(m.handle, "127.0.0.1", 0)
    m.port = server.sockets[0].getsockname()[1]
    async with server:
        yield m


def test_plan_matches_studio():
    assert J.m495_line((10, 20, 110, 170)) == "buffer M495 X10Y20O0F0A100B150I5J5H5\n"
    # G0 to 200,200 is not a cut; the arc swings out to X -30.1 and Y 185.1 on its way (0.4.5:
    # the area is where the tool cuts, not only where its moves end)
    assert J.bounds(GCODE) == AREA
    assert J.m495_line((2.5, 2.5, 97.0, 147.0)) == "buffer M495 X2.5Y2.5O0F0A94.5B144.5I5J5H5\n"
    assert J.m495_line((0, 0, 20, 300)) == "buffer M495 X0Y0O0F0A20B300I3J15H5\n"
    assert J.m495_line((0, 0, 20, 30), 4, 6, 2.5) == "buffer M495 X0Y0O0F0A20B30I4J6H2.5\n"
    assert J.origin_line() == "G10L20P0 X0.0000 Y0.0000"
    assert J.bounds("G0X0Y0\nG1X10Y5\nG28X0Y0\nG0X1Y1\nG1X2Y2\nG10L20P0X50Y50\nG92X99Y99") == (0, 0, 10, 5)
    # 0.4.4 found "no cutting moves" in a drill file and in a file of full circles
    assert J.bounds("G0 X10 Y10\nG1 Z-1.8 F100\nG0 Z5\nG0 X20 Y15\nG1 Z-1.8\nG0 Z5\nG0 X90 Y90") == (10, 10, 20, 15)
    assert J.bounds("G0 X10 Y0\nG1 Z-0.1\nG2 X10 Y0 I-10 J0") == (-10, -10, 10, 10)
    # a feed move up, away from the work, is not a cut
    assert J.bounds("G0 X10 Y10\nG1 Z-1\nG1 X20 Y20\nG0 Z5\nG0 X200 Y200\nG1 Z10 F500") == (10, 10, 20, 20)
    assert J.bounds("G0 X10 Y0\nG1 Z-0.1\nG3 X0 Y10 I-10 J0") == (0, 0, 10, 10)          # a quarter
    assert J.bounds("G0 X10 Y0\nG1 Z-0.1\nG2 X0 Y10 I-10 J0") == (-10, -10, 10, 10)      # the long way round
    assert J.m495_line((0.00001, 0, 20, 30)) == "buffer M495 X0Y0O0F0A20B30I3J3H5\n"      # never an exponent
    for bad in ("G91\nG1X1Y1", "G20\nG1X1Y1", "G0X1Y1\nM30", "G1X0Y0\nG1X5000Y1"):
        with pytest.raises(J.PlanError):
            J.bounds(bad)
    for args in [((0, 0, 10, 10), 1), ((0, 0, 10, 10), 16), ((0, 0, 10, 10), None, None, 30)]:
        with pytest.raises(J.PlanError):
            J.m495_line(*args)


async def _idle(hass, machine, tmp_path):
    hass.config.allowlist_external_dirs = {str(tmp_path)}
    entry, hub = await setup(hass, machine)
    beacons(hub, "Idle", 2, time.time())
    await hass.async_block_till_done()
    return entry, hub


async def call(hass, service, **data):
    return await hass.services.async_call("makera_companion", service, data, blocking=True,
                                          return_response=service in ("upload_file", "start_job", "check_job"))


@pytest.mark.parametrize("size", [len(GCODE), 3 * CL.UPLOAD_BLOCK + 17])
async def test_upload_and_start_with_leveling(hass, machine, tmp_path, size):
    data = (GCODE + ";" * size)[:max(size, len(GCODE))].encode()
    (tmp_path / "board.cnc").write_bytes(data)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        res = await call(hass, "upload_file", path=str(tmp_path / "board.cnc"))
        assert {**res, "area": list(res["area"])} == {"name": "board.cnc", "bytes": len(data),
                                                      "area": list(AREA), "tools": []}
        assert machine.files == {"/sd/gcodes/board.cnc": data}
        assert hub.manual.selected == "board.cnc"
        await call(hass, "set_work_origin", x=1.5)
        res = await call(hass, "start_job", name="board.cnc")
        assert res["leveling"] == LEVEL
        assert machine.lines == ["G10L20P0 X1.5000 Y0.0000", LEVEL + "\n",
                                 "play /sd/gcodes/board.cnc"]


async def test_refusals(hass, machine, tmp_path, operator):
    (tmp_path / "board.cnc").write_text(GCODE)
    (tmp_path / "air.nc").write_text("G0 X1 Y1\n")
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        for kw, msg in [({"path": "/etc/passwd"}, "allowed folder"),
                        ({"path": str(tmp_path / "board.cnc"), "name": "../x.cnc"}, "bad file name"),
                        ({"path": str(tmp_path / "board.cnc"), "name": "x.txt"}, "bad file name"),
                        ({"path": str(tmp_path / "air.nc")}, "no cutting moves")]:
            with pytest.raises(HomeAssistantError, match=msg):
                await call(hass, "upload_file", **kw)
        with pytest.raises(HomeAssistantError, match="upload the file"):
            await call(hass, "start_job", name="other.cnc")              # area unknown
        with pytest.raises(HomeAssistantError, match="not waiting"):
            await call(hass, "confirm_tool_change")
        assert machine.received == []
        with pytest.raises(HomeAssistantError, match="not on the machine's SD card"):
            await call(hass, "start_job", name="other.cnc", leveling=False)
        machine.files["/sd/gcodes/other.cnc"] = b"G1 X1\n"          # e.g. sent from Makera Studio
        with pytest.raises(HomeAssistantError, match="physical tool check"):
            await call(hass, "start_job", name="other.cnc", leveling=False)
        assert machine.lines == []
        await operator.verify("T2")
        await operator.call("makera_companion.start_job", name="other.cnc", leveling=False)
        assert machine.lines == ["play /sd/gcodes/other.cnc"]
        machine.lines.clear()
        t = time.time() + 1
        machine.state = "Run"
        beacons(hub, "Run", 40, t)
        await hass.async_block_till_done()
        for service, kw in [("upload_file", {"path": str(tmp_path / "board.cnc")}),
                            ("set_work_origin", {}), ("start_job", {"name": "board.cnc", "leveling": False})]:
            with pytest.raises(HomeAssistantError, match="only while the machine is idle"):
                await call(hass, service, **kw)
        assert machine.lines == []


async def test_confirm_tool_change(hass, machine, tmp_path, operator):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        machine.state = "Tool"
        beacons(hub, "Tool", 2, time.time() + 1)
        await hass.async_block_till_done()
        machine.functions = 5                                              # an ATC machine: refused
        with pytest.raises(HomeAssistantError, match="manual tool changer"):
            await call(hass, "confirm_tool_change")
        machine.functions = 1
        with pytest.raises(HomeAssistantError, match="physical tool check"):
            await call(hass, "confirm_tool_change")
        await operator.verify("T2")
        assert tool_lines(machine) == []
        await operator.call("makera_companion.confirm_tool_change")
        assert tool_lines(machine) == ["M490.2"]
        machine.state = "Idle"                                             # beacon still says Tool
        with pytest.raises(HomeAssistantError, match="not waiting"):
            await call(hass, "confirm_tool_change")
        assert tool_lines(machine) == ["M490.2"]


def tool_lines(m):          # during a job the hub also reads 'progress' and the grid ('M375.1')
    return [x for x in m.lines if x not in ("progress", "M375.1")]


async def test_services_need_manual(hass, machine, tmp_path):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup(hass, machine, manual=False)
        with pytest.raises(HomeAssistantError, match="Manual control"):
            await call(hass, "set_work_origin")


@pytest.mark.parametrize("case", ["manual", "still_playing", "atc"])
async def test_stop_in_tool_ends_the_wait(hass, machine, tmp_path, case):
    """Stop at a tool prompt: abort, then M490.2 only once the file is closed, manual changer only."""
    from custom_components.makera_companion import controls as CT
    machine.abort_works = case != "still_playing"
    machine.functions = 5 if case == "atc" else 1
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(CT, "ABORT_CHECK_S", 0.05):
        entry, hub = await _idle(hass, machine, tmp_path)
        machine.state = "Tool"
        beacons(hub, "Tool", 2, time.time() + 1)
        await hass.async_block_till_done()
        assert hub.tracker.job_active
        machine.lines.clear()
        await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_stop"}, blocking=True)
        sent = [x for x in machine.lines if x != "M375.1"]   # the job's own reads may come first
        sent = sent[sent.index("abort"):]
        if case == "manual":
            assert sent == ["abort", "progress", "M490.2"]
        else:
            assert "M490.2" not in sent
            assert sent.count("progress") == (5 if case == "still_playing" else 1)


async def test_cutting_area_survives_a_restart(hass, machine, tmp_path):
    """The area of an uploaded file is kept in the store ('cat' cannot read it back)."""
    from unittest.mock import AsyncMock
    (tmp_path / "board.cnc").write_text(GCODE)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        await call(hass, "upload_file", path=str(tmp_path / "board.cnc"))
        await asyncio.sleep(1.2)                               # the store is written 1 s later
        with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
             patch("custom_components.makera_companion.controls.Controls.start"):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        hub = entry.runtime_data
        assert hub.manual.plans == {"board.cnc": AREA}
        hub.manual.restore({"x.cnc": [0, 0, 5000, 1], "../y.cnc": [0, 0, 1, 1], "z.cnc": [5, 0, 1, 1], "w.cnc": "no"})
        assert list(hub.manual.plans) == ["board.cnc"]
        beacons(hub, "Idle", 2, time.time())
        await hass.async_block_till_done()
        machine.lines.clear()
        res = await call(hass, "start_job", name="board.cnc")
        assert res["leveling"] == LEVEL


async def test_upload_from_content(hass, machine, tmp_path):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        res = await call(hass, "upload_file", content=GCODE, name="agent.cnc")
        assert res["bytes"] == len(GCODE.encode()) and tuple(res["area"]) == AREA
        assert machine.files == {"/sd/gcodes/agent.cnc": GCODE.encode()}
        assert hub.monitor.tools == {} and hub.monitor.size is None    # kept, loaded when it plays
        assert await hass.async_add_executor_job(hub.monitor._read_cached, "agent.cnc") == GCODE.encode()
        with pytest.raises(HomeAssistantError, match="needs a file name"):
            await call(hass, "upload_file", content=GCODE)
        with pytest.raises(Exception):
            await call(hass, "upload_file", content=GCODE, name="x.cnc", path=str(tmp_path / "x.cnc"))


@pytest.mark.parametrize("playing", [False, True])
async def test_job_closes_when_no_file_plays(hass, machine, tmp_path, playing):
    from custom_components.makera_companion import jobinfo as JI
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(JI, "END_CHECK_S", 0.1), \
            patch.object(JI, "READ_TRIES", 1):
        entry, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.on_state = lambda state: None
        await hub.heightmap.stop()                   # its grid reads are tested elsewhere
        hub.heightmap.on_event = lambda etype: None
        machine.state = "Run"
        t = beacons(hub, "Run", 40, time.time())
        assert hub.tracker.job_active
        machine.playing = playing                   # M30 reached (or a pause that shows Idle)
        machine.state = "Idle"
        beacons(hub, "Idle", 1, t)
        for _ in range(60):
            await asyncio.sleep(0.05)
            hub._tick(None)
            if not hub.tracker.job_active:
                break
        assert hub.tracker.job_active is playing
        assert "progress" in machine.lines


SAME = "(T2: V-bit 30 deg)\n(T1: flat 0.8)\nG21 G90\nT2M6\nG0 X0 Y0 Z5\nG1 Z-0.1 F100\nG1 X10 Y20\nT1 M6\nG1 X30 Y20\nM30\n"


async def test_start_refused_when_the_first_tool_is_already_in(hass, machine, tmp_path, operator):
    """The fake machine has T2 in the spindle; the file's first change is T2M6: without leveling the
    machine would neither ask for the tool nor measure it, so start_job (and the SD start button)
    refuse unless force is set."""
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        res = await call(hass, "upload_file", content=SAME, name="same.cnc")
        assert res["tools"] == [{"tool": 2, "line": 4, "name": "V-bit 30 deg"},
                                {"tool": 1, "line": 8, "name": "flat 0.8"}]
        machine.lines.clear()
        with pytest.raises(HomeAssistantError, match="controller reports T2 already active"):
            await call(hass, "start_job", name="same.cnc", leveling=False)
        with pytest.raises(HomeAssistantError, match="controller reports T2 already active"):
            await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_sd_start"},
                                           blocking=True)
        assert machine.lines == [] and not hub.tracker.job_active
        with pytest.raises(HomeAssistantError, match="physical tool check"):
            await call(hass, "start_job", name="same.cnc", leveling=False, force=True)
        assert "V-bit 30 deg" in operator.check.attributes["label"]
        await operator.verify("T2")
        assert machine.lines == []
        await operator.call("makera_companion.start_job", name="same.cnc", leveling=False, force=True)
        assert machine.lines == ["play /sd/gcodes/same.cnc"]
        assert hub.jobinfo.tool_at_start == 2 and hub.jobinfo.leveling is None
        await _changes_known(hub)
        assert hub.jobinfo.plan()[1]["warning"].startswith("T2 is already active")


async def test_start_with_leveling_measures_the_first_tool(hass, machine, tmp_path):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        await call(hass, "upload_file", content=SAME, name="same.cnc")
        machine.lines.clear()
        res = await call(hass, "start_job", name="same.cnc")             # T0 first: T2 is asked for
        assert machine.lines[-1] == "play /sd/gcodes/same.cnc" and res["leveling"]
        assert hub.jobinfo.leveling == "3x3"                             # a 30 x 20 mm area
        await _changes_known(hub)
        text, info = hub.jobinfo.plan()
        assert text.endswith("T0: wired Z probe (leveling 3x3) -> T2: V-bit 30 deg (cut) -> T1: flat 0.8 (cut)")
        assert info["warning"] is None


async def _changes_known(hub):
    """The monitor reads the started file from its cache and hands its tool changes to JobInfo."""
    for _ in range(100):
        if hub.jobinfo.changes:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("tool changes never reached JobInfo")
