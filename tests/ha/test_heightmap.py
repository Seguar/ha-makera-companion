"""Height map: read once at start-up, re-read during a job while the machine fills a new grid
row by row, then the image, the sensor and one job event 'height_map'."""
import asyncio
import os
import re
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
# the first probed row only, as the firmware prints it mid-probing
ROW0 = "\n".join(l for l in NEW.splitlines() if not re.match(r"\s*(3\.8108|7\.6215|11\.4323|15\.2430)\|", l)) + "\n"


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


async def wait_for(cond, s=10.0):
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

        machine.grid = ROW0                         # the job starts probing: first row only
        machine.state = "Run"
        beacons(hub, "Run", 40, t)
        assert await wait_for(lambda: len(hub.heightmap.info["grid"]["y"]) == 1)
        await asyncio.sleep(0.3)
        assert not any(e == "height_map" for e, _ in events)     # partial grid: shown, not announced
        machine.grid = NEW                          # all rows probed
        assert await wait_for(lambda: len(hub.heightmap.info["grid"]["y"]) == 5)
        hub.heightmap.on_event("tool_change")       # the probe is put away
        assert await wait_for(lambda: any(e == "height_map" for e, _ in events))
        hm = [a for e, a in events if e == "height_map"]
        assert len(hm) == 1 and hm[0]["outliers"] == 0 and os.path.exists(hm[0]["path"])
        assert "M375.1" in machine.sent()


async def test_height_map_stable(hass, machine, tmp_path):
    """No tool change after probing: announced once the grid stops changing."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "POLL_S", 0.1), \
         patch.object(HM, "START_DELAY_S", 0), patch.object(HM, "STABLE_S", 0.5):
        entry, hub = await setup(hass, machine, heightmap=True)
        hub.heightmap.root = str(tmp_path)
        events = []
        async_dispatcher_connect(hass, hub.signal_event, callback(lambda et, a: events.append((et, a))))
        t = beacons(hub, "Idle", 2, time.time())
        hub.heightmap.start()
        assert await wait_for(lambda: hub.heightmap.info is not None)
        machine.grid = NEW
        machine.state = "Run"
        beacons(hub, "Run", 40, t)
        assert await wait_for(lambda: any(e == "height_map" for e, _ in events))
        await asyncio.sleep(0.5)
        assert len([1 for e, _ in events if e == "height_map"]) == 1


async def test_height_map_long_probing(hass, machine, tmp_path):
    """A grid still filling past POLL_FOR_S is followed to its end by the poll (LG19 2026-12-20:
    a 15 x 15 map, ~16 min, was stored with 13 of 15 rows when the 900 s ran out)."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "POLL_S", 0.1), \
         patch.object(HM, "START_DELAY_S", 0), patch.object(HM, "STABLE_S", 30.0), \
         patch.object(HM, "POLL_FOR_S", 6.0):
        entry, hub = await setup(hass, machine, heightmap=True)
        hub.heightmap.root = str(tmp_path)
        events = []
        async_dispatcher_connect(hass, hub.signal_event, callback(lambda et, a: events.append((et, a))))
        t = beacons(hub, "Idle", 2, time.time())
        hub.heightmap.start()
        assert await wait_for(lambda: hub.heightmap.info is not None)
        machine.grid = ROW0
        machine.state = "Run"
        t0 = time.time()
        beacons(hub, "Run", 40, t)
        # the first read waits ~3 s for the job-file read, so the first row is seen inside POLL_FOR_S
        assert await wait_for(lambda: len(hub.heightmap.info["grid"]["y"]) == 1)
        assert time.time() - t0 < 5.5
        await asyncio.sleep(max(0.0, 8.0 - (time.time() - t0)))    # 2 s past POLL_FOR_S, still probing
        assert not any(e == "height_map" for e, _ in events)
        machine.grid = NEW                          # the last rows
        assert await wait_for(lambda: hub.heightmap.grid == HM.parse_grid(NEW))    # read by the poll
        assert not any(e == "height_map" for e, _ in events)     # not final yet: no tool change, not stable
        hub.heightmap.on_event("tool_change")
        assert await wait_for(lambda: any(e == "height_map" for e, _ in events))
        hm = [a for e, a in events if e == "height_map"]
        assert len(hm) == 1 and len(hub.heightmap.info["grid"]["y"]) == 5


async def test_height_map_after_restart(hass, machine, tmp_path):
    """Stopped at a tool prompt, the file started again within the job's end window: the new
    probing is read and announced too (2026-12-12, probe-repeat2.cnc)."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "POLL_S", 0.1), \
         patch.object(HM, "START_DELAY_S", 0), patch.object(HM, "STABLE_S", 0.5):
        entry, hub = await setup(hass, machine, heightmap=True)
        hub.heightmap.root = str(tmp_path)
        events = []
        async_dispatcher_connect(hass, hub.signal_event, callback(lambda et, a: events.append((et, a))))
        t = beacons(hub, "Idle", 2, time.time())
        machine.grid = NEW
        machine.state = "Tool"
        t = beacons(hub, "Tool", 2, t)
        assert await wait_for(lambda: any(e == "height_map" for e, _ in events))
        t = beacons(hub, "Idle", 40, t)              # stopped; restarted 40 s later
        assert hub.tracker.job_active
        machine.grid = OLD
        beacons(hub, "Tool", 2, t)
        assert await wait_for(lambda: len([1 for e, _ in events if e == "height_map"]) == 2)
        assert [e for e, _ in events].count("started") == 1


def _jpeg(w=640, h=480):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (40, 90, 140)).save(buf, "JPEG")
    return buf.getvalue()


def test_compose():
    import io
    from PIL import Image
    png = HM.render_png(HM.parse_grid(OLD), "t")
    out = Image.open(io.BytesIO(HM.compose(_jpeg(), png)))
    assert out.format == "JPEG" and out.height == 480 and out.width > 640       # tall map: beside
    line = HM.render_png(HM.parse_grid(ROW0), "t")                              # one probed row: wide
    out = Image.open(io.BytesIO(HM.compose(_jpeg(), line)))
    assert out.width == 640 and 480 < out.height <= 960                         # under the frame


async def test_job_view(hass, socket_enabled):
    """camera + controls: camera.job_view is the frame alone until this job's map is read."""
    from homeassistant.components.camera import async_get_image
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from unittest.mock import AsyncMock
    from custom_components.makera_companion.const import CONF_CAMERA, CONF_CONTROLS, CONF_NAME, DOMAIN
    from test_controls import NAME

    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options={CONF_CONTROLS: True, CONF_CAMERA: True})
    entry.add_to_hass(hass)
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
         patch("custom_components.makera_companion.controls.Controls.start"), \
         patch.object(HM.HeightMap, "start", lambda self: None):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    hub = entry.runtime_data
    t = beacons(hub, "Idle", 2, time.time())
    frame_ = _jpeg()

    class Feed:
        frame, frame_t = frame_, time.monotonic()
    hub.camera_feed = Feed()
    plain = await async_get_image(hass, "camera.makera_z1p_job_view")
    assert plain.content == frame_

    hm = hub.heightmap
    hm.png = HM.render_png(HM.parse_grid(OLD), "t")
    hm.info = {**HM.summary(HM.parse_grid(OLD)), "read_at": time.time() - 100}
    hub.tracker.job_active, hub.tracker.job_start = True, time.time() - 50
    Feed.frame_t = time.monotonic()
    assert (await async_get_image(hass, "camera.makera_z1p_job_view")).content == frame_   # map from before the job
    hm.info["read_at"] = time.time()
    Feed.frame_t = time.monotonic()
    merged = await async_get_image(hass, "camera.makera_z1p_job_view")
    assert merged.content != frame_ and len(merged.content) > 1000
    hub.tracker.job_active, hub.tracker.job_start = False, None
    hub.tracker.last_job = {"start": time.time() - 50}
    assert hm.for_job() is hm.png                  # the summary message still shows the job's map
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _grid_text(z, xs, ys):
    rows = [f"{y:10.4f}|" + "".join(f"{v:10.4f}" for v in z[i]) for i, y in reversed(list(enumerate(ys)))]
    return "\n".join(rows + ["           -----+-----", " ".join(f"{x:.4f}" for x in xs)]) + "\n"


XS, YS = [0.0, 9.1, 18.3, 27.4], [0.0, 8.7, 17.4]
NOISY = _grid_text([[0.05 * (-1) ** (i + j) for i in range(4)] for j in range(3)], XS, YS)


def test_noise_metric():
    flat = HM.parse_grid(_grid_text([[0.01 * i - 0.004 * j for i in range(4)] for j in range(3)], XS, YS))
    bowl = HM.parse_grid(_grid_text([[0.002 * (i - 1.5) ** 2 + 0.001 * (j - 1) ** 2 for i in range(4)] for j in range(3)], XS, YS))
    noisy = HM.parse_grid(NOISY)
    assert HM.noise(flat) < 0.005 and HM.noise(bowl) < 0.005
    assert HM.noise(noisy) > 0.05
    s = HM.summary(noisy)
    assert s["noisy"] and not HM.summary(flat)["noisy"]
    assert HM.noise({"x": [0], "y": [0], "z": [[0.1]]}) is None


async def _gate_setup(hass, machine, gate):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from unittest.mock import AsyncMock
    from custom_components.makera_companion.const import CONF_CONTROLS, CONF_MAP_GATE, CONF_NAME, DOMAIN
    from test_controls import NAME
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options={CONF_CONTROLS: True, CONF_MAP_GATE: gate})
    entry.add_to_hass(hass)
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
         patch("custom_components.makera_companion.controls.Controls.start"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, entry.runtime_data


@pytest.mark.parametrize("gate", [True, False])
async def test_noisy_map_gate(hass, machine, tmp_path, gate):
    """Noisy map completed at the tool change after probing: with the gate, 'suspend' while in
    Tool, then Resume is a plain 'resume' (no spindle start). Without it: event only."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "POLL_S", 0.1), \
         patch.object(HM, "START_DELAY_S", 0):
        entry, hub = await _gate_setup(hass, machine, gate)
        hub.heightmap.root = str(tmp_path)
        events = []
        async_dispatcher_connect(hass, hub.signal_event, callback(lambda et, a: events.append((et, a))))
        t = beacons(hub, "Idle", 2, time.time())
        hub.heightmap.start()
        assert await wait_for(lambda: hub.heightmap.info is not None)
        machine.grid = NOISY
        machine.state = "Run"
        t = beacons(hub, "Run", 40, t)
        assert await wait_for(lambda: hub.heightmap.info["grid"]["z"][0][0] == pytest.approx(0.05))
        machine.state = "Tool"
        t = beacons(hub, "Tool", 2, t)
        hub.heightmap.on_event("tool_change")      # the probe is put away: map complete
        assert await wait_for(lambda: any(e == "height_map" for e, _ in events))
        hm = [a for e, a in events if e == "height_map"][0]
        assert hm["noisy"] and hm["noise_mm"] > 0.02 and hm["held"] is gate
        assert hm["gate"] == ("held" if gate else "off") and len(hm["points"]) == 5
        assert set(hm["points"][0]) == {"x", "y", "dev"} and abs(hm["points"][0]["dev"]) > 0.04
        sent = machine.sent()
        assert ("suspend" in sent) is gate
        if gate:
            assert hub.controls.hold_in_tool and hub.controls.paused_rpm is None
            machine.state = "Pause"                 # the user pressed the button for the cutter
            beacons(hub, "Pause", 2, t)
            await hass.async_block_till_done()
            before = len(machine.sent())
            await hub.controls.resume()
            after = machine.sent()[before:]
            assert "resume" in after and not any(c.startswith("M3") or c.startswith("G4") for c in after)
            assert not hub.controls.hold_in_tool
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def test_step_counts_as_noisy():
    """probe-area 2026-12-12: smooth 0.06 mm tilt, +0.095 mm on the last 4 back-row points.
    The scatter metric stays low; the step check must catch it, and a plain tilt must pass."""
    xs = [i * 8.75 for i in range(9)]
    ys = [i * 8.75 for i in range(5)]
    tilt = [[round(0.06 * ix / 8 + 0.01 * iy / 4, 4) for ix in range(9)] for iy in range(5)]
    step = [row[:] for row in tilt]
    for ix in range(5, 9):
        step[4][ix] = round(step[4][ix] + 0.095, 4)
    clean = HM.summary({"x": xs, "y": ys, "z": tilt})
    assert not clean["noisy"] and clean["outliers"] == []
    s = HM.summary({"x": xs, "y": ys, "z": step})
    assert s["noise_mm"] < HM.NOISE_LIMIT_MM and not s["scatter"]
    assert s["noisy"] and s["step_mm"] > 0.08
    assert {(o["x"], o["y"]) for o in s["outliers"]} >= {(xs[7], ys[4]), (xs[8], ys[4])}
    assert HM.render_png({"x": xs, "y": ys, "z": step}, "t")[:4] == b"\x89PNG"


# --------------------------------------------------------------------------- 2026-12-14
import json  # noqa: E402

MAPS = json.load(open(os.path.join(os.path.dirname(__file__), "..", "data", "height_maps.json")))


def _text(name):
    g = MAPS[name]["grid"]
    return _grid_text(g["z"], g["x"], g["y"])


async def _job_with_map(hass, machine, tmp_path, first):
    """Gate on, the machine holding 'first' before the job; then a job running for 40 s."""
    entry, hub = await _gate_setup(hass, machine, True)
    hub.heightmap.root = str(tmp_path)
    events = []
    async_dispatcher_connect(hass, hub.signal_event, callback(lambda et, a: events.append((et, a))))
    machine.grid = first
    t = beacons(hub, "Idle", 2, time.time())
    hub.heightmap.start()
    assert await wait_for(lambda: hub.heightmap.info is not None)
    return entry, hub, events, t


async def test_lost_line_is_not_a_new_map(hass, machine, tmp_path):
    """lg17-cut, 2026-12-14 18:36 UTC: no leveling in the job, one M375.1 reply lost a line, HA
    took the shorter grid for a new map, called it noisy and suspended the job in a cut."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "POLL_S", 0.1), \
         patch.object(HM, "START_DELAY_S", 0), patch.object(HM, "STABLE_S", 0.3):
        entry, hub, events, t = await _job_with_map(hass, machine, tmp_path, _text("edge_lift_7x4"))
        machine.state = "Run"
        beacons(hub, "Run", 40, t)
        machine.grid = _text("edge_lift_lost_line")
        reads = machine.sent().count("M375.1")
        assert await wait_for(lambda: machine.sent().count("M375.1") >= reads + 3, 12)
        await asyncio.sleep(0.6)                        # past STABLE_S
        assert not any(e == "height_map" for e, _ in events)
        assert "suspend" not in machine.sent()
        assert len(hub.heightmap.info["grid"]["y"]) == 7 and not hub.heightmap.info["noisy"]
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_gate_never_suspends_a_running_machine(hass, machine, tmp_path):
    """A noisy map that completes while the machine runs (no tool prompt followed the probing):
    the event says so, nothing is sent."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "POLL_S", 0.1), \
         patch.object(HM, "START_DELAY_S", 0), patch.object(HM, "STABLE_S", 0.3):
        entry, hub, events, t = await _job_with_map(hass, machine, tmp_path, _text("edge_lift_7x4"))
        machine.state, machine.rpm = "Run", 13000.0
        beacons(hub, "Run", 40, t)
        machine.grid = NOISY
        assert await wait_for(lambda: any(e == "height_map" for e, _ in events), 12)
        hm = [a for e, a in events if e == "height_map"][0]
        assert hm["noisy"] and hm["held"] is False and hm["gate"] == "not_at_prompt"
        assert "suspend" not in machine.sent()
        assert not hub.controls.hold_in_tool and not hub.controls.hold_spindle_off
        assert await hub.controls.hold_for_map() is False          # asked directly: still no
        assert await hub.controls.hold_for_z() is False            # Z drift with the spindle turning
        assert "suspend" not in machine.sent()
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_gate_checks_the_live_state(hass, machine, tmp_path):
    """The beacon still says Tool, the machine already runs (the tool was confirmed): no hold."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "START_DELAY_S", 0):
        entry, hub, events, t = await _job_with_map(hass, machine, tmp_path, _text("edge_lift_7x4"))
        beacons(hub, "Run", 40, t)
        beacons(hub, "Tool", 2, t + 40)
        machine.state, machine.rpm = "Run", 0.0
        assert await hub.controls.hold_for_map() is False
        assert "suspend" not in machine.sent()
        machine.state = "Tool"                                      # really waiting: held
        assert await hub.controls.hold_for_map() is True
        assert machine.sent().count("suspend") == 1 and hub.controls.hold_in_tool
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_z_hold_with_the_spindle_stopped_resumes_plainly(hass, machine, tmp_path):
    """Z drift is noticed after a tool was measured, in Run with the spindle off. The hold is
    allowed there; Resume must not start the spindle (the old code used the last target)."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "START_DELAY_S", 0):
        entry, hub, events, t = await _job_with_map(hass, machine, tmp_path, _text("edge_lift_7x4"))
        machine.state, machine.rpm, machine.target = "Run", 0.0, 13000.0
        t = beacons(hub, "Run", 40, t)
        assert await hub.controls.hold_for_z() is True
        assert hub.controls.hold_spindle_off and not hub.controls.hold_in_tool
        machine.state = "Pause"
        beacons(hub, "Pause", 2, t)
        await hass.async_block_till_done()
        before = len(machine.sent())
        await hub.controls.resume()
        after = machine.sent()[before:]
        assert "resume" in after and not any(c.startswith(("M3", "G4")) for c in after)
        assert not hub.controls.hold_spindle_off
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_no_map_reads_in_a_program_started_without_leveling(hass, machine, tmp_path):
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "POLL_S", 0.1), \
         patch.object(HM, "START_DELAY_S", 0), patch.object(HM, "STABLE_S", 0.3):
        entry, hub, events, t = await _job_with_map(hass, machine, tmp_path, _text("edge_lift_7x4"))
        reads = machine.sent().count("M375.1")
        hub.heightmap.program_started(False)             # what start_job does after 'play'
        machine.state, machine.grid = "Run", NOISY
        beacons(hub, "Run", 40, t)
        await asyncio.sleep(1.5)
        assert machine.sent().count("M375.1") == reads
        assert not any(e == "height_map" for e, _ in events) and "suspend" not in machine.sent()
        beacons(hub, "Idle", 400, t + 40)                # the job ends: the note ends with it
        assert hub.heightmap.leveling is None
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_smooth_edge_lift_passes_the_gate(hass, machine, tmp_path):
    """The map of 2026-12-14 as a new probing: announced once, not noisy, no hold at the prompt."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(HM, "POLL_S", 0.1), \
         patch.object(HM, "START_DELAY_S", 0):
        entry, hub, events, t = await _job_with_map(hass, machine, tmp_path, OLD)
        machine.state, machine.grid = "Run", _text("edge_lift_7x4")
        t = beacons(hub, "Run", 40, t)
        assert await wait_for(lambda: len(hub.heightmap.info["grid"]["y"]) == 7)
        machine.state = "Tool"
        beacons(hub, "Tool", 2, t)
        hub.heightmap.on_event("tool_change")
        assert await wait_for(lambda: any(e == "height_map" for e, _ in events), 12)
        hm = [a for e, a in events if e == "height_map"]
        assert len(hm) == 1 and not hm[0]["noisy"] and hm[0]["gate"] is None and hm[0]["points"] == []
        assert "suspend" not in machine.sent()
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
