"""Manual control: spindle speed for the 'Spindle on' button (option 'manual')."""
from homeassistant.components.number import NumberEntity, NumberMode

from .client import MAX_RPM, MIN_RPM
from .entities import MANUAL_NUMBERS
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    if hub.manual:
        async_add_entities(MakeraSpindleSpeed(hub, *n) for n in MANUAL_NUMBERS)


class MakeraSpindleSpeed(MakeraEntity, NumberEntity):
    _attr_native_min_value = MIN_RPM
    _attr_native_max_value = MAX_RPM
    _attr_native_step = 500
    _attr_native_unit_of_measurement = "rpm"
    _attr_mode = NumberMode.BOX

    @property
    def native_value(self):
        return self.hub.manual.rpm

    async def async_set_native_value(self, value):
        self.hub.manual.rpm = int(value)
        self.hub.notify()
