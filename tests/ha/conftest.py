import pytest
from homeassistant.core import Context


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


class Operator:
    """Drive the actual HA entity and service handlers on the loopback fixture."""
    def __init__(self, hass, user):
        self.hass = hass
        self.user = user

    @property
    def check(self):
        return self.hass.states.get("sensor.makera_z1p_tool_check")

    async def call(self, service, **kwargs):
        domain, _, action = service.partition(".")
        return await self.hass.services.async_call(
            domain, action, kwargs, blocking=True, context=Context(user_id=self.user.id),
            return_response=action in ("start_job", "check_job", "upload_file"))

    async def submit(self, text):
        await self.call("text.set_value", entity_id="text.makera_z1p_physical_tool", value=text)

    async def verify(self, observed):
        assert self.check.state == "awaiting"
        await self.submit(f"{observed} {self.check.attributes['code']}")
        assert self.check.state == "verified" and "code" not in self.check.attributes


@pytest.fixture
def operator(hass, hass_admin_user):
    return Operator(hass, hass_admin_user)
