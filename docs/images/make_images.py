"""Makes the README pictures with the integration's own drawing code.

    python3 docs/images/make_images.py [camera_frame.jpg]

Needs Pillow. Writes, next to this script:
  demo.cnc         a small two-tool demo board (V-bit isolation, then holes and the outline)
  monitor.png      the monitor part way through demo.cnc
  monitor.gif      the monitor following demo.cnc from start to end
  height_map.png   a probed grid of a slightly tilted board, with a step added at four points
  motion_check_refused.png, motion_check_passed.png
                   the motion guard's picture of demo.cnc started from the park position
                   without leveling (refused over the tool sensor), and with leveling (passed)
  motion_check_3d.png   the 3D view of the leveled demo
  job_view.jpg     camera frame + monitor + height map, as camera.*_job_view and the camera
                   timelapse show it (only when a camera frame is given)
The grid is a real one from a Z1 Pro (70 x 35 mm, 9 x 5 points); the step (+0.09 mm on four
back-row points) is added to show what the step check marks.
"""
import importlib.util
import io
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(os.path.dirname(os.path.dirname(HERE)), "custom_components", "makera_companion")


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(PKG, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


M, H = load("monitor"), load("heightmap")

GRID = {"x": [0.0, 8.75, 17.5, 26.25, 35.0, 43.75, 52.5, 61.25, 70.0],
        "y": [0.0, 8.75, 17.5, 26.25, 35.0],
        "z": [[0.0012, 0.0074, 0.018, 0.0285, 0.0359, 0.0391, 0.0402, 0.0504, 0.0727],
              [0.0109, 0.0133, 0.0242, 0.0348, 0.0398, 0.0434, 0.0457, 0.0586, 0.0824],
              [0.0164, 0.0203, 0.0293, 0.0395, 0.0477, 0.0496, 0.0516, 0.0664, 0.0926],
              [0.0223, 0.0262, 0.0363, 0.0473, 0.0512, 0.0547, 0.0598, 0.0742, 0.0988],
              [0.0262, 0.032, 0.043, 0.0516, 0.0605, 0.0613, 0.0633, 0.0754, 0.1016]]}


def demo_gcode():
    out = ["(DEMO BOARD 70 x 35 mm, stock 80 x 45 mm)", "(T1: V-bit 30 deg x 0.1 mm)", "(T2: Corn 0.8 mm)",
           "G90 G94", "G21", "G0 Z5.0"]
    f = lambda v: f"{v:.3f}"

    def loop(pts, z=-0.05, feed=300):
        out.append(f"G0 X{f(pts[0][0])} Y{f(pts[0][1])}")
        out.append("G0 Z1.0")
        out.append(f"G1 Z{z} F100")
        for i, (x, y) in enumerate(pts[1:] + pts[:1]):
            out.append(f"G1 X{f(x)} Y{f(y)}" + (f" F{feed}" if i == 0 else ""))
        out.append("G0 Z2.0")

    def ring(cx, cy, r, z=-0.05):
        out.append(f"G0 X{f(cx + r)} Y{f(cy)}")
        out.append("G0 Z1.0")
        out.append(f"G1 Z{z} F100")
        out.append(f"G3 X{f(cx + r)} Y{f(cy)} I{f(-r)} J0 F300")
        out.append("G0 Z2.0")

    def rect(x0, y0, x1, y1):
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]

    def trace(pts, w=0.6):
        """Isolation around a polyline: the polyline offset by w on both sides."""
        left, right = [], []
        for i, (x, y) in enumerate(pts):
            a = pts[max(i - 1, 0)]
            b = pts[min(i + 1, len(pts) - 1)]
            dx, dy = b[0] - a[0], b[1] - a[1]
            n = math.hypot(dx, dy) or 1.0
            nx, ny = -dy / n * w, dx / n * w
            left.append((x + nx, y + ny))
            right.append((x - nx, y - ny))
        loop(left + right[::-1])

    out += ["T1 M6", "S18000 M3", "G4 S3"]
    ys = (10, 15, 20, 25)
    header = [(8, y) for y in ys]                              # a 4-pin header on the left
    pads = [(60, 8), (60, 27), (64, 17.5)]                     # three mounting pads
    for x, y in header:
        ring(x, y, 1.1)
    for x in (28, 40):                                         # an 8-pin chip, pins on both sides
        for y in ys:
            loop(rect(x - 1.0, y - 0.6, x + 1.0, y + 0.6))
    loop(rect(30.5, 7.5, 37.5, 27.5))                          # chip body keep-out
    for x, y in pads:
        ring(x, y, 1.6)
    for y in ys:                                               # header -> chip, straight
        trace([(9.1, y), (27.0, y)])
    trace([(41.0, 10), (52, 10), (54, 8), (58.4, 8)])
    trace([(41.0, 25), (52, 25), (54, 27), (58.4, 27)])
    trace([(41.0, 15), (47, 15), (49.5, 17.5), (62.4, 17.5)])
    out += ["G0 Z5.0", "M5"]

    out += ["T2 M6", "S12000 M3", "G4 S3"]
    for x, y in header + pads:                                  # holes
        out += [f"G0 X{f(x)} Y{f(y)}", "G0 Z1.0", "G1 Z-1.8 F80", "G0 Z2.0"]
    r = 3.0                                                     # outline, rounded corners, 3 passes
    for z in (-0.6, -1.2, -1.8):
        out += [f"G0 X{f(r)} Y0.000", "G0 Z1.0", f"G1 Z{z} F100",
                "G1 X67.000 Y0.000 F400", "G3 X70.000 Y3.000 I0 J3.000",
                "G1 X70.000 Y32.000", "G3 X67.000 Y35.000 I-3.000 J0",
                "G1 X3.000 Y35.000", "G3 X0.000 Y32.000 I0 J-3.000",
                "G1 X0.000 Y3.000", "G3 X3.000 Y0.000 I3.000 J0", "G0 Z2.0"]
    out += ["G0 Z5.0", "M5", "M30", ""]
    return "\n".join(out)


WCO = (-160.0, -150.0)        # where the demo's work origin sits on the bed (machine X/Y)


def status_at(tp, line, started_min=0.0, total_min=38.0):
    """What Tier 2 status would say at this file line: progress, position, tool."""
    seg = next((s for s in tp["segs"] if s[0] >= line), tp["segs"][-1])
    pct = 100.0 * line / tp["lines"]
    tool = 1 if line < TOOL2_LINE else 2
    return {"played_lines": line, "progress": pct, "wpos_x": seg[2], "wpos_y": seg[3], "wpos_z": -0.05,
            "tool": tool}, f"{21 + int((started_min + total_min) // 60):02d}:{int((started_min + total_min) % 60):02d}"


def monitor_png(tp, line, size=M.SIZE):
    st, eta = status_at(tp, line)
    return M.render(tp, line, (st["wpos_x"], st["wpos_y"]), M.header_lines("demo.cnc", st, tp, eta), size=size,
                    wco=WCO)


def motion_checks(text, only_3d=False):
    """The motion guard on demo.cnc with its default limits: firmware-default park and tool sensor,
    80 x 45 mm stock with its corner at Studio's anchor, the work origin 5 mm in from that corner.
    tests/test_motion.py (ReadmeDemo) checks the same two cases."""
    G, V, D, P = load("motion"), load("motionview"), load("motion3d"), load("jobplan")
    model = G.Model({"keepouts": [{"name": "tool sensor", "x": -11.4, "y": -13.3, "r": 10.0}]})
    wco, zoff = (-187.4, -189.3), -40.0
    board = G.Board.at_origin(wco, (80.0, 45.0), x=-5.0, y=-5.0, name="demo 80 x 45")
    park = {"mpos": [-11.6, -14.6, -1.0], "wpos_x": -11.6 - wco[0], "wpos_y": -14.6 - wco[1],
            "wpos_z": -1.0 - zoff, "tool": 1}
    for name, area, how in (("motion_check_refused", None, "not leveled, from the park position"),
                            ("motion_check_passed", P.bounds(text), "leveled")):
        sim = G.Sim(model, board, park, area)
        sim.trace = []
        err = None
        try:
            sim.run(text)
        except G.MotionError as e:
            err = e
        if area:
            with open(os.path.join(HERE, "motion_check_3d.png"), "wb") as fh:
                fh.write(D.render(sim, model, err, title="start demo.cnc", subtitle=how))
        if only_3d:
            continue
        with open(os.path.join(HERE, name + ".png"), "wb") as fh:
            fh.write(V.render(sim, model, err, title="start demo.cnc", subtitle=how))


def main():
    global TOOL2_LINE
    text = demo_gcode()
    with open(os.path.join(HERE, "demo.cnc"), "w") as fh:
        fh.write(text)
    TOOL2_LINE = text.splitlines().index("T2 M6") + 1
    tp = M.parse_toolpath(text)
    cut_lines = sorted({s[0] for s in tp["segs"] if s[1] == M.CUT})
    now = int(TOOL2_LINE * 0.7)                                 # part way through the isolation
    with open(os.path.join(HERE, "monitor.png"), "wb") as fh:
        fh.write(monitor_png(tp, now))

    from PIL import Image
    frames = []
    step = max(1, len(cut_lines) // 60)
    for line in cut_lines[::step] + [tp["lines"]] * 6:
        im = Image.open(io.BytesIO(monitor_png(tp, line, size=(640, 480)))).convert("RGB")
        frames.append(im.quantize(colors=32, method=Image.Quantize.MEDIANCUT))
    frames[0].save(os.path.join(HERE, "monitor.gif"), save_all=True, append_images=frames[1:],
                   duration=110, loop=0, optimize=True)

    grid = {"x": GRID["x"], "y": GRID["y"], "z": [row[:] for row in GRID["z"]]}
    for ix in (5, 6, 7, 8):
        grid["z"][-1][ix] = round(grid["z"][-1][ix] + 0.09, 4)
    motion_checks(text)
    map_png = H.render_png(grid, "Height map (example)")
    with open(os.path.join(HERE, "height_map.png"), "wb") as fh:
        fh.write(map_png)

    if len(sys.argv) > 1:
        with open(sys.argv[1], "rb") as fh:
            frame = fh.read()
        view = H.compose(frame, map_png, monitor_png(tp, now))
        im = Image.open(io.BytesIO(view))
        if im.width > 1400:
            im = im.resize((1400, round(im.height * 1400 / im.width)), Image.LANCZOS)
        im.save(os.path.join(HERE, "job_view.jpg"), "JPEG", quality=85)


if __name__ == "__main__":
    main()
