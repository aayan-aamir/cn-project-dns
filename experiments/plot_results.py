"""
experiments/plot_results.py - turns the CSVs from run_experiments.py into the report material.

    python experiments/plot_results.py            # reads results/, writes results/*.png and tables

Graphs (proposal 7.5)
  G1  bar chart  : average response time - Baseline A, Baseline B, cache miss, cache hit
  G2  line chart : response time vs upstream delay (0-200 ms), with and without cache
  G3  line chart : cache-hit ratio vs TTL
  G4  line chart : response time per query during failover (spike and recovery)
Extra graphs
  G5  bar chart  : upstream queries with and without request coalescing (S8)
  G6  line chart : response time vs packet loss (S7)

Tables (printed, and saved as .csv and .md)
  T1  failover time and failed queries, one row per run (S6)
  T2  results for 1, 10 and 50 clients (S5)
  T3  record change / TTL expiry (S4)         T4  packet loss (S7)
  T5  request coalescing (S8)                 T6  cache hit vs miss (S1, objective O1)

Error bars / +- values are the standard deviation over the runs.
"""

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import matplotlib                                   # noqa: E402
matplotlib.use("Agg")                               # draw to files; no window needed
import matplotlib.pyplot as plt                     # noqa: E402

import config                                       # noqa: E402

# Colours: validated categorical palette, slots in fixed order (blue, orange, aqua, yellow)
BLUE, ORANGE, AQUA, YELLOW = "#257de0", "#f47230", "#00b894", "#f2a600"
INK, INK2, GRID, SURFACE = "#191919", "#666666", "#e6e6e6", "#ffffff"

plt.rcParams.update({
    "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
    "axes.edgecolor": "#bdbdbd", "axes.labelcolor": INK2, "xtick.color": INK2, "ytick.color": INK2,
    "text.color": INK, "font.size": 10, "axes.titlesize": 12, "axes.titleweight": "bold",
    "axes.titlelocation": "left", "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8, "axes.axisbelow": True,
    "legend.frameon": False, "figure.dpi": 100,
})


# ----------------------------------------------------------------------
# Loading
# ----------------------------------------------------------------------
class Data:
    def __init__(self, folder: Path):
        self.folder = folder
        self.agg = {}                 # (scenario, condition, metric) -> dict(mean, std, ...)
        self.runs = {}                # (scenario, condition, metric) -> {run: value}
        agg_file, sum_file = folder / "aggregated.csv", folder / "summary_long.csv"
        if not agg_file.exists():
            raise SystemExit(f"{agg_file} not found - run experiments/run_experiments.py first")
        with open(agg_file, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                self.agg[(r["scenario"], r["condition"], r["metric"])] = {
                    k: float(v) for k, v in r.items() if k not in ("scenario", "condition", "metric")}
        with open(sum_file, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                self.runs.setdefault((r["scenario"], r["condition"], r["metric"]), {})[int(r["run"])] = float(r["value"])

    def get(self, scenario, condition, metric, field="mean"):
        row = self.agg.get((scenario, condition, metric))
        return None if row is None else row[field]

    def std(self, scenario, condition, metric):
        return self.get(scenario, condition, metric, "std") or 0.0

    def conditions(self, scenario):
        return sorted({c for (s, c, _m) in self.agg if s == scenario})

    def n_runs(self, scenario):
        counts = [int(r["n_runs"]) for (s, _c, _m), r in self.agg.items() if s == scenario]
        return max(counts) if counts else 0


def save_fig(fig, name, out: Path):
    path = out / name
    fig.savefig(path, dpi=160, bbox_inches="tight")
    plt.close(fig)
    print(f"  saved {path}")


def note(fig, text):
    fig.text(0.01, -0.02, text, fontsize=8, color=INK2, ha="left", va="top")


# ----------------------------------------------------------------------
# Graphs
# ----------------------------------------------------------------------
def g1(d: Data, out: Path):
    parts = [("Baseline A\n(direct to upstream)", d.get("BaselineA", "direct", "avg_ms"), d.std("BaselineA", "direct", "avg_ms"), BLUE),
             ("Baseline B\n(forwarder, no cache)", d.get("BaselineB", "nocache", "avg_ms"), d.std("BaselineB", "nocache", "avg_ms"), ORANGE),
             ("Cache miss\n(S1)", d.get("S1", "cold", "avg_miss_ms"), d.std("S1", "cold", "avg_miss_ms"), AQUA),
             ("Cache hit\n(S1)", d.get("S1", "cold", "avg_hit_ms"), d.std("S1", "cold", "avg_hit_ms"), YELLOW)]
    if any(p[1] is None for p in parts):
        print("  G1 skipped (needs BASE and S1 results)")
        return
    fig, ax = plt.subplots(figsize=(7.5, 4.6))
    xs = range(len(parts))
    ax.bar(xs, [p[1] for p in parts], yerr=[p[2] for p in parts], color=[p[3] for p in parts],
           width=0.55, capsize=4, error_kw={"ecolor": INK2, "elinewidth": 1.2})
    top = max(p[1] for p in parts)
    for x, p in zip(xs, parts):
        ax.text(x, p[1] + p[2] + top * 0.02, f"{p[1]:.2f} ms", ha="center", va="bottom", color=INK, fontsize=10)
    ax.set_xticks(list(xs), [p[0] for p in parts])
    ax.set_ylabel("average response time (ms)")
    ax.set_ylim(0, top * 1.18)
    ax.grid(axis="x", visible=False)
    ratio = d.get("S1", "cold", "speedup_miss_over_hit")
    sub = f"  |  hit is {ratio:.0f}x faster than miss (objective O1: >= 5x)" if ratio else ""
    ax.set_title("G1  Average response time at 50 ms upstream delay")
    note(fig, f"Mean of {d.n_runs('S1')} runs, error bars = standard deviation{sub}")
    save_fig(fig, "G1_response_time_bars.png", out)


def g2(d: Data, out: Path):
    delays = sorted({int(c.split(",")[0].split("=")[1]) for c in d.conditions("S2")})
    if not delays:
        print("  G2 skipped (needs S2 results)")
        return
    fig, ax = plt.subplots(figsize=(7.5, 4.6))
    for label, cache, color in (("without cache", "off", ORANGE), ("with cache", "on", BLUE)):
        ys = [d.get("S2", f"delay={x},cache={cache}", "avg_ms") for x in delays]
        es = [d.std("S2", f"delay={x},cache={cache}", "avg_ms") for x in delays]
        ax.errorbar(delays, ys, yerr=es, color=color, marker="o", markersize=8, linewidth=2,
                    capsize=4, label=label, markeredgecolor=SURFACE, markeredgewidth=1.5)
    ax.set_xlabel("upstream delay (ms)")
    ax.set_ylabel("average response time (ms)")
    ax.set_xticks(delays)
    ax.set_ylim(bottom=0)
    ax.legend(loc="upper left")
    ax.set_title("G2  Response time vs upstream delay")
    note(fig, f"Mean of {d.n_runs('S2')} runs, error bars = standard deviation. "
              "Cached line includes the first-touch misses of each run.")
    save_fig(fig, "G2_response_vs_delay.png", out)


def g3(d: Data, out: Path):
    ttls = sorted(int(c.split("=")[1]) for c in d.conditions("S3"))
    if not ttls:
        print("  G3 skipped (needs S3 results)")
        return
    ys = [100 * d.get("S3", f"ttl={t}", "hit_ratio") for t in ttls]
    es = [100 * d.std("S3", f"ttl={t}", "hit_ratio") for t in ttls]
    fig, ax = plt.subplots(figsize=(7.5, 4.6))
    ax.errorbar(ttls, ys, yerr=es, color=BLUE, marker="o", markersize=8, linewidth=2, capsize=4,
                markeredgecolor=SURFACE, markeredgewidth=1.5)
    for t, y in zip(ttls, ys):
        ax.annotate(f"{y:.1f} %", (t, y), textcoords="offset points", xytext=(0, 10), ha="center",
                    fontsize=9, color=INK)
    ax.set_xscale("log")
    ax.set_xticks(ttls, [str(t) for t in ttls])
    ax.minorticks_off()
    ax.set_xlabel("TTL (seconds)")
    ax.set_ylabel("cache-hit ratio (%)")
    lo = min(ys) - max(es + [1]) - 5
    ax.set_ylim(max(0, lo), 100.5)
    ax.set_title("G3  Cache-hit ratio vs TTL")
    note(fig, f"Mean of {d.n_runs('S3')} runs, error bars = standard deviation")
    save_fig(fig, "G3_hit_ratio_vs_ttl.png", out)


def g4(d: Data, out: Path):
    runs = d.runs.get(("S6", "failover", "failover_time_s"), {})
    if not runs:
        print("  G4 skipped (needs S6 results)")
        return
    ordered = sorted(runs, key=lambda r: runs[r])
    run = ordered[len(ordered) // 2]                       # the median run
    pts_ok, pts_bad = [], []
    with open(d.folder / "raw_queries.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["scenario"] == "S6" and int(r["run"]) == run:
                (pts_ok if r["status"] == "OK" else pts_bad).append((float(r["t_rel_s"]), float(r["latency_ms"])))
    marks = [("primary stopped", "t_stop_rel_s"), ("first answer\nfrom backup", "t_first_backup_rel_s"),
             ("primary\nrestarted", "t_restart_rel_s"), ("switched back\nto primary", "t_switchback_rel_s")]
    fig, ax = plt.subplots(figsize=(9, 4.8))
    ax.scatter(*zip(*pts_ok), s=18, color=BLUE, label="answered", zorder=3)
    if pts_bad:
        ax.scatter(*zip(*pts_bad), s=40, marker="x", color=ORANGE, label="failed (timeout / SERVFAIL)", zorder=4)
    ax.set_yscale("log")
    ymax = max(y for _x, y in pts_ok + pts_bad) * 3
    ax.set_ylim(5, ymax)
    for i, (label, metric) in enumerate(marks):
        t = d.runs.get(("S6", "failover", metric), {}).get(run)
        if t is None:
            continue
        ax.axvline(t, color=INK2, linestyle="--", linewidth=1)
        ax.text(t - 0.05, ymax * 0.85, label.replace("\n", " "), rotation=90, fontsize=8,
                color=INK2, va="top", ha="right")          # vertical text: labels never overlap
    ax.set_xlabel("time since the experiment started (s)")
    ax.set_ylabel("response time per query (ms, log scale)")
    ax.legend(loc="lower right")
    fo = runs[run]
    ax.set_title("G4  Response time per query during failover and recovery")
    note(fig, f"Run {run} (the median run of {len(runs)}): failover time {fo:.2f} s. "
              "Primary delay 20 ms, backup delay 60 ms, cache off, 3 clients.")
    save_fig(fig, "G4_failover_timeline.png", out)


def g5(d: Data, out: Path):
    on, off = d.get("S8", "coalesce=on", "upstream_queries"), d.get("S8", "coalesce=off", "upstream_queries")
    total = d.get("S8", "coalesce=on", "client_queries")
    if on is None or off is None:
        print("  G5 skipped (needs S8 results)")
        return
    fig, ax = plt.subplots(figsize=(6.5, 4.4))
    bars = [("Client queries", total, 0, INK2), ("Coalescing OFF", off, d.std("S8", "coalesce=off", "upstream_queries"), ORANGE),
            ("Coalescing ON", on, d.std("S8", "coalesce=on", "upstream_queries"), BLUE)]
    ax.bar(range(3), [b[1] for b in bars], yerr=[b[2] for b in bars], color=[b[3] for b in bars],
           width=0.5, capsize=4, error_kw={"ecolor": INK2})
    for i, b in enumerate(bars):
        ax.text(i, b[1] + b[2] + total * 0.02, f"{b[1]:.0f}", ha="center", color=INK)
    ax.set_xticks(range(3), [b[0] for b in bars])
    ax.set_ylabel("queries")
    ax.set_ylim(0, total * 1.15)
    ax.grid(axis="x", visible=False)
    ax.set_title("G5  Upstream queries: 50 clients asking for the same new name")
    note(fig, f"Mean of {d.n_runs('S8')} runs (extra experiment S8). Without coalescing every client triggers its own upstream query.")
    save_fig(fig, "G5_coalescing.png", out)


def g6(d: Data, out: Path):
    conds = d.conditions("S7")
    if not conds:
        print("  G6 skipped (needs S7 results)")
        return
    losses = sorted(int(c.split("=")[1].rstrip("%")) for c in conds)
    fig, ax = plt.subplots(figsize=(7.5, 4.6))
    for label, metric, color in (("95th percentile", "p95_ms", ORANGE), ("average", "avg_ms", BLUE)):
        ys = [d.get("S7", f"loss={x}%", metric) for x in losses]
        es = [d.std("S7", f"loss={x}%", metric) for x in losses]
        ax.errorbar(losses, ys, yerr=es, color=color, marker="o", markersize=8, linewidth=2, capsize=4,
                    label=label, markeredgecolor=SURFACE, markeredgewidth=1.5)
    ax.set_xticks(losses, [f"{x} %" for x in losses])
    ax.set_xlabel("packet loss at the primary upstream")
    ax.set_ylabel("response time (ms)")
    ax.set_ylim(bottom=0)
    ax.legend(loc="upper left")
    ax.set_title("G6  Response time vs packet loss")
    note(fig, f"Mean of {d.n_runs('S7')} runs, error bars = standard deviation (extra graph for S7). Cache off.")
    save_fig(fig, "G6_response_vs_loss.png", out)


# ----------------------------------------------------------------------
# Tables
# ----------------------------------------------------------------------
def f(x, digits=2):
    return "-" if x is None else f"{x:.{digits}f}"


def pm(d, sc, cond, metric, digits=2):
    m = d.get(sc, cond, metric)
    return "-" if m is None else f"{m:.{digits}f} +- {d.std(sc, cond, metric):.{digits}f}"


def export_table(out: Path, key: str, title: str, headers: list, rows: list):
    """Print a table and save it as results/<key>.csv and results/<key>.md."""
    widths = [max(len(str(h)), *(len(str(r[i])) for r in rows)) for i, h in enumerate(headers)]
    line = "  ".join(str(h).ljust(w) for h, w in zip(headers, widths))
    print(f"\n{title}\n{line}\n{'-' * len(line)}")
    for r in rows:
        print("  ".join(str(c).ljust(w) for c, w in zip(r, widths)))
    with open(out / f"{key}.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(rows)
    with open(out / f"{key}.md", "w", encoding="utf-8") as fh:
        fh.write(f"**{title}**\n\n| " + " | ".join(map(str, headers)) + " |\n|" + "---|" * len(headers) + "\n")
        for r in rows:
            fh.write("| " + " | ".join(map(str, r)) + " |\n")


def t1(d: Data, out: Path):
    fo = d.runs.get(("S6", "failover", "failover_time_s"))
    if not fo:
        print("  T1 skipped (needs S6 results)")
        return
    g = lambda m: d.runs.get(("S6", "failover", m), {})
    rows = []
    for run in sorted(fo):
        rows.append([run, f(fo.get(run)), f(g("time_to_mark_down_s").get(run)),
                     f(g("failed_queries").get(run), 0), f(g("recovery_time_s").get(run)),
                     "PASS" if fo.get(run, 99) <= 3 else "FAIL"])
    rows.append(["mean", pm(d, "S6", "failover", "failover_time_s"), pm(d, "S6", "failover", "time_to_mark_down_s"),
                 pm(d, "S6", "failover", "failed_queries", 1), pm(d, "S6", "failover", "recovery_time_s"), ""])
    export_table(out, "T1_failover", "T1  Failover time and failed queries (S6; objective O5: failover <= 3 s)",
                 ["run", "failover time (s)", "time until primary marked DOWN (s)", "failed queries (SERVFAIL/timeout)",
                  "recovery time (s)", "O5 (<= 3 s)"], rows)


def t2(d: Data, out: Path):
    conds = sorted(d.conditions("S5"), key=lambda c: int(c.split("=")[1]))
    if not conds:
        print("  T2 skipped (needs S5 results)")
        return
    rows = []
    for c in conds:
        rows.append([c.split("=")[1], f(d.get("S5", c, "queries"), 0), pm(d, "S5", c, "avg_ms"),
                     f(d.get("S5", c, "median_ms")), f(d.get("S5", c, "p95_ms")),
                     f(d.get("S5", c, "throughput_qps"), 0), f(d.get("S5", c, "wrong_answers"), 0),
                     f(d.get("S5", c, "timeouts"), 0), f(100 * d.get("S5", c, "hit_ratio"), 1),
                     f(d.get("S5", c, "upstream_queries"), 1)])
    export_table(out, "T2_clients", "T2  Results for 1, 10 and 50 simultaneous clients (S5; objective O3: 0 wrong answers)",
                 ["clients", "queries", "avg ms", "median ms", "p95 ms", "queries/s", "wrong answers",
                  "timeouts", "hit ratio %", "upstream queries"], rows)


def t3(d: Data, out: Path):
    runs = d.runs.get(("S4", "record_change", "expiry_lag_s"))
    if not runs:
        print("  T3 skipped (needs S4 results)")
        return
    g = lambda m: d.runs.get(("S4", "record_change", m), {})
    rows = [[r, f(g("ttl_first_reply").get(r), 0), f(g("ttl_second_reply").get(r), 0),
             "yes" if g("old_served_while_cached").get(r) else "no", f(runs.get(r), 3),
             f(g("stale_after_expiry").get(r), 0), "PASS" if g("o4_pass").get(r) else "FAIL"] for r in sorted(runs)]
    export_table(out, "T3_record_change", "T3  Record change and TTL expiry (S4; objective O4: new IP within 1 s of TTL end)",
                 ["run", "TTL in 1st reply", "TTL in 2nd reply (cached)", "old IP served from cache",
                  "new IP appeared (s after expiry)", "stale answers after expiry", "O4"], rows)


def t4(d: Data, out: Path):
    conds = sorted(d.conditions("S7"), key=lambda c: int(c.split("=")[1].rstrip("%")))
    if not conds:
        print("  T4 skipped (needs S7 results)")
        return
    rows = [[c.split("=")[1], pm(d, "S7", c, "avg_ms"), f(d.get("S7", c, "p95_ms")),
             f(d.get("S7", c, "packets_per_query"), 2), f(d.get("S7", c, "timeouts"), 1),
             f(d.get("S7", c, "failovers"), 1), f(100 * d.get("S7", c, "answered_by_backup"), 1),
             f(d.get("S7", c, "servfail"), 1)] for c in conds]
    export_table(out, "T4_packet_loss", "T4  Packet loss at the primary (S7)",
                 ["loss", "avg ms", "p95 ms", "upstream packets / query", "timeouts", "failovers",
                  "answered by backup %", "SERVFAIL"], rows)


def t5(d: Data, out: Path):
    rows = []
    for c in ("coalesce=on", "coalesce=off"):
        if d.get("S8", c, "upstream_queries") is None:
            print("  T5 skipped (needs S8 results)")
            return
        rows.append([c.split("=")[1], f(d.get("S8", c, "client_queries"), 0), pm(d, "S8", c, "upstream_queries", 1),
                     f(d.get("S8", c, "coalesced"), 1), f(d.get("S8", c, "avg_ms")), f(d.get("S8", c, "p95_ms")),
                     f(d.get("S8", c, "wrong_answers"), 0)])
    export_table(out, "T5_coalescing", "T5  Request coalescing, 50 clients asking for the same new name (S8, extra)",
                 ["coalescing", "client queries", "upstream queries", "waited on another thread", "avg ms",
                  "p95 ms", "wrong answers"], rows)


def t6(d: Data, out: Path):
    if d.get("S1", "cold", "avg_hit_ms") is None:
        print("  T6 skipped (needs S1 results)")
        return
    rows = []
    for c in ("cold", "warm"):
        rows.append([c, pm(d, "S1", c, "avg_ms", 3), f(d.get("S1", c, "median_ms"), 3), f(d.get("S1", c, "p95_ms")),
                     f(100 * d.get("S1", c, "hit_ratio"), 1), f(d.get("S1", c, "avg_hit_ms"), 3),
                     f(d.get("S1", c, "avg_miss_ms"), 2), f(d.get("S1", "cold", "speedup_miss_over_hit"), 0) if c == "cold" else "-"])
    export_table(out, "T6_cold_vs_warm", "T6  Cold vs warm cache (S1, 50 ms upstream delay; objective O1: miss/hit >= 5)",
                 ["cache", "avg ms", "median ms", "p95 ms", "hit ratio %", "avg hit ms", "avg miss ms", "miss/hit"], rows)


def main() -> int:
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else config.RESULTS_DIR
    d = Data(folder)
    print(f"Reading {folder} ...")
    for fn in (g1, g2, g3, g4, g5, g6):
        fn(d, folder)
    for fn in (t6, t1, t2, t3, t4, t5):
        fn(d, folder)
    print("\nDone. Open the .png files in", folder)
    return 0


if __name__ == "__main__":
    sys.exit(main())
