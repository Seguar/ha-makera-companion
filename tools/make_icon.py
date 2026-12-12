#!/usr/bin/env python3
"""Draw the integration's desktop mill icons. Run with Python and Pillow."""
from pathlib import Path

from PIL import Image, ImageDraw

BRAND = Path(__file__).resolve().parents[1] / "custom_components" / "makera_companion" / "brand"


def mill():
    # Draw at 4x the larger export size to antialias curves and angled edges.
    scale = 8
    image = Image.new("RGBA", (256 * scale, 256 * scale))
    draw = ImageDraw.Draw(image)

    def box(x0, y0, x1, y1, radius, color):
        draw.rounded_rectangle((x0 * scale, y0 * scale, x1 * scale - 1, y1 * scale - 1),
                               radius * scale, fill=color)

    def polygon(points, color):
        draw.polygon([(x * scale, y * scale) for x, y in points], fill=color)

    steel = "#174565"
    blue = "#0989AE"
    aqua = "#48D4DC"
    gold = "#FFB128"

    # Twin uprights and the cross rail behind the spindle.
    for x in (10, 212):
        box(x, 27, x + 34, 238, 12, steel)
        box(x, 70, x + 12, 218, 6, blue)
    box(0, 20, 256, 83, 15, blue)
    box(0, 51, 256, 83, 13, steel)
    box(0, 45, 256, 59, 0, aqua)
    for x in (17, 225):
        box(x, 45, x + 14, 59, 7, steel)

    # The motor jacket, vent, collet and fluted cutter.
    box(81, 0, 175, 119, 18, steel)
    box(94, 12, 162, 107, 9, gold)
    box(94, 12, 110, 107, 8, "#FFDA74")
    for y in (31, 49):
        box(118, y, 151, y + 9, 4, steel)
    polygon([(92, 115), (164, 115), (148, 150), (108, 150)], steel)
    box(116, 147, 140, 190, 4, blue)
    for y in (161, 179):
        polygon([(116, y), (140, y - 11), (140, y - 2), (116, y + 9)], aqua)

    # A workpiece in section, with the slot directly below the cutter.
    polygon([(58, 178), (100, 178), (100, 201), (156, 201),
             (156, 178), (198, 178), (198, 223), (58, 223)], gold)
    box(0, 216, 256, 256, 13, steel)
    box(18, 231, 238, 241, 5, aqua)
    return image


if __name__ == "__main__":
    BRAND.mkdir(exist_ok=True)
    source = mill()
    for size, name in ((256, "icon.png"), (512, "icon@2x.png")):
        source.resize((size, size), Image.Resampling.LANCZOS).save(BRAND / name, optimize=True)
