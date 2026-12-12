from homeassistant.components.fan import FanEntity, FanEntityFeature

from .entities import FANS
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    if hub.controls:
        async_add_entities(MakeraFan(hub, *f) for f in FANS)


class MakeraFan(MakeraEntity, FanEntity):
    _attr_supported_features = (FanEntityFeature.SET_SPEED | FanEntityFeature.TURN_ON
                                | FanEntityFeature.TURN_OFF)
    _attr_speed_count = 20          # 5 % steps

    def _get(self):
        return self.hub.controls.accessories.get(self.key)

    @property
    def available(self):
        return self.hub.controls.allowed() and self._get() is not None

    @property
    def is_on(self):
        v = self._get()
        return None if v is None else v[0]

    @property
    def percentage(self):
        v = self._get()
        if v is None:
            return None
        return (v[1] or 100) if v[0] else 0

    async def async_turn_on(self, percentage=None, preset_mode=None, **kwargs):
        await self.hub.controls.power(self.key, percentage if percentage else 100)

    async def async_turn_off(self, **kwargs):
        await self.hub.controls.power(self.key, 0)

    async def async_set_percentage(self, percentage):
        await self.hub.controls.power(self.key, percentage)
