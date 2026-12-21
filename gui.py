"""
gui.py - Live control dashboard for the DNS Caching Forwarder (opens in your web browser).

    python gui.py                 # starts the dashboard and opens http://127.0.0.1:8765
    python gui.py --no-browser    # do not open the browser automatically
    python gui.py --port-shift 1  # use ports 5354/5302/5303 if the default ones are busy

What it is
----------
A small web server written with Python's standard library (http.server). It runs the SAME
forwarder, cache and test servers as the command-line version INSIDE this process and shows them
live in a browser page (gui_web/index.html, plain HTML + JavaScript, nothing to install):

  * start / stop the primary server, backup server and forwarder with one click
  * sliders for upstream delay and packet loss, TTL, change a record's IP live
  * live statistics, response-time chart, "who answered" bars, query table, event log
  * an animated diagram of the path every query takes (cache / primary / backup)
  * one-click demos: cache speed-up, failover + recovery, 50 simultaneous clients
  * runs the objective checker (O1-O6) and the experiments and shows graphs and tables

Because the browser is only the "screen", all DNS work still happens in the Python code of this
project (forwarder.py, cache.py, test_server.py ...). It also writes logs/queries.csv, so
`python stats_cli.py --watch 2` works at the same time.

Safety: the server listens on 127.0.0.1 only, rejects foreign Host headers (DNS-rebinding) and
requires a custom header on every action (so other web pages cannot control it).
"""

import argparse
import json
import mimetypes
import random
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections import Counter, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from dnslib import DNSRecord, QTYPE, RCODE

import config
from forwarder import DNSForwarder
from logger import QueryLogger
from stats_cli import percentile
from test_server import TestDNSServer

WEB_DIR = config.PROJECT_ROOT / "gui_web"
HTTP_HOST = "127.0.0.1"


class Cancelled(Exception):
    """Raised inside a demo when the user presses Stop demo."""


class App:
    """All state of the dashboard: servers, forwarder, counters, event buffers, background jobs."""

    def __init__(self, shift: int = 0):
        self.fwd_port = config.FORWARDER_PORT + shift
        self.pri_port = config.PRIMARY_PORT + shift
        self.bak_port = config.BACKUP_PORT + shift
        self.shift = shift
        self.servers = {"primary": TestDNSServer("PRIMARY", self.pri_port, delay_ms=50, ttl=30),
                        "backup": TestDNSServer("BACKUP", self.bak_port, delay_ms=50, ttl=30)}
        self.fwd: DNSForwarder | None = None
        self.opts = {"cache": True, "coalesce": True}

        self.lock = threading.RLock()
        self.session = str(time.time_ns())
        self.seq = 0                                   # sequence number of the newest query row
        self.rows: deque = deque(maxlen=800)           # recent query rows
        self.log_seq = 0
        self.logs: deque = deque(maxlen=400)           # event log lines
        self.counts = Counter()                        # HIT / MISS / FAIL / REFUSED
        self.by_upstream = Counter()                   # CACHE / PRIMARY / BACKUP / NONE
        self.times: deque = deque(maxlen=20000)        # ms of all non-REFUSED queries
        self.by_client: dict = {}                      # "ip:port" -> row (to label the query console result)
        self.view_id = 0
        self._mseen = 0                                # manager events already turned into log lines
        self.job = {"name": "", "running": False, "lines": [], "exit": None}
        self.demo = {"name": "", "running": False}
        self._cancel = threading.Event()
        self._stop = threading.Event()
        threading.Thread(target=self._pump, name="gui-pump", daemon=True).start()

    # ------------------------------------------------------------------ logging helpers
    def say(self, kind: str, text: str) -> None:
        """Add a line to the event log. kind: info | good | warn | bad | demo"""
        with self.lock:
            self.log_seq += 1
            self.logs.append({"id": self.log_seq, "t": time.strftime("%H:%M:%S"), "kind": kind,
                              "text": text, "qseq": self.seq})

    # ------------------------------------------------------------------ pump: forwarder events -> rows
    def _pump(self) -> None:
        while not self._stop.is_set():
            fwd = self.fwd
            if fwd is not None:
                for ev in fwd.pop_events():
                    _t, client, name, qtype, result, upstream, ms = ev
                    wall = time.time() - (time.perf_counter() - _t)       # when the query really finished
                    with self.lock:
                        if fwd is not self.fwd:
                            continue
                        self.seq += 1
                        row = {"seq": self.seq, "at": wall, "t": time.strftime("%H:%M:%S", time.localtime(wall)) + f".{int(wall * 1000) % 1000:03d}",
                               "client": client, "name": name, "type": qtype, "result": result,
                               "upstream": upstream, "ms": round(ms, 3)}
                        self.rows.append(row)
                        self.counts[result] += 1
                        self.by_upstream[upstream] += 1
                        if result != config.RESULT_REFUSED:
                            self.times.append(ms)
                        self.by_client[client] = row
                        if len(self.by_client) > 400:
                            self.by_client.pop(next(iter(self.by_client)))
                with self.lock:
                    mevents = list(fwd.manager.events)
                    for _t, kind in mevents[self._mseen:]:
                        if kind == "PRIMARY_DOWN":
                            self.say("bad", "PRIMARY marked DOWN after 3 consecutive timeouts - new queries go to the BACKUP")
                        else:
                            self.say("good", "Health probe answered - PRIMARY is UP again, switching back")
                    self._mseen = len(mevents)
            time.sleep(0.12)

    # ------------------------------------------------------------------ starting / stopping
    def start_server(self, role: str) -> None:
        srv = self.servers[role]
        if srv.is_running():
            return
        srv.start()
        self.say("info", f"{role.upper()} test server started on UDP {srv.port}")

    def stop_server(self, role: str) -> None:
        srv = self.servers[role]
        if not srv.is_running():
            return
        srv.stop()
        self.say("warn", f"{role.upper()} test server STOPPED - the port is silent now")

    def start_forwarder(self) -> None:
        if self.fwd is not None:
            return
        config.ensure_dirs()
        upstreams = [("PRIMARY", config.HOST, self.pri_port), ("BACKUP", config.HOST, self.bak_port)]
        fwd = DNSForwarder(config.HOST, self.fwd_port, upstreams, cache_enabled=self.opts["cache"],
                           coalesce=self.opts["coalesce"], query_logger=QueryLogger(config.QUERY_LOG_PATH),
                           state_path=config.STATE_PATH, record_events=True)
        fwd.start()                                     # may raise OSError (port busy)
        with self.lock:
            self.fwd = fwd
            self._mseen = 0
            self.reset_view()
        self.say("info", f"Forwarder started on UDP {self.fwd_port} (cache {'ON' if self.opts['cache'] else 'OFF'}, "
                         f"coalescing {'ON' if self.opts['coalesce'] else 'OFF'})")

    def stop_forwarder(self) -> None:
        fwd = self.fwd
        if fwd is None:
            return
        with self.lock:
            self.fwd = None
        fwd.stop()
        self.say("warn", "Forwarder stopped")

    def shutdown(self) -> None:
        self._stop.set()
        self._cancel.set()
        self.stop_forwarder()
        for role in self.servers:
            self.servers[role].stop()

    # ------------------------------------------------------------------ one client query
    def query(self, name: str, qtype: str = "A", timeout: float = 6.0) -> dict:
        """Send ONE query to the forwarder like dig would, and describe the result."""
        name = name.strip().rstrip(".")
        out = {"name": name, "type": qtype, "ok": False}
        request = DNSRecord.question(name, qtype)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        client = None
        try:
            sock.bind((config.HOST, 0))
            client = f"{config.HOST}:{sock.getsockname()[1]}"
            with self.lock:
                self.by_client.pop(client, None)   # ephemeral ports may be reused
            t0 = time.perf_counter()
            sock.sendto(request.pack(), (config.HOST, self.fwd_port))
            while True:
                sock.settimeout(max(0.001, timeout - (time.perf_counter() - t0)))
                data, source = sock.recvfrom(config.MAX_UDP_SIZE)
                if time.perf_counter() - t0 > timeout:
                    raise socket.timeout
                if source != (config.HOST, self.fwd_port):
                    continue
                reply = DNSRecord.parse(data)
                if (reply.header.qr and reply.header.id == request.header.id
                        and len(reply.questions) == 1 and reply.q.qname == request.q.qname
                        and reply.q.qtype == request.q.qtype and reply.q.qclass == request.q.qclass):
                    break
            ms = (time.perf_counter() - t0) * 1000
        except socket.timeout:
            out.update(error="no reply (timeout)", ms=round((time.perf_counter() - t0) * 1000, 1))
            return out
        except OSError as exc:
            out.update(error=f"cannot reach the forwarder: {exc}")
            return out
        finally:
            sock.close()
        out.update(ok=True, ms=round(ms, 3), rcode=RCODE[reply.header.rcode], id=request.header.id, reply_id=reply.header.id,
                   answers=[{"name": str(rr.rname).rstrip("."), "type": QTYPE[rr.rtype], "ttl": rr.ttl,
                             "data": str(rr.rdata)} for rr in reply.rr])
        expected = self.servers["primary"].get_record(name, qtype)
        out["matches_zone"] = (expected is not None and [a["data"] for a in out["answers"]] == [expected]) \
            if out["answers"] else None
        for _ in range(25):                              # wait up to 0.5 s for the forwarder's own record
            with self.lock:
                row = self.by_client.get(client)
                if row and row["name"].lower() == name.lower() and row["type"] == qtype:
                    out.update(result=row["result"], upstream=row["upstream"], seq=row["seq"])
                    # Enrich dashboard client responses without altering the DNS packet or CSV.
                    row["response"] = dict(out)
                    break
            time.sleep(0.02)
        return out

    # ------------------------------------------------------------------ settings actions
    def set_record(self, name: str, ip: str) -> str:
        rtype = "A"
        for srv in self.servers.values():
            rtype = srv.set_record(name, ip)
        self.say("info", f"Record changed on BOTH servers: {name} {rtype} -> {ip}  (a cached answer keeps the old IP until its TTL ends)")
        return rtype

    def set_ttl(self, ttl: int) -> None:
        for srv in self.servers.values():
            srv.set_ttl(ttl)
        self.say("info", f"Answer TTL set to {ttl} s on both servers (affects answers fetched from now on)")

    def set_options(self, cache: bool, coalesce: bool) -> None:
        self.opts = {"cache": cache, "coalesce": coalesce}
        if self.fwd is not None:
            self.stop_forwarder()
            self.start_forwarder()

    def reset_view(self) -> None:
        with self.lock:
            self.rows.clear()
            self.by_client.clear()
            self.view_id += 1
            self.counts.clear()
            self.by_upstream.clear()
            self.times.clear()
            self.seq += 1
        self.say("info", "Statistics view reset")

    # ------------------------------------------------------------------ demos
    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self._check_cancel()
            time.sleep(0.05)

    def _ensure_running(self) -> None:
        self.start_server("primary")
        self.start_server("backup")
        self.start_forwarder()

    def _demo_query(self, name: str, qtype: str = "A", fresh: bool = False) -> dict:
        self._check_cancel()
        if fresh and self.fwd is not None and self.fwd.cache is not None:
            self.fwd.cache.clear()                      # force a real upstream lookup for the demo
        res = self.query(name, qtype)
        if res.get("ok"):
            ans = res["answers"][0]["data"] if res["answers"] else "-"
            self.say("demo", f"{name} {qtype} -> {ans}   {res['ms']:.1f} ms   {res.get('result', '?')} via {res.get('upstream', '?')}")
        else:
            self.say("bad", f"{name} {qtype} -> {res.get('error')}")
        return res

    def run_demo(self, which: str) -> None:
        if self.demo["running"]:
            return
        if which not in ("cache", "failover"):
            raise ValueError("Unknown demonstration")
        self._cancel.clear()
        self.demo = {"name": which, "running": True}
        target = {"failover": self._demo_failover, "cache": self._demo_cache}[which]
        threading.Thread(target=self._demo_wrapper, args=(target,), daemon=True).start()

    def stop_demo(self) -> None:
        self._cancel.set()

    def _demo_wrapper(self, fn) -> None:
        try:
            fn()
        except Cancelled:
            self.say("warn", "Demo cancelled")
        except Exception as exc:                          # show problems instead of dying silently
            self.say("bad", f"Demo error: {type(exc).__name__}: {exc}")
        finally:
            try:
                if not self.servers["primary"].is_running():
                    self.servers["primary"].start()
            except OSError:
                pass
            self.demo = {"name": "", "running": False}

    def _demo_cache(self) -> None:
        self._ensure_running()
        self.servers["primary"].set_delay_ms(50)
        self.say("demo", "CACHE DEMO - upstream delay set to 50 ms. First query = MISS (asks upstream), the next ones = HIT (from the cache, TTL counts down).")
        if self.fwd.cache is not None:
            self.fwd.cache.clear()
        else:
            self.say("warn", "The cache is switched OFF, so every query will be a MISS. Turn it on to see the speed-up.")
        for _ in range(6):
            self._demo_query("test5.lab")
            self._sleep(0.8)
        self.say("info", "Cache demo finished. Compare the measured miss and hit times in query history.")

    def _demo_failover(self) -> None:
        self._ensure_running()
        if self.fwd.manager.primary_down():
            self.say("warn", "Wait for the next health probe to restore primary routing, then retry.")
            return
        pri, bak = self.servers["primary"], self.servers["backup"]
        pri.set_delay_ms(20)
        bak.set_delay_ms(60)
        pri.set_loss(0)
        bak.set_loss(0)
        names = config.test_domains()
        n = 0

        def nxt():
            nonlocal n
            n += 1
            return names[n % len(names)]

        self.say("demo", "FAILOVER DEMO - primary 20 ms, backup 60 ms. Every query goes upstream (cache cleared before each).")
        for _ in range(5):
            self._demo_query(nxt(), fresh=True)
            self._sleep(0.5)
        self.say("warn", "Stopping the PRIMARY now ... (watch the first query: it waits 1 s, retries 1 s, then the backup answers)")
        self.stop_server("primary")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            self._demo_query(nxt(), fresh=True)
            if self.fwd.manager.primary_down():
                break
        for _ in range(5):
            self._demo_query(nxt(), fresh=True)
            self._sleep(0.5)
        self.say("warn", "Restarting the PRIMARY ... the health probe (every 10 s) will notice and switch back.")
        self.start_server("primary")
        deadline = time.monotonic() + config.HEALTH_PROBE_INTERVAL_S + 8
        while time.monotonic() < deadline and self.fwd.manager.primary_down():
            self._demo_query(nxt(), fresh=True)
            self._sleep(0.5)
        for _ in range(4):
            self._demo_query(nxt(), fresh=True)
            self._sleep(0.5)
        self.say("info", "Failover demo finished. Review the response path and failure count.")

    def run_burst(self, clients: int = 50, per_client: int = 20) -> None:
        if self.demo["running"]:
            return
        self._cancel.clear()
        self.demo = {"name": "burst", "running": True}
        threading.Thread(target=self._demo_wrapper, args=(lambda: self._burst(clients, per_client),), daemon=True).start()

    def _burst(self, clients: int, per_client: int) -> None:
        self._ensure_running()
        self.say("demo", f"BURST - {clients} clients start at the same moment, {per_client} queries each")
        names = config.test_domains()
        results = []
        barrier = threading.Barrier(clients + 1)

        def worker(i):
            rng = random.Random(i)
            barrier.wait()
            for _ in range(per_client):
                if self._cancel.is_set():
                    return
                nm = rng.choices(names, weights=[1 / (k + 1) for k in range(len(names))])[0]
                qt = "A" if rng.random() < 0.7 else "AAAA"
                r = self.query(nm, qt, timeout=5)
                good = r.get("ok") and r.get("matches_zone")
                results.append((bool(good), r.get("ms", 0)))

        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(clients)]
        for t in threads:
            t.start()
        t0 = time.perf_counter()
        barrier.wait()
        for t in threads:
            t.join()
        wall = time.perf_counter() - t0
        self._check_cancel()
        wrong = sum(1 for ok, _ in results if not ok)
        avg = sum(ms for _, ms in results) / max(1, len(results))
        self.say("good" if wrong == 0 and len(results) == clients * per_client else "bad",
                 f"Burst finished: {len(results)} queries, {wrong} wrong/missing, average {avg:.1f} ms, "
                 f"{len(results) / wall:.0f} queries/s")

    # ------------------------------------------------------------------ background jobs (checker, experiments)
    def run_job(self, kind: str) -> str | None:
        if self.job["running"]:
            return "a job is already running"
        scripts = {
            "verify": [[sys.executable, "-u", "experiments/verify_objectives.py"]],
            "quick": [[sys.executable, "-u", "experiments/run_experiments.py", "--quick"],
                      [sys.executable, "-u", "experiments/plot_results.py"]],
            "plot": [[sys.executable, "-u", "experiments/plot_results.py"]],
        }
        if kind not in scripts:
            return "unknown job"
        cmds = scripts[kind]
        if self.shift:
            for c in cmds:
                if "plot_results" not in c[-1]:
                    c += ["--port-shift", str(self.shift)]
        with self.lock:
            self.job = {"name": kind, "running": True, "lines": [], "exit": None}
        threading.Thread(target=self._job_thread, args=(kind, cmds), daemon=True).start()
        return None

    def _job_thread(self, kind: str, cmds: list) -> None:
        def out(line):
            with self.lock:
                self.job["lines"].append(line.rstrip("\n"))
                del self.job["lines"][:-4000]

        was = {"primary": self.servers["primary"].is_running(), "backup": self.servers["backup"].is_running(),
               "fwd": self.fwd is not None}
        code = 0
        try:
            if kind != "plot":
                out("(the dashboard's servers are paused while this runs - the job needs the same ports)")
                self.stop_forwarder()
                for r in self.servers:
                    self.stop_server(r)
            for cmd in cmds:
                out("$ " + " ".join(Path(c).name if i == 0 else c for i, c in enumerate(cmd)))
                proc = subprocess.Popen(cmd, cwd=str(config.PROJECT_ROOT), stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, bufsize=1)
                for line in proc.stdout:
                    out(line)
                code = proc.wait()
                if code and len(cmds) > 1:                  # experiments failed: skip plotting
                    break
        except Exception as exc:
            out(f"job error: {exc}")
            code = 1
        finally:
            for role in ("primary", "backup"):
                if was[role]:
                    try:
                        self.start_server(role)
                    except OSError:
                        pass
            if was["fwd"]:
                try:
                    self.start_forwarder()
                except OSError:
                    pass
            with self.lock:
                self.job["running"] = False
                self.job["exit"] = code
            self.say("good" if code == 0 else "bad", f"Job '{kind}' finished (exit code {code})")

    # ------------------------------------------------------------------ state for the page
    def snapshot(self, since_q: int, since_log: int, since_job: int) -> dict:
        fwd = self.fwd
        with self.lock:
            counts = dict(self.counts)
            times = list(self.times)
            total = sum(counts.values())
            lookups = counts.get("HIT", 0) + counts.get("MISS", 0) + counts.get("FAIL", 0)
            m = fwd.manager.snapshot() if fwd else None
            if fwd and fwd.cache is not None:
                fwd.cache.purge_expired()
            cache = fwd.cache.stats() if (fwd and fwd.cache is not None) else None
            state = {
                "servers": {r: {"running": s.is_running(), "port": s.port, **s.settings(), **s.stats()}
                            for r, s in self.servers.items()},
                "forwarder": {"running": fwd is not None, "port": self.fwd_port, **self.opts,
                              "cache_enabled": self.opts["cache"],
                              "active": m["active"] if m else None,
                              "primary_down": m["down"] if m else False,
                              "upstream_sent": m["sent"] if m else {}, "probes": m["probes"] if m else 0,
                              "mismatch": m["mismatch"] if m else 0, "timeouts": m["timeouts"] if m else 0,
                              "failovers": m["failovers"] if m else 0,
                              "coalesced": fwd.coalesced if fwd else 0,
                              "cache": cache},
                "stats": {"total": total, "counts": counts, "by_upstream": dict(self.by_upstream),
                          "hit_ratio": counts.get("HIT", 0) / lookups if lookups else 0.0,
                          "avg_ms": sum(times) / len(times) if times else 0.0,
                          "median_ms": percentile(times, 50), "p95_ms": percentile(times, 95)},
                "rows": [dict(r) for r in self.rows if r["seq"] > since_q],
                "seq": self.seq, "view_id": f"{self.session}-{self.view_id}", "now": time.time(),
                "recent": [dict(r) for r in list(self.rows)[-10:]],
                "logs": [l for l in self.logs if l["id"] > since_log],
                "log_seq": self.log_seq,
                "demo": self.demo,
                "job": {"name": self.job["name"], "running": self.job["running"], "exit": self.job["exit"],
                        "lines": self.job["lines"][since_job:], "n": len(self.job["lines"])},
            }
        return state


# ======================================================================
# HTTP layer
# ======================================================================
def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "DNSForwarderGUI/1.0"

        def log_message(self, *args):                    # keep the terminal quiet
            pass

        # ---- helpers
        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200) -> None:
            self._send(code, json.dumps(obj).encode("utf-8"))

        # ---- GET
        def do_GET(self):
            if not self._host_ok():
                return self._json({"error": "bad host"}, 403)
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                return self._send(200, (WEB_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            if url.path in ("/dashboard.js", "/dashboard.css"):
                mime = "text/javascript" if url.path.endswith(".js") else "text/css"
                return self._send(200, (WEB_DIR / url.path[1:]).read_bytes(), mime + "; charset=utf-8")
            if url.path == "/api/state":
                q = parse_qs(url.query)
                num = lambda k: int((q.get(k) or ["0"])[0])
                return self._json(app.snapshot(num("q"), num("l"), num("j")))
            if url.path == "/api/results":
                files = sorted(p.name for p in config.RESULTS_DIR.glob("*") if p.suffix in (".png", ".md", ".csv"))
                return self._json({"files": files})
            if url.path.startswith("/results/"):
                target = (config.RESULTS_DIR / Path(unquote(url.path[len("/results/"):])).name)
                if target.is_file() and target.suffix in (".png", ".md", ".csv"):
                    ctype = mimetypes.guess_type(target.name)[0] or "text/plain"
                    return self._send(200, target.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith("text") else ""))
            self._json({"error": "not found"}, 404)

        # ---- POST /api/action
        def do_POST(self):
            if not self._host_ok() or self.headers.get("X-DNS-GUI") != "1":
                return self._json({"error": "forbidden"}, 403)
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                self._json(handle_action(app, body))
            except OSError as exc:
                app.say("bad", f"Error: {exc}  (is the port already in use?)")
                self._json({"ok": False, "error": str(exc)})
            except (ValueError, KeyError, TypeError) as exc:
                self._json({"ok": False, "error": f"bad request: {exc}"}, 400)

    return Handler


def handle_action(app: App, req: dict) -> dict:
    act = req.get("action")
    role = req.get("role")
    if app.job["running"] or (app.demo["running"] and act != "demo_stop"):
        return {"ok": False, "error": "Wait for the current run to finish."}
    if act == "server_toggle":
        (app.stop_server if app.servers[role].is_running() else app.start_server)(role)
    elif act == "server_set":
        srv = app.servers[role]
        if "delay" in req:
            srv.set_delay_ms(float(req["delay"]))
        if "loss" in req:
            srv.set_loss(min(1.0, max(0.0, float(req["loss"]))))
    elif act == "set_ttl":
        app.set_ttl(int(req["ttl"]))
    elif act == "forwarder_toggle":
        (app.stop_forwarder if app.fwd is not None else app.start_forwarder)()
    elif act == "options":
        app.set_options(bool(req["cache"]), bool(req["coalesce"]))
    elif act == "clear_cache":
        if app.fwd is not None and app.fwd.cache is not None:
            app.fwd.cache.clear()
            app.say("info", "Cache cleared")
    elif act == "reset_view":
        app.reset_view()
    elif act == "set_record":
        name = str(req["name"]).strip().lower()
        if not name.endswith(".lab"):
            return {"ok": False, "error": "use one of the test names, e.g. test3.lab"}
        app.set_record(name, str(req["ip"]).strip())
    elif act == "query":
        if app.fwd is None:
            return {"ok": False, "error": "Start the forwarder in Settings first."}
        qtype = str(req.get("type", "A")).upper()
        if qtype not in ("A", "AAAA", "MX"):
            raise ValueError("Choose A, AAAA or MX")
        return app.query(str(req["name"]), qtype)
    elif act == "demo":
        app.run_demo(req["which"])
    elif act == "burst":
        app.run_burst()
    elif act == "demo_stop":
        app.stop_demo()
    elif act == "job":
        err = app.run_job(req["kind"])
        if err:
            return {"ok": False, "error": err}
    else:
        return {"ok": False, "error": "unknown action"}
    return {"ok": True}


def main() -> int:
    ap = argparse.ArgumentParser(description="Live dashboard for the DNS caching forwarder.")
    ap.add_argument("--http-port", type=int, default=8765, help="port of the dashboard page (default 8765)")
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser automatically")
    ap.add_argument("--port-shift", type=int, default=0, help="add N to the DNS ports (5353/5301/5302)")
    ap.add_argument("--no-autostart", action="store_true", help="do not start servers and forwarder at launch")
    a = ap.parse_args()

    config.ensure_dirs()
    app = App(a.port_shift)
    if not a.no_autostart:
        try:
            app.start_server("primary")
            app.start_server("backup")
            app.start_forwarder()
        except OSError as exc:
            print(f"Could not start everything: {exc}\n"
                  f"If UDP 5353 is busy (macOS mDNS), run:  python gui.py --port-shift 1", file=sys.stderr)
    try:
        httpd = ThreadingHTTPServer((HTTP_HOST, a.http_port), make_handler(app))
    except OSError as exc:
        print(f"Cannot open the dashboard on port {a.http_port}: {exc}  (try --http-port 8766)", file=sys.stderr)
        app.shutdown()
        return 1
    url = f"http://{HTTP_HOST}:{a.http_port}/"
    print(f"Dashboard running at {url}   (Ctrl+C to quit)")
    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        app.shutdown()
        print("\nDashboard stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
