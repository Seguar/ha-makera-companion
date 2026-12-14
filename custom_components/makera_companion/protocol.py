"""Makera Z1 / Z1 Pro wire formats, read from MakeraZ1Firmware (a9918d9, 2026-11-18), and the
Carvera Air's (experimental), read from MakeraInc/CarveraFirmware (6aeb500, 2026-11-18).

Nothing in this module can build a frame other than the status query. There is deliberately
no function that frames arbitrary text: CTRL_MULTI (0xA2) runs any console line, and
CTRL_SINGLE with 0x18 / '!' / '~' halts, holds or resumes a job.
"""
import math
import re
from dataclasses import dataclass

# --- UDP discovery broadcast (port 3333) -------------------------------------------------
# Z1:          "name,ip,port,flag,state"   name Makera_Z1P_xxxxxx / Makera_Z1_xxxxxx
# Carvera Air: "name,ip,port,busy"         name CARVERA_AIR_xxxxx; busy = 1 while any TCP client
#              is connected (WifiProvider::on_second_tick). No machine state: it comes from '?'.

UDP_PORT = 3333
CONTROL_PORT = 2222
BEACON_STATES = {"Idle", "Run", "Tool", "Alarm", "Hold", "Pause", "Home", "Wait", "Sleep"}
MAX_BEACON = 128
AIR_PREFIX = "CARVERA_AIR_"
Z1_PREFIX = "Makera_"


def family(name: str) -> str:
    """'air' for a Carvera Air, else 'z1'."""
    return "air" if (name or "").startswith(AIR_PREFIX) else "z1"


def known_name(name: str) -> bool:
    return bool(name) and len(name) <= 64 and (name.startswith(Z1_PREFIX) or name.startswith(AIR_PREFIX))


@dataclass(frozen=True)
class Beacon:
    name: str
    ip: str
    port: int
    flag: str
    state: str          # None for a Carvera Air (its beacon has no state)


def parse_beacon(payload: bytes):
    """Return a Beacon or None for anything that is not a well-formed Makera beacon."""
    if len(payload) > MAX_BEACON:
        return None
    try:
        text = payload.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    parts = [p.strip() for p in text.split(",")]
    if len(parts) == 5 and parts[0].startswith(Z1_PREFIX):
        name, ip, port, flag, state = parts
    elif len(parts) == 4 and parts[0].startswith(AIR_PREFIX) and parts[3] in ("0", "1"):
        (name, ip, port, flag), state = parts, None
    else:
        return None
    if not (port.isdigit() and len(port) <= 5 and 0 < int(port) < 65536):
        return None
    octets = ip.split(".")
    if len(octets) != 4 or not all(o.isdigit() and len(o) <= 3 and int(o) < 256 for o in octets):
        return None
    if (state is not None and state not in BEACON_STATES) or len(name) > 64:
        return None
    return Beacon(name, ip, int(port), flag, state)


# --- Framed packets (TCP 2222, hypothesis: the Wi-Fi module passes the UART frames) -------
# 86 68 | len(2, BE) = 1 (type) + data + 2 (crc) | type | data | CRC16-CCITT(len..data) | 55 AA

HEADER = b"\x86\x68"
FOOTER = b"\x55\xaa"
PTYPE_STATUS_RES = 0x81
PTYPE_NORMAL_INFO = 0x90


def crc16_ccitt(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def _frame(ptype: int, data: bytes) -> bytes:
    body = (len(data) + 3).to_bytes(2, "big") + bytes([ptype]) + data
    return HEADER + body + crc16_ccitt(body).to_bytes(2, "big") + FOOTER


# The one and only frame this package can send: CTRL_SINGLE (0xA1) with '?'.
STATUS_QUERY = _frame(0xA1, b"?")
assert STATUS_QUERY == bytes.fromhex("86 68 00 04 a1 3f 35 33 55 aa")
del _frame
# Carvera Air on older or community firmware: plain Smoothie text, '?' is the realtime status
# query and the reply is one '<...>' line. The framed firmware skips bytes until a frame header
# (WifiProvider::receive_wifi_data), so a lone '?' is safe to try first.
STATUS_QUERY_PLAIN = b"?"


class FrameReader:
    """Incremental decoder for frames coming back from the machine."""

    def __init__(self, max_len=600):
        self.buf = bytearray()
        self.bad = 0
        self.max_len = max_len      # file transfers raise this for their 8 kB data frames

    def feed(self, chunk: bytes):
        self.buf += chunk
        out = []
        while True:
            start = self.buf.find(HEADER)
            if start < 0:
                del self.buf[:-1]
                return out
            del self.buf[:start]
            if len(self.buf) < 4:
                return out
            n = int.from_bytes(self.buf[2:4], "big")
            if n < 3 or n > self.max_len:
                self.bad += 1
                del self.buf[:2]
                continue
            total = 2 + 2 + n + 2   # header + len + (type,data,crc) + footer
            if len(self.buf) < total:
                return out
            frame = bytes(self.buf[:total])
            body, crc, tail = frame[2:2 + 2 + n - 2], frame[2 + n:4 + n], frame[4 + n:]
            if tail != FOOTER or int.from_bytes(crc, "big") != crc16_ccitt(body):
                self.bad += 1
                del self.buf[:2]
                continue
            del self.buf[:total]
            out.append((body[2], body[3:]))


# --- Status line: <State|MPos:..|WPos:..|F:..|S:..|T:..|W:..|P:..|O:..|H:..|C:..> -------

HALT_REASONS = {
    1: "manual", 2: "home fail", 3: "probe fail", 4: "calibrate fail", 5: "ATC home fail",
    6: "ATC tool invalid", 7: "ATC no tool", 8: "ATC has tool", 9: "spindle overheated",
    10: "soft limit", 11: "cover open", 12: "probe invalid", 13: "E-stop",
    14: "power overheated", 15: "not homed", 21: "hard limit", 22: "motor error X",
    23: "motor error Y", 24: "motor error Z", 25: "spindle stall", 26: "SD error",
    41: "spindle alarm (power cycle)",
}


def _floats(v):
    out = []
    for x in v.split(",")[:16]:
        try:
            f = float(x.strip()[:24])
            out.append(f if math.isfinite(f) else None)
        except ValueError:
            out.append(None)
    return out


def _int(x):
    return None if x is None else int(x)


MAX_STATUS = 600
CARVERA_MODELS = (1, 2)      # C: model 1 Carvera, 2 Carvera Air (3 Z1, 4 Z1 Pro)
INCH = 25.4


def parse_status(line: str):
    """Parse one status line into a flat dict of HA values. Returns None if not a status line."""
    line = line.strip()
    if len(line) > MAX_STATUS or not (line.startswith("<") and line.endswith(">")):
        return None
    fields = line[1:-1].split("|")
    if fields[0] not in BEACON_STATES:
        return None
    out = {"state": fields[0]}
    inch = False
    model = None
    for f in fields[1:]:
        key, _, val = f.partition(":")
        if key == "C":
            v = _floats(val)
            inch = len(v) >= 3 and v[2] == 1.0       # C: model, functions, inch_mode, absolute_mode
            if len(v) >= 4 and v[2] in (0.0, 1.0) and v[3] in (0.0, 1.0):
                out["inch_mode"], out["absolute_mode"] = v[2] == 1.0, v[3] == 1.0
            if len(v) >= 2 and all(x is not None and x.is_integer() for x in v[:2]):
                out["model"], out["functions"] = int(v[0]), int(v[1])   # functions bit 2 = ATC
                model = out["model"]
    for f in fields[1:]:
        key, _, val = f.partition(":")
        v = _floats(val)
        if key == "WPos" and len(v) >= 3:
            out["wpos_x"], out["wpos_y"], out["wpos_z"] = v[:3]
        elif key == "MPos" and len(v) >= 3:
            out["mpos"] = v[:3]
        elif key == "F" and len(v) >= 3:
            out["feed"], out["feed_requested"], out["feed_override"] = v[:3]
        elif key == "S" and len(v) >= 4 and model in CARVERA_MODELS:
            # Carvera / Air 6aeb500: 4 fixed, [spindle temp], power temp (0.0 = no reading), then
            # 0,0,extout. v1.0.3 (5295446): 4 fixed, [spindle temp], [power temp], no flags.
            out["spindle_rpm"], out["spindle_target"], out["spindle_override"] = v[:3]
            out["vacuum_mode"] = v[3]
            if len(v) >= 8:
                temps = v[4:len(v) - 3]
                spindle, power = (temps[0], temps[1]) if len(temps) == 2 else (None, temps[0] if temps else None)
            else:
                temps = v[4:6]
                spindle, power = (temps + [None, None])[:2]       # one reading: the spindle's
            if spindle is not None:
                out["spindle_temp"] = spindle
            if power:
                out["power_temp"] = power
        elif key == "S" and len(v) >= 4:
            out["spindle_rpm"], out["spindle_target"], out["spindle_override"] = v[:3]
            out["vacuum_mode"] = v[3]
            # 4 fixed, then 0-2 temperatures (spindle, power), then 4 mode flags
            temps = v[4:len(v) - 4] if len(v) >= 8 else []
            if len(v) >= 8:
                out["collector_auto"] = v[3] == 1.0
                out["auto_air"] = v[-4] == 1.0
                out["auto_bed_clean"] = v[-3] == 1.0
            if temps:
                out["spindle_temp"] = temps[0]
            if len(temps) > 1:
                out["power_temp"] = temps[1]
        elif key == "T" and len(v) >= 2:
            out["tool"] = _int(v[0]) if v[0] is not None and v[0].is_integer() else None
            out["tool_offset"] = v[1]
            if len(v) >= 3 and v[2] is not None:
                out["target_tool"] = _int(v[2]) if v[2].is_integer() else None
        elif key == "P" and len(v) >= 3:
            # A fractional counter cannot identify a file line for a stopped playback.
            if v[0] is not None and v[0].is_integer() and v[0] >= 0:
                out["played_lines"] = int(v[0])
            out["progress"] = v[1]
            out["file_elapsed_s"] = v[2]
        elif key == "H" and v and v[0] is not None and abs(v[0]) < 1000:
            code = int(v[0])
            out["halt_code"] = code
            out["halt_reason"] = HALT_REASONS.get(code, f"code {code}")
        elif key == "W" and v:
            out["probe_voltage"] = v[0]
        elif key == "O" and v:
            out["leveling_max_delta"] = v[0]
    if inch:   # firmware reports positions and feeds in the active units; HA gets millimetres
        for k in ("wpos_x", "wpos_y", "wpos_z", "feed", "feed_requested"):
            if out.get(k) is not None:
                out[k] = round(out[k] * INCH, 4)
        if out.get("mpos"):
            out["mpos"] = [None if x is None else round(x * INCH, 4) for x in out["mpos"]]
    return {k: v for k, v in out.items() if v is not None}


# --- Job file and its tools (console 'progress' and 'cat <file> <lines>') ------------------

_PROGRESS = re.compile(r"file:\s*(/sd/\S.*?),\s*\d+\s*%\s*complete")
_TOOL_MKR = re.compile(r"^;@MKR\|TOOL\|(.*)$")
_TOOL_K2M = re.compile(r"^\(T(\d+):\s*(.+?)\)\s*$")                       # kicad2mill: (T2: V-bit 30 deg x 0.1 mm)
_TOOL_FUSION = re.compile(r"^\(T(\d+)\s+(.*?)\s*D=([0-9.]+)(.*)\)\s*$")    # Fusion: (T1  desc  vendor  pid  D=3.175 ... - flat end mill)
_TOOL_STUDIO = re.compile(r"^;\s*T(\d+)-(.+?)\s*$")                       # Studio: ; T1-Engraving V-Bit ...


def parse_progress(text: str):
    """'file: /sd/gcodes/x.cnc, 42 % complete, elapsed time: ...' -> '/sd/gcodes/x.cnc' or None."""
    m = _PROGRESS.search(text or "")
    return m.group(1).strip() if m else None


def parse_tools(text: str):
    """Tool names from a G-code file's header -> {number: name}. Knows Makera Studio's
    ;@MKR|TOOL lines, kicad2mill's (Tn: name) and Fusion's (Tn  description ... D=..) tool list."""
    tools = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        m = _TOOL_MKR.match(line)
        if m:
            f = dict(p.split("=", 1) for p in m.group(1).split("|") if "=" in p)
            if f.get("number", "").isdigit() and f.get("name"):
                tools.setdefault(int(f["number"]), f["name"].strip())
            continue
        m = _TOOL_K2M.match(line)
        if m:
            tools.setdefault(int(m.group(1)), m.group(2).strip())
            continue
        m = _TOOL_FUSION.match(line)
        if m:
            desc = " ".join(m.group(2).split())
            kind = m.group(4).rsplit(" - ", 1)[-1].strip() if " - " in m.group(4) else ""
            name = desc or kind or "tool"
            tools.setdefault(int(m.group(1)), name if m.group(3) in name else f"{name} \u00d8{m.group(3)}")
            continue
        m = _TOOL_STUDIO.match(line)
        if m:
            tools.setdefault(int(m.group(1)), m.group(2).strip())
    return tools
