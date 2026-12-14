"""Carvera Air (experimental): beacon and status line, from MakeraInc/CarveraFirmware (6aeb500)."""
import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "custom_components", "makera_companion", "protocol.py")
_spec = importlib.util.spec_from_file_location("protocol", _PATH)
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)
family, known_name, parse_beacon, parse_status = P.family, P.known_name, P.parse_beacon, P.parse_status

# Kernel::get_query_string, model 2, manual tool change (T has the target), both temperatures
AIR_RUN = ("<Run|MPos:-120.5000,-80.2500,-20.1000,0.0000,0.0000|WPos:30.0000,40.0000,1.5000,0.0000,0.0000"
           "|F:600.0,600.0,100.0|S:10000.0,10000.0,100.0,0,31.5,38.0,0,0,1|T:2,-12.345,2"
           "|P:1200,42,600|C:2,0,0,1>")
AIR_POWER_ONLY = ("<Idle|MPos:0.0000,0.0000,0.0000|WPos:0.0000,0.0000,0.0000|F:0.0,0.0,100.0"
                  "|S:0.0,0.0,100.0,0,36.0,0,0,0|T:0,0.000,-1|C:2,0,0,1>")
Z1_IDLE = ("<Idle|MPos:0.0000,0.0000,0.0000|WPos:0.0000,0.0000,0.0000|F:0.0,0.0,100.0"
           "|S:0.0,0.0,100.0,1,30.0,40.0,1,0,0,0|T:1,-10.000|C:4,4,0,1>")


class AirBeacon(unittest.TestCase):
    def test_air_beacon(self):
        b = parse_beacon(b"CARVERA_AIR_01001,192.0.2.10,2222,1")
        self.assertEqual((b.name, b.ip, b.port, b.flag, b.state), ("CARVERA_AIR_01001", "192.0.2.10", 2222, "1", None))
        self.assertEqual(family(b.name), "air")

    def test_rejects(self):
        for bad in (b"CARVERA_AIR_01001,192.0.2.10,2222,2",          # busy is 0 or 1
                    b"CARVERA_AIR_01001,192.0.2.10,2222,0,Idle",     # Air name, Z1 layout
                    b"Makera_Z1P_000001,192.0.2.10,2222,0",          # Z1 name, Air layout
                    b"CARVERA_01001,192.0.2.10,2222,0",              # the Carvera (C1) is not supported
                    b"CARVERA_AIR_01001,192.0.2.300,2222,0"):
            self.assertIsNone(parse_beacon(bad), bad)

    def test_z1_beacon_unchanged(self):
        b = parse_beacon(b"Makera_Z1P_000001,192.0.2.11,2222,0,Run")
        self.assertEqual((b.state, family(b.name)), ("Run", "z1"))

    def test_known_name(self):
        self.assertTrue(known_name("CARVERA_AIR_01001"))
        self.assertTrue(known_name("Makera_Z1P_000001"))
        self.assertFalse(known_name("CARVERA_01001"))
        self.assertFalse(known_name(""))


class AirStatus(unittest.TestCase):
    def test_run(self):
        s = parse_status(AIR_RUN)
        self.assertEqual(s["state"], "Run")
        self.assertEqual(s["model"], 2)
        self.assertEqual((s["spindle_rpm"], s["spindle_temp"], s["power_temp"]), (10000.0, 31.5, 38.0))
        self.assertEqual((s["tool"], s["tool_offset"], s["target_tool"]), (2, -12.345, 2))
        self.assertEqual((s["played_lines"], s["progress"]), (1200, 42.0))
        self.assertEqual(s["mpos"], [-120.5, -80.25, -20.1])
        for key in ("auto_air", "auto_bed_clean", "collector_auto"):      # Z1 flags, not on an Air
            self.assertNotIn(key, s)

    def test_power_temperature_only(self):
        s = parse_status(AIR_POWER_ONLY)
        self.assertEqual(s["power_temp"], 36.0)
        self.assertNotIn("spindle_temp", s)
        self.assertEqual(s["target_tool"], -1)

    def test_z1_flags_unchanged(self):
        s = parse_status(Z1_IDLE)
        self.assertEqual((s["spindle_temp"], s["power_temp"]), (30.0, 40.0))
        self.assertTrue(s["auto_air"])
        self.assertTrue(s["collector_auto"])


if __name__ == "__main__":
    unittest.main()


class AirLegacy(unittest.TestCase):
    """v1.0.3 (5295446): no trailing flags in S, both temperatures optional."""

    def test_both(self):
        s = parse_status("<Run|S:9995.5,10000.0,100.0,0,35.2,37.7|T:1,-1.125,-1|C:2,0,0,1>")
        self.assertEqual((s["spindle_temp"], s["power_temp"]), (35.2, 37.7))

    def test_one_is_the_spindle(self):
        s = parse_status("<Idle|S:0.0,10000.0,100.0,0,24.5|T:1,-1.125,-1|C:2,0,0,1>")
        self.assertEqual(s["spindle_temp"], 24.5)
        self.assertNotIn("power_temp", s)

    def test_no_power_reading(self):           # current firmware sends 0.0 when there is none
        s = parse_status("<Sleep|S:0.0,10000.0,100.0,0,24.5,0.0,0,0,0|T:1,-1.125,-1|H:1|C:2,0,0,1>")
        self.assertEqual(s["spindle_temp"], 24.5)
        self.assertNotIn("power_temp", s)

    def test_fixture_lines_parse(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "carvera_air_status.txt")
        lines = [ln.strip() for ln in open(path) if ln.startswith("<")]
        self.assertGreaterEqual(len(lines), 10)
        for ln in lines:
            s = parse_status(ln)
            self.assertEqual(s["model"], 2, ln)
            self.assertIn("tool", s, ln)
