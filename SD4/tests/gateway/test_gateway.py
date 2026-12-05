import httpx
import pytest
from fastapi.testclient import TestClient
from gateway.app import create_app
from gateway.settings import Settings

ORDER_ID = "a" * 32


class Recorder:
    """Подменяет сервис: запоминает запросы и отвечает заданным образом."""

    def __init__(self, reply) -> None:
        self.requests: list[httpx.Request] = []
        self._reply = reply

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self._reply, Exception):
            raise self._reply
        return self._reply


def build(orders_reply=None, payments_reply=None):
    orders = Recorder(orders_reply or httpx.Response(200, json={"from": "orders"}))
    payments = Recorder(payments_reply or httpx.Response(200, json={"from": "payments"}))

    def client(recorder, url):
        return httpx.AsyncClient(transport=httpx.MockTransport(recorder), base_url=url)

    app = create_app(
        Settings("http://orders", "http://payments", 1),
        client(orders, "http://orders"),
        client(payments, "http://payments"),
    )
    return TestClient(app), orders, payments


USER = {"X-User-Id": "alice"}


@pytest.mark.parametrize(
    ("method", "path", "service"),
    [
        ("POST", "/accounts", "payments"),
        ("POST", "/accounts/deposit", "payments"),
        ("GET", "/accounts/balance", "payments"),
        ("POST", "/orders", "orders"),
        ("GET", "/orders", "orders"),
        ("GET", f"/orders/{ORDER_ID}", "orders"),
    ],
)
def test_routes_go_to_the_right_service(method, path, service):
    client, orders, payments = build()
    reply = client.request(
        method, path, headers=USER, json={"amount": "1"} if method == "POST" else None
    )
    assert reply.json() == {"from": service}
    target, other = (orders, payments) if service == "orders" else (payments, orders)
    (sent,) = target.requests
    assert (sent.method, sent.url.path) == (method, path)
    assert sent.headers["X-User-Id"] == "alice"
    assert other.requests == []


def test_body_is_forwarded_untouched():
    client, orders, _ = build()
    client.post("/orders", content=b'{"amount": "1.5", "description": "x"}', headers=USER)
    assert orders.requests[0].content == b'{"amount": "1.5", "description": "x"}'
    assert orders.requests[0].headers["content-type"] == "application/json"


def test_service_client_errors_are_passed_through():
    conflict = httpx.Response(409, json={"error": "account_exists"})
    client, _, _ = build(payments_reply=conflict)
    reply = client.post("/accounts", headers=USER)
    assert (reply.status_code, reply.json()) == (409, {"error": "account_exists"})


def test_service_500_becomes_502():
    client, _, _ = build(orders_reply=httpx.Response(500, text="boom"))
    reply = client.get("/orders", headers=USER)
    assert reply.status_code == 502
    assert reply.json()["service"] == "Orders Service"


def test_unreachable_service_becomes_503_and_timeout_504():
    client, _, _ = build(orders_reply=httpx.ConnectError("нет связи"))
    down = client.get("/orders", headers=USER)
    assert (down.status_code, down.json()["error"]) == (503, "service_unavailable")

    client, _, _ = build(payments_reply=httpx.ReadTimeout("долго"))
    slow = client.get("/accounts/balance", headers=USER)
    assert (slow.status_code, slow.json()["error"]) == (504, "service_timeout")


def test_bad_input_is_rejected_before_calling_services():
    client, orders, payments = build()
    assert client.get("/orders").status_code == 422  # нет X-User-Id
    assert client.get("/orders/not-an-id", headers=USER).status_code == 422
    assert client.get("/orders", headers={"X-User-Id": "a b"}).status_code == 422
    assert client.get("/orders", headers={"X-User-Id": "é".encode("latin-1")}).status_code == 422
    assert orders.requests == payments.requests == []


def test_health_shows_both_services():
    client, _, _ = build()
    assert client.get("/health").json() == {"status": "ok", "orders": True, "payments": True}
    client, _, _ = build(payments_reply=httpx.ConnectError("нет"))
    assert client.get("/health").json() == {"status": "degraded", "orders": True, "payments": False}


def test_swagger_describes_every_endpoint():
    client, _, _ = build()
    paths = client.get("/openapi.json").json()["paths"]
    assert set(paths) == {
        "/accounts",
        "/accounts/deposit",
        "/accounts/balance",
        "/orders",
        "/orders/{order_id}",
        "/health",
    }
    assert (
        "example"
        in paths["/orders"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    )
