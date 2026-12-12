import pymysql


class IdempotencyConflict(ValueError):
    pass


def reservation_response(reservation_id, slot_id, status, queue_number=None):
    result = {"reservation_id": reservation_id, "slot_id": slot_id, "status": status}
    if queue_number is not None:
        result["queue_number"] = queue_number
    return result


def replay_booking(connection, slot_id, customer_name, idempotency_key):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, slot_id, customer_name, waitlist_order
            FROM reservations WHERE idempotency_key = %s
            """,
            (idempotency_key,),
        )
        saved = cursor.fetchone()
    if saved is None:
        return None
    reservation_id, saved_slot, saved_name, original_queue_number = saved
    if (saved_slot, saved_name) != (slot_id, customer_name):
        raise IdempotencyConflict("Idempotency-Key was already used for a different booking")
    # Keep the original ticket on promotion/cancellation so retries replay creation,
    # not the reservation's later status. Keys are never released for reuse.
    original_status = "confirmed" if original_queue_number is None else "waitlisted"
    return reservation_response(reservation_id, saved_slot, original_status, original_queue_number)


def book_table(connection, slot_id, customer_name, idempotency_key=None):
    try:
        if idempotency_key is not None:
            saved = replay_booking(connection, slot_id, customer_name, idempotency_key)
            # End the read snapshot before taking the slot lock.
            connection.rollback()
            if saved is not None:
                return saved
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT capacity, confirmed_count, next_waitlist_order
                FROM dinner_slots
                WHERE id = %s
                FOR UPDATE
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()
            if slot is None:
                raise LookupError("Dinner slot not found")

            capacity, confirmed_count, next_waitlist_order = slot
            if confirmed_count < capacity:
                status = "confirmed"
                queue_number = None
                cursor.execute(
                    """
                    UPDATE dinner_slots
                    SET confirmed_count = confirmed_count + 1
                    WHERE id = %s
                    """,
                    (slot_id,),
                )
            else:
                status = "waitlisted"
                queue_number = next_waitlist_order
                cursor.execute(
                    """
                    UPDATE dinner_slots
                    SET next_waitlist_order = next_waitlist_order + 1
                    WHERE id = %s
                    """,
                    (slot_id,),
                )

            cursor.execute(
                """
                INSERT INTO reservations
                    (slot_id, customer_name, status, waitlist_order, idempotency_key)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (slot_id, customer_name, status, queue_number, idempotency_key),
            )
            reservation_id = cursor.lastrowid

        connection.commit()
    except pymysql.IntegrityError as error:
        connection.rollback()
        # Another transaction may have committed this key after our first read,
        # even on a different slot. Roll back our counter before replaying it.
        if error.args[0] == 1062 and idempotency_key is not None:
            try:
                saved = replay_booking(connection, slot_id, customer_name, idempotency_key)
            finally:
                connection.rollback()
            if saved is not None:
                return saved
        raise
    except Exception:
        connection.rollback()
        raise

    return reservation_response(reservation_id, slot_id, status, queue_number)


def cancel_reservation(connection, reservation_id):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT slot_id FROM reservations WHERE id = %s", (reservation_id,))
            reservation = cursor.fetchone()
            if reservation is None:
                raise LookupError("Reservation not found")
            slot_id = reservation[0]

            # Booking and cancellation always lock the slot first, then bookings.
            cursor.execute("SELECT id FROM dinner_slots WHERE id = %s FOR UPDATE", (slot_id,))
            cursor.fetchone()
            cursor.execute("SELECT status FROM reservations WHERE id = %s FOR UPDATE", (reservation_id,))
            status = cursor.fetchone()[0]

            if status == "confirmed":
                cursor.execute(
                    """
                    SELECT id FROM reservations
                    WHERE slot_id = %s AND status = 'waitlisted'
                    ORDER BY waitlist_order LIMIT 1 FOR UPDATE
                    """,
                    (slot_id,),
                )
                waiting = cursor.fetchone()
                if waiting is not None:
                    cursor.execute(
                        "UPDATE reservations SET status = 'confirmed' WHERE id = %s",
                        (waiting[0],),
                    )
                else:
                    cursor.execute(
                        "UPDATE dinner_slots SET confirmed_count = confirmed_count - 1 WHERE id = %s",
                        (slot_id,),
                    )

            if status != "cancelled":
                cursor.execute(
                    "UPDATE reservations SET status = 'cancelled' WHERE id = %s",
                    (reservation_id,),
                )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return reservation_response(reservation_id, slot_id, "cancelled")
