"""
Unit tests for cache.py, logger.py, stats_cli.py).
Run from the project folder:   python -m unittest discover -s tests -v
A fake clock replaces time.monotonic, so TTL tests finish instantly.
"""
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dnslib import A, DNSRecord, QTYPE, RCODE, RR

import config
from cache import DNSCache, min_answer_ttl
from logger import QueryLogger, read_log, read_state, write_state
from stats_cli import compute_stats, percentile, render


class FakeClock:
    def __init__(self):
        self.now = 1000.0
    def __call__(self):
        return self.now
    def advance(self, s):
        self.now += s


def make_reply(name="test1.lab", ttls=(30,), qtype="A"):
    """Build an upstream-style reply with one A record per TTL in `ttls`."""
    q = DNSRecord.question(name, qtype)
    r = q.reply()
    for i, ttl in enumerate(ttls, start=1):
        r.add_answer(RR(name, QTYPE.A, rdata=A(f"10.0.0.{i}"), ttl=ttl))
    return r


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.cache = DNSCache(max_entries=3, clock=self.clock)

    def test_miss_then_hit(self):
        self.assertIsNone(self.cache.get("test1.lab", "A"))
        self.assertTrue(self.cache.put("test1.lab", "A", make_reply()))
        reply, ttl = self.cache.get("test1.lab", "A")
        self.assertEqual(str(reply.rr[0].rdata), "10.0.0.1")
        self.assertEqual(ttl, 30)

    def test_remaining_ttl_is_returned(self):
        self.cache.put("test1.lab", "A", make_reply(ttls=(30,)))
        self.clock.advance(12)
        reply, ttl = self.cache.get("test1.lab", "A")
        self.assertEqual(ttl, 18)
        self.assertEqual(reply.rr[0].ttl, 18)       # rewritten inside the reply too

    def test_minimum_ttl_among_records_is_used(self):
        self.assertEqual(min_answer_ttl(make_reply(ttls=(60, 5, 30))), 5)
        self.cache.put("test1.lab", "A", make_reply(ttls=(60, 5, 30)))
        self.clock.advance(5.1)
        self.assertIsNone(self.cache.get("test1.lab", "A"))   # gone after the SMALLEST ttl

    def test_expired_entry_is_deleted_and_never_served(self):
        self.cache.put("test1.lab", "A", make_reply(ttls=(10,)))
        self.clock.advance(9.9)
        self.assertIsNotNone(self.cache.get("test1.lab", "A"))
        self.clock.advance(0.2)                                # now past the TTL
        self.assertIsNone(self.cache.get("test1.lab", "A"))
        self.assertEqual(len(self.cache), 0)                   # entry physically removed
        self.assertEqual(self.cache.stats()["expired"], 1)

    def test_oldest_entry_evicted_when_full(self):
        for i in (1, 2, 3):
            self.cache.put(f"test{i}.lab", "A", make_reply(f"test{i}.lab"))
        self.cache.put("test4.lab", "A", make_reply("test4.lab"))
        self.assertEqual(len(self.cache), 3)
        self.assertIsNone(self.cache.get("test1.lab", "A"))    # the oldest is gone
        self.assertIsNotNone(self.cache.get("test4.lab", "A"))
        self.assertEqual(self.cache.stats()["evictions"], 1)

    def test_reinserting_a_key_makes_it_newest(self):
        for i in (1, 2, 3):
            self.cache.put(f"test{i}.lab", "A", make_reply(f"test{i}.lab"))
        self.cache.put("test1.lab", "A", make_reply("test1.lab"))   # refresh test1
        self.cache.put("test4.lab", "A", make_reply("test4.lab"))   # evicts test2 now
        self.assertIsNotNone(self.cache.get("test1.lab", "A"))
        self.assertIsNone(self.cache.get("test2.lab", "A"))

    def test_case_insensitive_and_separate_types(self):
        self.cache.put("TEST1.lab.", "A", make_reply())
        self.assertIsNotNone(self.cache.get("test1.LAB", "A"))
        self.assertIsNone(self.cache.get("test1.lab", "AAAA"))

    def test_errors_and_zero_ttl_not_cached(self):
        nx = DNSRecord.question("x.lab").reply()
        nx.header.rcode = RCODE.NXDOMAIN
        self.assertFalse(self.cache.put("x.lab", "A", nx))
        self.assertFalse(self.cache.put("test1.lab", "A", make_reply(ttls=(0,))))
        self.assertEqual(len(self.cache), 0)

    def test_hits_return_independent_copies(self):
        self.cache.put("test1.lab", "A", make_reply())
        a, _ = self.cache.get("test1.lab", "A")
        a.rr[0].ttl = 1
        b, _ = self.cache.get("test1.lab", "A")
        self.assertEqual(b.rr[0].ttl, 30)

    def test_threads_never_break_the_cache(self):
        cache = DNSCache(max_entries=50)            # real clock, heavy concurrent use
        errors = []
        def worker(n):
            try:
                for i in range(200):
                    name = f"test{(n * 7 + i) % 80}.lab"
                    cache.put(name, "A", make_reply(name, ttls=(30,)))
                    got = cache.get(name, "A")
                    if got is not None:
                        assert str(got[0].q.qname).rstrip(".") == name
            except Exception as exc:                # pragma: no cover
                errors.append(exc)
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(20)]
        [t.start() for t in threads]; [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertLessEqual(len(cache), 50)


class LoggerTests(unittest.TestCase):
    def test_header_rows_and_threads(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "q.csv")
            log = QueryLogger(path, truncate=True)
            def worker(n):
                for i in range(50):
                    log.log(f"127.0.0.1:{5000 + n}", "test1.lab.", "A", "MISS", "PRIMARY", 51.234)
            threads = [threading.Thread(target=worker, args=(n,)) for n in range(20)]
            [t.start() for t in threads]; [t.join() for t in threads]
            log.close()
            log.log("x", "y", "A", "HIT", "CACHE", 1)           # after close: ignored, no crash
            with open(path) as f:
                lines = f.read().splitlines()
            self.assertEqual(lines[0], ",".join(config.LOG_COLUMNS))
            self.assertEqual(len(lines), 1 + 20 * 50)             # no lost / merged lines
            rows = read_log(path)
            self.assertEqual(len(rows), 1000)
            self.assertEqual(rows[0]["name"], "test1.lab")        # trailing dot removed
            self.assertAlmostEqual(rows[0]["response_time_ms"], 51.234)

    def test_append_keeps_single_header(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "q.csv")
            for _ in range(2):
                with QueryLogger(path) as log:
                    log.log("c", "a.lab", "A", "HIT", "CACHE", 0.1)
            self.assertEqual(len(read_log(path)), 2)

    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.json")
            self.assertIsNone(read_state(path))
            write_state({"active_upstream": "BACKUP"}, path)
            self.assertEqual(read_state(path)["active_upstream"], "BACKUP")


class StatsTests(unittest.TestCase):
    def test_percentile(self):
        self.assertEqual(percentile([], 95), 0.0)
        self.assertEqual(percentile([7], 95), 7)
        self.assertAlmostEqual(percentile([1, 2, 3, 4, 5], 50), 3)
        self.assertAlmostEqual(percentile(list(range(1, 101)), 95), 95.05)

    def test_compute_and_render(self):
        def row(res, up, ms):
            return {"result": res, "upstream": up, "response_time_ms": ms}
        rows = [row("HIT", "CACHE", 0.2)] * 8 + [row("MISS", "PRIMARY", 50.0)] * 2 \
               + [row("REFUSED", "NONE", 0.1)]
        s = compute_stats(rows, None)
        self.assertEqual(s["total"], 11)
        self.assertAlmostEqual(s["hit_ratio"], 0.8)            # REFUSED excluded from ratio
        self.assertAlmostEqual(s["avg_ms"], (8 * 0.2 + 2 * 50) / 10)
        self.assertEqual(s["upstream_total"], 2)
        state = {"active_upstream": "BACKUP", "primary_status": "DOWN",
                 "upstream_queries": {"PRIMARY": 5, "BACKUP": 3}, "mismatch_dropped": 1,
                 "updated": __import__("time").time()}
        s = compute_stats(rows, state)
        self.assertEqual(s["upstream_total"], 8)
        self.assertIn("BACKUP", render(s))


if __name__ == "__main__":
    unittest.main()
