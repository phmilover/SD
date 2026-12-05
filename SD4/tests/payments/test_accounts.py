import threading
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from payments_service.app import create_app
from payments_service.repository import MAX_BALANCE_CENTS
from payments_service.settings import Settings

from tests.helpers import USER, FakeBroker


@pytest.fixture
def app(tmp_path):
    return create_app(Settings(tmp_path, "unused", 0.01), FakeBroker())


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


def test_create_account_starts_with_zero_and_is_unique(client):
    reply = client.post("/accounts", headers=USER)
    assert (reply.status_code, reply.json()) == (201, {"user_id": "alice", "balance": "0.00"})
    again = client.post("/accounts", headers=USER)
    assert (again.status_code, again.json()["error"]) == (409, "account_exists")


def test_deposit_and_balance(client):
    client.post("/accounts", headers=USER)
    assert client.post("/accounts/deposit", json={"amount": "500"}, headers=USER).json() == {
        "user_id": "alice",
        "balance": "500.00",
    }
    client.post("/accounts/deposit", json={"amount": "0.10"}, headers=USER)
    client.post("/accounts/deposit", json={"amount": "0.20"}, headers=USER)
    assert client.get("/accounts/balance", headers=USER).json()["balance"] == "500.30"


def test_account_must_exist_for_deposit_and_balance(client):
    body = {"amount": "10"}
    deposit = client.post("/accounts/deposit", json=body, headers=USER)
    assert (deposit.status_code, deposit.json()["error"]) == (404, "no_account")
    assert client.get("/accounts/balance", headers=USER).status_code == 404
    assert client.get("/nowhere", headers=USER).json()["error"] == "not_found"


@pytest.mark.parametrize("amount", ["0", "-1", "1.001", "abc", "", None])
def test_invalid_deposit_is_rejected(client, amount):
    client.post("/accounts", headers=USER)
    reply = client.post("/accounts/deposit", json={"amount": amount}, headers=USER)
    assert reply.status_code == 422
    assert client.get("/accounts/balance", headers=USER).json()["balance"] == "0.00"


def test_user_id_header_is_required(client):
    assert client.post("/accounts").status_code == 422
    assert client.get("/accounts/balance", headers={"X-User-Id": "a/b"}).status_code == 422


def test_accounts_are_separate(client):
    bob = {"X-User-Id": "bob"}
    client.post("/accounts", headers=USER)
    client.post("/accounts", headers=bob)
    client.post("/accounts/deposit", json={"amount": "7"}, headers=bob)
    assert client.get("/accounts/balance", headers=USER).json()["balance"] == "0.00"
    assert client.get("/accounts/balance", headers=bob).json()["balance"] == "7.00"


def run_in_threads(count: int, job) -> None:
    threads = [threading.Thread(target=job, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def test_parallel_deposits_lose_nothing(app):
    repository = app.state.repository
    repository.create_account("alice")
    run_in_threads(40, lambda _: [repository.deposit("alice", 100) for _ in range(5)])
    assert repository.balance("alice") == 40 * 5 * 100


def test_parallel_charges_never_overdraw(app):
    """20 заказов по 10 ₽ на счёте с 100 ₽, обрабатываются в 8 потоках: ровно 10 успешных."""
    repository = app.state.repository
    repository.create_account("alice")
    repository.deposit("alice", 10_000)
    for n in range(20):
        body = b'{"order_id": "o%d", "user_id": "alice", "amount_cents": 1000}' % n
        repository.receive(f"m{n}", body)

    def worker(_):
        while repository.process_next():
            pass

    run_in_threads(8, worker)
    results = [e.body for e in repository.pending_events(100)]
    assert len(results) == 20
    assert sum(b'"success": true' in body for body in results) == 10
    assert repository.balance("alice") == 0


def test_parallel_deposits_and_charges_keep_the_books_balanced(app):
    repository = app.state.repository
    repository.create_account("alice")
    repository.deposit("alice", 5_000)
    for n in range(10):
        repository.receive(
            f"m{n}", b'{"order_id": "o%d", "user_id": "alice", "amount_cents": 500}' % n
        )

    def worker(i):
        if i % 2:
            for _ in range(10):
                repository.deposit("alice", 100)
        else:
            while repository.process_next():
                pass

    run_in_threads(8, worker)
    assert repository.balance("alice") == Decimal("5000") + 4 * 10 * 100 - 10 * 500


def test_deposit_beyond_the_balance_limit_is_rejected(client, app):
    client.post("/accounts", headers=USER)
    app.state.repository.deposit("alice", MAX_BALANCE_CENTS - 100)
    ok = client.post("/accounts/deposit", json={"amount": "1.00"}, headers=USER)
    assert ok.json()["balance"] == "10000000000000.00"
    too_much = client.post("/accounts/deposit", json={"amount": "0.01"}, headers=USER)
    assert (too_much.status_code, too_much.json()["error"]) == (422, "balance_limit")
    assert client.get("/accounts/balance", headers=USER).json()["balance"] == "10000000000000.00"


def test_user_id_must_be_ascii(client):
    assert client.post("/accounts", headers={"X-User-Id": "é".encode("latin-1")}).status_code == 422
