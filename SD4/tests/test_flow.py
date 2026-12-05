"""Сквозные сценарии через gateway: заказ → оплата → статус."""

import pytest

from tests.helpers import USER, FakeBroker, Market


@pytest.fixture
def market(tmp_path) -> Market:
    return Market(tmp_path)


def test_paid_order_is_finished_and_money_debited_once(market):
    market.open_account(deposit="500.00")
    order_id = market.order("199.90")

    created = market.status(order_id)
    assert created["status"] == "NEW"  # оплата ещё не началась
    assert market.balance() == "500.00"

    market.pump()

    assert market.status(order_id)["status"] == "FINISHED"
    assert market.balance() == "300.10"


def test_not_enough_money_cancels_order(market):
    market.open_account(deposit="50.00")
    order_id = market.order("199.90")
    market.pump()
    order = market.status(order_id)
    assert (order["status"], order["failure_reason"]) == ("CANCELLED", "NO_FUNDS")
    assert market.balance() == "50.00"


def test_order_without_account_is_cancelled(market):
    order_id = market.order("10.00")
    market.pump()
    order = market.status(order_id)
    assert (order["status"], order["failure_reason"]) == ("CANCELLED", "NO_ACCOUNT")


def test_balance_covers_only_orders_that_fit(market):
    market.open_account(deposit="100.00")
    ids = [market.order("60.00"), market.order("30.00"), market.order("30.00")]
    market.pump()
    assert [market.status(i)["status"] for i in ids] == ["FINISHED", "FINISHED", "CANCELLED"]
    assert market.balance() == "10.00"


def test_broker_delivers_every_message_twice_money_debited_once(tmp_path):
    market = Market(tmp_path, FakeBroker(duplicate=True))
    market.open_account(deposit="500.00")
    order_id = market.order("199.90")
    market.pump()
    assert market.status(order_id)["status"] == "FINISHED"
    assert market.balance() == "300.10"
    assert market.payments.state.repository.backlog()["inbox_pending"] == 0


def test_same_request_replayed_many_times_debits_once(market):
    market.open_account(deposit="500.00")
    order_id = market.order("100.00")
    market.orders.state.relay.run_once()
    (message,) = market.broker.queues["payment.requested"]
    for _ in range(5):  # брокер доставил то же сообщение пять раз, в том числе после рестартов
        market.broker.queues["payment.requested"].append(message)
    market.pump()
    assert market.balance() == "400.00"
    assert market.status(order_id)["status"] == "FINISHED"


def test_broker_outage_keeps_order_and_delivers_later(market):
    market.open_account(deposit="500.00")
    market.broker.down = True
    order_id = market.order("100.00")  # заказ принимается, даже когда брокера нет
    with pytest.raises(ConnectionError):
        market.pump()
    assert market.status(order_id)["status"] == "NEW"

    market.broker.down = False
    market.pump()
    assert market.status(order_id)["status"] == "FINISHED"
    assert market.balance() == "400.00"


def test_users_do_not_see_each_others_orders_or_money(market):
    bob = {"X-User-Id": "bob"}
    market.open_account(deposit="100.00")
    market.open_account(deposit="10.00", user=bob)
    alice_order = market.order("100.00")
    bob_order = market.order("100.00", user=bob)
    market.pump()

    assert market.status(alice_order)["status"] == "FINISHED"
    assert market.status(bob_order, user=bob)["status"] == "CANCELLED"
    assert market.api.get(f"/orders/{alice_order}", headers=bob).status_code == 404
    assert [o["order_id"] for o in market.api.get("/orders", headers=USER).json()] == [alice_order]
    assert market.balance(user=bob) == "10.00"
