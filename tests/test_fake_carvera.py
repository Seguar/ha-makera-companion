"""Loopback-only checks for the status simulator, independent of Home Assistant."""
import asyncio
import socket
import sys
import unittest
from pathlib import Path

from tools._load import load
from tools.fake_carvera import FakeCarvera

# The optional HA pytest harness disables sockets, including loopback, by default.
if "pytest_socket" in sys.modules:
    import pytest

    pytestmark = pytest.mark.usefixtures("socket_enabled")

protocol = load("protocol")
DATA = Path(__file__).with_name("data")


def samples(name):
    return [line for line in (DATA / name).read_bytes().splitlines(keepends=True)
            if line.strip() and not line.startswith(b"#")]


STATUS = samples("carvera_air_status.txt")
BEACONS = samples("carvera_air_beacons.txt")


def frame(kind, data):
    body = (len(data) + 3).to_bytes(2, "big") + bytes([kind]) + data
    return b"\x86\x68" + body + protocol.crc16_ccitt(body).to_bytes(2, "big") + b"\x55\xaa"


QUERY = frame(0xA1, b"?")


class FakeCarveraTest(unittest.IsolatedAsyncioTestCase):
    # Keep the pytest harness's event loop intact when unittest closes its own.
    loop_factory = staticmethod(asyncio.new_event_loop)

    async def asyncSetUp(self):
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(self.udp.close)
        self.udp.bind(("127.0.0.1", 0))
        self.udp.setblocking(False)

    def fake(self, wire):
        addr, port = self.udp.getsockname()
        return FakeCarvera(wire=wire, beacon_addr=addr, beacon_port=port, beacon_s=0.02)

    async def check_beacon(self, fake, busy):
        # A datagram sent just before a TCP transition can still be queued.
        expected = [b.rstrip().replace(b",2222,", f",{fake.tcp_port},".encode())
                    for b in BEACONS[:2]]
        async with asyncio.timeout(2):
            while True:
                data = await asyncio.get_running_loop().sock_recv(self.udp, 256)
                self.assertIn(data, expected)
                if data == expected[busy]:
                    return

    async def test_beacon_tracks_last_disconnect(self):
        async with self.fake("plain") as fake:
            await self.check_beacon(fake, 0)
            _, first = await asyncio.open_connection(fake.host, fake.tcp_port)
            _, second = await asyncio.open_connection(fake.host, fake.tcp_port)
            try:
                await self.check_beacon(fake, 1)
                first.close()
                await first.wait_closed()
                await self.check_beacon(fake, 1)
            finally:
                first.close()
                second.close()
                await second.wait_closed()
            await self.check_beacon(fake, 0)
            self.assertEqual(fake.received, [b"", b""])

    async def check_wire(self, wire, query, other):
        def reply(line):
            return frame(0x81, line) if wire == "framed" else line

        async with self.fake(wire) as fake:
            async with asyncio.timeout(3):
                reader, writer = await asyncio.open_connection(fake.host, fake.tcp_port)
                try:
                    # In particular the '?' inside a framed probe must not leak through.
                    writer.write(other + query)
                    await writer.drain()
                    idle = reply(STATUS[0])
                    self.assertEqual(await reader.readexactly(len(idle)), idle)
                    self.assertEqual(fake.unexpected, [])
                    fake.set_state("Sleep", power_temp=None)
                    writer.write(query + query)
                    writer.write_eof()
                    self.assertEqual(await reader.read(), reply(STATUS[10]) * 2)
                finally:
                    writer.close()
                    await writer.wait_closed()

                reader, writer = await asyncio.open_connection(fake.host, fake.tcp_port)
                try:
                    bad_crc = QUERY[:-3] + b"\x00" + QUERY[-2:]
                    nonquery = frame(0x90, b"?")
                    truncated = QUERY[:6]
                    junk = b"x" + bad_crc + nonquery + truncated
                    writer.write(junk)
                    writer.write_eof()
                    self.assertEqual(await reader.read(), b"")
                finally:
                    writer.close()
                    await writer.wait_closed()
                self.assertEqual(fake.received, [other + query * 3, junk])
                self.assertEqual(fake.unexpected, [b"x", bad_crc, nonquery, truncated])

    async def test_framed(self):
        await self.check_wire("framed", QUERY, b"?")

    async def test_plain(self):
        await self.check_wire("plain", b"?", QUERY)

    def test_fragmented_frame(self):
        # TCP writes can coalesce. Exercise every split deterministically.
        for split in range(1, len(QUERY)):
            pending = bytearray(QUERY[:split])
            self.assertEqual(list(FakeCarvera._tokens(pending)), [])
            pending.extend(QUERY[split:] + b"?")
            self.assertEqual(list(FakeCarvera._tokens(pending)), [QUERY, b"?"])
            self.assertEqual(pending, b"")

    async def test_job_and_alarm(self):
        class Recorder(FakeCarvera):
            def set_state(self, state, **fields):
                super().set_state(state, **fields)
                seen.append(self.status.line().encode())

        seen = []
        fake = Recorder()
        for alarm, end in [(False, 4), (True, 5)]:
            seen.clear()
            await fake.job(alarm=alarm, step_s=0)
            self.assertEqual(seen, STATUS[:4] + [STATUS[end]])

    def test_optional_fields_and_units(self):
        fake = self.fake("plain")
        fake.set_state("Run", mpos=(50.8, 25.4, -12.7, 90, 0), wpos=(25.4, 12.7, -2.54, 90, 0),
                       inch=True, feed=254, feed_requested=508, feed_override=50,
                       rpm=9999, functions=1, absolute=False)
        self.assertEqual(fake.status.line().encode(), STATUS[11])
        fake.set_state("Run", laser=(1, 1, 0, 18.5, 100), feed=600, progress=(320, 17, 82), extout=1)
        self.assertEqual(fake.status.line().encode(), STATUS[12])
        fake.set_state("Idle", spindle_temp=None, power_temp=31.5, laser=None)
        self.assertEqual(fake.status.line().encode(), STATUS[13])
        fake.set_state("Idle", power_temp=None, legacy=True)
        self.assertEqual(fake.status.line().encode(), STATUS[14])
