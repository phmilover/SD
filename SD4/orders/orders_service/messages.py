"""Контракт сообщений между сервисами. Тот же словарь описан в payments_service/messages.py."""

import json

EXCHANGE = "vyshmarket"
PAYMENT_REQUESTED = "payment.requested"  # Orders → Payments
PAYMENT_RESULT = "payment.result"  # Payments → Orders
REQUESTS_QUEUE = "payments.requests"
RESULTS_QUEUE = "orders.payment-results"


class PoisonMessageError(Exception):
    """Сообщение, которое нельзя обработать даже повторно: уходит в dead-letter очередь."""


def payment_requested(order_id: str, user_id: str, amount_cents: int) -> bytes:
    body = {"order_id": order_id, "user_id": user_id, "amount_cents": amount_cents}
    return json.dumps(body).encode()


def parse_payment_result(body: bytes) -> tuple[str, bool, str | None]:
    try:
        data = json.loads(body)
        order_id, success, reason = data["order_id"], data["success"], data.get("reason")
    except (ValueError, TypeError, KeyError) as error:
        raise PoisonMessageError(f"некорректный результат оплаты: {error!r}") from error
    if not isinstance(order_id, str) or not isinstance(success, bool):
        raise PoisonMessageError("order_id должен быть строкой, success — булевым")
    return order_id, success, reason if isinstance(reason, str) else None
