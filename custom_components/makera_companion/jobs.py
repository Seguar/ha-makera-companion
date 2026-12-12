"""Job tracking from the machine state alone (the 2 Hz UDP beacon). Pure logic: time is passed
in, so it can be tested without a machine.

- A job starts when the machine is busy (Run, Tool, Hold, Pause, Wait, Home) without a break
  for start_s seconds while beacons keep arriving, or at once on Tool (only a program asks for
  a tool). Jog moves are short Run/Idle flips and do not reach start_s. The start time is taken
  back to the start of the busy stretch.
- A job ends when the machine is Idle, Sleep or Alarm without a break for end_s seconds while
  beacons keep arriving, or as soon as it is quiet once end_soon() was called (the user's Stop,
  or the machine says no file is playing any more). The end time is the start of that stretch. Result 'alarm' if an Alarm
  came after the last Run, 'lost' if the beacon stopped for offline_s during the job, else 'done'.
"""
import math
from dataclasses import dataclass, field

BUSY = {"Run", "Tool", "Hold", "Pause", "Wait", "Home"}
QUIET = {"Idle", "Sleep", "Alarm"}
MACHINE_STATES = BUSY | QUIET
MAX_STEP = 5.0   # longest gap between beacons that still counts as continuous
# Quiet this long, then Tool, inside an open job: a program was (re)started, e.g. the same file
# again after a stop at a tool prompt. The job stays one job, but a new probing phase may follow.
RESTART_S = 20.0


@dataclass
class Tracker:
    start_s: float = 30.0
    end_s: float = 180.0
    offline_s: float = 60.0

    state: str = "offline"
    last_seen: float = 0.0
    grace_until: float = 0.0       # after a restore: wait this long for a beacon before 'lost'
    busy_since: float = None
    quiet_since: float = None
    job_active: bool = False
    job_start: float = None
    tool_changes: int = 0
    tool_since: float = None
    tool_wait_s: float = 0.0
    alarm_after_run: bool = False
    # After the user's pause request: the Z1 once reported Idle (not Pause) while suspended, so a job
    # in Idle is kept open until it runs again, Stop is pressed or this time passes.
    hold_until: float = 0.0
    # Manual control (jog, home, park, spindle): no job starts before this time; ends when quiet.
    manual_until: float = 0.0
    # The job is known to be over (Stop, emergency stop, file ended): end it at the first quiet
    # beacon instead of after end_s.
    end_asap: bool = False
    run_seconds: float = 0.0
    last_quiet_s: float = 0.0       # length of the quiet stretch that the last busy state ended
    last_job: dict = field(default_factory=dict)

    # ------------------------------------------------------------------ inputs
    def beacon(self, state: str, now: float):
        """Feed one beacon. Returns a list of (event_type, data) to publish."""
        events = self._offline_check(now)          # an outage that ended just before this beacon
        prev = self.state
        if prev == "Run" and self.last_seen:
            self.run_seconds += min(max(now - self.last_seen, 0.0), MAX_STEP)
        self.last_seen = now
        self.grace_until = 0.0
        if state != prev:
            events += self._transition(prev, state, now)
            self.state = state
        events += self._check(now)
        return events

    def tick(self, now: float):
        """Call about once a second; handles the offline timeout and the end of a job."""
        return self._offline_check(now) + self._check(now)

    # ------------------------------------------------------------------ logic
    def _offline_check(self, now):
        events = []
        deadline = max(self.last_seen + self.offline_s, self.grace_until)
        if self.state != "offline" and self.last_seen and now >= deadline:
            prev = self.state
            self.state = "offline"
            if prev == "Tool":
                self._leave_tool(self.last_seen)
            if self.job_active:
                events.append(self._end(self.last_seen, "lost"))
            self.busy_since = self.quiet_since = None
            self.grace_until = 0.0
        return events

    def _transition(self, prev, state, now):
        events = []
        if prev == "Tool" and state != "Tool":
            waited = self._leave_tool(now)
            if self.job_active:
                events.append(("tool_done", {"waited_s": round(waited)}))
        if state in BUSY:
            if self.quiet_since is not None:
                self.last_quiet_s = max(now - self.quiet_since, 0.0)
            self.quiet_since = None
            if self.busy_since is None:
                self.busy_since = now
        else:
            self.busy_since = None
            if state in QUIET and self.quiet_since is None:
                self.quiet_since = now
            if state in QUIET:
                self.manual_until = 0.0
        if state in ("Run", "Pause", "Alarm"):
            self.hold_until = 0.0          # resumed, or a confirmed pause / alarm: normal rules again
        if state == "Run":
            self.alarm_after_run = False
            self.end_asap = False          # running again: the normal rules apply
        if state == "Alarm":
            self.alarm_after_run = True
            events.append(("alarm", {"during_job": self.job_active}))
        if state == "Tool":
            self.tool_since = now
            if not self.job_active:
                events.append(self._start(self.busy_since or now))
            self.tool_changes += 1
            events.append(("tool_change", {"count": self.tool_changes}))
        return events

    def _check(self, now):
        events = []
        fresh = bool(self.last_seen) and now - self.last_seen <= MAX_STEP
        if not fresh:
            return events
        if (not self.job_active and self.busy_since is not None and now - self.busy_since >= self.start_s
                and now >= self.manual_until):
            events.append(self._start(self.busy_since))
        if (self.job_active and self.quiet_since is not None
                and (now - self.quiet_since >= self.end_s or self.end_asap)
                and not self.paused_unconfirmed(now)):
            events.append(self._end(self.quiet_since, "alarm" if self.alarm_after_run else "done"))
        return events

    def _leave_tool(self, now):
        waited = 0.0
        if self.tool_since is not None:
            waited = max(now - self.tool_since, 0.0)
            if self.job_active:
                self.tool_wait_s += waited
        self.tool_since = None
        return waited

    def _start(self, t):
        self.end_asap = False
        self.job_active = True
        self.job_start = t
        self.tool_changes = 0
        self.tool_wait_s = 0.0
        self.alarm_after_run = False
        return ("started", {"start": t})

    def _end(self, t, result):
        self.last_job = {
            "start": self.job_start, "end": t,
            "duration_min": round(max(t - self.job_start, 0.0) / 60.0, 1),
            "result": result, "tool_changes": self.tool_changes,
            "tool_wait_min": round(self.tool_wait_s / 60.0, 1),
        }
        self.job_active = False
        self.job_start = None
        self.alarm_after_run = False
        self.end_asap = False
        return ("lost" if result == "lost" else "finished", dict(self.last_job))

    # ------------------------------------------------------------------ views
    def program_restarted(self, prev, state, was_active):
        """True on the beacon where an open job went from a long quiet stretch to Tool."""
        return (was_active and self.job_active and prev in QUIET and state == "Tool"
                and self.last_quiet_s >= RESTART_S)

    def end_soon(self):
        """The job is over: close it at the first quiet beacon (now, if already quiet)."""
        if self.job_active:
            self.end_asap = True

    def manual(self, until):
        self.manual_until = until

    def hold(self, until):
        self.hold_until = until

    def paused_unconfirmed(self, now):
        return self.job_active and self.state == "Idle" and now < self.hold_until

    def online(self, now):
        return self.state != "offline" and bool(self.last_seen) and now - self.last_seen < self.offline_s

    def elapsed_min(self, now):
        return round((now - self.job_start) / 60.0, 1) if self.job_active else 0.0

    # ------------------------------------------------------------------ persistence
    # Counters always survive a restart; the job in progress and its transition state survive
    # if the restart was shorter than end_s.
    JOB_KEYS = ("state", "last_seen", "busy_since", "quiet_since", "job_active", "job_start",
                "tool_changes", "tool_since", "tool_wait_s", "alarm_after_run", "hold_until")

    def snapshot(self):
        d = {k: getattr(self, k) for k in self.JOB_KEYS}
        d["run_seconds"] = self.run_seconds
        d["last_job"] = self.last_job
        return d

    def restore(self, snap, now, saved_at):
        def num(v, default=None):
            return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else default

        self.run_seconds = max(num(snap.get("run_seconds"), 0.0), 0.0)
        lj = snap.get("last_job")
        self.last_job = lj if isinstance(lj, dict) else {}
        saved_at = num(saved_at, 0.0)
        last_seen = num(snap.get("last_seen"))
        job_start = num(snap.get("job_start"))
        state = snap.get("state")
        if not (snap.get("job_active") is True and job_start is not None and last_seen is not None and state in MACHINE_STATES
                and 0 <= now - saved_at < self.end_s and job_start <= last_seen <= now):
            return
        self.state = state
        self.last_seen = last_seen
        self.grace_until = now + self.offline_s
        self.busy_since = num(snap.get("busy_since"))
        self.quiet_since = num(snap.get("quiet_since"))
        self.job_active = True
        self.job_start = job_start
        self.tool_changes = max(int(num(snap.get("tool_changes"), 0)), 0)
        self.tool_since = num(snap.get("tool_since"))
        self.tool_wait_s = max(num(snap.get("tool_wait_s"), 0.0), 0.0)
        self.alarm_after_run = snap.get("alarm_after_run") is True
        self.hold_until = max(num(snap.get("hold_until"), 0.0), 0.0)
