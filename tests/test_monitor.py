"""Monitor toolpath parsing and drawing (HA-free). Run: python3 -m unittest discover tests"""
import importlib.util, io, os, unittest

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "custom_components", "makera_companion")
spec = importlib.util.spec_from_file_location("monitor", os.path.join(ROOT, "monitor.py"))
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

PROBE_SPOT = """(PROBE-SPOT)
G90 G94
G21
G0 Z5.0
T2M6
S13000 M3
G0 X70.000 Y60.000
G0 Z1.0
G1 Z-0.0100 F100
G1 X71.000 Y60.000 F300
G1 X71.000 Y61.000
G1 X70.000 Y61.000
G1 X70.000 Y60.000
G0 Z5.0
M30
"""


class Toolpath(unittest.TestCase):
    def test_lines_and_box(self):
        tp = M.parse_toolpath(PROBE_SPOT)
        self.assertEqual(tp["lines"], 15)
        cuts = [s for s in tp["segs"] if s[1] == M.CUT]
        self.assertEqual([s[0] for s in cuts], [10, 11, 12, 13])     # file line numbers, 1-based
        self.assertEqual(tp["box"], (70.0, 60.0, 71.0, 61.0))
        self.assertEqual(sum(1 for s in tp["segs"] if s[1] == M.RAPID), 0)   # first position unknown

    def test_full_circle(self):
        tp = M.parse_toolpath("G90\nG0 X11 Y10\nG1 Z-0.1\nG3 X11 Y10 I-1 J0 F300\nG2 X11 Y10 I-1 J0\n")
        for line in (4, 5):
            arc = [s for s in tp["segs"] if s[0] == line]
            self.assertGreater(len(arc), 10)
            for s in arc:                               # on the circle around (10, 10), radius 1
                self.assertAlmostEqual(((s[4] - 10) ** 2 + (s[5] - 10) ** 2) ** 0.5, 1.0, places=6)
        for got, want in zip(tp["box"], (9.0, 9.0, 11.0, 11.0)):     # chords of 0.5 mm
            self.assertAlmostEqual(got, want, delta=0.05)

    def test_arcs_ij_and_r(self):
        tp = M.parse_toolpath("G90\nG0 X10 Y0\nG3 X0 Y10 I-10 J0\nG2 X10 Y0 R10\n")
        arc1 = [s for s in tp["segs"] if s[0] == 3]
        self.assertGreater(len(arc1), 10)
        for s in arc1:                                  # on the circle around (0, 0), radius 10
            self.assertAlmostEqual((s[4] ** 2 + s[5] ** 2) ** 0.5, 10.0, places=6)
        mid = arc1[len(arc1) // 2]
        self.assertGreater(mid[4], 0)                    # counter-clockwise through the first quadrant
        self.assertEqual((arc1[-1][4], arc1[-1][5]), (0.0, 10.0))
        arc2 = [s for s in tp["segs"] if s[0] == 4]
        self.assertEqual((arc2[-1][4], arc2[-1][5]), (10.0, 0.0))

    def test_relative_inches_and_machine_moves(self):
        tp = M.parse_toolpath("G20 G90\nG0 X0 Y0\nG91\nG1 X1\nG90\nG53 G0 X-100 Y-100\nG1 X5 Y5\n")
        self.assertEqual(tp["segs"], [(4, M.CUT, 0.0, 0.0, 25.4, 0.0)])

    def test_nothing_to_draw(self):
        self.assertIsNone(M.parse_toolpath("G0 Z5\nM3 S1000\nM30\n"))

    def test_render_marks_progress(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("no Pillow")
        tp = M.parse_toolpath(PROBE_SPOT)

        def blue(png):
            im = Image.open(io.BytesIO(png)).convert("RGB")
            return dict((c, n) for n, c in im.getcolors(1 << 22)).get((21, 101, 192), 0)

        def red(png):
            im = Image.open(io.BytesIO(png)).convert("RGB")
            return dict((c, n) for n, c in im.getcolors(1 << 22)).get((211, 47, 47), 0)

        idle = M.render(tp, None, None, ("probe-spot.cnc", ""))
        half = M.render(tp, 12, (71.0, 61.0), ("probe-spot.cnc", ""))
        self.assertEqual(blue(idle), 0)
        self.assertGreater(blue(half), 100)
        self.assertEqual(red(idle), 0)
        self.assertGreater(red(half), 20)

    def test_header(self):
        tp = M.parse_toolpath(PROBE_SPOT)
        st = {"played_lines": 11, "progress": 42.0, "wpos_x": 71.0, "wpos_y": 60.0, "wpos_z": -0.01, "tool": 2}
        first, second = M.header_lines("probe-spot.cnc", st, tp, "21:40")
        self.assertEqual(first, "probe-spot.cnc  ·  42 %  ·  line 11/15")
        self.assertIn("done ~21:40", second)
        self.assertIn("T2", second)
        self.assertIn("Tier 2", M.header_lines("x.cnc", None, tp)[1])


if __name__ == "__main__":
    unittest.main()


class Bed(unittest.TestCase):
    def test_work_offset(self):
        st = {"mpos": [-150.0, -120.0, -5.0], "wpos_x": 10.0, "wpos_y": 20.0}
        self.assertEqual(M.work_offset(st), (-160.0, -140.0))
        self.assertIsNone(M.work_offset({"wpos_x": 1.0, "wpos_y": 2.0}))
        self.assertIsNone(M.work_offset(None))

    def _panel(self, wco):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("no Pillow")
        tp = M.parse_toolpath(PROBE_SPOT)
        im = Image.open(io.BytesIO(M.render(tp, 11, (70.5, 60.0), ("x", "y"), wco=wco))).convert("RGB")
        w, h = im.size
        panel = im.crop((w - round(w * 0.24), M.HEADER, w, h))
        return {panel.getpixel((x, y)) for x in range(panel.width) for y in range(panel.height)}

    def test_area_on_the_bed(self):
        inside = self._panel((-150.0, -150.0))           # area at machine X -80..-79, Y -90..-89
        self.assertIn((21, 101, 192), inside)            # blue outline: inside the travel
        self.assertNotIn((255, 205, 210), inside)
        outside = self._panel((-300.0, -150.0))          # 230 mm left of the machine's X max: off the bed
        self.assertNotIn((187, 222, 251), outside)
        self.assertIn((211, 47, 47), outside)            # "OUTSIDE THE TRAVEL" in red
