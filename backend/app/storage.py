import os

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

BUCKET = os.environ["S3_BUCKET"]


def _client(endpoint: str):
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        region_name="us-east-1",
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            # Keeps boto3 from adding checksum parameters a browser cannot satisfy.
            request_checksum_calculation="when_required",
        ),
    )


# Server-to-storage traffic goes direct.
s3 = _client(os.environ["S3_INTERNAL_ENDPOINT"])
# Only used to sign URLs: the signature covers the host the browser will call.
signer = _client(os.environ["S3_PUBLIC_ENDPOINT"])


def head(key: str):
    """Object metadata, or None if the object does not exist."""
    try:
        return s3.head_object(Bucket=BUCKET, Key=key)
    except ClientError as e:
        if e.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
            return None
        raise


def list_parts(key: str, upload_id: str) -> list[dict]:
    pages = s3.get_paginator("list_parts").paginate(Bucket=BUCKET, Key=key, UploadId=upload_id)
    return [part for page in pages for part in page.get("Parts", [])]


def abort(key: str, upload_id: str) -> None:
    try:
        s3.abort_multipart_upload(Bucket=BUCKET, Key=key, UploadId=upload_id)
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchUpload":
            raise
