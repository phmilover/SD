"""Контракт сообщений между сервисами. Тот же словарь описан в orders_service/messages.py."""

import json
import uuid
from dataclasses import dataclass

EXCHANGE = "vyshmarket"
PAYMENT_REQUESTED = "payment.requested"  # Orders → Payments
PAYMENT_RESULT = "payment.result"  # Payments → Orders
REQUESTS_QUEUE = "payments.requests"
RESULTS_QUEUE = "orders.payment-results"

NO_ACCOUNT, NO_FUNDS = "NO_ACCOUNT", "NO_FUNDS"
MAX_AMOUNT_CENTS = 10**14 - 1  # 12 знаков до копеек: столько же допускает API
_RESULT_NAMESPACE = uuid.UUID("5f0c1c1e-6a52-4e0e-9f77-2b9e6f0f4a11")


class PoisonMessageError(Exception):
    """Сообщение, которое нельзя обработать даже повторно: уходит в dead-letter очередь."""


@dataclass(frozen=True)
class PaymentRequest:
    order_id: str
    user_id: str
    amount_cents: int


def parse_payment_request(body: bytes) -> PaymentRequest:
    try:
        data = json.loads(body)
        request = PaymentRequest(data["order_id"], data["user_id"], data["amount_cents"])
    except (ValueError, TypeError, KeyError) as error:
        raise PoisonMessageError(f"некорректный запрос оплаты: {error!r}") from error
    valid = (
        isinstance(request.order_id, str)
        and isinstance(request.user_id, str)
        and type(request.amount_cents) is int
        and 0 < request.amount_cents <= MAX_AMOUNT_CENTS
    )
    if not valid:
        raise PoisonMessageError("нужны строки order_id и user_id и amount_cents от 1 до 10^14 - 1")
    return request


def payment_result(order_id: str, success: bool, reason: str | None) -> bytes:
    return json.dumps({"order_id": order_id, "success": success, "reason": reason}).encode()


def result_message_id(order_id: str) -> str:
    """Результат по заказу один, поэтому и id один: повторная выдача не плодит новых сообщений."""
    return uuid.uuid5(_RESULT_NAMESPACE, order_id).hex
