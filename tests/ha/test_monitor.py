"""Monitor: the job's G-code is fetched from /sd/gcodes only at a tool-change prompt (never while
the job runs), drawn as a toolpath, and gives the tool names for the prompts."""
import asyncio
import hashlib
import time
from unittest.mock import patch

import pytest

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import jobinfo as JI
from custom_components.makera_companion import monitor as MON
from custom_components.makera_companion import protocol as P

from test_controls import FakeMachine, beacons, frame, setup

BLOCK = 8192
GCODE = ("(T2: V-bit 30 deg x 0.1 mm, 3.175 shank)\nG90 G21\nG0 Z5\nT2M6\nS13000 M3\nG0 X0 Y0\n"
         "G1 Z-0.1 F100\nG1 X10 Y0\nG1 X10 Y10\nG1 X0 Y10\nG1 X0 Y0\nG0 Z5\nM30\n")


class GcodeMachine(FakeMachine):
    def __init__(self, files):
        super().__init__()
        self.files = files                 # name -> bytes in /sd/gcodes
        self.block_delay = 0.0

    async def handle(self, reader, writer):
        r = P.FrameReader(max_len=0xFFFF)
        cur = None
        try:
            while chunk := await reader.read(4096):
                for t, d in r.feed(chunk):
                    self.received.append((t, d))
                    if (t, d) == (0xA1, b"?"):
                        writer.write(frame(0x81, f"<{self.state}|T:2,-9.989,0|C:4,1,0,1>\n".encode()))
                    elif t == 0xA2 and d == b"ls -s /sd/gcodes":
                        for n, b in self.files.items():
                            writer.write(frame(0x83, f"{n} {len(b)} 20261212000000".encode()))
                        writer.write(frame(0x84, b"Load directory finished."))
                    elif t == 0xB0:
                        cur = self.files[d.decode().split("/sd/gcodes/", 1)[1]]
                        writer.write(frame(0xB1, hashlib.md5(cur).hexdigest().encode()))
                    elif t == 0xB2:
                        n = -(-len(cur) // BLOCK)
                        writer.write(frame(0xB2, n.to_bytes(4, "big") + BLOCK.to_bytes(2, "big")))
                    elif t == 0xB3:
                        await asyncio.sleep(self.block_delay)
                        seq = int.from_bytes(d, "big")
                        writer.write(frame(0xB3, d + cur[(seq - 1) * BLOCK: seq * BLOCK]))
                    await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        writer.close()

    def types(self):
        return [t for t, _ in self.received]


async def _start(hass, files):
    m = GcodeMachine(files)
    server = await asyncio.start_server(m.handle, "127.0.0.1", 0)
    m.port = server.sockets[0].getsockname()[1]
    return m, server


async def wait_for(cond, s=5.0):
    for _ in range(int(s / 0.05)):
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


async def test_fetch_only_at_a_tool_prompt(hass, socket_enabled, tmp_path):
    m, server = await _start(hass, {"board.cnc": GCODE.encode()})
    async with server:
        with patch.object(CL, "CONTROL_PORT", m.port), patch.object(MON, "FETCH_DELAY_S", 0.1), \
                patch.object(MON, "FETCH_RETRY_S", 0.1):
            entry, hub = await setup(hass, m)
            hub.monitor.cache_dir = str(tmp_path / "gcode")
            t = beacons(hub, "Run", 40, time.time())
            hub.jobinfo.set_file("/sd/gcodes/board.cnc")
            await asyncio.sleep(0.5)
            assert 0xB0 not in m.types() and hub.monitor.png is None     # never while the job runs

            m.state = "Tool"
            beacons(hub, "Tool", 2, t)
            assert await wait_for(lambda: hub.monitor.png is not None)
            assert (0xB0, b"download /sd/gcodes/board.cnc") in m.received
            assert hub.monitor.tp["box"] == (0.0, 0.0, 10.0, 10.0)
            assert hub.jobinfo.tools == {2: "V-bit 30 deg x 0.1 mm, 3.175 shank"}
            await hass.async_block_till_done()
            assert hass.states.get("image.makera_z1p_monitor").state not in ("unavailable", "unknown")

            # the next job with the same file: only the size is checked, no second transfer
            m.received.clear()
            hub.monitor.on_event("started")
            assert await wait_for(lambda: hub.monitor.verified)
            assert 0xB0 not in m.types()


async def test_fetch_cancelled_when_the_job_goes_on(hass, socket_enabled, tmp_path):
    big = (GCODE + "G1 X1 Y1\nG1 X2 Y2\n" * 4000).encode()
    m, server = await _start(hass, {"big.cnc": big})
    m.block_delay = 0.1
    async with server:
        with patch.object(CL, "CONTROL_PORT", m.port), patch.object(MON, "FETCH_DELAY_S", 0.1), \
                patch.object(MON, "FETCH_RETRY_S", 0.1):
            entry, hub = await setup(hass, m)
            hub.monitor.cache_dir = str(tmp_path / "gcode")
            m.state = "Tool"
            t = beacons(hub, "Tool", 2, time.time())
            hub.jobinfo.set_file("/sd/gcodes/big.cnc")
            assert await wait_for(lambda: 0xB3 in m.types())
            m.state = "Run"
            beacons(hub, "Run", 2, t)                    # the user pressed the button
            assert await wait_for(lambda: 0xB5 in m.types())
            await asyncio.sleep(0.3)
            assert hub.monitor.png is None
            n = m.types().count(0xB3)
            await asyncio.sleep(0.3)
            assert m.types().count(0xB3) == n            # nothing more asked


async def test_fetch_yields_to_a_user_command(hass, socket_enabled, tmp_path):
    big = (GCODE + "G1 X1 Y1\nG1 X2 Y2\n" * 4000).encode()
    m, server = await _start(hass, {"big.cnc": big})
    m.block_delay = 0.1
    async with server:
        with patch.object(CL, "CONTROL_PORT", m.port), patch.object(MON, "FETCH_DELAY_S", 0.1), \
                patch.object(MON, "FETCH_RETRY_S", 0.1):
            entry, hub = await setup(hass, m)
            hub.monitor.cache_dir = str(tmp_path / "gcode")
            m.state = "Tool"
            beacons(hub, "Tool", 2, time.time())
            hub.jobinfo.set_file("/sd/gcodes/big.cnc")
            assert await wait_for(lambda: 0xB3 in m.types())
            t0 = time.monotonic()
            await hub.controls._do(lambda s: s.status())     # e.g. Stop or the tool confirmation
            assert time.monotonic() - t0 < 1.0
            assert 0xB5 in m.types()


async def test_uploaded_file_needs_no_transfer(hass, socket_enabled, tmp_path):
    m, server = await _start(hass, {"board.cnc": GCODE.encode()})
    async with server:
        with patch.object(CL, "CONTROL_PORT", m.port), patch.object(MON, "FETCH_DELAY_S", 0.1), \
                patch.object(MON, "FETCH_RETRY_S", 0.1):
            entry, hub = await setup(hass, m)
            hub.monitor.cache_dir = str(tmp_path / "gcode")
            await hub.monitor.remember("board.cnc", GCODE.encode())
            m.state = "Tool"
            beacons(hub, "Tool", 2, time.time())
            hub.jobinfo.set_file("/sd/gcodes/board.cnc")
            assert await wait_for(lambda: hub.monitor.png is not None and hub.monitor.verified)
            assert 0xB0 not in m.types()


async def test_progress_from_status(hass, socket_enabled, tmp_path):
    m, server = await _start(hass, {})
    async with server:
        with patch.object(CL, "CONTROL_PORT", m.port), patch.object(MON, "RENDER_MIN_S", 0.05):
            entry, hub = await setup(hass, m)
            hub.monitor.cache_dir = str(tmp_path / "gcode")
            await hub.monitor.remember("board.cnc", GCODE.encode())
            hub.jobinfo.set_file("/sd/gcodes/board.cnc")
            assert await wait_for(lambda: hub.monitor.png is not None)
            first = hub.monitor.png

            class _T2:
                def fresh(self):
                    return True

                async def stop(self):
                    pass
            hub.tier2 = _T2()
            hub.set_status({"state": "Run", "played_lines": 9, "progress": 50.0, "mpos": [-140.0, -145.0, -20.0],
                            "wpos_x": 10.0, "wpos_y": 5.0, "wpos_z": -0.1, "tool": 2})
            assert await wait_for(lambda: hub.monitor.png != first)
            assert hub.monitor.wco == (-150.0, -150.0)          # the job's place on the bed
            hub.set_status({"state": "Run", "played_lines": 10, "progress": 55.0})   # no positions: kept
            await asyncio.sleep(0.2)
            assert hub.monitor.wco == (-150.0, -150.0)


async def test_probe_prompt_keeps_its_tool(hass, socket_enabled, tmp_path):
    """With leveling the probe prompt comes before the job counts as started: T0 must survive."""
    m, server = await _start(hass, {})
    async with server:
        with patch.object(CL, "CONTROL_PORT", m.port), patch.object(JI, "READ_TRIES", 1):
            entry, hub = await setup(hass, m)
            hub.monitor.cache_dir = str(tmp_path / "gcode")
            m.state = "Tool"
            beacons(hub, "Tool", 2, time.time())
            hub.jobinfo.wanted = 0
            hub.jobinfo.on_event("started")
            assert hub.jobinfo.doc()["tool_wanted"] == "T0: wired Z probe"
            await hass.async_block_till_done()


def test_timelapse_frames_show_toolpath_and_map(tmp_path):
    import io as _io
    import os as _os
    from PIL import Image
    from custom_components.makera_companion import heightmap as HM
    from custom_components.makera_companion import timelapse as T

    grid = HM.parse_grid(open(_os.path.join(_os.path.dirname(__file__), "..", "data", "m375_1.txt")).read())
    map_png = HM.render_png(grid, "Height map")
    tp = MON.parse_toolpath(GCODE)
    for i, size in enumerate([(1280, 1024), (640, 480), (1280, 1024)], 1):      # the camera mixes sizes
        buf = _io.BytesIO()
        Image.new("RGB", size, (40, 40, 40)).save(buf, "JPEG")
        (tmp_path / f"f{i:05d}.jpg").write_bytes(buf.getvalue())
    marks = {2: {"played_lines": 9, "progress": 50.0, "wpos_x": 10.0, "wpos_y": 5.0, "tool": 2}}
    assert T.compose_frames(str(tmp_path), marks, tp, "board.cnc", map_png)
    sizes = {Image.open(tmp_path / f"f{i:05d}.jpg").size for i in (1, 2, 3)}
    assert len(sizes) == 1
    w, h = sizes.pop()
    assert w > 1280 + 1000 and h >= 1024                    # toolpath and map beside the picture
    args = T.ffmpeg_args("ffmpeg", "d", 10, "o.mp4", composed=True)
    assert args[args.index("-vf") + 1].startswith("scale=1600:-2")
