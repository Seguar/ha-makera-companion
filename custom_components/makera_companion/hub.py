"""The hub: one per config entry. Listens to the UDP beacon, runs the job tracker, stores the
counters, and tells the entities when something changed."""
import asyncio
import logging
import socket
import time
from datetime import datetime, timedelta, timezone

from homeassistant.components import persistent_notification
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import (CONF_CAMERA, CONF_CONTROLS, CONF_END_S, CONF_MANUAL, CONF_MAP_GATE, CONF_TIMELAPSE, CONF_TIMELAPSE_S, CONF_TIMELAPSE_SOURCE, CONF_NAME, CONF_OFFLINE_S, CONF_START_S, CONF_TIER2,
                    CONF_TIER2_IDLE_S, CONF_TIER2_JOB_S, DEFAULTS, DOMAIN, SIGNAL_EVENT,
                    SIGNAL_UPDATE, STORAGE_VERSION, media_root)
from .jobs import BUSY, QUIET, Tracker
from .zlog import ZLog
from .protocol import CONTROL_PORT, UDP_PORT, family, parse_beacon
from .boardrecord import BoardRecord
from .controls import Controls
from .manual import Manual
from .jobinfo import JobInfo
from .heightmap import HeightMap
from .monitor import Monitor
from .tier2 import Tier2Poller
from .timelapse import Timelapse, Z1Timelapse

_LOGGER = logging.getLogger(__name__)
SLOW_KEYS = ("job_elapsed", "run_hours")   # refreshed once a minute, not at 2 Hz
CHECKPOINT_S = 60
# Carvera Air (experimental): its beacon has no state, so the status query is always on and asks
# more often; what is built for the Z1 alone (controls, manual, camera, timelapse) stays off.
AIR_DEFAULTS = {CONF_TIER2_JOB_S: 5, CONF_TIER2_IDLE_S: 10}
AIR_FORCED = {CONF_TIER2: True, CONF_CONTROLS: False, CONF_MANUAL: False, CONF_MAP_GATE: False,
              CONF_CAMERA: False, CONF_TIMELAPSE: False}


def iso_dt(t):
    return None if not t else datetime.fromtimestamp(t, timezone.utc)


def iso(t):
    return None if not t else iso_dt(t).isoformat(timespec="seconds")


def make_socket():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.setblocking(False)
        sock.bind(("", UDP_PORT))
    except OSError:
        sock.close()
        raise
    return sock


class _Beacons(asyncio.DatagramProtocol):
    def __init__(self, hub):
        self.hub = hub

    def datagram_received(self, data, addr):
        b = parse_beacon(data)
        if b and b.ip == addr[0]:
            self.hub.on_beacon(b, time.time())


class MakeraHub:
    def __init__(self, hass: HomeAssistant, entry):
        self.hass = hass
        self.entry = entry
        self.name = entry.data[CONF_NAME]
        self.air = family(self.name) == "air"
        opts = ({**DEFAULTS, **AIR_DEFAULTS, **entry.options, **AIR_FORCED} if self.air
                else {**DEFAULTS, **entry.options})
        self.opts = opts
        self.tracker = Tracker(start_s=float(opts[CONF_START_S]), end_s=float(opts[CONF_END_S]),
                               offline_s=float(opts[CONF_OFFLINE_S]))
        self.net_lock = asyncio.Lock()       # one TCP session to the machine at a time
        self.camera_enabled = bool(opts[CONF_CAMERA])
        self.controls_enabled = bool(opts[CONF_CONTROLS])
        self.timelapse_source = opts[CONF_TIMELAPSE_SOURCE]
        if not opts[CONF_TIMELAPSE]:
            self.timelapse = None
        elif self.timelapse_source == "camera":
            self.timelapse = (Timelapse(self, max(5.0, float(opts[CONF_TIMELAPSE_S])), media_root(hass))
                              if self.camera_enabled else None)
        else:
            self.timelapse = Z1Timelapse(self, media_root(hass))
        self.last_timelapse = None
        self.controls = Controls(self) if self.controls_enabled else None
        if self.controls:
            self.controls.lock = self.net_lock
        self.manual = Manual(self, self.controls) if self.controls and opts[CONF_MANUAL] else None
        self.jobinfo = JobInfo(self) if self.controls else None
        self.heightmap = HeightMap(self, media_root(hass)) if self.controls else None
        self.monitor = Monitor(self, hass.config.path(DOMAIN, "gcode")) if self.controls else None
        self.camera_feed = None
        self.board_record = (BoardRecord(self, hass.config.path(DOMAIN, "boards"), media_root(hass))
                             if self.manual else None)
        self.tier2_enabled = bool(opts[CONF_TIER2])
        self.tier2 = (Tier2Poller(self, float(opts[CONF_TIER2_JOB_S]), float(opts[CONF_TIER2_IDLE_S]))
                      if self.tier2_enabled else None)
        self.ip = entry.data.get("ip")
        self.port = entry.data.get("port")
        self.status = None                  # Tier 2 parsed status line, or None
        self.wire = None if self.air else "framed"    # Air: 'framed' or 'plain' once one answered
        self.last_beacon = 0.0
        self.zlog = ZLog()
        self.store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._transport = None
        self.ready = False
        self.stopped = False
        self.loaded = False           # the stored state was read: only then may it be written
        self._last_checkpoint = time.time()
        self._unsub = []
        self._last_key = None
        self._last_push = 0.0
        self._online_since = None     # first beacon of the current online spell

    @property
    def signal_update(self):
        return SIGNAL_UPDATE.format(self.entry.entry_id)

    @property
    def signal_event(self):
        return SIGNAL_EVENT.format(self.entry.entry_id)

    async def async_load(self):
        saved = await self.store.async_load()
        if saved:
            self.zlog.restore(saved.get("zlog"))
        if saved and self.controls and isinstance(saved.get("controls"), dict):
            c = saved["controls"]
            rpm, until = c.get("paused_rpm"), c.get("pause_pending_until")
            self.controls.paused_rpm = rpm if isinstance(rpm, int) and 1000 <= rpm <= 13000 else None
            self.controls.pause_pending_until = float(until) if isinstance(until, (int, float)) else 0.0
            self.controls.hold_in_tool = c.get("hold_in_tool") is True
            self.controls.hold_spindle_off = c.get("hold_spindle_off") is True
        if saved and self.jobinfo:
            self.jobinfo.restore(saved.get("jobinfo"))
        if saved and self.manual:
            self.manual.restore(saved.get("plans"), saved.get("sd"))
            self.manual.guard.restore(saved.get("board"))
        if self.manual:
            await self.manual.guard.refresh()          # the sensor shows on/off from the start
        if saved and self.air and saved.get("wire") in ("framed", "plain"):
            self.wire = saved["wire"]
        if saved and isinstance(saved.get("last_timelapse"), str):
            self.last_timelapse = saved["last_timelapse"]
        if saved:
            try:
                self.tracker.restore(saved["tracker"], time.time(), saved["saved_at"])
            except (KeyError, TypeError, ValueError) as err:
                _LOGGER.warning("ignoring stored state: %s", err)
        self.loaded = True

    async def async_listen(self):
        """Bind the beacon socket. Beacons are ignored until async_start (entities ready)."""
        try:
            self._transport = await self._listen()
        except OSError as err:
            raise ConfigEntryNotReady(f"cannot listen on UDP {UDP_PORT}: {err}") from err

    async def _listen(self):
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(lambda: _Beacons(self), sock=make_socket())
        return transport

    async def async_start(self):
        self.ready = True
        self._unsub.append(async_track_time_interval(self.hass, self._tick, timedelta(seconds=1)))
        self._unsub.append(self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._on_ha_stop))
        if self.tier2:
            self.tier2.start()
        if self.controls:
            self.controls.start()
        if self.timelapse and self.tracker.job_active:
            self.timelapse.on_event("started")      # job resumed after a restart: new frame set
        if self.heightmap:
            self.heightmap.start()
        if self.board_record:
            self.hass.async_create_task(self.board_record.start(), eager_start=False)
        if self.jobinfo and self.tracker.job_active and not self.jobinfo.file:
            self.jobinfo.on_event("started")        # job running since before a restart
        elif self.monitor and self.jobinfo and self.jobinfo.file:
            self.monitor.on_file(self.jobinfo.file_name)

    async def async_stop(self):
        """Idempotent; stops Tier 2 first so nothing connects once unloading has begun."""
        if self.stopped:
            return
        self.stopped = True
        self.ready = False
        if self.manual:
            self.manual.tool_check.clear()
        if self.tier2:
            await self.tier2.stop()
        if self.controls:
            await self.controls.stop()
        if self.timelapse:
            await self.timelapse.stop()
        if self.jobinfo:
            await self.jobinfo.stop()
        if self.heightmap:
            await self.heightmap.stop()
        if self.monitor:
            await self.monitor.stop()
        for u in self._unsub:
            u()
        self._unsub.clear()
        if self._transport:
            self._transport.close()
            self._transport = None
        if self.loaded:               # a setup that failed before the read must not save defaults over it
            await self.store.async_save(self._store_data())

    async def _on_ha_stop(self, _event):
        """Home Assistant shuts down without unloading the entry: keep the counters."""
        if self.loaded and not self.stopped:
            await self.store.async_save(self._store_data())

    def estop_allowed(self):
        """The emergency stop: the option and the machine's address, not a fresh beacon."""
        return (not self.stopped and self.controls is not None and bool(self.ip)
                and bool(self.entry.options.get(CONF_CONTROLS, DEFAULTS[CONF_CONTROLS]))
                and self.port == CONTROL_PORT)

    def _yield_to_estop(self):
        return bool(self.controls) and time.time() < self.controls.estop_until

    def controls_allowed(self):
        """Checked right before every control connection and write."""
        return (self.estop_allowed() and self.tracker.online(time.time())
                and not self._yield_to_estop())

    @callback
    def report(self, key, message):
        """A problem the user must see: a persistent notification, replaced under the same key."""
        persistent_notification.async_create(self.hass, message, title=self.name,
                                             notification_id=f"{DOMAIN}_{self.name}_{key}")

    @callback
    def timelapse_ready(self, path, frames, video_s, started):
        if self.stopped:
            return
        self.last_timelapse = path
        attrs = {"path": path, "frames": frames, "video_s": video_s, "start": iso(started)}
        _LOGGER.info("%s: job event timelapse %s", self.name, attrs)
        async_dispatcher_send(self.hass, self.signal_event, "timelapse", attrs)
        self.save_soon()
        self._push(time.time(), force=True)

    @callback
    def height_map_ready(self, info, announce):
        if self.stopped:
            return
        if announce:
            if self.board_record:
                self.board_record.on_height_map(info)
            if not info.get("noisy"):
                self._announce_map(info, None)
            elif not self.map_gate_enabled():
                self._announce_map(info, "off")
            elif not info.get("confirmed", True):
                self._announce_map(info, "unconfirmed")        # two reads never agreed: no hold on it
            else:
                self.hass.async_create_task(self._gate(info))   # the event follows the hold attempt
        self._push(time.time(), force=True)

    @callback
    def board_scanned(self, info):
        if self.stopped:
            return
        attrs = {k: info.get(k) for k in ("board", "covered", "shift_x_mm", "shift_y_mm", "shift_score", "moved",
                                          "height_maps", "path")}
        _LOGGER.info("%s: job event board_scan %s", self.name, attrs)
        async_dispatcher_send(self.hass, self.signal_event, "board_scan", attrs)

    def map_gate_enabled(self):
        return bool(self.controls and self.entry.options.get(CONF_MAP_GATE, DEFAULTS[CONF_MAP_GATE]))

    async def _gate(self, info):
        gate = "failed"
        try:
            gate = "held" if await self.controls.hold_for_map() else "not_at_prompt"
        except HomeAssistantError as err:
            _LOGGER.error("%s: height map is noise, but the suspend failed: %s", self.name, err)
        self._announce_map(info, gate)

    @callback
    def _announce_map(self, info, gate):
        """gate: None for a good map; for a noisy one 'held' (suspended at the tool prompt),
        'off' (option off), 'not_at_prompt' (the machine was not waiting for a tool: never
        suspended in a cut), 'unconfirmed' or 'failed'."""
        if self.stopped:
            return
        worst = sorted(info["outliers"], key=lambda o: -abs(o["dev"]))[:5]
        attrs = {"path": info["path"], "range_mm": info["range_mm"], "outliers": len(info["outliers"]),
                 "noise_mm": info.get("noise_mm"), "step_mm": info.get("step_mm"),
                 "scatter": bool(info.get("scatter")), "noisy": bool(info.get("noisy")),
                 "held": gate == "held", "gate": gate,
                 "points": [{"x": round(o["x"], 1), "y": round(o["y"], 1), "dev": o["dev"]} for o in worst],
                 "start": iso(self.tracker.job_start)}
        _LOGGER.info("%s: job event height_map %s", self.name, attrs)
        async_dispatcher_send(self.hass, self.signal_event, "height_map", attrs)
        self._push(time.time(), force=True)

    @callback
    def notify(self):
        self._push(time.time(), force=True)

    @callback
    def save_soon(self):
        self.store.async_delay_save(self._store_data, 1)

    def z1_allowed(self):
        """Z1 timelapse download: checked before every connection and every block."""
        return (not self.stopped and isinstance(self.timelapse, Z1Timelapse) and bool(self.ip)
                and bool(self.entry.options.get(CONF_TIMELAPSE, DEFAULTS[CONF_TIMELAPSE]))
                and self.port == CONTROL_PORT and self.tracker.online(time.time())
                and not self._yield_to_estop())

    def tier2_allowed(self):
        """Checked right before every connection and write."""
        if self.air:      # no state in the beacon: a fresh beacon is the only gate
            return (not self.stopped and self.tier2 is not None and self.port == CONTROL_PORT
                    and time.time() - self.last_beacon < self.tracker.offline_s)
        return (not self.stopped and self.tier2 is not None
                and bool(self.entry.options.get(CONF_TIER2, DEFAULTS[CONF_TIER2]))
                and self.port == CONTROL_PORT and self.tracker.online(time.time())
                and not self._yield_to_estop())

    # --------------------------------------------------------------- inputs
    @callback
    def on_beacon(self, b, now):
        if not self.ready or b.name != self.name:
            return
        if self.manual and (self.ip, self.port) != (b.ip, b.port):
            self.manual.disconnected()
        self.ip, self.port = b.ip, b.port
        self.last_beacon = now
        state = b.state if b.state is not None else self._polled_state()
        if state is not None:            # an Air whose state is not known yet: only the address
            self._on_state(state, now)

    def _polled_state(self):
        """Carvera Air: the state from the last status reply while it is fresh, else None."""
        st = self.status
        return st.get("state") if st and self.tier2 and self.tier2.fresh() else None

    @callback
    def _on_state(self, state, now):
        prev, was_active = self.tracker.state, self.tracker.job_active
        if self.manual and prev != state:
            self.manual.tool_check.clear()
            if state == "Alarm":
                self.manual.cancel_start()
                self.manual.guard.finish()
                self.manual.program_over()
        if self.manual:
            self.manual.on_beacon(prev, state, now)
        if not self.tracker.online(now):
            if self.manual:
                self.manual.disconnected()
            self._online_since = now               # first beacon of an online spell
            if self.heightmap and self.ready and not self.tracker.job_active and state == "Idle":
                self.heightmap.start()             # no map read yet (the machine was off): read it now
        events = self.tracker.beacon(state, now)
        if self.manual:
            self.manual.guard.on_beacon(now)
        if self.heightmap and self.tracker.program_restarted(prev, state, was_active):
            if self.manual:
                self.manual.guard.finish()
            _LOGGER.info("%s: program restarted inside the job: reading the height map again", self.name)
            self.heightmap.on_event("started")      # as at a job start, before its tool_change
        if state != prev:
            _LOGGER.debug("%s: %s -> %s", self.name, prev, state)
            if self.jobinfo:
                self.jobinfo.on_state(state)
            if self.monitor:
                self.monitor.on_state(state)
            if self.controls:
                if state == "Alarm":
                    self.hass.async_create_task(self.controls.read_alarm())
                elif prev == "Alarm":
                    self.controls.alarm = None
            if state == "Pause" and self.controls and self.controls.pause_pending_until:
                self.hass.async_create_task(self.controls.on_paused())
            if prev == "Pause" and self.controls:
                self.controls.pause_over()
            if prev in ("Run", "Pause", "Tool", "Alarm") or state in ("Run", "Pause", "Tool", "Alarm") or self.manual:
                self._push(now, force=True)       # button availability follows the state
        self._emit(events)
        self._push(now)

    @callback
    def set_wire(self, wire):
        """Carvera Air: the wire ('framed' / 'plain') that answered, or None to look again."""
        if self.air and wire != self.wire:
            _LOGGER.info("%s: status query wire %s", self.name, wire or "unknown")
            self.wire = wire
            self.save_soon()

    @callback
    def _tick(self, _now):
        now = time.time()
        events = self.tracker.tick(now)
        if self.manual:
            self.manual.tool_check.tick()
        self._emit(events)
        if self.status is not None and (not self.tracker.online(now) or not (self.tier2 and self.tier2.fresh())):
            self.status = None
            self._push(now, force=True)
        self._push(now)
        # The job in progress and the run hours must survive a restart. While nothing runs,
        # every change is saved where it happens (save_soon) and nothing is rewritten here.
        if now - self._last_checkpoint >= CHECKPOINT_S:
            self._last_checkpoint = now
            if self.tracker.job_active or self.tracker.state in BUSY:
                self.hass.async_create_task(self.store.async_save(self._store_data()), eager_start=False)

    @callback
    def set_status(self, parsed):
        if self.stopped:
            return
        if self.manual:
            self.manual.tool_check.observe(parsed)
            self.manual.guard.observe(parsed)
        if parsed and parsed.get("progress") and parsed.get("file_elapsed_s") and self.tracker.job_active:
            p, el = parsed["progress"], parsed["file_elapsed_s"]
            if 0 < p < 100:
                parsed["eta"] = iso_dt(time.time() + el * (100 - p) / p)
        self.status = parsed
        if parsed and self.tier2_enabled:
            self._log_z(parsed)
        if self.monitor:
            self.monitor.on_status()
        now = time.time()
        if self.air and parsed and now - self.last_beacon < self.tracker.offline_s:
            self._on_state(parsed["state"], now)     # the Air's state: from here, at once
        self._push(now, force=True)

    def _board_name(self):
        board = self.manual.guard.board if self.manual else None
        return board["name"] if board else "default"

    def _log_z(self, parsed):
        t = self.tracker
        named = bool(self.manual and self.manual.guard.board)
        row = self.zlog.feed(parsed, iso(time.time()), self._board_name(),
                             self.jobinfo.tools if self.jobinfo else {},
                             job=t.job_start if t.job_active else None, named=named)
        if not row:
            return
        self.save_soon()
        for flag in row["flags"]:
            async_dispatcher_send(self.hass, self.signal_event, "z_drift", flag)
            persistent_notification.async_create(
                self.hass, f"{flag['board']} T{flag['tool']} {flag['kind']} changed by "
                f"{flag['delta_mm']:+.4f} mm (limit {flag['limit_mm']} mm).",
                title=f"{self.name} Z drift",
                notification_id=f"{DOMAIN}_{self.name}_z_drift_{flag['kind']}_T{flag['tool']}")
        if (any(f["scope"] == "job" for f in row["flags"]) and self.map_gate_enabled()
                and self.tracker.job_active):
            self.hass.async_create_task(self._hold_z(self.tracker.job_start))

    async def _hold_z(self, start):
        if self.stopped or self.tracker.job_start != start or time.time() < self.controls.pause_pending_until:
            return
        try:
            await self.controls.hold_for_z()
        except HomeAssistantError as err:
            _LOGGER.error("%s: could not suspend after Z drift: %s", self.name, err)

    # --------------------------------------------------------------- outputs
    def _store_data(self):
        data = {"zlog": self.zlog.entries, "saved_at": time.time(), "tracker": self.tracker.snapshot(), "last_timelapse": self.last_timelapse}
        if self.air:
            data["wire"] = self.wire
        if self.jobinfo:
            data["jobinfo"] = self.jobinfo.snapshot()
        if self.controls:
            data["controls"] = {"paused_rpm": self.controls.paused_rpm,
                                "pause_pending_until": self.controls.pause_pending_until,
                                "hold_in_tool": self.controls.hold_in_tool,
                                "hold_spindle_off": self.controls.hold_spindle_off}
        if self.manual:
            data["plans"] = self.manual.snapshot()
            data["sd"] = self.manual.sd_snapshot()
            data["board"] = self.manual.guard.snapshot()
        return data

    def _emit(self, events):
        for etype, data in events:
            attrs = {k: (iso(v) if k in ("start", "end") else v) for k, v in data.items()}
            _LOGGER.info("%s: job event %s %s", self.name, etype, attrs)
            async_dispatcher_send(self.hass, self.signal_event, etype, attrs)
            if etype in ("finished", "lost"):
                if self.manual:
                    self.manual.guard.finish()
                self.status = None          # job values (progress, ETA, wanted tool) end with the job
            if self.timelapse:
                self.timelapse.on_event(etype, data)
            if self.jobinfo:
                self.jobinfo.on_event(etype)
            if self.heightmap:
                self.heightmap.on_event(etype)
            if self.monitor:
                self.monitor.on_event(etype)
        if events:
            self.store.async_delay_save(self._store_data, 1)

    @callback
    def _push(self, now, force=False):
        doc = self.state_doc(now)
        key = {k: v for k, v in doc.items() if k not in SLOW_KEYS}
        if force or key != self._last_key or now - self._last_push >= 60:
            self._last_key, self._last_push = key, now
            async_dispatcher_send(self.hass, self.signal_update)

    def state_doc(self, now=None):
        now = now or time.time()
        t = self.tracker
        lj = dict(t.last_job) if t.last_job else None
        if lj:
            lj["start"], lj["end"] = iso(lj.get("start")), iso(lj.get("end"))
        # 'Last seen' changes only when the machine comes online or goes offline: while online
        # it holds the start of the online spell, once offline its last beacon (no logbook spam).
        if t.online(now):
            if self._online_since is None:         # e.g. online already when HA started
                self._online_since = t.last_seen
            seen = self._online_since
        else:
            seen = t.last_seen
        return {
            "state": t.state, "online": t.online(now), "job_active": t.job_active,
            "paused_unconfirmed": t.paused_unconfirmed(now),
            "waiting_for_tool": t.state == "Tool", "alarm": t.state == "Alarm",
            "job_started": iso_dt(t.job_start), "job_elapsed": t.elapsed_min(now),
            "tool_changes": t.tool_changes if t.job_active else 0,
            "last_job_duration": lj["duration_min"] if lj else None, "last_job": lj,
            "run_hours": round(t.run_seconds / 3600.0, 3),
            "last_seen": iso_dt(seen or None), "ip": self.ip, "last_timelapse": self.last_timelapse,
            **(self.zlog.doc(self._board_name()) if self.tier2_enabled else {}),
            **(self.jobinfo.doc() if self.jobinfo else {}),
            **(self.manual.guard.doc() if self.manual else {}),

            **(self.manual.tool_check.doc() if self.manual else {}),
            **(self.heightmap.doc() if self.heightmap else {}),
        }
