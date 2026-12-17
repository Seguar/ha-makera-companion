"""The machine's built-in camera: a WebSocket at ws://<ip>:82/ws_video that sends JPEG frames after
the text message 'start_stream' (found by github.com/Kannix2005/ha-makera-z1; our own code).

It is a separate service from the control port and cannot move the machine. The camera may serve
only one viewer at a time, so Home Assistant opens a single connection only on demand, shares it
between snapshots and live views, caches the latest frame, and closes it LINGER_S after the last
viewer leaves.
"""
import asyncio
import logging
import time

import aiohttp
from aiohttp import web
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .entities import CAMERA, JOB_VIEW
from .entity import MakeraEntity
from .heightmap import compose

_LOGGER = logging.getLogger(__name__)

CAMERA_PORT = 82
CAMERA_PATH = "/ws_video"
CAMERA_START = "start_stream"
JPEG = b"\xff\xd8"
MAX_FRAME = 2 * 1024 * 1024      # real frames are tens of kB
FRAME_TIMEOUT = 8.0              # no frame for this long ends the feed
FRESH_S = 2.0                    # a cached frame this young answers a snapshot
LINGER_S = 15.0                  # keep the connection this long after the last viewer


def camera_url(ip, port=CAMERA_PORT):
    return f"ws://{ip}:{port}{CAMERA_PATH}"


def own_address(hass):
    """Home Assistant's own address for a program it starts itself (the ffmpeg of HomeKit).
    The loopback address where Home Assistant listens on it: the internal URL can be a name,
    like homeassistant.local, that does not resolve inside Home Assistant's container."""
    http = getattr(hass, "http", None)
    if http is not None and (not http.server_host or {"0.0.0.0", "127.0.0.1"} & set(http.server_host)):
        return f"{'https' if http.ssl_certificate else 'http'}://127.0.0.1:{http.server_port}"
    try:
        return get_url(hass, allow_external=False)
    except NoURLAvailableError:
        return None


class CameraFeed:
    """One WebSocket to the machine, fanned out to any number of subscribers."""

    def __init__(self, hass, session, url_fn):
        self.hass, self.session, self.url_fn = hass, session, url_fn
        self.subscribers = set()
        self.task = None
        self.close_handle = None
        self.frame, self.frame_t = None, 0.0
        self.stopped = False

    def subscribe(self):
        q = asyncio.Queue(maxsize=2)
        self.subscribers.add(q)
        if self.close_handle:
            self.close_handle.cancel()
            self.close_handle = None
        if not self.stopped and (self.task is None or self.task.done()):
            self.task = self.hass.async_create_background_task(self._run(), "makera_companion camera feed")
        return q

    def unsubscribe(self, q):
        self.subscribers.discard(q)
        if not self.subscribers and self.task and not self.task.done() and self.close_handle is None:
            self.close_handle = self.hass.loop.call_later(LINGER_S, self._close_if_idle)

    def _close_if_idle(self):
        self.close_handle = None
        if not self.subscribers and self.task and not self.task.done():
            self.task.cancel()

    async def stop(self):
        self.stopped = True
        if self.close_handle:
            self.close_handle.cancel()
            self.close_handle = None
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def _publish(self, frame):
        if frame is not None:
            self.frame, self.frame_t = frame, time.monotonic()
        for q in list(self.subscribers):
            if q.full():
                q.get_nowait()
            q.put_nowait(frame)

    async def _run(self):
        url = self.url_fn()
        try:
            if not url:
                return
            async with self.session.ws_connect(url, timeout=aiohttp.ClientWSTimeout(ws_receive=FRAME_TIMEOUT, ws_close=2),
                                               heartbeat=None, max_msg_size=MAX_FRAME) as ws:
                await ws.send_str(CAMERA_START)
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.BINARY and msg.data[:2] == JPEG:
                        self._publish(bytes(msg.data))
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as err:
            _LOGGER.debug("camera feed ended: %s", err)
        finally:
            if not asyncio.current_task().cancelling():
                self._publish(None)          # tell waiting viewers the feed is gone


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    if hub.camera_enabled:
        entities = [MakeraCamera(hub, *CAMERA)]
        if hub.heightmap:
            entities.append(MakeraJobView(hub, *JOB_VIEW))
        async_add_entities(entities)


class MakeraCamera(MakeraEntity, Camera):
    _attr_supported_features = CameraEntityFeature(0)
    _attr_frame_interval = 0.5

    def __init__(self, hub, platform, key, name, extra):
        MakeraEntity.__init__(self, hub, platform, key, name, extra)
        Camera.__init__(self)
        self.content_type = "image/jpeg"
        self._own_feed = None

    @property
    def feed(self):
        return self._own_feed

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._start_feed()

    def _start_feed(self):
        self._own_feed = CameraFeed(self.hass, async_get_clientsession(self.hass), self._url)
        self.hub.camera_feed = self._own_feed

    async def async_will_remove_from_hass(self):
        if self._own_feed:
            await self._own_feed.stop()

    def _url(self):
        return camera_url(self.hub.ip) if self.hub.ip and self.hub.tracker.online(time.time()) else None

    @property
    def available(self):
        return self._url() is not None

    async def async_camera_image(self, width=None, height=None):
        if not self.feed or not self.available:
            return None
        if self.feed.frame and time.monotonic() - self.feed.frame_t < FRESH_S:
            return self.feed.frame
        q = self.feed.subscribe()
        try:
            async with asyncio.timeout(FRAME_TIMEOUT):
                return await q.get()
        except TimeoutError:
            _LOGGER.debug("camera: no frame within %s s", FRAME_TIMEOUT)
            return None
        finally:
            self.feed.unsubscribe(q)

    async def stream_source(self):
        """For HomeKit and other users of ffmpeg: this camera's MJPEG stream as Home Assistant
        serves it, so the machine still sees the one shared connection. The address carries
        the camera's access token, which Home Assistant renews every few minutes and checks
        only when a viewer connects. The STREAM feature stays off: the dashboard keeps the
        plain MJPEG view."""
        if not self.feed or not self.available or not self.access_tokens:
            return None
        base = own_address(self.hass)
        if base is None:
            return None
        return f"{base}/api/camera_proxy_stream/{self.entity_id}?token={self.access_tokens[-1]}"

    async def handle_async_mjpeg_stream(self, request):
        if not self.feed or not self.available:
            return None
        response = web.StreamResponse()
        response.content_type = "multipart/x-mixed-replace;boundary=frame"
        await response.prepare(request)
        q = self.feed.subscribe()
        try:
            while True:
                async with asyncio.timeout(FRAME_TIMEOUT):
                    frame = await q.get()
                if frame is None:
                    break
                await response.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
        except (TimeoutError, ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            self.feed.unsubscribe(q)
        return response


class MakeraJobView(MakeraCamera):
    """Snapshots: the shared camera frame with this job's height map beside it. The MJPEG
    stream stays the plain camera."""

    @property
    def feed(self):
        return self.hub.camera_feed

    def _start_feed(self):
        pass                                  # the main camera owns the feed

    async def async_camera_image(self, width=None, height=None):
        frame = await super().async_camera_image(width, height)
        png = self.hub.heightmap.for_job() if self.hub.heightmap else None
        mon = self.hub.monitor.for_job() if self.hub.monitor else None
        if not frame or (png is None and mon is None):
            return frame
        try:
            return await self.hass.async_add_executor_job(compose, frame, png, mon)
        except (OSError, ValueError) as err:
            _LOGGER.debug("job view: compose failed: %s", err)
            return frame
