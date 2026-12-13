"""Oblique motion check and the combined notification picture. Needs only Pillow."""
import io
from itertools import chain

if __package__:
    from . import motionview as view
else:  # offline picture generator
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location("motionview", Path(__file__).with_name("motionview.py"))
    view = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(view)

WHITE = (255, 255, 255)


def _png(image):
    buf = io.BytesIO()
    image.save(buf, "PNG")
    return buf.getvalue()


def combined(sim, model, error=None, title="", subtitle=""):
    """Keep the original plan and profile at full resolution above the 3D view."""
    from PIL import Image

    plan = view.render(sim, model, error, title, subtitle)
    w, h = view.SIZE
    image = Image.new("RGB", (w, 2 * h - view.HEADER), WHITE)
    image.paste(Image.open(io.BytesIO(plan)))
    _scene(image, sim, model, error, h)
    return _png(image)


def render(sim, model, error=None, title="", subtitle="", size=(1100, 760)):
    """Draw a standalone picture of the recorded moves, including a refused attempt."""
    from PIL import Image, ImageDraw

    # Leave enough room for the legend before scaling down a thumbnail.
    ratio = max(1, 1000 / size[0], 400 / size[1])
    canvas = tuple(round(v * ratio) for v in size)
    image = Image.new("RGB", canvas, WHITE)
    d = ImageDraw.Draw(image)
    big, font, _ = view._fonts()
    verdict, colour = ("REFUSED", view.REFUSED) if error is not None else ("PASSED", view.PASSED)
    d.rounded_rectangle((14, 12, 126, 42), 6, fill=colour)
    d.text((70, 27), verdict, anchor="mm", font=font, fill=WHITE)
    d.text((140, 14), view._fit(d, title or "Motion check", big, canvas[0] - 154), font=big, fill=view.INK)
    deep = f"deepest work Z {sim.min_z:.3f}" if sim.min_z is not None else "no cut"
    reason = str(error) if error is not None else f"{deep} · {sim.moves} moves"
    if sim.moves > len(sim.trace or []):
        reason += f" (first {len(sim.trace or [])} drawn)"
    text = (subtitle + " · " if subtitle else "") + reason
    d.text((14, 50), view._fit(d, text, font, canvas[0] - 28), font=font,
           fill=view.REFUSED if error is not None else view.MUTED)
    _scene(image, sim, model, error, view.HEADER)
    return _png(image if canvas == size else image.resize(size, Image.Resampling.LANCZOS))


def _bounds(sim, moves, bad):
    b = sim.board
    x0, y0, x1, y1 = b.x0, b.y0, b.x1, b.y1
    low = high = 0.0
    # Successive moves share endpoints. Include the start of a refusal beyond the trace cap.
    def positions():
        yield sim.start
        for move in moves:
            yield move[3]
        if bad:
            yield bad[2]
            yield bad[3]
        yield sim.pos

    for pos in positions():
        a, b, c, d = pos.region
        x0, y0, x1, y1 = min(x0, a), min(y0, b), max(x1, c), max(y1, d)
        if not pos.top and pos.z is not None:
            low, high = min(low, pos.z), max(high, pos.z)
    for move in chain(moves, [bad] if bad else []):
        for x, y in move[4] or ():
            x0, y0, x1, y1 = min(x0, x), min(y0, y), max(x1, x), max(y1, y)
    return x0, y0, x1, y1, low, high


def _scene(image, sim, model, error, header):
    from PIL import ImageDraw

    d = ImageDraw.Draw(image)
    w, h = image.size
    moves = sim.trace or []
    bad = sim.attempt if error is not None else None
    x0, y0, x1, y1, low, high = _bounds(sim, moves, bad)
    span = max(x1 - x0, y1 - y0, 10)
    margin = span * .06
    x0, y0, x1, y1 = x0 - margin, y0 - margin, x1 + margin, y1 + margin
    # Keep distant fixtures out of a close-up of the board.
    fixtures = []
    for k in model.keepouts:
        x, y, r = k["x"], k["y"], k["r"]
        if x0 - r <= x <= x1 + r and y0 - r <= y <= y1 + r:
            fixtures.append(k)
            x0, y0, x1, y1 = min(x0, x-r), min(y0, y-r), max(x1, x+r), max(y1, y+r)

    # Separate scales keep shallow engraving visible even with high retracts.
    top = high + max(2, high * .5)
    up = max(1, round(.27 * span / top))
    down = max(up, round(.07 * span / -low)) if low < 0 else up
    depth = max(span * .025, -low * down + span * .008)
    dx, dy = x1 - x0, y1 - y0
    width = .866 * dx + .5 * dy
    height = .25 * dx + .433 * dy + .866 * (top * up + depth)
    scale = min((w - 64) / width, (h - header - 130) / height)
    ox = (w - width * scale) / 2
    oy = header + 40 + (h - header - 130 - height * scale) / 2

    def project(x, y, z=0):
        u = .866 * (x - x0) + .5 * (y - y0)
        v = .25 * (x - x0) + .433 * (y1 - y) + .866 * (top * up - z * (down if z < 0 else up))
        return ox + scale * u, oy + scale * v

    def level(pos):
        return top if pos.top or pos.z is None else pos.z

    def point(pos):
        return project(*pos.point(), level(pos))

    def path(move):
        _, _, a, b, arc = move
        if not arc:
            return [point(a), point(b)]
        z = level(a)
        step = (level(b) - z) / max(1, len(arc) - 1)
        return [point(a)] + [project(x, y, z + i * step) for i, (x, y) in enumerate(arc)] + [point(b)]

    _bed(d, project, sim.board, -depth / down, (x0, y0, x1, y1))
    for k in fixtures:
        _cylinder(d, project, k, top, scale)
    start = sim.start
    area = start.region[:2] != start.region[2:]
    if area:
        corners = start.corners()
        d.line([project(*corners[i], level(start)) for i in (0, 1, 3, 2, 0)], fill=view.TOP_MOVE)
    # Paint cuts last so a retract cannot hide a plunge or a drilled hole.
    layers = {c: [] for c in (view.TOP_MOVE, view.RAPID, view.FEED_AIR, view.CUT)}
    for move in moves:
        layers[view._kind(move, model)[0]].append(move)
    for colour, layer in layers.items():
        for move in layer:
            if colour == view.CUT and max(level(move[2]), level(move[3])) > 0:
                _crossing(d, move, level, project)
            else:
                d.line(path(move), fill=colour, width=1 if colour == view.TOP_MOVE else 2)
    x, y = point(start)
    d.ellipse((x-7, y-7, x+7, y+7), fill=WHITE, outline=view.INK, width=3)
    if error is not None:
        if bad:
            pts = path(bad)
            d.line(pts, fill=WHITE, width=8)
            d.line(pts, fill=view.REFUSED, width=5)
            hit = view._hit_point(sim, bad)
            x, y = pts[-1] if hit == bad[3].point() else pts[view._path(bad).index(hit)]
        else:
            x, y = point(sim.pos)
        for sign in (-1, 1):
            d.line([(x-9, y-9*sign), (x+9, y+9*sign)], fill=view.REFUSED, width=4)
    _legend(d, w, h, header, up, down, top, area, bool(fixtures), error is not None)


def _crossing(d, move, level, project):
    """Split a feed at the surface, where both the colour and vertical scale can change."""
    _, _, a, b, arc = move
    points = arc or [a.point(), b.point()]
    za, zb = level(a), level(b)
    t = (len(points) - 1) * za / (za - zb)
    i = min(int(t), len(points) - 2)
    x, y = points[i]
    u, v = points[i + 1]
    middle = project(x + (u-x) * (t-i), y + (v-y) * (t-i))
    path = [project(x, y, za + (zb-za) * j / (len(points)-1)) for j, (x, y) in enumerate(points)]
    d.line(path[:i+1] + [middle], fill=view.CUT if za < 0 else view.FEED_AIR, width=2)
    d.line([middle] + path[i+1:], fill=view.CUT if zb < 0 else view.FEED_AIR, width=2)


def _bed(d, p, board, bottom, bounds):
    x0, y0, x1, y1 = bounds
    for i in range(11):
        x, y = x0 + i * (x1-x0) / 10, y0 + i * (y1-y0) / 10
        d.line([p(x, y0, bottom), p(x, y1, bottom)], fill=view.RULE)
        d.line([p(x0, y, bottom), p(x1, y, bottom)], fill=view.RULE)
    xy = [(board.x0, board.y0), (board.x1, board.y0), (board.x1, board.y1), (board.x0, board.y1)]
    for i, colour in enumerate(((195, 217, 198), (170, 199, 175))):
        a, b = xy[i:i+2]
        d.polygon([p(*a), p(*b), p(*b, bottom), p(*a, bottom)], fill=colour, outline=view.BOARD_EDGE)
    d.polygon([p(*a) for a in xy], fill=view.BOARD_FILL, outline=view.BOARD_EDGE, width=2)


def _cylinder(d, p, k, top, scale):
    x, y = p(k["x"], k["y"])
    _, t = p(k["x"], k["y"], top)
    r = k["r"] * scale
    d.ellipse((x-r, y-r/2, x+r, y+r/2), fill=view.KEEP_FILL, outline=view.REFUSED)
    d.rectangle((x-r, t, x+r, y), fill=view.KEEP_FILL)
    for side in (x-r, x+r):
        d.line([(side, t), (side, y)], fill=view.REFUSED)
    d.ellipse((x-r, t-r/2, x+r, t+r/2), fill=(249, 197, 197), outline=view.REFUSED, width=2)


def _legend(d, w, h, header, up, down, top, area, fixtures, refused):
    _, font, small = view._fonts()
    d.line([(0, header-1), (w, header-1)], fill=view.RULE)
    # Axis directions match the projection, with positive Y towards the back of the bed.
    for label, dx, dy in (("X", 40, 12), ("Y", 23, -20), ("Z", 0, -40)):
        x, y = w - 90, header + 65
        d.line([(x, y), (x + dx, y + dy)], fill=view.MUTED, width=2)
        d.text((x + dx * 1.3, y + dy * 1.3), label, anchor="mm", fill=view.MUTED, font=small)
    d.text((20, header+10), "3D motion   ·   Board surface at work Z0", fill=view.INK, font=font)
    factor = f"Z scale {up}x" if up == down else f"Z scale {up}x above Z0, {down}x below"
    d.text((20, h-34), f"{factor}   ·   Machine top shown at Z{top:g} mm (illustrative)",
           fill=view.MUTED, font=font)
    d.ellipse((20, h-63, 32, h-51), outline=view.INK, width=2)
    label = "start (leveling area centre)" if area else "start"
    d.text((40, h-65), label, font=small, fill=view.MUTED)
    x = 60 + d.textlength(label, font=small)
    items = [("top travel", view.TOP_MOVE), ("rapid", view.RAPID),
             ("feed above Z0", view.FEED_AIR), ("cut below Z0", view.CUT)]
    if fixtures:
        items.append(("keep-out", view.REFUSED))
    if refused:
        items.append(("refused move", view.REFUSED))
    for label, colour in items:
        d.line([(x, h-57), (x+20, h-57)], fill=colour, width=3)
        d.text((x+26, h-65), label, font=small, fill=view.MUTED)
        x += 46 + d.textlength(label, font=small)
