CREATE TABLE IF NOT EXISTS dinner_slots (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    starts_at DATETIME NOT NULL,
    capacity INT UNSIGNED NOT NULL,
    confirmed_count INT UNSIGNED NOT NULL DEFAULT 0,
    next_waitlist_order BIGINT UNSIGNED NOT NULL DEFAULT 1,
    UNIQUE KEY uq_dinner_slots_starts_at (starts_at),
    CHECK (capacity > 0),
    CHECK (confirmed_count <= capacity),
    CHECK (next_waitlist_order > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS reservations (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    slot_id BIGINT UNSIGNED NOT NULL,
    customer_name VARCHAR(120) NOT NULL,
    status ENUM('confirmed', 'waitlisted', 'cancelled') NOT NULL,
    waitlist_order BIGINT UNSIGNED NULL,
    idempotency_key VARBINARY(255) NULL,
    created_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
        ON UPDATE CURRENT_TIMESTAMP(6),
    CONSTRAINT fk_reservations_slot FOREIGN KEY (slot_id) REFERENCES dinner_slots (id),
    UNIQUE KEY uq_reservations_slot_waitlist_order (slot_id, waitlist_order),
    UNIQUE KEY uq_reservations_idempotency_key (idempotency_key),
    KEY ix_reservations_active_waitlist (slot_id, status, waitlist_order)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
