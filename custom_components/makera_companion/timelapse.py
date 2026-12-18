"""Job timelapse (option 'timelapse'). Source 'z1' (default): the machine's own recording,
downloaded after the job (Z1Timelapse, at the end). Source 'camera': frames from the built-in
camera during the job (Timelapse, needs the camera option).

During a job a frame is taken every `interval` seconds and written under
/media/makera_companion/frames/. When the job ends, ffmpeg turns the frames into an MP4 of
about TARGET_S seconds in /media/makera_companion/timelapse/, the frames are deleted, and the
hub fires the job event 'timelapse' with the file path. The newest KEEP videos are kept.

With the controls option each frame is laid out like the job view before encoding: the camera
picture, the toolpath beside it at that moment's progress (Tier 2 status at capture time), and
the job's height map under it. The video then keeps the map and replays the cut.
"""
import asyncio
import io
import logging
import os
import re
import shutil
import time
from datetime import datetime

ROOT = "/media/makera_companion"      # the hub passes <local media folder>/makera_companion
_LOGGER = logging.getLogger(__name__)

TARGET_S = 15            # aim for a video this long
MIN_FPS, MAX_FPS = 4, 30
KEEP = 10
MIN_FRAMES = 4
ORPHAN_S = 3600          # a frame folder untouched this long belongs to no running job
KEPT = ".kept"           # marks a frame folder kept because its video could not be made
KEPT_S = 7 * 86400       # ... and how long it stays
SIZE = (960, 720)        # the camera sends 1280x1024 and 640x480; scale and pad to one size
FRAME_TIMEOUT = 8.0
MIN_GAP = 1.0           # never grab faster than this
VIEW_FRAME = (1280, 1024)   # composed frames: the camera picture at one size, so all match
VIEW_WIDTH = 1600           # composed video width
MARK_KEYS = ("played_lines", "progress", "wpos_x", "wpos_y", "wpos_z", "tool", "mpos")


def fps_for(frames: int) -> int:
    return max(MIN_FPS, min(MAX_FPS, round(frames / TARGET_S)))


def ffmpeg_args(binary, frames_dir, fps, out, composed=False):
    w, h = SIZE
    vf = (f"scale={VIEW_WIDTH}:-2:flags=lanczos,format=yuv420p" if composed else
          f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p")
    return [binary, "-hide_banner", "-loglevel", "error", "-y", "-framerate", str(fps),
            "-i", os.path.join(frames_dir, "f%05d.jpg"),
            "-vf", vf,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-movflags", "+faststart", out]


class Timelapse:
    def __init__(self, hub, interval_s, root=ROOT):
        self.hub = hub
        self.interval_s = interval_s
        self.root = root
        self.task = None
        self.frames_dir = None
        self.count = 0
        self.started = None
        self.last_path = None
        self.marks = {}          # frame number -> status subset at capture time (progress, position)

    # called by the hub from job events
    def on_event(self, etype, data=None):
        if etype == "started":
            self._begin()
        elif etype in ("finished", "lost"):
            self._end()

    def _begin(self):
        self._cancel()
        # The job's own start (backdated to its first busy beacon), so the timelapse event and
        # the job's messages carry the same start time.
        self.started = self.hub.tracker.job_start or time.time()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.frames_dir = os.path.join(self.root, "frames", stamp)
        self.count = 0
        self.marks = {}
        self.task = self.hub.hass.async_create_background_task(self._capture(), "makera_companion timelapse")

    def _end(self):
        self._cancel()
        if self.frames_dir:
            frames_dir, started, self.frames_dir = self.frames_dir, self.started, None
            marks, self.marks = self.marks, {}
            self.hub.hass.async_create_background_task(self._encode(frames_dir, started, marks),
                                                       "makera_companion timelapse encode")

    def _cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = None

    async def stop(self):
        self._cancel()

    async def _grab(self):
        feed = self.hub.camera_feed
        if feed is None or not self.hub.tracker.online(time.time()):
            return None
        q = feed.subscribe()
        try:
            async with asyncio.timeout(FRAME_TIMEOUT):
                return await q.get()
        except TimeoutError:
            return None
        finally:
            feed.unsubscribe(q)

    async def _capture(self):
        hass = self.hub.hass
        await hass.async_add_executor_job(os.makedirs, self.frames_dir, 0o755, True)
        await hass.async_add_executor_job(_prune_frames, os.path.dirname(self.frames_dir), self.frames_dir)
        while True:
            t0 = time.monotonic()
            try:
                frame = await self._grab()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - a missed frame is not fatal
                _LOGGER.debug("timelapse frame failed: %s", err)
                frame = None
            if frame:
                self.count += 1
                path = os.path.join(self.frames_dir, f"f{self.count:05d}.jpg")
                await hass.async_add_executor_job(_write, path, frame)
                hub = self.hub
                st = hub.status if (hub.tier2 and hub.tier2.fresh()) else None
                if st:
                    self.marks[self.count] = {k: st.get(k) for k in MARK_KEYS}
            await asyncio.sleep(max(MIN_GAP, self.interval_s - (time.monotonic() - t0)))

    async def _encode(self, frames_dir, started, marks=None):
        hass = self.hub.hass
        frames = await hass.async_add_executor_job(_count, frames_dir)
        if frames < MIN_FRAMES:
            await hass.async_add_executor_job(shutil.rmtree, frames_dir, True)
            _LOGGER.info("timelapse skipped: only %d frames", frames)
            return
        hub = self.hub
        map_png = hub.heightmap.for_job() if hub.heightmap else None
        mon = hub.monitor if hub.monitor and hub.monitor.tp is not None else None
        composed = False
        if map_png is not None or mon is not None:
            try:
                composed = await hass.async_add_executor_job(
                    compose_frames, frames_dir, marks or {}, mon.tp if mon else None,
                    mon.name if mon else None, map_png)
            except Exception as err:  # noqa: BLE001 - fall back to the plain camera video
                _LOGGER.warning("timelapse: job view frames failed (%s); plain frames used", err)
        binary = await hass.async_add_executor_job(shutil.which, "ffmpeg")
        if not binary:
            await hass.async_add_executor_job(_keep_frames, frames_dir)
            _LOGGER.warning("timelapse: ffmpeg not found; frames kept for a week in %s", frames_dir)
            return
        out_dir = os.path.join(self.root, "timelapse")
        await hass.async_add_executor_job(os.makedirs, out_dir, 0o755, True)
        out = os.path.join(out_dir, os.path.basename(frames_dir) + ".mp4")
        fps = fps_for(frames)
        proc = await asyncio.create_subprocess_exec(*ffmpeg_args(binary, frames_dir, fps, out, composed),
                                                    stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), 600)
        except asyncio.TimeoutError:
            proc.kill()
            await hass.async_add_executor_job(_keep_frames, frames_dir)
            _LOGGER.warning("timelapse: ffmpeg timed out; frames kept for a week in %s", frames_dir)
            return
        if proc.returncode != 0 or not await hass.async_add_executor_job(os.path.exists, out):
            await hass.async_add_executor_job(_keep_frames, frames_dir)
            _LOGGER.warning("timelapse: ffmpeg failed (%s): %s; frames kept for a week in %s",
                            proc.returncode, err.decode(errors="replace")[-300:], frames_dir)
            return
        await hass.async_add_executor_job(shutil.rmtree, frames_dir, True)
        await hass.async_add_executor_job(_prune, out_dir, KEEP)
        self.last_path = out
        _LOGGER.info("timelapse %s: %d frames at %d fps", out, frames, fps)
        self.hub.timelapse_ready(out, frames, round(frames / fps, 1), started)


def compose_frames(frames_dir, marks, tp, name, map_png):
    """Rewrite every fN.jpg as the job view: picture, toolpath at that frame's progress, height
    map. True if all frames were rewritten (they then share one size)."""
    from .heightmap import compose
    from .monitor import header_lines, render, work_offset

    names = sorted(n for n in os.listdir(frames_dir) if re.fullmatch(r"f\d{5}\.jpg", n))
    for n in names:
        path = os.path.join(frames_dir, n)
        mark = marks.get(int(n[1:6])) or {}
        mon = None
        if tp is not None:
            line = mark.get("played_lines")
            pos = (mark.get("wpos_x"), mark.get("wpos_y")) if mark else None
            mon = render(tp, line if isinstance(line, int) and line > 0 else None, pos,
                         header_lines(name, mark, tp), wco=work_offset(mark))
        with open(path, "rb") as f:
            frame = f.read()
        out = compose(frame, map_png, mon, frame_size=VIEW_FRAME)
        with open(path, "wb") as f:
            f.write(out)
    return bool(names)


def _write(path, data):
    with open(path, "wb") as f:
        f.write(data)


def _keep_debug(root, name, data):
    d = os.path.join(root, "debug")
    os.makedirs(d, 0o755, True)
    for old in os.listdir(d):                  # keep only the latest one
        os.remove(os.path.join(d, old))
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)


def _keep_frames(frames_dir):
    try:
        with open(os.path.join(frames_dir, KEPT), "w"):
            pass
    except OSError:
        pass


def _prune_frames(base, current):
    """Frame folders left by a restart in the middle of a job (their job never 'finished'),
    and after KEPT_S those kept because their video could not be made."""
    now = time.time()
    try:
        names = os.listdir(base)
    except OSError:
        return
    for n in names:
        path = os.path.join(base, n)
        try:
            if path == current or not os.path.isdir(path):
                continue
            limit = KEPT_S if os.path.exists(os.path.join(path, KEPT)) else ORPHAN_S
            if now - os.path.getmtime(path) > limit:
                shutil.rmtree(path, True)
        except OSError:
            pass


def _count(d):
    try:
        return sum(1 for n in os.listdir(d) if n.endswith(".jpg"))
    except FileNotFoundError:
        return 0


def _prune(d, keep):
    files = sorted((os.path.join(d, n) for n in os.listdir(d) if n.endswith(".mp4")), key=os.path.getmtime)
    for p in files[:-keep]:
        os.remove(p)


# ------------------------------------------------------------------ Z1 recording (default source)
SETTLE_S = 20            # let the machine close its last video segment
SEGMENT_TRIES = 8        # a download that gave way to a command or a new move is tried again
QUIET_WAIT_S = 600       # ... once the machine is idle again, waiting at most this long
SEGMENT_SLACK_S = 180    # a segment may start this long before the tracker's job start
MAX_BYTES = 1_500_000_000
VIDEO_RE = re.compile(r"-(\d{8}_\d{6})\.avi$")


def pick_segments(listing, start, end, tz):
    """[(stamp_epoch, name, size)] of /sd/videos files recorded during the job, oldest first.
    The machine names each 5-minute segment <job file>-<local yyyymmdd_hhmmss>.avi."""
    out = []
    for name, size, _ in listing:
        m = VIDEO_RE.search(name)
        if not m:
            continue
        try:
            ts = datetime.strptime(m.group(1), "%Y%m%d_%H%M%S").replace(tzinfo=tz).timestamp()
        except ValueError:
            continue
        if start - SEGMENT_SLACK_S <= ts <= end:
            out.append((ts, name, size))
    return sorted(out)


def z1_ffmpeg_args(binary, list_file, step, fps, out):
    w, h = SIZE
    vf = (f"select='not(mod(n\\,{step}))',setpts=N/({fps}*TB),"
          f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p")
    return [binary, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", list_file,
            "-vf", vf, "-r", str(fps), "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
            "-movflags", "+faststart", out]


class Z1Timelapse:
    """After a job, download the machine's own recording (MJPEG AVI, 1 frame/s, 5-minute
    segments in /sd/videos), join and speed it up to an MP4 of about TARGET_S seconds."""

    def __init__(self, hub, root=ROOT):
        self.hub = hub
        self.root = root
        self.task = None
        self.last_path = None

    def on_event(self, etype, data=None):
        if etype == "finished" and data and data.get("start") and data.get("end"):
            self._cancel()
            self.task = self.hub.hass.async_create_background_task(
                self._run(float(data["start"]), float(data["end"])), "makera_companion z1 timelapse")

    def _cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = None

    async def stop(self):
        self._cancel()

    def _keep_going(self):
        """Checked between blocks: the download stops when the machine starts to move or a
        command of the user waits for the connection."""
        t, c = self.hub.tracker, self.hub.controls
        return (self.hub.z1_allowed() and not t.job_active and t.state in ("Idle", "Sleep", "Alarm")
                and not (c and c.waiting))

    async def _quiet(self):
        deadline = time.monotonic() + QUIET_WAIT_S
        while not self._keep_going():
            if self.hub.tracker.job_active or time.monotonic() > deadline:
                return False
            await asyncio.sleep(2)
        return True

    async def _run(self, start, end):
        try:
            await self._fetch(start, end)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the timelapse must never break the integration
            _LOGGER.warning("z1 timelapse failed: %s", err)

    async def _fetch(self, start, end):
        from homeassistant.util import dt as dt_util

        from .client import VIDEOS_DIR, Md5Mismatch, Session, TransferError
        hass = self.hub.hass
        await asyncio.sleep(SETTLE_S)
        if not await self._quiet():
            _LOGGER.info("z1 timelapse skipped: machine busy or offline")
            return
        async with self.hub.net_lock, Session(self.hub.ip, self.hub.z1_allowed) as s:
            listing = await s.listing(VIDEOS_DIR)
        segs = pick_segments(listing, start, end, dt_util.get_default_time_zone())
        if not segs:
            _LOGGER.info("z1 timelapse: no recording found for the job")
            return
        total = sum(size for _, _, size in segs)
        if total > MAX_BYTES:
            _LOGGER.warning("z1 timelapse skipped: %d segments, %d MB", len(segs), total // 1_000_000)
            return
        stamp = datetime.fromtimestamp(start).strftime("%Y%m%d-%H%M%S")
        work = os.path.join(self.root, "z1", stamp)
        await hass.async_add_executor_job(os.makedirs, work, 0o755, True)
        try:
            files, t0 = [], time.monotonic()
            for i, (_ts, name, _size) in enumerate(segs):
                bad_md5 = None
                for attempt in range(SEGMENT_TRIES):
                    if not await self._quiet():
                        raise TransferError("the machine did not stay idle")
                    buf = io.BytesIO()
                    try:
                        async with self.hub.net_lock, Session(self.hub.ip, self.hub.z1_allowed) as s:
                            await s.download(name, buf, self._keep_going)
                        break
                    except Md5Mismatch as err:
                        bad_md5 = err                # judged below, from what arrived
                        break
                    except TransferError as err:
                        if attempt == SEGMENT_TRIES - 1 or self._keep_going():
                            raise                    # not an interruption, or the last try
                        _LOGGER.info("z1 timelapse: %s gave way (%s), trying again", name, err)
                if bad_md5:
                    data = buf.getvalue()
                    await hass.async_add_executor_job(_keep_debug, self.root, name, data)
                    _LOGGER.warning("z1 timelapse: %s; listed size %d, first bytes %s; copy kept in %s/debug",
                                    bad_md5, _size, data[:16].hex(), self.root)
                    if not (data[:4] == b"RIFF" and len(data) == _size):
                        continue
                data = buf.getvalue()
                if data[:4] != b"RIFF":
                    _LOGGER.warning("z1 timelapse: %s is not an AVI file, skipped", name)
                    continue
                path = os.path.join(work, f"s{i:03d}.avi")
                await hass.async_add_executor_job(_write, path, data)
                files.append(path)
            _LOGGER.info("z1 timelapse: %d segments, %d MB in %.0f s", len(files), total // 1_000_000,
                         time.monotonic() - t0)
            if files:
                await self._encode(work, files, start, end - segs[0][0])
        finally:
            await hass.async_add_executor_job(shutil.rmtree, work, True)

    async def _encode(self, work, files, start, seconds):
        hass = self.hub.hass
        binary = await hass.async_add_executor_job(shutil.which, "ffmpeg")
        if not binary:
            _LOGGER.warning("z1 timelapse: ffmpeg not found")
            return
        frames = max(1, int(seconds))                    # the machine records 1 frame per second
        fps = fps_for(frames)
        step = max(1, round(frames / (fps * TARGET_S)))
        list_file = os.path.join(work, "list.txt")
        await hass.async_add_executor_job(_write, list_file,
                                          "".join(f"file '{p}'\n" for p in files).encode())
        out_dir = os.path.join(self.root, "timelapse")
        await hass.async_add_executor_job(os.makedirs, out_dir, 0o755, True)
        out = os.path.join(out_dir, datetime.fromtimestamp(start).strftime("%Y%m%d-%H%M%S") + "-z1.mp4")
        proc = await asyncio.create_subprocess_exec(*z1_ffmpeg_args(binary, list_file, step, fps, out),
                                                    stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), 900)
        except asyncio.TimeoutError:
            proc.kill()
            _LOGGER.warning("z1 timelapse: ffmpeg timed out")
            return
        if proc.returncode != 0 or not await hass.async_add_executor_job(os.path.exists, out):
            _LOGGER.warning("z1 timelapse: ffmpeg failed (%s): %s", proc.returncode,
                            err.decode(errors="replace")[-300:])
            return
        await hass.async_add_executor_job(_prune, out_dir, KEEP)
        self.last_path = out
        used = frames // step
        _LOGGER.info("z1 timelapse %s: %d of %d frames at %d fps", out, used, frames, fps)
        self.hub.timelapse_ready(out, used, round(used / fps, 1), start)
