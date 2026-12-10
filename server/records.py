"""
records.py - robot records (life cycle, sale, customer, warranty), warranty /
service claims, and a timeline per robot. Part of the admin dashboard.

    POST /admin/api/robots/<id>/record   edit the robot's record
    GET  /admin/api/robots/<id>/timeline everything that happened to the robot
    GET  /admin/api/claims               claims (?status= &robot_id= &open=1)
    POST /admin/api/claims               open a claim
    GET  /admin/api/claims/<n>           one claim with its history
    POST /admin/api/claims/<n>           change status/team/decision/..., or comment
    GET  /admin/api/claims.csv           all claims as a spreadsheet file

Warranty: WARRANTY_MONTHS (12) from the warranty start date, which is the
sale date unless set separately (e.g. delivery date); both can be changed per
robot. A claim records whether the robot was in warranty on the day the
problem was reported; staff can override the decision.

Same protection as the rest of /admin: nginx login, and writes must be JSON
from the dashboard page itself (see admin.write_refused).
"""
import csv
import datetime as dt
import io
import re
import time

from flask import Response, jsonify, request

WARRANTY_MONTHS = 12

ROBOT_STATUSES = ["in_production", "qc_passed", "in_stock", "sold", "in_service", "retired"]
CLAIM_STATUSES = ["open", "diagnosing", "waiting_parts", "repaired", "closed", "rejected"]
CLAIM_CLOSED = {"closed", "rejected"}
CATEGORIES = ["mechanical", "electrical", "software", "other"]
TEAMS = ["mechanical", "electrical", "software", "support"]
DECISIONS = ["covered", "not_covered", "pending"]

HW_REV_RE = re.compile(r"^[A-Za-z0-9._-]{1,20}$")
PHONE_RE = re.compile(r"^\+?[0-9][0-9 -]{5,19}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}$")
TEXT_LIMITS = {"customer_name": 80, "customer_city": 60, "title": 120,
               "description": 2000, "resolution": 2000, "parts_replaced": 500,
               "comment": 1000}

RECORD_FIELDS = ["status", "hw_revision", "build_date", "sale_date", "warranty_start",
                 "warranty_months", "customer_name", "customer_phone",
                 "customer_email", "customer_city",
                 "price_inr", "plan_credit_inr", "plan_days"]   # per-robot price
FIELD_LABELS = {"status": "Status", "hw_revision": "Hardware revision",
                "build_date": "Build date", "sale_date": "Sale date",
                "warranty_start": "Warranty start", "warranty_months": "Warranty months",
                "customer_name": "Customer name", "customer_phone": "Customer phone",
                "customer_email": "Customer email", "customer_city": "Customer city",
                "price_inr": "Price (₹)", "plan_credit_inr": "ChatGPT credit (₹)",
                "plan_days": "Valid for (days)"}
# Per-robot price: each field overrides the standard plan; empty = standard.
PRICE_LIMITS = {"price_inr": (1, 100000), "plan_credit_inr": (1, 100000),
                "plan_days": (1, 366)}


def effective_plan(row, standard):
    """The plan a robot is charged: its own price/credit/days where set,
    the standard plan for the rest."""
    row = row or {}
    plan = {"plan_id": "monthly",
            "price_inr": row.get("price_inr") or standard["price_inr"],
            "credit_inr": row.get("plan_credit_inr") or standard["credit_inr"],
            "days": row.get("plan_days") or standard["days"]}
    plan["custom"] = any(row.get(k) for k in PRICE_LIMITS)
    return plan
PRIVATE_FIELDS = {"customer_phone", "customer_email"}      # not echoed into the timeline


# ── helpers ───────────────────────────────────────────────────────────────
def add_months(d, months):
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    for day in (d.day, 30, 29, 28):                 # 31 Jan + 1 month -> 28/29 Feb
        try:
            return dt.date(year, month, day)
        except ValueError:
            continue


def parse_date(v):
    """'YYYY-MM-DD' -> date, '' -> None; anything else raises ValueError."""
    if v in (None, ""):
        return None
    if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise ValueError("dates must be YYYY-MM-DD")
    d = dt.date.fromisoformat(v)
    if not dt.date(2020, 1, 1) <= d <= dt.date.today() + dt.timedelta(days=366):
        raise ValueError("date out of range")
    return d


def clean_text(v, field):
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError(f"{field}: text expected")
    v = " ".join(v.split()) if field not in ("description", "resolution", "comment") \
        else "\n".join(" ".join(line.split()) for line in v.strip().splitlines())
    return v[:TEXT_LIMITS[field]] or None


def warranty_info(row, today):
    """{state, start, end, months, days_left}. state: none (no start date),
    upcoming, active, expired."""
    months = row.get("warranty_months")
    months = WARRANTY_MONTHS if months is None else int(months)
    start = row.get("warranty_start") or row.get("sale_date")
    if not start:
        return {"state": "none", "start": None, "end": None, "months": months,
                "days_left": None}
    s = dt.date.fromisoformat(start)
    end = add_months(s, months) - dt.timedelta(days=1)
    t = dt.date.fromisoformat(today)
    state = "upcoming" if t < s else ("active" if t <= end else "expired")
    return {"state": state, "start": start, "end": end.isoformat(), "months": months,
            "days_left": (end - t).days if state == "active" else None}


def claim_no(n):
    return f"C-{n:04d}"


def register(app, db, registry, log, ist_day, admin_user, write_refused):

    def today():
        return ist_day(time.time())

    def robot_row(con, robot_id):
        r = con.execute("SELECT * FROM robots WHERE robot_id=?", (robot_id,)).fetchone()
        return dict(r) if r else None

    def event(con, robot_id, kind, text, at=None):
        con.execute("INSERT INTO robot_events(robot_id, at, by, kind, text) VALUES (?,?,?,?,?)",
                    (robot_id, at or time.time(), admin_user(), kind, text))

    # ── robot record ──────────────────────────────────────────────────────
    def clean_record(body):
        """-> (changes, error). Only fields present in body are changed;
        an empty string clears a field."""
        out = {}
        for f in RECORD_FIELDS:
            if f not in body:
                continue
            v = body[f]
            try:
                if f == "status":
                    if v not in ROBOT_STATUSES + ["", None]:
                        return None, "status: " + ", ".join(ROBOT_STATUSES)
                    out[f] = v or None
                elif f == "hw_revision":
                    v = (v or "").strip() if isinstance(v, str) else v
                    if v and not (isinstance(v, str) and HW_REV_RE.match(v)):
                        return None, "hardware revision: letters, digits, . _ - (max 20)"
                    out[f] = v or None
                elif f in ("build_date", "sale_date", "warranty_start"):
                    d = parse_date(v.strip() if isinstance(v, str) else v)
                    out[f] = d.isoformat() if d else None
                elif f == "warranty_months":
                    if v in ("", None):
                        out[f] = None
                    else:
                        n = int(v) if isinstance(v, (int, str)) and not isinstance(v, bool) else None
                        if n is None or not 0 <= n <= 120:
                            return None, "warranty months: 0-120"
                        out[f] = n
                elif f in PRICE_LIMITS:
                    if v in ("", None):
                        out[f] = None
                    else:
                        lo, hi = PRICE_LIMITS[f]
                        n = v if isinstance(v, int) and not isinstance(v, bool) else (
                            int(v) if isinstance(v, str) and v.strip().isdigit() else None)
                        if n is None or not lo <= n <= hi:
                            return None, f"{FIELD_LABELS[f].lower()}: a whole number from {lo} to {hi}"
                        out[f] = n
                elif f == "customer_phone":
                    v = (v or "").strip() if isinstance(v, str) else v
                    if v and not (isinstance(v, str) and PHONE_RE.match(v)):
                        return None, "phone: digits, spaces, - and a leading +"
                    out[f] = v or None
                elif f == "customer_email":
                    v = (v or "").strip() if isinstance(v, str) else v
                    if v and not (isinstance(v, str) and EMAIL_RE.match(v)):
                        return None, "email address is not valid"
                    out[f] = v or None
                else:
                    out[f] = clean_text(v, f)
            except (ValueError, TypeError) as e:
                return None, f"{FIELD_LABELS[f].lower()}: {e}"
        return out, None

    @app.post("/admin/api/robots/<robot_id>/record")
    def admin_robot_record(robot_id):
        refused = write_refused()
        if refused:
            return refused
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not body:
            return jsonify(error="nothing to change"), 400
        changes, err = clean_record(body)
        if err:
            return jsonify(error=err), 400
        with db() as con:
            row = robot_row(con, robot_id)
            if not row:
                return jsonify(error="unknown robot"), 404
            # selling a robot that is still in the factory marks it sold
            if changes.get("sale_date") and "status" not in changes and \
                    row.get("status") in (None, "in_production", "qc_passed", "in_stock"):
                changes["status"] = "sold"
            merged = dict(row, **changes)
            if merged.get("build_date") and merged.get("sale_date") and \
                    merged["build_date"] > merged["sale_date"]:
                return jsonify(error="build date is after the sale date"), 400
            diff = {k: v for k, v in changes.items() if row.get(k) != v}
            if not diff:
                return jsonify(robot=row, changed=[])
            sets = ", ".join(f"{k}=?" for k in diff)
            con.execute(f"UPDATE robots SET {sets}, updated=?, updated_by=? WHERE robot_id=?",
                        list(diff.values()) + [time.time(), admin_user(), robot_id])
            for k, v in diff.items():
                if k == "status":
                    event(con, robot_id, "status", "Status: " +
                          (row.get("status") or "not set").replace("_", " ") + " → " +
                          (v or "not set").replace("_", " "))
                elif k in PRIVATE_FIELDS:
                    event(con, robot_id, "record", f"{FIELD_LABELS[k]} changed")
                else:
                    event(con, robot_id, "record",
                          f"{FIELD_LABELS[k]}: {v if v is not None else '(cleared)'}")
            new = robot_row(con, robot_id)
        log.info("admin %s updated record of %s: %s", admin_user(), robot_id,
                 ", ".join(sorted(diff)))
        return jsonify(robot=new, changed=sorted(diff),
                       warranty=warranty_info(new, today()))

    @app.get("/admin/api/robots/<robot_id>/timeline")
    def admin_robot_timeline(robot_id):
        with db() as con:
            if not robot_row(con, robot_id) and not con.execute(
                    "SELECT 1 FROM recharges WHERE robot_id=? LIMIT 1", (robot_id,)).fetchone():
                return jsonify(error="unknown robot"), 404
            items = [{"at": r["at"], "by": r["by"], "kind": r["kind"], "text": r["text"]}
                     for r in con.execute("SELECT at, by, kind, text FROM robot_events "
                                          "WHERE robot_id=?", (robot_id,))]
            for c in con.execute("SELECT id, title, opened, opened_by, closed, status "
                                 "FROM claims WHERE robot_id=?", (robot_id,)):
                items.append({"at": c["opened"], "by": c["opened_by"], "kind": "claim",
                              "text": f"Claim {claim_no(c['id'])} opened: {c['title']}",
                              "claim_id": c["id"]})
                if c["closed"]:
                    items.append({"at": c["closed"], "by": None, "kind": "claim",
                                  "text": f"Claim {claim_no(c['id'])} {c['status']}",
                                  "claim_id": c["id"]})
            for p in con.execute(
                    "SELECT r.payment_id, r.created, r.applied_at, r.source, o.amount_paise, "
                    "COALESCE(o.mode,'test') AS mode FROM recharges r LEFT JOIN orders o "
                    "ON o.order_id=r.order_id WHERE r.robot_id=?", (robot_id,)):
                if p["source"] == "free":
                    items.append({"at": p["created"], "by": None, "kind": "payment",
                                  "text": "Free first month issued"})
                else:
                    items.append({"at": p["created"], "by": None, "kind": "payment",
                                  "text": f"Paid ₹{(p['amount_paise'] or 0) / 100:g} "
                                          f"({p['mode']}) – {p['payment_id']}"})
                if p["applied_at"]:
                    items.append({"at": p["applied_at"], "by": None, "kind": "payment",
                                  "text": f"Recharge applied on the robot ({p['payment_id']})"})
        items.sort(key=lambda x: x["at"] or 0, reverse=True)
        return jsonify(items[:500])

    # ── claims ────────────────────────────────────────────────────────────
    def claim_json(c):
        c = dict(c)
        c["number"] = claim_no(c["id"])
        c["in_warranty"] = None if c["in_warranty"] is None else bool(c["in_warranty"])
        return c

    def list_claims(con, status=None, robot_id=None, only_open=False, limit=1000):
        where, args = [], []
        if status:
            where.append("c.status=?"); args.append(status)
        if robot_id:
            where.append("c.robot_id=?"); args.append(robot_id)
        if only_open:
            where.append("c.status NOT IN ('closed','rejected')")
        sql = ("SELECT c.*, r.model, r.customer_name FROM claims c LEFT JOIN robots r "
               "ON r.robot_id=c.robot_id" + (" WHERE " + " AND ".join(where) if where else "") +
               " ORDER BY c.opened DESC LIMIT ?")
        return [claim_json(c) for c in con.execute(sql, args + [limit])]

    @app.get("/admin/api/claims")
    def admin_claims():
        status = request.args.get("status") or None
        if status and status not in CLAIM_STATUSES:
            return jsonify(error="unknown status"), 400
        with db() as con:
            return jsonify(list_claims(con, status, request.args.get("robot_id") or None,
                                       request.args.get("open") == "1"))

    @app.post("/admin/api/claims")
    def admin_open_claim():
        refused = write_refused()
        if refused:
            return refused
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="bad request"), 400
        robot_id = body.get("robot_id")
        try:
            title = clean_text(body.get("title"), "title")
            description = clean_text(body.get("description"), "description")
            reported = parse_date(body.get("reported_on") or today())
        except (ValueError, TypeError) as e:
            return jsonify(error=str(e)), 400
        category = body.get("category") or "other"
        team = body.get("assigned_team") or None
        if not title:
            return jsonify(error="title is required"), 400
        if category not in CATEGORIES:
            return jsonify(error="category: " + ", ".join(CATEGORIES)), 400
        if team is not None and team not in TEAMS:
            return jsonify(error="team: " + ", ".join(TEAMS)), 400
        with db() as con:
            robot = robot_row(con, robot_id) if isinstance(robot_id, str) else None
            if not robot:
                return jsonify(error="unknown robot"), 404
            w = warranty_info(robot, reported.isoformat())
            in_w = None if w["state"] == "none" else (
                w["start"] <= reported.isoformat() <= w["end"])
            decision = "pending" if in_w is None else ("covered" if in_w else "not_covered")
            now = time.time()
            cur = con.execute(
                "INSERT INTO claims(robot_id, title, description, category, reported_on, "
                "status, assigned_team, in_warranty, warranty_decision, opened, opened_by, "
                "updated, updated_by) VALUES (?,?,?,?,?,'open',?,?,?,?,?,?,?)",
                (robot_id, title, description, category, reported.isoformat(), team,
                 None if in_w is None else int(in_w), decision, now, admin_user(),
                 now, admin_user()))
            n = cur.lastrowid
            con.execute("INSERT INTO claim_events(claim_id, at, by, kind, text) "
                        "VALUES (?,?,?,?,?)", (n, now, admin_user(), "created",
                        f"Opened ({category}); warranty: " +
                        {"covered": "in warranty", "not_covered": "out of warranty",
                         "pending": "unknown – no sale date"}[decision]))
            c = con.execute("SELECT * FROM claims WHERE id=?", (n,)).fetchone()
        log.info("admin %s opened claim %s for %s", admin_user(), claim_no(n), robot_id)
        return jsonify(claim=claim_json(c))

    @app.get("/admin/api/claims/<int:n>")
    def admin_claim(n):
        with db() as con:
            c = con.execute("SELECT c.*, r.model, r.customer_name, r.customer_phone, "
                            "r.customer_email, r.customer_city FROM claims c LEFT JOIN robots r "
                            "ON r.robot_id=c.robot_id WHERE c.id=?", (n,)).fetchone()
            if not c:
                return jsonify(error="unknown claim"), 404
            events = [dict(e) for e in con.execute(
                "SELECT at, by, kind, text FROM claim_events WHERE claim_id=? ORDER BY at, id",
                (n,))]
            robot = robot_row(con, c["robot_id"]) or {}
        return jsonify(claim=claim_json(c), events=events,
                       warranty=warranty_info(robot, today()) if robot else None)

    @app.post("/admin/api/claims/<int:n>")
    def admin_update_claim(n):
        refused = write_refused()
        if refused:
            return refused
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not body:
            return jsonify(error="nothing to change"), 400
        changes = {}
        try:
            for f in ("title", "description", "resolution", "parts_replaced"):
                if f in body:
                    changes[f] = clean_text(body[f], f)
            comment = clean_text(body.get("comment"), "comment") if "comment" in body else None
        except (ValueError, TypeError) as e:
            return jsonify(error=str(e)), 400
        if "title" in changes and not changes["title"]:
            return jsonify(error="title is required"), 400
        for f, allowed in (("status", CLAIM_STATUSES), ("category", CATEGORIES),
                           ("assigned_team", TEAMS + [None, ""]),
                           ("warranty_decision", DECISIONS)):
            if f in body:
                if body[f] not in allowed:
                    return jsonify(error=f"{f}: " + ", ".join(a for a in allowed if a)), 400
                changes[f] = body[f] or None
        if "cost_inr" in body:
            v = body["cost_inr"]
            if v in ("", None):
                changes["cost_inr"] = None
            elif isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1e7:
                changes["cost_inr"] = round(float(v), 2)
            else:
                return jsonify(error="cost: a number of rupees"), 400
        if not changes and not comment:
            return jsonify(error="nothing to change"), 400
        now, user = time.time(), admin_user()
        with db() as con:
            c = con.execute("SELECT * FROM claims WHERE id=?", (n,)).fetchone()
            if not c:
                return jsonify(error="unknown claim"), 404
            diff = {k: v for k, v in changes.items() if c[k] != v}
            texts = []
            for k, v in diff.items():
                if k == "status":
                    texts.append(("status", f"Status: {c['status'].replace('_', ' ')} → "
                                            f"{v.replace('_', ' ')}"))
                elif k == "warranty_decision":
                    texts.append(("update", "Warranty decision: " + v.replace("_", " ")))
                elif k == "assigned_team":
                    texts.append(("update", f"Assigned to: {v or 'nobody'}"))
                elif k == "cost_inr":
                    texts.append(("update", f"Cost: ₹{v:g}" if v is not None else "Cost cleared"))
                elif k in ("category", "title"):
                    texts.append(("update", f"{k.title()}: {v}"))
                else:
                    texts.append(("update", f"{k.replace('_', ' ').capitalize()} updated"))
            if comment:
                texts.append(("comment", comment))
            if diff:
                extra = ""
                args = list(diff.values())
                if "status" in diff:
                    extra = ", closed=?"
                    args.append(now if diff["status"] in CLAIM_CLOSED else None)
                sets = ", ".join(f"{k}=?" for k in diff)
                con.execute(f"UPDATE claims SET {sets}{extra}, updated=?, updated_by=? "
                            "WHERE id=?", args + [now, user, n])
            elif comment:
                con.execute("UPDATE claims SET updated=?, updated_by=? WHERE id=?",
                            (now, user, n))
            for kind, text in texts:
                con.execute("INSERT INTO claim_events(claim_id, at, by, kind, text) "
                            "VALUES (?,?,?,?,?)", (n, now, user, kind, text))
            new = con.execute("SELECT * FROM claims WHERE id=?", (n,)).fetchone()
        log.info("admin %s updated claim %s: %s", user, claim_no(n),
                 ", ".join(sorted(diff)) + (" +comment" if comment else ""))
        return jsonify(claim=claim_json(new))

    @app.get("/admin/api/claims.csv")
    def admin_claims_csv():
        with db() as con:
            rows = list_claims(con, limit=100000)
        log.info("admin %s exported %d claims", admin_user(), len(rows))

        def ist(ts):
            return time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts + 5.5 * 3600)) if ts else ""

        def cell(v):
            s = "" if v is None else str(v)
            return "'" + s if s[:1] in ("=", "+", "-", "@") else s

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["claim", "robot_id", "model", "customer", "reported_on", "title",
                    "category", "status", "assigned_team", "in_warranty",
                    "warranty_decision", "cost_inr", "parts_replaced", "resolution",
                    "opened_ist", "opened_by", "closed_ist"])
        for c in rows:
            w.writerow([cell(x) for x in (
                c["number"], c["robot_id"], c.get("model"), c.get("customer_name"),
                c["reported_on"], c["title"], c["category"], c["status"],
                c["assigned_team"], {True: "yes", False: "no", None: ""}[c["in_warranty"]],
                c["warranty_decision"], c["cost_inr"], c["parts_replaced"],
                c["resolution"], ist(c["opened"]), c["opened_by"], ist(c["closed"]))])
        day = time.strftime("%Y%m%d", time.gmtime(time.time() + 5.5 * 3600))
        resp = Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition":
                                 f'attachment; filename="hutark-claims-{day}.csv"'})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    return {"warranty_info": warranty_info, "list_claims": list_claims}
