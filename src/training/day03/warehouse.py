"""A3.6 · The warehouse: reserving stock once for every order, however often it is announced."""

import logging

import psycopg
from pydantic import BaseModel, ConfigDict, ValidationError

from training.day02.transactions import Conn
from training.day03.broker import Broker, Event, TableBroker
from training.day03.config import bookshop_dsn
from training.day03.errors import without_data
from training.day03.outbox import ORDER_PLACED

log = logging.getLogger(__name__)


class OrderPlaced(BaseModel):
    model_config = ConfigDict(strict=True)

    order_id: int
    book_id: str
    quantity: int


def consume(dsn: str, broker: Broker, *, limit: int = 100) -> int:
    acknowledged = 0
    with psycopg.connect(dsn, autocommit=True) as conn:
        for message in broker.receive(limit):
            try:
                process_once(conn, message.event)
            except (psycopg.Error, ValidationError) as error:
                if conn.closed:
                    raise
                log.error("message %d failed: %s", message.message_id, without_data(error))
                continue
            broker.acknowledge(message.message_id)
            acknowledged += 1
    return acknowledged


def process_once(conn: Conn, event: Event) -> None:
    with conn.transaction():
        is_new = conn.execute(
            "INSERT INTO inbox (event_id) VALUES (%s) ON CONFLICT DO NOTHING RETURNING event_id",
            (event.event_id,),
        ).fetchone()
        if is_new and event.type == ORDER_PLACED:
            reserve_stock(conn, OrderPlaced.model_validate(event.payload))


def reserve_stock(conn: Conn, order: OrderPlaced) -> None:
    reserved = conn.execute(
        "UPDATE stock SET reserved = reserved + %(quantity)s"
        " WHERE book_id = %(book_id)s AND on_hand - reserved >= %(quantity)s RETURNING book_id",
        {"book_id": order.book_id, "quantity": order.quantity},
    ).fetchone()
    conn.execute(
        "INSERT INTO stock_reservations (order_id, book_id, quantity, status)"
        " VALUES (%s, %s, %s, %s)",
        (order.order_id, order.book_id, order.quantity, "reserved" if reserved else "short"),
    )


def main() -> None:
    dsn = bookshop_dsn()
    logging.basicConfig(level=logging.INFO)
    print(f"acknowledged {consume(dsn, TableBroker(dsn))}")


if __name__ == "__main__":
    main()
