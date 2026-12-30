"""Закупка: что заказать, заказы поставщикам от черновика до приёмки, настоящие сроки поставщиков."""

from __future__ import annotations

import io
from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, selectinload

from app import calc, services
from app.errors import DomainError, not_found
from app.models import DRAFT, RECEIVED, SENT, OrderLine, Product, Purchase, Supplier, SupplierOrder

SHOWN_RECEIVED = 50
WORDS = {DRAFT: "черновик", SENT: "отправлен", RECEIVED: "приехал"}


def clock(session: Session) -> date:
    """Сегодня. На придуманных данных время стоит на их последнем дне, иначе даты спорили бы с планом."""
    plan_day = services.load_facts(session).last_day + timedelta(days=1)
    return plan_day if services.is_invented(session) else max(plan_day, date.today())


# ---------------------------------------------------------------- экран


def overview(session: Session, budget: float | None = None, ahead: bool = False) -> dict[str, Any]:
    """ahead: взять и то, что иначе пришлось бы заказывать в ближайшие две недели."""
    plan = services.get_plan(session)
    statuses = ("now", "soon") if ahead else ("now",)
    goods = [i for i in plan["items"] if i["status"] in statuses and i["order"] and not i["drafted"]]
    today = clock(session)
    # Черновики и отправленное сегодня уже заняли часть этих денег: второй раз их не тратим.
    spent = float(session.scalar(
        select(func.coalesce(func.sum(OrderLine.qty * OrderLine.cost), 0)).join(SupplierOrder)
        .where(SupplierOrder.parent_id.is_(None), (SupplierOrder.status == DRAFT) | (SupplierOrder.sent_on == today))
    ))  # fmt: skip
    if budget is not None:
        budget = max(budget - spent, 0)
    picked = set(
        calc.fit_budget(
            [calc.Candidate(i["id"], i["order"]["money"], i["risk_profit"], i["risk"], i["order_in"]) for i in goods], budget
        )
    )
    query = select(SupplierOrder).options(selectinload(SupplierOrder.lines))
    done = select(SupplierOrder.id).where(SupplierOrder.status == RECEIVED).order_by(SupplierOrder.received_on.desc(), SupplierOrder.id.desc())
    orders = session.scalars(
        query.where((SupplierOrder.status != RECEIVED) | SupplierOrder.id.in_(done.limit(SHOWN_RECEIVED)))
    ).all()
    products = {p.id: p for p in session.scalars(select(Product))}
    names = dict(session.execute(select(Supplier.id, Supplier.name)).all())
    rank = {DRAFT: 0, SENT: 1, RECEIVED: 2}
    orders = sorted(orders, key=lambda o: (rank[o.status], -o.received_on.toordinal() if o.received_on else (o.expected_on or today).toordinal(), o.id))
    return {
        "today": today,
        "spent": spent,
        "goods": [
            {
                "id": i["id"], "sku": i["sku"], "name": i["name"], "supplier_id": i["supplier_id"], "supplier": i["supplier"],
                "lead_days": i["lead_days"], "status": i["status"], "qty": i["order"]["qty"], "cost": i["cost"], "moq": i["moq"], "pack": i["pack"],
                "on": i["order"]["on"], "risk": i["risk"], "risk_profit": i["risk_profit"], "picked": i["id"] in picked,
            }
            for i in goods
        ],
        "orders": [_order(o, names[o.supplier_id], products, today) for o in orders],
        "suppliers": _suppliers(session),
    }  # fmt: skip


def _order(o: SupplierOrder, supplier: str, products: dict[int, Product], today: date) -> dict[str, Any]:
    lines = [
        {
            "product_id": line.product_id, "sku": products[line.product_id].sku, "name": products[line.product_id].name,
            "moq": products[line.product_id].moq, "pack": products[line.product_id].pack,
            "qty": line.qty, "received_qty": line.received_qty, "cost": float(line.cost),
        }
        for line in o.lines
    ]  # fmt: skip
    return {
        "id": o.id, "supplier_id": o.supplier_id, "supplier": supplier, "status": o.status, "parent_id": o.parent_id,
        "sent_on": o.sent_on, "expected_on": o.expected_on, "received_on": o.received_on,
        "late_days": max(((o.received_on or today) - o.expected_on).days, 0) if o.expected_on else 0,
        "money": round(sum(line["qty"] * line["cost"] for line in lines), 2), "lines": lines,
    }  # fmt: skip


def _suppliers(session: Session) -> list[dict[str, Any]]:
    """Обещанный срок рядом с настоящим. Считаются только поставки, где известны обе даты."""
    took: dict[int, list[int]] = defaultdict(list)
    late: dict[int, int] = defaultdict(int)
    rows = session.execute(
        select(SupplierOrder.supplier_id, SupplierOrder.sent_on, SupplierOrder.expected_on, SupplierOrder.received_on)
        .where(SupplierOrder.status == RECEIVED, SupplierOrder.parent_id.is_(None))
    ).all()  # fmt: skip
    if services.source(session) == services.DEMO:  # в файлах Excel даты заказа нет, срок по ним не узнать
        rows += session.execute(
            select(Product.supplier_id, Purchase.ordered_on, Purchase.expected_on, Purchase.received_on)
            .join(Product).where(Purchase.received_on.is_not(None))
        ).all()  # fmt: skip
    for supplier_id, sent, expected, received in rows:
        took[supplier_id].append((received - sent).days)
        late[supplier_id] += received > expected
    found = []
    for s in session.scalars(select(Supplier).order_by(Supplier.name)):
        days = took[s.id]
        found.append({
            "id": s.id, "name": s.name, "lead_days": s.lead_days, "deliveries": len(days), "late": late[s.id],
            "average": round(sum(days) / len(days), 1) if days else None, "advice": calc.real_lead(days),
        })  # fmt: skip
    return found


# ---------------------------------------------------------------- черновик


def _check_batch(p: Product, qty: int) -> None:
    if qty < p.moq or qty % p.pack:
        raise DomainError(f"{p.name}: поставщик продаёт от {p.moq} шт., коробками по {p.pack}.", status=422, code="bad_batch")


def add_to_drafts(session: Session, quantities: dict[int, int]) -> list[int]:
    """Раскладывает товары по черновикам их поставщиков. Количество ставится, а не прибавляется: повтор безопасен."""
    products = session.scalars(select(Product).where(Product.id.in_(quantities)).order_by(Product.supplier_id, Product.id)).all()
    if len(products) != len(quantities):
        raise not_found("Товар не найден. Обновите страницу.")
    drafts: dict[int, int] = {}
    for p in products:
        _check_batch(p, quantities[p.id])
        if p.supplier_id not in drafts:
            drafts[p.supplier_id] = _draft_of(session, p.supplier_id)
        values = {"qty": quantities[p.id], "cost": p.cost}
        line = pg_insert(OrderLine).values(order_id=drafts[p.supplier_id], product_id=p.id, **values)
        session.execute(line.on_conflict_do_update(index_elements=["order_id", "product_id"], set_=values))
    return sorted(drafts.values())


def _draft_of(session: Session, supplier_id: int) -> int:
    found = select(SupplierOrder.id).where(SupplierOrder.supplier_id == supplier_id, SupplierOrder.status == DRAFT).with_for_update()
    if order_id := session.scalar(found):  # сначала ищем: лишняя вставка съела бы номер заказа
        return order_id
    session.execute(pg_insert(SupplierOrder).values(supplier_id=supplier_id, status=DRAFT).on_conflict_do_nothing())
    return session.scalar(found)


def _get(session: Session, order_id: int, *statuses: str) -> SupplierOrder:
    order = session.get(SupplierOrder, order_id, with_for_update=True)
    if order is None:
        raise not_found("Заказ не найден. Возможно, его удалили в другой вкладке.")
    if statuses and order.status not in statuses:
        raise DomainError(f"Заказ №{order_id} уже {WORDS[order.status]}. Обновите страницу.", code="wrong_status")
    return order


def set_line(session: Session, order_id: int, product_id: int, qty: int) -> None:
    """Ноль убирает товар из черновика, вместе с последним товаром исчезает и сам черновик."""
    order = _get(session, order_id, DRAFT)
    line = next((x for x in order.lines if x.product_id == product_id), None)
    if line is None:
        raise not_found("Этого товара в заказе уже нет.")
    if qty:
        _check_batch(session.get_one(Product, product_id), qty)
        line.qty = qty
    elif len(order.lines) == 1:
        session.delete(order)
    else:
        order.lines.remove(line)


def delete_draft(session: Session, order_id: int) -> None:
    session.delete(_get(session, order_id, DRAFT))


# ---------------------------------------------------------------- дорога и приёмка


def send(session: Session, order_id: int, sent_on: date | None) -> None:
    order = _get(session, order_id, DRAFT)
    today = clock(session)
    sent_on = sent_on or today
    if not today - timedelta(days=365) <= sent_on <= today:
        raise DomainError("Дата отправки не может быть в будущем или больше года назад.", status=422, code="bad_date")
    order.promised_days = session.get_one(Supplier, order.supplier_id).lead_days
    order.status, order.sent_on = SENT, sent_on
    order.expected_on = sent_on + timedelta(days=order.promised_days)


def change_expected(session: Session, order_id: int, expected_on: date) -> None:
    order = _get(session, order_id, SENT)
    if not order.sent_on <= expected_on <= order.sent_on + timedelta(days=365):
        raise DomainError("Заказ не может приехать раньше отправки или позже чем через год.", status=422, code="bad_date")
    order.expected_on = expected_on


def back_to_draft(session: Session, order_id: int) -> None:
    order = _get(session, order_id, SENT)
    if order.parent_id:
        raise DomainError("Это довоз по принятому заказу, черновиком он быть не может.", code="is_rest")
    if session.scalar(select(SupplierOrder.id).where(SupplierOrder.supplier_id == order.supplier_id, SupplierOrder.status == DRAFT)):
        raise DomainError("У этого поставщика уже есть другой черновик. Сначала отправьте или удалите его.", code="draft_exists")
    order.status, order.sent_on, order.expected_on, order.promised_days = DRAFT, None, None, None


def receive(session: Session, order_id: int, received_on: date, quantities: dict[int, int], rest_on: date | None) -> None:
    """Приёмка. Недостающее либо довезут к rest_on отдельным заказом, либо больше не ждём."""
    order = _get(session, order_id, SENT)
    # На придуманных данных время стоит, поэтому приёмку там можно отметить и будущим числом.
    latest = order.sent_on + timedelta(days=365) if services.is_invented(session) else clock(session)
    if not order.sent_on <= received_on <= latest:
        raise DomainError("Дата приёмки: не раньше отправки и не позже сегодняшнего дня.", status=422, code="bad_date")
    if quantities.keys() != {line.product_id for line in order.lines}:
        raise DomainError("Состав заказа изменился. Обновите страницу.", code="lines_changed")
    if not any(quantities.values()):
        raise DomainError("Не приехало ничего. Тогда просто перенесите дату прихода.", status=422, code="nothing_received")
    missing = []
    for line in order.lines:
        line.received_qty = quantities[line.product_id]
        if line.received_qty < line.qty:
            missing.append(OrderLine(product_id=line.product_id, qty=line.qty - line.received_qty, cost=line.cost))
    order.status, order.received_on = RECEIVED, received_on
    if missing and rest_on:
        if rest_on < received_on:
            raise DomainError("Остаток не может приехать раньше первой части.", status=422, code="bad_date")
        session.add(SupplierOrder(
            supplier_id=order.supplier_id, status=SENT, sent_on=order.sent_on, expected_on=rest_on,
            promised_days=order.promised_days, parent_id=order.id, lines=missing,
        ))  # fmt: skip


def cancel_receive(session: Session, order_id: int) -> None:
    """Ошиблись при приёмке: заказ снова едет, довоз по нему исчезает."""
    order = _get(session, order_id, RECEIVED)
    rest = session.scalar(select(SupplierOrder).where(SupplierOrder.parent_id == order_id).with_for_update())
    if rest and rest.status == RECEIVED:
        raise DomainError(f"Сначала отмените приёмку довоза, заказ №{rest.id}.", code="rest_received")
    if rest:
        session.delete(rest)
    for line in order.lines:
        line.received_qty = None
    order.status, order.received_on = SENT, None


def change_lead(session: Session, supplier_id: int, lead_days: int) -> None:
    supplier = session.get(Supplier, supplier_id, with_for_update=True)
    if supplier is None:
        raise not_found("Поставщик не найден.")
    supplier.lead_days = lead_days


# ---------------------------------------------------------------- файл для поставщика


def order_file(session: Session, order_id: int) -> tuple[bytes, str]:
    order = session.get(SupplierOrder, order_id)
    if order is None:
        raise not_found("Заказ не найден.")
    supplier = session.get_one(Supplier, order.supplier_id).name
    day = order.sent_on or clock(session)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = f"Заказ {order.id}"
    sheet.append([f"Заказ № {order.id} от {day:%d.%m.%Y}"])
    sheet.append([f"Поставщик: {supplier}"])
    if order.expected_on:
        sheet.append([f"Ждём: {order.expected_on:%d.%m.%Y}"])
    sheet.append([])
    sheet.append(["№", "Артикул", "Название", "Штук", "Коробок", "Цена, ₽", "Сумма, ₽"])
    head = sheet.max_row
    total_qty = total = 0
    for number, line in enumerate(order.lines, start=1):
        p = session.get_one(Product, line.product_id)
        cost = float(line.cost)
        sheet.append([number, None, None, line.qty, line.qty / p.pack, cost, round(line.qty * cost, 2)])
        for column, text in ((2, p.sku), (3, p.name)):  # название «=1+1» должно остаться текстом, а не стать формулой
            cell = sheet.cell(sheet.max_row, column, text)
            cell.data_type = "s"
        total_qty += line.qty
        total += line.qty * cost
    sheet.append([None, None, "Итого", total_qty, None, None, round(total, 2)])
    edge = Side(style="thin", color="C5CFCC")
    for row in sheet.iter_rows(min_row=head, max_row=sheet.max_row):
        for cell in row:
            cell.border = Border(top=edge, bottom=edge, left=edge, right=edge)
            if cell.column >= 6:
                cell.number_format = "#,##0.00"
            if cell.column == 3:
                cell.alignment = Alignment(wrap_text=True, vertical="top")
    for cell in sheet[head]:
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0B5D52")
    for cell in sheet[sheet.max_row]:
        cell.font = Font(bold=True)
    sheet["A1"].font = Font(bold=True, size=14)
    for letter, width in zip("ABCDEFG", (5, 16, 44, 10, 10, 13, 15)):
        sheet.column_dimensions[letter].width = width
    sheet.page_setup.orientation, sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = "landscape", 1, 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue(), f"Заказ {order.id} {supplier} {day:%d.%m.%Y}.xlsx"
