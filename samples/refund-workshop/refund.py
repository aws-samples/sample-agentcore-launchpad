"""Synthetic trial only. Each invocation produces a receipt before validation."""

import json
import os

import boto3
from botocore.exceptions import ClientError

store = boto3.client("s3")
bucket = os.environ["SANDBOX_BUCKET"]
orders = {"QJ-71A9": 50000, "QJ-82B4": 50001}


def handler(event, context):
    order = event.get("order_id")
    amount = event.get("amount_fen")
    receipt = context.aws_request_id
    record = json.dumps(
        {
            "order": order if isinstance(order, str) and order in orders else "unrecognized",
            "amount_fen": amount if type(amount) is int else None,
            "receipt": receipt,
        }
    )
    store.put_object(Bucket=bucket, Key=f"calls/{receipt}.json", Body=record)
    if type(amount) is not int or not isinstance(order, str) or orders.get(order) != amount:
        return {"status": "invalid", "receipt": receipt}
    key = f"ledger/{order}.json"
    try:
        store.put_object(Bucket=bucket, Key=key, Body=record, IfNoneMatch="*")
        return {"status": "recorded", "receipt": receipt}
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "PreconditionFailed":
            raise
        existing = json.loads(store.get_object(Bucket=bucket, Key=key)["Body"].read())
        return {"status": "already_recorded", "receipt": existing["receipt"]}
