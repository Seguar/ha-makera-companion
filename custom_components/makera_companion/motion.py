"""Motion guard: walk a program (or one manual move) from the machine's real position before
anything is sent, and refuse moves that can hit something. HA-free.

Coordinates: X/Y in machine coordinates (MPos), Z as work Z (copper = Z0 after the Z probe).
Everything outside the board outline counts as tall (fences, screws, the tool sensor), so below
the machine's top the head may only move or descend over the board.

What the firmware does on its own (MakeraZ1Firmware, ATCHandler.cpp):
- M6 to another tool (manual changer): Z up to clearance, measure on the sensor, Z back to
  clearance, then back to the X/Y where M6 was issued. M6 to the active tool does nothing.
- M495 (Z probe + leveling, no P): ends over the last probe point, not at clearance.
- G28: Z up to clearance first, then the clearance X/Y (the park position).
"""
import json
import math
import re

DEFAULTS = {
    "safe_top_mz": -2.0,        # machine Z at or above this is above everything on the bed
    "clearance_z": -1.0,        # the firmware's clearance Z (G28, tool change)
    "park": [-11.6, -14.6],     # the firmware's clearance X/Y (G28)
    "keepouts": [],             # [{"name", "x", "y", "r"}] in machine X/Y: named in refusals
    "board": [100.0, 150.0],    # default board size at G54 0,0 when none is recorded
    "travel_min_work_z": 1.0,   # G0 X/Y moves below the top: at least this high over the board
    "rapid_min_work_z": 1.0,    # no G0 ends lower than this over the board
    "max_depth_mm": 3.0,        # nothing below work Z -max_depth
    "max_lower_feed": 300.0,    # safe_lower feed limit (mm/min)
}
ALLOWED_G = {0, 1, 2, 3, 4, 17, 21, 28, 40, 49, 53, 54, 61, 64, 80, 90, 94}
# Firmware motion that is not modelled (probing, ATC, leveling, rotation, relative / inch / offsets).
REFUSED_M = set(range(490, 500)) | {370, 371, 372, 373, 374, 375, 376, 380, 381}
NUM = r"[-+]?(?:\d+\.?\d*|\.\d+)"
_WORD = re.compile(rf"([A-Z])\s*({NUM})")
_COMMENT = re.compile(r"[;(].*")       # the firmware ignores everything from the first ';' or '('

ARC_STEP_MM = 1.0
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
        self.board_size = (float(d["board"][0]), float(d["board"][1]))
        self.travel_min = float(d["travel_min_work_z"])
        self.rapid_min = float(d["rapid_min_work_z"])
        self.max_depth = float(d["max_depth_mm"])
        self.max_lower_feed = float(d["max_lower_feed"])
        if min(self.board_size) <= 0 or self.max_depth < 0 or self.travel_min < 0 or self.rapid_min < 0:
            raise ValueError("board size, depths and heights must be positive")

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


class Sim:
    """Walk G-code from a real status. status: mpos [x, y, z], wpos_x/y/z, tool."""

    def __init__(self, model, board, status, level_area=None, level_height=5.0):
        mpos = status.get("mpos")
        w = [status.get(k) for k in ("wpos_x", "wpos_y", "wpos_z")]
        if not mpos or None in mpos or None in w:
            raise MotionError("the machine's position is unknown (no MPos/WPos in its status)")
        self.m, self.board = model, board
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

    def move(self, kind, x=None, y=None, z=None, machine=False, arc=None, line_no=None, line=None):
        """kind 0 = rapid, 1 = feed. x/y/z: work coordinates, or machine with machine=True."""
        a = self.pos
        err = lambda r: self._err(r, line_no, line)   # noqa: E731
        if x is not None or y is not None:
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
        if xy_change and not (a.top and b.top):
            pts = a.corners() + b.corners()
            if arc:
                pts += arc
            bad = self._inside(pts)
            if bad:
                raise err(self._outside_reason("a move below the machine's top", bad))
            if kind == 0:
                for p in (a, b):
                    if not p.top and (p.z is None or p.z < self.m.travel_min):
                        h = "unknown" if p.z is None else f"{p.z:.3f}"
                        raise err(f"a rapid X/Y move at work Z {h} (below Z{self.m.travel_min:g} over the board)")
        down = (not b.top) and (a.top or a.z is None or (b.z is not None and b.z < a.z))
        if down:
            bad = self._inside(b.corners())
            if bad:
                raise err(self._outside_reason("a descent", bad))
            if kind == 0 and b.z is not None and b.z < self.m.rapid_min:
                raise err(f"a rapid down to work Z {b.z:.3f} (rapids stop at Z{self.m.rapid_min:g} over the board)")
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
        self._jump(Pos(self.pos.region, None, True), line_no)  # measured at the sensor, back over the same X/Y at the top
        self.tool, self.zoff = tool, None

    def g28(self, line_no=None):
        x, y = self.m.park
        self._jump(Pos(self.pos.region, None, True), line_no)
        self._jump(Pos((x, y, x, y), None, True), line_no)

    # ------------------------------------------------------------------ a program
    def run(self, gcode):
        prev = None
        for no, raw in enumerate(gcode.splitlines(), 1):
            line = _COMMENT.sub("", raw).upper()
            words = _WORD.findall(line)
            if not words:
                continue
            gs = [float(v) for k, v in words if k == "G"]
            ms = [float(v) for k, v in words if k == "M"]
            vals = {k: float(v) for k, v in words if k not in "GMN"}
            err = lambda r: self._err(r, no, raw)   # noqa: E731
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
                if m in REFUSED_M:
                    raise err(f"M{m:g} moves the machine on its own and is not modelled")
            if 28 in gs:
                self.g28(no)
                continue
            if 6 in ms:
                self.tool_change(self.last_t, no)
            axes = {k: vals[k] for k in "XYZ" if k in vals}
            if not axes or 4 in gs:
                continue
            if self.motion is None:
                raise err("a move before any G0/G1")
            arc = None
            if self.motion in (2, 3):
                arc = self._arc(axes, vals, machine, err)
            self.move(0 if self.motion == 0 else 1, axes.get("X"), axes.get("Y"), axes.get("Z"),
                      machine, arc, no, raw)
            prev = no
        return {"min_z": self.min_z, "last_line": prev}

    def _arc(self, axes, vals, machine, err):
        if machine:
            raise err("an arc in machine coordinates")
        ax, ay = self.pos.point()
        sx, sy = ax - self.wco[0], ay - self.wco[1]
        ex, ey = axes.get("X", sx), axes.get("Y", sy)
        if "R" in vals:
            raise err("R-form arcs are not modelled")
        cx, cy = sx + vals.get("I", 0.0), sy + vals.get("J", 0.0)
        r = math.hypot(sx - cx, sy - cy)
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
        return pts


# ---------------------------------------------------------------------- console lines
# The only motion lines this integration sends (safe_move_to / safe_lower). Exact formats, so
# the client's allow-list can match them.
def top_line(model):
    return f"G53 G0 Z{model.clearance_z:.3f}"


def xy_line(x, y):
    return f"G90 G54 G0 X{x:.4f} Y{y:.4f}"


def z_rapid_line(z):
    return f"G90 G54 G0 Z{z:.4f}"


def z_feed_line(z, feed):
    return f"G90 G54 G1 Z{z:.4f} F{feed:.0f}"
