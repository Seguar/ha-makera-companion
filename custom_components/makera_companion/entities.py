"""The entity contract: one place that both the integration and the HA automation generator
(hass/gen_cnc.py) read. Entity id = <platform>.makera_z1p_<key> for the first Z1 (carvera_air_<key> for an Air); the
state values come from MakeraHub.state_doc() (Tier 1) and MakeraHub.status (Tier 2).
This module imports nothing from Home Assistant, so the generator can use it on its own."""

OBJECT_PREFIX = "makera_z1p"
AIR_PREFIX = "carvera_air"       # a Carvera Air (experimental): <platform>.carvera_air_<key>

STATES = ["Idle", "Run", "Tool", "Alarm", "Hold", "Pause", "Home", "Wait", "Sleep", "offline"]
EVENT_TYPES = ["started", "tool_change", "tool_done", "alarm", "finished", "lost", "timelapse", "height_map",
               "motion_refused", "z_drift", "board_scan"]
RESULTS = ["done", "alarm", "lost"]

# (platform, key, name, extra). Extra keys use HA's names: device_class, unit, state_class,
# precision, icon, category ('diagnostic'), enabled (default True), options, attributes (doc key).
TIER1 = [
    ("sensor", "state", "State", {"device_class": "enum", "options": STATES, "icon": "mdi:cnc"}),
    ("binary_sensor", "online", "Online", {"device_class": "connectivity"}),
    ("binary_sensor", "job_active", "Job active", {"device_class": "running"}),
    ("binary_sensor", "waiting_for_tool", "Waiting for tool", {"device_class": "problem", "icon": "mdi:tools"}),
    ("binary_sensor", "alarm", "Alarm", {"device_class": "problem"}),
    ("sensor", "job_started", "Job started", {"device_class": "timestamp"}),
    ("sensor", "job_elapsed", "Job elapsed", {"device_class": "duration", "unit": "min",
                                              "state_class": "measurement", "precision": 0}),
    ("sensor", "tool_changes", "Tool changes", {"icon": "mdi:swap-horizontal", "state_class": "measurement"}),
    ("sensor", "last_job_duration", "Last job duration", {"device_class": "duration", "unit": "min",
                                                          "precision": 0, "attributes": "last_job"}),
    ("sensor", "run_hours", "Run hours", {"device_class": "duration", "unit": "h",
                                          "state_class": "total_increasing", "precision": 2,
                                          "category": "diagnostic"}),
    ("sensor", "last_seen", "Last seen", {"device_class": "timestamp", "category": "diagnostic"}),
    ("sensor", "last_timelapse", "Last timelapse", {"icon": "mdi:filmstrip", "category": "diagnostic"}),
    ("sensor", "ip", "IP address", {"icon": "mdi:ip-network", "category": "diagnostic", "enabled": False}),
]
# last_job attributes: start, end (ISO), duration_min, result (RESULTS), tool_changes, tool_wait_min

TIER2 = [
    ("sensor", "z_zero", "Z zero", {"unit": "mm", "precision": 4, "category": "diagnostic", "attributes": "z_zero_info"}),
    ("sensor", "progress", "Progress", {"unit": "%", "state_class": "measurement", "icon": "mdi:progress-clock"}),
    ("sensor", "played_lines", "Played lines", {"state_class": "measurement", "category": "diagnostic"}),
    ("sensor", "eta", "Estimated end", {"device_class": "timestamp"}),
    ("sensor", "tool", "Tool", {"icon": "mdi:screwdriver"}),
    ("sensor", "target_tool", "Tool wanted", {"icon": "mdi:screwdriver"}),
    ("sensor", "tool_offset", "Tool offset", {"unit": "mm", "category": "diagnostic"}),
    ("sensor", "spindle_rpm", "Spindle", {"unit": "rpm", "state_class": "measurement", "icon": "mdi:fan"}),
    ("sensor", "spindle_target", "Spindle target", {"unit": "rpm", "category": "diagnostic"}),
    ("sensor", "spindle_override", "Spindle override", {"unit": "%", "category": "diagnostic"}),
    ("sensor", "spindle_temp", "Spindle temperature", {"device_class": "temperature", "unit": "°C",
                                                       "state_class": "measurement"}),
    ("sensor", "feed", "Feed", {"unit": "mm/min", "state_class": "measurement"}),
    ("sensor", "feed_override", "Feed override", {"unit": "%", "state_class": "measurement"}),
    ("sensor", "halt_reason", "Halt reason", {"icon": "mdi:alert"}),
    ("sensor", "wpos_x", "Work X", {"unit": "mm", "category": "diagnostic", "enabled": False}),
    ("sensor", "wpos_y", "Work Y", {"unit": "mm", "category": "diagnostic", "enabled": False}),
    ("sensor", "wpos_z", "Work Z", {"unit": "mm", "category": "diagnostic", "enabled": False}),
]

EVENT = ("event", "job", "Job", {"event_types": EVENT_TYPES, "icon": "mdi:cnc"})

# Built-in camera (ws://<ip>:82/ws_video), on demand only; option 'camera'.
CAMERA = ("camera", "camera", "Camera", {"icon": "mdi:cctv"})
# Camera frame with this job's height map beside it (camera + controls options), for one
# live message per job. Plain frame until the job's map has been read.
JOB_VIEW = ("camera", "job_view", "Job view", {"icon": "mdi:cctv"})


def entity_id(platform, key, prefix=OBJECT_PREFIX):
    return f"{platform}.{prefix}_{key}"

# Controls (option 'controls', off by default). Every command is a fixed string from
# client.ACTIONS; numbers are range-checked there. Buttons are available only when the
# action makes sense in the machine's current state.
BUTTONS = [
    ("button", "pause", "Pause job", {"icon": "mdi:pause"}),      # Run during a job -> suspend + M5
    ("button", "resume", "Resume job", {"icon": "mdi:play"}),     # Pause -> M3 S<rpm at pause> + G4 S4 + resume (moves the tool back)
    ("button", "stop", "Stop job", {"icon": "mdi:stop"}),         # job running or paused -> abort (not reversible)
    ("button", "estop", "Emergency stop", {"icon": "mdi:alert-octagon"}),  # Ctrl-X: halt at once -> Alarm (Studio's Stop)
]
LIGHT = ("light", "work_light", "Work light", {"icon": "mdi:lightbulb"})
FANS = [   # percentage 5-100 in steps of 5
    ("fan", "spindle_fan", "Spindle fan", {"icon": "mdi:fan"}),
    ("fan", "control_box_fan", "Control box fan", {"icon": "mdi:fan"}),
    ("fan", "external_output", "External output", {"icon": "mdi:vacuum"}),   # dust collector / vacuum
]
MODE_SWITCHES = [
    ("switch", "collector_auto", "External output follows spindle", {"icon": "mdi:vacuum-outline"}),  # M331 / M332: the firmware's "vacuum mode"
    ("switch", "auto_air", "Auto air blow", {"icon": "mdi:weather-windy"}),                     # M331.1 / M332.1
    ("switch", "auto_bed_clean", "Auto bed clean", {"icon": "mdi:broom"}),                      # M331.2 / M332.2
]

# Manual control (advanced option 'manual', needs 'controls'): only while the machine is Idle
# and no job is running. Jog = '$J <axis><+/-step> F<scale>', home = '$H', park = 'M496.1',
# spindle = 'M3 S<rpm>' / 'M5', start = 'play /sd/gcodes/<file from the listing>'.
MANUAL_BUTTONS = [
    ("button", "jog_x_plus", "Jog X+", {"icon": "mdi:arrow-right-bold"}),
    ("button", "jog_x_minus", "Jog X-", {"icon": "mdi:arrow-left-bold"}),
    ("button", "jog_y_plus", "Jog Y+", {"icon": "mdi:arrow-up-bold"}),
    ("button", "jog_y_minus", "Jog Y-", {"icon": "mdi:arrow-down-bold"}),
    ("button", "jog_z_plus", "Jog Z+ (up)", {"icon": "mdi:arrow-up-bold-box"}),
    ("button", "jog_z_minus", "Jog Z- (down)", {"icon": "mdi:arrow-down-bold-box"}),
    ("button", "home", "Home all axes", {"icon": "mdi:home-import-outline"}),
    ("button", "park", "Park (clearance position)", {"icon": "mdi:parking"}),
    ("button", "spindle_on", "Spindle on", {"icon": "mdi:fan-plus"}),
    ("button", "spindle_off", "Spindle off", {"icon": "mdi:fan-off"}),
    ("button", "sd_refresh", "Refresh SD file list", {"icon": "mdi:refresh"}),
    ("button", "sd_start", "Start selected file", {"icon": "mdi:play-box"}),
    ("button", "start_after_check", "Start job after tool check", {"icon": "mdi:play-box-outline"}),
    ("button", "confirm_tool_change", "Confirm tool change", {"icon": "mdi:tools"}),
    ("button", "unlock", "Unlock (clear alarm)", {"icon": "mdi:lock-open-variant"}),  # $X, only in Alarm
]
MANUAL_SELECTS = [
    ("select", "jog_step", "Jog step (mm)", {"icon": "mdi:ruler"}),
    ("select", "jog_speed", "Jog speed", {"icon": "mdi:speedometer"}),
    ("select", "sd_file", "SD file", {"icon": "mdi:file-cad"}),
]
# Motion guard (on when /config/makera_companion/machine.json exists): 'on' / 'off'; attributes
# board (name, machine rect), last_refusal {at, action, reason}.
MANUAL_SENSORS = [
    ("sensor", "tool_check", "Tool check", {"icon": "mdi:clipboard-check-outline", "attributes": "tool_check_info"}),
    ("sensor", "motion_guard", "Motion guard", {"icon": "mdi:shield-check", "attributes": "motion_guard_info",
                                                "category": "diagnostic"}),
]
MANUAL_TEXT = ("text", "physical_tool", "Physical tool", {"icon": "mdi:tools"})
MANUAL_NUMBERS = [
    ("number", "spindle_speed", "Spindle speed", {"icon": "mdi:speedometer", "unit": "rpm"}),
]

# Job details (with the controls option): read once at job start ('progress', 'cat <file> 80')
# and once per tool change ('?'). job_file attributes: tools {"T1": name}.
JOB_INFO = [
    ("sensor", "job_file", "Job file", {"icon": "mdi:file-cad", "attributes": "job_tools"}),
    ("sensor", "tool_wanted", "Tool wanted (name)", {"icon": "mdi:screwdriver"}),
    # 'T3: V-bit ... (measured -8.550)', 'Changing T3 -> T0: wired Z probe: ...', 'none / not
    # measured'; attributes tool, offset_mm, target, changing (needs Tier 2 for the spindle's tool).
    ("sensor", "tool_current", "Current tool", {"icon": "mdi:screwdriver", "attributes": "tool_current_info"}),
    # The run's tools in order, '> ' at the current step; attributes steps [{tool, name, line, use,
    # status}], step, next, warning (first change to the tool already in the spindle: no prompt).
    ("sensor", "tool_plan", "Tool plan", {"icon": "mdi:format-list-numbered", "attributes": "tool_plan_info"}),
    ("sensor", "height_map_range", "Height map range", {"icon": "mdi:map-marker-distance", "unit": "mm",
                                                         "precision": 3, "attributes": "height_map"}),
]
# Auto-leveling height map image ('M375.1', read during a job until the new probe appears).
HEIGHT_MAP_IMAGE = ("image", "height_map", "Height map", {"icon": "mdi:grid"})
# The job's toolpath with progress, like Makera Studio's monitor (controls; progress needs Tier 2).
MONITOR_IMAGE = ("image", "monitor", "Monitor", {"icon": "mdi:map-marker-path"})
MOTION_CHECK_IMAGE = ("image", "motion_check", "Motion check", {"icon": "mdi:shield-search"})
BOARD_RECORD_IMAGE = ("image", "board_record", "Board record", {"icon": "mdi:image-filter-hdr"})
