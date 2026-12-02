ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_payment_method_check;
ALTER TABLE orders ADD CONSTRAINT orders_payment_method_check
    CHECK (payment_method IN ('cash_on_delivery', 'razorpay'));

CREATE TABLE IF NOT EXISTS payment_transactions (
    id uuid PRIMARY KEY,
    order_id uuid NOT NULL UNIQUE REFERENCES orders(id) ON DELETE CASCADE,
    provider text NOT NULL CHECK (provider = 'razorpay'),
    provider_order_id text NOT NULL UNIQUE,
    provider_payment_id text UNIQUE,
    amount_paise bigint NOT NULL CHECK (amount_paise > 0),
    currency char(3) NOT NULL DEFAULT 'INR',
    status text NOT NULL CHECK (status IN ('created', 'captured', 'failed', 'refunded')),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS payment_transactions_status_idx
    ON payment_transactions(status, updated_at DESC);

CREATE TABLE IF NOT EXISTS payment_webhook_events (
    event_id text PRIMARY KEY,
    event_type text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    processed_at timestamptz
);

CREATE TABLE IF NOT EXISTS driver_live_locations (
    driver_id uuid PRIMARY KEY REFERENCES platform_users(id) ON DELETE CASCADE,
    assignment_id uuid NOT NULL REFERENCES driver_task_assignments(id) ON DELETE CASCADE,
    location geography(Point, 4326) NOT NULL,
    accuracy_metres numeric(8,2) CHECK (accuracy_metres >= 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS driver_live_locations_updated_idx
    ON driver_live_locations(updated_at DESC);

CREATE TABLE IF NOT EXISTS notification_deliveries (
    id bigserial PRIMARY KEY,
    outbox_event_id bigint NOT NULL REFERENCES outbox_events(id) ON DELETE CASCADE,
    channel text NOT NULL CHECK (channel IN ('email', 'sms', 'console')),
    recipient text NOT NULL,
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'skipped')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    last_error text,
    sent_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (outbox_event_id, channel, recipient)
);
CREATE INDEX IF NOT EXISTS notification_deliveries_queue_idx
    ON notification_deliveries(next_attempt_at, id) WHERE status = 'pending';
