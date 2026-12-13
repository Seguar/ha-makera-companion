"""Services for an agent (or automation) to run a whole job; they need the advanced 'manual'
option. upload_file -> set_work_origin (optional) -> start_job -> confirm_tool_change."""
import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN

ENTRY = "config_entry_id"
BASE = {vol.Optional(ENTRY): cv.string}
SCHEMAS = {
    "upload_file": vol.Schema({**BASE, vol.Exclusive("path", "source"): cv.string,
                               vol.Exclusive("content", "source"): cv.string, vol.Optional("name"): cv.string}),
    "set_work_origin": vol.Schema({**BASE, vol.Optional("x", default=0.0): vol.Coerce(float),
                                   vol.Optional("y", default=0.0): vol.Coerce(float)}),
    "start_job": vol.Schema({**BASE, vol.Required("name"): cv.string,
                             vol.Optional("leveling", default=True): cv.boolean,
                             vol.Optional("points_x"): vol.All(vol.Coerce(int), vol.Range(min=2, max=15)),
                             vol.Optional("points_y"): vol.All(vol.Coerce(int), vol.Range(min=2, max=15)),
                             vol.Optional("clearance", default=5.0): vol.All(vol.Coerce(float), vol.Range(min=1, max=20)),
                             vol.Optional("force", default=False): cv.boolean}),
    "confirm_tool_change": vol.Schema(BASE),
}


def _manual(hass: HomeAssistant, call: ServiceCall):
    entries = [e for e in hass.config_entries.async_loaded_entries(DOMAIN)
               if ENTRY not in call.data or e.entry_id == call.data[ENTRY]]
    if len(entries) != 1:
        raise HomeAssistantError("Makera: name the machine with config_entry_id" if entries
                                 else "Makera: no such machine")
    manual = entries[0].runtime_data.manual
    if manual is None:
        raise HomeAssistantError("Makera: turn on Controls and Manual control (Advanced) in the options first")
    return manual


async def _upload(call):
    return await _manual(call.hass, call).upload(call.data.get("path"), call.data.get("name"),
                                                 call.data.get("content"))


async def _origin(call):
    await _manual(call.hass, call).set_origin(call.data["x"], call.data["y"])


async def _start(call):
    d = call.data
    return await _manual(call.hass, call).start_job(d["name"], d["leveling"], d.get("points_x"),
                                                    d.get("points_y"), d["clearance"], d["force"])


async def _confirm(call):
    await _manual(call.hass, call).confirm_tool_change()


def async_register(hass: HomeAssistant):
    hass.services.async_register(DOMAIN, "upload_file", _upload, SCHEMAS["upload_file"],
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "set_work_origin", _origin, SCHEMAS["set_work_origin"])
    hass.services.async_register(DOMAIN, "start_job", _start, SCHEMAS["start_job"],
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "confirm_tool_change", _confirm, SCHEMAS["confirm_tool_change"])
