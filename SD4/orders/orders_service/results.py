from .messages import parse_payment_result
from .repository import OrderRepository


class PaymentResultHandler:
    """Применяет результат оплаты к заказу. Вызывается на каждую доставку, дубли безвредны."""

    def __init__(self, repository: OrderRepository) -> None:
        self._repository = repository

    def __call__(self, message_id: str | None, body: bytes) -> None:
        order_id, success, reason = parse_payment_result(body)
        self._repository.apply_payment_result(order_id, success, reason)
