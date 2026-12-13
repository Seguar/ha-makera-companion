"""The motion check as a picture: what the motion guard simulated, from where, and what it refused.
HA-free; needs Pillow (in HA).

Left: the moves seen from above in machine X/Y (back of the machine at the top), with the board
outline, the keep-outs and the start. Right: work Z move by move, with the board top (Z0), the
lowest rapid height and the deepest allowed cut. The refused move is the thick red one.
"""
import io

SIZE = (1100, 760)
HEADER = 74
# light surface; one hue per kind of move, a red reserved for the refusal and the keep-outs
INK, MUTED, RULE = (25, 25, 25), (95, 100, 110), (226, 229, 234)
TOP_MOVE = (188, 194, 204)          # above everything on the bed
RAPID = (222, 133, 20)              # a rapid below the machine's top
FEED_AIR = (102, 160, 214)          # a feed above the board top (Z >= 0)
CUT = (21, 82, 170)                 # a feed into the board (Z < 0)
REFUSED = (211, 47, 47)
PASSED = (46, 125, 50)
BOARD_FILL, BOARD_EDGE = (234, 242, 235), (110, 150, 118)
OLD_CUT = (174, 181, 182)
KEEP_FILL = (253, 228, 228)
BED_X = (-206.0, 0.0)
BED_Y = (-206.0, 0.0)
MAX_PROFILE = 20000                  # moves drawn one by one in the Z profile; more are binned


def _fonts():
    from PIL import ImageFont
    try:
        return (ImageFont.load_default(size=22), ImageFont.load_default(size=15),
                ImageFont.load_default(size=13))
    except TypeError:                                    # Pillow < 10.1
        f = ImageFont.load_default()
        return f, f, f


def _kind(move, model):
    """Colour and width of one recorded move (line, kind, from Pos, to Pos, arc)."""
    _no, kind, a, b, _arc = move
    if a.top and b.top:
        return TOP_MOVE, 1
    if kind == 0:
        return RAPID, 2
    z = min(v for v in (a.z, b.z) if v is not None) if (a.z is not None or b.z is not None) else 0.0
    return (CUT, 2) if z < 0 else (FEED_AIR, 2)


def _path(move):
    _no, _kind, a, b, arc = move
    return [a.point()] + (arc or []) + [b.point()]


def render(sim, model, error=None, title="", subtitle="", size=SIZE):
    """PNG of a Sim after run() or a refused move (error: the MotionError, or None)."""
    from PIL import Image, ImageDraw

    w, h = size
    img = Image.new("RGB", size, (255, 255, 255))
    d = ImageDraw.Draw(img)
    big, font, small = _fonts()
    moves = list(sim.trace or [])
    bad = None
    if error is not None and sim.attempt is not None:
        bad = sim.attempt

    # ---------------------------------------------------------------- header
    verdict, colour = ("REFUSED", REFUSED) if error is not None else ("PASSED", PASSED)
    d.rounded_rectangle((14, 12, 14 + 112, 42), 6, fill=colour)
    d.text((14 + 56, 27), verdict, anchor="mm", font=font, fill=(255, 255, 255))
    d.text((140, 14), title or "Motion check", font=big, fill=INK)
    if error is not None:
        sub = str(error)
    else:
        deep = f"deepest work Z {sim.min_z:.3f}" if sim.min_z is not None else "no cut"
        sub = f"{deep} · {sim.moves} moves" + (f" (first {len(moves)} drawn)" if sim.moves > len(moves) else "")
    sub = (subtitle + " · " if subtitle else "") + sub
    d.text((14, 50), _fit(d, sub, font, w - 28), font=font, fill=REFUSED if error is not None else MUTED)
    d.line([(0, HEADER - 1), (w, HEADER - 1)], fill=RULE)

    plan_w = round(w * 0.6)
    _plan(d, (0, HEADER, plan_w, h), sim, model, moves, bad, error, font, small)
    d.line([(plan_w, HEADER), (plan_w, h)], fill=RULE)
    _profile(d, (plan_w, HEADER, w, h), sim, model, moves, bad, font, small)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _fit(d, text, font, width):
    if d.textlength(text, font=font) <= width:
        return text
    while text and d.textlength(text + "...", font=font) > width:
        text = text[:-1]
    return text + "..."


# -------------------------------------------------------------------- top view
def _plan(d, area, sim, model, moves, bad, error, font, small):
    left, top, right, bottom = area
    b = sim.board
    xs, ys = [b.x0, b.x1], [b.y0, b.y1]
    for k in model.obstacles:
        if "r" in k:
            xs.extend([k["x"] - k["r"], k["x"] + k["r"]])
            ys.extend([k["y"] - k["r"], k["y"] + k["r"]])
        else:
            xs.extend([k["x0"], k["x1"]])
            ys.extend([k["y0"], k["y1"]])
    for x, y in sim.start.corners():
        xs.append(x)
        ys.append(y)
    for m in moves + ([bad] if bad else []):
        for x, y in _path(m):
            xs.append(x)
            ys.append(y)
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    span = max(x1 - x0, y1 - y0, 20.0)
    margin = span * 0.08 + 4
    x0, x1, y0, y1 = x0 - margin, x1 + margin, y0 - margin, y1 + margin
    pad, foot = 22, 64
    s = min((right - left - 2 * pad) / (x1 - x0), (bottom - top - 2 * pad - foot) / (y1 - y0))
    ox = left + pad + ((right - left - 2 * pad) - (x1 - x0) * s) / 2
    oy = top + pad + ((bottom - top - 2 * pad - foot) - (y1 - y0) * s) / 2

    def p(x, y):                                         # machine X/Y -> pixels, +Y (back) up
        return (ox + (x - x0) * s, oy + (y1 - y) * s)

    # the bed's travel edge, where it is in view
    bx0, by0 = p(max(BED_X[0], x0), min(BED_Y[1], y1))
    bx1, by1 = p(min(BED_X[1], x1), max(BED_Y[0], y0))
    d.rectangle([bx0, by0, bx1, by1], outline=RULE, width=1)
    # board
    d.rectangle([p(b.x0, b.y1), p(b.x1, b.y0)], fill=BOARD_FILL, outline=BOARD_EDGE, width=2)
    for left_x, y, right_x in sim.previous.spans():
        if y0 <= y <= y1 and left_x <= x1 and right_x >= x0:
            d.line([p(max(x0, left_x), y), p(min(x1, right_x), y)], fill=OLD_CUT, width=max(1, round(s / 10)))
    for k in model.obstacles:
        if "r" in k:
            cx, cy = p(k["x"], k["y"])
            r = k["r"] * s
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=KEEP_FILL, outline=MUTED)
            cy -= r
        else:
            corners = [p(k["x0"], k["y1"]), p(k["x1"], k["y0"])]
            d.rectangle(corners, fill=KEEP_FILL, outline=MUTED)
            cx, cy = p((k["x0"] + k["x1"]) / 2, k["y1"])
        d.text((cx, cy - 3), f"{k['name']} MZ {k['top_mz']:g}", anchor="mb", font=small, fill=INK)
    bx, by = p(b.x0, b.y1)
    d.text((bx + 6, by + 4), _fit(d, f"board: {b.name or '?'}", small, max(40, (b.x1 - b.x0) * s - 10)),
           font=small, fill=BOARD_EDGE)
    # keep-outs in view
    for k in model.keepouts:
        if x0 - k["r"] <= k["x"] <= x1 + k["r"] and y0 - k["r"] <= k["y"] <= y1 + k["r"]:
            cx, cy = p(k["x"], k["y"])
            r = k["r"] * s
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=KEEP_FILL, outline=REFUSED, width=2)
            d.text((cx, cy - r - 4), k["name"], anchor="mb", font=small, fill=REFUSED)
    # start
    st = sim.start
    if st.region[0] != st.region[2] or st.region[1] != st.region[3]:
        _dashed_rect(d, p(st.region[0], st.region[3]), p(st.region[2], st.region[1]), MUTED)
        lx, ly = p(st.region[0], st.region[1])
        d.text((lx, ly + 4), "start: leveling area", font=small, fill=MUTED)
    else:
        cx, cy = p(*st.point())
        d.ellipse([cx - 7, cy - 7, cx + 7, cy + 7], outline=INK, width=2)
        _label(d, cx, cy, "start" + (" (top)" if st.top else ""), small, INK, right, below=False,
               gap=_gap(model, *st.point(), s))
    # moves: above-the-top travel first, then rapids, then feeds and cuts on top
    order = sorted(moves, key=lambda m: {TOP_MOVE: 0, RAPID: 1, FEED_AIR: 2, CUT: 3}[_kind(m, model)[0]])
    for m in order:
        c, width = _kind(m, model)
        d.line([p(x, y) for x, y in _path(m)], fill=c, width=width)
    if moves:
        ex, ey = p(*moves[-1][3].point())
        d.ellipse([ex - 3, ey - 3, ex + 3, ey + 3], fill=INK)
    if bad:
        pts = [p(x, y) for x, y in _path(bad)]
        d.line(pts, fill=(255, 255, 255), width=8)
        d.line(pts, fill=REFUSED, width=4)
        hit = sim.hit or _hit_point(sim, bad)
        cx, cy = p(*hit)
        d.line([(cx - 9, cy - 9), (cx + 9, cy + 9)], fill=REFUSED, width=4)
        d.line([(cx - 9, cy + 9), (cx + 9, cy - 9)], fill=REFUSED, width=4)
        line = f"line {bad[0]}" if bad[0] else "this move"
        _label(d, cx, cy, line, font, REFUSED, right, below=True, gap=_gap(model, *hit, s))
    elif error is not None:                              # refused before it moved (an unmodelled code)
        here = sim.pos.point()
        cx, cy = p(*here)
        d.line([(cx - 9, cy - 9), (cx + 9, cy + 9)], fill=REFUSED, width=4)
        d.line([(cx - 9, cy + 9), (cx + 9, cy - 9)], fill=REFUSED, width=4)
        if getattr(error, "line_no", None):
            _label(d, cx, cy, f"stopped at line {error.line_no}", font, REFUSED, right, below=True,
                   gap=_gap(model, *here, s))
    # legend
    y = bottom - foot + 10
    x = left + pad
    for label, c in (("travel at the top", TOP_MOVE), ("rapid below the top", RAPID),
                     ("feed above Z0", FEED_AIR), ("cut below Z0", CUT)):
        d.line([(x, y + 8), (x + 22, y + 8)], fill=c, width=3)
        d.text((x + 28, y), label, font=small, fill=MUTED)
        x += 34 + d.textlength(label, font=small) + 18
    x = left + pad
    y += 24
    for label, c in (("refused move", REFUSED), ("board", BOARD_EDGE), ("keep-out", REFUSED)):
        if label == "refused move" and not bad:
            continue
        if label == "refused move":
            d.line([(x, y + 8), (x + 22, y + 8)], fill=c, width=4)
        elif label == "board":
            d.rectangle([x, y + 2, x + 22, y + 14], fill=BOARD_FILL, outline=c, width=2)
        else:
            d.ellipse([x + 4, y + 1, x + 18, y + 15], fill=KEEP_FILL, outline=c, width=2)
        d.text((x + 28, y), label, font=small, fill=MUTED)
        x += 34 + d.textlength(label, font=small) + 18
    d.text((right - pad, y), f"machine X/Y, {x1 - x0:.0f} x {y1 - y0:.0f} mm in view", anchor="ra",
           font=small, fill=MUTED)


def _label(d, cx, cy, text, font, colour, right, below, gap=14):
    """A label beside a marker (gap: clear of a keep-out it sits in): to its right, or to its
    left near the panel's right edge."""
    y = cy + 2 if below else cy - 20
    if cx + gap + d.textlength(text, font=font) > right - 8:
        d.text((cx - gap, y), text, anchor="ra", font=font, fill=colour)
    else:
        d.text((cx + gap, y), text, font=font, fill=colour)


def _gap(model, x, y, s):
    """Pixels from a point to the edge of the keep-out it is in (+6), at least 14."""
    import math
    g = 14.0
    for k in model.keepouts:
        dist = math.hypot(x - k["x"], y - k["y"])
        if dist <= k["r"]:
            g = max(g, (k["r"] - dist) * s + 6)
    return g


def _hit_point(sim, bad):
    """Where the refused move goes wrong: its first point off the board, else its end."""
    for x, y in _path(bad):
        if not sim.board.contains(x, y):
            return (x, y)
    return bad[3].point()


def _dashed_rect(d, a, b, colour, dash=6):
    (x0, y0), (x1, y1) = a, b
    for (u0, v0, u1, v1) in ((x0, y0, x1, y0), (x1, y0, x1, y1), (x1, y1, x0, y1), (x0, y1, x0, y0)):
        n = max(1, int(max(abs(u1 - u0), abs(v1 - v0)) / dash))
        for i in range(0, n, 2):
            t0, t1 = i / n, min(1.0, (i + 1) / n)
            d.line([(u0 + (u1 - u0) * t0, v0 + (v1 - v0) * t0), (u0 + (u1 - u0) * t1, v0 + (v1 - v0) * t1)],
                   fill=colour, width=2)


# -------------------------------------------------------------------- Z profile
def _profile(d, area, sim, model, moves, bad, font, small):
    left, top, right, bottom = area
    pad_l, pad_r, pad_t = 64, 20, 64
    gx0, gx1 = left + pad_l, right - pad_r
    gy0, gy1 = top + pad_t, top + pad_t + 300
    d.text((left + 16, top + 12), "Work Z, move by move", font=font, fill=INK)
    seq = moves + ([bad] if bad else [])
    zs = [v for m in seq for v in (m[2].z, m[3].z) if v is not None and not (m[2].top and m[3].top)]
    zlo = -model.max_depth - 0.3
    zhi = min(max(zs + [model.travel_min + 1.0, 2.0]), 30.0) + 0.5
    band = 18                                            # "at the top" band above the plot

    def py(z, at_top):
        if at_top or z is None:
            return gy0 - band / 2
        z = max(min(z, zhi), zlo)
        return gy0 + band + (zhi - z) / (zhi - zlo) * (gy1 - gy0 - band)

    n = max(1, len(seq))

    def px(i):
        return gx0 + (gx1 - gx0) * i / n

    # guides
    d.rectangle([gx0, gy0 - band, gx1, gy0], fill=(246, 247, 249))
    d.text((gx0 - 8, gy0 - band / 2), "top", anchor="rm", font=small, fill=MUTED)
    for z, label, c in ((0.0, "Z0", BOARD_EDGE), (model.travel_min, f"{model.travel_min:g}", RAPID),
                        (-model.max_depth, f"-{model.max_depth:g}", REFUSED)):
        y = py(z, False)
        for xx in range(int(gx0), int(gx1), 8):
            d.line([(xx, y), (min(xx + 4, gx1), y)], fill=c, width=1)
        d.text((gx0 - 8, y), label, anchor="rm", font=small, fill=c)
    d.text((gx1, gy1 + 6), f"{len(seq)} moves", anchor="ra", font=small, fill=MUTED)
    # moves
    if len(seq) <= MAX_PROFILE:
        for i, m in enumerate(seq):
            c, _w = _kind(m, model)
            if m is bad:
                c = REFUSED
            ya, yb = py(m[2].z, m[2].top), py(m[3].z, m[3].top)
            d.line([(px(i), ya), (px(i + 1), yb)], fill=c, width=3 if m is bad else 2)
    else:                                                # one column per pixel: its range of Z
        cols = int(gx1 - gx0)
        for cidx in range(cols):
            i0, i1 = cidx * n // cols, max(cidx * n // cols + 1, (cidx + 1) * n // cols)
            chunk = seq[i0:i1]
            ys = [py(v.z, v.top) for m in chunk for v in (m[2], m[3])]
            kinds = [_kind(m, model)[0] for m in chunk]
            c = CUT if CUT in kinds else FEED_AIR if FEED_AIR in kinds else RAPID if RAPID in kinds else TOP_MOVE
            if any(m is bad for m in chunk):
                c = REFUSED
            d.line([(gx0 + cidx, min(ys)), (gx0 + cidx, max(ys))], fill=c, width=1)
    # facts
    y = gy1 + 34
    facts = [f"board top: work Z0 (probed copper)",
             f"rapids over the board: not below Z{model.rapid_min:g}",
             f"rapid travel below the top: at Z{model.travel_min:g} or higher",
             f"deepest allowed cut: Z-{model.max_depth:g}",
             f"machine top: machine Z {model.safe_top:g} and above"]
    if sim.min_z is not None:
        facts.append(f"deepest cut simulated: Z{sim.min_z:.3f}")
    if sim.previous.rows:
        facts.append("Earlier cuts on this board are grey.")
    if sim.unknown:
        facts.append("Unknown width (using 0 mm) for " + ", ".join(sorted(sim.unknown)))
    for i, t in enumerate(facts):
        d.text((left + 16, y + i * 22), _fit(d, t, small, right - left - 30), font=small, fill=MUTED)
