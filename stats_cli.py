"""
stats_cli.py - Command-line statistics view (feature F10, objective O6).

    python stats_cli.py              # print the numbers once
    python stats_cli.py --watch 2    # refresh every 2 seconds (live view)

Shows: total queries, cache-hit ratio, average response time, upstream query
count and the current upstream (PRIMARY or BACKUP).

Where the numbers come from
---------------------------
* logs/queries.csv          -> totals, HIT/MISS/FAIL counts, response times
* logs/forwarder_state.json -> active upstream, upstream query count (including
                               retries and health probes), dropped mismatched replies

Definitions
-----------
* Cache-hit ratio  = HIT / (HIT + MISS + FAIL)   (= hits / lookups, as in proposal 7.2.1)
  REFUSED queries (unsupported types) never reach the cache, so they are
  counted in "total queries" but left out of the ratio and the timings.
* Response time    = from "query received" to "reply sent", read from the log.
"""

import argparse
import os
import sys
import time

import config
from logger import read_log, read_state


def percentile(values: list[float], p: float) -> float:
    """p-th percentile (0-100) with linear interpolation. Used here and by the experiments."""
    if not values:
        return 0.0
    data = sorted(values)
    if len(data) == 1:
        return data[0]
    pos = (len(data) - 1) * p / 100.0
    low = int(pos)
    high = min(low + 1, len(data) - 1)
    return data[low] + (data[high] - data[low]) * (pos - low)


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def compute_stats(rows: list[dict], state: dict | None) -> dict:
    """Turn raw log rows (+ optional state snapshot) into the summary numbers."""
    counts = {config.RESULT_HIT: 0, config.RESULT_MISS: 0,
              config.RESULT_FAIL: 0, config.RESULT_REFUSED: 0}
    times_all, times_hit, times_miss = [], [], []
    upstream_from_log = {}                       # fallback if there is no state file

    for r in rows:
        res = r["result"]
        counts[res] = counts.get(res, 0) + 1
        if res == config.RESULT_REFUSED:
            continue                              # not a cache lookup: skip ratio and timings
        t = r["response_time_ms"]
        times_all.append(t)
        if res == config.RESULT_HIT:
            times_hit.append(t)
        elif res == config.RESULT_MISS:
            times_miss.append(t)
            upstream_from_log[r["upstream"]] = upstream_from_log.get(r["upstream"], 0) + 1

    lookups = counts[config.RESULT_HIT] + counts[config.RESULT_MISS] + counts[config.RESULT_FAIL]

    stats = {
        "total": len(rows),
        "counts": counts,
        "hit_ratio": counts[config.RESULT_HIT] / lookups if lookups else 0.0,
        "avg_ms": _mean(times_all),
        "median_ms": percentile(times_all, 50),
        "p95_ms": percentile(times_all, 95),
        "avg_hit_ms": _mean(times_hit),
        "avg_miss_ms": _mean(times_miss),
        "state": state,
    }

    if state:
        per_upstream = state.get("upstream_queries", {})
        stats["upstream_total"] = sum(per_upstream.values())
        stats["upstream_per"] = per_upstream
        stats["upstream_source"] = "forwarder state"
        stats["active_upstream"] = state.get("active_upstream", "UNKNOWN")
        stats["primary_status"] = state.get("primary_status", "UNKNOWN")
        stats["mismatch_dropped"] = state.get("mismatch_dropped", 0)
        stats["cache"] = state.get("cache")
        stats["state_age_s"] = max(0.0, time.time() - state.get("updated", time.time()))
    else:
        stats["upstream_total"] = sum(upstream_from_log.values())
        stats["upstream_per"] = upstream_from_log
        stats["upstream_source"] = "estimated from log (one per MISS)"
        stats["active_upstream"] = "UNKNOWN (no state file - is the forwarder running?)"
        stats["primary_status"] = "UNKNOWN"
        stats["mismatch_dropped"] = None
        stats["cache"] = None
        stats["state_age_s"] = None
    return stats


def render(s: dict) -> str:
    """Format the summary as text."""
    c = s["counts"]
    per = ", ".join(f"{k} {v}" for k, v in sorted(s["upstream_per"].items())) or "none"
    lines = [
        "=" * 56,
        "  DNS Caching Forwarder - Statistics",
        "=" * 56,
        f"  Active upstream      : {s['active_upstream']}"
        + (f"   (primary is {s['primary_status']})" if s["state_age_s"] is not None else ""),
        f"  Total queries        : {s['total']}",
        f"    HIT / MISS / FAIL  : {c['HIT']} / {c['MISS']} / {c['FAIL']}"
        f"   (REFUSED: {c['REFUSED']})",
        f"  Cache-hit ratio      : {s['hit_ratio'] * 100:.2f} %",
        f"  Avg response time    : {s['avg_ms']:.3f} ms"
        f"   (median {s['median_ms']:.3f}, p95 {s['p95_ms']:.3f})",
        f"    cache hits         : {s['avg_hit_ms']:.3f} ms",
        f"    cache misses       : {s['avg_miss_ms']:.3f} ms",
        f"  Upstream query count : {s['upstream_total']}   ({per})",
        f"    source             : {s['upstream_source']}",
    ]
    if s["mismatch_dropped"] is not None:
        lines.append(f"  Mismatched replies dropped : {s['mismatch_dropped']}")
    if s["cache"]:
        ca = s["cache"]
        lines.append(f"  Cache entries        : {ca.get('size', 0)} / {ca.get('max_entries', 0)}"
                     f"   (evictions {ca.get('evictions', 0)}, expired {ca.get('expired', 0)})")
    if s["state_age_s"] is not None and s["state_age_s"] > config.STATE_STALE_S:
        lines.append(f"  WARNING: state file is {s['state_age_s']:.0f} s old - forwarder stopped?")
    lines.append("=" * 56)
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Show DNS forwarder statistics (F10).")
    parser.add_argument("--log", default=str(config.QUERY_LOG_PATH), help="query log CSV path")
    parser.add_argument("--state", default=str(config.STATE_PATH), help="forwarder state file path")
    parser.add_argument("--watch", type=float, default=0, metavar="SEC",
                        help="refresh every SEC seconds until Ctrl+C")
    args = parser.parse_args()

    try:
        while True:
            text = render(compute_stats(read_log(args.log), read_state(args.state)))
            if args.watch:
                os.system("cls" if os.name == "nt" else "clear")
            print(text)
            if not args.watch:
                return 0
            time.sleep(args.watch)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
