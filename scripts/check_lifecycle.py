"""Verify retries and cancellation through AWS using isolated test slots."""

import argparse
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4

import boto3
from botocore.config import Config

from load_test import invoke_setup, saved_bookings, send_request


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", default="ap-southeast-2")
    parser.add_argument("--stack-name", default="restaurant-reservations-aws")
    args = parser.parse_args()

    session = boto3.Session(region_name=args.region)
    credentials = session.get_credentials().get_frozen_credentials()
    cloudformation = session.client("cloudformation")
    stack = cloudformation.describe_stacks(StackName=args.stack_name)["Stacks"][0]
    outputs = {item["OutputKey"]: item["OutputValue"] for item in stack["Outputs"]}
    url = outputs["HealthUrl"].removesuffix("/health") + "/reservations"
    resource = cloudformation.describe_stack_resource(
        StackName=args.stack_name, LogicalResourceId="DatabaseSetupFunction"
    )
    function_name = resource["StackResourceDetail"]["PhysicalResourceId"]
    client = session.client(
        "lambda",
        config=Config(
            connect_timeout=10, read_timeout=40,
            retries={"total_max_attempts": 1},
        ),
    )

    def create_slot():
        starts_at = datetime(2040, 1, 1, 19) + timedelta(
            seconds=secrets.randbelow(36500 * 86400)
        )
        result = invoke_setup(
            client, function_name, "create_test_slot", starts_at=starts_at.isoformat()
        )
        print(f"Fresh test slot {result['slot_id']} at {starts_at}", flush=True)
        return result["slot_id"]

    def snapshot(slot_id):
        return invoke_setup(client, function_name, "inspect_test_slot", slot_id=slot_id)

    def request(method, body=None, key=None, reservation_id=None):
        target = url if reservation_id is None else f"{url}/{reservation_id}"
        return send_request(target, args.region, credentials, method, body, key)

    slot_id = create_slot()

    def book(number):
        return request("POST", {"slot_id": slot_id, "customer_name": f"Demo {number}"})

    with ThreadPoolExecutor(max_workers=8) as pool:
        replies = list(pool.map(book, range(120)))
    require(all(status == 201 for status, _ in replies), f"Burst failed: {replies}")
    results = [body for _, body in replies]
    require(
        sum(row["status"] == "confirmed" for row in results) == 100,
        "Expected 100 confirmed bookings",
    )
    require(
        sorted(row["queue_number"] for row in results if row["status"] == "waitlisted")
        == list(range(1, 21)),
        "Expected waitlist tickets 1-20",
    )
    require(saved_bookings(client, function_name, slot_id, results), "Burst database mismatch")
    print("PASS: 120 requests -> 100 confirmed, 20 waitlisted", flush=True)

    before = snapshot(slot_id)
    confirmed = [row for row in before["reservations"] if row["status"] == "confirmed"]
    waiting = [row for row in before["reservations"] if row["status"] == "waitlisted"]
    first_waiter = min(waiting, key=lambda row: row["waitlist_order"])
    key = uuid4().hex
    booking = {"slot_id": slot_id, "customer_name": "Retry Demo"}
    with ThreadPoolExecutor(max_workers=8) as pool:
        retries = list(pool.map(lambda _: request("POST", booking, key), range(8)))
    require(all(status == 201 for status, _ in retries), f"Retries failed: {retries}")
    original = retries[0][1]
    require(all(body == original for _, body in retries), "Retry responses differ")
    require(original.get("queue_number") == 21, f"Unexpected retry booking: {original}")
    after_retry = snapshot(slot_id)
    require(len(after_retry["reservations"]) == 121, "Duplicate reservations were saved")
    require(after_retry["slot"]["confirmed_count"] == 100, "Retry changed capacity")
    require(after_retry["slot"]["next_waitlist_order"] == 22, "Retry consumed extra tickets")
    print("PASS: 8 matching requests -> one reservation, ticket 21", flush=True)

    changed = {"slot_id": slot_id, "customer_name": "Different Customer"}
    conflict = request("POST", changed, key)
    require(conflict[0] == 409, f"Expected key conflict: {conflict}")
    require(snapshot(slot_id) == after_retry, "Conflict changed the database")
    print("PASS: different booking with the same key -> 409", flush=True)

    reservation_id = confirmed[0]["reservation_id"]
    cancellation = request("DELETE", reservation_id=reservation_id)
    require(cancellation[0] == 200, f"Cancellation failed: {cancellation}")
    after = snapshot(slot_id)
    statuses = {row["reservation_id"]: row["status"] for row in after["reservations"]}
    require(statuses[reservation_id] == "cancelled", "Booking was not cancelled")
    require(statuses[first_waiter["reservation_id"]] == "confirmed", "First waiter not promoted")
    require(after["slot"]["confirmed_count"] == 100, "Promotion changed capacity")
    require(sum(row["status"] == "waitlisted" for row in after["reservations"]) == 20,
            "Expected 20 active waiters after promotion")
    print("PASS: confirmed cancellation -> first waiter promoted, 100 still confirmed", flush=True)

    require(request("DELETE", reservation_id=reservation_id) == cancellation,
            "Repeated cancellation returned a different result")
    require(snapshot(slot_id) == after, "Repeated cancellation changed the database")
    print("PASS: repeated cancellation -> no extra promotion", flush=True)

    cancelled = request("DELETE", reservation_id=original["reservation_id"])
    require(cancelled[0] == 200, f"Waitlist cancellation failed: {cancelled}")
    final = snapshot(slot_id)
    require(final["slot"]["confirmed_count"] == 100, "Waiter cancellation changed capacity")
    require(sum(row["status"] == "waitlisted" for row in final["reservations"]) == 19,
            "Expected 19 active waiters")
    require(request("POST", booking, key) == (201, original), "Creation replay changed")
    require(snapshot(slot_id) == final, "Retry reactivated a cancelled booking")
    print("PASS: waiter cancellation and booking replay -> no reactivation", flush=True)

    empty_slot = create_slot()
    solo = request("POST", {"slot_id": empty_slot, "customer_name": "Only Customer"})
    require(solo[0] == 201, f"Solo booking failed: {solo}")
    require(request("DELETE", reservation_id=solo[1]["reservation_id"])[0] == 200,
            "Solo cancellation failed")
    require(snapshot(empty_slot)["slot"]["confirmed_count"] == 0, "Place was not freed")
    print("PASS: cancellation with nobody waiting -> place freed", flush=True)
    print("All AWS lifecycle checks passed. Test slots are retained for inspection.")


if __name__ == "__main__":
    main()
