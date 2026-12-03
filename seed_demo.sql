BEGIN;

INSERT INTO products (id, name, category, default_unit, max_transit_minutes, status)
VALUES
    ('10000000-0000-4000-8000-000000000001', 'Tomatoes', 'Vegetables', 'kg', 240, 'active'),
    ('10000000-0000-4000-8000-000000000002', 'Spinach', 'Vegetables', 'bunch', 180, 'active'),
    ('10000000-0000-4000-8000-000000000003', 'Carrots', 'Vegetables', 'kg', 240, 'active'),
    ('10000000-0000-4000-8000-000000000004', 'Potatoes', 'Vegetables', 'kg', 480, 'active'),
    ('10000000-0000-4000-8000-000000000005', 'Onions', 'Vegetables', 'kg', 480, 'active'),
    ('10000000-0000-4000-8000-000000000006', 'Cucumbers', 'Vegetables', 'kg', 240, 'active'),
    ('10000000-0000-4000-8000-000000000007', 'Cauliflower', 'Vegetables', 'kg', 240, 'active'),
    ('10000000-0000-4000-8000-000000000008', 'Bananas', 'Fruits', 'kg', 360, 'active'),
    ('10000000-0000-4000-8000-000000000009', 'Mangoes', 'Fruits', 'kg', 360, 'active'),
    ('10000000-0000-4000-8000-00000000000a', 'Apples', 'Fruits', 'kg', 480, 'active'),
    ('10000000-0000-4000-8000-00000000000b', 'Oranges', 'Fruits', 'kg', 360, 'active'),
    ('10000000-0000-4000-8000-00000000000c', 'Fresh Milk', 'Dairy & Eggs', 'litre', 120, 'active'),
    ('10000000-0000-4000-8000-00000000000d', 'Farm Eggs', 'Dairy & Eggs', 'dozen', 240, 'active'),
    ('10000000-0000-4000-8000-00000000000e', 'Rice', 'Grains & Pulses', 'kg', 720, 'active'),
    ('10000000-0000-4000-8000-00000000000f', 'Toor Dal', 'Grains & Pulses', 'kg', 720, 'active'),
    ('10000000-0000-4000-8000-000000000010', 'Wheat Flour', 'Grains & Pulses', 'kg', 720, 'active'),
    ('10000000-0000-4000-8000-000000000011', 'Groundnut Oil', 'Pantry Staples', 'litre', 720, 'active'),
    ('10000000-0000-4000-8000-000000000012', 'Turmeric Powder', 'Pantry Staples', 'kg', 720, 'active')
ON CONFLICT (name) DO UPDATE SET
    category = EXCLUDED.category,
    default_unit = EXCLUDED.default_unit,
    max_transit_minutes = EXCLUDED.max_transit_minutes,
    status = EXCLUDED.status;

INSERT INTO farms (id, name, address, location, status)
VALUES
    ('20000000-0000-4000-8000-000000000001', 'Demo Green Basket Growers', 'Demo location near Jayanagar, Bengaluru, Karnataka', ST_SetSRID(ST_MakePoint(77.5830, 12.9250), 4326)::geography, 'active'),
    ('20000000-0000-4000-8000-000000000002', 'Demo Southside Vegetable Co-op', 'Demo location near Basavanagudi, Bengaluru, Karnataka', ST_SetSRID(ST_MakePoint(77.5680, 12.9430), 4326)::geography, 'active'),
    ('20000000-0000-4000-8000-000000000003', 'Demo Orchard Collective', 'Demo location near Indiranagar, Bengaluru, Karnataka', ST_SetSRID(ST_MakePoint(77.6400, 12.9780), 4326)::geography, 'active'),
    ('20000000-0000-4000-8000-000000000004', 'Demo Fresh Dairy Co-op', 'Demo location near Malleshwaram, Bengaluru, Karnataka', ST_SetSRID(ST_MakePoint(77.5700, 13.0060), 4326)::geography, 'active'),
    ('20000000-0000-4000-8000-000000000005', 'Demo Pantry & Grains Collective', 'Demo location near Hebbal, Bengaluru, Karnataka', ST_SetSRID(ST_MakePoint(77.5900, 13.0350), 4326)::geography, 'active')
ON CONFLICT (id) DO UPDATE SET
    name = EXCLUDED.name,
    address = EXCLUDED.address,
    location = EXCLUDED.location,
    status = EXCLUDED.status;

INSERT INTO platform_users (id, full_name, email, phone, role, farm_id, is_active)
VALUES
    ('30000000-0000-4000-8000-000000000001', 'Demo Seller 1', 'seller01@example.invalid', '+19995550101', 'vendor', '20000000-0000-4000-8000-000000000001', true),
    ('30000000-0000-4000-8000-000000000002', 'Demo Seller 2', 'seller02@example.invalid', '+19995550102', 'vendor', '20000000-0000-4000-8000-000000000002', true),
    ('30000000-0000-4000-8000-000000000003', 'Demo Seller 3', 'seller03@example.invalid', '+19995550103', 'vendor', '20000000-0000-4000-8000-000000000003', true),
    ('30000000-0000-4000-8000-000000000004', 'Demo Seller 4', 'seller04@example.invalid', '+19995550104', 'vendor', '20000000-0000-4000-8000-000000000004', true),
    ('30000000-0000-4000-8000-000000000005', 'Demo Seller 5', 'seller05@example.invalid', '+19995550105', 'vendor', '20000000-0000-4000-8000-000000000005', true)
ON CONFLICT (id) DO UPDATE SET
    full_name = EXCLUDED.full_name,
    email = EXCLUDED.email,
    phone = EXCLUDED.phone,
    role = EXCLUDED.role,
    farm_id = EXCLUDED.farm_id,
    is_active = EXCLUDED.is_active;

INSERT INTO platform_users (id, full_name, email, phone, role, is_active)
VALUES
    ('30000000-0000-4000-8000-000000000011', 'Demo Driver 1', 'driver01@example.invalid', '+19995550201', 'driver', true),
    ('30000000-0000-4000-8000-000000000012', 'Demo Driver 2', 'driver02@example.invalid', '+19995550202', 'driver', true)
ON CONFLICT (id) DO UPDATE SET
    full_name = EXCLUDED.full_name,
    email = EXCLUDED.email,
    phone = EXCLUDED.phone,
    role = EXCLUDED.role,
    is_active = EXCLUDED.is_active;

INSERT INTO vehicles (id, label, vehicle_type, capacity_kg, is_active)
VALUES
    ('50000000-0000-4000-8000-000000000001', 'Demo Driver 1 Van', 'van', 500, true),
    ('50000000-0000-4000-8000-000000000002', 'Demo Driver 2 Van', 'van', 500, true)
ON CONFLICT (id) DO UPDATE SET
    label = EXCLUDED.label,
    vehicle_type = EXCLUDED.vehicle_type,
    capacity_kg = EXCLUDED.capacity_kg,
    is_active = EXCLUDED.is_active;

INSERT INTO driver_profiles (
    driver_id, vehicle_id, is_available, max_concurrent_tasks, active_task_count,
    home_location, customer_display_name
)
VALUES
    ('30000000-0000-4000-8000-000000000011', '50000000-0000-4000-8000-000000000001', true, 1, 0,
     ST_SetSRID(ST_MakePoint(77.5830, 12.9250), 4326)::geography, 'Demo Driver 1'),
    ('30000000-0000-4000-8000-000000000012', '50000000-0000-4000-8000-000000000002', true, 1, 0,
     ST_SetSRID(ST_MakePoint(77.5680, 12.9430), 4326)::geography, 'Demo Driver 2')
ON CONFLICT (driver_id) DO UPDATE SET
    vehicle_id = EXCLUDED.vehicle_id,
    is_available = EXCLUDED.is_available,
    home_location = EXCLUDED.home_location,
    customer_display_name = EXCLUDED.customer_display_name,
    updated_at = now();

WITH demo_products(name, base_quantity, base_price_paise) AS (
    VALUES
        ('Tomatoes', 45::numeric, 4500),
        ('Spinach', 35::numeric, 2800),
        ('Carrots', 40::numeric, 5000),
        ('Potatoes', 80::numeric, 3000),
        ('Onions', 70::numeric, 4000),
        ('Cucumbers', 35::numeric, 3500),
        ('Cauliflower', 30::numeric, 5500),
        ('Bananas', 45::numeric, 6000),
        ('Mangoes', 30::numeric, 12000),
        ('Apples', 25::numeric, 20000),
        ('Oranges', 35::numeric, 9000),
        ('Fresh Milk', 40::numeric, 6000),
        ('Farm Eggs', 30::numeric, 9000),
        ('Rice', 100::numeric, 8500),
        ('Toor Dal', 50::numeric, 16000),
        ('Wheat Flour', 60::numeric, 6000),
        ('Groundnut Oil', 25::numeric, 22000),
        ('Turmeric Powder', 20::numeric, 30000)
), farm_categories(farm_id, category, price_factor) AS (
    VALUES
        ('20000000-0000-4000-8000-000000000001'::uuid, 'Vegetables', 0.96::numeric),
        ('20000000-0000-4000-8000-000000000001'::uuid, 'Fruits', 0.98::numeric),
        ('20000000-0000-4000-8000-000000000002'::uuid, 'Vegetables', 1.03::numeric),
        ('20000000-0000-4000-8000-000000000003'::uuid, 'Fruits', 1.04::numeric),
        ('20000000-0000-4000-8000-000000000004'::uuid, 'Dairy & Eggs', 0.99::numeric),
        ('20000000-0000-4000-8000-000000000005'::uuid, 'Grains & Pulses', 1.01::numeric),
        ('20000000-0000-4000-8000-000000000005'::uuid, 'Pantry Staples', 1.02::numeric)
), eligible_offers AS (
    SELECT f.id AS farm_id,
           p.id AS product_id,
           p.default_unit,
           d.base_quantity,
           d.base_price_paise,
           fc.price_factor,
           row_number() OVER (PARTITION BY f.id ORDER BY p.name) AS item_number
    FROM farm_categories fc
    JOIN farms f ON f.id = fc.farm_id
    JOIN products p ON p.category = fc.category AND p.status = 'active'
    JOIN demo_products d ON d.name = p.name
)
INSERT INTO produce_offers (
    id, farm_id, product_id, available_quantity, unit, harvest_date,
    ready_at, unit_price_paise, quality_grade, status
)
SELECT md5('fresh-produce-demo:' || farm_id::text || ':' || product_id::text)::uuid,
       farm_id,
       product_id,
       base_quantity,
       default_unit,
       CURRENT_DATE + ((item_number::integer - 1) % 3),
       now() + interval '3 hours',
       round(base_price_paise * price_factor)::integer,
       CASE WHEN item_number % 4 = 0 THEN 'B' ELSE 'A' END,
       'available'
FROM eligible_offers
ON CONFLICT (id) DO UPDATE SET
    farm_id = EXCLUDED.farm_id,
    product_id = EXCLUDED.product_id,
    available_quantity = EXCLUDED.available_quantity,
    unit = EXCLUDED.unit,
    harvest_date = EXCLUDED.harvest_date,
    ready_at = EXCLUDED.ready_at,
    unit_price_paise = EXCLUDED.unit_price_paise,
    quality_grade = EXCLUDED.quality_grade,
    status = EXCLUDED.status;

COMMIT;