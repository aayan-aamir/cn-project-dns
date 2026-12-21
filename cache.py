"""
cache.py - Thread-safe TTL cache for DNS answers (feature F5, objective O4).

What it does
------------
* Key   : (domain name in lower case, record type)  e.g. ("test1.lab", "A")
* Value : the upstream reply (stored as packed bytes) + an absolute expiry time
* put() : stores an answer for  min(TTL of all its records)  seconds
* get() : on a hit returns a FRESH copy of the reply whose record TTLs are
          rewritten to the REMAINING lifetime (RFC 1034/1035)
* Expired entries are deleted the moment they are looked up (and by purge_expired())
* At most 1000 entries (config.CACHE_MAX_ENTRIES). When full, the OLDEST
  entry (the one inserted first) is evicted to make room.

Why these choices (good viva answers)
-------------------------------------
* time.monotonic() instead of time.time(): a monotonic clock never jumps if the
  user changes the system clock, so TTLs cannot be shortened/extended by accident.
* One threading.Lock protects the dictionary: many query threads read/write it at
  once (F6). The expensive part (parsing bytes back into a DNS message) is done
  OUTSIDE the lock so threads do not wait on each other.
* The cache stores bytes, not objects, and returns a new parsed copy per hit, so two
  threads can never modify the same reply object by accident.
* Entries are kept in an OrderedDict; the first item is always the oldest, so
  eviction is O(1).
"""

import threading
import time
from collections import OrderedDict

from dnslib import DNSRecord, QTYPE, RCODE

import config


def min_answer_ttl(reply: DNSRecord) -> int:
    """Smallest TTL among the answer records of a reply (0 if there are none)."""
    if not reply.rr:
        return 0
    return min(rr.ttl for rr in reply.rr)


class _Entry:
    """One cached answer: packed reply bytes, original TTL and absolute expiry time."""
    __slots__ = ("wire", "ttl", "expires_at")

    def __init__(self, wire: bytes, ttl: int, expires_at: float):
        self.wire = wire
        self.ttl = ttl
        self.expires_at = expires_at


class DNSCache:
    """Thread-safe DNS answer cache with TTL expiry and oldest-first eviction."""

    def __init__(self, max_entries: int = config.CACHE_MAX_ENTRIES, clock=time.monotonic):
        """
        max_entries : size limit (F5: 1000)
        clock       : function returning "now" in seconds. Tests pass a fake clock
                      so TTL expiry can be checked without really waiting.
        """
        self._max_entries = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: "OrderedDict[tuple, _Entry]" = OrderedDict()   # oldest first
        # Counters (all protected by the same lock)
        self._hits = 0
        self._misses = 0
        self._stores = 0
        self._expired = 0
        self._evictions = 0

    # ------------------------------------------------------------------
    @staticmethod
    def make_key(name: str, qtype) -> tuple:
        """Normalise a question into a cache key. DNS names are case-insensitive."""
        qtype_name = qtype if isinstance(qtype, str) else QTYPE[qtype]
        return (str(name).rstrip(".").lower(), qtype_name)

    # ------------------------------------------------------------------
    def put(self, name: str, qtype, reply: DNSRecord) -> bool:
        """
        Cache an upstream reply. Returns True if it was stored.

        Only successful answers (NOERROR with at least one record and TTL > 0)
        are cached. Errors such as NXDOMAIN are not cached (that is the optional
        extension E1, not part of the compulsory features).
        """
        ttl = min_answer_ttl(reply)                 # F5: smallest TTL among records
        if reply.header.rcode != RCODE.NOERROR or ttl <= 0:
            return False

        wire = reply.pack()                         # do the work before taking the lock
        key = self.make_key(name, qtype)
        with self._lock:
            now = self._clock()
            self._entries.pop(key, None)            # re-insert -> it becomes the newest
            while len(self._entries) >= self._max_entries:
                self._entries.popitem(last=False)   # evict the OLDEST entry
                self._evictions += 1
            self._entries[key] = _Entry(wire, ttl, now + ttl)
            self._stores += 1
        return True

    # ------------------------------------------------------------------
    def get(self, name: str, qtype) -> "tuple[DNSRecord, int] | None":
        """
        Look a question up.

        Returns (reply, remaining_ttl) on a hit, or None on a miss / expired entry.
        The reply is a private copy; its record TTLs already show the remaining
        lifetime (whole seconds, rounded down - never more than is really left).
        The caller still has to set the client's original query ID on it.
        """
        key = self.make_key(name, qtype)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            remaining = entry.expires_at - self._clock()
            if remaining <= 0:                       # TTL is over -> never serve it (O4)
                del self._entries[key]
                self._expired += 1
                self._misses += 1
                return None
            self._hits += 1
            wire = entry.wire

        remaining_ttl = int(remaining)               # floor: do not promise extra time
        reply = DNSRecord.parse(wire)                # fresh copy, parsed outside the lock
        for rr in reply.rr:                          # answer section only (not EDNS/OPT)
            rr.ttl = remaining_ttl
        for rr in reply.auth:
            rr.ttl = remaining_ttl
        return reply, remaining_ttl

    # ------------------------------------------------------------------
    def purge_expired(self) -> int:
        """Delete every expired entry now. Returns how many were removed."""
        with self._lock:
            now = self._clock()
            dead = [k for k, e in self._entries.items() if e.expires_at <= now]
            for k in dead:
                del self._entries[k]
            self._expired += len(dead)
            return len(dead)

    def clear(self) -> None:
        """Remove all entries (counters are kept). Used between experiment runs."""
        with self._lock:
            self._entries.clear()

    def reset_counters(self) -> None:
        with self._lock:
            self._hits = self._misses = self._stores = self._expired = self._evictions = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def keys(self) -> list:
        """Keys from oldest to newest (handy for tests and debugging)."""
        with self._lock:
            return list(self._entries.keys())

    def stats(self) -> dict:
        """Snapshot of the cache counters (written to the state file for the stats CLI)."""
        with self._lock:
            lookups = self._hits + self._misses
            return {
                "size": len(self._entries),
                "max_entries": self._max_entries,
                "hits": self._hits,
                "misses": self._misses,
                "stores": self._stores,
                "expired": self._expired,
                "evictions": self._evictions,
                "hit_ratio": (self._hits / lookups) if lookups else 0.0,
            }
