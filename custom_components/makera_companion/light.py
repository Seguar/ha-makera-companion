from homeassistant.components.light import ColorMode, LightEntity

from .entities import LIGHT
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    if hub.controls:
        async_add_entities([MakeraLight(hub, *LIGHT)])


class MakeraLight(MakeraEntity, LightEntity):
    _attr_color_mode = ColorMode.ONOFF
    _attr_supported_color_modes = {ColorMode.ONOFF}

    @property
    def available(self):
        return self.hub.controls.allowed() and "work_light" in self.hub.controls.accessories

    @property
    def is_on(self):
        return self.hub.controls.accessories.get("work_light")

    async def async_turn_on(self, **kwargs):
        await self.hub.controls.switch("light", True)

    async def async_turn_off(self, **kwargs):
        await self.hub.controls.switch("light", False)
