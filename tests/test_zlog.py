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


def run(log, rows, **kw):
    out = None
    for st in rows:
        out = log.feed(st, 0, **kw) or out
    return out


def tool_change(log, tool, offset, top=-50, **kw):
    """A prompt for `tool` (the old tool's offset still in T), then the new tool measured."""
    old = log.entries[-1]["offset_mm"] if log.entries else 0.5
    log.feed(dict(status(top, offset=old, state="Tool"), target_tool=tool), 0, **kw)
    return log.feed(status(top, offset=offset, tool=tool), 1, **kw)


class Zero(unittest.TestCase):
    def test_no_reading(self):
        self.assertIsNone(ZLog().feed({}, 0))

    def test_job_fixes_top_at_first_cutting_tool(self):
        log = ZLog()
        kw = dict(job="j1")
        tool_change(log, 0, 0.0, top=-40, **kw)               # probe: before the zero is fixed
        self.assertFalse(log.feed(status(-50, offset=0.0, tool=0), 2, **kw)["flags"])   # Z probe: new zero
        row = tool_change(log, 4, -10, top=-50, **kw)
        self.assertTrue(row["fixed"])
        self.assertIsNone(log.feed(status(-50.0005), 3, **kw))
        self.assertFalse(log.feed(status(-50.04), 4, **kw)["flags"])
        flag = log.feed(status(-50.051), 5, **kw)["flags"][0]
        self.assertEqual((flag["kind"], flag["scope"], flag["delta_mm"]), ("z0", "job", -0.051))

    def test_new_stock_on_default_board_is_not_a_drift(self):
        log = ZLog()
        tool_change(log, 4, -10, top=-50, job="j1")
        self.assertFalse(log.feed(status(-49), 0, job="j2")["flags"])            # new job, new stock
        tool_change(log, 0, 0.0, top=-49, job="j2")                                # its Z probe
        self.assertFalse(tool_change(log, 4, -10, top=-49, job="j2")["flags"])
        self.assertFalse(log.feed(status(-48), 0)["flags"])                       # idle: nothing to compare

    def test_named_board_across_jobs_notifies(self):
        log = ZLog()
        tool_change(log, 4, -10, top=-50, board="lg13", job="j1", named=True)
        saved = ZLog()
        saved.restore(json.loads(json.dumps(log.entries)))
        tool_change(saved, 0, 0.0, top=-50.08, board="lg13", job="j2", named=True)
        row = tool_change(saved, 4, -10, top=-50.08, board="lg13", job="j2", named=True)
        flag = row["flags"][0]
        self.assertEqual((flag["kind"], flag["scope"], flag["delta_mm"]), ("z0", "board", -0.08))
        tool_change(saved, 0, 0.0, top=-50.08, board="other", job="j3", named=True)
        self.assertFalse(tool_change(saved, 4, -10, top=-50.08, board="other", job="j3", named=True)["flags"])
        self.assertEqual(saved.doc("lg13")["z_zero"], -50.08)

    def test_repeat(self):
        for name in ("v-bit", "finish SAME bit as T4"):
            log = ZLog()
            names = {4: "V-bit", 5: name}
            kw = dict(names=names, job="j1")
            tool_change(log, 4, -10, **kw)
            row = tool_change(log, 5, -10.02, **kw)
            self.assertEqual((row["kind"], row["flags"]), ("tool", []))
            row = tool_change(log, 4, -10.021, **kw)
            self.assertEqual(row["flags"][0]["kind"], "tool")
            self.assertEqual(row["flags"][0]["delta_mm"], -0.021)
            # the same bit in another job may be re-seated: not compared
            self.assertFalse(tool_change(log, 4, -10.2, names=names, job="j2")["flags"])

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
        self.assertEqual(log.entries[-1]["board_top_mz"], -47.96)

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
