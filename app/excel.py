"""Чтение Excel. Здесь только файл: что в нём написано и где ошибки. Базы этот модуль не знает."""

from __future__ import annotations

import io
import re
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.datetime import from_excel

from app import demo
from app.errors import DomainError

MAX_FILE = 40 * 1024 * 1024
MAX_UNPACKED = 800 * 1024 * 1024
MAX_QTY = 1_000_000
MAX_ERRORS = 100  # столько показываем, остальные только считаем
FIRST_DAY = date(2000, 1, 1)
NO_SUPPLIER = "Без поставщика"
NO_CATEGORY = "Без категории"


@dataclass(frozen=True)
class Column:
    key: str
    title: str
    names: tuple[str, ...]  # другие названия, которые тоже понимаем
    read: Callable[[Any], Any]
    required: bool = False


class BadCell(ValueError):
    """Текст ошибки показывается пользователю."""


# ---------------------------------------------------------------- значения клеток


def _text(limit: int) -> Callable[[Any], str]:
    def read(value: Any) -> str:
        if isinstance(value, float) and value.is_integer():
            value = int(value)  # артикул 1024, набранный числом
        text = " ".join(str(value).split())
        if len(text) > limit:
            raise BadCell(f"длиннее {limit} символов")
        return text

    return read


def _number(value: Any) -> float:
    if isinstance(value, bool) or isinstance(value, (datetime, date)):
        raise BadCell(f"«{value}» не число")
    if isinstance(value, (int, float)):
        return float(value)
    text = re.sub(r"\s|₽|руб\.?|шт\.?", "", str(value)).replace(",", ".")
    if not re.fullmatch(r"[-+]?\d+(\.\d+)?", text):
        raise BadCell(f"«{value}» не число")
    return float(text)


def _whole(low: int, high: int) -> Callable[[Any], int]:
    def read(value: Any) -> int:
        number = _number(value)
        if not number.is_integer():
            raise BadCell(f"«{value}» не целое число")
        if not low <= number <= high:
            raise BadCell(f"{int(number)}: допустимо от {low} до {high}")
        return int(number)

    return read


def _money(value: Any) -> float:
    number = _number(value)
    if not 0 <= number < 1e9:
        raise BadCell(f"«{value}»: сумма должна быть от 0")
    return round(number, 2)


def _day(value: Any) -> date:
    if isinstance(value, datetime):
        day = value.date()
    elif isinstance(value, date):
        day = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool) and 36526 <= value < 73051:
        day = from_excel(value).date()  # дата без формата: число дней с 1900 года
    else:
        text = str(value).strip()
        for pattern in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M"):
            try:
                day = datetime.strptime(text, pattern).date()
                break
            except ValueError:
                continue
        else:
            raise BadCell(f"«{value}» не дата, нужно как 27.12.2026")
    if day < FIRST_DAY:
        raise BadCell(f"дата {day:%d.%m.%Y} слишком старая")
    return day


SKU = Column("sku", "Артикул", ("sku", "код", "артикул продавца", "артикул товара"), _text(40), True)
DAY = Column("day", "Дата", ("день", "дата продажи", "дата остатка"), _day, True)
PRODUCTS = (
    SKU,
    Column("name", "Название", ("товар", "наименование", "имя"), _text(160), True),
    Column("category", "Категория", ("группа", "предмет"), _text(60)),
    Column("supplier", "Поставщик", (), _text(80)),
    Column("lead_days", "Срок поставки, дней", ("срок поставки", "срок поставки, дн.", "срок"), _whole(1, 180)),
    Column("cost", "Себестоимость", ("закупочная цена", "закупка"), _money),
    Column("price", "Цена", ("цена продажи", "розничная цена"), _money),
    Column("moq", "Мин. партия", ("минимальная партия", "moq", "партия"), _whole(1, MAX_QTY)),
    Column("pack", "В коробке", ("коробка", "штук в коробке", "кратность"), _whole(1, MAX_QTY)),
    Column("cover_days", "Заказывать на, дней", ("заказывать на",), _whole(7, 180)),
    Column("safety_days", "Страховой запас, дней", ("страховой запас",), _whole(0, 60)),
)
SALES = (DAY, SKU, Column("qty", "Количество", ("продано", "штук", "кол-во", "шт", "продажи"), _whole(-MAX_QTY, MAX_QTY), True))
STOCK = (DAY, SKU, Column("qty", "Количество", ("остаток", "штук", "кол-во", "шт"), _whole(-MAX_QTY, MAX_QTY), True))
COMING = (
    SKU,
    Column("qty", "Количество", ("штук", "кол-во", "шт"), _whole(1, MAX_QTY), True),
    Column("day", "Когда придёт", ("дата прихода", "дата", "ожидаем", "приход"), _day, True),
)
SHEETS = {"Товары": PRODUCTS, "Продажи": SALES, "Остатки": STOCK, "Едет": COMING}
SHEET_NAMES = {"товар": "Товары", "продажа": "Продажи", "остаток": "Остатки", "в пути": "Едет", "закупки": "Едет"}


# ---------------------------------------------------------------- книга целиком


@dataclass
class Book:
    products: dict[str, dict[str, Any]] = field(default_factory=dict)  # только заполненные клетки
    sales: dict[tuple[str, date], int] = field(default_factory=dict)
    stock: dict[tuple[str, date], int] = field(default_factory=dict)
    coming: list[dict[str, Any]] = field(default_factory=list)
    sheets: set[str] = field(default_factory=set)
    where: dict[str, dict[str, tuple[int, int]]] = field(default_factory=dict)  # лист -> артикул -> (первая строка, сколько строк)
    errors: list[str] = field(default_factory=list)
    error_count: int = 0
    warnings: list[str] = field(default_factory=list)
    outflow: dict[str, int] | None = None  # только из CheckStock: сколько ушло по FBS и по FBO

    def error(self, text: str) -> None:
        self.error_count += 1
        if len(self.errors) < MAX_ERRORS:
            self.errors.append(text)


def _clean(value: Any) -> str:
    return " ".join(str(value or "").replace("\n", " ").split()).lower().replace("ё", "е")


def read_book(data: bytes) -> Book:
    if len(data) > MAX_FILE:
        raise DomainError("Файл больше 40 МБ. Разделите его по годам.", status=413, code="file_too_big")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(f.file_size for f in archive.infolist()) > MAX_UNPACKED:
                raise DomainError("Файл слишком большой.", status=413, code="file_too_big")
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except DomainError:
        raise
    except Exception as exc:  # openpyxl бросает разные ошибки на разные повреждения
        raise DomainError(
            "Это не файл .xlsx. Старый .xls или .csv откройте в Excel и сохраните как «Книга Excel (.xlsx)».",
            status=422, code="not_excel",
        ) from exc  # fmt: skip

    book = Book()
    try:
        for sheet in workbook.worksheets:
            title = _clean(sheet.title)
            name = next((n for n in SHEETS if _clean(n) == title), SHEET_NAMES.get(title))
            if name and name not in book.sheets:
                sheet.reset_dimensions()  # некоторые программы пишут неверный размер листа
                _read_sheet(book, name, sheet.iter_rows(values_only=True))
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError("Файл повреждён, прочитать его не получилось.", status=422, code="broken_file") from exc
    finally:
        workbook.close()
    if not book.sheets and not book.error_count:
        raise DomainError(
            "В файле нет листов «Товары», «Продажи», «Остатки». Возьмите шаблон и вставьте данные в него.", status=422, code="no_sheets"
        )
    return book


def _find_header(rows: Iterator[tuple], columns: tuple[Column, ...]) -> tuple[int, dict[str, int]]:
    """Заголовок ищем в первых 10 строках: над таблицей часто пишут название отчёта."""
    best: tuple[int, dict[str, int]] = (0, {})
    for number, row in zip(range(1, 11), rows):
        cells = [_clean(c) for c in row]
        found = {}
        for column in columns:
            for name in (column.title, *column.names):
                if _clean(name) in cells:
                    found[column.key] = cells.index(_clean(name))
                    break
        if all(c.key in found for c in columns if c.required):
            return number, found
        if len(found) > len(best[1]):
            best = number, found
    return 0, best[1]


def _read_sheet(book: Book, name: str, rows: Iterable[tuple]) -> None:
    columns = SHEETS[name]
    rows = iter(rows)
    header, places = _find_header(rows, columns)
    if not header:
        missing = ", ".join(f"«{c.title}»" for c in columns if c.required and c.key not in places)
        book.error(f"{name}: не найден столбец {missing}.")
        return
    book.sheets.add(name)
    where: dict[str, list[int]] = {}
    totals: dict[tuple[str, date], int] = defaultdict(int)
    repeats = 0
    for number, row in enumerate(rows, start=header + 1):
        if all(c is None or c == "" for c in row):
            continue
        values: dict[str, Any] = {}
        good = True
        for column in columns:
            at = places.get(column.key)
            raw = row[at] if at is not None and at < len(row) else None
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                if column.required:
                    book.error(f"{name}, строка {number}: пусто в столбце «{column.title}».")
                    good = False
                continue
            try:
                values[column.key] = column.read(raw)
            except BadCell as exc:
                book.error(f"{name}, строка {number}, «{column.title}»: {exc}.")
                good = False
        if not good:
            continue
        sku = values["sku"]
        seen = where.setdefault(sku, [number, 0])
        seen[1] += 1
        if name == "Товары":
            if sku in book.products:
                book.error(f"{name}, строка {number}: артикул {sku} уже был в строке {seen[0]}.")
            book.products[sku] = values
        elif name == "Едет":
            book.coming.append(values)
        elif name == "Продажи":
            totals[sku, values["day"]] += values["qty"]  # несколько чеков за день складываются
        else:
            repeats += (sku, values["day"]) in totals
            totals[sku, values["day"]] += values["qty"]  # несколько складов складываются

    book.where[name] = {sku: (first, count) for sku, (first, count) in where.items()}
    if name in ("Продажи", "Остатки"):
        below = sum(q < 0 for q in totals.values())
        if below:
            book.warnings.append(f"{name}: в {below} случаях за день получилось меньше нуля, считаем как 0.")
        if repeats:
            book.warnings.append(f"Остатки: {repeats} повторов одного товара за один день сложены, как остатки разных складов.")
        result = {key: max(qty, 0) for key, qty in totals.items()}
        if name == "Продажи":
            book.sales = result
        else:
            book.stock = result


def split_unknown(book: Book, known: set[str]) -> None:
    """Строки с артикулами, которых нет ни в файле, ни в базе, пропускаем и говорим об этом."""
    for name in ("Продажи", "Остатки", "Едет"):
        lost = {sku: w for sku, w in book.where.get(name, {}).items() if sku not in known}
        if lost:
            shown = ", ".join(f"{sku} (строка {first})" for sku, (first, _) in list(lost.items())[:5])
            more = f" и ещё {len(lost) - 5}" if len(lost) > 5 else ""
            rows = sum(count for _, count in lost.values())
            book.warnings.append(f"{name}: нет в листе «Товары»: {shown}{more}. Пропустим строк: {rows}.")
    book.sales = {k: v for k, v in book.sales.items() if k[0] in known}
    book.stock = {k: v for k, v in book.stock.items() if k[0] in known}
    book.coming = [c for c in book.coming if c["sku"] in known]


# ---------------------------------------------------------------- шаблон и пример

HELP = (
    "Как заполнить",
    "",
    "1. «Товары»: одна строка на товар. Обязательны артикул и название, остальное лучше заполнить.",
    "2. «Продажи»: дата, артикул, сколько продано. Дни без продаж писать не нужно. Возврат пишите с минусом.",
    "3. «Остатки»: дата, артикул, сколько было на конец дня. Чем больше дней, тем точнее прогноз.",
    "    Когда товара не было, напишите 0: так программа отличит «не покупали» от «не было на складе».",
    "    Истории остатков нет? Напишите хотя бы остаток на последний день.",
    "4. «Едет»: что уже заказано у поставщика и когда придёт. Если ничего не едет, оставьте пустым.",
    "",
    "Продажи нужны хотя бы за 4 недели. Чтобы программа увидела сезон, нужен год и больше.",
    "Строки-примеры удалите. Названия листов и столбцов не меняйте.",
)


def _workbook(rows: dict[str, Iterable[tuple]]) -> bytes:
    workbook = Workbook(write_only=True)
    from openpyxl.cell import WriteOnlyCell

    for name, columns in SHEETS.items():
        sheet = workbook.create_sheet(name)
        sheet.freeze_panes = "A2"
        for index, column in enumerate(columns):
            sheet.column_dimensions[chr(65 + index)].width = 34 if column.key == "name" else max(len(column.title) + 3, 14)
        head = []
        for column in columns:
            cell = WriteOnlyCell(sheet, column.title)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="0B5D52" if column.required else "5F7F79")
            head.append(cell)
        sheet.append(head)
        dated = next((i for i, c in enumerate(columns) if c.key == "day"), None)
        for row in rows[name]:
            if dated is not None:
                cell = WriteOnlyCell(sheet, row[dated])
                cell.number_format = "DD.MM.YYYY"
                row = (*row[:dated], cell, *row[dated + 1 :])
            sheet.append(row)
    sheet = workbook.create_sheet("Как заполнить")
    sheet.column_dimensions["A"].width = 110
    for index, line in enumerate(HELP):
        cell = WriteOnlyCell(sheet, line)
        cell.alignment = Alignment(wrap_text=True)
        cell.font = Font(bold=index == 0, size=14 if index == 0 else 11)
        sheet.append([cell])
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


def template(today: date) -> bytes:
    day = lambda back: today - timedelta(days=back)  # noqa: E731
    return _workbook({
        "Товары": [
            ("ART-001", "Кружка белая 300 мл", "Посуда", "Мой поставщик", 14, 120, 390, 50, 10, 42, 14),
            ("ART-002", "Плед серый 150×200", "Текстиль", "Другой поставщик", 45, 600, 1490, 100, 20, 56, 21),
        ],
        "Продажи": [(day(2), "ART-001", 5), (day(2), "ART-002", 2), (day(1), "ART-001", 7)],
        "Остатки": [(day(2), "ART-001", 60), (day(2), "ART-002", 0), (day(1), "ART-001", 53), (day(1), "ART-002", 0)],
        "Едет": [("ART-002", 200, today + timedelta(days=10))],
    })  # fmt: skip


def example(last_day: date) -> bytes:
    """Полный файл на 36 товаров: можно сразу загрузить и посмотреть. Числа другие, чем во встроенных данных."""
    rows = demo.generate(last_day, seed=11)
    first = last_day - timedelta(days=len(rows[0].sales) - 1)
    days = [first + timedelta(days=i) for i in range(len(rows[0].sales))]
    return _workbook({
        "Товары": [
            (r.sku, r.name, r.category, r.supplier, demo.SUPPLIERS[r.supplier], float(r.cost), float(r.price), r.moq, r.pack, r.cover_days, r.safety_days)
            for r in rows
        ],
        "Продажи": ((day, r.sku, r.sales[i]) for i, day in enumerate(days) for r in rows if r.sales[i]),
        "Остатки": ((day, r.sku, r.stock[i]) for i, day in enumerate(days) for r in rows),
        "Едет": [(r.sku, qty, expected) for r in rows for _, expected, received, qty in r.purchases if received is None],
    })  # fmt: skip


def supplier_terms(products: Iterable[dict[str, Any]], warnings: list[str]) -> dict[str, int]:
    """Срок поставки общий на поставщика. Если в файле он разный, берём больший: так безопаснее."""
    found: dict[str, Counter] = defaultdict(Counter)
    for p in products:
        if "lead_days" in p:
            found[p.get("supplier", NO_SUPPLIER)][p["lead_days"]] += 1
    for name, terms in found.items():
        if len(terms) > 1:
            warnings.append(f"Поставщик «{name}»: сроки поставки разные ({', '.join(map(str, sorted(terms)))}), берём больший.")
    return {name: max(terms) for name, terms in found.items()}
