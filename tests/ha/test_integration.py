"""Integration tests against Home Assistant's test harness. Run: .venv-ha/bin/pytest"""
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.makera_companion.const import CONF_NAME, CONF_TIER2, DOMAIN
from custom_components.makera_companion.protocol import Beacon

NAME = "Makera_Z1P_000001"


def beacon(state, ip="192.0.2.10"):
    return Beacon(NAME, ip, 2222, "0", state)


async def setup(hass, options=None):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options=options or {})
    entry.add_to_hass(hass)
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, entry.runtime_data


async def test_config_flow_discovers(hass):
    with patch("custom_components.makera_companion.config_flow.discover",
               AsyncMock(return_value={NAME: ("192.0.2.10", 2222, "Idle")})):
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        assert r["type"] is FlowResultType.FORM and r["step_id"] == "user"
        choice = r["data_schema"].schema[CONF_NAME].container[0]
        with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)):
            r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_NAME: choice})
            await hass.async_block_till_done()
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["title"] == "Makera Z1 Pro (000001)"
    assert r["data"] == {CONF_NAME: NAME, "ip": "192.0.2.10", "port": 2222}


async def test_config_flow_no_beacon_manual(hass):
    with patch("custom_components.makera_companion.config_flow.discover", AsyncMock(return_value={})):
        r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert r["step_id"] == "manual" and r["errors"] == {"base": "no_beacon"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {CONF_NAME: "nope"})
    assert r["errors"] == {"base": "bad_name"}


async def test_entities_and_job(hass):
    entry, hub = await setup(hass)
    assert hass.states.get("sensor.makera_z1p_state").state == "offline"
    assert hass.states.get("binary_sensor.makera_z1p_online").state == "off"
    assert hass.states.get("event.makera_z1p_job") is not None
    assert hass.states.get("sensor.makera_z1p_progress") is None        # Tier 2 off: no entities

    events = []
    # a callback runs in the event loop, in order (a plain lambda would run in the executor)
    hass.bus.async_listen("state_changed", callback(lambda e: e.data["entity_id"] == "event.makera_z1p_job" and events.append(
        e.data["new_state"].attributes.get("event_type"))))

    t0 = time.time()
    hub.on_beacon(beacon("Idle"), t0)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.makera_z1p_state").state == "Idle"
    assert hass.states.get("binary_sensor.makera_z1p_online").state == "on"

    for i in range(80):                       # 40 s of Run at 2 Hz
        hub.on_beacon(beacon("Run"), t0 + 1 + i / 2)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.makera_z1p_job_active").state == "on"
    assert hass.states.get("sensor.makera_z1p_job_started").state not in ("unknown", "unavailable")

    hub.on_beacon(beacon("Tool"), t0 + 50)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.makera_z1p_waiting_for_tool").state == "on"
    assert hass.states.get("sensor.makera_z1p_tool_changes").state == "1"

    for i in range(60):                       # 30 s of Tool
        hub.on_beacon(beacon("Tool"), t0 + 50 + i / 2)
    for i in range(40):
        hub.on_beacon(beacon("Run"), t0 + 80 + i / 2)
    for i in range(400):                      # 200 s of Idle
        hub.on_beacon(beacon("Idle"), t0 + 100 + i / 2)
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.makera_z1p_job_active").state == "off"
    last = hass.states.get("sensor.makera_z1p_last_job_duration")
    assert float(last.state) > 1.5
    assert last.attributes["result"] == "done" and last.attributes["tool_changes"] == 1
    assert events == ["started", "tool_change", "tool_done", "finished"]

    other = Beacon("Makera_Z1P_999999", "192.0.2.11", 2222, "0", "Alarm")
    hub.on_beacon(other, t0 + 300.5)             # another machine is ignored
    await hass.async_block_till_done()
    assert hass.states.get("sensor.makera_z1p_state").state == "Idle"

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_tier2_entities_when_enabled(hass):
    with patch("custom_components.makera_companion.tier2.Tier2Poller.start"):
        entry, hub = await setup(hass, {CONF_TIER2: True})
    assert hass.states.get("sensor.makera_z1p_progress").state == "unavailable"
    hub.on_beacon(beacon("Run"), time.time())
    hub.set_status({"state": "Run", "progress": 42.0, "tool": 3, "target_tool": 3, "spindle_rpm": 12000.0})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.makera_z1p_progress").state == "42.0"
    assert hass.states.get("sensor.makera_z1p_tool").state == "3"
    assert hass.states.get("sensor.makera_z1p_feed").state == "unavailable"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_tier2_never_connects_when_off(hass):
    entry, hub = await setup(hass)
    hub.on_beacon(beacon("Run"), time.time())
    assert hub.tier2 is None and not hub.tier2_allowed()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_stops_tier2_even_if_platform_unload_fails(hass):
    with patch("custom_components.makera_companion.tier2.Tier2Poller.start"):
        entry, hub = await setup(hass, {CONF_TIER2: True})
    hub.on_beacon(beacon("Idle"), time.time())
    assert hub.tier2_allowed()
    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)):
        await hass.config_entries.async_unload(entry.entry_id)
    assert hub.stopped and not hub.tier2_allowed()


async def test_failed_setup_cleans_up(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None})
    entry.add_to_hass(hass)
    transport = type("T", (), {"closed": False, "close": lambda self: setattr(self, "closed", True)})()
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=transport)), \
         patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock(side_effect=RuntimeError("boom"))):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert transport.closed


async def test_port_in_use_is_not_ready(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None})
    entry.add_to_hass(hass)
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(side_effect=OSError(98, "in use"))):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    from homeassistant.config_entries import ConfigEntryState
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_last_seen_changes_only_on_online_and_offline(hass):
    entry, hub = await setup(hass)
    t0 = time.time() - 600
    for i in range(0, 1200):                      # 10 minutes of beacons at 2 Hz
        hub.on_beacon(beacon("Idle"), t0 + i / 2)
    first = hub.state_doc(t0 + 599)["last_seen"]
    assert first == datetime.fromtimestamp(t0, timezone.utc)      # the start of the online spell
    assert hub.state_doc(t0 + 599.5)["last_seen"] == first
    gone = hub.state_doc(t0 + 599.5 + 120)       # no beacon for 2 min (offline after 60 s)
    assert gone["online"] is False
    assert gone["last_seen"] == datetime.fromtimestamp(t0 + 599.5, timezone.utc)   # its last beacon
    hub.on_beacon(beacon("Idle"), t0 + 800)
    assert hub.state_doc(t0 + 800)["last_seen"] == datetime.fromtimestamp(t0 + 800, timezone.utc)
