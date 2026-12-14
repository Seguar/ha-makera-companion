"""Status-only Carvera Air simulator. Uses only the Python standard library.

    async with FakeCarvera(wire="plain") as fake:
        fake.set_state("Run", rpm=9998, progress=(80, 25, 30))
        # Connect to fake.host, fake.tcp_port. Inspect fake.received and fake.unexpected.

Both transports default to the same v1.0.9 status layout for transport tests.
Use set_state(..., legacy=True) for a v1.0.3 spindle field. See docs/CARVERA_AIR.md.
"""

import argparse
import asyncio
import socket
from binascii import crc_hqx
from contextlib import suppress
from dataclasses import dataclass

FRAMED_QUERY = bytes.fromhex("86 68 00 04 a1 3f 35 33 55 aa")
STATES = ("Sleep", "Pause", "Wait", "Tool", "Alarm", "Home", "Hold", "Idle", "Run")


@dataclass
class Status:
    """A complete snapshot. Positions and feeds are in mm and mm/min, A/B in degrees."""

    state: str = "Idle"
    mpos: tuple = (20, 15, -10, 0, 0)
    wpos: tuple = (0, 0, 5, 0, 0)
    feed: float = 0
    feed_requested: float = 600
    feed_override: float = 100
    rpm: float = 0
    target_rpm: float = 10000
    factor: float = 100
    vacuum: int = 0
    spindle_temp: float | None = 24.5
    power_temp: float | None = 28.2
    extout: int = 0
    tool: int = 1
    offset: float = -1.125
    target_tool: int = -1
    probe_voltage: float | None = 0
    laser: tuple | None = (0, 0, 0, 0, 100)
    progress: tuple | None = None
    leveling: float | None = None
    halt_code: int | None = None
    functions: int = 0
    inch: bool = False
    absolute: bool = True
    legacy: bool = False

    def line(self):
        """Kernel::get_query_string(), including the LF inside a STATUS_RES frame."""
        unit = 25.4 if self.inch else 1

        def position(axes):
            x, y, z, a, b = axes
            return f"{x / unit:.4f},{y / unit:.4f},{z / unit:.4f},{a:.4f},{b:.4f}"

        feed = self.feed if self.state in ("Run", "Home") else 0
        s = f"<{self.state}|MPos:{position(self.mpos)}|WPos:{position(self.wpos)}"
        s += f"|F:{feed / unit:.1f},{self.feed_requested / unit:.1f},{self.feed_override:.1f}"
        s += f"|S:{self.rpm:.1f},{self.target_rpm:.1f},{self.factor:.1f},{self.vacuum:d}"
        if self.spindle_temp is not None:
            s += f",{self.spindle_temp:.1f}"
        if self.power_temp is not None:
            s += f",{self.power_temp:.1f}"
        elif not self.legacy:
            s += ",0.0"
        if not self.legacy:
            s += f",0,0,{self.extout:d}"
        s += f"|T:{self.tool:d},{self.offset:.3f},{self.target_tool:d}"
        if self.probe_voltage is not None:
            s += f"|W:{self.probe_voltage:.2f}"
        if self.laser is not None:
            s += "|L:%d, %d, %d, %1.1f,%1.1f" % self.laser
        if self.progress is not None:
            s += "|P:%d,%d,%d" % self.progress
        if self.leveling is not None:
            s += f"|O:{self.leveling:.3f}"
        if self.halt_code is not None:
            s += f"|H:{self.halt_code:d}"
        return s + f"|C:2,{self.functions:d},{self.inch:d},{self.absolute:d}>\n"


class FakeCarvera:
    """Record each TCP stream in received and any non-query bytes in unexpected.

    Both query encodings are permitted during detection. Only the selected wire
    answers. A frame is consumed as a unit even when split across TCP reads.
    """

    def __init__(self, model="air", wire="framed", host="127.0.0.1", tcp_port=0,
                 beacon_port=3333, beacon_addr="127.0.0.1", beacon_s=1.0):
        if model != "air" or wire not in ("framed", "plain") or beacon_s <= 0:
            raise ValueError("expected model air, wire framed or plain and a positive beacon_s")
        self.wire = wire
        self.host = host
        self.tcp_port = tcp_port
        self.beacon_addr = beacon_addr
        self.beacon_port = beacon_port
        self.beacon_s = beacon_s
        self.received: list[bytearray] = []
        self.unexpected: list[bytes] = []
        self._clients = {}
        self._server = None
        self.set_state("Idle")

    def set_state(self, state, **fields):
        """Replace the snapshot, resetting unspecified fields to Status defaults."""
        if state not in STATES:
            raise ValueError(f"unknown state {state!r}")
        if state == "Alarm":
            fields.setdefault("halt_code", 11)
        elif state == "Sleep":
            fields.setdefault("halt_code", 1)
        if fields.get("functions", 0) & 4:
            raise ValueError("manual tool change requires FuncSetting bit 2 clear")
        self.status = Status(state, **fields)

    async def job(self, alarm=False, step_s=3.0):
        """Play one accelerated job, ending in Idle or Alarm."""
        self.set_state("Idle")
        await asyncio.sleep(step_s)
        self.set_state("Run", mpos=(32, 23, -15.5, 0, 0), wpos=(12, 8, -0.5, 0, 0),
                       feed=600, rpm=9996.5, spindle_temp=31.2, power_temp=33.1,
                       progress=(120, 20, 45), leveling=0.052)
        await asyncio.sleep(step_s)
        self.set_state("Tool", target_tool=2, spindle_temp=32.4, power_temp=34.2,
                       progress=(240, 40, 90), leveling=0.052)
        await asyncio.sleep(step_s)
        new_tool = dict(tool=2, target_tool=2, offset=-2.375, target_rpm=11000)
        self.set_state("Run", **new_tool, mpos=(44, 31, -17.25, 0, 0), wpos=(24, 16, -1, 0, 0),
                       feed=600, rpm=11002.3, spindle_temp=36.8, power_temp=37.1,
                       progress=(480, 80, 186), leveling=0.052)
        await asyncio.sleep(step_s)
        if alarm:
            self.set_state("Alarm", **new_tool, mpos=(44, 31, -17.25, 0, 0), wpos=(24, 16, -1, 0, 0),
                           spindle_temp=36.9, power_temp=37.2, leveling=0.052, halt_code=11)
        else:
            self.set_state("Idle", **new_tool, mpos=(20, 15, -11.25, 0, 0),
                           spindle_temp=35.5, power_temp=36.4)

    async def start(self):
        self._server = await asyncio.start_server(self._client, self.host, self.tcp_port,
                                                  family=socket.AF_INET)
        self.tcp_port = self._server.sockets[0].getsockname()[1]
        self._beacons = asyncio.create_task(self._broadcast())
        return self

    async def close(self):
        if self._server is None:
            return
        self._server.close()
        self._beacons.cancel()
        for writer in self._clients:
            writer.close()
        await asyncio.gather(*self._clients.values())
        await self._server.wait_closed()
        self._server = None
        with suppress(asyncio.CancelledError):
            await self._beacons

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, *exc):
        await self.close()

    async def _broadcast(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            while True:
                busy = int(bool(self._clients))
                data = f"CARVERA_AIR_TEST,{self.host},{self.tcp_port},{busy}"
                udp.sendto(data.encode("ascii"), (self.beacon_addr, self.beacon_port))
                await asyncio.sleep(self.beacon_s)

    def _reply(self):
        line = self.status.line().encode("ascii")
        if self.wire == "plain":
            return line
        body = (len(line) + 3).to_bytes(2, "big") + b"\x81" + line
        return b"\x86\x68" + body + crc_hqx(body, 0).to_bytes(2, "big") + b"\x55\xaa"

    @staticmethod
    def _tokens(pending):
        """Keep incomplete frames until the next read, including a lone header byte."""
        while pending:
            size = 1
            if pending == b"\x86":
                return
            if pending.startswith(b"\x86\x68"):
                if len(pending) < 4:
                    return
                size = int.from_bytes(pending[2:4], "big") + 6
                if len(pending) < size:
                    return
            token = bytes(pending[:size])
            del pending[:size]
            yield token

    async def _client(self, reader, writer):
        self._clients[writer] = asyncio.current_task()
        stream = bytearray()
        self.received.append(stream)
        pending = bytearray()
        try:
            while chunk := await reader.read(4096):
                stream.extend(chunk)
                pending.extend(chunk)
                query = FRAMED_QUERY if self.wire == "framed" else b"?"
                for token in self._tokens(pending):
                    if token == query:
                        writer.write(self._reply())
                    elif token not in (b"?", FRAMED_QUERY):
                        self.unexpected.append(token)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            if pending:
                self.unexpected.append(bytes(pending))
            del self._clients[writer]
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wire", choices=("framed", "plain"), default="framed")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--tcp-port", type=int, default=2222)
    parser.add_argument("--beacon-addr", default="127.0.0.1")
    parser.add_argument("--beacon-port", type=int, default=3333)
    parser.add_argument("--beacon-s", type=float, default=1.0)
    parser.add_argument("--scenario", choices=("idle", "job", "alarm"), default="idle")
    args = vars(parser.parse_args())
    scenario = args.pop("scenario")
    async with FakeCarvera(**args) as fake:
        print(f"Carvera Air {fake.wire} on {fake.host}:{fake.tcp_port} ({scenario})", flush=True)
        if scenario != "idle":
            await fake.job(alarm=scenario == "alarm")
        await asyncio.Event().wait()


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
