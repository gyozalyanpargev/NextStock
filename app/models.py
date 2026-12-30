"""Таблицы. Здесь только факты и решения человека. Прогноз и заказ не хранятся, они считаются из фактов."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, func, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Supplier(Base):
    __tablename__ = "suppliers"
    __table_args__ = (CheckConstraint("lead_days BETWEEN 1 AND 180", name="lead_days_range"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    lead_days: Mapped[int]  # от заказа до прихода на склад


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("cost >= 0 AND price >= 0", name="money_not_negative"),
        CheckConstraint("moq >= 1 AND pack >= 1", name="batch_positive"),
        CheckConstraint("cover_days BETWEEN 7 AND 180", name="cover_range"),
        CheckConstraint("safety_days BETWEEN 0 AND 60", name="safety_range"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(160))
    category: Mapped[str] = mapped_column(String(60), index=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    cost: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    moq: Mapped[int] = mapped_column(default=1)  # меньше поставщик не продаст
    pack: Mapped[int] = mapped_column(default=1)  # штук в коробке
    cover_days: Mapped[int] = mapped_column(default=42)  # на сколько дней хватает одного заказа
    safety_days: Mapped[int] = mapped_column(default=14)  # страховой запас


class Sale(Base):
    __tablename__ = "sales"
    __table_args__ = (CheckConstraint("qty >= 0", name="qty_not_negative"),)

    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    qty: Mapped[int]


class StockDay(Base):
    """Остаток на конец дня. Без него ноль продаж не отличить от отсутствия товара."""

    __tablename__ = "stock_days"
    __table_args__ = (CheckConstraint("qty >= 0", name="qty_not_negative"),)

    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    qty: Mapped[int]


class Purchase(Base):
    """Поставка, о которой узнали из файла. received_on пусто: товар ещё едет. Свои заказы живут в orders."""

    __tablename__ = "purchases"
    __table_args__ = (
        CheckConstraint("qty > 0", name="qty_positive"),
        CheckConstraint("expected_on >= ordered_on", name="dates_order"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    qty: Mapped[int]
    ordered_on: Mapped[date]
    expected_on: Mapped[date]
    received_on: Mapped[date | None]


DRAFT, SENT, RECEIVED = "draft", "sent", "received"


class SupplierOrder(Base):
    """Заказ поставщику: черновик, отправлен, приехал."""

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(
            "(status = 'draft' AND sent_on IS NULL AND expected_on IS NULL AND received_on IS NULL)"
            " OR (status = 'sent' AND sent_on IS NOT NULL AND expected_on >= sent_on AND received_on IS NULL)"
            " OR (status = 'received' AND sent_on IS NOT NULL AND expected_on >= sent_on AND received_on >= sent_on)",
            name="order_lifecycle",
        ),
        # Два щелчка подряд не создадут поставщику два черновика.
        Index("one_draft_per_supplier", "supplier_id", unique=True, postgresql_where=text("status = 'draft'")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)  # он же номер заказа
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    status: Mapped[str] = mapped_column(String(10), default=DRAFT, index=True)
    promised_days: Mapped[int | None]  # какой срок обещал поставщик, когда заказ отправили
    sent_on: Mapped[date | None]
    expected_on: Mapped[date | None]
    received_on: Mapped[date | None]
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))  # довоз по заказу parent
    lines: Mapped[list[OrderLine]] = relationship(cascade="all, delete-orphan", order_by="OrderLine.product_id")


class OrderLine(Base):
    __tablename__ = "order_lines"
    __table_args__ = (
        CheckConstraint("qty > 0", name="qty_positive"),
        CheckConstraint("received_qty >= 0", name="received_not_negative"),
        CheckConstraint("cost >= 0", name="cost_not_negative"),
    )

    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True, index=True)
    qty: Mapped[int]
    received_qty: Mapped[int | None]  # сколько приехало на самом деле
    cost: Mapped[Decimal] = mapped_column(Numeric(12, 2))  # цена на день заказа: новая цена старый заказ не меняет


class ForecastEdit(Base):
    """Ручная правка прогноза. Расчёт она не затирает: удалили правку, и он вернулся."""

    __tablename__ = "forecast_edits"
    __table_args__ = (
        CheckConstraint("qty >= 0", name="qty_not_negative"),
        CheckConstraint("EXTRACT(isodow FROM week_start) = 1", name="week_starts_on_monday"),
    )

    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), primary_key=True)
    week_start: Mapped[date] = mapped_column(Date, primary_key=True)
    qty: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(String(200))
