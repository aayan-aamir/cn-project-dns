"""
forwarder.py - DNS Caching Forwarder with Upstream Failover (features F1-F9).

    python forwarder.py                 # normal run: cache on, listens on UDP 5353
    python forwarder.py --no-cache      # Baseline B (forwarding only, no cache)
    python forwarder.py --no-coalesce   # disable request coalescing (extension)
    python forwarder.py --verbose       # print one line per query

Life of one query (proposal section 5.3)
----------------------------------------
 1. Listener receives a UDP datagram on port 5353 and starts a THREAD for it (F1, F6).
 2. Only A and AAAA (class IN) are served. Anything else -> REFUSED, logged (F2).
 3. Cache lookup. HIT -> reply at once with the REMAINING TTL (F5).
 4. MISS -> UpstreamManager sends the question with a NEW random 16-bit ID (F3)
    from a fresh socket (= fresh random source port) and waits up to 1 s.
    A reply is accepted ONLY if its ID and question (name + type) match (F4);
    anything else is dropped and counted.
 5. Timeout -> retry once -> then the next upstream (F7). 3 timeouts in a row on
    the primary -> primary marked DOWN, new queries go straight to the backup (F8).
    All upstreams failed -> SERVFAIL to the client.
 6. A background health probe asks the DOWN primary a test question every 10 s;
    when it answers, the forwarder switches back (F8).
 7. The answer is cached, the client's ORIGINAL ID is put back, the reply is sent.
 8. One CSV line is written (F9); a small state file feeds the stats CLI (F10).

Extensions that keep every proposal requirement intact:
  * Request coalescing ("single flight"): if many clients ask for the same
    uncached name at the same moment, only ONE upstream query is sent and all of
    them share its answer. Switch off with --no-coalesce to compare.
  * Cryptographically random query IDs (secrets) and a new source port per
    attempt: the standard defence against forged replies (cache poisoning).
  * The reply must also come from the address we asked.
"""

import argparse
import secrets
import socket
import sys
import threading
import time
import traceback

from dnslib import CLASS, DNSRecord, QTYPE, RCODE

import config
from cache import DNSCache
from logger import QueryLogger, write_state


def qtype_name(qtype: int) -> str:
    """Numeric DNS type -> text ('A', 'AAAA', 'MX', or 'TYPE99' if unknown)."""
    try:
        return QTYPE[qtype]
    except Exception:
        return f"TYPE{qtype}"


# ======================================================================
# Upstream manager: send, match, time out, retry, fail over, probe
# ======================================================================
class UpstreamManager:
    """Talks to the upstream servers and decides which one to use (F3, F4, F7, F8)."""

    def __init__(self, upstreams=config.UPSTREAMS, timeout=config.UPSTREAM_TIMEOUT_S,
                 retries=config.UPSTREAM_RETRIES, threshold=config.FAILOVER_THRESHOLD,
                 probe_interval=config.HEALTH_PROBE_INTERVAL_S, say=None):
        self.upstreams = list(upstreams)          # [(label, host, port), ...] - index 0 = primary
        self.timeout = timeout
        self.retries = retries
        self.threshold = threshold
        self.probe_interval = probe_interval
        self._say = say or (lambda msg: None)     # console messages (failover events)

        self._lock = threading.Lock()             # protects everything below
        self._consecutive_timeouts = 0            # primary timeouts in a row
        self._primary_down = False
        self.sent = {label: 0 for label, _, _ in self.upstreams}   # packets sent per upstream
        self.probes_sent = 0
        self.mismatch_dropped = 0                 # wrong ID / wrong question / wrong sender
        self.timeouts = 0
        self.failovers = 0                        # how many times the primary was marked DOWN
        self.events: list[tuple[float, str]] = [] # (perf_counter, "PRIMARY_DOWN"/"PRIMARY_UP")

        self._stop = threading.Event()
        self._probe_thread: threading.Thread | None = None

    # ---------------- status ----------------
    @property
    def primary_label(self) -> str:
        return self.upstreams[0][0]

    def primary_down(self) -> bool:
        with self._lock:
            return self._primary_down

    def active_label(self) -> str:
        """The upstream new queries go to right now (PRIMARY or BACKUP)."""
        with self._lock:
            if self._primary_down and len(self.upstreams) > 1:
                return self.upstreams[1][0]
            return self.primary_label

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "active": (self.upstreams[1][0] if self._primary_down and len(self.upstreams) > 1
                           else self.primary_label),
                "down": self._primary_down,
                "sent": dict(self.sent),
                "probes": self.probes_sent,
                "mismatch": self.mismatch_dropped,
                "timeouts": self.timeouts,
                "failovers": self.failovers,
            }

    # ---------------- primary up/down bookkeeping (F8) ----------------
    def _primary_timeout(self) -> None:
        with self._lock:
            self.timeouts += 1
            self._consecutive_timeouts += 1
            if not self._primary_down and self._consecutive_timeouts >= self.threshold:
                self._primary_down = True
                self.failovers += 1
                self.events.append((time.perf_counter(), "PRIMARY_DOWN"))
                self._say(f"PRIMARY marked DOWN after {self._consecutive_timeouts} consecutive "
                          f"timeouts -> using BACKUP")

    def _backup_timeout(self) -> None:
        with self._lock:
            self.timeouts += 1

    def _primary_success(self) -> None:
        with self._lock:
            self._consecutive_timeouts = 0

    def _mark_primary_up(self) -> None:
        with self._lock:
            if self._primary_down:
                self._primary_down = False
                self._consecutive_timeouts = 0
                self.events.append((time.perf_counter(), "PRIMARY_UP"))
                self._say("health probe answered -> PRIMARY is UP again, switching back")

    # ---------------- one question to one upstream (F3, F4) ----------------
    def _ask(self, host: str, port: int, label: str, name: str, qtype: str,
             probe: bool = False) -> "DNSRecord | None":
        """
        Send ONE query and wait up to `timeout` seconds for a matching reply.
        Returns the reply, or None on timeout. Mismatching packets are dropped
        and counted, and we keep waiting for the right one.
        """
        request = DNSRecord.question(name, qtype)
        request.header.id = secrets.randbelow(65536)        # fresh, unpredictable 16-bit ID
        sent_id = request.header.id
        want_name = name.rstrip(".").lower()
        want_type = getattr(QTYPE, qtype)

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)   # new socket = new random source port
        try:
            with self._lock:
                self.sent[label] = self.sent.get(label, 0) + 1
                if probe:
                    self.probes_sent += 1
            sock.sendto(request.pack(), (host, port))
            deadline = time.monotonic() + self.timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                sock.settimeout(remaining)
                try:
                    data, src = sock.recvfrom(config.MAX_UDP_SIZE)
                except socket.timeout:
                    return None
                except ConnectionResetError:
                    continue            # Windows reports an ICMP "port closed" this way: keep waiting
                except OSError:
                    return None

                if self._matches(data, src, host, port, sent_id, want_name, want_type):
                    return DNSRecord.parse(data)
                with self._lock:
                    self.mismatch_dropped += 1          # F4: drop and COUNT
        finally:
            sock.close()

    @staticmethod
    def _matches(data: bytes, src: tuple, host: str, port: int,
                 sent_id: int, want_name: str, want_type: int) -> bool:
        """F4: accept only a reply from the right address with the right ID and question."""
        if src[0] != host or src[1] != port:
            return False
        try:
            reply = DNSRecord.parse(data)
        except Exception:
            return False
        if reply.header.id != sent_id or reply.header.qr != 1:
            return False
        if len(reply.questions) != 1:
            return False
        q = reply.questions[0]
        return str(q.qname).rstrip(".").lower() == want_name and q.qtype == want_type

    # ---------------- full resolution with retry + failover (F7) ----------------
    def query(self, name: str, qtype: str) -> "tuple[DNSRecord | None, str]":
        """
        Ask the upstreams in order. Returns (reply, label of the upstream that answered),
        or (None, "NONE") if every upstream failed (caller sends SERVFAIL).
        """
        for index, (label, host, port) in enumerate(self.upstreams):
            is_primary = index == 0
            if is_primary and self.primary_down():
                continue                                 # DOWN: go straight to the backup (F8)
            for _attempt in range(1 + self.retries):     # first try + 1 retry
                if is_primary and self.primary_down():
                    break                                # went DOWN meanwhile: stop retrying it
                reply = self._ask(host, port, label, name, qtype)
                if reply is not None:
                    if is_primary:
                        self._primary_success()
                    return reply, label
                if is_primary:
                    self._primary_timeout()
                else:
                    self._backup_timeout()
        return None, config.UPSTREAM_NONE

    # ---------------- background health probe (F8) ----------------
    def start(self) -> None:
        self._stop.clear()
        self._probe_thread = threading.Thread(target=self._probe_loop, name="health-probe", daemon=True)
        self._probe_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._probe_thread is not None:
            self._probe_thread.join(timeout=3)

    def _probe_loop(self) -> None:
        """Every `probe_interval` seconds, while the primary is DOWN, ask it one test question."""
        label, host, port = self.upstreams[0]
        while not self._stop.wait(self.probe_interval):
            if not self.primary_down():
                continue
            reply = self._ask(host, port, label, config.PROBE_NAME, config.PROBE_QTYPE, probe=True)
            if reply is not None:
                self._mark_primary_up()


# ======================================================================
# The forwarder: listener + cache + coalescing + logging
# ======================================================================
class _Flight:
    """An upstream fetch that is in progress; other threads wait on `event` for its result."""
    __slots__ = ("event", "wire", "label")

    def __init__(self):
        self.event = threading.Event()
        self.wire: bytes | None = None
        self.label = config.UPSTREAM_NONE


class DNSForwarder:
    """UDP DNS forwarder. Use start()/stop() from code, or run this file from the command line."""

    def __init__(self, host=config.HOST, port=config.FORWARDER_PORT, upstreams=config.UPSTREAMS,
                 cache_enabled=True, coalesce=True, max_entries=config.CACHE_MAX_ENTRIES,
                 timeout=config.UPSTREAM_TIMEOUT_S, retries=config.UPSTREAM_RETRIES,
                 threshold=config.FAILOVER_THRESHOLD, probe_interval=config.HEALTH_PROBE_INTERVAL_S,
                 query_logger: "QueryLogger | None" = None, state_path=config.STATE_PATH,
                 record_events=False, verbose=False, console=False):
        self.host, self.port = host, port
        self.console = console or verbose          # print failover messages to the terminal
        self.coalesce = coalesce
        self.verbose = verbose
        self.cache = DNSCache(max_entries) if cache_enabled else None
        self.logger = query_logger
        self.state_path = state_path
        self.manager = UpstreamManager(upstreams, timeout, retries, threshold, probe_interval,
                                       say=self._say)
        self._max_flight_wait = len(upstreams) * (retries + 1) * timeout + 2.0

        self._flights: dict[tuple, _Flight] = {}
        self._flight_lock = threading.Lock()
        self._counter_lock = threading.Lock()
        self.coalesced = 0
        self.malformed = 0
        self.record_events = record_events
        self._events: list[tuple] = []            # (t_done, client, name, type, result, upstream, ms)

        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._started_at = time.time()

    # ---------------- helpers ----------------
    def _say(self, msg: str) -> None:
        if not self.console:
            return
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    def pop_events(self) -> list[tuple]:
        """Return and clear the recorded per-query events (used by the experiments)."""
        with self._counter_lock:
            events, self._events = self._events, []
        return events

    def snapshot(self) -> dict:
        """Everything the stats CLI needs that is not in the CSV log."""
        m = self.manager.snapshot()
        with self._counter_lock:
            coalesced, malformed = self.coalesced, self.malformed
        return {
            "updated": time.time(), "started": self._started_at,
            "active_upstream": m["active"],
            "primary_status": "DOWN" if m["down"] else "UP",
            "upstream_queries": m["sent"], "probe_queries": m["probes"],
            "mismatch_dropped": m["mismatch"], "timeouts": m["timeouts"], "failovers": m["failovers"],
            "coalesced": coalesced, "malformed": malformed,
            "cache_enabled": self.cache is not None, "coalescing": self.coalesce,
            "cache": self.cache.stats() if self.cache else None,
        }

    # ---------------- start / stop ----------------
    def start(self) -> "DNSForwarder":
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((self.host, self.port))                      # F1: UDP 5353, no root needed
        sock.settimeout(0.2)
        self._sock = sock
        self._stop.clear()
        self.manager.start()
        self._spawn(self._listen, "listener")
        if self.state_path:
            self._spawn(self._state_loop, "state-writer")
        return self

    def _spawn(self, target, name):
        t = threading.Thread(target=target, name=name, daemon=True)
        t.start()
        self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=2)
        self._threads.clear()
        self.manager.stop()
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        if self.state_path:
            write_state(self.snapshot(), self.state_path)
        if self.logger:
            self.logger.close()

    def _state_loop(self) -> None:
        """Heartbeat: rewrite the state file twice a second so the stats CLI stays current."""
        while not self._stop.is_set():
            write_state(self.snapshot(), self.state_path)
            self._stop.wait(0.5)

    # ---------------- listener (F1, F6) ----------------
    def _listen(self) -> None:
        sock = self._sock
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(config.MAX_UDP_SIZE)
            except socket.timeout:
                continue
            except ConnectionResetError:
                continue
            except OSError:
                break
            t0 = time.perf_counter()          # response time starts when the packet arrives
            threading.Thread(target=self._handle, args=(sock, data, addr, t0), daemon=True).start()

    def _handle(self, sock, data, addr, t0) -> None:
        try:
            self._process(sock, data, addr, t0)
        except Exception:
            if not self._stop.is_set():
                traceback.print_exc()

    # ---------------- one query ----------------
    def _process(self, sock, data, addr, t0) -> None:
        client = f"{addr[0]}:{addr[1]}"
        try:
            request = DNSRecord.parse(data)
        except Exception:
            with self._counter_lock:
                self.malformed += 1
            return
        if request.header.qr == 1:
            return                                             # a stray response, not a query

        if len(request.questions) != 1 or request.header.opcode != 0:
            self._send_error(sock, addr, request, RCODE.FORMERR if len(request.questions) != 1
                             else RCODE.NOTIMP, client, "-", "-", t0)
            return

        q = request.questions[0]
        name = str(q.qname)
        type_text = qtype_name(q.qtype)

        # F2: only A / AAAA of class IN, everything else is REFUSED (and logged)
        if type_text not in config.SUPPORTED_QTYPES or q.qclass != CLASS.IN:
            self._send_error(sock, addr, request, RCODE.REFUSED, client, name, type_text, t0)
            return

        # F5: cache first
        if self.cache is not None:
            found = self.cache.get(name, type_text)
            if found is not None:
                self._send_answer(sock, addr, request, found[0], config.RESULT_HIT,
                                  config.UPSTREAM_CACHE, client, name, type_text, t0)
                return

        # MISS: ask upstream (shared with other threads asking the same thing)
        wire, label = self._fetch(name, type_text)
        if wire is None:
            self._send_error(sock, addr, request, RCODE.SERVFAIL, client, name, type_text, t0,
                             result=config.RESULT_FAIL)
            return
        self._send_answer(sock, addr, request, DNSRecord.parse(wire), config.RESULT_MISS,
                          label, client, name, type_text, t0)

    def _fetch(self, name: str, type_text: str) -> "tuple[bytes | None, str]":
        """
        Get the answer from upstream (and cache it). With coalescing, the first thread
        for a question is the LEADER; later threads for the same question just wait.
        Returns (packed reply or None, upstream label).
        """
        key = DNSCache.make_key(name, type_text)
        flight = None
        if self.coalesce:
            with self._flight_lock:
                flight = self._flights.get(key)
                leader = flight is None
                if leader:
                    flight = self._flights[key] = _Flight()
            if not leader:
                flight.event.wait(self._max_flight_wait)
                with self._counter_lock:
                    self.coalesced += 1
                return flight.wire, flight.label

        wire, label = None, config.UPSTREAM_NONE
        try:
            reply, label = self.manager.query(name, type_text)
            if reply is not None:
                wire = reply.pack()
                if self.cache is not None:
                    self.cache.put(name, type_text, reply)
        finally:
            if flight is not None:                              # always release the waiting threads
                flight.wire, flight.label = wire, label
                with self._flight_lock:
                    self._flights.pop(key, None)
                flight.event.set()
        return wire, label

    # ---------------- sending replies + logging (F3, F9) ----------------
    def _send_answer(self, sock, addr, request, reply, result, upstream, client, name, type_text, t0):
        reply.header.id = request.header.id        # F3: put the CLIENT'S original ID back
        reply.header.rd = request.header.rd
        reply.header.ra = 1
        reply.header.aa = 0                        # we are a forwarder, not authoritative
        reply.questions = [request.questions[0]]   # echo the client's own question
        self._finish(sock, addr, reply.pack(), result, upstream, client, name, type_text, t0)

    def _send_error(self, sock, addr, request, rcode, client, name, type_text, t0,
                    result=config.RESULT_REFUSED):
        reply = request.reply()
        reply.header.rcode = rcode
        reply.header.ra = 1
        self._finish(sock, addr, reply.pack(), result, config.UPSTREAM_NONE, client, name, type_text, t0)

    def _finish(self, sock, addr, payload, result, upstream, client, name, type_text, t0):
        # The line is written BEFORE the reply is sent, so once a client has its answer
        # the log line is guaranteed to exist (keeps experiments in step with the log).
        ms = (time.perf_counter() - t0) * 1000.0
        if self.logger:
            self.logger.log(client, name, type_text, result, upstream, ms)
        if self.record_events:
            with self._counter_lock:
                self._events.append((time.perf_counter(), client, name.rstrip("."), type_text,
                                     result, upstream, ms))
        if self.verbose:
            self._say(f"{client} {name} {type_text} -> {result} via {upstream} ({ms:.2f} ms)")
        try:
            sock.sendto(payload, addr)
        except OSError:
            pass                                               # forwarder is shutting down


# ======================================================================
# Command line
# ======================================================================
def main() -> int:
    p = argparse.ArgumentParser(description="DNS caching forwarder with upstream failover.")
    p.add_argument("--host", default=config.HOST)
    p.add_argument("--port", type=int, default=config.FORWARDER_PORT,
                   help="listen port (default 5353; use e.g. 5354 if macOS mDNS holds 5353)")
    p.add_argument("--primary-port", type=int, default=config.PRIMARY_PORT)
    p.add_argument("--backup-port", type=int, default=config.BACKUP_PORT)
    p.add_argument("--no-cache", action="store_true", help="disable the cache (Baseline B)")
    p.add_argument("--no-coalesce", action="store_true", help="disable request coalescing")
    p.add_argument("--max-entries", type=int, default=config.CACHE_MAX_ENTRIES)
    p.add_argument("--timeout", type=float, default=config.UPSTREAM_TIMEOUT_S)
    p.add_argument("--retries", type=int, default=config.UPSTREAM_RETRIES)
    p.add_argument("--probe-interval", type=float, default=config.HEALTH_PROBE_INTERVAL_S)
    p.add_argument("--log", default=str(config.QUERY_LOG_PATH), help="query log CSV path")
    p.add_argument("--fresh-log", action="store_true", help="start a new log file (overwrite)")
    p.add_argument("--verbose", action="store_true", help="print one line per query")
    a = p.parse_args()

    config.ensure_dirs()
    upstreams = [("PRIMARY", a.host, a.primary_port), ("BACKUP", a.host, a.backup_port)]
    fwd = DNSForwarder(a.host, a.port, upstreams, cache_enabled=not a.no_cache,
                       coalesce=not a.no_coalesce, max_entries=a.max_entries, timeout=a.timeout,
                       retries=a.retries, probe_interval=a.probe_interval,
                       query_logger=QueryLogger(a.log, truncate=a.fresh_log), verbose=a.verbose,
                       console=True)
    try:
        fwd.start()
    except OSError as exc:
        print(f"Cannot bind {a.host}:{a.port}: {exc}", file=sys.stderr)
        return 1
    print(f"Forwarder up on udp://{a.host}:{a.port} | cache={'off' if a.no_cache else 'on'} "
          f"coalescing={'off' if a.no_coalesce else 'on'} | primary :{a.primary_port} "
          f"backup :{a.backup_port} | log {a.log}")
    print("Ctrl+C to stop. In another terminal:  python stats_cli.py --watch 2")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        fwd.stop()
        print("\nForwarder stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
