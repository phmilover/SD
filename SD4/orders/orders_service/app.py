"""Orders Service: создание заказа, список заказов, статус заказа."""

import logging
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .messages import RESULTS_QUEUE
from .outbox import OutboxRelay, Publisher
from .repository import Order, OrderRepository
from .results import PaymentResultHandler
from .schemas import USER_ID_PATTERN, OrderIn, OrderOut, ServiceError, format_money, to_cents
from .settings import Settings

log = logging.getLogger("orders")

SERVICE = "Orders Service"
UserId = Annotated[str, Header(pattern=USER_ID_PATTERN, description="id пользователя")]
OrderId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$", description="id заказа")]
ERRORS = {
    404: {"model": ServiceError, "description": "Заказ не найден"},
    422: {"model": ServiceError, "description": "Некорректный запрос"},
}

Consume = Callable[[str, Callable[[str | None, bytes], None], threading.Event], None]


def to_out(order: Order) -> OrderOut:
    return OrderOut(
        order_id=order.order_id,
        user_id=order.user_id,
        amount=format_money(order.amount_cents),
        description=order.description,
        status=order.status,
        failure_reason=order.failure_reason,
        created_at=order.created_at,
    )


def create_app(settings: Settings, publisher: Publisher, consume: Consume | None = None) -> FastAPI:
    """Composition root. `consume` — запуск подписки на результаты оплаты (в тестах его нет)."""
    repository = OrderRepository(settings.data_dir)
    relay = OutboxRelay(repository, publisher)
    handler = PaymentResultHandler(repository)

    def relay_loop(stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                relay.run_once()
            except Exception:
                log.exception("outbox: не удалось отправить, повторим")
            stop.wait(settings.outbox_poll_seconds)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        stop = threading.Event()
        targets = [lambda: relay_loop(stop)]
        if consume is not None:
            targets.append(lambda: consume(RESULTS_QUEUE, handler, stop))
        threads = [threading.Thread(target=target, daemon=True) for target in targets]
        for thread in threads:
            thread.start()
        yield
        stop.set()
        for thread in threads:
            thread.join(timeout=5)

    app = FastAPI(
        title="ВышМаркет · Orders Service",
        description=(
            "Заказы. Создание заказа асинхронно запускает оплату: заказ и событие пишутся одной "
            "транзакцией (Transactional Outbox), статус приходит позже из Payments Service."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.repository = repository
    app.state.relay = relay
    app.state.handler = handler

    @app.exception_handler(RequestValidationError)
    def validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'][1:])}: {item['msg']}"
            for item in error.errors()
        )
        body = ServiceError(error="bad_request", service=SERVICE, message=problems)
        return JSONResponse(body.model_dump(), status_code=422)

    @app.exception_handler(StarletteHTTPException)
    def http_error(_: Request, error: StarletteHTTPException) -> JSONResponse:
        kind = "not_found" if error.status_code == 404 else "http_error"
        body = ServiceError(error=kind, service=SERVICE, message=str(error.detail))
        return JSONResponse(body.model_dump(), status_code=error.status_code)

    @app.post("/orders", status_code=201, response_model=OrderOut, responses=ERRORS)
    def create_order(body: OrderIn, x_user_id: UserId) -> OrderOut:
        """Создать заказ со статусом NEW. Оплата пойдёт асинхронно, итог смотрите по статусу."""
        return to_out(repository.create(x_user_id, to_cents(body.amount), body.description))

    @app.get("/orders", response_model=list[OrderOut])
    def list_orders(x_user_id: UserId) -> list[OrderOut]:
        """Заказы пользователя от старых к новым."""
        return [to_out(order) for order in repository.list_for(x_user_id)]

    @app.get("/orders/{order_id}", response_model=OrderOut, responses=ERRORS)
    def get_order(order_id: OrderId, x_user_id: UserId) -> OrderOut:
        """Статус отдельного заказа."""
        order = repository.get(x_user_id, order_id)
        if order is None:
            raise HTTPException(404, "заказ не найден")
        return to_out(order)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "outbox_pending": repository.pending_count()}

    return app
