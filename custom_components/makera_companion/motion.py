"""Motion guard: walk a program (or one manual move) from the machine's real position before
anything is sent, and refuse moves that can hit something. HA-free.

Coordinates: X/Y in machine coordinates (MPos), Z as work Z (copper = Z0 after the Z probe).
By default everything outside the board outline counts as tall (fences, screws, the tool sensor), so below
the machine's top the head may only move or descend over the board.

What the firmware does on its own (MakeraZ1Firmware, ATCHandler.cpp):
- M6 to another tool (manual changer): Z up to clearance, measure on the sensor, Z back to
  clearance, then back to the X/Y where M6 was issued. M6 to the active tool does nothing.
- M495 (Z probe + leveling, no P): ends over the last probe point, not at clearance.
- G28: Z up to clearance first, then the clearance X/Y (the park position).
"""
from functools import lru_cache
import json
import math
import re

DEFAULTS = {
    "safe_top_mz": -2.0,        # machine Z at or above this is above everything on the bed
    "clearance_z": -1.0,        # the firmware's clearance Z (G28, tool change)
    "park": [-11.6, -14.6],     # the firmware's clearance X/Y (G28)
    "keepouts": [],             # [{"name", "x", "y", "r"}] in machine X/Y: named in refusals
    "obstacles": [],
    "off_board": "tall",
    "obstacle_margin_mm": 2.0,
    "board": [100.0, 150.0],    # default board size at G54 0,0 when none is recorded
    "travel_min_work_z": 1.0,   # G0 X/Y moves below the top: at least this high over the board
    "rapid_min_work_z": 1.0,    # no G0 ends lower than this over the board
    "max_depth_mm": 3.0,        # nothing below work Z -max_depth
    "max_lower_feed": 300.0,    # safe_lower feed limit (mm/min)
    "camera": None,             # board scan: {"h": 9 numbers, "size": [w, h], "y_range": [lo, hi]}
}
ALLOWED_G = {0, 1, 2, 3, 4, 17, 21, 28, 40, 49, 53, 54, 61, 64, 80, 90, 94}
# Firmware motion that is not modelled (probing, ATC, leveling, rotation, relative / inch / offsets).
# Compared by the whole number, so M495.3 or M490.2 is refused like M495 or M490.
REFUSED_M = set(range(490, 500)) | {370, 371, 372, 373, 374, 375, 376, 380, 381}
# M-codes known not to move the machine on their own (M6 is modelled). Anything else is refused.
ALLOWED_M = {2, 3, 5, 6, 7, 8, 9, 30, 331, 332, 400, 600, 801, 802, 811, 812, 821, 822, 851, 852}
NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)"     # one way to match a number: no backtracking on a bad line
_WORD = re.compile(rf"([A-Z])\s*({NUM})")
_COMMENT = re.compile(r"[;(].*")       # the firmware ignores everything from the first ';' or '('
_PLAIN = re.compile(rf"(?:\s*[A-Z]\s*{NUM})*\s*%?\s*$")     # G-code words only (or the '%' of a tape)

ARC_STEP_MM = 0.1
MAX_TRACE = 150_000          # moves kept for the picture; a longer program is checked in full


class MotionError(Exception):
    """A refused move: line number (1-based, None for a manual move), the line and why."""

    def __init__(self, reason, line_no=None, line=None):
        where = f"line {line_no} '{line.strip()}': " if line_no else ""
        super().__init__(where + reason)
        self.reason, self.line_no, self.line = reason, line_no, line
        self.sim = None              # the Sim that refused it (for the picture)


class Model:
    def __init__(self, data=None):
        d = dict(DEFAULTS)
        if data:
            unknown = set(data) - set(DEFAULTS)
            if unknown:
                raise ValueError(f"unknown machine.json keys: {', '.join(sorted(unknown))}")
            d.update(data)
        self.safe_top = float(d["safe_top_mz"])
        self.clearance_z = float(d["clearance_z"])
        if self.clearance_z < self.safe_top:
            raise ValueError("clearance_z must be at or above safe_top_mz")
        self.park = (float(d["park"][0]), float(d["park"][1]))
        self.keepouts = []
        for k in d["keepouts"]:
            self.keepouts.append({"name": str(k["name"]), "x": float(k["x"]), "y": float(k["y"]),
                                  "r": float(k["r"])})
        self.margin = float(d["obstacle_margin_mm"])
        if d["off_board"] not in ("tall", "clear") or not math.isfinite(self.margin) or self.margin < 0:
            raise ValueError("expected off_board tall or clear and a non-negative obstacle margin")
        self.clear = d["off_board"] == "clear"
        self.obstacles = []
        for item in d["obstacles"]:
            keys = ("x", "y", "r") if "r" in item else ("x0", "y0", "x1", "y1")
            shape = {k: float(item[k]) for k in (*keys, "top_mz")}
            if (not all(math.isfinite(v) for v in shape.values()) or shape.get("r", 1) <= 0
                    or ("r" not in shape and (shape["x0"] > shape["x1"] or shape["y0"] > shape["y1"]))):
                raise ValueError("invalid obstacle dimensions")
            self.obstacles.append(dict(shape, name=str(item["name"])))
        self.board_size = (float(d["board"][0]), float(d["board"][1]))
        self.travel_min = float(d["travel_min_work_z"])
        self.rapid_min = float(d["rapid_min_work_z"])
        self.max_depth = float(d["max_depth_mm"])
        self.max_lower_feed = float(d["max_lower_feed"])
        if min(self.board_size) <= 0 or self.max_depth < 0 or self.travel_min < 0 or self.rapid_min < 0:
            raise ValueError("board size, depths and heights must be positive")
        self.camera = d["camera"]            # checked by boardscan.Calib when a scan is asked for
        if self.camera is not None and not (isinstance(self.camera, dict) and "h" in self.camera):
            raise ValueError("camera must be an object with the matrix h")

    @classmethod
    def from_json(cls, text):
        return cls(json.loads(text))

    def keepout_at(self, x, y):
        for k in self.keepouts:
            if math.hypot(x - k["x"], y - k["y"]) <= k["r"]:
                return k["name"]
        return None


class Board:
    """The board outline in machine X/Y."""

    def __init__(self, x0, y0, x1, y1, name=None):
        self.x0, self.y0, self.x1, self.y1 = min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)
        self.name = name

    @classmethod
    def at_origin(cls, wco, size, x=0.0, y=0.0, name=None):
        """A board of `size` whose lower-left corner is at work (x, y) of the current G54."""
        return cls(wco[0] + x, wco[1] + y, wco[0] + x + size[0], wco[1] + y + size[1], name)

    def contains(self, x, y):
        eps = 1e-6
        return self.x0 - eps <= x <= self.x1 + eps and self.y0 - eps <= y <= self.y1 + eps

    def as_list(self):
        return [round(v, 4) for v in (self.x0, self.y0, self.x1, self.y1)]


class Pos:
    """Where the head may be: an X/Y region (a point, or the leveling area), work Z, at the top."""
    __slots__ = ("region", "z", "top")

    def __init__(self, region, z, top):
        self.region, self.z, self.top = region, z, top

    def corners(self):
        x0, y0, x1, y1 = self.region
        return [(x0, y0), (x1, y0), (x0, y1), (x1, y1)]

    def point(self):
        x0, y0, x1, y1 = self.region
        return ((x0 + x1) / 2, (y0 + y1) / 2) if (x0, y0) != (x1, y1) else (x0, y0)


def _fmt(x, y):
    return f"MPos({x:.1f},{y:.1f})"


def tool_sizes(text):
    """Tool number to tip radius and radial growth per mm of depth."""
    sizes = {}
    for line in text.splitlines():
        match = re.match(r"\s*\(T(\d+)(?:\s*:|\s+)(.*)", line, re.I)
        if match:
            number, desc = match.groups()
        elif line.startswith(";@MKR|TOOL|"):
            fields = dict(p.split("=", 1) for p in line.strip().split("|") if "=" in p)
            number, desc = fields.get("number", ""), fields.get("name", "")
            if not number.isdigit():
                continue
        else:
            continue
        diameter = re.search(rf"\bD\s*=\s*({NUM})", desc, re.I) or re.search(rf"({NUM})\s*mm\b", desc, re.I)
        angle = re.search(rf"({NUM})\s*(?:deg|°)", desc, re.I)
        if not diameter or not 0 < float(diameter[1]) <= 400:
            continue
        slope = 0.0
        if re.search(r"\bV[- ]?bit", desc, re.I):
            if not angle or not 0 < float(angle[1]) < 180:
                continue
            slope = math.tan(math.radians(float(angle[1]) / 2))
        sizes.setdefault(int(number), (float(diameter[1]) / 2, slope))
    return sizes


# Machine coordinates in tenths of a millimetre. One integer per row, one bit per cell.
SCALE = 10
OFFSET = 10000


@lru_cache(maxsize=256)
def _disc(radius):
    """Row extents, allowing half a sample step and half a cell diagonal for rounding."""
    r = radius * SCALE + 1.25
    return [(dy, int(math.sqrt(r * r - dy * dy))) for dy in range(-int(r), int(r) + 1)]


class Cuts:
    def __init__(self, saved=()):
        self.rows = {}
        for y, shift, bits in saved:
            value = int(bits, 16)
            if not 0 <= shift < 2 * OFFSET or value <= 0 or value.bit_length() + shift > 2 * OFFSET:
                raise ValueError("invalid cut record")
            self.rows[y] = value << shift

    def snapshot(self):
        rows = []
        for y, bits in self.rows.items():
            shift = (bits & -bits).bit_length() - 1
            rows.append([y, shift, format(bits >> shift, "x")])
        return rows

    def merged(self, other):
        result = Cuts()
        result.rows = self.rows.copy()
        for y, bits in other.rows.items():
            result.rows[y] = result.rows.get(y, 0) | bits
        return result

    def spans(self):
        for y, bits in self.rows.items():
            while bits:
                start = (bits & -bits).bit_length() - 1
                end = ((bits + (1 << start)) & ~bits).bit_length() - 1
                yield (start - OFFSET) / SCALE, y / SCALE, (end - OFFSET) / SCALE
                bits &= bits + (1 << start)

    def stamp(self, x, y, radius, previous, end_x=None):
        """Include cells within half a sample step of the swept disc, allowing for rounding."""
        cx, cy = round(x * SCALE) + OFFSET, round(y * SCALE)
        ex = cx if end_x is None else round(end_x * SCALE) + OFFSET
        left, width = min(cx, ex), abs(cx - ex) + 1
        for dy, dx in _disc(radius):
            mask = ((1 << (2 * dx + width)) - 1) << (left - dx)
            row = cy + dy
            if previous and previous.rows.get(row, 0) & mask:
                return True
            self.rows[row] = self.rows.get(row, 0) | mask
        return False


def _crosses(shape, start, end):
    """Intersect a line segment with a circle or an axis-aligned rectangle."""
    x, y = start
    dx, dy = end[0] - x, end[1] - y
    if "r" in shape:
        x, y = x - shape["x"], y - shape["y"]
        t = max(0, min(1, -(x * dx + y * dy) / (dx * dx + dy * dy or 1)))
        return math.hypot(x + t * dx, y + t * dy) <= shape["r"]
    lo, hi = 0, 1
    for origin, delta, low, high in ((x, dx, shape["x0"], shape["x1"]),
                                     (y, dy, shape["y0"], shape["y1"])):
        if delta == 0:
            if not low <= origin <= high:
                return False
        else:
            a, b = (low - origin) / delta, (high - origin) / delta
            lo, hi = max(lo, min(a, b)), min(hi, max(a, b))
    return lo <= hi


class Sim:
    """Walk G-code from a real status. status: mpos [x, y, z], wpos_x/y/z, tool."""

    def __init__(self, model, board, status, level_area=None, level_height=5.0, previous=None, overlap=False):
        mpos = status.get("mpos")
        w = [status.get(k) for k in ("wpos_x", "wpos_y", "wpos_z")]
        if not mpos or None in mpos or None in w:
            raise MotionError("the machine's position is unknown (no MPos/WPos in its status)")
        self.m, self.board = model, board
        # Keep just the inputs needed for a partial replay, independent of the capped picture trace.
        self.initial = (model, board, dict(status, mpos=tuple(mpos)), level_area, level_height)
        self.first_cut = self.last_cut = None
        self.prompts = {0: (status.get("tool"), 0)} if level_area and status.get("tool") != 0 else {}
        self.wco = (mpos[0] - w[0], mpos[1] - w[1])
        self.zoff = mpos[2] - w[2]                  # G54 Z + tool length offset of the active tool
        self.tool = status.get("tool")
        if level_area:                              # after M495: over the leveling area, Z0 re-probed
            x0, y0, x1, y1 = level_area
            self.pos = Pos((x0 + self.wco[0], y0 + self.wco[1], x1 + self.wco[0], y1 + self.wco[1]),
                           level_height, False)
            self.zoff = None                        # the probe tool's offset, not known here
            self.tool = 0                           # M495 changes to the probe (T0) first
        else:
            self.pos = Pos((mpos[0], mpos[1], mpos[0], mpos[1]), w[2], mpos[2] >= model.safe_top)
        self.abs, self.motion, self.last_t = True, None, None
        self.min_z = None
        self.start = self.pos
        self.trace = None            # a list to record moves into (the motion check picture)
        self.attempt = None          # the move being checked: (line_no, kind, from Pos, to Pos, arc)
        self.moves = 0
        self.previous, self.overlap = previous or Cuts(), overlap
        self.cuts, self.tools, self.unknown, self.hit = Cuts(), {}, set(), None
        if level_area:
            self._level_check()

    def _level_check(self):
        """The probe comes down all over the leveling area, also when the program then starts
        with a tool change (which leaves from the top and is not checked as a move)."""
        bad = self._inside(self.pos.corners())
        if bad:
            raise MotionError(self._outside_reason("the leveling area", bad))
        x0, y0, x1, y1 = self.pos.region
        for obstacle in self.m.obstacles + self.m.keepouts:
            label = "keep-out" if obstacle.get("top_mz") is None else "obstacle"
            if "r" in obstacle:
                near = (max(x0, min(obstacle["x"], x1)), max(y0, min(obstacle["y"], y1)))
                crosses = _crosses(obstacle, near, near)
            else:
                crosses = (x0 <= obstacle["x1"] and x1 >= obstacle["x0"]
                           and y0 <= obstacle["y1"] and y1 >= obstacle["y0"])
            if crosses:
                raise MotionError(f"the leveling area reaches {label} '{obstacle['name']}'")

    def _err(self, reason, line_no, line):
        e = MotionError(reason, line_no, line)
        e.sim = self
        return e

    # ------------------------------------------------------------------ one move
    def _inside(self, pts):
        for x, y in pts:
            if not self.board.contains(x, y):
                return (x, y)
        return None

    def _outside_reason(self, what, pt):
        k = self.m.keepout_at(*pt)
        return f"{what} at {_fmt(*pt)} is outside the board" + (f" (in keep-out '{k}')" if k else "")

    def _obstacles(self, a, b, arc, err):
        points = arc or [a.point(), b.point()]
        for obstacle in self.m.obstacles + self.m.keepouts:
            limit = obstacle.get("top_mz")
            label = "keep-out" if limit is None else "obstacle"
            if limit is not None:
                limit += self.m.margin
            # A leveling area leaves the start uncertain. Check its whole swept box.
            if a.region[:2] != a.region[2:]:
                xs, ys = zip(*(a.corners() + points))
                box = dict(x0=min(xs), x1=max(xs), y0=min(ys), y1=max(ys))
                if "r" in obstacle:
                    x, y = obstacle["x"], obstacle["y"]
                    near = (max(min(xs), min(x, max(xs))), max(min(ys), min(y, max(ys))))
                    crosses = _crosses(obstacle, near, near)
                else:
                    crosses = all(box[k+"0"] <= obstacle[k+"1"] and box[k+"1"] >= obstacle[k+"0"]
                                  for k in "xy")
                if crosses:
                    raise err(f"uncertain leveling position near {label} '{obstacle['name']}'")
                continue
            for i, (start, end) in enumerate(zip(points, points[1:])):
                if limit is not None and self.zoff is not None and None not in (a.z, b.z):
                    dz = (b.z - a.z) / (len(points) - 1)
                    z = self.zoff + a.z + i * dz
                    if min(z, z + dz) > limit:
                        continue
                    if max(z, z + dz) > limit:
                        t = (limit - z) / dz
                        cross = tuple(u + (v - u) * t for u, v in zip(start, end))
                        if dz > 0:
                            end = cross
                        else:
                            start = cross
                if _crosses(obstacle, start, end):
                    raise err(f"insufficient clearance over {label} '{obstacle['name']}'")

    def _cut(self, a, b, arc, err, line_no):
        if min(a.z or 0, b.z or 0) >= 0:
            return
        if self.first_cut is None:
            self.first_cut = line_no
        self.last_cut = line_no
        size = self.tools.get(self.tool)
        if size is None:
            self.unknown.add(f"T{self.tool}" if self.tool is not None else "active tool")
        tip, slope = size or (0, 0)
        points = arc or [a.point(), b.point()]
        za, zb = a.z or 0, b.z or 0
        previous = None if self.overlap else self.previous
        dz = (zb - za) / (len(points) - 1)
        for i, ((x, y), (u, v)) in enumerate(zip(points, points[1:])):
            z = za + i * dz
            if min(z, z + dz) >= 0:
                continue
            lo = -z / dz if z > 0 else 0
            hi = -z / dz if z + dz > 0 else 1
            # On horizontal passes a whole row can be marked in one operation.
            # Fall back to walking it in order to locate the first refusal.
            if y == v and dz == 0:
                radius = tip - slope * z
                if (max(abs(x), abs(u), abs(y)) + radius <= 999
                        and self.board.contains(min(x, u) - radius, y - radius)
                        and self.board.contains(max(x, u) + radius, y + radius)
                        and not self.cuts.stamp(x, y, radius, previous, u)):
                    continue
            n = max(1, math.ceil(math.hypot(u - x, v - y) * (hi - lo) * SCALE))
            for j in range(n + 1):
                t = lo + (hi - lo) * j / n
                px, py = x + t * (u - x), y + t * (v - y)
                radius = tip + slope * max(0, -z - t * dz)
                if not (self.board.contains(px - radius, py - radius)
                        and self.board.contains(px + radius, py + radius)):
                    self.hit = (px, py)
                    raise err(f"tool edge outside the board at {_fmt(px, py)} (radius {radius:.3f} mm)")
                if max(abs(px), abs(py)) + radius > 999:
                    raise err("cut outside the machine grid")
                if self.cuts.stamp(px, py, radius, previous):
                    self.hit = (px, py)
                    raise err(f"cut overlaps an earlier cut at {_fmt(px, py)}")

    def move(self, kind, x=None, y=None, z=None, machine=False, arc=None, line_no=None, line=None):
        """kind 0 = rapid, 1 = feed. x/y/z: work coordinates, or machine with machine=True."""
        a = self.pos
        err = lambda r: self._err(r, line_no, line)   # noqa: E731
        if x is not None or y is not None or arc:
            ax, ay = a.point()
            mx = (x if machine else x + self.wco[0]) if x is not None else ax
            my = (y if machine else y + self.wco[1]) if y is not None else ay
            region = (mx, my, mx, my)
            xy_change = a.region != region or bool(arc)      # a full circle ends where it starts
        else:
            region, xy_change = a.region, False
        if z is not None:
            if machine:
                top = z >= self.m.safe_top
                bz = (z - self.zoff) if self.zoff is not None else (None if top else None)
                if not top and bz is None:
                    raise err("a G53 Z below the top after a tool change: height over the board unknown")
            else:
                bz = z
                top = self.zoff is not None and z + self.zoff >= self.m.safe_top
        else:
            bz, top = a.z, a.top
        b = Pos(region, bz, top)
        self.attempt = (line_no, kind, a, b, arc)
        if bz is not None and not top and bz < -self.m.max_depth:
            raise err(f"work Z {bz:.3f} is below the deepest allowed cut (-{self.m.max_depth:g} mm)")
        down = (not b.top) and (a.top or a.z is None or (b.z is not None and b.z < a.z))
        if xy_change and not (a.top and b.top):
            pts = a.corners() + b.corners()
            if arc:
                pts += arc
            bad = self._inside(pts)
            if bad and (not self.m.clear or self.zoff is None or down):
                raise err(self._outside_reason("a move below the machine's top", bad))
            if kind == 0:
                for p in (a, b):
                    if not p.top and (p.z is None or p.z < self.m.travel_min):
                        h = "unknown" if p.z is None else f"{p.z:.3f}"
                        raise err(f"a rapid X/Y move at work Z {h} (below Z{self.m.travel_min:g} over the board)")
        if down:
            bad = self._inside(b.corners())
            if bad:
                raise err(self._outside_reason("a descent", bad))
            if kind == 0 and b.z is not None and b.z < self.m.rapid_min:
                raise err(f"a rapid down to work Z {b.z:.3f} (rapids stop at Z{self.m.rapid_min:g} over the board)")
        if (xy_change or down) and not (a.top and b.top) and (self.m.obstacles or self.m.keepouts):
            self._obstacles(a, b, arc, err)
        if kind == 1 and line_no is not None:
            self._cut(a, b, arc, err, line_no)
        if not b.top and b.z is not None:
            self.min_z = b.z if self.min_z is None else min(self.min_z, b.z)
        if self.trace is not None and len(self.trace) < MAX_TRACE:
            self.trace.append(self.attempt)
        self.moves += 1
        self.attempt = None
        self.pos = b

    # ------------------------------------------------------------------ firmware moves
    def _jump(self, b, line_no):
        """A firmware move that is not checked (it goes up first): recorded as a rapid."""
        if self.trace is not None and len(self.trace) < MAX_TRACE:
            self.trace.append((line_no, 0, self.pos, b, None))
        self.moves += 1
        self.pos = b

    def tool_change(self, tool, line_no=None):
        if tool is None or tool == self.tool:
            return                                   # same tool: the firmware does nothing
        # A repeated target cannot locate the stopped file on its own.
        self.prompts[tool] = (self.tool, line_no) if tool not in self.prompts else None
        self._jump(Pos(self.pos.region, None, True), line_no)  # measured at the sensor, back over the same X/Y at the top
        self.tool, self.zoff = tool, None

    def g28(self, line_no=None):
        x, y = self.m.park
        self._jump(Pos(self.pos.region, None, True), line_no)
        self._jump(Pos((x, y, x, y), None, True), line_no)

    # ------------------------------------------------------------------ a program
    def run(self, gcode, *, through_line=None):
        self.tools = tool_sizes(gcode)
        prev = None
        for no, raw in enumerate(gcode.splitlines(), 1):
            if through_line is not None and no > through_line:
                break
            line = _COMMENT.sub("", raw).upper()
            words = _WORD.findall(line)
            err = lambda r: self._err(r, no, raw)   # noqa: E731
            if not _PLAIN.match(line):
                # '$H', 'goto ...', 'buffer ...': the firmware runs console lines from a file too
                raise err("not a plain G-code line; the motion guard cannot tell what it does")
            if not words:
                continue
            gs = [float(v) for k, v in words if k == "G"]
            ms = [float(v) for k, v in words if k == "M"]
            vals = {k: float(v) for k, v in words if k not in "GMN"}
            machine = False
            for g in gs:
                if g not in ALLOWED_G:
                    raise err(f"G{g:g} is not modelled by the motion guard")
                if g == 53:
                    machine = True
                elif g in (0, 1, 2, 3):
                    self.motion = int(g)
                elif g == 90:
                    self.abs = True
            if "T" in vals:
                self.last_t = int(vals["T"])
            for m in ms:
                if int(m) in REFUSED_M:
                    raise err(f"M{m:g} moves the machine on its own and is not modelled")
                if int(m) not in ALLOWED_M or (int(m) == 6 and m != 6):
                    raise err(f"M{m:g} is not known to the motion guard")
            # The firmware splits a line at every G or M word: an axis word after an M word
            # belongs to that M-code, and two motion words are two moves.
            if ms:
                owner = None
                for k, _v in words:
                    if k in "GM":
                        owner = k
                    elif k in "XYZIJ" and owner == "M":
                        raise err(f"{k} on an M-code line is not modelled")
            if len(gs) > 1 and sum(1 for g in gs if g in (0, 1, 2, 3)) > 1:
                raise err("two motion commands on one line are not modelled")
            if 28 in gs:
                self.g28(no)
                continue
            if 6 in ms:
                self.tool_change(self.last_t, no)
            axes = {k: vals[k] for k in "XYZ" if k in vals}
            if 4 in gs or (not axes and not (self.motion in (2, 3) and ("I" in vals or "J" in vals))):
                continue
            if self.motion is None:
                raise err("a move before any G0/G1")
            arc = None
            if self.motion in (2, 3):
                arc = self._arc(axes, vals, machine, err)
            self.move(0 if self.motion == 0 else 1, axes.get("X"), axes.get("Y"), axes.get("Z"),
                      machine, arc, no, raw)
            prev = no
        return {"min_z": self.min_z, "last_line": prev, "unknown_width": sorted(self.unknown)}

    def _arc(self, axes, vals, machine, err):
        if machine:
            raise err("an arc in machine coordinates")
        ax, ay = self.pos.point()
        sx, sy = ax - self.wco[0], ay - self.wco[1]
        ex, ey = axes.get("X", sx), axes.get("Y", sy)
        if "R" in vals:
            raise err("R-form arcs are not modelled")
        if "I" not in vals and "J" not in vals:
            raise err("an arc without I/J")
        cx, cy = sx + vals.get("I", 0.0), sy + vals.get("J", 0.0)
        r = math.hypot(sx - cx, sy - cy)
        if r < 1e-6:
            raise err("an arc with no radius")
        a0, a1 = math.atan2(sy - cy, sx - cx), math.atan2(ey - cy, ex - cx)
        cw = self.motion == 2
        span = (a0 - a1) if cw else (a1 - a0)
        span %= 2 * math.pi
        if span < 1e-9:
            span = 2 * math.pi                      # start == end: a full circle
        n = max(4, int(r * span / ARC_STEP_MM) + 1)
        pts = []
        for i in range(n + 1):
            t = a0 - span * i / n if cw else a0 + span * i / n
            pts.append((cx + r * math.cos(t) + self.wco[0], cy + r * math.sin(t) + self.wco[1]))
        pts[-1] = (ex + self.wco[0], ey + self.wco[1])
        return pts


class CutRun:
    """One checked playback. Keep its original frame and program, never a live or reloaded file."""

    def __init__(self, name, text, sim):
        self.name, self.text, self.initial = name, text, sim.initial
        self.previous = sim.previous
        self.protected = self.previous.merged(sim.cuts)
        self.first, self.last, self.prompts = sim.first_cut, sim.last_cut, sim.prompts
        self.seen_line = 0
        self.seen_contact = False

    def observe(self, st):
        """Live polls can contradict a stop snapshot. They can miss cuts between polls."""
        if not st:
            return
        self.seen_line = max(self.seen_line, st.get("played_lines") or 0)
        prompt = self.prompts.get(st.get("target_tool"))
        if st.get("state") == "Tool" and prompt:
            self.seen_line = max(self.seen_line, prompt[1])
        if (st.get("spindle_rpm") or 0) > 0 and (st.get("wpos_z") or 0) < 0:
            self.seen_contact = True

    def stopped_line(self, st):
        """Only for a status read *after* the firmware confirmed the file closed on abort."""
        if (not st or st.get("state") not in ("Idle", "Pause", "Tool") or st.get("halt_code")
                or st.get("model") not in (3, 4) or st.get("feed") != 0
                or st.get("functions") is None or st["functions"] & 4):
            return None
        self.observe(st)
        line = st.get("played_lines")
        if st["state"] == "Tool":
            # At an M6 the running line can be zero, absent or left at the last feed.
            # Only a unique prompt in this playback can bound what ran before the wait.
            prompt = self.prompts.get(st.get("target_tool"))
            if (not prompt or st.get("tool") != prompt[0] or st.get("spindle_rpm") != 0
                    or (line is not None and line < 0)):
                return None
            line = prompt[1]
        elif not line or line < 0:
            return None
        if line < self.seen_line or (line < self.first and self.seen_contact):
            return None
        return line

    def through(self, line):
        """Recompute only this run's contribution. Never subtract cells shared with an older cut."""
        if line < self.first:
            return self.previous
        if line >= self.last:
            return self.protected
        replay = Sim(*self.initial)
        replay.run(self.text, through_line=line)
        return self.previous.merged(replay.cuts)


# ---------------------------------------------------------------------- console lines
# The only motion lines this integration sends (safe_move_to / safe_lower / scan_board). Exact formats, so
# the client's allow-list can match them.
def top_line(model):
    return f"G53 G0 Z{model.clearance_z:.3f}"


def machine_z_line(z):
    """The head to a machine Z (board scan: a little under the clearance Z)."""
    return f"G53 G0 Z{z:.3f}"


def bed_y_line(y):
    """The bed to a machine Y, nothing else moves (board scan, with the head at the top)."""
    return f"G53 G0 Y{y:.3f}"


def xy_line(x, y):
    return f"G90 G54 G0 X{x:.4f} Y{y:.4f}"


def z_rapid_line(z):
    return f"G90 G54 G0 Z{z:.4f}"


def z_feed_line(z, feed):
    return f"G90 G54 G1 Z{z:.4f} F{feed:.0f}"
