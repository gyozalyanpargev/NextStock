from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Path, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import OperationalError

from app import checkstock, excel, purchasing, services
from app.config import STATIC_DIR
from app.database import run_in_transaction, run_snapshot
from app.errors import DomainError

MAX_QTY = 1_000_000
Id = Annotated[int, Path(ge=1, le=2**31 - 1)]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ForecastIn(Payload):
    weeks: dict[date, Annotated[int, Field(ge=0, le=MAX_QTY)] | None] = Field(min_length=1, max_length=60)


class TermsIn(Payload):
    cover_days: int | None = Field(None, ge=7, le=180)
    safety_days: int | None = Field(None, ge=0, le=60)


Qty = Annotated[int, Field(ge=1, le=MAX_QTY)]
Count = Annotated[int, Field(ge=0, le=MAX_QTY)]
Key = Annotated[int, Field(ge=1, le=2**31 - 1)]


class DraftIn(Payload):
    lines: dict[Key, Qty] = Field(min_length=1, max_length=5000)


class LineIn(Payload):
    qty: Count


class SendIn(Payload):
    sent_on: date | None = None


class ExpectedIn(Payload):
    expected_on: date


class ReceiveIn(Payload):
    received_on: date
    lines: dict[Key, Count] = Field(min_length=1, max_length=5000)
    rest_on: date | None = None


class LeadIn(Payload):
    lead_days: int = Field(ge=1, le=180)


@asynccontextmanager
async def lifespan(_: FastAPI):
    run_in_transaction(services.init_database)
    yield


app = FastAPI(title="NextStock", description="Когда закончится товар и сколько заказать", version="0.1.0", lifespan=lifespan)

CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def _is_foreign_origin(request: Request) -> bool:
    source = request.headers.get("origin") or request.headers.get("referer")
    if source is None:
        return False  # не браузер: curl, скрипт, тесты
    try:
        return urlsplit(source).netloc.lower() != request.headers.get("host", "").lower()
    except ValueError:
        return True


@app.middleware("http")
async def security_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    if request.method not in ("GET", "HEAD", "OPTIONS") and _is_foreign_origin(request):
        response: Response = JSONResponse(
            {"detail": "Запрос с чужого сайта отклонён.", "code": "foreign_origin"}, status_code=403
        )
    else:
        response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if not request.url.path.startswith(("/docs", "/redoc")):  # Swagger UI грузит скрипты с CDN
        response.headers["Content-Security-Policy"] = CSP
    # Браузер сверяет версию файлов при каждом открытии: после обновления не нужен Ctrl+F5.
    response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api") else "no-cache"
    return response


@app.exception_handler(DomainError)
def handle_domain_error(_: Request, exc: DomainError) -> JSONResponse:
    return JSONResponse(jsonable_encoder(exc.as_dict()), status_code=exc.status)


@app.exception_handler(OperationalError)
def handle_database_down(_: Request, __: OperationalError) -> JSONResponse:
    return JSONResponse(
        {"detail": "База данных недоступна или занята. Повторите попытку.", "code": "database_unavailable"}, status_code=503
    )


@app.exception_handler(RequestValidationError)
def handle_validation(_: Request, exc: RequestValidationError) -> JSONResponse:
    where = ".".join(str(p) for p in exc.errors()[0]["loc"][1:]) or "запрос"
    return JSONResponse({"detail": f"Неверное значение: {where}.", "code": "validation"}, status_code=422)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "app": "NextStock"}


@app.get("/api/plan")
def plan() -> dict[str, Any]:
    return run_snapshot(services.get_plan)


@app.put("/api/products/{product_id}/forecast")
def edit_forecast(product_id: Id, body: ForecastIn) -> dict[str, Any]:
    return run_in_transaction(lambda s: services.edit_forecast(s, product_id, body.weeks))


@app.patch("/api/products/{product_id}/terms")
def change_terms(product_id: Id, body: TermsIn) -> dict[str, Any]:
    changes = body.model_dump(exclude_none=True)
    return run_in_transaction(lambda s: services.change_terms(s, product_id, changes))


@app.post("/api/purchases/{purchase_id}/received")
def mark_received(purchase_id: Id) -> dict[str, Any]:
    return run_in_transaction(lambda s: services.mark_received(s, purchase_id))


# ---------------------------------------------------------------- закупка


@app.get("/api/purchasing")
def get_purchasing(budget: Annotated[float | None, Query(ge=0, le=1e12)] = None, ahead: bool = False) -> dict[str, Any]:
    return run_snapshot(lambda s: purchasing.overview(s, budget, ahead))


@app.post("/api/orders")
def add_to_drafts(body: DraftIn) -> dict[str, Any]:
    return {"orders": run_in_transaction(lambda s: purchasing.add_to_drafts(s, body.lines))}


@app.put("/api/orders/{order_id}/lines/{product_id}", status_code=204)
def set_line(order_id: Id, product_id: Id, body: LineIn) -> None:
    run_in_transaction(lambda s: purchasing.set_line(s, order_id, product_id, body.qty))


@app.delete("/api/orders/{order_id}", status_code=204)
def delete_draft(order_id: Id) -> None:
    run_in_transaction(lambda s: purchasing.delete_draft(s, order_id))


@app.post("/api/orders/{order_id}/send", status_code=204)
def send_order(order_id: Id, body: SendIn) -> None:
    run_in_transaction(lambda s: purchasing.send(s, order_id, body.sent_on))


@app.post("/api/orders/{order_id}/draft", status_code=204)
def back_to_draft(order_id: Id) -> None:
    run_in_transaction(lambda s: purchasing.back_to_draft(s, order_id))


@app.patch("/api/orders/{order_id}", status_code=204)
def change_expected(order_id: Id, body: ExpectedIn) -> None:
    run_in_transaction(lambda s: purchasing.change_expected(s, order_id, body.expected_on))


@app.post("/api/orders/{order_id}/receive", status_code=204)
def receive_order(order_id: Id, body: ReceiveIn) -> None:
    run_in_transaction(lambda s: purchasing.receive(s, order_id, body.received_on, body.lines, body.rest_on))


@app.delete("/api/orders/{order_id}/receive", status_code=204)
def cancel_receive(order_id: Id) -> None:
    run_in_transaction(lambda s: purchasing.cancel_receive(s, order_id))


@app.get("/api/orders/{order_id}/file")
def order_file(order_id: Id) -> Response:
    return _excel(*run_snapshot(lambda s: purchasing.order_file(s, order_id)))


@app.patch("/api/suppliers/{supplier_id}", status_code=204)
def change_lead(supplier_id: Id, body: LeadIn) -> None:
    run_in_transaction(lambda s: purchasing.change_lead(s, supplier_id, body.lead_days))


# ---------------------------------------------------------------- загрузка данных


async def _uploaded_book(request: Request) -> excel.Book:
    """Файл приходит телом запроса. Размер проверяется по ходу чтения, а не после."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > excel.MAX_FILE:
            raise DomainError("Файл больше 40 МБ. Разделите его по годам.", status=413, code="file_too_big")
    return await run_in_threadpool(excel.read_book, bytes(data))


@app.post("/api/import/check")
async def check_import(request: Request, replace: bool = False) -> dict[str, Any]:
    book = await _uploaded_book(request)
    return await run_in_threadpool(run_snapshot, lambda s: services.check_import(s, book, replace).summary)


@app.post("/api/import")
async def apply_import(
    request: Request, name: Annotated[str, Query(min_length=1, max_length=300)], replace: bool = False
) -> dict[str, Any]:
    book = await _uploaded_book(request)
    await run_in_threadpool(run_in_transaction, lambda s: services.apply_import(s, copy.deepcopy(book), name, replace))
    return await run_in_threadpool(run_snapshot, services.get_plan)


@app.get("/api/checkstock")
def check_checkstock(fbo: bool = True, replace: bool = False, example: bool = False) -> dict[str, Any]:
    return run_snapshot(lambda s: services.check_import(s, services.checkstock_book(s, fbo, example), replace).summary)


@app.post("/api/checkstock")
def take_from_checkstock(fbo: bool = True, replace: bool = False, example: bool = False) -> dict[str, Any]:
    name = checkstock.EXAMPLE if example else checkstock.SOURCE
    run_in_transaction(lambda s: services.apply_import(s, services.checkstock_book(s, fbo, example), name, replace))
    return run_snapshot(services.get_plan)


def _excel(data: bytes, name: str) -> Response:
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=nextstock.xlsx; filename*=UTF-8''{quote(name)}"},
    )


@app.get("/api/import/template")
def import_template() -> Response:
    return _excel(excel.template(date.today()), "NextStock шаблон.xlsx")


@app.get("/api/import/example")
def import_example() -> Response:
    return _excel(excel.example(services.last_sunday(date.today())), "NextStock пример.xlsx")


@app.post("/api/demo/reset")
def reset_demo() -> dict[str, Any]:
    run_in_transaction(services.fill_demo)
    return run_snapshot(services.get_plan)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
