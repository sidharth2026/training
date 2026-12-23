"""A3.6 · The outbox: events saved with the order, and the relay that publishes them."""

import psycopg
from psycopg.types.json import Jsonb

from training.day02.transactions import Conn
from training.day03.broker import Broker, Event, TableBroker
from training.day03.config import bookshop_dsn

ORDER_PLACED = "order_placed"


def add_order_placed(conn: Conn, order_id: int, book_id: str, quantity: int) -> None:
    payload = {"order_id": order_id, "book_id": book_id, "quantity": quantity}
    conn.execute(
        "INSERT INTO outbox (type, payload) VALUES (%s, %s)", (ORDER_PLACED, Jsonb(payload))
    )


def relay(dsn: str, broker: Broker, *, limit: int = 100, stuck_after_s: float = 30.0) -> int:
    published = 0
    position = 0
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT set_config('idle_in_transaction_session_timeout', %s, false)",
            (f"{round(stuck_after_s * 1000)}ms",),
        )
        while published < limit:
            sent = _publish_next(conn, broker, position)
            if sent is None:
                break
            position = sent
            published += 1
    return published


def _publish_next(conn: Conn, broker: Broker, after: int) -> int | None:
    with conn.transaction():
        row = conn.execute(
            "SELECT position, event_id, type, payload FROM outbox"
            " WHERE published_at IS NULL AND position > %s"
            " ORDER BY position LIMIT 1 FOR UPDATE SKIP LOCKED",
            (after,),
        ).fetchone()
        if row is None:
            return None
        position, *event = row
        broker.publish(Event(*event))
        conn.execute("UPDATE outbox SET published_at = now() WHERE position = %s", (position,))
        return int(position)


def main() -> None:
    dsn = bookshop_dsn()
    print(f"published {relay(dsn, TableBroker(dsn))}")


if __name__ == "__main__":
    main()
