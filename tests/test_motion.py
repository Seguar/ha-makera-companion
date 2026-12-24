"""Motion guard simulator (HA-free). Run: python3 -m unittest discover tests"""
import importlib.util, os, unittest

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "custom_components", "makera_companion")
spec = importlib.util.spec_from_file_location("motion", os.path.join(ROOT, "motion.py"))
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)
spec = importlib.util.spec_from_file_location("jobplan", os.path.join(ROOT, "jobplan.py"))
P = importlib.util.module_from_spec(spec)
spec.loader.exec_module(P)
DEMO = os.path.join(os.path.dirname(os.path.dirname(ROOT)), "docs", "images", "demo.cnc")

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

    def test_m_codes_by_whole_number(self):
        """0.4.4 compared M495.3 with a set of whole numbers: the dotted forms passed."""
        for text in ("M495.3\n", "M496.1\n", "M490.2\n", "M370.1\n"):
            self.refused(text, "moves the machine on its own")
        for text in ("M98 P100\n", "M6.1\n", "M18\n", "M17\n"):
            self.refused(text, "is not known to the motion guard")
        run("M3 S12000\nM331.1\nM851 S60\nM400\nM5\nM852\nM30\n")        # as in real programs

    def test_lines_the_guard_cannot_read(self):
        """The firmware runs console lines from a file too; they must not be skipped."""
        for text in ("$H\n", "goto X10 Y10\n", "buffer M495 X0Y0\n", "G0 Z5\nplay /sd/gcodes/x.nc\n"):
            self.refused(text, "not a plain G-code line")
        run("%\n(a comment)\n; another\nN10 G0 Z5\n%\n")

    def test_a_bad_line_is_refused_at_once(self):
        """The number pattern could split a run of digits many ways: a refused line with a dozen
        whole numbers did not finish in two minutes."""
        import time
        t0 = time.perf_counter()
        self.refused("G0 Z5\nG1 " + " ".join(f"X{12345 + n}" for n in range(40)) + " !\n", "not a plain G-code line")
        self.assertLess(time.perf_counter() - t0, 1.0)
        run("G0 Z5\nG0 X1. Y.5\nG1 X+2 Y+0.25 F300\n")

    def test_axis_words_belong_to_the_code_before_them(self):
        self.refused("G0 Z1\nM3 S10000 X5\n", "X on an M-code line")
        self.refused("G0 Z1\nG0 X10 G1 Y20\n", "two motion commands on one line")
        run("G0 Z1\nM3 S10000 G0 X10 Y10\nG1 X12 M400\n")           # the axes follow a G word

    def test_arc_needs_a_centre(self):
        self.refused("G0 Z1\nG0 X10 Y10\nG1 Z0.5 F100\nG2 X20 Y10\n", "an arc without I/J")
        self.refused("G0 Z1\nG0 X10 Y10\nG1 Z0.5 F100\nG2 X20 Y10 I0 J0\n", "an arc with no radius")

    def test_leveling_area_is_checked_before_a_tool_change(self):
        """A file that starts with M6 leaves from the top: its first move never checked the area."""
        with self.assertRaises(M.MotionError) as e:
            run("T3M6\nG0 Z5\n", PARK, (56.0, 126.6, 120.0, 147.7))      # past the board's X 100
        self.assertIn("the leveling area at MPos", str(e.exception))
        self.assertIn("outside the board", str(e.exception))
        model = M.Model({"safe_top_mz": -4.0, "obstacles": [
            {"name": "clamp", "x0": WCO[0] + 60, "y0": WCO[1] + 130, "x1": WCO[0] + 70, "y1": WCO[1] + 140,
             "top_mz": -50.0}]})
        with self.assertRaises(M.MotionError) as e:
            run("T3M6\nG0 Z5\n", PARK, AREA, model)
        self.assertIn("the leveling area reaches obstacle 'clamp'", str(e.exception))
        run("T3M6\nG0 Z5\n", PARK, (10.0, 10.0, 40.0, 40.0), model)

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



class CutHistory(unittest.TestCase):
    def simulate(self, program, previous=None, overlap=False):
        sim = M.Sim(MODEL, BOARD, OVER_BOARD, previous=previous, overlap=overlap)
        sim.run(program)
        return sim

    def test_width(self):
        self.assertEqual(M.tool_sizes("(T1: flat 3.175 mm)\n(T2  end mill D=0.8 CR=0)"),
                         {1: (1.5875, 0), 2: (0.4, 0)})
        self.assertEqual(run("G1 Z-1")["unknown_width"], ["T5"])
        edge = "(T5: Corn 0.8 mm)\nG0 X0.4 Y10\nG1 Z-1"
        run(edge)
        with self.assertRaisesRegex(M.MotionError, "tool edge"):
            run(edge + "\nG1 X0.39")
        v = "(T3: V-bit 30 deg x 0.1 mm)\nT3M6\nG0 X0.32 Y10\nG1 Z-1"
        run(v)
        with self.assertRaisesRegex(M.MotionError, "tool edge"):
            run(v + "\nG1 Z-1.1")

    def test_overlap(self):
        line = "(T5: Corn 0.8 mm)\nG0 X10 Y20\nG1 Z-1\nG1 X30"
        old = self.simulate(line + "\nG1 X10").cuts
        previous = M.Cuts(old.snapshot())
        self.assertEqual(previous.rows, old.rows)
        self.assertTrue(list(previous.spans()))
        with self.assertRaisesRegex(M.MotionError, "overlap"):
            self.simulate(line, previous)
        self.simulate(line, previous, True)
        self.simulate("G0 Z2\nG0 X10 Y20\nG1 X30 Z0", previous)
        self.simulate(line.replace("Y20", "Y22"), previous)
        with self.assertRaisesRegex(M.MotionError, "overlap"):
            self.simulate(line.replace("Y20", "Y20.7"), previous)
        with self.assertRaisesRegex(M.MotionError, "overlap") as caught:
            self.simulate("G0 X20 Y10\nG1 Z-1\nG1 Y30", previous)
        self.assertAlmostEqual(caught.exception.sim.hit[1] - WCO[1], 19.6, delta=0.4)

    def test_machine_coordinates_and_union(self):
        first = self.simulate("G0 X10 Y20\nG1 Z-1").cuts
        second = self.simulate("G0 X30 Y20\nG1 Z-1").cuts
        previous = first.merged(second)
        shifted = dict(OVER_BOARD, wpos_x=OVER_BOARD["wpos_x"] - 5)
        for x in (5, 25):
            sim = M.Sim(MODEL, BOARD, shifted, previous=previous)
            with self.assertRaisesRegex(M.MotionError, "overlap"):
                sim.run(f"G0 X{x} Y20\nG1 Z-1")
        M.Sim(MODEL, BOARD, shifted, previous=previous).run("G0 X10 Y20\nG1 Z-1")
        with self.assertRaisesRegex(M.MotionError, "tool edge"):
            self.simulate("(T5: flat 2 mm)\nG0 X0 Y20\nG1 Z-1", previous, True)

    def test_ramp_and_arcs(self):
        ramp = self.simulate("G0 X10 Y10\nG0 Z1\nG1 X30 Z-1")
        self.simulate("G0 X15 Y10\nG1 Z-1", ramp.cuts)
        with self.assertRaisesRegex(M.MotionError, "overlap"):
            self.simulate("G0 X25 Y10\nG1 Z-1", ramp.cuts)
        for code in ("G2", "G3"):
            arc = self.simulate("G0 X10 Y10\nG1 Z-1\n" + code + " I5 J0")
            with self.assertRaisesRegex(M.MotionError, "overlap"):
                self.simulate("G0 X15 Y15\nG1 Z-1", arc.cuts)
            self.simulate("G0 X15 Y10\nG1 Z-1", arc.cuts)


class StoppedPlayback(unittest.TestCase):
    IDLE = dict(state="Idle", model=4, functions=1, spindle_rpm=0, feed=0, tool=6)
    TOOL = dict(IDLE, state="Tool", tool=0, target_tool=6)
    FILE = ("G90\nG0 X10 Y10\nT6M6\nG0 Z1\nM3 S12000\nG1 Z0\nG1 X12\n\n"
            "G1 Z-0.2\nG1 X17\nG2 X21 Y10 I2 J0\nG0 Z5\nM5\nT7M6\n"
            "G0 X35 Y35\nG0 Z1\nM3 S12000\nG1 X45 Z-1\nG0 Z5\nM5\nM30\n")

    def playback(self, text=FILE, previous=None):
        sim = M.Sim(MODEL, BOARD, OVER_BOARD, AREA, previous=previous, overlap=True)
        sim.run(text)
        return M.CutRun("sample.cnc", text, sim)

    def test_leveling_and_tool_wait_without_live_progress(self):
        run = self.playback()
        self.assertEqual((run.first, run.last), (9, 18))
        self.assertEqual(run.stopped_line(dict(self.TOOL, tool=5, target_tool=0)), 0)
        self.assertEqual(run.stopped_line(dict(self.TOOL, played_lines=0)), 3)
        self.assertFalse(run.through(3).rows)
        self.assertEqual(run.stopped_line(dict(self.TOOL, tool=6, target_tool=7)), 14)
        self.assertEqual(run.through(14).rows, run.through(11).rows)
        self.assertNotEqual(run.through(14).rows, run.protected.rows)

    def test_replay_through_each_line(self):
        # Includes an empty line, an air feed at exactly Z0, a plunge, an arc and a ramp.
        text = self.FILE.replace("\n", "\r\n")
        run = self.playback(text)
        for n in range(1, len(text.splitlines()) + 1):
            with self.subTest(n=n):
                line = run.stopped_line(dict(self.IDLE, played_lines=n, progress=100))
                self.assertEqual(line, n)
                prefix = M.Sim(MODEL, BOARD, OVER_BOARD, AREA)
                prefix.run("\n".join(text.splitlines()[:n]))
                self.assertEqual(run.through(line).rows, prefix.cuts.rows)

    def test_overlap_and_tool_width_survive_replay(self):
        previous = M.Cuts()
        previous.stamp(WCO[0] + 12, WCO[1] + 10, 0.1, None)
        previous.stamp(WCO[0] + 80, WCO[1] + 75, 0.5, None)
        original = previous.snapshot()
        run = self.playback(self.FILE + "(T6: flat 2 mm)\n", previous)
        self.assertEqual(run.through(8).snapshot(), original)
        expected = self.playback("(T6: flat 2 mm)\n" + "\n".join(self.FILE.splitlines()[:10]), previous)
        self.assertEqual(run.through(10).rows, expected.protected.rows)
        self.assertEqual(previous.snapshot(), original)

    def test_no_release_on_uncertain_or_contradictory_stop(self):
        for st in (None, self.IDLE, dict(self.IDLE, played_lines=0), dict(self.IDLE, played_lines=-1),
                   dict(self.IDLE, state="Alarm", played_lines=3), dict(self.IDLE, state="Run", played_lines=3),
                   dict(self.TOOL, target_tool=9), dict(self.TOOL, functions=5), dict(self.TOOL, spindle_rpm=500),
                   dict(self.TOOL, tool=1), dict(self.TOOL, played_lines=11)):
            with self.subTest(st=st):
                self.assertIsNone(self.playback().stopped_line(st))
        run = self.playback()
        run.observe(dict(state="Run", spindle_rpm=12000, wpos_z=-0.05))
        self.assertIsNone(run.stopped_line(self.TOOL))
        run = self.playback()
        run.observe(dict(state="Run", played_lines=10))
        self.assertIsNone(run.stopped_line(dict(self.IDLE, played_lines=9)))
        self.assertIsNone(run.stopped_line(self.TOOL))
        repeated = self.playback(self.FILE.replace("M30", "T6M6\nM30"))
        self.assertIsNone(repeated.stopped_line(self.TOOL))


class Obstacles(unittest.TestCase):
    clamp = dict(name="clamp", x0=WCO[0]+105, y0=WCO[1]+74, x1=WCO[0]+106, y1=WCO[1]+76, top_mz=-55)
    model = M.Model(dict(obstacles=[clamp], off_board="clear"))

    def test_crossing(self):
        run("G0 Z8\nG0 X120", model=self.model)
        with self.assertRaisesRegex(M.MotionError, "clamp"):
            run("G0 Z7\nG0 X120", model=self.model)
        with self.assertRaisesRegex(M.MotionError, "outside"):
            run("G0 Z8\nG0 X120", model=M.Model(dict(obstacles=[self.clamp])))
        with self.assertRaisesRegex(M.MotionError, "outside"):
            run("G0 Z8\nG0 X120\nG1 Z7", model=self.model)
        with self.assertRaisesRegex(M.MotionError, "outside"):
            run("T2M6\nG0 Z8\nG0 X120", model=self.model)
        with self.assertRaisesRegex(M.MotionError, "outside"):
            run("G0 Z8\nG0 X120 Z7", model=self.model)

    def test_circle_and_keepout(self):
        circle = dict(name="screw", x=WCO[0]+110, y=WCO[1]+75, r=0.1)
        model = M.Model(dict(off_board="clear", obstacles=[dict(circle, top_mz=-55)], obstacle_margin_mm=4))
        with self.assertRaisesRegex(M.MotionError, "screw"):
            run("G0 Z8\nG0 X120", model=model)
        run("G0 Z10\nG0 X120", model=model)
        with self.assertRaisesRegex(M.MotionError, "keep-out"):
            run("G0 Z10\nG0 X120", model=M.Model(dict(off_board="clear", keepouts=[circle])))

    def test_height_at_crossing(self):
        obstacle = dict(self.clamp, x0=WCO[0] + 59, x1=WCO[0] + 61)
        model = M.Model(dict(obstacles=[obstacle]))
        run("G0 Z10\nG1 X90 Z4", model=model)
        with self.assertRaisesRegex(M.MotionError, "clamp"):
            run("G0 Z4\nG1 X90 Z10", model=model)
        with self.assertRaisesRegex(M.MotionError, "clamp"):
            run("G0 X60\nG0 Z5", model=model)

    def test_invalid(self):
        for data in (dict(off_board="yes"), dict(obstacle_margin_mm=-1),
                     dict(obstacles=[dict(self.clamp, x1=-300)])):
            with self.assertRaises(ValueError):
                M.Model(data)


class ReadmeDemo(unittest.TestCase):
    """docs/images/demo.cnc with the default limits, as the README pictures show it."""

    def check(self, leveling=True, size=(80.0, 45.0), corner=-5.0):
        with open(DEMO, encoding="utf-8") as fh:
            text = fh.read()
        model = M.Model({"keepouts": [{"name": "tool sensor", "x": -11.4, "y": -13.3, "r": 10.0}]})
        board = M.Board.at_origin(WCO, size, x=corner, y=corner)
        park = status(-11.6, -14.6, -1.0, tool=1)
        return M.Sim(model, board, park, P.bounds(text) if leveling else None).run(text)

    def test_leveled_passes(self):
        self.assertEqual(self.check()["min_z"], -1.8)

    def test_from_park_is_refused_over_the_tool_sensor(self):
        with self.assertRaisesRegex(M.MotionError, "keep-out 'tool sensor'") as e:
            self.check(leveling=False)
        self.assertEqual(e.exception.line, "G0 Z5.0")

    def test_stock_no_bigger_than_the_part_is_refused(self):
        """The outline runs along the part's edge, so its cutter needs stock around it."""
        with self.assertRaisesRegex(M.MotionError, "tool edge outside the board"):
            self.check(size=(70.0, 35.0), corner=0.0)


if __name__ == "__main__":
    unittest.main()
