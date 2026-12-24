"""One-off provisioning: bucket, CORS, event rule and the fault-injection proxy."""
import json
import time
import urllib.error
import urllib.request

from botocore.exceptions import ClientError

from .storage import BUCKET, s3

ARN = "arn:rustfs:sqs:us-east-1:primary:webhook"


def retry(step, attempts=30):
    for attempt in range(attempts):
        try:
            return step()
        except Exception as e:
            if attempt == attempts - 1:
                raise
            print(f"waiting: {e}")
            time.sleep(2)


def create_bucket():
    try:
        s3.create_bucket(Bucket=BUCKET)
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
            raise


def configure_bucket():
    s3.put_bucket_cors(
        Bucket=BUCKET,
        CORSConfiguration={"CORSRules": [{
            "AllowedOrigins": ["http://localhost:8000"],
            "AllowedMethods": ["PUT", "GET", "HEAD"],
            "AllowedHeaders": ["*"],
            "ExposeHeaders": ["ETag"],
        }]},
    )
    s3.put_bucket_notification_configuration(
        Bucket=BUCKET,
        NotificationConfiguration={"QueueConfigurations": [
            {"Id": "api", "QueueArn": ARN, "Events": ["s3:ObjectCreated:*"]}
        ]},
    )


def create_proxy():
    body = json.dumps({"name": "s3", "listen": "0.0.0.0:9000", "upstream": "storage:9000"})
    try:
        urllib.request.urlopen("http://toxiproxy:8474/proxies", body.encode(), timeout=5)
    except urllib.error.HTTPError as e:
        if e.code != 409:  # already exists
            raise


if __name__ == "__main__":
    retry(create_bucket)
    retry(configure_bucket)
    retry(create_proxy)
    print("setup complete")
