"""Manual control settings: jog step, jog speed and the SD file to start (option 'manual')."""
from homeassistant.components.select import SelectEntity

from .client import JOG_SPEEDS, JOG_STEPS
from .entities import MANUAL_SELECTS
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    if hub.manual:
        async_add_entities(MakeraManualSelect(hub, *s) for s in MANUAL_SELECTS)


class MakeraManualSelect(MakeraEntity, SelectEntity):
    @property
    def options(self):
        m = self.hub.manual
        if self.key == "jog_step":
            return list(JOG_STEPS)
        if self.key == "jog_speed":
            return list(JOG_SPEEDS)
        return list(m.files)

    @property
    def available(self):
        return self.key != "sd_file" or bool(self.hub.manual.files)

    @property
    def current_option(self):
        m = self.hub.manual
        return {"jog_step": m.step, "jog_speed": m.speed, "sd_file": m.selected}[self.key]

    async def async_select_option(self, option):
        m = self.hub.manual
        if option not in self.options:
            raise ValueError(f"unknown option {option!r}")
        if self.key == "sd_file" and option != m.selected:
            m.tool_check.clear()
        setattr(m, {"jog_step": "step", "jog_speed": "speed", "sd_file": "selected"}[self.key], option)
        self.hub.notify()
