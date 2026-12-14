"""Image entities (controls option): the auto-leveling height map, the job monitor and (manual
option) the motion guard's last check."""
from datetime import datetime, timezone

from homeassistant.components.image import ImageEntity

from .entities import BOARD_RECORD_IMAGE, HEIGHT_MAP_IMAGE, MONITOR_IMAGE, MOTION_CHECK_IMAGE
from .entity import MakeraEntity


async def async_setup_entry(hass, entry, async_add_entities):
    hub = entry.runtime_data
    if hub.heightmap:
        async_add_entities([MakeraHeightMapImage(hass, hub, *HEIGHT_MAP_IMAGE)])
    if hub.monitor:
        async_add_entities([MakeraMonitorImage(hass, hub, *MONITOR_IMAGE)])
    if hub.manual:
        async_add_entities([MakeraMotionCheckImage(hass, hub, *MOTION_CHECK_IMAGE),
                            MakeraBoardRecordImage(hass, hub, *BOARD_RECORD_IMAGE)])


class MakeraHeightMapImage(MakeraEntity, ImageEntity):
    _attr_content_type = "image/png"

    def __init__(self, hass, hub, platform, key, name, extra):
        MakeraEntity.__init__(self, hub, platform, key, name, extra)
        ImageEntity.__init__(self, hass)

    @property
    def available(self):
        return self.hub.heightmap.png is not None

    @property
    def image_last_updated(self):
        info = self.hub.heightmap.info
        return datetime.fromtimestamp(info["read_at"], timezone.utc) if info else None

    async def async_image(self):
        return self.hub.heightmap.png


class MakeraMonitorImage(MakeraEntity, ImageEntity):
    """The running (or last) job's toolpath: done in blue, to do in grey, the tool in red."""
    _attr_content_type = "image/png"

    def __init__(self, hass, hub, platform, key, name, extra):
        MakeraEntity.__init__(self, hub, platform, key, name, extra)
        ImageEntity.__init__(self, hass)

    @property
    def available(self):
        return self.hub.monitor.png is not None

    @property
    def image_last_updated(self):
        u = self.hub.monitor.updated
        return datetime.fromtimestamp(u, timezone.utc) if u else None

    @property
    def extra_state_attributes(self):
        m = self.hub.monitor
        return {"file": m.name, "segments": len(m.tp["segs"]) if m.tp else None}

    async def async_image(self):
        return self.hub.monitor.png


class MakeraMotionCheckImage(MakeraEntity, ImageEntity):
    """The motion guard's last simulated program or move: passed or refused, from where, and the
    refused move in red."""
    _attr_content_type = "image/png"

    def __init__(self, hass, hub, platform, key, name, extra):
        MakeraEntity.__init__(self, hub, platform, key, name, extra)
        ImageEntity.__init__(self, hass)

    @property
    def available(self):
        return self.hub.manual.guard.png is not None

    @property
    def image_last_updated(self):
        c = self.hub.manual.guard.last_check
        return datetime.fromtimestamp(c["at"], timezone.utc) if c else None

    @property
    def extra_state_attributes(self):
        return self.hub.manual.guard.last_check or {}

    async def async_image(self):
        return self.hub.manual.guard.png


class MakeraBoardRecordImage(MakeraEntity, ImageEntity):
    """The board that is set: the camera scan of the whole board, the heights probed on it by
    the jobs, and how it sits compared with its first scan."""
    _attr_content_type = "image/png"
    _unrecorded_attributes = frozenset({"rect"})

    def __init__(self, hass, hub, platform, key, name, extra):
        MakeraEntity.__init__(self, hub, platform, key, name, extra)
        ImageEntity.__init__(self, hass)

    @property
    def available(self):
        return self.hub.board_record.png is not None

    @property
    def image_last_updated(self):
        u = self.hub.board_record.updated
        return datetime.fromtimestamp(u, timezone.utc) if u else None

    @property
    def extra_state_attributes(self):
        return self.hub.board_record.doc()

    async def async_image(self):
        return self.hub.board_record.png
