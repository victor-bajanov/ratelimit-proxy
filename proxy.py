#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# ///
"""Always-on logging proxy for api.anthropic.com.

Forwards every request verbatim and records two things to SQLite:

  * ratelimit  - the `anthropic-ratelimit-unified-*` response headers, which are
                 the authoritative 5h / 7d plan utilisation signal. Deduped, so
                 a row appears only when the signal actually moves.
  * requests   - per-request model + token usage, sniffed out of the response
                 without disturbing the stream.

A third table, claude_usage, holds the claude.ai usage page's own meters: the
model-scoped weekly meter and the week's split by surface, which the API
headers do not carry. The browser extension in usage-extension/ POSTs them to
/__proxy/claude-usage on the plain listener; nothing on claude.ai is proxied.

A fourth, prompts, is off unless config.json asks for it: whole request bodies
for the models it names, to see what a mystery request is. The running proxy
picks up edits to that file without a restart.

Credentials (Authorization / x-api-key / cookies) are forwarded but never
logged, and only loopback clients are served.

It gets into the path by *impersonating* api.anthropic.com rather than by
being pointed at: an /etc/hosts entry sends the name to 127.0.0.1, and the
proxy answers on :443 with a certificate signed by a locally trusted CA. That
matters because Claude Code disables Remote Control whenever ANTHROPIC_BASE_URL
names a host other than api.anthropic.com; here the base URL stays untouched.

The catch is that the proxy cannot use the system resolver to find its own
upstream, since /etc/hosts now points the name at the proxy. It asks the
configured nameservers over UDP directly and connects to the real address with
SNI and Host intact.

Design rule: fail open. This process sits in front of every Claude Code
request, so a logging bug must never cost you a session. Every record path is
wrapped, writes go to a bounded queue drained by a background thread, and a
full queue drops samples rather than blocking the proxy.

    uv run proxy.py serve                 # run in foreground
    uv run proxy.py cert                  # create / renew the CA and leaf
    uv run proxy.py trust                 # print the keychain + hosts commands
    uv run proxy.py install               # install + start the launchd agent
    uv run proxy.py status                # agent state, health, latest signal
    uv run proxy.py history --days 7      # utilisation over time
    uv run proxy.py usage --days 7        # tokens + credits by model
    uv run proxy.py prompts               # bodies captured per config.json

The plain-HTTP listener on 127.0.0.1:8787 stays up as a fallback, so
ANTHROPIC_BASE_URL still works if the intercept is ever backed out.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import fnmatch
import http.client
import ipaddress
import json
import json.scanner
import math
import os
import plistlib
import queue
import re
import resource
import secrets
import select
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UPSTREAM_HOST = "api.anthropic.com"
DEFAULT_PORT = 8787
DEFAULT_TLS_PORT = 443
LABEL = "id.bajanov.claude-ratelimit-proxy"
DATA_DIR = Path(os.environ.get("CLAUDE_RATELIMIT_DIR",
                               Path.home() / ".claude" / "ratelimit-proxy"))
DB_PATH = DATA_DIR / "ratelimit.db"
CONFIG_PATH = DATA_DIR / "config.json"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
SELF = Path(__file__).resolve()

# TLS material for impersonating the upstream host.
CERT_DIR = DATA_DIR / "tls"
CA_KEY, CA_CERT = CERT_DIR / "ca.key", CERT_DIR / "ca.pem"
LEAF_KEY, LEAF_CERT = CERT_DIR / "leaf.key", CERT_DIR / "leaf.pem"
CA_SUBJECT = "claude-ratelimit-proxy local CA"
CA_DAYS = 3650
# Apple caps TLS server certs at 398 days even under a locally added root, so
# the leaf is short-lived and renewed automatically on startup.
LEAF_DAYS = 397
RENEW_WITHIN = 30 * 86400
HOSTS_PATH = Path("/etc/hosts")
HOSTS_MARK = "# claude-ratelimit-proxy"
SYSTEM_KEYCHAIN = "/Library/Keychains/System.keychain"
OPENSSL = shutil.which("openssl") or "/usr/bin/openssl"

# Headers we never write anywhere, even by accident.
SECRET = re.compile(r"(authorization|api-key|cookie|token|secret)", re.I)
# Headers worth keeping: anything that smells like quota signal.
KEEP = re.compile(r"(ratelimit|rate-limit|unified|quota|retry-after)", re.I)
# Per-hop headers, plus framing headers we regenerate ourselves. accept-encoding
# is dropped so upstream replies in identity and usage stays sniffable.
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "host",
       "accept-encoding", "content-length"}
# The same for responses, less content-length: a reply's length is relayed
# as it came, since the relay copies the body byte for byte. Only a request's
# is regenerated (by http.client). Dropping it here left a fixed-length reply
# with no framing at all, and a keep-alive client waiting for a close.
RESPONSE_HOP = HOP - {"content-length"}

# API list price, $/Mtok: (input, output).
LIST_PRICE = {"claude-fable-5": (10, 50), "claude-fable-5-1": (10, 50),
              "claude-mythos-5-1": (10, 50),
              "claude-fable-5-2": (8, 40), "claude-mythos-5-2": (8, 40),
              "claude-opus-5-6": (4, 20), "claude-opus-5-5": (4, 20),
              "claude-opus-5": (5, 25),
              "claude-opus-4-8": (5, 25), "claude-opus-4-7": (5, 25),
              "claude-sonnet-5-6": (2, 10), "claude-sonnet-5-5": (2, 10),
              "claude-sonnet-5": (2, 10),
              "claude-sonnet-4-6": (3, 15), "claude-haiku-4-5-20251001": (1, 5),
              "claude-haiku-4-5": (1, 5), "claude-haiku-5-5": (0.1, 0.5)}
# Credits per Mtok, mirroring sched.py: list price, except Opus 5.5, metered
# at 0.60x list. Fitted at 0.58x on 16 Oct 2026 against Mythos 5.1 (full list,
# like Fable) on the same meters and against the Fable-scoped meter, which is
# half the weekly cap; the first Max 5x week run to the cap (28 Oct) read
# 0.61x. 0.60 is the round figure both sit beside.
# Opus 5.6 at 0.60x is provisional: assumed to match 5.5, not yet fitted.
PRICE = {**LIST_PRICE, "claude-opus-5-6": (2.4, 12),
         "claude-opus-5-5": (2.4, 12)}
# Models priced higher once the prompt (input + cache writes + cache reads)
# passes a size: model -> (prompt tokens, $/Mtok in, $/Mtok out).
LONG_PROMPT_PRICE = {"claude-haiku-5-5": (100_000, 0.5, 2.5)}
# Spells when plan usage of every model counts at a fraction of its usual rate:
# (start, end, rate), end exclusive. Holiday 2026: 21 Dec 11:00 to 3 Jan 16:00
# PT, support.claude.com/en/articles/19096155 (may be ended early).
PROMOS = (
    (int(datetime(2026, 12, 21, 19, tzinfo=timezone.utc).timestamp()),
     int(datetime(2027, 1, 4, 0, tzinfo=timezone.utc).timestamp()), 0.5),
)


def promo_rate(ts: float | None) -> float:
    """The fraction of its usual rate that usage at `ts` counts for."""
    return next((rate for start, end, rate in PROMOS
                 if ts is not None and start <= ts < end), 1)


def credits(model: str, inp: int, out: int, cache_write: int,
            cache_read: int = 0, at: float | None = None) -> int:
    """Plan credits for one request. Unknown models cost nothing we can price.

    Cache reads are free; they count only toward a long-prompt price tier. `at`
    is when the request ran, for any promo in force; without it, no promo."""
    price = PRICE.get(model)
    if not price:
        return 0
    pin, pout = price
    tier = LONG_PROMPT_PRICE.get(model)
    if tier and inp + cache_write + cache_read > tier[0]:
        pin, pout = tier[1], tier[2]
    return math.ceil(((inp + cache_write) * pin * 2 / 15 + out * pout * 2 / 15)
                     * promo_rate(at))


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS ratelimit (
    id                   INTEGER PRIMARY KEY,
    ts                   INTEGER NOT NULL,
    status               TEXT,
    five_h_status        TEXT,
    five_h_utilization   REAL,
    five_h_reset         INTEGER,
    seven_d_status       TEXT,
    seven_d_utilization  REAL,
    seven_d_reset        INTEGER,
    opus_status          TEXT,
    opus_utilization     REAL,
    opus_reset           INTEGER,
    representative_claim TEXT,
    overage_status       TEXT,
    fallback_percentage  REAL,
    retry_after          INTEGER,
    extra                TEXT,
    request_id           TEXT
);
CREATE INDEX IF NOT EXISTS ratelimit_ts ON ratelimit(ts);

CREATE TABLE IF NOT EXISTS requests (
    id                    INTEGER PRIMARY KEY,
    ts                    INTEGER NOT NULL,
    path                  TEXT,
    http_status           INTEGER,
    request_id            TEXT UNIQUE,
    model                 TEXT,
    input_tokens          INTEGER,
    output_tokens         INTEGER,
    cache_creation_tokens INTEGER,
    cache_read_tokens     INTEGER,
    stop_reason           TEXT,
    duration_ms           INTEGER,
    thinking_tokens       INTEGER,  -- part of output_tokens; NULL when not reported
    session_id            TEXT,     -- Claude Code's X-Claude-Code-Session-Id
    app                   TEXT      -- its x-app: cli, or cli-bg for background calls
);
CREATE INDEX IF NOT EXISTS requests_ts ON requests(ts);

-- The claude.ai usage page, one row per change. Utilisations are fractions
-- like the ratelimit table, though the page only ever reports whole percents.
CREATE TABLE IF NOT EXISTS claude_usage (
    id                    INTEGER PRIMARY KEY,
    ts                    INTEGER NOT NULL,
    org_id                TEXT,
    five_h_utilization    REAL,
    five_h_reset          INTEGER,
    seven_d_utilization   REAL,
    seven_d_reset         INTEGER,
    scoped                TEXT,     -- JSON {model display name: weekly fraction}
    breakdown             TEXT,     -- JSON, seven_day_breakdown verbatim
    raw                   TEXT      -- the whole payload, for what this misses
);
CREATE INDEX IF NOT EXISTS claude_usage_ts ON claude_usage(ts);

-- Request bodies for the models config.json names, off unless asked for.
-- Joins requests on request_id, which is NULL when upstream sent none. The
-- body is the request as sent, cut at `max_bytes` (truncated = 1) and then
-- compressed per `encoding`; `bytes` is its size before either. Never headers.
CREATE TABLE IF NOT EXISTS prompts (
    id                    INTEGER PRIMARY KEY,
    ts                    INTEGER NOT NULL,
    request_id            TEXT,
    path                  TEXT,
    model                 TEXT,
    bytes                 INTEGER,
    truncated             INTEGER,
    encoding              TEXT,     -- 'zlib', or 'identity'
    body                  BLOB
);
CREATE INDEX IF NOT EXISTS prompts_ts ON prompts(ts);
CREATE INDEX IF NOT EXISTS prompts_request_id ON prompts(request_id);
"""

# Response header -> ratelimit column. Anything matching KEEP that is not in
# here is preserved verbatim in the `extra` JSON blob, so a new header Anthropic
# starts sending is captured even before this map knows about it.
HEADER_COLUMNS = {
    "anthropic-ratelimit-unified-status": ("status", str),
    "anthropic-ratelimit-unified-5h-status": ("five_h_status", str),
    "anthropic-ratelimit-unified-5h-utilization": ("five_h_utilization", float),
    "anthropic-ratelimit-unified-5h-reset": ("five_h_reset", int),
    "anthropic-ratelimit-unified-7d-status": ("seven_d_status", str),
    "anthropic-ratelimit-unified-7d-utilization": ("seven_d_utilization", float),
    "anthropic-ratelimit-unified-7d-reset": ("seven_d_reset", int),
    "anthropic-ratelimit-unified-7d-opus-status": ("opus_status", str),
    "anthropic-ratelimit-unified-7d-opus-utilization": ("opus_utilization", float),
    "anthropic-ratelimit-unified-7d-opus-reset": ("opus_reset", int),
    "anthropic-ratelimit-unified-representative-claim": ("representative_claim", str),
    "anthropic-ratelimit-unified-overage-status": ("overage_status", str),
    "anthropic-ratelimit-unified-fallback-percentage": ("fallback_percentage", float),
    "retry-after": ("retry_after", int),
}
RATELIMIT_COLUMNS = (["ts"] + [c for c, _ in HEADER_COLUMNS.values()]
                     + ["extra", "request_id"])
# Columns added after the first release, applied to older databases on open.
MIGRATIONS = {"ratelimit": {"request_id": "TEXT"},
              "requests": {"thinking_tokens": "INTEGER", "session_id": "TEXT",
                           "app": "TEXT"}}

# Columns whose change makes a sample worth storing. Everything else (a reset
# timestamp ticking over, say) rides along on the next real change.
DEDUP_ON = ("status", "five_h_status", "five_h_utilization", "five_h_reset",
            "seven_d_status", "seven_d_utilization", "seven_d_reset",
            "opus_status", "opus_utilization", "overage_status", "retry_after")
# Same idea for the claude.ai usage page, which the page itself fetches several
# times per load.
USAGE_DEDUP_ON = ("org_id", "five_h_utilization", "seven_d_utilization", "scoped",
                  "breakdown")


def _breakdown_signal(breakdown: str | None) -> str | None:
    """The breakdown as the dedup should compare it; the stored row keeps it
    verbatim. claude.ai stamps `as_of` on every response (0.3 s apart in the
    spike's captures), so it is dropped, and `window_started_at` jitters below
    the second between responses (.952333 then .903325, 37 s apart, live on
    23 Sep), so it is rounded to the nearest minute. Rounding rather than
    truncating, because the jitter sits right on the hour and could straddle
    it; a real window moves by a week."""
    try:
        parsed = json.loads(breakdown) if breakdown else None
    except ValueError:
        return breakdown
    if not isinstance(parsed, dict):
        return breakdown
    parsed.pop("as_of", None)
    started = parsed.get("window_started_at")
    try:
        when = datetime.fromisoformat(started.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        pass  # not a time: compared as it is
    else:
        when += timedelta(seconds=30)
        parsed["window_started_at"] = when.replace(second=0, microsecond=0).isoformat()
    return json.dumps(parsed, sort_keys=True)


def connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    else:
        conn = sqlite3.connect(path, timeout=30)
        conn.executescript(SCHEMA)
        for table, columns in MIGRATIONS.items():
            have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for column, kind in columns.items():
                if column not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        conn.commit()
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    return conn


class Recorder:
    """Bounded write queue drained by one background thread.

    Callers never block and never see an exception: a full queue or a broken
    database costs a dropped sample, nothing more.
    """

    def __init__(self, db_path: Path, maxsize: int = 10_000):
        self.db_path = db_path
        self.q: queue.Queue = queue.Queue(maxsize=maxsize)
        self.dropped = 0
        self.written = 0
        self.last_error: str | None = None
        self._last_signal: tuple | None = None
        self._last_usage: tuple | None = None
        self.prompts_written = 0
        self._prompt_bytes = 0  # bodies queued and not yet written
        self._prompt_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def ratelimit(self, headers: dict[str, str], request_id: str | None = None):
        row: dict = {c: None for c in RATELIMIT_COLUMNS}
        row["request_id"] = request_id
        extra = {}
        for name, value in headers.items():
            key = name.lower()
            mapped = HEADER_COLUMNS.get(key)
            if mapped is None:
                extra[key] = value
                continue
            column, cast = mapped
            try:
                row[column] = cast(value)
            except (TypeError, ValueError):
                extra[key] = value
        if not any(row[c] is not None for c in RATELIMIT_COLUMNS
                   if c not in ("ts", "request_id")):
            return  # nothing but noise
        signal = tuple(row[c] for c in DEDUP_ON)
        if signal == self._last_signal:
            return
        self._last_signal = signal
        row["ts"] = int(time.time())
        row["extra"] = json.dumps(extra, sort_keys=True) if extra else None
        self._put(("ratelimit", row))

    def request(self, row: dict):
        self._put(("requests", row))

    def claude_usage(self, row: dict):
        """A parse_claude_usage row plus `ts`, the time it was observed."""
        signal = tuple(_breakdown_signal(row[c]) if c == "breakdown" else row[c]
                       for c in USAGE_DEDUP_ON)
        if signal == self._last_usage:
            return
        self._last_usage = signal
        self._put(("claude_usage", row))

    def prompt(self, body: bytes, path: str, request_id: str | None,
               rules: PromptRules):
        """Queue a request body for the prompts table. Whether its model is
        one `rules` wants is decided on the writer thread, so the request
        thread never parses or compresses anything."""
        with self._prompt_lock:
            if self._prompt_bytes + len(body) > PROMPT_QUEUE_BYTES:
                self.dropped += 1
                return
            self._prompt_bytes += len(body)
        if not self._put(("prompts", {"ts": int(time.time()), "body": body,
                                      "path": path, "request_id": request_id,
                                      "rules": rules})):
            self._release(body)

    def _release(self, body: bytes):
        with self._prompt_lock:
            self._prompt_bytes -= len(body)

    def _put(self, item) -> bool:
        try:
            self.q.put_nowait(item)
            return True
        except queue.Full:
            self.dropped += 1
            return False

    def _run(self):
        conn = None
        while True:
            table, row = self.q.get()
            pending = row["body"] if table == "prompts" else None
            try:
                if pending is not None:
                    row = prompt_row(**row)
                    if row is None:
                        continue  # not a model config.json asked for
                if conn is None:
                    conn = connect(self.db_path)
                cols = ", ".join(row)
                marks = ", ".join("?" * len(row))
                verb = "INSERT OR IGNORE" if table == "requests" else "INSERT"
                conn.execute(f"{verb} INTO {table} ({cols}) VALUES ({marks})",
                             list(row.values()))
                conn.commit()
                self.written += 1
            except Exception as exc:  # never propagate into the request path
                self.last_error = f"{type(exc).__name__}: {exc}"
                self.dropped += 1
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
                conn = None
            else:
                if pending is not None:
                    self.prompts_written += 1
            finally:
                if pending is not None:
                    self._release(pending)
                self.q.task_done()  # lets tests join the queue instead of sleeping


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

# config.json is read by the running proxy, not just at startup: logging a
# model's prompts is something you turn on to chase one mystery request and
# off again, and a restart drops every in-flight session. So the request path
# re-stats the file, at most once per CONFIG_RECHECK seconds, and re-parses
# only when it changed. SIGHUP forces the same reload at once.
CONFIG_RECHECK = 2.0
# Default cap on a stored prompt, before compression. A full 1M-token context
# is ~4MB of JSON, so this keeps whole prompts and only stops a runaway.
PROMPT_MAX_BYTES = 8_000_000
# Bodies waiting in the recorder's queue, in all. The queue bounds rows, not
# bytes, and a stalled writer with `"*"` in force would otherwise hold every
# prompt sent meanwhile in memory.
PROMPT_QUEUE_BYTES = 64 << 20
# How much of a body is read to find its model. Only this much is ever parsed:
# json.loads on a 4MB body holds the GIL for tens of ms, which stalls every
# streaming relay in the meantime. Claude Code sends `model` first.
PROMPT_HEAD = 64 << 10


class PromptRules(tuple):
    """`log_prompts` from config.json: model globs, and the per-prompt cap.
    Immutable, so a request thread holding one never sees half a reload."""

    def __new__(cls, models: tuple[str, ...] = (), max_bytes: int = PROMPT_MAX_BYTES):
        return super().__new__(cls, (tuple(models), max_bytes))

    models = property(lambda self: self[0])
    max_bytes = property(lambda self: self[1])

    def wants(self, model) -> bool:
        # fnmatchcase, so an exact name is just a glob without wildcards and
        # "claude-sonnet-5" never matches "claude-sonnet-5[1m]".
        # An exact name is tried first because fnmatch reads `[` as a class:
        # "claude-sonnet-5[1m]" as a glob would never match itself.
        return isinstance(model, str) and any(
            model == pattern or fnmatch.fnmatchcase(model, pattern)
            for pattern in self.models)


def parse_config(text: bytes) -> PromptRules:
    """The prompt rules in config.json, or ValueError saying what is wrong.
    Unknown keys are ignored so the file can grow; anything malformed in a key
    we do read is an error rather than a guess, because a guess could turn
    logging on."""
    config = _strict_json(text)
    if not isinstance(config, dict):
        raise ValueError("top level is not an object")
    section = config.get("log_prompts", {})
    if not isinstance(section, dict):
        raise ValueError("log_prompts is not an object")
    models = section.get("models", [])
    if not isinstance(models, list) or not all(isinstance(m, str) and m for m in models):
        raise ValueError("log_prompts.models is not a list of model names or globs")
    max_bytes = section.get("max_bytes", PROMPT_MAX_BYTES)
    if type(max_bytes) is not int or max_bytes <= 0:  # bool is an int subclass
        raise ValueError("log_prompts.max_bytes is not a positive integer")
    return PromptRules(tuple(models), max_bytes)


class Config:
    """config.json as the running proxy sees it.

    A missing file is the default: everything off. A file that will not parse
    leaves the last good config in force and sets `error`, which health and
    status report; it is printed to stderr once per change of the file, not
    once per request.
    """

    def __init__(self, path: Path):
        self.path = path
        self.prompts = PromptRules()
        self.error: str | None = None
        self._stamp: tuple | None = None
        self._checked = -math.inf
        # Re-entrant: SIGHUP's handler runs on the main thread, which may be
        # the one already inside _load (it is in tests, if not in serve).
        self._lock = threading.RLock()

    def refresh(self):
        """Cheap enough for the request path: a clock read, and a stat at most
        every CONFIG_RECHECK seconds. Never raises."""
        if time.monotonic() - self._checked < CONFIG_RECHECK:
            return
        self._load(force=False)

    def reload(self):
        """Re-read now, whatever the interval or the file's stamp say."""
        self._load(force=True)

    def _load(self, force: bool):
        # Non-blocking: if another thread is already reading the file, this
        # request has no reason to wait for it.
        if not self._lock.acquire(blocking=force):
            return
        # Stays this if the stat fails, so the file is re-read once it can be.
        stamp: tuple | None = ("unreadable",)
        try:
            self._checked = time.monotonic()
            try:
                st = self.path.stat()
                stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            except FileNotFoundError:
                stamp = None
            if stamp == self._stamp and not force:
                return
            self._stamp = stamp
            if stamp is None:
                self.prompts, self.error = PromptRules(), None
                return
            self.prompts, self.error = parse_config(self.path.read_bytes()), None
        except Exception as exc:  # keep the last good rules
            # Said once per distinct error. A file that will not parse is only
            # re-read when it changes, but one that cannot be stat'ed has no
            # stamp to compare, and would otherwise complain every recheck.
            self._stamp = stamp
            error = f"{self.path}: {type(exc).__name__}: {exc}"
            if error != self.error:
                sys.stderr.write(f"config not loaded, keeping the last good one: "
                                 f"{error}\n")
                sys.stderr.flush()
            self.error = error
        finally:
            self._lock.release()


_scan_json = json.scanner.make_scanner(json.JSONDecoder())
_JSON_SPACE = re.compile(r"[ \t\n\r]*")


def request_model(body: bytes) -> str | None:
    """The top-level `model` of a JSON request body, read from its first
    PROMPT_HEAD bytes only, or None if it is not there.

    It walks the object's top-level keys with json's own C scanner, which
    parses one value at a time: so a `model` key inside a message or a tool
    input is skipped over as part of its parent's value, and whatever comes
    after the model is never looked at. A value that runs past the head
    raises, and the body is passed over rather than parsed in full."""
    head = body[:PROMPT_HEAD].decode("utf-8", errors="replace")

    def skip(pos: int) -> int:
        return _JSON_SPACE.match(head, pos).end()

    try:
        pos = skip(0)
        if head[pos:pos + 1] != "{":
            return None
        pos += 1
        while True:
            pos = skip(pos)
            if head[pos:pos + 1] != '"':
                return None  # `}`: no model at all
            key, pos = _scan_json(head, pos)
            pos = skip(pos)
            if head[pos:pos + 1] != ":":
                return None
            value, pos = _scan_json(head, skip(pos + 1))
            if key == "model":
                return value if isinstance(value, str) else None
            pos = skip(pos)
            if head[pos:pos + 1] != ",":
                return None
            pos += 1
    except (StopIteration, ValueError, RecursionError):
        return None


def prompt_row(ts: int, body: bytes, path: str, request_id: str | None,
               rules: PromptRules) -> dict | None:
    """The prompts row for a request body, or None when it is not JSON naming
    a model the rules want. Runs on the recorder thread."""
    model = request_model(body)
    if not rules.wants(model):
        return None
    kept = body[:rules.max_bytes]
    return {"ts": ts, "request_id": request_id, "path": path, "model": model,
            "bytes": len(body), "truncated": int(len(kept) < len(body)),
            "encoding": "zlib", "body": zlib.compress(kept, 6)}


def prompt_body(row) -> bytes:
    """A prompts row's body as it was sent (up to any truncation)."""
    if row["encoding"] == "zlib":
        return zlib.decompress(row["body"])
    if row["encoding"] == "identity":
        return bytes(row["body"])
    raise ValueError(f"unknown prompt encoding {row['encoding']!r}")


def reload_on_sighup(config: Config):
    """`kill -HUP <pid>` re-reads config.json at once. Without a handler SIGHUP
    would terminate the proxy, which is the opposite of what anyone sending it
    wants."""
    signal.signal(signal.SIGHUP, lambda signum, frame: config.reload())


def load_config(path: Path) -> Config:
    """config.json for serve(): read once now, so a bad file is reported at
    startup and a capture is announced in the launchd log, then kept fresh
    by the request path and SIGHUP."""
    config = Config(path)
    config.reload()
    reload_on_sighup(config)
    if config.prompts.models:
        print(f"logging prompts for {', '.join(config.prompts.models)} "
              f"(max {config.prompts.max_bytes:,} bytes each)",
              file=sys.stderr, flush=True)
    return config


# --------------------------------------------------------------------------- #
# claude.ai usage page
# --------------------------------------------------------------------------- #

# The usage page reaches us from the browser extension in usage-extension/,
# POSTed to the plain listener. Chrome extension ids are 32 letters a-p.
EXTENSION_ORIGIN = re.compile(r"chrome-extension://[a-p]{32}")
INGEST_CAP = 256 * 1024  # a usage payload is a few KB; anything bigger is not one
INGEST_READ_TIMEOUT = 10  # seconds for the whole body, not the listener's 900


def _number(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _fraction(value) -> float | None:
    """The page reports whole percents; store the same unit as the headers."""
    return value / 100 if _number(value) else None


def _epoch(value) -> int | None:
    """Epoch seconds from a number or an ISO string; None for anything that
    is not a time a datetime can hold."""
    try:
        if _number(value):
            return int(datetime.fromtimestamp(value, timezone.utc).timestamp())
        if isinstance(value, str):
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except (ValueError, OverflowError, OSError):
        pass
    return None


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"number out of range: {text[:20]}")
    return value


def _no_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def _strict_json(body: bytes):
    """json.loads without NaN, Infinity or numbers that overflow to them.
    Raises ValueError for those, like any other malformed JSON."""
    return json.loads(body, parse_float=_finite_float, parse_constant=_no_constant)


def _utilization(node: dict):
    """A limit's utilisation is either on it or one level down. limits[]
    entries call it `percent`; the top-level windows call it `utilization`."""
    for key in ("utilization", "percent"):
        if key in node:
            return node[key]
    for child in node.values():
        if isinstance(child, dict) and "utilization" in child:
            return child["utilization"]
    return None


def parse_claude_usage(body: bytes, org_id: str | None) -> dict | None:
    """Flatten GET /api/organizations/<org>/usage into a claude_usage row.

    Shape as observed in Sep 2026: `five_hour` and `seven_day` carry an
    integer-percent `utilization` and a reset time; `limits[]` carries the
    model-scoped weekly meters (`kind: weekly_scoped`, scope by display name);
    `seven_day_breakdown.rows` is the week's usage by surface. Every access is
    tolerant because the page is not an API and will change without notice;
    the raw payload rides along so a shape change loses nothing.

    The payload itself names no org, so `org_id` is whatever the caller took
    from the request URL.
    """
    try:
        payload = _strict_json(body)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None

    def window(key: str) -> tuple[float | None, int | None]:
        node = payload.get(key)
        if not isinstance(node, dict):
            return None, None
        reset = next((node[k] for k in ("resets_at", "reset_at", "resets", "reset")
                      if k in node), None)
        return _fraction(node.get("utilization")), _epoch(reset)

    five_h, five_h_reset = window("five_hour")
    seven_d, seven_d_reset = window("seven_day")
    scoped: dict[str, float] = {}
    limits = payload.get("limits")
    for limit in limits if isinstance(limits, list) else []:
        if not isinstance(limit, dict) or limit.get("kind") != "weekly_scoped":
            continue
        scope = limit.get("scope")
        model = scope.get("model") if isinstance(scope, dict) else None
        name = model.get("display_name") if isinstance(model, dict) else None
        share = _fraction(_utilization(limit))
        if isinstance(name, str) and share is not None:
            scoped[name] = share
    breakdown = payload.get("seven_day_breakdown")
    if five_h is None and seven_d is None and not scoped:
        return None  # not the payload we think it is
    return {
        "org_id": org_id,
        "five_h_utilization": five_h,
        "five_h_reset": five_h_reset,
        "seven_d_utilization": seven_d,
        "seven_d_reset": seven_d_reset,
        "scoped": json.dumps(scoped, sort_keys=True) if scoped else None,
        "breakdown": json.dumps(breakdown, sort_keys=True) if breakdown else None,
        "raw": json.dumps(payload, sort_keys=True),
    }


ORG_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
OBSERVED_SKEW = 86400  # the extension posts at once; a day off is a bug


def parse_usage_envelope(body: bytes) -> dict | None:
    """Turn the extension's POST into a claude_usage row, or None.

    The envelope is {org_id, observed_at, payload}: org_id from the URL the
    page fetched, observed_at as JS Date.toISOString() puts it (an ISO 8601
    string with a zone), payload the usage JSON object untouched. The payload
    names no org, so the envelope's org_id is the only one there is.
    """
    try:
        envelope = _strict_json(body)
    except Exception:
        return None
    if not isinstance(envelope, dict) or not isinstance(envelope.get("payload"), dict):
        return None
    org_id = envelope.get("org_id")
    if not isinstance(org_id, str) or not ORG_ID.fullmatch(org_id):
        return None
    # Stricter than the payload's own reset times: a naive string would be
    # read as local time, which is exactly the kind of slip to catch here.
    observed = envelope.get("observed_at")
    try:
        when = datetime.fromisoformat(observed.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    ts = int(when.timestamp())
    if abs(ts - time.time()) > OBSERVED_SKEW:
        return None
    row = parse_claude_usage(json.dumps(envelope["payload"]).encode(), org_id)
    return dict(row, ts=ts) if row else None


# --------------------------------------------------------------------------- #
# Usage sniffing
# --------------------------------------------------------------------------- #

class UsageSniffer:
    """Pulls model + token counts out of a response without holding it in RAM.

    Streaming responses are SSE: `message_start` carries the model and input
    token counts, `message_delta` the final output count and stop reason. Both
    are single lines, so we scan line-wise and keep only what we need.
    Non-streaming JSON bodies are buffered up to `cap` and parsed at the end.
    """

    def __init__(self, cap: int = 1 << 20):
        self.cap = cap
        self.model: str | None = None
        self.input_tokens = self.output_tokens = 0
        self.cache_creation = self.cache_read = 0
        self.thinking_tokens: int | None = None  # a share of output_tokens
        self.stop_reason: str | None = None
        self._pending = bytearray()
        self._whole = bytearray()
        self._sse = False

    def feed(self, chunk: bytes):
        if len(self._whole) < self.cap:
            self._whole += chunk
        self._pending += chunk
        if b"\n" not in chunk:
            # Guard against a body with no newlines growing the line buffer.
            if len(self._pending) > self.cap:
                del self._pending[:-4096]
            return
        *lines, rest = self._pending.split(b"\n")
        self._pending = bytearray(rest)
        for line in lines:
            if line.startswith(b"data: ") and b'"usage"' in line:
                self._sse = True
                self._absorb(line[6:])

    def finish(self):
        if self._sse or len(self._whole) >= self.cap:
            return
        self._absorb(bytes(self._whole))

    def _absorb(self, blob: bytes):
        try:
            payload = json.loads(blob)
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        message = payload.get("message") if isinstance(payload.get("message"), dict) else payload
        model = message.get("model")
        if isinstance(model, str) and model not in ("", "<synthetic>"):
            self.model = model
        usage = payload.get("usage") or message.get("usage")
        if isinstance(usage, dict):
            # message_start reports input side; message_delta the final output.
            self.input_tokens = max(self.input_tokens, usage.get("input_tokens") or 0)
            self.output_tokens = max(self.output_tokens, usage.get("output_tokens") or 0)
            self.cache_creation = max(self.cache_creation,
                                      usage.get("cache_creation_input_tokens") or 0)
            self.cache_read = max(self.cache_read,
                                  usage.get("cache_read_input_tokens") or 0)
            details = usage.get("output_tokens_details")
            thinking = details.get("thinking_tokens") if isinstance(details, dict) else None
            if isinstance(thinking, int):
                self.thinking_tokens = max(self.thinking_tokens or 0, thinking)
        stop = (payload.get("delta") or {}).get("stop_reason") if isinstance(
            payload.get("delta"), dict) else payload.get("stop_reason")
        if isinstance(stop, str):
            self.stop_reason = stop


# --------------------------------------------------------------------------- #
# Resolution that ignores /etc/hosts
# --------------------------------------------------------------------------- #

class Resolver:
    """Resolves the upstream host from DNS, bypassing /etc/hosts.

    The intercept works by pointing api.anthropic.com at 127.0.0.1, so the
    system resolver would send the proxy straight back to itself. We ask the
    configured nameservers over UDP instead and cache what they say.

    Failing that, `getaddrinfo` with loopback answers filtered out is still
    better than nothing: it picks up a DNS search path we don't implement, and
    it can only ever return the real host.
    """

    MIN_TTL, MAX_TTL, TIMEOUT = 60, 300, 3

    def __init__(self, servers: list[str] | None = None):
        self.servers = servers or self._system_servers()
        self.cache: dict[str, tuple[list[str], float]] = {}
        self.lock = threading.Lock()

    @staticmethod
    def _system_servers() -> list[str]:
        found = []
        try:
            for line in Path("/etc/resolv.conf").read_text().splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver":
                    found.append(parts[1])
        except OSError:
            pass
        return found or ["1.1.1.1", "8.8.8.8"]

    def resolve(self, host: str) -> list[str]:
        try:
            ipaddress.ip_address(host)
            return [host]  # already a literal
        except ValueError:
            pass
        now = time.monotonic()
        with self.lock:
            cached = self.cache.get(host)
        if cached and cached[1] > now:
            return cached[0]
        addresses, ttl = self._query(host)
        if addresses:
            with self.lock:
                self.cache[host] = (addresses, now + ttl)
            return addresses
        if cached:
            return cached[0]  # stale beats nothing at all
        return self._fallback(host)

    def _query(self, host: str) -> tuple[list[str], int]:
        question = b"".join(bytes([len(part)]) + part
                            for part in host.encode("idna").split(b".")) + b"\0"
        for server in self.servers:
            ident = secrets.randbits(16)
            packet = (ident.to_bytes(2, "big") + b"\x01\x00\x00\x01" + b"\x00" * 6
                      + question + b"\x00\x01\x00\x01")
            family = socket.AF_INET6 if ":" in server else socket.AF_INET
            try:
                with socket.socket(family, socket.SOCK_DGRAM) as sock:
                    sock.settimeout(self.TIMEOUT)
                    sock.sendto(packet, (server, 53))
                    deadline = time.monotonic() + self.TIMEOUT
                    while time.monotonic() < deadline:
                        reply = sock.recv(4096)
                        if len(reply) >= 12 and reply[:2] == packet[:2]:
                            addresses, ttl = self._parse(reply)
                            if addresses:
                                return addresses, ttl
                            break
            except Exception:
                continue
        return [], 0

    @classmethod
    def _parse(cls, reply: bytes) -> tuple[list[str], int]:
        questions = int.from_bytes(reply[4:6], "big")
        answers = int.from_bytes(reply[6:8], "big")
        pos = 12
        for _ in range(questions):
            pos = cls._skip_name(reply, pos) + 4
        addresses, ttl = [], cls.MAX_TTL
        for _ in range(answers):
            pos = cls._skip_name(reply, pos)
            if pos + 10 > len(reply):
                break
            rtype = int.from_bytes(reply[pos:pos + 2], "big")
            record_ttl = int.from_bytes(reply[pos + 4:pos + 8], "big")
            length = int.from_bytes(reply[pos + 8:pos + 10], "big")
            pos += 10
            # Type 1 is A. CNAME chains resolve in the same answer section, so
            # collecting every A record regardless of owner name is enough.
            if rtype == 1 and length == 4:
                addresses.append(".".join(str(b) for b in reply[pos:pos + 4]))
                ttl = min(ttl, record_ttl)
            pos += length
        return addresses, max(cls.MIN_TTL, min(cls.MAX_TTL, ttl))

    @staticmethod
    def _skip_name(buf: bytes, pos: int) -> int:
        while pos < len(buf):
            length = buf[pos]
            if length == 0:
                return pos + 1
            if length & 0xC0 == 0xC0:
                return pos + 2  # compression pointer, always terminal
            pos += length + 1
        return pos

    @staticmethod
    def _fallback(host: str) -> list[str]:
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
        except OSError:
            return []
        return [info[4][0] for info in infos if not is_loopback(info[4][0])]


def is_loopback(address: str) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    # A v4 client on the dual-stack listener arrives as ::ffff:127.0.0.1, which
    # is not is_loopback until it's unmapped. Only IPv6Address has the attribute.
    return (getattr(parsed, "ipv4_mapped", None) or parsed).is_loopback


# --------------------------------------------------------------------------- #
# Certificates
# --------------------------------------------------------------------------- #

CA_CONFIG = f"""
[req]
distinguished_name = dn
prompt = no
[dn]
CN = {CA_SUBJECT}
O = claude-ratelimit-proxy
[v3_ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
# A trusted root that could sign for any name is a standing risk if ca.key
# leaks, so the CA is only good for the names the leaf carries.
nameConstraints = critical, permitted;DNS:{UPSTREAM_HOST}, permitted;DNS:localhost, permitted;IP:127.0.0.1/255.255.255.255, permitted;IP:::1/ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff
"""

LEAF_CONFIG = f"""
[req]
distinguished_name = dn
prompt = no
[dn]
CN = {UPSTREAM_HOST}
[v3_leaf]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid, issuer
subjectAltName = DNS:{UPSTREAM_HOST}, DNS:localhost, IP:127.0.0.1, IP:::1
"""


def _openssl(*argv: str) -> subprocess.CompletedProcess:
    result = subprocess.run([OPENSSL, *argv], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"openssl {argv[0]}: "
                           f"{result.stderr.strip() or result.stdout.strip()}")
    return result


def _genkey(path: Path):
    _openssl("ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(path))
    path.chmod(0o600)


def cert_expiry(path: Path) -> datetime | None:
    """notAfter as an aware datetime, or None if unreadable."""
    try:
        out = _openssl("x509", "-noout", "-enddate", "-in", str(path)).stdout
        stamp = out.split("=", 1)[1].strip().removesuffix(" GMT")
        return datetime.strptime(stamp, "%b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _expiring(path: Path, within: int) -> bool:
    if not path.exists():
        return True
    return subprocess.run([OPENSSL, "x509", "-checkend", str(within), "-noout",
                           "-in", str(path)], capture_output=True).returncode != 0


def ensure_certs(force: bool = False) -> list[str]:
    """Create the CA and leaf if missing, renew the leaf before it lapses.

    Returns what it did. The CA is left alone unless forced: regenerating it
    would silently invalidate the keychain trust the user granted the old one.
    """
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    CERT_DIR.chmod(0o700)
    done = []

    if force or not (CA_CERT.exists() and CA_KEY.exists()):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "ca.cnf"
            config.write_text(CA_CONFIG)
            _genkey(CA_KEY)
            _openssl("req", "-x509", "-new", "-key", str(CA_KEY), "-sha256",
                     "-days", str(CA_DAYS), "-out", str(CA_CERT),
                     "-config", str(config), "-extensions", "v3_ca")
        done.append(f"created CA {CA_CERT} (valid {CA_DAYS} days)")
        force = True  # a new CA invalidates any existing leaf

    if force or _expiring(LEAF_CERT, RENEW_WITHIN) or not LEAF_KEY.exists():
        with tempfile.TemporaryDirectory() as tmp:
            config, csr = Path(tmp) / "leaf.cnf", Path(tmp) / "leaf.csr"
            config.write_text(LEAF_CONFIG)
            _genkey(LEAF_KEY)
            _openssl("req", "-new", "-key", str(LEAF_KEY), "-out", str(csr),
                     "-config", str(config))
            _openssl("x509", "-req", "-in", str(csr), "-CA", str(CA_CERT),
                     "-CAkey", str(CA_KEY), "-CAcreateserial",
                     "-CAserial", str(CERT_DIR / "ca.srl"), "-sha256",
                     "-days", str(LEAF_DAYS), "-out", str(LEAF_CERT),
                     "-extfile", str(config), "-extensions", "v3_leaf")
        done.append(f"issued leaf for {UPSTREAM_HOST} (valid {LEAF_DAYS} days)")
    return done


def ca_trusted() -> bool:
    """Whether macOS actually trusts our CA as an SSL root.

    Presence in the system keychain is not enough: trust settings are stored
    apart from the certificate, and a restore from backup can bring back the
    one without the other. Ask the trust evaluator instead.
    """
    return subprocess.run(["security", "verify-cert", "-c", str(CA_CERT),
                           "-p", "ssl"], capture_output=True).returncode == 0


def stale_clients() -> list[str]:
    """Running Claude processes that predate the CA, and so cannot trust it.

    A process reads its trust store once, at startup. Anything started before
    the CA existed will reject the proxy's certificate no matter what the
    keychain says, and the symptom is an SSL verification error that looks
    exactly like a broken intercept. The fix is a restart, never more config.
    """
    try:
        ca_age = time.time() - CA_CERT.stat().st_mtime
    except OSError:
        return []
    try:
        listing = subprocess.run(["ps", "-eo", "pid,etime,comm"],
                                 capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    head, *rows = listing.splitlines()
    if "ELAPSED" not in head:
        return []  # ps dropped the column rather than failing; don't guess
    seen: dict[str, int] = {}
    for line in rows:
        parts = line.split(None, 2)
        if len(parts) < 3 or "claude" not in parts[2].lower():
            continue
        age = _elapsed_seconds(parts[1])
        if age is None or age < ca_age:
            continue
        name = Path(parts[2].strip()).name
        seen[name] = seen.get(name, 0) + 1
    return [f"{name} (x{n})" if n > 1 else name for name, n in sorted(seen.items())]


def _elapsed_seconds(value: str) -> int | None:
    """Parse BSD ps ELAPSED, which is [[DD-]HH:]MM:SS."""
    days, _, clock = value.rpartition("-")
    fields = clock.split(":")
    if not 2 <= len(fields) <= 3 or not all(f.isdigit() for f in fields):
        return None
    seconds = 0
    for field in fields:
        seconds = seconds * 60 + int(field)
    if days:
        if not days.isdigit():
            return None
        seconds += int(days) * 86400
    return seconds


def hosts_entries() -> list[str]:
    """Loopback addresses /etc/hosts currently maps the upstream name to."""
    found = []
    try:
        for line in HOSTS_PATH.read_text().splitlines():
            line = line.split("#", 1)[0].split()
            if len(line) >= 2 and UPSTREAM_HOST in line[1:]:
                found.append(line[0])
    except OSError:
        pass
    return found


# --------------------------------------------------------------------------- #
# Upstream connection pool
# --------------------------------------------------------------------------- #

class Upstream:
    """Small LIFO pool of TLS connections, so we don't pay a handshake a turn."""

    IDLE_TTL = 50  # seconds; well under any sane server-side idle timeout

    # A pooled connection can die between the IDLE_TTL check and reuse - the
    # far end (or a NAT/router in between) can close or silently drop it at
    # any moment, and that's not always a clean FIN we can see coming. Two
    # independent nets for that race:
    #  - _dropped() catches a clean close: an idle socket is only readable if
    #    the peer already sent something unsolicited, which for a connection
    #    we asked nothing of means EOF.
    #  - a short read timeout on a *reused* connection's first response byte
    #    catches a silent drop (no FIN ever arrives): rather than hang on
    #    getresponse() for up to `timeout` seconds with nothing to show for
    #    it, fail fast and let send()'s existing retry-on-fresh-connection
    #    path recover invisibly. Fresh connections keep the full timeout,
    #    since legitimate first-byte latency (large prompts, extended
    #    thinking) can be much longer than this.
    #
    #    That same latency argument applies to a *just-reused* connection too:
    #    one handed back to the pool moments ago and pulled straight back out
    #    hasn't been idle long enough for a NAT/LB to have silently reaped it
    #    - a slow getresponse() on it is real upstream latency, not a dead
    #    socket, so firing the fast timeout there only manufactures a
    #    duplicate request. Only apply it once idle time makes a silent drop
    #    plausible.
    STALE_READ_TIMEOUT = 15
    STALE_CHECK_MIN_IDLE = 30

    # The read timeout has to allow for minutes of first-byte latency; a TCP
    # connect or TLS handshake never legitimately needs that. Left at the read
    # timeout, a blackholed SYN sits for the kernel's own ~75s retry budget.
    CONNECT_TIMEOUT = 15

    def __init__(self, host: str, timeout: int, resolver: Resolver, size: int = 8):
        self.host, self.timeout, self.size = host, timeout, size
        self.resolver = resolver
        self.ctx = ssl.create_default_context()
        self.pool: collections.deque = collections.deque()
        self.lock = threading.Lock()
        self.stats = {"pool_dropped": 0, "pool_stale_timeout": 0}

    @staticmethod
    def _dropped(conn) -> bool:
        sock = getattr(conn, "sock", None)
        if sock is None:
            return False
        try:
            return bool(select.select([sock], [], [], 0)[0])
        except (OSError, ValueError):
            return True

    def _dial(self, address, timeout, source_address):
        """Stand-in for socket.create_connection that skips /etc/hosts.

        http.client calls this with (self.host, port), so `conn.host` stays the
        real name and SNI plus the Host header are correct; only the address we
        actually connect to comes from our own resolver.
        """
        host, port = address
        addresses = self.resolver.resolve(host)
        if not addresses:
            raise OSError(f"cannot resolve {host}")
        error: Exception | None = None
        timeout = min(timeout, self.CONNECT_TIMEOUT)
        for candidate in addresses:
            if is_loopback(candidate):
                continue  # that's us; the hosts entry is not for our benefit
            try:
                # The socket keeps this timeout through the TLS handshake;
                # _Connection.connect restores the full one afterwards.
                return socket.create_connection((candidate, port), timeout,
                                                source_address)
            except OSError as exc:
                error = exc
        raise error or OSError(f"no usable address for {host}")

    def _take(self) -> tuple[http.client.HTTPSConnection, float]:
        """Returns (conn, idle_age) — idle_age is 0.0 for a freshly dialed conn."""
        now = time.monotonic()
        with self.lock:
            while self.pool:
                conn, idle_since = self.pool.pop()
                if now - idle_since >= self.IDLE_TTL:
                    _close(conn)
                    continue
                if self._dropped(conn):
                    self.stats["pool_dropped"] += 1
                    _close(conn)
                    continue
                return conn, now - idle_since
        conn = _Connection(self.host, timeout=self.timeout, context=self.ctx)
        conn._create_connection = self._dial  # type: ignore[method-assign]
        return conn, 0.0

    def give_back(self, conn):
        with self.lock:
            if len(self.pool) < self.size:
                self.pool.append((conn, time.monotonic()))
                return
        _close(conn)

    def send(self, method: str, path: str, headers: dict, body: bytes | None):
        """Returns (conn, response). Retries once on a dead pooled connection.

        A connection error before any response byte means upstream never
        processed the request, so replaying it is safe.
        """
        error = None
        for attempt in range(2):
            conn, idle_age = self._take()
            reused = conn.sock is not None
            fast_check = reused and idle_age >= self.STALE_CHECK_MIN_IDLE
            stalled_at = time.monotonic()
            try:
                conn.request(method, path, body=body, headers=headers)
                if fast_check:
                    conn.sock.settimeout(self.STALE_READ_TIMEOUT)
                try:
                    response = conn.getresponse()
                except (TimeoutError, OSError) as exc:
                    if fast_check:
                        self.stats["pool_stale_timeout"] += 1
                        self._log_stale(method, path, body, idle_age,
                                        time.monotonic() - stalled_at, attempt, exc)
                    raise
                if fast_check:
                    conn.sock.settimeout(self.timeout)
                return conn, response
            except Exception as exc:
                _close(conn)
                error = exc
        raise error  # type: ignore[misc]

    @staticmethod
    def _is_streaming(body: bytes | None) -> str:
        if not body:
            return "?"
        try:
            payload = json.loads(body)
            return str(bool(payload.get("stream"))) if isinstance(payload, dict) else "?"
        except Exception:
            return "?"

    def _log_stale(self, method: str, path: str, body: bytes | None,
                    idle_age: float, waited: float, attempt: int, exc: Exception):
        """Diagnostic for the reused-connection fast-fail path.

        idle_age is how long the connection sat in the pool before reuse (helps
        tell "died while idle" apart from "died mid-request"); waited is how
        long we actually blocked on this attempt before giving up. attempt==0
        means send() will retry on a fresh connection next; attempt==1 means
        that retry also failed and the caller is about to surface a 502 - if
        that happens on a live, slow-to-respond upstream (streaming=False,
        waited close to STALE_READ_TIMEOUT), this path likely just fired a
        false positive and duplicated the request.
        """
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        outcome = "retrying fresh" if attempt == 0 else "retry ALSO failed, giving up"
        sys.stderr.write(
            f"[{ts}] stale-timeout: {method} {path}  "
            f"idle_age={idle_age:.1f}s waited={waited:.1f}s "
            f"streaming={self._is_streaming(body)} "
            f"error={type(exc).__name__}({exc}) -> {outcome}\n")
        sys.stderr.flush()


class _Connection(http.client.HTTPSConnection):
    """HTTPSConnection whose connect+handshake run under Upstream.CONNECT_TIMEOUT.

    The dial hands back a socket carrying the short timeout; the base connect()
    wraps it for TLS (handshake included) with that timeout still in force,
    and only then does the socket go back to the long read timeout.
    """

    def connect(self):
        super().connect()
        self.sock.settimeout(self.timeout)


def _close(conn):
    try:
        conn.close()
    except Exception:
        pass


def open_fds() -> int:
    """Descriptors this process holds open. The listing costs one itself."""
    return len(os.listdir("/dev/fd")) - 1


def raise_fd_limit() -> int:
    """Lift the soft RLIMIT_NOFILE as far as macOS allows; returns the result.

    launchd starts us with the 256 default. Every idle keep-alive client and
    every pooled upstream connection holds one, and at the ceiling accept()
    fails with EMFILE and every api.anthropic.com client on the machine hangs.
    10240 is forty times anything seen so far and far below the point where
    thread-per-connection would fall over anyway; a genuine leak should crash
    this process (launchd restarts it) rather than crowd the system table.
    """
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    for want in (10240, 4096, 1024):
        if hard != resource.RLIM_INFINITY:
            want = min(want, hard)
        if want <= soft:
            break
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
            return want
        except (ValueError, OSError):
            continue
    return soft


# --------------------------------------------------------------------------- #
# Request rewriting
# --------------------------------------------------------------------------- #

# Claude Code sends bare "claude-sonnet-5" for `/model sonnet` and for every
# subagent spawn, which lands on the 200K window - only the interactive
# "Sonnet (1M)" menu entry sends "claude-sonnet-5[1m]". Rewrite the former to
# the latter so every route (including subagents) gets the long window.
LONG_CONTEXT_MODELS = {"claude-sonnet-5": "claude-sonnet-5[1m]"}


def _force_long_context(body: bytes) -> bytes:
    try:
        payload = json.loads(body)
        replacement = LONG_CONTEXT_MODELS.get(payload.get("model")) \
            if isinstance(payload, dict) else None
        if replacement:
            payload["model"] = replacement
            return json.dumps(payload).encode()
    except Exception:
        pass  # fail open: forward the original body unchanged
    return body


# --------------------------------------------------------------------------- #
# Proxy
# --------------------------------------------------------------------------- #

class Rates:
    """Requests and tokens over a trailing window, in memory, for
    GET /__proxy/rates.

    A request counts as started when it reaches the relay and finished when
    the proxy is done with it, whatever the outcome. Its tokens land when it
    finishes, since that is when the usage block arrives: a three-minute
    stream adds all its output in the second it ends."""

    TOKENS = ("input", "output", "cache_write", "cache_read")

    def __init__(self, window: float = 60, clock=time.monotonic, wall=time.time):
        self.window = window
        self._clock = clock
        self._wall = wall  # calendar time, for the promo in force
        self._lock = threading.Lock()
        self._started: collections.deque = collections.deque()
        self._finished: collections.deque = collections.deque()  # (ts, usage)
        self._in_flight = 0

    def start(self):
        with self._lock:
            self._started.append(self._clock())
            self._in_flight += 1

    def finish(self, usage: tuple | None):
        """usage is (model, input, output, cache_write, cache_read), or None
        for a request that never got that far."""
        with self._lock:
            self._finished.append((self._clock(), usage))
            self._in_flight -= 1

    def snapshot(self) -> dict:
        with self._lock:
            cutoff = self._clock() - self.window
            while self._started and self._started[0] <= cutoff:
                self._started.popleft()
            while self._finished and self._finished[0][0] <= cutoff:
                self._finished.popleft()
            started, finished = len(self._started), len(self._finished)
            usages = [u for _, u in self._finished if u]
            in_flight = self._in_flight
        tokens = {name: sum(u[i + 1] for u in usages)
                  for i, name in enumerate(self.TOKENS)}
        now = self._wall()
        tokens["credits"] = sum(credits(*u, at=now) for u in usages if u[0])
        return {
            "window_s": self.window,
            "in_flight": in_flight,
            "requests": {"started": started, "finished": finished},
            "rps": {"started": started / self.window,
                    "finished": finished / self.window},
            "tokens": tokens,
            "tps": {name: n / self.window for name, n in tokens.items()},
        }


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 900

    recorder: Recorder
    upstream: Upstream
    config: Config
    started_at: float
    counters: dict
    rates: Rates
    verbose: bool
    # Whether this listener takes the usage extension's POSTs. Only the plain
    # one does: the browser reaches it by address, and TLS is for the API.
    ingests_usage = True

    def log_message(self, *args):  # launchd logs are for errors only
        pass

    def log_error(self, fmt, *args):
        if self.verbose:
            sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

    # -- helpers ----------------------------------------------------------- #

    def _json(self, payload: dict):
        body = json.dumps(payload, indent=2).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _health(self):
        self._json({
            "ok": True,
            "pid": os.getpid(),
            "uptime_s": round(time.monotonic() - self.started_at, 1),
            "upstream": UPSTREAM_HOST,
            "db": str(self.recorder.db_path),
            "requests": self.counters["requests"],
            "errors": self.counters["errors"],
            "pool_dropped": self.upstream.stats["pool_dropped"],
            "pool_stale_timeout": self.upstream.stats["pool_stale_timeout"],
            "rows_written": self.recorder.written,
            "rows_dropped": self.recorder.dropped,
            "last_write_error": self.recorder.last_error,
            "fds": open_fds(),
            "fd_limit": resource.getrlimit(resource.RLIMIT_NOFILE)[0],
            "prompt_log": self._prompt_log(),
        })

    def _prompt_log(self) -> dict | None:
        """config.json's prompt rules as this process holds them, which is
        what `status` has to show: an edit that failed to load is invisible
        in the file itself."""
        try:
            self.config.refresh()
            rules = self.config.prompts
            return {"models": list(rules.models), "max_bytes": rules.max_bytes,
                    "written": self.recorder.prompts_written,
                    "error": self.config.error}
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}

    def _refuse(self, code: int, **headers: str):
        """A bodiless 4xx that closes the connection, since whatever body the
        client sent may still be sitting unread on the socket."""
        self.send_response(code)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _read_body(self, length: int) -> bytes | None:
        """The request body, or None if it took longer than INGEST_READ_TIMEOUT
        in all. A socket timeout alone is per read, so a client trickling a
        byte at a time could hold this thread for the listener's 900 s.
        Raises ConnectionAbortedError if the client hangs up part way."""
        deadline = time.monotonic() + INGEST_READ_TIMEOUT
        body = bytearray()
        try:
            while len(body) < length:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.connection.settimeout(left)
                chunk = self.rfile.read1(length - len(body))
                if not chunk:
                    raise ConnectionAbortedError("client hung up mid-body")
                body += chunk
        except TimeoutError:
            return None
        finally:
            self.connection.settimeout(self.timeout)
        return bytes(body)

    def _ingest_usage(self):
        """POST /__proxy/claude-usage: the usage page, as the extension saw it."""
        if self.command != "POST":
            self._refuse(405, Allow="POST")
            return
        # Any page in the browser can POST to 127.0.0.1, but only an extension
        # can send this Origin; a page can neither forge nor omit its own.
        if not EXTENSION_ORIGIN.fullmatch(self.headers.get("Origin") or ""):
            self._refuse(403)
            return
        # And JSON is not a "simple" content type, so a page that tried anyway
        # would be preflighted, which this server never approves.
        if self.headers.get_content_type() != "application/json":
            self._refuse(415)
            return
        # Sized from the header before a byte is read, so a bogus claim costs
        # nothing. Chunked bodies are refused rather than decoded by hand.
        length = self.headers.get("Content-Length")
        if length is None:
            self._refuse(411)
            return
        if not re.fullmatch(r"[0-9]+", length):
            self._refuse(400)
            return
        # Nine digits is already far past the cap, and int() refuses outright
        # past 4300, so count before converting.
        if len(length) > 9 or int(length) > INGEST_CAP:
            self._refuse(413)
            return
        try:
            body = self._read_body(int(length))
        except ConnectionAbortedError:
            self.close_connection = True  # nobody left to answer
            return
        if body is None:
            self._refuse(408)
            return
        row = parse_usage_envelope(body)
        if row is None:
            self._refuse(422)
            return
        self.recorder.claude_usage(row)
        self.send_response(204)
        self.end_headers()

    def _forward(self):
        if self.path.startswith("/__proxy/"):
            if self.path == "/__proxy/health":
                self._health()
            elif self.path == "/__proxy/rates":
                self._json(self.rates.snapshot())
            elif self.path == "/__proxy/claude-usage" and self.ingests_usage:
                self._ingest_usage()
            else:
                self.send_error(404)
            return

        self.rates.start()
        self._usage = None  # _record fills it in, if the reply had any
        try:
            self._proxy()
        finally:
            self.rates.finish(self._usage)

    def _proxy(self):
        started = time.monotonic()
        self.counters["requests"] += 1

        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        # if body and self.path.split("?")[0] == "/v1/messages":
        #     body = _force_long_context(body)

        try:
            conn, response = self.upstream.send(self.command, self.path, headers, body)
        except Exception as exc:
            self.counters["errors"] += 1
            # Always logged: every one of these is a 502 the client will back
            # off and retry, i.e. a visible pause, and the health counter
            # alone can't say when they happened or why.
            ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            sys.stderr.write(f"[{ts}] upstream-error: {self.command} {self.path}  "
                             f"error={type(exc).__name__}({exc})\n")
            sys.stderr.flush()
            self.send_error(502, "upstream unreachable")
            return

        try:
            self._relay(conn, response, started, body)
        finally:
            pass

    def _relay(self, conn, response, started: float, body: bytes | None = None):
        # A reply to HEAD, a 204 or a 304 never has a body, whatever its
        # headers say (RFC 9112 6.3), so it gets no chunked framing either:
        # a terminating chunk there would be read as the start of the next
        # response. Anything else is re-chunked if it came chunked (which wins
        # over a Content-Length sent alongside) or with no length at all.
        bodiless = (self.command == "HEAD" or response.status in (204, 304)
                    or response.status < 200)
        chunked = not bodiless and (response.chunked
                                    or response.getheader("Content-Length") is None)

        # send_response_only, not send_response: we relay upstream's Date and
        # Server rather than stacking a second copy of each on top of them.
        self.send_response_only(response.status)
        seen = set()
        for name, value in response.getheaders():
            key = name.lower()
            if key in RESPONSE_HOP or (chunked and key == "content-length"):
                continue
            seen.add(key)
            self.send_header(name, value)
        if "date" not in seen:
            self.send_header("Date", self.date_time_string())
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        sniffer = UsageSniffer()
        reusable = True
        # What a fixed-length reply promised, which the client was told. read1
        # ends such a body with a quiet b"" when upstream hangs up early, not
        # an exception, so a short count is the only sign of it.
        expected = None if chunked or bodiless else response.length
        relayed = 0
        try:
            while True:
                # read1, not read: on a chunked body read(n) keeps pulling
                # chunks until it has n bytes or the stream ends, so an SSE
                # response would sit here and reach the client in 64K bursts
                # - a sub-64K reply arrives all at once when it finishes.
                # read1 hands back whatever the next chunk holds.
                chunk = response.read1(65536)
                if not chunk:
                    break
                if chunked:
                    self.wfile.write(b"%X\r\n%s\r\n" % (len(chunk), chunk))
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()
                relayed += len(chunk)
                try:
                    sniffer.feed(chunk)
                except Exception:
                    pass  # sniffing is best-effort, the stream is what matters
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except Exception as exc:
            # Client hung up or upstream died mid-stream. Log and move on; the
            # connection is no longer safe to reuse.
            reusable = False
            self.close_connection = True
            self.log_error("stream %s: %s", self.path, exc)

        if expected is not None and relayed < expected:
            # The length has gone out already, so closing is the only way
            # left to tell the client; kept open, it would wait out the
            # listener's timeout for bytes that are never coming.
            reusable = False
            self.close_connection = True
            self.log_error("stream %s: upstream sent %d of %d bytes",
                           self.path, relayed, expected)
        if response.status < 200:
            # http.client takes only 100 Continue in its stride: anything else
            # informational (a 103 Early Hints) comes back as if final, with
            # the real response still unread on the upstream socket, and the
            # client was sent a 1xx it will never see the end of.
            reusable = False
            self.close_connection = True

        if reusable and response.isclosed():
            self.upstream.give_back(conn)
        else:
            _close(conn)

        try:
            self._record(response, sniffer, started, body)
        except Exception as exc:
            self.recorder.last_error = f"record: {type(exc).__name__}: {exc}"

    def _log_prompt(self, body: bytes | None, request_id: str | None):
        """Hand the request body to the recorder if config.json asks for any
        prompts at all; which ones is the recorder's business. After the
        relay, so the client never waits on any of this, and then only a
        clock read, the odd stat and a queue put."""
        try:
            self.config.refresh()
            rules = self.config.prompts
            if body and rules.models:
                self.recorder.prompt(body, self.path.split("?")[0], request_id, rules)
        except Exception as exc:
            self.recorder.last_error = f"prompt: {type(exc).__name__}: {exc}"

    def _record(self, response, sniffer: UsageSniffer, started: float,
                body: bytes | None = None):
        signal = {name: value for name, value in response.getheaders()
                  if KEEP.search(name) and not SECRET.search(name)}
        request_id = response.getheader("request-id")
        if signal:
            self.recorder.ratelimit(signal, request_id)
        self._log_prompt(body, request_id)

        sniffer.finish()
        self._usage = (sniffer.model, sniffer.input_tokens, sniffer.output_tokens,
                       sniffer.cache_creation, sniffer.cache_read)
        if sniffer.model or request_id:
            self.recorder.request({
                "ts": int(time.time()),
                "path": self.path.split("?")[0],
                "http_status": response.status,
                "request_id": request_id,
                "model": sniffer.model,
                "input_tokens": sniffer.input_tokens,
                "output_tokens": sniffer.output_tokens,
                "cache_creation_tokens": sniffer.cache_creation,
                "cache_read_tokens": sniffer.cache_read,
                "stop_reason": sniffer.stop_reason,
                "thinking_tokens": sniffer.thinking_tokens,
                "session_id": self.headers.get("X-Claude-Code-Session-Id"),
                "app": self.headers.get("x-app"),
                "duration_ms": int((time.monotonic() - started) * 1000),
            })

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _forward


class _Handshake(Exception):
    """A client that never got as far as speaking HTTP. Not worth a traceback."""


class TLSProxy(Proxy):
    """Same proxy, reached by impersonating the upstream name over TLS."""

    ingests_usage = False

    def setup(self):
        # Handshake here rather than at accept(), so a slow or dead client
        # stalls its own worker thread instead of the whole accept loop.
        try:
            self.request = self.server.tls.wrap_socket(self.request, server_side=True)
        except (ssl.SSLError, OSError) as exc:
            self.log_error("handshake %s: %s", self.client_address[0], exc)
            raise _Handshake(exc) from None
        super().setup()

    def finish(self):
        # wrap_socket moved the descriptor into the SSL socket and left the
        # original object empty. socketserver only ever closes the original,
        # so this one is ours: left to the GC, a traceback that keeps the
        # handler alive keeps the descriptor with it, and the process bleeds
        # to its fd limit one hung-up client at a time.
        try:
            super().finish()
        finally:
            try:
                self.request.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            _close(self.request)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def verify_request(self, request, client_address):
        # macOS accept() hands back a zero-length peer address when the client
        # resets between SYN and accept, and Python renders that as None. It
        # arrives on the accept path, where an exception would kill the whole
        # listener, so this has to be total.
        return client_address is not None

    def handle_error(self, request, client_address):
        """A dropped connection is weather, not an error.

        The default prints a full traceback per reset, which buried anything
        real in the launchd log.
        """
        exc = sys.exc_info()[1]
        if isinstance(exc, (_Handshake, ConnectionError, TimeoutError, BrokenPipeError)):
            return
        if Proxy.verbose:
            super().handle_error(request, client_address)
        else:
            sys.stderr.write(f"error from {client_address[0]}: "
                             f"{type(exc).__name__}: {exc}\n")


class TLSServer(Server):
    """Dual-stack listener on the privileged port, loopback clients only.

    macOS only demands privilege to bind a low port to a *specific* address, so
    the wildcard bind gets :443 without root. The flip side is that the socket
    is reachable from the network, hence the peer check below — it runs on the
    accept path, before the handshake, so a scanner gets a closed connection
    and never sees a certificate.
    """

    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

    def verify_request(self, request, client_address):
        return (super().verify_request(request, client_address)
                and is_loopback(client_address[0]))


def serve(args):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd_limit = raise_fd_limit()
    for line in ensure_certs():
        print(line, file=sys.stderr, flush=True)

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    # No h2: the relay speaks HTTP/1.1, and a browser offered h2 would take it.
    tls.set_alpn_protocols(["http/1.1"])
    tls.load_cert_chain(LEAF_CERT, LEAF_KEY)

    recorder = Recorder(args.db)
    recorder.start()

    # Warm the cache before the hosts entry can matter, and say out loud where
    # upstream actually lives: a wrong answer here is the one failure mode that
    # looks like Anthropic being down.
    resolver = Resolver()
    found = resolver.resolve(UPSTREAM_HOST)
    print(f"upstream {UPSTREAM_HOST} -> {', '.join(found) or 'UNRESOLVED'} "
          f"(via {', '.join(resolver.servers)})", file=sys.stderr, flush=True)

    Proxy.recorder = recorder
    Proxy.config = load_config(CONFIG_PATH)
    Proxy.upstream = Upstream(UPSTREAM_HOST, timeout=args.timeout, resolver=resolver)
    Proxy.started_at = time.monotonic()
    Proxy.counters = {"requests": 0, "errors": 0}
    Proxy.rates = Rates()
    Proxy.verbose = args.verbose

    plain = Server(("127.0.0.1", args.port), Proxy)
    try:
        secure = TLSServer(("::", args.tls_port), TLSProxy)
    except OSError as exc:
        plain.server_close()
        print(f"cannot listen on :{args.tls_port}: {exc}", file=sys.stderr)
        return 1
    secure.tls = tls

    expiry = cert_expiry(LEAF_CERT)
    leaf = f", leaf to {expiry:%Y-%m-%d}" if expiry else ""
    print(f"proxy -> https://{UPSTREAM_HOST}  on [::]:{args.tls_port} (tls{leaf}) "
          f"and 127.0.0.1:{args.port} (plain)  db={args.db}  fd_limit={fd_limit}",
          file=sys.stderr, flush=True)

    # The accept loop must not be able to die quietly. With the hosts entry in
    # place a stopped TLS listener takes every api.anthropic.com client on the
    # machine down with it, and launchd cannot see the difference because the
    # process is still alive.
    def guard(server):
        while True:
            try:
                server.serve_forever()
                return  # clean shutdown
            except Exception as exc:
                sys.stderr.write(f"tls accept loop died: "
                                 f"{type(exc).__name__}: {exc}; restarting\n")
                sys.stderr.flush()
                time.sleep(0.5)

    threading.Thread(target=guard, args=(secure,), daemon=True).start()
    try:
        plain.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        secure.shutdown()
        plain.server_close()
        secure.server_close()
    return 0


# --------------------------------------------------------------------------- #
# launchd
# --------------------------------------------------------------------------- #

def plist_body(port: int, tls_port: int, db: Path) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": ["/opt/homebrew/bin/uv", "run", str(SELF), "serve",
                             "--port", str(port), "--tls-port", str(tls_port),
                             "--db", str(db)],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ProcessType": "Background",
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "StandardOutPath": str(DATA_DIR / "launchd.out.log"),
        "StandardErrorPath": str(DATA_DIR / "launchd.err.log"),
    }


def _launchctl(*argv) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *argv], capture_output=True, text=True)


def install(args):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for line in ensure_certs():
        print(line)
    PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    PLIST_PATH.write_bytes(plistlib.dumps(
        plist_body(args.port, args.tls_port, args.db)))
    domain = f"gui/{os.getuid()}"
    _launchctl("bootout", f"{domain}/{LABEL}")  # ignore "not loaded"
    result = _launchctl("bootstrap", domain, str(PLIST_PATH))
    if result.returncode != 0:
        print(result.stderr.strip() or result.stdout.strip(), file=sys.stderr)
        return 1
    print(f"installed {PLIST_PATH}")
    for _ in range(20):
        time.sleep(0.25)
        if health(args.port) is not None:
            break
    rc = status(args)
    if not (ca_trusted() and hosts_entries()):
        print()
        trust(args)
    return rc


def uninstall(args):
    _launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
    if PLIST_PATH.exists():
        PLIST_PATH.unlink()
        print(f"removed {PLIST_PATH}")
    else:
        print("no launchd agent installed")
    print("\nThe intercept outlives the agent; back it out too, or every\n"
          f"{UPSTREAM_HOST} request on this machine fails:\n\n"
          f"  sudo sed -i '' '/{UPSTREAM_HOST}/d' /etc/hosts\n"
          "  sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder\n"
          f"  sudo security delete-certificate -c '{CA_SUBJECT}' {SYSTEM_KEYCHAIN}\n")
    return 0


def cert(args):
    changed = ensure_certs(force=args.force)
    for line in changed:
        print(line)
    if not changed:
        print("certificates are current")
    expiry = cert_expiry(LEAF_CERT)
    print(f"  CA   {CA_CERT}  (trusted: {'yes' if ca_trusted() else 'NO'})")
    print(f"  leaf {LEAF_CERT}"
          + (f"  (expires {expiry:%a %d %b %Y})" if expiry else ""))
    if changed and ca_trusted() and any("created CA" in line for line in changed):
        print("\nThe old CA is still in the keychain and no longer signs anything.")
        print(f"  sudo security delete-certificate -c '{CA_SUBJECT}' {SYSTEM_KEYCHAIN}")
    return 0


def trust(args):
    """Print what still needs root. Nothing here runs itself.

    The order is the whole point. Redirecting the name before every client
    trusts the CA breaks each of them until it restarts.
    """
    print("Three steps, in this order. Step 2 is the one that bites.\n")

    if ca_trusted():
        print("  [done] 1. CA is trusted in the system keychain\n")
    else:
        print("  # 1. trust the CA for every TLS client on this machine")
        print(f"  sudo security add-trusted-cert -d -r trustRoot \\\n"
              f"    -k {SYSTEM_KEYCHAIN} {CA_CERT}\n")

    stale = stale_clients()
    print("  # 2. restart every client that predates the CA. A process reads")
    print("  #    its trust store once, at startup, so anything already running")
    print("  #    rejects the certificate however the keychain is configured.")
    if stale:
        print(f"  #    still running from before the CA: {', '.join(stale)}")
        print("  #    quit Claude Desktop, exit other Claude Code sessions,")
        print("  #    restart Chrome, then re-run this command to confirm.\n")
    else:
        print("  #    nothing running predates the CA right now.\n")

    if hosts_entries():
        print(f"  [done] 3. /etc/hosts sends {UPSTREAM_HOST} to "
              f"{', '.join(hosts_entries())}")
    else:
        print(f"  # 3. send {UPSTREAM_HOST} to the proxy — last, and only once")
        print("  #    step 2 is clean, or you take every client down with it")
        print(f"  printf '\\n{HOSTS_MARK}\\n127.0.0.1 {UPSTREAM_HOST}\\n"
              f"::1 {UPSTREAM_HOST}\\n' | sudo tee -a /etc/hosts")
        print("  sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder")

    if os.environ.get("ANTHROPIC_BASE_URL"):
        print("\nAlso drop ANTHROPIC_BASE_URL from ~/.claude/settings.json and your\n"
              "shell profile: the whole point is that the base URL stays default,\n"
              "which is what Remote Control checks for.")
    return 0


def health(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/__proxy/health", timeout=3) as fh:
            return json.load(fh)
    except Exception:
        return None


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


class _Loopback(http.client.HTTPSConnection):
    """Dials the TLS listener but speaks to it as the upstream host, SNI and
    certificate check included: what a client sent there by /etc/hosts does."""

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _title(body: bytes) -> str:
    """An error page's <title>, else the start of the body, for one line."""
    text = body.decode("utf-8", "replace")
    match = re.search(r"<title>(.*?)</title>", text, re.I | re.S)
    text = " ".join((match.group(1) if match else text).split())
    return text if len(text) <= 80 else text[:77] + "..."


def roundtrip(port: int, timeout: float = 15) -> tuple[bool, str]:
    """One request through the TLS listener as a client would send it, minus
    credentials, so the API refuses it with a 401 and nothing is spent.

    Anything but that 401 means a client would be failing too, and the reply
    says where: a page from Cloudflare that never reached the API, the
    proxy's own 502 when it could not get out, or the API erroring for real.
    """
    started = time.monotonic()
    conn = _Loopback(UPSTREAM_HOST, port, timeout=timeout,
                     context=ssl.create_default_context(cafile=str(CA_CERT)))
    try:
        conn.request("POST", "/v1/messages", body=b"{}", headers={
            "Host": UPSTREAM_HOST,  # not host:port, off :443 as under test
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "User-Agent": "claude-ratelimit-proxy/status"})
        response = conn.getresponse()
        body = response.read()
    except ssl.SSLCertVerificationError as exc:
        return False, f"certificate rejected, as a client would: {exc.verify_message}"
    except ConnectionRefusedError:
        return False, f"connection refused on 127.0.0.1:{port}"
    except TimeoutError:
        return False, f"no reply within {timeout:g}s"
    except (OSError, http.client.HTTPException) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        _close(conn)
    ms = int((time.monotonic() - started) * 1000)

    try:
        error = json.loads(body)["error"]
        kind, message = error["type"], error.get("message", "")
    except Exception:
        kind = None
    if response.status == 401 and kind == "authentication_error":
        return True, (f"ok, API answered 401 authentication_error in {ms} ms "
                      f"({response.getheader('request-id')})")
    if kind:
        return False, f"API answered {response.status} {kind}: {message}"
    ray = response.getheader("cf-ray")
    if ray or (response.getheader("Server") or "").lower() == "cloudflare":
        return False, (f"Cloudflare {response.status} page, not the API: "
                       f"{_title(body)!r} (cf-ray {ray})")
    # Proxy.send_error puts its message in the reason phrase; the page is
    # a generic template.
    return False, (f"the proxy answered {response.status} {response.reason} "
                   f"itself, nothing came back from upstream")


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #

def _local(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%a %d %b %H:%M")


def _since(days: float) -> int:
    return int(time.time() - days * 86400)


def status(args):
    listed = _launchctl("print", f"gui/{os.getuid()}/{LABEL}")
    if listed.returncode == 0:
        state = re.search(r"state = (\S+)", listed.stdout)
        pid = re.search(r"pid = (\d+)", listed.stdout)
        print(f"launchd : {state.group(1) if state else '?'}"
              f"{'  pid ' + pid.group(1) if pid else ''}")
    else:
        print("launchd : not installed")

    info = health(args.port)
    if info is None:
        print(f"health  : NOT RESPONDING on 127.0.0.1:{args.port}")
    else:
        print(f"health  : ok, up {timedelta(seconds=int(info['uptime_s']))}, "
              f"{info['requests']} requests, {info['errors']} errors, "
              f"{info['rows_written']} rows written, {info['rows_dropped']} dropped")
        pool_dropped = info.get("pool_dropped", 0)
        pool_stale = info.get("pool_stale_timeout", 0)
        print(f"pool    : {pool_dropped} dead pooled conns dropped, "
              f"{pool_stale} stale-timeout recoveries")
        fds, limit = info.get("fds"), info.get("fd_limit")
        if fds is not None and limit:
            warn = "  <- near the limit, restart it" if fds > limit * 0.8 else ""
            print(f"fds     : {fds} of {limit} open{warn}")
        if info.get("last_write_error"):
            print(f"          last write error: {info['last_write_error']}")
        _print_prompt_log(info.get("prompt_log"), args.db)

    entries = hosts_entries()
    print(f"hosts   : {UPSTREAM_HOST} -> {', '.join(entries) if entries else 'NOT intercepted'}")

    expiry = cert_expiry(LEAF_CERT)
    if expiry is None:
        print("cert    : no leaf certificate yet (run: proxy.py cert)")
    else:
        left = (expiry - datetime.now(timezone.utc)).days
        print(f"cert    : leaf expires {expiry:%a %d %b %Y} ({left}d), "
              f"CA {'trusted' if ca_trusted() else 'NOT TRUSTED'}")
    stale = stale_clients()
    if stale:
        print(f"stale   : started before the CA, so will reject it until "
              f"restarted: {', '.join(stale)}")

    listening = _listening(args.tls_port)
    print(f"tls     : {'listening' if listening else 'NOT LISTENING'} on :{args.tls_port}")
    if listening:
        ok, line = roundtrip(args.tls_port)
        print(f"trip    : {line if ok else 'FAILED: ' + line}")

    env = os.environ.get("ANTHROPIC_BASE_URL")
    if env:
        print(f"env     : ANTHROPIC_BASE_URL={env}  <- unset this, it disables "
              f"Remote Control")

    if not args.db.exists():
        print(f"db      : {args.db} does not exist yet")
        return 0
    with connect(args.db, readonly=True) as conn:
        row = conn.execute("SELECT * FROM ratelimit ORDER BY ts DESC LIMIT 1").fetchone()
        samples = conn.execute("SELECT COUNT(*) c FROM ratelimit").fetchone()["c"]
        reqs = conn.execute("SELECT COUNT(*) c FROM requests").fetchone()["c"]
        shifts, _ = _shifts(conn, since=_since(14))
    print(f"db      : {args.db}  ({samples} signal rows, {reqs} requests)")
    if row is None:
        print("signal  : nothing recorded yet")
        _print_claude_usage(args.db)
        return 0
    print(f"\nlatest signal ({_local(row['ts'])}), status {row['status']}:")
    for label, util, reset in (("5h ", row["five_h_utilization"], row["five_h_reset"]),
                               ("7d ", row["seven_d_utilization"], row["seven_d_reset"]),
                               ("7d opus", row["opus_utilization"], row["opus_reset"])):
        if util is None:
            continue
        bar = "#" * int(round(util * 40)) + "." * (40 - int(round(util * 40)))
        when = f"resets {_local(reset)}" if reset else ""
        print(f"  {label:<8} {util * 100:5.1f}%  [{bar}]  {when}")
    for _, t1, u0, u1, _ in shifts:
        print(f"\nDENOMINATOR SHIFT {_local(t1)}: 7d jumped {u0 * 100:.0f}% -> "
              f"{u1 * 100:.0f}% on traffic that cannot explain it; the weekly "
              f"cap moved x{u0 / u1:.2f}.  See `proxy.py calibrate`.")
    _print_claude_usage(args.db, signal_ts=row["ts"])
    return 0


def _prompt_count(db: Path) -> int:
    """Rows in prompts, 0 for a database that predates the table."""
    try:
        with connect(db, readonly=True) as conn:
            return conn.execute("SELECT COUNT(*) c FROM prompts").fetchone()["c"]
    except sqlite3.Error:
        return 0


def _print_prompt_log(log: dict | None, db: Path):
    """Prompt logging as the running proxy has it, said only when it is on or
    config.json failed to load: when off it is the default, not news."""
    if not log:
        return
    if log.get("error"):
        print(f"config  : {log['error']}\n"
              f"          not loaded; the last good config is still in force")
    if log.get("models"):
        print(f"prompts : logging {', '.join(log['models'])} "
              f"({_prompt_count(db)} captured)")


USAGE_STALE_AFTER = 86400  # seconds of signal with no claude.ai snapshot


def _print_claude_usage(db: Path, signal_ts: int | None = None):
    """The latest claude.ai usage row, if the extension has ever sent one.
    With `signal_ts`, the latest header row's time, flags snapshots that
    stopped while traffic went on: the extension is gone or failing."""
    try:
        # closing(), not the connection's own `with`, which only commits.
        with contextlib.closing(connect(db, readonly=True)) as conn:
            row = conn.execute("SELECT * FROM claude_usage "
                               "ORDER BY ts DESC, id DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return  # older database, table not there yet
    if row is None:
        return
    meters = [(label, row[column], "") for label, column in
              (("5h", "five_h_utilization"), ("7d", "seven_d_utilization"))]
    # A model-scoped weekly meter runs against half the weekly cap.
    meters += [(f"7d {name}", share, " (of half the weekly cap)") for name, share in
               sorted((json.loads(row["scoped"]) if row["scoped"] else {}).items())]
    print(f"\nlatest claude.ai usage ({_local(row['ts'])}): "
          + "  ".join(f"{label} {share * 100:.0f}%{note}"
                      for label, share, note in meters if share is not None))
    if signal_ts is not None and signal_ts - row["ts"] > USAGE_STALE_AFTER:
        print(f"  STALE: no claude.ai usage for {(signal_ts - row['ts']) / 86400:.1f} "
              f"days of signal; is usage-extension still loaded in Chrome?")
    if not row["breakdown"]:
        return
    # As captured on 23 Sep: rows of {key, display_name, percent}, in the
    # page's own order. Anything else is shown raw rather than guessed at.
    breakdown = json.loads(row["breakdown"])
    rows = breakdown.get("rows") if isinstance(breakdown, dict) else None
    parts = []
    for entry in rows if isinstance(rows, list) else []:
        if not isinstance(entry, dict):
            continue
        label = next((entry[k] for k in ("display_name", "key")
                      if isinstance(entry.get(k), str)), None)
        share = entry.get("percent")
        if label and isinstance(share, (int, float)) and not isinstance(share, bool):
            parts.append(f"{label} {share:.0f}%")
    if parts:
        print(f"  this week by surface: {', '.join(parts)}")
    else:
        raw = json.dumps(breakdown, separators=(",", ":"))
        print("  this week by surface: (unrecognised) "
              + (raw if len(raw) <= 60 else raw[:57] + "..."))


def history(args):
    if not args.db.exists():
        print("no database yet", file=sys.stderr)
        return 1
    with connect(args.db, readonly=True) as conn:
        rows = conn.execute(
            "SELECT * FROM ratelimit WHERE ts >= ? ORDER BY ts", (_since(args.days),)
        ).fetchall()
    if not rows:
        print("no samples in that window")
        return 0
    print(f"{'when':<18} {'5h':>7} {'7d':>7} {'opus':>7}  status")
    for row in rows:
        def pct(value):
            return f"{value * 100:6.1f}%" if value is not None else "      -"
        flags = row["status"] or ""
        if row["retry_after"]:
            flags += f" retry-after={row['retry_after']}"
        print(f"{_local(row['ts']):<18} {pct(row['five_h_utilization'])} "
              f"{pct(row['seven_d_utilization'])} {pct(row['opus_utilization'])}  {flags}")
    return 0


def usage(args):
    if not args.db.exists():
        print("no database yet", file=sys.stderr)
        return 1
    with connect(args.db, readonly=True) as conn:
        rows = conn.execute(
            "SELECT * FROM requests WHERE ts >= ? AND model IS NOT NULL",
            (_since(args.days),)).fetchall()
    if not rows:
        print("no requests in that window")
        return 0
    per: dict[str, list[int]] = collections.defaultdict(lambda: [0, 0, 0, 0, 0, 0])
    for row in rows:
        agg = per[row["model"]]
        cost = credits(row["model"], row["input_tokens"], row["output_tokens"],
                       row["cache_creation_tokens"], row["cache_read_tokens"] or 0,
                       at=row["ts"])
        agg[0] += 1
        agg[1] += cost
        agg[2] += row["input_tokens"]
        agg[3] += row["cache_creation_tokens"]
        agg[4] += row["output_tokens"]
        agg[5] += row["cache_read_tokens"]
    span = f"{_local(min(r['ts'] for r in rows))} -> {_local(max(r['ts'] for r in rows))}"
    print(f"{len(rows)} requests   {span}\n")
    for model, agg in sorted(per.items(), key=lambda kv: -kv[1][1]):
        unpriced = "" if model in PRICE else "  (unpriced)"
        print(f"  {model:<26} {agg[1]:>12,} cr  n {agg[0]:>5}  in {agg[2]:>10,}  "
              f"cw {agg[3]:>11,}  out {agg[4]:>9,}  cr-read {agg[5]:>12,}{unpriced}")
    print(f"\n  TOTAL: {sum(a[1] for a in per.values()):,} credits")
    return 0


PROMPT_PREVIEW = 2000  # characters of each block the default view shows
PROMPT_TAIL = 3  # messages the default view shows, counting back from the last


def _clip(text: str) -> str:
    if len(text) <= PROMPT_PREVIEW:
        return text
    return f"{text[:PROMPT_PREVIEW]}... [{len(text) - PROMPT_PREVIEW:,} more chars]"


def _blocks(content) -> list[str]:
    """A system prompt or message content, one string per block. Text is
    shown, clipped; anything else by its type and the gist of it."""
    if isinstance(content, str):
        return [_clip(content)]
    if not isinstance(content, list):
        return [_clip(json.dumps(content))]
    out = []
    for block in content:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text":
            out.append(_clip(str(block.get("text", ""))))
        elif kind == "tool_use":
            out.append(f"[tool_use {block.get('name')}] "
                       + _clip(json.dumps(block.get("input"))))
        elif kind == "tool_result":
            inner = block.get("content")
            out.append("[tool_result] " + " / ".join(_blocks(inner) if inner else []))
        elif kind in ("thinking", "redacted_thinking"):
            out.append(f"[{kind}]")
        else:
            out.append(f"[{kind}]" if kind else _clip(json.dumps(block)))
    return out


def _print_prompt(request: dict):
    """The parts of a Messages request that say what it is for: its settings,
    the system prompt in full, and how the conversation ends."""
    settings = {k: v for k, v in request.items() if k not in ("system", "messages", "tools")}
    for key, value in settings.items():
        print(f"{key}: {json.dumps(value)}")
    tools = request.get("tools")
    if tools:
        names = [t.get("name") for t in tools if isinstance(t, dict)]
        print(f"tools: {len(tools)} ({', '.join(map(str, names))})")
    if "system" in request:
        print("\n--- system ---")
        for text in _blocks(request["system"]):
            print(text)
    messages = request.get("messages")
    if isinstance(messages, list):
        skipped = max(0, len(messages) - PROMPT_TAIL)
        print(f"\n--- messages: {len(messages)}"
              + (f", the last {PROMPT_TAIL} shown" if skipped else "") + " ---")
        for index, message in enumerate(messages[skipped:], start=skipped):
            if not isinstance(message, dict):
                continue
            print(f"\n[{index}] {message.get('role')}:")
            for text in _blocks(message.get("content")):
                print(f"  {text}")


def prompts(args):
    """The prompts config.json had captured, or one of them in full."""
    if not args.db.exists():
        print("no database yet", file=sys.stderr)
        return 1
    try:
        with connect(args.db, readonly=True) as conn:
            if args.request_id or args.id is not None:
                column, key = (("request_id", args.request_id) if args.request_id
                               else ("id", args.id))
                row = conn.execute(f"SELECT * FROM prompts WHERE {column} = ? "
                                   "ORDER BY id DESC LIMIT 1", (key,)).fetchone()
                rows = None
            else:
                # Newest first, to take the latest N, then turned back round.
                rows = conn.execute(
                    "SELECT p.id, p.ts, p.model, p.request_id, p.bytes, p.truncated,"
                    " r.output_tokens, r.stop_reason FROM prompts p"
                    " LEFT JOIN requests r ON r.request_id = p.request_id"
                    " WHERE (p.model = ? OR p.model GLOB ?) ORDER BY p.id DESC LIMIT ?",
                    (args.model, args.model, args.limit)).fetchall()[::-1]
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        print("no prompts captured: this database predates prompt logging")
        return 0

    if rows is not None:
        if not rows:
            print("no prompts captured"
                  + ("" if args.model == "*" else f" for {args.model}"))
            return 0
        print(f"{'id':>5}  {'when':<16} {'model':<24} {'request id':<32} "
              f"{'bytes':>11} {'out':>6}  stop")
        for r in rows:
            out = "-" if r["output_tokens"] is None else f"{r['output_tokens']:,}"
            cut = "  (truncated)" if r["truncated"] else ""
            print(f"{r['id']:>5}  {_local(r['ts']):<16} {r['model'] or '-':<24} "
                  f"{r['request_id'] or '-':<32} {r['bytes']:>11,} {out:>6}  "
                  f"{r['stop_reason'] or '-'}{cut}")
        return 0

    if row is None:
        print(f"no prompt captured for {args.request_id or f'id {args.id}'}",
              file=sys.stderr)
        return 1
    body = prompt_body(row)
    print(f"# {row['model']}  {row['path']}  {_local(row['ts'])}  "
          f"request {row['request_id'] or '-'}  {row['bytes']:,} bytes"
          + (f", truncated to {len(body):,}" if row["truncated"] else ""),
          file=sys.stderr if args.full else sys.stdout)
    try:
        request = _strict_json(body)
    except ValueError:  # cut short, most likely: show what there is
        print(body.decode("utf-8", errors="replace"))
        return 0
    if args.full or not isinstance(request, dict):
        print(json.dumps(request, indent=2, ensure_ascii=False))
    else:
        _print_prompt(request)
    return 0


# --------------------------------------------------------------------------- #
# Calibration
# --------------------------------------------------------------------------- #

# The plan meters report utilisation, never the denominator, so a change to the
# weekly allowance is invisible in the number itself -- it shows up only as a
# jump no recorded traffic can account for. Anthropic ran a +50% weekly
# promotion through Sep 2026 and replaced it with a permanent +25%, so this
# does move, as does the plan itself. Nominal figures from
# she-llac.com/claude-limits. Each entry holds from its start until the next:
# (start, plan, nominal weekly credits, multiplier in force).
PLANS = (
    (0, "Max 20x", 83_333_333, 1.5),
    # 14 Sep US time; the +25% held for every week fitted since.
    (int(datetime(2026, 9, 14, 7, tzinfo=timezone.utc).timestamp()),
     "Max 20x", 83_333_333, 1.25),
    (int(datetime(2026, 10, 17, 13, tzinfo=timezone.utc).timestamp()),  # 18 Oct AEDT
     "Max 5x", 41_666_700, 1.25),
    # 17:28:52 AEDT 3 Nov, first zeroed header; 5h restarted, 7d reset unmoved.
    (int(datetime(2026, 11, 3, 6, 28, 52, tzinfo=timezone.utc).timestamp()),
     "Max 20x", 83_333_333, 1.25),
)


def plan_at(ts: float) -> tuple:
    return [p for p in PLANS if p[0] <= ts][-1]


def weekly_cap(ts: float) -> float:
    """The weekly denominator in force at `ts`, in credits."""
    _, _, nominal, mult = plan_at(ts)
    return nominal * mult
# The proxy only sees one machine's traffic; measured against the headers it
# accounts for roughly half to three quarters of what the account is charged.
# Detection assumes the pessimistic end so quiet windows do not false-positive.
VISIBLE_SHARE = 0.5


def _oi(row) -> float | None:
    """7d_oi ("overage included") utilisation, which rides in the extra blob.

    A second weekly meter running the same numerator over a smaller
    denominator: it reads ~1.2x the plain 7d figure, and is only emitted when
    representative_claim says it is the one being enforced.
    """
    try:
        extra = json.loads(row["extra"] or "{}")
    except ValueError:
        return None
    value = extra.get("anthropic-ratelimit-unified-7d_oi-utilization")
    return float(value) if value else None


def _credits_between(conn, t0: int, t1: int) -> int:
    rows = conn.execute(
        "SELECT ts, model, input_tokens i, output_tokens o, cache_creation_tokens c, "
        "cache_read_tokens r "
        "FROM requests WHERE model IS NOT NULL AND model != '' "
        "AND ts > ? AND ts <= ?", (t0, t1))
    return sum(credits(r["model"], r["i"], r["o"], r["c"], r["r"] or 0, at=r["ts"])
               for r in rows)


def _shifts(conn, cap: float | None = None, since: int = 0):
    """Utilisation jumps too large for the traffic recorded between them.

    Both readings are scaled by the same unrecorded-traffic factor, so their
    ratio reads the denominator cleanly even though the proxy sees only part of
    the account's usage. Without `cap`, each jump is judged against the plan
    in force when it happened.
    """
    rows = conn.execute(
        "SELECT ts, seven_d_utilization u, seven_d_reset r FROM ratelimit "
        "WHERE seven_d_utilization IS NOT NULL AND ts >= ? ORDER BY ts",
        (since,)).fetchall()
    found, examined = [], 0
    prev = None
    for row in rows:
        if (prev is None or row["r"] != prev["r"] or not prev["u"]
                or plan_at(row["ts"]) != plan_at(prev["ts"])):
            # The window rolled over, or a plan switch zeroed the meter without
            # moving the reset; utilisation legitimately drops.
            prev = row
            continue
        if not row["u"] or row["u"] < prev["u"]:
            # A long response finishing late carries the level from when it
            # started; inside a window the meter only rises.
            continue
        examined += 1
        spent = _credits_between(conn, prev["ts"], row["ts"])
        # 0.01 of quantisation on each reading, plus whatever traffic explains.
        explained = spent / VISIBLE_SHARE / (cap or weekly_cap(row["ts"])) + 0.02
        if row["u"] - prev["u"] > explained:
            found.append((prev["ts"], row["ts"], prev["u"], row["u"], spent))
        prev = row
    return found, examined


def _ratio_bounds(pairs):
    """Tightest constant ratio consistent with every (7d, 7d_oi) pair.

    Both meters round to two decimals, so each pair only pins the ratio to an
    interval. A non-empty intersection means one constant explains them all --
    that is, they share a numerator and differ only in denominator.
    """
    low, high = 0.0, math.inf
    for base, oi in pairs:
        low = max(low, (oi - 0.005) / (base + 0.005))
        high = min(high, (oi + 0.005) / (base - 0.005))
    return low, high


def calibrate(args):
    """Estimate the weekly denominator and flag it changing under us."""
    if not args.db.exists():
        print("no database yet", file=sys.stderr)
        return 1
    with connect(args.db, readonly=True) as conn:
        latest = conn.execute(
            "SELECT * FROM ratelimit WHERE seven_d_utilization IS NOT NULL "
            "ORDER BY ts DESC LIMIT 1").fetchone()
        if latest is None:
            print("no 7d signal recorded yet", file=sys.stderr)
            return 1
        reset = latest["seven_d_reset"] or int(time.time())
        start = reset - 7 * 86400
        spent = _credits_between(conn, start, latest["ts"])
        first = conn.execute(
            "SELECT MIN(ts) t FROM requests WHERE model IS NOT NULL "
            "AND model != '' AND ts >= ?", (start,)).fetchone()["t"]
        pairs = sorted({(r["seven_d_utilization"], _oi(r)) for r in conn.execute(
            "SELECT seven_d_utilization, extra FROM ratelimit "
            "WHERE seven_d_utilization IS NOT NULL")
            if r["seven_d_utilization"] and _oi(r)})
        shifts, examined = _shifts(conn, args.cap)

    util = latest["seven_d_utilization"]
    _, plan, nominal, _ = plan_at(latest["ts"])
    print(f"7d window : {_local(start)} -> {_local(reset)}")
    print(f"reported  : {util * 100:.0f}% at {_local(latest['ts'])}"
          f"   (claim: {latest['representative_claim'] or '-'})")
    print(f"recorded  : {spent:,} credits, this machine only")
    print(f"plan      : {plan}, nominal {nominal:,} credits a week")

    # recorded/reported only bounds the denominator if the proxy was running
    # for the whole window; otherwise it is missing days, not just machines.
    partial = first is None or first > start + 3600
    if partial:
        missed = (first - start) / 86400 if first else 7.0
        print(f"\ndenominator : no bound -- the proxy missed the first "
              f"{missed:.1f} days of\n  this window, so recorded credits are "
              f"not comparable to the reported figure.")
    else:
        floor = spent / util if util else 0
        print(f"\ndenominator >= {floor:,.0f} credits (recorded / reported; a "
              f"floor, since\n  the proxy never sees the whole account)")
        for mult in (1.0, 1.25, 1.5):
            cap = nominal * mult
            note = "  <- ruled out by the floor" if cap < floor else ""
            print(f"    {mult:>4}x nominal = {cap:>13,.0f}{note}")

    if pairs:
        low, high = _ratio_bounds(pairs)
        print(f"\n7d vs 7d_oi, {len(pairs)} distinct paired readings:")
        print("    " + "  ".join(f"{b:.2f}/{o:.2f}" for b, o in pairs))
        if low <= high:
            print(f"  one constant ratio fits every pair: [{low:.3f}, {high:.3f}]")
            print(f"  -> same numerator, two denominators; at 1.2 that is "
                  f"{nominal * 1.5:,.0f} and {nominal * 1.25:,.0f}")
        else:
            print("  no single ratio fits: the meters differ in more than "
                  "their denominator")

    if shifts:
        print("\nDENOMINATOR SHIFT")
        for t0, t1, u0, u1, between in shifts:
            gap = (t1 - t0) / 3600
            cap = args.cap or weekly_cap(t1)
            print(f"  {_local(t0)} -> {_local(t1)} ({gap:.1f}h apart)")
            print(f"    7d {u0 * 100:.0f}% -> {u1 * 100:.0f}% on {between:,} "
                  f"credits of recorded traffic")
            print(f"    denominator moved x{u0 / u1:.3f}  "
                  f"({cap:,.0f} -> {cap * u0 / u1:,.0f} if it started there)")
    else:
        print(f"\nno unexplained jump across {examined} sample gaps: the "
              f"denominator has held steady\n  throughout everything recorded.")
    return 0


# --------------------------------------------------------------------------- #

COMMANDS = ("serve", "install", "uninstall", "status", "history", "usage",
            "prompts", "calibrate", "cert", "trust")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or (argv[0] not in COMMANDS and argv[0] not in ("-h", "--help")):
        argv.insert(0, "serve")  # bare `proxy.py` runs the proxy

    # --db / --port belong to every subcommand, so they may follow it.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", type=Path, default=DB_PATH)
    common.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="plain-HTTP fallback listener")
    common.add_argument("--tls-port", type=int, default=DEFAULT_TLS_PORT,
                        help="TLS listener the hosts entry points at")

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name, help_text, **kwargs):
        return sub.add_parser(name, help=help_text, parents=[common], **kwargs)

    run = add("serve", "run the proxy in the foreground")
    run.add_argument("--timeout", type=int, default=900)
    run.add_argument("--verbose", action="store_true")
    run.set_defaults(func=serve)

    add("install", "install and start the launchd agent").set_defaults(func=install)
    add("uninstall", "stop and remove the launchd agent").set_defaults(func=uninstall)
    add("status", "agent state, health and latest signal").set_defaults(func=status)
    add("trust", "print the sudo steps for the CA and /etc/hosts").set_defaults(func=trust)

    certs = add("cert", "create or renew the CA and leaf certificate")
    certs.add_argument("--force", action="store_true",
                       help="regenerate the CA too; it must then be re-trusted")
    certs.set_defaults(func=cert)

    hist = add("history", "utilisation samples over time")
    hist.add_argument("--days", type=float, default=7)
    hist.set_defaults(func=history)

    use = add("usage", "tokens and credits by model")
    use.add_argument("--days", type=float, default=7)
    use.set_defaults(func=usage)

    logged = add("prompts", "request bodies captured for the models config.json names")
    logged.add_argument("--model", default="*", help="model name or glob to list")
    logged.add_argument("--limit", type=int, default=50, help="list the latest N")
    logged.add_argument("--request-id", help="show the prompt for this request")
    logged.add_argument("--id", type=int, help="show the prompt with this row id")
    logged.add_argument("--full", action="store_true",
                        help="with --request-id/--id: the whole body as JSON")
    logged.set_defaults(func=prompts)

    cal = add("calibrate", "infer the weekly denominator, flag it changing")
    cal.add_argument("--cap", type=float, default=None,
                     help="denominator believed in force, for the jump test "
                          "(default: the plan in force at each jump)")
    cal.set_defaults(func=calibrate)

    args = parser.parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
