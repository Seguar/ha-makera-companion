import io
import json
import os
from pathlib import Path
import unittest

from unittest.mock import patch

from test_core import load
from tools.z_history import history, summarize

ZLog = load("zlog").ZLog


def status(top=-50, offset=-10, tool=4, state="Run"):
    return dict(state=state, mpos=[0, 0, top + offset + 3], wpos_z=3, tool=tool, tool_offset=offset)


class Zero(unittest.TestCase):
    def test_zero(self):
        log = ZLog()
        self.assertIsNone(log.feed({}, 0))
        self.assertEqual(log.feed(status(), 1)["board_top_mz"], -50)
        self.assertIsNone(log.feed(status(-50.0005), 2))
        self.assertFalse(log.feed(status(-50.05), 3)["flags"])
        self.assertFalse(log.feed(status(-51), 4, "other")["flags"])
        saved = ZLog()
        saved.restore(json.loads(json.dumps(log.entries)))
        flag = saved.feed(status(-50.051), 5)["flags"][0]
        self.assertEqual((flag["kind"], flag["delta_mm"]), ("z0", -0.051))
        self.assertEqual(saved.doc("other")["z_zero"], -51)

    def test_repeat(self):
        for name in ("v-bit", "finish SAME bit as T4"):
            log = ZLog()
            names = {4: "V-bit", 5: name}
            log.feed(status(state="Tool"), 1, names=names)
            self.assertIsNone(log.feed(status(), 2, names=names))
            row = log.feed(status(offset=-10.02, tool=5), 3, names=names)
            self.assertEqual((row["kind"], row["flags"]), ("tool", []))
            log.feed(status(offset=-10.02, tool=5, state="Tool"), 4, names=names)
            row = log.feed(status(offset=-10.021), 5, names=names)
            self.assertEqual(row["flags"][0]["kind"], "tool")
            self.assertEqual(row["flags"][0]["delta_mm"], -0.021)

    def test_wait_for_target(self):
        log = ZLog()
        log.feed(dict(status(state="Tool"), target_tool=5), 1)
        self.assertIsNone(log.feed(status(offset=0), 2))
        row = log.feed(status(tool=5, offset=-12), 3)
        self.assertEqual(row["kind"], "tool")
        self.assertFalse(row["flags"])

    def test_eviction(self):
        log = ZLog()
        for i in range(205):
            log.feed(status(-50 + i / 100), i)
        self.assertEqual(len(log.entries), 200)
        self.assertEqual(log.entries[-1]["baseline"], -50)

    def test_history(self):
        fixture = (Path(__file__).parent / "data/z_history.json").read_bytes()
        with patch.dict(os.environ, HA_URL="https://example.invalid", HA_TOKEN="fixture"), \
             patch("tools.z_history.urlopen", return_value=io.BytesIO(fixture)) as get:
            data = history(7)
        request = get.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer fixture")
        self.assertIn("sensor.makera_z1p_height_map_range", request.full_url)
        lines = list(summarize(data))
        self.assertIn("0.12 mm", lines[0])
        self.assertIn("T4/T5", lines[1])
        self.assertIn("spread 0.023 mm", lines[1])
        self.assertIn("spread 0.000 mm", lines[3])
