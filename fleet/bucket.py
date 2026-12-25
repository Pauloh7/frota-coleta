"""Object storage for the pages the readers refuse (kept.py): S3, or anything that speaks its API.

Off unless `FLEET_S3_BUCKET` is set. The address and the credentials are the ones boto3 itself reads:
`AWS_ENDPOINT_URL_S3` for a server that is not AWS, `AWS_ACCESS_KEY_ID`, a role of the machine, and so on.

The fleet never deletes an object. `fleet bucket` creates the bucket with a rule that does, some days
after each page was written: a page may name people, so none stays for ever.
"""

from __future__ import annotations

import gzip
import zlib
from functools import lru_cache
from typing import Any

SCHEME = "s3://"
PREFIX = "refused/"
RULE = "fleet-refused-pages"


class BucketError(Exception):
    """The bucket did not do what was asked. It never means that the page is not there."""


@lru_cache(maxsize=1)
def client() -> Any:
    import boto3  # here: slow to import, and only the fleets with a bucket need it
    from botocore.config import Config

    # A task waits for this while it is claimed, so a bucket that is down has to fail in seconds.
    config = Config(
        connect_timeout=3,
        read_timeout=10,
        retries={"mode": "standard", "total_max_attempts": 2},
        request_checksum_calculation="when_required",  # the newer checksums are not in every S3-like server
        response_checksum_validation="when_required",
    )
    return boto3.session.Session().client("s3", config=config)


def _call(operation: str, **params: Any) -> Any:
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return getattr(client(), operation)(**params)
    except (BotoCoreError, ClientError, ValueError) as e:  # ValueError: an address that is not one
        raise BucketError(f"{operation} on {params['Bucket']}: {e}") from e


def _code(e: BucketError) -> str:
    return str(getattr(e.__cause__, "response", {}).get("Error", {}).get("Code", ""))


def put(bucket: str, key: str, text: str) -> str:
    """Writes the object and gives its address."""
    body = gzip.compress(text.encode(), mtime=0)
    _call("put_object", Bucket=bucket, Key=key, Body=body, ContentType="application/gzip")
    return f"{SCHEME}{bucket}/{key}"


def get(address: str) -> str | None:
    """The text at the address, or None if the bucket says there is no such object (its days are over)."""
    from botocore.exceptions import BotoCoreError

    bucket, _, key = address.removeprefix(SCHEME).partition("/")
    try:
        body = _call("get_object", Bucket=bucket, Key=key)["Body"].read()
        if not body:
            raise EOFError("empty")  # which gzip takes as an empty text
        return gzip.decompress(body).decode()
    except BucketError as e:
        if _code(e) == "NoSuchKey":  # and not a bare 404, which is also what a missing bucket gives
            return None
        raise
    except (BotoCoreError, OSError, EOFError, zlib.error, UnicodeDecodeError) as e:
        raise BucketError(f"{address} did not come whole: {type(e).__name__}: {e}") from e


def setup(bucket: str, days: int) -> bool:
    """Creates the bucket if there is none, and the rule that empties it. True if it was created."""
    created = False
    try:
        _call("head_bucket", Bucket=bucket)
    except BucketError as e:
        if _code(e) not in ("404", "NoSuchBucket"):
            raise
        region = client().meta.region_name
        # S3 refuses its first region by name: there it is the default.
        where = {} if region == "us-east-1" else {"CreateBucketConfiguration": {"LocationConstraint": region}}
        _call("create_bucket", Bucket=bucket, **where)
        created = True
    # Writing the rules replaces all of them, so the ones of somebody else go along.
    try:
        rules = _call("get_bucket_lifecycle_configuration", Bucket=bucket).get("Rules", [])
    except BucketError as e:
        if _code(e) != "NoSuchLifecycleConfiguration":
            raise
        rules = []
    ours = {"ID": RULE, "Status": "Enabled", "Filter": {"Prefix": PREFIX}, "Expiration": {"Days": days}}
    rules = [rule for rule in rules if rule.get("ID") != RULE] + [ours]
    _call("put_bucket_lifecycle_configuration", Bucket=bucket, LifecycleConfiguration={"Rules": rules})
    return created
