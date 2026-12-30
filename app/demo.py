"""Придуманный магазин: 36 товаров, два года продаж по дням, сезон, рост, сбои поставок.

Настоящий спрос генератору известен. Поэтому на этих данных можно проверить, угадывает ли его расчёт.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import date, timedelta

from app.calc import monday

DAYS = 104 * 7
WEEKDAY = [1.02, 0.95, 0.94, 0.97, 1.04, 1.06, 1.02]

SUPPLIERS = {"СветТорг": 21, "Гуанчжоу Хоум": 55, "УралПласт": 14, "МосТекстиль": 18}


def _bump(day: int, centre: int, width: float) -> float:
    gap = abs(day - centre) % 365
    return math.exp(-((min(gap, 365 - gap) / width) ** 2))


# Сила сезона по дню года. Среднее не важно, оно войдёт в уровень товара.
SEASONS = {
    "Освещение": lambda d: 0.75 + 0.75 * _bump(d, 330, 75),
    "Кухня": lambda d: 0.9 + 0.35 * _bump(d, 350, 25) + 0.15 * _bump(d, 62, 14),
    "Сад и дача": lambda d: 0.12 + 1.9 * _bump(d, 135, 48),
    "Дом и уют": lambda d: 0.85 + 0.35 * _bump(d, 290, 60),
    "Новый год": lambda d: 0.02 + (4.2 * _bump(d, 349, 20) if d > 200 else 0.25 * _bump(d, 1, 6)),
    "Детям": lambda d: 0.8 + 0.75 * _bump(d, 352, 20) + 0.45 * _bump(d, 235, 20),
}

# артикул, название, категория, поставщик, себестоимость, цена, штук в неделю, рост в год, партия, коробка, сбои
GOODS = [
    ("LT-101", "Лампа настольная на прищепке", "Освещение", "Гуанчжоу Хоум", 420, 1190, 64, 1.15, 200, 20, 0.35),
    ("LT-102", "Ночник «Луна» 15 см", "Освещение", "Гуанчжоу Хоум", 310, 890, 92, 1.3, 200, 24, 0.15),
    ("LT-103", "Гирлянда-штора 3×3 м", "Освещение", "СветТорг", 280, 790, 55, 1.0, 50, 10, 0.1),
    ("LT-104", "Лента светодиодная 5 м", "Освещение", "СветТорг", 350, 950, 78, 0.9, 40, 20, 0.05),
    ("LT-105", "Фонарь налобный аккумуляторный", "Освещение", "СветТорг", 390, 1090, 41, 1.1, 40, 10, 0.2),
    ("LT-106", "Светильник с датчиком движения", "Освещение", "Гуанчжоу Хоум", 240, 690, 118, 1.45, 300, 30, 0.4),
    ("KT-201", "Весы кухонные до 5 кг", "Кухня", "Гуанчжоу Хоум", 330, 890, 83, 1.05, 200, 20, 0.1),
    ("KT-202", "Набор контейнеров, 10 шт.", "Кухня", "УралПласт", 290, 790, 126, 1.2, 60, 12, 0.05),
    ("KT-203", "Форма силиконовая для выпечки", "Кухня", "УралПласт", 120, 390, 71, 1.0, 100, 25, 0.1),
    ("KT-204", "Термометр кухонный с щупом", "Кухня", "Гуанчжоу Хоум", 210, 590, 38, 1.1, 100, 50, 0.3),
    ("KT-205", "Доска разделочная бамбук", "Кухня", "УралПласт", 260, 690, 47, 0.95, 30, 10, 0.05),
    ("KT-206", "Полотенца кухонные, 5 шт.", "Кухня", "МосТекстиль", 180, 490, 96, 1.0, 50, 10, 0.1),
    ("GD-301", "Шланг растягивающийся 30 м", "Сад и дача", "Гуанчжоу Хоум", 450, 1290, 58, 1.1, 150, 15, 0.25),
    ("GD-302", "Перчатки садовые с когтями", "Сад и дача", "Гуанчжоу Хоум", 90, 290, 88, 1.2, 300, 50, 0.1),
    ("GD-303", "Кашпо подвесное, 3 шт.", "Сад и дача", "УралПласт", 230, 650, 44, 1.0, 40, 8, 0.1),
    ("GD-304", "Опрыскиватель 2 л", "Сад и дача", "УралПласт", 270, 720, 52, 1.05, 40, 10, 0.15),
    ("GD-305", "Фонари садовые на солнечной батарее", "Сад и дача", "СветТорг", 360, 990, 67, 1.25, 60, 12, 0.3),
    ("GD-306", "Сетка от насекомых на магнитах", "Сад и дача", "МосТекстиль", 190, 560, 73, 1.0, 50, 10, 0.1),
    ("HM-401", "Плед флисовый 150×200", "Дом и уют", "МосТекстиль", 420, 1150, 69, 1.1, 40, 10, 0.1),
    ("HM-402", "Органайзер для белья, 6 секций", "Дом и уют", "МосТекстиль", 160, 450, 104, 1.15, 60, 20, 0.2),
    ("HM-403", "Коврик для ванной, памяти формы", "Дом и уют", "МосТекстиль", 290, 790, 61, 0.9, 40, 10, 0.05),
    ("HM-404", "Вешалки бархатные, 20 шт.", "Дом и уют", "УралПласт", 240, 690, 77, 1.2, 50, 10, 0.15),
    ("HM-405", "Диффузор с палочками 100 мл", "Дом и уют", "МосТекстиль", 210, 640, 49, 1.35, 48, 12, 0.3),
    ("HM-406", "Штора для ванной 180×200", "Дом и уют", "УралПласт", 230, 620, 36, 0.85, 30, 10, 0.0),
    ("HM-407", "Корзина плетёная складная", "Дом и уют", "МосТекстиль", 270, 760, 28, 1.0, 30, 6, 0.05),
    ("NY-501", "Шары ёлочные, набор 24 шт.", "Новый год", "УралПласт", 220, 690, 52, 1.1, 60, 12, 0.2),
    ("NY-502", "Ель искусственная 150 см", "Новый год", "УралПласт", 980, 2690, 26, 1.0, 20, 4, 0.15),
    ("NY-503", "Мишура, 6 шт.", "Новый год", "УралПласт", 110, 350, 61, 1.0, 100, 50, 0.05),
    ("NY-504", "Подарочные пакеты, 12 шт.", "Новый год", "МосТекстиль", 130, 420, 74, 1.2, 100, 25, 0.25),
    ("KD-601", "Конструктор магнитный, 60 дет.", "Детям", "Гуанчжоу Хоум", 790, 2190, 57, 1.25, 100, 10, 0.3),
    ("KD-602", "Планшет для рисования светом", "Детям", "Гуанчжоу Хоум", 340, 990, 81, 1.0, 200, 20, 0.15),
    ("KD-603", "Пазл деревянный, 100 дет.", "Детям", "УралПласт", 190, 540, 46, 1.05, 40, 10, 0.05),
    ("KD-604", "Рюкзак дошкольный", "Детям", "МосТекстиль", 380, 1090, 33, 1.1, 30, 10, 0.2),
    ("KD-605", "Набор для лепки, 24 цвета", "Детям", "УралПласт", 210, 590, 88, 1.15, 60, 12, 0.1),
    ("KD-606", "Настольная игра «Память»", "Детям", "УралПласт", 160, 480, 39, 0.95, 40, 20, 0.0),
    ("KD-607", "Ночник-проектор «Звёзды»", "Детям", "Гуанчжоу Хоум", 520, 1490, 66, 1.4, 150, 15, 0.45),
]


@dataclass
class DemoProduct:
    sku: str
    name: str
    category: str
    supplier: str
    cost: int
    price: int
    moq: int
    pack: int
    cover_days: int
    safety_days: int
    sales: list[int] = field(default_factory=list)
    stock: list[int] = field(default_factory=list)
    truth: list[float] = field(default_factory=list)  # настоящий средний спрос в день
    purchases: list[tuple[date, date, date | None, int]] = field(default_factory=list)  # заказан, ждём, пришёл, штук


SEASON_TABLE = {name: [f(d) for d in range(1, 367)] for name, f in SEASONS.items()}
SEASON_MEAN = {name: sum(t[:365]) / 365 for name, t in SEASON_TABLE.items()}
OVERBOUGHT = {"HM-406", "KD-606"}  # этих когда-то купили с большим запасом


def expected_demand(category: str, weekly: float, growth: float, day: date, years_ago: float) -> float:
    season = SEASON_TABLE[category][day.timetuple().tm_yday - 1] / SEASON_MEAN[category]
    return weekly / 7 * growth**-years_ago * season


def _poisson(rng: random.Random, mean: float) -> int:
    if mean > 40:
        return max(0, round(rng.gauss(mean, math.sqrt(mean))))
    limit, k, p = math.exp(-mean), 0, rng.random()
    while p > limit:
        k += 1
        p *= rng.random()
    return k


def generate(last_day: date, seed: int = 7) -> list[DemoProduct]:
    """Факты по last_day включительно. Закупщик в этой истории средний: иногда опаздывает с заказом."""
    rng = random.Random(seed)
    first = monday(last_day) - timedelta(days=DAYS - 7)
    days = (last_day - first).days + 1
    goods = []
    for sku, name, category, supplier, cost, price, weekly, growth, moq, pack, trouble in GOODS:
        lead = SUPPLIERS[supplier]
        cover = 56 if lead > 40 else 35 if lead > 16 else 28
        item = DemoProduct(sku, name, category, supplier, cost, price, moq, pack, cover, 21 if lead > 40 else 10)

        means = [
            expected_demand(category, weekly, growth, day, (last_day - day).days / 365) * WEEKDAY[day.weekday()]
            for day in (first + timedelta(days=d) for d in range(days + 200))
        ]
        left = round(sum(means[: lead + cover]))
        coming: list[list[int]] = []  # день прихода, штук, индекс в purchases
        noise = 1.0
        blocked_until = 0
        for at in range(days):
            day = first + timedelta(days=at)
            if at % 7 == 0:
                noise = rng.lognormvariate(0, 0.1)
                # Закупщик смотрит раз в неделю, помнит прошлый сезон лишь примерно и иногда забывает.
                if at >= blocked_until:
                    if rng.random() < trouble * 0.16:
                        blocked_until = at + rng.randint(14, 35)
                    else:
                        ahead = sum(means[at : at + lead + 14])
                        owned = left + sum(c[1] for c in coming)
                        if owned < ahead * rng.uniform(0.85, 1.1):
                            want = sum(means[at : at + lead + cover]) * rng.uniform(0.9, 1.15) - owned
                            if want > weekly * 0.2:
                                qty = math.ceil(max(want, moq) / pack) * pack
                                delay = rng.choice((0, 0, 0, 1, 2, 4)) + (rng.randint(5, 12) if rng.random() < trouble * 0.4 else 0)
                                coming.append([at + lead + delay, qty, len(item.purchases)])
                                item.purchases.append((day, day + timedelta(days=lead), None, qty))
            for box in [c for c in coming if c[0] == at]:
                left += box[1]
                coming.remove(box)
                ordered, expected, _, qty = item.purchases[box[2]]
                item.purchases[box[2]] = (ordered, expected, day, qty)
            if sku in OVERBOUGHT and at == days - 30:
                left += math.ceil(weekly * 48 / pack) * pack
                item.purchases.append((day - timedelta(days=lead), day, day, math.ceil(weekly * 48 / pack) * pack))
            mean = means[at]
            sold = min(left, _poisson(rng, mean * noise))
            left -= sold
            item.truth.append(mean)
            item.sales.append(sold)
            item.stock.append(left)
        goods.append(item)
    return goods


def true_week(row: int, week_start: date, last_day: date) -> float:
    """Правильный ответ для недели в будущем (для тестов)."""
    _, _, category, _, _, _, weekly, growth, *_ = GOODS[row]
    return sum(
        expected_demand(category, weekly, growth, d, (last_day - d).days / 365) * WEEKDAY[d.weekday()]
        for d in (week_start + timedelta(days=i) for i in range(7))
    )
