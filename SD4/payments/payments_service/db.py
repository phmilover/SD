"""SQLite: по соединению на операцию, транзакции берут блокировку записи сразу."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=10, isolation_level=None)  # транзакциями управляем сами
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    return db


@contextmanager
def transaction(path: Path) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE: параллельные писатели выстраиваются в очередь, а не теряют обновления."""
    db = connect(path)
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")
    finally:
        db.close()


def init_schema(path: Path, schema: str) -> None:
    db = connect(path)
    try:
        db.executescript(schema)  # сам управляет транзакцией, поэтому без transaction()
    finally:
        db.close()
