"""Job planning, HA-free: the auto-leveling / Z-probe line Makera Studio sends before 'play'.

Reverse-engineered from Makera Studio (Windows, 2026-12): on Start with Z probe + leveling it
sends one console line `buffer M495 X<xmin>Y<ymin>O0F0A<w>B<h>I<nx>J<ny>H<clear>` + LF, then
`play /sd/gcodes/<file>` 100 ms later. xmin..ymax are the extrema of the G1/G2/G3 segment
endpoints (G0 ignored), with no extra margin. I and J default to the first of 3, 5, 9, 15 with
span / count <= 30 mm; H defaults to 5 mm. Numbers use C++ default formatting (%g).
"""
import math
import re

GRID_COUNTS = (3, 5, 9, 15)
MAX_PITCH_MM = 30.0
DEFAULT_CLEARANCE_MM = 5.0
MAX_GRID = 15
LIMIT_MM = 1000.0          # sanity bound for any coordinate or size

_WORD = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")


class PlanError(ValueError):
    pass


def _strip(line):
    """As the firmware does (GcodeDispatch): everything from the first ';' or '(' is a comment."""
    return re.split(r"[;(]", line, maxsplit=1)[0]


def _arc_box(x0, y0, x1, y1, i, j, clockwise):
    """Corners of the box around an arc from (x0, y0) to (x1, y1) with its centre at
    (x0 + i, y0 + j): the endpoints and every quadrant point the arc passes. A full circle
    (the end on the start) gives the whole circle."""
    cx, cy = x0 + i, y0 + j
    r = math.hypot(i, j)
    pts = [(x0, y0), (x1, y1)]
    if r <= 0:
        return pts
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    sweep = (a0 - a1) if clockwise else (a1 - a0)
    sweep %= 2 * math.pi
    if sweep < 1e-9:
        sweep = 2 * math.pi                         # full circle
    for k in range(4):
        q = k * math.pi / 2
        along = ((a0 - q) if clockwise else (q - a0)) % (2 * math.pi)
        if along <= sweep + 1e-9:
            pts.append((cx + r * math.cos(q), cy + r * math.sin(q)))
    return pts


def bounds(gcode: str):
    """(xmin, ymin, xmax, ymax) over every feed move: both endpoints of a G1, the box around a
    G2/G3 arc given with I/J (also a full circle), and the X/Y of a feed in Z alone (a drill
    plunge). Refuses relative moves (G91) and inches (G20), which Studio's simple reader would
    also get wrong."""
    x = y = z = None
    motion = None
    box = [None, None, None, None]

    def add(px, py):
        if px is None or py is None:
            return
        box[0] = px if box[0] is None else min(box[0], px)
        box[1] = py if box[1] is None else min(box[1], py)
        box[2] = px if box[2] is None else max(box[2], px)
        box[3] = py if box[3] is None else max(box[3], py)

    for raw in gcode.splitlines():
        words = _WORD.findall(_strip(raw).upper())
        if not words:
            continue
        nx, ny, nz = x, y, z
        i = j = None
        has_z = False
        special = False                 # G10/G28/G30/G53/G92 X.. Y..: not a cut, not a new position
        for letter, value in words:
            if letter == "G":
                g = float(value)
                if g in (0, 1, 2, 3):
                    motion = int(g)
                elif g == 91:
                    raise PlanError("relative coordinates (G91) are not supported")
                elif g == 20:
                    raise PlanError("inch units (G20) are not supported")
                elif g in (10, 28, 30, 53, 92):
                    special = True
            elif letter == "X":
                nx = float(value)
            elif letter == "Y":
                ny = float(value)
            elif letter == "Z":
                nz, has_z = float(value), True
            elif letter == "I":
                i = float(value)
            elif letter == "J":
                j = float(value)
        if special:
            if any(letter == "G" and float(v) in (28, 30, 53) for letter, v in words):
                x = y = None            # moved somewhere outside the work frame
            continue
        moved = (nx, ny) != (x, y)
        arc = motion in (2, 3) and (i is not None or j is not None) and x is not None and y is not None
        if arc and nx is not None and ny is not None:
            for px, py in _arc_box(x, y, nx, ny, i or 0.0, j or 0.0, motion == 2):
                add(px, py)
        elif moved and motion in (1, 2, 3):
            add(x, y)
            add(nx, ny)
        elif motion == 1 and has_z and (z is None or nz < z):
            add(x, y)                   # a plunge: the tool cuts here (a feed move up does not)
        x, y, z = nx, ny, nz
    if None in box:
        raise PlanError("no cutting moves (G1/G2/G3) in the file")
    if any(abs(v) > LIMIT_MM for v in box):
        raise PlanError("coordinates out of range")
    return tuple(round(v, 4) for v in box)


def grid_count(span: float) -> int:
    if span <= 0:
        return 5
    for n in GRID_COUNTS:
        if span / n <= MAX_PITCH_MM:
            return n
    return GRID_COUNTS[-1]


def _g(v: float) -> str:
    """Up to 4 decimals, never an exponent (the command check accepts plain numbers only)."""
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def m495_line(box, nx=None, ny=None, clearance=DEFAULT_CLEARANCE_MM, buffered=True) -> str:
    """Z probe + auto-leveling over `box` = (xmin, ymin, xmax, ymax), as Studio's Start sends it."""
    xmin, ymin, xmax, ymax = (float(v) for v in box)
    w, h = xmax - xmin, ymax - ymin
    if w < 0 or h < 0 or max(abs(xmin), abs(ymin), w, h) > LIMIT_MM:
        raise PlanError("bad probe area")
    nx = grid_count(w) if nx is None else int(nx)
    ny = grid_count(h) if ny is None else int(ny)
    if not (2 <= nx <= MAX_GRID and 2 <= ny <= MAX_GRID):
        raise PlanError(f"grid must be 2..{MAX_GRID} points per axis")
    if not 1 <= float(clearance) <= 20:
        raise PlanError("clearance must be 1..20 mm")
    line = (f"M495 X{_g(xmin)}Y{_g(ymin)}O0F0A{_g(w)}B{_g(h)}"
            f"I{nx}J{ny}H{_g(float(clearance))}")
    return ("buffer " if buffered else "") + line + "\n"


def origin_line(x=0.0, y=0.0) -> str:
    """Set G54 X/Y so the current position becomes (x, y), Studio's 'G10L20P0' form."""
    x, y = float(x), float(y)
    if max(abs(x), abs(y)) > LIMIT_MM:
        raise PlanError("origin offset out of range")
    return f"G10L20P0 X{x:.4f} Y{y:.4f}"


def tool_changes(gcode: str):
    """[(line, tool)] for every tool change in the file, in order: 'T2 M6', 'T2M6', 'M6 T2', or a
    'T2' line followed later by 'M6'. Line numbers count from 1 (as the machine's status does)."""
    out = []
    selected = None
    for idx, raw in enumerate(gcode.splitlines(), 1):
        words = _WORD.findall(_strip(raw).upper())
        tool, change = None, False
        for letter, value in words:
            if letter == "T":
                try:
                    tool = int(float(value))
                except ValueError:
                    tool = None
            elif letter == "M" and float(value) == 6:
                change = True
        if tool is not None:
            selected = tool
        if change and selected is not None and selected >= 0:
            out.append((idx, selected))
    return out


# The Z1 checks for M6 and T in the *same* command. The looser tool_changes()
# used for display (including a standalone T followed by M6) cannot prove a prompt.
_CHANGE = re.compile(r"(?:T([0-9]{1,4})[ \t]*M0?6|M0?6[ \t]*T([0-9]{1,4}))")
_PREAMBLE = re.compile(r"(?:(?:G(?:17|21|40|49|54|80|90|94)|M0?5)[ \t]*)+")


def tool_path(gcode: str):
    """Return (first guaranteed change before use, first spindle start on initial tool,
    first spindle start on an explicitly selected probe). The latter two are line numbers.
    Only uncomplicated Z1 tool commands can establish that a cutter replaced the probe.
    """
    first = initial_spin = probe_spin = selected = None
    preamble = True
    for no, raw in enumerate(gcode.split("\n"), 1):
        line = _strip(raw).strip(" \t\r")
        if not line:
            continue
        if preamble and _PREAMBLE.fullmatch(line):
            continue
        if change := _CHANGE.fullmatch(line):
            selected = int(change[1] or change[2])
            if preamble:
                first = selected
        elif re.search(r"M\s*0*[34](?![0-9])", line, re.I):
            if selected is None:
                initial_spin = initial_spin or no
            elif selected in (0, 8888, 9999):
                probe_spin = probe_spin or no
        preamble = False
    return first, initial_spin, probe_spin
