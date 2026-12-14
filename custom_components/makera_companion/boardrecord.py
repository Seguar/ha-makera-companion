"""Board record (manual option): one picture per board that shows the whole board as the camera
sees it from above, every height the machine probed on it, where the jobs cut, and how the
board sits compared with the first scan. The geometry is in boardscan.py, the picture in
boardview.py; this module moves the bed for a scan, keeps the records and feeds the entities.

A scan needs the motion guard (machine.json) with a `camera` section and the camera option. It
takes the head to the scan height (2 mm under the clearance Z, never under the safe top), moves
the bed in Y only (`G53 G0 Y...`) through the stops the calibration asks for, takes one fresh
camera frame at each, and returns the bed to where it began. Before every move it reads the
status again: Idle, no program playing, metric absolute mode, the head still at the top, no Stop
pressed. After a camera failure the bed is brought back; after anything else (an alarm, a
state it did not expect, a cancelled call) nothing more is sent.

Heights come from the jobs: every height map probed in a job is kept with its place on the bed
(the work origin plus the leveling area's corner), so maps of several jobs on one board add up
to one surface. A map whose place is not known is not drawn.

Records live in <config>/makera_companion/boards (one JSON and the scan pictures per board).
"""
import asyncio
import hashlib
import json
import logging
import math
import os
import re
import time

from homeassistant.exceptions import HomeAssistantError

from .boardscan import Calib, ScanError, decode, mosaic, same_view, shift, stops, surface
from .boardview import render
from .guard import stock
from .jobplan import PlanError, bounds
from .motion import Board, MotionError, Sim, bed_y_line, machine_z_line

_LOGGER = logging.getLogger(__name__)

KEEP_SCANS = 8
KEEP_MAPS = 40
VIEWS = 3                # how many frames show each point of the board
SETTLE_S = 0.6           # after the bed stopped, before a frame is taken
FRESH_S = 12.0           # how long to wait for a frame that shows the new bed position
SMALL_MOVE_MM = 2.0      # a shorter move changes the picture too little to tell an old frame by eye ...
SMALL_MOVE_WAIT_S = 3.0  # ... so the camera gets this long to catch up instead
ARRIVE_S = 45.0
ARRIVE_MM = 0.05
POLL_S = 0.3
SCAN_WINDOW_S = 300      # the scan's moves are not a job
SCAN_TAIL_S = 3.0        # ... nor is the last Run beacon after it
HEADROOM_MM = 2.0        # the scan travels this far under the clearance Z: that Z is the upper soft
                         # limit, and a leveling correction on top of it can halt the machine
TOP_TOL_MM = 0.5         # how far the reported Z may be from the scan height
WAIT_SLICE_S = 0.25      # a wait is cut into pieces this long: a Stop is noticed between them
CLEAR_S = 4.0            # how long the machine may still say Run before the next move
MISSED = 2               # status replies in a row that may get lost
MOVED_MM = 0.3           # a board this far from its first scan has moved
MIN_SCORE = 0.25         # below this the two pictures do not match well enough to say
SPAN_TOL_MM = 0.6        # a height map must be as large as the leveling area it is placed on
SAME_RECT_MM = 0.5


class CameraError(ScanError):
    """The camera did not deliver; the machine itself is fine."""


def slug(name):
    """A file name for a board: readable, and different for every different name."""
    readable = re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")[:40] or "board"
    return f"{readable}-{hashlib.sha1(str(name).encode()).hexdigest()[:8]}"


# ------------------------------------------------------------------ files (executor)
def _json_path(directory, name):
    return os.path.join(directory, slug(name) + ".json")


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _nums(v, n=None):
    return isinstance(v, list) and (n is None or len(v) == n) and all(_num(x) for x in v)


def _scan_ok(e):
    sh = e.get("shift") if isinstance(e, dict) else None
    return (isinstance(e, dict) and _num(e.get("at")) and isinstance(e.get("file"), str)
            and re.fullmatch(r"\d{8}-\d{6}", e["file"]) is not None and _nums(e.get("stops"))
            and _num(e.get("covered")) and _nums(e.get("extent"), 4) and _num(e.get("px_mm")) and e["px_mm"] > 0
            and (sh is None or (isinstance(sh, dict) and all(_num(sh.get(k)) for k in ("dx", "dy", "score"))
                                and isinstance(sh.get("moved"), bool))))


def _map_ok(g):
    return (isinstance(g, dict) and _num(g.get("at")) and _nums(g.get("x")) and _nums(g.get("y"))
            and len(g["x"]) >= 2 and len(g["y"]) >= 2 and isinstance(g.get("z"), list) and len(g["z"]) == len(g["y"])
            and all(_nums(row, len(g["x"])) for row in g["z"]) and (g.get("origin") is None or _nums(g["origin"], 2))
            and _num(g.get("range_mm")) and (g.get("job") is None or isinstance(g["job"], str))
            and isinstance(g.get("outliers", []), list) and all(_nums(o, 2) for o in g.get("outliers", [])))


def load(directory, name):
    """The stored record of a board, or None. What a damaged file still holds correctly is
    kept; entries that are not as this module writes them are left out."""
    try:
        with open(_json_path(directory, name), encoding="utf-8") as f:
            rec = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("name") != str(name) or not _nums(rec.get("rect"), 4):
        return None
    return {"name": rec["name"], "rect": rec["rect"], "since": rec["since"] if _num(rec.get("since")) else time.time(),
            "zero": rec["zero"] if _nums(rec.get("zero"), 2) else None,
            "stock": stock(rec["stock"]) if isinstance(rec.get("stock"), dict) else {},
            "scans": [e for e in rec.get("scans") or [] if _scan_ok(e)] if isinstance(rec.get("scans"), list) else [],
            "maps": [g for g in rec.get("maps") or [] if _map_ok(g)] if isinstance(rec.get("maps"), list) else []}


def save(directory, rec):
    os.makedirs(directory, 0o755, True)
    path = _json_path(directory, rec["name"])
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(rec, f, separators=(",", ":"))
    os.replace(tmp, path)


def _scan_files(directory, rec, scan):
    stem = os.path.join(directory, f"{slug(rec['name'])}-{scan['file']}")
    return stem + ".jpg", stem + ".png"


def _drop_scan(directory, rec, scan):
    for path in _scan_files(directory, rec, scan):
        try:
            os.remove(path)
        except OSError:
            pass


def remove(directory, name):
    """Every file of a board's record, whatever state it is in. The slug ends with a hash of the
    name, so no other board's files begin like this."""
    stem = slug(name)
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for n in names:
        if n.startswith((stem + ".", stem + "-")):
            try:
                os.remove(os.path.join(directory, n))
            except OSError:
                pass


def _drop_old(directory, old, rec):
    """The scan pictures of the record that `rec` replaced under the same name."""
    kept = {s["file"] for s in rec["scans"]}
    for scan in old["scans"]:
        if scan["file"] not in kept:
            _drop_scan(directory, old, scan)


def _load_scan(directory, rec, scan):
    """A stored scan as mosaic() returned it (rgb, views, extent, px_mm), or None."""
    import numpy as np
    from PIL import Image
    jpg, png = _scan_files(directory, rec, scan)
    try:
        rgb = np.asarray(Image.open(jpg).convert("RGB"))
        views = np.asarray(Image.open(png).convert("L"))
    except (OSError, ValueError):
        return None
    if rgb.shape[:2] != views.shape:
        return None
    return {"rgb": rgb, "views": views, "extent": tuple(scan["extent"]), "px_mm": scan["px_mm"]}


def same_rect(a, b):
    return all(abs(p - q) <= SAME_RECT_MM for p, q in zip(a, b))


def fresh(name, rect, zero=None):
    return {"name": str(name), "rect": [round(float(v), 4) for v in rect], "since": time.time(),
            "zero": list(zero) if zero else None, "stock": {}, "scans": [], "maps": []}


def stock_text(made_of):
    """'FR4, single-sided · 1.6 mm · 35 µm copper' from the material information of a board."""
    parts = []
    if made_of.get("material"):
        parts.append(made_of["material"])
    if made_of.get("thickness_mm"):
        parts.append(f"{made_of['thickness_mm']:g} mm")
    if made_of.get("copper_um"):
        parts.append(f"{made_of['copper_um']:g} µm copper")
    return " · ".join(parts)


def add_scan(directory, rec, frames, calib, at=None):
    """Build the picture from the frames [(spindle machine Y, RGB)], compare it with the record's
    first scan, store both. Returns the scan's entry."""
    from PIL import Image
    at = at or time.time()
    m = mosaic(frames, calib, rec["rect"])
    entry = {"at": at, "file": time.strftime("%Y%m%d-%H%M%S", time.localtime(at)),
             "stops": [round(float(y), 3) for y, _ in frames], "covered": m["covered"],
             "extent": [round(float(v), 4) for v in m["extent"]], "px_mm": m["px_mm"], "shift": None}
    first = None
    while rec["scans"]:
        first = _load_scan(directory, rec, rec["scans"][0])
        if first is not None:
            break
        # the reference picture is gone: the next scan that still has one takes its place
        _drop_scan(directory, rec, rec["scans"].pop(0))
    if first is not None:
        try:
            dx, dy, score = shift(first, m, rec["rect"])
            entry["shift"] = {"dx": dx, "dy": dy, "score": score,
                              "moved": bool(score >= MIN_SCORE and max(abs(dx), abs(dy)) >= MOVED_MM)}
        except ScanError as err:
            _LOGGER.info("board record: no comparison with the first scan: %s", err)
    os.makedirs(directory, 0o755, True)
    jpg, png = _scan_files(directory, rec, entry)
    Image.fromarray(m["rgb"]).save(jpg, "JPEG", quality=90)
    Image.fromarray(m["views"]).save(png, "PNG")
    rec["scans"].append(entry)
    # the first scan stays: every later one is compared with it
    while len(rec["scans"]) > KEEP_SCANS:
        _drop_scan(directory, rec, rec["scans"].pop(1))
    save(directory, rec)
    return entry


def place(grid, wco, area):
    """Bed X/Y of the grid's first point: the work origin plus the leveling area's corner. None
    when the grid is not as large as that area (it then belongs to another program)."""
    if not wco or not area:
        return None
    if (abs(grid["x"][-1] - grid["x"][0] - (area[2] - area[0])) > SPAN_TOL_MM
            or abs(grid["y"][-1] - grid["y"][0] - (area[3] - area[1])) > SPAN_TOL_MM):
        return None
    return [round(wco[0] + area[0], 4), round(wco[1] + area[1], 4)]


def add_map(directory, rec, grid, origin, job=None, outliers=(), at=None):
    zs = [v for row in grid["z"] for v in row]
    x0, y0 = grid["x"][0], grid["y"][0]
    rec["maps"].append({
        "at": at or time.time(), "job": job, "origin": origin,
        "x": [round(v - x0, 4) for v in grid["x"]], "y": [round(v - y0, 4) for v in grid["y"]],
        "z": [[round(v, 4) for v in row] for row in grid["z"]],
        "range_mm": round(max(zs) - min(zs), 4),
        "outliers": [[round(o["x"] - x0, 4), round(o["y"] - y0, 4)] for o in outliers]})
    del rec["maps"][:-KEEP_MAPS]
    save(directory, rec)
    return rec["maps"][-1]


def _when(ts, fmt="%d.%m.%Y %H:%M"):
    return time.strftime(fmt, time.localtime(ts))


def summary(rec):
    """What the entities show about a record."""
    placed = [g for g in rec["maps"] if g.get("origin")]
    last = rec["scans"][-1] if rec["scans"] else None
    sh = last.get("shift") if last else None
    made_of = rec.get("stock") or {}
    return {"board": rec["name"], "rect": rec["rect"], "since": rec["since"],
            "material": made_of.get("material"), "thickness_mm": made_of.get("thickness_mm"),
            "copper_um": made_of.get("copper_um"),
            "scans": len(rec["scans"]), "scanned_at": last["at"] if last else None,
            "covered": last["covered"] if last else None,
            "shift_x_mm": sh["dx"] if sh else None, "shift_y_mm": sh["dy"] if sh else None,
            "shift_score": sh["score"] if sh else None, "moved": bool(sh and sh["moved"]),
            "height_maps": len(placed), "unplaced_maps": len(rec["maps"]) - len(placed),
            "last_map_range_mm": placed[-1]["range_mm"] if placed else None}


def compose(directory, rec):
    """The record as one picture -> (PNG bytes, facts) or (None, facts) when there is nothing
    to draw yet (no scan and no placed height map)."""
    rect = rec["rect"]
    scans = rec["scans"]
    m = _load_scan(directory, rec, scans[-1]) if scans else None
    grids = [g for g in rec["maps"] if g.get("origin")]
    s = surface(grids, rect) if grids else None
    info = summary(rec)
    if m is None and s is None:
        return None, info
    base = m or s
    points = s["points"] if s else []
    if s:
        import numpy as np
        vals = s["z"][np.isfinite(s["z"])]
        info["points"] = len(points)
        info["range_mm"] = round(float(vals.max() - vals.min()), 4) if len(vals) else None
    bad = [(g["origin"][0] + o[0], g["origin"][1] + o[1]) for g in grids for o in g.get("outliers") or []]
    areas, seen = [], set()
    for g in reversed(grids):                     # the newest three cutting areas
        key = (g.get("job"), tuple(g["origin"]))
        if key in seen:
            continue
        seen.add(key)
        areas.append({"name": g.get("job") or "", "rect": (g["origin"][0], g["origin"][1],
                                                         g["origin"][0] + g["x"][-1], g["origin"][1] + g["y"][-1])})
        if len(areas) == 3:
            break
    facts = []
    if grids:
        facts.append(f"{len(grids)} height map{'s' if len(grids) != 1 else ''}")
        facts.append(f"{len(points)} points")
    sh = scans[-1].get("shift") if scans else None
    if sh:
        if sh["score"] < MIN_SCORE:
            facts.append("comparison with the first scan uncertain")
        else:
            facts.append(("board moved " if sh["moved"] else "board in place ") + f"{sh['dx']:+.2f} / {sh['dy']:+.2f} mm")
    history = []
    for scan in scans[:-1]:
        old = _load_scan(directory, rec, scan)
        if old is None:
            continue
        note = f"{len(scan['stops'])} stops · {scan['covered'] * 100:.0f} % seen"
        if scan.get("shift"):
            note += f"\nmoved {scan['shift']['dx']:+.2f} / {scan['shift']['dy']:+.2f} mm"
        history.append({"when": _when(scan["at"], "%d.%m %H:%M"), "rgb": old["rgb"][::4, ::4], "note": note})
    when = (f"Scanned {_when(scans[-1]['at'])} · {len(scans[-1]['stops'])} bed positions" if scans
            else "No camera scan yet")
    if grids:
        when += f" · last height map {_when(grids[-1]['at'])}"
    w, h = rect[2] - rect[0], rect[3] - rect[1]
    when = " · ".join(t for t in (stock_text(rec.get("stock") or {}), f"{w:g} × {h:g} mm", when) if t)
    png = render({"name": rec["name"], "when": when, "covered": scans[-1]["covered"] if m else None,
                  "rgb": m["rgb"] if m else None, "views": m["views"] if m else None,
                  "extent": base["extent"], "px_mm": base["px_mm"], "z": s["z"] if s else None,
                  "points": points, "outliers": bad, "rect": rect, "zero": rec.get("zero") or rect[:2],
                  "areas": areas, "facts": facts, "history": history})
    return png, info


def _write(path, data):
    os.makedirs(os.path.dirname(path), 0o755, True)
    with open(path, "wb") as f:
        f.write(data)


# ------------------------------------------------------------------ in the hub
class BoardRecord:
    def __init__(self, hub, directory, media_dir):
        self.hub = hub
        self.dir = directory
        self.media = media_dir
        self.png = None
        self.info = None            # summary() of the record shown, plus "path"
        self.updated = 0.0
        self.scanning = False
        self._lock = asyncio.Lock()  # one change of a record at a time

    # ---------------------------------------------------------------- which board
    def _name(self):
        board = self.hub.manual.guard.board
        return board["name"] if board else "default"

    def _job(self, fn, *args):
        return self.hub.hass.async_add_executor_job(fn, *args)

    async def _serial(self, work):
        """Run work() alone, to its end: a cancelled caller must not let the next change start
        while an executor job of this one still writes."""
        async def locked():
            async with self._lock:
                return await work()
        return await asyncio.shield(self.hub.hass.async_create_task(locked()))

    def _set_board(self, name):
        """The board set with set_board, if it is the one called `name`."""
        board = self.hub.manual.guard.board
        return board if board and board["name"] == name else None

    async def _record(self, name, rect, zero):
        """(record, replaced): the stored record of this board, or a new one when there is none
        or the board is somewhere else now (another blank, or the work origin moved for the
        default board). `replaced` is then the old record; its pictures go once the new one is
        stored (_replaced)."""
        rec, old = await self._job(load, self.dir, name), None
        if rec and not same_rect(rec["rect"], rect):
            _LOGGER.info("board record %s: the board is at another place now; a new record starts", name)
            rec, old = None, rec
        if rec is None:
            rec = fresh(name, rect, zero)
        elif zero:
            rec["zero"] = list(zero)
        board = self._set_board(name)
        if board:
            rec["stock"] = stock(board)          # what set_board said the board is made of
        return rec, old

    async def _replaced(self, old, rec):
        if old:
            await self._job(_drop_old, self.dir, old, rec)

    async def _stored(self):
        """The record to show for the board that is set: None when there is none, or when the
        board was set at another place since (its old scans and heights are not this board's)."""
        name = self._name()
        rec = await self._job(load, self.dir, name)
        board = self._set_board(name)
        if rec and board and not same_rect(rec["rect"], board["rect"]):
            return None
        if rec and board and stock(board) != (rec.get("stock") or {}):
            rec["stock"] = stock(board)
            await self._job(save, self.dir, rec)
        return rec

    async def start(self):
        """After a restart: show the stored record of the board that is set."""
        try:
            await self.show()
        except Exception as err:  # noqa: BLE001 - a broken record must not break the start
            _LOGGER.warning("board record: %s", err)

    async def _show(self, rec):
        png, info = await self._job(compose, self.dir, rec)
        if png is not None:
            path = os.path.join(self.media, "board", slug(rec["name"]) + ".png")
            await self._job(_write, path, png)
            info["path"] = path
        self.png, self.info, self.updated = png, info, time.time()
        self.hub.notify()
        return info

    def _blank(self):
        self.png, self.info, self.updated = None, None, time.time()
        self.hub.notify()

    def doc(self):
        return dict(self.info or {}, scanning=self.scanning)

    async def reset(self, name):
        """A new blank under the same name: its record starts again."""
        async def work():
            await self._job(remove, self.dir, name)
            if self.info and self.info.get("board") == name:
                self._blank()
        await self._serial(work)

    async def show(self):
        """Draw the current board's record again (after set_board, a restart, or on request)."""
        async def work():
            rec = await self._stored()
            if rec is None:
                self._blank()
                return None
            return await self._show(rec)
        return await self._serial(work)

    # ---------------------------------------------------------------- heights
    def on_height_map(self, info):
        """A height map probed in the running job (the hub calls this once per map)."""
        if not self.hub.stopped:
            self.hub.hass.async_create_task(self._add_map(dict(info)))

    async def _origin(self):
        """Machine X/Y of the work origin: from the Tier 2 status, else one status read."""
        st = self.hub.status
        if not st:
            try:
                st = await self.hub.controls._do(lambda s: s.status())
            except HomeAssistantError:
                st = None
        mpos = (st or {}).get("mpos") or [None] * 3
        if None in mpos[:2] or st.get("wpos_x") is None or st.get("wpos_y") is None:
            return None
        return (mpos[0] - st["wpos_x"], mpos[1] - st["wpos_y"])

    async def _add_map(self, info):
        try:
            hub, grid = self.hub, info["grid"]
            guard = hub.manual.guard
            wco = await self._origin()
            name = hub.jobinfo.file_name if hub.jobinfo else None
            origin = place(grid, wco, await self._area(name))
            if guard.board:
                rect = guard.board["rect"]
            elif wco:
                model = await guard.model()
                size = model.board_size if model else (grid["x"][-1], grid["y"][-1])
                rect = Board.at_origin(wco, size).as_list()
            else:
                _LOGGER.info("board record: height map not kept (no board is set and the work origin is unknown)")
                return

            async def work():
                rec, old = await self._record(self._name(), rect, wco)
                await self._job(add_map, self.dir, rec, grid, origin, name, info.get("outliers") or (),
                                info.get("read_at"))
                await self._replaced(old, rec)
                await self._show(rec)
                return rec
            rec = await self._serial(work)
            _LOGGER.info("board record %s: height map kept (%s)", rec["name"],
                         f"at bed {origin}" if origin else "place unknown")
        except Exception as err:  # noqa: BLE001 - the record must never disturb a job
            _LOGGER.warning("board record: height map not kept: %s", err)

    async def _area(self, name):
        """The leveling area of the running file in work coordinates: from HA's own upload, or
        from the G-code the monitor holds (Makera Studio levels the same cutting area)."""
        if not name:
            return None
        manual = self.hub.manual
        if name in manual.plans:
            return manual.plans[name]
        mon = self.hub.monitor
        data = await self._job(mon._read_cached, name) if mon else None
        if not data:
            return None
        try:
            return await self._job(bounds, data.decode("utf-8", "replace"))
        except PlanError:
            return None

    # ---------------------------------------------------------------- the scan
    async def scan(self, views=VIEWS):
        hub, manual = self.hub, self.hub.manual
        manual._check("scan")
        if self.scanning:
            raise HomeAssistantError("Makera: a board scan is already running")
        self.scanning = True                 # taken before the first await: one scan at a time
        feed = q = None
        got = {}
        try:
            guard = manual.guard
            model = await guard._model_on()
            if not model.camera:
                raise HomeAssistantError("Makera: machine.json has no camera section; the board scan needs "
                                         "the camera calibration")
            try:
                calib = await self._job(Calib.from_dict, model.camera)
            except ImportError as err:
                raise HomeAssistantError("Makera: the board record needs numpy, which this Home Assistant "
                                         f"installation does not have ({err})") from err
            except (ValueError, KeyError, TypeError) as err:
                raise HomeAssistantError(f"Makera: the camera section of machine.json is invalid: {err}") from err
            if calib.y_range is None:
                raise HomeAssistantError("Makera: the camera section needs y_range, the machine Y positions "
                                         "the scan may use")
            feed = hub.camera_feed
            if feed is None:
                raise HomeAssistantError("Makera: the board scan needs the camera option")
            q = feed.subscribe()
            hub.notify()
            await guard._run("scan_board", lambda s: self._sweep(s, q, model, calib, views, got), model)
        except ScanError as err:
            raise HomeAssistantError(f"Makera: board scan failed: {err}") from err
        finally:
            if q is not None:
                feed.unsubscribe(q)
            if got.get("moved"):
                hub.tracker.manual(time.time() + SCAN_TAIL_S)      # the window ends with the scan
            self.scanning = False
            hub.notify()

        async def work():
            rec, old = await self._record(got["board"], got["rect"], got["wco"])
            entry = await self._job(add_scan, self.dir, rec, got["frames"], calib)
            await self._replaced(old, rec)
            return rec, entry, await self._show(rec)
        try:
            rec, entry, info = await self._serial(work)
        except (ScanError, OSError, ValueError) as err:
            raise HomeAssistantError(f"Makera: the bed is back, but the scan's picture could not be made: {err}") from err
        hub.board_scanned(dict(info))
        _LOGGER.info("board scan %s: %d stops, %.0f %% seen, shift %s", rec["name"], len(entry["stops"]),
                     entry["covered"] * 100, entry["shift"])
        return {k: v for k, v in info.items() if k != "rect"} | {"stops": entry["stops"]}

    async def _sweep(self, s, q, model, calib, views, got):
        """In one connection: check everything, then head to the scan height, the bed through
        the stops with a frame at each, and the bed back. Every move is sent only after a fresh
        status read shows an idle machine at the top. After a camera failure the bed is brought
        back (the machine is fine); after anything else nothing more is sent."""
        manual, guard = self.hub.manual, self.hub.manual.guard
        st = await s.status() or {}
        guard._idle_status(st)
        self._metric(st)
        mpos = st.get("mpos") or [None] * 3
        if None in mpos or st.get("wpos_x") is None or st.get("wpos_y") is None:
            raise MotionError("the machine's position is unknown")
        board = guard.board_for(model, st)
        rect = board.as_list()
        try:
            ys = stops(calib, rect, views)
        except ScanError as err:
            raise MotionError(str(err)) from err
        low = math.ceil(calib.y_range[0] * 1000 - 1e-6) / 1000       # what the console line can say
        high = math.floor(calib.y_range[1] * 1000 + 1e-6) / 1000
        home_y = round(mpos[1], 3)
        if not low <= home_y <= high:
            raise MotionError(f"the bed is at machine Y {mpos[1]:.3f}, outside the scan's y_range "
                              f"{calib.y_range[0]:g}..{calib.y_range[1]:g}: move it into the range first")
        if any(not low <= y <= high for y in ys):
            raise MotionError("a scan position is outside y_range")
        # 2 mm under the clearance Z where the model has the room, never under the safe top
        scan_z = min(model.clearance_z, max(model.clearance_z - HEADROOM_MM, model.safe_top + TOP_TOL_MM))
        z_low = max(model.safe_top - ARRIVE_MM, scan_z - TOP_TOL_MM)     # the head counts as up from here
        sim = Sim(model, board, st)
        sim.trace = []
        sim.move(0, z=scan_z, machine=True)
        for y in (*ys, home_y):
            sim.move(0, y=y, machine=True)
        got.update(rect=rect, wco=(mpos[0] - st["wpos_x"], mpos[1] - st["wpos_y"]),
                   board=board.name if guard.board else "default")
        stop_count = manual._stop_count

        def go_on():
            """Stop or the emergency stop was pressed, or the controls went away: end at once
            (the emergency stop needs this connection closed to get through)."""
            if manual._stop_count != stop_count or not self.hub.controls.allowed():
                raise ScanError("stopped; nothing more was sent")

        before = await self._frame(q, calib, None, 0.0, go_on)       # the camera works, before anything moves

        async def clear_to_move(need_top):
            """A fresh look right before a move: idle (the last move may still be ending), no
            program playing, nobody pressed Stop, metric, and for bed moves the head still up."""
            deadline, missed = time.monotonic() + CLEAR_S, 0
            while True:
                go_on()
                now = await s.status()
                state = (now or {}).get("state")
                if state == "Idle":
                    break
                if now is None and (missed := missed + 1) <= MISSED:
                    continue
                if state != "Run" or time.monotonic() > deadline:
                    raise ScanError(f"the machine reports {state or 'nothing'}, not Idle; nothing more was sent")
                await asyncio.sleep(POLL_S)
            for attempt in range(MISSED + 1):                    # an answer can get lost; a program answers every time
                if await s.not_playing():
                    break
                go_on()
            else:
                raise ScanError("a program is playing; nothing more was sent")
            self._still_metric(now)
            z = (now.get("mpos") or [None] * 3)[2]
            if need_top and (z is None or z < z_low):
                raise ScanError(f"the head is not at the scan height any more (machine Z {z}); "
                                "nothing more was sent")
            go_on()

        async def bed_to(y):
            await clear_to_move(True)
            await s.console(bed_y_line(y))
            return await self._arrive(s, 1, y - ARRIVE_MM, y + ARRIVE_MM, go_on)

        await clear_to_move(False)
        manual._manual(SCAN_WINDOW_S)                           # from here on the machine moves
        got["moved"] = True
        await s.console(machine_z_line(scan_z))
        await self._arrive(s, 2, z_low, scan_z + TOP_TOL_MM, go_on)
        frames, at, prev, camera = [], mpos[1], before, None
        try:
            for y in ys:
                st = await bed_to(y)
                prev = await self._frame(q, calib, prev, abs(st["mpos"][1] - at), go_on)
                at = st["mpos"][1]
                frames.append((at, prev))
        except CameraError as err:
            camera = err
        await bed_to(home_y)               # checked like every move; if it cannot be made, that is the error
        if camera:
            raise camera
        got["frames"] = frames

    @staticmethod
    def _metric(st):
        """G53 lines carry plain numbers: in inch mode the firmware would read them as inches."""
        if st.get("inch_mode") is not False or st.get("absolute_mode") is not True:
            raise MotionError("the machine is not in metric absolute mode (G21 G90), or does not say so")

    def _still_metric(self, st):
        try:
            self._metric(st)
        except MotionError as err:
            raise ScanError(f"{err}; nothing more was sent") from err

    async def _arrive(self, s, axis, low, high, go_on):
        """Wait until the machine is Idle with the axis (machine coordinates) inside low..high."""
        deadline, missed = time.monotonic() + ARRIVE_S, 0
        while True:
            go_on()
            st = await s.status()
            if st is None:
                if (missed := missed + 1) > MISSED:
                    raise ScanError("the machine does not answer; nothing more was sent")
                continue
            missed = 0
            state, at = st.get("state"), (st.get("mpos") or [None] * 3)[axis]
            if state not in ("Idle", "Run"):
                raise ScanError(f"the machine went to {state} during the scan; nothing more was sent")
            self._still_metric(st)
            if state == "Idle" and at is not None and low <= at <= high:
                return st
            if time.monotonic() > deadline:
                raise ScanError(f"the machine did not reach {'XYZ'[axis]} {(low + high) / 2:.3f} (it reports {at}); "
                                "nothing more was sent")
            await asyncio.sleep(POLL_S)

    @staticmethod
    async def _wait(seconds, go_on):
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            go_on()
            await asyncio.sleep(min(left, WAIT_SLICE_S))

    async def _frame(self, q, calib, prev, moved_mm, go_on):
        """One steady camera frame as RGB: two frames in a row that agree. After a move it must
        also differ from the frame before the move (the camera can send an old picture for a
        while); a move too short to see gets a fixed wait instead. `go_on` raises when the scan
        must end; it is asked at least every WAIT_SLICE_S."""
        compare = prev is not None and moved_mm > SMALL_MOVE_MM
        await self._wait(SETTLE_S + (SMALL_MOVE_WAIT_S if ARRIVE_MM < moved_mm <= SMALL_MOVE_MM else 0.0), go_on)
        while not q.empty():
            if q.get_nowait() is None:
                raise CameraError("the camera feed ended")
        deadline = time.monotonic() + FRESH_S
        last = None
        while (left := deadline - time.monotonic()) > 0:
            go_on()
            try:
                async with asyncio.timeout(min(left, WAIT_SLICE_S)):
                    jpeg = await q.get()
            except TimeoutError:
                continue
            if jpeg is None:
                raise CameraError("the camera feed ended")
            try:
                rgb = await self._job(decode, jpeg, calib.size)
            except ScanError as err:
                raise CameraError(str(err)) from err
            except (OSError, ValueError):
                continue                              # a broken frame
            if compare and same_view(prev, rgb):
                last = None
                continue                              # still the picture from before the move
            if last is not None and same_view(last, rgb):
                return rgb
            last = rgb
        raise CameraError("the camera did not send a steady picture of the new bed position" if compare
                          else "the camera did not send a steady picture")
