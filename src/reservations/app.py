import base64
import json
import os
import ssl
from pathlib import Path

import pymysql

from db import IdempotencyConflict, book_table, cancel_reservation


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def booking_input(event):
    try:
        raw_body = event.get("body") or ""
        if event.get("isBase64Encoded"):
            raw_body = base64.b64decode(raw_body, validate=True)
        body = json.loads(raw_body)
    except ValueError:
        raise ValueError("Send a valid JSON object") from None

    if not isinstance(body, dict):
        raise ValueError("Send a valid JSON object")

    slot_id = body.get("slot_id")
    customer_name = body.get("customer_name")

    if type(slot_id) is not int or not 1 <= slot_id <= 2**64 - 1:
        raise ValueError("slot_id must be a positive integer")

    if not isinstance(customer_name, str) or not 1 <= len(customer_name.strip()) <= 120:
        raise ValueError("customer_name must be 1 to 120 characters")

    headers = {name.lower(): value for name, value in (event.get("headers") or {}).items()}
    idempotency_key = None
    if "idempotency-key" in headers:
        key = headers["idempotency-key"]
        if (
            not isinstance(key, str)
            or not 1 <= len(key) <= 255
            or not all("!" <= char <= "~" for char in key)
        ):
            raise ValueError("Idempotency-Key must be 1 to 255 printable ASCII characters without spaces")
        idempotency_key = key.encode("ascii")
    return slot_id, customer_name.strip(), idempotency_key


def handler(event, context):
    route = event.get("routeKey")

    if route == "GET /health":
        print(f"Health check invoked. Request ID: {context.aws_request_id}")
        return response(200, {"status": "ok"})

    if route not in ("POST /reservations", "DELETE /reservations/{reservation_id}"):
        return response(404, {"error": "Route not found"})

    try:
        if route == "POST /reservations":
            slot_id, customer_name, idempotency_key = booking_input(event)
        else:
            raw_id = (event.get("pathParameters") or {}).get("reservation_id", "")
            if (
                not isinstance(raw_id, str)
                or not 1 <= len(raw_id) <= 20
                or not raw_id.isascii()
                or not raw_id.isdecimal()
            ):
                raise ValueError("reservation_id must be a positive integer")
            reservation_id = int(raw_id)
            if not 1 <= reservation_id <= 2**64 - 1:
                raise ValueError("reservation_id must be a positive integer")
    except ValueError as error:
        return response(400, {"error": str(error)})

    certificate = Path(__file__).with_name("global-bundle.pem")
    tls = ssl.create_default_context(cafile=str(certificate))

    with pymysql.connect(
        host=os.environ["DB_HOST"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database="reservations",
        ssl=tls,
        autocommit=False,
        connect_timeout=5,
    ) as connection:
        try:
            if route == "POST /reservations":
                reservation = book_table(connection, slot_id, customer_name, idempotency_key)
            else:
                return response(200, cancel_reservation(connection, reservation_id))
        except LookupError as error:
            return response(404, {"error": str(error)})
        except IdempotencyConflict as error:
            return response(409, {"error": str(error)})

    return response(201, reservation)
