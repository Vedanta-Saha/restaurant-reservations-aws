"""Opt-in InnoDB regressions against the local Compose database, never AWS."""

import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4
from unittest.mock import patch

import pymysql
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "reservations"))
from db import IdempotencyConflict, book_table, cancel_reservation


@unittest.skipUnless(os.environ.get("RUN_MYSQL_TESTS") == "1", "Set RUN_MYSQL_TESTS=1 for local InnoDB tests")
class MySqlLifecycleTests(unittest.TestCase):
    def connect(self):
        return pymysql.connect(**self.options)

    def setUp(self):
        load_dotenv(ROOT / ".env")
        self.options = {
            "host": os.environ["DB_HOST"], "port": int(os.environ["DB_PORT"]),
            "user": os.environ["DB_USER"], "password": os.environ["DB_PASSWORD"],
            "database": os.environ["DB_NAME"], "autocommit": False,
            "connect_timeout": 5,
        }
        if self.options["host"] not in ("127.0.0.1", "localhost"):
            raise RuntimeError("These tests only support the local development database")
        self.slots = []
        self.addCleanup(self.clean_up)
        with self.connect() as connection:
            with connection.cursor() as cursor:
                for statement in (ROOT / "sql" / "schema.sql").read_text().split(";"):
                    if statement.strip():
                        cursor.execute(statement)
            connection.commit()
        self.slot_id = self.new_slot()

    def new_slot(self, capacity=2):
        starts_at = datetime(2200, 1, 1) + timedelta(microseconds=uuid4().int % (36500 * 86400 * 1000000))
        with self.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("INSERT INTO dinner_slots (starts_at, capacity) VALUES (%s, %s)", (starts_at, capacity))
                slot_id = cursor.lastrowid
            connection.commit()
        self.slots.append(slot_id)
        return slot_id

    def clean_up(self):
        if not self.slots:
            return
        with self.connect() as connection:
            with connection.cursor() as cursor:
                for slot_id in self.slots:
                    cursor.execute("DELETE FROM reservations WHERE slot_id = %s", (slot_id,))
                    cursor.execute("DELETE FROM dinner_slots WHERE id = %s", (slot_id,))
            connection.commit()

    def book(self, name="Asha", key=None, slot_id=None):
        with self.connect() as connection:
            return book_table(connection, slot_id or self.slot_id, name, key)

    def cancel(self, reservation):
        with self.connect() as connection:
            return cancel_reservation(connection, reservation["reservation_id"])

    def snapshot(self, slot_id=None):
        with self.connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT confirmed_count, next_waitlist_order FROM dinner_slots WHERE id = %s", (slot_id or self.slot_id,))
                counters = cursor.fetchone()
                cursor.execute("SELECT id, status, waitlist_order FROM reservations WHERE slot_id = %s ORDER BY id", (slot_id or self.slot_id,))
                return counters, cursor.fetchall()

    def test_matching_retry_and_conflicting_payload(self):
        key = uuid4().hex.encode()
        first = self.book(key=key)
        self.assertEqual(self.book(key=key), first)
        with self.assertRaises(IdempotencyConflict):
            self.book(name="Different", key=key)
        with self.assertRaises(IdempotencyConflict):
            self.book(key=key, slot_id=self.new_slot())
        self.assertEqual(self.snapshot()[0], (1, 1))
        self.assertEqual(len(self.snapshot()[1]), 1)

    def test_concurrent_matching_retries_only_consume_one_place(self):
        key = uuid4().hex.encode()
        barrier = Barrier(8)

        def retry(_):
            barrier.wait(timeout=15)
            return self.book(key=key)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(retry, range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(self.snapshot()[0], (1, 1))
        self.assertEqual(len(self.snapshot()[1]), 1)

    def test_concurrent_same_key_on_different_slots_rolls_back_loser(self):
        key = uuid4().hex.encode()
        second_slot = self.new_slot()
        barrier = Barrier(2)

        def attempt(slot):
            barrier.wait(timeout=15)
            try:
                return self.book(key=key, slot_id=slot)
            except IdempotencyConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (self.slot_id, second_slot)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(self.snapshot()[0][0] + self.snapshot(second_slot)[0][0], 1)

    def test_cancellation_promotes_oldest_active_waiter_once(self):
        confirmed = self.book()
        self.book("Second")
        cancelled_waiter = self.book("Waiter 1")
        key = uuid4().hex.encode()
        promoted = self.book("Waiter 2", key)
        self.cancel(cancelled_waiter)
        result = self.cancel(confirmed)
        self.assertEqual(self.cancel(confirmed), result)
        counters, rows = self.snapshot()
        statuses = {row[0]: row[1] for row in rows}
        self.assertEqual(counters, (2, 3))
        self.assertEqual(statuses[promoted["reservation_id"]], "confirmed")
        self.assertEqual(statuses[cancelled_waiter["reservation_id"]], "cancelled")
        self.assertEqual(self.book("Waiter 2", key), promoted)

    def test_retry_after_cancellation_does_not_rebook(self):
        key = uuid4().hex.encode()
        first = self.book(key=key)
        self.cancel(first)
        self.assertEqual(self.book(key=key), first)
        self.assertEqual(self.snapshot()[0], (0, 1))
        self.assertEqual(len(self.snapshot()[1]), 1)

    def test_concurrent_cancellation_promotes_only_one_waiter(self):
        first = self.book()
        self.book("Second")
        self.book("Waiter 1")
        self.book("Waiter 2")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.cancel(first), range(8)))
        self.assertTrue(all(result == results[0] for result in results))
        counters, rows = self.snapshot()
        self.assertEqual(counters, (2, 3))
        self.assertEqual(sum(row[1] == "confirmed" for row in rows), 2)
        self.assertEqual(sum(row[1] == "waitlisted" for row in rows), 1)

    def test_booking_racing_cancellation_cannot_jump_waitlist(self):
        first = self.book()
        self.book("Second")
        waiting = self.book("Waiting")
        with ThreadPoolExecutor(max_workers=2) as pool:
            cancelling = pool.submit(self.cancel, first)
            booking = pool.submit(self.book, "New arrival")
            cancelling.result()
            arrival = booking.result()
        counters, rows = self.snapshot()
        statuses = {row[0]: row[1] for row in rows}
        self.assertEqual(counters[0], 2)
        self.assertEqual(statuses[waiting["reservation_id"]], "confirmed")
        self.assertEqual(arrival["status"], "waitlisted")

    def test_missing_reservation_changes_nothing(self):
        with self.connect() as connection:
            with self.assertRaises(LookupError):
                cancel_reservation(connection, 2**64 - 1)
        self.assertEqual(self.snapshot()[0], (0, 1))

    def test_failed_insert_does_not_consume_capacity(self):
        execute = pymysql.cursors.Cursor.execute

        def fail_insert(cursor, query, args=None):
            if "INSERT INTO reservations" in query:
                raise RuntimeError("Simulated insert failure")
            return execute(cursor, query, args)

        with patch.object(pymysql.cursors.Cursor, "execute", fail_insert):
            with self.assertRaises(RuntimeError):
                self.book(key=uuid4().hex.encode())
        self.assertEqual(self.snapshot(), ((0, 1), ()))

    def test_failed_cancellation_rolls_back_promotion(self):
        first = self.book()
        self.book("Second")
        self.book("Waiting")
        before = self.snapshot()
        execute = pymysql.cursors.Cursor.execute

        def fail_cancel(cursor, query, args=None):
            if "SET status = 'cancelled'" in query:
                raise RuntimeError("Simulated cancellation failure")
            return execute(cursor, query, args)

        with patch.object(pymysql.cursors.Cursor, "execute", fail_cancel):
            with self.assertRaises(RuntimeError):
                self.cancel(first)
        self.assertEqual(self.snapshot(), before)

    def test_original_burst_still_confirms_100_and_waitlists_20(self):
        slot_id = self.new_slot(100)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda n: self.book(str(n), slot_id=slot_id), range(120)))
        self.assertEqual(sum(result["status"] == "confirmed" for result in results), 100)
        self.assertEqual(sorted(result["queue_number"] for result in results if result["status"] == "waitlisted"), list(range(1, 21)))
        self.assertEqual(self.snapshot(slot_id)[0], (100, 21))


if __name__ == "__main__":
    unittest.main()
