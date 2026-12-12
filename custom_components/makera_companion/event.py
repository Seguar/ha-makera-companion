from homeassistant.components.event import EventEntity
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .entities import EVENT
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    p, k, n, x = EVENT
    async_add_entities([MakeraJobEvent(entry.runtime_data, p, k, n, x)])


class MakeraJobEvent(MakeraEntity, EventEntity):
    def __init__(self, hub, platform, key, name, extra):
        super().__init__(hub, platform, key, name, extra)
        self._attr_event_types = list(extra["event_types"])

    async def async_added_to_hass(self):
        # events only; state updates of the hub do not touch this entity
        self.async_on_remove(async_dispatcher_connect(self.hass, self.hub.signal_event, self._event))

    @callback
    def _event(self, event_type, attrs):
        self._trigger_event(event_type, attrs)
        self.async_write_ha_state()
