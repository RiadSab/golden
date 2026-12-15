"""Accès aux données. PostgresRepository en production, InMemoryRepository pour les tests."""

import logging
import threading
from datetime import datetime, timezone
from typing import Protocol

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .models import Item, ItemIn

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id          SERIAL PRIMARY KEY,
    name        VARCHAR(100)     NOT NULL,
    description VARCHAR(1000)    NOT NULL DEFAULT '',
    quantity    INTEGER          NOT NULL DEFAULT 0 CHECK (quantity >= 0),
    price       DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (price >= 0),
    created_at  TIMESTAMPTZ      NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ      NOT NULL DEFAULT now()
)
"""

COLUMNS = "id, name, description, quantity, price, created_at, updated_at"


class ItemRepository(Protocol):
    def ping(self) -> bool: ...
    def list(self) -> list[Item]: ...
    def get(self, item_id: int) -> Item | None: ...
    def create(self, data: ItemIn) -> Item: ...
    def update(self, item_id: int, data: ItemIn) -> Item | None: ...
    def delete(self, item_id: int) -> bool: ...
    def close(self) -> None: ...


class PostgresRepository:
    def __init__(self, database_url: str) -> None:
        # open=True sans wait : l'API démarre même si la base n'est pas encore prête.
        self._pool = ConnectionPool(
            database_url,
            min_size=1,
            max_size=10,
            kwargs={"row_factory": dict_row},
            open=True,
        )
        self._schema_ready = False
        self._lock = threading.Lock()
        try:
            self._ensure_schema()
        except Exception as exc:  # la base peut démarrer après l'API
            log.warning("Base injoignable au démarrage, table créée plus tard : %s", exc)

    def _ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with self._lock:
            if self._schema_ready:
                return
            with self._pool.connection(timeout=5) as conn:
                conn.execute(SCHEMA)
            self._schema_ready = True
            log.info("Table items prête")

    def _conn(self):
        self._ensure_schema()
        return self._pool.connection(timeout=5)

    def ping(self) -> bool:
        try:
            with self._conn() as conn:
                conn.execute("SELECT 1")
            return True
        except Exception as exc:
            log.error("Health check base KO : %s", exc)
            return False

    def list(self) -> list[Item]:
        with self._conn() as conn:
            rows = conn.execute(f"SELECT {COLUMNS} FROM items ORDER BY id").fetchall()
        return [Item(**r) for r in rows]

    def get(self, item_id: int) -> Item | None:
        with self._conn() as conn:
            row = conn.execute(f"SELECT {COLUMNS} FROM items WHERE id = %s", (item_id,)).fetchone()
        return Item(**row) if row else None

    def create(self, data: ItemIn) -> Item:
        with self._conn() as conn:
            row = conn.execute(
                f"""INSERT INTO items (name, description, quantity, price)
                    VALUES (%s, %s, %s, %s) RETURNING {COLUMNS}""",
                (data.name, data.description, data.quantity, data.price),
            ).fetchone()
        return Item(**row)

    def update(self, item_id: int, data: ItemIn) -> Item | None:
        with self._conn() as conn:
            row = conn.execute(
                f"""UPDATE items
                    SET name = %s, description = %s, quantity = %s, price = %s, updated_at = now()
                    WHERE id = %s RETURNING {COLUMNS}""",
                (data.name, data.description, data.quantity, data.price, item_id),
            ).fetchone()
        return Item(**row) if row else None

    def delete(self, item_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM items WHERE id = %s", (item_id,))
            return cur.rowcount > 0

    def close(self) -> None:
        self._pool.close()


class InMemoryRepository:
    """Implémentation sans base, utilisée par les tests unitaires."""

    def __init__(self) -> None:
        self._items: dict[int, Item] = {}
        self._next_id = 1
        self.healthy = True

    def ping(self) -> bool:
        return self.healthy

    def list(self) -> list[Item]:
        return [self._items[k] for k in sorted(self._items)]

    def get(self, item_id: int) -> Item | None:
        return self._items.get(item_id)

    def create(self, data: ItemIn) -> Item:
        now = datetime.now(timezone.utc)
        item = Item(id=self._next_id, created_at=now, updated_at=now, **data.model_dump())
        self._items[item.id] = item
        self._next_id += 1
        return item

    def update(self, item_id: int, data: ItemIn) -> Item | None:
        old = self._items.get(item_id)
        if old is None:
            return None
        item = Item(
            id=item_id,
            created_at=old.created_at,
            updated_at=datetime.now(timezone.utc),
            **data.model_dump(),
        )
        self._items[item_id] = item
        return item

    def delete(self, item_id: int) -> bool:
        return self._items.pop(item_id, None) is not None

    def close(self) -> None:
        pass
