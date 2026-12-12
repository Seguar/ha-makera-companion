from homeassistant.components.switch import SwitchEntity

from .entities import MODE_SWITCHES
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    if hub.controls:
        async_add_entities(MakeraModeSwitch(hub, *s) for s in MODE_SWITCHES)


class MakeraModeSwitch(MakeraEntity, SwitchEntity):
    @property
    def available(self):
        return self.hub.controls.allowed() and self.key in self.hub.controls.modes

    @property
    def is_on(self):
        return self.hub.controls.modes.get(self.key)

    async def async_turn_on(self, **kwargs):
        await self.hub.controls.switch(self.key, True)

    async def async_turn_off(self, **kwargs):
        await self.hub.controls.switch(self.key, False)
