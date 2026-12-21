"""
experiments/run_experiments.py - automated benchmark suite (proposal section 7).

    python experiments/run_experiments.py                # FULL profile: 5 runs per scenario
    python experiments/run_experiments.py --quick        # fast smoke run (2 runs, fewer queries)
    python experiments/run_experiments.py --only S1 S4   # run selected scenarios only

Scenarios (proposal 7.1 / 7.2)                                     key
  Baseline A  clients query the upstream directly (no forwarder)   BASE
  Baseline B  forwarder with the cache switched OFF                BASE
  S1  normal operation, 1000 queries, cold vs warm cache           S1
  S2  upstream delay 0 / 50 / 100 / 200 ms, with and without cache S2
  S3  TTL 5 / 30 / 60 / 300 s                                      S3
  S4  record change: no stale answer after the TTL ends            S4
  S5  load: 1, 10 and 50 simultaneous clients                      S5
  S6  failover and recovery (primary stopped, later restarted)     S6
  S7  packet loss 10 % and 30 % at the primary                     S7
  S8  EXTRA: request coalescing on/off with 50 clients             S8

Every response time is measured by the CLIENT with time.perf_counter().
Everything runs on localhost; delay and loss are simulated inside the test servers.
Each run builds a brand-new environment (servers + forwarder), so runs are independent.

Output (folder results/):
  raw_queries.csv      one line per query (every sample)
  summary_long.csv     one line per (scenario, condition, run, metric)
  aggregated.csv       over the runs: mean, std, median, p95, min, max
  forwarder_logs/      the forwarder's own CSV log of selected runs (F9 evidence)
"""

import argparse
import csv
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common                                                     # noqa: E402
from common import Env, ZONE, ask, lat_stats, wait_until, workload  # noqa: E402

import config                                                     # noqa: E402
from stats_cli import percentile                                  # noqa: E402

# ----------------------------------------------------------------------
# Profiles: "full" follows the proposal; "quick" is only for a fast check
# ----------------------------------------------------------------------
PROFILES = {
    "full": dict(runs=5, n=1000, n_nocache=100, s3_duration=60.0, s4_ttl=5, s5_total=1000,
                 s6_before=5.0, s6_outage=15.0, s6_after=3.0, s7_n=100, s8_rounds=10),
    "quick": dict(runs=2, n=200, n_nocache=30, s3_duration=12.0, s4_ttl=3, s5_total=200,
                  s6_before=3.0, s6_outage=6.0, s6_after=2.0, s7_n=30, s8_rounds=5),
}
DELAY = 50.0                       # default upstream delay (ms) - the condition of objective O1
DELAYS = [0, 50, 100, 200]         # S2
TTLS = [5, 30, 60, 300]            # S3
CLIENTS = [1, 10, 50]              # S5
LOSSES = [0.0, 0.10, 0.30]         # S7 (0 % is the reference)


# ----------------------------------------------------------------------
# Result storage
# ----------------------------------------------------------------------
class Results:
    RAW_COLS = ["scenario", "condition", "run", "client", "index", "t_rel_s", "name", "qtype",
                "latency_ms", "status", "fwd_result", "fwd_upstream"]

    def __init__(self, outdir: Path):
        self.outdir = outdir
        self.raw: list[list] = []
        self.summary: list[tuple] = []
        self._lock = threading.Lock()

    def add_raw(self, scenario, condition, run, client, index, t_rel, name, qtype, ms, status,
                fwd_result="", fwd_upstream=""):
        row = [scenario, condition, run, client, index, f"{t_rel:.4f}", name, qtype, f"{ms:.4f}",
               status, fwd_result, fwd_upstream]
        with self._lock:
            self.raw.append(row)

    def add(self, scenario, condition, run, metric, value):
        if value is None:
            return
        with self._lock:
            self.summary.append((scenario, condition, run, metric, float(value)))

    def load_existing(self, replace: set) -> None:
        """Keep results of earlier invocations, except for scenarios that are being re-run now."""
        try:
            with open(self.outdir / "raw_queries.csv", newline="", encoding="utf-8") as f:
                self.raw = [r for r in list(csv.reader(f))[1:] if r and r[0] not in replace]
            with open(self.outdir / "summary_long.csv", newline="", encoding="utf-8") as f:
                self.summary = [(r[0], r[1], int(r[2]), r[3], float(r[4]))
                                for r in list(csv.reader(f))[1:] if r and r[0] not in replace]
        except (OSError, ValueError, IndexError):
            pass

    def save(self) -> None:
        self.outdir.mkdir(parents=True, exist_ok=True)
        with open(self.outdir / "raw_queries.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(self.RAW_COLS)
            w.writerows(self.raw)
        with open(self.outdir / "summary_long.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["scenario", "condition", "run", "metric", "value"])
            w.writerows(self.summary)
        self._save_aggregated()

    def _save_aggregated(self) -> None:
        groups: dict[tuple, list[float]] = {}
        for sc, cond, _run, metric, value in self.summary:
            groups.setdefault((sc, cond, metric), []).append(value)
        pooled: dict[tuple, list[float]] = {}
        runs_seen: dict[tuple, set] = {}
        for row in self.raw:                       # pooled latency of all successful samples
            if row[9] == "OK":
                pooled.setdefault((row[0], row[1], "latency_ms_pooled"), []).append(float(row[8]))
                runs_seen.setdefault((row[0], row[1], "latency_ms_pooled"), set()).add(row[2])
        with open(self.outdir / "aggregated.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["scenario", "condition", "metric", "n_runs", "mean", "std", "median",
                        "p95", "min", "max"])
            for key in sorted(groups):
                v = groups[key]
                w.writerow([*key, len(v), *self._agg(v)])
            for key in sorted(pooled):
                v = pooled[key]
                w.writerow([*key, len(runs_seen[key]), *self._agg(v)])

    @staticmethod
    def _agg(v):
        std = statistics.stdev(v) if len(v) > 1 else 0.0
        return [f"{statistics.fmean(v):.4f}", f"{std:.4f}", f"{percentile(v, 50):.4f}",
                f"{percentile(v, 95):.4f}", f"{min(v):.4f}", f"{max(v):.4f}"]


# ----------------------------------------------------------------------
# Client helpers
# ----------------------------------------------------------------------
def say(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def hit_ratio(events: list[tuple]) -> float:
    """HIT / (HIT + MISS + FAIL) from forwarder events (REFUSED is not a cache lookup)."""
    lookups = [e for e in events if e[4] != config.RESULT_REFUSED]
    return sum(e[4] == config.RESULT_HIT for e in lookups) / len(lookups) if lookups else 0.0


def sequential(env, items, port, interval=0.0, timeout=5.0):
    """
    One client sends `items` one after another (optionally paced). Returns a list of dicts
    {i, t, name, qtype, ms, status, result, upstream}; result/upstream come from the
    forwarder's own record of that query (the forwarder logs BEFORE it replies, so for a
    single sequential client event i belongs to query i).
    """
    if env.fwd:
        env.fwd.pop_events()
    t0 = time.perf_counter()
    out = []
    for i, (name, qtype) in enumerate(items):
        if interval:
            wait = t0 + i * interval - time.perf_counter()
            if wait > 0:
                time.sleep(wait)
        ts = time.perf_counter()
        status, ms, _ = ask(name, qtype, port, timeout)
        out.append({"i": i, "t": ts - t0, "name": name, "qtype": qtype, "ms": ms,
                    "status": status, "result": "", "upstream": ""})
    if env.fwd:
        events = env.fwd.pop_events()
        if len(events) == len(out):
            for row, ev in zip(out, events):
                row["result"], row["upstream"] = ev[4], ev[5]
    return out


def store_raw(res, scenario, cond, run, rows, client=0):
    for r in rows:
        res.add_raw(scenario, cond, run, client, r["i"], r["t"], r["name"], r["qtype"], r["ms"],
                    r["status"], r["result"], r["upstream"])


def concurrent(n_clients, items_for, port, stop=None, pace=0.0, timeout=5.0):
    """
    Start n_clients threads at the same instant (barrier). Each client works through its
    own list `items_for(client_index)`; if `stop` (an Event) is given, they loop until it is set.
    Returns (per_client_rows, wall_seconds). Each row: (t_rel, ms, status, name, qtype).
    """
    barrier = threading.Barrier(n_clients + 1)
    rows = [[] for _ in range(n_clients)]
    start = [0.0]

    def worker(ci):
        items = items_for(ci)
        barrier.wait()
        k = 0
        while True:
            if stop is not None:
                if stop.is_set():
                    break
            elif k >= len(items):
                break
            name, qtype = items[k % len(items)]
            ts = time.perf_counter()
            status, ms, _ = ask(name, qtype, port, timeout)
            rows[ci].append((ts - start[0], ms, status, name, qtype))
            k += 1
            if pace:
                time.sleep(pace)

    threads = [threading.Thread(target=worker, args=(ci,), daemon=True) for ci in range(n_clients)]
    for t in threads:
        t.start()
    start[0] = time.perf_counter()
    barrier.wait()
    for t in threads:
        t.join()
    return rows, time.perf_counter() - start[0]


def run_parallel(tasks, parallel: bool):
    """Run tasks (callables taking a port offset). Parallel tasks get separate port sets."""
    if parallel and len(tasks) > 1:
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futures = [pool.submit(t, 10 * (i + 1)) for i, t in enumerate(tasks)]
            for f in futures:
                f.result()
    else:
        for t in tasks:
            t(0)


def latency_metrics(res, sc, cond, run, rows):
    ok = [r["ms"] for r in rows if r["status"] == "OK"]
    s = lat_stats(ok)
    res.add(sc, cond, run, "avg_ms", s["avg"])
    res.add(sc, cond, run, "median_ms", s["median"])
    res.add(sc, cond, run, "p95_ms", s["p95"])
    res.add(sc, cond, run, "wrong_or_failed", sum(r["status"] != "OK" for r in rows))


def sent_total(env) -> int:
    return sum(env.fwd.manager.snapshot()["sent"].values())


# ----------------------------------------------------------------------
# Scenarios
# ----------------------------------------------------------------------
def run_baselines(P, res, parallel):
    """Baseline A: no forwarder.  Baseline B: forwarder with the cache OFF."""
    for run in range(1, P["runs"] + 1):
        items = workload(P["n_nocache"], seed=100 + run)
        with Env(delay_ms=DELAY, with_forwarder=False) as env:
            rows = sequential(env, items, env.ports["primary"])
        store_raw(res, "BaselineA", "direct", run, rows)
        latency_metrics(res, "BaselineA", "direct", run, rows)

        with Env(delay_ms=DELAY, cache=False) as env:
            rows = sequential(env, items, env.ports["fwd"])
        store_raw(res, "BaselineB", "nocache", run, rows)
        latency_metrics(res, "BaselineB", "nocache", run, rows)
        say(f"Baselines run {run}/{P['runs']} done")


def run_s1(P, res, parallel):
    """S1: 1000 queries, cold cache then the same queries again with a warm cache."""
    logdir = res.outdir / "forwarder_logs"
    for run in range(1, P["runs"] + 1):
        items = workload(P["n"], seed=200 + run)
        with Env(delay_ms=DELAY, ttl=30, log_path=logdir / f"S1_run{run}.csv") as env:
            port = env.ports["fwd"]
            cold = sequential(env, items, port)
            up_cold = sent_total(env)
            warm = sequential(env, items, port)
        for cond, rows in (("cold", cold), ("warm", warm)):
            store_raw(res, "S1", cond, run, rows)
            latency_metrics(res, "S1", cond, run, rows)
            hits = [r for r in rows if r["result"] == config.RESULT_HIT]
            miss = [r for r in rows if r["result"] == config.RESULT_MISS]
            lookups = [r for r in rows if r["result"] in ("HIT", "MISS", "FAIL")]
            res.add("S1", cond, run, "hit_ratio", len(hits) / len(lookups) if lookups else 0)
            if hits:
                res.add("S1", cond, run, "avg_hit_ms", lat_stats([r["ms"] for r in hits])["avg"])
            if miss:
                res.add("S1", cond, run, "avg_miss_ms", lat_stats([r["ms"] for r in miss])["avg"])
        res.add("S1", "cold", run, "upstream_queries", up_cold)
        h = lat_stats([r["ms"] for r in cold if r["result"] == "HIT"])["avg"]
        m = lat_stats([r["ms"] for r in cold if r["result"] == "MISS"])["avg"]
        if h > 0 and m > 0:
            res.add("S1", "cold", run, "speedup_miss_over_hit", m / h)
        say(f"S1 run {run}/{P['runs']}: hit {h:.2f} ms vs miss {m:.2f} ms")


def run_s2(P, res, parallel):
    """S2: delay 0/50/100/200 ms, with and without the cache."""
    def make_task(delay, cache_on):
        def task(offset):
            cond = f"delay={delay},cache={'on' if cache_on else 'off'}"
            n = P["n"] if cache_on else P["n_nocache"]
            for run in range(1, P["runs"] + 1):
                items = workload(n, seed=300 + run)
                with Env(offset=offset, delay_ms=delay, cache=cache_on) as env:
                    rows = sequential(env, items, env.ports["fwd"])
                    ups = sent_total(env)
                    ev_hit = sum(r["result"] == "HIT" for r in rows) / max(1, len(rows))
                store_raw(res, "S2", cond, run, rows)
                latency_metrics(res, "S2", cond, run, rows)
                res.add("S2", cond, run, "hit_ratio", ev_hit)
                res.add("S2", cond, run, "upstream_queries", ups)
            say(f"S2 {cond} done")
        return task
    run_parallel([make_task(d, c) for d in DELAYS for c in (True, False)], parallel)


def run_s3(P, res, parallel):
    """S3: TTL 5/30/60/300 s. The same 1000-query workload is spread over `s3_duration` seconds."""
    def make_task(ttl):
        def task(offset):
            cond = f"ttl={ttl}"
            interval = P["s3_duration"] / P["n"]
            for run in range(1, P["runs"] + 1):
                items = workload(P["n"], seed=400 + run)
                with Env(offset=offset, delay_ms=DELAY, ttl=ttl) as env:
                    rows = sequential(env, items, env.ports["fwd"], interval=interval)
                    ups = sent_total(env)
                store_raw(res, "S3", cond, run, rows)
                latency_metrics(res, "S3", cond, run, rows)
                lookups = [r for r in rows if r["result"] in ("HIT", "MISS", "FAIL")]
                res.add("S3", cond, run, "hit_ratio",
                        sum(r["result"] == "HIT" for r in lookups) / max(1, len(lookups)))
                res.add("S3", cond, run, "upstream_queries", ups)
            say(f"S3 {cond} done")
        return task
    run_parallel([make_task(t) for t in TTLS], parallel)


def run_s4(P, res, parallel):
    """S4: change a record, query before and after the TTL ends (objective O4)."""
    ttl = P["s4_ttl"]
    name = "test3.lab"
    old = ZONE[name]["A"]
    for run in range(1, P["runs"] + 1):
        new = f"10.99.{run}.3"
        with Env(delay_ms=0, ttl=ttl, log_path=res.outdir / "forwarder_logs" / f"S4_run{run}.csv") as env:
            port = env.ports["fwd"]
            st1, _, r1 = ask(name, "A", port, expect=old)               # MISS -> cached
            t1 = time.perf_counter()
            ttl_first = r1.rr[0].ttl if r1 and r1.rr else -1
            env.primary.set_record(name, new)                           # change it upstream
            env.backup.set_record(name, new)
            st2, _, r2 = ask(name, "A", port, expect=old)               # still old: served from cache
            ttl_second = r2.rr[0].ttl if r2 and r2.rr else -1
            expiry = t1 + ttl
            stale, first_new = 0, None
            while time.perf_counter() < expiry + 6:
                now = time.perf_counter()
                if now < expiry - 0.5:                                  # nothing to see before TTL end
                    time.sleep(min(0.25, expiry - 0.5 - now))
                    continue
                ts = time.perf_counter()
                st, _, r = ask(name, "A", port, expect=new)
                if st == "OK":
                    first_new = time.perf_counter()
                    break
                if ts > expiry and r is not None and r.rr and str(r.rr[0].rdata) == old:
                    stale += 1                                          # old IP AFTER the TTL ended
                time.sleep(0.05)
        lag = (first_new - expiry) if first_new else None
        res.add("S4", "record_change", run, "expiry_lag_s", lag)
        res.add("S4", "record_change", run, "stale_after_expiry", stale)
        res.add("S4", "record_change", run, "old_served_while_cached", 1.0 if st2 == "OK" else 0.0)
        res.add("S4", "record_change", run, "ttl_first_reply", ttl_first)
        res.add("S4", "record_change", run, "ttl_second_reply", ttl_second)
        res.add("S4", "record_change", run, "o4_pass",
                1.0 if (lag is not None and lag <= 1.0 and stale == 0) else 0.0)
        say(f"S4 run {run}/{P['runs']}: TTL {ttl_first}->{ttl_second} s, new IP {lag if lag is None else round(lag, 3)} s "
            f"after expiry, stale answers after expiry: {stale}")


def run_s5(P, res, parallel):
    """S5: 1, 10, 50 simultaneous clients. Every answer is checked against the zone file."""
    for n_clients in CLIENTS:
        cond = f"clients={n_clients}"
        per = max(1, P["s5_total"] // n_clients)
        for run in range(1, P["runs"] + 1):
            with Env(delay_ms=DELAY) as env:
                rows, wall = concurrent(n_clients, lambda ci: workload(per, seed=500 + 97 * run + ci),
                                        env.ports["fwd"])
                events = env.fwd.pop_events()
                ups = sent_total(env)
                coalesced = env.fwd.coalesced
            flat = [r for c in rows for r in c]
            ok = [r[1] for r in flat if r[2] == "OK"]
            s = lat_stats(ok)
            for metric, value in (("avg_ms", s["avg"]), ("median_ms", s["median"]), ("p95_ms", s["p95"]),
                                  ("queries", len(flat)), ("throughput_qps", len(flat) / wall),
                                  ("wrong_answers", sum(r[2] == "WRONG" for r in flat)),
                                  ("timeouts", sum(r[2] == "TIMEOUT" for r in flat)),
                                  ("other_failures", sum(r[2] not in ("OK", "WRONG", "TIMEOUT") for r in flat)),
                                  ("hit_ratio", hit_ratio(events)), ("upstream_queries", ups),
                                  ("coalesced", coalesced)):
                res.add("S5", cond, run, metric, value)
            for ci, crow in enumerate(rows):               # raw samples (client index kept)
                if run == 1:
                    for k, (t, ms, st, nm, qt) in enumerate(crow):
                        res.add_raw("S5", cond, run, ci, k, t, nm, qt, ms, st)
        say(f"S5 {cond} done")


def run_s6(P, res, parallel):
    """S6: stop the primary while clients are sending, restart it later (objective O5)."""
    probe = config.HEALTH_PROBE_INTERVAL_S
    for run in range(1, P["runs"] + 1):
        with Env(delay_ms=20, backup_delay_ms=60, cache=False, probe_interval=probe,
                 log_path=res.outdir / "forwarder_logs" / f"S6_run{run}.csv") as env:
            stop = threading.Event()
            holder = {}

            def clients():
                holder["rows"], holder["wall"] = concurrent(
                    3, lambda ci: workload(50, seed=600 + ci), env.ports["fwd"], stop=stop, pace=0.1)
            ct = threading.Thread(target=clients, daemon=True)
            t_zero = time.perf_counter()
            ct.start()
            time.sleep(P["s6_before"])
            env.primary.stop()
            t_stop = time.perf_counter()
            time.sleep(P["s6_outage"])
            env.primary.start()
            t_restart = time.perf_counter()
            wait_until(lambda: not env.fwd.manager.primary_down(), timeout=probe + 8)
            time.sleep(P["s6_after"])
            stop.set()
            ct.join()
            events = env.fwd.pop_events()
            mevents = list(env.fwd.manager.events)

        t_down = next((t for t, k in mevents if k == "PRIMARY_DOWN" and t >= t_stop), None)
        t_up = next((t for t, k in mevents if k == "PRIMARY_UP" and t >= t_restart), None)
        first_backup = min((e[0] for e in events if e[5] == "BACKUP" and e[0] >= t_stop), default=None)
        window_end = t_up if t_up else time.perf_counter()
        rows = holder["rows"]
        # client t_rel is measured from the clients' own start, which is ~ t_zero
        failed = 0
        for ci, crow in enumerate(rows):
            for k, (t, ms, st, nm, qt) in enumerate(crow):
                res.add_raw("S6", "failover", run, ci, k, t, nm, qt, ms, st)
                abs_t = t_zero + t
                if st != "OK" and t_stop <= abs_t <= window_end:
                    failed += 1
        res.add("S6", "failover", run, "failover_time_s", (first_backup - t_stop) if first_backup else None)
        res.add("S6", "failover", run, "time_to_mark_down_s", (t_down - t_stop) if t_down else None)
        res.add("S6", "failover", run, "failed_queries", failed)
        res.add("S6", "failover", run, "recovery_time_s", (t_up - t_restart) if t_up else None)
        res.add("S6", "failover", run, "max_latency_ms",
                max((r[1] for c in rows for r in c if r[2] == "OK"), default=0))
        for metric, t in (("t_stop_rel_s", t_stop), ("t_restart_rel_s", t_restart),
                          ("t_down_rel_s", t_down), ("t_switchback_rel_s", t_up),
                          ("t_first_backup_rel_s", first_backup)):
            res.add("S6", "failover", run, metric, (t - t_zero) if t else None)
        fo = (first_backup - t_stop) if first_backup else float("nan")
        rec = (t_up - t_restart) if t_up else float("nan")
        say(f"S6 run {run}/{P['runs']}: failover {fo:.2f} s, failed queries {failed}, recovery {rec:.2f} s")


def run_s7(P, res, parallel):
    """S7: packet loss at the primary (10 % and 30 %) - retries and failover."""
    def make_task(loss):
        def task(offset):
            cond = f"loss={int(loss * 100)}%"
            for run in range(1, P["runs"] + 1):
                items = workload(P["s7_n"], seed=700 + run)
                with Env(offset=offset, delay_ms=20, primary_loss=loss, cache=False) as env:
                    rows = sequential(env, items, env.ports["fwd"], timeout=10.0)
                    snap = env.fwd.manager.snapshot()
                store_raw(res, "S7", cond, run, rows)
                latency_metrics(res, "S7", cond, run, rows)
                n = len(rows)
                res.add("S7", cond, run, "packets_per_query", sum(snap["sent"].values()) / n)
                res.add("S7", cond, run, "timeouts", snap["timeouts"])
                res.add("S7", cond, run, "failovers", snap["failovers"])
                res.add("S7", cond, run, "answered_by_backup",
                        sum(r["upstream"] == "BACKUP" for r in rows) / n)
                res.add("S7", cond, run, "servfail", sum(r["status"] == "SERVFAIL" for r in rows))
            say(f"S7 {cond} done")
        return task
    run_parallel([make_task(l) for l in LOSSES], parallel)


def run_s8(P, res, parallel):
    """S8 (extra): 50 clients ask the SAME uncached name at once - coalescing on vs off."""
    for coalesce in (True, False):
        cond = f"coalesce={'on' if coalesce else 'off'}"
        for run in range(1, P["runs"] + 1):
            lat, wrong, fails = [], 0, 0
            with Env(delay_ms=DELAY, coalesce=coalesce) as env:
                for rnd in range(P["s8_rounds"]):
                    name = config.test_domains()[rnd % config.TEST_DOMAIN_COUNT]
                    rows, _ = concurrent(50, lambda ci, nm=name: [(nm, "A")], env.ports["fwd"])
                    for c in rows:
                        for (_t, ms, st, _n, _q) in c:
                            lat.append(ms) if st == "OK" else None
                            wrong += st == "WRONG"
                            fails += st not in ("OK", "WRONG")
                ups, coalesced = sent_total(env), env.fwd.coalesced
            s = lat_stats(lat)
            for metric, value in (("upstream_queries", ups), ("coalesced", coalesced),
                                  ("avg_ms", s["avg"]), ("p95_ms", s["p95"]),
                                  ("wrong_answers", wrong), ("failures", fails),
                                  ("client_queries", 50 * P["s8_rounds"])):
                res.add("S8", cond, run, metric, value)
        say(f"S8 {cond} done")


SCENARIOS = {"BASE": run_baselines, "S1": run_s1, "S2": run_s2, "S3": run_s3, "S4": run_s4,
             "S5": run_s5, "S6": run_s6, "S7": run_s7, "S8": run_s8}


def main() -> int:
    ap = argparse.ArgumentParser(description="Run the benchmark scenarios (Baselines, S1-S8).")
    ap.add_argument("--quick", action="store_true", help="fast smoke test (not for the report)")
    ap.add_argument("--only", nargs="+", choices=list(SCENARIOS), help="run only these scenarios")
    ap.add_argument("--runs", type=int, help="override the number of runs per scenario")
    ap.add_argument("--no-parallel", action="store_true",
                    help="run S2/S3/S7 conditions one after another (slower, simplest timing)")
    ap.add_argument("--port-shift", type=int, default=0,
                    help="add N to every port (use if 5353/5301/5302 are busy)")
    ap.add_argument("--out", default=str(config.RESULTS_DIR), help="output folder")
    a = ap.parse_args()

    common.PORT_SHIFT = a.port_shift
    P = dict(PROFILES["quick" if a.quick else "full"])
    if a.runs:
        P["runs"] = a.runs
    res = Results(Path(a.out))
    chosen = a.only or list(SCENARIOS)
    if a.only:                                   # merge with earlier results instead of overwriting
        names = {"BASE": {"BaselineA", "BaselineB"}}
        replace = set().union(*[names.get(k, {k}) for k in chosen])
        res.load_existing(replace)
    say(f"profile={'quick' if a.quick else 'full'} runs={P['runs']} scenarios={chosen}")
    started = time.time()
    try:
        for key in chosen:
            say(f"=== {key} ===")
            SCENARIOS[key](P, res, not a.no_parallel)
    except KeyboardInterrupt:
        say("interrupted - saving what has been collected so far")
    finally:
        res.save()
    say(f"finished in {time.time() - started:.0f} s. CSVs are in {res.outdir}")
    say("next:  python experiments/plot_results.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
