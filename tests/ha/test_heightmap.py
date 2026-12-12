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
