-- Separate vehicles from drivers, add driver profiles/shifts/capacity,
-- offer expiry, and order-level automatic driver allocation tracking.

CREATE TABLE IF NOT EXISTS vehicles (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    label text NOT NULL DEFAULT 'Standard Van',
    vehicle_type text NOT NULL DEFAULT 'van'
        CHECK (vehicle_type IN ('bike', 'scooter', 'car', 'van', 'truck')),
    capacity_kg numeric(10, 3) NOT NULL DEFAULT 500 CHECK (capacity_kg > 0),
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS driver_profiles (
    driver_id uuid PRIMARY KEY REFERENCES platform_users(id) ON DELETE CASCADE,
    vehicle_id uuid REFERENCES vehicles(id) ON DELETE SET NULL,
    is_available boolean NOT NULL DEFAULT true,
    max_concurrent_tasks integer NOT NULL DEFAULT 1 CHECK (max_concurrent_tasks >= 1),
    active_task_count integer NOT NULL DEFAULT 0 CHECK (active_task_count >= 0),
    home_location geography(Point, 4326),
    shift_start_minute integer NOT NULL DEFAULT 0 CHECK (shift_start_minute >= 0 AND shift_start_minute < 1440),
    shift_end_minute integer NOT NULL DEFAULT 1440 CHECK (shift_end_minute > shift_start_minute AND shift_end_minute <= 2880),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS driver_profiles_available_idx
    ON driver_profiles (is_available, active_task_count);
CREATE INDEX IF NOT EXISTS driver_profiles_home_loc_gist
    ON driver_profiles USING gist (home_location);

-- Allow drivers to share live location even before accepting an assignment.
ALTER TABLE driver_live_locations
    ALTER COLUMN assignment_id DROP NOT NULL;
CREATE INDEX IF NOT EXISTS driver_live_locations_loc_gist
    ON driver_live_locations USING gist (location);

-- Extend driver_task_assignments with expiry, vehicle linkage, and route metrics.
ALTER TABLE driver_task_assignments
    ADD COLUMN IF NOT EXISTS planning_job_id uuid REFERENCES planning_jobs(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS vehicle_id uuid REFERENCES vehicles(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS expires_at timestamptz,
    ADD COLUMN IF NOT EXISTS responded_at timestamptz,
    ADD COLUMN IF NOT EXISTS expired_at timestamptz,
    ADD COLUMN IF NOT EXISTS distance_metres integer CHECK (distance_metres IS NULL OR distance_metres >= 0),
    ADD COLUMN IF NOT EXISTS duration_minutes integer CHECK (duration_minutes IS NULL OR duration_minutes >= 0),
    ADD COLUMN IF NOT EXISTS search_radius_m integer CHECK (search_radius_m IS NULL OR search_radius_m > 0);

ALTER TABLE driver_task_assignments DROP CONSTRAINT IF EXISTS driver_task_assignments_status_check;
ALTER TABLE driver_task_assignments ADD CONSTRAINT driver_task_assignments_status_check
    CHECK (status IN ('offered', 'accepted', 'declined', 'expired', 'completed', 'cancelled'));

CREATE INDEX IF NOT EXISTS driver_task_assignments_expiry_idx
    ON driver_task_assignments (expires_at)
    WHERE status = 'offered';

CREATE INDEX IF NOT EXISTS driver_task_assignments_job_idx
    ON driver_task_assignments (planning_job_id, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS driver_task_assignments_active_task_idx
    ON driver_task_assignments (task_id)
    WHERE status IN ('offered', 'accepted');

-- Track automatic driver allocation progress on orders.
ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS driver_allocation_status text NOT NULL DEFAULT 'not_started',
    ADD COLUMN IF NOT EXISTS driver_allocation_attempts integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS driver_allocation_next_retry_at timestamptz,
    ADD COLUMN IF NOT EXISTS driver_allocation_failure_reason text,
    ADD COLUMN IF NOT EXISTS driver_eligible_count integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS driver_search_radius_m integer;

ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_driver_allocation_status_check;
ALTER TABLE orders ADD CONSTRAINT orders_driver_allocation_status_check
    CHECK (driver_allocation_status IN ('not_started', 'searching', 'offered', 'accepted', 'pending_driver', 'failed'));

CREATE INDEX IF NOT EXISTS orders_driver_allocation_retry_idx
    ON orders (driver_allocation_status, driver_allocation_next_retry_at)
    WHERE status = 'planning';

-- Backfill vehicles and driver_profiles for existing driver accounts.
DO $$
DECLARE
    drv RECORD;
    new_vid uuid;
BEGIN
    FOR drv IN
        SELECT u.id, u.full_name
        FROM platform_users u
        LEFT JOIN driver_profiles dp ON dp.driver_id = u.id
        WHERE u.role = 'driver' AND dp.driver_id IS NULL
    LOOP
        INSERT INTO vehicles (label, vehicle_type, capacity_kg, is_active)
        VALUES (drv.full_name || ' Vehicle', 'van', 500, true)
        RETURNING id INTO new_vid;

        INSERT INTO driver_profiles (driver_id, vehicle_id, is_available, max_concurrent_tasks, active_task_count)
        VALUES (
            drv.id,
            new_vid,
            true,
            1,
            (SELECT count(*)::int FROM driver_task_assignments a WHERE a.driver_id = drv.id AND a.status = 'accepted')
        )
        ON CONFLICT (driver_id) DO NOTHING;
    END LOOP;
END $$;
