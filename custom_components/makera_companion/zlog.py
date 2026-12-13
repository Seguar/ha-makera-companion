"""Infer work zero and tool measurements from existing status replies."""
import math
import re

SAME = re.compile(r"\bsame\s+bit\s+as\s+T(\d+)\b", re.I)


def identity(tool, names):
    seen = set()
    while tool not in seen:
        seen.add(tool)
        name = " ".join(names.get(tool, "").casefold().split())
        match = SAME.search(name)
        if not match:
            return name or f"t{tool}"
        tool = int(match[1])
    return f"t{min(seen)}"


class ZLog:
    def __init__(self, z0_drift_mm=0.05, tool_repeat_mm=0.02):
        self.limits = {"z0": z0_drift_mm, "tool": tool_repeat_mm}
        self.entries = []
        self.pending = None

    def restore(self, data):
        if isinstance(data, list):
            self.entries = [e for e in data[-200:] if isinstance(e, dict) and
                            {"board", "kind", "tool", "offset_mm", "board_top_mz", "baseline"} <= e.keys()]

    def doc(self, board):
        rows = [e for e in self.entries if e["board"] == board]
        flag = next((e["flags"][-1] for e in reversed(rows) if e.get("flags")), None)
        return {"z_zero": rows[-1]["board_top_mz"] if rows else None,
                "z_zero_info": {"board": board, "log": rows[-10:], "last_flag": flag}}

    def feed(self, st, at, board="default", names=None, job=None, named=False):
        """Return a new entry or None. The target at a prompt is not yet measured.

        job: the running job's start (None when idle). Within a job the board top is fixed when
        the first cutting tool (T1 and up) is measured, after the job's Z probe and leveling; a
        later change in the same job is a drift ("job" scope, may hold the job). The same physical
        tool measured twice in one job must agree. Across jobs only a board named with set_board
        (named=True) is compared, and that only notifies ("board" scope): new stock under the
        default board must not raise a drift."""
        mpos = st.get("mpos") or []
        wz, offset, tool = st.get("wpos_z"), st.get("tool_offset"), st.get("tool")
        if len(mpos) < 3 or not isinstance(tool, int) or not all(
                isinstance(x, (int, float)) and math.isfinite(x) for x in (mpos[2], wz, offset)):
            return None
        # Robot::mcs2wcs subtracts the signed ATC offset from machine Z.
        # With G54 and no G92 this leaves the copper top in machine coordinates.
        top = round(mpos[2] - wz - offset, 4)
        rows = [e for e in self.entries if e["board"] == board]
        last = rows[-1] if rows else None
        state, target = st.get("state"), st.get("target_tool")
        measured = False
        if self.pending and self.pending[0] != board:
            self.pending = None
        if state == "Tool":
            self.pending = (board, offset, target)
        elif self.pending:
            _, previous, wanted = self.pending
            if state == "Alarm":
                self.pending = None
                return None
            if wanted is not None and wanted >= 0 and wanted != tool:
                if state == "Idle":
                    self.pending = None
                return None
            measured = offset != previous
            if measured or state == "Idle":
                self.pending = None
        # MPos/WPos have four decimals, T has three. Ignore rounding noise.
        if last and not measured and round(abs(top - last["board_top_mz"]), 4) < 0.001:
            return None
        kind = "tool" if measured else "z0"
        key = identity(tool, names or {})
        in_job = [e for e in rows if job is not None and e.get("job") == job]
        fixed = next((e for e in in_job if e.get("fixed")), None)
        fixes = job is not None and fixed is None and measured and tool > 0
        deltas = []                                   # (check, delta, scope)
        if fixed:
            deltas.append(("z0", top - fixed["board_top_mz"], "job"))
        elif fixes and named:
            first = next((e for e in rows if e.get("fixed") and e.get("job") != job), None)
            if first:
                deltas.append(("z0", top - first["board_top_mz"], "board"))
        if measured and job is not None and tool > 0:
            same = [offset - e["offset_mm"] for e in in_job if e.get("identity") == key and e["kind"] == "tool"]
            if same:
                deltas.append(("tool", max(same, key=abs), "job"))
        flags = []
        for check, delta, scope in deltas:
            delta = round(delta, 4)
            if abs(delta) > self.limits[check]:
                flags.append(dict(kind=check, scope=scope, board=board, delta_mm=delta,
                                  limit_mm=self.limits[check], tool=tool))
        baseline = fixed["board_top_mz"] if fixed else top
        entry = dict(at=at, board=board, kind=kind, tool=tool, offset_mm=offset, board_top_mz=top,
                     baseline=baseline, identity=key, flags=flags, job=job, fixed=fixes)
        self.entries = self.entries[-199:] + [entry]
        return entry
