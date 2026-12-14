"""Motion guard: machine.json switches it on; start_job, jogs and the safe moves are checked from
the machine's real position (the fake machine reports MPos/WPos)."""
import json
import time
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import controls as CT
from custom_components.makera_companion import guard as G

from test_controls import beacons
from test_jobsteps import _idle, call, machine  # noqa: F401  (fixture)
from test_manual import setup

WCO, ZOFF = (-189.74, -194.23), -60.0
MODEL = {"safe_top_mz": -4.0, "keepouts": [{"name": "tool sensor", "x": -11.4, "y": -13.3, "r": 10.0}]}
PROGRAM = ("(T3: V-bit 30 deg)\nG90 G94 G17 G21\nG0 Z5.0\nM5\nT3M6\nS13000 M3\nG54\nG0 Z5.0\n"
           "G0 X57.4741 Y128.0741\nG0 Z1.00\nG1 Z-0.0300 F100\nG1 X57.4741 Y126.6580 F300\nG0 Z5.0\nM30\n")


def at(m, mx, my, mz):
    m.pos = (f"|MPos:{mx:.4f},{my:.4f},{mz:.4f},0.0000,0.0000"
             f"|WPos:{mx - WCO[0]:.4f},{my - WCO[1]:.4f},{mz - ZOFF:.4f},0.0000,0.0000")


def park(m):
    at(m, -11.6, -14.6, -3.0)


def over_board(m):
    at(m, WCO[0] + 50, WCO[1] + 75, -1.0)


async def svc(hass, service, **data):
    return await hass.services.async_call("makera_companion", service, data, blocking=True, return_response=True)


@pytest.fixture
def model_file(tmp_path):
    path = tmp_path / "machine.json"
    path.write_text(json.dumps(MODEL))
    with patch.object(G.Guard, "_path", lambda self: str(path)), \
            patch.object(G, "PICTURE_DIR", str(tmp_path / "motion")):
        yield path


def refusals(hass):
    st = hass.states.get("event.makera_z1p_job")
    return st.attributes.get("event_type") == "motion_refused" and st.attributes.get("reason")


async def test_off_without_machine_json(hass, machine, tmp_path):
    with patch.object(CL, "CONTROL_PORT", machine.port), \
            patch.object(G.Guard, "_path", lambda self: str(tmp_path / "none.json")):
        entry, hub = await _idle(hass, machine, tmp_path)
        with pytest.raises(HomeAssistantError, match="motion guard is off"):
            await svc(hass, "safe_move_to", x=10, y=20)
        assert machine.lines == []
        assert hass.states.get("sensor.makera_z1p_motion_guard").state == "off"


async def test_sensor_on_from_the_start(hass, machine, tmp_path, model_file):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        assert hass.states.get("sensor.makera_z1p_motion_guard").state == "on"
        assert machine.received == []                                     # reading the file sends nothing


async def test_safe_move_to(hass, machine, tmp_path, model_file):
    park(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        res = await svc(hass, "safe_move_to", x=10, y=20)
        assert res["lowered"] is True
        assert machine.lines == ["G53 G0 Z-1.000", "G90 G54 G0 X10.0000 Y20.0000", "G90 G54 G0 Z5.0000"]
        machine.lines.clear()
        res = await svc(hass, "safe_move_to", x=-30, y=20)                  # off the board: stays up
        assert res["lowered"] is False and machine.lines == ["G53 G0 Z-1.000", "G90 G54 G0 X-30.0000 Y20.0000"]
        machine.lines.clear()
        with pytest.raises(HomeAssistantError, match="safe_lower"):
            await svc(hass, "safe_move_to", x=10, y=20, z_above_work=0.5)    # below the rapid floor
        assert machine.lines == []
        await hass.async_block_till_done()
        assert hass.states.get("sensor.makera_z1p_motion_guard").state == "on"


async def test_safe_lower(hass, machine, tmp_path, model_file):
    park(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        with pytest.raises(HomeAssistantError, match="keep-out 'tool sensor'"):
            await svc(hass, "safe_lower", z=0, step=2)
        await hass.async_block_till_done()
        assert "tool sensor" in refusals(hass)
        assert machine.lines == []
        over_board(machine)                                                 # work Z 59 over the board
        res = await svc(hass, "safe_lower", z=0, step=2)
        assert res["work_z"] == 57.0 and machine.lines == ["G90 G54 G1 Z57.0000 F50"]
        with pytest.raises(HomeAssistantError, match="feed"):
            await svc(hass, "safe_lower", z=0, feed=500)
        with pytest.raises(HomeAssistantError, match="deepest"):
            await svc(hass, "safe_lower", z=-5)


async def test_a_standing_tool_is_not_lowered_into_the_board(hass, machine, tmp_path, model_file):
    """Below work Z0 a tool that does not turn is pushed into the board, by a jog as by safe_lower."""
    at(machine, WCO[0] + 50, WCO[1] + 75, ZOFF + 0.5)                       # over the board, work Z 0.5
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        with pytest.raises(HomeAssistantError, match="the spindle is not turning"):
            await svc(hass, "safe_lower", z=-0.2)
        with pytest.raises(HomeAssistantError, match="the spindle is not turning"):
            await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_jog_z_minus"},
                                           blocking=True)                   # 1 mm down: to work Z -0.5
        assert machine.lines == []
        await svc(hass, "safe_lower", z=0)                                  # to the surface: allowed
        machine.lines.clear()
        machine.spindle = "12000,12000"                                     # a manual plunge cut
        await svc(hass, "safe_lower", z=-0.2)
        assert machine.lines == ["G90 G54 G1 Z-0.2000 F50"]


async def test_start_job_checks_the_program(hass, machine, tmp_path, model_file):
    park(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        await call(hass, "upload_file", content=PROGRAM, name="lg.cnc")
        machine.lines.clear()
        with pytest.raises(HomeAssistantError, match=r"line 3 'G0 Z5.0': a descent at MPos\(-11.6,-14.6\)"):
            await call(hass, "start_job", name="lg.cnc", leveling=False)    # from park: onto the sensor
        assert machine.lines == [] and not hub.tracker.job_active
        res = await call(hass, "start_job", name="lg.cnc")                  # leveling: starts over the board
        assert machine.lines[-1] == "play /sd/gcodes/lg.cnc" and res["leveling"]


async def test_motion_check_picture(hass, machine, tmp_path, model_file):
    park(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        assert hass.states.get("image.makera_z1p_motion_check").state == "unavailable"
        await call(hass, "upload_file", content=PROGRAM, name="lg.cnc")
        machine.lines.clear()
        with pytest.raises(HomeAssistantError, match="line 3"):
            await call(hass, "start_job", name="lg.cnc", leveling=False)
        await hass.async_block_till_done()
        ev = hass.states.get("event.makera_z1p_job").attributes
        assert ev["event_type"] == "motion_refused" and ev["picture"].endswith(".png")
        with open(ev["picture"], "rb") as f:
            assert f.read(8) == b"\x89PNG\r\n\x1a\n"
        img = hass.states.get("image.makera_z1p_motion_check")
        assert img.state != "unavailable" and img.attributes["passed"] is False
        assert img.attributes["action"] == "start lg.cnc" and "line 3" in img.attributes["reason"]

        # the dry run: reads the status only, nothing is sent
        res = await call(hass, "check_job", name="lg.cnc", leveling=False)
        assert res["passed"] is False and res["line"] == 3 and machine.lines == []
        res = await call(hass, "check_job", name="lg.cnc")
        assert res["passed"] is True and res["min_z"] == -0.03 and res["picture"].endswith(".png")
        assert res["tool_check"] == {"when": "at_prompt", "tool": "T0"}
        assert hass.states.get("sensor.makera_z1p_tool_check").state == "idle"
        assert machine.lines == [] and not hub.tracker.job_active
        await hass.async_block_till_done()
        img = hass.states.get("image.makera_z1p_motion_check")
        assert img.attributes["passed"] is True and img.attributes["action"] == "check lg.cnc"
        with pytest.raises(HomeAssistantError, match="upload the file"):
            await call(hass, "check_job", name="other.cnc")

        # a passed start draws its picture after 'play'
        await call(hass, "start_job", name="lg.cnc")
        await hass.async_block_till_done()
        assert hass.states.get("image.makera_z1p_motion_check").attributes["action"] == "start lg.cnc"
        assert hass.states.get("image.makera_z1p_motion_check").attributes["passed"] is True


async def test_cancel_only_preview(hass, machine, tmp_path, model_file, operator):
    park(machine)
    machine.tool = "0,0.0,-1"
    with patch.object(CL, "CONTROL_PORT", machine.port):
        _, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        await call(hass, "upload_file", content=PROGRAM, name="lg.cnc")
        machine.received.clear()
        args = dict(name="lg.cnc", test_cancel=True)
        result = await call(hass, "check_job", **args)
        assert result["passed"] and result["tool_check"]["test_only"]
        assert operator.check.state == "awaiting" and operator.check.attributes["test_only"]
        assert operator.check.attributes["tool"] == "T0" and "code" not in operator.check.attributes
        assert "retry" not in operator.check.attributes
        assert hass.states.get("button.makera_z1p_start_after_check").state == "unavailable"
        assert hub.manual.tool_check.pending.request.start is None
        await operator.submit("cancel")
        assert operator.check.state == "idle" and not hub.tracker.job_active
        assert hass.states.get("text.makera_z1p_physical_tool").state == "unavailable"
        assert machine.sent() == ["?"]

        await call(hass, "check_job", **args)
        with pytest.raises(HomeAssistantError, match="cannot verify"):
            await operator.submit("T0 000000")
        assert operator.check.state == "idle" and machine.sent() == ["?", "?"]
        await call(hass, "check_job", **args)
        with pytest.raises(HomeAssistantError, match="cancelled the test"):
            await operator.call("makera_companion.start_job", name="lg.cnc")
        assert operator.check.state == "idle" and not machine.lines
        with pytest.raises(HomeAssistantError, match="physical tool check"):
            await operator.call("makera_companion.start_job", name="lg.cnc")
        pending = hub.manual.tool_check.pending
        with pytest.raises(HomeAssistantError, match="no open tool check"):
            await call(hass, "check_job", **args)
        assert hub.manual.tool_check.pending is pending and pending.code and not pending.test_only
        await operator.submit("cancel")
        assert not machine.lines and not hub.tracker.job_active
        assert all(x == "?" for x in machine.sent())


async def test_cancel_preview_requires_pass_and_prestart(hass, machine, tmp_path, model_file, operator):
    park(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        _, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        await call(hass, "upload_file", content=PROGRAM, name="lg.cnc")
        machine.received.clear()
        args = dict(name="lg.cnc", test_cancel=True)
        result = await call(hass, "check_job", **args)
        assert result["passed"] and result["tool_check"]["when"] == "at_prompt"
        assert operator.check.state == "idle"
        result = await call(hass, "check_job", leveling=False, **args)
        assert not result["passed"] and operator.check.state == "idle"
        assert machine.sent() == ["?", "?"]


async def test_dry_run_and_status_change_during_simulation(hass, machine, tmp_path, model_file, operator):
    park(machine)
    machine.tool = "0,0.0,-1"
    with patch.object(CL, "CONTROL_PORT", machine.port):
        _, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        await call(hass, "upload_file", content=PROGRAM, name="lg.cnc")
        result = await call(hass, "check_job", name="lg.cnc")
        assert result["tool_check"] == {"when": "before_start", "tool": "T0", "same_tool_override": False}
        assert operator.check.state == "idle" and machine.lines == []
        with pytest.raises(HomeAssistantError, match="physical tool check"):
            await call(hass, "start_job", name="lg.cnc")
        await operator.verify("T0")
        original = hub.manual.guard.check_program

        def changes_during_check(*args):
            result = original(*args)
            machine.tool = "1,-3.0,-1"
            return result

        with patch.object(hub.manual.guard, "check_program", changes_during_check):
            with pytest.raises(HomeAssistantError, match="status changed during simulation"):
                await operator.call("makera_companion.start_job", name="lg.cnc")
        assert operator.check.state == "idle" and machine.lines == []
        assert not hub.manual.guard.cuts.rows


async def test_start_job_force_motion_and_unknown_file(hass, machine, tmp_path, model_file, operator):
    park(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        with pytest.raises(HomeAssistantError, match="needs the file's G-code"):
            await call(hass, "start_job", name="other.cnc", leveling=False)
        machine.files["/sd/gcodes/other.cnc"] = b"G1 X1\n"            # on the card, never seen by HA
        with pytest.raises(HomeAssistantError, match="physical tool check"):
            await call(hass, "start_job", name="other.cnc", leveling=False, force_motion=True)
        await operator.verify("T2")
        assert machine.lines == []
        await operator.call("makera_companion.start_job", name="other.cnc", leveling=False, force_motion=True)
        assert machine.lines == ["play /sd/gcodes/other.cnc"]


async def test_jog(hass, machine, tmp_path, model_file):
    park(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        await hass.services.async_call("select", "select_option",
                                       {"entity_id": "select.makera_z1p_jog_step", "option": "10"}, blocking=True)
        with pytest.raises(HomeAssistantError, match="keep-out 'tool sensor'"):
            await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_jog_z_minus"},
                                           blocking=True)
        assert not any(x.startswith("$J") for x in machine.lines)
        await hass.services.async_call("button", "press", {"entity_id": "button.makera_z1p_jog_z_plus"},
                                       blocking=True)
        assert machine.lines[-1].startswith("$J Z10")


async def test_set_board(hass, machine, tmp_path, model_file):
    park(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await _idle(hass, machine, tmp_path)
        res = await svc(hass, "set_board", name="small", width=80, height=100)
        assert res["machine_rect"] == [round(WCO[0], 4), round(WCO[1], 4), round(WCO[0] + 80, 4), round(WCO[1] + 100, 4)]
        assert hub.manual.guard.snapshot()["name"] == "small"
        machine.lines.clear()
        res = await svc(hass, "safe_move_to", x=90, y=20)                   # past the 80 mm board
        assert res["lowered"] is False


def test_console_allow_list():
    for ok in ("G53 G0 Z-1.000", "G90 G54 G0 X10.0000 Y-20.5000", "G90 G54 G0 Z5.0000",
               "G90 G54 G1 Z0.1000 F50", "M490.2", "G10L20P0 X0.0000 Y0.0000", "buffer M495 X0Y0O0F0A10B10I3J3H5\n"):
        CL.console_frame(ok)
    for bad in ("G0 Z5", "G1 X1 Y1", "M498.2", "G90 G54 G0 Z5.0000\nM498.2", "G53 G0 Z-1.000 X5", "$X"):
        with pytest.raises(ValueError):
            CL.console_frame(bad)


async def test_cut_history(hass, machine, tmp_path, model_file):
    park(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        _, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        guard = hub.manual.guard
        await call(hass, "upload_file", content=PROGRAM, name="cut.cnc")
        result = await svc(hass, "check_job", name="cut.cnc")
        assert result["passed"] and result["unknown_width"] == ["T3"]
        assert guard.snapshot() is None
        await svc(hass, "start_job", name="cut.cnc")
        saved = json.loads(json.dumps(guard.snapshot()))
        assert saved["cuts"]
        guard.restore(saved)
        assert guard.board is None
        machine.lines.clear()
        assert "overlap" in (await svc(hass, "check_job", name="cut.cnc"))["reason"]
        with pytest.raises(HomeAssistantError, match="overlap"):
            await svc(hass, "start_job", name="cut.cnc")
        assert (await svc(hass, "check_job", name="cut.cnc", overlap=True))["passed"]
        assert machine.lines == []
        await svc(hass, "start_job", name="cut.cnc", overlap=True)
        assert machine.lines[-1] == "play /sd/gcodes/cut.cnc"
        await svc(hass, "set_board", name="one")
        assert not guard.cuts.rows
        await svc(hass, "start_job", name="cut.cnc")
        named = guard.snapshot()
        await svc(hass, "set_board", name="one")
        assert guard.snapshot()["cuts"] == named["cuts"]
        await svc(hass, "set_board", name="one", clear=True)
        assert not guard.cuts.rows
        guard.restore(named)
        assert guard.cuts.rows
        await svc(hass, "set_board", name="two")
        assert not guard.cuts.rows
        await hass.async_block_till_done()


# The first below-zero feed follows the probe, tool prompt, spin-up and an air pass.
LADDER = ("G90 G21\nG0 Z5\nM5\nT6M6\nM3 S12000\nG0 X20 Y20\nG1 Z0 F60\nG1 X21\n"
          "\nG1 Z-0.02\nG1 X22\nG0 Z5\nG0 X60 Y60\nG1 Z-0.04\nG1 X61\nG0 Z5\nM5\nM30\n")


async def start_ladder(hass, machine, tmp_path, run_s=35):
    park(machine)
    machine.tool = "0,0.0,-1"
    _, hub = await setup(hass, machine, operator_tool_check=False)
    beacons(hub, "Idle", 1, time.time())
    hub.heightmap.on_event = lambda event: None  # trigger the hold explicitly, without an SD or grid fetch
    hub.monitor.on_state = lambda state: None
    hub.manual.guard._draw = lambda *args: (None, None)
    hub.monitor.cache_dir = str(tmp_path / "gcode")
    await svc(hass, "set_board", name="coupon")
    await call(hass, "upload_file", content=LADDER, name="board.cnc")
    await svc(hass, "start_job", name="board.cnc", points_x=9, points_y=5)
    machine.state = "Run"
    beacons(hub, "Run", run_s, time.time())
    return hub


@pytest.mark.parametrize("progress", ["|P:4,30,180", ""])
async def test_stop_at_gated_first_tool_allows_retry(hass, machine, tmp_path, model_file, progress):
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(CT, "ABORT_CHECK_S", 0.01):
        hub = await start_ladder(hass, machine, tmp_path)
        machine.state, machine.tool = "Tool", "0,0.0,6"
        machine.pos += progress
        beacons(hub, "Tool", 1, time.time() + 36)
        assert await hub.controls.hold_for_map() and hub.controls.hold_in_tool
        await hub.controls.stop_job()
        assert "abort" in machine.lines and machine.lines[-1] == "M490.2"
        machine.state, machine.tool = "Idle", "0,0.0,-1"
        park(machine)
        beacons(hub, "Idle", 1, time.time() + 38)
        assert not hub.tracker.job_active
        assert (await svc(hass, "check_job", name="board.cnc"))["passed"]
        guard = hub.manual.guard
        assert guard.board["name"] == "coupon" and not guard.snapshot()["cuts"]
        await svc(hass, "start_job", name="board.cnc", points_x=9, points_y=5)
        assert machine.lines.count("play /sd/gcodes/board.cnc") == 2
        await hass.async_block_till_done()


async def test_partial_stop_keeps_only_played_cuts(hass, machine, tmp_path, model_file):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        hub = await start_ladder(hass, machine, tmp_path)
        guard = hub.manual.guard
        assert not guard.cuts.rows and guard.protected.rows
        hub.set_status(dict(state="Run", tool=6, played_lines=10, wpos_z=-0.02, spindle_rpm=12000))
        # The line at file closure can be later than the last poll. Percent includes lookahead.
        machine.state, machine.tool = "Idle", "6,0,-1"
        machine.pos += "|P:11,100,201"
        await hub.controls.stop_job()
        sent = machine.sent()
        assert sent[sent.index("abort"):][:3] == ["abort", "progress", "?"]
        beacons(hub, "Idle", 1, time.time() + 36)
        assert guard.cuts.rows and guard.pending is None
        saved = json.loads(json.dumps(hub._store_data()["board"]))
        guard.restore(saved)
        park(machine)
        for x, y, passed in ((21, 20, False), (60, 60, True)):
            cut = f"T6M6\nM3 S12000\nG0 X{x} Y{y}\nG1 Z-0.05\nG1 X{x+1}\nG0 Z5\nM5\nM30\n"
            await call(hass, "upload_file", content=cut, name="test.cnc")
            result = await svc(hass, "check_job", name="test.cnc")
            assert result["passed"] is passed
            if not passed:
                assert "overlaps" in result["reason"]
        assert guard.snapshot() == saved


@pytest.mark.parametrize("case", ["still_playing", "no_line", "older_line", "lost", "other_file", "finished"])
async def test_uncertain_stop_keeps_protection(hass, machine, tmp_path, model_file, case):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        hub = await start_ladder(hass, machine, tmp_path)
        guard = hub.manual.guard
        saved = guard.snapshot()
        assert saved["cuts"]
        if case == "lost":
            hub.manual.disconnected()
        if case == "other_file":
            hub.jobinfo.set_file("/sd/gcodes/other.cnc")
        if case == "finished":
            hub.tracker.end_soon()
            beacons(hub, "Idle", 1, time.time() + 36)
            assert guard.pending is None and guard.cuts.rows
        else:
            if case == "older_line":
                hub.set_status(dict(state="Run", played_lines=11))
            machine.abort_works = case != "still_playing"
            machine.state = "Idle"
            if case != "no_line":
                machine.pos += "|P:3,10,120"
            await hub.controls.stop_job()
            beacons(hub, "Idle", 1, time.time() + 36)
        assert guard.snapshot() == saved and guard.pending is None
        await hass.async_block_till_done()


async def test_later_stop_cannot_trim_short_job(hass, machine, tmp_path, model_file):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        hub = await start_ladder(hass, machine, tmp_path, run_s=5)
        guard = hub.manual.guard
        saved = guard.snapshot()
        assert saved["cuts"] and not hub.tracker.job_active
        t = beacons(hub, "Idle", 25, time.time() + 5)
        assert not guard.pending and guard.cuts.rows
        beacons(hub, "Run", 35, t)
        machine.state = "Idle"
        machine.pos += "|P:2,12,40"
        await hub.controls.stop_job()
        assert guard.snapshot() == saved
        await hass.async_block_till_done()


async def test_failed_play_and_obstacle(hass, machine, tmp_path, model_file):
    over_board(machine)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        _, hub = await _idle(hass, machine, tmp_path)
        hub.monitor.cache_dir = str(tmp_path / "gcode")
        await call(hass, "upload_file", content="G0 Z5\nG0 X50 Y75\nG1 X120 Y75\n", name="travel.cnc")
        await call(hass, "upload_file", content=PROGRAM, name="cut.cnc")
        with patch.object(CL.Session, "play", side_effect=OSError("play failed")):
            with pytest.raises(HomeAssistantError, match="play failed"):
                await svc(hass, "start_job", name="cut.cnc")
        assert hub.manual.guard.snapshot() is None
        clamp = dict(name="clamp", x0=-85, x1=-84, y0=-120, y1=-119, top_mz=-56)
        config = dict(MODEL, off_board="clear", obstacles=[clamp])
        await hass.async_add_executor_job(model_file.write_text, json.dumps(config))
        result = await svc(hass, "check_job", name="travel.cnc", leveling=False)
        assert not result["passed"] and "clamp" in result["reason"]
        clamp["top_mz"] = -58
        await hass.async_add_executor_job(model_file.write_text, json.dumps(config))
        assert (await svc(hass, "check_job", name="travel.cnc", leveling=False))["passed"]
