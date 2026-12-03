ALTER TABLE driver_profiles
    ADD COLUMN IF NOT EXISTS customer_display_name text;
