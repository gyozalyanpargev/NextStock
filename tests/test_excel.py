"""Загрузка из Excel: от настоящих файлов .xlsx до плана."""

import io
from datetime import date, timedelta

import pytest
from openpyxl import Workbook, load_workbook

from app import excel
from tests import LAST_DAY

HEAD = {
    "Товары": ("Артикул", "Название", "Поставщик", "Срок поставки, дней", "Цена", "Мин. партия", "В коробке"),
    "Продажи": ("Дата", "Артикул", "Количество"),
    "Остатки": ("Дата", "Артикул", "Количество"),
    "Едет": ("Артикул", "Количество", "Когда придёт"),
}


def ago(days):
    return LAST_DAY - timedelta(days=days)


def make(**sheets):
    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def simple(days=70, per_day=10, stock=100, sku="A-1", **extra):
    """Один товар, ровные продажи, остаток только на последний день."""
    sheets = {
        "Товары": [HEAD["Товары"], (sku, "Кружка", "Завод", 14, 300, 1, 1)],
        "Продажи": [HEAD["Продажи"], *((ago(i), sku, per_day) for i in range(days))],
        "Остатки": [HEAD["Остатки"], (LAST_DAY, sku, stock)],
    }
    return make(**(sheets | extra))


def check(api, data):
    answer = api.post("/api/import/check", content=data)
    assert answer.status_code == 200, answer.text
    return answer.json()


def load(api, data, name="мои.xlsx"):
    return api.post("/api/import", params={"name": name}, content=data)


def test_own_data_replace_demo(api):
    data = simple()
    report = check(api, data)
    assert report["ok"] and report["fresh"] and report["products"] == 1 and report["sales"] == 70
    assert len(api.get("/api/plan").json()["items"]) == 36, "проверка ничего не записала"
    plan = load(api, data).json()
    assert plan["source"] == "мои.xlsx" and plan["last_day"] == "2026-12-27"
    (item,) = plan["items"]
    assert item["stock"] == 100 and item["auto"][0] == pytest.approx(70)
    assert item["status"] == "now" and item["out_on"] == "2027-01-07"
    assert plan["quality"] is None and len(plan["history_weeks"]) == len(item["history"]["sold"]) == 10


def test_second_file_adds_days_without_doubling(api):
    load(api, simple())
    plan = api.get("/api/plan").json()
    item = plan["items"][0]
    week = plan["weeks"][4]
    api.put(f"/api/products/{item['id']}/forecast", json={"weeks": {week: 5}})
    (order,) = api.post("/api/orders", json={"lines": {item["id"]: 50}}).json()["orders"]
    api.post(f"/api/orders/{order}/send", json={})
    # те же 70 дней ещё раз, но в последние 7 дней продаж вдвое больше; товары не повторяем
    rows = [HEAD["Продажи"], *((ago(i), "A-1", 20 if i < 7 else 10) for i in range(70))]
    data = make(**{"Продажи": rows, "Остатки": [HEAD["Остатки"], (LAST_DAY, "A-1", 40)]})
    assert check(api, data)["fresh"] is False
    after = load(api, data).json()["items"][0]
    assert after["stock"] == 40 and after["name"] == "Кружка"
    assert after["history"]["sold"][-2:] == [70, 140]
    assert after["edits"][4] == 5 and [c["qty"] for c in after["coming"]] == [50]


def test_row_removed_from_file_is_removed_from_base(api):
    load(api, simple())
    rows = [HEAD["Продажи"], *((ago(i), "A-1", 10) for i in range(70) if i != 3)]
    after = load(api, make(**{"Продажи": rows})).json()["items"][0]
    assert after["history"]["sold"][-1] == 60


def test_errors_point_to_the_cell_and_nothing_is_saved(api):
    data = simple(**{"Продажи": [
        HEAD["Продажи"], *((ago(i), "A-1", 10) for i in range(40)), ("32.13.2026", "A-1", 5), (ago(1), "A-1", "много"), (ago(1), None, 2),
    ]})  # fmt: skip
    report = check(api, data)
    assert not report["ok"] and report["error_count"] == 3
    assert "строка 42" in report["errors"][0] and "32.13.2026" in report["errors"][0]
    assert "строка 43" in report["errors"][1] and "строка 44" in report["errors"][2]
    answer = load(api, data)
    assert answer.status_code == 422 and answer.json()["report"]["error_count"] == 3
    assert api.get("/api/plan").json()["source"] == "demo"


def test_unknown_sku_is_skipped_with_warning(api):
    data = simple(**{"Едет": [HEAD["Едет"], ("NO-1", 10, LAST_DAY), ("A-1", 30, LAST_DAY + timedelta(days=5))]})
    report = check(api, data)
    assert report["ok"] and any("NO-1 (строка 2)" in w for w in report["warnings"])
    assert [c["qty"] for c in load(api, data).json()["items"][0]["coming"]] == [30]


@pytest.mark.parametrize(
    "change,words",
    [
        ({"days": 10}, "4 недели"),
        ({"Продажи": [("Когда", "Что"), (1, 2)]}, "не найден столбец"),
        ({"Продажи": [HEAD["Продажи"], *((ago(i), "A-1", 1) for i in range(10, 70))]}, "Продажи заканчиваются"),
        ({"Продажи": [HEAD["Продажи"], *((ago(i - 9999), "A-1", 1) for i in range(40))]}, "из будущего"),
        ({"Товары": [HEAD["Товары"], ("A-1", "Кружка"), ("A-1", "Плед")]}, "уже был в строке 2"),
    ],
)
def test_wrong_books_are_explained(api, change, words):
    report = check(api, simple(**change))
    assert not report["ok"] and words in " ".join(report["errors"])


@pytest.mark.parametrize("data", [b"", b"abc", b"PK\x03\x04broken"])
def test_not_excel(api, data):
    assert api.post("/api/import/check", content=data).status_code == 422


def test_workbook_without_our_sheets(api):
    answer = api.post("/api/import/check", content=make(Лист1=[("a", "b")]))
    assert answer.status_code == 422 and answer.json()["code"] == "no_sheets"


def test_real_life_cells():
    """Заголовок не в первой строке, другие названия столбцов, числа и даты текстом, артикул числом."""
    data = make(
        Товары=[("Отчёт за год",), (), ("SKU", "Наименование", "Цена продажи"), (1024, " Кружка   белая ", "1 290,50 ₽")],
        Продажи=[("кол-во", "Артикул", "ДАТА"), ("1 200", "1024", "27.12.2026"), (3.0, 1024.0, "2026-12-27"), (-3, 1024, date(2026, 12, 26))],
        остатки=[("Дата", "Код", "Остаток"), (46383, 1024, 5), (46383, 1024, 7)],
    )
    book = excel.read_book(data)
    assert book.errors == []
    assert book.products["1024"] == {"sku": "1024", "name": "Кружка белая", "price": 1290.5}
    assert book.sales == {("1024", LAST_DAY): 1203, ("1024", date(2026, 12, 26)): 0}
    assert book.stock == {("1024", date(2026, 12, 27)): 12}


def test_zero_stock_days_are_not_zero_demand(api):
    """Половину времени товара не было. С остатками прогноз 70 в неделю, без них программа честно занижает."""
    sales = [HEAD["Продажи"], *((ago(i), "A-1", 10) for i in range(70) if i % 14 < 7)]
    stock = [HEAD["Остатки"], *((ago(i), "A-1", 100 if i % 14 < 7 else 0) for i in range(70))]
    with_stock = load(api, simple(**{"Продажи": sales, "Остатки": stock})).json()["items"][0]["auto"][0]
    assert with_stock == pytest.approx(70)
    data = simple(**{"Продажи": sales})
    api.post("/api/demo/reset")
    assert any("Остатки есть не за все дни" in w for w in check(api, data)["warnings"])
    assert load(api, data).json()["items"][0]["auto"][0] < 50


def test_new_product_is_not_a_long_zero(api):
    """Второй товар появился 5 недель назад: до этого его не было, а не «никто не покупал»."""
    data = simple(**{
        "Товары": [HEAD["Товары"], ("A-1", "Кружка"), ("B-1", "Новинка")],
        "Продажи": [HEAD["Продажи"], *((ago(i), "A-1", 10) for i in range(140)), *((ago(i), "B-1", 4) for i in range(35))],
        "Остатки": [HEAD["Остатки"], (LAST_DAY, "A-1", 5), (LAST_DAY, "B-1", 5)],
    })  # fmt: skip
    items = {i["sku"]: i for i in load(api, data).json()["items"]}
    assert items["B-1"]["auto"][0] == pytest.approx(28)
    assert items["B-1"]["lead_days"] == 14 and items["B-1"]["supplier"] == "Без поставщика"


def test_stock_older_than_sales(api):
    data = simple(**{"Остатки": [HEAD["Остатки"], (ago(2), "A-1", 100)]})
    assert load(api, data).json()["items"][0]["stock"] == 80


def test_template_and_example_can_be_loaded_back(api):
    names = load_workbook(io.BytesIO(api.get("/api/import/template").content)).sheetnames
    assert names == ["Товары", "Продажи", "Остатки", "Едет", "Как заполнить"]
    example = api.get("/api/import/example").content
    report = check(api, example)
    assert report["ok"] and report["products"] == 36 and report["warnings"] == []
    plan = load(api, example).json()
    assert plan["quality"]["ours"] < 0.16 and plan["history_total"] == 104


def test_late_order_can_be_marked_as_received(api):
    data = simple(**{"Едет": [HEAD["Едет"], ("A-1", 500, ago(3))]})
    item = load(api, data).json()["items"][0]
    assert item["coming"][0]["late"] and item["status"] != "now"
    done = api.post(f"/api/purchases/{item['coming'][0]['purchase_id']}/received").json()["item"]
    assert done["coming"] == [] and done["status"] == "now"


def test_replace_drops_previous_own_data(api):
    load(api, simple())
    other = simple(sku="B-1")
    assert len(load(api, other).json()["items"]) == 2, "без галочки товары дополняются"
    report = api.post("/api/import/check", params={"replace": True}, content=other).json()
    assert report["fresh"] and not report["invented"]
    plan = api.post("/api/import", params={"name": "x.xlsx", "replace": True}, content=other).json()
    assert [i["sku"] for i in plan["items"]] == ["B-1"]
