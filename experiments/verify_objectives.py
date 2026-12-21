"""
experiments/verify_objectives.py - automatic correctness and objective checker.

    python experiments/verify_objectives.py             # all checks (about 1 minute)
    python experiments/verify_objectives.py --only O1 O4 F4

Starts its own primary/backup test servers and forwarder inside this process
(so stop any manually started servers first) and prints PASS / FAIL for

  O1  cache hit at least 5x faster than a miss at 50 ms upstream delay
  O2  100 % of answers equal the zone file
  O3  50 simultaneous clients, no wrong or mixed-up answers
  O4  a cached record is not served after its TTL ends (new IP within 1 s)
  O5  failover to the backup in 3 s or less
  O6  stats view shows hit ratio, response time, upstream count, active upstream

plus extra checks of the compulsory features that the objectives do not cover:

  F2  other record types get REFUSED and are logged
  F3  upstream query uses a NEW ID; the client's ORIGINAL ID is restored
  F4  replies with wrong ID / wrong question / wrong sender are dropped and counted
  F5  oldest cache entry is evicted when the cache is full
  F7  SERVFAIL when every upstream is down (after timeout + retry on each)
  F8  primary marked DOWN after 3 timeouts; health probe switches back
"""

import argparse
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common                                                       # noqa: E402
from common import Env, ZONE, ask, ports, wait_until, workload      # noqa: E402

import config                                                       # noqa: E402
from dnslib import A, DNSRecord, QTYPE, RCODE, RR                   # noqa: E402
from forwarder import DNSForwarder                                  # noqa: E402
from logger import read_log, read_state                             # noqa: E402
from stats_cli import compute_stats, render                         # noqa: E402

RESULTS: list[tuple[str, str, bool, str]] = []        # (id, description, passed, detail)


def record(cid: str, desc: str, passed: bool, detail: str) -> None:
    RESULTS.append((cid, desc, passed, detail))
    print(f"  [{'PASS' if passed else 'FAIL'}] {cid}  {detail}", flush=True)


def avg(values):
    return sum(values) / len(values) if values else 0.0


# ----------------------------------------------------------------------
def check_o1():
    print("O1  cache hit vs cache miss at 50 ms upstream delay")
    with Env(delay_ms=50) as env:
        port = env.ports["fwd"]
        names = config.test_domains()
        miss = [ask(n, "A", port)[1] for n in names]                  # first touch -> MISS
        hit = [ask(n, "A", port)[1] for _ in range(10) for n in names]  # repeats -> HIT
        events = env.fwd.pop_events()
    kinds = [e[4] for e in events]
    ratio = avg(miss) / avg(hit)
    ok = ratio >= 5 and kinds[:20].count("MISS") == 20 and kinds[20:].count("HIT") == 200
    record("O1", "hit >= 5x faster than miss", ok,
           f"miss {avg(miss):.2f} ms, hit {avg(hit):.3f} ms -> hit is {ratio:.0f}x faster (need >= 5x)")


def check_o2():
    print("O2  every answer equals the zone file")
    total = bad = 0
    with Env(delay_ms=0) as env:
        for _pass in range(3):                                        # cold, then warm (cache) twice
            for name in config.test_domains():
                for qtype in ("A", "AAAA"):
                    status, _, _ = ask(name, qtype, env.ports["fwd"])
                    total += 1
                    bad += status != "OK"
    record("O2", "100 % correct IPs", bad == 0, f"{total - bad}/{total} answers equal the zone file")


def check_o3():
    print("O3  50 simultaneous clients")
    import run_experiments as rx
    with Env(delay_ms=50) as env:
        rows, wall = rx.concurrent(50, lambda ci: workload(20, seed=900 + ci), env.ports["fwd"])
        same, _ = rx.concurrent(50, lambda ci: [("test20.lab", "AAAA")], env.ports["fwd"])
        mism = env.fwd.manager.mismatch_dropped
    flat = [r for c in rows + same for r in c]
    wrong = sum(r[2] != "OK" for r in flat)
    record("O3", "no wrong / mixed-up answers", wrong == 0,
           f"{len(flat)} answers from 100 client threads (50 mixed + 50 for one new name), "
           f"{wrong} wrong or missing; mixed workload took {wall:.2f} s")


def check_o4():
    print("O4  record change and TTL expiry")
    ttl, name = 3, "test3.lab"
    old, new = ZONE[name]["A"], "10.99.9.3"
    with Env(delay_ms=0, ttl=ttl) as env:
        port = env.ports["fwd"]
        ask(name, "A", port, expect=old)
        t1 = time.perf_counter()
        env.primary.set_record(name, new)
        env.backup.set_record(name, new)
        cached_old = ask(name, "A", port, expect=old)[0] == "OK"      # still the old IP from the cache
        expiry, stale, first_new = t1 + ttl, 0, None
        while time.perf_counter() < expiry + 5:
            now = time.perf_counter()
            if now < expiry - 0.3:
                time.sleep(min(0.2, expiry - 0.3 - now))
                continue
            ts = time.perf_counter()
            status, _, reply = ask(name, "A", port, expect=new)
            if status == "OK":
                first_new = time.perf_counter()
                break
            if ts > expiry:
                stale += 1
            time.sleep(0.05)
    lag = (first_new - expiry) if first_new else None
    ok = cached_old and stale == 0 and lag is not None and lag <= 1.0
    record("O4", "stop serving within 1 s after TTL ends", ok,
           f"old IP served from cache before expiry: {cached_old}; stale answers after expiry: {stale}; "
           f"new IP {'never appeared' if lag is None else f'appeared {lag * 1000:.0f} ms after expiry'} (need <= 1000 ms)")


def check_o5():
    print("O5  failover time")
    with Env(delay_ms=20, cache=False) as env:
        port = env.ports["fwd"]
        for n in ("test1.lab", "test2.lab"):
            ask(n, "A", port)
        env.fwd.pop_events()
        env.primary.stop()
        t_stop = time.perf_counter()
        first = None
        answered_ok = False
        for i in range(8):
            status, _, _ = ask(config.test_domains()[i], "A", port)
            answered_ok = answered_ok or status == "OK"
            ev = [e for e in env.fwd.pop_events() if e[5] == "BACKUP"]
            if ev:
                first = ev[0][0]
                break
    t = (first - t_stop) if first else None
    record("O5", "answers from backup within 3 s", t is not None and t <= 3.0 and answered_ok,
           "no answer from backup" if t is None else f"first backup answer {t:.2f} s after the primary stopped (need <= 3 s)")


def check_o6():
    print("O6  stats view")
    with tempfile.TemporaryDirectory() as tmp:
        log, state = Path(tmp) / "q.csv", Path(tmp) / "state.json"
        with Env(delay_ms=10, log_path=log, state_path=state) as env:
            port = env.ports["fwd"]
            names = config.test_domains()[:10]
            for n in names:
                ask(n, "A", port)                                     # 10 misses
            for n in names:
                ask(n, "A", port)                                     # 10 hits
            time.sleep(1.2)                                           # let the state file refresh
            s1 = compute_stats(read_log(log), read_state(state))
            out = subprocess.run([sys.executable, str(common.ROOT / "stats_cli.py"), "--log", str(log),
                                  "--state", str(state)], capture_output=True, text=True, timeout=20).stdout
            labels = all(x in out for x in ("Total queries", "Cache-hit ratio", "Avg response time",
                                            "Upstream query count", "Active upstream"))
            ok1 = (s1["total"] == 20 and abs(s1["hit_ratio"] - 0.5) < 1e-9 and s1["upstream_total"] == 10
                   and s1["active_upstream"] == "PRIMARY" and labels)
            record("O6a", "stats CLI shows all required values (primary up)", ok1,
                   f"total={s1['total']} hit-ratio={s1['hit_ratio']:.0%} upstream queries={s1['upstream_total']} "
                   f"active={s1['active_upstream']} avg={s1['avg_ms']:.2f} ms; CLI prints all 5 labels: {labels}")
            env.primary.stop()
            for n in config.test_domains()[10:12]:
                ask(n, "A", port)                                     # 2 queries -> 3 timeouts -> DOWN
            time.sleep(1.2)
            s2 = compute_stats(read_log(log), read_state(state))
            record("O6b", "stats CLI shows BACKUP after failover", s2["active_upstream"] == "BACKUP",
                   f"active upstream now {s2['active_upstream']} (primary {s2['primary_status']})")
    print(render(s2))


# ----------------------------------------------------------------------
def check_f2():
    print("F2  unsupported record type")
    with Env(delay_ms=0) as env:
        status, _, reply = ask("test1.lab", "MX", env.ports["fwd"])
        ev = env.fwd.pop_events()
        up = sum(env.fwd.manager.snapshot()["sent"].values())
    ok = status == "REFUSED" and ev and ev[0][4] == config.RESULT_REFUSED and up == 0
    record("F2", "MX -> REFUSED, logged, never sent upstream", bool(ok),
           f"reply code {status}; log result {ev[0][4] if ev else None}; upstream packets {up}")


class SpoofUpstream:
    """A fake upstream that answers every query with 3 bad replies BEFORE the real one."""

    def __init__(self, port):
        self.port = port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((config.HOST, port))
        self.sock.settimeout(0.2)
        self.other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # different source port
        self.seen_ids: list[int] = []
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except OSError:
                continue
            req = DNSRecord.parse(data)
            self.seen_ids.append(req.header.id)
            name = str(req.q.qname)
            evil = "6.6.6.6"
            wrong_id = req.reply()
            wrong_id.header.id = (req.header.id + 1) % 65536
            wrong_id.add_answer(RR(name, QTYPE.A, rdata=A(evil), ttl=300))
            wrong_q = DNSRecord.question("evil.lab", "A")
            wrong_q.header.id = req.header.id
            wrong_q.header.qr = 1
            wrong_q.add_answer(RR("evil.lab", QTYPE.A, rdata=A(evil), ttl=300))
            real = req.reply()
            real.add_answer(RR(name, QTYPE.A, rdata=A(ZONE[name.rstrip(".").lower()]["A"]), ttl=30))
            self.sock.sendto(wrong_id.pack(), addr)
            self.sock.sendto(wrong_q.pack(), addr)
            self.other.sendto(real.pack(), addr)                 # right content, WRONG sender port
            self.sock.sendto(real.pack(), addr)                  # the genuine reply

    def close(self):
        self._stop.set()
        self.thread.join(timeout=1)
        self.sock.close()
        self.other.close()


def check_f3_f4():
    print("F3/F4  query ID replacement and reply matching")
    p = ports(70)
    spoof = SpoofUpstream(p["primary"])
    fwd = DNSForwarder(config.HOST, p["fwd"], [("PRIMARY", config.HOST, p["primary"])],
                       state_path=None, record_events=True).start()
    try:
        client_id = 0x1234
        req = DNSRecord.question("test7.lab", "A")
        req.header.id = client_id
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(3)
        sock.sendto(req.pack(), (config.HOST, p["fwd"]))
        reply = DNSRecord.parse(sock.recvfrom(4096)[0])
        sock.close()
        ip = str(reply.rr[0].rdata) if reply.rr else None
        cached = fwd.cache.get("test7.lab", "A")
        cached_ip = str(cached[0].rr[0].rdata) if cached else None
        dropped = fwd.manager.mismatch_dropped
    finally:
        fwd.stop()
        spoof.close()
    upstream_id = spoof.seen_ids[0] if spoof.seen_ids else client_id
    record("F3", "new ID upstream, original ID back to client",
           reply.header.id == client_id and upstream_id != client_id,
           f"client ID {client_id:#06x}, upstream saw {upstream_id:#06x}, reply carried {reply.header.id:#06x}")
    record("F4", "forged replies dropped and counted, not cached",
           ip == ZONE["test7.lab"]["A"] and cached_ip == ip and dropped == 3,
           f"client got {ip} (forged was 6.6.6.6), cache holds {cached_ip}, mismatches dropped: {dropped} (expected 3)")


def check_f5_evict():
    print("F5  eviction")
    with Env(delay_ms=0, max_entries=5) as env:
        for n in config.test_domains()[:8]:
            ask(n, "A", env.ports["fwd"])
        st = env.fwd.cache.stats()
        oldest_gone = env.fwd.cache.get("test1.lab", "A") is None
        newest_kept = env.fwd.cache.get("test8.lab", "A") is not None
    record("F5", "oldest entry evicted when full", st["size"] == 5 and st["evictions"] == 3 and oldest_gone and newest_kept,
           f"limit 5, inserted 8 -> size {st['size']}, evictions {st['evictions']}, oldest gone: {oldest_gone}")


def check_f7():
    print("F7  SERVFAIL when all upstreams fail")
    with Env(delay_ms=0) as env:
        env.primary.stop()
        env.backup.stop()
        t = time.perf_counter()
        status, ms, _ = ask("test1.lab", "A", env.ports["fwd"], timeout=10)
        el = time.perf_counter() - t
        ev = env.fwd.pop_events()
        sent = env.fwd.manager.snapshot()["sent"]
    ok = status == "SERVFAIL" and 3.5 <= el <= 5.5 and ev and ev[0][4] == config.RESULT_FAIL
    record("F7", "timeout 1 s + 1 retry per upstream, then SERVFAIL", bool(ok),
           f"reply {status} after {el:.2f} s (expected ~4 s = 2 upstreams x 2 attempts x 1 s); packets sent {sent}; logged {ev[0][4] if ev else None}")


def check_f8():
    print("F8  DOWN after 3 timeouts, probe switches back (real 10 s probe interval - takes ~15 s)")
    with Env(delay_ms=10, cache=False) as env:
        port = env.ports["fwd"]
        m = env.fwd.manager
        env.primary.stop()
        ask("test1.lab", "A", port)                  # 2 timeouts (try + retry), answered by BACKUP
        up_before_down = not m.primary_down()
        ask("test2.lab", "A", port)                  # 3rd timeout -> DOWN
        down = m.primary_down()
        env.fwd.pop_events()
        t = time.perf_counter()
        ask("test3.lab", "A", port)
        fast = time.perf_counter() - t < 0.5         # primary skipped now -> straight to the backup
        via_backup = [e[5] for e in env.fwd.pop_events()] == ["BACKUP"]
        env.primary.start()
        t_restart = time.perf_counter()
        back = wait_until(lambda: not m.primary_down(), timeout=config.HEALTH_PROBE_INTERVAL_S + 3)
        took = time.perf_counter() - t_restart
        ask("test4.lab", "A", port)
        via_primary = [e[5] for e in env.fwd.pop_events()] == ["PRIMARY"]
    ok = up_before_down and down and fast and via_backup and back and via_primary
    record("F8", "marked DOWN after 3 timeouts; probe switches back", ok,
           f"not DOWN after 2 timeouts: {up_before_down}; DOWN after 3: {down}; DOWN primary skipped: {fast and via_backup}; "
           f"switched back {took:.1f} s after restart (probe every {config.HEALTH_PROBE_INTERVAL_S:g} s): {back}; "
           f"next query served by PRIMARY: {via_primary}")


CHECKS = {"O1": check_o1, "O2": check_o2, "O3": check_o3, "O4": check_o4, "O5": check_o5, "O6": check_o6,
          "F2": check_f2, "F4": check_f3_f4, "F5": check_f5_evict, "F7": check_f7, "F8": check_f8}


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify objectives O1-O6 and key features.")
    ap.add_argument("--only", nargs="+", choices=list(CHECKS), help="run only these checks (F4 covers F3 too)")
    ap.add_argument("--port-shift", type=int, default=0, help="add N to every port if the defaults are busy")
    a = ap.parse_args()
    common.PORT_SHIFT = a.port_shift
    started = time.time()
    for key in a.only or list(CHECKS):
        try:
            CHECKS[key]()
        except Exception as exc:                               # a crashing check is a failed check
            record(key, "check crashed", False, f"{type(exc).__name__}: {exc}")
    print("\n" + "=" * 100)
    print(f"{'ID':<5}{'RESULT':<8}DETAIL")
    print("-" * 100)
    for cid, _desc, ok, detail in RESULTS:
        print(f"{cid:<5}{'PASS' if ok else 'FAIL':<8}{detail}")
    failed = [r for r in RESULTS if not r[2]]
    print("=" * 100)
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed in {time.time() - started:.0f} s")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
