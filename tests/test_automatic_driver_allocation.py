from __future__ import annotations

import asyncio
import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg
import pytest

from app.driver_allocation import (
    allocate_driver_for_planning_job,
    compute_compensation_and_fit,
    process_expired_offers,
    process_pending_allocations,
    release_driver_capacity_for_order,
    respond_to_assignment_atomic,
    search_radius_steps,
)
from app.fulfillment import queue_order_route
from app.worker import claim_job, process_one_job


def _db_url() -> str | None:
    return os.getenv("TEST_DATABASE_URL")


async def _setup_test_fixture(
    conn: asyncpg.Connection,
    *,
    farm_lat: float = 28.6139,
    farm_lon: float = 77.2090,
    customer_lat: float = 28.6239,
    customer_lon: float = 77.2190,
    qty_kg: Decimal = Decimal("5.0"),
) -> dict[str, UUID]:
    suffix = uuid4().hex[:8]
    customer_id = uuid4()
    farm_id = uuid4()
    product_id = uuid4()
    offer_id = uuid4()
    order_id = uuid4()
    order_line_id_holder: list[int] = []

    await conn.execute(
        "INSERT INTO platform_users (id, full_name, email, phone, role) VALUES ($1, $2, $3, $4, 'customer')",
        customer_id,
        f"Test Customer {suffix}",
        f"cust-{suffix}@example.com",
        f"+9199{int(uuid4().int % 100_000_000):08d}",
    )
    await conn.execute(
        "INSERT INTO farms (id, name, location) VALUES ($1, $2, ST_SetSRID(ST_MakePoint($3, $4), 4326)::geography)",
        farm_id,
        f"Test Farm {suffix}",
        farm_lon,
        farm_lat,
    )
    farmer_id = uuid4()
    await conn.execute(
        "INSERT INTO platform_users (id, full_name, email, phone, role, farm_id) VALUES ($1, $2, $3, $4, 'farmer', $5)",
        farmer_id,
        f"Test Farmer {suffix}",
        f"farm-{suffix}@example.com",
        f"+9198{int(uuid4().int % 100_000_000):08d}",
        farm_id,
    )
    await conn.execute(
        "INSERT INTO products (id, name, category, default_unit, max_transit_minutes, status) VALUES ($1, $2, 'Vegetables', 'kg', 480, 'active')",
        product_id,
        f"Test Tomato {suffix}",
    )
    await conn.execute(
        """
        INSERT INTO produce_offers (id, farm_id, product_id, available_quantity, unit, unit_price_paise, harvest_date, status)
        VALUES ($1, $2, $3, 100, 'kg', 4000, CURRENT_DATE, 'available')
        """,
        offer_id,
        farm_id,
        product_id,
    )
    await conn.execute(
        """
        INSERT INTO orders (
            id, customer_id, status, delivery_point, delivery_address,
            items_subtotal_paise, platform_fee_paise, delivery_fee_paise,
            idempotency_key, request_hash
        ) VALUES (
            $1, $2, 'sourcing', ST_SetSRID(ST_MakePoint($3, $4), 4326)::geography, 'Test Address',
            20000, 0, 3000, $5, $6
        )
        """,
        order_id,
        customer_id,
        customer_lon,
        customer_lat,
        f"test-order-{suffix}",
        f"hash-{suffix}",
    )
    line_id = await conn.fetchval(
        "INSERT INTO order_lines (order_id, product_id, quantity, unit) VALUES ($1, $2, $3, 'kg') RETURNING id",
        order_id,
        product_id,
        qty_kg,
    )
    order_line_id_holder.append(int(line_id))
    vc_id = uuid4()
    await conn.execute(
        """
        INSERT INTO vendor_commitments (
            id, farm_id, product_id, order_id, order_line_id, offer_id,
            delivery_date, requested_quantity, confirmed_quantity, unit,
            ready_by, status, idempotency_key, request_hash
        ) VALUES (
            $1, $2, $3, $4, $5, $6,
            CURRENT_DATE, $7, $7, 'kg',
            now(), 'confirmed', $8, $9
        )
        """,
        vc_id,
        farm_id,
        product_id,
        order_id,
        line_id,
        offer_id,
        qty_kg,
        f"test-vc-{suffix}",
        f"vc-hash-{suffix}",
    )
    return {
        "customer_id": customer_id,
        "farmer_id": farmer_id,
        "farm_id": farm_id,
        "product_id": product_id,
        "offer_id": offer_id,
        "order_id": order_id,
        "vc_id": vc_id,
    }


async def _create_test_driver(
    conn: asyncpg.Connection,
    *,
    lat: float,
    lon: float,
    capacity_kg: Decimal = Decimal("500"),
    is_available: bool = True,
    max_concurrent: int = 1,
    active_count: int = 0,
    shift_start: int = 0,
    shift_end: int = 1440,
) -> tuple[UUID, UUID]:
    suffix = uuid4().hex[:8]
    driver_id = uuid4()
    vehicle_id = uuid4()
    await conn.execute(
        "INSERT INTO platform_users (id, full_name, email, phone, role, is_active) VALUES ($1, $2, $3, $4, 'driver', true)",
        driver_id,
        f"Driver {suffix}",
        f"drv-{suffix}@example.com",
        f"+9197{int(uuid4().int % 100_000_000):08d}",
    )
    await conn.execute(
        "INSERT INTO vehicles (id, label, vehicle_type, capacity_kg, is_active) VALUES ($1, $2, 'van', $3, true)",
        vehicle_id,
        f"Van {suffix}",
        capacity_kg,
    )
    await conn.execute(
        """
        INSERT INTO driver_profiles (
            driver_id, vehicle_id, is_available, max_concurrent_tasks,
            active_task_count, home_location, shift_start_minute, shift_end_minute
        ) VALUES ($1, $2, $3, $4, $5, ST_SetSRID(ST_MakePoint($6, $7), 4326)::geography, $8, $9)
        """,
        driver_id,
        vehicle_id,
        is_available,
        max_concurrent,
        active_count,
        lon,
        lat,
        shift_start,
        shift_end,
    )
    return driver_id, vehicle_id


def test_search_radius_steps_policies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DRIVER_SEARCH_INITIAL_RADIUS_M", "5000")
    monkeypatch.setenv("DRIVER_SEARCH_MAX_RADIUS_M", "20000")
    monkeypatch.setenv("DRIVER_SEARCH_EXPANSION_POLICY", "exponential")
    monkeypatch.setenv("DRIVER_SEARCH_EXPANSION_FACTOR", "2.0")
    assert search_radius_steps() == [5000, 10000, 20000]

    monkeypatch.setenv("DRIVER_SEARCH_EXPANSION_POLICY", "linear")
    assert search_radius_steps() == [5000, 10000, 15000, 20000]

    monkeypatch.setenv("DRIVER_SEARCH_EXPANSION_POLICY", "none")
    assert search_radius_steps() == [5000]


def test_pending_allocations_lock_orders_and_deduplicate_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    first_job, second_job = uuid4(), uuid4()
    rows = [
        {"id": uuid4(), "planning_job_id": first_job},
        {"id": uuid4(), "planning_job_id": first_job},
        {"id": uuid4(), "planning_job_id": second_job},
    ]
    allocated: list[UUID] = []

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        async def fetch(self, query: str):
            assert "DISTINCT" not in query.upper()
            assert "FOR UPDATE OF O SKIP LOCKED" in query.upper()
            return rows

    class Acquisition:
        async def __aenter__(self):
            return Connection()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    class Pool:
        def acquire(self):
            return Acquisition()

    async def record_allocation(connection, planning_job_id):
        allocated.append(planning_job_id)
        return {"allocated": True}

    monkeypatch.setattr("app.driver_allocation.allocate_driver_for_planning_job", record_allocation)

    assert asyncio.run(process_pending_allocations(Pool())) == 2
    assert allocated == [first_job, second_job]


def test_claim_job_can_be_scoped_to_one_job() -> None:
    job_id = uuid4()
    queries: list[tuple[str, tuple[object, ...]]] = []

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        async def execute(self, query: str, *args):
            queries.append((query, args))

        async def fetchrow(self, query: str, *args):
            queries.append((query, args))
            return None

    class Acquisition:
        async def __aenter__(self):
            return Connection()

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    class Pool:
        def acquire(self):
            return Acquisition()

    assert asyncio.run(claim_job(Pool(), job_id)) is None
    assert len(queries) == 2
    assert all("id = $1" in query and args == (job_id,) for query, args in queries)


def test_compensation_and_fit_bounds() -> None:
    comp, pred_art, fit = compute_compensation_and_fit(
        route_distance_m=6000,
        route_duration_minutes=20,
        approach_distance_m=2000,
        approach_minutes=6,
        active_task_count=0,
        vehicle_capacity_kg=Decimal("500"),
        required_capacity_kg=Decimal("10"),
    )
    assert comp > 0
    assert pred_art > 0
    assert 1 <= fit <= 100


@pytest.mark.skipif(not _db_url(), reason="TEST_DATABASE_URL not configured")
def test_end_to_end_automatic_allocation_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DRIVER_SEARCH_INITIAL_RADIUS_M", "5000")
    monkeypatch.setenv("DRIVER_SEARCH_MAX_RADIUS_M", "20000")
    monkeypatch.setenv("DRIVER_SEARCH_EXPANSION_POLICY", "exponential")
    monkeypatch.setenv("DRIVER_OFFER_EXPIRY_SECONDS", "60")
    monkeypatch.setenv("DRIVER_ALLOCATION_RETRY_SECONDS", "1")

    async def scenario() -> None:
        pool = await asyncpg.create_pool(_db_url(), min_size=1, max_size=3)
        created_orders: list[UUID] = []
        created_jobs: list[UUID] = []
        created_drivers: list[UUID] = []
        created_vehicles: list[UUID] = []
        created_farms: list[UUID] = []
        created_products: list[UUID] = []
        created_users: list[UUID] = []
        try:
            async with pool.acquire() as conn:
                # 1. Successful allocation + capacity + radius expansion + accept + complete + release
                # Small vehicle driver nearby (too small for 25kg), larger driver at ~8km (requires expansion to 10km)
                d_small, v_small = await _create_test_driver(conn, lat=28.6140, lon=77.2091, capacity_kg=Decimal("10"))
                d_far, v_far = await _create_test_driver(conn, lat=28.6850, lon=77.2090, capacity_kg=Decimal("100"))
                d_backup, v_backup = await _create_test_driver(conn, lat=28.6900, lon=77.2100, capacity_kg=Decimal("100"))
                created_drivers.extend([d_small, d_far, d_backup])
                created_users.extend([d_small, d_far, d_backup])
                created_vehicles.extend([v_small, v_far, v_backup])

                fix1 = await _setup_test_fixture(conn, qty_kg=Decimal("25"))
                created_orders.append(fix1["order_id"])
                created_farms.append(fix1["farm_id"])
                created_products.append(fix1["product_id"])
                created_users.extend([fix1["customer_id"], fix1["farmer_id"]])

                async with conn.transaction():
                    job1 = await queue_order_route(conn, fix1["order_id"])
                assert job1 is not None
                created_jobs.append(job1)

            # Run worker to plan route and allocate driver
            assert await process_one_job(pool, job1) is True

            async with pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT status, driver_allocation_status, driver_search_radius_m, estimated_delivery_minutes FROM orders WHERE id = $1",
                    fix1["order_id"],
                )
                assert row["status"] == "planning"
                assert row["driver_allocation_status"] == "offered"
                assert row["driver_search_radius_m"] == 10000
                assert row["estimated_delivery_minutes"] is None  # Not shown before driver accepts

                a1 = await conn.fetchrow(
                    "SELECT id, driver_id, status FROM driver_task_assignments WHERE planning_job_id = $1",
                    job1,
                )
                assert a1["driver_id"] == d_far  # d_small skipped due to capacity
                assert a1["status"] == "offered"

                # Idempotency: re-running allocation returns replayed without duplicate offer
                async with conn.transaction():
                    replayed = await allocate_driver_for_planning_job(conn, job1)
                assert replayed["replayed"] is True

                # Driver declines -> immediate reallocation to d_backup
                async with conn.transaction():
                    await respond_to_assignment_atomic(conn, assignment_id=a1["id"], new_status="declined", driver_id=d_far)

                a2 = await conn.fetchrow(
                    "SELECT id, driver_id, status FROM driver_task_assignments WHERE planning_job_id = $1 AND status = 'offered'",
                    job1,
                )
                assert a2 is not None and a2["driver_id"] == d_backup

                # Force expiry of a2 and verify process_expired_offers expires it and marks pending_driver (since no other drivers)
                await conn.execute("UPDATE driver_task_assignments SET expires_at = now() - interval '10 seconds' WHERE id = $1", a2["id"])

            expired = await process_expired_offers(pool)
            assert expired >= 1

            async with pool.acquire() as conn:
                a2_after = await conn.fetchrow("SELECT status FROM driver_task_assignments WHERE id = $1", a2["id"])
                assert a2_after["status"] == "expired"
                ord_after = await conn.fetchrow("SELECT driver_allocation_status, driver_allocation_failure_reason FROM orders WHERE id = $1", fix1["order_id"])
                assert ord_after["driver_allocation_status"] == "pending_driver"
                assert ord_after["driver_allocation_failure_reason"] is not None

                # Add a fresh eligible driver and verify pending_driver retry picks it up
                d_new, v_new = await _create_test_driver(conn, lat=28.6150, lon=77.2100, capacity_kg=Decimal("100"))
                created_drivers.append(d_new)
                created_users.append(d_new)
                created_vehicles.append(v_new)
                await conn.execute("UPDATE orders SET driver_allocation_next_retry_at = now() - interval '1 second' WHERE id = $1", fix1["order_id"])

            retried = await process_pending_allocations(pool)
            assert retried >= 1

            async with pool.acquire() as conn:
                a3 = await conn.fetchrow(
                    "SELECT id, driver_id, status FROM driver_task_assignments WHERE planning_job_id = $1 AND status = 'offered'",
                    job1,
                )
                assert a3 is not None and a3["driver_id"] == d_new

                # Driver accepts -> active_task_count becomes 1, is_available becomes false, ETA populated
                async with conn.transaction():
                    await respond_to_assignment_atomic(conn, assignment_id=a3["id"], new_status="accepted", driver_id=d_new)
                prof = await conn.fetchrow("SELECT active_task_count, is_available FROM driver_profiles WHERE driver_id = $1", d_new)
                assert prof["active_task_count"] == 1
                assert prof["is_available"] is False
                ord_acc = await conn.fetchrow("SELECT driver_allocation_status, estimated_delivery_minutes FROM orders WHERE id = $1", fix1["order_id"])
                assert ord_acc["driver_allocation_status"] == "accepted"
                assert ord_acc["estimated_delivery_minutes"] is not None

                # Complete delivery -> capacity released
                async with conn.transaction():
                    await release_driver_capacity_for_order(conn, fix1["order_id"], "completed")
                    still_active = await conn.fetchval(
                        "SELECT active_task_count FROM driver_profiles WHERE driver_id = $1",
                        d_new,
                    )
                    assert still_active == 1
                    await conn.execute(
                        """
                        UPDATE route_stops
                        SET status = 'delivered', updated_at = now()
                        WHERE planning_job_id = $1 AND vehicle_id = $2 AND stop_type = 'delivery'
                        """,
                        job1,
                        v_new,
                    )
                    await release_driver_capacity_for_order(conn, fix1["order_id"], "completed")
                prof_after = await conn.fetchrow("SELECT active_task_count, is_available FROM driver_profiles WHERE driver_id = $1", d_new)
                assert prof_after["active_task_count"] == 0
                assert prof_after["is_available"] is True

            # A multi-vehicle order needs one offer per route and must retain capacity
            # until every delivery stop assigned to each route is terminal.
            async with pool.acquire() as conn:
                d_route1, v_route1 = await _create_test_driver(conn, lat=28.6140, lon=77.2091)
                d_route2, v_route2 = await _create_test_driver(conn, lat=28.6141, lon=77.2092)
                created_drivers.extend([d_route1, d_route2])
                created_users.extend([d_route1, d_route2])
                created_vehicles.extend([v_route1, v_route2])

                fix2 = await _setup_test_fixture(conn, qty_kg=Decimal("10"))
                created_orders.append(fix2["order_id"])
                created_farms.append(fix2["farm_id"])
                created_products.append(fix2["product_id"])
                created_users.extend([fix2["customer_id"], fix2["farmer_id"]])

                job2 = uuid4()
                created_jobs.append(job2)
                task_ids = [uuid4(), uuid4(), uuid4(), uuid4()]
                routes = []
                stops_payload = []
                for route_index, vehicle_id in enumerate((v_route1, v_route2)):
                    pickup_task, delivery_task = task_ids[route_index * 2 : route_index * 2 + 2]
                    routes.append(
                        {
                            "vehicle_id": str(vehicle_id),
                            "distance_metres": 4000 + route_index * 1000,
                            "drive_minutes": 20 + route_index * 10,
                            "service_minutes": 5,
                            "stops": [
                                {"stop_id": str(pickup_task), "sequence_number": 0, "arrival_minute": 0},
                                {"stop_id": str(delivery_task), "sequence_number": 1, "arrival_minute": 25},
                            ],
                        }
                    )
                    stops_payload.append(
                        {"stop_id": str(pickup_task), "stop_type": "pickup", "quantity_kg": "5"}
                    )
                await conn.execute(
                    """
                    INSERT INTO planning_jobs (id, status, idempotency_key, request_hash, payload, result)
                    VALUES ($1, 'succeeded', $2, $3, $4::jsonb, $5::jsonb)
                    """,
                    job2,
                    f"test-multiroute-{job2}",
                    f"hash-{job2}",
                    json.dumps({"problem": {"stops": stops_payload}}),
                    json.dumps({"routes": routes}),
                )
                for route_index, vehicle_id in enumerate((v_route1, v_route2)):
                    pickup_task, delivery_task = task_ids[route_index * 2 : route_index * 2 + 2]
                    await conn.execute(
                        """
                        INSERT INTO route_stops (
                            planning_job_id, order_id, vehicle_id, task_id, stop_type,
                            sequence_number, location, arrival_minute
                        ) VALUES
                            ($1, $2, $3, $4, 'pickup', 0,
                             ST_SetSRID(ST_MakePoint(77.2090, 28.6139), 4326)::geography, 0),
                            ($1, $2, $3, $5, 'delivery', 1,
                             ST_SetSRID(ST_MakePoint(77.2190, 28.6239), 4326)::geography, 25)
                        """,
                        job2,
                        fix2["order_id"],
                        vehicle_id,
                        pickup_task,
                        delivery_task,
                    )
                await conn.execute(
                    "UPDATE orders SET status='planning', planning_job_id=$2 WHERE id=$1",
                    fix2["order_id"],
                    job2,
                )
                async with conn.transaction():
                    multi_result = await allocate_driver_for_planning_job(conn, job2)
                assert multi_result["allocated"] is True
                multi_assignments = await conn.fetch(
                    """
                    SELECT id, driver_id, vehicle_id, status
                    FROM driver_task_assignments
                    WHERE planning_job_id = $1
                    ORDER BY vehicle_id
                    """,
                    job2,
                )
                assert len(multi_assignments) == 2
                assert {row["driver_id"] for row in multi_assignments} == {d_route1, d_route2}
                assert (await conn.fetchval(
                    "SELECT driver_allocation_status FROM orders WHERE id=$1",
                    fix2["order_id"],
                )) == "offered"

                async with conn.transaction():
                    await respond_to_assignment_atomic(
                        conn,
                        assignment_id=multi_assignments[0]["id"],
                        new_status="accepted",
                        driver_id=multi_assignments[0]["driver_id"],
                    )
                assert (await conn.fetchval(
                    "SELECT driver_allocation_status FROM orders WHERE id=$1",
                    fix2["order_id"],
                )) == "offered"

                async with conn.transaction():
                    await respond_to_assignment_atomic(
                        conn,
                        assignment_id=multi_assignments[1]["id"],
                        new_status="accepted",
                        driver_id=multi_assignments[1]["driver_id"],
                    )
                order_after_accepts = await conn.fetchrow(
                    "SELECT driver_allocation_status, estimated_delivery_minutes FROM orders WHERE id=$1",
                    fix2["order_id"],
                )
                assert order_after_accepts["driver_allocation_status"] == "accepted"
                assert order_after_accepts["estimated_delivery_minutes"] is not None

                first_assignment = multi_assignments[0]
                await conn.execute(
                    """
                    UPDATE route_stops SET status='delivered'
                    WHERE planning_job_id=$1 AND vehicle_id=$2 AND stop_type='delivery'
                    """,
                    job2,
                    first_assignment["vehicle_id"],
                )
                async with conn.transaction():
                    await release_driver_capacity_for_order(conn, fix2["order_id"], "completed")
                first_active = await conn.fetchval(
                    "SELECT active_task_count FROM driver_profiles WHERE driver_id=$1",
                    first_assignment["driver_id"],
                )
                second_active = await conn.fetchval(
                    "SELECT active_task_count FROM driver_profiles WHERE driver_id=$1",
                    multi_assignments[1]["driver_id"],
                )
                assert first_active == 0
                assert second_active == 1

                await conn.execute(
                    """
                    UPDATE route_stops SET status='delivered'
                    WHERE planning_job_id=$1 AND vehicle_id=$2 AND stop_type='delivery'
                    """,
                    job2,
                    multi_assignments[1]["vehicle_id"],
                )
                async with conn.transaction():
                    await release_driver_capacity_for_order(conn, fix2["order_id"], "completed")
                assert await conn.fetchval(
                    "SELECT active_task_count FROM driver_profiles WHERE driver_id=$1",
                    multi_assignments[1]["driver_id"],
                ) == 0

        finally:
            async with pool.acquire() as conn:
                if created_orders:
                    await conn.execute("DELETE FROM vendor_commitments WHERE order_id = ANY($1::uuid[])", created_orders)
                    await conn.execute("DELETE FROM order_status_events WHERE order_id = ANY($1::uuid[])", created_orders)
                if created_jobs:
                    assignment_rows = await conn.fetch(
                        """
                        SELECT allocation_run_id, pay_quote_id
                        FROM driver_task_assignments
                        WHERE planning_job_id = ANY($1::uuid[])
                        """,
                        created_jobs,
                    )
                    allocation_run_ids = list({row["allocation_run_id"] for row in assignment_rows})
                    pay_quote_ids = list({row["pay_quote_id"] for row in assignment_rows})
                    await conn.execute(
                        """
                        DELETE FROM outbox_events
                        WHERE aggregate_id = ANY($1::uuid[])
                           OR aggregate_id = ANY($2::uuid[])
                           OR aggregate_id IN (
                               SELECT id FROM driver_task_assignments
                               WHERE planning_job_id = ANY($2::uuid[])
                           )
                           OR aggregate_id IN (
                               SELECT id FROM route_stops
                               WHERE planning_job_id = ANY($2::uuid[])
                           )
                        """,
                        created_orders,
                        created_jobs,
                    )
                    await conn.execute(
                        """
                        DELETE FROM delivery_events
                        WHERE route_stop_id IN (
                            SELECT id FROM route_stops WHERE planning_job_id = ANY($1::uuid[])
                        )
                        """,
                        created_jobs,
                    )
                    await conn.execute(
                        "DELETE FROM driver_task_assignments WHERE planning_job_id = ANY($1::uuid[])",
                        created_jobs,
                    )
                    if pay_quote_ids:
                        await conn.execute("DELETE FROM pay_quotes WHERE id = ANY($1::uuid[])", pay_quote_ids)
                    if allocation_run_ids:
                        await conn.execute("DELETE FROM allocation_runs WHERE id = ANY($1::uuid[])", allocation_run_ids)
                    await conn.execute("DELETE FROM route_stops WHERE planning_job_id = ANY($1::uuid[])", created_jobs)
                    await conn.execute("DELETE FROM planning_jobs WHERE id = ANY($1::uuid[])", created_jobs)
                if created_orders:
                    await conn.execute("DELETE FROM orders WHERE id = ANY($1::uuid[])", created_orders)
                if created_drivers:
                    await conn.execute("DELETE FROM driver_profiles WHERE driver_id = ANY($1::uuid[])", created_drivers)
                if created_vehicles:
                    await conn.execute("DELETE FROM vehicles WHERE id = ANY($1::uuid[])", created_vehicles)
                if created_farms:
                    await conn.execute("DELETE FROM produce_offers WHERE farm_id = ANY($1::uuid[])", created_farms)
                    await conn.execute("DELETE FROM farms WHERE id = ANY($1::uuid[])", created_farms)
                if created_products:
                    await conn.execute("DELETE FROM products WHERE id = ANY($1::uuid[])", created_products)
                if created_users:
                    await conn.execute("DELETE FROM platform_users WHERE id = ANY($1::uuid[])", created_users)
            await pool.close()

    asyncio.run(scenario())
