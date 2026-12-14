"""Exercise the Tier 2 path against the loopback fake."""
import time
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.makera_companion import client, tier2
from custom_components.makera_companion.const import DOMAIN, CONF_NAME
from test_controls import NAME, beacons
from test_jobsteps import machine  # noqa: F401


@pytest.mark.parametrize("gate", [False, True])
async def test_z_gate(hass, machine, gate):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options={"controls": True, "tier2": True, "height_map_gate": gate})
    entry.add_to_hass(hass)
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
         patch("custom_components.makera_companion.controls.Controls.start"), \
         patch.object(tier2.Tier2Poller, "start"), patch.object(client, "CONTROL_PORT", machine.port):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hub = entry.runtime_data
        machine.state = "Run"
        beacons(hub, "Run", 35, time.time() - 34)
        # a tool prompt for T4, T4 measured (fixes the job's board top), then the zero moves
        for state, tool, z in (("Tool", "2,-9.989,4", -60), ("Run", "4,-10.5,4", -60), ("Run", "4,-10.5,4", -60.1),
                               ("Run", "4,-10.5,4", -60.1)):
            machine.state, machine.tool = state, tool
            machine.pos = f"|MPos:0,0,{z}|WPos:0,0,0"
            status, _, _ = await tier2.query_status("127.0.0.1", machine.port)
            hub.set_status(status)
            await hass.async_block_till_done()
        sensor = hass.states.get("sensor.makera_z1p_z_zero")
        assert float(sensor.state) == -49.6
        assert sensor.attributes["last_flag"]["delta_mm"] == -0.1
        assert sensor.attributes["last_flag"]["scope"] == "job"
        assert hass.states.get("event.makera_z1p_job").attributes["event_type"] == "z_drift"
        assert machine.lines.count("suspend") == int(gate)
