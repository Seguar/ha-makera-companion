"""Carvera Air (experimental): the state comes from the status query, on either wire."""
import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.makera_companion import tier2
from custom_components.makera_companion.const import CONF_NAME, DOMAIN
from custom_components.makera_companion.protocol import (PTYPE_STATUS_RES, STATUS_QUERY, Beacon, FrameReader,
                                                         crc16_ccitt)

NAME = "CARVERA_AIR_01001"


def status_line(state, tool="1,-12.345,1"):
    return (f"<{state}|MPos:-100.0000,-50.0000,-10.0000,0.0000,0.0000|WPos:10.0000,20.0000,5.0000,0.0000,0.0000"
            f"|F:0.0,0.0,100.0|S:0.0,0.0,100.0,0,30.0,35.0,0,0,0|T:{tool}|C:2,0,0,1>")


def frame(ptype, data):
    body = (len(data) + 3).to_bytes(2, "big") + bytes([ptype]) + data
    return b"\x86\x68" + body + crc16_ccitt(body).to_bytes(2, "big") + b"\x55\xaa"


class FakeAir:
    """Answers the status query only, on one wire; records every byte it is sent."""

    def __init__(self, wire):
        self.wire, self.state, self.received, self.port, self.server = wire, "Idle", bytearray(), None, None

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()

    async def _client(self, reader, writer):
        frames = FrameReader()
        try:
            while chunk := await reader.read(1024):
                self.received += chunk
                if self.wire == "plain" and b"?" in chunk:
                    writer.write(status_line(self.state).encode() + b"\n")
                elif self.wire == "framed" and any(f == (0xA1, b"?") for f in frames.feed(chunk)):
                    writer.write(frame(PTYPE_STATUS_RES, status_line(self.state).encode() + b"\n"))
                await writer.drain()
        finally:
            writer.close()

    def only_status_queries(self):
        """Nothing but '?' (plain) and the '?' frame may ever reach an Air."""
        rest = bytes(self.received).replace(STATUS_QUERY, b"").replace(b"?", b"")
        return rest == b""


@pytest.mark.parametrize("wire", ["plain", "framed"])
async def test_query_finds_the_wire(socket_enabled, wire):
    m = FakeAir(wire)
    await m.start()
    try:
        parsed, line, found = await tier2.query_status("127.0.0.1", m.port, wire=None)
        assert (parsed["state"], parsed["model"], found) == ("Idle", 2, wire)
        assert bytes(m.received) == (b"?" if wire == "plain" else b"?" + STATUS_QUERY)
        m.received.clear()
        parsed, _line, again = await tier2.query_status("127.0.0.1", m.port, wire=found)
        assert parsed and again == wire
        assert bytes(m.received) == (b"?" if wire == "plain" else STATUS_QUERY)   # known wire: one query
    finally:
        await m.stop()


async def test_config_flow_lists_the_air(hass):
    with patch("custom_components.makera_companion.config_flow.discover",
               AsyncMock(return_value={NAME: ("192.0.2.20", 2222, None)})):
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        choice = r["data_schema"].schema[CONF_NAME].container[0]
        assert choice == f"{NAME} (192.0.2.20, Carvera Air, experimental)"
        with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
             patch.object(tier2.Tier2Poller, "start"):
            r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_NAME: choice})
            await hass.async_block_till_done()
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["title"] == "Makera Carvera Air (01001)"
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    r = await hass.config_entries.options.async_init(entry.entry_id)
    assert r["step_id"] == "air"
    assert set(r["data_schema"].schema) == {"start_s", "end_s", "offline_s", "tier2_interval_job_s",
                                            "tier2_interval_idle_s"}


async def test_manual_name(hass):
    with patch("custom_components.makera_companion.config_flow.discover", AsyncMock(return_value={})):
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
         patch.object(tier2.Tier2Poller, "start"):
        r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_NAME: NAME})
        await hass.async_block_till_done()
    assert r["type"] is FlowResultType.CREATE_ENTRY and r["title"] == "Makera Carvera Air (01001)"


async def _until(check, seconds=5.0):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.05)


@pytest.mark.parametrize("wire", ["plain", "framed"])
async def test_air_job_from_status(hass, socket_enabled, wire):
    m = FakeAir(wire)
    await m.start()
    # Z1-only options set by hand must stay off on an Air
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options={"controls": True, "manual": True, "camera": True, "timelapse": True,
                                     "tier2": False, "tier2_interval_job_s": 0.1, "tier2_interval_idle_s": 0.1,
                                     "start_s": 0.3, "end_s": 0.3})
    entry.add_to_hass(hass)
    events = []
    hass.bus.async_listen("state_changed", lambda e: e.data["entity_id"] == "event.carvera_air_job"
                          and e.data["new_state"] and events.append(e.data["new_state"].attributes.get("event_type")))
    try:
        with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
             patch("custom_components.makera_companion.hub.CONTROL_PORT", m.port), \
             patch.object(tier2, "FIRST_AIR_S", 0.05):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            hub = entry.runtime_data
            assert hub.air and hub.tier2 and not (hub.controls or hub.manual or hub.camera_enabled or hub.timelapse)
            assert hass.states.get("sensor.carvera_air_state").state == "offline"
            assert hass.states.get("button.carvera_air_stop") is None
            assert hass.states.get("camera.carvera_air_camera") is None
            device = hass.states.get("sensor.carvera_air_state")
            assert device is not None

            async def beacons(seconds):
                end = time.monotonic() + seconds
                while time.monotonic() < end:
                    hub.on_beacon(Beacon(NAME, "127.0.0.1", m.port, "0", None), time.time())
                    await asyncio.sleep(0.05)

            hub.on_beacon(Beacon(NAME, "127.0.0.1", m.port, "0", None), time.time())
            assert hass.states.get("sensor.carvera_air_state").state == "offline"   # no state before a reply
            await _until(lambda: hub.status is not None)
            await hass.async_block_till_done()
            assert hub.wire == wire
            assert hass.states.get("sensor.carvera_air_state").state == "Idle"
            assert hass.states.get("binary_sensor.carvera_air_online").state == "on"

            m.state = "Run"
            await beacons(1.0)
            assert hub.tracker.job_active
            m.state = "Tool"
            await beacons(0.5)
            await hass.async_block_till_done()
            assert hass.states.get("binary_sensor.carvera_air_waiting_for_tool").state == "on"
            m.state = "Idle"
            await beacons(1.2)
            await hass.async_block_till_done()
            assert not hub.tracker.job_active
            assert hub.tracker.last_job["result"] == "done" and hub.tracker.last_job["tool_changes"] == 1
            events = [e for e in events if e]
            assert events[:3] == ["started", "tool_change", "tool_done"] and "finished" in events
            assert m.only_status_queries()
            await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await m.stop()


async def test_plain_reply_to_a_frame_switches_to_plain(socket_enabled):
    """v1.0.3 firmware answers the '?' inside a frame with a plain line."""
    m = FakeAir("plain")
    await m.start()
    try:
        parsed, _line, wire = await tier2.query_status("127.0.0.1", m.port, wire="framed")
        assert parsed["state"] == "Idle" and wire == "plain"
    finally:
        await m.stop()


@pytest.mark.parametrize("wire", ["plain", "framed"])
async def test_end_to_end_with_the_fake(hass, socket_enabled, wire):
    """Real UDP beacons from tools/fake_carvera.py into the integration, one scripted job."""
    import socket as so
    from tools.fake_carvera import FakeCarvera

    with so.socket(so.AF_INET, so.SOCK_DGRAM) as s:       # a free UDP port for the beacon
        s.bind(("127.0.0.1", 0))
        udp = s.getsockname()[1]
    fake = FakeCarvera(wire=wire, beacon_port=udp, beacon_addr="127.0.0.1", beacon_s=0.1)
    await fake.start()
    name = "CARVERA_AIR_TEST"
    entry = MockConfigEntry(domain=DOMAIN, unique_id=name, data={CONF_NAME: name, "ip": None, "port": None},
                            options={"tier2_interval_job_s": 0.1, "tier2_interval_idle_s": 0.1,
                                     "start_s": 0.3, "end_s": 0.5})
    entry.add_to_hass(hass)
    events = []
    hass.bus.async_listen("state_changed", lambda e: e.data["entity_id"] == "event.carvera_air_job"
                          and e.data["new_state"] and events.append(e.data["new_state"].attributes.get("event_type")))
    try:
        with patch("custom_components.makera_companion.hub.UDP_PORT", udp), \
             patch("custom_components.makera_companion.hub.CONTROL_PORT", fake.tcp_port), \
             patch.object(tier2, "FIRST_AIR_S", 0.05):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            hub = entry.runtime_data
            await _until(lambda: hub.tracker.state == "Idle")
            assert hub.wire == wire and hub.ip == "127.0.0.1"
            await fake.job(step_s=1.0)
            await _until(lambda: hub.tracker.last_job.get("result") == "done", 5)
            await hass.async_block_till_done()
            assert [e for e in events if e][:3] == ["started", "tool_change", "tool_done"]
            assert hub.tracker.last_job["tool_changes"] == 1
            assert hass.states.get("sensor.carvera_air_state").state == "Idle"
            assert fake.unexpected == []
            sent = b"".join(bytes(r) for r in fake.received)
            query = b"?" if wire == "plain" else STATUS_QUERY
            assert sent.replace(query, b"") == (b"" if wire == "plain" else b"?")   # one plain probe at most
            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
    finally:
        await fake.close()
