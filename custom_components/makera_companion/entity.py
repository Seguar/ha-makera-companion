"""Shared entity base: push updates from the hub, entity ids from the contract in entities.py."""
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, MANUFACTURER
from .entities import GROUP_OF, GROUPS, OBJECT_PREFIX


def model_of(name: str) -> str:
    return "Z1 Pro" if name.startswith("Makera_Z1P") else "Z1"


def device_info(name, group=None):
    """The machine's device, or one of its control sub-devices (entities.GROUPS)."""
    model = model_of(name)
    if group is None:
        return DeviceInfo(identifiers={(DOMAIN, name)}, name=f"Makera {model}", manufacturer=MANUFACTURER,
                          model=model, serial_number=name.rsplit("_", 1)[-1])
    return DeviceInfo(identifiers={(DOMAIN, f"{name}_{group}")}, name=f"Makera {model} {GROUPS[group][0]}",
                      manufacturer=MANUFACTURER, model=model)     # linked to the machine in __init__


class MakeraEntity(Entity):
    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, hub, platform, key, name, extra):
        self.hub = hub
        self.key = key
        self._attr_name = name
        self._attr_unique_id = f"{hub.name}_{key}"
        self.entity_id = f"{platform}.{OBJECT_PREFIX}_{key}"
        self._attr_icon = extra.get("icon")
        self._attr_entity_registry_enabled_default = extra.get("enabled", True)
        if extra.get("category") == "diagnostic":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_device_info = device_info(hub.name, GROUP_OF.get(key))

    async def async_added_to_hass(self):
        self.async_on_remove(async_dispatcher_connect(self.hass, self.hub.signal_update, self._update))

    @callback
    def _update(self):
        self.async_write_ha_state()
