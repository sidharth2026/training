"""A3.7 · Deleting old idempotency keys, except those whose loss could cost money."""

import argparse
from datetime import timedelta

import psycopg

from training.day03.config import bookshop_dsn


def expire_keys(dsn: str, *, older_than: timedelta, batch: int = 1000) -> int:
    if older_than <= timedelta(0):
        raise ValueError(f"older_than must be above zero, not {older_than}")
    if batch < 1:
        raise ValueError(f"batch must be at least 1, not {batch}")
    deleted = 0
    with psycopg.connect(dsn, autocommit=True) as conn:
        row = conn.execute("SELECT now(), '-infinity'::timestamptz::text").fetchone()
        assert row is not None
        started, reached = row
        while True:
            rows = conn.execute(
                "WITH expired AS MATERIALIZED ("
                " SELECT k.client_id, k.key FROM idempotency_keys AS k"
                " JOIN orders AS o ON o.order_id = (k.response_body ->> 'order_id')::bigint"
                " WHERE k.created_at < %(started)s::timestamptz - %(older_than)s::interval"
                " AND k.created_at >= %(reached)s::timestamptz"
                " AND k.response_code IS NOT NULL AND o.payment_key IS NULL"
                " ORDER BY k.created_at LIMIT %(batch)s FOR UPDATE OF k SKIP LOCKED)"
                " DELETE FROM idempotency_keys AS k USING expired AS e"
                " WHERE k.client_id = e.client_id AND k.key = e.key RETURNING k.created_at",
                {"started": started, "older_than": older_than, "reached": reached, "batch": batch},
            ).fetchall()
            if not rows:
                return deleted
            deleted += len(rows)
            reached = max(created_at for (created_at,) in rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Delete old idempotency keys: one run.")
    parser.add_argument("--older-than-days", type=int, required=True, metavar="DAYS")
    days: int = parser.parse_args().older_than_days
    if days < 1:
        parser.error("--older-than-days must be at least 1")
    print(f"deleted {expire_keys(bookshop_dsn(), older_than=timedelta(days=days))}")


if __name__ == "__main__":
    main()
