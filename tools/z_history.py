"""Summarize recent HA recorder history. Set HA_URL and HA_TOKEN, then run with Python 3."""
import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

if __package__:
    from ._load import load
else:
    from _load import load

identity = load("zlog").identity
PREFIX = "sensor.makera_z1p_"
JOBS, TOOLS, MAPS = [PREFIX + key for key in ("job_started", "tool_current", "height_map_range")]


def history(days):
    start = datetime.now(timezone.utc) - timedelta(days=days)
    params = urlencode({"filter_entity_id": ",".join([JOBS, TOOLS, MAPS]), "significant_changes_only": "0",
                        "end_time": datetime.now(timezone.utc).isoformat()})   # default end: start + 1 day
    url = os.environ["HA_URL"].rstrip("/") + "/api/history/period/" + quote(start.isoformat()) + "?" + params
    request = Request(url, headers={"Authorization": "Bearer " + os.environ["HA_TOKEN"]})
    with urlopen(request, timeout=60) as response:
        return json.load(response)


def summarize(groups):
    jobs = {}
    job = None
    rows = [row for group in groups for row in group]
    for row in sorted(rows, key=lambda r: (r["last_updated"], r["entity_id"] != JOBS)):
        entity, state = row["entity_id"], row["state"]
        attrs = row.get("attributes", {})
        if entity == JOBS:
            job = None if state in ("unknown", "unavailable", "") else state
            if job:
                jobs.setdefault(job, ({}, [], {}))
        elif job:
            tools, maps, names = jobs[job]
            if entity == MAPS and state not in ("unknown", "unavailable"):
                maps.append(state)
            if entity == TOOLS and not attrs.get("changing"):
                tool, offset = attrs.get("tool"), attrs.get("offset_mm")
                if isinstance(tool, int) and tool >= 0 and isinstance(offset, (int, float)):
                    label = state.split(" (measured ", 1)[0]
                    if label.startswith(f"T{tool}: "):
                        names[tool] = label.split(": ", 1)[1]
                    values = tools.setdefault(tool, [])
                    if not values or values[-1] != offset:
                        values.append(offset)
    for start, (tools, maps, names) in jobs.items():
        yield f"{start}  last map range {maps[-1] if maps else 'unknown'} mm"
        groups = {}
        for tool, values in tools.items():
            numbers, offsets = groups.setdefault(identity(tool, names), ([], []))
            numbers.append(f"T{tool}")
            offsets.extend(values)
        for numbers, offsets in groups.values():
            spread = max(offsets) - min(offsets)
            yield f"  {'/'.join(numbers)} offsets {offsets} mm  spread {spread:.3f} mm"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--fixture", help="read a local history response instead of calling HA")
    args = parser.parse_args()
    if args.fixture:
        with open(args.fixture, encoding="utf-8") as source:
            data = json.load(source)
    else:
        data = history(args.days)
    for line in summarize(data):
        print(line)
