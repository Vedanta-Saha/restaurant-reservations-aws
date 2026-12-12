import base64
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "reservations"))

import app
from db import IdempotencyConflict


class ReservationsApiTests(unittest.TestCase):
    def setUp(self):
        self.context = SimpleNamespace(aws_request_id="test")
        self.connection_patch = patch.object(app.pymysql, "connect")
        self.connect = self.connection_patch.start()
        self.addCleanup(self.connection_patch.stop)
        self.connection = self.connect.return_value.__enter__.return_value
        self.environment_patch = patch.dict(
            app.os.environ,
            {"DB_HOST": "localhost", "DB_USER": "test", "DB_PASSWORD": "test"},
        )
        self.environment_patch.start()
        self.addCleanup(self.environment_patch.stop)

    def booking(self, **overrides):
        event = {
            "routeKey": "POST /reservations",
            "body": json.dumps({"slot_id": 1, "customer_name": " Asha "}),
            "headers": {"Idempotency-Key": "booking-123"},
        }
        event.update(overrides)
        return event

    def cancellation(self, reservation_id="1"):
        return {
            "routeKey": "DELETE /reservations/{reservation_id}",
            "pathParameters": {"reservation_id": reservation_id},
        }

    def test_key_is_passed_as_bytes_and_name_is_normalized(self):
        with patch.object(app, "book_table", return_value={"reservation_id": 7}) as book:
            result = app.handler(self.booking(), self.context)
        self.assertEqual(result["statusCode"], 201)
        book.assert_called_once_with(self.connection, 1, "Asha", b"booking-123")

    def test_legacy_booking_without_key_still_works(self):
        with patch.object(app, "book_table", return_value={}) as book:
            app.handler(self.booking(headers=None), self.context)
        book.assert_called_once_with(self.connection, 1, "Asha", None)

    def test_base64_and_case_insensitive_header(self):
        encoded = base64.b64encode(self.booking()["body"].encode()).decode()
        with patch.object(app, "book_table", return_value={}) as book:
            result = app.handler(
                self.booking(body=encoded, isBase64Encoded=True, headers={"IDEMPOTENCY-KEY": "key"}),
                self.context,
            )
        self.assertEqual(result["statusCode"], 201)
        book.assert_called_once_with(self.connection, 1, "Asha", b"key")

    def test_invalid_keys_are_rejected_before_connecting(self):
        for key in ("", "two words", "x" * 256, "café", "a\nb", None):
            with self.subTest(key=key):
                result = app.handler(self.booking(headers={"idempotency-key": key}), self.context)
                self.assertEqual(result["statusCode"], 400)
        self.connect.assert_not_called()

    def test_bad_booking_payloads_are_rejected(self):
        bodies = ["{", "[]", "null", '{"slot_id":true,"customer_name":"A"}',
                  '{"slot_id":1,"customer_name":" "}',
                  '{"slot_id":18446744073709551616,"customer_name":"A"}']
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(app.handler(self.booking(body=body), self.context)["statusCode"], 400)
        self.connect.assert_not_called()

    def test_key_conflict_returns_409(self):
        with patch.object(app, "book_table", side_effect=IdempotencyConflict("Key conflict")):
            result = app.handler(self.booking(), self.context)
        self.assertEqual(result["statusCode"], 409)

    def test_cancellation_without_a_body(self):
        saved = {"reservation_id": 1, "slot_id": 2, "status": "cancelled"}
        with patch.object(app, "cancel_reservation", return_value=saved) as cancel:
            result = app.handler(self.cancellation(), self.context)
        cancel.assert_called_once_with(self.connection, 1)
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(json.loads(result["body"]), saved)

    def test_invalid_reservation_ids_are_rejected(self):
        for value in ("0", "-1", "abc", "1.0", "18446744073709551616", "١", "1" * 100, None):
            with self.subTest(value=value):
                self.assertEqual(app.handler(self.cancellation(value), self.context)["statusCode"], 400)
        self.connect.assert_not_called()

    def test_missing_entities_return_404(self):
        with patch.object(app, "book_table", side_effect=LookupError("Dinner slot not found")):
            self.assertEqual(app.handler(self.booking(), self.context)["statusCode"], 404)
        with patch.object(app, "cancel_reservation", side_effect=LookupError("Reservation not found")):
            self.assertEqual(app.handler(self.cancellation(), self.context)["statusCode"], 404)

    def test_health_and_unknown_routes_do_not_connect(self):
        self.assertEqual(app.handler({"routeKey": "GET /health"}, self.context)["statusCode"], 200)
        self.assertEqual(app.handler({"routeKey": "PATCH /reservations"}, self.context)["statusCode"], 404)
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
