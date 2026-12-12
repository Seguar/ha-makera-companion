from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity

from .entities import TIER1
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    async_add_entities(MakeraBinary(hub, p, k, n, x) for p, k, n, x in TIER1 if p == "binary_sensor")


class MakeraBinary(MakeraEntity, BinarySensorEntity):
    def __init__(self, hub, platform, key, name, extra):
        super().__init__(hub, platform, key, name, extra)
        self._attr_device_class = BinarySensorDeviceClass(extra["device_class"])

    @property
    def is_on(self):
        return bool(self.hub.state_doc().get(self.key))

    @property
    def extra_state_attributes(self):
        if self.key == "job_active":
            # True after a pause request that the machine reports as Idle instead of Pause.
            return {"paused_unconfirmed": self.hub.state_doc()["paused_unconfirmed"]}
        return None
