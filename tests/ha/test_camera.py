"""Camera against a fake machine camera (aiohttp WebSocket on localhost)."""
import asyncio
import time
from unittest.mock import AsyncMock, patch

from aiohttp import web
from homeassistant.components.camera import async_get_image
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.makera_companion import camera as C
from custom_components.makera_companion.const import CONF_CAMERA, CONF_NAME, DOMAIN
from custom_components.makera_companion.protocol import Beacon

NAME = "Makera_Z1P_000001"
JPEG = b"\xff\xd8\xff\xe0fakejpeg\xff\xd9"


async def fake_camera():
    stats = {"connections": 0, "received": []}

    async def ws_video(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        stats["connections"] += 1
        msg = await ws.receive()
        stats["received"].append(msg.data)
        try:
            while not ws.closed:
                await ws.send_bytes(JPEG)
                await asyncio.sleep(0.05)
        except (ConnectionResetError, RuntimeError):
            pass
        return ws

    app = web.Application()
    app.router.add_get("/ws_video", ws_video)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port, stats


async def test_snapshot_shared_and_lingers(hass, socket_enabled):
    runner, port, stats = await fake_camera()
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None},
                            options={CONF_CAMERA: True})
    entry.add_to_hass(hass)
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)), \
         patch.object(C, "camera_url", lambda ip: f"ws://127.0.0.1:{port}/ws_video"), \
         patch.object(C, "LINGER_S", 0.3):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hub = entry.runtime_data
        assert hass.states.get("camera.makera_z1p_camera").state == "unavailable"   # machine not seen yet
        hub.on_beacon(Beacon(NAME, "127.0.0.1", 2222, "0", "Idle"), time.time())
        await hass.async_block_till_done()
        assert hass.states.get("camera.makera_z1p_camera").state != "unavailable"

        img = await async_get_image(hass, "camera.makera_z1p_camera")
        assert img.content == JPEG
        img = await async_get_image(hass, "camera.makera_z1p_camera")   # cached or same feed
        assert img.content == JPEG
        assert stats["connections"] == 1
        assert stats["received"] == ["start_stream"]
        await asyncio.sleep(0.6)                                          # linger expires -> closed
        assert hub.camera_feed.task.done()
        assert await hass.config_entries.async_unload(entry.entry_id)
    await runner.cleanup()


async def test_camera_off_by_default(hass):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=NAME, data={CONF_NAME: NAME, "ip": None, "port": None})
    entry.add_to_hass(hass)
    with patch("custom_components.makera_companion.hub.MakeraHub._listen", AsyncMock(return_value=None)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert hass.states.get("camera.makera_z1p_camera") is None
    assert await hass.config_entries.async_unload(entry.entry_id)
