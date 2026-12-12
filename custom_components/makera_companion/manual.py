"""Manual control (advanced option 'manual', needs 'controls'): jog, home, park, spindle and
starting a file from the machine's SD card.

Every command comes from client.py's fixed builders. Nothing is sent while a job is running or
paused: the machine must be Idle, online and the controls allowed. The spindle can always be
switched off again if this module switched it on.
"""
import logging
import time

from homeassistant.exceptions import HomeAssistantError

from .client import GCODES_DIR, JOG_SPEEDS, JOG_STEPS, MAX_RPM, MIN_RPM, safe_name

_LOGGER = logging.getLogger(__name__)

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

    # ---------------------------------------------------------------- gating
    def idle(self):
        t = self.hub.tracker
        return (self.controls.allowed() and t.state == "Idle" and not t.job_active
                and not t.paused_unconfirmed(time.time()))

    def can(self, action):
        if action == "spindle_off":
            return self.controls.allowed() and (self.spindle_on or not self.hub.tracker.job_active)
        if action == "sd_refresh":
            return self.controls.allowed() and not self.hub.tracker.job_active
        if action == "sd_start":
            return self.idle() and self.selected in self.files
        return self.idle()

    def _check(self, action):
        if not self.can(action):
            raise HomeAssistantError("Makera: manual control works only while the machine is idle "
                                     "and no job is running")

    async def _send(self, fn, window):
        if window:
            self.hub.tracker.manual(time.time() + window)
        await self.controls._do(fn)

    # ---------------------------------------------------------------- actions
    async def jog(self, axis, sign):
        self._check("jog")
        if self.step not in JOG_STEPS or self.speed not in JOG_SPEEDS:
            raise HomeAssistantError("Makera: choose a jog step and speed")
        await self._send(lambda s: s.jog(axis, sign, self.step, self.speed), MANUAL_WINDOW_S)
        _LOGGER.info("jog %s%s%s mm (%s)", axis, "-" if sign < 0 else "+", self.step, self.speed)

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

    async def start_file(self):
        self._check("sd_start")
        name = self.selected
        self.hub.tracker.manual(0.0)       # a started file is a job
        await self.controls._do(lambda s: s.play(name))
        _LOGGER.info("started %s/%s", GCODES_DIR, name)
