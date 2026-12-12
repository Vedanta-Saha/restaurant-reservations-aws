import argparse
import json
import secrets
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from faker import Faker


def invoke_setup(client, function_name, action, **parameters):
    invocation = client.invoke(
        FunctionName=function_name,
        Payload=json.dumps({"action": action, **parameters}).encode("utf-8"),
    )
    with invocation["Payload"] as payload:
        result = json.load(payload)
    if invocation.get("FunctionError"):
        raise RuntimeError(
            f"Setup Lambda failed during {action}: {result.get('errorMessage')}"
        )
    return result


def send_request(url, region, credentials, method, body=None, idempotency_key=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    request = AWSRequest(
        method=method, url=url, data=data, headers=headers
    )
    SigV4Auth(credentials, "execute-api", region).add_auth(request)

    try:
        with urlopen(Request(url, data, dict(request.headers), method=method), timeout=25) as reply:
            return reply.status, json.load(reply)
    except HTTPError as error:
        with error:
            return error.code, error.read().decode("utf-8", errors="replace")
    except (URLError, TimeoutError, ValueError) as error:
        return None, str(error)


def send_booking(url, region, credentials, booking):
    return send_request(url, region, credentials, "POST", booking)


def saved_bookings(client, function_name, slot_id, results):
    snapshot = invoke_setup(client, function_name, "inspect_test_slot", slot_id=slot_id)
    slot = snapshot["slot"]
    rows = snapshot["reservations"]
    responses = {
        booking["reservation_id"]: (booking["status"], booking.get("queue_number"))
        for booking in results
    }
    saved = {
        row["reservation_id"]: (row["status"], row["waitlist_order"]) for row in rows
    }
    counts = Counter(row["status"] for row in rows)
    print(
        f"MySQL slot {slot_id}: {len(rows)} saved, {counts['confirmed']} confirmed, "
        f"{counts['waitlisted']} waitlisted, counter {slot['confirmed_count']}"
    )
    return (
        len(results) == len(rows)
        and all(booking["slot_id"] == slot_id for booking in results)
        and responses == saved
        and slot["capacity"] == 100
        and slot["confirmed_count"] == counts["confirmed"]
        and slot["next_waitlist_order"] == counts["waitlisted"] + 1
    )


def main():
    parser = argparse.ArgumentParser(description="Test the deployed reservations API")
    parser.add_argument("mode", choices=["smoke", "burst"])
    parser.add_argument("--region", default="ap-southeast-2")
    parser.add_argument("--stack-name", default="restaurant-reservations-aws")
    parser.add_argument("--workers", type=int, choices=range(2, 33), default=8)
    args = parser.parse_args()

    session = boto3.Session(region_name=args.region)
    credentials = session.get_credentials().get_frozen_credentials()
    config = Config(connect_timeout=10, read_timeout=25, retries={"total_max_attempts": 4})
    cloudformation = session.client("cloudformation", config=config)
    stack = cloudformation.describe_stacks(StackName=args.stack_name)["Stacks"][0]
    outputs = {item["OutputKey"]: item["OutputValue"] for item in stack["Outputs"]}
    url = outputs["HealthUrl"].removesuffix("/health") + "/reservations"
    setup = cloudformation.describe_stack_resource(
        StackName=args.stack_name, LogicalResourceId="DatabaseSetupFunction"
    )
    function_name = setup["StackResourceDetail"]["PhysicalResourceId"]
    # A lost invoke response must not trigger a second write.
    client = session.client(
        "lambda",
        config=Config(connect_timeout=10, read_timeout=40, retries={"total_max_attempts": 1}),
    )

    # Use an isolated demo date. A collision fails at the database's unique key.
    starts_at = datetime(2040, 1, 1, 19) + timedelta(days=secrets.randbelow(36500))
    test_slot = invoke_setup(
        client, function_name, "create_test_slot", starts_at=starts_at.isoformat()
    )
    slot_id = test_slot["slot_id"]
    print(f"Fresh test slot {slot_id} at {starts_at}", flush=True)
    fake = Faker()

    if args.mode == "smoke":
        cases = [(slot_id, fake.name()), (slot_id, ""), (2**64 - 1, fake.name())]
        replies = [
            send_booking(
                url, args.region, credentials, {"slot_id": case_slot, "customer_name": name}
            )
            for case_slot, name in cases
        ]
        print(f"HTTP results: {replies}")
        results = [body for status, body in replies if status == 201]
        verified = saved_bookings(client, function_name, slot_id, results)
        passed = (
            [status for status, _ in replies] == [201, 400, 404]
            and results[0]["status"] == "confirmed"
            and verified
        )
    else:
        bookings = [{"slot_id": slot_id, "customer_name": fake.name()} for _ in range(120)]

        def book(booking):
            return send_booking(url, args.region, credentials, booking)

        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            replies = list(executor.map(book, bookings))

        results = [body for status, body in replies if status == 201]
        failures = [(status, body) for status, body in replies if status != 201]
        counts = Counter(booking["status"] for booking in results)
        print(
            f"API: {counts['confirmed']} confirmed, {counts['waitlisted']} waitlisted, "
            f"{len(failures)} unexpected failures across 120 requests ({args.workers} workers)"
        )
        for failure in failures[:5]:
            print(f"Failure: {failure}")
        queue = sorted(booking["queue_number"] for booking in results if booking["status"] == "waitlisted")
        verified = saved_bookings(client, function_name, slot_id, results)
        passed = (
            not failures
            and counts == {"confirmed": 100, "waitlisted": 20}
            and queue == list(range(1, 21))
            and verified
        )

    if not passed:
        raise SystemExit("Verification failed")
    print("Verified matching reservation IDs, statuses, and slot counters in MySQL.")


if __name__ == "__main__":
    main()
