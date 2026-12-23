"""A3.5 and A3.6 · Describing an error without the data that caused it."""

import psycopg


def without_data(error: Exception) -> str:
    kind = type(error).__name__
    if isinstance(error, psycopg.Error):
        return f"{kind}: {error.diag.message_primary}"
    return kind
