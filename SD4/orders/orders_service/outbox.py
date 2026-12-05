"""Relay: переносит события из outbox в брокер. Гарантия — at-least-once."""

from typing import Protocol

from .repository import OrderRepository


class Publisher(Protocol):
    def publish(self, routing_key: str, message_id: str, body: bytes) -> None:
        """Возвращается только после подтверждения брокера (publisher confirm), иначе бросает."""


class OutboxRelay:
    def __init__(self, repository: OrderRepository, publisher: Publisher) -> None:
        self._repository = repository
        self._publisher = publisher

    def run_once(self) -> int:
        """Публикует всё неотправленное по порядку. Остановится на первой ошибке брокера.

        Если процесс упадёт между publish и mark_published, событие уйдёт повторно с тем же
        message_id: Payments отсеет дубль через inbox.
        """
        sent = 0
        for event in self._repository.pending_events():
            self._publisher.publish(event.routing_key, event.message_id, event.body)
            self._repository.mark_published(event.message_id)
            sent += 1
        return sent
