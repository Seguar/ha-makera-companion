"""Offline operator taps. The card can only address the test instance's Physical tool input."""
from pathlib import Path
import time
from unittest.mock import patch

import pytest
import yaml
from homeassistant.exceptions import HomeAssistantError

from custom_components.makera_companion import toolcheck as TC
from test_controls import beacons
from test_jobsteps import machine, tool_lines  # noqa: F401
from test_toolcheck import CHANGE, CONFIRM, RETRY, SCAN, TEXT, requested, rig  # noqa: F401

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
CHECK = "sensor.makera_z1p_tool_check"
STATE = "sensor.makera_z1p_state"
ONLINE = "binary_sensor.makera_z1p_online"


def states(hass):
    def read(entity):
        st = hass.states.get(entity)
        return {"state": st.state, "last_changed": st.last_changed.isoformat(),
                "attributes": dict(st.attributes) if entity == CHECK else {}}

    return {entity: read(entity) for entity in (CHECK, STATE, ONLINE, TEXT)}


@pytest.fixture
async def card(hass):
    # Optional browser coverage. Chromium stays offline and receives simulated HA snapshots only.
    pw = pytest.importorskip("playwright.async_api")
    js = await hass.async_add_executor_job((EXAMPLES / "makera-tool-check.js").read_text)
    config = yaml.safe_load(await hass.async_add_executor_job((EXAMPLES / "tool_check_buttons.yaml").read_text))
    async with pw.async_playwright() as driver:
        browser = await driver.chromium.launch(args=["--disable-background-networking"])
        page = await browser.new_page(offline=True, viewport={"width": 340, "height": 680})
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("request", lambda req: errors.append(req.url))
        await page.set_content('<makera-tool-check></makera-tool-check>')
        await page.add_script_tag(content=js, type="module")
        await page.evaluate("""config => {
            window.card = document.querySelector("makera-tool-check");
            card.setConfig(config);
            window.calls = [];
            window.update = states => {
                window.ha = {states, connected:true, language:"en", user:{id:"operator"},
                    callService:async (...args) => { calls.push(args); }};
                card.hass = ha;
            };
        }""", config["cards"][-1]["card"])
        try:
            yield page
        finally:
            await browser.close()
            assert not errors


async def reply(card, operator):
    calls = await card.evaluate("calls.splice(0)")
    assert len(calls) == 1
    domain, action, data = calls[0]
    assert (domain, action, data["entity_id"]) == ("text", "set_value", TEXT)
    assert data.keys() == {"entity_id", "value"}
    await operator.call("text.set_value", **data)


async def test_card_taps_are_inspection_only(hass, rig, machine, operator, card):
    assert rig.ip == "127.0.0.1"
    machine.tool = "0,0,-1"
    scan = {**SCAN, "points_x": 7, "points_y": 6}
    code = await requested(operator, **scan)
    await card.evaluate("update", states(hass))
    text = await card.evaluate("card.shadowRoot.textContent")
    assert "7 × 6" in text and code not in text and "wired" in text.lower()
    verify = card.get_by_role("button", name="I verified T0 is installed")
    await verify.dblclick()
    await reply(card, operator)
    assert operator.check.state == "verified" and hass.states.get(RETRY).state != "unavailable"
    assert machine.sent() == ["?"] and not rig.tracker.job_active
    await card.evaluate("update", states(hass))
    assert await verify.count() == 0
    await card.get_by_role("button", name="Cancel").click()
    await reply(card, operator)
    assert operator.check.state == "idle" and hass.states.get(RETRY).state == "unavailable"
    assert machine.sent() == ["?"]

    # Only an independent press of HA's existing action can start the simulated machine.
    await requested(operator, **scan)
    await card.evaluate("update", states(hass))
    await verify.click()
    await reply(card, operator)
    assert operator.check.state == "verified" and not machine.lines
    await operator.call("button.press", entity_id=RETRY)
    assert len(machine.lines) == 2 and "I7J6" in machine.lines[0] and machine.lines[1].startswith("play ")
    assert operator.check.state == "idle"

    started = tool_lines(machine)
    machine.state, machine.tool = "Tool", "0,0,2"
    beacons(rig, "Tool", 2, time.time() + 2)
    await hass.async_block_till_done()
    await requested(operator, CONFIRM)
    await card.evaluate("update", states(hass))
    await card.get_by_role("button", name="I verified T2 is installed").click()
    await reply(card, operator)
    assert operator.check.state == "verified" and tool_lines(machine) == started
    await operator.call("button.press", entity_id=CHANGE)
    assert tool_lines(machine) == started + ["M490.2"] and operator.check.state == "idle"


async def test_card_rejects_changed_expired_and_test_checks(hass, rig, machine, operator, card):
    machine.tool = "0,0,-1"
    with patch.object(TC.secrets, "randbelow", side_effect=[12, 34]):
        await requested(operator, **SCAN)
        await card.evaluate("update", states(hass))
        await card.locator(".verify").click()
        await operator.submit("cancel")
        await requested(operator, **{**SCAN, "clearance": 4.5})
        # Delayed delivery from the previous screen cannot verify the replacement.
        with pytest.raises(HomeAssistantError, match="mismatch"):
            await reply(card, operator)
    assert operator.check.state == "idle" and not machine.lines

    await requested(operator, **SCAN)
    await card.evaluate("update", states(hass))
    await card.evaluate("ha.states['sensor.makera_z1p_tool_check'].attributes.code = 'invalid'")
    await card.locator(".verify").click()
    assert await card.evaluate("calls.length") == 0
    await card.evaluate("update", states(hass))
    await card.evaluate("ha.connected = false")
    await card.locator(".verify").click()
    assert await card.evaluate("calls.length") == 0
    expired = states(hass)
    expired[CHECK]["attributes"]["expires_at"] = "2000-01-01T00:00:00Z"
    await card.evaluate("update", expired)
    assert await card.locator(".verify").is_disabled()
    await operator.submit("cancel")

    status = {"tool": 0, "state": "Idle"}
    rig.manual.tool_check.test_cancel("survey.cnc", status)
    await card.evaluate("update", states(hass))
    assert await card.locator(".verify").count() == 0
    await card.locator(".cancel").click()
    await reply(card, operator)
    assert operator.check.state == "idle" and not machine.lines


async def test_card_fails_closed_and_renders_untrusted_names_as_text(hass, rig, machine, operator, card):
    machine.tool = "2,0,-1"
    await requested(operator, name="survey.cnc", leveling=False)
    ui = states(hass)
    ui[CHECK]["attributes"]["label"] = "T2 · <img src=x onerror=alert(1)>"
    await card.evaluate("update", ui)
    assert "<img" in await card.evaluate("card.shadowRoot.textContent")
    assert await card.locator("img").count() == 0
    await card.evaluate("card.shadowRoot.querySelector('.verify').click()")
    assert await card.evaluate("calls.length") == 0
    await card.evaluate("""([check, input]) => {
        ha.entities = {[check]:{device_id:"a"}, [input]:{device_id:"b"}};
        card.hass = ha;
    }""", [CHECK, TEXT])
    assert await card.locator(".verify").count() == 0 and await card.locator(".cancel").is_disabled()
    await card.evaluate("""input => {
        ha.entities[input].device_id = "a";
        ha.language = "ru";
        ha.callService = async () => { throw Error("connection lost"); };
        card.hass = ha;
    }""", TEXT)
    await card.get_by_role("button", name="Подтверждаю установку T2").click()
    assert await card.locator(".verify").is_disabled()
    assert "не подтверждён" in await card.locator(".status").inner_text()
    assert operator.check.state == "awaiting" and not machine.lines
    await operator.submit("cancel")
