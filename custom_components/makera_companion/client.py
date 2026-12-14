"""Short TCP sessions to the machine's control port (2222) for status reads and the user's
controls. Every byte sent comes from this module's fixed tables: there is no function that
takes free text. Numbers (fan power, spindle speed) are range-checked integers.

Commands, from the MakeraZ1Firmware source (a9918d9) and checked on a Z1 Pro:
  status       CTRL_SINGLE '?'                       read
  emergency    CTRL_SINGLE 0x18 (Ctrl-X)             halt at once: the job is dropped, state Alarm
                                                     (halt reason 'manual'); Makera Studio's Stop
  diagnose     console 'diagnose'                    read (switch states)
  suspend      console 'suspend'                     waits for queued moves, then Pause
  resume       console 'resume'                      drives back to the saved XYZ at F1000, continues
  abort        console 'abort'                       ends the job, firmware sends M5 itself
  M5 / M3 S..  spindle off / on                      used around suspend and resume, since the
                                                     machine's after_suspend / before_resume
                                                     G-code is empty (checked 2026-12-12)
  G4 S<n>      dwell n seconds                       spindle spin-up before resume
  M821/M822    work light on/off
  M811 S/M812  spindle fan, M801 S/M802 control-box fan, M851 S/M852 external output (0-100 %)
  M331/M332    external output follows the spindle, .1 auto air blow, .2 auto bed clean
Manual control (advanced option, only while no job runs):
  $J <axis><mm> F<scale>  jog relative to the current position, scale = share of max rate
  $H           home        M496.1       park at the clearance position
  $X           unlock: clear the Alarm (halt) state, no motion; only for halt reasons that
               need no reset or power cycle (codes below 21)
  play /sd/gcodes/<file>  start a file      ls -s <dir>  list /sd/gcodes or /sd/videos (read)
Job details (with controls, read only): 'progress' gives the playing file and one '?' at a tool
change gives the wanted tool. The monitor reads the job's G-code (tool list, toolpath) with the
file transfer below, 'download /sd/gcodes/<file>', only while the machine waits at a tool prompt.
Z1 timelapse (option, read only, after a job): the Wi-Fi module's file transfer, as Makera Studio
does it: B0 'download /sd/videos/<file>' -> B1 MD5, B2 view -> B2 packet count and size, then B3
seq (from 1) -> B3 seq + data, ..., B4 end; B5 cancels, B6 asks to resend.
"""
import asyncio
import hashlib
import re
import time

from .protocol import (CONTROL_PORT, HEADER, FOOTER, PTYPE_STATUS_RES, FrameReader, crc16_ccitt,
                       parse_progress, parse_status)

PTYPE_CTRL_SINGLE = 0xA1
PTYPE_CTRL_MULTI = 0xA2
PTYPE_DIAG_RES = 0x82
PTYPE_LIST = 0x83         # 'ls' output lines
PTYPE_LIST_END = 0x84     # 'Load directory finished.'
CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 2.0
MAX_RPM = 13000
MIN_RPM = 1000
SPINUP_S = 4


def _frame(ptype, data: bytes) -> bytes:
    body = (len(data) + 3).to_bytes(2, "big") + bytes([ptype]) + data
    return HEADER + body + crc16_ccitt(body).to_bytes(2, "big") + FOOTER


STATUS = _frame(PTYPE_CTRL_SINGLE, b"?")
ESTOP = _frame(PTYPE_CTRL_SINGLE, b"\x18")     # Ctrl-X: emergency halt (Studio's Stop)
DIAGNOSE = _frame(PTYPE_CTRL_MULTI, b"diagnose")

# Fixed console lines. Keys are what the integration may ask for; values are exact bytes.
_LINES = {
    "suspend": b"suspend", "resume": b"resume", "abort": b"abort", "spindle_off": b"M5",
    "light_on": b"M821", "light_off": b"M822",
    "spindle_fan_off": b"M812", "control_box_fan_off": b"M802", "external_output_off": b"M852",
    "collector_auto_on": b"M331", "collector_auto_off": b"M332",
    "auto_air_on": b"M331.1", "auto_air_off": b"M332.1",
    "auto_bed_clean_on": b"M331.2", "auto_bed_clean_off": b"M332.2",
    # Manual control (advanced option): only sent when no job is running.
    "home": b"$H",            # homing cycle (G28 / G28.2)
    "park": b"M496.1",        # raise Z to clearance, then go to the clearance XY position
    "unlock": b"$X",          # clear the halt (Alarm) state; nothing moves
    # Job details (read only): the playing file, then its header via cat_frame().
    "progress": b"progress",
    "grid": b"M375.1",        # print the auto-leveling grid in memory (read only)
}
_POWER = {"spindle_fan_on": "M811", "control_box_fan_on": "M801", "external_output_on": "M851"}
COMMANDS = {k: _frame(PTYPE_CTRL_MULTI, v) for k, v in _LINES.items()}


def power_frame(action: str, percent: int) -> bytes:
    """M811/M801/M851 with S in 5..100 (whole numbers)."""
    if action not in _POWER or not isinstance(percent, int) or not 5 <= percent <= 100:
        raise ValueError(f"bad power command {action} {percent!r}")
    return _frame(PTYPE_CTRL_MULTI, f"{_POWER[action]} S{percent}".encode())


def spindle_on_frame(rpm: int) -> bytes:
    if not isinstance(rpm, int) or not MIN_RPM <= rpm <= MAX_RPM:
        raise ValueError(f"bad spindle speed {rpm!r}")
    return _frame(PTYPE_CTRL_MULTI, f"M3 S{rpm}".encode())


DWELL = _frame(PTYPE_CTRL_MULTI, f"G4 S{SPINUP_S}".encode())

# Manual jog: '$J <axis><mm> F<share of the axis' max rate>' moves relative to the current position.
JOG_AXES = ("X", "Y", "Z")
JOG_STEPS = ("0.1", "1", "10")                       # mm
JOG_SPEEDS = {"slow": "0.1", "medium": "0.3", "fast": "0.6"}
GCODES_DIR = "/sd/gcodes"
VIDEOS_DIR = "/sd/videos"
# A file the firmware's 'play' can take as one parameter: no spaces, no path, no '..'.
SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.()\-]{0,150}")


def jog_frame(axis: str, sign: int, step: str, speed: str) -> bytes:
    if axis not in JOG_AXES or sign not in (1, -1) or step not in JOG_STEPS or speed not in JOG_SPEEDS:
        raise ValueError(f"bad jog {axis!r} {sign!r} {step!r} {speed!r}")
    return _frame(PTYPE_CTRL_MULTI, f"$J {axis}{'-' if sign < 0 else ''}{step} F{JOG_SPEEDS[speed]}".encode())


PTYPE_TEXT = 0x90
HEAD_LINES = 80


def cat_frame(path: str, lines: int = HEAD_LINES) -> bytes:
    """'cat /sd/gcodes/<file> <n>': the first n lines of a G-code file (read only)."""
    folder, _, name = (path or "").rpartition("/")
    if folder != GCODES_DIR or not safe_name(name) or not isinstance(lines, int) or not 1 <= lines <= 200:
        raise ValueError(f"bad cat {path!r} {lines!r}")
    return _frame(PTYPE_CTRL_MULTI, f"cat {path} {lines}".encode())


def safe_name(name) -> bool:
    return isinstance(name, str) and SAFE_NAME.fullmatch(name) is not None and ".." not in name


def play_frame(name: str) -> bytes:
    if not safe_name(name):
        raise ValueError(f"bad file name {name!r}")
    return _frame(PTYPE_CTRL_MULTI, f"play {GCODES_DIR}/{name}".encode())


FILE_START, FILE_MD5, FILE_VIEW, FILE_DATA, FILE_END, FILE_CAN, FILE_RETRY = range(0xB0, 0xB7)
XFER_TIMEOUT = 5.0
XFER_RETRIES = 5


def download_frame(name: str) -> bytes:
    """Only a file in /sd/videos, by a name from the machine's own listing."""
    if not safe_name(name) or not name.endswith(".avi"):
        raise ValueError(f"bad video name {name!r}")
    return _frame(FILE_START, f"download {VIDEOS_DIR}/{name}".encode())


def gcode_download_frame(name: str) -> bytes:
    """Only a G-code file in /sd/gcodes (the monitor's toolpath), by a safe name."""
    if not safe_name(name) or not name.lower().endswith(UPLOAD_SUFFIXES):
        raise ValueError(f"bad G-code name {name!r}")
    return _frame(FILE_START, f"download {GCODES_DIR}/{name}".encode())


UPLOAD_BLOCK = 8192
UPLOAD_IDLE_S = 9.0          # Studio aborts after 9 s without a request from the machine
UPLOAD_MAX = 8 * 1024 * 1024
UPLOAD_SUFFIXES = (".cnc", ".nc", ".gcode")


def upload_frame(name: str) -> bytes:
    """B0 'upload /sd/gcodes/<name>' (Studio: no quotes, no LF). Plain safe names only, so the
    character escaping Studio applies (space ? * ! ~ -> 01..05) is never needed."""
    if not safe_name(name) or not name.lower().endswith(UPLOAD_SUFFIXES):
        raise ValueError(f"bad upload name {name!r}")
    return _frame(FILE_START, f"upload {GCODES_DIR}/{name}".encode())


_N3, _N4 = r"-?\d{1,4}\.\d{3}", r"-?\d{1,4}\.\d{4}"
# Every console line this integration may send, as an exact format (built by jobplan / motion).
CONSOLE_ALLOWED = [re.compile(p) for p in (
    r"buffer M495 [A-Z0-9.\-]+\n",                       # Z probe + leveling (jobplan.m495_line)
    rf"G10L20P0 X{_N4} Y{_N4}",                          # work origin (jobplan.origin_line)
    r"M490\.2",                                          # manual tool change confirmed
    rf"G53 G0 Z{_N3}",                                   # to the top (motion.top_line, machine_z_line)
    rf"G53 G0 Y{_N3}",                                   # the bed under the camera (motion.bed_y_line)
    rf"G90 G54 G0 X{_N4} Y{_N4}",                        # X/Y at the top (motion.xy_line)
    rf"G90 G54 G0 Z{_N4}",                               # down over the board (motion.z_rapid_line)
    rf"G90 G54 G1 Z{_N4} F\d{{1,3}}",                    # slow lowering (motion.z_feed_line)
)]


def console_frame(line: str) -> bytes:
    """A2 console line: only the formats in CONSOLE_ALLOWED."""
    if not any(p.fullmatch(line) for p in CONSOLE_ALLOWED):
        raise ValueError(f"console line not allowed: {line!r}")
    return _frame(PTYPE_CTRL_MULTI, line.encode("ascii"))


CONFIRM_TOOL = console_frame("M490.2")      # manual tool changer only: on an ATC it releases the tool


def seq_frame(seq: int) -> bytes:
    return _frame(FILE_DATA, seq.to_bytes(4, "big"))


class TransferError(Exception):
    pass


class Md5Mismatch(TransferError):
    def __init__(self, name, expected, got, size):
        super().__init__(f"MD5 mismatch for {name}: machine {expected}, received {got} ({size} bytes)")
        self.expected, self.got, self.size = expected, got, size


_LS = {d: _frame(PTYPE_CTRL_MULTI, f"ls -s {d}".encode()) for d in (GCODES_DIR, VIDEOS_DIR)}


def parse_listing(text: str):
    """'name size yyyymmddhhmmss' lines (folders end with '/') -> [(name, size, stamp)], files only."""
    out = []
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) != 3 or parts[0].endswith("/") or parts[0].startswith("."):
            continue
        try:
            out.append((parts[0], int(parts[1]), parts[2]))
        except ValueError:
            continue
    return out


def parse_diagnose(text: str):
    """'{S:..|V:state,value|F:state,value|G:light,beep,extendin,ext_state,ext_value|...}'"""
    text = text.strip()
    if not (text.startswith("{") and text.endswith("}")) or len(text) > 600:
        return None
    out = {}
    for field in text[1:-1].split("|"):
        key, _, val = field.partition(":")
        try:
            v = [int(float(x)) for x in val.split(",") if x.strip() != ""]
        except ValueError:
            continue
        if key == "V" and len(v) >= 2:
            out["control_box_fan"] = (bool(v[0]), v[1])
        elif key == "F" and len(v) >= 2:
            out["spindle_fan"] = (bool(v[0]), v[1])
        elif key == "G" and v:
            out["work_light"] = bool(v[0])
            if len(v) >= 5:
                out["external_output"] = (bool(v[3]), v[4])
    return out


class Session:
    """One short connection. Use: async with Session(ip, allowed) as s: ..."""

    def __init__(self, ip, allowed):
        self.ip, self.allowed = ip, allowed
        self.reader = self.writer = None
        self.frames = FrameReader()
        self._pending = []

    async def __aenter__(self):
        if not self.allowed():
            raise PermissionError("controls not allowed now")
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.ip, CONTROL_PORT), CONNECT_TIMEOUT)
        return self

    async def __aexit__(self, *exc):
        self.writer.close()
        try:
            await asyncio.wait_for(self.writer.wait_closed(), 2)
        except Exception:  # noqa: BLE001
            pass

    async def _send(self, frame):
        if not self.allowed():
            raise PermissionError("controls not allowed now")
        self.writer.write(frame)
        await self.writer.drain()

    async def _collect(self, want_type, timeout=READ_TIMEOUT):
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            try:
                chunk = await asyncio.wait_for(self.reader.read(2048), left)
            except asyncio.TimeoutError:
                return None
            if not chunk:
                return None
            for ptype, data in self.frames.feed(chunk):
                if ptype == want_type:
                    return data.decode("ascii", "replace")
        return None

    async def status(self):
        await self._send(STATUS)
        text = await self._collect(PTYPE_STATUS_RES)
        for line in (text or "").splitlines():
            parsed = parse_status(line)
            if parsed:
                return parsed
        return None

    async def diagnose(self):
        await self._send(DIAGNOSE)
        text = await self._collect(PTYPE_DIAG_RES)
        return parse_diagnose(text) if text else None

    async def command(self, name):
        await self._send(COMMANDS[name])
        await asyncio.sleep(0.2)

    async def power(self, action, percent):
        await self._send(power_frame(action, percent))
        await asyncio.sleep(0.2)

    async def spindle_on(self, rpm):
        await self._send(spindle_on_frame(rpm))
        await asyncio.sleep(0.2)

    async def jog(self, axis, sign, step, speed):
        await self._send(jog_frame(axis, sign, step, speed))
        await asyncio.sleep(0.2)

    async def play(self, name):
        await self._send(play_frame(name))
        await asyncio.sleep(0.5)

    async def listing(self, directory):
        """Files in GCODES_DIR or VIDEOS_DIR (read only)."""
        await self._send(_LS[directory])
        text, deadline = [], time.monotonic() + 10
        while (left := deadline - time.monotonic()) > 0:
            try:
                chunk = await asyncio.wait_for(self.reader.read(8192), left)
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            done = False
            for ptype, data in self.frames.feed(chunk):
                if ptype == PTYPE_LIST:
                    text.append(data.decode("utf-8", "replace"))
                elif ptype == PTYPE_LIST_END:
                    done = True
            if done:
                return parse_listing("\n".join(text))
        raise asyncio.TimeoutError("no end of the file listing")

    async def _next(self, types, timeout=XFER_TIMEOUT):
        """Next frame of one of `types` (other frames, e.g. status pushes, are skipped)."""
        deadline = time.monotonic() + timeout
        while True:
            if self._pending:
                t, d = self._pending.pop(0)
                if t in types:
                    return t, d
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                chunk = await asyncio.wait_for(self.reader.read(65536), left)
            except asyncio.TimeoutError:
                return None
            if not chunk:
                raise TransferError("connection closed")
            self._pending.extend(self.frames.feed(chunk))

    async def download(self, name, out, keep_going=lambda: True, start=None):
        """Copy /sd/videos/<name> into the binary file object `out`. Returns the byte count.
        `keep_going()` is checked between blocks; when it turns false the transfer is cancelled."""
        self.frames.max_len = 0xFFFF
        self._pending = []
        await self._send(start or download_frame(name))
        got = await self._next({FILE_MD5, FILE_CAN})
        if not got or got[0] != FILE_MD5 or len(got[1]) != 32:
            raise TransferError(f"no MD5 for {name}")
        md5 = got[1].decode("ascii", "replace").lower()
        await self._send(_frame(FILE_VIEW, b""))
        got = await self._next({FILE_VIEW, FILE_CAN})
        if not got or got[0] != FILE_VIEW or len(got[1]) < 6:
            raise TransferError(f"no file view for {name}")
        count = int.from_bytes(got[1][0:4], "big")
        h, size, seq, tries = hashlib.md5(), 0, 1, 0
        while seq <= count:
            if not keep_going():
                await self._send(_frame(FILE_CAN, b""))
                raise TransferError("cancelled")
            await self._send(seq_frame(seq))
            got = await self._next({FILE_DATA, FILE_RETRY, FILE_CAN})
            if got and got[0] == FILE_DATA and int.from_bytes(got[1][:4], "big") == seq:
                data = got[1][4:]
                out.write(data)
                h.update(data)
                size += len(data)
                seq, tries = seq + 1, 0
                continue
            if got and got[0] == FILE_CAN:
                raise TransferError(f"machine cancelled {name}")
            tries += 1
            if tries > XFER_RETRIES:
                await self._send(_frame(FILE_CAN, b""))
                raise TransferError(f"no block {seq}/{count} of {name}")
        await self._send(_frame(FILE_END, b""))
        if h.hexdigest() != md5:
            raise Md5Mismatch(name, md5, h.hexdigest(), size)
        return size

    async def download_gcode(self, name, out, keep_going=lambda: True):
        """Copy /sd/gcodes/<name> (the monitor; only while the machine is Idle or in Tool)."""
        return await self.download(name, out, keep_going, start=gcode_download_frame(name))

    async def upload(self, name, data: bytes, keep_going=lambda: True, progress=lambda done, total: None):
        """Write `data` to /sd/gcodes/<name> with the Wi-Fi module's transfer, as Makera Studio
        does for an uncompressed file: B0 upload, B1 MD5 (hex, lowercase), then the machine asks
        (B2 -> view, B3 k -> block k) until it sends B4. Returns the number of blocks."""
        if not data or len(data) > UPLOAD_MAX:
            raise TransferError("file empty or too large")
        blocks = [data[i:i + UPLOAD_BLOCK] for i in range(0, len(data), UPLOAD_BLOCK)]
        count = len(blocks)
        view = count.to_bytes(4, "big") + UPLOAD_BLOCK.to_bytes(2, "big")
        self.frames.max_len = 0xFFFF
        self._pending = []
        sent = [upload_frame(name), _frame(FILE_MD5, hashlib.md5(data).hexdigest().encode())]
        for f in sent:
            await self._send(f)
        last, past_end, served = sent[-1], 0, set()
        while True:
            if not keep_going():
                await self._send(_frame(FILE_CAN, b""))
                raise TransferError("cancelled")
            got = await self._next({FILE_VIEW, FILE_DATA, FILE_END, FILE_CAN, FILE_RETRY}, UPLOAD_IDLE_S)
            if got is None:
                await self._send(_frame(FILE_CAN, b""))
                raise TransferError(f"no request from the machine for {UPLOAD_IDLE_S:.0f} s")
            ptype, body = got
            if ptype == FILE_END:
                if len(served) < count:
                    raise TransferError(f"machine ended after {len(served)}/{count} blocks")
                return count
            if ptype == FILE_CAN:
                raise TransferError("machine cancelled the upload")
            if ptype == FILE_RETRY:
                await self._send(last)
                continue
            if ptype == FILE_VIEW:
                last = _frame(FILE_VIEW, view)
            else:                                     # FILE_DATA: the machine asks for block k
                if len(body) < 4:
                    continue
                k = int.from_bytes(body[:4], "big")
                if k < 1:
                    continue
                if k > count:
                    past_end += 1
                    if past_end > 3:
                        await self._send(_frame(FILE_CAN, b""))
                        raise TransferError("machine kept asking past the last block")
                    await self._send(_frame(FILE_END, b""))
                    continue
                last = _frame(FILE_DATA, k.to_bytes(4, "big") + blocks[k - 1])
                served.add(k)
                progress(len(served), count)
            await self._send(last)

    async def console(self, line: str):
        await self._send(console_frame(line))
        await asyncio.sleep(0.2)

    async def text(self, frame, quiet=0.6, timeout=4.0):
        """Send a console line and collect the 0x90 text it prints until the reply goes quiet."""
        self.frames.max_len = 4096
        await self._send(frame)
        out, deadline = [], time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            try:
                chunk = await asyncio.wait_for(self.reader.read(8192), min(left, quiet if out else left))
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            out += [d.decode("utf-8", "replace") for t, d in self.frames.feed(chunk) if t == PTYPE_TEXT]
        return "".join(out)

    @staticmethod
    def grid_frame():
        return COMMANDS["grid"]

    async def playing_file(self):
        return parse_progress(await self.text(COMMANDS["progress"], quiet=0.4, timeout=3.0))

    async def not_playing(self):
        """True only if the firmware answers 'Not currently playing' (the file is closed)."""
        return "Not currently playing" in await self.text(COMMANDS["progress"], quiet=0.4, timeout=3.0)

    async def head(self, path, lines=HEAD_LINES):
        return await self.text(cat_frame(path, lines))

    async def dwell(self):
        await self._send(DWELL)

    async def wait_state(self, states, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = await self.status()
            if st and st["state"] in states:
                return st
            await asyncio.sleep(0.5)
        return None
