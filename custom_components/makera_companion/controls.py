"""The user's controls: job pause / resume / stop, work light, fans, external output and the
collector / air / bed-clean auto modes. Off unless the 'controls' option is on.

Pause = 'suspend'; once the beacon reports Pause (queued moves finished) 'M5'. The machine's
after_suspend G-code is empty, so without M5 the spindle would keep turning on a stationary tool.
Resume = 'M3 S<rpm at pause>', 'G4 S4' (spin-up), 'resume'. Resume drives the tool back to the
saved position, so a UI should ask to confirm. A spindle that stood still when the pause was
asked for (probing with the wired probe, a tool being measured) is not started by Resume.

The beacon only says which buttons to offer. Every command that depends on the machine's state
reads the live status ('?') in its own connection first and is refused when that disagrees.
"""
import asyncio
import logging
import time

from homeassistant.exceptions import HomeAssistantError

from .client import CONFIRM_TOOL, ESTOP, MAX_RPM, MIN_RPM, Session

_LOGGER = logging.getLogger(__name__)
REFRESH_IDLE_S = 60
CONFIRM_DELAY_S = 1.5
PAUSE_HOLD_S = 1800      # keep a job open this long if a pause request ends in Idle instead of Pause
PAUSE_WAIT_S = 600        # how long a requested pause may take to reach the Pause state
STOPPABLE = {"Run", "Pause", "Hold", "Tool", "Wait"}
ABORT_CHECKS, ABORT_CHECK_S = 5, 1.0      # wait up to 5 s for the firmware to close the file
M5_TRIES, M5_RETRY_S = 3, 2.0             # the spindle stop after a pause
ALARM_FRESH_S = 5.0                       # an Alarm beacon older than this does not block an emergency stop
ESTOP_RETRY_S = 0.2
ESTOP_CLEAR_S = 3.0                       # other connections stand back this long for an emergency stop


def live_state(st, *states):
    """The live status must show one of states; otherwise nothing is sent."""
    state = (st or {}).get("state")
    if state not in states:
        raise HomeAssistantError(
            f"Makera: the machine reports {state or 'nothing'} now, not {' or '.join(states)}. Nothing was sent")
    return st


class Controls:
    def __init__(self, hub):
        self.hub = hub
        self.lock = asyncio.Lock()
        self.accessories = {}        # from diagnose
        self.modes = {}              # collector_auto / auto_air / auto_bed_clean from status
        self.updated = 0.0
        self.pause_pending_until = 0.0
        self.paused_rpm = None
        self.hold_in_tool = False   # suspended by the height-map gate during a tool change
        self.hold_spindle_off = False   # suspended by a check while the spindle stood still
        self.alarm = None           # {'code', 'reason'} read once when the machine enters Alarm
        self.waiting = 0            # user commands waiting for the connection (a monitor fetch yields)
        self.estop_until = 0.0      # while an emergency stop goes out, every other connection yields
        self.task = None

    # ---------------------------------------------------------------- gating
    def allowed(self):
        return self.hub.controls_allowed()

    def can(self, action):
        if action == "estop":
            return self.can_estop()
        if not self.allowed():
            return False
        t = self.hub.tracker
        own = bool(self.hub.manual and self.hub.manual.own_program(time.time()))   # HA sent 'play' just now
        if action == "pause":
            return t.state == "Run" and (t.job_active or own)
        if action == "resume":
            return t.state == "Pause"
        if action == "stop":
            return ((t.state in STOPPABLE and (t.job_active or own or t.state in ("Pause", "Hold")))
                    or t.paused_unconfirmed(time.time()))
        return True

    def can_estop(self):
        """Offered whenever the machine's address is known, also while the beacon is stale: the
        stop itself tells whether it arrived. Not in an Alarm that a beacon of the last seconds
        reports: there a second stop would only replace the halt reason."""
        return self.hub.estop_allowed() and not self._in_alarm()

    def _in_alarm(self):
        t = self.hub.tracker
        return t.state == "Alarm" and time.time() - t.last_seen <= ALARM_FRESH_S

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        self.task = self.hub.hass.async_create_background_task(self._run(), "makera_companion controls")

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _run(self):
        await asyncio.sleep(5)
        while True:
            try:
                if self.allowed() and not self.hub.tracker.job_active:
                    await self.refresh(quiet=True)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad reply must not end the accessory reads for good
                _LOGGER.exception("controls refresh failed")
            await asyncio.sleep(REFRESH_IDLE_S)

    # ---------------------------------------------------------------- reads
    async def refresh(self, quiet=False):
        try:
            async with self.lock, Session(self.hub.ip, self.allowed) as s:
                st = await s.status()
                if self.hub.manual:
                    self.hub.manual.tool_check.observe(st)
                diag = await s.diagnose()
        except (OSError, asyncio.TimeoutError, PermissionError) as err:
            if self.hub.manual:
                self.hub.manual.tool_check.clear()
            if not quiet:
                raise HomeAssistantError(f"Makera: cannot read the machine: {err}") from err
            _LOGGER.debug("controls refresh failed: %s", err)
            return
        if st:
            self.modes = {k: st[k] for k in ("collector_auto", "auto_air", "auto_bed_clean") if k in st}
        if diag:
            self.accessories = diag
        self.updated = time.time()
        self.hub.notify()

    # ---------------------------------------------------------------- actions
    async def _do(self, fn):
        self.waiting += 1
        waiting = True
        try:
            async with self.lock:
                self.waiting -= 1
                waiting = False
                async with Session(self.hub.ip, self.allowed) as s:
                    return await fn(s)
        except PermissionError as err:
            raise HomeAssistantError("Makera: controls are off or the machine is offline") from err
        except (OSError, asyncio.TimeoutError) as err:
            raise HomeAssistantError(f"Makera: command failed: {err}") from err
        finally:
            if waiting:
                self.waiting -= 1

    async def pause(self):
        if not self.can("pause"):
            raise HomeAssistantError("Makera: nothing to pause (no running job)")
        seen = {}

        async def seq(s):
            st = await s.status()
            if st:                           # no reply: pause anyway, the beacon says it runs
                # Idle with a file playing: a gap between two lines (queue empty, spindle off)
                if not (st.get("state") == "Idle" and not await s.not_playing()):
                    live_state(st, "Run", "Wait")
                if self.hub.manual:
                    self.hub.manual.guard.observe(st)
                rpm = st.get("spindle_rpm")          # None: the spindle did not answer; not "stood still"
                seen["turning"] = None if rpm is None else rpm > 0
                seen["rpm"] = _rpm(st)
            await s.command("suspend")
        await self._do(seq)
        turning = seen.get("turning")
        self.paused_rpm = seen.get("rpm") if turning is not False else None
        # A hold by a check that was resumed outside HA must not make this resume a plain one;
        # a spindle that stood still (probe fitted, tool being measured) must not be started.
        self.hold_in_tool = False
        self.hold_spindle_off = turning is False
        self.pause_pending_until = time.time() + PAUSE_WAIT_S
        self.hub.tracker.hold(time.time() + PAUSE_HOLD_S)
        self.hub.save_soon()
        _LOGGER.info("pause requested (spindle %s)", f"{self.paused_rpm} rpm saved" if turning is not False
                     else "was not turning")
        if self.hub.tracker.state == "Pause":
            self.hub.hass.async_create_task(self.on_paused())

    async def hold_for_map(self):
        """Height-map gate: suspend the job at the tool prompt that follows the probing, and
        nowhere else. Returns True if 'suspend' was sent. The spindle is off there, so resume
        after this hold is a plain 'resume': the program starts the spindle after its tool
        change. A machine that is cutting is never suspended by a check (2026-12-14: a hold
        in Run left a V-bit standing in the copper)."""
        return await self._hold("Tool", "height map")

    async def hold_for_z(self):
        """Z drift inside a job: suspend at a tool prompt, or in Run while the spindle stands
        still (after a tool was measured, before the program starts it). Never in a cut."""
        return await self._hold("Tool or stopped spindle", "Z drift")

    async def _hold(self, where, why):
        t = self.hub.tracker
        if not (self.allowed() and t.job_active and t.state in ("Run", "Tool")):
            return False
        if where == "Tool" and t.state != "Tool":
            _LOGGER.warning("%s check: the machine is not at a tool prompt; not suspended", why)
            return False
        if self.hub.manual:
            self.hub.manual.tool_check.clear()
        sent = {}

        async def seq(s):
            st = await s.status() or {}
            if self.hub.manual:
                self.hub.manual.guard.observe(st)
            live = st.get("state")
            turning = (st.get("spindle_rpm") or 0) > 0
            if live not in ("Run", "Tool") or (where == "Tool" and live != "Tool") or turning or (
                    live == "Run" and st.get("spindle_rpm") is None):
                sent["skip"] = f"state {live}, spindle {st.get('spindle_rpm')} rpm"
                return
            sent["in_tool"] = live == "Tool"
            await s.command("suspend")
        await self._do(seq)
        if "skip" in sent:
            _LOGGER.warning("%s check: not suspended (%s)", why, sent["skip"])
            return False
        self.paused_rpm = None
        self.hold_in_tool = sent["in_tool"]
        self.hold_spindle_off = True     # resume must not start a spindle that was not turning
        if self.hub.manual:
            self.hub.manual.tool_check.clear()
            self.hub.notify()
        self.pause_pending_until = time.time() + PAUSE_WAIT_S
        t.hold(time.time() + PAUSE_HOLD_S)
        self.hub.save_soon()
        _LOGGER.warning("job suspended by the %s check (%s)", why,
                        "at the tool prompt" if sent["in_tool"] else "spindle stopped")
        if t.state == "Pause":
            self.hub.hass.async_create_task(self.on_paused())
        return True

    async def on_paused(self):
        """Called by the hub when the beacon reports Pause after a pause request: stop the
        spindle. Tried M5_TRIES times; a spindle left turning is reported."""
        if time.time() > self.pause_pending_until:
            return
        self.pause_pending_until = 0.0

        gone = {}

        async def seq(s):
            st = await s.status()
            if not st:
                raise HomeAssistantError("Makera: no status reply")
            if st.get("state") != "Pause":
                # resumed or stopped meanwhile: an M5 now would stop the spindle of a running cut
                gone["state"] = st.get("state")
                return
            if (st.get("spindle_rpm") or 0) > 0 and self.hold_spindle_off and not self.hold_in_tool:
                # it started between the pause request and the stop: Resume must start it again
                self.hold_spindle_off, self.paused_rpm = False, _rpm(st)
                self.hub.save_soon()
            await s.command("spindle_off")
        err = None
        for n in range(M5_TRIES):
            if n:
                await asyncio.sleep(M5_RETRY_S)
            try:
                await self._do(seq)
            except HomeAssistantError as e:
                err = e
                continue
            if gone:
                _LOGGER.info("no longer paused (%s): spindle left as it is", gone["state"])
            else:
                _LOGGER.info("paused: spindle off")
            break
        else:
            _LOGGER.error("paused, but the spindle-off command failed %d times: %s", M5_TRIES, err)
            self.hub.report(
                "spindle_after_pause", "The job is paused, but the spindle-off command did not get through "
                f"({err}). The spindle may still be turning: press Spindle off, or Stop / Emergency stop.")
        await self.refresh(quiet=True)

    def pause_over(self):
        """The machine left Pause (resumed or stopped, also outside HA): what was noted for
        the resume of that pause must not be used for a later one."""
        if self.paused_rpm is not None or self.hold_in_tool or self.hold_spindle_off:
            self.paused_rpm = None
            self.hold_in_tool = self.hold_spindle_off = False
            self.hub.save_soon()

    async def resume(self):
        if not self.can("resume"):
            raise HomeAssistantError("Makera: the machine is not paused")

        async def seq(s):
            st = live_state(await s.status(), "Pause")
            running = (st.get("spindle_rpm") or 0) >= MIN_RPM
            rpm = self.paused_rpm or int(st.get("spindle_target") or 0)
            if not running and not self.hold_in_tool and not self.hold_spindle_off:
                if not MIN_RPM <= rpm <= MAX_RPM:
                    raise HomeAssistantError("Makera: spindle speed before the pause is unknown; resume in Makera Studio")
                await s.spindle_on(rpm)
                await s.dwell()
            await s.command("resume")
        await self._do(seq)
        self.paused_rpm = None
        self.hold_in_tool = self.hold_spindle_off = False
        self.hub.save_soon()
        self.hub.notify()
        _LOGGER.info("resume sent")

    async def emergency_stop(self):
        """Ctrl-X, as Makera Studio's Stop: the firmware halts at once and drops the job (Alarm,
        reason 'manual'). Not reversible; clear it with Unlock (manual option), Studio or the
        machine. Sent on its own connection, so it never waits behind another command."""
        if self.hub.manual:
            self.hub.manual.cancel_start()
        if not self.hub.estop_allowed():
            raise HomeAssistantError("Makera: controls are off or the machine's address is not known")
        if self._in_alarm():
            raise HomeAssistantError("Makera: the machine is already in Alarm (a second stop would only "
                                     "replace its halt reason)")
        # Not gated by the beacon: a stale beacon must not block a stop. Other connections (an
        # upload, a download, a status read) give way so this one is not refused by the module.
        # The module may refuse a connection while another one is still closing: try again
        # until the others have had ESTOP_CLEAR_S to let go.
        deadline = self.estop_until = time.time() + ESTOP_CLEAR_S
        try:
            while True:
                try:
                    async with Session(self.hub.ip, self.hub.estop_allowed) as s:
                        await s._send(ESTOP)
                        await asyncio.sleep(0.2)          # let it arrive before the session closes
                    break
                except PermissionError as err:
                    raise HomeAssistantError(
                        "Makera: controls are off or the machine's address is not known") from err
                except (OSError, asyncio.TimeoutError) as err:
                    if time.time() >= deadline:
                        raise HomeAssistantError(f"Makera: emergency stop failed: {err}") from err
                    await asyncio.sleep(ESTOP_RETRY_S)
        finally:
            self.estop_until = 0.0
        if self.hub.manual:
            self.hub.manual.program_over()
        self.hub.tracker.hold(0.0)
        self.hub.tracker.end_soon()
        self.pause_pending_until = 0.0
        self.paused_rpm = None
        self.hold_in_tool = self.hold_spindle_off = False
        _LOGGER.warning("emergency stop sent (Ctrl-X)")

    async def read_alarm(self):
        """One '?' when the machine enters Alarm: why it halted (shown on the Unlock button)."""
        try:
            st = await self._do(lambda s: s.status())
        except HomeAssistantError as err:
            _LOGGER.debug("alarm read failed: %s", err)
            return
        if st and st.get("state") == "Alarm":
            self.alarm = {"code": st.get("halt_code"), "reason": st.get("halt_reason")}
            _LOGGER.info("alarm: %s", self.alarm)
            self.hub.notify()

    async def stop_job(self):
        if self.hub.manual:
            self.hub.manual.cancel_start()
        if not self.can("stop"):
            raise HomeAssistantError("Makera: no job to stop")
        in_tool = self.hub.tracker.state == "Tool" or self.hold_in_tool
        guard = self.hub.manual.guard if self.hub.manual else None
        run = guard.pending if guard else None

        async def seq(s):
            await s.command("abort")
            if in_tool:
                return await self._end_tool_wait(s)
            # No extra traffic before abort. Only a guarded playback needs a final snapshot.
            if run and run is guard.pending:
                try:
                    if await s.not_playing():
                        return None, await s.status()
                except (OSError, asyncio.TimeoutError, PermissionError) as err:
                    _LOGGER.debug("could not read final playback position: %s", err)
            return None, None
        ended, status = await self._do(seq)
        self.hub.tracker.hold(0.0)
        if ended is not False:             # not left waiting in Tool
            self.hub.tracker.end_soon()
        self.pause_pending_until = 0.0
        self.paused_rpm = None
        self.hold_in_tool = self.hold_spindle_off = False
        if self.hub.manual and ended is not False:
            self.hub.manual.play_until = 0.0
        _LOGGER.info("abort sent%s", "" if ended is None else
                     " and the tool wait ended (M490.2)" if ended else ", the machine still waits for a tool")
        if run and status:
            await guard.stopped(run, status)

    # On a manual tool changer 'abort' closes the file but leaves the tool wait (state Tool) in
    # place; Studio's Stop is an emergency stop (Ctrl-X -> Alarm -> Unlock) instead. Here the wait
    # is ended with M490.2, the same as the machine's button, but only once the firmware says the
    # file is closed, so it can never continue the program.
    async def _end_tool_wait(self, s):
        for _ in range(ABORT_CHECKS):
            await asyncio.sleep(ABORT_CHECK_S)
            if await s.not_playing():
                break
        else:
            _LOGGER.warning("abort: the file still plays, the tool wait is left as it is")
            return False, None
        st = await s.status() or {}
        if st.get("state") != "Tool" or st.get("functions") is None or st["functions"] & 4:
            return False, st
        await s._send(CONFIRM_TOOL)
        await asyncio.sleep(0.2)
        return True, st

    # The firmware applies an M-code a moment after it arrives, so a diagnose read in the same
    # instant still shows the old state. Show the commanded state at once, then confirm.
    _ACCESSORY = {"light": "work_light"}
    _MODES = ("collector_auto", "auto_air", "auto_bed_clean")

    def _expect(self, name, on, percent=None):
        if name in self._MODES:
            self.modes[name] = on
        else:
            key = self._ACCESSORY.get(name, name)
            if key == "work_light":
                self.accessories[key] = on
            else:
                old = self.accessories.get(key) or (False, 0)
                self.accessories[key] = (on, percent if on and percent else old[1])
        self.hub.notify()

    async def _confirm(self):
        await asyncio.sleep(CONFIRM_DELAY_S)
        await self.refresh(quiet=True)

    async def switch(self, name, on):
        await self._do(lambda s: s.command(f"{name}_{'on' if on else 'off'}"))
        self._expect(name, on)
        await self._confirm()

    async def power(self, name, percent):
        if percent is None or percent <= 0:
            await self._do(lambda s: s.command(f"{name}_off"))
            self._expect(name, False)
        else:
            pct = min(100, max(5, int(round(percent / 5.0)) * 5))
            await self._do(lambda s: s.power(f"{name}_on", pct))
            self._expect(name, True, pct)
        await self._confirm()


def _rpm(st):
    """The speed to restore after a pause: the commanded one, else the measured one."""
    for key in ("spindle_target", "spindle_rpm"):
        try:
            rpm = int(st.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if MIN_RPM <= rpm <= MAX_RPM:
            return rpm
    return None
