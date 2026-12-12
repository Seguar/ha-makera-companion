"""Job details (with the controls option): the playing file's name and the tool the machine
asks for at a tool change. Read-only commands only: 'progress' and '?'. Read when a job starts
(retried while the machine is busy probing) and once per tool change."""
import asyncio
import logging
import os

from .client import Session

_LOGGER = logging.getLogger(__name__)
TOOL_READ_DELAY_S = 2.0
READ_TRIES = 10
RETRY_S = 20.0


class JobInfo:
    def __init__(self, hub):
        self.hub = hub
        self.file = None          # /sd/gcodes/<name>
        self.tools = {}           # {number: name}
        self.wanted = None        # tool number the machine asks for (during Tool)
        self.task = None

    # ------------------------------------------------------------ values for entities
    @property
    def file_name(self):
        return os.path.basename(self.file) if self.file else None

    def label(self, number):
        if number is None:
            return None
        name = self.tools.get(number)
        return f"T{number}: {name}" if name else f"T{number}"

    def doc(self):
        return {"job_file": self.file_name,
                "job_tools": {f"T{n}": v for n, v in sorted(self.tools.items())},
                "tool_wanted": self.label(self.wanted) if self.hub.tracker.state == "Tool" else None}

    # ------------------------------------------------------------ triggers from the hub
    def on_event(self, etype):
        if etype == "started":
            self.file, self.tools, self.wanted = None, {}, None
            self._spawn(self._read_job())
        elif etype in ("finished", "lost"):
            self.wanted = None

    def on_state(self, state):
        if state == "Tool":
            self._spawn(self._read_wanted())
        elif self.wanted is not None:
            self.wanted = None

    def _spawn(self, coro):
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = self.hub.hass.async_create_background_task(coro, "makera_companion job info")

    async def stop(self):
        if self.task and not self.task.done():
            self.task.cancel()

    # ------------------------------------------------------------ reads
    async def _session(self, fn):
        async with self.hub.net_lock, Session(self.hub.ip, self.hub.controls_allowed) as s:
            return await fn(s)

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
            self.file = path
            # Tool names: the firmware's 'cat' answers "File not found" on this machine (checked
            # 2026-12-12), so the header is not read here; see docs/PROTOCOL.md.
            _LOGGER.info("job file %s", path)
            self.hub.notify()
            self.hub.save_soon()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - details are optional
            _LOGGER.debug("job info read failed: %s", err)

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
