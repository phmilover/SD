"""Счета, inbox, платежи и outbox. Всё меняется транзакциями SQLite (BEGIN IMMEDIATE)."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .db import connect, init_schema, transaction
from .messages import (
    NO_ACCOUNT,
    NO_FUNDS,
    PAYMENT_RESULT,
    PaymentRequest,
    PoisonMessageError,
    parse_payment_request,
    payment_result,
    result_message_id,
)

MAX_BALANCE_CENTS = 10**15  # далеко от предела 64-битного целого в SQLite

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    user_id TEXT PRIMARY KEY,
    balance_cents INTEGER NOT NULL DEFAULT 0
        CHECK (typeof(balance_cents) = 'integer' AND balance_cents >= 0)
);
CREATE TABLE IF NOT EXISTS inbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    body BLOB NOT NULL,
    received_at TEXT NOT NULL,
    processed_at TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS payments (
    order_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    success INTEGER NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    routing_key TEXT NOT NULL,
    body BLOB NOT NULL,
    published_at TEXT
);
"""


class AccountExistsError(Exception):
    pass


class AccountNotFoundError(Exception):
    pass


class BalanceLimitError(Exception):
    pass


@dataclass(frozen=True)
class OutboxEvent:
    message_id: str
    routing_key: str
    body: bytes


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class PaymentRepository:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self._path = data_dir / "payments.db"
        init_schema(self._path, SCHEMA)

    # --- счета (синхронные сценарии) -------------------------------------------------------

    def create_account(self, user_id: str) -> None:
        """Один счёт на пользователя: повторное создание — AccountExistsError."""
        try:
            with transaction(self._path) as db:
                db.execute("INSERT INTO accounts (user_id) VALUES (?)", (user_id,))
        except sqlite3.IntegrityError as error:
            raise AccountExistsError(user_id) from error

    def deposit(self, user_id: str, amount_cents: int) -> int:
        """Атомарный «balance = balance + x» в самой БД: чтения и записи в коде нет, а значит,
        параллельные пополнения не теряют друг друга."""
        with transaction(self._path) as db:
            changed = db.execute(
                "UPDATE accounts SET balance_cents = balance_cents + ?"
                " WHERE user_id = ? AND balance_cents <= ?",
                (amount_cents, user_id, MAX_BALANCE_CENTS - amount_cents),
            ).rowcount
            if changed == 0:
                self._balance(db, user_id)  # нет счёта — AccountNotFoundError
                raise BalanceLimitError(user_id)
            return self._balance(db, user_id)

    def balance(self, user_id: str) -> int:
        db = connect(self._path)
        try:
            return self._balance(db, user_id)
        finally:
            db.close()

    @staticmethod
    def _balance(db: sqlite3.Connection, user_id: str) -> int:
        row = db.execute(
            "SELECT balance_cents FROM accounts WHERE user_id = ?", (user_id,)
        ).fetchone()
        if row is None:
            raise AccountNotFoundError(user_id)
        return row["balance_cents"]

    # --- Transactional Inbox -------------------------------------------------------------

    def receive(self, message_id: str, body: bytes) -> bool:
        """Часть 1: сохранить входящее сообщение. False — такой message_id уже был (дубль)."""
        with transaction(self._path) as db:
            added = db.execute(
                "INSERT OR IGNORE INTO inbox (message_id, body, received_at) VALUES (?, ?, ?)",
                (message_id, body, _now()),
            ).rowcount
        return added == 1

    def process_next(self) -> bool:
        """Часть 2: обработать одно сообщение из inbox. False — обрабатывать нечего.

        Списание, запись платежа, событие в outbox и отметка «обработано» — одна транзакция.
        Упали посередине — откатилось всё, сообщение останется необработанным и пройдёт заново.
        """
        with transaction(self._path) as db:
            row = db.execute(
                "SELECT seq, body FROM inbox WHERE processed_at IS NULL ORDER BY seq LIMIT 1"
            ).fetchone()
            if row is None:
                return False
            error = None
            try:
                self._charge(db, parse_payment_request(row["body"]))
            except PoisonMessageError as problem:
                error = str(problem)  # битое сообщение не должно блокировать очередь
            db.execute(
                "UPDATE inbox SET processed_at = ?, error = ? WHERE seq = ?",
                (_now(), error, row["seq"]),
            )
        return True

    def _charge(self, db: sqlite3.Connection, request: PaymentRequest) -> None:
        # Вторая линия защиты от дублей: платёж по заказу один (PRIMARY KEY order_id),
        # даже если то же требование придёт под другим message_id.
        if db.execute("SELECT 1 FROM payments WHERE order_id = ?", (request.order_id,)).fetchone():
            return
        reason = None
        if db.execute("SELECT 1 FROM accounts WHERE user_id = ?", (request.user_id,)).fetchone():
            # Проверка баланса и списание — одна инструкция: параллельные заказы не уведут в минус.
            charged = db.execute(
                "UPDATE accounts SET balance_cents = balance_cents - ?"
                " WHERE user_id = ? AND balance_cents >= ?",
                (request.amount_cents, request.user_id, request.amount_cents),
            ).rowcount
            if charged == 0:
                reason = NO_FUNDS
        else:
            reason = NO_ACCOUNT
        success = reason is None
        db.execute(
            "INSERT INTO payments (order_id, user_id, amount_cents, success, reason, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (request.order_id, request.user_id, request.amount_cents, success, reason, _now()),
        )
        db.execute(
            "INSERT INTO outbox (message_id, routing_key, body) VALUES (?, ?, ?)",
            (
                result_message_id(request.order_id),
                PAYMENT_RESULT,
                payment_result(request.order_id, success, reason),
            ),
        )

    # --- Transactional Outbox ------------------------------------------------------------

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

    def backlog(self) -> dict[str, int]:
        db = connect(self._path)
        try:
            return {
                "inbox_pending": db.execute(
                    "SELECT COUNT(*) FROM inbox WHERE processed_at IS NULL"
                ).fetchone()[0],
                "outbox_pending": db.execute(
                    "SELECT COUNT(*) FROM outbox WHERE published_at IS NULL"
                ).fetchone()[0],
            }
        finally:
            db.close()
