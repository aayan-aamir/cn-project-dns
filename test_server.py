"""
test_server.py - Local UDP DNS test server (feature F11).

One small authoritative-style DNS server that holds 20 test domains
(test1.lab ... test20.lab) with A and AAAA records. Run it twice:

    python test_server.py --role primary    # listens on UDP 5301
    python test_server.py --role backup     # listens on UDP 5302

Simulated network conditions (done inside Python, no OS tools needed):
    --delay MS   sleep MS milliseconds before every reply   (time.sleep)
    --loss P     silently drop a fraction P of queries      (random drop)
    --ttl SEC    TTL placed in every answer

Live control while the server runs (type in the same terminal):
    set test3.lab 10.99.0.3     change a record's IP instantly   (scenario S4)
    stop / start                shut the server down / bring it back (scenario S6)
    delay 100 | loss 0.1 | ttl 5 | list | status | help | quit

The same class (TestDNSServer) is imported by experiments/run_experiments.py,
which calls set_record(), stop(), start() etc. directly from Python.

Design notes (useful for the viva):
  * One thread receives packets; every query is handled in its OWN thread so
    that an artificial delay on one query never blocks the others
    (needed for the 50-simultaneous-clients scenario).
  * Shared settings (zone, delay, loss, ttl, counters) are guarded by a Lock
    because the console / experiment code changes them while queries run.
"""

import argparse
import ipaddress
import random
import socket
import sys
import threading
import time

from dnslib import AAAA, A, DNSRecord, QTYPE, RCODE, RR

import config


class TestDNSServer:
    """A tiny UDP DNS server with configurable delay, loss, TTL and live record updates."""

    # Stop pytest from trying to collect this class as a test case
    # (its name starts with "Test"; harmless otherwise).
    __test__ = False

    def __init__(self, name: str, port: int, host: str = config.HOST,
                 delay_ms: float = 0.0, loss: float = 0.0,
                 ttl: int = config.DEFAULT_TTL, zone: dict | None = None,
                 verbose: bool = False):
        self.name = name                  # label for messages, e.g. "PRIMARY"
        self.host = host
        self.port = port
        self.verbose = verbose

        self._lock = threading.Lock()     # guards everything in the block below
        self._delay_ms = float(delay_ms)
        self._loss = float(loss)
        self._ttl = int(ttl)
        # Copy so that changing one server's zone never changes the other's.
        self._zone = {n: dict(r) for n, r in (zone or config.default_zone()).items()}
        self._stats = {"received": 0, "dropped": 0, "answered": 0}

        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    # ------------------------------------------------------------------
    # Start / stop (S6: stop the primary, later restart it)
    # ------------------------------------------------------------------
    def start(self) -> "TestDNSServer":
        """Bind the UDP socket and start the receive loop in a background thread."""
        if self.is_running():
            return self
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # allow quick restart
        sock.bind((self.host, self.port))
        sock.settimeout(0.2)              # wake up regularly to notice stop()
        self._sock = sock
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._serve_loop, args=(sock,),
                                        name=f"{self.name}-recv", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Close the socket. Afterwards the port is silent, like a crashed server."""
        if not self.is_running():
            return
        self._stop_event.set()
        thread, sock = self._thread, self._sock
        if thread is not None:
            thread.join(timeout=2)
        if sock is not None:
            sock.close()
        self._sock = None
        self._thread = None

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------
    # Live configuration (all thread-safe)
    # ------------------------------------------------------------------
    def set_record(self, name: str, ip: str) -> str:
        """
        Change (or add) a record's IP while the server is running (scenario S4).
        The record type (A or AAAA) is chosen from the IP address itself.
        Returns the record type that was updated.
        """
        addr = ipaddress.ip_address(ip)   # raises ValueError for a bad IP
        rtype = "A" if addr.version == 4 else "AAAA"
        key = name.rstrip(".").lower()
        with self._lock:
            self._zone.setdefault(key, {})[rtype] = str(addr)
        return rtype

    def get_record(self, name: str, rtype: str) -> str | None:
        """Return the IP currently stored for (name, type), or None."""
        with self._lock:
            return self._zone.get(name.rstrip(".").lower(), {}).get(rtype)

    def set_delay_ms(self, delay_ms: float) -> None:
        with self._lock:
            self._delay_ms = max(0.0, float(delay_ms))

    def set_loss(self, loss: float) -> None:
        if not 0.0 <= loss <= 1.0:
            raise ValueError("loss must be between 0.0 and 1.0")
        with self._lock:
            self._loss = float(loss)

    def set_ttl(self, ttl: int) -> None:
        with self._lock:
            self._ttl = max(0, int(ttl))

    def settings(self) -> dict:
        """Current delay (ms), loss (0-1) and TTL (s) - used by the GUI."""
        with self._lock:
            return {"delay_ms": self._delay_ms, "loss": self._loss, "ttl": self._ttl}

    def stats(self) -> dict:
        """Counters: queries received / dropped (simulated loss) / answered."""
        with self._lock:
            return dict(self._stats)

    def reset_stats(self) -> None:
        with self._lock:
            self._stats = {"received": 0, "dropped": 0, "answered": 0}

    def status(self) -> str:
        with self._lock:
            return (f"{self.name} {self.host}:{self.port} "
                    f"{'RUNNING' if self.is_running() else 'STOPPED'} | "
                    f"delay={self._delay_ms:g} ms loss={self._loss:.0%} ttl={self._ttl}s | "
                    f"received={self._stats['received']} dropped={self._stats['dropped']} "
                    f"answered={self._stats['answered']}")

    def zone_snapshot(self) -> dict[str, dict[str, str]]:
        """A copy of the current zone (name -> {"A": ..., "AAAA": ...})."""
        with self._lock:
            return {n: dict(r) for n, r in self._zone.items()}

    # ------------------------------------------------------------------
    # Packet handling
    # ------------------------------------------------------------------
    def _serve_loop(self, sock: socket.socket) -> None:
        """Receive datagrams until stop() is called; hand each one to its own thread."""
        while not self._stop_event.is_set():
            try:
                data, addr = sock.recvfrom(config.MAX_UDP_SIZE)
            except socket.timeout:
                continue                  # just re-check the stop flag
            except ConnectionResetError:
                continue                  # Windows reports ICMP errors this way; ignore
            except OSError:
                break                     # socket closed -> leave the loop
            threading.Thread(target=self._handle, args=(sock, data, addr),
                             daemon=True).start()

    def _handle(self, sock: socket.socket, data: bytes, addr: tuple) -> None:
        """Process ONE query: maybe drop it, wait, build the reply, send it."""
        with self._lock:
            self._stats["received"] += 1
            delay_ms, loss = self._delay_ms, self._loss

        # Simulated packet loss: pretend the query (or reply) vanished.
        if loss > 0 and random.random() < loss:
            with self._lock:
                self._stats["dropped"] += 1
            if self.verbose:
                print(f"[{self.name}] DROPPED query from {addr[0]}:{addr[1]}")
            return

        try:
            request = DNSRecord.parse(data)
        except Exception:
            return                        # garbage packet: ignore it, like a real server would

        if request.header.qr == 1 or request.q is None:
            return                        # a response or an empty packet is not a query

        # Simulated network / server delay (each query sleeps in its own thread).
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)

        reply = self._build_reply(request)
        try:
            sock.sendto(reply.pack(), addr)
        except OSError:
            return                        # server was stopped while we were sleeping
        with self._lock:
            self._stats["answered"] += 1
        if self.verbose:
            print(f"[{self.name}] {request.q.qname} {QTYPE[request.q.qtype]} -> "
                  f"{RCODE[reply.header.rcode]} ({len(reply.rr)} answer)")

    def _build_reply(self, request: DNSRecord) -> DNSRecord:
        """Look the question up in the zone and build the DNS reply."""
        qname = request.q.qname
        key = str(qname).rstrip(".").lower()
        qtype = request.q.qtype

        with self._lock:
            ttl = self._ttl
            records = dict(self._zone.get(key, {}))   # copy: {"A": ip, "AAAA": ip}

        # request.reply() copies the ID and the question and sets QR/AA/RA flags.
        reply = request.reply()

        if not records:
            reply.header.rcode = RCODE.NXDOMAIN        # name does not exist
            return reply

        # The answer's owner name reuses the question's qname (keeps its letter case).
        if qtype == QTYPE.A and "A" in records:
            reply.add_answer(RR(qname, QTYPE.A, rdata=A(records["A"]), ttl=ttl))
        elif qtype == QTYPE.AAAA and "AAAA" in records:
            reply.add_answer(RR(qname, QTYPE.AAAA, rdata=AAAA(records["AAAA"]), ttl=ttl))
        # Other cases: name exists but has no data of that type -> NOERROR, empty answer.
        return reply


# ----------------------------------------------------------------------
# Command-line interface
# ----------------------------------------------------------------------
def parse_loss(text: str) -> float:
    """Accept '0.1' or '10%' and return a fraction between 0 and 1."""
    value = float(text[:-1]) / 100.0 if text.endswith("%") else float(text)
    if not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError("loss must be between 0.0 and 1.0 (or 0%-100%)")
    return value


def run_console(server: TestDNSServer) -> None:
    """Small interactive prompt so the server can be changed live during a demo."""
    help_text = (
        "commands:\n"
        "  set <name> <ip>   change a record (e.g. set test3.lab 10.99.0.3)\n"
        "  delay <ms>        set artificial delay in milliseconds\n"
        "  loss <p>          set drop rate, 0.0-1.0 or 10%\n"
        "  ttl <seconds>     set TTL of answers\n"
        "  stop | start      shut the server down / bring it back\n"
        "  list              show all records     status   show settings and counters\n"
        "  quit              exit"
    )
    print(help_text)
    while True:
        try:
            line = input(f"{server.name.lower()}> ").strip()
        except EOFError:                  # stdin closed (e.g. run in background): keep serving
            threading.Event().wait()
            return
        if not line:
            continue
        cmd, *args = line.split()
        cmd = cmd.lower()
        try:
            if cmd in ("quit", "exit"):
                return
            elif cmd == "help":
                print(help_text)
            elif cmd == "status":
                print(server.status())
            elif cmd == "list":
                # natural order: test2.lab before test10.lab
                for n, r in sorted(server.zone_snapshot().items(),
                                   key=lambda kv: (len(kv[0]), kv[0])):
                    print(f"  {n:<12} A={r.get('A', '-'):<14} AAAA={r.get('AAAA', '-')}")
            elif cmd == "set" and len(args) == 2:
                rtype = server.set_record(args[0], args[1])
                print(f"ok: {args[0]} {rtype} -> {args[1]}")
            elif cmd == "delay" and len(args) == 1:
                server.set_delay_ms(float(args[0]))
                print(f"ok: delay = {args[0]} ms")
            elif cmd == "loss" and len(args) == 1:
                server.set_loss(parse_loss(args[0]))
                print(f"ok: loss = {args[0]}")
            elif cmd == "ttl" and len(args) == 1:
                server.set_ttl(int(args[0]))
                print(f"ok: ttl = {args[0]} s")
            elif cmd == "stop":
                server.stop()
                print("server STOPPED (port is silent now)")
            elif cmd == "start":
                server.start()
                print("server STARTED")
            else:
                print("unknown command, type 'help'")
        except (ValueError, argparse.ArgumentTypeError) as exc:
            print(f"error: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Local UDP DNS test server holding test1.lab ... test20.lab (A and AAAA).")
    parser.add_argument("--role", choices=sorted(config.ROLE_PORTS), default="primary",
                        help="primary listens on 5301, backup on 5302 (default: primary)")
    parser.add_argument("--port", type=int, default=None, help="override the port chosen by --role")
    parser.add_argument("--host", default=config.HOST, help=f"bind address (default {config.HOST})")
    parser.add_argument("--delay", type=float, default=0.0, metavar="MS",
                        help="artificial delay before each reply, in milliseconds (default 0)")
    parser.add_argument("--loss", type=parse_loss, default=0.0, metavar="P",
                        help="fraction of queries to drop: 0.1 or 10%% (default 0)")
    parser.add_argument("--ttl", type=int, default=config.DEFAULT_TTL,
                        help=f"TTL in seconds for every answer (default {config.DEFAULT_TTL})")
    parser.add_argument("--verbose", action="store_true", help="print one line per query")
    args = parser.parse_args()

    port = args.port if args.port is not None else config.ROLE_PORTS[args.role]
    server = TestDNSServer(args.role.upper(), port, host=args.host, delay_ms=args.delay,
                           loss=args.loss, ttl=args.ttl, verbose=args.verbose)
    try:
        server.start()
    except OSError as exc:
        print(f"Cannot bind {args.host}:{port}: {exc}", file=sys.stderr)
        return 1
    print(f"[{server.name}] up on udp://{args.host}:{port} | "
          f"{config.TEST_DOMAIN_COUNT} domains | delay={args.delay:g} ms "
          f"loss={args.loss:.0%} ttl={args.ttl}s")

    try:
        run_console(server)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
        print(f"\n[{server.name}] stopped. {server.stats()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
