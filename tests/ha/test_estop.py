"""Emergency stop (Ctrl-X, controls) and Unlock ($X, manual option) against a fake machine."""
import time
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.makera_companion import client as CL

from test_controls import beacons, machine, setup  # noqa: F401
from test_manual import setup as setup_manual


async def test_estop_sends_ctrl_x(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup(hass, machine)
        t = beacons(hub, "Run", 40, time.time())
        await hass.async_block_till_done()
        assert hass.states.get("button.makera_z1p_estop").state != "unavailable"
        machine.received.clear()
        await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_estop"}, blocking=True)
        assert [f for f in machine.received if f[1] not in (b"progress", b"M375.1")] == [(0xA1, b"\x18")]

        machine.state, machine.halt = "Alarm", 1
        beacons(hub, "Alarm", 2, t)
        await hass.async_block_till_done()
        assert hass.states.get("button.makera_z1p_estop").state == "unavailable"
        assert hub.controls.alarm == {"code": 1, "reason": "manual"}
        with pytest.raises(HomeAssistantError, match="already in Alarm"):     # it would replace the halt reason
            await hub.controls.emergency_stop()


async def test_estop_does_not_wait_for_the_lock(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup(hass, machine)
        beacons(hub, "Run", 4, time.time())
        async with hub.controls.lock:               # another command holds the connection
            await hub.controls.emergency_stop()
        assert (0xA1, b"\x18") in machine.received


async def test_unlock_clears_a_manual_halt(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup_manual(hass, machine)
        machine.state, machine.halt = "Alarm", 1
        beacons(hub, "Alarm", 2, time.time())
        await hass.async_block_till_done()
        st = hass.states.get("button.makera_z1p_unlock")
        assert st.state != "unavailable" and st.attributes["halt_reason"] == "manual"
        machine.received.clear()
        await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_unlock"}, blocking=True)
        assert [c for c in machine.sent() if c not in ("M375.1", "progress")] == ["?", "$X"]
        assert hub.controls.alarm is None


@pytest.mark.parametrize("halt", [21, 24, 41, None])
async def test_unlock_refused_when_a_reset_is_needed(hass, machine, halt):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup_manual(hass, machine)
        machine.state, machine.halt = "Alarm", halt
        beacons(hub, "Alarm", 2, time.time())
        await hass.async_block_till_done()
        machine.received.clear()
        with pytest.raises(HomeAssistantError):
            await hub.manual.unlock()
        assert "$X" not in machine.sent()


async def test_unlock_only_in_alarm(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup_manual(hass, machine)
        beacons(hub, "Idle", 2, time.time())
        await hass.async_block_till_done()
        assert hass.states.get("button.makera_z1p_unlock").state == "unavailable"
        with pytest.raises(HomeAssistantError):
            await hub.manual.unlock()
        assert "$X" not in machine.sent()


async def test_no_unlock_without_manual_option(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup(hass, machine)
        assert hass.states.get("button.makera_z1p_estop") is not None
        assert hass.states.get("button.makera_z1p_unlock") is None
