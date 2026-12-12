import os
import ssl
from datetime import datetime
from pathlib import Path

import pymysql


def test_slot(connection, cursor, event):
    if event["action"] == "create_test_slot":
        starts_at = datetime.fromisoformat(event["starts_at"])
        if starts_at.tzinfo is not None:
            raise ValueError("Use a dinner slot time without a time zone")
        cursor.execute(
            "INSERT INTO dinner_slots (starts_at, capacity) VALUES (%s, %s)",
            (starts_at, 100),
        )
        slot_id = cursor.lastrowid
        connection.commit()
        return {"slot_id": slot_id}

    slot_id = event["slot_id"]
    cursor.execute(
        """
        SELECT id, capacity, confirmed_count, next_waitlist_order
        FROM dinner_slots WHERE id = %s
        """,
        (slot_id,),
    )
    slot = cursor.fetchone()
    if slot is None:
        raise LookupError("Test slot not found")
    cursor.execute(
        """
        SELECT id AS reservation_id, status, waitlist_order
        FROM reservations WHERE slot_id = %s ORDER BY id
        """,
        (slot_id,),
    )
    return {"slot": slot, "reservations": cursor.fetchall()}


def handler(event, context):
    directory = Path(__file__).resolve().parent
    tls = ssl.create_default_context(cafile=str(directory / "global-bundle.pem"))
    schema = (directory / "schema.sql").read_text(encoding="utf-8")
    starts_at = "2030-01-01 19:00:00"

    with pymysql.connect(
        host=os.environ["DB_HOST"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database="reservations",
        ssl=tls,
        connect_timeout=5,
        cursorclass=pymysql.cursors.DictCursor,
    ) as connection:
        with connection.cursor() as cursor:
            if event.get("action") in ("create_test_slot", "inspect_test_slot"):
                return test_slot(connection, cursor, event)

            for statement in schema.split(";"):
                if statement.strip():
                    cursor.execute(statement)

            cursor.execute(
                """
                INSERT INTO dinner_slots (starts_at, capacity)
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE id = id
                """,
                (starts_at, 100),
            )
            cursor.execute(
                """
                SELECT id, capacity, confirmed_count, next_waitlist_order
                FROM dinner_slots
                WHERE starts_at = %s
                """,
                (starts_at,),
            )
            slot = cursor.fetchone()

            cursor.execute("SELECT COUNT(*) AS total FROM reservations")
            reservation_count = cursor.fetchone()["total"]
            app_password = os.environ["APP_DB_PASSWORD"]

            try:
                cursor.execute(
                    "CREATE USER IF NOT EXISTS 'reservations_app'@'%%' "
                    "IDENTIFIED BY %s REQUIRE SSL",
                    (app_password,),
                )
                cursor.execute(
                    "ALTER USER 'reservations_app'@'%%' "
                    "IDENTIFIED BY %s REQUIRE SSL",
                    (app_password,),
                )
                cursor.execute(
                    "GRANT SELECT, UPDATE ON reservations.dinner_slots "
                    "TO 'reservations_app'@'%'"
                )
                cursor.execute(
                    "GRANT SELECT, INSERT, UPDATE ON reservations.reservations "
                    "TO 'reservations_app'@'%'"
                )
            except pymysql.MySQLError:
                raise RuntimeError("Could not configure the booking database user") from None

        connection.commit()

    with pymysql.connect(
        host=os.environ["DB_HOST"],
        user="reservations_app",
        password=app_password,
        database="reservations",
        ssl=tls,
        connect_timeout=5,
    ) as app_connection:
        with app_connection.cursor() as cursor:
            cursor.execute("SELECT id FROM dinner_slots WHERE id = %s", (slot["id"],))
            if cursor.fetchone() is None:
                raise RuntimeError("Booking user could not find the seeded slot")

    return {
        "slot": slot,
        "reservation_count": reservation_count,
        "booking_user_verified": True,
    }
