from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass

from .entities import JOB_INFO, MANUAL_SENSORS, TIER1, TIER2
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    ents = [MakeraSensor(hub, p, k, n, x) for p, k, n, x in TIER1 if p == "sensor"]
    if hub.jobinfo:
        ents += [MakeraSensor(hub, p, k, n, x) for p, k, n, x in JOB_INFO]
    if hub.manual:
        ents += [MakeraSensor(hub, p, k, n, x) for p, k, n, x in MANUAL_SENSORS]
    if hub.tier2_enabled:
        for p, k, n, x in TIER2:
            if p == "sensor":
                sensor = MakeraSensor if k == "z_zero" else MakeraStatusSensor
                ents.append(sensor(hub, p, k, n, x))
    async_add_entities(ents)


class MakeraSensor(MakeraEntity, SensorEntity):
    _unrecorded_attributes = frozenset({"grid"})     # the height map's points: shown, not kept in history

    def __init__(self, hub, platform, key, name, extra):
        super().__init__(hub, platform, key, name, extra)
        if "device_class" in extra:
            self._attr_device_class = SensorDeviceClass(extra["device_class"])
        if "state_class" in extra:
            self._attr_state_class = SensorStateClass(extra["state_class"])
        self._attr_native_unit_of_measurement = extra.get("unit")
        self._attr_suggested_display_precision = extra.get("precision")
        self._attr_options = extra.get("options")
        self._attrs_key = extra.get("attributes")

    def _value(self):
        return self.hub.state_doc().get(self.key)

    @property
    def native_value(self):
        return self._value()

    @property
    def extra_state_attributes(self):
        if self._attrs_key:
            return self.hub.state_doc().get(self._attrs_key) or {}
        return None


class MakeraStatusSensor(MakeraSensor):
    """Tier 2: value from the last '?' status line; unavailable while there is none."""

    @property
    def available(self):
        return self.hub.status is not None and self.key in self.hub.status

    def _value(self):
        return (self.hub.status or {}).get(self.key)
