# Makera Z1 / Z1 Pro network protocol notes

What this integration relies on, from the public MakeraZ1Firmware source and tests on a Z1 Pro
(December 2026). Not official documentation; firmware updates may change any of it.

## Broadcast (UDP 3333)

The machine broadcasts `name,ip,port,flag,state` about twice every 0.5 s, for example
`Makera_Z1P_000001,192.0.2.10,2222,0,Run`. States seen: Idle, Run, Tool, Alarm, Pause, Wait;
the firmware can also report Hold, Home and Sleep. The flag stayed `0` whether or not a client
was connected. Several listeners can share the port (`SO_REUSEADDR`).

## Control port (TCP 2222)

The Wi-Fi module passes the mainboard's frames through unchanged:

```
86 68 | length (2 bytes, big-endian) = 1 + len(data) + 2 | type | data | CRC16-CCITT(length..data, init 0) | 55 AA
```

| Type | Direction | Meaning |
|---|---|---|
| `A1` | to machine | single-byte control; `?` = status query; `0x18` (Ctrl-X) = emergency halt (Alarm, halt reason 1 'manual'; Makera Studio's Stop), cleared with `$X` or `M999`; `!`, `~` hold / resume: not used |
| `A2` | to machine | one console line (G-code or shell command) |
| `81` | from machine | status line `<State\|MPos\|WPos\|F\|S\|T\|P\|H\|O\|...>` |
| `82` | from machine | `diagnose` reply (switch states) |
| `83` / `84` | from machine | `ls -s` lines (`name size yyyymmddhhmmss`) / end of listing |
| `90` | from machine | console text |
| `B0`–`B6` | both | file transfer, below |

Useful fields of the status line: `T:tool,offset,target_tool`, `P:lines,percent,elapsed` while
a file plays (`lines` is the line of the file being executed, counted from 1 with empty lines
included, which is what the integration's monitor follows), `H:halt_reason`, `O:` the spread of
the auto-leveling grid. A single byte `0x18` (Ctrl-X, frame type `A1`) halts the machine at once
(Alarm, halt reason 1, "manual"); `$X` clears that.

For board history, the meaning of `P` depends on when it is read. In the Z1 firmware
(`Player.cpp`, `abort_command` and `on_get_public_data`), a running poll can report the
current feed block or the last such block. The percentage counts bytes read ahead. An
`abort` waits for queued blocks to drain, snapshots the line count, closes playback and
exposes that snapshot for three progress reads. HA sends `abort` first. For a guarded
playback it checks `progress` for "Not currently playing" before using the next `?` reply.
At a manual tool wait the same reads already precede ending the wait. A unique matching
tool prompt can locate the stop even without `P`. A live poll alone cannot release any
part of a reserved path.

Console lines used by the integration (all from a fixed list):

| Line | Effect |
|---|---|
| `diagnose`, `progress`, `M375.1`, `ls -s /sd/gcodes` | read only: switch states, playing file, leveling grid, file list |
| `suspend` / `resume` / `abort` | pause (waits for queued moves, then Pause) / continue (drives back to the saved position) / end the job |
| `M3 S<rpm>`, `M5`, `G4 S<n>` | spindle on / off, dwell |
| `M821/M822`, `M811 S/M812`, `M801 S/M802`, `M851 S/M852` | work light, spindle fan, control-box fan, external output |
| `M331/M332` (`.1`, `.2`) | external output follows the spindle ("vacuum mode"), auto air, auto bed clean |
| `$J <axis><mm> F<scale>`, `$H`, `M496.1`, `play /sd/gcodes/<file>` | jog, home, park, start a file (manual option only) |

Observations:
- The firmware applies an M-code a moment after it arrives; a `diagnose` sent at once may still
  show the old state.
- A `suspend` near the end of a short file can end in Idle instead of Pause, though the
  machine prints "Suspended". The integration keeps the job open for 30 min in that case.
- `cat <file>` answers "File not found" on this firmware, so file headers cannot be read that way.
- The control-box fan is kept at least at `cooldown_power_init + (T − threshold) × step`
  (`temperatureswitch.power`), so lower settings are raised again.
- The built-in camera is a WebSocket at `ws://<machine>:82/ws_video`; after the text message
  `start_stream` it sends JPEG frames. It may serve one viewer at a time.

## File transfer (download)

As Makera Studio does it:

1. `B0` with `download <path>` → the machine answers `B1` with 32 hex characters (an MD5; on
   the tested firmware it did not match the file, so check the size and content instead).
2. Empty `B2` → `B2` with the packet count (4 bytes, big-endian) and packet size (2 bytes).
3. `B3` with a sequence number (4 bytes, from 1) → `B3` with that number and the data. Repeat.
4. Empty `B4` at the end. `B5` cancels, `B6` asks to resend the last request.

The machine records every job as MJPEG AVI segments of 5 minutes, 300 frames each (1 frame
per second), in `/sd/videos/<file>-<yyyymmdd_hhmmss>.avi`. Over Wi-Fi a download ran at about
75 kB/s.

G-code files are read the same way (`download /sd/gcodes/<file>`). The Wi-Fi module holds the SD
card and streams the playing file to the controller, so the integration downloads a file only
while the machine waits at a tool prompt and cancels (`B5`) as soon as it moves on.
