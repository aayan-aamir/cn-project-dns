"""
experiments/common.py - helpers shared by run_experiments.py and verify_objectives.py.

* Env       : starts a primary test server, a backup test server and (optionally) a
              forwarder INSIDE this Python process, on a chosen set of ports, and
              shuts everything down again. Every experiment run gets a fresh Env,
              so a run never inherits cache contents from the run before it.
* ask()     : one client query, timed with time.perf_counter(), with the answer
              checked against the zone file (correct IP, same question, same ID).
* workload(): the query mix used by S1-S3 (20 domains, some asked far more often).
"""

import random
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dnslib import QTYPE, RCODE                      # noqa: E402

import config                                        # noqa: E402
import dns_query                                     # noqa: E402
from forwarder import DNSForwarder                   # noqa: E402
from logger import QueryLogger                       # noqa: E402
from stats_cli import percentile                     # noqa: E402
from test_server import TestDNSServer                # noqa: E402

ZONE = config.default_zone()
PORT_SHIFT = 0          # set from the command line if the default ports are busy


def ports(offset: int = 0) -> dict:
    """Port numbers for one environment. offset = 0 gives the official 5353/5301/5302."""
    s = PORT_SHIFT + offset
    return {"fwd": config.FORWARDER_PORT + s, "primary": config.PRIMARY_PORT + s,
            "backup": config.BACKUP_PORT + s}


class Env:
    """primary + backup test servers (+ forwarder) running in this process."""

    def __init__(self, offset=0, delay_ms=50.0, backup_delay_ms=None, ttl=30, primary_loss=0.0,
                 backup_loss=0.0, with_forwarder=True, cache=True, coalesce=True,
                 probe_interval=config.HEALTH_PROBE_INTERVAL_S, log_path=None,
                 state_path=None, max_entries=config.CACHE_MAX_ENTRIES):
        self.ports = ports(offset)
        self.primary = TestDNSServer("PRIMARY", self.ports["primary"], delay_ms=delay_ms,
                                     loss=primary_loss, ttl=ttl)
        self.backup = TestDNSServer("BACKUP", self.ports["backup"],
                                    delay_ms=delay_ms if backup_delay_ms is None else backup_delay_ms,
                                    loss=backup_loss, ttl=ttl)
        self.fwd: DNSForwarder | None = None
        if with_forwarder:
            upstreams = [("PRIMARY", config.HOST, self.ports["primary"]),
                         ("BACKUP", config.HOST, self.ports["backup"])]
            logger = QueryLogger(log_path, truncate=True) if log_path else None
            self.fwd = DNSForwarder(config.HOST, self.ports["fwd"], upstreams, cache_enabled=cache,
                                    coalesce=coalesce, probe_interval=probe_interval,
                                    max_entries=max_entries, query_logger=logger,
                                    state_path=state_path, record_events=True)

    def __enter__(self):
        self.primary.start()
        self.backup.start()
        if self.fwd:
            self.fwd.start()
        return self

    def __exit__(self, *exc):
        if self.fwd:
            self.fwd.stop()
        self.primary.stop()
        self.backup.stop()


def ask(name: str, qtype: str, port: int, timeout: float = 5.0, expect: str | None = None):
    """
    One timed query. Returns (status, milliseconds, reply).
    status: OK | WRONG | TIMEOUT | SERVFAIL | NXDOMAIN | REFUSED | <other rcode>
    OK means: NOERROR, same question echoed, same ID (checked by dns_query.query),
    and exactly one answer equal to the zone file (or to `expect`).
    """
    reply, ms = dns_query.query(name, qtype, config.HOST, port, timeout)
    if reply is None:
        return "TIMEOUT", ms, None
    if reply.header.rcode != RCODE.NOERROR:
        return RCODE[reply.header.rcode], ms, reply
    if (len(reply.questions) != 1 or str(reply.q.qname).rstrip(".").lower() != name.lower()
            or reply.q.qtype != getattr(QTYPE, qtype)):
        return "WRONG", ms, reply
    wanted = expect if expect is not None else ZONE[name][qtype]
    got = [str(rr.rdata) for rr in reply.rr]
    return ("OK" if got == [wanted] else "WRONG"), ms, reply


def workload(n: int, seed: int) -> list[tuple[str, str]]:
    """
    n queries over the 20 test domains. Domain popularity falls off like 1/rank, so
    test1.lab is asked far more often than test20.lab ("some repeated often").
    About 70 % of queries are A, 30 % AAAA. Same seed -> same list (repeatable).
    """
    rng = random.Random(seed)
    names = config.test_domains()
    weights = [1.0 / (i + 1) for i in range(len(names))]
    picks = rng.choices(names, weights=weights, k=n)
    return [(name, "A" if rng.random() < 0.7 else "AAAA") for name in picks]


def lat_stats(values: list[float]) -> dict:
    """average / median / 95th percentile of a list of milliseconds."""
    if not values:
        return {"avg": 0.0, "median": 0.0, "p95": 0.0}
    return {"avg": sum(values) / len(values), "median": percentile(values, 50),
            "p95": percentile(values, 95)}


def wait_until(predicate, timeout: float, step: float = 0.05) -> bool:
    """Poll predicate() until it is true or `timeout` seconds pass."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(step)
    return predicate()
