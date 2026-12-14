"""Physical tool confirmation. This module never opens a connection or issues a command.

A challenge belongs to one machine and one exact operation. Only a subsequent matching
request from the operator may consume it, under the machine's existing command lock.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
import logging
import re
import secrets
from time import monotonic, time

from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_OPERATOR_TOOL_CHECK, DOMAIN
from .jobplan import tool_changes, tool_path
from .protocol import parse_tools

CHECK_SECONDS = 120
RETRY_SECONDS = 60
_LOGGER = logging.getLogger(__name__)


class ToolCheckRequired(HomeAssistantError):
    """The operation was intentionally withheld and the challenge should stay open."""


def valid_tool(value):
    # T8888 and T9999 have special firmware behavior. -1 means no current/target tool.
    return type(value) is int and 0 <= value <= 9999 and value not in (8888, 9999)


def status_key(st):
    """Exclude telemetry that normally fluctuates at rest, including temperatures."""
    return tuple(st.get(k) for k in (
        "state", "model", "functions", "tool", "target_tool", "tool_offset",
        "mpos", "wpos_x", "wpos_y", "wpos_z", "played_lines", "feed", "spindle_rpm", "halt_code",
    ))


def check_status(st, state):
    if st.get("state") != state:
        if state == "Tool":
            raise HomeAssistantError("Makera: the machine is not waiting for a tool change")
        raise HomeAssistantError("Makera: no fresh Idle status. Check the machine before starting")
    flags = st.get("functions")
    if st.get("model") not in (3, 4) or type(flags) is not int or flags < 0 or flags & 4:
        raise HomeAssistantError("Makera: tool confirmation requires a Z1 with a manual tool changer")
    if st.get("feed") != 0 or st.get("spindle_rpm") != 0:
        raise HomeAssistantError("Makera: cannot verify zero feed and spindle RPM")
    if st.get("tool") != -1 and not valid_tool(st.get("tool")):
        raise HomeAssistantError("Makera: missing or unsupported active tool number")
    if st.get("halt_code") or st.get("tool_offset") is None:
        raise HomeAssistantError("Makera: halt or incomplete tool data in the live status")
    if state == "Tool" and not valid_tool(st.get("target_tool")):
        raise HomeAssistantError("Makera: no valid requested tool in the live Tool status")


@dataclass
class Program:
    """The exact cached bytes matter even if two programs have the same name and area."""
    text: str | None
    digest: bytes | None
    names: dict
    first: int | None = None
    immediate: int | None = None
    initial_spin: int | None = None
    probe_spin: int | None = None
    size: int | None = None          # bytes of the cached copy (compared with the SD card's listing)

    @classmethod
    def read(cls, monitor, name):
        data = monitor._read_cached(name) if monitor else None
        if not data:
            return cls(None, None, {})
        text = data.decode("utf-8", "replace")
        changes = tool_changes(text)
        return cls(text, sha256(data).digest(), parse_tools(text),
                   changes[0][1] if changes else None, *tool_path(text), size=len(data))

    def before_start(self, active, level, uploaded):
        """The tool that can be used silently, or None for a firmware prompt first."""
        if (level or active == 0) and self.text is None:
            raise HomeAssistantError("Makera: upload the G-code first to check for spindle use with T0")
        bad_line = self.probe_spin or (self.initial_spin if level or active == 0 else None)
        if bad_line:
            raise HomeAssistantError(f"Makera: possible spindle start with the probe on line {bad_line}. "
                                     "Check the file's tool changes")
        if level:
            return 0 if active == 0 else None   # M495 first requests T0 unless already active
        if uploaded and valid_tool(self.immediate) and self.immediate != active:
            return None
        if active == -1:
            raise HomeAssistantError("Makera: controller reports no active tool and a prior tool prompt "
                                     "cannot be established")
        return active

    def preview(self, st, level, uploaded):
        """Describe the dry run without creating, extending or consuming any check."""
        try:
            check_status(st, "Idle")
            if uploaded and self.digest != uploaded:
                raise HomeAssistantError("Makera: cached file differs from the upload")
            tool = self.before_start(st["tool"], level, bool(uploaded))
        except HomeAssistantError as err:
            return {"when": "blocked", "reason": str(err)}
        if tool is None:
            return {"when": "at_prompt", "tool": "T0" if level else f"T{self.immediate}"}
        return {"when": "before_start", "tool": f"T{tool}", "same_tool_override": not level and tool == self.first}


@dataclass(frozen=True)
class StartSettings:
    """Keep only the requested inputs in RAM. A retry must re-run the full start path."""
    name: str
    level: bool
    points_x: int | None
    points_y: int | None
    clearance: float
    force: bool
    force_motion: bool
    overlap: bool
    sd: bool

    def describe(self, line, known):
        if self.level:
            grid = re.search(r"I(\d+)J(\d+)", line)
            options = [f"leveling {grid[1]} × {grid[2]}, {self.clearance:g} mm clearance"]
        else:
            options = ["no leveling"]
        if self.force:
            options.append("same-tool override")
        if self.force_motion:
            options.append("motion override")
        if self.overlap:
            options.append("overlap allowed")
        if not known:
            options.append("file contents unknown, check the SD file")
        return ", ".join(options)


@dataclass(frozen=True)
class Request:
    action: str
    file: str | None
    tool: int
    name: str | None
    status: tuple
    details: tuple
    options: str = ""
    start: StartSettings | None = None

    @property
    def label(self):
        if self.tool == 0:
            return "T0 · wired Z probe"
        return f"T{self.tool} · {self.name}" if self.name else f"T{self.tool} · check the setup sheet"

    @property
    def instructions(self):
        if self.tool == 0:
            return "Check the actual wired Z probe, its connection and cable clearance."
        return "Check the actual bit against the job, including type, diameter, tip geometry and seating."

    @property
    def retry(self):
        if self.start is None:
            return "Confirm tool change"
        return "Start selected file" if self.start.sd else "Start job after tool check"


@dataclass(frozen=True)
class Challenge:
    request: Request
    code: str | None
    expires: float
    user_id: str | None = None
    test_only: bool = False


def _user(context):
    return context.user_id if context and not context.parent_id else None


class ToolCheck:
    def __init__(self, hub):
        self.hub = hub
        # Per entry, fixed for the life of this hub. Unload discards outstanding checks.
        self.enabled = hub.opts[CONF_OPERATOR_TOOL_CHECK] is not False
        self.pending = None
        self.notification = f"{DOMAIN}_tool_check_{hub.entry.entry_id}"

    def clear(self):
        if self.pending:
            self.pending = None
            # A UI failure must never interrupt a stop, including emergency stop.
            try:
                persistent_notification.async_dismiss(self.hub.hass, self.notification)
                self.hub.notify()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unable to refresh the cleared tool check")

    def tick(self):
        if self.pending and (monotonic() >= self.pending.expires or not self.hub.controls_allowed()):
            self.clear()

    def observe(self, status):
        if self.pending and self.pending.request.status != status_key(status or {}):
            self.clear()

    def test_cancel(self, name, status):
        """Exercise the UI and normal cancel path without a code, operator or start settings."""
        if not self.enabled:
            raise HomeAssistantError("Makera: operator tool check is off")
        if self.pending:
            raise HomeAssistantError("Makera: a tool check is already open")
        req = Request("Cancellation test", name, status["tool"], None, status_key(status), ())
        self.pending = Challenge(req, None, monotonic() + CHECK_SECONDS, test_only=True)
        self._show()

    def doc(self):
        if not self.enabled:
            return {"tool_check": "off", "tool_check_info": {}}
        p = self.pending
        if not p:
            return {"tool_check": "idle", "tool_check_info": {}}
        req = p.request
        expires = datetime.fromtimestamp(time() + p.expires - monotonic(), timezone.utc)
        info = {"action": req.action, "file": req.file, "tool": f"T{req.tool}", "label": req.label,
                "options": req.options, "instructions": req.instructions, "retry": req.retry,
                "expires_at": expires.isoformat(timespec="seconds")}
        if p.code:
            info["code"] = p.code
        if p.test_only:
            info.update(test_only=True, instructions="Enter cancel in Physical tool. This test cannot approve a tool.")
            del info["retry"]
        return {"tool_check": "verified" if p.user_id else "awaiting", "tool_check_info": info}

    def _show(self):
        p = self.pending
        req = p.request
        # Do not render arbitrary tool names from G-code as notification Markdown.
        detail = f"{req.action} · T{req.tool}"
        if req.file and re.fullmatch(r"[A-Za-z0-9_.() -]+", req.file):
            detail += f" · `{req.file}`"
        if req.options:
            detail += f" · {req.options}"
        if p.test_only:
            message = "Dry run only. Enter **cancel** in **Physical tool**. This test cannot approve a tool or start a job."
        elif p.code:
            message = (f"{req.instructions} If it matches, enter the tool you saw and code **{p.code}** "
                       f"in **Physical tool** within {CHECK_SECONDS} seconds. Use T, the number, a space and the code. "
                       "If unsure or empty, enter **cancel**. Check the machine in person.")
        else:
            message = (f"Recorded. No command was sent. Review the settings and press **{req.retry}** "
                       f"within {RETRY_SECONDS} seconds, or enter **cancel** in **Physical tool**.")
        persistent_notification.async_create(self.hub.hass, f"{detail}\n\n{message}",
                                             f"{self.hub.name} · Tool check", self.notification)
        self.hub.notify()

    async def submit(self, value, context):
        """Record an observation only. No queued action, API call or connection to the CNC."""
        self.tick()
        p = self.pending
        if not p:
            raise HomeAssistantError("Makera: no current tool check. Repeat the intended action first")
        value = value.strip().upper()
        if value in ("CANCEL", "EMPTY"):
            self.clear()
            return
        if p.test_only:
            self.clear()
            raise HomeAssistantError("Makera: a cancellation test cannot verify a tool")
        user_id = _user(context)
        user = await self.hub.hass.auth.async_get_user(user_id) if user_id else None
        if not user or not user.is_active or user.system_generated:
            raise HomeAssistantError("Makera: a signed-in operator must enter the physical tool directly")
        self.tick()
        if self.pending is not p:
            raise HomeAssistantError("Makera: this tool check has expired, changed or already been answered")
        if not p.code:
            self.clear()
            raise HomeAssistantError("Makera: second entry cancelled verification. Start a new check")
        if value != f"T{p.request.tool} {p.code}":
            self.clear()
            raise HomeAssistantError("Makera: tool or code mismatch. Check cancelled. Inspect the spindle again")
        self.pending = replace(p, code=None, user_id=user_id, expires=monotonic() + RETRY_SECONDS)
        self._show()

    def require(self, request, attempt, context):
        """Last synchronous step before writing. 'attempt' predates any wait for the lock."""
        if not self.enabled:
            return
        self.tick()
        p = self.pending
        if attempt is not p:
            raise HomeAssistantError("Makera: tool check changed while waiting. Repeat the action")
        if p and p.test_only:
            self.clear()
            raise HomeAssistantError("Makera: cancelled the test. Request the action again to check the tool")
        if request is None:  # firmware will ask for the tool before use
            if p:
                self.clear()
                raise HomeAssistantError("Makera: tool or action changed. Check the machine and retry")
            return
        if p and p.request == request and p.user_id:
            if _user(context) != p.user_id:
                raise HomeAssistantError("Makera: the operator who verified the tool must repeat the action directly")
            self.clear()   # consume even if the write fails or its outcome is unknown
            return
        if not p or p.request != request:
            self.pending = Challenge(request, f"{secrets.randbelow(1_000_000):06d}", monotonic() + CHECK_SECONDS)
            self._show()
        raise ToolCheckRequired(f"Makera: physical tool check required for T{request.tool}. "
                                "Inspect the spindle and see Tool check before repeating this action")
