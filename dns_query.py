"""
dns_query.py - Tiny dig-like DNS client that works on Windows/macOS/Linux.

Use it to test the test servers and the forwarder when
`dig` is not installed. Shows the reply code, the answer, its TTL and how long
the reply took (measured with time.perf_counter()).

    python dns_query.py test1.lab                      # A record via the forwarder (port 5353)
    python dns_query.py test1.lab --type AAAA
    python dns_query.py test1.lab --port 5301          # ask the primary test server directly
    python dns_query.py test1.lab --repeat 5 --interval 1   # watch the TTL count down
"""

import argparse
import socket
import sys
import time

from dnslib import DNSRecord, QTYPE, RCODE

import config


def query(name: str, qtype: str = "A", host: str = config.HOST,
          port: int = config.FORWARDER_PORT, timeout: float = 3.0):
    """Send one query. Returns (reply or None, elapsed_ms)."""
    request = DNSRecord.question(name, qtype)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        start = time.perf_counter()
        sock.sendto(request.pack(), (host, port))
        while True:
            data, _ = sock.recvfrom(config.MAX_UDP_SIZE)
            reply = DNSRecord.parse(data)
            if reply.header.id == request.header.id:      # ignore stray packets
                return reply, (time.perf_counter() - start) * 1000
    except (socket.timeout, ConnectionError):
        return None, (time.perf_counter() - start) * 1000
    finally:
        sock.close()


def show(name, qtype, host, port, timeout) -> None:
    reply, ms = query(name, qtype, host, port, timeout)
    if reply is None:
        print(f";; {name} {qtype} @{host}:{port}  ->  NO REPLY (timeout after {ms:.0f} ms)")
        return
    print(f";; {name} {qtype} @{host}:{port}  ->  {RCODE[reply.header.rcode]}"
          f"   id={reply.header.id}   {ms:.2f} ms")
    for rr in reply.rr:
        print(f"   {str(rr.rname):<14} TTL={rr.ttl:<5} {QTYPE[rr.rtype]:<5} {rr.rdata}")
    if not reply.rr:
        print("   (no answer records)")


def main() -> int:
    p = argparse.ArgumentParser(description="Send a DNS query and print the reply.")
    p.add_argument("name")
    p.add_argument("--type", default="A", help="A, AAAA, MX, ... (default A)")
    p.add_argument("--server", default=config.HOST)
    p.add_argument("--port", type=int, default=config.FORWARDER_PORT,
                   help="5353 forwarder (default), 5301 primary, 5302 backup")
    p.add_argument("--timeout", type=float, default=3.0)
    p.add_argument("--repeat", type=int, default=1, help="send the query N times")
    p.add_argument("--interval", type=float, default=0.0, help="seconds between repeats")
    a = p.parse_args()
    for i in range(a.repeat):
        show(a.name, a.type.upper(), a.server, a.port, a.timeout)
        if i + 1 < a.repeat:
            time.sleep(a.interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())
