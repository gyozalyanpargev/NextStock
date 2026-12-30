"""Закупка: бюджет, черновики, отправка, приёмка, настоящие сроки поставщиков."""

import io
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest
from openpyxl import load_workbook

from app import calc
from app.calc import Candidate, fit_budget

TODAY = "2026-12-28"


def after(days, start=TODAY):
    return str(date.fromisoformat(start) + timedelta(days=days))


def screen(api, **query):
    return api.get("/api/purchasing", params=query).json()


def product(api, product_id):
    return next(i for i in api.get("/api/plan").json()["items"] if i["id"] == product_id)


def draft(api, *goods):
    answer = api.post("/api/orders", json={"lines": {g["id"]: g["qty"] for g in goods}})
    assert answer.status_code == 200, answer.text
    return answer.json()["orders"]


def the_order(api, order_id):
    return next((o for o in screen(api)["orders"] if o["id"] == order_id), None)


def sent(api):
    good = screen(api)["goods"][0]
    (order_id,) = draft(api, good)
    assert api.post(f"/api/orders/{order_id}/send", json={}).status_code == 204
    return good, order_id


def accept(api, order_id, qty=None, on=TODAY, **more):
    lines = {x["product_id"]: x["qty"] if qty is None else qty for x in the_order(api, order_id)["lines"]}
    return api.post(f"/api/orders/{order_id}/receive", json={"received_on": on, "lines": lines, **more})


# ---------------------------------------------------------------- бюджет


def test_budget_takes_the_most_valuable_rouble_first():
    goods = [Candidate(1, 1000, 500, 5, 0), Candidate(2, 400, 400, 4, 0), Candidate(3, 300, 90, 3, 0)]
    assert fit_budget(goods, None) == [2, 1, 3]
    assert fit_budget(goods, 1450) == [2, 1]
    assert fit_budget(goods, 900) == [2, 3], "дорогая партия не влезла, деньги уходят на следующую"
    assert fit_budget(goods, 0) == []


def test_budget_on_screen(api):
    full = screen(api, ahead=True)["goods"]
    assert all(g["picked"] for g in full) and len(full) > len(screen(api)["goods"])
    total = sum(g["qty"] * g["cost"] for g in full)
    part = screen(api, ahead=True, budget=total / 2)["goods"]
    spent = sum(g["qty"] * g["cost"] for g in part if g["picked"])
    assert 0 < spent <= total / 2
    assert api.get("/api/purchasing", params={"budget": -1}).status_code == 422


def test_budget_is_not_spent_twice(api):
    goods = screen(api, ahead=True)["goods"]
    budget = sum(g["qty"] * g["cost"] for g in goods) / 2
    picked = [g for g in screen(api, ahead=True, budget=budget)["goods"] if g["picked"]]
    ids = draft(api, *picked)
    money = sum(g["qty"] * g["cost"] for g in picked)
    for _ in range(2):  # и пока это черновики, и сразу после отправки
        data = screen(api, ahead=True, budget=budget)
        assert data["spent"] == pytest.approx(money)
        assert money + sum(g["qty"] * g["cost"] for g in data["goods"] if g["picked"]) <= budget
        for i in ids:
            api.post(f"/api/orders/{i}/send", json={})


# ---------------------------------------------------------------- черновик


def test_goods_are_split_by_supplier(api):
    goods = screen(api, ahead=True)["goods"]
    ids = draft(api, *goods)
    orders = [the_order(api, i) for i in ids]
    assert len(orders) == len({g["supplier"] for g in goods})
    assert sum(len(o["lines"]) for o in orders) == len(goods)
    assert screen(api, ahead=True)["goods"] == [], "что лежит в черновике, второй раз не предлагаем"
    assert product(api, goods[0]["id"])["status"] == goods[0]["status"], "черновик ещё не едет"


def test_ten_clicks_make_one_draft(api):
    good = screen(api)["goods"][0]
    with ThreadPoolExecutor(10) as pool:
        ids = list(pool.map(lambda _: draft(api, good)[0], range(10)))
    assert len(set(ids)) == 1
    assert [x["qty"] for x in the_order(api, ids[0])["lines"]] == [good["qty"]]


def test_draft_can_be_changed_and_deleted(api):
    goods = [g for g in screen(api, ahead=True)["goods"]]
    supplier = next(g["supplier"] for g in goods if sum(x["supplier"] == g["supplier"] for x in goods) > 1)
    a, b, *_ = [g for g in goods if g["supplier"] == supplier]
    (order_id,) = draft(api, a, b)
    url = f"/api/orders/{order_id}/lines"
    assert api.put(f"{url}/{a['id']}", json={"qty": a["qty"] + a["pack"]}).status_code == 204
    assert api.put(f"{url}/{a['id']}", json={"qty": a["moq"] - 1}).status_code == 422
    assert api.put(f"{url}/{b['id']}", json={"qty": 0}).status_code == 204
    (line,) = the_order(api, order_id)["lines"]
    assert line["qty"] == a["qty"] + a["pack"]
    assert api.put(f"{url}/{a['id']}", json={"qty": 0}).status_code == 204
    assert the_order(api, order_id) is None, "пустой черновик исчезает"
    (order_id,) = draft(api, a)
    assert api.delete(f"/api/orders/{order_id}").status_code == 204
    assert product(api, a["id"])["drafted"] == 0


def test_bad_drafts_are_refused(api):
    good = next(g for g in screen(api, ahead=True)["goods"] if g["pack"] > 1)
    for lines, code in (({good["id"]: good["qty"] + 1}, 422), ({999999: 10}, 404), ({}, 422), ({good["id"]: -5}, 422)):
        assert api.post("/api/orders", json={"lines": lines}).status_code == code
    assert screen(api)["orders"] == []


# ---------------------------------------------------------------- дорога


def test_sent_order_is_on_the_way(api):
    good, order_id = sent(api)
    order = the_order(api, order_id)
    assert (order["status"], order["sent_on"]) == ("sent", TODAY)
    assert order["expected_on"] == after(good["lead_days"])
    item = product(api, good["id"])
    assert item["status"] != "now"
    assert any(c["order_id"] == order_id and c["qty"] == good["qty"] for c in item["coming"])
    assert api.post(f"/api/orders/{order_id}/send", json={}).status_code == 409
    assert api.delete(f"/api/orders/{order_id}").status_code == 409, "отправленный заказ не удалить"


def test_new_date_moves_arrival_in_plan(api):
    good, order_id = sent(api)
    lost = product(api, good["id"])["lost_before"]
    assert api.patch(f"/api/orders/{order_id}", json={"expected_on": after(60)}).status_code == 204
    assert product(api, good["id"])["lost_before"] >= lost
    assert api.patch(f"/api/orders/{order_id}", json={"expected_on": after(-1)}).status_code == 422


def test_send_can_be_undone(api):
    good, order_id = sent(api)
    assert api.post(f"/api/orders/{order_id}/draft").status_code == 204
    item = product(api, good["id"])
    assert item["status"] == "now" and item["drafted"] == good["qty"]


# ---------------------------------------------------------------- приёмка


def test_received_goods_count_once(api):
    """Приняли раньше, чем загрузили новые остатки: товар уже наш и не теряется. Отмена возвращает всё назад."""
    good, order_id = sent(api)
    before = product(api, good["id"])
    assert accept(api, order_id).status_code == 204
    item = product(api, good["id"])
    (row,) = [c for c in item["coming"] if c["order_id"] == order_id]
    assert row["arrived"] and not row["late"] and item["arrivals"][0] == good["qty"]
    assert the_order(api, order_id)["received_on"] == TODAY
    assert api.delete(f"/api/orders/{order_id}/receive").status_code == 204
    assert product(api, good["id"]) == before


def test_missing_part_is_expected_or_forgotten(api):
    good, order_id = sent(api)
    assert accept(api, order_id, qty=10, rest_on=after(20)).status_code == 204
    (rest,) = [o for o in screen(api)["orders"] if o["parent_id"] == order_id]
    assert rest["status"] == "sent" and rest["lines"][0]["qty"] == good["qty"] - 10 and rest["expected_on"] == after(20)
    assert api.post(f"/api/orders/{rest['id']}/draft").status_code == 409
    assert accept(api, rest["id"]).status_code == 204
    assert api.delete(f"/api/orders/{order_id}/receive").status_code == 409, "сначала отменить довоз"
    assert api.delete(f"/api/orders/{rest['id']}/receive").status_code == 204
    assert api.delete(f"/api/orders/{order_id}/receive").status_code == 204
    assert [o["id"] for o in screen(api)["orders"]] == [order_id]
    assert accept(api, order_id, qty=10).status_code == 204
    assert sum(c["qty"] for c in product(api, good["id"])["coming"] if c["order_id"]) == 10


def test_bad_receipts_are_refused(api):
    good, order_id = sent(api)
    assert accept(api, order_id, on=after(-1)).status_code == 422
    assert accept(api, order_id, qty=0).status_code == 422
    assert accept(api, order_id, qty=1, on=after(5), rest_on=after(2)).status_code == 422
    answer = api.post(f"/api/orders/{order_id}/receive", json={"received_on": TODAY, "lines": {"999999": 1}})
    assert answer.status_code == 409
    assert the_order(api, order_id)["status"] == "sent"


def test_goods_enter_stock_with_next_import(api):
    """После загрузки остатков за день приёмки партия считается уже лежащей в них, а не второй раз."""
    from tests.test_excel import HEAD, load, make, simple

    today = date.today()
    ago = lambda n: today - timedelta(days=n)  # noqa: E731
    data = {
        "Продажи": [HEAD["Продажи"], *((ago(i), "A-1", 10) for i in range(3, 73))],
        "Остатки": [HEAD["Остатки"], (ago(3), "A-1", 30)],
    }
    item = load(api, simple(**data)).json()["items"][0]
    (order_id,) = draft(api, {"id": item["id"], "qty": 500})
    api.post(f"/api/orders/{order_id}/send", json={"sent_on": str(ago(5))})
    assert accept(api, order_id, on=str(today + timedelta(days=1))).status_code == 422, "будущим числом принять нельзя"
    assert accept(api, order_id, on=str(ago(1))).status_code == 204
    now = product(api, item["id"])
    assert now["stock"] == 30 and [c["qty"] for c in now["coming"]] == [500]
    fresh = make(**{
        "Продажи": [HEAD["Продажи"], *((ago(i), "A-1", 10) for i in range(3))], "Остатки": [HEAD["Остатки"], (ago(0), "A-1", 500)],
    })  # fmt: skip
    then = load(api, fresh).json()["items"][0]
    assert then["stock"] == 500 and then["coming"] == []


# ---------------------------------------------------------------- поставщики


def test_real_lead():
    assert calc.real_lead([14, 15]) is None
    assert calc.real_lead([14, 14, 14, 14, 30]) == 14, "один сбой срок не портит"
    assert calc.real_lead([14, 16, 18, 20, 30]) == 20


def test_supplier_lead_is_learned_from_receipts(api):
    good, order_id = sent(api)
    row = lambda: next(s for s in screen(api)["suppliers"] if s["id"] == good["supplier_id"])  # noqa: E731
    old = row()
    assert old["deliveries"] > 3 and old["late"] > 0
    accept(api, order_id, on=after(good["lead_days"] + 9))
    assert (row()["deliveries"], row()["late"]) == (old["deliveries"] + 1, old["late"] + 1)
    assert api.patch(f"/api/suppliers/{good['supplier_id']}", json={"lead_days": 40}).status_code == 204
    assert product(api, good["id"])["lead_days"] == 40
    assert api.patch(f"/api/suppliers/{good['supplier_id']}", json={"lead_days": 0}).status_code == 422


# ---------------------------------------------------------------- файл


def test_file_for_supplier(api):
    good, order_id = sent(api)
    answer = api.get(f"/api/orders/{order_id}/file")
    sheet = load_workbook(io.BytesIO(answer.content)).active
    rows = list(sheet.iter_rows(values_only=True))
    assert rows[0][0] == f"Заказ № {order_id} от 28.12.2026" and good["supplier"] in rows[1][0]
    line = next(r for r in rows if r[1] == good["sku"])
    assert line[3] == good["qty"] and line[6] == pytest.approx(good["qty"] * good["cost"])
    assert rows[-1][2] == "Итого" and rows[-1][6] == pytest.approx(good["qty"] * good["cost"])


def test_name_like_formula_stays_text(api):
    from tests.test_excel import HEAD, load, simple

    item = load(api, simple(**{"Товары": [HEAD["Товары"], ("A-1", "+1+1 кружка")]})).json()["items"][0]
    from app.database import run_in_transaction
    from app.models import Product

    run_in_transaction(lambda s: setattr(s.get(Product, item["id"]), "name", "=1+1"))
    (order_id,) = draft(api, {"id": item["id"], "qty": 5})
    sheet = load_workbook(io.BytesIO(api.get(f"/api/orders/{order_id}/file").content)).active
    cell = next(c for row in sheet.iter_rows() for c in row if c.value == "=1+1")
    assert cell.data_type == "s"
