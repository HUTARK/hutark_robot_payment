#!/usr/bin/env python3
"""
recharge_api.py - Hutark AI-plan backend: Razorpay payment -> signed recharge code.

Endpoints (full reference in SERVER_SETUP.md)
  GET  /health                       {"ok": true}
  GET  /ai-plan/plans                [{plan_id, price_inr, credit_inr, days}]
  POST /ai-plan/order    {robot_id, plan_id}           -> Razorpay order for checkout
  POST /ai-plan/confirm  {razorpay_order_id, razorpay_payment_id, razorpay_signature}
                                                       -> {code, recharge_id, ...}
  POST /ai-plan/webhook  Razorpay webhook (payment.captured) - issues the code even
                         if the app never calls /confirm
  GET  /ai-plan/pending?robot_id=X   codes issued for X, not yet applied
                                     (first call of a listed robot: free first month)
                                     (the robot polls this itself)
  POST /ai-plan/applied  {recharge_id}                 -> mark a code as applied
  GET  /ai-plan/robot?robot_id=X     is X a Hutark robot (+ model), for the pay page
  GET  /ai-plan/recharge-status?recharge_id=pay_X      applied yet? (pay page)
  GET  /recharge[?robot=X]           customer payment web page (web/recharge.html)
  GET  /, /terms, /privacy, /refunds, /delivery, /contact   public website (web/site/)
  POST /ai-plan/checkin  {robot_id, plan, version}     the robot's regular check:
                                     reports its plan usage, answers like /pending
  GET  /admin, /admin/api/*          internal dashboard (admin.py; nginx login)

Safety
  * The price comes from the ORDER stored here, never from the app.
  * /confirm checks the checkout signature HMAC-SHA256(order_id|payment_id,
    key secret); /webhook checks X-Razorpay-Signature = HMAC-SHA256(raw body,
    webhook secret).
  * One payment = one code (payment_id is the PRIMARY KEY, order_id is UNIQUE).
    If /confirm and the webhook race, the loser of the INSERT gets an
    IntegrityError and returns the winner's code. Even the losing code is
    harmless: it carries the same recharge_id, and a robot accepts each
    recharge_id only once.
  * Per-IP rate limits (in memory, per gunicorn worker) and a 64 KB body limit.

Config: environment variables only (see REQUIRED_ENV). Missing ones stop the
app at startup, so a broken /etc/hutark-ai.env shows up in `journalctl`.
Factory robot list: table `robots`, managed in the admin dashboard. Orders
are accepted only for robots on it, so a typo cannot pay for a robot that
does not exist. Optional AI_PLAN_ROBOTS = a robots.txt (one robot_id per
line, optionally followed by the model, `#` comments) whose lines are
imported into the table whenever the file changes.

Local run (test keys):  python recharge_api.py   (listens on 127.0.0.1:8080)
Production:             gunicorn -w 2 -b 127.0.0.1:8080 recharge_api:app
"""
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager

import requests
from flask import Flask, jsonify, redirect, request, send_from_directory
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix

import ai_recharge
import records

# ── PLANS (business decision) ─────────────────────────────────────────────
# price_inr = what the customer pays; credit_inr = rupees of OpenAI usage the
# robot allows. The difference is Hutark's margin / service fee.
PLANS = {
    "monthly": {"price_inr": 499, "credit_inr": 300, "days": 30},
}

# First month free: the first time a robot on the factory list asks
# /ai-plan/pending and has never had a recharge, it gets this plan for free
# (recharge_id "free_<robot_id>", so at most once per robot, ever).
# None switches it off. Needs the factory list (AI_PLAN_ROBOTS).
FREE_FIRST_MONTH = {"credit_inr": 300, "days": 30}

# Robots refuse codes older than 7 days. An unapplied code older than this
# (robot switched off for a week) is re-signed - same recharge_id, credit and
# days, so it still works only once - before /pending hands it out again.
REFRESH_CODES_AFTER_S = 6 * 86400

# "Last updated" date shown on the policy pages - change it when you edit them.
SITE_UPDATED = "7 December 2026"

REQUIRED_ENV = ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET",
                "RAZORPAY_WEBHOOK_SECRET", "HUTARK_AI_PRIVATE_KEY", "AI_PLAN_DB")

RAZORPAY_ORDERS_URL = "https://api.razorpay.com/v1/orders"
MAX_BODY_BYTES = 64 * 1024          # Razorpay webhooks are a few KB

# (requests, per seconds) per client IP, per gunicorn worker. Generous because
# mobile carriers put many customers behind one IP (CGNAT).
RATE_LIMITS = {
    "order":   (20, 60),
    "confirm": (40, 60),
    "lookup":  (120, 60),           # /pending and /applied
}

ROBOT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RZP_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")     # order_XXXX / pay_XXXX
RECHARGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")   # pay_XXXX / free_<robot_id>
VERSION_RE = re.compile(r"^[A-Za-z0-9._+-]{1,40}$")      # robot software, e.g. v1.0.7
PLAN_REASONS = {"ok", "no_plan", "expired", "credit_used_up"}
IST_OFFSET_S = 5.5 * 3600


def ist_day(ts):
    """'YYYY-MM-DD' of a unix time in India Standard Time."""
    return time.strftime("%Y-%m-%d", time.gmtime(ts + IST_OFFSET_S))

log = logging.getLogger("hutark-ai")

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
# Razorpay Checkout runs its own script and iframe; nothing else may.
WEB_CSP = ("default-src 'self'; script-src 'self' https://checkout.razorpay.com; "
           "frame-src https://api.razorpay.com https://checkout.razorpay.com; "
           "connect-src 'self' https://*.razorpay.com; "
           "img-src 'self' data: https://*.razorpay.com; "
           "style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; "
           "form-action https://api.razorpay.com; frame-ancestors 'none'")

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders(
    order_id TEXT PRIMARY KEY, robot_id TEXT NOT NULL, plan_id TEXT NOT NULL,
    amount_paise INTEGER NOT NULL, created REAL NOT NULL,
    credit_inr REAL, days INTEGER);
CREATE TABLE IF NOT EXISTS recharges(
    payment_id TEXT PRIMARY KEY, order_id TEXT UNIQUE, robot_id TEXT,
    credit_inr REAL, days INTEGER, code TEXT, created REAL,
    applied INTEGER NOT NULL DEFAULT 0, applied_at REAL, source TEXT);
-- What each robot last reported at check-in (for the admin dashboard).
CREATE TABLE IF NOT EXISTS robot_status(
    robot_id TEXT PRIMARY KEY, last_seen REAL NOT NULL, version TEXT,
    active INTEGER, reason TEXT, credit_inr REAL, used_inr REAL,
    remaining_inr REAL, days_left REAL, valid_until REAL, answers INTEGER,
    recharge_id TEXT);
-- Factory robot list (admin dashboard; robots.txt lines are imported).
CREATE TABLE IF NOT EXISTS robots(
    robot_id TEXT PRIMARY KEY, model TEXT, serial TEXT, notes TEXT,
    active INTEGER NOT NULL DEFAULT 1, added REAL, added_by TEXT,
    updated REAL, updated_by TEXT, source TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS robots_id_nocase ON robots(upper(robot_id));
-- What happened to a robot (record changes; see records.py), and warranty claims.
CREATE TABLE IF NOT EXISTS robot_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT, robot_id TEXT NOT NULL, at REAL NOT NULL,
    by TEXT, kind TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS robot_events_robot ON robot_events(robot_id, at);
CREATE TABLE IF NOT EXISTS claims(
    id INTEGER PRIMARY KEY AUTOINCREMENT, robot_id TEXT NOT NULL, title TEXT NOT NULL,
    description TEXT, category TEXT, reported_on TEXT, status TEXT NOT NULL,
    assigned_team TEXT, in_warranty INTEGER, warranty_decision TEXT, resolution TEXT,
    parts_replaced TEXT, cost_inr REAL, opened REAL, opened_by TEXT, updated REAL,
    updated_by TEXT, closed REAL);
CREATE INDEX IF NOT EXISTS claims_robot ON claims(robot_id);
CREATE TABLE IF NOT EXISTS claim_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT, claim_id INTEGER NOT NULL, at REAL NOT NULL,
    by TEXT, kind TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS claim_events_claim ON claim_events(claim_id, at);
-- Usage per robot per day (IST) and plan: the last values reported that day.
CREATE TABLE IF NOT EXISTS usage_daily(
    robot_id TEXT NOT NULL, day TEXT NOT NULL, recharge_id TEXT NOT NULL,
    used_inr REAL, answers INTEGER, credit_inr REAL, updated REAL,
    PRIMARY KEY(robot_id, day, recharge_id));
"""
# columns added after the first version (older databases get them via ALTER)
MIGRATIONS = {
    "orders": [("credit_inr", "REAL"), ("days", "INTEGER"),
               ("mode", "TEXT")],                # "test" / "live" Razorpay keys
    "recharges": [("applied", "INTEGER NOT NULL DEFAULT 0"),
                  ("applied_at", "REAL"), ("source", "TEXT"),
                  ("code_issued", "REAL")],      # when `code` was signed
    # robot record (records.py): life cycle, sale, customer, warranty
    "robots": [("status", "TEXT"), ("hw_revision", "TEXT"), ("build_date", "TEXT"),
               ("sale_date", "TEXT"), ("warranty_start", "TEXT"),
               ("warranty_months", "INTEGER"), ("customer_name", "TEXT"),
               ("customer_phone", "TEXT"), ("customer_email", "TEXT"),
               ("customer_city", "TEXT"),
               # per-robot price (admin dashboard); NULL = standard plan
               ("price_inr", "INTEGER"), ("plan_credit_inr", "INTEGER"),
               ("plan_days", "INTEGER")],
}
RECHARGE_COLS = "payment_id, order_id, robot_id, credit_inr, days, code, created"


MODEL_RE = re.compile(r"^[A-Za-z0-9 ._()-]{1,40}$")
SERIAL_RE = re.compile(r"^[A-Za-z0-9._/-]{1,64}$")
NOTES_MAX = 200


class RobotRegistry:
    """The factory robot list, kept in the database (table `robots`).

    Robots are added in the admin dashboard. The old robots.txt
    (AI_PLAN_ROBOTS) still works for ADDING robots: its lines are imported
    whenever the file changes (removing a line does nothing - disable the
    robot in the dashboard instead).

    The list is in force (unknown robots are refused) when AI_PLAN_ROBOTS is
    set or the table holds any robot. A disabled robot counts as unknown.
    Matching ignores upper/lower case; the id is always returned exactly as
    stored, because the robot compares the id in its code with its own id."""

    def __init__(self, path, db):
        self.path, self.db = path, db
        self._mtime = None
        self._file_error_logged = False
        self._lock = threading.Lock()

    def _sync_file(self):
        if not self.path:
            return
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except OSError as e:
            if not self._file_error_logged:
                log.error("robot list %s unreadable: %s", self.path, type(e).__name__)
                self._file_error_logged = True
            return
        if mtime == self._mtime:
            return
        rows = []
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                parts = line.split("#", 1)[0].split(None, 1)
                if parts and ROBOT_ID_RE.match(parts[0]):
                    model = parts[1].strip()[:40] if len(parts) > 1 else None
                    rows.append((parts[0], model))
        now, added = time.time(), 0
        with self.db() as con:
            for rid, model in rows:
                added += con.execute(
                    "INSERT OR IGNORE INTO robots(robot_id, model, active, added, "
                    "added_by, source) VALUES (?,?,1,?,'robots.txt','file')",
                    (rid, model, now)).rowcount
        self._mtime, self._file_error_logged = mtime, False
        log.info("robot list file read: %d robots, %d new", len(rows), added)

    @property
    def enabled(self):
        with self._lock:
            self._sync_file()
        if self.path:
            return True
        with self.db() as con:
            return con.execute("SELECT 1 FROM robots LIMIT 1").fetchone() is not None

    def lookup(self, robot_id):
        """-> (robot_id as stored, model), or (None, None) if unknown or
        disabled. With no list in force every valid id is accepted as given."""
        if not self.enabled:
            return robot_id, None
        with self.db() as con:
            row = con.execute("SELECT robot_id, model FROM robots WHERE "
                              "upper(robot_id)=upper(?) AND active=1",
                              (robot_id,)).fetchone()
        return (row["robot_id"], row["model"]) if row else (None, None)

    def all(self):
        """Every robot on the list (disabled ones too), oldest first."""
        with self._lock:
            self._sync_file()
        with self.db() as con:
            return [dict(r) for r in con.execute(
                "SELECT * FROM robots ORDER BY added, rowid")]

    @staticmethod
    def clean(item):
        """Validate one robot from the dashboard -> (values, error)."""
        if not isinstance(item, dict):
            return None, "not a robot"
        rid = item.get("robot_id")
        rid = rid.strip() if isinstance(rid, str) else ""
        if not ROBOT_ID_RE.match(rid):
            return None, "robot ID: 1-64 letters, digits, - or _"
        if rid != rid.upper():
            return None, "robot ID must be in capital letters, exactly as in the robot's robot_identity.json"
        vals = {"robot_id": rid}
        for key, regex in (("model", MODEL_RE), ("serial", SERIAL_RE)):
            v = item.get(key)
            v = v.strip() if isinstance(v, str) else ""
            if v and not regex.match(v):
                return None, f"{key}: letters, digits and . _ - only (max {40 if key == 'model' else 64})"
            vals[key] = v or None
        notes = item.get("notes")
        notes = " ".join(notes.split())[:NOTES_MAX] if isinstance(notes, str) else ""
        vals["notes"] = notes or None
        return vals, None

    def add(self, items, user):
        """Add robots -> [{robot_id, ok, error?}] in the given order."""
        with self._lock:
            self._sync_file()                   # robots.txt first: no duplicates
        out, now = [], time.time()
        with self.db() as con:
            for item in items:
                vals, err = self.clean(item)
                if err:
                    rid = item.get("robot_id") if isinstance(item, dict) else None
                    out.append({"robot_id": rid if isinstance(rid, str) else None,
                                "ok": False, "error": err})
                    continue
                same = con.execute("SELECT robot_id FROM robots WHERE upper(robot_id)="
                                   "upper(?)", (vals["robot_id"],)).fetchone()
                if same:
                    out.append({"robot_id": vals["robot_id"], "ok": False,
                                "error": f"already on the list as {same['robot_id']}"})
                    continue
                con.execute("INSERT INTO robots(robot_id, model, serial, notes, active, "
                            "added, added_by, source) VALUES (?,?,?,?,1,?,?,'admin')",
                            (vals["robot_id"], vals["model"], vals["serial"],
                             vals["notes"], now, user))
                con.execute("INSERT INTO robot_events(robot_id, at, by, kind, text) "
                            "VALUES (?,?,?,'record','Added to the factory list')",
                            (vals["robot_id"], now, user))
                out.append({"robot_id": vals["robot_id"], "ok": True})
        for r in out:
            if r["ok"]:
                log.info("admin %s added robot %s", user, r["robot_id"])
        return out

    def update(self, robot_id, changes, user):
        """Change model/serial/notes/active of a robot -> (row, error)."""
        with self._lock:
            self._sync_file()
        with self.db() as con:
            row = con.execute("SELECT * FROM robots WHERE robot_id=?",
                              (robot_id,)).fetchone()
            if not row:
                return None, "unknown robot"
            merged = {"robot_id": robot_id, "model": row["model"],
                      "serial": row["serial"], "notes": row["notes"]}
            merged.update({k: v for k, v in changes.items()
                           if k in ("model", "serial", "notes")})
            vals, err = self.clean(merged)
            if err:
                return None, err
            active = row["active"]
            if "active" in changes:
                if not isinstance(changes["active"], bool):
                    return None, "active must be true or false"
                active = 1 if changes["active"] else 0
            now = time.time()
            con.execute("UPDATE robots SET model=?, serial=?, notes=?, active=?, "
                        "updated=?, updated_by=? WHERE robot_id=?",
                        (vals["model"], vals["serial"], vals["notes"], active,
                         now, user, robot_id))
            for key, label in (("model", "Model"), ("serial", "Serial"), ("notes", "Notes")):
                if vals[key] != row[key]:
                    con.execute("INSERT INTO robot_events(robot_id, at, by, kind, text) "
                                "VALUES (?,?,?,'record',?)",
                                (robot_id, now, user, f"{label}: {vals[key] or '(cleared)'}"))
            if active != row["active"]:
                con.execute("INSERT INTO robot_events(robot_id, at, by, kind, text) "
                            "VALUES (?,?,?,'record',?)",
                            (robot_id, now, user, "Enabled" if active else
                             "Disabled (can't be paid for)"))
            new = dict(con.execute("SELECT * FROM robots WHERE robot_id=?",
                                   (robot_id,)).fetchone())
        log.info("admin %s updated robot %s: %s", user, robot_id,
                 ", ".join(sorted(k for k in changes if k in
                                  ("model", "serial", "notes", "active"))))
        return new, None


class RateLimiter:
    """Sliding-window limiter keyed by client IP. Thread-safe, in memory."""

    def __init__(self, limit, window, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._hits = {}
        self._lock = threading.Lock()

    def allow(self, key):
        now = self.clock()
        cutoff = now - self.window
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            if len(self._hits) > 10000:             # forget idle IPs
                for k in [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]:
                    del self._hits[k]
            return True


def _hmac_ok(secret, message, given):
    if not isinstance(given, str) or not given:
        return False
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), given.encode("utf-8", "replace"))


def _json_body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _str(v):
    return v.strip() if isinstance(v, str) else ""


def create_app(env=None):
    env = os.environ if env is None else env
    missing = [k for k in REQUIRED_ENV if not env.get(k)]
    if missing:
        raise RuntimeError("missing environment variables: " + ", ".join(missing))
    cfg = {k: env[k] for k in REQUIRED_ENV}

    # The signing key: make_code() reads ai_recharge.PRIVATE_KEY_FILE.
    ai_recharge.PRIVATE_KEY_FILE = cfg["HUTARK_AI_PRIVATE_KEY"]
    try:
        ai_recharge._private_key()                  # fail fast, never print it
    except Exception as e:
        raise RuntimeError(f"cannot load the private key from "
                           f"{cfg['HUTARK_AI_PRIVATE_KEY']} ({type(e).__name__})") from None

    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
    app.json.sort_keys = False
    # gunicorn listens on 127.0.0.1 only, so every request comes through nginx,
    # which appends the real client IP to X-Forwarded-For.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
    limiters = {name: RateLimiter(*lim) for name, lim in RATE_LIMITS.items()}
    db_path = cfg["AI_PLAN_DB"]
    key_mode = "live" if cfg["RAZORPAY_KEY_ID"].startswith("rzp_live_") else "test"

    if not log.handlers and not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.setLevel(logging.INFO)

    # ── database ──────────────────────────────────────────────────────────
    @contextmanager
    def db():
        con = sqlite3.connect(db_path, timeout=15)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA busy_timeout=15000")
            con.execute("PRAGMA synchronous=NORMAL")
            with con:                               # commit / rollback
                yield con
        finally:
            con.close()

    def init_db():
        con = sqlite3.connect(db_path, timeout=15)
        try:
            con.execute("PRAGMA journal_mode=WAL")  # persistent, set once
            con.executescript(SCHEMA)
            for table, cols in MIGRATIONS.items():
                have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
                for name, decl in cols:
                    if name not in have:
                        try:
                            con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                        except sqlite3.OperationalError as e:
                            # the other gunicorn worker added it a moment ago
                            if "duplicate column" not in str(e):
                                raise
                        else:
                            if (table, name) == ("orders", "mode"):
                                # Every order before this column existed was
                                # made with Razorpay TEST keys.
                                con.execute("UPDATE orders SET mode='test' "
                                            "WHERE mode IS NULL")
            con.execute("CREATE INDEX IF NOT EXISTS recharges_robot_pending "
                        "ON recharges(robot_id, applied)")
            con.commit()
        finally:
            con.close()

    init_db()
    registry = RobotRegistry(env.get("AI_PLAN_ROBOTS") or None, db)

    # ── helpers ───────────────────────────────────────────────────────────
    def client_ip():
        return request.remote_addr or "?"

    def rate_limited(name):
        if limiters[name].allow(client_ip()):
            return None
        resp = jsonify(error="too many requests, try again in a minute")
        resp.status_code = 429
        resp.headers["Retry-After"] = str(RATE_LIMITS[name][1])
        return resp

    def recharge_json(row):
        return {"code": row["code"], "recharge_id": row["payment_id"],
                "robot_id": row["robot_id"], "credit_inr": row["credit_inr"],
                "days": row["days"]}

    def issue_for_payment(payment_id, order_id, source, amount_paise=None,
                          currency=None):
        """Issue (or return the already issued) code for one payment.
        -> (status, row). status: "issued", "existing", "unknown_order",
        "order_used" (order already paid by another payment), "amount_mismatch"."""
        with db() as con:
            row = con.execute(f"SELECT {RECHARGE_COLS} FROM recharges "
                              "WHERE payment_id=?", (payment_id,)).fetchone()
            if row:
                if row["order_id"] != order_id:
                    return "order_used", None
                return "existing", row
            order = con.execute("SELECT robot_id, plan_id, amount_paise, credit_inr, "
                                "days FROM orders WHERE order_id=?",
                                (order_id,)).fetchone()
            if not order:
                return "unknown_order", None
            if con.execute("SELECT 1 FROM recharges WHERE order_id=?",
                           (order_id,)).fetchone():
                return "order_used", None
        if amount_paise is not None and (amount_paise != order["amount_paise"]
                                         or currency != "INR"):
            return "amount_mismatch", None

        if order["credit_inr"] is not None and order["days"] is not None:
            credit, days = order["credit_inr"], order["days"]
        else:                                       # orders from the old schema
            plan = PLANS[order["plan_id"]]
            credit, days = plan["credit_inr"], plan["days"]
        code = ai_recharge.make_code(order["robot_id"], credit, days,
                                     recharge_id=payment_id)
        now = time.time()
        try:
            with db() as con:
                con.execute("INSERT INTO recharges(payment_id, order_id, robot_id, "
                            "credit_inr, days, code, created, applied, source, "
                            "code_issued) VALUES (?,?,?,?,?,?,?,0,?,?)",
                            (payment_id, order_id, order["robot_id"], credit, days,
                             code, now, source, now))
        except sqlite3.IntegrityError:
            # /confirm and the webhook arrived together and the other one won.
            with db() as con:
                row = con.execute(f"SELECT {RECHARGE_COLS} FROM recharges "
                                  "WHERE payment_id=?", (payment_id,)).fetchone()
            if row and row["order_id"] == order_id:
                return "existing", row
            return "order_used", None
        log.info("issued code: payment=%s order=%s robot=%s credit=%s days=%s via=%s",
                 payment_id, order_id, order["robot_id"], credit, days, source)
        return "issued", {"payment_id": payment_id, "order_id": order_id,
                          "robot_id": order["robot_id"], "credit_inr": credit,
                          "days": days, "code": code, "created": now}

    # ── errors: always JSON ───────────────────────────────────────────────
    @app.before_request
    def limit_body():
        if (request.content_length or 0) > MAX_BODY_BYTES:
            raise RequestEntityTooLarge()

    @app.errorhandler(HTTPException)
    def http_error(e):
        return jsonify(error=e.name.lower()), e.code

    @app.errorhandler(Exception)
    def server_error(e):
        log.exception("unhandled error on %s %s", request.method, request.path)
        return jsonify(error="internal error"), 500

    # ── payment web page ──────────────────────────────────────────────────
    def web_file(name, mimetype):
        resp = send_from_directory(WEB_DIR, name, mimetype=mimetype, max_age=300)
        resp.headers["Content-Security-Policy"] = WEB_CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        # Razorpay checks (live mode) that payments come from a registered website,
        # so other sites may see our ORIGIN (https://api.hutark.com) - never the
        # path or query, where the robot id is.
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return resp

    # ── public website: home and policy pages (web/site/*.html) ──────────
    # Razorpay (live) needs a real homepage with the product and its price -
    # no redirect - and the policy pages. Prices come from PLANS, so the
    # website can never show a different price from the one charged.
    SITE_PAGES = {"/": "index.html", "/terms": "terms.html", "/privacy": "privacy.html",
                  "/refunds": "refunds.html", "/delivery": "delivery.html",
                  "/contact": "contact.html"}

    def site_page():
        name = SITE_PAGES[request.path]
        with open(os.path.join(WEB_DIR, "site", name), encoding="utf-8") as f:
            html = f.read()
        plan = PLANS["monthly"]
        for token, value in (("{{PRICE}}", f"{plan['price_inr']:,}"),
                             ("{{CREDIT}}", f"{plan['credit_inr']:,}"),
                             ("{{DAYS}}", str(plan["days"])),
                             ("{{FREE_CREDIT}}", f"{(FREE_FIRST_MONTH or {}).get('credit_inr', 0):,}"),
                             ("{{UPDATED}}", SITE_UPDATED)):
            html = html.replace(token, value)
        resp = app.response_class(html, mimetype="text/html")
        resp.headers["Content-Security-Policy"] = WEB_CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        resp.headers["Cache-Control"] = "public, max-age=300"
        return resp

    for path in SITE_PAGES:
        app.add_url_rule(path, "site_" + (path.strip("/") or "home"), site_page)

    @app.get("/site.css")
    def site_css():
        return web_file("site/site.css", "text/css")

    # logo and icons (made from the official logo, web/site/)
    ASSETS = {"logo.png": "image/png", "logo-dark.png": "image/png",
              "icon-32.png": "image/png", "icon-180.png": "image/png",
              "icon-512.png": "image/png"}

    @app.get("/assets/<name>")
    def site_asset(name):
        if name not in ASSETS:
            return jsonify(error="not found"), 404
        return web_file("site/" + name, ASSETS[name])

    @app.get("/favicon.ico")
    def favicon():
        return web_file("site/favicon.ico", "image/x-icon")

    @app.get("/recharge")
    def recharge_page():
        return web_file("recharge.html", "text/html")

    @app.get("/recharge.js")
    def recharge_js():
        return web_file("recharge.js", "text/javascript")

    @app.get("/recharge.css")
    def recharge_css():
        return web_file("recharge.css", "text/css")

    # ── endpoints ─────────────────────────────────────────────────────────
    @app.get("/health")
    def health():
        return jsonify(ok=True)

    def robot_plan(robot_id):
        """The plan this robot is charged (its own price, or the standard one)."""
        row = None
        if registry.enabled:
            with db() as con:
                r = con.execute("SELECT price_inr, plan_credit_inr, plan_days FROM robots "
                                "WHERE robot_id=?", (robot_id,)).fetchone()
            row = dict(r) if r else None
        return records.effective_plan(row, PLANS["monthly"])

    @app.get("/ai-plan/plans")
    def plans():
        """?robot_id=X gives that robot's price (robots can have their own)."""
        robot_id = _str(request.args.get("robot_id"))
        if robot_id and ROBOT_ID_RE.match(robot_id):
            listed = registry.lookup(robot_id)[0]
            if listed:
                return jsonify([robot_plan(listed)])
        p = PLANS["monthly"]
        return jsonify([{"plan_id": "monthly", "price_inr": p["price_inr"],
                         "credit_inr": p["credit_inr"], "days": p["days"], "custom": False}])

    @app.post("/ai-plan/order")
    def create_order():
        limited = rate_limited("order")
        if limited:
            return limited
        body = _json_body()
        robot_id = _str(body.get("robot_id"))
        plan_id = body.get("plan_id")
        plan = PLANS.get(plan_id) if isinstance(plan_id, str) else None
        if not ROBOT_ID_RE.match(robot_id) or not plan:
            return jsonify(error="robot_id and a valid plan_id are required"), 400
        listed = registry.lookup(robot_id)[0]
        if not listed:
            log.warning("order refused: unknown robot %s from %s", robot_id, client_ip())
            return jsonify(error="unknown robot_id"), 404
        robot_id = listed                       # exact spelling from the list
        plan = robot_plan(robot_id)             # this robot's own price, if set
        amount = int(round(plan["price_inr"] * 100))
        try:
            r = requests.post(RAZORPAY_ORDERS_URL,
                              auth=(cfg["RAZORPAY_KEY_ID"], cfg["RAZORPAY_KEY_SECRET"]),
                              timeout=15,
                              json={"amount": amount, "currency": "INR",
                                    "receipt": f"ai-{robot_id}-{int(time.time())}"[:40],
                                    "notes": {"robot_id": robot_id, "plan_id": plan_id}})
            order_id = r.json().get("id") if r.status_code == 200 else None
        except (requests.RequestException, ValueError) as e:
            log.warning("razorpay order call failed: %s", type(e).__name__)
            order_id = None
        else:
            if r.status_code != 200:
                log.warning("razorpay order call returned HTTP %s", r.status_code)
        if not isinstance(order_id, str) or not RZP_ID_RE.match(order_id):
            return jsonify(error="could not create the payment order"), 502
        with db() as con:
            con.execute("INSERT INTO orders(order_id, robot_id, plan_id, amount_paise, "
                        "created, credit_inr, days, mode) VALUES (?,?,?,?,?,?,?,?)",
                        (order_id, robot_id, plan_id, amount, time.time(),
                         plan["credit_inr"], plan["days"], key_mode))
        log.info("order created: order=%s robot=%s plan=%s amount_paise=%s",
                 order_id, robot_id, plan_id, amount)
        return jsonify(order_id=order_id, amount_paise=amount, currency="INR",
                       key_id=cfg["RAZORPAY_KEY_ID"], robot_id=robot_id,
                       plan_id=plan_id)

    @app.post("/ai-plan/confirm")
    def confirm():
        limited = rate_limited("confirm")
        if limited:
            return limited
        body = _json_body()
        order_id = _str(body.get("razorpay_order_id"))
        payment_id = _str(body.get("razorpay_payment_id"))
        signature = body.get("razorpay_signature")
        if not (RZP_ID_RE.match(order_id) and RZP_ID_RE.match(payment_id)
                and _hmac_ok(cfg["RAZORPAY_KEY_SECRET"],
                             f"{order_id}|{payment_id}".encode(), signature)):
            log.warning("confirm: bad signature or ids from %s", client_ip())
            return jsonify(error="payment could not be verified"), 400
        status, row = issue_for_payment(payment_id, order_id, "confirm")
        if status in ("issued", "existing"):
            return jsonify(recharge_json(row))
        if status == "unknown_order":
            return jsonify(error="unknown order"), 400
        return jsonify(error="this order was already paid by another payment"), 409

    @app.post("/ai-plan/webhook")
    def webhook():
        raw = request.get_data()
        if not _hmac_ok(cfg["RAZORPAY_WEBHOOK_SECRET"], raw,
                        request.headers.get("X-Razorpay-Signature")):
            log.warning("webhook: bad signature from %s", client_ip())
            return jsonify(error="invalid signature"), 400
        # Signature is valid: from here on Razorpay always gets 200 for
        # anything we decide (ignored / duplicate / issued). Only a genuine
        # server fault (e.g. disk full) answers 500, so Razorpay retries.
        try:
            event = json.loads(raw)
        except ValueError:
            return jsonify(ok=True, status="ignored", reason="unparseable")
        if not isinstance(event, dict) or event.get("event") != "payment.captured":
            return jsonify(ok=True, status="ignored", reason="event")
        entity = (((event.get("payload") or {}).get("payment") or {})
                  .get("entity") or {})
        payment_id, order_id = _str(entity.get("id")), _str(entity.get("order_id"))
        if not (RZP_ID_RE.match(payment_id) and RZP_ID_RE.match(order_id)):
            return jsonify(ok=True, status="ignored", reason="no order")
        status, _ = issue_for_payment(payment_id, order_id, "webhook",
                                      amount_paise=entity.get("amount"),
                                      currency=entity.get("currency"))
        if status == "amount_mismatch":
            log.error("webhook: amount/currency mismatch for payment=%s order=%s "
                      "- no code issued", payment_id, order_id)
        elif status == "order_used":
            log.error("webhook: order=%s already fulfilled by another payment; "
                      "payment=%s got no code", order_id, payment_id)
        return jsonify(ok=True, status=status)

    @app.get("/ai-plan/pending")
    def pending():
        limited = rate_limited("lookup")
        if limited:
            return limited
        robot_id = _str(request.args.get("robot_id"))
        if not ROBOT_ID_RE.match(robot_id):
            return jsonify(error="robot_id is required"), 400
        return jsonify(pending_for(robot_id))

    @app.post("/ai-plan/checkin")
    def checkin():
        """The robot's regular check: {robot_id, plan: {...ai_credit.status()},
        version}. Records the plan status for the admin dashboard, then
        answers exactly like /ai-plan/pending."""
        limited = rate_limited("lookup")
        if limited:
            return limited
        body = _json_body()
        robot_id = _str(body.get("robot_id"))
        if not ROBOT_ID_RE.match(robot_id):
            return jsonify(error="robot_id is required"), 400
        try:
            record_checkin(robot_id, body.get("plan"), body.get("version"))
        except Exception:                       # never block a recharge on this
            log.exception("checkin: could not record status for %s", robot_id)
        return jsonify(pending_for(robot_id))

    def _num(v, lo, hi):
        """A finite number within [lo, hi], else None (robots are not trusted)."""
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        v = float(v)
        return v if lo <= v <= hi else None

    def record_checkin(robot_id, plan, version):
        if registry.enabled and registry.lookup(robot_id)[0] != robot_id:
            return                               # only robots on the factory list
        plan = plan if isinstance(plan, dict) else {}
        version = version if isinstance(version, str) and VERSION_RE.match(version) else None
        reason = plan.get("reason") if plan.get("reason") in PLAN_REASONS else None
        rid = plan.get("recharge_id")
        rid = rid if isinstance(rid, str) and RECHARGE_ID_RE.match(rid) else None
        vals = {
            "active": 1 if plan.get("active") is True else 0,
            "credit_inr": _num(plan.get("credit_inr"), 0, 1e6),
            "used_inr": _num(plan.get("used_inr"), 0, 1e6),
            "remaining_inr": _num(plan.get("remaining_inr"), 0, 1e6),
            "days_left": _num(plan.get("days_left"), 0, 3660),
            "valid_until": _num(plan.get("valid_until"), 0, 1e11),
            "answers": _num(plan.get("answers"), 0, 1e9),
        }
        if vals["answers"] is not None:
            vals["answers"] = int(vals["answers"])
        now = time.time()
        with db() as con:
            con.execute(
                "INSERT INTO robot_status(robot_id, last_seen, version, active, reason, "
                "credit_inr, used_inr, remaining_inr, days_left, valid_until, answers, "
                "recharge_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(robot_id) DO UPDATE SET last_seen=excluded.last_seen, "
                "version=COALESCE(excluded.version, version), active=excluded.active, "
                "reason=excluded.reason, credit_inr=excluded.credit_inr, "
                "used_inr=excluded.used_inr, remaining_inr=excluded.remaining_inr, "
                "days_left=excluded.days_left, valid_until=excluded.valid_until, "
                "answers=excluded.answers, recharge_id=excluded.recharge_id",
                (robot_id, now, version, vals["active"], reason, vals["credit_inr"],
                 vals["used_inr"], vals["remaining_inr"], vals["days_left"],
                 vals["valid_until"], vals["answers"], rid))
            if rid and vals["used_inr"] is not None:
                con.execute(
                    "INSERT INTO usage_daily(robot_id, day, recharge_id, used_inr, "
                    "answers, credit_inr, updated) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(robot_id, day, recharge_id) DO UPDATE SET "
                    "used_inr=excluded.used_inr, answers=excluded.answers, "
                    "credit_inr=excluded.credit_inr, updated=excluded.updated",
                    (robot_id, ist_day(now), rid, vals["used_inr"], vals["answers"],
                     vals["credit_inr"], now))

    def pending_for(robot_id):
        grant_free_first_month(robot_id)
        with db() as con:
            rows = con.execute("SELECT payment_id, robot_id, code, credit_inr, days, "
                               "created, COALESCE(code_issued, created) AS issued "
                               "FROM recharges WHERE robot_id=? AND applied=0 "
                               "ORDER BY created", (robot_id,)).fetchall()
        out = []
        for r in rows:
            code = r["code"]
            if time.time() - r["issued"] > REFRESH_CODES_AFTER_S:
                code = refresh_code(r)
            out.append({"recharge_id": r["payment_id"], "code": code,
                        "credit_inr": r["credit_inr"], "days": r["days"],
                        "created": r["created"]})
        return out

    def grant_free_first_month(robot_id):
        """Free first month for a listed robot that never had a recharge.
        Only for the exact id on the factory list (the one the robot itself
        sends), and only once ever per robot (fixed recharge_id)."""
        if not FREE_FIRST_MONTH or not registry.enabled:
            return
        if registry.lookup(robot_id)[0] != robot_id:
            return
        with db() as con:
            if con.execute("SELECT 1 FROM recharges WHERE robot_id=? LIMIT 1",
                           (robot_id,)).fetchone():
                return
        recharge_id = f"free_{robot_id}"
        credit, days = FREE_FIRST_MONTH["credit_inr"], FREE_FIRST_MONTH["days"]
        code = ai_recharge.make_code(robot_id, credit, days, recharge_id=recharge_id)
        now = time.time()
        with db() as con:
            cur = con.execute("INSERT OR IGNORE INTO recharges(payment_id, order_id, "
                              "robot_id, credit_inr, days, code, created, applied, "
                              "source, code_issued) VALUES (?,NULL,?,?,?,?,?,0,'free',?)",
                              (recharge_id, robot_id, credit, days, code, now, now))
        if cur.rowcount:
            log.info("free first month issued: robot=%s credit=%s days=%s",
                     robot_id, credit, days)

    def refresh_code(row):
        """Re-sign an unapplied code that is getting too old for the robot.
        Same recharge_id/credit/days: still usable only once."""
        code = ai_recharge.make_code(row["robot_id"], row["credit_inr"], row["days"],
                                     recharge_id=row["payment_id"])
        with db() as con:
            con.execute("UPDATE recharges SET code=?, code_issued=? "
                        "WHERE payment_id=? AND applied=0",
                        (code, time.time(), row["payment_id"]))
        log.info("refreshed old code: recharge=%s robot=%s",
                 row["payment_id"], row["robot_id"])
        return code

    @app.post("/ai-plan/applied")
    def applied():
        limited = rate_limited("lookup")
        if limited:
            return limited
        recharge_id = _str(_json_body().get("recharge_id"))
        if not RECHARGE_ID_RE.match(recharge_id):
            return jsonify(error="recharge_id is required"), 400
        with db() as con:
            cur = con.execute("UPDATE recharges SET applied=1, "
                              "applied_at=COALESCE(applied_at, ?) WHERE payment_id=?",
                              (time.time(), recharge_id))
        if cur.rowcount == 0:
            return jsonify(error="unknown recharge_id"), 404
        return jsonify(ok=True, recharge_id=recharge_id, applied=True)

    @app.get("/ai-plan/robot")
    def robot_info():
        limited = rate_limited("lookup")
        if limited:
            return limited
        robot_id = _str(request.args.get("robot_id"))
        if not ROBOT_ID_RE.match(robot_id):
            return jsonify(error="robot_id is required"), 400
        listed, model = registry.lookup(robot_id)
        if not listed:
            return jsonify(error="unknown robot_id"), 404
        return jsonify(robot_id=listed, model=model)

    @app.get("/ai-plan/recharge-status")
    def recharge_status():
        # Never returns the code itself: a status page has no need for the
        # voucher, so a leaked payment id cannot leak it either.
        limited = rate_limited("lookup")
        if limited:
            return limited
        recharge_id = _str(request.args.get("recharge_id"))
        if not RECHARGE_ID_RE.match(recharge_id):
            return jsonify(error="recharge_id is required"), 400
        with db() as con:
            row = con.execute("SELECT robot_id, applied, applied_at FROM recharges "
                              "WHERE payment_id=?", (recharge_id,)).fetchone()
        if not row:
            return jsonify(error="unknown recharge_id"), 404
        return jsonify(recharge_id=recharge_id, robot_id=row["robot_id"],
                       applied=bool(row["applied"]), applied_at=row["applied_at"])

    import admin                                 # internal dashboard (/admin)
    admin.register(app, db, registry, WEB_DIR, log, ist_day,
                   standard_plan=lambda: PLANS["monthly"])
    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=8080)
else:
    app = create_app()          # gunicorn recharge_api:app
