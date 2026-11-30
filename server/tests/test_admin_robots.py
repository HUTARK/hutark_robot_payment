"""Factory robot list in the database: import of robots.txt, and adding,
editing and disabling robots from the admin dashboard."""
import os
import sqlite3

import pytest

import recharge_api

ADMIN = {"X-Hutark-Admin": "arjun"}
WRITE = dict(ADMIN, **{"X-Requested-With": "hutark-admin"})


@pytest.fixture
def app(tmp_path):
    robots = tmp_path / "robots.txt"
    robots.write_text("LIZA001 Liza\nGIYA001 Giya\n", encoding="utf-8")
    env = dict(os.environ, AI_PLAN_DB=str(tmp_path / "r.db"), AI_PLAN_ROBOTS=str(robots))
    a = recharge_api.create_app(env)
    a.db_path = env["AI_PLAN_DB"]
    a.robots_file = robots
    return a


@pytest.fixture
def c(app):
    return app.test_client()


def add(c, *robots, headers=WRITE):
    return c.post("/admin/api/robots", json={"robots": list(robots)}, headers=headers)


def robots(c):
    return {r["robot_id"]: r for r in c.get("/admin/api/robots", headers=ADMIN).get_json()}


# ── add ───────────────────────────────────────────────────────────────────
def test_robots_txt_is_imported(c):
    r = robots(c)
    assert list(r) == ["LIZA001", "GIYA001"]
    assert r["LIZA001"]["model"] == "Liza" and r["LIZA001"]["added_by"] == "robots.txt"


def test_add_robot_makes_it_payable(c, razorpay):
    assert c.get("/ai-plan/robot?robot_id=GIYA002").status_code == 404
    r = add(c, {"robot_id": "GIYA002", "model": "Giya", "serial": "GIYA-HW-000002",
                "notes": "batch 7"})
    assert r.status_code == 200
    assert r.get_json() == {"results": [{"robot_id": "GIYA002", "ok": True}], "added": 1}
    assert c.get("/ai-plan/robot?robot_id=giya002").get_json() == \
        {"robot_id": "GIYA002", "model": "Giya"}
    assert c.post("/ai-plan/order", json={"robot_id": "GIYA002",
                                          "plan_id": "monthly"}).status_code == 200
    row = robots(c)["GIYA002"]
    assert (row["serial"], row["notes"], row["added_by"], row["disabled"]) == \
        ("GIYA-HW-000002", "batch 7", "arjun", False)


def test_new_robot_gets_free_month_on_first_checkin(c):
    add(c, {"robot_id": "LUNA009", "model": "Luna"})
    item, = c.get("/ai-plan/pending?robot_id=LUNA009").get_json()
    assert item["recharge_id"] == "free_LUNA009"


def test_bulk_add_reports_each_line(c):
    r = add(c, {"robot_id": "GIYA010", "model": "Giya"},
            {"robot_id": "giya011", "model": "Giya"},            # lowercase refused
            {"robot_id": "LIZA001", "model": "Liza"},            # already there
            {"robot_id": "Liza001"},                             # lowercase AND duplicate
            {"robot_id": "BAD ID"},
            {"robot_id": "LUNA010", "model": "Luna<script>"},
            {"robot_id": "LUNA011", "serial": "x" * 65},
            "not a dict",
            {"robot_id": "LUNA012", "model": "Luna", "notes": "  two\n lines \t "})
    res = r.get_json()
    assert res["added"] == 2
    ok = {x["robot_id"]: x for x in res["results"]}
    assert ok["GIYA010"]["ok"] and ok["LUNA012"]["ok"]
    assert "capital letters" in ok["giya011"]["error"]
    assert ok["LIZA001"]["error"] == "already on the list as LIZA001"
    assert not ok["BAD ID"]["ok"] and not ok["LUNA010"]["ok"] and not ok["LUNA011"]["ok"]
    assert robots(c)["LUNA012"]["notes"] == "two lines"


def test_add_rejects_case_variant_of_existing_id(app, c):
    con = sqlite3.connect(app.db_path)
    con.execute("INSERT INTO robots(robot_id, active) VALUES ('Lab-7', 1)")
    con.commit(); con.close()
    res = add(c, {"robot_id": "LAB-7"}).get_json()
    assert res["results"][0]["error"] == "already on the list as Lab-7"


def test_add_limits(c):
    assert add(c).status_code == 400                                   # empty list
    assert c.post("/admin/api/robots", json={"robots": "x"}, headers=WRITE).status_code == 400
    many = [{"robot_id": f"R{i:04d}"} for i in range(501)]
    assert add(c, *many).status_code == 400


# ── edit / disable ────────────────────────────────────────────────────────
def test_edit_robot_details(c):
    r = c.post("/admin/api/robots/GIYA001", json={"serial": "GIYA-HW-000001", "notes": "demo"},
               headers=WRITE)
    assert r.status_code == 200
    row = robots(c)["GIYA001"]
    assert (row["model"], row["serial"], row["notes"], row["updated_by"]) == \
        ("Giya", "GIYA-HW-000001", "demo", "arjun")
    assert c.post("/admin/api/robots/GIYA001", json={"model": "<b>"},
                  headers=WRITE).status_code == 400
    assert c.post("/admin/api/robots/NOPE", json={"notes": "x"}, headers=WRITE).status_code == 404
    assert c.post("/admin/api/robots/GIYA001", json={}, headers=WRITE).status_code == 400


def test_disable_and_enable(c, razorpay):
    assert c.post("/admin/api/robots/GIYA001", json={"active": False},
                  headers=WRITE).status_code == 200
    assert c.get("/ai-plan/robot?robot_id=GIYA001").status_code == 404
    assert c.post("/ai-plan/order", json={"robot_id": "GIYA001",
                                          "plan_id": "monthly"}).status_code == 404
    assert c.get("/ai-plan/pending?robot_id=GIYA001").get_json() == []     # no free month
    row = robots(c)["GIYA001"]
    assert row["disabled"] is True
    s = c.get("/admin/api/summary", headers=ADMIN).get_json()
    assert s["robots"]["listed"] == 1
    assert c.post("/admin/api/robots/GIYA001", json={"active": "no"},
                  headers=WRITE).status_code == 400
    assert c.post("/admin/api/robots/GIYA001", json={"active": True},
                  headers=WRITE).status_code == 200
    assert c.get("/ai-plan/robot?robot_id=GIYA001").status_code == 200


def test_robots_txt_does_not_reenable_a_disabled_robot(c, app):
    assert c.post("/admin/api/robots/GIYA001", json={"active": False},
                  headers=WRITE).status_code == 200
    # someone edits robots.txt later (GIYA001 still in it, plus a new robot)
    app.robots_file.write_text("LIZA001 Liza\nGIYA001 Giya\nNEW005 Giya\n", encoding="utf-8")
    st = app.robots_file.stat()
    os.utime(app.robots_file, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert c.get("/ai-plan/robot?robot_id=NEW005").status_code == 200      # new line added
    assert c.get("/ai-plan/robot?robot_id=GIYA001").status_code == 404     # stays disabled


# ── protection ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("headers,status", [
    ({}, 404),                                              # no nginx login
    (ADMIN, 400),                                           # login but no dashboard header
    (dict(WRITE, Origin="https://evil.example"), 403),      # another website
    (dict(WRITE, Origin="http://localhost"), 200),          # this site (test host)
])
def test_writes_need_login_dashboard_header_and_same_origin(c, headers, status):
    r = c.post("/admin/api/robots", json={"robots": [{"robot_id": "SAFE001"}]}, headers=headers)
    assert r.status_code == status


def test_form_post_is_refused(c):
    r = c.post("/admin/api/robots", data={"robots": "x"}, headers=WRITE)
    assert r.status_code == 400


def test_without_list_and_empty_table_any_robot_is_accepted(tmp_path, razorpay):
    env = dict(os.environ, AI_PLAN_DB=str(tmp_path / "open.db"))
    env.pop("AI_PLAN_ROBOTS", None)
    cl = recharge_api.create_app(env).test_client()
    assert cl.get("/ai-plan/robot?robot_id=ANY1").status_code == 200
    # once the dashboard adds a robot, the list is in force
    cl.post("/admin/api/robots", json={"robots": [{"robot_id": "ONLY1"}]}, headers=WRITE)
    assert cl.get("/ai-plan/robot?robot_id=ANY1").status_code == 404
    assert cl.get("/ai-plan/robot?robot_id=ONLY1").status_code == 200
