"""A5.7 · Anchors in an object store that refuses to delete them."""

import hashlib
import os
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from training.day05.anchors import Anchor, anchor_line, read_anchor_line, utc_now

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

URL: Final = "ANCHOR_STORE_URL"
USER: Final = "ANCHOR_STORE_USER"
PASSWORD: Final = "ANCHOR_STORE_PASSWORD"
LOCK: Final = "COMPLIANCE"
VERSIONS_AT_A_TIME = 1000


class StoreProblem(OSError):
    pass


@dataclass(frozen=True, slots=True)
class LockedStore:
    client: "S3Client"
    bucket: str
    keep_for: timedelta
    prefix: str = "anchors/"

    def create(self) -> None:
        with _store_problems():
            self.client.create_bucket(Bucket=self.bucket, ObjectLockEnabledForBucket=True)

    def write(self, anchors: Iterable[Anchor], *, clock: Callable[[], datetime] = utc_now) -> None:
        there = set(self._lines())
        for line in dict.fromkeys(anchor_line(anchor) for anchor in anchors):
            if line not in there:
                self._write_line(line, clock().replace(microsecond=0) + self.keep_for)

    def read(self) -> list[Anchor]:
        anchors = [read_anchor_line(line) for line in self._lines()]
        if not anchors:
            raise ValueError(f"the object store has no anchors in {self.bucket}")
        return anchors

    def key_of(self, line: bytes) -> str:
        return f"{self.prefix}{hashlib.sha256(line).hexdigest()}.json"

    def _write_line(self, line: bytes, until: datetime) -> None:
        key = self.key_of(line)
        with _store_problems():
            version = self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=line,
                ObjectLockMode=LOCK,
                ObjectLockRetainUntilDate=until,
            )["VersionId"]
            stored = self.client.head_object(Bucket=self.bucket, Key=key, VersionId=version)
        is_locked = stored.get("ObjectLockMode") == LOCK
        if not is_locked or stored["ObjectLockRetainUntilDate"] < until:
            raise StoreProblem("the object store took an anchor but did not lock it")

    def _lines(self) -> Iterator[bytes]:
        with _store_problems():
            pages = self.client.get_paginator("list_object_versions").paginate(
                Bucket=self.bucket,
                Prefix=self.prefix,
                PaginationConfig={"PageSize": VERSIONS_AT_A_TIME},
            )
            for page in pages:
                for version in page.get("Versions", []):
                    key, version_id = version["Key"], version["VersionId"]
                    line = self.client.get_object(
                        Bucket=self.bucket, Key=key, VersionId=version_id
                    )["Body"].read()
                    if self.key_of(line) != key:
                        raise ValueError(f"{key} has a version that is not the anchor of its name")
                    yield line


def store_from_environment(bucket: str, keep_for: timedelta) -> LockedStore:
    url, user, password = (os.environ.get(name) for name in (URL, USER, PASSWORD))
    if not (url and user and password):
        raise ValueError(f"{URL}, {USER} and {PASSWORD} must be set")
    client = boto3.client(
        "s3",
        endpoint_url=url,
        aws_access_key_id=user,
        aws_secret_access_key=password,
        region_name="us-east-1",
        config=Config(
            connect_timeout=3,
            read_timeout=10,
            retries={"total_max_attempts": 3},
            s3={"addressing_style": "path"},
        ),
    )
    return LockedStore(client, bucket, keep_for)


@contextmanager
def _store_problems() -> Iterator[None]:
    try:
        yield
    except (BotoCoreError, ClientError) as error:
        raise StoreProblem(f"the object store: {error}") from error
