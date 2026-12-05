import json
import time

import pytest
from fastapi.testclient import TestClient
from payments_service import repository as repository_module
from payments_service.app import create_app
from payments_service.messages import PoisonMessageError, result_message_id
from payments_service.settings import Settings

from tests.helpers import FakeBroker


@pytest.fixture
def broker() -> FakeBroker:
    return FakeBroker()


@pytest.fixture
def app(tmp_path, broker):
    return create_app(Settings(tmp_path, "unused", 0.01), broker)


@pytest.fixture
def repo(app):
    return app.state.repository


def request(order_id="o1", user_id="alice", cents=1000) -> bytes:
    return json.dumps({"order_id": order_id, "user_id": user_id, "amount_cents": cents}).encode()


def results(repo) -> list[dict]:
    return [json.loads(event.body) for event in repo.pending_events(100)]


def funded(repo, cents=5000):
    repo.create_account("alice")
    repo.deposit("alice", cents)


def test_successful_charge_debits_and_emits_result(repo):
    funded(repo)
    assert repo.receive("m1", request())
    assert repo.process_next() is True
    assert repo.process_next() is False  # inbox пуст
    assert repo.balance("alice") == 4000
    assert results(repo) == [{"order_id": "o1", "success": True, "reason": None}]


def test_duplicate_message_id_is_dropped_by_inbox(repo):
    funded(repo)
    assert repo.receive("m1", request()) is True
    assert repo.receive("m1", request()) is False
    while repo.process_next():
        pass
    assert repo.balance("alice") == 4000
    assert len(results(repo)) == 1


def test_same_order_under_new_message_id_is_charged_once(repo):
    funded(repo)
    repo.receive("m1", request())
    repo.receive("m2", request())  # брокер/клиент прислали то же требование другим сообщением
    while repo.process_next():
        pass
    assert repo.balance("alice") == 4000
    assert len(results(repo)) == 1
    assert repo.backlog()["inbox_pending"] == 0


def test_not_enough_money_fails_without_debit(repo):
    funded(repo, 500)
    repo.receive("m1", request(cents=1000))
    repo.process_next()
    assert repo.balance("alice") == 500
    assert results(repo) == [{"order_id": "o1", "success": False, "reason": "NO_FUNDS"}]


def test_exact_balance_is_enough(repo):
    funded(repo, 1000)
    repo.receive("m1", request(cents=1000))
    repo.process_next()
    assert repo.balance("alice") == 0
    assert results(repo)[0]["success"] is True


def test_missing_account_fails(repo):
    repo.receive("m1", request(user_id="ghost"))
    repo.process_next()
    assert results(repo) == [{"order_id": "o1", "success": False, "reason": "NO_ACCOUNT"}]


@pytest.mark.parametrize(
    "body",
    [b"oops", b"{}", b'{"order_id": "o", "user_id": "a", "amount_cents": 0}',
     b'{"order_id": "o", "user_id": "a", "amount_cents": 1.5}',
     b'{"order_id": "o", "user_id": "a", "amount_cents": true}',
     b'{"order_id": "o", "user_id": "a", "amount_cents": 1000000000000000000000}'],
)  # fmt: skip
def test_poison_request_is_closed_and_does_not_block_the_queue(repo, body):
    funded(repo)
    repo.receive("bad", body)
    repo.receive("good", request())
    while repo.process_next():
        pass
    assert repo.backlog()["inbox_pending"] == 0
    assert repo.balance("alice") == 4000  # хорошее сообщение обработано
    assert len(results(repo)) == 1  # на битое результата нет


def test_receiver_rejects_message_without_id(app):
    with pytest.raises(PoisonMessageError):
        app.state.receiver(None, request())
    app.state.receiver("m1", request())
    assert app.state.repository.backlog()["inbox_pending"] == 1


def test_crash_during_processing_rolls_back_everything(repo, monkeypatch):
    funded(repo)
    repo.receive("m1", request())
    original = repository_module.payment_result

    def broken(*args):
        raise RuntimeError("упали после списания, до записи в outbox")

    monkeypatch.setattr(repository_module, "payment_result", broken)
    with pytest.raises(RuntimeError):
        repo.process_next()
    assert repo.balance("alice") == 5000  # списание откатилось
    assert repo.backlog() == {"inbox_pending": 1, "outbox_pending": 0}

    monkeypatch.setattr(repository_module, "payment_result", original)
    repo.process_next()  # повторная обработка с нуля
    assert repo.balance("alice") == 4000
    assert len(results(repo)) == 1


def test_result_message_id_is_stable_per_order():
    assert result_message_id("o1") == result_message_id("o1") != result_message_id("o2")


def test_relay_publishes_results_and_keeps_them_on_failure(repo, app, broker):
    funded(repo)
    repo.receive("m1", request())
    repo.process_next()
    broker.down = True
    with pytest.raises(ConnectionError):
        app.state.relay.run_once()
    assert repo.backlog()["outbox_pending"] == 1
    broker.down = False
    assert app.state.relay.run_once() == 1
    ((message_id, _),) = broker.queues["payment.result"]
    assert message_id == result_message_id("o1")


def test_health_reports_backlog(app, repo):
    repo.receive("m1", request())
    assert TestClient(app).get("/health").json() == {
        "status": "ok",
        "inbox_pending": 1,
        "outbox_pending": 0,
    }


def test_background_workers_process_inbox_and_publish(tmp_path, broker):
    import threading

    started = threading.Event()

    def consume(queue, handler, stop):
        assert queue == "payments.requests"
        started.set()
        stop.wait()

    app = create_app(Settings(tmp_path, "unused", 0.01), broker, consume)
    repo = app.state.repository
    funded(repo)
    repo.receive("m1", request())
    with TestClient(app):
        deadline = time.monotonic() + 3
        while not broker.queues.get("payment.result") and time.monotonic() < deadline:
            time.sleep(0.02)
        assert started.wait(3)
    assert repo.balance("alice") == 4000
    assert len(broker.queues["payment.result"]) == 1


def test_background_loop_survives_step_errors(tmp_path, broker, monkeypatch):
    app = create_app(Settings(tmp_path, "unused", 0.01), broker)
    repo = app.state.repository
    funded(repo)
    repo.receive("m1", request())
    original = repo.process_next
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("база занята")
        return original()

    monkeypatch.setattr(repo, "process_next", flaky)
    with TestClient(app):
        deadline = time.monotonic() + 3
        while repo.backlog()["inbox_pending"] and time.monotonic() < deadline:
            time.sleep(0.02)
    assert repo.balance("alice") == 4000


@pytest.mark.parametrize(
    "body",
    [b"oops", b"{}", b'{"order_id": "o", "user_id": "a", "amount_cents": 10000000000000000000}'],
)
def test_receiver_rejects_bad_contract_before_inbox(app, repo, body):
    """Битое сообщение не доходит до inbox: оно уходит в DLQ и не блокирует очередь."""
    with pytest.raises(PoisonMessageError):
        app.state.receiver("m1", body)
    assert repo.backlog()["inbox_pending"] == 0
