"""A6.5 · Enrol an approver by hand, or show their code: python -m training.day06.enrol --help"""

import argparse
import binascii
import getpass
from base64 import b32decode

import psycopg
from pydantic import SecretStr

from training.day05.anchors import utc_now
from training.day06.company import expenses_dsn, prepare_database
from training.day06.identity import (
    INTERVAL_S,
    Approvers,
    address_for_an_app,
    code_for,
    interval_at,
)


def enrol(name: str) -> None:
    password = SecretStr(getpass.getpass(f"New password for {name}: "))
    if getpass.getpass("Once more: ") != password.get_secret_value():
        raise SystemExit("the two passwords are not the same")
    prepare_database(expenses_dsn(), reset=False)
    with psycopg.connect(expenses_dsn(), autocommit=True) as conn:
        try:
            secret = Approvers().enrol(conn, name, password)
        except ValueError as error:
            raise SystemExit(str(error)) from None
    print("Shown once. Add it to an authenticator app, or keep the part after 'secret=':")
    print(address_for_an_app(name, secret))


def show_code() -> None:
    try:
        secret = b32decode(getpass.getpass("Secret: ").strip())
    except binascii.Error:
        raise SystemExit("that is not a secret") from None
    now = utc_now()
    left = INTERVAL_S - int(now.timestamp()) % INTERVAL_S
    print(f"{code_for(secret, interval_at(now))}, for another {left} seconds")


def main() -> None:
    parser = argparse.ArgumentParser(description="Approvers of the expense service.")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("name", nargs="?", help="enrol this approver")
    what.add_argument("--code", action="store_true", help="show the code for a secret")
    options = parser.parse_args()
    if options.code:
        show_code()
    else:
        enrol(options.name)


if __name__ == "__main__":
    main()
