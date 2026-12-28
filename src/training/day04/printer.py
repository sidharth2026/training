"""A4.6 · A pretend ticket printer that refuses out-of-date workers."""

import threading
from dataclasses import dataclass


class StaleToken(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Ticket:
    event_id: int
    token: int
    holder: str


class TicketPrinter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._highest_seen: dict[int, int] = {}
        self._printed: list[Ticket] = []

    @property
    def printed(self) -> list[Ticket]:
        with self._lock:
            return list(self._printed)

    def print_ticket(self, event_id: int, token: int, holder: str) -> Ticket:
        with self._lock:
            highest = self._highest_seen.get(event_id)
            if highest is not None and token <= highest:
                raise StaleToken(f"event {event_id}: token {token} is not above {highest}")
            self._highest_seen[event_id] = token
            ticket = Ticket(event_id, token, holder)
            self._printed.append(ticket)
            return ticket
