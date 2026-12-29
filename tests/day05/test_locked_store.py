"""A5.7: tests against a real object store that locks what is written to it."""

import json
import os
import socket
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from training.day02.transactions import Conn
from training.day05 import locked_store
from training.day05.anchors import Anchor, Checked, Signer, anchor_all, anchor_line, check_all
from training.day05.canonical import JsonValue
from training.day05.locked_store import LockedStore, StoreProblem, store_from_environment
from training.day05.register import ChainBroken, Head, append, hash_entry

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

URL = os.environ.get("TRAINING_STORE_URL", "http://127.0.0.1:8333")
BUCKET = "test-anchors"
UNLOCKED_BUCKET = "test-anchors-without-locks"
KEEP_FOR = timedelta(seconds=60)
LEFTOVERS_ARE_OLDER_THAN = timedelta(minutes=10)
TEN = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)


def client_of(user: str, url: str = URL) -> "S3Client":
    return boto3.client(
        "s3",
        endpoint_url=url,
        aws_access_key_id=user,
        aws_secret_access_key=f"training-{user}",
        region_name="us-east-1",
        config=Config(
            connect_timeout=2,
            read_timeout=10,
            retries={"total_max_attempts": 1},
            s3={"addressing_style": "path"},
        ),
    )


def remove_leftovers(admin: "S3Client", bucket: str) -> None:
    before = datetime.now(UTC) - LEFTOVERS_ARE_OLDER_THAN
    for page in admin.get_paginator("list_object_versions").paginate(Bucket=bucket):
        for version in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
            if version["LastModified"] < before:
                admin.delete_object(
                    Bucket=bucket, Key=version["Key"], VersionId=version["VersionId"]
                )


@pytest.fixture(scope="session")
def store_admin() -> "S3Client":
    host, port = URL.removeprefix("http://").split(":")
    try:
        socket.create_connection((host, int(port)), timeout=1).close()
    except OSError:
        pytest.skip("no object store: docker compose -f compose.store.yaml up -d --wait")
    client = client_of("admin")
    there = {bucket["Name"] for bucket in client.list_buckets()["Buckets"]}
    for bucket, is_locking in ((BUCKET, True), (UNLOCKED_BUCKET, False)):
        if bucket in there:
            remove_leftovers(client, bucket)
        else:
            client.create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=is_locking)
    return client


@pytest.fixture
def store(store_admin: "S3Client") -> LockedStore:
    return LockedStore(client_of("anchorer"), BUCKET, KEEP_FOR, f"{uuid.uuid4().hex}/")


@pytest.fixture
def signer() -> Signer:
    return Signer(Ed25519PrivateKey.generate())


@pytest.fixture
def anchor(signer: Signer) -> Anchor:
    return signer.sign("class-7b", Head(20, bytes(range(32))), TEN)


def versions(client: "S3Client", store: LockedStore) -> list[tuple[str, str]]:
    listed = client.list_object_versions(Bucket=store.bucket, Prefix=store.prefix)
    return [(one["Key"], one["VersionId"]) for one in listed.get("Versions", [])]


def error_code(call: Callable[[], object]) -> str:
    with pytest.raises(ClientError) as caught:
        call()
    return caught.value.response["Error"]["Code"]


def test_what_is_written_can_be_read(store: LockedStore, signer: Signer) -> None:
    anchors = [
        signer.sign(name, Head(seq, bytes([seq]) * 32), TEN)
        for name in ("class-7b", "class 8 é", "../x\n")
        for seq in (1, 2)
    ]
    store.write(anchors)
    assert sorted(store.read(), key=repr) == sorted(anchors, key=repr)


@pytest.mark.parametrize("user", ["anchorer", "admin"])
@pytest.mark.parametrize("bypass", [False, True])
def test_the_store_refuses_to_delete_an_anchor(
    store: LockedStore, anchor: Anchor, user: str, bypass: bool
) -> None:
    store.write([anchor])
    client = client_of(user)
    [(key, version)] = versions(client, store)
    refused = error_code(
        lambda: client.delete_object(
            Bucket=BUCKET, Key=key, VersionId=version, BypassGovernanceRetention=bypass
        )
    )
    assert refused == "AccessDenied"
    assert store.read() == [anchor]


@pytest.mark.parametrize("user", ["anchorer", "admin"])
def test_the_store_refuses_to_overwrite_an_anchor(
    store: LockedStore, signer: Signer, anchor: Anchor, user: str
) -> None:
    store.write([anchor])
    client = client_of(user)
    [(key, version)] = versions(client, store)
    forged = anchor_line(signer.sign("class-7b", Head(20, bytes(32)), TEN))
    refused = error_code(
        lambda: client.put_object(Bucket=BUCKET, Key=key, Body=forged, IfNoneMatch="*")
    )
    assert refused == "PreconditionFailed"
    client.put_object(Bucket=BUCKET, Key=key, Body=forged)
    first = client.get_object(Bucket=BUCKET, Key=key, VersionId=version)
    assert first["Body"].read() == anchor_line(anchor)
    assert client.get_object(Bucket=BUCKET, Key=key)["Body"].read() == forged
    with pytest.raises(ValueError, match="not the anchor of its name"):
        store.read()


@pytest.mark.parametrize(
    ("mode", "change"),
    [
        ("COMPLIANCE", -timedelta(seconds=30)),
        ("GOVERNANCE", -timedelta(seconds=30)),
        ("GOVERNANCE", timedelta(0)),
    ],
)
def test_the_administrator_cannot_weaken_the_lock(
    store_admin: "S3Client", store: LockedStore, anchor: Anchor, mode: Any, change: timedelta
) -> None:
    store.write([anchor])
    [(key, version)] = versions(store_admin, store)
    lock = store_admin.get_object_retention(Bucket=BUCKET, Key=key, VersionId=version)["Retention"]
    assert lock["Mode"] == "COMPLIANCE"
    refused = error_code(
        lambda: store_admin.put_object_retention(
            Bucket=BUCKET,
            Key=key,
            VersionId=version,
            Retention={"Mode": mode, "RetainUntilDate": lock["RetainUntilDate"] + change},
            BypassGovernanceRetention=True,
        )
    )
    assert refused == "AccessDenied"


@pytest.mark.demonstration
def test_governance_gives_way_to_the_administrator(
    store_admin: "S3Client", store: LockedStore, anchor: Anchor
) -> None:
    line = anchor_line(anchor)
    key = store.key_of(line)
    version = store.client.put_object(
        Bucket=BUCKET,
        Key=key,
        Body=line,
        ObjectLockMode="GOVERNANCE",
        ObjectLockRetainUntilDate=datetime.now(UTC) + KEEP_FOR,
    )["VersionId"]
    version_of_it: Any = {"Bucket": BUCKET, "Key": key, "VersionId": version}
    for client in (store.client, store_admin):
        assert error_code(partial(client.delete_object, **version_of_it)) == "AccessDenied"
    assert store.read() == [anchor]
    store_admin.delete_object(
        Bucket=BUCKET, Key=key, VersionId=version, BypassGovernanceRetention=True
    )
    assert versions(store_admin, store) == []


@pytest.mark.demonstration
def test_the_lock_ends_with_its_period(
    store_admin: "S3Client", store: LockedStore, anchor: Anchor
) -> None:
    short = LockedStore(store.client, BUCKET, timedelta(seconds=3), store.prefix)
    short.write([anchor])
    [(key, version)] = versions(store_admin, store)
    time.sleep(4.5)
    store_admin.delete_object(Bucket=BUCKET, Key=key, VersionId=version)
    assert versions(store_admin, store) == []


def test_a_deletion_without_a_version_hides_nothing(store: LockedStore, anchor: Anchor) -> None:
    store.write([anchor])
    [(key, _)] = versions(store.client, store)
    store.client.delete_object(Bucket=BUCKET, Key=key)
    seen = store.client.list_objects_v2(Bucket=BUCKET, Prefix=store.prefix)
    assert seen["KeyCount"] == 0
    assert store.read() == [anchor]


def test_an_anchor_is_written_once(store: LockedStore, signer: Signer, anchor: Anchor) -> None:
    other = signer.sign("class-7b", Head(21, bytes(32)), TEN)
    store.write([anchor, anchor])
    store.write([anchor, other])
    store.write([])
    assert len(versions(store.client, store)) == 2


def test_a_new_store_locks_and_is_never_created_twice(store_admin: "S3Client") -> None:
    new = LockedStore(store_admin, f"test-new-{uuid.uuid4().hex[:12]}", KEEP_FOR)
    new.create()
    try:
        found = store_admin.get_object_lock_configuration(Bucket=new.bucket)
        assert found["ObjectLockConfiguration"]["ObjectLockEnabled"] == "Enabled"
        with pytest.raises(StoreProblem):
            new.create()
    finally:
        store_admin.delete_bucket(Bucket=new.bucket)


def test_the_anchor_is_locked_until_the_end_of_the_period(
    store: LockedStore, anchor: Anchor
) -> None:
    now = datetime.now(UTC)
    store.write([anchor], clock=lambda: now)
    [(key, version)] = versions(store.client, store)
    stored = store.client.head_object(Bucket=BUCKET, Key=key, VersionId=version)
    assert stored["ObjectLockMode"] == "COMPLIANCE"
    assert stored["ObjectLockRetainUntilDate"] == now.replace(microsecond=0) + KEEP_FOR


def test_the_period_of_each_anchor_begins_when_it_is_written(
    store: LockedStore, signer: Signer
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    times = iter([now, now + timedelta(seconds=20)])
    anchors = [signer.sign("class-7b", Head(seq, bytes(32)), TEN) for seq in (1, 2)]
    store.write(anchors, clock=lambda: next(times))
    ends = {
        store.client.head_object(Bucket=BUCKET, Key=key, VersionId=version)[
            "ObjectLockRetainUntilDate"
        ]
        for key, version in versions(store.client, store)
    }
    assert ends == {now + KEEP_FOR, now + KEEP_FOR + timedelta(seconds=20)}


def test_all_pages_of_a_long_list_are_read(
    monkeypatch: pytest.MonkeyPatch, store: LockedStore, signer: Signer
) -> None:
    monkeypatch.setattr(locked_store, "VERSIONS_AT_A_TIME", 2)
    anchors = [signer.sign("class-7b", Head(seq, bytes(32)), TEN) for seq in range(1, 8)]
    store.write(anchors)
    assert {anchor.seq for anchor in store.read()} == set(range(1, 8))


def test_a_store_that_does_not_lock_is_noticed(
    monkeypatch: pytest.MonkeyPatch, store: LockedStore, anchor: Anchor
) -> None:
    unlocked = LockedStore(store.client, UNLOCKED_BUCKET, KEEP_FOR, store.prefix)
    with pytest.raises(StoreProblem):
        unlocked.write([anchor])
    put = store.client.put_object

    def put_without_lock(**wanted: Any) -> object:
        return put(Bucket=wanted["Bucket"], Key=wanted["Key"], Body=wanted["Body"])

    def put_with_a_short_lock(**wanted: Any) -> object:
        sooner = wanted["ObjectLockRetainUntilDate"] - timedelta(seconds=10)
        return put(**{**wanted, "ObjectLockRetainUntilDate": sooner})

    for number, careless in enumerate((put_without_lock, put_with_a_short_lock)):
        monkeypatch.setattr(store.client, "put_object", careless)
        elsewhere = LockedStore(store.client, BUCKET, KEEP_FOR, f"{store.prefix}{number}/")
        with pytest.raises(StoreProblem, match="did not lock it"):
            elsewhere.write([anchor])


def test_what_is_not_an_anchor_is_an_alarm(store: LockedStore, anchor: Anchor) -> None:
    store.write([anchor])
    junk = b"not an anchor\n"
    store.client.put_object(Bucket=BUCKET, Key=store.key_of(junk), Body=junk)
    with pytest.raises(ValueError, match="not an anchor"):
        store.read()


def test_an_empty_or_missing_store_is_not_a_good_answer(store: LockedStore) -> None:
    with pytest.raises(ValueError, match="no anchors"):
        store.read()
    with pytest.raises(StoreProblem):
        LockedStore(store.client, "test-no-such-bucket", KEEP_FOR).read()
    with pytest.raises(StoreProblem):
        LockedStore(client_of("anchorer", "http://127.0.0.1:9"), BUCKET, KEEP_FOR).read()


@pytest.fixture
def register(observer: Conn) -> Iterator[Conn]:
    for number in range(1, 5):
        append(observer, "class-7b", {"student": f"s{number}", "marks": 40 + number})
    yield observer


def test_the_store_finds_what_the_table_no_longer_shows(
    register: Conn, store: LockedStore, signer: Signer
) -> None:
    keys = {signer.key_id: signer.public_key}
    store.write(anchor_all(register, signer, keys).good)
    previous = bytes(32)
    for seq in range(1, 5):
        payload: JsonValue = {"student": f"s{seq}", "marks": 99}
        entry_hash = hash_entry("class-7b", seq, previous, payload)
        register.execute(
            "UPDATE register_entries SET payload = %s, prev_hash = %s, entry_hash = %s"
            " WHERE seq = %s",
            (json.dumps(payload), previous, entry_hash, seq),
        )
        previous = entry_hash
    register.execute("UPDATE register_heads SET head_hash = %s", (previous,))
    register.execute("DELETE FROM register_anchors")
    assert check_all(register, [], keys)["class-7b"] == Checked(Head(4, previous), 0)
    assert isinstance(check_all(register, store.read(), keys)["class-7b"], ChainBroken)


def test_the_store_comes_from_its_own_variables_only(monkeypatch: pytest.MonkeyPatch) -> None:
    names = ("ANCHOR_STORE_URL", "ANCHOR_STORE_USER", "ANCHOR_STORE_PASSWORD")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "somebody-else")
    for name in names:
        for each in names:
            monkeypatch.setenv(each, "http://127.0.0.1:9")
        monkeypatch.delenv(name)
        with pytest.raises(ValueError, match="must be set"):
            store_from_environment(BUCKET, KEEP_FOR)
    for each in names:
        monkeypatch.setenv(each, "http://127.0.0.1:9")
    store = store_from_environment(BUCKET, KEEP_FOR)
    assert store.client.meta.endpoint_url == "http://127.0.0.1:9"
