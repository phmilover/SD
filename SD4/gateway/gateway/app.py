"""API Gateway: только маршрутизация. Бизнес-логики и состояния здесь нет."""

from typing import Annotated

import httpx
from fastapi import FastAPI, Header, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

from .settings import Settings
from .upstream import Upstream, error_response

USER_ID_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"  # ASCII: безопасно для HTTP-заголовка
UserId = Annotated[
    str,
    Header(
        pattern=USER_ID_PATTERN,
        description="id пользователя; в проде его подставляет инфраструктура компании",
        examples=["alice"],
    ),
]
# id попадает в URL внутреннего сервиса, поэтому формат проверяется на входе.
OrderId = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$", description="id заказа")]

ERRORS = {
    404: {"description": "Не найдено (заказ или счёт)"},
    422: {"description": "Некорректный запрос"},
    502: {"description": "Сервис ответил ошибкой"},
    503: {"description": "Сервис недоступен"},
    504: {"description": "Сервис не ответил вовремя"},
}


def json_body(example: dict) -> dict:
    """Описание тела для Swagger: gateway пересылает его как есть, без разбора."""
    schema = {"type": "object", "example": example}
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": schema}}}}


def create_app(
    settings: Settings,
    orders_http: httpx.AsyncClient | None = None,
    payments_http: httpx.AsyncClient | None = None,
) -> FastAPI:
    def http(url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=url, timeout=settings.http_timeout_seconds)

    orders = Upstream("Orders Service", orders_http or http(settings.orders_url))
    payments = Upstream("Payments Service", payments_http or http(settings.payments_url))

    app = FastAPI(
        title="ВышМаркет · API Gateway",
        description=(
            "Единая точка входа: маршрутизирует запросы в Orders Service и Payments Service. "
            "Каждый запрос несёт заголовок `X-User-Id`. Создание заказа асинхронно запускает "
            "оплату: ответ приходит со статусом NEW, итог (FINISHED или CANCELLED) — "
            "по `GET /orders/{order_id}`."
        ),
        version="1.0.0",
    )

    @app.exception_handler(RequestValidationError)
    def validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'][1:])}: {item['msg']}"
            for item in error.errors()
        )
        return error_response(422, "bad_request", "API Gateway", problems)

    @app.post("/accounts", tags=["Payments"], status_code=201, responses=ERRORS)
    async def create_account(x_user_id: UserId) -> Response:
        """Создать счёт (409, если он уже есть)."""
        return await payments.forward("POST", "/accounts", x_user_id)

    @app.post(
        "/accounts/deposit",
        tags=["Payments"],
        responses=ERRORS,
        openapi_extra=json_body({"amount": "500.00"}),
    )
    async def deposit(request: Request, x_user_id: UserId) -> Response:
        """Пополнить счёт."""
        return await payments.forward("POST", "/accounts/deposit", x_user_id, await request.body())

    @app.get("/accounts/balance", tags=["Payments"], responses=ERRORS)
    async def balance(x_user_id: UserId) -> Response:
        """Баланс счёта."""
        return await payments.forward("GET", "/accounts/balance", x_user_id)

    @app.post(
        "/orders",
        tags=["Orders"],
        status_code=201,
        responses=ERRORS,
        openapi_extra=json_body({"amount": "199.90", "description": "Кружка с гербом"}),
    )
    async def create_order(request: Request, x_user_id: UserId) -> Response:
        """Создать заказ. Вернётся со статусом NEW, оплата идёт асинхронно."""
        return await orders.forward("POST", "/orders", x_user_id, await request.body())

    @app.get("/orders", tags=["Orders"], responses=ERRORS)
    async def list_orders(x_user_id: UserId) -> Response:
        """Список заказов пользователя."""
        return await orders.forward("GET", "/orders", x_user_id)

    @app.get("/orders/{order_id}", tags=["Orders"], responses=ERRORS)
    async def get_order(order_id: OrderId, x_user_id: UserId) -> Response:
        """Статус отдельного заказа: NEW, FINISHED или CANCELLED."""
        return await orders.forward("GET", f"/orders/{order_id}", x_user_id)

    @app.get("/health", tags=["Служебное"])
    async def health() -> dict:
        state = {"orders": await orders.is_alive(), "payments": await payments.is_alive()}
        return {"status": "ok" if all(state.values()) else "degraded", **state}

    return app
