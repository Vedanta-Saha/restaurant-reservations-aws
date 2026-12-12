import os
from datetime import datetime
from pathlib import Path

import mysql.connector
from dotenv import load_dotenv


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    starts_at = datetime(2030, 1, 1, 19, 0)
    capacity = 100

    with mysql.connector.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        database=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        connection_timeout=5,
    ) as connection:
        with connection.cursor() as cursor:
            # Preserve the existing slot and its counters on repeat runs.
            cursor.execute(
                """
                INSERT INTO dinner_slots (starts_at, capacity)
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE id = id
                """,
                (starts_at, capacity),
            )
            cursor.execute(
                """
                SELECT id, starts_at, capacity, confirmed_count, next_waitlist_order
                FROM dinner_slots
                WHERE starts_at = %s
                """,
                (starts_at,),
            )
            slot_id, starts_at, capacity, confirmed_count, next_waitlist_order = cursor.fetchone()
        connection.commit()

    print(
        f"Slot {slot_id} | {starts_at} | capacity {capacity} | "
        f"confirmed {confirmed_count} | next waitlist number {next_waitlist_order}"
    )


if __name__ == "__main__":
    main()
