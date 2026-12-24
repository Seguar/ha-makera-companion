# Makera Companion for Home Assistant

An unofficial Home Assistant integration for the **Makera Z1 / Z1 Pro** desktop CNC. It is not
made by or affiliated with Makera.

- **Made for vibe CNCing:** an AI agent (Claude Code, or any MCP client) can run a whole job
  through Home Assistant: upload the G-code, dry-run it, probe and level, start, watch and
  stop. You fit the tools and keep a hand near the stop button. The guard rails are in the
  integration, not in the agent's good manners. See [Vibe CNCing](#vibe-cncing).
- Machine state, jobs, tool changes and alarms, with no connection to the machine (it listens
  to the machine's own network broadcast).
- The built-in camera, and a timelapse video of every job.
- Optional controls: pause, resume and stop a job; work light, fans, external output (for
  example a dust collector) and the machine's auto modes.
- Optional job details: the file being played, the tool the machine asks for (by name), a
  monitor that draws the toolpath and follows the cut, and the auto-leveling height map with
  a warning when some probe points look wrong.
- Optional manual control adds jog, home, park, spindle, SD upload and playback, work origin
  and leveling. By default, [physical tool checks](#physical-tool-checks) require an operator when the
  controller could skip a tool prompt and at each manual change confirmed through HA.

Tested on a Z1 Pro with Home Assistant 2026.2 to 2026.12. The Z1 should work the same way but
has not been tested.

**Carvera Air (experimental, untested on a real machine):** found by its beacon like a Z1.
Its beacon carries no machine state, so for an Air the integration always reads the status
with `?` (a short TCP connection every 5 s in a job, 10 s otherwise) and gets the state, jobs,
tool changes, alarms, the status sensors and the Z zero log from it. It sends nothing else:
controls, manual control, camera and timelapse are Z1 features and stay off. Entities are
`<platform>.carvera_air_<key>`. Details and the firmware sources in
[`docs/CARVERA_AIR.md`](docs/CARVERA_AIR.md); a fake Air for testing is
[`tools/fake_carvera.py`](tools/fake_carvera.py).

![The monitor following a job: cuts done in blue, the spindle as a red ring](docs/images/monitor.gif)

*The monitor (`image.makera_z1p_monitor`) following a job, here the two-tool demo file
[`docs/images/demo.cnc`](docs/images/demo.cnc).*

![Job view: camera frame, monitor and height map in one picture](docs/images/job_view.jpg)

*The job view (`camera.makera_z1p_job_view`): the camera frame, the monitor and the job's
height map in one picture, as it goes to Telegram and into each camera-timelapse frame. The
map is a real 9 × 5 grid with a 0.09 mm step added at four points, to show what the step check
marks. All pictures come from the integration's own drawing code via
[`docs/images/make_images.py`](docs/images/make_images.py).*

## Install

**Marketplace (Home Assistant 2026.11 and newer):** Settings → Marketplace → **Add from link**
→ enter `https://github.com/Seguar/ha-makera-companion` → install **Makera Companion** →
restart Home Assistant. This link opens the same page:

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Seguar&repository=ha-makera-companion&category=integration)

**HACS (Home Assistant before 2026.11):** HACS → ⋮ → Custom repositories → add the same
address (type Integration) → install **Makera Companion** → restart Home Assistant.

**Manual:** copy `custom_components/makera_companion` into `/config/custom_components/` and
restart Home Assistant.

Then Settings → Devices & services → Add integration → **Makera Companion**. It listens for 5 s
and lists the machines it hears on your network (the machine and Home Assistant must be on the
same LAN segment, UDP port 3333). After an update, restart Home Assistant; reloading the
integration does not load new code.

## What it sends to the machine

Nothing, unless you turn options on. Every command comes from a fixed list in
[`client.py`](custom_components/makera_companion/client.py); numbers are range-checked, a
file is started only if the machine's SD card lists it in that same connection, and there is
no way to send free-form G-code.

The broadcast only decides which buttons are offered. Every command that depends on the
machine's state first reads the live status (`?`) in its own connection and is sent only if the
machine is in the state the command needs there (Resume: Pause; jog, home, park, spindle on,
work origin, upload, start: Idle; tool confirmation: Tool). Otherwise the error says what the
machine reports and that nothing was sent.

| Option | What it does on the machine |
|---|---|
| — (always) | Listens to the UDP broadcast only. On a Carvera Air (experimental) also the status query `?`, always, since its broadcast has no state: a plain `?` first and, only if no line comes back, the `?` frame; then only the one that answered. |
| Camera | Opens the camera stream (`ws://<machine>:82`) only while someone watches or a snapshot is needed. The camera may serve one viewer at a time, so Makera Studio's camera view can pause meanwhile. |
| Timelapse | Source `camera`: a camera frame every N s during the job. Source `z1`: downloads the machine's own job recording after the job (slow over Wi-Fi: about 4 min per 5 min of job; experimental). |
| Controls | Pause (`suspend`, then `M5` once paused; `M5` is tried three times, only while the machine still reports Pause, and a failure is a persistent notification), resume (`M3 S<rpm at pause>`, 4 s spin-up, `resume`, which drives the tool back to where it paused; the spindle is started only if it turned when the pause was asked for, so not with the probe fitted or a tool being measured), stop (`abort`; at a manual tool-change prompt, once `progress` answers "Not currently playing", also `M490.2` to end the tool wait, as the machine's button would; Makera Studio's Stop is an emergency stop, Ctrl-X, instead). Emergency stop: the single byte Ctrl-X (`0x18`), the same as Studio's Stop: the machine halts at once, drops the job and goes to Alarm; it is not reversible. It is offered whenever the machine's address is known, also when the broadcast has stopped, goes out on its own connection while every other connection of the integration stands back, and is refused only while a broadcast of the last 5 s reports Alarm (a second stop would replace the halt reason). Pause and Stop also work in the first seconds of a program started from HA, before it counts as a job. Light `M821/M822`, spindle fan `M811/M812`, control-box fan `M801/M802`, external output `M851/M852`, auto modes `M331/M332` (`.1` air, `.2` bed clean). Reads `diagnose` and `?` (status). During a job, reads `progress` (the file name) and `M375.1` (the leveling grid), which change nothing. For the monitor, downloads the job's file (`download /sd/gcodes/<file>`) only while the machine waits at a tool prompt, never while it cuts (the Wi-Fi module streams the running file to the controller), and not at all when the file was uploaded through HA. |
| Height-map gate | With Controls: `suspend` once, when the map probed in the running job is noise (see below), and only while the machine waits at the tool prompt after the probing, never while it runs. Resume after such a hold is a plain `resume` (no spindle start: the program restarts it after its tool change). |
| Manual control (advanced) | Jog `$J`, home `$H`, park `M496.1`, spindle `M3 S..`/`M5`, `play /sd/gcodes/<file>`. Only while the machine is idle and no job is running or paused. Spindle off (`M5`) is never sent into a playing program (the tool would feed on with a standing spindle): there it is refused, use Pause or Stop. Services (below): file upload to `/sd/gcodes` (the Wi-Fi module's transfer, as Makera Studio), work origin `G10L20P0 X.. Y..`, `buffer M495 …` (Studio's Z probe + leveling line) before `play`, and `M490.2` (tool change done) only while the machine waits in Tool on a manual tool changer. Unlock `$X` clears an Alarm (nothing moves; home before the next job), only while the machine is in Alarm and only for halt reasons that need no reset or power cycle: hard limit, motor errors, spindle stall, SD error and spindle alarm are refused. |
| Operator tool check (advanced) | On by default. With Manual control enabled, ask for inspection before silent starts and manual tool acceptance. Switching it off permits immediate action on the first request. |
| Tier 2 status | The read-only `?` status every 15–60 s: progress, ETA, tool, spindle, feed, halt reason. Not yet tested next to a connected Makera Studio; leave it off unless you want to try. |

The integration cannot tell whether someone is standing at the machine. Pause, resume, stop and
manual moves act on a real machine: use them only when that is safe.

Notes:
- **Manual control** is in the folded *Advanced* section at the bottom of the options, and
  needs *Controls*.
- **Control-box fan:** the firmware keeps it at least at 20 % + 2.5 % per °C above 20 °C
  (`temperatureswitch.power` in the machine's config), so lower settings come back up.
- **Height map:** the grid is read when the machine comes online and, during a job, every
  20 s while the machine probes the job's area (it fills the grid row by row). The image and
  sensor follow each row; the job event `height_map` fires once the grid is complete: at the
  next tool change, after 90 s without changes, or when the job ends. The first row must
  appear within 15 min of the job start; after that the grid is followed for as long as rows
  keep arriving (a 15 × 15 map takes about 16 min), at most 3 h. Only a map probed in
  the running job is announced: the grid must differ from the one the machine held before
  the job and come back the same twice. A reply that lost a line (rows missing from the
  known map, or a gap between rows) is ignored, and a program started through HA without
  leveling is not read at all.
- **Steps:** each point is compared with the straight lines through its neighbours (along
  X, along Y and both diagonals), and the median of those distances is its deviation. A
  tilted board gives 0 and a smooth bow or a lifted edge only its curvature, so the slope
  never counts. Above 0.04 mm the point is marked as a step (usually dust or a burr under
  the probe, or a row the probe read too high); `step_mm` is the largest deviation. The
  worst point is taken out first, so a good point next to bad ones stays unmarked.
- **Noisy height map / gate:** the map's `noise_mm` is the mean distance of each point from the
  middle of its two neighbours, over every direction that has both. A tilted, bowed or
  edge-lifted board stays under 0.007 mm; probe touches that scatter (chips, dust, a bad
  probe contact) score 0.04 mm and more, and leveling with such a map drives the cutter up
  and down by about as much. Above 0.02 mm, or with any step, the map is marked `noisy`, its
  PNG says so, and the `height_map` event carries `noisy: true` (with `scatter`, `step_mm`
  and `points`, the five worst steps as `x`, `y`, `dev`). With the **height-map gate**
  option (needs Controls, off by default) HA also sends `suspend`, and only while the
  machine waits at the tool prompt that follows the probing (checked in the live status
  right before sending). A running machine is never suspended by this check: the event then
  has `gate: not_at_prompt` and `held: false`. Other values of `gate`: `held`, `off`,
  `unconfirmed` (two reads never agreed), `failed`. While suspended, the machine's button
  does nothing; Stop cancels the job, Resume returns the machine to the tool-change wait.
- **Job services** (manual control): `makera_companion.upload_file`
  (`path` in an allowed folder such as `/media`, optional `name`, or `content` with the G-code
  text and a `name`; returns the file's cutting area and its tool changes in order), `set_work_origin` (`x`, `y`: the current position becomes that work X/Y),
  `start_job` (`name`, `leveling` default on, optional `points_x`/`points_y`, `clearance`, `force`) and
  `confirm_tool_change`. Leveling covers the extent of the file's cutting moves (G1, the full
  swing of G2/G3 arcs, and the X/Y of plunges in a drill file) with Studio's
  defaults (3, 5, 9 or 15 points per axis, at most 30 mm apart, 5 mm clearance), so the file
  must have been uploaded with `upload_file` (the area is remembered across restarts; the machine cannot send a file back). Files using G91 or inches are refused. The
  controller can skip a change when it already reports the requested tool, including T0.
  `start_job` reads the SD card's file list first: a file that is not there is refused, and so
  is one whose size or time is not that of the upload (for example sent again from Makera
  Studio under the same name). HA then drops its copy and the area, and the file has to be
  uploaded through HA again. An upload that fails part-way drops them too.
- **Motion guard** (manual control; on when `/config/makera_companion/machine.json` exists):
  `start_job` and the jog buttons are first walked through a simulator, starting from the
  machine's real position (a `?` read in the same connection), and refused when a move could
  hit something. By default, below the machine's top, the head may only move or descend over the board
  outline; everything outside it counts as tall (fences, screws, the tool sensor). Also refused:
  a `G0` X/Y move below `travel_min_work_z`, a `G0` ending below `rapid_min_work_z` over the
  board, anything below `-max_depth_mm`, a Z jog or `safe_lower` that ends below work Z0 over
  the board while the spindle does not turn, a leveling area that leaves the board or reaches
  an obstacle, and anything the guard does not model: `G38.x`, `G91`, `G92`, `G10`, `G20`,
  `M37x` and `M49x` (also dotted, as `M495.3`), every M-code outside a short list of known ones
  (`M2`, `M3`, `M5`, `M6`, `M7`–`M9`, `M30`, `M331`/`M332`, `M400`, `M600`, `M80x`/`M81x`/`M82x`/`M85x`),
  lines that are not plain G-code (`$H`, `goto …`), X/Y/Z after an M-code on one line, two
  motion words on one line and arcs without I/J. It models the firmware's own moves:
  - `M6` to another tool comes back over the same X/Y at the clearance Z; `M6` to the active
    tool does nothing;
  - after leveling the head is over the leveling area;
  - `G28` goes to the clearance (park) position, which on a Z1 is right above the tool sensor.

  So a file started without leveling from the park position is refused at its first `G0 Z5`.
  A refusal is a service error, a `motion_refused` job event (attributes `action`, `reason`,
  `picture`) and a persistent notification; `sensor.makera_z1p_motion_guard` shows on/off, the
  board, the last refusal and the last check. `start_job` takes `force_motion: true` to skip the
  check (programs only). The guard needs the file's G-code, so the file must have been uploaded
  through HA or played before.

  **Cuts on this board.** A checked start reserves the planned feed cuts (`G1`, `G2`, `G3`
  below work Z0) while the file plays. A dry run, refused start or start with
  `force_motion: true` adds nothing. On **Stop** in HA, once the Z1 confirms the file has
  closed, the guard keeps cuts through the final reported line. At a tool prompt it can
  also identify the stopping point from a unique tool change. Stopping at the first cutter
  prompt after leveling, before any cut, leaves the board history unchanged. You can check
  and retry the same file without clearing the board.

  The record estimates where the program cut. It cannot establish physical contact. If the
  stop position is uncertain, HA restarts during playback, the machine is lost, or the job
  ends without a confirmed HA Stop, the entire reserved path stays protected. Existing
  records survive upgrades. The guard never removes an older cut when releasing a reservation.
  It uses a 0.1 mm grid in machine X/Y, so changing the work origin leaves earlier cuts in
  place. Rounding can flag very close passes as overlaps. A repeat at the same origin also
  counts. Travel above Z0 can cross old cuts. For an intentional second pass, give
  `overlap: true` to `check_job` or `start_job`. This skips only the overlap check.

  Both the board edge and earlier cuts are checked with the tool radius. The guard reads
  tool comments such as `(T2: Corn 0.8 mm)`, `(T1: flat 3.175 mm)` and Fusion's `D=`
  diameters. For `(T3: V-bit 30 deg x 0.1 mm)` the radius is half the tip width plus
  the cut depth times the tangent of half the included angle. A cut whose edge extends
  beyond the board is refused. Tools without a usable width count as zero width and appear
  in the `unknown_width` list in the check result.

  **Motion check picture:** `image.makera_z1p_motion_check` draws the guard's last check (a
  start, a refusal or a `check_job` dry run). On the left, the simulated moves from above in
  machine X/Y: the board outline, the keep-outs, the start (the real position, or the leveling
  area), travel at the machine's top in light grey, rapids below the top in orange, feeds above
  Z0 in light blue, cuts in dark blue. The refused move is thick red with a cross where it goes
  wrong. Earlier cuts are grey, with a cross at the first overlap on refusal. Obstacles
  show their name and top in machine Z. On the right, the work Z profile shows each move
  against Z0, the lowest rapid height and the deepest allowed cut.

  Below these plots, a 3D view shows the tool rising and plunging over the green board.
  Red cylinders mark keep-outs. The ring marks the start, or the centre of the leveling area
  when the exact start is unknown. The legend gives the vertical scale above and below Z0.
  Shallow cuts are enlarged so you can see them. The machine top is drawn at an illustrative
  height because the work offset can change after probing or a tool change.

  Both views share one PNG for notifications. Each picture is also saved in `/media/makera_companion/motion`
  (the last 30; where the local media folder is not `/media`, in `makera_companion/motion`
  under that folder, as are the height maps and timelapses); the event's `picture` attribute
  is its path, for a notification.

  The pictures show [`demo.cnc`](docs/images/demo.cnc) with the default limits on 80 × 45 mm
  stock (`set_board` with `width: 80`, `height: 45`, `x: -5`, `y: -5`): started from the park
  position without leveling, then with leveling.

  ![Motion check: demo.cnc started from the park position without leveling, refused at its first G0 Z5 over the tool sensor](docs/images/motion_check_refused.png)
  ![Motion check: demo.cnc with leveling, passed](docs/images/motion_check_passed.png)

  ![3D view of the leveled demo showing the retracts, holes and outline cuts](docs/images/motion_check_3d.png)

  - `check_job` (`name`, `leveling`, `points_x`, `points_y`, `clearance`, `overlap` as in `start_job`)
    runs the same check from the machine's real position without starting anything: it reads
    the status only. The answer is `passed`, the refused `line` and `reason`, or the deepest
    work Z, and the picture's path. The separate `tool_check.when` result is `before_start`,
    `at_prompt`, `disabled` or `blocked`. A passing motion simulation cannot grant a tool check.

  All `machine.json` keys are optional. X/Y and `_mz` values use machine coordinates.

  ```json
  {"safe_top_mz": -2.0, "clearance_z": -1.0, "park": [-11.6, -14.6],
   "keepouts": [{"name": "tool sensor", "x": -11.4, "y": -13.3, "r": 10.0}],
   "board": [100, 150], "travel_min_work_z": 1.0, "rapid_min_work_z": 1.0,
   "max_depth_mm": 3.0, "max_lower_feed": 300}
  ```

  Measure your own positions. Keep-outs block travel and descent below the machine top.
  The optional settings below describe a bed with a clamp and a screw. All coordinates
  and `top_mz` here are machine coordinates in mm.

  ```json
  {"off_board": "clear", "obstacle_margin_mm": 2,
   "obstacles": [
     {"name": "clamp", "x0": -80, "y0": -100, "x1": -72, "y1": -90, "top_mz": -42},
     {"name": "screw", "x": -60, "y": -90, "r": 4, "top_mz": -50}
   ]}
  ```

  With the default `"off_board": "tall"`, listing obstacles keeps the usual board limits.
  Use `"clear"` only if the rest of the bed is clear. This allows X/Y travel off the board
  below the machine top with a known tool offset. The tip must stay above each obstacle's
  top plus `obstacle_margin_mm` (default 2 mm). Off-board descents are still refused.
  After leveling or a tool change the offset is unknown, so off-board travel and crossings
  of listed obstacles require the machine top.

  - `set_board` (`name`, optional `width`, `height`, `x`, `y`, `clear`) records the board outline in
    machine coordinates at the current work origin. Without a record, the default size at
    G54 0,0 is used and its cuts are also saved. A different name starts a fresh record.
    Reusing the current name keeps the cuts unless you give `clear: true`.
    Optional `material` (text, e.g. `FR4, single-sided`), `thickness` (mm) and `copper` (µm) say
    what the board is made of. They are kept with the board's name, shown in the motion guard
    sensor and on the board record, and stay when the same name is set again without them.
  - `safe_move_to` (`x`, `y`, `z_above_work` default 5) goes up to the clearance Z, across to
    work X/Y at the top, and down to work Z `z_above_work` only over the board. Otherwise it
    stays at the top and says so in its response.
  - `safe_lower` (`z`, optional `step`, `feed` default 50) lowers slowly (`G1`) over the board,
    at most `step` per call.

  These are the only free moves the integration sends. The client accepts console lines only
  in these exact formats.
- **Same tool without leveling.** A known first change to the reported active tool still
  blocks the SD start button and the normal service call. The controller skips measurement.
  `force: true` overrides this same-tool refusal. The operator check still applies when enabled.
- **Restart inside a job:** a file started again within the job-end window (Idle for at least
  20 s, then a tool prompt) stays part of the same job, but its new probing is read and
  announced again.
- **Monitor:** `image.makera_z1p_monitor` draws the job's toolpath from above: rapids light
  grey, cuts still to do grey, cuts done blue, the spindle as a red ring, with the file, line,
  progress and ETA on top. On the right, the bed (the machine's 206 × 206 mm travel, back at the
  top) shows where the job's cutting area sits, with the work origin and the spindle; an area
  that leaves the travel turns red. The area's size and X/Y range are listed under it. Progress,
  position and the place on the bed come from *Tier 2 status* (machine minus work position);
  without it the drawing is still made but does not advance. The file comes from HA's own upload, or is
  downloaded at the job's first tool prompt (see the table above); the last 30 files are kept
  under `/config/makera_companion/gcode`.
- **Tool names:** at a tool prompt `sensor.makera_z1p_tool_wanted` names the bit to fit, from
  the file's tool list (Makera Studio's `;@MKR|TOOL` lines, `(T2: name)` comments, Fusion's tool
  table); T0 is the wired Z probe.
  `sensor.makera_z1p_job_file` lists them in its `job_tools` attribute.
- **Z zero log** (Tier 2). The firmware computes work Z as machine Z minus the work offset
  plus G92 minus the signed tool offset, so with G54 and no G92 the copper top in machine Z is
  `MPos_z - WPos_z - T.offset`. The log infers a new zero from a change of at least 0.001 mm
  and a tool measurement from an offset change after a tool prompt. Polls can miss short
  changes and identical re-probes.
  - In a job, the board top is fixed when the first cutting tool (T1 and up) is measured, after
    the job's Z probe and leveling. A later change of more than 0.05 mm in the same job is a
    drift. The same physical tool measured twice in one job (by tool name, including "SAME
    bit as T4") must agree within 0.02 mm.
  - Across jobs, the top is compared only on a board named with `set_board`: that is how the
    log knows it is the same stock. Under the default board every job starts fresh, so new
    stock does not raise a drift.
  - A drift sends a persistent notification and a `z_drift` job event with `kind` (`z0` or
    `tool`), `scope` (`job` or `board`), `board`, signed `delta_mm`, `limit_mm` and `tool`.
    With the height-map gate on, a drift inside the running job also suspends it, at a tool
    prompt or while the spindle stands still (never in a cut; Resume then does not start
    the spindle); a drift across jobs only notifies.
  - `sensor.makera_z1p_z_zero` shows the last top and the last 10 entries for the board
    (200 kept across boards).
- **Current tool and tool plan:** `sensor.makera_z1p_tool_current` says what is in the spindle
  (`T0: wired Z probe (measured -5.123)`, `none / not measured`) or the change in progress
  (`Changing T0: wired Z probe -> T3: V-bit 30 deg: measuring on the tool sensor`).
  `sensor.makera_z1p_tool_plan` lists the run's tools in order, the current one marked `>`:
  `T0: wired Z probe (leveling 5x9) -> > T3: V-bit 30 deg (cut) -> T1: flat 0.8 (cut)`. Its
  attributes hold the steps (tool, file line, use, done / current / next), the next tool and a
  `warning` when the job started with its first tool already in. Both need *Tier 2 status* for
  the active tool and the line being played.
- **Job end:** a job closes at once when it ends on its own (the file has stopped playing and
  the machine is Idle a few seconds later), after Stop or after the emergency stop; the
  job-end window applies only to Idle gaps with no known cause.
- **Job view:** `camera.makera_z1p_job_view` snapshots are the camera frame with the monitor
  beside it and the running (or last) job's height map next to or under them, so one Telegram
  message can carry all three. Before the job's map is read it has no map; its live stream is
  the plain camera. With timelapse source `camera` each timelapse frame is made the same way,
  so the video replays the toolpath and keeps the height map.
- **Apple Home:** both cameras give Home Assistant a stream source (their own MJPEG stream in
  Home Assistant), so the HomeKit Bridge integration can show live video and not only
  snapshots. Add the camera as its own HomeKit entry in accessory mode, and do not tick it
  under "Cameras that support native H.264 streams" (video codec `copy`): the source is MJPEG
  at 640 × 480, and HomeKit's ffmpeg has to convert it. While someone watches, the one camera
  connection to the machine stays open, as with any other viewer.

- **Board record** (manual control; `image.makera_z1p_board_record`): one picture per board with
  three views. *Camera*: the whole board from above, put together from camera frames taken at
  several bed positions, with the board outline and the newest cutting areas. *Heights*: every
  height the machine probed on the board, as one colour map with contour lines and the probed
  points (suspicious ones circled). *Relief*: the same surface in 3D with the photo on it, the
  heights enlarged. Under them, the earlier scans of the same board. The record needs numpy;
  Home Assistant installs it with the integration where it is not there already.

  ![Board record](docs/images/board_record.png)

  - **Heights** come from the jobs. Each height map probed in a job is kept with its place on
    the bed (the work origin plus the leveling area's corner), so the maps of several jobs on
    one board add up to one surface. Every map has its own zero, so a map is first moved to
    agree with what is already there where they overlap (or at their nearest points). A map
    whose place is not known (the file's cutting area is unknown to Home Assistant) is kept but
    not drawn. Nothing is sent to the machine for this.
  - **The scan** is the service `makera_companion.scan_board` (optional `views`, default 3: how
    many frames show each point). It needs the motion guard, the camera option and a `camera`
    section in `machine.json`. Only while idle, with no program open, in metric absolute mode
    (`G21 G90`) and with the bed inside `y_range`. It takes the head to the scan height
    (`G53 G0 Z...`: 2 mm under the clearance Z where the model has the room, never under the
    safe top), moves the bed in Y only (`G53 G0 Y...`, inside `y_range`, stops at least 10 mm
    apart) through the stops the calibration asks for, takes one frame at each and brings the
    bed back to where it began. The head stays at the scan height.
    - Before every move the status is read again: Idle, no program playing, still metric, the
      head still up, no Stop pressed. If any of that fails, or the machine goes to Alarm, or
      the call is cancelled, nothing more is sent, **also no move back**: the bed stays where
      it is and the error says so.
    - A frame is used only when it differs from the frame before the move and equals the one
      after it (the camera can send an old picture for a while). If the camera does not show
      the new position or its stream ends, the bed is brought back (with the same checks) and
      the scan ends with an error.
    - The scan is reported (`board_scan`, the service's answer) only after the bed is back.
    - Stop and the emergency stop end the scan within a fraction of a second.
    - Park or home first, so the head is not in the picture.
  - **Matching.** The first scan of a board is its reference. Every later scan is compared
    with it on the edges inside the board outline (pads, cuts, marks; the bed around the board
    does not count), and the record says how far the board sits from where it was
    (`shift_x_mm`, `shift_y_mm`, `shift_score`; `moved` from 0.3 mm). Across the camera's view
    (machine Y) this resolves about 0.1 mm, away from the camera (machine X) about 0.2 mm; a
    move under 0.3 mm reads smaller than it is. `shift_score` is how much better the best
    match is than the next best one. Under 0.25 the picture says "comparison uncertain" and
    `moved` stays false: that is the normal answer for a plain copper blank, and for a blank
    compared with the same board after milling. The job event `board_scan` carries the same
    numbers and the picture's path.
  - **Tracking.** Records are kept per board name in `/config/makera_companion/boards` (the
    first scan and the newest 7, the newest 40 height maps). `set_board` with `clear: true`,
    or a board at another place, starts a new record. Without a named board the record is
    called `default` and belongs to the work origin: a new origin starts a new record. The
    picture is also written to `<media>/makera_companion/board/<name>-<hash>.png` (its path is
    the `path` attribute).
  - **Calibration.** The camera is fixed to the frame and the bed moves in Y under it, so for a
    flat board `pixel ~ H · (machine X, machine Y − spindle machine Y, 1)` with one 3×3 matrix.
    Fit it once from a few points whose machine position you know (for example the corners of
    a board at a known work origin, seen at two or three bed positions) and put it in
    `machine.json`:

    ```json
    {"camera": {"h": [h11, h12, h13, h21, h22, h23, h31, h32, 1.0],
                "size": [640, 480], "y_range": [-171.0, -1.0]}}
    ```

    `size` is the frame size the matrix was fitted on (a larger frame of the same shape is
    scaled). `y_range` is the spindle machine-Y range the scan may use; keep it to positions
    you have tried. The matrix belongs to one surface height: a board much thicker or thinner
    than the calibrated one appears shifted by a fixed amount.

## Entities

| Entity | Notes |
|---|---|
| `sensor.makera_z1p_state` | Idle / Run / Tool / Alarm / Hold / Pause / Home / Wait / Sleep / offline |
| `binary_sensor.makera_z1p_online`, `_job_active`, `_waiting_for_tool`, `_alarm` | |
| `sensor.makera_z1p_job_started`, `_job_elapsed`, `_tool_changes` | current job |
| `sensor.makera_z1p_last_job_duration` | attributes: start, end, result, tool_changes, tool_wait_min |
| `sensor.makera_z1p_run_hours`, `_last_seen`, `_last_timelapse`, `_ip` | diagnostics; `_last_seen` changes only when the machine comes online (then it is that time) or goes offline (its last beacon) |
| `event.makera_z1p_job` | started, tool_change, tool_done, alarm, finished, lost, timelapse, height_map, motion_refused, z_drift, board_scan |
| `image.makera_z1p_board_record` | manual control; attributes: `board`, `material`, `thickness_mm`, `copper_um`, `scans`, `scanned_at`, `covered`, `shift_x_mm`, `shift_y_mm`, `shift_score`, `moved`, `height_maps`, `unplaced_maps`, `points`, `range_mm`, `path`, `scanning` |
| `camera.makera_z1p_camera` | camera option |
| `camera.makera_z1p_job_view` | camera + controls options |
| `button.makera_z1p_pause` / `_resume` / `_stop` / `_estop` | controls; available only when the action fits the state (emergency stop: whenever the machine's address is known and no fresh broadcast reports Alarm) |
| `light.makera_z1p_work_light`; `fan.makera_z1p_spindle_fan` / `_control_box_fan` / `_external_output` | controls |
| `switch.makera_z1p_collector_auto` (external output follows the spindle) / `_auto_air` / `_auto_bed_clean` | controls |
| `sensor.makera_z1p_job_file`, `_tool_wanted`, `_tool_current`, `_tool_plan`, `_height_map_range`, `_motion_guard` (with manual control); `image.makera_z1p_height_map`, `image.makera_z1p_monitor`, `image.makera_z1p_motion_check` (with manual control) | controls |
| `button.makera_z1p_jog_x_plus` … `_jog_z_minus`, `_home`, `_park`, `_spindle_on`, `_spindle_off`, `_sd_refresh`, `_sd_start`, `_unlock` (only in Alarm; attribute `halt_reason`); `select.makera_z1p_jog_step` / `_jog_speed` / `_sd_file`; `number.makera_z1p_spindle_speed` | manual control |
| `sensor.makera_z1p_z_zero` | Tier 2 diagnostic, board top in machine mm with `board`, `log` and `last_flag` |
| `sensor.makera_z1p_progress`, `_eta`, `_tool`, `_target_tool`, `_spindle_rpm`, `_feed`, `_halt_reason`, … | Tier 2 |

How a job is detected: the machine is busy (Run, Tool, Hold, Pause, Wait or Home) for 30 s
without a break, or asks for a tool; it ends after 3 min of Idle, Sleep or Alarm (at once when
the file has ended or was stopped, see above). Both times are options.

## Physical tool checks

**Options → Advanced → Operator tool check** is on by default for each Z1, including
upgrades. Turn it off for one machine to skip the additional HA inspection prompt.
The Tool check sensor reads `off`. **Start job, Start selected file and Confirm tool
change can then move the machine on the first request.** No code, notification or
retry is issued. Firmware tool prompts still require explicit acceptance. Changing
the option reloads the entry and discards pending checks. It never starts a job.
The motion guard, height-map gate, status checks, tool names and tool plan are unchanged.

The Z1 can remember a removed tool. Its camera (`camera.makera_z1p_camera`) points at
the bed. The tool may be visible when the head is low over the front of the board,
but a high spindle can be entirely outside the frame. A camera image alone cannot
establish the fitted tool. Report the controller's current tool and the intended tool
plan before each run, and state when the actual tool is out of view.

### With operator checks on

Inspect the actual tool against the job's setup sheet.
With Manual control enabled, HA asks for this inspection before a silent start and at
each manual tool acceptance. This feature has been tested locally against a simulated
Z1. The [built-in card example](examples/tool_check.yaml) uses typed responses.
The [optional button card](examples/tool_check_buttons.yaml) lets you confirm the displayed
tool with a tap. Try the offline [button demo](docs/tool-buttons.html) or the
[typed walkthrough](docs/tool-check.html) from a local checkout.

For the button card, copy [makera-tool-check.js](examples/makera-tool-check.js) to
`/config/www/makera-tool-check.js` and add `/local/makera-tool-check.js` as a JavaScript
module in Dashboard resources. Use the button card YAML in place of the typed example.
It expects the standard sensor, input and button names for one machine. For another
machine, replace `makera_z1p` consistently. The card follows the dashboard language
(English or Russian). The existing HA notification still offers typed entry.

To test cancellation on an idle machine, use `check_job` with `test_cancel: true`.
If the simulation passes and the reported tool would need inspection before the start,
HA opens a test prompt. Tap **Cancel** or enter `cancel` in **Physical tool**. The test has no approval
code or start settings and cannot verify a tool. The default dry run only previews
the check. Both modes read status without sending a start or tool command.

1. **Request the action.** Use Start selected file, `start_job`, or Confirm tool change.
   When inspection is required, HA refuses the first attempt before any leveling, playback
   or tool acceptance. The Tool check sensor shows `awaiting` and HA posts a notification.
   The check never queues a future start.
2. **Inspect in person.** Check the file, settings, any overrides, bit type, tip geometry,
   diameter and seating. For T0, check the wired probe, its connection and the cable path.
   If the installed tool matches, tap **I verified T0 is installed** (for T0) within two
   minutes. The card submits the tool and check code from that screen only when you tap.
   With typed entry, enter the observed tool ID, a space and the six-digit code in
   **Physical tool**, for example `T2 123456`. A mismatch discards the request.
   If the spindle is empty or you are unsure, tap **Cancel** or type `cancel`.
3. **Decide whether to proceed.** Entering a match only records your inspection. Within
   60 seconds the same signed-in operator can press **Start job after tool check** for a
   service request, **Start selected file** for the SD button or **Confirm tool change**
   for a tool prompt. Repeating the identical service call directly also works. The Z1
   can move immediately on this step. Tap **Cancel** or enter `cancel` to discard a verified check.

The integration reads fresh status on the command connection.

| Job or prompt | When HA requires inspection |
|---|---|
| Leveling with T0 active, even for a survey without M6 | Before the leveling command |
| Leveling with a regular cutter or no active tool | At the firmware prompt for T0 |
| No leveling, with an unambiguous change to a different tool before use in a file uploaded during this session | At the firmware prompt for the new tool |
| No leveling, with no clear change before use, including a separate T line followed by M6 | Before playback, for the reported active tool |
| Every subsequent HA tool acceptance | At the new prompt, for its live target |

If the SD program is unknown, inspect the file separately. The integration refuses unknown
programs with T0 or leveling, and rejects recognized spindle starts with the probe.
It cannot validate arbitrary G-code or detect every external replacement of an SD file.

Unknown targets and automatic changers are refused. The check is single-use and held in
memory. A changed request, tool, observed position, machine state, disconnect, upload,
reload or stop invalidates it. A height-map hold discards any pending check. After resume,
inspect again at the new prompt. `force`, `force_motion` and `overlap` cannot satisfy the
check. Stop and emergency stop stay available independently. After abort, the existing
manual-changer cleanup can still end a tool wait once the file is confirmed closed.

The operator supplies the evidence. HA rejects anonymous, system-generated and parented
automation contexts for verification. A token acting directly as the operator can still
submit an answer. Keep those credentials separate from agents and never automate the input.
The code identifies a fresh request and is visible to HA users with access to the sensor.
The check covers HA job starts and manual tool acceptance. It cannot intercept Studio, the
machine's own button, external clients, jogs, manual spindle controls or Resume.

## Vibe CNCing

Vibe CNCing is running the machine the way vibe coding writes software: you say what you want
made, an AI agent does the steps, and you stay in the loop where a person is needed. On a
mill the split is clear. The agent is good at the paperwork: turning a design into checked
G-code, working out where it sits on the stock, reading a height map, following a job for an
hour and noticing the one number that is off. It cannot clamp the stock, fit a bit or smell
burning FR4. So the agent drives Home Assistant, and you do the hands-on part when Telegram
asks for it.

A machine that cuts metal should not depend on a language model being careful. This
integration is built so that an agent can be wrong without breaking a tool:

- **No free-form G-code.** Every command comes from a fixed list with range-checked numbers.
  The only way to run arbitrary moves is a file, and a file goes through the checks below.
- **The live state decides.** Each command that depends on the machine's state reads the
  status in the same connection and sends nothing if the machine is not where the agent
  thought it was. A stale picture of the world gives a refusal, not a move.
- **A dry run before every start.** The motion guard simulates the whole file from the
  machine's real position against the board, the clamps and the tool sensor. A refusal names
  the line and the reason and comes with a picture.
- **The file is the file that was checked.** A start compares the file on the SD card with
  the copy the checks were made from.
- **A person answers for the tool.** With operator checks on, the agent can ask for a start
  or a tool change, but only someone at the machine can confirm the tool that is fitted.
- **The surface is judged before the first cut.** A noisy height map pauses the job at the
  tool prompt after probing, never in a cut.
- **Stop always works.** Pause, Stop and Emergency stop are buttons for you, in Home
  Assistant and in Telegram, whatever the agent is doing.

The agent gets feedback it can act on, not just success or failure: every refusal is a
sentence that says what was wrong and what to do; `check_job` answers with the refused line
or the deepest cut; and there are pictures made for a model with eyes as much as for you:
the motion check, the monitor, the height map, the job view and the board record
(`image.makera_z1p_board_record`: the whole board from the camera with every probed height
on it, its material, and whether it moved since the first scan).

This integration was itself made this way: written by an AI coding agent against the real
machine, with its owner at the bench. That is why the protocol is written down in
[`docs/PROTOCOL.md`](docs/PROTOCOL.md) and why the tests run against fake machines that
answer like the firmware: an agent can change the code and prove the change without touching
a spindle.

The next two sections are the practical side: the services an agent calls, and one real
job flow.

## Running jobs from an AI agent (MCP)

Home Assistant's built-in **Model Context Protocol Server** integration (Settings → Devices &
services → Add integration → *Model Context Protocol Server*) lets an AI agent such as Claude
Code use Home Assistant as a tool server, at `http://<home-assistant>:8123/mcp_server/sse` with
a long-lived access token. On Home Assistant 2026.12 it offers `homeassistant__search_actions`
and `homeassistant__call_action`, so the agent finds and calls this integration's services
directly, and it reads the entities like any other state:

| The agent wants to | It calls or reads |
|---|---|
| put a G-code file on the machine | `makera_companion.upload_file` with `content` (the G-code text) and `name`; the answer is the file's cutting area and its tool changes |
| set where the job sits on the stock | `makera_companion.set_work_origin` (`x`, `y` at the current position) |
| start it with Z probe and auto-leveling over that area | `makera_companion.start_job` (`name`, `leveling`, optional `overlap`) |
| know what the machine waits for | `sensor.makera_z1p_state`, `_tool_wanted` (e.g. `T2: V-bit 30 deg x 0.1 mm`), `_tool_current`, `_tool_plan` |
| judge the probing | `sensor.makera_z1p_height_map_range` (attributes `grid`, `noise_mm`, `step_mm`, `noisy`) |
| check a file's moves before starting it | `makera_companion.check_job` (`name`, `leveling`, optional `overlap`); the picture is `image.makera_z1p_motion_check` |
| record a board or clear earlier cuts | `makera_companion.set_board` (`name`, optional `width`, `height`, `x`, `y`, `clear`, `material`, `thickness`, `copper`) |
| photograph the whole board and see its heights | `makera_companion.scan_board` (moves the bed in Y with the head up; checks the machine before every move); the picture is `image.makera_z1p_board_record` |
| move over the work without hitting anything | `makera_companion.safe_move_to`, then `safe_lower` for a touch-off |
| accept a manual tool change | `makera_companion.confirm_tool_change` while in Tool. With operator checks on, wait for inspection and a separate acceptance. With checks off, the first call accepts the change. |
| stop | `button.makera_z1p_stop`, or `button.makera_z1p_estop` in an emergency |

The same services work from an automation, a script or the REST API. The limits stay the same
for an agent: the services need the *Manual control* option, start only while the machine is
idle, and someone still has to fit the probe and every tool. An uploaded file is a program
that moves the machine, so let an agent start jobs only when you would start that file
yourself, and keep *Manual control* off if an agent should only watch.

## How I use it

My jobs are mostly PCBs (FR4 and Rogers) and test coupons. This is vibe CNCing in practice:
I describe the board, the agent does the paperwork and watches the job, and I do what needs
hands:

1. **Design to G-code.** The board comes from KiCad, through a script that writes checked
   isolation, drill and outline files, then Makera Studio's CAM; test coupons are G-code
   written by a small Python generator. Either way the file carries its tool list, so Home
   Assistant can name each tool.
2. **Upload and start.** The agent uploads the file with `upload_file`, checks the cutting
   area it gets back against the stock, and requests `start_job` with leveling.
3. **Probe.** I inspect T0 before a silent start or at the machine's probe prompt. After
   probing, the height map goes into the job's Telegram message. With the *height-map gate*
   on, a noisy map or a step (dust or a burr under the probe) pauses the job before the
   first cut; I clean the board and start again.
4. **Tools.** At each tool prompt Telegram names the bit to fit. I check it in person
   and complete the HA inspection prompt if enabled before accepting the change.
5. **Cut.** One Telegram message per job follows it: state, progress, the job view photo,
   and Pause / Stop / Emergency stop buttons.
6. **End.** The job closes as soon as the file ends; the message becomes the summary and is
   replaced by the camera timelapse, whose frames carry the monitor and the height map.

The Telegram side is a set of Home Assistant automations on top of the entities and the
`event.makera_z1p_job` events; [`examples/automations.yaml`](examples/automations.yaml) has
simpler ones to start from.

## Automations

[`examples/automations.yaml`](examples/automations.yaml) has ready-to-edit automations: phone
notifications for job start, tool change (with the tool's name when known), end and alarm; the
timelapse and the height map to Telegram. [`examples/dashboard.yaml`](examples/dashboard.yaml)
is a dashboard card.

## Troubleshooting

- **No machine found:** Home Assistant must receive UDP broadcasts on port 3333 from the
  machine. In Docker, use host networking. Different VLANs or Wi-Fi client isolation block it.
- **Controls unavailable:** they need the machine online (a broadcast within the last minute)
  and, for pause/resume/stop, a running or paused job. The emergency stop stays available.
- **"The machine reports … now, not …. Nothing was sent":** the live status did not agree with
  the last broadcast (the state changed a moment ago). Look at the machine and try again.
- **Timelapse missing:** ffmpeg must be available to Home Assistant (it is on Home Assistant OS),
  and `/media` must be in `allowlist_external_dirs` to send files to Telegram.
- Debug log: add `custom_components.makera_companion: debug` under `logger:`.

## Development

[docs/PROTOCOL.md](docs/PROTOCOL.md) has the protocol notes and what was observed on a real machine.

```sh
python3 -m unittest discover -s tests          # protocol and job logic, standard library only
uv run --python 3.13 --with pytest-homeassistant-custom-component --with PyTurboJPEG \
    --no-project pytest -q tests/ha            # the integration against HA's test harness
```

`tools/watch.py` prints the state changes and job events the integration would fire (passive).
`tools/status_probe.py --yes` sends one read-only `?` and refuses unless the machine is idle.

## License

MIT, see [LICENSE](LICENSE).
