"""A6.6 · The token keys of the service, and changing them: python -m training.day06.keys"""

import argparse
import os
import re
from datetime import timedelta
from typing import Final

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from training.day05.anchors import as_text, key_id_of, public_keys_in, utc_now, with_an_end
from training.day05.trusted_keys import PublicKey, TrustedKey

SIGNING_KEY: Final = "APPROVAL_SIGNING_KEY"
PUBLIC_KEYS: Final = "APPROVAL_PUBLIC_KEYS"
TIME_TO_RESTART: Final = timedelta(minutes=5)
CLOCKS_DIFFER_BY: Final = timedelta(minutes=1)


def signing_key() -> Ed25519PrivateKey:
    text = os.environ.get(SIGNING_KEY, "")
    if re.fullmatch(r"[0-9a-fA-F]{64}", text) is None:
        raise ValueError(
            f"{SIGNING_KEY} must be 64 hex digits: export {SIGNING_KEY}=$(openssl rand -hex 32)"
        )
    return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(text))


def trusted_keys(signing: Ed25519PrivateKey) -> dict[str, PublicKey]:
    if PUBLIC_KEYS in os.environ:
        return public_keys_in(PUBLIC_KEYS)
    public_key = signing.public_key()
    return {key_id_of(public_key): public_key}


def changed_keys(*, has_leaked: bool) -> tuple[Ed25519PrivateKey, list[PublicKey]]:
    old = trusted_keys(signing_key())
    if has_leaked:
        old.pop(key_id_of(signing_key().public_key()), None)
    now, new = utc_now(), Ed25519PrivateKey.generate()
    kept = [with_an_end(key, now, now + TIME_TO_RESTART) for key in old.values()]
    return new, [*kept, TrustedKey(new.public_key(), now - CLOCKS_DIFFER_BY)]


def main() -> None:
    parser = argparse.ArgumentParser(description="Print a new signing key and the keys to trust.")
    parser.add_argument("--leaked", action="store_true", help="stop trusting the present key")
    options = parser.parse_args()
    try:
        new, trusted = changed_keys(has_leaked=options.leaked)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print(f"export {SIGNING_KEY}={new.private_bytes_raw().hex()}")
    print(f"export {PUBLIC_KEYS}={','.join(as_text(key) for key in trusted)}")


if __name__ == "__main__":
    main()
