ALTER TABLE orders ADD COLUMN IF NOT EXISTS items_subtotal_paise bigint;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS platform_fee_paise bigint NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_fee_paise bigint NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method text NOT NULL DEFAULT 'cash_on_delivery';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_status text NOT NULL DEFAULT 'pending';

ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_items_subtotal_paise_check;
ALTER TABLE orders ADD CONSTRAINT orders_items_subtotal_paise_check
    CHECK (items_subtotal_paise IS NULL OR items_subtotal_paise >= 0);
ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_platform_fee_paise_check;
ALTER TABLE orders ADD CONSTRAINT orders_platform_fee_paise_check CHECK (platform_fee_paise >= 0);
ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_delivery_fee_paise_check;
ALTER TABLE orders ADD CONSTRAINT orders_delivery_fee_paise_check CHECK (delivery_fee_paise >= 0);
ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_payment_method_check;
ALTER TABLE orders ADD CONSTRAINT orders_payment_method_check
    CHECK (payment_method IN ('cash_on_delivery'));
ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_payment_status_check;
ALTER TABLE orders ADD CONSTRAINT orders_payment_status_check
    CHECK (payment_status IN ('pending', 'paid', 'failed', 'refunded'));

CREATE INDEX IF NOT EXISTS orders_payment_pending_idx
    ON orders (created_at DESC) WHERE payment_status = 'pending';
