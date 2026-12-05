"""Адаптеры RabbitMQ с подменённым pika: ack/nack, переподключение, закрытие соединений."""

from types import SimpleNamespace

import orders_service.rabbit as orders_rabbit
import payments_service.rabbit as payments_rabbit
import pika
import pytest
from orders_service.messages import PoisonMessageError as OrdersPoison
from payments_service.messages import PoisonMessageError as PaymentsPoison

MODULES = [(orders_rabbit, OrdersPoison), (payments_rabbit, PaymentsPoison)]
ids = ["orders", "payments"]


class FakeChannel:
    def __init__(self, deliveries=(), fail_on_consume=False, fail_publish=False) -> None:
        self.deliveries = list(deliveries)
        self.fail_on_consume = fail_on_consume
        self.fail_publish = fail_publish
        self.acked, self.nacked, self.published, self.declared = [], [], [], []

    def confirm_delivery(self): ...
    def basic_qos(self, **_): ...
    def exchange_declare(self, name, *_, **__):
        self.declared.append(name)

    def queue_declare(self, name, **_):
        self.declared.append(name)

    def queue_bind(self, *_): ...

    def basic_publish(self, exchange, routing_key, body, properties, mandatory):
        if self.fail_publish:
            raise pika.exceptions.UnroutableError([])
        self.published.append((exchange, routing_key, body, properties.message_id, mandatory))

    def consume(self, queue, inactivity_timeout):
        if self.fail_on_consume:
            raise pika.exceptions.ChannelClosedByBroker(406, "PRECONDITION_FAILED")
        yield from self.deliveries

    def basic_ack(self, tag):
        self.acked.append(tag)

    def basic_nack(self, tag, requeue):
        self.nacked.append((tag, requeue))


class FakeConnection:
    def __init__(self, channel: FakeChannel) -> None:
        self._channel = channel
        self.is_open = True

    @property
    def is_closed(self):
        return not self.is_open

    def channel(self):
        return self._channel

    def close(self):
        self.is_open = False


class FakeBroker:
    """Раздаёт по одному соединению на попытку и запоминает их."""

    def __init__(self, *channels: FakeChannel) -> None:
        self.channels = list(channels)
        self.connections: list[FakeConnection] = []
        self.params = []

    def __call__(self, params):
        self.params.append(params)
        connection = FakeConnection(self.channels.pop(0))
        self.connections.append(connection)
        return connection


class Stop:
    """Остановка после заданного числа проверок; wait не ждёт."""

    def __init__(self, checks: int) -> None:
        self.checks = checks

    def is_set(self) -> bool:
        self.checks -= 1
        return self.checks < 0

    def wait(self, _timeout=None) -> None: ...


def delivery(tag: int, message_id: str | None = "m", body: bytes = b"{}"):
    return SimpleNamespace(delivery_tag=tag), SimpleNamespace(message_id=message_id), body


@pytest.fixture(params=MODULES, ids=ids)
def rabbit(request, monkeypatch):
    module, poison = request.param
    broker = FakeBroker()
    monkeypatch.setattr(module.pika, "BlockingConnection", broker)
    return module, poison, broker


def test_connection_parameters_have_finite_timeouts(rabbit):
    module, _, _ = rabbit
    params = module.connection_parameters("amqp://guest:guest@rabbit:5672/")
    assert params.host == "rabbit"
    assert params.blocked_connection_timeout == 30
    assert params.socket_timeout == 10


def test_consumer_acks_success_and_routes_failures(rabbit):
    module, poison, broker = rabbit
    broker.channels.append(
        FakeChannel(
            [delivery(1, "ok"), (None, None, None), delivery(2, "bad"), delivery(3, "boom")]
        )
    )
    seen = []

    def handler(message_id, body):
        seen.append(message_id)
        if message_id == "bad":
            raise poison("битое")
        if message_id == "boom":
            raise OSError("база занята")

    module.consume_forever("amqp://x", "queue", handler, Stop(checks=6))
    channel = broker.connections[0]._channel
    assert seen == ["ok", "bad", "boom"]
    assert channel.acked == [1]
    assert channel.nacked == [(2, False), (3, True)]  # битое — в DLQ, сбой — обратно в очередь
    assert not broker.connections[0].is_open


def test_consumer_stops_on_signal_and_closes_connection(rabbit):
    module, _, broker = rabbit
    broker.channels.append(FakeChannel([delivery(1), delivery(2)]))
    module.consume_forever("amqp://x", "queue", lambda *_: None, Stop(checks=2))
    assert broker.connections[0]._channel.acked == [1]
    assert not broker.connections[0].is_open


def test_consumer_closes_every_connection_before_retrying(rabbit):
    module, _, broker = rabbit
    broker.channels.extend(FakeChannel(fail_on_consume=True) for _ in range(3))
    module.consume_forever("amqp://x", "queue", lambda *_: None, Stop(checks=3))
    assert len(broker.connections) == 3
    assert all(not connection.is_open for connection in broker.connections)


def test_consumer_survives_connection_errors(rabbit, monkeypatch):
    module, _, _ = rabbit
    attempts = []

    def refuse(params):
        attempts.append(params)
        raise pika.exceptions.AMQPConnectionError("нет брокера")

    monkeypatch.setattr(module.pika, "BlockingConnection", refuse)
    module.consume_forever("amqp://x", "queue", lambda *_: None, Stop(checks=2))
    assert len(attempts) == 2


def test_publisher_publishes_persistently_with_mandatory_confirm(rabbit):
    module, _, broker = rabbit
    channel = FakeChannel()
    broker.channels.append(channel)
    publisher = module.RabbitPublisher("amqp://x")
    publisher.publish("payment.requested", "id-1", b"{}")
    publisher.publish("payment.requested", "id-2", b"{}")
    assert [item[3] for item in channel.published] == ["id-1", "id-2"]
    assert channel.published[0][:3] == ("vyshmarket", "payment.requested", b"{}")
    assert channel.published[0][4] is True
    assert len(broker.connections) == 1  # соединение переиспользуется


def test_publisher_reconnects_after_failure(rabbit):
    module, _, broker = rabbit
    broker.channels.extend([FakeChannel(fail_publish=True), FakeChannel()])
    publisher = module.RabbitPublisher("amqp://x")
    with pytest.raises(pika.exceptions.UnroutableError):
        publisher.publish("payment.requested", "id-1", b"{}")
    assert not broker.connections[0].is_open  # сломанное соединение закрыто
    publisher.publish("payment.requested", "id-1", b"{}")
    assert broker.connections[1]._channel.published[0][3] == "id-1"


def test_close_ignores_errors_on_dead_connection(rabbit):
    module, _, _ = rabbit

    class Broken:
        is_open = True

        def close(self):
            raise OSError("уже закрыто")

    module._close(Broken())
    module._close(None)
