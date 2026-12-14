"""Makes docs/images/board_record.png with the integration's own code (boardscan, boardview).

    python3 docs/images/make_board_record.py

Needs numpy and Pillow. Nothing here is a real photo: a board is drawn, a camera with a made-up
calibration looks at it from five bed positions, and a slightly bowed surface is "probed" by
three jobs. The second scan has the board pushed by 0.4 mm, to show the comparison.
"""
import importlib.util
import math
import os
import sys

import numpy as np
from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(os.path.dirname(os.path.dirname(HERE)), "custom_components", "makera_companion")


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(PKG, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


B, V = load("boardscan"), load("boardview")

WCO = (-190.0, -194.0)                      # machine X/Y of the work origin (the board's corner)
RECT = (WCO[0], WCO[1], WCO[0] + 100, WCO[1] + 150)
SIZE = (640, 480)
H = (np.array([[1.7, -4.4, 320.0], [-1.5, 0.0, 470.0], [0.0028, 0.0, 1.0]])
     @ np.array([[1.0, 0.0, -WCO[0]], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]))
CAL = B.Calib(H.ravel().tolist(), SIZE, (-190.0, -2.0))
MM, PX = (-40.0, -40.0, 140.0, 190.0), 8    # the drawn scene in board coordinates, pixels per mm


def scene():
    w, h = int((MM[2] - MM[0]) * PX), int((MM[3] - MM[1]) * PX)
    img = Image.new("RGB", (w, h), (58, 62, 70))
    d = ImageDraw.Draw(img)

    def p(x, y):
        return ((x - MM[0]) * PX, (MM[3] - y) * PX)

    def box(x0, y0, x1, y1, **kw):
        (a, b), (c, e) = p(x0, y1), p(x1, y0)
        d.rectangle((a, b, c, e), **kw)
    for i in range(-40, 190, 20):           # the bed's slots
        box(-40, i, 140, i + 1.2, fill=(44, 47, 54))
    box(0, 0, 100, 150, fill=(184, 124, 72))                      # copper
    rng = np.random.default_rng(3)
    for row in range(6):                    # isolation-milled islands: pads joined by a line
        for col in range(3):
            x, y = 10 + col * 30, 12 + row * 22
            box(x - 1, y - 1, x + 22, y + 13, fill=(120, 132, 110))                # milled away
            box(x, y, x + 6, y + 12, fill=(196, 138, 84))
            box(x + 15, y, x + 21, y + 12, fill=(196, 138, 84))
            box(x + 6, y + 5.6, x + 15, y + 6.4 + 0.15 * col, fill=(196, 138, 84))
    for _ in range(40):                     # drilled holes
        x, y = rng.uniform(6, 94), rng.uniform(6, 144)
        (a, b), r = p(x, y), 0.5 * PX
        d.ellipse((a - r, b - r, a + r, b + r), fill=(30, 30, 34))
    for x, y in ((-4, 20), (-4, 120), (104, 70)):                 # clamps
        box(x - 5, y - 6, x + 5, y + 6, fill=(150, 152, 158))
    return np.asarray(img)


SCENE = scene()


def frame(spindle_y, moved=(0.0, 0.0)):
    v, u = np.mgrid[0:SIZE[1], 0:SIZE[0]].astype(np.float64)
    inv = np.linalg.inv(H)
    den = inv[2, 0] * u + inv[2, 1] * v + inv[2, 2]
    bx = (inv[0, 0] * u + inv[0, 1] * v + inv[0, 2]) / den - WCO[0] - moved[0]
    by = (inv[1, 0] * u + inv[1, 1] * v + inv[1, 2]) / den + spindle_y - WCO[1] - moved[1]
    tx = np.clip(((bx - MM[0]) * PX).astype(int), 0, SCENE.shape[1] - 1)
    ty = np.clip(((MM[3] - by) * PX).astype(int), 0, SCENE.shape[0] - 1)
    inside = (bx >= MM[0]) & (bx < MM[2]) & (by >= MM[1]) & (by < MM[3])
    return np.where(inside[..., None], SCENE[ty, tx], 24).astype(np.uint8)


def probed(x0, y0, w, h, nx, ny, zero):
    """A job's height map over its cutting area: the board is bowed and lifted at one corner."""
    xs, ys = np.linspace(0, w, nx), np.linspace(0, h, ny)
    z = [[0.06 * math.sin(math.pi * (x0 + x) / 100) * math.sin(math.pi * (y0 + y) / 150)
          + 0.0006 * (x0 + x) + 0.05 * math.exp(-((x0 + x - 95) ** 2 + (y0 + y - 140) ** 2) / 900) + zero
          for x in xs] for y in ys]
    return {"x": xs.tolist(), "y": ys.tolist(), "z": z, "origin": (WCO[0] + x0, WCO[1] + y0)}


def main():
    ys = B.stops(CAL, RECT, views=3)
    first = B.mosaic([(y, frame(y)) for y in ys], CAL, RECT)
    now = B.mosaic([(y, frame(y, (0.4, 0.0))) for y in ys], CAL, RECT)
    dx, dy, score = B.shift(first, now, RECT)
    grids = [probed(8, 8, 84, 62, 8, 6, 0.0), probed(8, 74, 84, 68, 8, 7, 0.21), probed(30, 50, 50, 40, 5, 5, -0.4)]
    s = B.surface(grids, RECT)
    areas = [{"name": n, "rect": (g["origin"][0], g["origin"][1], g["origin"][0] + g["x"][-1], g["origin"][1] + g["y"][-1])}
             for n, g in zip(("front.cnc", "back.cnc", "rework.cnc"), grids)]
    png = V.render({
        "name": "demo board",
        "when": f"FR4, single-sided · 1.6 mm · 35 µm copper · 100 × 150 mm · Scanned 02.01.2027 10:40 · "
                f"{len(ys)} bed positions · last height map 02.01.2027 10:31",
        **now, "z": s["z"], "points": s["points"], "outliers": [], "rect": RECT, "zero": WCO, "areas": areas,
        "facts": ["3 height maps", f"{len(s['points'])} points", f"board moved {dx:+.2f} / {dy:+.2f} mm"],
        "history": [{"when": "01.01 16:05", "rgb": first["rgb"][::4, ::4],
                     "note": f"{len(ys)} stops · {first['covered'] * 100:.0f} % seen"}]})
    with open(os.path.join(HERE, "board_record.png"), "wb") as f:
        f.write(png)
    print("board_record.png", len(png), "bytes; shift", dx, dy, score)


if __name__ == "__main__":
    main()
