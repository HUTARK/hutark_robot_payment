"""Per-robot price: set in the admin dashboard, charged on orders, and
carried in the signed recharge code."""
import os

import pytest

import ai_recharge
import recharge_api
from conftest import PUBKEY_HEX
from test_recharge_api import confirm

ADMIN = {"X-Hutark-Admin": "arjun"}
WRITE = dict(ADMIN, **{"X-Requested-With": "hutark-admin"})


@pytest.fixture
def c(tmp_path):
    robots = tmp_path / "robots.txt"
    robots.write_text("LIZA001 Liza\nGIYA001 Giya\n", encoding="utf-8")
    env = dict(os.environ, AI_PLAN_DB=str(tmp_path / "p.db"), AI_PLAN_ROBOTS=str(robots))
    cl = recharge_api.create_app(env).test_client()
    cl.get("/admin/api/robots", headers=ADMIN)          # imports robots.txt
    return cl


def set_price(c, robot="LIZA001", **fields):
    return c.post(f"/admin/api/robots/{robot}/record", json=fields, headers=WRITE)


def plan(c, robot=None):
    q = f"?robot_id={robot}" if robot else ""
    return c.get(f"/ai-plan/plans{q}").get_json()[0]


def test_standard_plan_by_default(c):
    p = plan(c, "LIZA001")
    assert (p["price_inr"], p["credit_inr"], p["days"], p["custom"]) == (499, 300, 30, False)


def test_custom_price_is_shown_charged_and_signed(c, razorpay):
    assert set_price(c, price_inr=599, plan_credit_inr=350, plan_days=45).status_code == 200
    p = plan(c, "liza001")                               # any spelling of the id
    assert (p["price_inr"], p["credit_inr"], p["days"], p["custom"]) == (599, 350, 45, True)
    assert plan(c)["price_inr"] == 499                   # no robot: standard plan
    assert plan(c, "GIYA001")["price_inr"] == 499        # other robots unaffected

    r = c.post("/ai-plan/order", json={"robot_id": "LIZA001", "plan_id": "monthly"})
    assert r.get_json()["amount_paise"] == 59900
    assert razorpay.calls[-1]["json"]["amount"] == 59900
    code = confirm(c, r.get_json()["order_id"], "pay_PRICE1").get_json()
    assert (code["credit_inr"], code["days"]) == (350, 45)
    ok, payload = ai_recharge.read_code(code["code"], PUBKEY_HEX)
    assert ok and (payload["credit_inr"], payload["days"]) == (350, 45)


def test_partial_override_uses_standard_for_the_rest(c):
    set_price(c, price_inr=399)
    p = plan(c, "LIZA001")
    assert (p["price_inr"], p["credit_inr"], p["days"], p["custom"]) == (399, 300, 30, True)


def test_clearing_returns_to_standard(c):
    set_price(c, price_inr=599, plan_credit_inr=350)
    set_price(c, price_inr="", plan_credit_inr="")
    p = plan(c, "LIZA001")
    assert (p["price_inr"], p["credit_inr"], p["custom"]) == (499, 300, False)


def test_order_made_before_a_price_change_keeps_its_terms(c, razorpay):
    order = c.post("/ai-plan/order", json={"robot_id": "LIZA001",
                                           "plan_id": "monthly"}).get_json()["order_id"]
    set_price(c, price_inr=999, plan_credit_inr=700)
    code = confirm(c, order, "pay_OLDTERMS").get_json()
    assert code["credit_inr"] == 300                     # what the customer paid for


@pytest.mark.parametrize("fields", [
    {"price_inr": 0}, {"price_inr": 100001}, {"price_inr": "abc"}, {"price_inr": 1.5},
    {"price_inr": True}, {"plan_credit_inr": -1}, {"plan_days": 0}, {"plan_days": 367},
])
def test_price_validation(c, fields):
    r = set_price(c, **fields)
    assert r.status_code == 400 and "whole number" in r.get_json()["error"]


def test_price_accepts_numeric_text(c):
    assert set_price(c, price_inr="649").status_code == 200
    assert plan(c, "LIZA001")["price_inr"] == 649


def test_admin_shows_robot_price_and_timeline(c):
    set_price(c, price_inr=599)
    robots = {r["robot_id"]: r for r in c.get("/admin/api/robots", headers=ADMIN).get_json()}
    assert robots["LIZA001"]["plan"]["price_inr"] == 599 and robots["LIZA001"]["plan"]["custom"]
    assert robots["GIYA001"]["plan"]["custom"] is False
    s = c.get("/admin/api/summary", headers=ADMIN).get_json()
    assert s["standard_plan"]["price_inr"] == 499
    texts = [i["text"] for i in c.get("/admin/api/robots/LIZA001/timeline", headers=ADMIN).get_json()]
    assert "Price (₹): 599" in texts


def test_price_changes_need_the_dashboard(c):
    assert c.post("/admin/api/robots/LIZA001/record", json={"price_inr": 1}).status_code == 404
    assert c.post("/admin/api/robots/LIZA001/record", json={"price_inr": 1},
                  headers=ADMIN).status_code == 400
    assert plan(c, "LIZA001")["price_inr"] == 499
