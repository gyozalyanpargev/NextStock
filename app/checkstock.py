"""Чтение журнала CheckStock. Его база открывается только на чтение, изменить в ней что-либо отсюда нельзя.

Продажа это заказ FBS в день, когда его сделали, если его не отменили.
Остаток на конец каждого дня восстанавливается сложением проводок журнала, поэтому он известен за всё время.
"""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import date, datetime, time, timedelta

import psycopg

from app import demo, excel
from app.config import normalize_url
from app.errors import DomainError

DEFAULT_URL = "postgresql://checkstock:checkstock@127.0.0.1:5432/checkstock"
SOURCE = "CheckStock"
EXAMPLE = "CheckStock, пример"
OURS = ("available", "in_transit_ff")  # товар в пути между своими складами всё ещё наш, резерв FBS уже продан


def _connect(url: str) -> psycopg.Connection:
    return psycopg.connect(normalize_url(url).replace("postgresql+psycopg://", "postgresql://"), connect_timeout=4)


def read(with_fbo: bool) -> excel.Book:
    try:
        connection = _connect(os.getenv("CHECKSTOCK_URL") or DEFAULT_URL)
    except psycopg.OperationalError as exc:
        raise DomainError(
            "База CheckStock не найдена. Она должна быть на этом же компьютере: запустите CheckStock один раз и повторите.",
            status=503, code="checkstock_unavailable",
        ) from exc  # fmt: skip
    with connection:
        connection.read_only = True
        connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        try:
            return journal(connection, with_fbo, date.today())
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn, psycopg.errors.InsufficientPrivilege) as exc:
            raise DomainError(
                "База CheckStock найдена, но её таблицы не подходят. Обновите CheckStock и запустите его один раз.",
                code="checkstock_schema",
            ) from exc


def journal(connection: psycopg.Connection, with_fbo: bool, last_day: date) -> excel.Book:
    book = excel.Book(sheets={"Товары", "Продажи", "Остатки"})
    sku = {}
    for product_id, code, name in connection.execute("SELECT id, sku, name FROM products ORDER BY id"):
        sku[product_id] = code
        book.products[code] = {"sku": code, "name": name}

    sales: dict[tuple[str, date], int] = defaultdict(int)
    out = {"fbs": 0, "fbo": 0}
    for product_id, kind, at, qty in connection.execute(
        "SELECT product_id, kind, created_at, qty FROM documents WHERE kind = 'fbo' OR kind = 'fbs' AND status <> 'cancelled'"
    ):
        out[kind] += qty
        if kind == "fbs" or with_fbo:
            sales[sku[product_id], _local_day(at)] += int(qty)
    book.sales = dict(sales)
    book.outflow = out

    moves: dict[str, dict[date, int]] = defaultdict(lambda: defaultdict(int))
    for product_id, at, delta in connection.execute(
        "SELECT l.product_id, o.created_at, l.delta FROM ledger_entries l JOIN operations o ON o.id = l.operation_id"
        " WHERE l.bucket = ANY(%s)", (list(OURS),),
    ):  # fmt: skip
        moves[sku[product_id]][_local_day(at)] += int(delta)
    for code in book.products:
        days, left = moves.get(code, {}), 0
        day = min(days, default=last_day)
        while day <= last_day:
            left += days.get(day, 0)
            book.stock[code, day] = max(left, 0)
            day += timedelta(days=1)
    return book


def _local_day(at: datetime) -> date:
    """День по часам этого компьютера: заказ в 01:00 ночи это уже новый день, а не прошлый по Гринвичу."""
    return at.astimezone().date()


# ---------------------------------------------------------------- пример журнала за два года


def example(own_url: str, with_fbo: bool, last_day: date) -> excel.Book:
    """Тот же журнал, но придуманный. Живёт во временных таблицах и читается тем же кодом, что и настоящий."""
    with _connect(own_url) as connection:
        fill_example(connection, last_day)
        book = journal(connection, with_fbo, last_day)
        connection.rollback()
    return book


def fill_example(connection: psycopg.Connection, last_day: date) -> None:
    connection.execute(
        "CREATE TEMP TABLE products (id int, sku text, name text);"
        "CREATE TEMP TABLE documents (id int, kind text, status text, product_id int, qty bigint, created_at timestamptz);"
        "CREATE TEMP TABLE operations (id int, created_at timestamptz);"
        "CREATE TEMP TABLE ledger_entries (operation_id int, product_id int, bucket text, delta bigint);"
    )
    documents, operations, entries = [], [], []

    def post(at: datetime, product_id: int, *moves: tuple[str, int]) -> None:
        operations.append((len(operations) + 1, at))
        entries.extend((len(operations), product_id, bucket, delta) for bucket, delta in moves)

    rows = demo.generate(last_day, seed=21)
    with connection.cursor() as cursor:
        with cursor.copy("COPY products FROM STDIN") as copy:
            for product_id, r in enumerate(rows, start=1):
                copy.write_row((product_id, r.sku, r.name))
        for product_id, r in enumerate(rows, start=1):
            before = 0
            for i, (sold, left) in enumerate(zip(r.sales, r.stock)):
                day = last_day - timedelta(days=len(r.sales) - 1 - i)
                noon = datetime.combine(day, time(12)).astimezone()
                if arrived := left - before + sold:
                    post(noon - timedelta(hours=3), product_id, ("available", arrived))
                if sold:
                    fbo = product_id % 6 == 0 and day.weekday() == 2  # часть товаров по средам уходит на склад площадки
                    documents.append((len(documents) + 1, "fbo" if fbo else "fbs", "in_transit", product_id, sold, noon))
                    if fbo:
                        post(noon, product_id, ("available", -sold), ("in_transit_fbo", sold))
                    else:
                        post(noon, product_id, ("available", -sold), ("reserved_fbs", sold))
                        post(noon + timedelta(hours=5), product_id, ("reserved_fbs", -sold), ("in_transit_fbs", sold))
                before = left
        for table, data in (("documents", documents), ("operations", operations), ("ledger_entries", entries)):
            with cursor.copy(f"COPY {table} FROM STDIN") as copy:
                for row in data:
                    copy.write_row(row)
