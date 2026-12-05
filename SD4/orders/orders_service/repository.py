"""Заказы и outbox. Заказ и событие «оплатить» пишутся одной транзакцией."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .db import connect, init_schema, transaction
from .messages import PAYMENT_REQUESTED, payment_requested

NEW, FINISHED, CANCELLED = "NEW", "FINISHED", "CANCELLED"

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    description TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('NEW', 'FINISHED', 'CANCELLED')),
    failure_reason TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_by_user ON orders (user_id, created_at);
CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    routing_key TEXT NOT NULL,
    body BLOB NOT NULL,
    published_at TEXT
);
"""


@dataclass(frozen=True)
class Order:
    order_id: str
    user_id: str
    amount_cents: int
    description: str
    status: str
    failure_reason: str | None
    created_at: str


@dataclass(frozen=True)
class OutboxEvent:
    message_id: str
    routing_key: str
    body: bytes


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _order(row) -> Order:
    return Order(
        order_id=row["id"],
        user_id=row["user_id"],
        amount_cents=row["amount_cents"],
        description=row["description"],
        status=row["status"],
        failure_reason=row["failure_reason"],
        created_at=row["created_at"],
    )


class OrderRepository:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self._path = data_dir / "orders.db"
        init_schema(self._path, SCHEMA)

    def create(self, user_id: str, amount_cents: int, description: str) -> Order:
        order_id = uuid.uuid4().hex
        created_at = _now()
        with transaction(self._path) as db:
            db.execute(
                "INSERT INTO orders (id, user_id, amount_cents, description, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (order_id, user_id, amount_cents, description, NEW, created_at),
            )
            # Та же транзакция: либо есть и заказ, и событие, либо нет ни того ни другого.
            db.execute(
                "INSERT INTO outbox (message_id, routing_key, body) VALUES (?, ?, ?)",
                (
                    uuid.uuid4().hex,
                    PAYMENT_REQUESTED,
                    payment_requested(order_id, user_id, amount_cents),
                ),
            )
        return Order(order_id, user_id, amount_cents, description, NEW, None, created_at)

    def list_for(self, user_id: str) -> list[Order]:
        db = connect(self._path)
        try:
            rows = db.execute(
                "SELECT * FROM orders WHERE user_id = ? ORDER BY created_at, rowid", (user_id,)
            ).fetchall()
        finally:
            db.close()
        return [_order(row) for row in rows]

    def get(self, user_id: str, order_id: str) -> Order | None:
        """Чужой заказ неотличим от несуществующего: пользователь видит только свои."""
        db = connect(self._path)
        try:
            row = db.execute(
                "SELECT * FROM orders WHERE id = ? AND user_id = ?", (order_id, user_id)
            ).fetchone()
        finally:
            db.close()
        return _order(row) if row else None

    def apply_payment_result(self, order_id: str, success: bool, reason: str | None) -> bool:
        """Переводит NEW в итоговый статус. Повтор и неизвестный заказ — ничего не меняют.

        Операция идемпотентна сама по себе (условие status = 'NEW'), поэтому отдельный inbox
        здесь не нужен: ТЗ прямо разрешает его не делать.
        """
        status = FINISHED if success else CANCELLED
        with transaction(self._path) as db:
            changed = db.execute(
                "UPDATE orders SET status = ?, failure_reason = ? WHERE id = ? AND status = ?",
                (status, None if success else reason, order_id, NEW),
            ).rowcount
        return changed == 1

    def pending_events(self, limit: int = 50) -> list[OutboxEvent]:
        db = connect(self._path)
        try:
            rows = db.execute(
                "SELECT message_id, routing_key, body FROM outbox"
                " WHERE published_at IS NULL ORDER BY seq LIMIT ?",
                (limit,),
            ).fetchall()
        finally:
            db.close()
        return [OutboxEvent(row["message_id"], row["routing_key"], row["body"]) for row in rows]

    def mark_published(self, message_id: str) -> None:
        with transaction(self._path) as db:
            db.execute(
                "UPDATE outbox SET published_at = ? WHERE message_id = ?", (_now(), message_id)
            )

    def pending_count(self) -> int:
        db = connect(self._path)
        try:
            return db.execute("SELECT COUNT(*) FROM outbox WHERE published_at IS NULL").fetchone()[
                0
            ]
        finally:
            db.close()
