"""Robot records (life cycle, sale, customer, warranty), warranty claims and
the robot timeline."""
import csv
import datetime as dt
import io
import os
import sqlite3

import pytest

import recharge_api
import records

ADMIN = {"X-Hutark-Admin": "arjun"}
WRITE = dict(ADMIN, **{"X-Requested-With": "hutark-admin"})
TODAY = dt.date.today()


def iso(d):
    return d.isoformat()


@pytest.fixture
def app(tmp_path):
    robots = tmp_path / "robots.txt"
    robots.write_text("LIZA001 Liza\nGIYA001 Giya\n", encoding="utf-8")
    env = dict(os.environ, AI_PLAN_DB=str(tmp_path / "rec.db"), AI_PLAN_ROBOTS=str(robots))
    a = recharge_api.create_app(env)
    a.db_path = env["AI_PLAN_DB"]
    return a


@pytest.fixture
def c(app):
    cl = app.test_client()
    cl.get("/admin/api/robots", headers=ADMIN)          # imports robots.txt
    return cl


def record(c, robot="LIZA001", **fields):
    return c.post(f"/admin/api/robots/{robot}/record", json=fields, headers=WRITE)


def robot(c, rid="LIZA001"):
    return {r["robot_id"]: r for r in c.get("/admin/api/robots", headers=ADMIN).get_json()}[rid]


def open_claim(c, **kw):
    body = {"robot_id": "LIZA001", "title": "Left arm servo not moving",
            "category": "mechanical", "description": "Stopped after a fall.\nNo noise."}
    body.update(kw)
    return c.post("/admin/api/claims", json=body, headers=WRITE)


# ── warranty maths ────────────────────────────────────────────────────────
def test_add_months_handles_month_ends():
    assert records.add_months(dt.date(2026, 1, 31), 1) == dt.date(2026, 2, 28)
    assert records.add_months(dt.date(2027, 12, 15), 2) == dt.date(2028, 2, 15)
    assert records.add_months(dt.date(2028, 1, 31), 1) == dt.date(2028, 2, 29)


@pytest.mark.parametrize("row,today,state,end", [
    ({}, "2026-06-01", "none", None),
    ({"sale_date": "2026-01-15"}, "2026-06-01", "active", "2027-01-14"),
    ({"sale_date": "2026-01-15"}, "2027-01-14", "active", "2027-01-14"),
    ({"sale_date": "2026-01-15"}, "2027-01-15", "expired", "2027-01-14"),
    ({"sale_date": "2026-01-15", "warranty_start": "2026-02-01"}, "2026-01-20", "upcoming", "2027-01-31"),
    ({"sale_date": "2026-01-15", "warranty_months": 24}, "2027-06-01", "active", "2028-01-14"),
    ({"sale_date": "2026-01-15", "warranty_months": 0}, "2026-01-15", "expired", "2026-01-14"),
])
def test_warranty_info(row, today, state, end):
    w = records.warranty_info(row, today)
    assert (w["state"], w["end"]) == (state, end)


# ── record ────────────────────────────────────────────────────────────────
def test_edit_record_and_sale_marks_sold(c):
    r = record(c, hw_revision="R2.1", build_date=iso(TODAY - dt.timedelta(days=40)),
               sale_date=iso(TODAY - dt.timedelta(days=10)), customer_name="  Anita   Rao ",
               customer_city="Chennai", customer_phone="+91 98400 12345",
               customer_email="anita@example.com")
    assert r.status_code == 200
    body = r.get_json()
    assert "status" in body["changed"] and body["robot"]["status"] == "sold"
    assert body["warranty"]["state"] == "active"
    row = robot(c)
    assert (row["customer_name"], row["hw_revision"], row["status"]) == ("Anita Rao", "R2.1", "sold")
    assert row["warranty"]["state"] == "active" and row["warranty"]["months"] == 12


def test_record_clears_fields_and_keeps_explicit_status(c):
    record(c, status="in_stock")
    record(c, sale_date=iso(TODAY), status="in_stock")        # explicit status wins
    assert robot(c)["status"] == "in_stock"
    record(c, sale_date="", customer_name="")
    row = robot(c)
    assert row["sale_date"] is None and row["warranty"]["state"] == "none"


@pytest.mark.parametrize("fields,msg", [
    ({"status": "lost"}, "status"),
    ({"sale_date": "15-01-2026"}, "YYYY-MM-DD"),
    ({"sale_date": "2026-02-30"}, "sale date"),
    ({"build_date": "2019-12-31"}, "out of range"),
    ({"warranty_months": 200}, "0-120"),
    ({"warranty_months": True}, "0-120"),
    ({"customer_phone": "call me"}, "phone"),
    ({"customer_email": "not-an-email"}, "email"),
    ({"hw_revision": "<b>"}, "hardware revision"),
])
def test_record_validation(c, fields, msg):
    r = record(c, **fields)
    assert r.status_code == 400 and msg in r.get_json()["error"]


def test_build_date_after_sale_date_is_refused(c):
    record(c, sale_date=iso(TODAY - dt.timedelta(days=100)))
    r = record(c, build_date=iso(TODAY - dt.timedelta(days=50)))
    assert r.status_code == 400 and "after the sale date" in r.get_json()["error"]
    assert record(c, build_date=iso(TODAY - dt.timedelta(days=150))).status_code == 200


def test_record_unknown_robot_and_guard(c):
    assert record(c, robot="NOPE", status="sold").status_code == 404
    assert c.post("/admin/api/robots/LIZA001/record", json={"status": "sold"},
                  headers=ADMIN).status_code == 400                # no dashboard header
    assert c.post("/admin/api/robots/LIZA001/record", json={"status": "sold"}).status_code == 404
    assert c.post("/admin/api/robots/LIZA001/record", json={"status": "sold"},
                  headers=dict(WRITE, Origin="https://evil.example")).status_code == 403


def test_timeline_has_record_changes_without_private_values(c):
    record(c, status="qc_passed")
    record(c, customer_phone="+91 98400 12345", customer_name="Anita")
    items = c.get("/admin/api/robots/LIZA001/timeline", headers=ADMIN).get_json()
    texts = [i["text"] for i in items]
    assert "Status: not set → qc passed" in texts
    assert "Customer phone changed" in texts and "Customer name: Anita" in texts
    assert not any("98400" in t for t in texts)
    assert all(i["by"] == "arjun" for i in items if i["kind"] in ("status", "record"))


def test_added_robot_and_disable_show_in_timeline(c):
    c.post("/admin/api/robots", json={"robots": [{"robot_id": "LUNA005", "model": "Luna"}]},
           headers=WRITE)
    c.post("/admin/api/robots/LUNA005", json={"active": False}, headers=WRITE)
    texts = [i["text"] for i in c.get("/admin/api/robots/LUNA005/timeline",
                                      headers=ADMIN).get_json()]
    assert "Added to the factory list" in texts and "Disabled (can't be paid for)" in texts


# ── claims ────────────────────────────────────────────────────────────────
def test_claim_in_warranty(c):
    record(c, sale_date=iso(TODAY - dt.timedelta(days=30)))
    r = open_claim(c, assigned_team="mechanical")
    assert r.status_code == 200
    cl = r.get_json()["claim"]
    assert cl["number"] == "C-0001" and cl["status"] == "open"
    assert cl["in_warranty"] is True and cl["warranty_decision"] == "covered"
    assert cl["description"] == "Stopped after a fall.\nNo noise."


def test_claim_out_of_warranty_and_unknown(c):
    record(c, sale_date=iso(TODAY - dt.timedelta(days=400)))
    assert open_claim(c).get_json()["claim"]["warranty_decision"] == "not_covered"
    cl = open_claim(c, robot_id="GIYA001").get_json()["claim"]    # no sale date
    assert cl["in_warranty"] is None and cl["warranty_decision"] == "pending"


def test_claim_judged_on_report_date(c):
    record(c, sale_date=iso(TODAY - dt.timedelta(days=380)))      # expired ~2 weeks ago
    cl = open_claim(c, reported_on=iso(TODAY - dt.timedelta(days=30))).get_json()["claim"]
    assert cl["in_warranty"] is True


@pytest.mark.parametrize("body,msg", [
    ({"title": ""}, "title"),
    ({"category": "plumbing"}, "category"),
    ({"assigned_team": "sales"}, "team"),
    ({"reported_on": "yesterday"}, "YYYY-MM-DD"),
])
def test_claim_validation(c, body, msg):
    r = open_claim(c, **body)
    assert r.status_code == 400 and msg in r.get_json()["error"]


def test_claim_unknown_robot(c):
    assert open_claim(c, robot_id="NOPE001").status_code == 404


def test_claim_workflow(c):
    record(c, sale_date=iso(TODAY - dt.timedelta(days=30)), customer_name="Anita")
    n = open_claim(c).get_json()["claim"]["id"]
    up = lambda **b: c.post(f"/admin/api/claims/{n}", json=b, headers=WRITE)
    assert up(status="diagnosing", assigned_team="electrical").status_code == 200
    assert up(comment="Called customer, servo cable loose?").status_code == 200
    assert up(status="waiting_parts", parts_replaced="Left arm servo MG996R").status_code == 200
    assert up(status="repaired", cost_inr=0, resolution="Servo replaced, tested 30 min").status_code == 200
    r = up(status="closed")
    assert r.status_code == 200 and r.get_json()["claim"]["closed"]
    d = c.get(f"/admin/api/claims/{n}", headers=ADMIN).get_json()
    texts = [e["text"] for e in d["events"]]
    assert texts[0].startswith("Opened (mechanical); warranty: in warranty")
    assert "Status: open → diagnosing" in texts and "Assigned to: electrical" in texts
    assert "Called customer, servo cable loose?" in texts
    assert "Status: repaired → closed" in texts
    assert d["claim"]["customer_name"] == "Anita"
    # reopening clears the closed time
    r = up(status="open")
    assert r.get_json()["claim"]["closed"] is None
    # timeline of the robot shows the claim
    tl = [i["text"] for i in c.get("/admin/api/robots/LIZA001/timeline", headers=ADMIN).get_json()]
    assert any(t.startswith("Claim C-0001 opened") for t in tl)


def test_claim_override_and_validation(c):
    n = open_claim(c).get_json()["claim"]["id"]
    up = lambda **b: c.post(f"/admin/api/claims/{n}", json=b, headers=WRITE)
    assert up(warranty_decision="covered").get_json()["claim"]["warranty_decision"] == "covered"
    assert up(status="done").status_code == 400
    assert up(cost_inr=-5).status_code == 400
    assert up(cost_inr="lots").status_code == 400
    assert up(title="").status_code == 400
    assert up().status_code == 400
    assert c.post("/admin/api/claims/999", json={"comment": "x"}, headers=WRITE).status_code == 404
    assert c.post(f"/admin/api/claims/{n}", json={"status": "closed"},
                  headers=ADMIN).status_code == 400                # no dashboard header


def test_claim_lists_filters_summary_and_robot_counts(c):
    a = open_claim(c).get_json()["claim"]["id"]
    open_claim(c, robot_id="GIYA001", title="No sound", category="electrical")
    c.post(f"/admin/api/claims/{a}", json={"status": "closed"}, headers=WRITE)
    allc = c.get("/admin/api/claims", headers=ADMIN).get_json()
    assert [x["number"] for x in allc] == ["C-0002", "C-0001"]
    assert [x["number"] for x in c.get("/admin/api/claims?open=1", headers=ADMIN).get_json()] == ["C-0002"]
    assert [x["robot_id"] for x in c.get("/admin/api/claims?robot_id=LIZA001",
                                         headers=ADMIN).get_json()] == ["LIZA001"]
    assert c.get("/admin/api/claims?status=weird", headers=ADMIN).status_code == 400
    s = c.get("/admin/api/summary", headers=ADMIN).get_json()
    assert s["claims"] == {"open": 1}
    assert robot(c, "GIYA001")["open_claims"] == 1 and robot(c)["open_claims"] == 0


def test_claims_csv(c):
    record(c, customer_name="=cmd|' /C calc'!A0")                 # formula injection attempt
    open_claim(c)
    r = c.get("/admin/api/claims.csv", headers=ADMIN)
    assert r.mimetype == "text/csv" and "attachment" in r.headers["Content-Disposition"]
    rows = list(csv.reader(io.StringIO(r.get_data(as_text=True))))
    assert rows[0][:4] == ["claim", "robot_id", "model", "customer"]
    assert rows[1][0] == "C-0001" and rows[1][3].startswith("'=")


def test_summary_warranty_counts(c):
    record(c, sale_date=iso(TODAY - dt.timedelta(days=350)))        # ends within 30 days
    record(c, robot="GIYA001", sale_date=iso(TODAY - dt.timedelta(days=10)))
    w = c.get("/admin/api/summary", headers=ADMIN).get_json()["warranty"]
    assert w == {"active": 2, "ending_30d": 1}


def test_records_js_served_behind_login(c):
    assert c.get("/admin/records.js").status_code == 404
    r = c.get("/admin/records.js", headers=ADMIN)
    assert r.status_code == 200 and r.mimetype == "text/javascript"
    html = c.get("/admin", headers=ADMIN).get_data(as_text=True)
    assert 'src="/admin/records.js"' in html and html.count("<script") == 2
