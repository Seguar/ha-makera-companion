"""Manual control (advanced option 'manual', needs 'controls'): jog, home, park, spindle and
starting a file from the machine's SD card.

Every command comes from client.py's fixed builders. Job starts need Idle and online.
Manual tool confirmation needs a live Tool prompt. The spindle can always be switched
off again if this module switched it on.
"""
import asyncio
from dataclasses import asdict
from hashlib import sha256
import logging
import os
import re
import time

from homeassistant.exceptions import HomeAssistantError

from .client import (CONFIRM_TOOL, GCODES_DIR, JOG_SPEEDS, JOG_STEPS, MAX_RPM, MIN_RPM, UPLOAD_MAX,
                     UPLOAD_SUFFIXES, TransferError, safe_name)
from .jobplan import LIMIT_MM, PlanError, bounds, m495_line, origin_line, tool_changes
from .guard import Guard
from .motion import MotionError
from .protocol import parse_tools
from .toolcheck import Program, Request, StartSettings, ToolCheck, ToolCheckRequired, check_status, status_key

_LOGGER = logging.getLogger(__name__)
UNLOCK_MAX_CODE = 21     # firmware halt codes 21+ need a reset or power cycle (Kernel.h)
MAX_PLANS = 50

MANUAL_WINDOW_S = 120          # a jog / home / park does not count as a job start
SPINDLE_WINDOW_S = 1800        # nor does a manual spindle run, for up to this long


class Manual:
    def __init__(self, hub, controls):
        self.hub = hub
        self.controls = controls
        self.step = "1"
        self.speed = "medium"
        self.rpm = 10000
        self.files = []                # names in /sd/gcodes, newest first
        self.selected = None
        self.spindle_on = False        # switched on by this module
        self.plans = {}                # uploaded name -> cutting area (xmin, ymin, xmax, ymax)
        self.guard = Guard(hub, controls)
        self.tool_check = ToolCheck(hub)
        self._uploaded = {}             # only uploads witnessed this session
        self._uploading = set()
        self._stop_count = 0

    def cancel_start(self):
        """Stop also cancels a queued start or the play following a buffered probe."""
        self._stop_count += 1
        self.tool_check.clear()

    def disconnected(self):
        self.cancel_start()
        self.guard.finish()
        self._uploaded.clear()

    # ---------------------------------------------------------------- saved cutting areas
    # Kept across restarts: 'cat' cannot read a file back on this firmware, so the area of a file
    # uploaded earlier is only known from the upload.
    def snapshot(self):
        return {n: list(b) for n, b in list(self.plans.items())[-MAX_PLANS:]}

    def restore(self, saved):
        if not isinstance(saved, dict):
            return
        for name, box in saved.items():
            if (safe_name(name) and isinstance(box, list) and len(box) == 4
                    and all(isinstance(v, (int, float)) and abs(v) <= LIMIT_MM for v in box)
                    and box[0] <= box[2] and box[1] <= box[3]):
                self.plans[name] = tuple(float(v) for v in box)

    # ---------------------------------------------------------------- gating
    def idle(self):
        t = self.hub.tracker
        return (self.controls.allowed() and t.state == "Idle" and not t.job_active
                and not t.paused_unconfirmed(time.time()))

    def can(self, action):
        if action == "confirm_tool_change":
            t = self.hub.tracker
            return self.controls.allowed() and t.state == "Tool" and not t.end_asap and not self.controls.hold_in_tool
        if action == "start_after_check":
            p = self.tool_check.pending
            return bool(self.idle() and p and p.user_id and p.request.start and not p.request.start.sd)
        if action == "unlock":
            return self.controls.allowed() and self.hub.tracker.state == "Alarm"
        if action == "spindle_off":
            return self.controls.allowed() and (self.spindle_on or not self.hub.tracker.job_active)
        if action == "sd_refresh":
            return self.controls.allowed() and not self.hub.tracker.job_active
        if action == "sd_start":
            return self.idle() and self.selected in self.files
        return self.idle()

    def _check(self, action):
        if not self.can(action):
            self.tool_check.clear()
            raise HomeAssistantError("Makera: manual control works only while the machine is idle "
                                     "and no job is running")
        if action not in ("start", "sd_start"):
            self.tool_check.clear()

    async def _send(self, fn, window):
        if window:
            self.hub.tracker.manual(time.time() + window)
        await self.controls._do(fn)

    # ---------------------------------------------------------------- actions
    async def jog(self, axis, sign):
        self._check("jog")
        if self.step not in JOG_STEPS or self.speed not in JOG_SPEEDS:
            raise HomeAssistantError("Makera: choose a jog step and speed")
        model = await self.guard.model()

        refused = {}

        async def seq(s):
            if model:                      # motion guard: check the jog from the real position
                try:
                    self.guard.check_jog(model, await s.status() or {}, axis, sign, float(self.step))
                except MotionError as err:
                    refused["err"] = err
                    return
            await s.jog(axis, sign, self.step, self.speed)
        await self._send(seq, MANUAL_WINDOW_S)
        if refused:
            await self.guard.refuse(f"jog {axis}{'-' if sign < 0 else '+'}{self.step}", refused["err"], model)
        _LOGGER.info("jog %s%s%s mm (%s)", axis, "-" if sign < 0 else "+", self.step, self.speed)

    # ---------------------------------------------------------------- motion guard moves
    async def set_board(self, name, width=None, height=None, x=0.0, y=0.0, clear=False):
        self._check("board")
        return await self.guard.set_board(name, width, height, x, y, clear)

    async def safe_move_to(self, x, y, z_above_work=5.0):
        self._check("move")
        self.hub.tracker.manual(time.time() + MANUAL_WINDOW_S)
        return await self.guard.safe_move_to(x, y, z_above_work)

    async def safe_lower(self, z, step=None, feed=50.0):
        self._check("move")
        self.hub.tracker.manual(time.time() + MANUAL_WINDOW_S)
        return await self.guard.safe_lower(z, step, feed)

    async def home(self):
        self._check("home")
        await self._send(lambda s: s.command("home"), MANUAL_WINDOW_S)
        _LOGGER.info("home")

    async def park(self):
        self._check("park")
        await self._send(lambda s: s.command("park"), MANUAL_WINDOW_S)
        _LOGGER.info("park at clearance")

    async def spindle_start(self):
        self._check("spindle_on")
        rpm = int(self.rpm)
        if not MIN_RPM <= rpm <= MAX_RPM:
            raise HomeAssistantError(f"Makera: spindle speed must be {MIN_RPM}-{MAX_RPM} rpm")
        await self._send(lambda s: s.spindle_on(rpm), SPINDLE_WINDOW_S)
        self.spindle_on = True
        self.hub.notify()
        _LOGGER.info("spindle on %s rpm", rpm)

    async def spindle_stop(self):
        self._check("spindle_off")
        await self.controls._do(lambda s: s.command("spindle_off"))
        self.spindle_on = False
        self.hub.notify()
        _LOGGER.info("spindle off")

    async def refresh_files(self):
        self._check("sd_refresh")

        files = await self.controls._do(lambda s: s.listing(GCODES_DIR))
        files.sort(key=lambda f: f[2], reverse=True)
        self.files = [name for name, _size, _stamp in files if safe_name(name)]
        if self.selected not in self.files:
            self.selected = self.files[0] if self.files else None
        self.hub.notify()

    async def start_file(self, context=None):
        """The selected SD file, without leveling; refused like start_job when its first tool
        change is to the tool already in the spindle."""
        self._check("sd_start")
        await self.start_job(self.selected, level=False, context=context, sd=True)

    async def start_after_check(self, context):
        """Operator retry of a service request. Cannot supply a file or change its options."""
        self.tool_check.tick()
        if not self.can("start_after_check"):
            raise HomeAssistantError("Makera: no verified job start")
        await self.start_job(**asdict(self.tool_check.pending.request.start), context=context)

    # ---------------------------------------------------------------- agent job steps (services)
    # upload -> (origin) -> start with Z probe + leveling -> confirm manual tool changes. Same
    # gating as above: the machine idle, no job; the tool confirmation only in Tool.
    async def upload(self, path=None, name=None, content=None):
        """From a file in an allowed folder (path), or from the text itself (content + name)."""
        self._check("upload")
        if (path is None) == (content is None):
            raise HomeAssistantError("Makera: give either path or content")
        if content is not None:
            if not name:
                raise HomeAssistantError("Makera: content needs a file name")
            data = content.encode("utf-8")
            if not 0 < len(data) <= UPLOAD_MAX:
                raise HomeAssistantError(f"Makera: content is empty or larger than {UPLOAD_MAX // 1048576} MB")
        elif not self.hub.hass.config.is_allowed_path(path):
            raise HomeAssistantError(f"Makera: {path} is not in an allowed folder (e.g. /media)")
        name = name or os.path.basename(path)
        if not safe_name(name) or not name.lower().endswith(UPLOAD_SUFFIXES):
            raise HomeAssistantError(f"Makera: bad file name {name!r} (letters, digits, _ . - ( ), "
                                     f"ending in {', '.join(UPLOAD_SUFFIXES)})")
        if content is None:
            data = await self.hub.hass.async_add_executor_job(_read, path)
        text = data.decode("utf-8", "replace")
        try:
            box = bounds(text)
        except PlanError as err:
            raise HomeAssistantError(f"Makera: {err}") from err

        def keep_going():
            return self.controls.allowed() and self.hub.tracker.state == "Idle"
        if name in self._uploading:
            raise HomeAssistantError("Makera: another upload of this file is in progress")
        self._uploading.add(name)
        self._uploaded.pop(name, None)
        self.tool_check.clear()
        try:
            blocks = await self.controls._do(lambda s: s.upload(name, data, keep_going))
            if self.hub.monitor:
                await self.hub.monitor.remember(name, data)
            self._uploaded[name] = sha256(data).digest()
        except TransferError as err:
            raise HomeAssistantError(f"Makera: upload failed: {err}") from err
        finally:
            self._uploading.remove(name)
            self.tool_check.clear()
        self.plans.pop(name, None)
        self.plans[name] = box          # newest last
        while len(self.plans) > MAX_PLANS:
            oldest = next(iter(self.plans))
            del self.plans[oldest]
            self._uploaded.pop(oldest, None)
        self.hub.save_soon()
        if name not in self.files:
            self.files.insert(0, name)
        self.selected = name
        self.hub.notify()
        _LOGGER.info("uploaded %s/%s (%d bytes, %d blocks), cutting area %s", GCODES_DIR, name, len(data), blocks, box)
        names = parse_tools(text)
        plan = [{"tool": t, "line": n, "name": names.get(t) or ("wired Z probe" if t == 0 else None)}
                for n, t in tool_changes(text)]
        return {"name": name, "bytes": len(data), "area": box, "tools": plan}

    async def set_origin(self, x=0.0, y=0.0):
        self._check("origin")
        try:
            line = origin_line(x, y)
        except PlanError as err:
            raise HomeAssistantError(f"Makera: {err}") from err
        await self._send(lambda s: s.console(line), MANUAL_WINDOW_S)
        _LOGGER.info("work origin: %s", line)

    async def start_job(self, name, level=True, points_x=None, points_y=None, clearance=5.0, force=False,
                        force_motion=False, overlap=False, *, context=None, sd=False):
        """'buffer M495 ...' (Z probe + leveling over the file's cutting area), then 'play'
        100 ms later, as Makera Studio does. The area is known from this module's upload.
        Without leveling, refused (unless force) when the file's first tool change is to the tool
        reported active. Force does not override the operator tool check setting."""
        self._check("start")
        attempt = self.tool_check.pending
        stop_count = self._stop_count
        if not safe_name(name):
            raise HomeAssistantError(f"Makera: bad file name {name!r}")
        line = None
        box = self.plans.get(name)
        if level:
            if box is None:
                raise HomeAssistantError("Makera: upload the file through Makera Companion first, so its "
                                         "cutting area is known (or start without leveling)")
            try:
                line = m495_line(box, points_x, points_y, clearance)
            except PlanError as err:
                raise HomeAssistantError(f"Makera: {err}") from err
        program = await self.hub.hass.async_add_executor_job(Program.read, self.hub.monitor, name)
        text = program.text
        model = await self.guard.model()
        if model and text is None and not force_motion:
            raise HomeAssistantError("Makera: the motion guard needs the file's G-code: upload it through "
                                     "Makera Companion first (or start with force_motion: true)")
        first = program.first
        before, checked = {}, {}

        async def seq(s):
            st = await s.status() or {}
            check_status(st, "Idle")
            before["tool"] = st.get("tool")
            if not line and not force and first is not None and first >= 0 and st.get("tool") == first:
                raise HomeAssistantError(
                    f"Makera: controller reports T{first} already active. The first change to T{first} "
                    "will skip the prompt and measurement. Use leveling or inspect the tool before "
                    "using force: true")
            if model and not force_motion:
                try:
                    plan = await self.hub.hass.async_add_executor_job(
                        self.guard.check_program, model, st, text, box if line else None, clearance, overlap)
                except MotionError as err:
                    checked["err"] = err
                    return                     # refused outside the session (the picture takes a moment)
                checked["sim"] = plan["sim"]
                _LOGGER.info("motion guard: %s passed (deepest work Z %s)", name, plan["min_z"])
                live = await s.status() or {}       # simulation may have taken seconds
                if status_key(live) != status_key(st):
                    raise HomeAssistantError("Makera: status changed during simulation. Check the machine again")
            if stop_count != self._stop_count or not self.idle() or (sd and self.selected != name):
                raise HomeAssistantError("Makera: machine or selection changed before start")
            if name in self._uploading or self.plans.get(name) != box:
                raise HomeAssistantError("Makera: the file changed before start. Check the upload")
            uploaded = self._uploaded.get(name)
            if uploaded and uploaded != program.digest:
                raise HomeAssistantError("Makera: cached file differs from the upload. Upload it again")
            tool = program.before_start(st["tool"], level, bool(uploaded))
            request = None
            if tool is not None:
                settings = StartSettings(name, level, points_x, points_y, clearance, force, force_motion, overlap, sd)
                request = Request("Start SD file" if sd else "Start job", name, tool, program.names.get(tool),
                                  status_key(st), (program.digest, line), settings.describe(line, bool(text)), settings)
            self.tool_check.require(request, attempt, context)
            self.hub.tracker.manual(0.0)       # a started file is a job
            if line:
                await s.console(line)
                await asyncio.sleep(0.1)
                if stop_count != self._stop_count:
                    raise HomeAssistantError("Makera: start cancelled after leveling request. Playback withheld")
            await s.play(name)
            if self.hub.heightmap:
                self.hub.heightmap.program_started(bool(line))
            self.guard.reserve(name, text, checked.get("sim"))
        await self._guarded(seq, attempt)
        how = "leveled" if line else "not leveled"
        if "err" in checked:
            self.tool_check.clear()
            await self.guard.refuse(f"start {name}", checked["err"], model, how)
        if "sim" in checked:                   # the passed check's picture, after the start
            self.hub.hass.async_create_task(self.guard.picture(checked["sim"], model, None, f"start {name}", how))
        if self.hub.jobinfo:
            self.hub.jobinfo.set_file(f"{GCODES_DIR}/{name}")     # tool names before the first prompt
            grid = re.search(r"I(\d+)J(\d+)", line) if line else None
            self.hub.jobinfo.set_start(f"{grid.group(1)}x{grid.group(2)}" if grid else ("on" if line else None),
                                       before.get("tool"))
        _LOGGER.info("started %s/%s%s", GCODES_DIR, name, f" with {line.strip()}" if line else "")
        return {"name": name, "leveling": line.strip() if line else None}

    async def check_job(self, name, level=True, points_x=None, points_y=None, clearance=5.0, overlap=False,
                        *, test_cancel=False):
        """The motion guard's check of a file from the machine's real position, without starting
        it: reads the status only. Returns the verdict; the picture is the motion_check image."""
        if not safe_name(name):
            raise HomeAssistantError(f"Makera: bad file name {name!r}")
        stop_count = self._stop_count
        if test_cancel and not self.tool_check.enabled:
            raise HomeAssistantError("Makera: operator tool check is off")
        if test_cancel and (not self.idle() or self.tool_check.pending):
            raise HomeAssistantError("Makera: cancellation test needs Idle with no open tool check")
        model = await self.guard.model()
        if model is None:
            raise HomeAssistantError("Makera: the motion guard is off (no machine.json)")
        program = await self.hub.hass.async_add_executor_job(Program.read, self.hub.monitor, name)
        text = program.text
        if text is None:
            raise HomeAssistantError("Makera: upload the file through Makera Companion first, so its G-code is known")
        box = None
        if level:
            box = self.plans.get(name)
            if box is None:
                raise HomeAssistantError("Makera: the file's cutting area is unknown: upload it through "
                                         "Makera Companion first (or check without leveling)")
            try:
                m495_line(box, points_x, points_y, clearance)
            except PlanError as err:
                raise HomeAssistantError(f"Makera: {err}") from err
        st = {}

        async def seq(s):
            st.update(await s.status() or {})
            self.tool_check.observe(st)
        await self.controls._do(seq)
        preview = program.preview(st, level, self._uploaded.get(name))
        if not self.tool_check.enabled and preview["when"] != "blocked":
            preview = {"when": "disabled", "tool": preview["tool"]}
        how = "leveled" if level else "not leveled"
        try:
            plan = await self.hub.hass.async_add_executor_job(
                self.guard.check_program, model, st, text, box, clearance, overlap)
        except MotionError as err:
            sim = err.sim
            if sim is None:
                raise HomeAssistantError(f"Makera: {err}") from err
            path = await self.guard.picture(sim, model, err, f"check {name}", how)
            return {"name": name, "passed": False, "reason": str(err), "line": err.line_no,
                    "unknown_width": sorted(sim.unknown), "picture": path, "tool_check": preview}
        path = await self.guard.picture(plan["sim"], model, None, f"check {name}", how)
        if test_cancel and preview["when"] == "before_start":
            if stop_count != self._stop_count or not self.idle():
                raise HomeAssistantError("Makera: machine state changed during the cancellation test")
            self.tool_check.test_cancel(name, st)
            preview["test_only"] = True
        return {"name": name, "passed": True, "min_z": plan["min_z"], "moves": plan["sim"].moves,
                "unknown_width": plan["unknown_width"], "picture": path, "tool_check": preview}

    async def unlock(self):
        """'$X': clear the Alarm (halt) state. Nothing moves; the firmware then asks for homing.
        Refused for halt reasons that need a reset or power cycle, and when no reason is given."""
        if not self.can("unlock"):
            raise HomeAssistantError("Makera: the machine is not in Alarm")

        async def seq(s):
            st = await s.status() or {}
            if st.get("state") != "Alarm":
                raise HomeAssistantError("Makera: the machine is not in Alarm")
            code, reason = st.get("halt_code"), st.get("halt_reason")
            if code is None:
                raise HomeAssistantError("Makera: the machine reports no halt reason; unlock it at the "
                                         "machine or in Makera Studio")
            if code >= UNLOCK_MAX_CODE:
                raise HomeAssistantError(f"Makera: '{reason}' needs a reset or power cycle at the machine")
            await s.command("unlock")
            await asyncio.sleep(0.5)
            return reason
        reason = await self.controls._do(seq)
        self.controls.alarm = None
        _LOGGER.warning("unlock ($X) sent after halt '%s'; home the machine before the next job", reason)
        return reason

    async def _guarded(self, seq, attempt):
        """Lose a grant on any failed precondition or interrupted session."""
        try:
            await self.controls._do(seq)
        except ToolCheckRequired:
            raise
        except BaseException:
            if self.tool_check.pending is attempt:
                self.tool_check.clear()
            raise

    async def confirm_tool_change(self, context=None):
        """'M490.2': the new tool is in. Only in Tool, only on a manual tool changer."""
        if not self.can("confirm_tool_change"):
            self.tool_check.clear()
            raise HomeAssistantError("Makera: the machine is not waiting for a tool change")
        attempt = self.tool_check.pending

        async def seq(s):
            st = await s.status() or {}
            check_status(st, "Tool")
            self.guard.observe(st)
            tracker, job = self.hub.tracker, self.hub.jobinfo
            if not self.can("confirm_tool_change"):
                raise HomeAssistantError("Makera: the machine is not waiting for a tool change")
            target = st["target_tool"]
            request = Request("Confirm tool change", job.file_name, target, job.tools.get(target),
                              status_key(st), (tracker.job_start, tracker.tool_since, tracker.tool_changes))
            self.tool_check.require(request, attempt, context)
            await s._send(CONFIRM_TOOL)
            await asyncio.sleep(0.2)          # let it arrive before the session closes
        await self._guarded(seq, attempt)
        _LOGGER.info("tool change confirmed (M490.2)")


def _read(path):
    size = os.path.getsize(path)
    if not 0 < size <= UPLOAD_MAX:
        raise HomeAssistantError(f"Makera: {path} is empty or larger than {UPLOAD_MAX // 1048576} MB")
    with open(path, "rb") as f:
        return f.read()
