"""Tests for the HA-free modules (protocol, jobs). Run: python3 -m unittest discover tests"""
import importlib.util, json, os, unittest

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "custom_components", "makera_companion")


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


P = load("protocol")
HM = load("heightmap")
J = load("jobs")
JP = load("jobplan")


class Protocol(unittest.TestCase):
    def test_beacon(self):
        b = P.parse_beacon(b"Makera_Z1P_000001,192.0.2.50,2222,0,Run")
        self.assertEqual((b.name, b.ip, b.port, b.flag, b.state), ("Makera_Z1P_000001", "192.0.2.50", 2222, "0", "Run"))
        for bad in (b"Makera_Z1P_1,192.0.2.1,2222,0,Dance", b"Makera_Z1P_1,192.0.2.1,99999999999999999999,0,Run",
                    b"Makera_Z1P_1,192.0.2.1,2222,0,Run" + b" " * 200, b"Makera_Z1P_1,1.2.3.999,2222,0,Run",
                    b"hello", b"Other,1.2.3.4,2222,0,Run", b"Makera_X,1.2.3,2222,0,Run", b"\xff\xfe", b"Makera_X,1.2.3.4,x,0,Run"):
            self.assertIsNone(P.parse_beacon(bad))

    def test_status_query_is_the_only_frame(self):
        self.assertEqual(P.STATUS_QUERY.hex(), "86680004a13f353355aa")
        public = [n for n in dir(P) if not n.startswith("__")]
        self.assertNotIn("_frame", public)       # no generic frame builder is left in the module
        self.assertFalse(any("frame" in n.lower() and callable(getattr(P, n)) and n != "FrameReader" for n in public))

    def test_frame_reader_roundtrip_and_junk(self):
        def frame(t, data):   # test-only encoder
            body = (len(data) + 3).to_bytes(2, "big") + bytes([t]) + data
            return P.HEADER + body + P.crc16_ccitt(body).to_bytes(2, "big") + P.FOOTER
        line = b"<Idle|MPos:1.0000,2.0000,3.0000,0.0000,0.0000|WPos:0.5000,0.2500,-1.0000,0.0000,0.0000>\n"
        good = frame(0x81, line)
        bad = bytearray(frame(0x90, b"x")); bad[-3] ^= 1
        r = P.FrameReader()
        out = r.feed(b"\x00junk" + bytes(bad) + good[:7])
        out += r.feed(good[7:])
        self.assertEqual(out, [(0x81, line)])
        self.assertEqual(r.bad, 1)

    def test_status_line(self):
        s = P.parse_status("<Run|MPos:10.0,20.0,-5.0,0.0,0.0|WPos:1.0,2.0,-0.5,0.0,0.0|F:400.0,400.0,100.0"
                           "|S:12000.0,12000.0,100.0,0,38.5,41.0,1,0,0,0|T:3,-12.345,4|W:4.10|P:1234,42,600|O:0.050|H:11"
                           "|C:5,0,0,1>")
        self.assertEqual(s["state"], "Run")
        self.assertEqual((s["wpos_x"], s["wpos_y"], s["wpos_z"]), (1.0, 2.0, -0.5))
        self.assertEqual((s["feed"], s["feed_override"]), (400.0, 100.0))
        self.assertEqual((s["spindle_rpm"], s["spindle_temp"], s["power_temp"]), (12000.0, 38.5, 41.0))
        self.assertEqual((s["tool"], s["tool_offset"], s["target_tool"]), (3, -12.345, 4))
        self.assertEqual((s["played_lines"], s["progress"], s["file_elapsed_s"]), (1234, 42.0, 600.0))
        for bad in ("3.9", "nan", "-1"):
            self.assertNotIn("played_lines", P.parse_status(f"<Idle|P:{bad},45,100>"))
        self.assertEqual(s["halt_reason"], "cover open")
        s = P.parse_status("<Idle|F:0.0,1000.0,100.0|S:0.0,0.0,100.0,0,0,0,0,0|T:1,0.000,1>")
        self.assertNotIn("spindle_temp", s)
        self.assertIsNone(P.parse_status("ok"))
        self.assertIsNone(P.parse_status("<ok>"))
        s = P.parse_status("<Idle|T:nan,0,1|F:inf,1,100>")
        self.assertNotIn("tool", s)
        self.assertNotIn("feed", s)
        s = P.parse_status("<Run|WPos:1.0,2.0,0.5|F:10.0,10.0,100.0|C:6,0,1,1>")   # inch mode
        self.assertAlmostEqual(s["wpos_x"], 25.4)
        self.assertAlmostEqual(s["feed"], 254.0)


class JobDetails(unittest.TestCase):
    def test_progress(self):
        self.assertEqual(P.parse_progress("file: /sd/gcodes/lg12-left.cnc, 42 % complete, elapsed time: 00:01:02"),
                         "/sd/gcodes/lg12-left.cnc")
        self.assertIsNone(P.parse_progress("Not currently playing\r\n"))

    def test_tools_kicad2mill(self):
        head = "(PCB-MILL-LG12 left)\n(Machine)\n(T2: V-bit 30 deg x 0.1 mm, 3.175 shank)\nT2M6\n"
        self.assertEqual(P.parse_tools(head), {2: "V-bit 30 deg x 0.1 mm, 3.175 shank"})

    def test_tools_studio(self):
        head = (";@MKR|BEGIN\n;@MKR|TOOL|number=1|id=|name=Engraving V-Bit 0.1mm 10\u00b0 3.175mm|type=Engraving|"
                "diameter=3.175\n;@MKR|TOOL|number=3|name=Flat End Mill 1.0mm|type=Flat\n; T1-Engraving V-Bit\nT1 M6\n")
        self.assertEqual(P.parse_tools(head), {1: "Engraving V-Bit 0.1mm 10\u00b0 3.175mm", 3: "Flat End Mill 1.0mm"})

    def test_tools_fusion(self):
        head = ("(1001)\n(T1  1/8 flat  Makera  3.175FE  D=3.175 CR=0 FL=12 - ZMIN=-1.6 - flat end mill)\n"
                "(T4    D=0.8 CR=0 - ZMIN=-1.7 - drill)\nT1M6\n")
        self.assertEqual(P.parse_tools(head), {1: "1/8 flat Makera 3.175FE", 4: "drill \u00d80.8"})


class ToolChanges(unittest.TestCase):
    def test_exemption_needs_a_clear_firmware_change_before_use(self):
        for change in ("T2M6", "M6 T2", "M06T2", "T2 M06 ; name"):
            text = "(T1: old bit)\r\nG21 G90\nG17\nG54 M5\n" + change + "\nS10000M3"
            self.assertEqual(JP.tool_path(text), (2, None, None))
        for prefix in ("T2\nM6", "M6", "T2", "T2.5M6", "t2m6", "T2M6 X0", "T2M6 M3", "G0Z1\nT2M6"):
            self.assertIsNone(JP.tool_path(prefix)[0], prefix)
        self.assertEqual(JP.tool_path("M30\nM400\n(M3)\n;M03\nM300"), (None, None, None))
        self.assertEqual(JP.tool_path("G0Z1\nM03\nT2M6\nM3\nT0M6\nM04"), (None, 2, 6))
        self.assertEqual(JP.tool_path("T0M6\nS14000 M3"), (0, None, 2))
        self.assertEqual(JP.tool_path("T9999M6\nM4"), (9999, None, 2))

    def test_invalid_ids_are_never_rounded_to_real_tools(self):
        flags = P.parse_status("<Idle|T:2.1,-1,0.1|C:4,3.75,0,1>")
        for key in ("model", "functions", "tool", "target_tool"):
            self.assertNotIn(key, flags)

    def test_forms_and_comments(self):
        g = ("(T2: V-bit)\n; T5 M6 in a comment\nT2M6\nG0 X1\nT3 (next)\nM6\nM6 T4\n"
             "(T9M6)\nG1 X2\nT2 M6 ; back\nT-1 M6\n")
        self.assertEqual(JP.tool_changes(g), [(3, 2), (6, 3), (7, 4), (10, 2)])
        self.assertEqual(JP.tool_changes("G0 X1\nT1\nG1 X2\n"), [])         # selected, never changed


class HeightMap(unittest.TestCase):
    """Grid text captured from a Z1 Pro with M375.1 on 2026-12-12."""
    TEXT = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "m375_1.txt")).read()

    def test_parse(self):
        g = HM.parse_grid(self.TEXT)
        self.assertEqual(g["x"], [0.0, 2.4895, 4.979])
        self.assertEqual(g["y"], [0.0, 3.8108, 7.6215, 11.4323, 15.243])
        self.assertEqual(g["z"][0], [0.0008, -0.1141, -0.0055])     # Y 0
        self.assertEqual(g["z"][-1], [0.0379, 0.0332, -0.091])      # Y 15.243
        self.assertIsNone(HM.parse_grid("ok\n"))

    def test_outliers_and_summary(self):
        s = HM.summary(HM.parse_grid(self.TEXT))
        self.assertAlmostEqual(s["range_mm"], 0.152, places=3)
        self.assertEqual(sorted((o["x"], o["y"]) for o in s["outliers"]),
                         [(0.0, 7.6215), (2.4895, 0.0), (4.979, 15.243)])

    MAPS = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "height_maps.json")))

    def test_slope_and_smooth_lift_are_not_steps(self):
        """2026-12-14: a board rising 0.11 mm toward one edge was marked as steps (every point
        of the edge column), because the old check compared a point with neighbours on one
        side only. A plain tilt of 0.05 mm per point was enough."""
        tilt = {"x": [0, 6, 12, 18], "y": [0, 5, 10, 15, 20],
                "z": [[round(0.05 * ix + 0.03 * iy, 4) for ix in range(4)] for iy in range(5)]}
        s = HM.summary(tilt)
        self.assertEqual((s["outliers"], s["noisy"], s["step_mm"], s["noise_mm"]), ([], False, 0.0, 0.0))
        for name in ("edge_lift_7x4", "edge_lift_lost_line", "corner_lift_5x9"):
            s = HM.summary(self.MAPS[name]["grid"])
            self.assertFalse(s["noisy"], name)
            self.assertLess(s["step_mm"], 0.02, name)
            self.assertLess(s["noise_mm"], 0.007, name)

    def test_probe_faults_stay_marked(self):
        row = HM.summary(self.MAPS["shifted_row_3x9"]["grid"])
        self.assertTrue(row["noisy"] and not row["scatter"])
        self.assertGreaterEqual(len(row["outliers"]), 5)     # a kink between rows, all along them
        noise = HM.summary(self.MAPS["scatter_5x9"]["grid"])
        self.assertTrue(noise["scatter"] and noise["noise_mm"] > 0.04)
        # one point 0.09 mm high in a tilted map: that point only, not its neighbours
        g = {"x": [0, 6, 12, 18], "y": [0, 5, 10, 15, 20],
             "z": [[round(0.05 * ix + 0.03 * iy, 4) for ix in range(4)] for iy in range(5)]}
        for ix, iy in ((1, 2), (3, 2), (0, 0)):            # inside, on an edge, in a corner
            z = [r[:] for r in g["z"]]
            z[iy][ix] += 0.09
            out = HM.outliers({**g, "z": z})
            self.assertEqual([(o[0], o[1]) for o in out], [(ix, iy)])
            self.assertAlmostEqual(out[0][3], 0.09, places=3)

    def test_lost_line(self):
        """2026-12-14: an M375.1 reply lost its Y 0 line during a job; the shorter grid was taken
        for a newly probed map and the job was suspended in a cut."""
        full, short = self.MAPS["edge_lift_7x4"]["grid"], self.MAPS["edge_lift_lost_line"]["grid"]
        self.assertTrue(HM.truncated(short, full))
        self.assertFalse(HM.truncated(full, short) or HM.truncated(full, full) or HM.truncated(short, None))
        other = {**short, "z": [[v + 0.001 for v in r] for r in short["z"]]}     # probed again: new values
        self.assertFalse(HM.truncated(other, full))
        lines = self.TEXT.splitlines(keepends=True)
        self.assertIsNone(HM.parse_grid("".join(lines[:2] + lines[3:])))         # a middle row lost: a gap
        self.assertEqual(len(HM.parse_grid("".join(lines[1:]))["y"]), 4)          # an end row: looks whole

    def test_png(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("no Pillow")
        png = HM.render_png(HM.parse_grid(self.TEXT), "Height map")
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")


class Jobs(unittest.TestCase):
    def feed(self, t, seq, start=0.0, step=0.5):
        """seq: list of (state, seconds). Beacons every `step` s plus a tick each time."""
        ev, now = [], start
        for state, dur in seq:
            end = now + dur
            while now < end:
                ev += t.beacon(state, now)
                ev += t.tick(now)
                now += step
        return ev, now

    def types(self, ev):
        return [e[0] for e in ev]

    def test_jog_is_not_a_job(self):
        t = J.Tracker()
        ev, _ = self.feed(t, [("Idle", 5), ("Run", 4), ("Idle", 3), ("Run", 6), ("Idle", 300)])
        self.assertEqual(self.types(ev), [])
        self.assertFalse(t.job_active)
        self.assertAlmostEqual(t.run_seconds, 10, delta=1.1)

    def test_manual_window_is_not_a_job(self):
        t = J.Tracker()
        _, now = self.feed(t, [("Idle", 5)])
        t.manual(now + 1000.0)               # a manual command sent while Idle, e.g. home
        ev, now = self.feed(t, [("Run", 120)], start=now)
        self.assertEqual(self.types(ev), [])
        self.assertFalse(t.job_active)
        ev, _ = self.feed(t, [("Idle", 5), ("Run", 60)], start=now)   # Idle ends the window
        self.assertEqual(self.types(ev), ["started"])

    def test_end_soon_closes_at_the_first_quiet_beacon(self):
        t = J.Tracker()
        ev, now = self.feed(t, [("Idle", 2), ("Run", 60), ("Tool", 10)])
        self.assertEqual(self.types(ev), ["started", "tool_change"])
        t.end_soon()                                   # Stop pressed at the tool prompt
        ev, now = self.feed(t, [("Tool", 2)], start=now)
        self.assertTrue(t.job_active)                  # not quiet yet
        ev, now = self.feed(t, [("Idle", 3)], start=now)
        self.assertEqual(self.types(ev), ["tool_done", "finished"])
        self.assertEqual(ev[-1][1]["end"], 74.0)       # the start of the quiet stretch
        self.assertFalse(t.job_active)
        ev, _ = self.feed(t, [("Run", 40)], start=now)  # the next run is a new job at once
        self.assertEqual(self.types(ev), ["started"])

    def test_end_soon_forgotten_when_running_again(self):
        t = J.Tracker()
        _, now = self.feed(t, [("Run", 40), ("Tool", 5)])
        t.end_soon()                                   # Stop at the prompt did not take ...
        ev, now = self.feed(t, [("Run", 5), ("Idle", 10)], start=now)   # ... and the job went on
        self.assertEqual(self.types(ev), ["tool_done"])   # the normal 180 s apply again
        self.assertTrue(t.job_active)

    def test_job_with_tool_change(self):
        t = J.Tracker()
        ev, now = self.feed(t, [("Idle", 5), ("Run", 100), ("Tool", 50), ("Run", 200), ("Idle", 200)])
        self.assertEqual(self.types(ev), ["started", "tool_change", "tool_done", "finished"])
        start = ev[0][1]["start"]
        self.assertAlmostEqual(start, 5, delta=0.6)
        fin = ev[-1][1]
        self.assertEqual(fin["result"], "done")
        self.assertEqual(fin["tool_changes"], 1)
        self.assertAlmostEqual(fin["duration_min"], 350 / 60, delta=0.05)
        self.assertAlmostEqual(fin["tool_wait_min"], 50 / 60, delta=0.05)

    def test_pause_reported_as_idle_keeps_the_job(self):
        # 2026-12-12: after a pause request the Z1 once went Wait -> Idle while suspended.
        t = J.Tracker()
        ev, now = self.feed(t, [("Idle", 5), ("Run", 100)])
        t.hold(now + 1800)
        ev2, now = self.feed(t, [("Wait", 14), ("Idle", 600)], start=now)
        self.assertNotIn("finished", self.types(ev2))
        self.assertTrue(t.job_active and t.paused_unconfirmed(now))
        ev3, now = self.feed(t, [("Run", 60), ("Idle", 200)], start=now)   # resumed in Studio, then done
        self.assertEqual(self.types(ev3), ["finished"])
        self.assertFalse(t.paused_unconfirmed(now))
        self.assertAlmostEqual(ev3[-1][1]["end"], now - 200, delta=0.6)

    def test_pause_hold_expires(self):
        t = J.Tracker()
        ev, now = self.feed(t, [("Idle", 5), ("Run", 100)])
        t.hold(now + 1800)
        idle_from = now
        ev2, now = self.feed(t, [("Idle", 1800 + 10)], start=now, step=2.0)
        self.assertEqual(self.types(ev2), ["finished"])
        self.assertAlmostEqual(ev2[-1][1]["end"], idle_from, delta=2.1)   # ends when it went idle

    def test_confirmed_pause_drops_the_hold(self):
        # A real Pause keeps the job by itself; if Studio then aborts, the normal end applies.
        t = J.Tracker()
        ev, now = self.feed(t, [("Idle", 5), ("Run", 100)])
        t.hold(now + 1800)
        ev2, now = self.feed(t, [("Wait", 14), ("Pause", 600), ("Idle", 200)], start=now)
        self.assertEqual(self.types(ev2), ["finished"])
        self.assertEqual(t.hold_until, 0.0)

    def test_tool_starts_job_at_once(self):
        t = J.Tracker()
        ev, _ = self.feed(t, [("Idle", 2), ("Run", 10), ("Tool", 5)])
        self.assertEqual(self.types(ev), ["started", "tool_change"])
        self.assertEqual(t.tool_changes, 1)

    def test_short_idle_inside_job(self):
        t = J.Tracker()
        ev, _ = self.feed(t, [("Run", 60), ("Idle", 120), ("Run", 60), ("Idle", 181)])
        self.assertEqual(self.types(ev), ["started", "finished"])

    def test_program_restart_inside_job(self):
        # 2026-12-12: stopped at the T2 prompt, Idle 40 s, the same file again (probe prompt first).
        t = J.Tracker()
        self.feed(t, [("Idle", 2), ("Tool", 30), ("Run", 60), ("Tool", 20), ("Idle", 40)])
        self.assertTrue(t.job_active)
        prev, active = t.state, t.job_active
        t.beacon("Tool", 200.0)
        self.assertTrue(t.program_restarted(prev, "Tool", active))
        t2 = J.Tracker()                                   # a short idle before a tool is not a restart
        self.feed(t2, [("Run", 60), ("Idle", 10)])
        prev, active = t2.state, t2.job_active
        t2.beacon("Tool", 70.0)
        self.assertFalse(t2.program_restarted(prev, "Tool", active))

    def test_alarm_result(self):
        t = J.Tracker()
        ev, _ = self.feed(t, [("Run", 60), ("Alarm", 30), ("Idle", 200)])
        self.assertEqual(self.types(ev), ["started", "alarm", "finished"])
        self.assertEqual(ev[-1][1]["result"], "alarm")

    def test_alarm_then_resume_is_done(self):
        t = J.Tracker()
        ev, _ = self.feed(t, [("Run", 60), ("Alarm", 10), ("Run", 60), ("Idle", 200)])
        self.assertEqual(ev[-1][1]["result"], "done")

    def test_offline_during_job(self):
        t = J.Tracker()
        ev, now = self.feed(t, [("Run", 60)])
        ev += t.tick(now + 30)
        self.assertTrue(t.online(now + 30))
        ev += t.tick(now + 61)
        self.assertEqual(self.types(ev), ["started", "lost"])
        self.assertEqual(t.state, "offline")
        self.assertFalse(t.online(now + 61))
        self.assertEqual(ev[-1][1]["result"], "lost")

    def test_single_packet_is_not_a_job(self):
        t = J.Tracker()
        ev = t.beacon("Run", 0)
        for s in range(1, 120):
            ev += t.tick(s)
        self.assertEqual(self.types(ev), [])

    def test_outage_seen_by_late_beacon(self):
        t = J.Tracker()
        ev, now = self.feed(t, [("Run", 60)])
        ev += t.beacon("Run", now + 90)          # no tick ran during the gap
        self.assertEqual(self.types(ev), ["started", "lost"])

    def test_restore_without_beacons_ends_lost(self):
        t = J.Tracker()
        _, now = self.feed(t, [("Run", 60)])
        t2 = J.Tracker()
        t2.restore(t.snapshot(), now=now + 20, saved_at=now)
        self.assertTrue(t2.job_active)
        self.assertEqual(t2.tick(now + 50), [])                 # grace period
        ev = t2.tick(now + 20 + 61)
        self.assertEqual(self.types(ev), ["lost"])

    def test_restore_in_tool_does_not_double_count(self):
        t = J.Tracker()
        _, now = self.feed(t, [("Run", 60), ("Tool", 10)])
        t2 = J.Tracker()
        t2.restore(t.snapshot(), now=now + 20, saved_at=now)
        ev = t2.beacon("Tool", now + 21) + t2.beacon("Run", now + 40)
        self.assertEqual(self.types(ev), ["tool_done"])
        self.assertEqual(t2.tool_changes, 1)
        self.assertAlmostEqual(t2.tool_wait_s, 50, delta=1)   # 10 s before the restart + 40 s after

    def test_restore_keeps_alarm_result(self):
        t = J.Tracker()
        _, now = self.feed(t, [("Run", 60), ("Alarm", 5), ("Idle", 10)])
        t2 = J.Tracker()
        t2.restore(t.snapshot(), now=now + 20, saved_at=now)
        ev, _ = self.feed(t2, [("Idle", 200)], start=now + 20)
        self.assertEqual(ev[-1][1]["result"], "alarm")

    def test_bad_snapshot_is_ignored(self):
        t = J.Tracker()
        t.restore({"job_active": True, "job_start": "x", "run_seconds": float("nan")}, now=10, saved_at=5)
        self.assertFalse(t.job_active)
        self.assertEqual(t.run_seconds, 0.0)

    def test_restore(self):
        t = J.Tracker()
        self.feed(t, [("Run", 60)])
        snap = t.snapshot()
        t2 = J.Tracker()
        t2.restore(snap, now=100, saved_at=60)
        self.assertTrue(t2.job_active)
        t3 = J.Tracker()
        t3.restore(snap, now=1000, saved_at=60)
        self.assertFalse(t3.job_active)
        self.assertAlmostEqual(t3.run_seconds, t.run_seconds)


if __name__ == "__main__":
    unittest.main()
