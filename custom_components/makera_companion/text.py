"""A momentary, non-restoring operator input. Submitting text never operates the CNC."""
from homeassistant.components.text import TextEntity

from .entities import MANUAL_TEXT
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    if (hub := entry.runtime_data).manual:
        async_add_entities([PhysicalTool(hub, *MANUAL_TEXT)])


class PhysicalTool(MakeraEntity, TextEntity):
    _attr_native_value = ""
    _attr_native_min = 0
    _attr_native_max = 24

    @property
    def available(self):
        return self.hub.manual.tool_check.pending is not None

    async def async_set_value(self, value):
        await self.hub.manual.tool_check.submit(value, self._context)
