"""Job details (with the controls option): the playing file's name and the tool the machine
asks for at a tool change. Read-only commands only: 'progress' and '?'. Read when a job starts
(retried while the machine is busy probing) and once per tool change."""
import asyncio
import logging
import os
import time

from .client import Session

_LOGGER = logging.getLogger(__name__)
TOOL_READ_DELAY_S = 2.0
PROBE_TOOL = 0
PROBE_NAME = "wired Z probe"   # the firmware asks for T0 before Z probing / auto-leveling (M495)
READ_TRIES = 10
RETRY_S = 20.0
END_CHECK_S = 3.0         # Idle this long inside a job: ask once whether a file still plays


class JobInfo:
    def __init__(self, hub):
        self.hub = hub
        self.file = None          # /sd/gcodes/<name>
        self.tools = {}           # {number: name}
        self.wanted = None        # tool number the machine asks for (during Tool)
        self.tasks = {}           # 'job' / 'tool' -> task; separate, so neither cancels the other

    # ------------------------------------------------------------ values for entities
    @property
    def file_name(self):
        return os.path.basename(self.file) if self.file else None

    def label(self, number):
        if number is None:
            return None
        name = self.tools.get(number) or (PROBE_NAME if number == PROBE_TOOL else None)
        return f"T{number}: {name}" if name else f"T{number}"

    def set_file(self, path):
        """The file is known (started from HA, or read with 'progress')."""
        if path != self.file:
            self.tools = {}
        self.file = path
        if self.hub.monitor:
            self.hub.monitor.on_file(os.path.basename(path))
        self.hub.notify()
        self.hub.save_soon()

    def set_tools(self, name, tools):
        """Tool names from the job's G-code (the monitor has the file)."""
        if name == self.file_name and tools != self.tools:
            self.tools = dict(tools)
            self.hub.notify()
            self.hub.save_soon()

    def doc(self):
        return {"job_file": self.file_name,
                "job_tools": {f"T{n}": v for n, v in sorted(self.tools.items())},
                "tool_wanted": self.label(self.wanted) if self.hub.tracker.state == "Tool" else None}

    # ------------------------------------------------------------ triggers from the hub
    def on_event(self, etype):
        if etype == "started":
            # A job counts as started some seconds after it began, often while the machine
            # already waits for the probe: keep the wanted tool read at that prompt.
            if self.hub.tracker.state != "Tool":
                self.wanted = None
            self._spawn("job", self._read_job())
        elif etype in ("finished", "lost"):
            self.wanted = None

    def on_state(self, state):
        if state == "Idle" and self.hub.tracker.job_active:
            self._spawn("end", self._check_end())
        if state == "Tool":
            self._spawn("tool", self._read_wanted())
        elif self.wanted is not None:
            self.wanted = None

    def _spawn(self, kind, coro):
        task = self.tasks.get(kind)
        if task and not task.done():
            task.cancel()
        self.tasks[kind] = self.hub.hass.async_create_background_task(coro, f"makera_companion job info {kind}")

    async def stop(self):
        for task in self.tasks.values():
            if task and not task.done():
                task.cancel()

    # ------------------------------------------------------------ reads
    async def _session(self, fn):
        c = self.hub.controls                  # counts as waiting: a monitor fetch gives way
        c.waiting += 1
        waiting = True
        try:
            async with self.hub.net_lock:
                c.waiting -= 1
                waiting = False
                async with Session(self.hub.ip, self.hub.controls_allowed) as s:
                    return await fn(s)
        finally:
            if waiting:
                c.waiting -= 1

    async def _read_job(self):
        try:
            path = None
            for _ in range(READ_TRIES):         # busy while probing the leveling grid: try again
                path = await self._session(lambda s: s.playing_file())
                if path or not self.hub.tracker.job_active:
                    break
                await asyncio.sleep(RETRY_S)
            if not path:
                _LOGGER.debug("job info: no playing file reported")
                return
            # Tool names: the firmware's 'cat' answers "File not found" on this machine (checked
            # 2026-12-12); they come from the G-code the monitor holds (set_tools).
            _LOGGER.info("job file %s", path)
            self.set_file(path)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - details are optional
            _LOGGER.debug("job info read failed: %s", err)

    async def _check_end(self):
        """File ended (M30), Studio's End or HA's Stop: the machine says 'Not currently playing',
        so the job is closed at once instead of after the quiet window. A pause that shows as
        Idle still reports the file, and a failed read changes nothing."""
        try:
            await asyncio.sleep(END_CHECK_S)
            t = self.hub.tracker
            if t.state != "Idle" or not t.job_active or t.paused_unconfirmed(time.time()):
                return
            if await self._session(lambda s: s.not_playing()):
                _LOGGER.info("no file playing: the job ends now")
                t.end_soon()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the quiet window still ends the job
            _LOGGER.debug("end check failed: %s", err)

    async def _read_wanted(self):
        try:
            await asyncio.sleep(TOOL_READ_DELAY_S)
            if self.hub.tracker.state != "Tool":
                return
            st = await self._session(lambda s: s.status())
            if st and isinstance(st.get("target_tool"), int) and st["target_tool"] >= 0:
                self.wanted = st["target_tool"]
                self.hub.notify()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("tool read failed: %s", err)

    # ------------------------------------------------------------ restart
    def snapshot(self):
        return {"file": self.file, "tools": {str(k): v for k, v in self.tools.items()}}

    def restore(self, data):
        if isinstance(data, dict):
            f = data.get("file")
            self.file = f if isinstance(f, str) else None
            t = data.get("tools")
            if isinstance(t, dict):
                self.tools = {int(k): str(v) for k, v in t.items() if str(k).isdigit()}
