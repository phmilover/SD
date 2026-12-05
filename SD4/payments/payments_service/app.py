"""Payments Service: счета, пополнение, баланс — и оплата заказов из очереди."""

import logging
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .inbox import PaymentRequestReceiver
from .messages import REQUESTS_QUEUE
from .outbox import OutboxRelay, Publisher
from .repository import (
    AccountExistsError,
    AccountNotFoundError,
    BalanceLimitError,
    PaymentRepository,
)
from .schemas import (
    USER_ID_PATTERN,
    AccountOut,
    DepositIn,
    ServiceError,
    format_money,
    to_cents,
)
from .settings import Settings

log = logging.getLogger("payments")

SERVICE = "Payments Service"
UserId = Annotated[str, Header(pattern=USER_ID_PATTERN, description="id пользователя")]
NOT_FOUND = {404: {"model": ServiceError, "description": "У пользователя нет счёта"}}
VALIDATION = {422: {"model": ServiceError, "description": "Некорректный запрос"}}

Consume = Callable[[str, Callable[[str | None, bytes], None], threading.Event], None]


def create_app(settings: Settings, publisher: Publisher, consume: Consume | None = None) -> FastAPI:
    """Composition root. `consume` — запуск подписки на запросы оплаты (в тестах его нет)."""
    repository = PaymentRepository(settings.data_dir)
    relay = OutboxRelay(repository, publisher)
    receiver = PaymentRequestReceiver(repository)

    def loop(step: Callable[[], object], stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                busy = step()
            except Exception:
                log.exception("фоновый шаг упал, повторим")
                busy = False
            if not busy:
                stop.wait(settings.outbox_poll_seconds)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        stop = threading.Event()
        targets = [
            lambda: loop(repository.process_next, stop),  # inbox → списание → outbox
            lambda: loop(relay.run_once, stop),  # outbox → брокер
        ]
        if consume is not None:
            targets.append(lambda: consume(REQUESTS_QUEUE, receiver, stop))
        threads = [threading.Thread(target=target, daemon=True) for target in targets]
        for thread in threads:
            thread.start()
        yield
        stop.set()
        for thread in threads:
            thread.join(timeout=5)

    app = FastAPI(
        title="ВышМаркет · Payments Service",
        description=(
            "Счета и оплата заказов. Запросы оплаты принимаются через Transactional Inbox, "
            "результат уходит через Transactional Outbox; деньги за заказ списываются один раз."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.repository = repository
    app.state.relay = relay
    app.state.receiver = receiver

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

    @app.exception_handler(AccountNotFoundError)
    def no_account(_: Request, __: AccountNotFoundError) -> JSONResponse:
        body = ServiceError(error="no_account", service=SERVICE, message="у пользователя нет счёта")
        return JSONResponse(body.model_dump(), status_code=404)

    @app.exception_handler(BalanceLimitError)
    def balance_limit(_: Request, __: BalanceLimitError) -> JSONResponse:
        message = "баланс не может превышать 10 000 000 000 000.00"
        body = ServiceError(error="balance_limit", service=SERVICE, message=message)
        return JSONResponse(body.model_dump(), status_code=422)

    @app.post(
        "/accounts",
        status_code=201,
        response_model=AccountOut,
        responses={
            409: {"model": ServiceError, "description": "Счёт уже существует"},
            **VALIDATION,
        },
    )
    def create_account(x_user_id: UserId) -> AccountOut | JSONResponse:
        """Создать счёт. У пользователя он один."""
        try:
            repository.create_account(x_user_id)
        except AccountExistsError:
            body = ServiceError(
                error="account_exists", service=SERVICE, message="счёт уже существует"
            )
            return JSONResponse(body.model_dump(), status_code=409)
        return AccountOut(user_id=x_user_id, balance=format_money(0))

    @app.post("/accounts/deposit", response_model=AccountOut, responses={**NOT_FOUND, **VALIDATION})
    def deposit(body: DepositIn, x_user_id: UserId) -> AccountOut:
        """Пополнить счёт."""
        cents = repository.deposit(x_user_id, to_cents(body.amount))
        return AccountOut(user_id=x_user_id, balance=format_money(cents))

    @app.get("/accounts/balance", response_model=AccountOut, responses={**NOT_FOUND, **VALIDATION})
    def balance(x_user_id: UserId) -> AccountOut:
        """Баланс счёта."""
        return AccountOut(user_id=x_user_id, balance=format_money(repository.balance(x_user_id)))

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", **repository.backlog()}

    return app
