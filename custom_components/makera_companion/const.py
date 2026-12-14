"""Constants for the Makera Z1 integration."""
import os

DOMAIN = "makera_companion"
MANUFACTURER = "Makera"

CONF_NAME = "machine_name"          # beacon name, e.g. Makera_Z1P_xxxxxx (also the entry unique id)
CONF_START_S = "start_s"
CONF_END_S = "end_s"
CONF_OFFLINE_S = "offline_s"
CONF_CAMERA = "camera"
CONF_CONTROLS = "controls"
CONF_MANUAL = "manual"                # advanced: jog / home / park / spindle / start a file
CONF_OPERATOR_TOOL_CHECK = "operator_tool_check"
CONF_MAP_GATE = "height_map_gate"     # suspend the job when the probed height map is noise
CONF_TIMELAPSE = "timelapse"
CONF_TIMELAPSE_S = "timelapse_interval_s"
CONF_TIMELAPSE_SOURCE = "timelapse_source"     # "z1" (the machine's own recording) or "camera"
TIMELAPSE_SOURCES = ["z1", "camera"]
CONF_TIER2 = "tier2"
CONF_TIER2_JOB_S = "tier2_interval_job_s"
CONF_TIER2_IDLE_S = "tier2_interval_idle_s"

DEFAULTS = {
    CONF_START_S: 30,
    CONF_END_S: 180,
    CONF_OFFLINE_S: 60,
    CONF_CAMERA: False,
    CONF_CONTROLS: False,
    CONF_MANUAL: False,
    CONF_OPERATOR_TOOL_CHECK: True,   # preserve 0.4.1 unless this particular machine opts out
    CONF_MAP_GATE: False,
    CONF_TIMELAPSE: False,
    CONF_TIMELAPSE_S: 15,
    CONF_TIMELAPSE_SOURCE: "z1",
    CONF_TIER2: False,
    CONF_TIER2_JOB_S: 15,
    CONF_TIER2_IDLE_S: 60,
}

def media_root(hass):
    """Where pictures and videos go: <the local media folder>/makera_companion, which is
    /media/makera_companion on Home Assistant OS."""
    return os.path.join(hass.config.media_dirs.get("local") or "/media", DOMAIN)


SIGNAL_UPDATE = "makera_companion_update_{}"
SIGNAL_EVENT = "makera_companion_event_{}"
STORAGE_VERSION = 1
