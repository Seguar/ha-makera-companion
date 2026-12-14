"""Manual job services. Starts and tool confirmations can require an operator in HA."""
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
                             vol.Optional("overlap", default=False): cv.boolean,
                             vol.Optional("leveling", default=True): cv.boolean,
                             vol.Optional("points_x"): vol.All(vol.Coerce(int), vol.Range(min=2, max=15)),
                             vol.Optional("points_y"): vol.All(vol.Coerce(int), vol.Range(min=2, max=15)),
                             vol.Optional("clearance", default=5.0): vol.All(vol.Coerce(float), vol.Range(min=1, max=20)),
                             vol.Optional("force", default=False): cv.boolean,
                             vol.Optional("force_motion", default=False): cv.boolean}),
    "check_job": vol.Schema({**BASE, vol.Required("name"): cv.string,
                             vol.Optional("test_cancel", default=False): cv.boolean,
                             vol.Optional("overlap", default=False): cv.boolean,
                             vol.Optional("leveling", default=True): cv.boolean,
                             vol.Optional("points_x"): vol.All(vol.Coerce(int), vol.Range(min=2, max=15)),
                             vol.Optional("points_y"): vol.All(vol.Coerce(int), vol.Range(min=2, max=15)),
                             vol.Optional("clearance", default=5.0): vol.All(vol.Coerce(float), vol.Range(min=1, max=20))}),
    "confirm_tool_change": vol.Schema(BASE),
    "set_board": vol.Schema({**BASE, vol.Required("name"): vol.All(cv.string, vol.Length(min=1, max=64)),
                             vol.Optional("clear", default=False): cv.boolean,
                             vol.Optional("width"): vol.All(vol.Coerce(float), vol.Range(min=1, max=400)),
                             vol.Optional("height"): vol.All(vol.Coerce(float), vol.Range(min=1, max=400)),
                             vol.Optional("x", default=0.0): vol.Coerce(float),
                             vol.Optional("y", default=0.0): vol.Coerce(float),
                             vol.Optional("material"): vol.All(cv.string, vol.Length(min=1, max=64)),
                             vol.Optional("thickness"): vol.All(vol.Coerce(float), vol.Range(min=0.05, max=100)),
                             vol.Optional("copper"): vol.All(vol.Coerce(float), vol.Range(min=1, max=500))}),
    "safe_move_to": vol.Schema({**BASE, vol.Required("x"): vol.All(vol.Coerce(float), vol.Range(min=-400, max=400)),
                                vol.Required("y"): vol.All(vol.Coerce(float), vol.Range(min=-400, max=400)),
                                vol.Optional("z_above_work", default=5.0): vol.All(vol.Coerce(float),
                                                                                   vol.Range(min=0, max=50))}),
    "safe_lower": vol.Schema({**BASE, vol.Required("z"): vol.All(vol.Coerce(float), vol.Range(min=-10, max=50)),
                              vol.Optional("step"): vol.All(vol.Coerce(float), vol.Range(min=0.001, max=10)),
                              vol.Optional("feed", default=50.0): vol.All(vol.Coerce(float), vol.Range(min=1, max=999))}),
    "scan_board": vol.Schema({**BASE, vol.Optional("views", default=3): vol.All(vol.Coerce(int), vol.Range(min=1, max=5))}),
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
                                                    d.get("points_y"), d["clearance"], d["force"],
                                                    d["force_motion"], d["overlap"], context=call.context)


async def _check(call):
    d = call.data
    return await _manual(call.hass, call).check_job(d["name"], d["leveling"], d.get("points_x"),
                                                    d.get("points_y"), d["clearance"], d["overlap"],
                                                    test_cancel=d["test_cancel"])


async def _confirm(call):
    await _manual(call.hass, call).confirm_tool_change(call.context)


async def _board(call):
    d = call.data
    return await _manual(call.hass, call).set_board(d["name"], d.get("width"), d.get("height"), d["x"], d["y"],
                                                    d["clear"], d.get("material"), d.get("thickness"),
                                                    d.get("copper"))


async def _move(call):
    d = call.data
    return await _manual(call.hass, call).safe_move_to(d["x"], d["y"], d["z_above_work"])


async def _lower(call):
    d = call.data
    return await _manual(call.hass, call).safe_lower(d["z"], d.get("step"), d["feed"])


async def _scan(call):
    return await _manual(call.hass, call).scan_board(call.data["views"])


def async_register(hass: HomeAssistant):
    hass.services.async_register(DOMAIN, "upload_file", _upload, SCHEMAS["upload_file"],
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "set_work_origin", _origin, SCHEMAS["set_work_origin"])
    hass.services.async_register(DOMAIN, "start_job", _start, SCHEMAS["start_job"],
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "confirm_tool_change", _confirm, SCHEMAS["confirm_tool_change"])
    for name, fn in (("check_job", _check), ("set_board", _board), ("safe_move_to", _move), ("safe_lower", _lower),
                     ("scan_board", _scan)):
        hass.services.async_register(DOMAIN, name, fn, SCHEMAS[name], supports_response=SupportsResponse.OPTIONAL)
