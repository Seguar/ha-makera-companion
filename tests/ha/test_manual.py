"""Manual control (advanced option): exact bytes, idle-only gating, the SD file list."""
import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.makera_companion import client as CL
from custom_components.makera_companion.const import CONF_CONTROLS, CONF_MANUAL, CONF_NAME, DOMAIN

from test_controls import NAME, FakeMachine, beacons, frame, setup as setup_controls

LISTING = [b"lg12-left.cnc 81234 20261212150101", b"old.nc 100 20251101101010",
           b"sub/ 0 20261201000000", b"bad name.nc 5 20261212160000", b"lg12-topright.cnc 7000 20261212163000"]


class LsMachine(FakeMachine):
    async def handle(self, reader, writer):
        await super().handle(_Tap(reader, self, writer), writer)


class _Tap:
    """Answers 'ls -s /sd/gcodes' like the firmware: 0x83 lines, then 0x84."""
    def __init__(self, reader, m, writer):
        self.reader, self.m, self.writer = reader, m, writer

    async def read(self, n):
        chunk = await self.reader.read(n)
        if b"ls -s /sd/gcodes" in chunk:
            for line in LISTING:
                self.writer.write(frame(0x83, line))
            self.writer.write(frame(0x84, b"Load directory finished."))
        return chunk


@pytest.fixture
async def machine(socket_enabled):
    m = LsMachine()
    server = await asyncio.start_server(m.handle, "127.0.0.1", 0)
    m.port = server.sockets[0].getsockname()[1]
    async with server:
        yield m


async def setup(hass, m, manual=True):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options={CONF_CONTROLS: True, CONF_MANUAL: manual})
    entry.add_to_hass(hass)
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
         patch("custom_components.makera_companion.controls.Controls.start"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, entry.runtime_data


async def test_hidden_by_default(hass, machine):
    entry, hub = await setup_controls(hass, machine)
    assert hub.manual is None
    assert hass.states.get("button.makera_z1p_jog_x_plus") is None
    assert hass.states.get("select.makera_z1p_sd_file") is None


async def press(hass, key):
    await hass.services.async_call("button", "press", {"entity_id": f"button.makera_z1p_{key}"}, blocking=True)


async def test_manual_commands_exact_bytes(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup(hass, machine)
        beacons(hub, "Idle", 2, time.time())
        await hass.async_block_till_done()
        await press(hass, "jog_x_plus")
        await hass.services.async_call("select", "select_option",
                                       {"entity_id": "select.makera_z1p_jog_step", "option": "10"}, blocking=True)
        await hass.services.async_call("select", "select_option",
                                       {"entity_id": "select.makera_z1p_jog_speed", "option": "fast"}, blocking=True)
        await press(hass, "jog_z_minus")
        await press(hass, "jog_y_plus")
        await press(hass, "home")
        await press(hass, "park")
        await hass.services.async_call("number", "set_value",
                                       {"entity_id": "number.makera_z1p_spindle_speed", "value": 8000}, blocking=True)
        await press(hass, "spindle_on")
        await press(hass, "spindle_off")
        assert machine.sent() == ["$J X1 F0.3", "$J Z-10 F0.6", "$J Y10 F0.6", "$H", "M496.1", "M3 S8000", "M5"]
        assert hub.tracker.manual_until > time.time()


async def test_sd_list_and_start(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup(hass, machine)
        beacons(hub, "Idle", 2, time.time())
        await hass.async_block_till_done()
        assert hass.states.get("select.makera_z1p_sd_file").state == "unavailable"
        assert hass.states.get("button.makera_z1p_sd_start").state == "unavailable"
        await press(hass, "sd_refresh")
        await hass.async_block_till_done()
        st = hass.states.get("select.makera_z1p_sd_file")
        assert st.attributes["options"] == ["lg12-topright.cnc", "lg12-left.cnc", "old.nc"]   # newest first
        assert st.state == "lg12-topright.cnc"
        await hass.services.async_call("select", "select_option",
                                       {"entity_id": "select.makera_z1p_sd_file", "option": "lg12-left.cnc"},
                                       blocking=True)
        await press(hass, "sd_start")
        assert machine.sent() == ["ls -s /sd/gcodes", "play /sd/gcodes/lg12-left.cnc"]
        with pytest.raises(Exception):
            await hass.services.async_call("select", "select_option",
                                           {"entity_id": "select.makera_z1p_sd_file", "option": "../x.nc"},
                                           blocking=True)


async def test_nothing_during_a_job(hass, machine):
    with patch.object(CL, "CONTROL_PORT", machine.port):
        entry, hub = await setup(hass, machine)
        t = beacons(hub, "Idle", 2, time.time())
        machine.state = "Run"
        beacons(hub, "Run", 40, t)
        await hass.async_block_till_done()
        assert hub.tracker.job_active
        for key in ("jog_x_plus", "home", "park", "spindle_on", "spindle_off", "sd_refresh", "sd_start"):
            assert hass.states.get(f"button.makera_z1p_{key}").state == "unavailable", key
        for fn in (lambda: hub.manual.jog("X", 1), hub.manual.home, hub.manual.park,
                   hub.manual.spindle_start, hub.manual.spindle_stop, hub.manual.refresh_files):
            with pytest.raises(HomeAssistantError):
                await fn()
        assert machine.sent() == []


async def test_bad_values_rejected():
    for bad in [("A", 1, "1", "slow"), ("X", 2, "1", "slow"), ("X", 1, "5", "slow"), ("X", 1, "1", "warp")]:
        with pytest.raises(ValueError):
            CL.jog_frame(*bad)
    for bad in ["../etc", "a b.nc", "x;abort", "", "/sd/x.nc", None]:
        with pytest.raises(ValueError):
            CL.play_frame(bad)


async def test_option_in_advanced_section(hass, machine):
    entry, hub = await setup_controls(hass, machine)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    keys = {str(k) for k in form["data_schema"].schema}
    assert CONF_MANUAL not in keys and "advanced" in keys
    res = await hass.config_entries.options.async_configure(
        form["flow_id"], {**entry.options, CONF_CONTROLS: False, "advanced": {CONF_MANUAL: True}, "start_s": 30,
                          "end_s": 180, "offline_s": 60, "camera": False, "timelapse": False,
                          "timelapse_interval_s": 15, "tier2": False, "tier2_interval_job_s": 15,
                          "tier2_interval_idle_s": 60})
    assert res["data"][CONF_MANUAL] is False        # manual control needs the controls
    assert "advanced" not in res["data"]
    form = await hass.config_entries.options.async_init(entry.entry_id)
    res = await hass.config_entries.options.async_configure(
        form["flow_id"], {**{k: v for k, v in res["data"].items() if k != CONF_MANUAL}, CONF_CONTROLS: True, "advanced": {CONF_MANUAL: True}})
    assert res["data"][CONF_MANUAL] is True and "advanced" not in res["data"]


async def test_controls_split_into_sub_devices(hass, machine):
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from custom_components.makera_companion.entities import GROUPS
    entry, hub = await setup(hass, machine)                # controls + manual control
    devices, entities = dr.async_get(hass), er.async_get(hass)
    main = devices.async_get_device(identifiers={(DOMAIN, hub.name)})

    def device_of(eid):
        return devices.async_get(entities.async_get(eid).device_id)

    assert device_of("sensor.makera_z1p_state").id == main.id
    for eid, group in [("button.makera_z1p_jog_x_plus", "movement"), ("button.makera_z1p_pause", "job"),
                       ("button.makera_z1p_estop", "job"), ("number.makera_z1p_spindle_speed", "spindle"),
                       ("fan.makera_z1p_spindle_fan", "accessories"), ("light.makera_z1p_work_light", "accessories"),
                       ("switch.makera_z1p_auto_air", "accessories"), ("select.makera_z1p_jog_step", "movement")]:
        d = device_of(eid)
        assert (DOMAIN, f"{hub.name}_{group}") in d.identifiers and d.via_device_id == main.id, eid
        assert d.name == f"Makera Z1 Pro {GROUPS[group][0]}"
    every = {e.entity_id.split(".", 1)[1].removeprefix("makera_z1p_")
             for e in er.async_entries_for_config_entry(entities, entry.entry_id)}
    assert {k for _n, keys in GROUPS.values() for k in keys} <= every     # no stale keys in GROUPS


async def test_sub_devices_removed_when_controls_off(hass, machine):
    from homeassistant.helpers import device_registry as dr
    entry, hub = await setup(hass, machine)
    devices = dr.async_get(hass)
    assert len(dr.async_entries_for_config_entry(devices, entry.entry_id)) == 5
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)):
        hass.config_entries.async_update_entry(entry, options={CONF_CONTROLS: False})
        await hass.async_block_till_done()
    left = dr.async_entries_for_config_entry(devices, entry.entry_id)
    assert [d.name for d in left] == ["Makera Z1 Pro"]
