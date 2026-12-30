"""Сервер целиком: настоящий PostgreSQL, запросы как из браузера."""

from datetime import date, timedelta

import pytest


def get(api, sku=None):
    plan = api.get("/api/plan").json()
    return plan if sku is None else next(i for i in plan["items"] if i["sku"] == sku)


def put(api, item, weeks):
    return api.put(f"/api/products/{item['id']}/forecast", json={"weeks": weeks})


def test_plan_shape(api):
    plan = get(api)
    assert (plan["last_day"], plan["today"]) == ("2026-12-27", "2026-12-28")
    assert len(plan["items"]) == 36 and len(plan["weeks"]) == 26 and len(plan["history_weeks"]) == 26
    assert plan["quality"]["ours"] < plan["quality"]["naive"]
    for i in plan["items"]:
        assert len(i["auto"]) == len(i["edits"]) == len(i["left"]) == len(i["left_ordered"]) == len(i["lost"]) == 26
        assert i["history"]["left"][-1] == i["stock"]
        assert min(i["left"]) >= 0
        if i["order"]:
            assert i["order"]["qty"] >= i["moq"] and i["order"]["qty"] % i["pack"] == 0
            lead = date.fromisoformat(i["order"]["arrives_on"]) - date.fromisoformat(i["order"]["on"])
            assert lead.days == i["lead_days"]


def test_urgent_first(api):
    rank = {"now": 0, "soon": 1, "unknown": 2, "ok": 3, "over": 4}
    order_of = [rank[i["status"]] for i in get(api)["items"]]
    assert order_of == sorted(order_of) and order_of[0] == 0


def test_edit_changes_only_this_product_and_can_be_undone(api):
    before = get(api)
    item = next(i for i in before["items"] if i["status"] == "ok" and i["order"])
    week = before["weeks"][0]
    changed = put(api, item, {week: item["stock"] + 500}).json()["item"]
    assert changed["edits"][0] == item["stock"] + 500 and changed["auto"] == item["auto"]
    assert changed["left"][0] < item["left"][0]
    after = get(api)
    others = lambda plan: {i["id"]: i for i in plan["items"] if i["id"] != item["id"]}  # noqa: E731
    assert others(after) == others(before)
    assert put(api, item, {week: None}).json()["item"] == item


def test_edit_zero_is_a_value_not_a_reset(api):
    plan = get(api)
    item = plan["items"][0]
    assert put(api, item, {plan["weeks"][3]: 0}).json()["item"]["edits"][3] == 0


@pytest.mark.parametrize("week", ["2026-12-29", "2026-12-21", "2027-06-28"])
def test_edit_outside_shown_weeks_is_refused(api, week):
    """Не понедельник, прошлая неделя и неделя дальше показанных."""
    assert put(api, get(api)["items"][0], {week: 5}).status_code == 422


@pytest.mark.parametrize("qty", [-1, 1_000_001, 1.5, "много"])
def test_bad_quantity_is_refused(api, qty):
    plan = get(api)
    assert put(api, plan["items"][0], {plan["weeks"][0]: qty}).status_code == 422


def test_terms_change_order_size(api):
    item = get(api)["items"][0]
    url = f"/api/products/{item['id']}/terms"
    more = api.patch(url, json={"cover_days": min(item["cover_days_wanted"] * 2, 180)}).json()["item"]
    assert more["order"]["qty"] > item["order"]["qty"]
    assert api.patch(url, json={"cover_days": 0}).status_code == 422
    assert api.patch(url, json={"moq": 5}).status_code == 422


def test_unknown_product(api):
    assert api.patch("/api/products/999999/terms", json={"safety_days": 5}).status_code == 404


def test_facts_do_not_change_after_edits(api):
    """Прогноз ошибки и история зависят только от фактов, решения человека их не портят."""
    before = get(api)
    item = before["items"][0]
    put(api, item, {w: 9999 for w in before["weeks"]})
    after = get(api)
    assert after["quality"] == before["quality"]
    assert get(api, item["sku"])["history"] == item["history"]


def test_reset_drops_decisions(api):
    plan = get(api)
    put(api, plan["items"][0], {plan["weeks"][0]: 1})
    first = plan["items"][0]
    api.post("/api/orders", json={"lines": {first["id"]: first["order"]["qty"]}})
    fresh = api.post("/api/demo/reset").json()
    assert all(e is None for i in fresh["items"] for e in i["edits"])
    assert not any(i["drafted"] for i in fresh["items"])
    assert api.get("/api/purchasing").json()["orders"] == []
    assert (date.today() - date.fromisoformat(fresh["last_day"])) <= timedelta(days=7)


def test_foreign_site_is_refused(api):
    answer = api.post("/api/demo/reset", headers={"Origin": "https://evil.example"})
    assert answer.status_code == 403


def test_page_and_security_headers(api):
    page = api.get("/")
    assert page.status_code == 200 and "NextStock" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert api.get("/api/health").json()["app"] == "NextStock"
