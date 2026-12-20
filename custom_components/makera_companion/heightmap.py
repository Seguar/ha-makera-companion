"""Auto-leveling height map: the grid the machine probed before a job, read with 'M375.1'
(prints the grid in memory, changes nothing). Parsing and the PNG are HA-free; the reader
class runs inside the hub (controls option).

The firmware prints the grid human-readable (config human_readable true), top row first:
       15.2430|    0.0379     0.0332    -0.0910
       ...
        0.0000|    0.0008    -0.1141    -0.0055
               -----+----------+----------+-----
               0.0000 2.4895 4.9790
"""
import asyncio
import io
import logging
import os
import re
import statistics
import time

_LOGGER = logging.getLogger(__name__)

OUTLIER_MM = 0.04         # a point this far from the straight lines through its neighbours is a step:
                          # outlined, and the map counts as noisy (a 0.09 mm step ruins a 0.04 mm
                          # cut locally; probe-area 2026-12-12 had one that the scatter missed)
NOISE_LIMIT_MM = 0.02     # mean |point - the middle of its two neighbours| above this: the probe read
                          # noise (real maps 2026-12-12: 0.043 to 0.065 mm; a tilted, bowed or
                          # edge-lifted board with 5 um of noise stays under 0.007 mm)
POLL_S = 20               # during a job, re-read the grid this often ...
POLL_FOR_S = 900          # ... for the first probed row at most this long after the job starts; while
                          # rows keep arriving the poll goes on (a 15 x 15 map takes ~16 min: LG19
                          # 2026-12-20 was cut off at 13 of 15 rows) ...
POLL_MAX_S = 3 * 3600     # ... but never longer than this
STABLE_S = 90             # the machine fills the grid row by row: it is complete when the probe
                          # is put away (next tool change) or nothing changed for this long
CONFIRM_READS = 4         # the finished grid must come back the same twice (a reply can lose a line)
CONFIRM_S = 0.3
LEVELING_NOTE_S = 120     # a 'started' this long after HA's own play is not that program
ROW_TOL_MM = 0.01         # rows are evenly spaced; a gap means a lost line
START_DELAY_S = 8         # first read after HA starts
_NUM = r"-?\d+(?:\.\d+)?"


def parse_grid(text: str):
    """-> {"x": [..], "y": [..] (ascending), "z": [[row for y0], [row for y1], ...]} or None."""
    rows, xs = [], None
    for line in (text or "").splitlines():
        m = re.match(rf"^\s*({_NUM})\|((?:\s+{_NUM})+)\s*$", line)
        if m:
            rows.append((float(m.group(1)), [float(v) for v in m.group(2).split()]))
            continue
        if rows and re.fullmatch(rf"\s*(?:{_NUM}\s*)+", line):
            xs = [float(v) for v in line.split()]
    if not rows or not xs or any(len(r) != len(xs) for _, r in rows):
        return None
    rows.sort(key=lambda r: r[0])
    gaps = [b[0] - a[0] for a, b in zip(rows, rows[1:])]
    if gaps and (min(gaps) <= 0 or max(gaps) - min(gaps) > ROW_TOL_MM):
        return None                     # a row is missing or doubled: the reply lost a line
    return {"x": xs, "y": [y for y, _ in rows], "z": [r for _, r in rows]}


_DIRECTIONS = ((1, 0), (0, 1), (1, 1), (1, -1))      # along X, along Y, both diagonals


def deviations(grid, skip=()):
    """{(ix, iy): (between, beyond)}: how far each point is from the straight line through its
    neighbours, per direction. 'between' has a neighbour on both sides (the point against their
    middle), 'beyond' two on one side (the point against the line continued). A tilted board
    gives 0 in every direction and a smooth bow or a lifted edge only its curvature, so the
    slope itself never counts. Points in skip are left out, also as neighbours."""
    z = grid["z"]
    ny, nx = len(z), len(z[0])

    def at(i, j):
        return z[j][i] if 0 <= i < nx and 0 <= j < ny and (i, j) not in skip else None

    out = {}
    for iy in range(ny):
        for ix in range(nx):
            if (ix, iy) in skip:
                continue
            between, beyond = [], []
            for dx, dy in _DIRECTIONS:
                a, b = at(ix - dx, iy - dy), at(ix + dx, iy + dy)
                if a is not None and b is not None:
                    between.append(z[iy][ix] - (a + b) / 2)
                    continue
                for s in (1, -1):
                    p, q = at(ix + s * dx, iy + s * dy), at(ix + 2 * s * dx, iy + 2 * s * dy)
                    if p is not None and q is not None:
                        beyond.append(z[iy][ix] - (2 * p - q))
            out[(ix, iy)] = (between, beyond)
    return out


def _steps(grid, skip=()):
    """{(ix, iy): the median of its deviations over the directions}. The median, so one bad
    neighbour does not mark the points around it, while a whole row that sits too high or low
    (off in three directions of four) is marked."""
    return {k: statistics.median(between + beyond)
            for k, (between, beyond) in deviations(grid, skip).items() if between or beyond}


def step(grid):
    """The largest step in mm (0.0 for a grid too small to tell)."""
    return max((abs(v) for v in _steps(grid).values()), default=0.0)


def outliers(grid, limit=OUTLIER_MM):
    """[(ix, iy, z, deviation)] for steps: points more than limit off the lines through their
    neighbours. The worst point is taken out first and the rest judged without it, so a good
    point next to bad ones is not marked for what its neighbours did."""
    out, skip = [], set()
    while True:
        steps = _steps(grid, skip)
        if not steps:
            break
        (ix, iy), dev = max(steps.items(), key=lambda kv: abs(kv[1]))
        if abs(dev) <= limit:
            break
        out.append((ix, iy, grid["z"][iy][ix], round(dev, 4)))
        skip.add((ix, iy))
    return sorted(out, key=lambda o: (o[1], o[0]))


def noise(grid):
    """Mean |z - the middle of its two neighbours| in mm, over every direction that has both.
    Tilt scores 0 and a smooth bow close to it; point-to-point scatter from bad probe touches
    scores high. None when no point has a neighbour on both sides."""
    d = [sum(abs(v) for v in between) / len(between)
         for between, _ in deviations(grid).values() if between]
    return round(sum(d) / len(d), 4) if d else None


def truncated(grid, ref):
    """True when grid is ref with rows missing: the same columns and only rows ref already has.
    The machine never prints that for a map it holds, so the reply lost lines."""
    if not grid or not ref or grid["x"] != ref["x"] or len(grid["y"]) >= len(ref["y"]):
        return False
    rows = dict(zip(ref["y"], ref["z"]))
    return all(rows.get(y) == row for y, row in zip(grid["y"], grid["z"]))


def summary(grid):
    flat = [v for row in grid["z"] for v in row]
    bad = outliers(grid)
    n = noise(grid)
    scatter = n is not None and n > NOISE_LIMIT_MM
    return {"range_mm": round(max(flat) - min(flat), 4), "min_mm": min(flat), "max_mm": max(flat),
            "noise_mm": n, "step_mm": round(step(grid), 4), "scatter": scatter,
            "noisy": scatter or bool(bad),
            "points": len(flat), "size_mm": [grid["x"][-1] - grid["x"][0], grid["y"][-1] - grid["y"][0]],
            "outliers": [{"x": grid["x"][ix], "y": grid["y"][iy], "z": v, "dev": d} for ix, iy, v, d in bad]}


def render_png(grid, title="") -> bytes:
    """Heat map: blue = lower, red = higher, grey = 0; outliers outlined. Needs Pillow (in HA)."""
    from PIL import Image, ImageDraw, ImageFont

    z, xs, ys = grid["z"], grid["x"], grid["y"]
    nx, ny = len(xs), len(ys)
    cell = max(70, min(140, 700 // max(nx, ny)))
    left, top, right, bottom = 90, 70 if title else 30, 30, 100
    w, h = left + nx * cell + right, top + ny * cell + bottom
    img = Image.new("RGB", (w, h), (255, 255, 255))
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=max(14, cell // 6))
        small = ImageFont.load_default(size=14)
        big = ImageFont.load_default(size=20)
    except TypeError:                                   # Pillow < 10.1
        font = small = big = ImageFont.load_default()
    lim = max(0.05, max(abs(v) for row in z for v in row))
    mid, neg, pos = (214, 214, 214), (35, 112, 205), (210, 58, 59)
    bad = {(ix, iy) for ix, iy, _, _ in outliers(grid)}
    s = summary(grid)
    if s["scatter"]:
        bad = set()                    # scatter everywhere: single outliers mean nothing

    def colour(v):
        t = min(1.0, abs(v) / lim)
        end = neg if v < 0 else pos
        return tuple(round(a + (b - a) * t) for a, b in zip(mid, end))

    if title:
        d.text((left, 22), title, fill=(25, 25, 25), font=big)
    for iy in range(ny):                                 # top row = largest Y
        row = ny - 1 - iy
        for ix in range(nx):
            x0, y0 = left + ix * cell, top + row * cell
            v = z[iy][ix]
            c = colour(v)
            d.rounded_rectangle((x0 + 1, y0 + 1, x0 + cell - 2, y0 + cell - 2), 6, fill=c)
            if (ix, iy) in bad:
                d.rounded_rectangle((x0 + 6, y0 + 6, x0 + cell - 7, y0 + cell - 7), 4, outline=(25, 25, 25), width=3)
            lum = 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
            d.text((x0 + cell / 2, y0 + cell / 2), f"{v:+.3f}", anchor="mm", font=font,
                   fill=(25, 25, 25) if lum > 140 else (245, 245, 245))
        d.text((left - 10, top + row * cell + cell / 2), f"{ys[iy]:.1f}", anchor="rm", font=small, fill=(100, 100, 100))
    for ix in range(nx):
        d.text((left + ix * cell + cell / 2, top + ny * cell + 14), f"{xs[ix]:.1f}", anchor="mt", font=small, fill=(100, 100, 100))
    d.text((left, top + ny * cell + 44), f"X/Y mm from probe start · Z mm · range {s['range_mm']:.3f}"
           + (f" · {len(bad)} suspicious" if bad else ""), font=small, fill=(100, 100, 100))
    if s["scatter"]:
        d.text((left, top + ny * cell + 64), f"NOISY: neighbour scatter {s['noise_mm']:.3f} mm "
               f"(limit {NOISE_LIMIT_MM:.2f}) - probe readings unreliable", font=small, fill=(200, 30, 30))
    elif bad:
        d.text((left, top + ny * cell + 64), f"STEP: up to {s['step_mm']:.3f} mm off its neighbours at "
               f"{len(bad)} point(s) (limit {OUTLIER_MM:.2f}) - dirt or a burr under the probe?",
               font=small, fill=(200, 30, 30))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def compose(frame_jpeg: bytes, map_png=None, monitor_png=None, frame_size=None) -> bytes:
    """JPEG of the camera frame with the job monitor (toolpath) beside it, at the frame's height,
    and the height map next to that: under it when the map is wider than tall (e.g. a single
    probed line), beside it otherwise, scaled to fit within the frame's size."""
    from PIL import Image

    frame = Image.open(io.BytesIO(frame_jpeg)).convert("RGB")
    if frame_size and frame.size != tuple(frame_size):
        frame = frame.resize(tuple(frame_size), Image.LANCZOS)
    if monitor_png is not None:
        mon = Image.open(io.BytesIO(monitor_png)).convert("RGB")
        fw, fh = frame.size
        mon = mon.resize((max(1, round(mon.width * fh / mon.height)), fh), Image.LANCZOS)
        both = Image.new("RGB", (fw + mon.width, fh), (255, 255, 255))
        both.paste(frame, (0, 0))
        both.paste(mon, (fw, 0))
        frame = both
    if map_png is None:
        buf = io.BytesIO()
        frame.save(buf, "JPEG", quality=85)
        return buf.getvalue()
    hm = Image.open(io.BytesIO(map_png)).convert("RGB")
    fw, fh = frame.size
    below = hm.width > hm.height
    s = min(fw / hm.width, fh / hm.height)
    hm = hm.resize((max(1, round(hm.width * s)), max(1, round(hm.height * s))), Image.LANCZOS)
    size = (fw, fh + hm.height) if below else (fw + hm.width, fh)
    out = Image.new("RGB", size, (255, 255, 255))
    out.paste(frame, (0, 0))
    out.paste(hm, ((fw - hm.width) // 2, fh) if below else (fw, (fh - hm.height) // 2))
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=85)
    return buf.getvalue()


class HeightMap:
    """Reads the grid once at start-up (idle) and, during a job, while the machine probes a new
    one. Each change updates the PNG and the entities; when the grid is complete (the probe is put
    away, it stopped changing, or the job ended) the job event 'height_map' fires once.

    Only a map probed in the running job is announced and judged. The evidence is the grid
    itself: it differs from the one the machine held before the job and comes back the same
    twice. A reply that lost a line (rows missing from a known map, or a gap between rows) is
    not a new map. A program HA started without leveling probes nothing, so it is not read."""

    def __init__(self, hub, root="/media/makera_companion"):
        self.hub = hub
        self.root = root
        self.grid = None
        self.info = None          # summary() + read_at + path
        self.png = None
        self.task = None
        self._probe_done = asyncio.Event()
        self._probing = False     # the grid changed during this job: a tool change ends the probing
        self._polling = False     # self.task is the job poll, not the start-up read
        self.leveling = None      # the program HA started last: True with leveling, False without
        self._leveling_at = 0.0

    def for_job(self):
        """The PNG if it was read during the running job (or the last one, once it ended)."""
        if not self.info or self.png is None:
            return None
        t = self.hub.tracker
        start = t.job_start if t.job_active else (t.last_job or {}).get("start")
        return self.png if start and self.info["read_at"] >= start else None

    def doc(self):
        return {"height_map_range": self.info["range_mm"] if self.info else None, "height_map": self.info}

    def program_started(self, leveling):
        """HA sent 'play'. Without leveling the machine keeps the map it has: nothing to read."""
        self.leveling, self._leveling_at = bool(leveling), time.time()
        if not leveling:
            self._stop_poll()

    def on_event(self, etype):
        if etype == "started":
            if self.leveling is False and time.time() - self._leveling_at > LEVELING_NOTE_S:
                self.leveling = None        # an old note: this start is someone else's
            if self.leveling is False:
                self._stop_poll()
                return
            self._spawn(self._poll_job())
            self._polling = True
        elif etype == "tool_change" and self._probing:
            self._probe_done.set()
        elif etype in ("finished", "lost"):
            self.leveling = None

    def start(self):
        """Read the map the machine holds, as the 'before' of the next job. Also called when the
        machine comes online, since a read at HA's start fails while it is off."""
        if self.grid is None and not (self.task and not self.task.done()):
            self._spawn(self._read_once())

    def _spawn(self, coro):
        if self.task and not self.task.done():
            self.task.cancel()
        self._polling = False
        self.task = self.hub.hass.async_create_background_task(coro, "makera_companion height map")

    def _stop_poll(self):
        if self._polling and self.task and not self.task.done():
            self.task.cancel()
        self._polling = self._probing = False

    async def stop(self):
        if self.task and not self.task.done():
            self.task.cancel()

    async def _read(self):
        from .client import Session
        async with self.hub.net_lock, Session(self.hub.ip, self.hub.controls_allowed) as s:
            return parse_grid(await s.text(s.grid_frame(), quiet=0.6, timeout=5.0))

    async def _read_once(self):
        try:
            await asyncio.sleep(START_DELAY_S)
            grid = await self._read()
            if grid:
                await self._store(grid, announce=False)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("height map read failed: %s", err)

    async def _poll_job(self):
        start = time.time()
        deadline = start + POLL_FOR_S
        before, last, changed_at, read = self.grid, None, 0.0, None
        self._probe_done.clear()
        self._probing = False
        try:
            while time.time() < deadline and self.hub.tracker.job_active:
                try:
                    grid = read = await self._read()
                    if truncated(grid, last) or truncated(grid, before):
                        _LOGGER.debug("height map reply lost lines: ignored")
                    elif grid and grid != before and grid != last:
                        last, changed_at, self._probing = grid, time.time(), True
                        # a row arrived: time for the next one, as the STABLE_S check below allows
                        deadline = min(start + POLL_MAX_S, max(deadline, changed_at + STABLE_S + 2 * POLL_S))
                        await self._store(grid, announce=False)      # progress in HA, no message yet
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001 - e.g. busy while probing; try again
                    read = None
                    _LOGGER.debug("height map read failed: %s", err)
                if last is not None and (self._probe_done.is_set() or time.time() - changed_at >= STABLE_S):
                    break
                try:
                    await asyncio.wait_for(self._probe_done.wait(), POLL_S)   # one more read, then done
                except TimeoutError:
                    pass
            if last is None or self.info is None:
                return
            final = await self._confirm(read)
            if final is not None and final == before:
                _LOGGER.info("height map: the machine still holds the map from before this job")
                await self._store(final, announce=False)
                return
            if final is not None and final != self.grid:
                await self._store(final, announce=False)
            self.info["confirmed"] = final is not None
            self.hub.height_map_ready(self.info, True)
        finally:
            self._probing = False

    async def _confirm(self, seen):
        """The finished grid, once two reads in a row agree (seen is the poll's last read);
        None if they never do."""
        for _ in range(CONFIRM_READS):
            if seen:
                await asyncio.sleep(CONFIRM_S)
            try:
                grid = await self._read()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("height map read failed: %s", err)
                continue
            if grid and grid == seen:
                return grid
            seen = grid or seen
        _LOGGER.warning("height map: no two reads agreed; the map is shown but not judged")
        return None

    async def _store(self, grid, announce):
        hass = self.hub.hass
        self.grid = grid
        info = summary(grid)
        title = time.strftime("Height map %d.%m %H:%M")
        png = await hass.async_add_executor_job(render_png, grid, title)
        path = os.path.join(self.root, "heightmap", time.strftime("%Y%m%d-%H%M%S") + ".png")
        await hass.async_add_executor_job(_save, path, png)
        info.update(read_at=time.time(), path=path, grid=grid)
        self.info, self.png = info, png
        _LOGGER.info("height map: range %.3f mm, %d suspicious points", info["range_mm"], len(info["outliers"]))
        self.hub.height_map_ready(info, announce)


def _save(path, data):
    d = os.path.dirname(path)
    os.makedirs(d, 0o755, True)
    files = sorted(n for n in os.listdir(d) if n.endswith(".png"))
    for old in files[:-20]:
        os.remove(os.path.join(d, old))
    with open(path, "wb") as f:
        f.write(data)
