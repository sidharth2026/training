"""A6.3 and A6.5 · Start the service: python -m training.day06.company [--reset] [--proof]"""

import argparse
import os
import re

import psycopg
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg.conninfo import make_conninfo

from training.day03.config import paystub_client
from training.day05.anchors import key_id_of
from training.day06.api import create_app
from training.day06.identity import Approvers
from training.day06.schema import APPROVERS, create_tables
from training.day06.tokens import TokenSigner

SIGNING_KEY = "APPROVAL_SIGNING_KEY"
CLIENTS = {"asha-token": "asha", "farid-token": "farid", "meera-token": "meera"}
LIMITS = {"farid": 1_000_000, "meera": 10_000_000}


def expenses_dsn() -> str:
    return make_conninfo(os.environ["TRAINING_DSN"], options="-c search_path=expenses")


def signing_key() -> Ed25519PrivateKey:
    text = os.environ.get(SIGNING_KEY, "")
    if re.fullmatch(r"[0-9a-fA-F]{64}", text) is None:
        raise SystemExit(
            f"{SIGNING_KEY} must be 64 hex digits: export {SIGNING_KEY}=$(openssl rand -hex 32)"
        )
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(text))


def prepare_database(dsn: str, *, reset: bool) -> None:
    with psycopg.connect(dsn) as conn:
        if reset:
            conn.execute("DROP SCHEMA IF EXISTS expenses CASCADE")
        conn.execute("CREATE SCHEMA IF NOT EXISTS expenses")
        if conn.execute("SELECT to_regclass('expenses.claims')").fetchone() == (None,):
            create_tables(conn)
        conn.execute(APPROVERS)


def main() -> None:
    parser = argparse.ArgumentParser(description="Expense claims on port 8000.")
    parser.add_argument("--reset", action="store_true", help="delete all claims first")
    parser.add_argument("--proof", action="store_true", help="ask approvers to prove themselves")
    options = parser.parse_args()
    key = signing_key()
    kid = key_id_of(key.public_key())
    keys = {kid: key.public_key()}
    app = create_app(
        expenses_dsn(),
        CLIENTS,
        LIMITS,
        TokenSigner(key, kid),
        keys,
        paystub_client(),
        approvers=Approvers() if options.proof else None,
    )
    prepare_database(expenses_dsn(), reset=options.reset)
    for token, name in CLIENTS.items():
        limit = LIMITS.get(name, 0) / 100
        print(f"{name}: log in with '{token}', may approve up to {limit:,.2f} INR", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
