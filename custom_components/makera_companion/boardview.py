"""Board record pictures (HA-free; numpy and Pillow): the board from above as the camera saw it,
the probed heights on it, the same as a relief, and a strip of the earlier records.

All inputs are on the pixel grid of boardscan.mosaic(): row 0 at the highest Y, X to the right.
"""
import functools
import math
import os

FONTS = os.path.join(os.path.dirname(__file__), "fonts")
BG = (18, 20, 26)
PANEL = (27, 30, 38)
INK = (232, 235, 240)
MUTED = (140, 148, 162)
GRID = (255, 255, 255, 46)
ACCENT = (255, 196, 61)
# viridis, 9 stops
_VIRIDIS = [(68, 1, 84), (71, 44, 122), (59, 81, 139), (44, 113, 142), (33, 144, 141),
            (39, 173, 129), (92, 200, 99), (170, 220, 50), (253, 231, 37)]


def colour(t):
    """t in 0..1 (array) -> RGB float array."""
    import numpy as np
    stops = np.asarray(_VIRIDIS, np.float32)
    f = np.clip(np.nan_to_num(t, nan=0.0), 0, 1) * (len(stops) - 1)
    i = np.clip(f.astype(int), 0, len(stops) - 2)
    w = (f - i)[..., None]
    return stops[i] * (1 - w) + stops[i + 1] * w


@functools.lru_cache(maxsize=32)
def _font(size, bold=False):
    """The font that comes with the integration: Home Assistant's image has none, and the font
    built into Pillow has no × or µ and only Latin letters."""
    from PIL import ImageFont
    try:
        return ImageFont.truetype(os.path.join(FONTS, "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"), size)
    except OSError:
        return ImageFont.load_default(size=size)


def _um(mm):
    return f"{mm * 1000:.0f} µm"


def filled(z):
    """The height field with its unprobed parts filled smoothly from the probed ones (for the
    relief only). Returns (field, probed mask), or (zeros, all-False mask) without any data."""
    import numpy as np
    known = np.isfinite(z)
    if not known.any():
        return np.zeros(z.shape, np.float32), known
    out = np.where(known, z, float(np.nanmean(z))).astype(np.float32)
    if known.all():
        return out, known
    # coarse-to-fine diffusion: unknown cells relax to the mean of their neighbours
    small = max(1, min(z.shape) // 64)
    for step in (small * 4, small * 2, small, 1):
        for _ in range(60):
            pad = np.pad(out, step, mode="edge")
            avg = (pad[:-2 * step, step:-step] + pad[2 * step:, step:-step]
                   + pad[step:-step, :-2 * step] + pad[step:-step, 2 * step:]) / 4
            out = np.where(known, out, avg)
    return out, known


def heat(rgb, z, lo, hi, step_mm):
    """The photo in grey with the heights in colour over it and contour lines every step_mm."""
    import numpy as np
    grey = rgb.astype(np.float32).mean(-1, keepdims=True)
    base = grey * 0.55 + 22
    known = np.isfinite(z)
    t = (np.nan_to_num(z, nan=lo) - lo) / max(hi - lo, 1e-9)
    col = colour(t)
    shade = 0.55 + 0.45 * (grey / 255.0)                     # the cuts stay visible through the colour
    out = np.where(known[..., None], col * shade * 0.86 + base * 0.14, base * 0.8)
    if step_mm > 0:
        level = np.floor(np.nan_to_num(z, nan=lo) / step_mm)
        line = np.zeros(z.shape, bool)
        line[:-1] |= level[:-1] != level[1:]
        line[:, :-1] |= level[:, :-1] != level[:, 1:]
        line &= known
        line[:-1] &= known[1:]
        line[:, :-1] &= known[:, 1:]
        out[line] = out[line] * 0.45 + 255 * 0.55
    return np.clip(out, 0, 255).astype(np.uint8)


def relief(rgb, z, px_mm, size=(760, 560), gain=None, azimuth=-34.0, elevation=38.0, cell_mm=0.8):
    """The board as a lit surface with the photo on it, seen from the low-X low-Y corner.
    Heights are multiplied by `gain` (default: the height range drawn as 12 % of the long side).
    Returns (RGB uint8 array, gain)."""
    import numpy as np
    from PIL import Image, ImageDraw
    field, known = filled(z)
    h, w = field.shape
    span = float(field.max() - field.min())
    if gain is None:
        gain = 0.12 * max(h, w) / px_mm / span if span > 1e-6 else 0.0
    k = max(1, int(round(cell_mm * px_mm)))               # picture pixels per mesh cell
    hh, ww = h // k, w // k

    def cells(a):                                         # the mean over each mesh cell
        return a[:hh * k, :ww * k].reshape(hh, k, ww, k, *a.shape[2:]).mean((1, 3))
    tex = cells(rgb.astype(np.float32))
    kn = cells(known.astype(np.float32)) > 0.5
    # corners of the cells
    xs = (np.arange(ww + 1) * k - w / 2) / px_mm
    ys = (h / 2 - np.arange(hh + 1) * k) / px_mm
    gx, gy = np.meshgrid(xs, ys)
    zi = np.pad(field, ((0, k), (0, k)), mode="edge")[::k, ::k][:hh + 1, :ww + 1]
    gz = (zi - float(field.mean())) * gain
    a, e = math.radians(azimuth), math.radians(elevation)
    rx = gx * math.cos(a) - gy * math.sin(a)
    ry = gx * math.sin(a) + gy * math.cos(a)
    sx, sy = rx, ry * math.sin(e) + gz * math.cos(e)
    depth = ry * math.cos(e) - gz * math.sin(e)           # larger = farther
    W, H = size
    pad = 22
    s = min((W - 2 * pad) / (sx.max() - sx.min()), (H - 2 * pad) / (sy.max() - sy.min() + 1e-6))
    px = (sx - (sx.max() + sx.min()) / 2) * s + W / 2
    py = H / 2 - (sy - (sy.max() + sy.min()) / 2) * s
    # one normal per cell from its diagonals; light from the upper left
    d1 = np.stack([gx[1:, 1:] - gx[:-1, :-1], gy[1:, 1:] - gy[:-1, :-1], gz[1:, 1:] - gz[:-1, :-1]], -1)
    d2 = np.stack([gx[1:, :-1] - gx[:-1, 1:], gy[1:, :-1] - gy[:-1, 1:], gz[1:, :-1] - gz[:-1, 1:]], -1)
    n = np.cross(d2, d1)
    n /= np.linalg.norm(n, axis=-1, keepdims=True) + 1e-12
    n *= np.sign(n[..., 2:3]) + (n[..., 2:3] == 0)
    light = np.array([-0.45, 0.35, 0.82])
    light /= np.linalg.norm(light)
    lit = np.clip((n * light).sum(-1), 0, 1)
    col = np.where(kn[..., None], tex, tex.mean(-1, keepdims=True) * 0.55 + 24) * (0.30 + 0.90 * lit)[..., None]
    col = np.clip(col, 0, 255).astype(np.uint8)
    far = (depth[:-1, :-1] + depth[1:, 1:]) / 2
    img = Image.new("RGB", size, PANEL)
    draw = ImageDraw.Draw(img)
    for idx in np.argsort(-far, axis=None):               # far cells first
        j, i = divmod(int(idx), ww)
        draw.polygon([(px[j, i], py[j, i]), (px[j, i + 1], py[j, i + 1]),
                      (px[j + 1, i + 1], py[j + 1, i + 1]), (px[j + 1, i], py[j + 1, i])],
                     fill=tuple(int(c) for c in col[j, i]))
    return np.asarray(img), gain


def _panel(draw, box, title, sub=""):
    x0, y0, x1, y1 = box
    draw.rounded_rectangle(box, 14, fill=PANEL)
    draw.text((x0 + 18, y0 + 12), title, font=_font(19, True), fill=INK)
    if sub:
        draw.text((x0 + 18, y0 + 38), sub, font=_font(13), fill=MUTED)


def _fit(img, box):
    """Paste an image centred in a box, scaled to fit; returns (left, top, scale)."""
    from PIL import Image
    x0, y0, x1, y1 = box
    s = min((x1 - x0) / img.width, (y1 - y0) / img.height)
    size = (max(1, int(img.width * s)), max(1, int(img.height * s)))
    return img.resize(size, Image.LANCZOS), (x0 + (x1 - x0 - size[0]) // 2, y0 + (y1 - y0 - size[1]) // 2), s


def _axes(draw, origin, scale, extent, px_mm, zero):
    """Millimetre ticks around a top view. zero: bed X/Y that is shown as 0,0 (the work origin)."""
    left, top = origin
    x0, y0, x1, y1 = extent
    font = _font(11)
    w, h = (x1 - x0) * px_mm * scale, (y1 - y0) * px_mm * scale
    for v in range(int(math.ceil((x0 - zero[0]) / 25)) * 25, int((x1 - zero[0]) // 25) * 25 + 1, 25):
        x = left + (v + zero[0] - x0) * px_mm * scale
        draw.line([(x, top + h), (x, top + h + 5)], fill=MUTED)
        draw.text((x, top + h + 7), str(v), font=font, fill=MUTED, anchor="ma")
    for v in range(int(math.ceil((y0 - zero[1]) / 25)) * 25, int((y1 - zero[1]) // 25) * 25 + 1, 25):
        y = top + h - (v + zero[1] - y0) * px_mm * scale
        draw.line([(left - 5, y), (left, y)], fill=MUTED)
        draw.text((left - 8, y), str(v), font=font, fill=MUTED, anchor="rm")


def _to_px(origin, scale, extent, px_mm, x, y):
    return (origin[0] + (x - extent[0]) * px_mm * scale, origin[1] + (extent[3] - y) * px_mm * scale)


def render(record, size=(1760, 1040)):
    """The board record as one picture (PNG bytes). record:
    name, when (text), rgb, views, extent, px_mm, covered   the scan (rgb None: no camera picture)
    z (field or None), points [(x, y, z)], outliers [(x, y)]   the heights
    rect (board, bed coordinates), zero (bed X/Y of the work origin)
    areas [{"name", "rect"}] job cutting areas, facts [text, ...], history [{"when", "rgb", "note"}]
    """
    import io

    import numpy as np
    from PIL import Image, ImageDraw
    W, H = size
    img = Image.new("RGB", size, BG)
    d = ImageDraw.Draw(img, "RGBA")
    px_mm, extent = record["px_mm"], record["extent"]
    rect, zero = record["rect"], record.get("zero") or record["rect"][:2]
    z = record.get("z")
    rgb = record.get("rgb")
    if rgb is None:
        shape = z.shape if z is not None else (int((extent[3] - extent[1]) * px_mm), int((extent[2] - extent[0]) * px_mm))
        rgb = np.full(shape + (3,), 96, np.uint8)
    has_z = z is not None and bool(np.isfinite(z).any())
    # ---------------------------------------------------------------- header
    d.text((34, 22), record.get("name") or "Board", font=_font(34, True), fill=INK)
    d.text((36, 66), record.get("when") or "", font=_font(16), fill=MUTED)
    x = W - 34
    for text in reversed(record.get("facts") or []):
        tw = d.textlength(text, font=_font(15))
        d.rounded_rectangle((x - tw - 24, 30, x, 62), 16, fill=PANEL)
        d.text((x - tw - 12, 37), text, font=_font(15), fill=INK)
        x -= tw + 34
    top, bottom = 100, H - 150 if record.get("history") else H - 28
    col_w = int((W - 34 * 2 - 22 * 2) * 0.29)
    boxes = [(34, top, 34 + col_w, bottom), (34 + col_w + 22, top, 34 + 2 * col_w + 22, bottom),
             (34 + 2 * col_w + 44, top, W - 34, bottom)]
    # ---------------------------------------------------------------- photo
    views = record.get("views")
    if views is None:
        covered = "no camera picture"
    elif record.get("covered") is not None:
        covered = f"{record['covered'] * 100:.0f} % of the board seen"
    else:
        covered = f"{float((views > 0).mean()) * 100:.0f} % of the picture seen"
    _panel(d, boxes[0], "Camera", covered)
    inner = (boxes[0][0] + 44, boxes[0][1] + 66, boxes[0][2] - 16, boxes[0][3] - 34)
    photo, origin, scale = _fit(Image.fromarray(rgb), inner)
    img.paste(photo, origin)
    _axes(d, origin, scale, extent, px_mm, zero)
    corners = [_to_px(origin, scale, extent, px_mm, *p) for p in
               ((rect[0], rect[1]), (rect[2], rect[1]), (rect[2], rect[3]), (rect[0], rect[3]))]
    d.line(corners + corners[:1], fill=(255, 255, 255, 150), width=2)
    for area in record.get("areas") or []:
        a = area["rect"]
        p0, p1 = _to_px(origin, scale, extent, px_mm, a[0], a[3]), _to_px(origin, scale, extent, px_mm, a[2], a[1])
        d.rectangle((*p0, *p1), outline=ACCENT + (230,), width=2)
        d.text((p0[0] + 4, p0[1] + 3), area["name"], font=_font(12, True), fill=ACCENT)
    # ---------------------------------------------------------------- heights
    if has_z:
        vals = z[np.isfinite(z)]
        lo, hi = float(np.percentile(vals, 1)), float(np.percentile(vals, 99))
        if hi - lo < 1e-4:
            hi = lo + 1e-4
        step = next(s for s in (0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0) if (hi - lo) / s <= 12)
        n = len(record.get("points") or [])
        _panel(d, boxes[1], "Heights", f"{n} probed points · range {_um(float(vals.max() - vals.min()))} · lines every {_um(step)}")
        inner = (boxes[1][0] + 44, boxes[1][1] + 66, boxes[1][2] - 62, boxes[1][3] - 34)
        hm, o2, s2 = _fit(Image.fromarray(heat(rgb, z, lo, hi, step)), inner)
        img.paste(hm, o2)
        _axes(d, o2, s2, extent, px_mm, zero)
        bad = {(round(x, 2), round(y, 2)) for x, y in record.get("outliers") or []}
        for x, y, _v in record.get("points") or []:
            cx, cy = _to_px(o2, s2, extent, px_mm, x, y)
            if (round(x, 2), round(y, 2)) in bad:
                d.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), outline=(255, 80, 80, 255), width=2)
            d.ellipse((cx - 2, cy - 2, cx + 2, cy + 2), fill=(255, 255, 255, 235), outline=(0, 0, 0, 160))
        # colour bar
        bx0, bx1 = boxes[1][2] - 46, boxes[1][2] - 30
        by0, by1 = o2[1], o2[1] + hm.height
        bar = colour(np.linspace(1, 0, max(2, by1 - by0))[:, None].repeat(bx1 - bx0, 1))
        img.paste(Image.fromarray(bar.astype(np.uint8)), (bx0, by0))
        for t in (0, 0.5, 1):
            d.text((bx1 + 4, by1 - t * (by1 - by0)), f"{(lo + t * (hi - lo)) * 1000:+.0f}", font=_font(11),
                   fill=MUTED, anchor="lm")
        d.text((bx0, by0 - 16), "µm", font=_font(11), fill=MUTED)
        surf, gain = relief(rgb, z, px_mm, (boxes[2][2] - boxes[2][0] - 24, boxes[2][3] - boxes[2][1] - 84))
        _panel(d, boxes[2], "Relief", f"heights drawn ×{gain:.0f} · lit from the upper left · grey where nothing was probed")
        img.paste(Image.fromarray(surf), (boxes[2][0] + 12, boxes[2][1] + 66))
    else:
        _panel(d, boxes[1], "Heights", "no probed heights on this board yet")
        _panel(d, boxes[2], "Relief", "needs probed heights")
    # ---------------------------------------------------------------- history
    hist = record.get("history") or []
    if hist:
        y0 = H - 136
        d.text((36, y0), "Earlier records", font=_font(15, True), fill=INK)
        x = 36
        for item in hist[-9:]:
            thumb = Image.fromarray(item["rgb"])
            thumb.thumbnail((120, 92))
            img.paste(thumb, (x, y0 + 26))
            d.text((x + thumb.width + 8, y0 + 30), item["when"], font=_font(12, True), fill=INK)
            for i, line in enumerate((item.get("note") or "").split("\n")[:3]):
                d.text((x + thumb.width + 8, y0 + 48 + 16 * i), line, font=_font(12), fill=MUTED)
            x += thumb.width + 172
            if x > W - 200:
                break
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
