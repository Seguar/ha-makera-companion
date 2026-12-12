"""Makera Z1 / Z1 Pro desktop CNC: state, jobs and tool changes from the machine's UDP beacon.

Read-only unless the user turns options on: Tier 2 sends only the '?' status query; 'controls'
adds job pause / resume / stop and accessories; the advanced 'manual' option adds jog, home,
park, spindle and starting a file, only while the machine is idle. All commands are fixed
strings built in client.py."""
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import services
from .const import DOMAIN
from .entity import device_info
from .hub import MakeraHub

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.EVENT, Platform.CAMERA,
             Platform.BUTTON, Platform.LIGHT, Platform.FAN, Platform.SWITCH,
             Platform.SELECT, Platform.NUMBER, Platform.IMAGE]

type MakeraConfigEntry = ConfigEntry[MakeraHub]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config) -> bool:
    services.async_register(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MakeraConfigEntry) -> bool:
    hub = MakeraHub(hass, entry)
    try:
        await hub.async_load()
        await hub.async_listen()
        entry.runtime_data = hub
        main = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, **device_info(hub.name))
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _tidy_subdevices(hass, entry, hub.name, main.id)
        await hub.async_start()          # beacons and Tier 2 only once the entities exist
    except BaseException:
        await hub.async_stop()
        raise
    entry.async_on_unload(entry.add_update_listener(_reload_on_options))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: MakeraConfigEntry) -> bool:
    await entry.runtime_data.async_stop()   # stop listening and Tier 2 first, whatever happens next
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _tidy_subdevices(hass, entry, name, main_id):
    """Control sub-devices: linked to the machine's device; one whose entities are no longer
    provided (option turned off) is removed, with those entities."""
    devices, entities = dr.async_get(hass), er.async_get(hass)
    for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
        if (DOMAIN, name) in device.identifiers:
            continue
        live = [e for e in er.async_entries_for_device(entities, device.id, include_disabled_entities=True)
                if e.disabled_by or ((st := hass.states.get(e.entity_id)) and not st.attributes.get("restored"))]
        if not live:                               # only leftovers that this setup no longer provides
            devices.async_update_device(device.id, remove_config_entry_id=entry.entry_id)
        elif device.via_device_id != main_id:      # shown under the machine (DeviceInfo's via_device
            devices.async_update_device(device.id, via_device_id=main_id)   # is deprecated in 2026.12)


async def _reload_on_options(hass: HomeAssistant, entry: MakeraConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
