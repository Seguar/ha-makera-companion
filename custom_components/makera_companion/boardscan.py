"""Board record, the HA-free part: a picture of the whole board from above, built from camera
frames taken at several bed positions; the probed heights as one surface on that picture; and
how the board sits compared with an earlier picture. Needs numpy (a requirement in the manifest)
and Pillow (part of Home Assistant); imported only when used.

Coordinates. "Bed" X/Y are machine X/Y of the spindle when it stands over a point of the bed, so
a point of the board keeps its bed coordinates while the bed moves. The camera is fixed to the
machine frame and the bed moves in Y under it, so for a flat surface

    pixel (u, v) ~ H · (bed X, bed Y − spindle machine Y, 1)

with one 3x3 matrix H (the calibration, from machine.json). H belongs to one surface height:
a board much thicker or thinner than the calibrated one appears shifted.
"""
import math

PX_MM = 5.0              # picture resolution (pixels per mm)
MARGIN_MM = 6.0          # shown around the board
BORDER_PX = 4            # camera pixels at the frame edge that are not used
GLARE = 232              # brightest channel above this: the work light's reflection
DARK = 22
MAX_SCALE = 6.0          # camera pixels per mm above which more is not better
MIN_SCALE = 1.2          # below this a view is too coarse to use
STALE_DIFF = 2.5         # mean absolute difference (0..255) below which two frames are the same view.
                         # Measured on the Z1 Pro camera: 0.7-1.5 for a repeated frame, 5.9 and more
                         # after a 10 mm bed move over a board
MIN_STEP_MM = 10.0       # stops are at least this far apart, so that a new frame can be told from an old one
SAME_STOP_MM = 0.5       # two stops this close are one
SHIFT_MAX_MM = 6.0       # largest board shift the comparison looks for
SHIFT_BAND = 0.12        # the comparison uses detail up to about this many cycles per picture pixel


class ScanError(Exception):
    pass


class Calib:
    """The camera calibration: H as 9 numbers (rows), the frame size it was fitted on, and
    optionally the spindle machine-Y range the scan may use."""

    def __init__(self, h, size=(640, 480), y_range=None, name=None):
        import numpy as np
        m = np.asarray(h, dtype=float).reshape(3, 3)
        if not np.isfinite(m).all() or abs(np.linalg.det(m)) < 1e-12 or m[2, 2] == 0:
            raise ValueError("camera matrix must be 9 finite numbers of an invertible matrix")
        self.h = m / m[2, 2]
        self.size = (int(size[0]), int(size[1]))
        if min(self.size) < 16:
            raise ValueError("bad camera frame size")
        self.y_range = None
        if y_range is not None:
            lo, hi = float(y_range[0]), float(y_range[1])
            if not (math.isfinite(lo) and math.isfinite(hi)) or lo >= hi:
                raise ValueError("camera y_range must be [low, high] machine Y")
            self.y_range = (lo, hi)
        self.name = name

    @classmethod
    def from_dict(cls, d):
        unknown = set(d) - {"h", "size", "y_range", "name"}
        if unknown:
            raise ValueError(f"unknown camera keys: {', '.join(sorted(unknown))}")
        return cls(d["h"], d.get("size", (640, 480)), d.get("y_range"), d.get("name"))

    def project(self, x, y, spindle_y):
        """Bed X/Y (arrays) -> camera u, v and the homogeneous divisor (positive in front)."""
        h = self.h
        d = y - spindle_y
        den = h[2, 0] * x + h[2, 1] * d + h[2, 2]
        return (h[0, 0] * x + h[0, 1] * d + h[0, 2]) / den, (h[1, 0] * x + h[1, 1] * d + h[1, 2]) / den, den

    def band(self, x0, x1):
        """(low, high) of bed Y − spindle Y that is inside the frame for every X in x0..x1 at a
        usable scale: the strip of the board one frame shows across its whole width."""
        import numpy as np
        xs = np.linspace(x0, x1, 25)
        ds = np.linspace(-400.0, 400.0, 3201)
        gx, gd = np.meshgrid(xs, ds)
        u, v, den = self.project(gx, gd, 0.0)
        w, hgt = self.size
        ok = (den > 0) & (u > BORDER_PX) & (u < w - BORDER_PX) & (v > BORDER_PX) & (v < hgt - BORDER_PX)
        ok &= _scale(u, v, ds[1] - ds[0], xs[1] - xs[0]) >= MIN_SCALE
        every = ok.all(axis=1)
        if not every.any():
            raise ScanError("the camera does not see the board's full width at any bed position")
        idx = np.flatnonzero(every)
        # the longest run
        runs = np.split(idx, np.flatnonzero(np.diff(idx) > 1) + 1)
        run = max(runs, key=len)
        return float(ds[run[0]]), float(ds[run[-1]])


def _scale(u, v, step_rows, step_cols):
    """Camera pixels per mm at each sample of a regular grid (rows: Y, columns: X)."""
    import numpy as np
    du_r, du_c = np.gradient(u, step_rows, step_cols)
    dv_r, dv_c = np.gradient(v, step_rows, step_cols)
    return np.sqrt(np.abs(du_c * dv_r - du_r * dv_c))


def stops(calib, rect, views=3, max_stops=40):
    """Spindle machine-Y positions from which the whole board (rect: bed x0, y0, x1, y1) is seen
    `views` times over. Evenly spaced, lowest first, at least MIN_STEP_MM apart, each inside
    calib.y_range when that is given (rounded inwards to the 0.001 mm of the console line). The
    part of the board that cannot be seen from the allowed positions is reported by the
    picture's coverage, not here; only a board that no allowed position shows is an error."""
    x0, y0, x1, y1 = rect
    lo, hi = calib.band(x0, x1)
    width = hi - lo
    first, last = y0 - hi + width / views, y1 - lo - width / views     # first / last useful stop
    if first > last:
        first = last = (first + last) / 2
    if calib.y_range:
        low, high = math.ceil(calib.y_range[0] * 1000 - 1e-6) / 1000, math.floor(calib.y_range[1] * 1000 + 1e-6) / 1000
        if low > high or y0 - hi > high or y1 - lo < low:       # no allowed position shows any of it
            raise ScanError("the board is outside the bed positions the camera scan may use")
        first, last = min(max(first, low), high), min(max(last, low), high)
    n = 1 if last - first < SAME_STOP_MM else math.ceil((last - first) / (width / views) - 1e-9) + 1
    while n > 2 and (last - first) / (n - 1) < MIN_STEP_MM:
        n -= 1
    if n == 2 and last - first < MIN_STEP_MM:
        # two stops are needed to see both ends: move them apart (they then see more, not less)
        mid = (first + last) / 2
        first, last = mid - MIN_STEP_MM / 2, mid + MIN_STEP_MM / 2
        if calib.y_range:
            first, last = first + max(0.0, low - first) - max(0.0, last - high), last + max(0.0, low - first) - max(0.0, last - high)
            if first < low or last > high:                 # the allowed range itself is shorter
                first = last = min(max(mid, low), high)
                n = 1
    if n > max_stops:
        raise ScanError(f"the scan would need {n} stops")
    if n == 1:
        ys = [(first + last) / 2]
    else:
        ys = [first + (last - first) * i / (n - 1) for i in range(n)]
    ys = [round(y, 3) for y in ys]
    if calib.y_range:
        ys = [min(max(y, low), high) for y in ys]
    return ys


def same_view(a, b):
    """True when two frames show the same thing: the camera sent an old frame after a move."""
    import numpy as np
    if a.shape != b.shape:
        return False
    return float(np.abs(a[::4, ::4].astype(np.int16) - b[::4, ::4].astype(np.int16)).mean()) < STALE_DIFF


def decode(jpeg, size=None):
    """A camera JPEG as an RGB array, scaled to the calibration's frame size if it differs."""
    import io

    import numpy as np
    from PIL import Image
    img = Image.open(io.BytesIO(jpeg)).convert("RGB")
    if size and img.size != tuple(size):
        if abs(img.size[0] / img.size[1] - size[0] / size[1]) > 0.02:
            raise ScanError(f"camera frame is {img.size[0]}x{img.size[1]}, the calibration is for {size[0]}x{size[1]}")
        img = img.resize(tuple(size), Image.BILINEAR)
    return np.asarray(img)


def _blur(a, radius):
    """Gaussian blur of a float array (Pillow blurs 8-bit images only)."""
    import numpy as np
    from PIL import Image, ImageFilter
    top = float(a.max())
    if top <= 0:
        return a
    img = Image.fromarray((a / top * 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(radius))
    return np.asarray(img).astype(np.float32) * (top / 255)


def mosaic(frames, calib, rect, px_mm=PX_MM, margin=MARGIN_MM):
    """frames: [(spindle machine Y, RGB array)]. Returns a dict:
    rgb      uint8 H x W x 3, row 0 at the highest Y (as seen from above, X to the right)
    views    uint8 H x W, how many frames show each point
    extent   (x0, y0, x1, y1) bed mm of the picture's edges
    px_mm, gains (exposure factor per frame), covered (share of the board with at least one view)
    """
    import numpy as np
    from PIL import Image, ImageFilter
    if not frames:
        raise ScanError("no camera frames")
    x0, y0, x1, y1 = rect
    ex = (x0 - margin, y0 - margin, x1 + margin, y1 + margin)
    xs = np.arange(ex[0], ex[2], 1 / px_mm) + 0.5 / px_mm
    ys = (np.arange(ex[1], ex[3], 1 / px_mm) + 0.5 / px_mm)[::-1]
    gx, gy = np.meshgrid(xs.astype(np.float32), ys.astype(np.float32))
    w, h = calib.size
    colours, weights = [], []
    for spindle_y, rgb in frames:
        if rgb.shape[:2] != (h, w):
            raise ScanError("a frame does not have the calibration's size")
        rgb = rgb.astype(np.float32)
        u, v, den = calib.project(gx, gy, spindle_y)
        inside = (den > 0) & (u > BORDER_PX) & (u < w - 1 - BORDER_PX) & (v > BORDER_PX) & (v < h - 1 - BORDER_PX)
        ui, vi = np.clip(u, 0, w - 2), np.clip(v, 0, h - 2)
        u0, v0 = np.floor(ui).astype(np.intp), np.floor(vi).astype(np.intp)
        fu, fv = (ui - u0)[..., None], (vi - v0)[..., None]
        c = (rgb[v0, u0] * (1 - fu) * (1 - fv) + rgb[v0, u0 + 1] * fu * (1 - fv)
             + rgb[v0 + 1, u0] * (1 - fu) * fv + rgb[v0 + 1, u0 + 1] * fu * fv)
        scale = _scale(u, v, -1 / px_mm, 1 / px_mm)
        top = c.max(-1)
        # the reflection of the work light, grown a little: its rim is washed out too
        glare = np.asarray(Image.fromarray(((top > GLARE) * 255).astype(np.uint8)).filter(
            ImageFilter.MaxFilter(2 * int(2 * px_mm) + 1))) > 0
        edge = np.minimum.reduce([u - BORDER_PX, w - 1 - BORDER_PX - u, v - BORDER_PX, h - 1 - BORDER_PX - v])
        edge = np.clip(edge / 50.0, 0, 1)
        good = inside & ~glare & (top > DARK) & (scale >= MIN_SCALE)
        weights.append(np.where(good, np.minimum(scale, MAX_SCALE) ** 2 * edge ** 2, 0).astype(np.float32))
        colours.append(c)
    c, wt = np.stack(colours), np.stack(weights)
    seen = wt > 0
    gains = _gains(c, seen)
    c *= gains[:, None, None, None]
    # soft edges between frames; every usable pixel keeps some weight (the 8-bit blur rounds small
    # ones to zero), so what counts as seen is what is drawn
    top_w = float(wt.max()) or 1.0
    soft = np.stack([(_blur(one, 1.2 * px_mm) + 1e-3 * top_w) * mask for one, mask in zip(wt, seen)])
    total = soft.sum(0)
    out = (c * soft[..., None]).sum(0) / np.maximum(total, 1e-9)[..., None]
    out[total <= 0] = (34, 36, 42)
    views = (soft > 0).sum(0).astype(np.uint8)
    on_board = (gx >= x0) & (gx <= x1) & (gy >= y0) & (gy <= y1)
    return {"rgb": np.clip(out, 0, 255).astype(np.uint8), "views": views, "extent": ex, "px_mm": px_mm,
            "gains": [round(float(g), 3) for g in gains],
            "covered": round(float((views[on_board] > 0).mean()), 4) if on_board.any() else 0.0}


def _gains(c, seen):
    """One exposure factor per frame so that places seen by two frames agree (the camera's
    auto exposure follows the reflection of the light)."""
    import numpy as np
    n = len(c)
    if n < 2:
        return np.ones(n, np.float32)
    lum = np.log(np.clip(c.mean(-1), 1, 255))
    rows, rhs = [], []
    for i in range(n):
        for j in range(i + 1, n):
            both = seen[i] & seen[j]
            if int(both.sum()) > 400:
                row = np.zeros(n)
                row[i], row[j] = 1, -1
                rows.append(row)
                rhs.append(float(np.median(lum[j][both] - lum[i][both])))
    if not rows:
        return np.ones(n, np.float32)
    rows.append(np.ones(n))          # the mean exposure stays
    rhs.append(0.0)
    g = np.linalg.lstsq(np.array(rows), np.array(rhs), rcond=None)[0]
    return np.exp(np.clip(g, -0.7, 0.7)).astype(np.float32)


SECOND_PEAK_MM = 0.8     # a second match further than this from the best one is another answer


def shift(reference, current, rect=None, max_mm=SHIFT_MAX_MM):
    """How far the board in `current` sits from where it is in `reference` (two mosaics of the
    same extent): (dx mm, dy mm, score 0..1). Phase correlation of the edges in both pictures
    (cuts, pads, the outline): lighting and exposure do not matter. With `rect` (the board on
    the bed) only the board itself is compared: the bed around it does not move with it.

    The score is how much better the best match is than the next best one somewhere else:
    near 1 for the same board, near 0 for pictures that have nothing in common, and low too when
    two answers are about equally good (a plain board whose few marks moved, while the light
    and the seams between frames stayed). Y (across the camera's view) is resolved finer than X
    (away from the camera)."""
    import numpy as np
    a, b = reference, current
    if a["rgb"].shape != b["rgb"].shape or a["px_mm"] != b["px_mm"]:
        raise ScanError("the two pictures do not cover the same area")
    both = (a["views"] > 0) & (b["views"] > 0)
    if rect is not None:
        ex, px = a["extent"], a["px_mm"]
        rows, cols = both.shape
        gx = ex[0] + (np.arange(cols) + 0.5) / px
        gy = ex[3] - (np.arange(rows) + 0.5) / px
        both &= ((gx >= rect[0]) & (gx <= rect[2]))[None, :] & ((gy >= rect[1]) & (gy <= rect[3]))[:, None]
    if both.mean() < 0.2:
        raise ScanError("the two pictures share too little of the board")

    def edges(m):
        g = _blur(m["rgb"].astype(np.float32).mean(-1), 1.0)
        gy_, gx_ = np.gradient(g)
        e = np.hypot(gx_, gy_) * both
        return e - e[both].mean() * both
    ea, eb = edges(a), edges(b)
    spec = np.fft.rfft2(ea) * np.conj(np.fft.rfft2(eb))
    fy, fx = np.fft.fftfreq(ea.shape[0])[:, None], np.fft.rfftfreq(ea.shape[1])[None, :]
    low = np.exp(-(fx ** 2 + fy ** 2) / (2 * SHIFT_BAND ** 2))        # the fine detail is camera noise
    corr = np.fft.irfft2(spec / np.maximum(np.abs(spec), 1e-9) * low, s=ea.shape)
    corr /= float(np.fft.irfft2(low * np.ones_like(spec), s=ea.shape)[0, 0])   # 1 for two equal pictures
    r = min(int(round(max_mm * a["px_mm"])), min(ea.shape) // 2 - 1)
    win = np.roll(np.roll(corr, r, 0), r, 1)[:2 * r + 1, :2 * r + 1]         # shifts -r..r, zero at the centre
    iy, ix = np.unravel_index(int(np.argmax(win)), win.shape)
    best = float(win[iy, ix])
    k = max(1, int(round(SECOND_PEAK_MM * a["px_mm"])))
    rest = win.copy()
    rest[max(0, iy - k):iy + k + 1, max(0, ix - k):ix + k + 1] = -1.0
    second = max(0.0, float(rest.max()))

    def refine(minus, centre, plus):                 # sub-pixel: a parabola through the peak
        d = minus - 2 * centre + plus
        return 0.0 if d >= 0 else 0.5 * (minus - plus) / d
    sy = refine(win[iy - 1, ix], best, win[iy + 1, ix]) if 0 < iy < 2 * r else 0.0
    sx = refine(win[iy, ix - 1], best, win[iy, ix + 1]) if 0 < ix < 2 * r else 0.0
    # the peak is at the displacement of `reference` relative to `current`; rows grow downwards (-Y)
    return (round(float(-(ix - r + sx) / a["px_mm"]), 3), round(float((iy - r + sy) / a["px_mm"]), 3),
            round(max(0.0, min(1.0, best - second)), 3))


# ---------------------------------------------------------------------- heights
JOIN_MM = 20.0           # grids closer than this without overlapping are joined at their nearest points


def _join(points, gxs, gys, z):
    """The offset for a grid that overlaps nothing: its points nearest to the points already
    there get the same height on average (each map has its own zero; the true step between
    two separate maps was never measured)."""
    import numpy as np
    if not points:
        return 0.0
    have = np.asarray(points, float)
    mx, my = np.meshgrid(gxs, gys)
    new = np.stack([mx.ravel(), my.ravel(), z.ravel()], 1)
    dist = np.hypot(new[:, None, 0] - have[None, :, 0], new[:, None, 1] - have[None, :, 1])
    near = np.argwhere(dist <= min(JOIN_MM, float(dist.min()) + 6.0))
    if float(dist.min()) > JOIN_MM or not len(near):
        return 0.0
    return float(np.mean(have[near[:, 1], 2] - new[near[:, 0], 2]))


def surface(grids, rect, px_mm=PX_MM, margin=MARGIN_MM):
    """One height surface from probe grids on the board. grids: [{"x": [...], "y": [...],
    "z": [[...]] (rows along y), "origin": (bed x, bed y of the grid's 0,0)}], oldest first; a
    later grid replaces an earlier one where they overlap. Every grid has its own zero, so each
    is first moved by the mean difference to what is already there (when they overlap).
    Returns {"z": float32 H x W in mm (nan where nothing was probed), "points": [(bed x, bed y,
    z)], "offsets": [...], "extent"} on the same pixel grid as mosaic()."""
    import numpy as np
    x0, y0, x1, y1 = rect
    ex = (x0 - margin, y0 - margin, x1 + margin, y1 + margin)
    xs = np.arange(ex[0], ex[2], 1 / px_mm) + 0.5 / px_mm
    ys = (np.arange(ex[1], ex[3], 1 / px_mm) + 0.5 / px_mm)[::-1]
    field = np.full((len(ys), len(xs)), np.nan, np.float32)
    points, offsets = [], []
    for g in grids:
        gxs = np.asarray(g["x"], float) + g["origin"][0]
        gys = np.asarray(g["y"], float) + g["origin"][1]
        z = np.asarray(g["z"], float)
        if z.shape != (len(gys), len(gxs)) or len(gxs) < 2 or len(gys) < 2:
            continue
        cols = np.flatnonzero((xs >= gxs[0]) & (xs <= gxs[-1]))
        rows = np.flatnonzero((ys >= gys[0]) & (ys <= gys[-1]))
        if not len(cols) or not len(rows):
            continue
        fx = np.interp(xs[cols], gxs, np.arange(len(gxs)))
        fy = np.interp(ys[rows], gys, np.arange(len(gys)))
        ix, iy = np.clip(fx.astype(int), 0, len(gxs) - 2), np.clip(fy.astype(int), 0, len(gys) - 2)
        tx, ty = (fx - ix)[None, :], (fy - iy)[:, None]
        patch = (z[np.ix_(iy, ix)] * (1 - tx) * (1 - ty) + z[np.ix_(iy, ix + 1)] * tx * (1 - ty)
                 + z[np.ix_(iy + 1, ix)] * (1 - tx) * ty + z[np.ix_(iy + 1, ix + 1)] * tx * ty)
        old = field[np.ix_(rows, cols)]
        both = np.isfinite(old)
        if both.sum() >= 20:
            offset = float(np.mean(old[both] - patch[both]))
        else:
            offset = _join(points, gxs, gys, z)
        offsets.append(round(offset, 4))
        field[np.ix_(rows, cols)] = patch + offset
        points = [p for p in points if not (gxs[0] <= p[0] <= gxs[-1] and gys[0] <= p[1] <= gys[-1])]
        points += [(float(px), float(py), float(z[j, i] + offset))
                   for j, py in enumerate(gys) for i, px in enumerate(gxs)]
    return {"z": field, "points": points, "offsets": offsets, "extent": ex, "px_mm": px_mm}
