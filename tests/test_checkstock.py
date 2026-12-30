"""Чтение журнала CheckStock: что считается продажей, как восстанавливается остаток по дням."""

from datetime import datetime, timedelta

import psycopg
import pytest

from app import checkstock, demo
from tests import LAST_DAY
from tests.conftest import TEST_URL

DSN = TEST_URL.render_as_string(hide_password=False)


def at(days_ago, hour=12):
    day = LAST_DAY - timedelta(days=days_ago)
    return datetime(day.year, day.month, day.day, hour).astimezone()


@pytest.fixture
def base():
    """Пустые таблицы CheckStock. Временные: исчезнут вместе с подключением."""
    with checkstock._connect(DSN) as connection:
        checkstock.fill_example(connection, LAST_DAY)
        connection.execute("TRUNCATE pg_temp.products, pg_temp.documents, pg_temp.operations, pg_temp.ledger_entries")
        yield connection
        connection.rollback()


def write(base, products, documents=(), moves=()):
    for row in products:
        base.execute("INSERT INTO products VALUES (%s, %s, %s)", row)
    for n, (kind, status, product, qty, when) in enumerate(documents, start=1):
        base.execute("INSERT INTO documents VALUES (%s, %s, %s, %s, %s, %s)", (n, kind, status, product, qty, when))
    for n, (product, bucket, delta, when) in enumerate(moves, start=1):
        base.execute("INSERT INTO operations VALUES (%s, %s)", (n, when))
        base.execute("INSERT INTO ledger_entries VALUES (%s, %s, %s, %s)", (n, product, bucket, delta))


def test_only_live_fbs_orders_are_sales(base):
    write(base, [(1, "A", "Кружка")], [
        ("fbs", "in_transit", 1, 3, at(2)), ("fbs", "reserved", 1, 2, at(2, 18)), ("fbs", "cancelled", 1, 50, at(2)),
        ("transfer", "received", 1, 70, at(2)), ("fbo", "in_transit", 1, 40, at(1)),
    ])  # fmt: skip
    book = checkstock.journal(base, False, LAST_DAY)
    assert book.sales == {("A", LAST_DAY - timedelta(days=2)): 5}
    assert book.outflow == {"fbs": 5, "fbo": 40}
    assert checkstock.journal(base, True, LAST_DAY).sales["A", LAST_DAY - timedelta(days=1)] == 40


def test_stock_is_restored_for_every_day(base):
    """Приход 10, перемещение между своими складами остаток не меняет, бронь 4 меняет, отмена возвращает."""
    write(base, [(1, "A", "Кружка"), (2, "B", "Плед")], moves=[
        (1, "available", 10, at(5)), (1, "available", -6, at(4)), (1, "in_transit_ff", 6, at(4)),
        (1, "available", -4, at(2)), (1, "reserved_fbs", 4, at(2)), (1, "available", 4, at(0)), (1, "reserved_fbs", -4, at(0)),
    ])  # fmt: skip
    stock = checkstock.journal(base, True, LAST_DAY).stock
    assert [stock["A", LAST_DAY - timedelta(days=d)] for d in (5, 4, 3, 2, 1, 0)] == [10, 10, 10, 6, 6, 10]
    assert stock["B", LAST_DAY] == 0


def test_example_journal_gives_back_the_same_numbers():
    """Продажи и остатки, разложенные на операции журнала и собранные обратно, обязаны совпасть до штуки."""
    book = checkstock.example(DSN, True, LAST_DAY)
    for r in demo.generate(LAST_DAY, seed=21):
        for i in range(0, len(r.sales), 5):
            day = LAST_DAY - timedelta(days=len(r.sales) - 1 - i)
            assert book.sales.get((r.sku, day), 0) == r.sales[i]
            assert book.stock[r.sku, day] == r.stock[i]


def test_example_from_window_to_plan(api):
    query = {"example": True}
    report = api.get("/api/checkstock", params=query).json()
    assert report["ok"] and report["products"] == 36 and report["outflow"]["fbo"] > 0
    plan = api.post("/api/checkstock", params=query).json()
    assert plan["source"] == "CheckStock, пример" and plan["invented"]
    assert plan["quality"]["ours"] < 0.18, "без категорий сезон у каждого товара свой"
    assert {i["lead_days"] for i in plan["items"]} == {14}


def test_missing_checkstock_is_explained(api, monkeypatch):
    monkeypatch.setenv("CHECKSTOCK_URL", "postgresql://nobody:x@127.0.0.1:1/none")
    answer = api.get("/api/checkstock")
    assert answer.status_code == 503 and "запустите CheckStock" in answer.json()["detail"]
    assert api.post("/api/checkstock").status_code == 503
    assert api.get("/api/plan").json()["source"] == "demo"


def test_wrong_base_is_explained(api, monkeypatch):
    monkeypatch.setenv("CHECKSTOCK_URL", DSN)
    assert api.get("/api/checkstock").json()["code"] == "checkstock_schema"


def test_connection_cannot_write(base):
    with checkstock._connect(DSN) as connection:
        connection.read_only = True
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            connection.execute("DELETE FROM products")


def test_no_history_is_unknown_not_overstock(api, base, monkeypatch):
    """Первый день работы CheckStock: остаток есть, спроса ещё не знаем. Это не «лишний запас»."""
    write(base, [(1, "A", "Кружка")], [("fbs", "reserved", 1, 1, at(0))], [(1, "available", 9, at(0))])
    monkeypatch.setattr(checkstock, "read", lambda with_fbo: checkstock.journal(base, with_fbo, LAST_DAY))
    assert api.get("/api/checkstock").json()["ok"]
    plan = api.post("/api/checkstock").json()
    (item,) = plan["items"]
    assert (item["stock"], item["status"], item["excess"]) == (9, "unknown", 0)
    weeks = {week: 7 for week in plan["weeks"]}
    after = api.put(f"/api/products/{item['id']}/forecast", json={"weeks": weeks}).json()["item"]
    assert after["status"] == "now" and after["order"]["qty"] > 0
