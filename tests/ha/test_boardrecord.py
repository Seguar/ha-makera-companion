"""Board record: the picture of the whole board from camera frames at several bed positions, the
probed heights on it, the comparison with the first scan, the material information, and the
scan service that moves the bed. The camera is simulated: a drawn board seen through a made-up
calibration matrix."""
import asyncio
import io
import json
import re
import time
from unittest.mock import patch

import numpy as np
import pytest
from homeassistant.exceptions import HomeAssistantError
from PIL import Image

from custom_components.makera_companion import boardrecord as R
from custom_components.makera_companion import boardscan as B
from custom_components.makera_companion import boardview as V
from custom_components.makera_companion import client as CL
from custom_components.makera_companion import guard as G

from test_controls import beacons
from test_guard import MODEL, WCO, ZOFF, at, svc
from test_jobsteps import _idle, machine  # noqa: F401  (fixture)

SIZE = (640, 480)
# Camera pixel = H · (bed X, bed Y − spindle Y, 1): looks along +X, 4.4 px/mm across the bed.
H_WORK = np.array([[1.7, -4.4, 320.0], [-1.5, 0.0, 470.0], [0.0028, 0.0, 1.0]])
H = H_WORK @ np.array([[1.0, 0.0, -WCO[0]], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
CAMERA = {"h": [round(float(v), 9) for v in H.ravel()], "size": list(SIZE), "y_range": [-190.0, -2.0]}
RECT = (WCO[0], WCO[1], WCO[0] + 100, WCO[1] + 150)
TEX_MM, TEX_PX = (-40.0, -40.0, 140.0, 190.0), 4          # the drawn scene in board coordinates


def _texture(pads=90):
    """The bed (it never moves) and the board that lies on it, both from above at TEX_PX px/mm."""
    rng = np.random.default_rng(7)
    w, h = int((TEX_MM[2] - TEX_MM[0]) * TEX_PX), int((TEX_MM[3] - TEX_MM[1]) * TEX_PX)
    yy, xx = np.mgrid[0:h, 0:w]
    bed = np.stack([60 + xx * 0.04, 70 + yy * 0.03, 80 + 0 * xx], -1).astype(np.float32)
    for _ in range(40):                                                                     # holes and clamps
        bx, by = rng.integers(0, w - 40), rng.integers(0, h - 40)
        bed[by:by + rng.integers(8, 40), bx:bx + rng.integers(8, 40)] = rng.integers(20, 120, 3)
    board = np.empty((150 * TEX_PX, 100 * TEX_PX, 3), np.float32)
    board[:] = (176, 120, 70)                                                               # copper
    for _ in range(pads):                                                                   # pads and cuts
        bx, by = rng.integers(2, 92) * TEX_PX, rng.integers(2, 142) * TEX_PX
        bw, bh = rng.integers(2, 9) * TEX_PX, rng.integers(2, 9) * TEX_PX
        board[by:by + bh, bx:bx + bw] = rng.integers(40, 215, 3)
    return np.clip(bed, 0, 255), np.clip(board, 0, 255)


BED, BOARD = _texture()


def frame(spindle_y, moved=(0.0, 0.0), board=None):
    """What the camera sends with the spindle at machine Y `spindle_y`; `moved`: the board pushed
    by this many mm on the bed, which stays where it is. Brighter towards one side of the
    picture, as under the work light (that does not move with the board either)."""
    board = BOARD if board is None else board
    v, u = np.mgrid[0:SIZE[1], 0:SIZE[0]].astype(np.float64)
    inv = np.linalg.inv(H)
    den = inv[2, 0] * u + inv[2, 1] * v + inv[2, 2]
    bx = (inv[0, 0] * u + inv[0, 1] * v + inv[0, 2]) / den - WCO[0]                         # board coordinates
    by = (inv[1, 0] * u + inv[1, 1] * v + inv[1, 2]) / den + spindle_y - WCO[1]
    tx = np.clip(((bx - TEX_MM[0]) * TEX_PX).astype(int), 0, BED.shape[1] - 1)
    ty = np.clip(((by - TEX_MM[1]) * TEX_PX).astype(int), 0, BED.shape[0] - 1)
    inside = (bx >= TEX_MM[0]) & (bx < TEX_MM[2]) & (by >= TEX_MM[1]) & (by < TEX_MM[3])
    out = np.where(inside[..., None], BED[ty, tx], 30.0)
    px, py = bx - moved[0], by - moved[1]
    on = (px >= 0) & (px < 100) & (py >= 0) & (py < 150)
    cx = np.clip((px * TEX_PX).astype(int), 0, board.shape[1] - 1)
    cy = np.clip((py * TEX_PX).astype(int), 0, board.shape[0] - 1)
    out = np.where(on[..., None], board[cy, cx], out)
    return np.clip(out * (0.9 + 0.2 * u / SIZE[0])[..., None], 0, 255).astype(np.uint8)


def jpeg(rgb):
    out = io.BytesIO()
    Image.fromarray(rgb).save(out, "JPEG", quality=92)
    return out.getvalue()


def calib():
    return B.Calib.from_dict(CAMERA)


# ---------------------------------------------------------------- geometry, HA-free
def test_stops_and_the_whole_board_in_one_picture():
    cal = calib()
    lo, hi = cal.band(RECT[0], RECT[2])
    assert hi - lo > 60                                    # one frame shows a strip this deep
    ys = B.stops(cal, RECT, views=3)
    assert ys == sorted(ys) and len(ys) >= 3 and CAMERA["y_range"][0] <= ys[0] and ys[-1] <= CAMERA["y_range"][1]
    m = B.mosaic([(y, frame(y)) for y in ys], cal, RECT)
    assert m["covered"] > 0.99 and m["rgb"].shape[:2] == m["views"].shape
    # the picture is the drawn board, seen from above: compare with the drawing itself
    ex, px = m["extent"], m["px_mm"]
    rows, cols = m["rgb"].shape[:2]
    gx = ex[0] + (np.arange(cols) + 0.5) / px - WCO[0]
    gy = ex[3] - (np.arange(rows) + 0.5) / px - WCO[1]
    on = (gx[None, :] > 3) & (gx[None, :] < 97) & (gy[:, None] > 3) & (gy[:, None] < 147) & (m["views"] > 0)
    truth = BOARD[np.ix_(np.clip((gy * TEX_PX).astype(int), 0, BOARD.shape[0] - 1),
                         np.clip((gx * TEX_PX).astype(int), 0, BOARD.shape[1] - 1))]
    assert np.abs(m["rgb"].astype(float) - truth)[on].mean() < 14
    assert B.stops(cal, RECT, views=1)[0] >= CAMERA["y_range"][0] and len(B.stops(cal, RECT, views=1)) < len(ys)


def test_a_board_outside_the_allowed_bed_positions():
    cal = B.Calib(CAMERA["h"], SIZE, (-20.0, -2.0))
    far = (RECT[0], -400.0, RECT[2], -300.0)
    with pytest.raises(B.ScanError, match="outside the bed positions"):
        B.stops(cal, far)
    # a board only partly in reach is scanned as far as the bed may go
    part = B.stops(cal, RECT, views=3)
    assert part and all(-20.0 <= y <= -2.0 for y in part)
    assert 0.05 < B.mosaic([(y, frame(y)) for y in part], cal, RECT)["covered"] < 0.9
    # the range is rounded inwards to what a console line can say, stops keep their distance
    tight = B.Calib(CAMERA["h"], SIZE, (-150.00049, -60.00051))
    ys = B.stops(tight, RECT, views=3)
    assert ys[0] >= -150.0 and ys[-1] <= -60.001 and all(float(f"{y:.3f}") == y for y in ys)
    assert all(b - a >= B.MIN_STEP_MM - 1e-9 for a, b in zip(ys, ys[1:]))
    # a board a little longer than one frame keeps both of its stops (moved apart), and its ends
    cal = calib()
    lo, hi = cal.band(RECT[0], RECT[2])
    longer = (RECT[0], RECT[1], RECT[2], RECT[1] + (hi - lo) + 3.0)
    two = B.stops(cal, longer, views=1)
    assert len(two) == 2 and two[1] - two[0] == pytest.approx(B.MIN_STEP_MM, abs=0.002)
    assert two[0] + lo <= longer[1] and two[1] + hi >= longer[3]
    assert len(B.stops(cal, (RECT[0], RECT[1], RECT[2], RECT[1] + (hi - lo) + 0.2), views=1)) == 1
    with pytest.raises(ValueError):
        B.Calib([0] * 9)
    with pytest.raises(ValueError, match="unknown camera keys"):
        B.Calib.from_dict({**CAMERA, "focus": 1})


def test_old_frame_is_recognised():
    a, b = frame(-120.0), frame(-90.0)
    noisy = np.clip(a.astype(int) + np.random.default_rng(1).integers(-2, 3, a.shape), 0, 255).astype(np.uint8)
    assert B.same_view(a, noisy) and not B.same_view(a, b)
    assert B.decode(jpeg(a), SIZE).shape == (480, 640, 3)
    big = np.asarray(Image.fromarray(a).resize((1280, 960)))
    assert B.decode(jpeg(big), SIZE).shape == (480, 640, 3)      # the camera's larger mode
    with pytest.raises(B.ScanError, match="calibration is for"):
        B.decode(jpeg(np.zeros((480, 480, 3), np.uint8)), SIZE)


def test_a_moved_board_is_measured():
    cal = calib()
    ys = B.stops(cal, RECT, views=2)

    def seen(moved=(0.0, 0.0), board=None):
        return B.mosaic([(y, frame(y, moved, board)) for y in ys], cal, RECT)
    first = seen()
    dx, dy, score = B.shift(first, seen(), RECT)
    assert abs(dx) < 0.1 and abs(dy) < 0.1 and score > 0.9
    # the board is pushed; the bed around it and the light stay where they are
    dx, dy, score = B.shift(first, seen((1.4, -0.8)), RECT)
    assert abs(dx - 1.4) < 0.15 and abs(dy + 0.8) < 0.15 and score > 0.4
    assert all(type(v) is float for v in (dx, dy, score))
    dx, dy, score = B.shift(first, seen((0.0, 0.4)), RECT)
    assert abs(dx) < 0.1 and abs(dy - 0.4) < 0.1                 # a small move across the camera's view
    # another board altogether: the score says the numbers mean nothing
    other = B.mosaic([(y, np.ascontiguousarray(frame(y)[:, ::-1])) for y in ys], cal, RECT)
    assert B.shift(first, other, RECT)[2] < R.MIN_SCORE
    # a board with a few marks only is still measured ...
    few = _texture(8)[1]
    dx, dy, score = B.shift(seen(board=few), seen((1.5, -1.0), few), RECT)
    assert abs(dx - 1.5) < 0.2 and abs(dy + 1.0) < 0.2 and score > R.MIN_SCORE
    # ... a plain one is not: it must never be called "in place" because the light did not move
    plain = _texture(0)[1]
    dx, dy, score = B.shift(seen(board=plain), seen((1.5, -1.0), plain), RECT)
    assert score < R.MIN_SCORE or (abs(dx - 1.5) < 0.3 and abs(dy + 1.0) < 0.3)
    assert B.shift(seen(board=plain), seen((1.0, 0.5)), RECT)[2] < R.MIN_SCORE     # blank first, milled later


def test_height_maps_become_one_surface():
    xs, ys = [0.0, 10.0, 20.0, 30.0], [0.0, 10.0, 20.0]
    tilt = [[0.001 * x + 0.002 * y for x in xs] for y in ys]
    a = {"x": xs, "y": ys, "z": tilt, "origin": (RECT[0] + 10, RECT[1] + 10)}
    # the same surface probed again 10 mm further in X by another job, with another zero
    b = {"x": xs, "y": ys, "z": [[0.001 * (x + 10) + 0.002 * y + 0.5 for x in xs] for y in ys],
         "origin": (RECT[0] + 20, RECT[1] + 10)}
    s = B.surface([a, b], RECT)
    assert s["offsets"][0] == 0.0 and abs(s["offsets"][1] + 0.5) < 0.002
    z = s["z"][np.isfinite(s["z"])]
    assert abs(float(z.max() - z.min()) - (0.001 * 40 + 0.002 * 20)) < 0.004       # one tilted plane
    assert len(s["points"]) == 12 + 12 - 9                                         # b replaces a's points under it
    # a map that touches nothing is joined at its nearest points
    c = {"x": xs, "y": ys, "z": [[7.0 for _ in xs] for _ in ys], "origin": (RECT[0] + 20, RECT[1] + 36)}
    s = B.surface([a, b, c], RECT)
    assert abs(s["offsets"][2] + 7.0) < 0.1
    assert B.surface([{"x": [0.0], "y": [0.0], "z": [[1.0]], "origin": RECT[:2]}], RECT)["points"] == []


def test_a_map_is_placed_only_on_its_own_area():
    grid = {"x": [0.0, 20.0, 40.0], "y": [0.0, 15.0, 30.0], "z": [[0.0] * 3] * 3}
    assert R.place(grid, WCO, (10.0, 20.0, 50.0, 50.0)) == [round(WCO[0] + 10, 4), round(WCO[1] + 20, 4)]
    assert R.place(grid, WCO, (10.0, 20.0, 80.0, 50.0)) is None        # another program's area
    assert R.place(grid, None, (10.0, 20.0, 50.0, 50.0)) is None and R.place(grid, WCO, None) is None


def test_record_files_and_picture(tmp_path):
    cal, d = calib(), str(tmp_path)
    ys = B.stops(cal, RECT, views=1)
    rec = R.fresh("LG17", RECT, WCO)
    rec["stock"] = {"material": "FR4, single-sided", "thickness_mm": 1.6, "copper_um": 35.0}
    png, info = R.compose(d, rec)
    assert png is None and info["scans"] == 0 and info["material"] == "FR4, single-sided"
    first = R.add_scan(d, rec, [(y, frame(y)) for y in ys], cal, at=1000.0)
    assert first["shift"] is None and first["covered"] > 0.95
    second = R.add_scan(d, rec, [(y, frame(y, (1.0, 0.0))) for y in ys], cal, at=2000.0)
    assert second["shift"]["moved"] is True and abs(second["shift"]["dx"] - 1.0) < 0.2
    grid = {"x": [0.0, 20.0, 40.0], "y": [0.0, 15.0, 30.0], "z": [[0.0, 0.01, 0.02], [0.0, 0.02, 0.03], [0.01, 0.02, 0.05]]}
    R.add_map(d, rec, grid, R.place(grid, WCO, (10.0, 20.0, 50.0, 50.0)), "lg17.cnc",
              [{"x": 20.0, "y": 15.0, "dev": 0.05}], at=2100.0)
    R.add_map(d, rec, grid, None, "other.cnc", at=2200.0)             # place unknown: kept, not drawn
    again = R.load(d, "LG17")
    assert [s["at"] for s in again["scans"]] == [1000.0, 2000.0] and len(again["maps"]) == 2
    png, info = R.compose(d, again)
    img = Image.open(io.BytesIO(png))
    assert img.size == (1760, 1040)
    assert info["height_maps"] == 1 and info["unplaced_maps"] == 1 and info["points"] == 9
    assert info["moved"] is True and info["thickness_mm"] == 1.6 and info["range_mm"] == pytest.approx(0.05, abs=0.002)
    assert R.stock_text(again["stock"]) == "FR4, single-sided · 1.6 mm · 35 µm copper"
    # the first scan is the reference and stays; the oldest of the others goes
    with patch.object(R, "KEEP_SCANS", 3):
        for n in range(3):
            R.add_scan(d, again, [(y, frame(y)) for y in ys[:1]], cal, at=3000.0 + n)
    assert [s["at"] for s in again["scans"]] == [1000.0, 3001.0, 3002.0]
    assert len(list(tmp_path.glob("lg17-*.jpg"))) == 3
    # the reference picture is lost: the oldest scan that still has one becomes the reference
    for path in R._scan_files(d, again, again["scans"][0]):
        (tmp_path / path).unlink()
    R.add_scan(d, again, [(y, frame(y)) for y in ys[:1]], cal, at=4000.0)
    assert [s["at"] for s in again["scans"]] == [3001.0, 3002.0, 4000.0] and again["scans"][-1]["shift"] is not None
    # a damaged file: what is still right in it is kept, and it can always be removed
    raw = json.loads((tmp_path / (R.slug("LG17") + ".json")).read_text())
    raw["scans"][0].pop("file")
    raw["scans"].append("scan")
    raw["maps"][0]["z"] = "flat"
    raw.pop("since")
    raw["stock"] = {"material": 5, "thickness_mm": 1.6}
    (tmp_path / (R.slug("LG17") + ".json")).write_text(json.dumps(raw))
    mended = R.load(d, "LG17")
    assert [s["at"] for s in mended["scans"]] == [3002.0, 4000.0] and len(mended["maps"]) == 1
    assert mended["stock"] == {"thickness_mm": 1.6} and mended["since"] > 0
    assert R.compose(d, mended)[0] is not None
    (tmp_path / (R.slug("LG17") + ".json")).write_text('{"name": "LG17", "rect": [0, 0, "wide", 1]}')
    assert R.load(d, "LG17") is None
    R.remove(d, "LG17")
    assert list(tmp_path.iterdir()) == []
    # names that read alike are still two boards
    assert R.slug("A-B") != R.slug("A B") and R.slug("A-B").startswith("a_b-") and R.slug("A-B") == R.slug("A-B")
    R.save(d, R.fresh("A-B", RECT))
    assert R.load(d, "A B") is None and R.load(d, "A-B")["name"] == "A-B"


def test_the_picture_text_uses_the_font_that_comes_with_the_integration():
    """Home Assistant's image has no fonts, and Pillow's own has no × or µ: on a real
    installation the title came out tiny and '100 × 150 mm' with a box in it."""
    for bold, style in ((False, "Book"), (True, "Bold")):
        font = V._font(34, bold)
        assert font.getname() == ("DejaVu Sans", style)
        assert font.path.startswith(V.FONTS) and V.FONTS.endswith("makera_companion/fonts")
        assert font.size == 34
        missing = bytes(font.getmask("\uffff"))
        for ch in "×µ·%Ж":
            assert bytes(font.getmask(ch)) != missing, ch


def test_picture_without_a_scan_or_without_heights():
    cal = calib()
    m = B.mosaic([(y, frame(y)) for y in B.stops(cal, RECT, views=1)], cal, RECT)
    only_scan = V.render({"name": "A", "when": "", **m, "z": None, "points": [], "rect": RECT})
    grid = {"x": [0.0, 30.0, 60.0], "y": [0.0, 40.0, 80.0], "z": [[0.0, 0.01, 0.0], [0.02, 0.05, 0.02], [0.0, 0.01, 0.0]],
            "origin": (RECT[0] + 20, RECT[1] + 30)}
    s = B.surface([grid], RECT)
    only_heights = V.render({"name": "B", "when": "", "rgb": None, "views": None, "extent": s["extent"],
                             "px_mm": s["px_mm"], "z": s["z"], "points": s["points"], "rect": RECT})
    for png in (only_scan, only_heights):
        assert Image.open(io.BytesIO(png)).size == (1760, 1040)


# ---------------------------------------------------------------- in Home Assistant
class Feed:
    """The camera: sends what it sees at the machine's Y; `stale` frames of the last view first."""

    def __init__(self, bed):
        self.bed, self.subscribers, self.stale, self.moved, self.stopped = bed, [], 0, (0.0, 0.0), False
        self.ended = False                              # the stream closed: its marker is sent once
        self._old = {}
        self.task = None

    def subscribe(self):
        q = asyncio.Queue(maxsize=2)
        self.subscribers.append(q)
        if self.task is None:
            self.task = asyncio.get_running_loop().create_task(self._run())
        return q

    def unsubscribe(self, q):
        self.subscribers.remove(q)

    async def _run(self):
        shown, left = None, 0
        while not self.stopped:
            y = round(self.bed["y"], 3)
            if shown is None:
                shown = y
            if y != shown and not self.bed["moving"]:
                if left == 0 and self.stale and y not in self._old:
                    self._old[y] = True
                    left = self.stale
                if left:
                    left -= 1
                else:
                    shown = y
            data = None if self.ended else jpeg(frame(shown, self.moved))
            for q in self.subscribers:
                if q.full():
                    q.get_nowait()
                q.put_nowait(data)
            if self.ended:
                return
            await asyncio.sleep(0.02)


async def _bed(m, bed):
    """The fake machine moves: G53 lines change its reported position a moment later."""
    done = 0
    while True:
        for line in m.lines[done:]:
            hit = re.fullmatch(r"G53 G0 ([YZ])(-?[\d.]+)", line)
            if hit:
                bed["moving"], m.state = True, "Run"
                await asyncio.sleep(0.05)
                bed["y" if hit.group(1) == "Y" else "z"] = float(hit.group(2)) - (bed.get("sag", 0.0)
                                                                                 if hit.group(1) == "Z" else 0.0)
                at(m, bed["x"], bed["y"], bed["z"])
                bed["moving"], m.state = False, "Idle"
        done = len(m.lines)
        await asyncio.sleep(0.01)


@pytest.fixture
def scanner(hass, machine, tmp_path):
    """machine.json with the camera, a parked machine that moves, the simulated camera."""
    path = tmp_path / "machine.json"
    path.write_text(json.dumps({**MODEL, "camera": CAMERA}))
    bed = {"x": -11.6, "y": -14.6, "z": -1.0, "moving": False}
    at(machine, bed["x"], bed["y"], bed["z"])
    machine.playing = False                            # no program is open on the machine
    feed = Feed(bed)
    with patch.object(G.Guard, "_path", lambda self: str(path)), patch.object(G, "PICTURE_DIR", str(tmp_path / "motion")), \
            patch.object(CL, "CONTROL_PORT", machine.port), patch.object(R, "SETTLE_S", 0.01), \
            patch.object(R, "POLL_S", 0.01), patch.object(R, "FRESH_S", 3.0), patch.object(R, "SMALL_MOVE_WAIT_S", 0.3):
        yield path, bed, feed
    feed.stopped = True


async def _ready(hass, machine, tmp_path, bed, feed):
    entry, hub = await _idle(hass, machine, tmp_path)
    hub.camera_feed = feed
    hub.board_record.dir, hub.board_record.media = str(tmp_path / "boards"), str(tmp_path / "media")
    mover = asyncio.get_running_loop().create_task(_bed(machine, bed))
    return hub, mover


def moves(machine):
    """The lines that move the machine (the scan also asks 'progress' before each of them)."""
    return [line for line in machine.lines if line.startswith("G")]


async def _until(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "the scan did not get that far"
        await asyncio.sleep(0.005)


SCAN_Z = "G53 G0 Z-3.000"                              # 2 mm under the clearance Z (-1), safe top -4


async def test_scan_board(hass, machine, tmp_path, scanner):
    path, bed, feed = scanner
    feed.stale = 3                                     # the camera shows the old position for a moment
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        res = await svc(hass, "set_board", name="LG17", material="FR4, single-sided", thickness=1.6, copper=35)
        assert res["material"] == "FR4, single-sided" and res["thickness_mm"] == 1.6 and res["copper_um"] == 35.0
        machine.lines.clear()
        ys = B.stops(calib(), RECT, views=2)
        seen = []

        async def job_beacons():                       # the bed moves: the machine says Run meanwhile
            while True:
                beacons(hub, "Run" if bed["moving"] else "Idle", 0.5, time.time())
                seen.append(hub.tracker.job_active)
                await asyncio.sleep(0.02)
        watcher = asyncio.get_running_loop().create_task(job_beacons())
        try:
            res = await svc(hass, "scan_board", views=2)
        finally:
            watcher.cancel()
        assert moves(machine) == [SCAN_Z] + [f"G53 G0 Y{y:.3f}" for y in ys] + ["G53 G0 Y-14.600"]
        # before every move the machine was asked whether a program plays
        assert machine.lines.count("progress") == len(ys) + 2
        assert all(machine.lines[i - 1] == "progress" for i, line in enumerate(machine.lines) if line.startswith("G"))
        assert bed["y"] == -14.6 and bed["z"] == -3.0 and res["stops"] == ys and res["covered"] > 0.99
        assert res["scans"] == 1 and res["material"] == "FR4, single-sided" and res["moved"] is False
        assert res["shift_x_mm"] is None
        assert seen and not any(seen)                  # the scan's moves were never taken for a job
        assert hub.tracker.manual_until <= time.time() + R.SCAN_TAIL_S     # and its window ended with it
        await hass.async_block_till_done()
        st = hass.states.get("image.makera_z1p_board_record")
        assert st.state != "unavailable" and st.attributes["board"] == "LG17" and st.attributes["copper_um"] == 35.0
        ev = hass.states.get("event.makera_z1p_job")
        assert ev.attributes["event_type"] == "board_scan" and ev.attributes["covered"] > 0.99
        assert (tmp_path / "media" / "board" / (R.slug("LG17") + ".png")).exists()
        assert not hub.tracker.job_active and hub.board_record.scanning is False

        feed.moved, feed.stale = (0.0, 1.2), 0          # someone pushed the board 1.2 mm
        res = await svc(hass, "scan_board", views=2)
        assert res["scans"] == 2 and res["moved"] is True and abs(res["shift_y_mm"] - 1.2) < 0.2
        assert abs(res["shift_x_mm"]) < 0.2
    finally:
        mover.cancel()


async def test_scan_needs_the_calibration_and_a_live_camera(hass, machine, tmp_path, scanner):
    path, bed, feed = scanner
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        window = hub.tracker.manual_until
        path.write_text(json.dumps(MODEL))
        with pytest.raises(HomeAssistantError, match="no camera section"):
            await svc(hass, "scan_board")
        path.write_text(json.dumps({**MODEL, "camera": {"h": CAMERA["h"], "size": CAMERA["size"]}}))
        with pytest.raises(HomeAssistantError, match="needs y_range"):
            await svc(hass, "scan_board")
        path.write_text(json.dumps({**MODEL, "camera": CAMERA}))
        hub.camera_feed = None
        with pytest.raises(HomeAssistantError, match="needs the camera option"):
            await svc(hass, "scan_board")
        hub.camera_feed = feed
        machine.state = "Run"                           # started at the machine a moment ago
        with pytest.raises(HomeAssistantError, match="not Idle"):
            await svc(hass, "scan_board")
        machine.state, machine.playing = "Idle", True   # a program is open (a pause that shows Idle)
        with pytest.raises(HomeAssistantError, match="a program is playing"):
            await svc(hass, "scan_board")
        machine.playing = False
        machine.functions = "1,1"                       # C:4,1,1,0,1: inch mode, not absolute
        with pytest.raises(HomeAssistantError, match="metric absolute mode"):
            await svc(hass, "scan_board")
        machine.functions = 1
        at(machine, bed["x"], -1.0, bed["z"])           # the bed is where the scan may not go
        with pytest.raises(HomeAssistantError, match="outside the scan's y_range"):
            await svc(hass, "scan_board")
        at(machine, bed["x"], bed["y"], bed["z"])
        feed.stopped = True                             # the camera sends nothing
        with patch.object(R, "FRESH_S", 0.3), pytest.raises(HomeAssistantError, match="steady picture"):
            await svc(hass, "scan_board")
        assert moves(machine) == [] and feed.subscribers == [] and hub.board_record.scanning is False
        assert hub.tracker.manual_until == window       # nothing moved: a job starting now is still seen
    finally:
        mover.cancel()


async def test_scan_stops_when_the_camera_keeps_the_old_picture(hass, machine, tmp_path, scanner):
    path, bed, feed = scanner
    feed.stale = 10 ** 6
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        with patch.object(R, "FRESH_S", 0.6), pytest.raises(HomeAssistantError, match="steady picture of the new bed position"):
            await svc(hass, "scan_board")
        ys = B.stops(calib(), RECT, views=3)
        assert moves(machine) == [SCAN_Z, f"G53 G0 Y{ys[0]:.3f}", "G53 G0 Y-14.600"]     # and back
        assert bed["y"] == -14.6 and hub.board_record.png is None and hub.board_record.scanning is False
        assert hass.states.get("event.makera_z1p_job").attributes.get("event_type") != "board_scan"
    finally:
        mover.cancel()


async def test_scan_gives_up_when_the_machine_alarms(hass, machine, tmp_path, scanner):
    path, bed, feed = scanner
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    mover.cancel()                                      # the bed never arrives ...
    try:
        async def alarm():
            await _until(lambda: len(moves(machine)) == 2)
            machine.state = "Alarm"                     # ... and the machine halts
        task = asyncio.get_running_loop().create_task(alarm())
        at(machine, bed["x"], bed["y"], -3.0)           # already at the scan height
        with pytest.raises(HomeAssistantError, match="went to Alarm during the scan"):
            await svc(hass, "scan_board")
        await task
        assert len(moves(machine)) == 2                 # nothing is sent to a machine in Alarm: no way back
    finally:
        machine.state = "Idle"


@pytest.mark.parametrize("case", ["program", "stop", "cancelled", "low", "inch"])
async def test_scan_sends_nothing_more_when_something_else_happens(hass, machine, tmp_path, scanner, case):
    """After the first stop: a program starts at the machine, Stop is pressed in HA, the call is
    cancelled, someone lowers the head, the machine is switched to inches. No further move, and
    no move back either."""
    path, bed, feed = scanner
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        call = hass.async_create_task(svc(hass, "scan_board"))
        await _until(lambda: len(moves(machine)) == 2 and not bed["moving"] and bed["y"] != -14.6)
        if case == "program":
            machine.playing = True
        elif case == "stop":
            hub.manual.cancel_start()
        elif case == "low":
            bed["z"] = -20.0
            at(machine, bed["x"], bed["y"], bed["z"])
        elif case == "inch":
            machine.functions = "1,1"
        else:
            call.cancel()
        if case == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await call
        else:
            with pytest.raises(HomeAssistantError, match={"program": "a program is playing", "stop": "stopped",
                                                         "low": "not at the scan height",
                                                         "inch": "metric absolute mode"}[case]):
                await call
        await asyncio.sleep(0.3)
        assert len(moves(machine)) == 2 and bed["y"] != -14.6
        assert hub.board_record.scanning is False and feed.subscribers == [] and hub.board_record.png is None
        assert hub.tracker.manual_until <= time.time() + R.SCAN_TAIL_S
    finally:
        machine.functions, machine.playing = 1, False
        mover.cancel()


async def test_stop_ends_a_wait_for_the_camera_at_once(hass, machine, tmp_path, scanner):
    """The emergency stop needs the scan's connection closed within its own few seconds."""
    path, bed, feed = scanner
    feed.stale = 10 ** 6                                # the camera keeps the old picture
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        with patch.object(R, "FRESH_S", 60.0):
            call = hass.async_create_task(svc(hass, "scan_board"))
            await _until(lambda: len(moves(machine)) == 2 and not bed["moving"] and bed["y"] != -14.6)
            await asyncio.sleep(0.3)                    # the scan now waits for a new picture
            t0 = time.monotonic()
            hub.manual.cancel_start()                   # what Stop and the emergency stop do first
            with pytest.raises(HomeAssistantError, match="stopped"):
                await call
            assert time.monotonic() - t0 < 1.0 and not hub.controls.lock.locked()
        assert len(moves(machine)) == 2 and feed.subscribers == []
    finally:
        mover.cancel()


async def test_scan_survives_a_lost_reply_and_returns_when_the_camera_ends(hass, machine, tmp_path, scanner):
    path, bed, feed = scanner
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        status, playing, calls = CL.Session.status, CL.Session.not_playing, {"status": 0, "progress": 0}

        async def lossy_status(self):
            calls["status"] += 1
            return None if calls["status"] in (4, 9) else await status(self)

        async def lossy_progress(self):
            calls["progress"] += 1
            return False if calls["progress"] == 2 else await playing(self)
        ys = B.stops(calib(), RECT, views=1)
        with patch.object(CL.Session, "status", lossy_status), patch.object(CL.Session, "not_playing", lossy_progress):
            res = await svc(hass, "scan_board", views=1)
        assert calls["status"] > 9 and res["stops"] == ys and bed["y"] == -14.6

        async def end():
            await _until(lambda: len(moves(machine)) == 2 and not bed["moving"] and bed["y"] != -14.6)
            feed.ended = True                           # the camera stream closes
        machine.lines.clear()
        task = asyncio.get_running_loop().create_task(end())
        t0 = time.monotonic()
        with patch.object(R, "FRESH_S", 60.0), pytest.raises(HomeAssistantError, match="the camera feed ended"):
            await svc(hass, "scan_board", views=1)
        await task
        assert time.monotonic() - t0 < 20.0
        assert moves(machine) == [SCAN_Z, f"G53 G0 Y{ys[0]:.3f}", "G53 G0 Y-14.600"] and bed["y"] == -14.6
    finally:
        mover.cancel()


async def test_scan_height_when_the_model_has_little_room(hass, machine, tmp_path, scanner):
    """Safe top -2, clearance -1: the scan travels in the middle, and a reported Z a little
    under the target (the leveling correction) is still up."""
    path, bed, feed = scanner
    path.write_text(json.dumps({**MODEL, "safe_top_mz": -2.0, "camera": CAMERA}))
    bed["sag"] = 0.2
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        res = await svc(hass, "scan_board", views=1)
        assert moves(machine)[0] == "G53 G0 Z-1.500" and bed["z"] == pytest.approx(-1.7) and res["scans"] == 1
    finally:
        mover.cancel()


async def test_scan_is_no_success_when_the_bed_cannot_go_back(hass, machine, tmp_path, scanner):
    path, bed, feed = scanner
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        ys = B.stops(calib(), RECT, views=1)

        async def alarm():
            await _until(lambda: len(moves(machine)) == 1 + len(ys) and not bed["moving"] and bed["y"] == ys[-1])
            machine.state = "Alarm"
        task = asyncio.get_running_loop().create_task(alarm())
        with pytest.raises(HomeAssistantError, match="Alarm"):
            await svc(hass, "scan_board", views=1)
        await task
        assert moves(machine)[-1] == f"G53 G0 Y{ys[-1]:.3f}"         # every frame was taken, the way back was not
        assert hub.board_record.png is None and R.load(hub.board_record.dir, "default") is None
        assert hass.states.get("event.makera_z1p_job").attributes.get("event_type") != "board_scan"
    finally:
        machine.state = "Idle"
        mover.cancel()


async def test_one_scan_at_a_time_and_a_short_move_waits_for_the_camera(hass, machine, tmp_path, scanner):
    path, bed, feed = scanner
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        first = hass.async_create_task(svc(hass, "scan_board", views=1))
        await _until(lambda: hub.board_record.scanning)
        with pytest.raises(HomeAssistantError, match="already running"):     # refused before anything else
            await svc(hass, "scan_board", views=1)
        await first
        # the camera cannot show a move of 1 mm: it gets a fixed time instead of a comparison
        q, rec = feed.subscribe(), hub.board_record
        try:
            prev = B.decode(jpeg(frame(bed["y"])), SIZE)
            t0 = time.monotonic()
            await rec._frame(q, calib(), prev, 0.0, lambda: None)
            quick = time.monotonic() - t0
            t0 = time.monotonic()
            await rec._frame(q, calib(), prev, 1.0, lambda: None)
            assert time.monotonic() - t0 >= quick + 0.2
        finally:
            feed.unsubscribe(q)
    finally:
        mover.cancel()


async def test_height_maps_of_jobs_are_kept_on_the_board(hass, machine, tmp_path, scanner):
    path, bed, feed = scanner
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        await svc(hass, "set_board", name="LG17", material="Rogers 4350B")
        grid = {"x": [0.0, 20.0, 40.0], "y": [0.0, 15.0, 30.0], "z": [[0.0, 0.01, 0.02], [0.0, 0.02, 0.03], [0.01, 0.02, 0.05]]}
        hub.manual.plans["lg17.cnc"] = (10.0, 20.0, 50.0, 50.0)
        hub.jobinfo.file = "/sd/gcodes/lg17.cnc"
        hub.status = {"mpos": [bed["x"], bed["y"], bed["z"]], "wpos_x": bed["x"] - WCO[0], "wpos_y": bed["y"] - WCO[1]}
        info = {"grid": grid, "outliers": [], "range_mm": 0.05, "read_at": time.time(), "path": "x.png"}
        with patch.object(hub, "_announce_map"):
            hub.height_map_ready(info, True)
            hub.height_map_ready(info, False)           # a re-read of the same map is not a new one
        await hass.async_block_till_done(wait_background_tasks=True)
        rec = R.load(hub.board_record.dir, "LG17")
        assert len(rec["maps"]) == 1 and rec["maps"][0]["job"] == "lg17.cnc"
        assert rec["maps"][0]["origin"] == [round(WCO[0] + 10, 4), round(WCO[1] + 20, 4)]
        assert rec["stock"] == {"material": "Rogers 4350B"}
        st = hass.states.get("image.makera_z1p_board_record")
        assert st.attributes["height_maps"] == 1 and st.attributes["material"] == "Rogers 4350B"
        assert st.attributes["scans"] == 0 and st.state != "unavailable"

        # without the status poll (Tier 2 off) the work origin is read once from the machine
        hub.status = None
        with patch.object(hub, "_announce_map"):
            hub.height_map_ready({**info, "read_at": time.time() + 1}, True)
        await hass.async_block_till_done(wait_background_tasks=True)
        rec = R.load(hub.board_record.dir, "LG17")
        assert len(rec["maps"]) == 2 and rec["maps"][1]["origin"] == rec["maps"][0]["origin"]
        # and when the machine does not answer, the map of a named board is kept without a place
        with patch.object(hub, "_announce_map"), patch.object(hub.controls, "_do", side_effect=HomeAssistantError("off")):
            hub.height_map_ready({**info, "read_at": time.time() + 2}, True)
            await hass.async_block_till_done(wait_background_tasks=True)
        rec = R.load(hub.board_record.dir, "LG17")
        assert len(rec["maps"]) == 3 and rec["maps"][2]["origin"] is None
        assert hass.states.get("image.makera_z1p_board_record").attributes["unplaced_maps"] == 1

        # the same name set at another place is another blank: the old heights are not shown on it
        await svc(hass, "set_board", name="LG17", x=30.0)
        await hass.async_block_till_done()
        assert hass.states.get("image.makera_z1p_board_record").state == "unavailable"
        await svc(hass, "set_board", name="LG17")                      # back where it was: the record again
        await hass.async_block_till_done()
        assert hass.states.get("image.makera_z1p_board_record").attributes["height_maps"] == 2
        # a record that cannot be read does not stand in the way of set_board
        with patch.object(R, "compose", side_effect=KeyError("file")):
            assert (await svc(hass, "set_board", name="LG17"))["name"] == "LG17"

        await svc(hass, "set_board", name="LG17", clear=True)          # a new blank: the record starts again
        assert R.load(hub.board_record.dir, "LG17") is None
        assert hub.manual.guard.board["material"] == "Rogers 4350B"    # the material stays with the name
        await hass.async_block_till_done()
        assert hass.states.get("image.makera_z1p_board_record").state == "unavailable"
    finally:
        mover.cancel()


async def test_material_survives_a_restart(hass, machine, tmp_path, scanner):
    path, bed, feed = scanner
    hub, mover = await _ready(hass, machine, tmp_path, bed, feed)
    try:
        await svc(hass, "set_board", name="LG17", material="FR4", thickness=1.6)
        saved = hub.manual.guard.snapshot()
        assert saved["material"] == "FR4" and saved["thickness_mm"] == 1.6 and "copper_um" not in saved
        hub.manual.guard.board = None
        hub.manual.guard.restore({**saved, "material": "x" * 200, "copper_um": "thick"})
        assert hub.manual.guard.board["material"] == "x" * 64 and "copper_um" not in hub.manual.guard.board
        assert hub.manual.guard.board["thickness_mm"] == 1.6
        await svc(hass, "set_board", name="other")
        assert not {"material", "thickness_mm", "copper_um"} & set(hub.manual.guard.board)   # another board
    finally:
        mover.cancel()
