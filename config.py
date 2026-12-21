"""
config.py - Shared constants for the DNS Caching Forwarder project (EE 347, Group 20).

Every module (forwarder, cache, logger, stats CLI, test servers, experiments)
imports its settings from here, so a value such as the timeout or the cache
size is defined in exactly ONE place.

Proposal references (Group20_Submission1):
    F1  -> FORWARDER_PORT          F7  -> UPSTREAM_TIMEOUT_S, UPSTREAM_RETRIES
    F5  -> CACHE_MAX_ENTRIES       F8  -> FAILOVER_THRESHOLD, HEALTH_PROBE_INTERVAL_S
    F9  -> QUERY_LOG_PATH, LOG_COLUMNS
    F11 -> test-domain helpers at the bottom of this file
"""

from pathlib import Path

# ---------------------------------------------------------------------------
# Network addresses (everything runs on localhost, unprivileged UDP ports)
# ---------------------------------------------------------------------------
HOST = "127.0.0.1"          # all components bind/talk on the loopback interface
FORWARDER_PORT = 5353       # clients (dig, test scripts) -> forwarder   (F1)
PRIMARY_PORT = 5301         # forwarder -> primary test server
BACKUP_PORT = 5302          # forwarder -> backup test server

# Ordered upstream list used by the forwarder: (label, host, port).
# Index 0 is always tried first; the label is what appears in logs / stats.
UPSTREAMS = [
    ("PRIMARY", HOST, PRIMARY_PORT),
    ("BACKUP", HOST, BACKUP_PORT),
]

# Which test-server role listens on which port (used by test_server.py --role)
ROLE_PORTS = {"primary": PRIMARY_PORT, "backup": BACKUP_PORT}

# ---------------------------------------------------------------------------
# Upstream timeout / retry / failover behaviour (F7, F8)
# ---------------------------------------------------------------------------
UPSTREAM_TIMEOUT_S = 1.0        # wait this long for ONE upstream reply
UPSTREAM_RETRIES = 1            # extra attempt(s) on the SAME upstream after a timeout
FAILOVER_THRESHOLD = 3          # consecutive timeouts before PRIMARY is marked DOWN
HEALTH_PROBE_INTERVAL_S = 10.0  # while PRIMARY is DOWN, probe it this often
PROBE_NAME = "test1.lab"        # name used by the health probe query
PROBE_QTYPE = "A"

# ---------------------------------------------------------------------------
# Cache (F5)
# ---------------------------------------------------------------------------
CACHE_MAX_ENTRIES = 1000        # oldest entry is evicted when this is exceeded

# ---------------------------------------------------------------------------
# Packet handling
# ---------------------------------------------------------------------------
MAX_UDP_SIZE = 4096             # receive buffer (dig advertises EDNS size 4096)
SUPPORTED_QTYPES = ("A", "AAAA")  # anything else -> REFUSED (F2)

# ---------------------------------------------------------------------------
# Files and folders (paths are relative to the project root, so the project
# works no matter which directory you launch it from - Windows/macOS/Linux)
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent
LOG_DIR = PROJECT_ROOT / "logs"
RESULTS_DIR = PROJECT_ROOT / "results"

QUERY_LOG_PATH = LOG_DIR / "queries.csv"        # one CSV line per query (F9)
STATE_PATH = LOG_DIR / "forwarder_state.json"   # live counters written by the forwarder, read by stats CLI (F10)

# Column order of the query log (F9). logger.py writes it, stats_cli.py and
# the experiment scripts read it, so it is shared here.
LOG_COLUMNS = ["time", "client", "name", "type", "result", "upstream", "response_time_ms"]
RESULT_HIT = "HIT"              # answered from the cache
RESULT_MISS = "MISS"            # not cached -> answered by an upstream server
RESULT_FAIL = "FAIL"            # not cached and every upstream failed -> SERVFAIL
RESULT_REFUSED = "REFUSED"      # unsupported query type (F2); never touches cache/upstream

# Text written in the "upstream" column when no upstream server was involved.
UPSTREAM_CACHE = "CACHE"        # HIT rows
UPSTREAM_NONE = "NONE"          # FAIL / REFUSED rows

STATE_STALE_S = 15.0            # stats CLI warns if the state file is older than this


def ensure_dirs() -> None:
    """Create the logs/ and results/ folders if they do not exist yet."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Test DNS servers (F11)
# ---------------------------------------------------------------------------
TEST_DOMAIN_COUNT = 20          # test1.lab ... test20.lab
TEST_TLD = "lab"
DEFAULT_TTL = 30                # default TTL (seconds) put into test-server answers


def test_domains() -> list[str]:
    """Return ['test1.lab', 'test2.lab', ..., 'test20.lab']."""
    return [f"test{i}.{TEST_TLD}" for i in range(1, TEST_DOMAIN_COUNT + 1)]


def default_zone() -> dict[str, dict[str, str]]:
    """
    Build the "zone file" held by both test servers.

    Format: {name: {"A": ipv4, "AAAA": ipv6}}
        test1.lab  -> A 10.20.0.1   AAAA 2001:db8::1
        test2.lab  -> A 10.20.0.2   AAAA 2001:db8::2
        ...
    Primary and backup serve the SAME data, so a correct answer is correct no
    matter which upstream produced it. verify_objectives.py compares forwarder
    answers against this function (objective O2).
    """
    zone = {}
    for i, name in enumerate(test_domains(), start=1):
        zone[name] = {"A": f"10.20.0.{i}", "AAAA": f"2001:db8::{i}"}
    return zone
