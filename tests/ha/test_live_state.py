"""The beacon only decides which buttons are offered. Each command reads the live status in its
own connection, and nothing is sent when the machine is not in the state the command needs
(0.4.5; the cases are from the 0.4.3 code audit)."""
import asyncio
import time
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.makera_companion import client as CL
from custom_components.makera_companion import controls as C
from custom_components.makera_companion import jobinfo as JI
from custom_components.makera_companion.hub import MakeraHub

from test_controls import NAME, beacons, setup as setup_controls
from test_controls import machine as plain_machine  # noqa: F401
from test_jobsteps import GCODE, STAMP, call, machine  # noqa: F401  (UploadMachine: upload, listing, progress)
from test_manual import press, setup


def commands(m):
    """What reached the machine, without the reads that change nothing."""
    return [c for c in m.lines if c not in ("progress", "M375.1")]


async def _idle(hass, m, tmp_path=None):
    if tmp_path is not None:
        hass.config.allowlist_external_dirs = {str(tmp_path)}
    entry, hub = await setup(hass, m, operator_tool_check=False)
    t = beacons(hub, "Idle", 2, time.time())
    await hass.async_block_till_done()
    return hub, t


async def _job(hass, m, state="Run"):
    """A job counted by the tracker, the machine reporting `state`."""
    entry, hub = await setup(hass, m, operator_tool_check=False)
    await hub.heightmap.stop()                   # its reads are tested in test_heightmap.py
    hub.heightmap.on_event = lambda etype: None
    hub.heightmap.start = lambda: None
    m.state = state
    t = beacons(hub, "Run", 40, time.time())
    if state != "Run":
        t = beacons(hub, state, 2, t)
    await hass.async_block_till_done()
    m.lines.clear()
    return hub, t


# ---------------------------------------------------------------- pause / resume
async def test_resume_needs_a_live_pause(hass, machine):
    """Paused from HA, the job then ended at the machine while the beacon still said Pause:
    Resume sent M3, G4 S4 and resume to an idle machine."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(JI, "READ_TRIES", 1):
        hub, t = await _job(hass, machine, "Pause")
        hub.controls.paused_rpm = 12000
        machine.state = "Idle"                       # the beacon has not said so yet
        with pytest.raises(HomeAssistantError, match="reports Idle now, not Pause"):
            await hub.controls.resume()
        assert commands(machine) == []


async def test_pause_needs_a_live_run(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(JI, "READ_TRIES", 1):
        hub, t = await _job(hass, machine)
        machine.state, machine.playing = "Idle", False
        with pytest.raises(HomeAssistantError, match="reports Idle now"):
            await hub.controls.pause()
        assert commands(machine) == [] and hub.controls.pause_pending_until == 0.0


async def test_pause_works_in_an_idle_gap_of_a_playing_file(hass, machine):
    """The firmware reports Idle between two lines when its queue is empty and the spindle is off."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(JI, "READ_TRIES", 1):
        hub, t = await _job(hass, machine)
        machine.state, machine.playing = "Idle", True
        await hub.controls.pause()
        assert commands(machine) == ["suspend"]


async def test_pause_with_a_standing_spindle_resumes_without_m3(hass, plain_machine):
    """Pause while the probe measures: Resume must not start the spindle with the probe fitted."""
    m = plain_machine
    with patch.object(CL, "CONTROL_PORT", m.port), patch.object(JI, "READ_TRIES", 1):
        entry, hub = await setup_controls(hass, m)
        m.state, m.rpm, m.target = "Run", 0.0, 12000.0          # a target is left from the last cut
        t = beacons(hub, "Run", 40, time.time())
        await hass.async_block_till_done(wait_background_tasks=True)
        await hub.controls.pause()
        assert hub.controls.paused_rpm is None and hub.controls.hold_spindle_off is True
        m.state = "Pause"
        beacons(hub, "Pause", 2, t)
        await hass.async_block_till_done()
        await asyncio.sleep(0.4)
        m.received.clear()
        await hub.controls.resume()
        assert [c for c in m.sent() if c not in ("progress", "M375.1")] == ["?", "resume"]


async def test_spindle_off_after_pause_is_retried_and_reported(hass, plain_machine):
    m = plain_machine
    with patch.object(CL, "CONTROL_PORT", m.port), patch.object(JI, "READ_TRIES", 1), \
         patch.object(C, "M5_RETRY_S", 0.01):
        entry, hub = await setup_controls(hass, m)
        m.state, m.rpm = "Run", 12000.0
        t = beacons(hub, "Run", 40, time.time())
        await hass.async_block_till_done(wait_background_tasks=True)
        await hub.controls.pause()
        m.state = "Pause"
        real, calls = hub.controls._do, []

        async def flaky(fn):
            calls.append(1)
            if len(calls) < 3:
                raise HomeAssistantError("Makera: command failed: refused")
            return await real(fn)
        m.received.clear()
        with patch.object(hub.controls, "_do", flaky), patch.object(hub.controls, "refresh", lambda quiet=False: asyncio.sleep(0)):
            await hub.controls.on_paused()
        assert len(calls) == 3 and m.sent() == ["?", "M5"]

        hub.controls.pause_pending_until = time.time() + 60

        async def dead(fn):
            raise HomeAssistantError("Makera: command failed: refused")
        with patch.object(hub.controls, "_do", dead), patch.object(hub.controls, "refresh", lambda quiet=False: asyncio.sleep(0)), \
             patch.object(MakeraHub, "report") as report:
            await hub.controls.on_paused()
        assert report.call_args[0][0] == "spindle_after_pause"


async def test_spindle_off_after_pause_is_not_sent_into_a_resumed_job(hass, plain_machine):
    """The first M5 failed, the job was resumed, the retry then stopped the spindle of a running cut."""
    m = plain_machine
    with patch.object(CL, "CONTROL_PORT", m.port), patch.object(JI, "READ_TRIES", 1), \
         patch.object(C, "M5_RETRY_S", 0.01):
        entry, hub = await setup_controls(hass, m)
        m.state, m.rpm = "Run", 12000.0
        beacons(hub, "Run", 40, time.time())
        await hass.async_block_till_done(wait_background_tasks=True)
        await hub.controls.pause()                   # the machine pauses ...
        real, calls = hub.controls._do, []

        async def flaky(fn):
            calls.append(1)
            if len(calls) < 2:
                raise HomeAssistantError("Makera: command failed: refused")
            return await real(fn)
        m.received.clear()                           # ... and is resumed at the machine: state Run
        with patch.object(hub.controls, "_do", flaky), patch.object(hub.controls, "refresh", lambda quiet=False: asyncio.sleep(0)), \
             patch.object(MakeraHub, "report") as report:
            await hub.controls.on_paused()
        assert len(calls) == 2 and m.sent() == ["?"] and not report.called


async def test_a_resume_outside_ha_forgets_the_pause_notes(hass, plain_machine):
    """HA paused with the spindle standing; the job was resumed at the machine. A later pause made
    outside HA must not be resumed without M3 because of that old note."""
    m = plain_machine
    with patch.object(CL, "CONTROL_PORT", m.port), patch.object(JI, "READ_TRIES", 1):
        entry, hub = await setup_controls(hass, m)
        m.state, m.rpm = "Run", 0.0
        t = beacons(hub, "Run", 40, time.time())
        await hass.async_block_till_done(wait_background_tasks=True)
        await hub.controls.pause()
        m.state = "Pause"
        t = beacons(hub, "Pause", 2, t)
        await hass.async_block_till_done()
        assert hub.controls.hold_spindle_off is True
        m.state, m.rpm = "Run", 12000.0              # resumed at the machine, cutting again
        t = beacons(hub, "Run", 2, t)
        assert hub.controls.hold_spindle_off is False and hub.controls.paused_rpm is None
        m.state, m.rpm = "Pause", 0.0                # paused in Studio, spindle stopped there
        beacons(hub, "Pause", 2, t)
        await hass.async_block_till_done()
        await asyncio.sleep(0.3)
        m.received.clear()
        await hub.controls.resume()
        sent = [c for c in m.sent() if c not in ("progress", "M375.1")]
        assert sent[0] == "?" and sent[1].startswith("M3 S12000") and sent[-1] == "resume"


async def test_a_status_without_the_spindle_field_is_not_a_standing_spindle(hass, plain_machine):
    m = plain_machine
    with patch.object(CL, "CONTROL_PORT", m.port), patch.object(JI, "READ_TRIES", 1):
        entry, hub = await setup_controls(hass, m)
        m.state = "Run"
        beacons(hub, "Run", 40, time.time())
        await hass.async_block_till_done(wait_background_tasks=True)
        real = CL.Session.status

        async def no_spindle(self):
            st = await real(self)
            return {k: v for k, v in st.items() if not k.startswith("spindle")} if st else st
        with patch.object(CL.Session, "status", no_spindle):
            await hub.controls.pause()
        assert hub.controls.hold_spindle_off is False


# ---------------------------------------------------------------- manual control
@pytest.mark.parametrize("key", ["jog_x_plus", "home", "park", "spindle_on"])
async def test_manual_buttons_need_a_live_idle(hass, machine, key):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        hub, t = await _idle(hass, machine)
        machine.state = "Run"                        # started at the machine a moment ago
        with pytest.raises(HomeAssistantError, match="reports Run now, not Idle"):
            await press(hass, key)
        assert commands(machine) == [] and hub.manual.spindle_on is False
        assert hub.tracker.manual_until == 0.0       # the job that started is not taken for a manual move


async def test_origin_and_upload_need_a_live_idle(hass, machine, tmp_path):
    (tmp_path / "board.cnc").write_text(GCODE)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        hub, t = await _idle(hass, machine, tmp_path)
        machine.state = "Tool"
        with pytest.raises(HomeAssistantError, match="reports Tool now"):
            await call(hass, "set_work_origin")
        with pytest.raises(HomeAssistantError, match="reports Tool now"):
            await call(hass, "upload_file", path=str(tmp_path / "board.cnc"))
        assert commands(machine) == [] and machine.files == {} and "board.cnc" not in hub.manual.plans


async def test_spindle_off_is_not_sent_into_a_playing_program(hass, machine):
    """After one manual Spindle on the button stayed available in jobs: M5 while the tool feeds."""
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(JI, "READ_TRIES", 1):
        hub, t = await _idle(hass, machine)
        machine.playing = False
        await press(hass, "spindle_on")
        assert hub.manual.spindle_on is True
        machine.state, machine.playing = "Run", True          # a program was started at the machine
        t = beacons(hub, "Run", 2, t)
        await hass.async_block_till_done()
        machine.lines.clear()
        with pytest.raises(HomeAssistantError, match="a program is playing"):
            await hub.manual.spindle_stop()
        assert "M5" not in machine.lines
        machine.playing = False                               # a jog with the spindle on: no program
        await hub.manual.spindle_stop()
        assert machine.lines[-1] == "M5" and hub.manual.spindle_on is False


async def test_spindle_on_note_ends_with_an_alarm(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        hub, t = await _idle(hass, machine)
        await press(hass, "spindle_on")
        machine.state, machine.halt = "Alarm", 1
        beacons(hub, "Alarm", 2, t)
        await hass.async_block_till_done()
        assert hub.manual.spindle_on is False


# ---------------------------------------------------------------- a job HA started itself
async def test_pause_and_stop_work_right_after_own_start(hass, machine, tmp_path):
    """The tracker counts a job after start_s (30 s) of running. Until then only the emergency
    stop worked on a program HA had started itself."""
    (tmp_path / "board.cnc").write_text(GCODE)
    with patch.object(CL, "CONTROL_PORT", machine.port), patch.object(JI, "READ_TRIES", 1):
        hub, t = await _idle(hass, machine, tmp_path)
        await call(hass, "upload_file", path=str(tmp_path / "board.cnc"))
        await call(hass, "start_job", name="board.cnc", leveling=False, force=True)
        machine.state = "Run"
        t = beacons(hub, "Run", 3, time.time())
        await hass.async_block_till_done()
        assert not hub.tracker.job_active
        assert hub.controls.can("pause") and hub.controls.can("stop")
        assert hass.states.get("button.makera_z1p_stop").state != "unavailable"
        machine.lines.clear()
        await hub.controls.pause()
        assert commands(machine) == ["suspend"]
        hub.controls.pause_pending_until = 0.0
        machine.lines.clear()
        await hub.controls.stop_job()
        assert commands(machine)[0] == "abort"
        assert not hub.controls.can("stop")           # the note ends with the Stop

        hub.manual.play_until = time.time() + 40      # a short program that ended by itself
        machine.state = "Idle"
        t = beacons(hub, "Run", 2, t)
        t = beacons(hub, "Idle", 2, t)                # one quiet moment is not the end of the program
        assert hub.manual.play_until
        beacons(hub, "Idle", 6, t)
        assert hub.manual.play_until == 0.0


# ---------------------------------------------------------------- the file on the SD card
async def test_start_refused_when_the_sd_file_is_not_the_checked_one(hass, machine, tmp_path):
    """The area for leveling and the G-code for the checks come from HA's copy, by name. A file
    sent again from Makera Studio under that name was leveled and checked as the old program."""
    (tmp_path / "board.cnc").write_text(GCODE)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        hub, t = await _idle(hass, machine, tmp_path)
        await call(hass, "upload_file", path=str(tmp_path / "board.cnc"))
        assert hub.manual.sd["board.cnc"] == (len(GCODE), STAMP)
        machine.files["/sd/gcodes/board.cnc"] = GCODE.replace("X110", "X999").encode()    # same size
        machine.stamps["/sd/gcodes/board.cnc"] = "20261214130000"
        machine.lines.clear()
        with pytest.raises(HomeAssistantError, match="is not the file Home Assistant has a copy of"):
            await call(hass, "start_job", name="board.cnc")
        assert commands(machine) == []
        assert "board.cnc" not in hub.manual.plans and hub.monitor._read_cached("board.cnc") is None
        with pytest.raises(HomeAssistantError, match="upload the file"):       # now an unknown file
            await call(hass, "start_job", name="board.cnc")
        machine.stamps.clear()
        await call(hass, "upload_file", path=str(tmp_path / "board.cnc"))
        res = await call(hass, "start_job", name="board.cnc")
        assert res["leveling"].startswith("buffer M495")


async def test_start_compares_the_size_when_the_time_is_not_known(hass, machine, tmp_path):
    """A copy from before 0.4.5 (or fetched by the monitor) has no recorded time."""
    (tmp_path / "board.cnc").write_text(GCODE)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        hub, t = await _idle(hass, machine, tmp_path)
        await call(hass, "upload_file", path=str(tmp_path / "board.cnc"))
        hub.manual.sd.clear()
        machine.files["/sd/gcodes/board.cnc"] = (GCODE + "G1 X5 Y5\n").encode()
        machine.lines.clear()
        with pytest.raises(HomeAssistantError, match="is not the file Home Assistant has a copy of"):
            await call(hass, "start_job", name="board.cnc", leveling=False, force=True)
        assert commands(machine) == []


async def test_failed_upload_forgets_the_old_file(hass, machine, tmp_path):
    (tmp_path / "board.cnc").write_text(GCODE)
    with patch.object(CL, "CONTROL_PORT", machine.port):
        hub, t = await _idle(hass, machine, tmp_path)
        await call(hass, "upload_file", path=str(tmp_path / "board.cnc"))
        assert "board.cnc" in hub.manual.plans

        async def broken(self, name, data, keep_going=None, progress=None):
            raise CL.TransferError("no request from the machine")
        with patch.object(CL.Session, "upload", broken), pytest.raises(HomeAssistantError, match="upload failed"):
            await call(hass, "upload_file", path=str(tmp_path / "board.cnc"))
        assert "board.cnc" not in hub.manual.plans and "board.cnc" not in hub.manual.sd
        assert hub.monitor._read_cached("board.cnc") is None


# ---------------------------------------------------------------- emergency stop
async def test_estop_does_not_need_a_fresh_beacon(hass, plain_machine):
    m = plain_machine
    with patch.object(CL, "CONTROL_PORT", m.port):
        entry, hub = await setup_controls(hass, m)
        beacons(hub, "Run", 4, time.time() - 600)          # the last beacon is ten minutes old
        hub._tick(None)
        await hass.async_block_till_done()
        assert hub.tracker.state == "offline" and not hub.controls_allowed()
        assert hub.controls.can("estop")
        assert hass.states.get("button.makera_z1p_estop").state != "unavailable"
        m.received.clear()
        await hub.controls.emergency_stop()
        assert (0xA1, b"\x18") in m.received


async def test_estop_tries_again_when_the_connection_is_refused(hass, plain_machine):
    m = plain_machine
    with patch.object(CL, "CONTROL_PORT", m.port):
        entry, hub = await setup_controls(hass, m)
        beacons(hub, "Run", 4, time.time())
        real, calls = asyncio.open_connection, []

        async def busy_once(*args, **kw):
            calls.append(1)
            if len(calls) == 1:
                raise ConnectionRefusedError("another connection is still open")
            return await real(*args, **kw)
        m.received.clear()
        with patch.object(asyncio, "open_connection", busy_once):
            await hub.controls.emergency_stop()
        assert len(calls) == 2 and (0xA1, b"\x18") in m.received
        assert hub.controls.estop_until == 0.0


async def test_other_connections_stand_back_for_an_estop(hass, plain_machine):
    m = plain_machine
    with patch.object(CL, "CONTROL_PORT", m.port):
        entry, hub = await setup_controls(hass, m)
        beacons(hub, "Run", 4, time.time())
        assert hub.controls_allowed()
        hub.controls.estop_until = time.time() + 3
        assert not hub.controls_allowed() and not hub.tier2_allowed() and not hub.z1_allowed()
        assert hub.estop_allowed()
        hub.controls.estop_until = 0.0
        assert hub.controls_allowed()


# ---------------------------------------------------------------- the stored state
async def test_failed_setup_does_not_overwrite_the_store(hass, plain_machine, hass_storage):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from custom_components.makera_companion.const import CONF_CONTROLS, CONF_NAME, DOMAIN
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options={CONF_CONTROLS: True})
    entry.add_to_hass(hass)
    key = f"{DOMAIN}.{entry.entry_id}"
    saved = {"zlog": [], "saved_at": time.time() - 3600, "last_timelapse": None,
             "tracker": {"run_seconds": 360000.0, "last_job": {"result": "done", "duration_min": 42.0}}}
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": saved}
    with patch("custom_components.makera_companion.hub.Store.async_load", side_effect=OSError("disk")):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert hass_storage[key]["data"]["tracker"]["run_seconds"] == 360000.0
