"""Адаптер RabbitMQ (pika). Проверяется на живом брокере: docker compose up."""

import logging
import threading
from collections.abc import Callable

import pika
from pika.adapters.blocking_connection import BlockingChannel

from .messages import (
    EXCHANGE,
    PAYMENT_REQUESTED,
    PAYMENT_RESULT,
    REQUESTS_QUEUE,
    RESULTS_QUEUE,
    PoisonMessageError,
)

log = logging.getLogger("payments.rabbit")

DEAD_LETTER_EXCHANGE = "vyshmarket.dlx"
QUEUES = {REQUESTS_QUEUE: PAYMENT_REQUESTED, RESULTS_QUEUE: PAYMENT_RESULT}


def connection_parameters(url: str) -> pika.URLParameters:
    params = pika.URLParameters(url)
    # Без таймаута публикация в заблокированное брокером соединение (нет места, память)
    # зависла бы навсегда, и outbox перестал бы повторять попытки.
    params.blocked_connection_timeout = 30
    params.socket_timeout = 10
    return params


def declare_topology(channel: BlockingChannel) -> None:
    """Идемпотентно. Оба сервиса объявляют одно и то же, поэтому порядок запуска не важен."""
    channel.exchange_declare(EXCHANGE, "direct", durable=True)
    channel.exchange_declare(DEAD_LETTER_EXCHANGE, "direct", durable=True)
    for queue, routing_key in QUEUES.items():
        channel.queue_declare(
            queue,
            durable=True,
            arguments={
                "x-dead-letter-exchange": DEAD_LETTER_EXCHANGE,
                "x-dead-letter-routing-key": queue,
            },
        )
        channel.queue_bind(queue, EXCHANGE, routing_key)
        channel.queue_declare(f"{queue}.dlq", durable=True)
        channel.queue_bind(f"{queue}.dlq", DEAD_LETTER_EXCHANGE, queue)


class RabbitPublisher:
    """Публикует с подтверждением брокера (publisher confirms) и переподключается при обрыве."""

    def __init__(self, url: str) -> None:
        self._url = url
        self._lock = threading.Lock()
        self._connection: pika.BlockingConnection | None = None
        self._channel: BlockingChannel | None = None

    def _ready_channel(self) -> BlockingChannel:
        if self._connection is None or self._connection.is_closed or self._channel is None:
            self._connection = pika.BlockingConnection(connection_parameters(self._url))
            self._channel = self._connection.channel()
            self._channel.confirm_delivery()
            declare_topology(self._channel)
        return self._channel

    def publish(self, routing_key: str, message_id: str, body: bytes) -> None:
        with self._lock:
            try:
                self._ready_channel().basic_publish(
                    EXCHANGE,
                    routing_key,
                    body,
                    pika.BasicProperties(
                        message_id=message_id,
                        content_type="application/json",
                        delivery_mode=pika.DeliveryMode.Persistent,
                    ),
                    mandatory=True,
                )
            except Exception:
                self._drop_connection()
                raise

    def _drop_connection(self) -> None:
        _close(self._connection)
        self._connection = self._channel = None


def consume_forever(
    url: str,
    queue: str,
    handler: Callable[[str | None, bytes], None],
    stop: threading.Event,
) -> None:
    """Ack только после успешной обработки: при падении сообщение придёт снова (at-least-once)."""
    while not stop.is_set():
        connection = None
        try:
            connection = pika.BlockingConnection(connection_parameters(url))
            channel = connection.channel()
            declare_topology(channel)
            channel.basic_qos(prefetch_count=10)
            for method, properties, body in channel.consume(queue, inactivity_timeout=1):
                if stop.is_set():
                    break
                if method is None:
                    continue
                try:
                    handler(properties.message_id, body)
                except PoisonMessageError:
                    log.exception("сообщение отправлено в dead-letter очередь")
                    channel.basic_nack(method.delivery_tag, requeue=False)
                except Exception:
                    log.exception("сбой обработки, сообщение вернётся в очередь")
                    channel.basic_nack(method.delivery_tag, requeue=True)
                    stop.wait(1)
                else:
                    channel.basic_ack(method.delivery_tag)
        except Exception:
            log.exception("нет связи с RabbitMQ, повтор через 2 с")
            stop.wait(2)
        finally:
            _close(connection)


def _close(connection: pika.BlockingConnection | None) -> None:
    """Закрывает соединение при любом исходе, иначе каждый повтор оставлял бы лишнее."""
    try:
        if connection is not None and connection.is_open:
            connection.close()
    except Exception:
        log.debug("не удалось закрыть соединение", exc_info=True)
