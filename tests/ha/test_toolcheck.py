"""Tool verification on a real HA test instance and a loopback-only, framed Z1."""
import asyncio
from pathlib import Path
import time
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import Template

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import toolcheck as TC
from custom_components.makera_companion.protocol import parse_status

from test_controls import beacons
from test_jobsteps import GCODE, SAME, _idle, call, machine, tool_lines  # noqa: F401

START = "makera_companion.start_job"
CONFIRM = "makera_companion.confirm_tool_change"
TEXT = "text.makera_z1p_physical_tool"
SD = "button.makera_z1p_sd_start"
RETRY = "button.makera_z1p_start_after_check"
CHANGE = "button.makera_z1p_confirm_tool_change"
# The board survey has no M6. When T0 is active M495 can begin moving before playback.
SURVEY = ("(Z1 probe only - no cutting)\nG90\nG21\nG54\nG53 G0 Z-3.000\nM400\n"
          "G0 X3.6 Y144.5\nG1 X93.6 Y3 F600\nM400\nM30\n")
SCAN = dict(name="survey.cnc", points_x=6, points_y=7)
CUT = dict(name="cut.cnc", leveling=False, force=True)
REQUIRED = "physical tool check required"


@pytest.fixture
async def rig(hass, machine, tmp_path):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        # Keep unrelated background downloads out of wire assertions.
        hub.monitor.on_state = lambda state: None
        hub.heightmap.on_event = lambda event: None
        await call(hass, "upload_file", name="survey.cnc", content=SURVEY)
        await call(hass, "upload_file", name="cut.cnc", content=SAME)
        machine.received.clear()
        yield hub


async def requested(operator, service=START, **kwargs):
    with pytest.raises(HomeAssistantError, match=REQUIRED):
        await operator.call(service, **kwargs)
    assert operator.check.state == "awaiting"
    return operator.check.attributes["code"]


async def test_native_dashboard_example(hass, rig, machine, operator):
    path = Path(__file__).resolve().parents[2] / "examples" / "tool_check.yaml"
    card = yaml.safe_load(await hass.async_add_executor_job(path.read_text))

    def entities(item):
        if isinstance(item, dict):
            if "entity" in item:
                yield item["entity"]
            for val in item.values():
                yield from entities(val)
        if isinstance(item, list):
            for val in item:
                yield from entities(val)

    assert all(hass.states.get(entity) for entity in entities(card))
    template = Template(card["cards"][1]["card"]["cards"][0]["content"], hass)
    machine.tool = "0,0,-1"
    code = await requested(operator, **SCAN)
    text = template.async_render()
    assert code in text and "T0" in text and "6 × 7" in text
    await operator.verify("T0")
    text = template.async_render()
    assert "Start job after tool check" in text and code not in text and "No motion command sent" in text
    assert machine.lines == []


async def test_survey_already_t0_one_job_only(hass, rig, machine, operator):
    machine.tool = "0,0.0,-1"
    assert operator.check.state == "idle" and hass.states.get(TEXT).state == "unavailable"
    code = await requested(operator, **SCAN)
    attrs = operator.check.attributes
    assert attrs["label"] == "T0 · wired Z probe"
    assert "6 × 7" in attrs["options"] and "5 mm clearance" in attrs["options"]
    assert attrs["file"] == "survey.cnc" and "connection" in attrs["instructions"]
    assert len(code) == 6 and code.isdigit()
    assert code == await requested(operator, **SCAN)   # repeated requests do not extend the deadline
    assert machine.sent() == ["?", "?"]
    assert not rig.tracker.job_active and rig.jobinfo.file is None
    assert "tool_check" not in rig._store_data()
    await operator.verify("T0")
    assert hass.states.get(TEXT).state == ""
    assert machine.sent() == ["?", "?"]
    await operator.call(START, **SCAN)
    assert machine.sent() == ["?", "?", "?", "buffer M495 X3.6Y3O0F0A90B141.5I6J7H5\n",
                              "play /sd/gcodes/survey.cnc"]
    assert operator.check.state == "idle" and hass.states.get(TEXT).state == "unavailable"
    await requested(operator, **SCAN)             # even with the old Idle beacon
    assert len(machine.lines) == 2


async def test_operator_buttons_only_after_the_correct_check(hass, rig, machine, operator):
    # An initial request made by an agent can only be completed by a verified operator.
    machine.tool = "0,0,-1"
    args = {**SCAN, "clearance": 4.5}
    with pytest.raises(HomeAssistantError, match=REQUIRED):
        await call(hass, "start_job", **args)
    assert hass.states.get(RETRY).state == hass.states.get(CHANGE).state == "unavailable"
    assert operator.check.attributes["retry"] == "Start job after tool check"
    await operator.verify("T0")
    assert hass.states.get(RETRY).state != "unavailable" and machine.sent() == ["?"]
    await operator.call("button.press", entity_id=RETRY)
    assert machine.sent() == ["?", "?", "buffer M495 X3.6Y3O0F0A90B141.5I6J7H4.5\n",
                              "play /sd/gcodes/survey.cnc"]
    assert hass.states.get(RETRY).state == "unavailable"
    machine.state = "Tool"
    machine.tool = "0,0,2"
    beacons(rig, "Tool", 1, time.time() + 2)
    await hass.async_block_till_done()
    assert hass.states.get(CHANGE).state != "unavailable"
    with pytest.raises(HomeAssistantError, match=REQUIRED):
        await operator.call("button.press", entity_id=CHANGE)
    await operator.verify("T2")
    assert hass.states.get(RETRY).state == "unavailable"
    assert "M490.2" not in machine.sent()
    await operator.call("button.press", entity_id=CHANGE)
    assert machine.sent().count("M490.2") == 1


async def test_retry_button_cannot_survive_expiry_or_new_status(hass, rig, machine, operator):
    with patch.object(TC, "monotonic", return_value=1000) as clock:
        await requested(operator, **CUT)
        await operator.verify("T2")
        clock.return_value += TC.RETRY_SECONDS + 1
        with pytest.raises(HomeAssistantError, match="no verified job start"):
            await operator.call("button.press", entity_id=RETRY)
    assert operator.check.state == "idle" and machine.lines == []
    await requested(operator, **CUT)
    await operator.verify("T2")
    machine.tool = "1,0,-1"  # a different tool would normally prompt
    with pytest.raises(HomeAssistantError, match="tool or action changed"):
        await operator.call("button.press", entity_id=RETRY)
    assert operator.check.state == "idle" and machine.lines == []


async def test_empty_collet_and_mismatch(hass, rig, machine, operator):
    machine.tool = "5,-8.575,-1"   # remembered T5 in the empty-collet capture
    args = dict(name="survey.cnc", leveling=False)
    await requested(operator, **args)
    assert operator.check.attributes["tool"] == "T5"
    await operator.submit("empty")
    assert operator.check.state == "idle"
    code = await requested(operator, **args)
    with pytest.raises(HomeAssistantError, match="mismatch"):
        await operator.submit(f"T2 {code}")
    assert operator.check.state == "idle"
    code = await requested(operator, **args)
    with pytest.raises(HomeAssistantError, match="mismatch"):
        await operator.submit(f"T5 {(int(code) + 1) % 1000000:06d}")
    await requested(operator, **args)
    await operator.verify("T5")
    await operator.submit("cancel")
    await requested(operator, **args)
    assert operator.check.state == "awaiting" and machine.lines == []


async def test_no_automated_answer_or_other_operator(hass, rig, machine, operator, hass_owner_user):
    code = await requested(operator, **CUT)
    for ctx in (Context(), Context(parent_id="script", user_id=operator.user.id)):
        with pytest.raises(HomeAssistantError, match="signed-in operator"):
            await hass.services.async_call("text", "set_value", {"entity_id": TEXT, "value": f"T2 {code}"},
                                           context=ctx, blocking=True)
    assert operator.check.state == "awaiting"
    for ctx in (Context(), Context(user_id=hass_owner_user.id), Context(parent_id="script", user_id=operator.user.id)):
        await operator.verify("T2")
        with pytest.raises(HomeAssistantError, match="who verified"):
            await hass.services.async_call("makera_companion", "start_job", CUT, context=ctx, blocking=True)
        await requested(operator, **CUT)
    assert machine.lines == []


async def test_fresh_target_only_per_prompt(hass, rig, machine, operator):
    machine.tool = "2,-9.989,0"
    machine.state = "Tool"
    beacons(rig, "Tool", 2, time.time() + 2)
    await hass.async_block_till_done()
    rig.jobinfo.wanted = 5                  # obsolete value must not decide what to confirm
    await requested(operator, CONFIRM)
    assert operator.check.attributes["tool"] == "T0"
    await operator.verify("T0")
    machine.tool = "2,-9.989,3"             # different live prompt, even without a new beacon
    await requested(operator, CONFIRM)
    assert operator.check.attributes["tool"] == "T3" and tool_lines(machine) == []
    await operator.verify("T3")
    await operator.call(CONFIRM)
    assert tool_lines(machine) == ["M490.2"]
    await requested(operator, CONFIRM)
    await operator.verify("T3")
    t = beacons(rig, "Run", 1, time.time() + 5)
    beacons(rig, "Tool", 1, t)               # another prompt for the same number
    await requested(operator, CONFIRM)
    assert tool_lines(machine) == ["M490.2"]


async def test_both_expirations_and_cancelled_attempt(hass, rig, machine, operator):
    with patch.object(TC, "monotonic", return_value=1000) as clock:
        code = await requested(operator, **CUT)
        clock.return_value += TC.CHECK_SECONDS
        with pytest.raises(HomeAssistantError, match="no current tool check"):
            await operator.submit(f"T2 {code}")
        assert operator.check.state == "idle"
        await requested(operator, **CUT)
        await operator.verify("T2")
        clock.return_value += TC.RETRY_SECONDS
        # Monotonic expiry enforced at use even if the hub tick has not run yet.
        with pytest.raises(HomeAssistantError, match="changed while waiting"):
            await operator.call(START, **CUT)
        await requested(operator, **CUT)
        clock.return_value += TC.CHECK_SECONDS
        rig._tick(None)
        assert operator.check.state == "idle" and machine.lines == []


async def test_file_options_tool_and_position_bind_the_check(hass, rig, machine, operator):
    args = CUT
    await requested(operator, **args)
    for change in ({"overlap": True}, {"force_motion": True}, {"name": "survey.cnc"}):
        await operator.verify("T2")
        args = {**args, **change}
        await requested(operator, **args)
    for reported in ("2,-9.988,2", "1,-9.988,2"):
        await operator.verify("T2")
        machine.tool = reported
        await requested(operator, **args)
    await operator.verify("T1")
    machine.pos = "|MPos:-1,-1,-1|WPos:1,2,3"
    await requested(operator, **args)
    await operator.verify("T1")
    await call(hass, "upload_file", name="survey.cnc", content=SURVEY + "(replacement)\n")
    assert operator.check.state == "idle"
    await requested(operator, **args)
    await operator.verify("T1")
    await hass.async_add_executor_job(rig.monitor._save, "survey.cnc", GCODE.encode())
    with pytest.raises(HomeAssistantError, match="differs from the upload"):
        await operator.call(START, **args)
    assert machine.lines == []


async def test_status_or_connectivity_loss_clears_approval(hass, rig, machine, operator):
    machine.tool = "0,0.0,0"
    await requested(operator, **SCAN)
    await operator.verify("T0")
    rig.set_status(parse_status("<Idle|F:0,0,100|S:0,0,100,1|T:0,0,0|C:4,1,0,1>"))
    assert operator.check.state == "verified"
    rig.set_status(parse_status("<Idle|F:0,0,100|S:0,0,100,1|T:2,0,0|C:4,1,0,1>"))
    assert operator.check.state == "idle"
    await requested(operator, **SCAN)
    await operator.verify("T0")
    rig.tracker.last_seen = time.time() - rig.tracker.offline_s - 5
    beacons(rig, "Idle", 1, time.time())
    assert operator.check.state == "idle"
    await requested(operator, **SCAN)
    await operator.verify("T0")
    machine.tool = "3,0,-1"                 # would ordinarily prompt now
    with pytest.raises(HomeAssistantError, match="tool or action changed"):
        await operator.call(START, **SCAN)
    assert operator.check.state == "idle" and machine.lines == []


async def test_queued_retry_cannot_use_later_approval(hass, rig, machine, operator):
    await requested(operator, **CUT)
    async with rig.net_lock:
        task = asyncio.create_task(operator.call(START, **CUT))
        async with asyncio.timeout(10):
            while not rig.controls.waiting:
                await asyncio.sleep(0.01)
        await operator.verify("T2")
    with pytest.raises(HomeAssistantError, match="changed while waiting"):
        await task
    assert machine.lines == []
    # Two explicit attempts started after approval can emit only one play.
    results = await asyncio.gather(operator.call(START, **CUT), operator.call(START, **CUT),
                                   return_exceptions=True)
    assert sum(isinstance(r, HomeAssistantError) for r in results) == 1
    assert machine.lines == ["play /sd/gcodes/cut.cnc"]


async def test_failed_write_cannot_be_retried_without_new_check(hass, rig, machine, operator):
    await requested(operator, **CUT)
    await operator.verify("T2")
    with patch.object(CL.Session, "play", AsyncMock(side_effect=OSError("connection lost"))):
        with pytest.raises(HomeAssistantError, match="command failed"):
            await operator.call(START, **CUT)
    await requested(operator, **CUT)
    assert machine.lines == []


async def test_stop_after_leveling_never_sends_play(hass, rig, machine, operator):
    machine.tool = "0,0.0,-1"
    await requested(operator, **SCAN)
    await operator.verify("T0")
    original = CL.Session.console

    async def stop_after_send(session, line):
        await original(session, line)
        await rig.controls.emergency_stop()

    with patch.object(CL.Session, "console", stop_after_send):
        with pytest.raises(HomeAssistantError, match="Playback withheld"):
            await operator.call(START, **SCAN)
    assert machine.sent()[-1] == "\x18" and len(machine.lines) == 1
    assert machine.lines[0].startswith("buffer M495")
    assert operator.check.state == "idle"


async def test_block_any_untrustworthy_status(hass, rig, machine, operator):
    for field in ("|F:1,0,100", "|S:12000,12000,100,1", "|F:nan,0,100", "|H:11"):
        machine.pos = field
        with pytest.raises(HomeAssistantError):
            await operator.call(START, **CUT)
    machine.pos = ""
    for flags in (5, "1.5", "nan"):
        machine.functions = flags
        with pytest.raises(HomeAssistantError, match="manual tool changer"):
            await operator.call(START, **CUT)
    machine.functions = 1
    machine.state = "Run"
    with pytest.raises(HomeAssistantError, match="fresh Idle"):
        await operator.call(START, **CUT)
    assert operator.check.state == "idle" and machine.lines == []


async def test_start_grid_and_overrides_cannot_inherit_check(hass, rig, machine, operator):
    machine.tool = "0,0,-1"
    args = SCAN
    await requested(operator, **args)
    for change in ({"clearance": 2}, {"points_x": 3}, {"force": True}, {"force_motion": True},
                   {"overlap": True}, {"leveling": False}):
        await operator.verify("T0")
        args = {**args, **change}
        await requested(operator, **args)
    assert machine.lines == []


async def test_stop_and_estop_remain_independent(hass, rig, machine, operator):
    machine.state = "Tool"
    beacons(rig, "Tool", 2, time.time() + 1)
    await hass.async_block_till_done()
    await requested(operator, CONFIRM)
    await operator.verify("T2")
    await rig.controls.stop_job()
    assert operator.check.state == "idle"
    assert tool_lines(machine) == ["abort", "M490.2"]  # existing abort cleanup after proven file close
    assert machine.lines.index("abort") < machine.lines.index("M490.2")
    with pytest.raises(HomeAssistantError, match="not waiting"):
        await operator.call(CONFIRM)
    t = beacons(rig, "Idle", 1, time.time() + 5)
    beacons(rig, "Tool", 1, t)
    await hass.async_block_till_done()
    await requested(operator, CONFIRM)
    async with rig.net_lock:
        await rig.controls.emergency_stop()
    assert operator.check.state == "idle"
    assert machine.received[-1] == (0xA1, b"\x18")


async def test_height_map_hold_cancels_check_before_pause_beacon(hass, rig, machine, operator):
    machine.state = "Tool"
    t = beacons(rig, "Tool", 2, time.time() + 1)
    await hass.async_block_till_done()
    await requested(operator, CONFIRM)
    await operator.verify("T2")
    assert await rig.controls.hold_for_map()
    assert operator.check.state == "idle" and hass.states.get(CHANGE).state == "unavailable"
    with pytest.raises(HomeAssistantError, match="not waiting"):
        await operator.call(CONFIRM)
    assert tool_lines(machine) == ["suspend"]
    # The hold returns to the machine's Tool prompt, which needs a new check.
    machine.state = "Pause"
    rig.controls.pause_pending_until = 0.0
    t = beacons(rig, "Pause", 1, t)
    await rig.controls.resume()
    machine.state = "Tool"
    beacons(rig, "Tool", 1, t)
    await requested(operator, CONFIRM)
    assert tool_lines(machine) == ["suspend", "resume"]


async def test_sd_selection_and_action_are_distinct(hass, rig, machine, operator):
    await operator.call("select.select_option", entity_id="select.makera_z1p_sd_file", option="survey.cnc")
    await requested(operator, name="survey.cnc", leveling=False)
    await operator.verify("T2")
    with pytest.raises(HomeAssistantError, match=REQUIRED):
        await operator.call("button.press", entity_id=SD)
    assert operator.check.attributes["action"] == "Start SD file"
    await operator.verify("T2")
    await operator.call("select.select_option", entity_id="select.makera_z1p_sd_file", option="cut.cnc")
    assert operator.check.state == "idle" and machine.lines == []


async def test_refuse_unusable_live_status_and_probe_spindle(hass, rig, machine, operator):
    for tool in ("", "?,0,0", "0.5,0,0", "8888,0,0", "9999,0,0", "nan,0,0"):
        machine.tool = tool
        with pytest.raises(HomeAssistantError, match="active tool number"):
            await operator.call(START, **SCAN, force=True, force_motion=True)
    machine.tool = "0,0,-1"
    await call(hass, "upload_file", name="bad.cnc", content="S12000 M3\n" + GCODE)
    for leveling in (True, False):
        with pytest.raises(HomeAssistantError, match="spindle start with the probe"):
            await operator.call(START, name="bad.cnc", leveling=leveling, force=True, force_motion=True)
    machine.state = "Tool"
    beacons(rig, "Tool", 1, time.time() + 2)
    for target in ("", "-1", "2.7", "?", "nan", "8888", "9999"):
        machine.tool = "2,-3," + target
        with pytest.raises(HomeAssistantError, match="no valid requested tool"):
            await operator.call(CONFIRM)
    assert operator.check.state == "idle" and tool_lines(machine) == []


async def test_distinct_immediate_prompt_and_ambiguous_change(hass, rig, machine, operator):
    machine.tool = "3,-9.0,-1"
    await operator.call(START, name="cut.cnc", leveling=False)
    assert machine.lines == ["play /sd/gcodes/cut.cnc"]     # first executable operation is T2M6
    machine.lines.clear()
    for pre in ("G0 Z5\nT2M6", "T2\nM6", "T2M6 G0 Z-1", "; T2M6"):
        await call(hass, "upload_file", name="ambiguous.cnc", content=pre + "\n" + GCODE)
        await requested(operator, name="ambiguous.cnc", leveling=False)
        assert operator.check.attributes["tool"] == "T3" and machine.lines == []


async def test_no_grant_survives_reload(hass, rig, machine, operator):
    await requested(operator, **CUT)
    await operator.verify("T2")
    entry = rig.entry
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
         patch("custom_components.makera_companion.controls.Controls.start"):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert operator.check.state == "idle" and hass.states.get(TEXT).state == "unavailable"
    hub = entry.runtime_data
    hub.monitor.cache_dir = rig.monitor.cache_dir
    beacons(hub, "Idle", 1, time.time())
    await requested(operator, **CUT)
    assert machine.lines == []
