"""Motion guard simulator (HA-free). Run: python3 -m unittest discover tests"""
import importlib.util, os, unittest

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "custom_components", "makera_companion")
spec = importlib.util.spec_from_file_location("motion", os.path.join(ROOT, "motion.py"))
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)

MODEL = M.Model({"safe_top_mz": -4.0, "keepouts": [{"name": "tool sensor", "x": -11.4, "y": -13.3, "r": 10.0}]})
WCO = (-189.74, -194.23)
ZOFF = -60.0                              # G54 Z + tool length: work Z0 (copper) at machine Z -60
BOARD = M.Board.at_origin(WCO, (100.0, 150.0))


def status(mx, my, mz, tool=5):
    return {"mpos": [mx, my, mz], "wpos_x": mx - WCO[0], "wpos_y": my - WCO[1], "wpos_z": mz - ZOFF, "tool": tool}


PARK = status(-11.6, -14.6, -3.0)
OVER_BOARD = status(WCO[0] + 50, WCO[1] + 75, -1.0)
# Like kicad2mill's output: up, tool change, down to Z5, travel at Z1, cut at -0.03.
PROGRAM = """(T3: V-bit 30 deg)
G90 G94
G17
G21
G0 Z5.0
M5
T3M6
M400
S13000 M3
G54
G4 P3
G0 Z5.0
G0 X57.4741 Y128.0741
G0 Z1.00
G1 Z-0.0300 F100
G1 X57.4741 Y126.6580 F300
G1 X56.0580 Y126.6580
G0 Z1.00
G0 X60.0 Y130.0
G1 Z-0.0300 F100
G2 X62.0 Y130.0 I1.0 J0.0
G0 Z5.0
M5
M30
"""
AREA = (56.0, 126.6, 82.1, 147.7)


def run(text, st=OVER_BOARD, area=None, model=MODEL):
    return M.Sim(model, BOARD, st, area).run(text)


class Incidents(unittest.TestCase):
    def test_1036_descent_at_park(self):
        """Hand-sent G0 Z5 from the G28 park lowered the bit onto the tool sensor."""
        with self.assertRaises(M.MotionError) as e:
            run("G90 G54\nG0 Z5\nG0 X54 Y127\n", PARK)
        self.assertEqual(e.exception.line_no, 2)
        self.assertIn("descent at MPos(-11.6,-14.6) is outside the board (in keep-out 'tool sensor')", str(e.exception))

    def test_program_from_park_without_leveling(self):
        """No leveling: the program's first G0 Z5 happens where the head is (park, over the sensor)."""
        with self.assertRaises(M.MotionError) as e:
            run(PROGRAM, PARK)
        self.assertEqual(e.exception.line_no, 5)

    def test_program_after_leveling(self):
        """After M495 the head is over the leveling area; T3M6 comes back over it at the top."""
        self.assertEqual(run(PROGRAM, PARK, AREA)["min_z"], -0.03)

    def test_program_from_over_the_board(self):
        self.assertEqual(run(PROGRAM, OVER_BOARD)["min_z"], -0.03)

    def test_same_tool_no_motion(self):
        """M6 to the active tool does nothing (08:56: no prompt, no lift); another tool ends at the top."""
        low = status(WCO[0] + 50, WCO[1] + 50, -40.0, tool=3)       # over the board, work Z 20
        sim = M.Sim(MODEL, BOARD, low)
        sim.run("T3M6\n")
        self.assertEqual((sim.pos.top, sim.pos.z), (False, 20.0))
        sim.run("T4M6\n")
        self.assertEqual((sim.pos.top, sim.pos.z, sim.pos.point()), (True, None, (WCO[0] + 50, WCO[1] + 50)))


class Rules(unittest.TestCase):
    def refused(self, text, part, st=OVER_BOARD):
        with self.assertRaises(M.MotionError) as e:
            run(text, st)
        self.assertIn(part, str(e.exception))

    def test_cut_leaves_board(self):
        self.refused("G0 Z1\nG1 Z-0.03 F100\nG1 X-5 Y75\n", "outside the board")

    def test_low_travel_and_rapid(self):
        self.refused("G0 Z0.5\n", "rapid down to work Z 0.500")
        self.refused("G0 Z1\nG1 Z0.5\nG0 X10 Y10\n", "rapid X/Y move at work Z 0.500")
        run("G0 Z1\nG0 X10 Y10\nG1 Z0.5 F100\n")

    def test_depth(self):
        self.refused("G0 Z1\nG1 Z-3.5 F100\n", "below the deepest allowed cut")

    def test_not_modelled(self):
        for text in ("G38.2 Z-5 F50\n", "G91\nG0 X1\n", "M495 X0Y0A10B10I3J3H5\n", "G92 X0\n", "G20\n"):
            self.refused(text, "not modelled" if "M495" not in text else "moves the machine on its own")

    def test_g28_then_down(self):
        self.refused("G28\nG0 Z5\n", "keep-out 'tool sensor'")

    def test_arcs(self):
        run("G0 Z1\nG0 X10 Y10\nG1 Z-0.03 F100\nG2 X10 Y10 I5 J0\n")                # full circle inside
        self.refused("G0 Z1\nG0 X2 Y10\nG1 Z-0.03 F100\nG2 X2 Y10 I-5 J0\n", "outside the board")

    def test_at_the_top_anything_goes(self):
        run("G53 G0 Z-1\nG53 G0 X-11.6 Y-14.6\nG53 G0 X-150 Y-100\n", PARK)

    def test_jog(self):
        sim = M.Sim(MODEL, BOARD, PARK)
        with self.assertRaises(M.MotionError):
            sim.move(1, z=-13.0, machine=True)                 # Z- at park: onto the sensor
        M.Sim(MODEL, BOARD, PARK).move(1, z=-1.0, machine=True)  # Z+ is fine
        M.Sim(MODEL, BOARD, OVER_BOARD).move(1, z=-11.0, machine=True)

    def test_comments_as_the_firmware_reads_them(self):
        """kicad2mill's header has nested parentheses; the firmware cuts the line at the first '('."""
        run("(Work zero: corner of the board (same zero as LG13), Z0 on the copper.)\nG0 Z5\n")
        run("G0 Z5 ; G0 Z-50\nG0 Z1 (G1 Z-40)\n")

    def test_unknown_status(self):
        with self.assertRaises(M.MotionError):
            M.Sim(MODEL, BOARD, {"mpos": None})

    def test_model_file(self):
        with self.assertRaises(ValueError):
            M.Model({"safe_top": -2})
        m = M.Model.from_json('{"board": [80, 120], "travel_min_work_z": 2}')
        self.assertEqual((m.board_size, m.travel_min), ((80.0, 120.0), 2.0))
        self.assertEqual(MODEL.keepout_at(-8.74, -13.23), "tool sensor")


if __name__ == "__main__":
    unittest.main()
