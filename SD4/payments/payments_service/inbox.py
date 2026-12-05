from .messages import PoisonMessageError, parse_payment_request
from .repository import PaymentRepository


class PaymentRequestReceiver:
    """На каждую доставку: проверяет контракт, кладёт сообщение в inbox. Ack — после коммита."""

    def __init__(self, repository: PaymentRepository) -> None:
        self._repository = repository

    def __call__(self, message_id: str | None, body: bytes) -> None:
        if not message_id:
            raise PoisonMessageError("у сообщения нет message_id, дедупликация невозможна")
        parse_payment_request(body)  # битое сообщение не должно попасть в inbox: оно уйдёт в DLQ
        self._repository.receive(message_id, body)
