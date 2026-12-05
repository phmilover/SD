"""Общие приёмы тестов: подмена брокера и «рынок» из трёх сервисов в одном процессе."""

import httpx
from fastapi.testclient import TestClient
from gateway.app import create_app as create_gateway
from gateway.settings import Settings as GatewaySettings
from orders_service.app import create_app as create_orders
from orders_service.settings import Settings as OrdersSettings
from payments_service.app import create_app as create_payments
from payments_service.settings import Settings as PaymentsSettings

USER = {"X-User-Id": "alice"}


class FakeBroker:
    """Очереди в памяти. Умеет терять публикации и доставлять каждое сообщение дважды."""

    def __init__(self, duplicate: bool = False) -> None:
        self.duplicate = duplicate
        self.down = False
        self.queues: dict[str, list[tuple[str, bytes]]] = {}

    def publish(self, routing_key: str, message_id: str, body: bytes) -> None:
        if self.down:
            raise ConnectionError("брокер недоступен")
        copies = 2 if self.duplicate else 1
        self.queues.setdefault(routing_key, []).extend([(message_id, body)] * copies)

    def deliver(self, routing_key: str, handler) -> int:
        """Доставка с ack/nack: упавший обработчик оставляет сообщение в очереди."""
        queue = self.queues.setdefault(routing_key, [])
        delivered = 0
        for message in list(queue):
            handler(*message)
            queue.remove(message)
            delivered += 1
        return delivered


class Market:
    """Orders и Payments с общим FakeBroker. Gateway ходит в них через ASGI, без сети."""

    def __init__(self, tmp_path, broker: FakeBroker | None = None) -> None:
        self.broker = broker or FakeBroker()
        self.orders = create_orders(
            OrdersSettings(tmp_path / "orders", "unused", 0.01), self.broker
        )
        self.payments = create_payments(
            PaymentsSettings(tmp_path / "payments", "unused", 0.01), self.broker
        )
        gateway = create_gateway(
            GatewaySettings("http://orders", "http://payments", 1),
            httpx.AsyncClient(transport=httpx.ASGITransport(self.orders), base_url="http://orders"),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(self.payments), base_url="http://payments"
            ),
        )
        self.api = TestClient(gateway)

    def pump(self) -> None:
        """Прогоняет цепочку из сценария: outbox → брокер → inbox → списание → outbox → брокер."""
        self.orders.state.relay.run_once()
        self.broker.deliver("payment.requested", self.payments.state.receiver)
        while self.payments.state.repository.process_next():
            pass
        self.payments.state.relay.run_once()
        self.broker.deliver("payment.result", self.orders.state.handler)

    def open_account(self, deposit: str | None = None, user: dict = USER) -> None:
        assert self.api.post("/accounts", headers=user).status_code == 201
        if deposit:
            reply = self.api.post("/accounts/deposit", json={"amount": deposit}, headers=user)
            assert reply.status_code == 200

    def order(self, amount: str, user: dict = USER) -> str:
        reply = self.api.post(
            "/orders", json={"amount": amount, "description": "Кружка"}, headers=user
        )
        assert reply.status_code == 201
        return reply.json()["order_id"]

    def status(self, order_id: str, user: dict = USER) -> dict:
        return self.api.get(f"/orders/{order_id}", headers=user).json()

    def balance(self, user: dict = USER) -> str:
        return self.api.get("/accounts/balance", headers=user).json()["balance"]
