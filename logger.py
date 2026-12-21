"""
logger.py - Thread-safe CSV query log (F9) and the shared "state file" (feeds F10).

Query log  (logs/queries.csv) - ONE line per query:
    time, client, name, type, result, upstream, response_time_ms

    time              local time with milliseconds, e.g. 2026-11-28T23:37:01.123
    client            "ip:port" of the client that asked
    name / type       the question, e.g. test5.lab / A
    result            HIT | MISS | FAIL   (+ REFUSED for unsupported types, F2)
    upstream          PRIMARY | BACKUP for a MISS, CACHE for a HIT, NONE otherwise
    response_time_ms  time from "query received" to "reply sent", in milliseconds

State file (logs/forwarder_state.json) - a tiny JSON snapshot that the forwarder
rewrites whenever something changes. It holds what cannot be derived from the log:
active upstream, upstream query counts, number of mismatched replies dropped...
The stats CLI reads it. It is written atomically (temp file + os.replace) so a
reader never sees a half-written file.
"""

import csv
import json
import os
import threading
from datetime import datetime
from pathlib import Path

import config


class QueryLogger:
    """Append-only CSV logger. log() may be called from many threads at once."""

    def __init__(self, path=config.QUERY_LOG_PATH, truncate: bool = False):
        """
        path     : CSV file to write
        truncate : True  -> start a fresh file (used by experiments for clean runs)
                   False -> append to an existing log
        """
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        needs_header = truncate or not self.path.exists() or self.path.stat().st_size == 0
        self._file = open(self.path, "w" if truncate else "a", newline="", encoding="utf-8")
        self._writer = csv.writer(self._file)
        self._lock = threading.Lock()
        self._closed = False
        if needs_header:
            self._writer.writerow(config.LOG_COLUMNS)
            self._file.flush()

    def log(self, client: str, name: str, qtype: str, result: str,
            upstream: str, response_time_ms: float) -> None:
        """Write one line. The lock keeps lines from different threads from mixing."""
        timestamp = datetime.now().isoformat(timespec="milliseconds")   # computed outside the lock
        row = [timestamp, client, str(name).rstrip("."), qtype, result, upstream,
               f"{response_time_ms:.3f}"]
        with self._lock:
            if self._closed:
                return                       # a late thread during shutdown: ignore quietly
            self._writer.writerow(row)
            self._file.flush()               # flush each line so the stats CLI sees it live

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def read_log(path=config.QUERY_LOG_PATH) -> list[dict]:
    """
    Read the query log into a list of dicts (response_time_ms becomes a float).
    A missing file gives []. A half-written last line is skipped.
    """
    path = Path(path)
    if not path.exists():
        return []
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            try:
                row["response_time_ms"] = float(row["response_time_ms"])
                rows.append(row)
            except (TypeError, ValueError, KeyError):
                continue
    return rows


def write_state(state: dict, path=config.STATE_PATH) -> None:
    """Atomically replace the state file with `state` (a JSON-serialisable dict)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, path)                # atomic swap
    except OSError:
        # On Windows the swap can fail while the stats CLI has the file open.
        # The next update will succeed, so just skip this one.
        try:
            tmp.unlink()
        except OSError:
            pass


def read_state(path=config.STATE_PATH) -> dict | None:
    """Return the state dict, or None if the file is missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
