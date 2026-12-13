"""Motion check picture (HA-free, needs Pillow). Run: python3 -m unittest discover tests"""
import importlib.util, io, os, sys, time, unittest

try:
    from PIL import Image
except ImportError:                       # pragma: no cover
    Image = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_motion as T                   # noqa: E402

ROOT = T.ROOT
spec = importlib.util.spec_from_file_location("motionview", os.path.join(ROOT, "motionview.py"))
V = importlib.util.module_from_spec(spec)
spec.loader.exec_module(V)
M = T.M


def sim_of(text, st=T.PARK, area=None):
    sim = M.Sim(T.MODEL, T.BOARD, st, area)
    sim.trace = []
    try:
        sim.run(text)
        return sim, None
    except M.MotionError as e:
        assert e.sim is sim
        return sim, e


@unittest.skipIf(Image is None, "Pillow")
class Picture(unittest.TestCase):
    def png(self, sim, err):
        data = V.render(sim, T.MODEL, err, title="t")
        img = Image.open(io.BytesIO(data))
        self.assertEqual(img.size, V.SIZE)
        return img

    def test_refused_move_is_red(self):
        sim, err = sim_of("G90 G54\nG0 Z5\nG0 X54 Y127\n")
        self.assertIsNotNone(err)
        self.assertIsNotNone(sim.attempt)                  # the refused move is kept for the picture
        img = self.png(sim, err)
        self.assertIn(V.REFUSED, {c for _n, c in img.getcolors(1 << 16)})

    def test_passed_program(self):
        sim, err = sim_of(T.PROGRAM, T.PARK, T.AREA)
        self.assertIsNone(err)
        self.assertEqual(sim.moves, len(sim.trace))
        img = self.png(sim, None)
        colours = {c for _n, c in img.getcolors(1 << 16)}
        self.assertIn(V.CUT, colours)
        self.assertIn(V.PASSED, colours)

    def test_history_and_obstacles(self):
        model = M.Model(dict(obstacles=[T.Obstacles.clamp]))
        old, _ = sim_of("G0 X10 Y20\nG1 Z-1\nG1 X30", T.OVER_BOARD)
        sim = M.Sim(model, T.BOARD, T.OVER_BOARD, previous=old.cuts)
        sim.trace = []
        with self.assertRaises(M.MotionError) as caught:
            sim.run("G0 X20 Y10\nG1 Z-1\nG1 Y30")
        img = Image.open(io.BytesIO(V.render(sim, model, caught.exception)))
        colours = {c for _n, c in img.getcolors(1 << 16)}
        self.assertTrue({V.OLD_CUT, V.KEEP_FILL, V.REFUSED} <= colours)

    def test_unmodelled_code(self):
        sim, err = sim_of("G90 G54\nG0 X50 Y50\nG38.2 Z-5 F50\n", T.OVER_BOARD)
        self.assertIsNone(sim.attempt)
        self.png(sim, err)

    def test_long_program(self):
        lines = ["G90 G54", "G0 Z1", "G0 X10 Y10"] + [f"G1 X{10 + (i % 80)} Y{10 + i // 80 * 0.05:.3f} Z-0.03 F300"
                                                     for i in range(V.MAX_PROFILE + 5000)]
        sim, err = sim_of("\n".join(lines), T.OVER_BOARD)
        self.assertIsNone(err)
        t = time.time()
        self.png(sim, None)
        self.assertLess(time.time() - t, 20)

    def test_trace_cap(self):
        old = M.MAX_TRACE
        M.MAX_TRACE = 10
        try:
            sim, err = sim_of("G90 G54\nG0 Z1\n" + "\n".join(f"G1 X{10 + i} Y10 F300" for i in range(30)), T.OVER_BOARD)
        finally:
            M.MAX_TRACE = old
        self.assertEqual(len(sim.trace), 10)
        self.assertEqual(sim.moves, 31)
        self.png(sim, None)


if __name__ == "__main__":
    unittest.main()
