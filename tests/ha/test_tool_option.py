"""Operator checks are per Z1. These tests use a framed loopback controller only."""
import time
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import toolcheck as TC
from test_controls import beacons
from test_guard import PROGRAM, model_file, park  # noqa: F401
from test_jobsteps import call, machine, tool_lines  # noqa: F401
from test_manual import setup
from test_toolcheck import CHANGE, RETRY, SD, SURVEY, TEXT


@pytest.fixture
async def unchecked(hass, machine, tmp_path):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        _, hub = await setup(hass, machine, operator_tool_check=False)
        beacons(hub, "Idle", 2, time.time())
        await hass.async_block_till_done()
        assert hub.ip == "127.0.0.1"
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        hub.monitor.on_state = lambda state: None
        hub.heightmap.on_event = lambda event: None
        await call(hass, "upload_file", name="survey.cnc", content=SURVEY)
        machine.received.clear()
        with patch.object(TC.persistent_notification, "async_create") as notify:
            yield hub
            assert hub.manual.tool_check.pending is None
            assert not any(hub.manual.tool_check.notification in c.args for c in notify.call_args_list)
            assert hass.states.get("sensor.makera_z1p_tool_check").state == "off"
            assert hass.states.get(TEXT).state == hass.states.get(RETRY).state == "unavailable"


async def test_off_first_t0_request_and_explicit_tool_change(hass, machine, unchecked, operator):
    machine.tool = "0,0,-1"
    assert operator.check.state == "off" and "code" not in operator.check.attributes
    await call(hass, "start_job", name="survey.cnc", points_x=7, points_y=5)
    assert machine.sent() == ["?", "buffer M495 X3.6Y3O0F0A90B141.5I7J5H5\n", "play /sd/gcodes/survey.cnc"]
    assert unchecked.jobinfo.file_name == "survey.cnc"
    machine.state, machine.tool = "Tool", "0,0,2"
    beacons(unchecked, "Tool", 1, time.time() + 2)
    await hass.async_block_till_done()
    assert unchecked.tracker.job_active and hass.states.get(CHANGE).state != "unavailable"
    assert "M490.2" not in machine.sent()  # no automatic tool acceptance
    await call(hass, "confirm_tool_change")
    assert tool_lines(machine).count("M490.2") == 1 and operator.check.state == "off"


async def test_off_sd_start_without_operator_entry(hass, machine, unchecked, operator):
    machine.tool = "2,0,-1"
    assert unchecked.manual.selected == "survey.cnc"
    await operator.call("button.press", entity_id=SD)
    assert machine.sent() == ["?", "play /sd/gcodes/survey.cnc"]


async def test_off_guard_status_and_test_prompt(hass, machine, unchecked, model_file, operator):
    machine.tool = "0,0,-1"
    park(machine)
    await call(hass, "upload_file", name="job.cnc", content=PROGRAM)
    machine.received.clear()
    result = await call(hass, "check_job", name="job.cnc")
    assert result["passed"] and result["tool_check"] == {"when": "disabled", "tool": "T0"}
    assert machine.sent() == ["?"]
    with pytest.raises(HomeAssistantError, match="operator tool check is off"):
        await call(hass, "check_job", name="job.cnc", test_cancel=True)
    assert machine.sent() == ["?"]
    with pytest.raises(HomeAssistantError, match="line 3"):
        await call(hass, "start_job", name="job.cnc", leveling=False)
    with pytest.raises(HomeAssistantError, match="not waiting"):
        await call(hass, "confirm_tool_change")
    machine.state = "Run"
    with pytest.raises(HomeAssistantError, match="Idle"):
        await call(hass, "start_job", name="job.cnc")
    assert not machine.lines and not unchecked.tracker.job_active
    assert hass.states.get("sensor.makera_z1p_motion_guard").state == "on"
