"""Связь базы и расчёта: достать факты, посчитать план, записать решения человека."""

from __future__ import annotations

import threading
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app import calc, checkstock, demo, excel
from app.errors import DomainError, not_found
from app.models import DRAFT, RECEIVED, SENT, ForecastEdit, OrderLine, Product, Purchase, Sale, Setting, StockDay, Supplier, SupplierOrder
from app.schema import ensure_schema

INIT_LOCK = 720_441
HISTORY_WEEKS = 26
MIN_HISTORY_DAYS = 28
BACKTEST_PRODUCTS = 300  # проверка на прошлом тяжёлая: берём самые продаваемые
DEMO = "demo"
URGENCY = {"now": 0, "soon": 1, "unknown": 2, "ok": 3, "over": 4}


# ---------------------------------------------------------------- база и примерные данные


def init_database(session: Session) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": INIT_LOCK})
    ensure_schema(session.connection())
    if not session.scalar(select(func.count()).select_from(Product)):
        fill_demo(session)


def last_sunday(today: date) -> date:
    return today - timedelta(days=today.weekday() + 1)


def clear(session: Session) -> None:
    for table in (OrderLine, SupplierOrder, ForecastEdit, Purchase, StockDay, Sale, Product, Supplier):
        session.execute(delete(table))


def fill_demo(session: Session, last_day: date | None = None) -> None:
    last_day = last_day or last_sunday(date.today())
    clear(session)
    suppliers = {name: Supplier(name=name, lead_days=lead) for name, lead in demo.SUPPLIERS.items()}
    session.add_all(suppliers.values())
    session.flush()
    sales, stock, purchases = [], [], []
    for item in demo.generate(last_day):
        product = Product(
            sku=item.sku, name=item.name, category=item.category, supplier_id=suppliers[item.supplier].id,
            cost=item.cost, price=item.price, moq=item.moq, pack=item.pack,
            cover_days=item.cover_days, safety_days=item.safety_days,
        )  # fmt: skip
        session.add(product)
        session.flush()
        first = last_day - timedelta(days=len(item.sales) - 1)
        for i, (sold, left) in enumerate(zip(item.sales, item.stock)):
            day = first + timedelta(days=i)
            sales.append({"product_id": product.id, "day": day, "qty": sold})
            stock.append({"product_id": product.id, "day": day, "qty": left})
        for ordered, expected, received, qty in item.purchases:
            purchases.append(
                {"product_id": product.id, "ordered_on": ordered, "expected_on": expected, "received_on": received, "qty": qty}
            )
    session.execute(insert(Sale), sales)
    session.execute(insert(StockDay), stock)
    session.execute(insert(Purchase), purchases)
    save_setting(session, "source", DEMO)
    touch_facts(session)


def touch_facts(session: Session) -> None:
    """Факты изменились: всё, что узнали из старых, больше не годится."""
    save_setting(session, "facts", uuid.uuid4().hex)


def save_setting(session: Session, key: str, value: str) -> None:
    query = pg_insert(Setting).values(key=key, value=value)
    session.execute(query.on_conflict_do_update(index_elements=["key"], set_={"value": value}))


def is_invented(session: Session) -> bool:
    return source(session) in (DEMO, checkstock.EXAMPLE)


def source(session: Session) -> str:
    return session.scalar(select(Setting.value).where(Setting.key == "source")) or DEMO


# ---------------------------------------------------------------- факты и модель


@dataclass(frozen=True)
class Facts:
    version: str
    last_day: date
    row_of: dict[int, int]  # id товара -> номер строки в модели
    stock: dict[int, int]
    model: calc.Model
    weeks: int  # сколько полных недель истории
    quality: dict[str, float] | None


_cache: Facts | None = None
_cache_lock = threading.Lock()


def load_facts(session: Session) -> Facts:
    """История читается и разбирается один раз, пока не загрузят новую: правка прогноза её не меняет."""
    global _cache
    version = session.scalar(select(Setting.value).where(Setting.key == "facts"))
    cached = _cache
    if cached and cached.version == version:
        return cached
    with _cache_lock:
        if _cache and _cache.version == version:
            return _cache
        _cache = _read_facts(session, version)
        return _cache


def _read_facts(session: Session, version: str) -> Facts:
    spans = [session.execute(select(func.min(t.day), func.max(t.day))).one() for t in (Sale, StockDay)]
    known = [span for span in spans if span[0] is not None]
    if not known:
        raise DomainError("Нет истории продаж: считать не из чего.", code="no_history")
    start, last = calc.monday(min(s[0] for s in known)), max(s[1] for s in known)
    days = (last - start).days + 1
    length = days // 7 * 7  # неполная последняя неделя в историю не идёт
    products = session.execute(select(Product.id, Product.category).order_by(Product.id)).all()
    sales: dict[int, list[int]] = {p.id: [0] * days for p in products}
    stock: dict[int, list[int | None]] = {p.id: [None] * days for p in products}
    for table, target in ((Sale, sales), (StockDay, stock)):
        for product_id, day, qty in session.execute(select(table.product_id, table.day, table.qty)):
            target[product_id][(day - start).days] = qty
    now = {}
    for p in products:
        now[p.id] = _stock_now(sales[p.id], stock[p.id])
        # До первой продажи или прихода товара ещё не существовало: это не «ноль спроса».
        born = next((i for i in range(days) if sales[p.id][i] or stock[p.id][i]), days)
        stock[p.id][:born] = [0] * born
    series = [calc.Series(_season_group(p.id, p.category), start, sales[p.id][:length], stock[p.id][:length]) for p in products]
    top = sorted(series, key=lambda s: -sum(s.sales[-91:]))[:BACKTEST_PRODUCTS]
    return Facts(
        version, last, {p.id: i for i, p in enumerate(products)}, now, calc.fit(series), length // 7, calc.backtest(top)
    )  # fmt: skip


def _season_group(product_id: int, category: str) -> str:
    """Без категории у каждого товара свой сезон: общий смешал бы новогодние шары с кружками."""
    return f"товар {product_id}" if category == excel.NO_CATEGORY else category


def _stock_now(sales: list[int], stock: list[int | None]) -> int:
    """Последний записанный остаток минус то, что продали после него."""
    for back in range(len(stock) - 1, -1, -1):
        if stock[back] is not None:
            return max(stock[back] - sum(sales[back + 1 :]), 0)
    return 0


# ---------------------------------------------------------------- план


def get_plan(session: Session, only: int | None = None) -> dict[str, Any]:
    facts = load_facts(session)
    today = facts.last_day + timedelta(days=1)
    query = select(Product, Supplier).join(Supplier).order_by(Product.id)
    if only is not None:
        query = query.where(Product.id == only)
    rows = session.execute(query).all()
    if only is not None and not rows:
        raise not_found("Товар не найден.")

    edits: dict[int, dict[date, int]] = defaultdict(dict)
    for e in session.scalars(select(ForecastEdit).where(ForecastEdit.week_start >= calc.monday(today))):
        edits[e.product_id][e.week_start] = e.qty
    coming, drafted = _coming(session, facts.last_day)

    items = [
        _item(facts, today, product, supplier, edits[product.id], coming[product.id], drafted.get(product.id, 0))
        for product, supplier in rows
        if product.id in facts.row_of
    ]
    if only is not None:
        return {"item": items[0]}
    items.sort(key=lambda i: (URGENCY[i["status"]], i["stock"] > 0, -i["lost_money"], i["order_in"] if i["order_in"] is not None else 999, i["cover_days"]))
    starts = [calc.monday(today) + timedelta(days=7 * i) for i in range(calc.WEEKS_SHOWN)]
    return {
        "source": source(session), "invented": is_invented(session), "today": today, "last_day": facts.last_day, "history_total": facts.weeks, "quality": facts.quality, "overstock_days": calc.OVERSTOCK_DAYS,
        "history_weeks": [starts[0] - timedelta(days=7 * i) for i in range(min(HISTORY_WEEKS, facts.weeks), 0, -1)],
        "weeks": starts, "items": items,
    }  # fmt: skip


@dataclass(frozen=True)
class Coming:
    qty: int
    expected_on: date
    purchase_id: int | None = None  # из файла
    order_id: int | None = None  # свой заказ
    arrived: bool = False  # приняли, но в загруженных остатках его ещё нет


def _coming(session: Session, last_day: date) -> tuple[dict[int, list[Coming]], dict[int, int]]:
    """Что едет по каждому товару и что лежит в черновиках.

    Принятый заказ считаем приехавшим сверх остатка, пока не загрузят остатки за день приёмки или позже.
    """
    found: dict[int, list[Coming]] = defaultdict(list)
    drafted: dict[int, int] = {}
    for p in session.scalars(select(Purchase).where(Purchase.received_on.is_(None))):
        found[p.product_id].append(Coming(p.qty, p.expected_on, purchase_id=p.id))
    query = (
        select(SupplierOrder.id, SupplierOrder.status, SupplierOrder.expected_on, SupplierOrder.received_on, OrderLine)
        .join(OrderLine)
        .where((SupplierOrder.status != RECEIVED) | (SupplierOrder.received_on > last_day))
    )
    for order_id, status, expected_on, received_on, line in session.execute(query):
        if status == DRAFT:
            drafted[line.product_id] = line.qty
        elif status == SENT:
            found[line.product_id].append(Coming(line.qty, expected_on, order_id=order_id))
        elif line.received_qty:
            found[line.product_id].append(Coming(line.received_qty, received_on, order_id=order_id, arrived=True))
    for rows in found.values():
        rows.sort(key=lambda c: c.expected_on)
    return found, drafted


def _item(
    facts: Facts, today: date, p: Product, supplier: Supplier, edits: dict[date, int], coming: list[Coming], drafted: int
) -> dict[str, Any]:
    row = facts.row_of[p.id]
    plan = calc.make_plan(
        today, facts.stock[p.id], lambda week: facts.model.forecast(row, _season_group(p.id, p.category), week), edits, facts.model.weekday,
        [(c.expected_on, c.qty) for c in coming],
        calc.Terms(supplier.lead_days, p.cover_days, p.safety_days, p.moq, p.pack),
    )  # fmt: skip
    order = plan.order
    past = facts.model.weeks[row][-HISTORY_WEEKS:]
    # Ни одной недели с известным спросом и ни одной правки: ноль здесь значит «не знаем», а не «не купят».
    unknown = not edits and all(w.demand is None for w in facts.model.weeks[row])
    return {
        "id": p.id, "sku": p.sku, "name": p.name, "category": p.category,
        "supplier": supplier.name, "supplier_id": supplier.id, "drafted": drafted, "lead_days": supplier.lead_days,
        "cost": float(p.cost), "price": float(p.price),
        "moq": p.moq, "pack": p.pack, "cover_days_wanted": p.cover_days, "safety_days": p.safety_days,
        "stock": facts.stock[p.id],
        "coming": [
            {
                "purchase_id": c.purchase_id, "order_id": c.order_id, "qty": c.qty, "expected_on": c.expected_on,
                "arrived": c.arrived, "late": not c.arrived and c.expected_on < today,
            }
            for c in coming
        ],
        "status": "unknown" if unknown else plan.status, "cover_days": plan.cover_days, "out_on": plan.out_on,
        "order_in": order.order_day if order else None,
        "order": order and {
            "on": today + timedelta(days=order.order_day), "arrives_on": today + timedelta(days=order.arrive_day),
            "qty": order.qty, "need": round(order.need), "money": round(order.qty * float(p.cost)),
        },
        "lost_before": round(plan.lost_before), "lost_money": round(plan.lost_before) * float(p.price),
        "risk": round(plan.risk), "risk_profit": round(plan.risk * max(float(p.price - p.cost), 0)),
        "excess": 0 if unknown else round(plan.excess), "excess_money": 0 if unknown else round(plan.excess * float(p.cost)),
        "history": {
            "sold": [w.sold for w in past],
            "demand": [None if w.demand is None else round(w.demand, 1) for w in past],
            "days_out": [w.days_out for w in past],
            "left": [w.left for w in past],
        },
        "auto": [round(v, 1) for v in plan.auto],
        "edits": [edits.get(w) for w in plan.weeks],
        "arrivals": [round(v) for v in plan.arrivals],
        "left": [round(v) for v in plan.left],
        "left_ordered": [round(v) for v in plan.left_ordered],
        "lost": [round(v, 1) for v in plan.lost],
    }  # fmt: skip


# ---------------------------------------------------------------- решения человека


def _require_product(session: Session, product_id: int, *, lock: bool = False) -> Product:
    product = session.get(Product, product_id, with_for_update=lock)
    if product is None:
        raise not_found("Товар не найден.")
    return product


def edit_forecast(session: Session, product_id: int, changes: dict[date, int | None]) -> dict[str, Any]:
    """Число: поставить свой прогноз. None: вернуть расчётный."""
    _require_product(session, product_id, lock=True)
    first = calc.monday(load_facts(session).last_day + timedelta(days=1))
    last = first + timedelta(days=7 * (calc.WEEKS_SHOWN - 1))
    for week, qty in changes.items():
        if week.weekday() != 0 or not first <= week <= last:
            raise DomainError("Править можно только показанные недели.", status=422, code="bad_week")
        if qty is None:
            session.execute(delete(ForecastEdit).filter_by(product_id=product_id, week_start=week))
            continue
        query = pg_insert(ForecastEdit).values(product_id=product_id, week_start=week, qty=qty)
        session.execute(query.on_conflict_do_update(index_elements=["product_id", "week_start"], set_={"qty": qty, "updated_at": func.now()}))
    return get_plan(session, product_id)


def change_terms(session: Session, product_id: int, changes: dict[str, int]) -> dict[str, Any]:
    product = _require_product(session, product_id, lock=True)
    for name, value in changes.items():
        setattr(product, name, value)
    session.flush()
    return get_plan(session, product_id)


def mark_received(session: Session, purchase_id: int) -> dict[str, Any]:
    """Поставка из файла приехала и уже вошла в загруженный остаток: больше её не ждём."""
    purchase = session.get(Purchase, purchase_id, with_for_update=True)
    if purchase is None:
        raise not_found("Поставка не найдена.")
    if purchase.received_on is None:
        purchase.received_on = max(load_facts(session).last_day, purchase.ordered_on)
        session.flush()
    return get_plan(session, purchase.product_id)


# ---------------------------------------------------------------- загрузка из Excel


@dataclass(frozen=True)
class Import:
    book: excel.Book
    fresh: bool  # примерные данные заменяются целиком, свои дополняются
    known: dict[str, int]
    leads: dict[str, int]
    summary: dict[str, Any]


def _span(days: list[date]) -> dict[str, date] | None:
    return {"from": min(days), "to": max(days)} if days else None


def check_import(session: Session, book: excel.Book, replace: bool = False) -> Import:
    """Сверяет файл или журнал CheckStock с базой. Ничего не пишет."""
    journal = book.outflow is not None  # журнал полный: день без продаж в нём действительно день без продаж
    invented = is_invented(session)
    fresh = invented or replace
    known = {} if fresh else dict(session.execute(select(Product.sku, Product.id)).all())
    excel.split_unknown(book, known.keys() | book.products.keys())
    if fresh:
        for name in ("Товары", "Продажи", "Остатки"):
            if name not in book.sheets and not any(e.startswith(f"{name}: не найден") for e in book.errors):
                book.error(f"Нет листа «{name}».")
    leads = excel.supplier_terms(book.products.values(), book.warnings)

    sold, counted = [d for _, d in book.sales], [d for _, d in book.stock]
    limit = date.today() + timedelta(days=1)
    for name, days in (("Продажи", sold), ("Остатки", counted)):
        if days and max(days) > limit:
            book.error(f"{name}: есть дата из будущего, {max(days):%d.%m.%Y}.")
        elif name in book.sheets and not days and not journal:
            (book.error if fresh else book.warnings.append)(f"{name}: нет ни одной строки с данными.")
    old = [(None, None)] * 2 if fresh else [session.execute(select(func.min(t.day), func.max(t.day))).one() for t in (Sale, StockDay)]
    sale_days = [d for d in (min(sold, default=None), max(sold, default=None), *old[0]) if d]
    stock_days = [d for d in (max(counted, default=None), old[1][1]) if d]
    first_sale, last_sale = min(sale_days, default=None), max(sale_days, default=None)
    last_stock = max(stock_days, default=None)
    if journal:
        span = (max(sold) - min(sold)).days + 1 if sold else 0
        if not book.products:
            book.error("В CheckStock нет ни одного товара.")
        elif span < MIN_HISTORY_DAYS and not (old[0][0] and (last_sale - old[0][0]).days >= MIN_HISTORY_DAYS):
            book.warnings.append(
                f"Продажи есть только за {span} дн., для прогноза нужно хотя бы 28. "
                "Товары и остатки загрузятся, а прогноз пока придётся вписать руками."
            )
        elif (last_sale - first_sale).days < 370:
            book.warnings.append("Продаж меньше года: сезон программа ещё не увидит, прогноз будет ровным.")
        if fresh:
            book.warnings.append(
                "CheckStock не хранит категории, цены, поставщиков и сроки. Срок поставки у новых товаров пока 14 дней. "
                "Заполните лист «Товары» в шаблоне Excel и загрузите его следом."
            )
    elif first_sale and last_sale and not book.error_count:
        if (last_sale - first_sale).days + 1 < MIN_HISTORY_DAYS:
            book.error("Продажи: нужно хотя бы 4 недели, иначе прогнозировать не из чего.")
        elif (last_sale - first_sale).days < 370:
            book.warnings.append("Продаж меньше года: сезон программа ещё не увидит, прогноз будет ровным.")
        if last_stock and (last_stock - last_sale).days > 3:
            book.error(
                f"Продажи заканчиваются {last_sale:%d.%m.%Y}, а остатки {last_stock:%d.%m.%Y}. "
                "Выгрузите продажи по тот же день, иначе эти дни сойдут за дни без спроса."
            )
        elif last_stock and last_stock < last_sale:
            book.warnings.append(f"Последние остатки за {last_stock:%d.%m.%Y}: то, что продано позже, вычтем из них сами.")
    if fresh and not journal and not book.error_count:
        bare = book.products.keys() - {sku for sku, _ in book.stock}
        if bare:
            book.warnings.append(f"Нет остатка у {len(bare)} товаров ({', '.join(sorted(bare)[:5])}{'…' if len(bare) > 5 else ''}): считаем, что на складе 0.")
        free = sum(not p.get("cost") or not p.get("price") for p in book.products.values())
        if free:
            book.warnings.append(f"Нет себестоимости или цены у товаров: {free}. Прогноз посчитается, а суммы в рублях будут неполными.")
        days = (max(sold) - min(sold)).days + 1
        if len(book.stock) < 0.5 * days * len(book.products):
            book.warnings.append(
                "Остатки есть не за все дни. Где остатка нет, считаем, что товар был. "
                "Если он на самом деле кончался, прогноз будет занижен."
            )
    mine = 0
    if not fresh and book.coming:
        mine = session.scalar(select(func.count()).select_from(SupplierOrder).where(SupplierOrder.status == SENT))
    if mine:
        book.warnings.append(f"Ваших заказов в пути: {mine}. Они останутся во вкладке «Закупка», не повторяйте их в листе «Едет».")
    summary = {
        "ok": book.error_count == 0, "fresh": fresh, "invented": invented, "outflow": book.outflow,
        "products": len(book.products), "new_products": len(book.products.keys() - known.keys()),
        "sales": len(book.sales), "sales_span": _span(sold), "stock": len(book.stock), "stock_span": _span(counted),
        "coming": len(book.coming), "errors": book.errors, "error_count": book.error_count, "warnings": book.warnings,
    }  # fmt: skip
    return Import(book, fresh, known, leads, summary)


def apply_import(session: Session, book: excel.Book, file_name: str, replace: bool = False) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": INIT_LOCK})
    task = check_import(session, book, replace)
    if book.error_count:
        raise DomainError("В файле есть ошибки, ничего не загружено.", status=422, code="bad_file", report=task.summary)
    if task.fresh:
        clear(session)
    ids = _save_products(session, task)
    if book.sales:
        # Дни из файла заменяются целиком: исчезнувшая строка означает, что продажи в этот день не было.
        days = [d for _, d in book.sales]
        products = {ids[sku] for sku, _ in book.sales}
        session.execute(delete(Sale).where(Sale.product_id.in_(products), Sale.day.between(min(days), max(days))))
    _bulk(session, "sales", ids, book.sales)
    _bulk(session, "stock_days", ids, book.stock)
    if "Едет" in book.sheets:
        session.execute(delete(Purchase).where(Purchase.received_on.is_(None)))
        today = max(session.scalar(select(func.max(t.day))) or date.min for t in (Sale, StockDay)) + timedelta(days=1)
        session.add_all(
            Purchase(product_id=ids[c["sku"]], qty=c["qty"], ordered_on=min(today, c["day"]), expected_on=c["day"]) for c in book.coming
        )
    save_setting(session, "source", file_name[-150:])
    touch_facts(session)


def _save_products(session: Session, task: Import) -> dict[str, int]:
    suppliers = {s.name: s for s in session.scalars(select(Supplier))}

    def supplier(name: str) -> Supplier:
        if name not in suppliers:
            suppliers[name] = Supplier(name=name, lead_days=14)
            session.add(suppliers[name])
        return suppliers[name]

    for name, lead in task.leads.items():
        supplier(name).lead_days = lead
    for p in task.book.products.values():
        if "supplier" in p or p["sku"] not in task.known:
            supplier(p.get("supplier", excel.NO_SUPPLIER))
    session.flush()
    existing = {p.sku: p for p in session.scalars(select(Product))}
    for sku, values in task.book.products.items():
        fields = {k: v for k, v in values.items() if k not in ("supplier", "lead_days")}
        if "supplier" in values:
            fields["supplier_id"] = suppliers[values["supplier"]].id
        if product := existing.get(sku):
            for key, value in fields.items():  # пустая клетка не стирает то, что уже есть
                setattr(product, key, value)
        else:
            fields.setdefault("supplier_id", suppliers[excel.NO_SUPPLIER].id if "supplier" not in values else None)
            session.add(Product(**({"category": excel.NO_CATEGORY, "cost": 0, "price": 0} | fields)))
    session.flush()
    return dict(session.execute(select(Product.sku, Product.id)).all())


def _bulk(session: Session, table: str, ids: dict[str, int], rows: dict[tuple[str, date], int]) -> None:
    """COPY во временную таблицу и одно слияние: сотни тысяч строк за секунды."""
    if not rows:
        return
    cursor = session.connection().connection.cursor()
    cursor.execute(f"CREATE TEMP TABLE load_{table} (product_id int, day date, qty int) ON COMMIT DROP")
    with cursor.copy(f"COPY load_{table} FROM STDIN") as copy:
        for (sku, day), qty in rows.items():
            copy.write_row((ids[sku], day, qty))
    cursor.execute(
        f"INSERT INTO {table} (product_id, day, qty) SELECT product_id, day, qty FROM load_{table} "
        "ON CONFLICT (product_id, day) DO UPDATE SET qty = EXCLUDED.qty"
    )


def checkstock_book(session: Session, with_fbo: bool, example: bool) -> excel.Book:
    if not example:
        return checkstock.read(with_fbo)
    if not is_invented(session):
        raise DomainError("Пример нельзя смешивать с вашими данными.", code="own_data")
    return checkstock.example(session.get_bind().url.render_as_string(hide_password=False), with_fbo, last_sunday(date.today()))
