import threading
import time

import pytest
from fastapi.testclient import TestClient
from orders_service import repository as repository_module
from orders_service.app import create_app
from orders_service.messages import PoisonMessageError, parse_payment_result
from orders_service.settings import Settings

from tests.helpers import USER, FakeBroker


@pytest.fixture
def broker() -> FakeBroker:
    return FakeBroker()


@pytest.fixture
def app(tmp_path, broker):
    return create_app(Settings(tmp_path, "unused", 0.01), broker)


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


def new_order(client, amount="199.90", user=USER) -> dict:
    reply = client.post("/orders", json={"amount": amount, "description": "Кружка"}, headers=user)
    assert reply.status_code == 201
    return reply.json()


def test_create_order_returns_new_and_writes_outbox(client, app):
    order = new_order(client)
    assert order["status"] == "NEW"
    assert order["amount"] == "199.90"
    assert order["user_id"] == "alice"
    (event,) = app.state.repository.pending_events()
    assert event.routing_key == "payment.requested"
    assert b'"amount_cents": 19990' in event.body
    assert order["order_id"].encode() in event.body


def test_order_and_event_are_written_atomically(client, app, monkeypatch):
    def broken(*args):
        raise RuntimeError("упали между заказом и событием")

    monkeypatch.setattr(repository_module, "payment_requested", broken)
    with pytest.raises(RuntimeError):
        app.state.repository.create("alice", 1000, "Кружка")
    assert app.state.repository.list_for("alice") == []
    assert app.state.repository.pending_count() == 0


@pytest.mark.parametrize(
    "body",
    [
        {"amount": "0", "description": "x"},
        {"amount": "-5", "description": "x"},
        {"amount": "1.234", "description": "x"},
        {"amount": "abc", "description": "x"},
        {"amount": "10"},
        {"amount": "10", "description": ""},
    ],
)
def test_invalid_order_is_rejected_without_outbox(client, app, body):
    reply = client.post("/orders", json=body, headers=USER)
    assert reply.status_code == 422
    assert reply.json()["error"] == "bad_request"
    assert app.state.repository.pending_count() == 0


def test_user_id_is_required_and_validated(client):
    body = {"amount": "10", "description": "x"}
    assert client.post("/orders", json=body).status_code == 422
    assert client.post("/orders", json=body, headers={"X-User-Id": "a b/c"}).status_code == 422
    assert (
        client.post("/orders", json=body, headers={"X-User-Id": "é".encode("latin-1")}).status_code
        == 422
    )


def test_list_and_get_show_only_own_orders(client):
    first, second = new_order(client), new_order(client, "5.00")
    stranger = new_order(client, user={"X-User-Id": "bob"})

    listed = client.get("/orders", headers=USER).json()
    assert [o["order_id"] for o in listed] == [first["order_id"], second["order_id"]]
    assert client.get(f"/orders/{first['order_id']}", headers=USER).json()["amount"] == "199.90"
    foreign = client.get(f"/orders/{stranger['order_id']}", headers=USER)
    assert foreign.status_code == 404
    assert foreign.json()["error"] == "not_found"
    assert client.get("/orders/" + "0" * 32, headers=USER).status_code == 404
    assert client.get("/orders/not-an-id", headers=USER).status_code == 422


def test_payment_result_finishes_or_cancels(client, app):
    ok, bad = new_order(client)["order_id"], new_order(client)["order_id"]
    handler = app.state.handler
    handler("m1", b'{"order_id": "%s", "success": true, "reason": null}' % ok.encode())
    handler("m2", b'{"order_id": "%s", "success": false, "reason": "NO_FUNDS"}' % bad.encode())

    assert client.get(f"/orders/{ok}", headers=USER).json()["status"] == "FINISHED"
    cancelled = client.get(f"/orders/{bad}", headers=USER).json()
    assert (cancelled["status"], cancelled["failure_reason"]) == ("CANCELLED", "NO_FUNDS")


def test_repeated_and_conflicting_results_do_not_change_final_status(client, app):
    order_id = new_order(client)["order_id"]
    success = b'{"order_id": "%s", "success": true}' % order_id.encode()
    failure = b'{"order_id": "%s", "success": false, "reason": "NO_FUNDS"}' % order_id.encode()
    app.state.handler("m1", success)
    app.state.handler("m1", success)
    app.state.handler("m2", failure)
    order = client.get(f"/orders/{order_id}", headers=USER).json()
    assert (order["status"], order["failure_reason"]) == ("FINISHED", None)


def test_result_for_unknown_order_is_ignored(app):
    app.state.handler("m1", b'{"order_id": "nope", "success": true}')


@pytest.mark.parametrize(
    "body",
    [b"not json", b"{}", b'{"order_id": 1, "success": true}', b'{"order_id": "a", "success": 1}'],
)
def test_malformed_result_is_poison(body):
    with pytest.raises(PoisonMessageError):
        parse_payment_result(body)


def test_relay_publishes_in_order_and_marks_published(client, app, broker):
    first, second = new_order(client)["order_id"], new_order(client)["order_id"]
    assert app.state.relay.run_once() == 2
    assert app.state.relay.run_once() == 0
    bodies = [body for _, body in broker.queues["payment.requested"]]
    assert first.encode() in bodies[0] and second.encode() in bodies[1]
    assert app.state.repository.pending_count() == 0


def test_relay_keeps_event_when_broker_is_down(client, app, broker):
    new_order(client)
    broker.down = True
    with pytest.raises(ConnectionError):
        app.state.relay.run_once()
    assert app.state.repository.pending_count() == 1
    broker.down = False
    assert app.state.relay.run_once() == 1


def test_crash_after_publish_resends_same_message_id(client, app, broker, monkeypatch):
    new_order(client)
    original = app.state.repository.mark_published
    monkeypatch.setattr(
        app.state.repository, "mark_published", lambda _: (_ for _ in ()).throw(OSError("crash"))
    )
    with pytest.raises(OSError):
        app.state.relay.run_once()
    monkeypatch.setattr(app.state.repository, "mark_published", original)
    app.state.relay.run_once()
    first, second = broker.queues["payment.requested"]
    assert first == second  # тот же message_id и тело: получатель отсеет дубль


def test_health_reports_outbox_backlog(client):
    new_order(client)
    assert client.get("/health").json() == {"status": "ok", "outbox_pending": 1}


def test_background_workers_publish_and_consume(tmp_path, broker):
    consumed = threading.Event()

    def consume(queue, handler, stop):
        assert queue == "orders.payment-results"
        consumed.set()
        stop.wait()

    app = create_app(Settings(tmp_path, "unused", 0.01), broker, consume)
    with TestClient(app) as client:
        new_order(client)
        deadline = time.monotonic() + 3
        while app.state.repository.pending_count() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert consumed.wait(3)
    assert app.state.repository.pending_count() == 0
    assert len(broker.queues["payment.requested"]) == 1


def test_relay_loop_survives_broker_errors(tmp_path, broker):
    app = create_app(Settings(tmp_path, "unused", 0.01), broker)
    broker.down = True
    with TestClient(app) as client:
        new_order(client)
        time.sleep(0.1)  # несколько неудачных попыток
        assert app.state.repository.pending_count() == 1
        broker.down = False
        deadline = time.monotonic() + 3
        while app.state.repository.pending_count() and time.monotonic() < deadline:
            time.sleep(0.02)
    assert app.state.repository.pending_count() == 0
