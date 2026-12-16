"""Offline checks for the 3D picture and the PNG sent with a refusal."""
import io
import sys
import time
import unittest

from test_motionview import Image, ROOT, T, V, sim_of

sys.path.insert(0, ROOT)
import motion3d as D
sys.path.pop(0)


@unittest.skipIf(Image is None, "Pillow")
class Motion3D(unittest.TestCase):
    def picture(self, sim, error=None, renderer=D.render):
        data = renderer(sim, T.MODEL, error)
        return Image.open(io.BytesIO(data))

    def test_refused_descent(self):
        sim, err = sim_of("G90 G54\nG0 Z-5", T.OVER_BOARD)
        self.assertIsNotNone(err)
        img = self.picture(sim, err)
        self.assertEqual(img.size, (1100, 760))
        # Look inside the scene, excluding both the badge and legend.
        scene = img.crop((0, 110, 1100, 680))
        self.assertIn(V.REFUSED, {c for _, c in scene.getcolors(65536)})
        combined = self.picture(sim, err, D.combined)
        self.assertEqual(combined.size, (1100, 1520 - V.HEADER))
        self.assertEqual(combined.crop((0, 796, 1100, 1366)).tobytes(), scene.tobytes())

    def test_passed(self):
        sim, err = sim_of(T.PROGRAM, T.PARK, T.AREA)
        self.assertIsNone(err)
        scene = self.picture(sim).crop((0, 110, 1100, 680))
        colours = {c for _, c in scene.getcolors(65536)}
        self.assertTrue({V.CUT, V.FEED_AIR, V.RAPID, V.BOARD_FILL} <= colours)

    def test_refused_before_motion(self):
        sim, err = sim_of("G38.2 Z-5 F50")
        self.assertIsNone(sim.attempt)
        self.picture(sim, err).load()
        data = D.render(sim, T.MODEL, err, size=(640, 480))
        self.assertEqual(Image.open(io.BytesIO(data)).size, (640, 480))

    def test_full_trace(self):
        sim, err = sim_of("G90 G54\nG0 Z5\nG1 X10 Y10 Z-0.03 F300", T.OVER_BOARD)
        self.assertIsNone(err)
        for i in range(150_000 - sim.moves):
            sim.move(1, x=10 + i % 80, y=10 + i // 80 * .05)
        self.assertEqual(len(sim.trace), 150_000)
        # Processor time, not wall time: on a busy machine the wall time says nothing.
        start = time.process_time()
        self.picture(sim).load()
        self.assertLess(time.process_time() - start, 3)
