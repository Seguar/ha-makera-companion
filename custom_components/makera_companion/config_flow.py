"""Config flow: listen to the beacon for a few seconds and pick the machine; options for the
job thresholds and the (off by default) Tier 2 status query."""
import asyncio
import time

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.data_entry_flow import section

from .const import (CONF_CAMERA, CONF_CONTROLS, CONF_END_S, CONF_MANUAL, CONF_MAP_GATE, CONF_TIMELAPSE, CONF_TIMELAPSE_S, CONF_TIMELAPSE_SOURCE, CONF_NAME, CONF_OFFLINE_S, CONF_START_S, CONF_TIER2,
                    CONF_OPERATOR_TOOL_CHECK, CONF_TIER2_IDLE_S, CONF_TIER2_JOB_S, DEFAULTS, DOMAIN, TIMELAPSE_SOURCES)
from .entity import model_of
from .hub import AIR_DEFAULTS, AIR_FORCED, make_socket
from .protocol import family, known_name, parse_beacon

LISTEN_S = 5.0
ADVANCED = "advanced"


async def discover(seconds=LISTEN_S):
    """Return {name: (ip, port, state)} for every Makera beacon heard (state None: Carvera Air)."""
    found = {}

    class P(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            b = parse_beacon(data)
            if b and b.ip == addr[0]:
                found[b.name] = (b.ip, b.port, b.state)

    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(P, sock=make_socket())
    try:
        await asyncio.sleep(seconds)
    finally:
        transport.close()
    return found


class MakeraConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self):
        self.found = {}

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            name = user_input[CONF_NAME].split(" ")[0]
            await self.async_set_unique_id(name)
            self._abort_if_unique_id_configured()
            ip, port, _state = self.found.get(name, (None, None, None))
            return self.async_create_entry(title=f"Makera {model_of(name)} ({name.rsplit('_', 1)[-1]})",
                                           data={CONF_NAME: name, "ip": ip, "port": port})
        try:
            self.found = await discover()
        except OSError:
            return self.async_show_form(step_id="manual", data_schema=vol.Schema({vol.Required(CONF_NAME): str}),
                                        errors={"base": "cannot_listen"})
        configured = {e.unique_id for e in self._async_current_entries()}
        choices = [f"{n} ({ip}, {st or model_of(n) + ', experimental'})"
                   for n, (ip, _p, st) in sorted(self.found.items()) if n not in configured]
        if not choices:
            return self.async_show_form(step_id="manual", data_schema=vol.Schema({vol.Required(CONF_NAME): str}),
                                        errors={"base": "no_beacon"})
        return self.async_show_form(step_id="user",
                                    data_schema=vol.Schema({vol.Required(CONF_NAME): vol.In(choices)}),
                                    errors=errors)

    async def async_step_manual(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="manual", data_schema=vol.Schema({vol.Required(CONF_NAME): str}))
        name = user_input[CONF_NAME].strip()
        if not known_name(name):
            return self.async_show_form(step_id="manual", data_schema=vol.Schema({vol.Required(CONF_NAME): str}),
                                        errors={"base": "bad_name"})
        await self.async_set_unique_id(name)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=f"Makera {model_of(name)} ({name.rsplit('_', 1)[-1]})",
                                       data={CONF_NAME: name, "ip": None, "port": None})

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return MakeraOptionsFlow()


class MakeraOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input=None):
        if family(self.config_entry.data.get(CONF_NAME, "")) == "air":
            return await self.async_step_air(user_input)
        o = {**DEFAULTS, **self.config_entry.options}
        if user_input is not None:
            data = {**user_input}
            advanced = data.pop(ADVANCED, None) or {}
            for key in (CONF_MANUAL, CONF_OPERATOR_TOOL_CHECK):
                data[key] = advanced.get(key, o[key])
            if not data.get(CONF_CONTROLS):
                data[CONF_MANUAL] = False               # manual control needs the controls
                data[CONF_MAP_GATE] = False             # so does the height-map gate
            return self.async_create_entry(data=data)
        schema = vol.Schema({
            vol.Required(CONF_START_S, default=o[CONF_START_S]): vol.All(int, vol.Range(min=5, max=600)),
            vol.Required(CONF_END_S, default=o[CONF_END_S]): vol.All(int, vol.Range(min=30, max=3600)),
            vol.Required(CONF_OFFLINE_S, default=o[CONF_OFFLINE_S]): vol.All(int, vol.Range(min=10, max=600)),
            vol.Required(CONF_CAMERA, default=o[CONF_CAMERA]): bool,
            vol.Required(CONF_TIMELAPSE, default=o[CONF_TIMELAPSE]): bool,
            vol.Required(CONF_TIMELAPSE_SOURCE, default=o[CONF_TIMELAPSE_SOURCE]): vol.In(TIMELAPSE_SOURCES),
            vol.Required(CONF_TIMELAPSE_S, default=o[CONF_TIMELAPSE_S]): vol.All(int, vol.Range(min=5, max=600)),
            vol.Required(CONF_CONTROLS, default=o[CONF_CONTROLS]): bool,
            vol.Required(CONF_MAP_GATE, default=o[CONF_MAP_GATE]): bool,
            vol.Required(CONF_TIER2, default=o[CONF_TIER2]): bool,
            vol.Required(CONF_TIER2_JOB_S, default=o[CONF_TIER2_JOB_S]): vol.All(int, vol.Range(min=5, max=600)),
            vol.Required(CONF_TIER2_IDLE_S, default=o[CONF_TIER2_IDLE_S]): vol.All(int, vol.Range(min=10, max=3600)),
            # Manual control sits in a folded section (HA 2026.12 deprecated show_advanced_options).
            vol.Required(ADVANCED): section(
                vol.Schema({
                    vol.Required(CONF_MANUAL, default=o[CONF_MANUAL]): bool,
                    vol.Required(CONF_OPERATOR_TOOL_CHECK, default=o[CONF_OPERATOR_TOOL_CHECK]): bool,
                }),
                {"collapsed": not o[CONF_MANUAL]}),
        })
        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_air(self, user_input=None):
        """Carvera Air (experimental): job thresholds and how often the status is read. The
        status query is always on (the Air's beacon has no state); nothing else is offered."""
        o = {**DEFAULTS, **AIR_DEFAULTS, **self.config_entry.options}
        if user_input is not None:
            return self.async_create_entry(data={**user_input, **AIR_FORCED})
        schema = vol.Schema({
            vol.Required(CONF_START_S, default=o[CONF_START_S]): vol.All(int, vol.Range(min=5, max=600)),
            vol.Required(CONF_END_S, default=o[CONF_END_S]): vol.All(int, vol.Range(min=30, max=3600)),
            vol.Required(CONF_OFFLINE_S, default=o[CONF_OFFLINE_S]): vol.All(int, vol.Range(min=10, max=600)),
            vol.Required(CONF_TIER2_JOB_S, default=o[CONF_TIER2_JOB_S]): vol.All(int, vol.Range(min=2, max=600)),
            vol.Required(CONF_TIER2_IDLE_S, default=o[CONF_TIER2_IDLE_S]): vol.All(int, vol.Range(min=2, max=3600)),
        })
        return self.async_show_form(step_id="air", data_schema=schema)
