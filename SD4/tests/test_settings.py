from pathlib import Path

from gateway.app import create_app as create_gateway
from gateway.settings import Settings as GatewaySettings
from orders_service.settings import Settings as OrdersSettings
from payments_service.settings import Settings as PaymentsSettings


def test_defaults_work_without_environment(monkeypatch):
    for name in ("DATA_DIR", "RABBITMQ_URL", "OUTBOX_POLL_SECONDS", "ORDERS_URL", "PAYMENTS_URL"):
        monkeypatch.delenv(name, raising=False)
    assert OrdersSettings.from_env().data_dir == Path("data/orders")
    assert PaymentsSettings.from_env().data_dir == Path("data/payments")
    assert OrdersSettings.from_env().outbox_poll_seconds == 0.2
    assert GatewaySettings.from_env().payments_url == "http://localhost:8002"


def test_environment_overrides_defaults(monkeypatch):
    monkeypatch.setenv("RABBITMQ_URL", "amqp://rabbit/")
    monkeypatch.setenv("DATA_DIR", "/data")
    monkeypatch.setenv("ORDERS_URL", "http://orders:8001")
    assert PaymentsSettings.from_env().rabbitmq_url == "amqp://rabbit/"
    assert OrdersSettings.from_env().data_dir == Path("/data")
    assert GatewaySettings.from_env().orders_url == "http://orders:8001"


def test_gateway_builds_its_own_http_clients_from_settings():
    app = create_gateway(GatewaySettings("http://orders:8001", "http://payments:8002", 3))
    assert app.title.endswith("API Gateway")
