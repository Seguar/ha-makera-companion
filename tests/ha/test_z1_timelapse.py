"""Z1 timelapse: list /sd/videos, download the job's segments with the B0-B4 transfer, join and
speed up to an MP4, fire the 'timelapse' event. The fake machine follows Makera Studio's protocol."""
import asyncio
import hashlib
import shutil
import subprocess
import time
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import hub as H
from custom_components.makera_companion import protocol as P
from custom_components.makera_companion import timelapse as T
from custom_components.makera_companion.const import CONF_NAME, CONF_TIMELAPSE, DOMAIN

NAME = "Makera_Z1P_000001"
BLOCK = 8192
pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def frame(t, data):
    body = (len(data) + 3).to_bytes(2, "big") + bytes([t]) + data
    return P.HEADER + body + P.crc16_ccitt(body).to_bytes(2, "big") + P.FOOTER


def test_frames_match_studio():
    """Byte examples taken from Makera Studio's own frame builder."""
    assert CL._frame(0xB2, b"").hex() == "86680003b2d2ca55aa"
    assert CL.seq_frame(1).hex() == "86680007b300000001188c55aa"
    assert CL._frame(0xB4, b"").hex() == "86680003b4b20c55aa"
    assert CL.download_frame("test.avi").hex() == (
        "8668001fb0" + b"download /sd/videos/test.avi".hex() + "b1dd55aa")
    for bad in ["../config.txt", "x.nc", "a b.avi", "/sd/x.avi"]:
        with pytest.raises(ValueError):
            CL.download_frame(bad)


def test_pick_segments():
    tz = dt_util.get_default_time_zone()
    t = datetime(2026, 12, 12, 15, 0, 0, tzinfo=tz).timestamp()
    listing = [("job-20261212_145900.avi", 10, ""), ("job-20261212_150500.avi", 10, ""),
               ("old-20261212_140000.avi", 10, ""), ("next-20261212_153000.avi", 10, ""), ("x.avi", 1, "")]
    got = [n for _, n, _ in T.pick_segments(listing, t, t + 1200, tz)]
    assert got == ["job-20261212_145900.avi", "job-20261212_150500.avi"]


class FakeZ1:
    def __init__(self, files):
        self.files = files          # name -> bytes
        self.sent = []
        self.drop_once = True       # lose one data block: the client must ask again
        self.bad_md5 = set()        # names whose MD5 the fake reports wrong

    async def handle(self, reader, writer):
        r = P.FrameReader(max_len=0xFFFF)
        cur = None
        try:
            while chunk := await reader.read(4096):
                for t, d in r.feed(chunk):
                    self.sent.append((t, d))
                    if t == 0xA2 and d == b"ls -s /sd/videos":
                        for n, b in self.files.items():
                            writer.write(frame(0x83, f"{n} {len(b)} 20261212000000".encode()))
                        writer.write(frame(0x83, b"sub/ 0 20261212000000"))
                        writer.write(frame(0x84, b"Load directory finished."))
                    elif t == 0xB0:
                        n = d.decode().split("/sd/videos/", 1)[1]
                        cur = self.files[n]
                        md5 = "0" * 32 if n in self.bad_md5 else hashlib.md5(cur).hexdigest()
                        writer.write(frame(0xB1, md5.encode()))
                    elif t == 0xB2:
                        n = -(-len(cur) // BLOCK)
                        writer.write(frame(0x81, b"<Idle|MPos:0,0,0>"))      # unrelated push in between
                        writer.write(frame(0xB2, n.to_bytes(4, "big") + BLOCK.to_bytes(2, "big")))
                    elif t == 0xB3:
                        seq = int.from_bytes(d, "big")
                        if seq == 2 and self.drop_once:
                            self.drop_once = False
                            continue
                        writer.write(frame(0xB3, d + cur[(seq - 1) * BLOCK: seq * BLOCK]))
                    await writer.drain()
        except ConnectionResetError:
            pass
        writer.close()


def avi(path, seconds, color):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", f"color={color}:size=320x240:rate=1",
                    "-t", str(seconds), "-c:v", "mjpeg", "-q:v", "5", str(path)], check=True)
    return path.read_bytes()


async def test_z1_timelapse_job(hass, socket_enabled, tmp_path):
    tz = dt_util.get_default_time_zone()
    start = time.time() - 600
    end = start + 500
    name = lambda t: "job-" + datetime.fromtimestamp(t, tz).strftime("%Y%m%d_%H%M%S") + ".avi"
    files = {name(start - 5): avi(tmp_path / "a.avi", 300, "red"),
             name(start + 295): avi(tmp_path / "b.avi", 205, "blue"),
             name(start - 4000): b"RIFF old job"}
    m = FakeZ1(files)
    m.bad_md5 = {name(start + 295)}            # a complete AVI with a wrong MD5 is still used, and kept for debugging
    server = await asyncio.start_server(m.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": "127.0.0.1", "port": 2222},
                            options={CONF_TIMELAPSE: True})
    entry.add_to_hass(hass)
    events = []
    async with server:
        with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
             patch.object(CL, "CONTROL_PORT", port), patch.object(T, "SETTLE_S", 0), \
             patch.object(CL, "XFER_TIMEOUT", 0.3), \
             patch("custom_components.makera_companion.hub.CONTROL_PORT", port):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            hub = entry.runtime_data
            assert isinstance(hub.timelapse, T.Z1Timelapse)
            hub.port = port
            hub.tracker.last_seen = time.time()
            hub.tracker.state = "Idle"
            hub.timelapse.root = str(tmp_path / "media")
            from homeassistant.helpers.dispatcher import async_dispatcher_connect
            async_dispatcher_connect(hass, hub.signal_event, lambda et, a: events.append((et, a)))
            hub.timelapse.on_event("finished", {"start": start, "end": end})
            for _ in range(300):
                await asyncio.sleep(0.1)
                if events:
                    break
            await hub.timelapse.stop()
    assert events and events[0][0] == "timelapse", m.sent[-5:]
    attrs = events[0][1]
    assert attrs["path"].endswith("-z1.mp4") and attrs["start"] == H.iso(start)
    assert 10 <= attrs["video_s"] <= 20
    downloads = [d.decode() for t, d in m.sent if t == 0xB0]
    assert downloads == [f"download /sd/videos/{n}" for n in list(files)[:2]]
    assert not m.drop_once                     # the lost block was asked for again
    assert not (tmp_path / "media" / "z1").exists() or not any((tmp_path / "media" / "z1").iterdir())
    dur = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                          attrs["path"]], capture_output=True, text=True).stdout
    assert 10 <= float(dur) <= 20


def test_debug_copy_written(tmp_path):
    T._keep_debug(str(tmp_path), "a.avi", b"RIFF1")
    T._keep_debug(str(tmp_path), "b.avi", b"RIFF2")
    assert [p.name for p in (tmp_path / "debug").iterdir()] == ["b.avi"]
