"""Timelapse: frames from the fake camera during a job, an MP4 and an event at the end."""
import asyncio
import os
import shutil
import subprocess
import threading
import time
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.makera_companion import camera as C
from custom_components.makera_companion import timelapse as T
from custom_components.makera_companion.const import (CONF_CAMERA, CONF_NAME, CONF_TIMELAPSE, CONF_TIMELAPSE_SOURCE,
                                                      CONF_TIMELAPSE_S, DOMAIN)
from custom_components.makera_companion.protocol import Beacon
from custom_components.makera_companion.hub import iso

NAME = "Makera_Z1P_000001"
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def test_fps_and_args():
    assert T.fps_for(10) == 4 and T.fps_for(150) == 10 and T.fps_for(10000) == 30
    args = T.ffmpeg_args("ffmpeg", "/x", 8, "/o.mp4")
    assert args[-1] == "/o.mp4" and "libx264" in args and "/x/f%05d.jpg" in args


async def fake_camera(jpeg):
    async def ws_video(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.receive()
        try:
            while not ws.closed:
                await ws.send_bytes(jpeg)
                await asyncio.sleep(0.05)
        except (ConnectionResetError, RuntimeError):
            pass
        return ws

    app = web.Application()
    app.router.add_get("/ws_video", ws_video)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


async def test_timelapse_job(hass, socket_enabled, tmp_path):
    jpg = tmp_path / "src.jpg"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x480",
                    "-frames:v", "1", str(jpg)], check=True)
    runner, port = await fake_camera(jpg.read_bytes())
    root = tmp_path / "media"
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options={CONF_CAMERA: True, CONF_TIMELAPSE: True, CONF_TIMELAPSE_S: 5,
                                     CONF_TIMELAPSE_SOURCE: "camera"})
    entry.add_to_hass(hass)
    events = []
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
         patch.object(C, "camera_url", lambda ip: f"ws://127.0.0.1:{port}/ws_video"), \
         patch.object(C, "LINGER_S", 0.3), patch.object(T, "MIN_GAP", 0.1):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hub = entry.runtime_data
        hub.timelapse.root = str(root)
        hub.timelapse.interval_s = 0.1
        hass.bus.async_listen(f"{DOMAIN}_event", lambda e: events.append(e))
        from homeassistant.helpers.dispatcher import async_dispatcher_connect
        async_dispatcher_connect(hass, hub.signal_event, lambda et, a: events.append((et, a)))
        hub.on_beacon(Beacon(NAME, "127.0.0.1", 2222, "0", "Idle"), time.time())
        hub.tracker.job_start = time.time() - 30               # the job began 30 s before 'started'
        hub.timelapse.on_event("started")
        for _ in range(100):
            await asyncio.sleep(0.05)
            if hub.timelapse.count >= 6:
                break
        assert hub.timelapse.count >= 6
        hub.timelapse.on_event("finished")
        for _ in range(200):
            await asyncio.sleep(0.05)
            if hub.last_timelapse:
                break
        out = hub.last_timelapse
        assert out and out.endswith(".mp4") and os.path.getsize(out) > 1000
        assert not os.listdir(root / "frames")                # frames removed after encoding
        tl = [a for e in events if isinstance(e, tuple) and e[0] == "timelapse" for a in [e[1]]]
        assert tl and tl[0]["path"] == out and tl[0]["frames"] >= 6
        assert tl[0]["start"] == iso(hub.tracker.job_start)  # the job's start, as its messages carry
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    await runner.cleanup()


async def test_too_few_frames_dropped(hass, tmp_path):
    class Hub:
        pass
    hub = Hub()
    hub.hass = hass
    tl = T.Timelapse(hub, 5, root=str(tmp_path))
    d = tmp_path / "frames" / "x"
    d.mkdir(parents=True)
    (d / "f00001.jpg").write_bytes(b"x")
    await tl._encode(str(d), time.time())
    assert not d.exists() and tl.last_path is None


async def test_frames_of_a_failed_video_are_kept_for_a_week(hass, tmp_path):
    class Hub:
        heightmap = monitor = None
    hub = Hub()
    hub.hass = hass
    tl = T.Timelapse(hub, 5, root=str(tmp_path))
    kept, orphan, current = (tmp_path / "frames" / n for n in ("kept", "orphan", "now"))
    for d in (kept, orphan, current):
        d.mkdir(parents=True)
        for n in range(1, 6):
            (d / f"f{n:05d}.jpg").write_bytes(b"x")
    seen = []

    def no_ffmpeg(name):
        seen.append(threading.current_thread())
        return None
    with patch.object(T.shutil, "which", no_ffmpeg):                # no ffmpeg: the frames stay
        await tl._encode(str(kept), time.time())
    # The search along PATH reads the disk, so it must not run on the event loop.
    assert seen and threading.main_thread() not in seen
    assert (kept / T.KEPT).exists()
    old = time.time() - 2 * T.ORPHAN_S
    for d in (kept, orphan):
        os.utime(d, (old, old))
    T._prune_frames(str(tmp_path / "frames"), str(current))
    assert kept.exists() and current.exists() and not orphan.exists()
    old = time.time() - T.KEPT_S - 60
    os.utime(kept, (old, old))
    T._prune_frames(str(tmp_path / "frames"), str(current))
    assert not kept.exists()


def test_z1_download_goes_on_in_alarm():
    """A job that ended in an emergency stop is the recording most worth having."""
    class Tracker:
        job_active, state = False, "Alarm"

    class Hub:
        tracker, controls = Tracker(), None

        def z1_allowed(self):
            return True
    tl = T.Z1Timelapse.__new__(T.Z1Timelapse)
    tl.hub = Hub()
    assert tl._keep_going()
    Tracker.state = "Run"
    assert not tl._keep_going()
