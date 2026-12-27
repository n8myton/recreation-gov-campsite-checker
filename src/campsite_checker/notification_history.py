import json
import logging
import re
from datetime import datetime, timezone
from html import unescape

import boto3
from botocore.exceptions import ClientError


LOG = logging.getLogger(__name__)


def _read(s3, bucket, key):
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response["Error"]["Code"] in ("NoSuchKey", "404", "AccessDenied"):
            return [], {"IfNoneMatch": "*"}
        raise
    return json.loads(obj["Body"].read()), {"IfMatch": obj["ETag"]}


def load_notifications(bucket_name, user_id):
    key = f"users/telegram_{user_id}_notifications.json"
    return _read(boto3.client("s3"), bucket_name, key)[0]


def record_notification(bucket_name, user_id, entry):
    key = f"users/telegram_{user_id}_notifications.json"
    try:
        s3 = boto3.client("s3")
        for _ in range(3):
            entries, condition = _read(s3, bucket_name, key)
            entries = sorted([entry, *entries], key=lambda item: item["timestamp"], reverse=True)[:50]
            try:
                s3.put_object(Bucket=bucket_name, Key=key, Body=json.dumps(entries).encode(),
                              ContentType="application/json", **condition)
                return True
            except ClientError as error:
                if error.response["Error"]["Code"] not in ("PreconditionFailed", "ConditionalRequestConflict", "412", "409"):
                    raise
        LOG.warning("Concurrent writes prevented saving notification for %s", user_id)
    except Exception as error:
        LOG.warning("Could not save notification for %s: %s", user_id, type(error).__name__)
    return False


def notification_entry(kind, title, message):
    link = re.search(r"https://www\.recreation\.gov/[^\s<>\"']+", message)
    return {
        "type": kind, "title": title,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "message": unescape(re.sub(r"<[^>]+>", "", message)),
        "url": unescape(link.group()) if link else None,
    }
