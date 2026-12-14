"""Monitor: the running job's toolpath with its progress, like Makera Studio's monitor view.

Where the G-code comes from:
- files uploaded through this integration are kept locally when they are sent;
- any other file is fetched from /sd/gcodes with the Wi-Fi module's file transfer (as the Z1
  timelapse fetches videos), but ONLY while the machine waits at a tool change (state Tool). On
  this machine the Wi-Fi module holds the SD card and streams the playing file to the
  controller, so a transfer during Run could starve the job. Idle is not used either: right
  after 'play' the beacon still says Idle for a moment. The transfer is cancelled between blocks
  as soon as the machine leaves Tool, and gives way when one of the user's controls (stop,
  pause, tool confirmation) waits for the connection.
A cached copy is used at once and checked against the SD listing's size at the next tool change.

Progress comes from the Tier 2 status line: 'P:<line>' is the file line the machine is executing
(every line counts, empty ones too), 'WPos' the tool position. Without Tier 2 the toolpath is
drawn without progress. Parsing and drawing are HA-free; the class runs inside the hub.
"""
import asyncio
import bisect
import io
import logging
import math
import os
import re
import time

_LOGGER = logging.getLogger(__name__)

ARC_STEP_MM = 0.5           # chord length when drawing G2/G3
MAX_SEGMENTS = 600_000      # a larger file is drawn without its tail
MAX_BYTES = 16 * 1024 * 1024
RENDER_MIN_S = 4.0          # at most one new picture this often
CACHE_KEEP = 30
SAFE_STATES = ("Tool",)
FETCH_DELAY_S = 4.0         # after the prompt appears: the wanted-tool read goes first
FETCH_TRIES = 5             # a fetch that gave way to a user command starts again, still in Tool
FETCH_RETRY_S = 2.0
SIZE = (960, 720)
HEADER = 58
# The bed in machine coordinates (MakeraZ1Firmware configZ1.default / configZ1Pro.default): both
# axes home to max (0) and travel to the soft limit -206; anchor1 is Makera Studio's work-origin
# corner at the front left.
BED_X = (-206.0, 0.0)
BED_Y = (-206.0, 0.0)
ANCHOR = (-192.4, -194.3)

_WORD = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")
RAPID, CUT = 0, 1


def _strip(line):
    return re.split(r"[;(]", line, maxsplit=1)[0]     # the firmware's rule: comment from ';' or '(' on


def parse_toolpath(text: str):
    """-> {"segs": [(line, kind, x0, y0, x1, y1)], "lines": n, "box": (xmin, ymin, xmax, ymax)}
    kind RAPID for G0, CUT for G1/G2/G3. Arcs in the XY plane become chords. Z-only moves and
    G28/G30/G53 (machine frame) moves are not drawn. None if nothing moves in XY."""
    segs = []
    x = y = None
    motion, absolute, scale, plane = 0, True, 1.0, 17
    lines = text.splitlines()
    for idx, raw in enumerate(lines, 1):
        words = _WORD.findall(_strip(raw).upper())
        if not words:
            continue
        vals, special = {}, None
        for letter, value in words:
            v = float(value)
            if letter == "G":
                if v in (0, 1, 2, 3):
                    motion = int(v)
                elif v == 90:
                    absolute = True
                elif v == 91:
                    absolute = False
                elif v == 20:
                    scale = 25.4
                elif v == 21:
                    scale = 1.0
                elif v in (17, 18, 19):
                    plane = int(v)
                elif v in (10, 28, 30, 53, 92):
                    special = v
            elif letter in "XYIJR":
                vals[letter] = v * scale
        if special is not None:
            if special in (28, 30, 53):
                x = y = None
            continue
        if "X" not in vals and "Y" not in vals:
            continue
        if absolute:
            nx, ny = vals.get("X", x), vals.get("Y", y)
        else:
            nx = None if x is None else x + vals.get("X", 0.0)
            ny = None if y is None else y + vals.get("Y", 0.0)
        arc = motion in (2, 3) and plane == 17
        full_circle = arc and (vals.get("I") or vals.get("J"))     # same start and end, I/J given
        if x is not None and y is not None and nx is not None and ny is not None and ((nx, ny) != (x, y) or full_circle):
            if arc:
                pts = _arc(x, y, nx, ny, vals, motion == 2)
                for (ax, ay), (bx, by) in zip(pts, pts[1:]):
                    segs.append((idx, CUT, ax, ay, bx, by))
            else:
                segs.append((idx, RAPID if motion == 0 else CUT, x, y, nx, ny))
            if len(segs) >= MAX_SEGMENTS:
                break
        x, y = nx, ny
    if not segs:
        return None
    cuts = [s for s in segs if s[1] == CUT] or segs
    xs = [v for s in cuts for v in (s[2], s[4])]
    ys = [v for s in cuts for v in (s[3], s[5])]
    return {"segs": segs, "lines": len(lines), "box": (min(xs), min(ys), max(xs), max(ys))}


def _arc(x0, y0, x1, y1, vals, cw):
    if "R" in vals and "I" not in vals and "J" not in vals:
        r = vals["R"]
        d = math.hypot(x1 - x0, y1 - y0)
        if d == 0 or abs(r) < d / 2:
            return [(x0, y0), (x1, y1)]
        h = math.sqrt(max(r * r - d * d / 4, 0.0))
        mx, my = (x0 + x1) / 2, (y0 + y1) / 2
        ux, uy = (y0 - y1) / d, (x1 - x0) / d      # left normal of the chord
        sgn = (-1 if cw else 1) * (1 if r > 0 else -1)
        cx, cy = mx + sgn * h * ux, my + sgn * h * uy
    else:
        cx, cy = x0 + vals.get("I", 0.0), y0 + vals.get("J", 0.0)
    r = math.hypot(x0 - cx, y0 - cy)
    a0, a1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
    sweep = a1 - a0
    if cw and sweep >= 0:
        sweep -= 2 * math.pi
    elif not cw and sweep <= 0:
        sweep += 2 * math.pi
    n = max(2, min(720, int(abs(sweep) * r / ARC_STEP_MM) + 1))
    pts = [(cx + r * math.cos(a0 + sweep * i / n), cy + r * math.sin(a0 + sweep * i / n)) for i in range(n)]
    pts.append((x1, y1))
    return pts


def work_offset(status):
    """Machine minus work position (X, Y) from a status, or None."""
    m = (status or {}).get("mpos")
    x, y = (status or {}).get("wpos_x"), (status or {}).get("wpos_y")
    if not m or m[0] is None or m[1] is None or x is None or y is None:
        return None
    return (m[0] - x, m[1] - y)


def render(tp, line_now=None, pos=None, header=(), size=SIZE, wco=None):
    """PNG: rapids faint, cuts to do grey, cuts done blue, a red ring at the tool position; on the
    right the bed with the job's cutting area on it (wco = machine minus work X/Y)."""
    from PIL import Image, ImageDraw, ImageFont

    w, h = size
    img = Image.new("RGB", size, (255, 255, 255))
    d = ImageDraw.Draw(img)
    try:
        big, small = ImageFont.load_default(size=20), ImageFont.load_default(size=15)
    except TypeError:
        big = small = ImageFont.load_default()
    xmin, ymin, xmax, ymax = tp["box"]
    pad = 24
    panel = round(w * 0.24)
    _bed(d, (w - panel, HEADER, w, h), tp["box"], pos, wco, small)
    w -= panel                                         # the toolpath gets the rest
    sx = (w - 2 * pad) / max(xmax - xmin, 1e-6)
    sy = (h - HEADER - 2 * pad) / max(ymax - ymin, 1e-6)
    s = min(sx, sy)
    ox = pad + ((w - 2 * pad) - (xmax - xmin) * s) / 2 - xmin * s
    oy = HEADER + pad + ((h - HEADER - 2 * pad) - (ymax - ymin) * s) / 2 + ymax * s

    def p(x, y):
        return (ox + x * s, oy - y * s)

    segs = tp["segs"]
    ncut = sum(1 for g in segs if g[1] == CUT)
    width = 2 if ncut < 20000 else 1
    done_upto = bisect.bisect_left([g[0] for g in segs], line_now) if line_now else 0
    for i, (_line, kind, x0, y0, x1, y1) in enumerate(segs):
        if kind == RAPID:
            d.line([p(x0, y0), p(x1, y1)], fill=(214, 219, 226), width=1)
        elif i >= done_upto:
            d.line([p(x0, y0), p(x1, y1)], fill=(160, 170, 184), width=width)
    for _line, kind, x0, y0, x1, y1 in segs[:done_upto]:
        if kind == CUT:
            d.line([p(x0, y0), p(x1, y1)], fill=(21, 101, 192), width=width + 1)
    if pos and pos[0] is not None and pos[1] is not None:
        cx, cy = p(pos[0], pos[1])
        cx, cy = min(max(cx, 6), w - 6), min(max(cy, HEADER + 6), h - 6)
        d.ellipse([cx - 9, cy - 9, cx + 9, cy + 9], outline=(255, 255, 255), width=4)
        d.ellipse([cx - 7, cy - 7, cx + 7, cy + 7], outline=(211, 47, 47), width=3)
        d.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill=(211, 47, 47))
    w = size[0]
    d.line([(0, HEADER - 1), (w, HEADER - 1)], fill=(230, 232, 236))
    for i, text in enumerate(header[:2]):
        d.text((14, 8 + i * 26), text, font=big if i == 0 else small, fill=(25, 25, 25) if i == 0 else (90, 90, 90))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _bed(d, area, box, pos, wco, font):
    """The bed (machine coordinates) with the job's cutting area and the tool on it."""
    left, top, right, bottom = area
    d.line([(left, top), (left, bottom)], fill=(230, 232, 236))
    pad = 14
    bw, bh = BED_X[1] - BED_X[0], BED_Y[1] - BED_Y[0]
    s = (right - left - 2 * pad) / bw
    ox, oy = left + pad, top + 34

    def p(x, y):                                       # machine X/Y -> pixels, +Y up (back at the top)
        return (ox + (x - BED_X[0]) * s, oy + (BED_Y[1] - y) * s)

    d.text((ox, top + 10), "Bed", font=font, fill=(25, 25, 25))
    d.rectangle([p(BED_X[0], BED_Y[1]), p(BED_X[1], BED_Y[0])], outline=(160, 170, 184), width=2)
    ax, ay = p(*ANCHOR)
    d.line([(ax, ay), (ax + 10, ay)], fill=(160, 170, 184), width=2)
    d.line([(ax, ay), (ax, ay - 10)], fill=(160, 170, 184), width=2)
    xmin, ymin, xmax, ymax = box
    lines = [f"Area {xmax - xmin:.1f} x {ymax - ymin:.1f} mm", f"X {xmin:.1f} .. {xmax:.1f}",
             f"Y {ymin:.1f} .. {ymax:.1f}"]
    colour = (90, 90, 90)
    if wco is None:
        lines += ["on the bed: needs", "Tier 2 status"]
    else:
        mx0, my0, mx1, my1 = xmin + wco[0], ymin + wco[1], xmax + wco[0], ymax + wco[1]
        inside = BED_X[0] <= mx0 and mx1 <= BED_X[1] and BED_Y[0] <= my0 and my1 <= BED_Y[1]
        edge = (21, 101, 192) if inside else (211, 47, 47)
        c0 = p(max(mx0, BED_X[0]), min(my1, BED_Y[1]))
        c1 = p(min(mx1, BED_X[1]), max(my0, BED_Y[0]))
        if c0[0] <= c1[0] and c0[1] <= c1[1]:
            cx, cy = (c0[0] + c1[0]) / 2, (c0[1] + c1[1]) / 2          # a tiny area still shows
            c0 = (min(c0[0], cx - 3), min(c0[1], cy - 3))
            c1 = (max(c1[0], cx + 3), max(c1[1], cy + 3))
            d.rectangle([c0, c1], fill=(187, 222, 251) if inside else (255, 205, 210), outline=edge, width=2)
        ox0, oy0 = p(max(min(wco[0], BED_X[1]), BED_X[0]), max(min(wco[1], BED_Y[1]), BED_Y[0]))
        d.line([(ox0 - 6, oy0), (ox0 + 6, oy0)], fill=(25, 25, 25), width=1)     # work origin
        d.line([(ox0, oy0 - 6), (ox0, oy0 + 6)], fill=(25, 25, 25), width=1)
        if pos and pos[0] is not None and pos[1] is not None:
            tx, ty = p(pos[0] + wco[0], pos[1] + wco[1])
            d.ellipse([tx - 4, ty - 4, tx + 4, ty + 4], fill=(211, 47, 47))
        lines += ["origin (machine)", f"X {wco[0]:.1f}  Y {wco[1]:.1f}"]
        if not inside:
            lines.append("OUTSIDE THE TRAVEL")
            colour = (211, 47, 47)
    y = oy + bh * s + 12
    for i, text in enumerate(lines):
        d.text((ox, y + i * 20), text, font=font, fill=colour if i == len(lines) - 1 and colour != (90, 90, 90)
               else (25, 25, 25) if i == 0 else (90, 90, 90))


def header_lines(name, status, tp, eta=None):
    line = (status or {}).get("played_lines")
    pct = (status or {}).get("progress")
    first = name or "?"
    if isinstance(pct, (int, float)):
        first += f"  ·  {pct:.0f} %"
    if isinstance(line, int) and tp:
        first += f"  ·  line {line}/{tp['lines']}"
    if status is None:
        second = "No progress: turn on Tier 2 status in the options"
    else:
        parts = []
        if eta:
            parts.append("done ~" + eta)
        if status.get("wpos_x") is not None and status.get("wpos_y") is not None:
            parts.append(f"X {status['wpos_x']:.2f}  Y {status['wpos_y']:.2f}"
                         + (f"  Z {status['wpos_z']:.2f}" if status.get("wpos_z") is not None else ""))
        if isinstance(status.get("tool"), int):
            parts.append(f"T{status['tool']}")
        second = "  ·  ".join(parts)
    return (first, second)


def _analyse(data: bytes):
    from .jobplan import tool_changes
    from .protocol import parse_tools
    text = data.decode("utf-8", "replace")
    return parse_toolpath(text), parse_tools(text), tool_changes(text)


class Monitor:
    def __init__(self, hub, cache_dir):
        self.hub = hub
        self.cache_dir = cache_dir
        self.name = None          # the job's file (base name)
        self.tp = None
        self.size = None          # size of the G-code the toolpath came from
        self.verified = False     # size checked against the SD listing
        self.png = None
        self.tools = {}
        self.changes = []         # [(line, tool)] tool changes in the file
        self.updated = 0.0
        self._render_task = None
        self.wco = None              # machine minus work X/Y, from Tier 2 (last known)
        self._fetch_task = None
        self._pending = False

    # ---------------------------------------------------------------- inputs
    def for_job(self):
        return self.png if self.name and self.png is not None else None

    async def remember(self, name, data: bytes):
        """A file this integration uploaded: keep it, so no transfer is ever needed."""
        await self.hub.hass.async_add_executor_job(self._save, name, data)
        if name == self.name:
            await self._load(name, data, verified=True)

    def on_file(self, name):
        """The machine plays /sd/gcodes/<name> (from the job details)."""
        if not name:
            return
        if name == self.name:
            if (self.tools or self.changes) and self.hub.jobinfo:
                self.hub.jobinfo.set_tools(name, self.tools, self.changes)
            return
        self.name, self.tp, self.png, self.size, self.verified, self.tools = name, None, None, None, False, {}
        self.changes = []
        self.hub.hass.async_create_background_task(self._open(name), "makera_companion monitor open")

    def on_state(self, state):
        if state in SAFE_STATES and self.name and not self.verified:
            if not (self._fetch_task and not self._fetch_task.done()):
                self._fetch_task = self.hub.hass.async_create_background_task(
                    self._fetch_loop(self.name), "makera_companion monitor fetch")

    def on_event(self, etype):
        if etype == "started":
            self.verified = False             # the SD copy may have changed since the last run
            self.on_state(self.hub.tracker.state)

    def on_status(self):
        if self.tp is not None:
            self._schedule()

    async def stop(self):
        for t in (self._render_task, self._fetch_task):
            if t and not t.done():
                t.cancel()

    # ---------------------------------------------------------------- work
    async def _open(self, name):
        data = await self.hub.hass.async_add_executor_job(self._read_cached, name)
        if data is not None and name == self.name:
            await self._load(name, data, verified=False)
        self.on_state(self.hub.tracker.state)

    async def _load(self, name, data, verified):
        tp, tools, changes = await self.hub.hass.async_add_executor_job(_analyse, data)
        if name != self.name:
            return
        self.tp, self.size, self.verified, self.tools, self.changes = tp, len(data), verified, tools, changes
        if self.hub.jobinfo:
            self.hub.jobinfo.set_tools(name, tools, changes)
        if tp is None:
            _LOGGER.info("monitor: %s has no XY moves to draw", name)
            return
        _LOGGER.info("monitor: %s, %d segments", name, len(tp["segs"]))
        self._schedule(now=True)

    def _keep_going(self, name):
        return lambda: (self.hub.controls_allowed() and self.hub.tracker.state in SAFE_STATES
                        and self.name == name and not self.hub.controls.waiting)

    async def _fetch_loop(self, name):
        await asyncio.sleep(FETCH_DELAY_S)
        for _ in range(FETCH_TRIES):
            if self.verified or self.name != name or self.hub.tracker.state not in SAFE_STATES:
                return
            await self._fetch(name)
            if self.verified:
                return
            await asyncio.sleep(FETCH_RETRY_S)

    async def _fetch(self, name):
        from .client import GCODES_DIR, Md5Mismatch, Session, TransferError
        go = self._keep_going(name)
        try:
            async with self.hub.net_lock, Session(self.hub.ip, self.hub.controls_allowed) as s:
                if not go():
                    return
                listed = {n: size for n, size, _stamp in await s.listing(GCODES_DIR)}
                size = listed.get(name)
                if size is None:
                    _LOGGER.info("monitor: %s is not in %s", name, GCODES_DIR)
                    self.verified = True
                    return
                if size == self.size:
                    self.verified = True
                    return
                if size > MAX_BYTES:
                    _LOGGER.info("monitor: %s is too large to fetch (%d bytes)", name, size)
                    self.verified = True
                    return
                if not go():
                    return
                buf = io.BytesIO()
                t0 = time.time()
                try:
                    await s.download_gcode(name, buf, go)
                except Md5Mismatch as err:      # the machine's MD5 is not reliable (docs/PROTOCOL.md)
                    if err.size != size:
                        raise
                data = buf.getvalue()
                if len(data) != size:
                    raise TransferError(f"got {len(data)} of {size} bytes")
                _LOGGER.info("monitor: fetched %s (%d bytes) in %.1f s", name, size, time.time() - t0)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - tried again at the next safe moment
            _LOGGER.debug("monitor: fetch of %s stopped: %s", name, err)
            return
        await self.hub.hass.async_add_executor_job(self._save, name, data)
        if name == self.name:
            await self._load(name, data, verified=True)

    def _schedule(self, now=False):
        if self._render_task and not self._render_task.done():
            self._pending = True
            return
        self._render_task = self.hub.hass.async_create_background_task(
            self._render(0.0 if now else max(0.0, RENDER_MIN_S - (time.time() - self.updated))),
            "makera_companion monitor render")

    async def _render(self, delay):
        await asyncio.sleep(delay)
        while True:
            self._pending = False
            tp, name = self.tp, self.name
            if tp is None:
                return
            st = self.hub.status if (self.hub.tier2 and self.hub.tier2.fresh()) else None
            line = st.get("played_lines") if st else None
            pos = (st.get("wpos_x"), st.get("wpos_y")) if st else None
            self.wco = work_offset(st) or self.wco          # the last known work origin
            eta = None
            if st and st.get("eta") is not None:
                from homeassistant.util import dt as dt_util
                eta = dt_util.as_local(st["eta"]).strftime("%H:%M")
            png = await self.hub.hass.async_add_executor_job(
                render, tp, line if isinstance(line, int) and line > 0 else None, pos,
                header_lines(name, st, tp, eta), SIZE, self.wco)
            if name != self.name:
                return
            self.png, self.updated = png, time.time()
            self.hub.notify()
            if not self._pending:
                return
            await asyncio.sleep(RENDER_MIN_S)

    # ---------------------------------------------------------------- cache
    def _path(self, name):
        return os.path.join(self.cache_dir, name)

    def _read_cached(self, name):
        try:
            with open(self._path(name), "rb") as f:
                return f.read(MAX_BYTES + 1)
        except OSError:
            return None

    def drop_cached(self, name):
        """Executor: the cached copy no longer matches the SD card."""
        try:
            os.remove(self._path(name))
        except OSError:
            pass

    def _save(self, name, data):
        os.makedirs(self.cache_dir, 0o755, True)
        with open(self._path(name), "wb") as f:
            f.write(data)
        files = sorted((os.path.getmtime(self._path(n)), n) for n in os.listdir(self.cache_dir))
        for _t, old in files[:-CACHE_KEEP]:
            try:
                os.remove(self._path(old))
            except OSError:
                pass

