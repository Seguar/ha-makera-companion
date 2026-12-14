"""Controls against a fake machine on localhost: exact bytes per action, gating by state."""
import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import jobinfo as JI
from custom_components.makera_companion import protocol as P
from custom_components.makera_companion.const import CONF_CONTROLS, CONF_NAME, DOMAIN
from custom_components.makera_companion.protocol import Beacon

NAME = "Makera_Z1P_000001"


def frame(t, data):
    body = (len(data) + 3).to_bytes(2, "big") + bytes([t]) + data
    return P.HEADER + body + P.crc16_ccitt(body).to_bytes(2, "big") + P.FOOTER


class FakeMachine:
    def __init__(self):
        self.received = []          # (ptype, bytes) in order
        self.state = "Idle"
        self.rpm, self.target = 0.0, 12000.0
        self.light = 1
        self.lag = 0.0              # the real firmware applies an M-code a moment after it arrives
        self.halt = None            # halt code reported in the status line (H:), as in Alarm

    async def handle(self, reader, writer):
        r = P.FrameReader()
        try:
            while chunk := await reader.read(1024):
                for t, d in r.feed(chunk):
                    self.received.append((t, d))
                    if (t, d) == (0xA1, b"?"):
                        line = (f"<{self.state}|F:0.0,0.0,100.0|S:{self.rpm},{self.target},100.0,1,38.0,25.0,0,1,0,0"
                                "|T:2,-9.989,2" + (f"|H:{self.halt}" if self.halt is not None else "")
                                + "|C:4,1,0,1>\n")
                        writer.write(frame(0x81, line.encode()))
                    elif (t, d) == (0xA2, b"diagnose"):
                        writer.write(frame(0x82, b"{S:0,12000,0,0,37,25|V:1,34|F:0,0|G:%d,0,0,1,60|T:0}" % self.light))
                    elif d in (b"M821", b"M822"):
                        asyncio.get_running_loop().call_later(
                            self.lag, setattr, self, "light", 1 if d == b"M821" else 0)
                    await writer.drain()
        except ConnectionResetError:
            pass
        writer.close()

    def sent(self):
        return [d.decode() for t, d in self.received]


@pytest.fixture
async def machine(socket_enabled):
    m = FakeMachine()
    server = await asyncio.start_server(m.handle, "127.0.0.1", 0)
    m.port = server.sockets[0].getsockname()[1]
    async with server:
        yield m


async def setup(hass, m, controls=True, heightmap=False):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options={CONF_CONTROLS: controls})
    entry.add_to_hass(hass)
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
         patch("custom_components.makera_companion.controls.Controls.start"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    hub = entry.runtime_data
    if hub.heightmap and not heightmap:          # its reads are tested in test_heightmap.py
        await hub.heightmap.stop()
        hub.heightmap.on_event = lambda etype: None
        hub.heightmap.start = lambda: None
    return entry, hub


def beacons(hub, state, seconds, t0):
    for i in range(int(seconds * 2)):
        hub.on_beacon(Beacon(NAME, "127.0.0.1", 2222, "0", state), t0 + i / 2)
    return t0 + seconds


async def test_off_by_default_no_entities(hass, machine):
    entry, hub = await setup(hass, machine, controls=False)
    assert hass.states.get("button.makera_z1p_pause") is None
    assert hass.states.get("light.makera_z1p_work_light") is None
    assert hub.controls is None
    assert machine.received == []


async def test_accessories_send_exact_commands(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup(hass, machine)
        beacons(hub, "Idle", 2, time.time())
        await hub.controls.refresh()
        await hass.async_block_till_done()
        assert hass.states.get("light.makera_z1p_work_light").state == "on"
        assert hass.states.get("fan.makera_z1p_control_box_fan").attributes["percentage"] == 34
        assert hass.states.get("fan.makera_z1p_external_output").attributes["percentage"] == 60
        assert hass.states.get("switch.makera_z1p_auto_bed_clean").state == "on"
        assert hass.states.get("switch.makera_z1p_collector_auto").state == "on"
        machine.received.clear()

        await hass.services.async_call("light", "turn_off", {"entity_id": "light.makera_z1p_work_light"}, blocking=True)
        await hass.services.async_call("fan", "set_percentage",
                                       {"entity_id": "fan.makera_z1p_spindle_fan", "percentage": 37}, blocking=True)
        await hass.services.async_call("fan", "turn_off", {"entity_id": "fan.makera_z1p_external_output"}, blocking=True)
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.makera_z1p_auto_air"}, blocking=True)
        cmds = [c for c in machine.sent() if c not in ("?", "diagnose")]
        assert cmds == ["M822", "M811 S35", "M852", "M331.1"]


async def test_light_reads_back_after_firmware_lag(hass, machine):
    """The firmware applies M821/M822 after a short delay: the entity must not read the old state."""
    machine.lag = 0.2
    with patch.object(CL, "CONTROL_PORT", machine.port), \
         patch("custom_components.makera_companion.controls.CONFIRM_DELAY_S", 0.5):
        entry, hub = await setup(hass, machine)
        beacons(hub, "Idle", 2, time.time())
        await hub.controls.refresh()
        light = "light.makera_z1p_work_light"
        await hass.services.async_call("light", "turn_off", {"entity_id": light}, blocking=True)
        await hass.async_block_till_done()
        assert hass.states.get(light).state == "off"
        await hass.services.async_call("light", "turn_on", {"entity_id": light}, blocking=True)
        await hass.async_block_till_done()
        assert hass.states.get(light).state == "on"
        assert machine.light == 1


async def test_job_buttons(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(CL, "SPINUP_S", 4), \
         patch.object(JI, "READ_TRIES", 1):
        entry, hub = await setup(hass, machine)
        t = beacons(hub, "Idle", 2, time.time())
        await hass.async_block_till_done()
        assert hass.states.get("button.makera_z1p_pause").state == "unavailable"
        assert hass.states.get("button.makera_z1p_stop").state == "unavailable"
        with pytest.raises(HomeAssistantError):
            await hub.controls.pause()

        machine.state, machine.rpm = "Run", 12000.0
        t = beacons(hub, "Run", 40, t)          # a job
        await hass.async_block_till_done(wait_background_tasks=True)   # job details read ('progress')
        assert hass.states.get("button.makera_z1p_pause").state != "unavailable"
        assert hass.states.get("button.makera_z1p_resume").state == "unavailable"
        machine.received.clear()

        await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_pause"}, blocking=True)
        assert machine.sent() == ["?", "suspend"]          # no M5 until the machine reports Pause
        machine.state, machine.rpm = "Pause", 12000.0
        t = beacons(hub, "Pause", 2, t)
        await hass.async_block_till_done()
        await asyncio.sleep(0.3)
        await hass.async_block_till_done()
        assert machine.sent()[:4] == ["?", "suspend", "?", "M5"]     # the spindle is read again, then stopped
        assert hass.states.get("button.makera_z1p_resume").state != "unavailable"
        assert hass.states.get("button.makera_z1p_pause").state == "unavailable"

        machine.rpm = 0.0
        machine.received.clear()
        await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_resume"}, blocking=True)
        assert machine.sent() == ["?", "M3 S12000", "G4 S4", "resume"]

        machine.state = "Run"
        t = beacons(hub, "Run", 2, t)
        machine.received.clear()
        await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_stop"}, blocking=True)
        assert machine.sent() == ["abort"]


async def test_pause_reported_as_idle(hass, machine):
    """2026-12-12: after a pause request the Z1 once went Wait -> Idle while suspended."""
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup(hass, machine)
        machine.state, machine.rpm = "Run", 12000.0
        t = beacons(hub, "Run", 40, time.time())
        await hass.async_block_till_done()
        await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_pause"}, blocking=True)
        machine.state, machine.rpm = "Idle", 0.0
        t = beacons(hub, "Wait", 14, t)
        t = beacons(hub, "Idle", 200, t)       # longer than end_s: would normally end the job
        await hass.async_block_till_done()
        job = hass.states.get("binary_sensor.makera_z1p_job_active")
        assert job.state == "on" and job.attributes["paused_unconfirmed"] is True
        assert hass.states.get("button.makera_z1p_resume").state == "unavailable"   # never M3 on an idle machine
        assert hass.states.get("button.makera_z1p_stop").state != "unavailable"
        machine.received.clear()
        await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_stop"}, blocking=True)
        assert machine.sent() == ["abort"]
        t = beacons(hub, "Idle", 2, t)
        await hass.async_block_till_done()
        assert hass.states.get("binary_sensor.makera_z1p_job_active").state == "off"


async def test_only_known_bytes_can_be_built():
    with pytest.raises(ValueError):
        CL.power_frame("spindle_fan_on", 101)
    with pytest.raises(ValueError):
        CL.power_frame("anything", 50)
    with pytest.raises(ValueError):
        CL.spindle_on_frame(20000)
    with pytest.raises(KeyError):
        CL.COMMANDS["M498.2"]
    # the public surface takes names from fixed tables or range-checked integers, never text
    public = {n for n in dir(CL) if not n.startswith("_") and callable(getattr(CL, n))}
    assert public >= {"power_frame", "spindle_on_frame", "parse_diagnose", "Session"}
    assert set(CL.COMMANDS) == set(CL._LINES)
