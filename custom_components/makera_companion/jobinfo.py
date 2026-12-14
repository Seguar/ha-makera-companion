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
        self.changes = []         # [(line, tool)]: the file's tool changes, in order
        self.leveling = None      # 'IxJ' grid when this job was started with Z probe + leveling
        self.probe_seen = False   # the machine asked for T0 in this job
        self.tool_at_start = None  # active tool when the job began (Tier 2)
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
        if self.hub.manual:
            guard = self.hub.manual.guard
            if guard.pending and guard.pending.name != os.path.basename(path):
                guard.finish()
        if path != self.file:
            if self.hub.manual and self.hub.tracker.state == "Tool":
                self.hub.manual.tool_check.clear()
            self.tools, self.changes = {}, []
        self.file = path
        if self.hub.monitor:
            self.hub.monitor.on_file(os.path.basename(path))
        self.hub.notify()
        self.hub.save_soon()

    def set_tools(self, name, tools, changes=None):
        """Tool names and tool changes from the job's G-code (the monitor has the file)."""
        changes = list(changes) if changes is not None else self.changes
        if name == self.file_name and (tools != self.tools or changes != self.changes):
            self.tools, self.changes = dict(tools), changes
            self.hub.notify()
            self.hub.save_soon()

    def set_start(self, leveling, active_tool):
        """A job started from HA: with Z probe + leveling ('IxJ' grid) or without; the tool that
        was in the spindle just before 'play'."""
        self.leveling, self.probe_seen, self.tool_at_start = leveling, False, active_tool
        self.hub.notify()

    def _status(self):
        t2 = self.hub.tier2
        return self.hub.status if (t2 and t2.fresh()) else None

    # ------------------------------------------------------------ tools: now and in this run
    def steps(self):
        """The run's tool steps: T0 first when it probes / levels, then each change in the file
        (a change to the tool already in use is left out: the machine skips it too)."""
        out = []
        if self.leveling or self.probe_seen:
            out.append({"tool": PROBE_TOOL, "line": None,
                        "use": f"leveling {self.leveling}" if self.leveling else "Z probe"})
        for line, tool in self.changes:
            if out and out[-1]["tool"] == tool:
                continue
            out.append({"tool": tool, "line": line, "use": "probe" if tool == PROBE_TOOL else "cut"})
        return out

    def step_now(self, steps):
        """Index of the step the run is at, or None outside a job."""
        if not steps or not self.hub.tracker.job_active:
            return None
        st = self._status()
        played = st.get("played_lines") if st else None
        if isinstance(played, int) and played > 0:
            idx = 0
            for i, step in enumerate(steps):
                if step["line"] is not None and step["line"] <= played:
                    idx = i
            return idx
        if self.hub.tracker.state == "Tool" and self.wanted is not None:
            for i, step in enumerate(steps):
                if step["tool"] == self.wanted:
                    return i
        return 0

    def same_tool_warning(self):
        """The file's first change is to the tool already in the spindle, with no probing before
        it: the machine neither asks for the tool nor measures it."""
        steps = self.steps()
        if not steps or self.leveling or self.probe_seen or self.tool_at_start is None:
            return None
        first = steps[0]["tool"]
        if first != self.tool_at_start or first < 0:
            return None
        return f"T{first} is already active: NO prompt, NO measurement - is the right tool in?"

    def current(self):
        """(text, info) for the tool in the spindle, or the change in progress."""
        st = self._status()
        state = self.hub.tracker.state
        active = st.get("tool") if st else None
        offset = st.get("tool_offset") if st else None
        target = st.get("target_tool") if st else None
        if state == "Tool" and self.wanted is not None:
            target = self.wanted
        info = {"tool": active, "offset_mm": offset, "target": target, "changing": False}
        if st is None and state != "Tool":
            return "unknown (needs Tier 2 status)", info
        now = "none" if active is None or active < 0 else self.label(active)
        if isinstance(target, int) and target >= 0 and target != active and self.hub.tracker.job_active:
            info["changing"] = True
            what = "fit it and confirm" if state == "Tool" else "measuring on the tool sensor"
            return f"Changing {now} -> {self.label(target)}: {what}", info
        if active is None or active < 0:
            return "none / not measured", info
        measured = f" (measured {offset:.3f})" if isinstance(offset, (int, float)) else ""
        return f"{self.label(active)}{measured}", info

    def plan(self):
        """(text, info): the run's tools in order, the current one marked with '>'."""
        steps = self.steps()
        idx = self.step_now(steps)
        rows, parts = [], []
        for i, step in enumerate(steps):
            status = None if idx is None else "done" if i < idx else "current" if i == idx else "next"
            name = self.label(step["tool"])
            rows.append({**step, "name": name, "status": status})
            parts.append(("> " if status == "current" else "") + f"{name} ({step['use']})")
        text = " -> ".join(parts)
        if len(text) > 255:
            text = text[:252] + "..."
        return (text or None), {"steps": rows, "step": idx, "warning": self.same_tool_warning(),
                                "next": rows[idx + 1]["name"] if idx is not None and idx + 1 < len(rows) else None}

    def doc(self):
        current, current_info = self.current()
        plan, plan_info = self.plan()
        return {"job_file": self.file_name,
                "job_tools": {f"T{n}": v for n, v in sorted(self.tools.items())},
                "tool_wanted": self.label(self.wanted) if self.hub.tracker.state == "Tool" else None,
                "tool_current": current, "tool_current_info": current_info,
                "tool_plan": plan, "tool_plan_info": plan_info}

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
            self.leveling, self.probe_seen, self.tool_at_start = None, False, None

    def on_state(self, state):
        if state not in ("Idle", "Sleep", "offline") and not self.hub.tracker.job_active \
                and self.tool_at_start is None:
            st = self._status() or self.hub.status          # idle reads are once a minute
            self.tool_at_start = st.get("tool") if st else None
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
            if self.hub.manual:
                self.hub.manual.tool_check.observe(st)
                self.hub.manual.guard.observe(st)
            if st and isinstance(st.get("target_tool"), int) and st["target_tool"] >= 0:
                self.wanted = st["target_tool"]
                if self.wanted == PROBE_TOOL:
                    self.probe_seen = True
                self.hub.notify()
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("tool read failed: %s", err)

    # ------------------------------------------------------------ restart
    def snapshot(self):
        return {"file": self.file, "tools": {str(k): v for k, v in self.tools.items()},
                "changes": [list(c) for c in self.changes]}

    def restore(self, data):
        if isinstance(data, dict):
            f = data.get("file")
            self.file = f if isinstance(f, str) else None
            t = data.get("tools")
            if isinstance(t, dict):
                self.tools = {int(k): str(v) for k, v in t.items() if str(k).isdigit()}
            c = data.get("changes")
            if isinstance(c, list):
                self.changes = [(int(a), int(b)) for a, b in (x for x in c if isinstance(x, list) and len(x) == 2)]
