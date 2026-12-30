"""Расчёт: спрос -> прогноз -> остаток вперёд -> заказ. Без базы и без сайта, только числа.

1. Спрос. День без товара это не «нулевой спрос», а «неизвестно». Такие дни выбрасываем, а неделю
   достраиваем по тем дням, когда товар был.
2. Сезонность. Одна на категорию: во сколько раз неделя года сильнее или слабее средней.
3. Уровень. Сколько товар продаётся за неделю без сезона. Свежие недели весят больше.
4. Прогноз = уровень * сезонность недели. Правка человека важнее расчёта.
5. Остаток вперёд считается по дням: остаток + приходы - спрос, ниже нуля не бывает.
6. Заказ. Ищем первый день, когда запас станет меньше страхового, и отступаем назад на срок поставки.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

WEEKS_SHOWN = 26
HORIZON_DAYS = 53 * 7
HALF_LIFE_WEEKS = 6  # вес недели падает вдвое за столько недель
RISK_DAYS = 30  # за этот срок считаем, во что обойдётся отказ от заказа
MIN_SEASON_WEEKS = 40  # столько недель с товаром нужно, чтобы говорить о сезоне
SEASON_DOUBT = 200  # штук
MIN_WEEK_SHARE = 0.35  # товар был меньше трети недели: по ней судить нельзя
SOON_DAYS = 14
OVERSTOCK_DAYS = 180


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def season_place(week_start: date) -> tuple[int, int, float]:
    """Место недели на годовом круге из 52 делений: два соседних деления и доля второго.

    Номер недели не годится: в одном году 1 января попадает в 1-ю неделю, в другом в 53-ю, а это
    самое резкое место года. Поэтому считаем от дня года, по середине недели.
    """
    place = ((week_start + timedelta(days=3)).timetuple().tm_yday - 1) / 365.25 * 52
    low = int(place)
    return low % 52, (low + 1) % 52, place - low


def season_at(season: Sequence[float], place: tuple[int, int, float]) -> float:
    a, b, part = place
    return season[a] * (1 - part) + season[b] * part


# ---------------------------------------------------------------- 1. спрос


@dataclass(frozen=True)
class Series:
    """Факты по одному товару, день за днём. start это понедельник, длина кратна неделе."""

    category: str  # товары с одним именем делят сезон
    start: date
    sales: Sequence[int]
    stock: Sequence[int | None]  # остаток на конец дня, None: не записан, считаем, что товар был


@dataclass(frozen=True)
class Week:
    start: date
    sold: int
    demand: float | None  # None: товара почти не было, спрос неизвестен
    share: float  # какая часть недели товар был в продаже
    days_out: int
    left: int | None  # остаток в конце недели


def weekday_weights(series: Sequence[Series]) -> list[float]:
    """Насколько каждый день недели сильнее среднего. Считается только по дням, когда товар был."""
    sold, days = [0.0] * 7, [0] * 7
    for s in series:
        for i, (qty, left) in enumerate(zip(s.sales, s.stock)):
            if left is None or left > 0:
                sold[i % 7] += qty
                days[i % 7] += 1
    rates = [q / d if d else 0.0 for q, d in zip(sold, days)]
    mean = sum(rates) / 7
    return [r / mean for r in rates] if mean and min(rates) > 0 else [1.0] * 7


def clean_weeks(s: Series, weights: Sequence[float]) -> list[Week]:
    weeks = []
    for at in range(0, len(s.sales) - 6, 7):
        there = [i for i in range(7) if s.stock[at + i] is None or s.stock[at + i] > 0]
        share = sum(weights[i] for i in there) / 7
        demand = sum(s.sales[at + i] for i in there) / share if share >= MIN_WEEK_SHARE else None
        weeks.append(Week(s.start + timedelta(days=at), sum(s.sales[at : at + 7]), demand, share, 7 - len(there), s.stock[at + 6]))
    return weeks


# ---------------------------------------------------------------- 2. сезонность


def seasonality(history: Sequence[Sequence[Week]]) -> list[float]:
    """52 коэффициента со средним 1. Меньше года истории: сезон неизвестен, все коэффициенты 1."""
    flat = [1.0] * 52
    if not history or max(len(h) for h in history) < 52:
        return flat
    if max(sum(w.demand is not None for w in h) for h in history) < MIN_SEASON_WEEKS:
        return flat  # новинки: рост первых месяцев нельзя принимать за сезон
    # Каждый год каждого товара сравниваем с самим собой, поэтому рост продаж не принимается за сезон.
    years = []
    for weeks in history:
        for end in range(len(weeks), 51, -52):
            known = [(season_place(w.start), w.demand, w.share) for w in weeks[end - 52 : end] if w.demand is not None]
            if known:
                years.append(known)
    season = flat
    for _ in range(6):  # уровень зависит от сезона, а сезон от уровня: уточняем по очереди
        top, bottom = [0.0] * 52, [0.0] * 52
        for known in years:
            level = sum(d * w for _, d, w in known) / max(
                sum(season_at(season, p) * w for p, _, w in known), 1e-9
            )
            for (a, b, part), demand, share in known:
                for i, weight in ((a, 1 - part), (b, part)):
                    top[i] += demand * share * weight
                    bottom[i] += level * share * weight
        season = [t / b if b > 0 else s for t, b, s in zip(top, bottom, season)]
        mean = sum(season) / 52
        season = [s / mean for s in season] if mean else flat
    season = [(season[i - 1] + 4 * season[i] + season[(i + 1) % 52]) / 6 for i in range(52)]
    sold = sum(w.sold for h in history for w in h)
    trust = sold / (sold + SEASON_DOUBT)  # продано мало: всплески случайны, прижимаем сезон к ровному
    return [1 + (s - 1) * trust for s in season]


# ---------------------------------------------------------------- 3. уровень


def base_level(weeks: Sequence[Week], season: Sequence[float]) -> float:
    """Штук в неделю без сезона. Отношение сумм, а не среднее отношений: тихие недели не раздувают ответ."""
    top = bottom = 0.0
    for age, w in enumerate(reversed(weeks)):
        if w.demand is not None:
            weight = 0.5 ** (age / HALF_LIFE_WEEKS) * w.share
            top += weight * w.demand
            bottom += weight * season_at(season, season_place(w.start))
    return top / bottom if bottom > 0 else 0.0


@dataclass(frozen=True)
class Model:
    """Всё, что узнали из истории. Меняется, только когда загрузили новые факты."""

    weekday: list[float]
    season: dict[str, list[float]]
    weeks: list[list[Week]]
    levels: list[float]

    def forecast(self, index: int, category: str, week_start: date) -> float:
        return self.levels[index] * season_at(self.season[category], season_place(week_start))


def fit(series: Sequence[Series]) -> Model:
    weekday = weekday_weights(series)
    weeks = [clean_weeks(s, weekday) for s in series]
    groups: dict[str, list[list[Week]]] = {}
    for s, w in zip(series, weeks):
        groups.setdefault(s.category, []).append(w)
    season = {name: seasonality(group) for name, group in groups.items()}
    return Model(weekday, season, weeks, [base_level(w, season[s.category]) for s, w in zip(series, weeks)])


# ---------------------------------------------------------------- 5. остаток вперёд


@dataclass
class Projection:
    left: list[float] = field(default_factory=list)  # остаток на конец каждого дня
    lost: list[float] = field(default_factory=list)  # спрос, на который не хватило товара


def project(stock: float, demand: Sequence[float], arrivals: dict[int, float]) -> Projection:
    out = Projection()
    for day, need in enumerate(demand):
        stock += arrivals.get(day, 0)
        sold = min(stock, need)
        stock -= sold
        out.left.append(stock)
        out.lost.append(need - sold)
    return out


# ---------------------------------------------------------------- 6. заказ


@dataclass(frozen=True)
class Terms:
    lead_days: int
    cover_days: int
    safety_days: int
    moq: int
    pack: int


@dataclass(frozen=True)
class Order:
    order_day: int  # через сколько дней заказать, 0 = сегодня
    arrive_day: int
    qty: int
    need: float  # до округления под партию и коробку


def round_batch(need: float, moq: int, pack: int) -> int:
    return math.ceil(max(need, moq) / pack - 1e-9) * pack


def recommend(stock: float, demand: Sequence[float], arrivals: dict[int, float], terms: Terms) -> Order | None:
    """Когда и сколько заказать. None: на показанный срок хватает или сезон кончается.

    Если наименьшая партия продавалась бы дольше OVERSTOCK_DAYS, заказ не предлагаем: деньги застрянут.
    """
    plain = project(stock, demand, arrivals)
    total = [0.0]
    for need in demand:
        total.append(total[-1] + need)

    def wanted(start: int, days: int) -> float:
        return total[min(start + days, len(demand))] - total[start]

    for day in range(terms.lead_days, WEEKS_SHOWN * 7 + terms.lead_days):
        if day >= len(demand):
            break
        safety = wanted(day + 1, terms.safety_days) if day + 1 < len(demand) else 0.0
        if wanted(day, terms.cover_days) < 0.5 or plain.left[day] >= safety and plain.lost[day] < 1e-9:
            continue
        before = plain.left[day - 1] if day else stock
        coming = sum(q for d, q in arrivals.items() if day <= d < day + terms.cover_days)
        need = wanted(day, terms.cover_days + terms.safety_days) - before - coming
        qty = round_batch(need, terms.moq, terms.pack)
        if need > 0.5 and qty <= wanted(day, OVERSTOCK_DAYS):
            return Order(day - terms.lead_days, day, qty, need)
    return None


# ---------------------------------------------------------------- всё вместе по одному товару


@dataclass(frozen=True)
class Plan:
    weeks: list[date]
    auto: list[float]  # прогноз расчёта
    final: list[float]  # с правками человека
    arrivals: list[float]
    left: list[float]  # остаток на конец недели, если ничего не заказывать
    left_ordered: list[float]  # то же, если заказать по совету
    lost: list[float]
    order: Order | None
    out_on: date | None  # первый день без товара
    lost_before: float  # потеряем до прихода заказа, сделанного сегодня
    cover_days: int  # на сколько дней хватит того, что есть и едет
    excess: float  # лишнее сверх OVERSTOCK_DAYS
    risk: float  # сколько штук не продадим за месяц после срока поставки, если не заказать сегодня
    status: str  # now | soon | ok | over


def make_plan(
    today: date,
    stock: int,
    forecast,
    edits: dict[date, int],
    weekday: Sequence[float],
    purchases: Sequence[tuple[date, int]],
    terms: Terms,
) -> Plan:
    """today: первый день, о котором ещё нет фактов. forecast(week_start) -> штук в неделю."""
    first = monday(today)
    starts = [first + timedelta(days=7 * i) for i in range(HORIZON_DAYS // 7)]
    auto = [forecast(w) for w in starts]
    final = [float(edits.get(w, a)) for w, a in zip(starts, auto)]
    skip = (today - first).days
    demand = [final[d // 7] * weekday[d % 7] / 7 for d in range(skip, HORIZON_DAYS)]
    arrivals: dict[int, float] = {}
    for expected, qty in purchases:  # опоздавший заказ ждём со дня на день
        day = max((expected - today).days, 0)
        arrivals[day] = arrivals.get(day, 0) + qty

    plain = project(stock, demand, arrivals)
    order = recommend(stock, demand, arrivals, terms)
    ordered = plain
    if order:
        ordered = project(stock, demand, {**arrivals, order.arrive_day: arrivals.get(order.arrive_day, 0) + order.qty})

    def by_week(values: Sequence[float]) -> list[float]:
        return [sum(values[max(7 * w - skip, 0) : 7 * w + 7 - skip]) for w in range(WEEKS_SHOWN)]

    def week_end(values: Sequence[float]) -> list[float]:
        return [values[7 * w + 6 - skip] for w in range(WEEKS_SHOWN)]

    out = next((d for d, lost in enumerate(plain.lost) if lost > 1e-6), None)
    owned = stock + sum(q for _, q in purchases)
    rest, cover = float(owned), 0
    for need in demand:
        rest -= need
        if rest < 0:
            break
        cover += 1
    excess = max(owned - sum(demand[:OVERSTOCK_DAYS]), 0.0)
    if order and order.order_day == 0:
        status = "now"
    elif order and order.order_day <= SOON_DAYS:
        status = "soon"
    elif excess >= 1:
        status = "over"
    else:
        status = "ok"
    return Plan(
        weeks=starts[:WEEKS_SHOWN],
        auto=auto[:WEEKS_SHOWN],
        final=final[:WEEKS_SHOWN],
        arrivals=by_week([arrivals.get(d, 0) for d in range(len(demand))]),
        left=week_end(plain.left),
        left_ordered=week_end(ordered.left),
        lost=by_week(plain.lost),
        order=order,
        out_on=today + timedelta(days=out) if out is not None else None,
        lost_before=sum(plain.lost[: terms.lead_days]),
        cover_days=cover,
        excess=excess,
        risk=sum(plain.lost[terms.lead_days : terms.lead_days + RISK_DAYS]),
        status=status,
    )


# ---------------------------------------------------------------- закупка


@dataclass(frozen=True)
class Candidate:
    key: int
    money: float  # сколько стоит партия
    risk_profit: float  # прибыль, которую потеряем, если её не заказать
    risk_qty: float
    order_day: int


def fit_budget(goods: Sequence[Candidate], budget: float | None) -> list[int]:
    """Что взять, если денег не хватает на всё. Первыми идут партии, где рубль спасает больше прибыли.

    Не влезла дорогая партия, пробуем следующую: деньги не должны лежать, пока другой товар кончается.
    """

    def order(c: Candidate) -> tuple[float, float, int]:
        return (-c.risk_profit / max(c.money, 1), -c.risk_qty, c.order_day)

    picked, left = [], math.inf if budget is None else budget
    for c in sorted(goods, key=order):
        if c.money <= left:
            picked.append(c.key)
            left -= c.money
    return picked


def real_lead(days: Sequence[int]) -> int | None:
    """Срок, в который поставщик укладывается в четырёх случаях из пяти. Меньше трёх поставок: судить рано."""
    if len(days) < 3:
        return None
    return sorted(days)[math.ceil(len(days) * 0.8) - 1]


# ---------------------------------------------------------------- проверка на прошлом


def backtest(series: Sequence[Series], horizon: int = 4, cuts: int = 8) -> dict[str, float] | None:
    """Прячем последние недели, прогнозируем их и сравниваем с тем, что было. Так несколько раз.

    Ошибка: сумма промахов по товарам / сумма спроса. Для сравнения то же для простого среднего
    за 4 последние недели, как обычно считают в таблице.
    """
    ours = naive = real = 0.0
    truth = [clean_weeks(s, weekday_weights(series)) for s in series]
    total = len(truth[0]) if truth else 0
    for cut in range(1, cuts + 1):
        known = total - cut * horizon
        if known < 53:
            break
        past = [Series(s.category, s.start, s.sales[: known * 7], s.stock[: known * 7]) for s in series]
        model = fit(past)
        for i, s in enumerate(series):
            ahead = [w for w in truth[i][known : known + horizon] if w.demand is not None]
            demand = sum(w.demand for w in ahead)
            guess = sum(model.forecast(i, s.category, w.start) for w in ahead)
            simple = sum(w.sold for w in truth[i][known - 4 : known]) / 4 * len(ahead)
            real += demand
            ours += abs(guess - demand)
            naive += abs(simple - demand)
    return {"ours": ours / real, "naive": naive / real, "weeks": horizon} if real else None
