"""Motion guard (manual control option): on when /config/makera_companion/machine.json exists.

Checks start_job programs and jogs against the board outline from the machine's real position
(motion.py), and offers the only free moves this integration sends: safe_move_to (up, across at
the top, down over the board) and safe_lower (slow, over the board). A refusal is a service
error, an 'motion_refused' job event and a persistent notification."""
import logging
import os
import time

from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import DOMAIN, media_root
from .jobs import RESTART_S
from .motion import (Board, CutRun, Cuts, Model, MotionError, Sim, top_line, xy_line, z_feed_line, z_rapid_line)

_LOGGER = logging.getLogger(__name__)
MODEL_FILE = "machine.json"
SIZE_LIMIT = 400.0
PICTURE_DIR = None             # default: <media folder>/makera_companion/motion
Z0_EPS = 0.01                  # mm below work Z0 that still counts as "at the surface"
PICTURES_KEPT = 30


STOCK_KEYS = {"material": str, "thickness_mm": (int, float), "copper_um": (int, float)}


def stock(d):
    """What the board is made of, from a stored or given dict: only the known keys, valid values."""
    out = {}
    for key, kind in STOCK_KEYS.items():
        v = d.get(key)
        if isinstance(v, bool) or not isinstance(v, kind):
            continue
        if kind is str:
            if v.strip():
                out[key] = v.strip()[:64]
        elif 0 < v <= 1000:
            out[key] = round(float(v), 3)
    return out


class Guard:
    def __init__(self, hub, controls):
        self.hub, self.controls = hub, controls
        self.cuts = Cuts()
        self.pending = None          # checked playback whose unplayed tail could still be released
        self.play_at = 0.0
        self.board = None            # {"name", "rect": [x0, y0, x1, y1] machine X/Y, "set_at"} and what it
                                     # is made of: "material", "thickness_mm", "copper_um" (each optional)
        self.active = False          # machine.json was found at the last check
        self.last_refusal = None     # {"at", "action", "reason"}
        self.png = None              # the last motion check picture
        self.last_check = None       # {"at", "action", "passed", "reason", "min_z", "moves", "path"}

    # ---------------------------------------------------------------- model and board
    def _path(self):
        return self.hub.hass.config.path(DOMAIN, MODEL_FILE)

    def _read(self):
        try:
            with open(self._path(), encoding="utf-8") as f:
                return f.read()
        except FileNotFoundError:
            return None

    async def model(self):
        """The machine model, or None when the guard is off (no machine.json)."""
        text = await self.hub.hass.async_add_executor_job(self._read)
        was, self.active = self.active, text is not None
        if was != self.active:
            self.hub.notify()
        if text is None:
            return None
        try:
            return Model.from_json(text)
        except (ValueError, KeyError, TypeError) as err:
            raise HomeAssistantError(f"Makera: {MODEL_FILE} is invalid: {err}") from err

    async def refresh(self):
        """Read machine.json once (the motion_guard sensor); a broken file is logged, not raised."""
        try:
            await self.model()
        except HomeAssistantError as err:
            _LOGGER.warning("%s", err)

    def board_for(self, model, status):
        if self.board:
            return Board(*self.board["rect"], name=self.board["name"])
        mpos = status.get("mpos") or [None] * 3
        if None in mpos or status.get("wpos_x") is None:
            raise HomeAssistantError("Makera: the machine's position is unknown")
        wco = (mpos[0] - status["wpos_x"], mpos[1] - status["wpos_y"])
        return Board.at_origin(wco, model.board_size, name="default at G54 0,0")

    @property
    def protected(self):
        return self.pending.protected if self.pending else self.cuts

    def snapshot(self):
        # Keep the existing format. If HA loses a playback, protect the whole uncertain path.
        if not self.board and not self.protected.rows:
            return None
        return {**(self.board or {}), "cuts": self.protected.snapshot()}

    def finish(self):
        """Completed or lost playback. Never apply a future Stop to this reservation."""
        if self.pending:
            self.cuts = self.pending.protected
            self.pending = None

    def reserve(self, name, text, sim):
        self.finish()
        if sim and sim.cuts.rows:
            self.pending = CutRun(name, text, sim)
            self.play_at = time.time()
            self.hub.save_soon()

    def on_beacon(self, now):
        # Very short files can finish before the tracker's start threshold. Such a file
        # has no "finished" event, so retire it after a quiet gap between programs.
        t = self.hub.tracker
        if (self.pending and not t.job_active and t.quiet_since is not None
                and now - max(t.quiet_since, self.play_at) >= RESTART_S):
            self.finish()

    def observe(self, status):
        if self.pending:
            self.pending.observe(status)

    async def stopped(self, run, status):
        """A confirmed abort may release the unplayed part of this file only."""
        if not run or run is not self.pending:
            return
        self.finish()
        line = run.stopped_line(status)
        if line is None:
            _LOGGER.warning("no reliable stop line for %s, keeping its full cut area protected", run.name)
            return
        if line >= run.last:
            return
        try:
            cuts = (run.previous if line < run.first else
                    await self.hub.hass.async_add_executor_job(run.through, line))
        except Exception:  # noqa: BLE001 - bookkeeping must not fail Stop
            _LOGGER.exception("could not replay %s through line %d, keeping its full cut area", run.name, line)
            return
        if self.protected is run.protected and not self.hub.stopped:
            self.cuts = cuts
            self.hub.save_soon()
            _LOGGER.info("stopped %s at line %d, retained cuts through that line only", run.name, line)

    def restore(self, saved):
        self.pending = None
        if isinstance(saved, dict):
            self.cuts = Cuts(saved.get("cuts", []))
        if (isinstance(saved, dict) and isinstance(saved.get("name"), str)
                and isinstance(saved.get("rect"), list) and len(saved["rect"]) == 4
                and all(isinstance(v, (int, float)) and abs(v) <= SIZE_LIMIT for v in saved["rect"])):
            self.board = {"name": saved["name"][:64], "rect": [float(v) for v in saved["rect"]],
                          "set_at": saved.get("set_at"), **stock(saved)}

    def doc(self):
        return {"motion_guard": "on" if self.active else "off",
                "motion_guard_info": {"board": self.board, "last_refusal": self.last_refusal,
                                      "last_check": self.last_check, "file": f"{DOMAIN}/{MODEL_FILE}"}}

    # ---------------------------------------------------------------- the picture
    def _draw(self, sim, model, err, action, subtitle):
        """Executor: render and keep the picture of a check. Never raises."""
        from .motion3d import combined as render
        try:
            png = render(sim, model, err, title=action, subtitle=subtitle)
        except Exception:                                  # noqa: BLE001 - a picture must not block a check
            _LOGGER.exception("motion check picture for %s failed", action)
            return None, None
        folder = PICTURE_DIR or os.path.join(media_root(self.hub.hass), "motion")
        path = os.path.join(folder, time.strftime("%Y%m%d-%H%M%S") + ".png")
        try:
            os.makedirs(folder, 0o755, True)
            old = sorted(n for n in os.listdir(folder) if n.endswith(".png"))
            for n in old[:-(PICTURES_KEPT - 1)]:
                os.remove(os.path.join(folder, n))
            with open(path, "wb") as f:
                f.write(png)
        except OSError as e:
            _LOGGER.warning("motion check picture not saved: %s", e)
            path = None
        return png, path

    async def picture(self, sim, model, err, action, subtitle=""):
        """Draw a check (passed: err None), keep it as the motion_check image; returns its path."""
        png, path = await self.hub.hass.async_add_executor_job(self._draw, sim, model, err, action, subtitle)
        if png is None:
            return None
        self.png = png
        self.last_check = {"at": time.time(), "action": action, "passed": err is None,
                           "reason": str(err) if err is not None else None,
                           "unknown_width": sorted(sim.unknown),
                           "min_z": sim.min_z, "moves": sim.moves, "path": path}
        self.hub.notify()
        return path

    # ---------------------------------------------------------------- refusals
    async def refuse(self, action, err, model=None, subtitle=""):
        reason = str(err)
        self.last_refusal = {"at": time.time(), "action": action, "reason": reason}
        _LOGGER.warning("motion guard refused %s: %s", action, reason)
        sim = getattr(err, "sim", None)
        path = None
        if sim is not None and model is not None:
            path = await self.picture(sim, model, err, action, subtitle)
        async_dispatcher_send(self.hub.hass, self.hub.signal_event, "motion_refused",
                              {"action": action, "reason": reason, "picture": path})
        persistent_notification.async_create(self.hub.hass, f"{action}: {reason}", "Makera: move refused",
                                             f"{DOMAIN}_motion_refused")
        self.hub.notify()
        raise HomeAssistantError(f"Makera: motion guard refused {action}: {reason}")

    # ---------------------------------------------------------------- checks
    def check_program(self, model, status, gcode, level_area=None, level_height=5.0, overlap=False):
        """Raises MotionError (its .sim has the moves up to the refusal). Runs in an executor
        (long files). Returns run()'s result with "sim" for the picture."""
        sim = Sim(model, self.board_for(model, status), status, level_area, level_height, self.protected, overlap)
        sim.trace = []
        res = sim.run(gcode)
        res["sim"] = sim
        return res

    def check_jog(self, model, status, axis, sign, step):
        mpos = status.get("mpos")
        if not mpos or None in mpos:
            raise MotionError("the machine's position is unknown")
        target = list(mpos)
        target[" XYZ".index(axis) - 1] += sign * step
        sim = Sim(model, self.board_for(model, status), status)
        sim.trace = []
        kw = {"X": {"x": target[0]}, "Y": {"y": target[1]}, "Z": {"z": target[2]}}[axis]
        sim.move(1, machine=True, **kw)
        if axis == "Z" and sign < 0:
            self._standing_tool(sim, status)

    @staticmethod
    def _standing_tool(sim, status):
        """After a checked move down: a tool that does not turn must not go into the board."""
        z = sim.pos.z
        if (z is not None and not sim.pos.top and z < -Z0_EPS and not (status.get("spindle_rpm") or 0) > 0
                and sim.board.contains(*sim.pos.point())):
            raise sim._err(f"work Z {z:.3f} is below Z0 and the spindle is not turning: a standing tool "
                           "would be pushed into the board", None, None)

    # ---------------------------------------------------------------- set_board
    async def set_board(self, name, width=None, height=None, x=0.0, y=0.0, clear=False, material=None,
                        thickness=None, copper=None):
        model = await self.model()
        if model is None:
            raise HomeAssistantError(f"Makera: the motion guard is off (no {DOMAIN}/{MODEL_FILE})")
        size = (width or model.board_size[0], height or model.board_size[1])
        if not (0 < size[0] <= SIZE_LIMIT and 0 < size[1] <= SIZE_LIMIT):
            raise HomeAssistantError("Makera: bad board size")
        status = {}

        async def seq(s):
            status.update(await s.status() or {})
        await self.controls._do(seq)
        mpos = status.get("mpos")
        if not mpos or None in mpos or status.get("wpos_x") is None:
            raise HomeAssistantError("Makera: the machine's position is unknown")
        wco = (mpos[0] - status["wpos_x"], mpos[1] - status["wpos_y"])
        board = Board.at_origin(wco, size, x, y, name)
        self.finish()
        same = bool(self.board) and self.board["name"] == str(name)[:64]
        if clear or not same:
            self.cuts = Cuts()
        # the material stays when the same board is set again without it
        made_of = {**(stock(self.board) if same else {}),
                   **stock({"material": material, "thickness_mm": thickness, "copper_um": copper})}
        self.board = {"name": str(name)[:64], "rect": board.as_list(), "set_at": time.time(), **made_of}
        self.hub.save_soon()
        self.hub.notify()
        _LOGGER.info("board %s: machine X %.3f..%.3f Y %.3f..%.3f", name, *board.as_list()[::2],
                     *board.as_list()[1::2])
        return {"name": self.board["name"], "machine_rect": self.board["rect"], **made_of}

    # ---------------------------------------------------------------- safe moves
    async def safe_move_to(self, x, y, z_above_work=5.0):
        model = await self._model_on()
        res = {}

        async def seq(s):
            st = await s.status() or {}
            self._idle_status(st)
            sim = Sim(model, self.board_for(model, st), st)
            sim.trace = []
            lines = [top_line(model), xy_line(x, y)]
            sim.move(0, z=model.clearance_z, machine=True)
            sim.move(0, x=x, y=y)
            mx, my = sim.pos.point()
            lowered = sim.board.contains(mx, my)
            if lowered:
                if z_above_work < model.rapid_min:
                    raise MotionError(f"z_above_work {z_above_work:g} is below Z{model.rapid_min:g}: "
                                      "use safe_lower for the last part")
                sim.move(0, z=z_above_work)
                lines.append(z_rapid_line(z_above_work))
            for line in lines:
                await s.console(line)
            res.update(lowered=lowered, target_mpos=[round(mx, 3), round(my, 3)], lines=lines,
                       note=None if lowered else "outside the board: stayed at the top")
        await self._run("safe_move_to", seq, model)
        return res

    async def safe_lower(self, z, step=None, feed=50.0):
        model = await self._model_on()
        res = {}

        async def seq(s):
            st = await s.status() or {}
            self._idle_status(st)
            if not 0 < feed <= model.max_lower_feed:
                raise MotionError(f"feed {feed:g} is outside 1..{model.max_lower_feed:g} mm/min")
            sim = Sim(model, self.board_for(model, st), st)
            sim.trace = []
            if sim.pos.top and sim.zoff is None:
                raise MotionError("the head height is unknown")
            now = st["wpos_z"]
            target = z if step is None else max(z, now - abs(step))
            if target >= now:
                raise MotionError(f"work Z {target:.3f} is not below the current {now:.3f}")
            sim.move(1, z=target)
            self._standing_tool(sim, st)
            line = z_feed_line(target, feed)
            await s.console(line)
            res.update(work_z=round(target, 4), line=line)
        await self._run("safe_lower", seq, model)
        return res

    async def _model_on(self):
        model = await self.model()
        if model is None:
            raise HomeAssistantError(f"Makera: the motion guard is off (no {DOMAIN}/{MODEL_FILE}); "
                                     "safe moves need the machine model")
        return model

    def _idle_status(self, st):
        if st.get("state") not in ("Idle",):
            raise MotionError(f"the machine is {st.get('state') or 'not answering'}, not Idle")

    async def _run(self, action, seq, model):
        try:
            await self.controls._do(seq)
        except MotionError as err:
            await self.refuse(action, err, model)

