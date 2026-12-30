"""Расчёт без базы: правила закупки на маленьких примерах и точность прогноза на данных с известным ответом."""

from datetime import date, timedelta

import pytest

from app import calc, demo
from tests import LAST_DAY

TODAY = LAST_DAY + timedelta(days=1)
FLAT = [1.0] * 7


def plan(stock, per_day=10, lead=14, cover=30, safety=7, moq=1, pack=1, edits=None, purchases=()):
    return calc.make_plan(
        TODAY, stock, lambda _: per_day * 7, edits or {}, FLAT, list(purchases), calc.Terms(lead, cover, safety, moq, pack)
    )  # fmt: skip


# ---------------------------------------------------------------- закупка


def test_order_day_and_quantity_by_hand():
    """300 шт. по 10 в день: хватит на 30 дней. Везут 14, запас 7, значит заказать через 30 - 14 - 7 = 9 дней."""
    p = plan(300)
    assert p.out_on == TODAY + timedelta(days=30)
    assert p.order.order_day in (9, 10)
    assert p.order.arrive_day == p.order.order_day + 14
    assert p.order.qty == pytest.approx(300, abs=10)  # 30 дней продаж + 7 запаса - 7 ещё лежащих
    assert p.status == "soon" and p.lost_before == 0


def test_late_order_is_now_and_loss_is_counted():
    """50 шт. хватит на 5 дней, а везут 14: 9 дней по 10 штук пропадут."""
    p = plan(50)
    assert p.status == "now" and p.order.order_day == 0
    assert p.lost_before == pytest.approx(90, abs=1)


def test_order_covers_the_wanted_days_after_arrival():
    p = plan(50)
    level = calc.project(50, [10.0] * 60, {p.order.arrive_day: p.order.qty}).left
    end = p.order.arrive_day + 30
    assert level[end - 1] == pytest.approx(7 * 10, abs=10), "после всего срока остаётся страховой запас"


@pytest.mark.parametrize("need,moq,pack,qty", [(1, 100, 1, 100), (101, 100, 12, 108), (120, 1, 12, 120), (121, 1, 12, 132)])
def test_batch_rounding(need, moq, pack, qty):
    assert calc.round_batch(need, moq, pack) == qty


def test_goods_on_the_way_are_counted():
    without, coming = plan(50), plan(50, purchases=[(TODAY + timedelta(days=3), 1000)])
    assert without.status == "now" and coming.status == "ok"
    assert coming.arrivals[0] == 1000


def test_late_purchase_is_expected_today():
    p = plan(0, purchases=[(TODAY - timedelta(days=5), 700)])
    assert p.arrivals[0] == 700 and p.lost_before == 0


def test_overstock_is_flagged_and_not_ordered():
    p = plan(2500)
    assert p.status == "over" and p.order is None
    assert p.excess == pytest.approx(2500 - 180 * 10, abs=1)


def test_edit_replaces_forecast_only_for_its_week():
    week = calc.monday(TODAY) + timedelta(days=14)
    p, plain = plan(1000, edits={week: 700}), plan(1000)
    assert p.auto == plain.auto
    assert plain.left[1] == p.left[1]
    assert plain.left[2] - p.left[2] == pytest.approx(630, abs=1)


def test_zero_demand_needs_nothing():
    p = plan(0, per_day=0)
    assert p.order is None and p.lost_before == 0


# ---------------------------------------------------------------- прогноз


@pytest.fixture(scope="module")
def demo_model():
    rows = demo.generate(LAST_DAY)
    start = LAST_DAY - timedelta(days=len(rows[0].sales) - 1)
    series = [calc.Series(r.category, start, r.sales, r.stock) for r in rows]
    return rows, series, calc.fit(series)


def test_history_starts_on_monday_and_never_sells_from_empty_shelf(demo_model):
    rows, series, _ = demo_model
    assert series[0].start.weekday() == 0
    for r in rows:
        assert min(r.stock) >= 0 and min(r.sales) >= 0


def test_week_without_stock_is_unknown_not_zero():
    start = calc.monday(date(2026, 1, 5))
    s = calc.Series("x", start, [10] * 7 + [0] * 7 + [10] * 7, [50] * 7 + [0] * 7 + [50] * 7)
    weeks = calc.clean_weeks(s, FLAT)
    assert [w.demand for w in weeks] == [70, None, 70]
    assert calc.base_level(weeks, [1.0] * 52) == pytest.approx(70)


def test_partly_empty_week_is_restored():
    start = calc.monday(date(2026, 1, 5))
    s = calc.Series("x", start, [10, 10, 10, 10, 0, 0, 0], [30, 20, 10, 5, 0, 0, 0])
    assert calc.clean_weeks(s, FLAT)[0].demand == pytest.approx(70, rel=0.01)


def test_forecast_is_close_to_the_known_truth(demo_model):
    rows, _, model = demo_model
    first = calc.monday(TODAY)
    for weeks, limit in ((4, 0.13), (13, 0.12), (26, 0.13)):
        error = total = 0.0
        for at, r in enumerate(rows):
            starts = [first + timedelta(days=7 * w) for w in range(weeks)]
            truth = sum(demo.true_week(at, s, LAST_DAY) for s in starts)
            error += abs(truth - sum(model.forecast(at, r.category, s) for s in starts))
            total += truth
        assert error / total < limit, f"{weeks} недель: {error / total:.1%}"


def test_backtest_beats_simple_average(demo_model):
    _, series, _ = demo_model
    q = calc.backtest(series)
    assert q["ours"] < 0.15
    assert q["ours"] < q["naive"] * 0.6


def test_products_without_category_do_not_share_season():
    """Общий сезон на все товары хуже простого среднего, свой у каждого почти так же хорош, как по категории."""
    rows = demo.generate(LAST_DAY)
    start = LAST_DAY - timedelta(days=len(rows[0].sales) - 1)
    own = calc.backtest([calc.Series(str(i), start, r.sales, r.stock) for i, r in enumerate(rows)])
    mixed = calc.backtest([calc.Series("всё", start, r.sales, r.stock) for r in rows])
    assert own["ours"] < 0.18 < own["naive"] < mixed["ours"]


def test_few_sales_do_not_invent_a_season():
    start = calc.monday(date(2025, 1, 6))
    sales = [1 if i % 53 == 0 else 0 for i in range(7 * 104)]
    season = calc.fit([calc.Series("x", start, sales, [5] * len(sales))]).season["x"]
    assert max(season) < 1.6
