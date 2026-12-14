from homeassistant.components.button import ButtonEntity

from .entities import BUTTONS, MANUAL_BUTTONS
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    if hub.controls:
        async_add_entities(MakeraButton(hub, *b) for b in BUTTONS)
    if hub.manual:
        async_add_entities(MakeraManualButton(hub, *b) for b in MANUAL_BUTTONS)


class MakeraButton(MakeraEntity, ButtonEntity):
    @property
    def available(self):
        return self.hub.controls.can(self.key)

    async def async_press(self):
        c = self.hub.controls
        await {"pause": c.pause, "resume": c.resume, "stop": c.stop_job,
               "estop": c.emergency_stop}[self.key]()


class MakeraManualButton(MakeraEntity, ButtonEntity):
    @property
    def available(self):
        m = self.hub.manual
        return m.can(self.key.rsplit("_", 1)[0] if self.key.startswith("jog_") else self.key)

    @property
    def extra_state_attributes(self):
        if self.key == "unlock" and self.hub.controls.alarm:
            return {"halt_reason": self.hub.controls.alarm.get("reason"),
                    "halt_code": self.hub.controls.alarm.get("code")}
        return None

    async def async_press(self):
        m = self.hub.manual
        if self.key in ("sd_start", "start_after_check", "confirm_tool_change"):
            await {"sd_start": m.start_file, "start_after_check": m.start_after_check,
                   "confirm_tool_change": m.confirm_tool_change}[self.key](self._context)
            return
        if self.key.startswith("jog_"):
            _, axis, direction = self.key.split("_")
            await m.jog(axis.upper(), 1 if direction == "plus" else -1)
            return
        await {"home": m.home, "park": m.park, "spindle_on": m.spindle_start,
               "spindle_off": m.spindle_stop, "sd_refresh": m.refresh_files,
               "unlock": m.unlock}[self.key]()
