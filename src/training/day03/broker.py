"""A3.6 · A message broker, played by a table with connections of its own."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol

import psycopg
from psycopg.types.json import Jsonb

from training.day02.transactions import Conn


@dataclass(frozen=True, slots=True)
class Event:
    event_id: uuid.UUID
    type: str
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Message:
    message_id: int
    event: Event


class Broker(Protocol):
    def publish(self, event: Event) -> None: ...

    def receive(self, limit: int) -> list[Message]: ...

    def acknowledge(self, message_id: int) -> None: ...


class TableBroker:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def publish(self, event: Event) -> None:
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO broker_messages (event_id, type, payload) VALUES (%s, %s, %s)",
                (event.event_id, event.type, Jsonb(event.payload)),
            )

    def receive(self, limit: int) -> list[Message]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT message_id, event_id, type, payload FROM broker_messages"
                " WHERE acknowledged_at IS NULL ORDER BY message_id LIMIT %s",
                (limit,),
            ).fetchall()
        return [Message(message_id, Event(*event)) for message_id, *event in rows]

    def acknowledge(self, message_id: int) -> None:
        with self._connection() as conn:
            conn.execute(
                "UPDATE broker_messages SET acknowledged_at = now()"
                " WHERE message_id = %s AND acknowledged_at IS NULL",
                (message_id,),
            )

    @contextmanager
    def _connection(self) -> Iterator[Conn]:
        with psycopg.connect(self._dsn, connect_timeout=5) as conn:
            conn.execute("SET LOCAL statement_timeout = '5s'")
            yield conn
