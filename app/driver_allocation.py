"""Automatic PostGIS driver discovery, CP-SAT allocation, offer expiry, and capacity management."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.allocation import solve_fair_allocation
from app.fulfillment import road_matrices
from app.schemas import (
    AllocationCandidateInput,
    AllocationDriverInput,
    AllocationTaskInput,
    DriverAllocationRequest,
)

LOGGER = logging.getLogger("fresh_produce_driver_allocation")


def driver_search_initial_radius_m() -> int:
    return max(100, int(os.getenv("DRIVER_SEARCH_INITIAL_RADIUS_M", "5000")))


def driver_search_max_radius_m() -> int:
    initial = driver_search_initial_radius_m()
    return max(initial, int(os.getenv("DRIVER_SEARCH_MAX_RADIUS_M", "50000")))


def driver_search_expansion_policy() -> str:
    policy = os.getenv("DRIVER_SEARCH_EXPANSION_POLICY", "exponential").strip().lower()
    if policy not in {"exponential", "linear", "none"}:
        return "exponential"
    return policy


def driver_search_expansion_factor() -> float:
    return max(1.1, float(os.getenv("DRIVER_SEARCH_EXPANSION_FACTOR", "2.0")))


def driver_offer_expiry_seconds() -> int:
    return max(5, int(os.getenv("DRIVER_OFFER_EXPIRY_SECONDS", "180")))


def driver_allocation_retry_seconds() -> int:
    return max(1, int(os.getenv("DRIVER_ALLOCATION_RETRY_SECONDS", "30")))


def search_radius_steps() -> list[int]:
    initial = driver_search_initial_radius_m()
    maximum = driver_search_max_radius_m()
    policy = driver_search_expansion_policy()
    if policy == "none":
        return [initial]

    steps = [initial]
    current = initial
    factor = driver_search_expansion_factor()
    while current < maximum:
        if policy == "linear":
            nxt = current + initial
        else:
            nxt = int(round(current * factor))
        if nxt <= current:
            nxt = current + 1
        nxt = min(nxt, maximum)
        steps.append(nxt)
        current = nxt
    return steps


async def ensure_driver_profile(
    connection: asyncpg.Connection,
    driver_id: UUID,
    *,
    full_name: str = "Driver",
    capacity_kg: Decimal = Decimal("500"),
) -> UUID:
    """Ensure a driver has a linked vehicle and driver_profiles row."""
    existing = await connection.fetchrow(
        "SELECT vehicle_id FROM driver_profiles WHERE driver_id = $1",
        driver_id,
    )
    if existing and existing["vehicle_id"]:
        return existing["vehicle_id"]
    vehicle_id = await connection.fetchval(
        """
        INSERT INTO vehicles (label, vehicle_type, capacity_kg, is_active)
        VALUES ($1, 'van', $2, true)
        RETURNING id
        """,
        f"{full_name} Vehicle",
        capacity_kg,
    )
    await connection.execute(
        """
        INSERT INTO driver_profiles (driver_id, vehicle_id, is_available, max_concurrent_tasks, active_task_count)
        VALUES ($1, $2, true, 1, 0)
        ON CONFLICT (driver_id) DO UPDATE
        SET vehicle_id = COALESCE(driver_profiles.vehicle_id, EXCLUDED.vehicle_id),
            updated_at = now()
        """,
        driver_id,
        vehicle_id,
    )
    return vehicle_id


async def discover_eligible_drivers(
    connection: asyncpg.Connection,
    *,
    task_id: UUID,
    pickup_lat: float,
    pickup_lon: float,
    required_capacity_kg: Decimal,
    route_duration_minutes: int,
    planning_start_at: datetime,
    excluded_driver_ids: list[UUID] | None = None,
) -> tuple[list[dict[str, Any]], int, str | None]:
    """
    Discover active, available, capacity-compatible, shift-compatible drivers
    within PostGIS search radii using controlled expansion and road-network matrices.
    Returns (eligible_candidates, radius_used_m, failure_reason).
    """
    excluded = excluded_driver_ids or []
    start_minute = planning_start_at.astimezone(timezone.utc).hour * 60 + planning_start_at.astimezone(timezone.utc).minute
    radii = search_radius_steps()
    last_radius = radii[-1]
    saw_any_in_radius = False
    last_rejection_reason: str | None = None

    for radius_m in radii:
        last_radius = radius_m
        rows = await connection.fetch(
            """
            SELECT
                u.id AS driver_id,
                u.full_name,
                v.id AS vehicle_id,
                v.capacity_kg,
                dp.max_concurrent_tasks,
                dp.active_task_count,
                dp.shift_start_minute,
                dp.shift_end_minute,
                ST_Y(COALESCE(dll.location, dp.home_location)::geometry) AS driver_lat,
                ST_X(COALESCE(dll.location, dp.home_location)::geometry) AS driver_lon,
                ST_Distance(
                    COALESCE(dll.location, dp.home_location),
                    ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography
                ) AS straight_distance_m
            FROM platform_users u
            JOIN driver_profiles dp ON dp.driver_id = u.id
            JOIN vehicles v ON v.id = dp.vehicle_id
            LEFT JOIN driver_live_locations dll
              ON dll.driver_id = u.id
             AND dll.updated_at >= now() - interval '15 minutes'
            WHERE u.role = 'driver'
              AND u.is_active = true
              AND dp.is_available = true
              AND dp.active_task_count < dp.max_concurrent_tasks
              AND v.is_active = true
              AND v.capacity_kg >= $3
              AND NOT (u.id = ANY($4::uuid[]))
              AND NOT EXISTS (
                  SELECT 1 FROM driver_task_assignments a
                  WHERE a.task_id = $5 AND a.driver_id = u.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM driver_task_assignments a
                  WHERE a.driver_id = u.id
                    AND a.status = 'offered'
                    AND (a.expires_at IS NULL OR a.expires_at > now())
              )
              AND COALESCE(dll.location, dp.home_location) IS NOT NULL
              AND ST_DWithin(
                  COALESCE(dll.location, dp.home_location),
                  ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography,
                  $6
              )
            ORDER BY straight_distance_m ASC, dp.active_task_count ASC, u.created_at ASC
            LIMIT 25
            """,
            pickup_lon,
            pickup_lat,
            required_capacity_kg,
            excluded,
            task_id,
            float(radius_m),
        )
        if not rows:
            continue

        saw_any_in_radius = True
        points = [(pickup_lat, pickup_lon)] + [
            (float(r["driver_lat"]), float(r["driver_lon"])) for r in rows
        ]
        durations, distances, provider = await road_matrices(points)

        eligible: list[dict[str, Any]] = []
        for idx, row in enumerate(rows, start=1):
            approach_minutes = int(durations[idx][0])
            approach_distance_m = int(distances[idx][0])
            finish_minute = start_minute + approach_minutes + route_duration_minutes
            if start_minute < int(row["shift_start_minute"]) or finish_minute > int(row["shift_end_minute"]):
                last_rejection_reason = "Nearby drivers cannot complete the route within their working shift"
                continue
            eligible.append(
                {
                    "driver_id": row["driver_id"],
                    "full_name": row["full_name"],
                    "vehicle_id": row["vehicle_id"],
                    "capacity_kg": Decimal(row["capacity_kg"]),
                    "max_concurrent_tasks": int(row["max_concurrent_tasks"]),
                    "active_task_count": int(row["active_task_count"]),
                    "approach_minutes": approach_minutes,
                    "approach_distance_m": approach_distance_m,
                    "straight_distance_m": int(round(float(row["straight_distance_m"]))),
                    "routing_provider": provider,
                }
            )
        if eligible:
            return eligible, radius_m, None

    if saw_any_in_radius and last_rejection_reason:
        return [], last_radius, last_rejection_reason
    return [], last_radius, f"No available driver with >= {required_capacity_kg:g} kg capacity within {last_radius / 1000:.1f} km"


def compute_compensation_and_fit(
    *,
    route_distance_m: int,
    route_duration_minutes: int,
    approach_distance_m: int,
    approach_minutes: int,
    active_task_count: int,
    vehicle_capacity_kg: Decimal,
    required_capacity_kg: Decimal,
) -> tuple[int, float, int]:
    total_distance_m = route_distance_m + approach_distance_m
    total_minutes = route_duration_minutes + approach_minutes
    distance_km = total_distance_m / 1000.0
    compensation_cents = min(
        100_000,
        int(os.getenv("DRIVER_PAY_BASE_CENTS", "3000"))
        + int(distance_km * int(os.getenv("DRIVER_PAY_PER_KM_CENTS", "1000")))
        + total_minutes * int(os.getenv("DRIVER_PAY_PER_MINUTE_CENTS", "150")),
    )
    predicted_art = max(2.0, min(60.0, 5.0 + approach_minutes * 0.4 + active_task_count * 4.0))
    distance_penalty = min(45, int(approach_distance_m / 1000.0 * 2.0))
    load_penalty = active_task_count * 10
    util_bonus = 5 if vehicle_capacity_kg > 0 and (required_capacity_kg / vehicle_capacity_kg) >= Decimal("0.2") else 0
    fit_score = max(1, min(100, 95 - distance_penalty - load_penalty + util_bonus))
    return compensation_cents, predicted_art, fit_score


async def refresh_order_allocation_status(
    connection: asyncpg.Connection,
    planning_job_id: UUID,
    order_ids: list[UUID],
) -> None:
    for order_id in order_ids:
        route_state = await connection.fetchrow(
            """
            SELECT
                count(*)::int AS route_count,
                count(*) FILTER (
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM driver_task_assignments a
                        WHERE a.planning_job_id = $1
                          AND a.status IN ('offered', 'accepted', 'completed')
                          AND EXISTS (
                              SELECT 1
                              FROM route_stops anchor
                              WHERE anchor.task_id = a.task_id
                                AND anchor.planning_job_id = $1
                                AND anchor.vehicle_id = routes.vehicle_id
                          )
                    )
                )::int AS missing_routes,
                count(*) FILTER (
                    WHERE EXISTS (
                        SELECT 1
                        FROM driver_task_assignments a
                        WHERE a.planning_job_id = $1
                          AND a.status IN ('accepted', 'completed')
                          AND EXISTS (
                              SELECT 1
                              FROM route_stops anchor
                              WHERE anchor.task_id = a.task_id
                                AND anchor.planning_job_id = $1
                                AND anchor.vehicle_id = routes.vehicle_id
                          )
                    )
                )::int AS accepted_routes,
                max((
                    SELECT max(a.duration_minutes)
                    FROM driver_task_assignments a
                    WHERE a.planning_job_id = $1
                      AND a.status IN ('accepted', 'completed')
                      AND EXISTS (
                          SELECT 1
                          FROM route_stops anchor
                          WHERE anchor.task_id = a.task_id
                            AND anchor.planning_job_id = $1
                            AND anchor.vehicle_id = routes.vehicle_id
                      )
                )) AS estimated_delivery_minutes
            FROM (
                SELECT DISTINCT vehicle_id
                FROM route_stops
                WHERE planning_job_id = $1
                  AND order_id = $2
                  AND stop_type = 'delivery'
            ) routes
            """,
            planning_job_id,
            order_id,
        )
        if not route_state or not route_state["route_count"]:
            continue
        if route_state["missing_routes"]:
            allocation_status = "pending_driver"
        elif route_state["accepted_routes"] == route_state["route_count"]:
            allocation_status = "accepted"
        else:
            allocation_status = "offered"
        await connection.execute(
            """
            UPDATE orders
            SET driver_allocation_status = $2,
                driver_allocation_next_retry_at =
                    CASE WHEN $2 = 'pending_driver' THEN driver_allocation_next_retry_at ELSE NULL END,
                driver_allocation_failure_reason =
                    CASE WHEN $2 = 'pending_driver' THEN driver_allocation_failure_reason ELSE NULL END,
                estimated_delivery_minutes =
                    CASE WHEN $2 = 'accepted' THEN COALESCE($3, estimated_delivery_minutes)
                         ELSE estimated_delivery_minutes END,
                updated_at = now()
            WHERE id = $1 AND status = 'planning'
            """,
            order_id,
            allocation_status,
            route_state["estimated_delivery_minutes"],
        )


async def allocate_driver_for_planning_job(
    connection: asyncpg.Connection,
    planning_job_id: UUID,
    route_vehicle_id: UUID | None = None,
) -> dict[str, Any]:
    """
    Discover eligible drivers for a planned route and allocate using CP-SAT (solve_fair_allocation).
    Must be called inside a transaction.
    """
    job = await connection.fetchrow(
        "SELECT id, status, payload, result FROM planning_jobs WHERE id = $1 FOR UPDATE",
        planning_job_id,
    )
    if not job or job["status"] != "succeeded":
        return {"allocated": False, "reason": "Planning job has not succeeded"}

    payload = json.loads(job["payload"]) if isinstance(job["payload"], str) else job["payload"]
    result = json.loads(job["result"]) if isinstance(job["result"], str) else job["result"]
    routes = [r for r in (result or {}).get("routes", []) if r.get("stops")]
    if not routes:
        return {"allocated": False, "reason": "No non-empty routes in planning result"}

    if route_vehicle_id is None and len(routes) > 1:
        route_results = [
            await allocate_driver_for_planning_job(
                connection,
                planning_job_id,
                UUID(route["vehicle_id"]),
            )
            for route in routes
        ]
        return {
            "allocated": any(item.get("allocated", False) for item in route_results),
            "routes": route_results,
        }
    route = next(
        (item for item in routes if route_vehicle_id is None or UUID(item["vehicle_id"]) == route_vehicle_id),
        None,
    )
    if route is None:
        return {"allocated": False, "reason": "Route vehicle is not part of this planning job"}
    route_stops = route["stops"]
    task_id = UUID(route_stops[0]["stop_id"])
    route_vehicle_id = UUID(route["vehicle_id"])

    # Idempotency guard: if an active offered or accepted assignment already exists for this task, do nothing.
    existing_active = await connection.fetchrow(
        """
        SELECT id, driver_id, status
        FROM driver_task_assignments
        WHERE task_id = $1 AND status IN ('offered', 'accepted')
        FOR UPDATE
        """,
        task_id,
    )
    if existing_active:
        return {
            "allocated": True,
            "assignment_id": str(existing_active["id"]),
            "driver_id": str(existing_active["driver_id"]),
            "status": existing_active["status"],
            "replayed": True,
        }

    # Determine pickup anchor, required capacity, and order IDs.
    first_pickup = await connection.fetchrow(
        """
        SELECT rs.order_id,
               ST_Y(rs.location::geometry) AS lat,
               ST_X(rs.location::geometry) AS lon
        FROM route_stops rs
        WHERE rs.planning_job_id = $1 AND rs.vehicle_id = $2
        ORDER BY CASE WHEN rs.stop_type = 'pickup' THEN 0 ELSE 1 END, rs.sequence_number
        LIMIT 1
        """,
        planning_job_id,
        route_vehicle_id,
    )
    if not first_pickup:
        return {"allocated": False, "reason": "No route stops found for planning job"}

    order_ids = await connection.fetch(
        """
        SELECT DISTINCT order_id
        FROM route_stops
        WHERE planning_job_id = $1 AND vehicle_id = $2 AND order_id IS NOT NULL
        """,
        planning_job_id,
        route_vehicle_id,
    )
    order_id_list = [r["order_id"] for r in order_ids]

    required_kg = Decimal("0")
    route_task_ids = {str(stop["stop_id"]) for stop in route_stops}
    for stop in (payload.get("problem", {}) or {}).get("stops", []):
        if stop.get("stop_type") == "pickup" and str(stop.get("stop_id")) in route_task_ids:
            required_kg += Decimal(str(stop.get("quantity_kg", "0")))
    if required_kg <= 0:
        required_kg = Decimal("1")

    route_distance_m = int(route.get("distance_metres", 0))
    route_duration_min = int(route.get("drive_minutes", 0)) + int(route.get("service_minutes", 0))
    raw_start = (payload.get("problem", {}) or {}).get("planning_start_at")
    planning_start_at = (
        datetime.fromisoformat(raw_start.replace("Z", "+00:00"))
        if isinstance(raw_start, str)
        else datetime.now(timezone.utc)
    )

    eligible, radius_used_m, failure_reason = await discover_eligible_drivers(
        connection,
        task_id=task_id,
        pickup_lat=float(first_pickup["lat"]),
        pickup_lon=float(first_pickup["lon"]),
        required_capacity_kg=required_kg,
        route_duration_minutes=route_duration_min,
        planning_start_at=planning_start_at,
    )

    retry_seconds = driver_allocation_retry_seconds()
    if not eligible:
        for oid in order_id_list:
            await connection.execute(
                """
                UPDATE orders
                SET driver_allocation_status = 'pending_driver',
                    driver_allocation_attempts = driver_allocation_attempts + 1,
                    driver_allocation_next_retry_at = now() + ($2 * interval '1 second'),
                    driver_allocation_failure_reason = $3,
                    driver_eligible_count = 0,
                    driver_search_radius_m = $4,
                    updated_at = now()
                WHERE id = $1 AND status = 'planning'
                """,
                oid,
                retry_seconds,
                failure_reason,
                radius_used_m,
            )
        await refresh_order_allocation_status(connection, planning_job_id, order_id_list)
        return {
            "allocated": False,
            "reason": failure_reason,
            "eligible_count": 0,
            "search_radius_m": radius_used_m,
        }

    # Query 7-day accepted/completed task counts for fairness regularization.
    driver_ids = [d["driver_id"] for d in eligible]
    prior_rows = await connection.fetch(
        """
        SELECT driver_id, count(*)::int AS cnt
        FROM driver_task_assignments
        WHERE driver_id = ANY($1::uuid[])
          AND status IN ('accepted', 'completed')
          AND created_at >= now() - interval '7 days'
        GROUP BY driver_id
        """,
        driver_ids,
    )
    prior_load = {r["driver_id"]: int(r["cnt"]) for r in prior_rows}

    pay_quotes_by_id: dict[UUID, dict[str, Any]] = {}
    quote_records: dict[UUID, dict[str, Any]] = {}
    candidate_inputs: list[AllocationCandidateInput] = []
    driver_inputs: list[AllocationDriverInput] = []
    driver_meta: dict[UUID, dict[str, Any]] = {}

    for d in eligible:
        comp_cents, pred_art, fit_score = compute_compensation_and_fit(
            route_distance_m=route_distance_m,
            route_duration_minutes=route_duration_min,
            approach_distance_m=d["approach_distance_m"],
            approach_minutes=d["approach_minutes"],
            active_task_count=d["active_task_count"],
            vehicle_capacity_kg=d["capacity_kg"],
            required_capacity_kg=required_kg,
        )
        qid = uuid4()
        quote_dict = {
            "task_id": str(task_id),
            "model_version": "automatic-rate-card-v2",
            "offered_compensation_cents": comp_cents,
            "offered_compensation_currency": round(comp_cents / 100, 2),
            "predicted_acceptance_minutes": pred_art,
            "target_acceptance_minutes": 30.0,
            "target_met": pred_art <= 30.0,
            "warning": "Compensation includes route + approach distance/duration.",
        }
        pay_quotes_by_id[qid] = quote_dict
        quote_records[qid] = {
            "quote": quote_dict,
            "driver": d,
            "compensation_cents": comp_cents,
            "predicted_art": pred_art,
            "fit_score": fit_score,
        }
        remaining_slots = max(1, d["max_concurrent_tasks"] - d["active_task_count"])
        driver_inputs.append(AllocationDriverInput(driver_id=d["driver_id"], max_tasks_this_round=remaining_slots))
        candidate_inputs.append(
            AllocationCandidateInput(
                task_id=task_id,
                driver_id=d["driver_id"],
                pay_quote_id=qid,
                fit_score=fit_score,
                available=True,
            )
        )
        driver_meta[d["driver_id"]] = d

    alloc_request = DriverAllocationRequest(
        tasks=[AllocationTaskInput(task_id=task_id, compensation_budget_cents=100_000, allow_target_miss=True)],
        drivers=driver_inputs,
        candidates=candidate_inputs,
    )
    alloc_result = solve_fair_allocation(alloc_request, pay_quotes_by_id, prior_load)
    if not alloc_result.get("assignments"):
        reason = alloc_result.get("objective_note") or "Optimizer could not assign any eligible driver"
        for oid in order_id_list:
            await connection.execute(
                """
                UPDATE orders
                SET driver_allocation_status = 'pending_driver',
                    driver_allocation_attempts = driver_allocation_attempts + 1,
                    driver_allocation_next_retry_at = now() + ($2 * interval '1 second'),
                    driver_allocation_failure_reason = $3,
                    driver_eligible_count = $5,
                    driver_search_radius_m = $4,
                    updated_at = now()
                WHERE id = $1 AND status = 'planning'
                """,
                oid,
                retry_seconds,
                reason,
                radius_used_m,
                len(eligible),
            )
        await refresh_order_allocation_status(connection, planning_job_id, order_id_list)
        return {"allocated": False, "reason": reason, "eligible_count": len(eligible)}

    winner = alloc_result["assignments"][0]
    chosen_driver_id = UUID(winner["driver_id"])
    chosen_quote_id = UUID(winner["pay_quote_id"])
    chosen_rec = quote_records[chosen_quote_id]
    chosen_driver = chosen_rec["driver"]

    run_id = uuid4()
    assignment_id = uuid4()
    expiry_seconds = driver_offer_expiry_seconds()
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expiry_seconds)

    total_distance_m = route_distance_m + chosen_driver["approach_distance_m"]
    total_duration_min = route_duration_min + chosen_driver["approach_minutes"]

    quote_key = f"auto-pay:{planning_job_id}:{chosen_driver_id}:{assignment_id}"
    quote_hash = hashlib.sha256(quote_key.encode()).hexdigest()
    await connection.execute(
        """
        INSERT INTO pay_quotes(
            id, task_id, idempotency_key, request_hash, model_version, calibration, context,
            offered_compensation_cents, predicted_acceptance_minutes, target_acceptance_minutes, target_met, result
        ) VALUES ($1, $2, $3, $4, 'automatic-rate-card-v2', $5::jsonb, $6::jsonb, $7, $8, 30, $9, $10::jsonb)
        """,
        chosen_quote_id,
        task_id,
        quote_key,
        quote_hash,
        json.dumps({"basis": "route+approach rate card", "currency": "INR"}),
        json.dumps(
            {
                "route_distance_metres": route_distance_m,
                "approach_distance_metres": chosen_driver["approach_distance_m"],
                "route_duration_minutes": route_duration_min,
                "approach_minutes": chosen_driver["approach_minutes"],
                "search_radius_m": radius_used_m,
            }
        ),
        chosen_rec["compensation_cents"],
        chosen_rec["predicted_art"],
        chosen_rec["quote"]["target_met"],
        json.dumps(chosen_rec["quote"]),
    )

    alloc_payload = {**alloc_result, "allocation_run_id": str(run_id)}
    run_key = f"auto-allocation:{planning_job_id}:{run_id}"
    await connection.execute(
        """
        INSERT INTO allocation_runs (id, idempotency_key, request_hash, status, result)
        VALUES ($1, $2, $3, $4, $5::jsonb)
        """,
        run_id,
        run_key,
        hashlib.sha256(run_key.encode()).hexdigest(),
        alloc_result["status"],
        json.dumps(alloc_payload),
    )

    await connection.execute(
        """
        INSERT INTO driver_task_assignments (
            id, allocation_run_id, task_id, driver_id, pay_quote_id,
            compensation_cents, predicted_acceptance_minutes, fit_score,
            status, planning_job_id, vehicle_id, expires_at,
            distance_metres, duration_minutes, search_radius_m
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'offered', $9, $10, $11, $12, $13, $14)
        """,
        assignment_id,
        run_id,
        task_id,
        chosen_driver_id,
        chosen_quote_id,
        chosen_rec["compensation_cents"],
        chosen_rec["predicted_art"],
        chosen_rec["fit_score"],
        planning_job_id,
        chosen_driver["vehicle_id"],
        expires_at,
        total_distance_m,
        total_duration_min,
        radius_used_m,
    )

    await connection.execute(
        "UPDATE route_stops SET status = 'offered', updated_at = now() WHERE planning_job_id = $1 AND vehicle_id = $2",
        planning_job_id,
        route_vehicle_id,
    )

    for oid in order_id_list:
        await connection.execute(
            """
            UPDATE orders
            SET driver_allocation_status = 'offered',
                driver_allocation_attempts = driver_allocation_attempts + 1,
                driver_allocation_next_retry_at = NULL,
                driver_allocation_failure_reason = NULL,
                driver_eligible_count = $2,
                driver_search_radius_m = $3,
                updated_at = now()
            WHERE id = $1 AND status = 'planning'
            """,
            oid,
            len(eligible),
            radius_used_m,
        )
        await connection.execute(
            """
            INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
            VALUES ('order', $1, 'order.driver_offers_created', $2::jsonb)
            """,
            oid,
            json.dumps({"order_id": str(oid), "assignment_id": str(assignment_id)}),
        )
    await refresh_order_allocation_status(connection, planning_job_id, order_id_list)

    await connection.execute(
        """
        INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
        VALUES ('driver_assignment', $1, 'driver.assignment_offered', $2::jsonb)
        """,
        assignment_id,
        json.dumps(
            {
                "assignment_id": str(assignment_id),
                "driver_id": str(chosen_driver_id),
                "planning_job_id": str(planning_job_id),
                "expires_at": expires_at.isoformat(),
            }
        ),
    )

    return {
        "allocated": True,
        "assignment_id": str(assignment_id),
        "driver_id": str(chosen_driver_id),
        "vehicle_id": str(chosen_driver["vehicle_id"]),
        "eligible_count": len(eligible),
        "search_radius_m": radius_used_m,
        "expires_at": expires_at.isoformat(),
    }


async def respond_to_assignment_atomic(
    connection: asyncpg.Connection,
    *,
    assignment_id: UUID,
    new_status: str,
    driver_id: UUID | None = None,
    note: str | None = None,
    idempotency_key: str | None = None,
    request_hash: str | None = None,
) -> dict[str, Any]:
    """
    Atomically accept or decline a driver assignment offer inside an active transaction.
    Enforces expiry, driver capacity locking, and automatic re-allocation on decline.
    """
    assignment = await connection.fetchrow(
        """
        SELECT a.id, a.task_id, a.driver_id, a.status, a.expires_at, a.planning_job_id,
               a.duration_minutes, rs.planning_job_id AS stop_job_id, rs.vehicle_id AS route_vehicle_id
        FROM driver_task_assignments a
        LEFT JOIN route_stops rs ON rs.task_id = a.task_id
        WHERE a.id = $1
        FOR UPDATE OF a
        """,
        assignment_id,
    )
    if assignment is None:
        raise KeyError("Driver assignment not found")
    if driver_id is not None and assignment["driver_id"] != driver_id:
        raise KeyError("Driver assignment not found")

    if assignment["status"] != "offered":
        raise ValueError("Assignment has already been answered")

    now_utc = datetime.now(timezone.utc)
    job_id = assignment["planning_job_id"] or assignment["stop_job_id"]
    route_vehicle_id = assignment["route_vehicle_id"]

    if assignment["expires_at"] is not None and assignment["expires_at"] <= now_utc:
        await connection.execute(
            "UPDATE driver_task_assignments SET status = 'expired', expired_at = now() WHERE id = $1",
            assignment_id,
        )
        if job_id and route_vehicle_id:
            route_order_ids = [
                row["order_id"]
                for row in await connection.fetch(
                    """
                    SELECT DISTINCT order_id
                    FROM route_stops
                    WHERE planning_job_id = $1 AND vehicle_id = $2
                      AND order_id IS NOT NULL AND stop_type = 'delivery'
                    """,
                    job_id,
                    route_vehicle_id,
                )
            ]
            await connection.execute(
                "UPDATE route_stops SET status = 'planned', updated_at = now() WHERE planning_job_id = $1 AND vehicle_id = $2 AND status = 'offered'",
                job_id,
                route_vehicle_id,
            )
            await connection.execute(
                """
                UPDATE orders
                SET driver_allocation_status = 'searching',
                    driver_allocation_next_retry_at = now(),
                    updated_at = now()
                WHERE id = ANY($1::uuid[]) AND status = 'planning'
                """,
                route_order_ids,
            )
            await refresh_order_allocation_status(connection, job_id, route_order_ids)
        raise ValueError("Assignment offer has expired")

    if new_status == "accepted":
        profile = await connection.fetchrow(
            """
            SELECT driver_id, is_available, max_concurrent_tasks, active_task_count
            FROM driver_profiles
            WHERE driver_id = $1
            FOR UPDATE
            """,
            assignment["driver_id"],
        )
        if profile is not None:
            if not profile["is_available"] or int(profile["active_task_count"]) >= int(profile["max_concurrent_tasks"]):
                raise ValueError("Driver has reached maximum concurrent delivery capacity")
            new_active = int(profile["active_task_count"]) + 1
            await connection.execute(
                """
                UPDATE driver_profiles
                SET active_task_count = $2,
                    is_available = ($2 < max_concurrent_tasks),
                    updated_at = now()
                WHERE driver_id = $1
                """,
                assignment["driver_id"],
                new_active,
            )

        updated = await connection.fetchrow(
            """
            UPDATE driver_task_assignments
            SET status = 'accepted', responded_at = now()
            WHERE id = $1
            RETURNING id, task_id, driver_id, status
            """,
            assignment_id,
        )
        if job_id and route_vehicle_id:
            await connection.execute(
                "UPDATE route_stops SET status = 'assigned', updated_at = now() WHERE planning_job_id = $1 AND vehicle_id = $2 AND status = 'offered'",
                job_id,
                route_vehicle_id,
            )
            route_order_ids = [
                row["order_id"]
                for row in await connection.fetch(
                    """
                    SELECT DISTINCT order_id
                    FROM route_stops
                    WHERE planning_job_id = $1 AND vehicle_id = $2
                      AND order_id IS NOT NULL AND stop_type = 'delivery'
                    """,
                    job_id,
                    route_vehicle_id,
                )
            ]
            await refresh_order_allocation_status(connection, job_id, route_order_ids)
        else:
            await connection.execute(
                "UPDATE route_stops SET status = 'assigned', updated_at = now() WHERE task_id = $1 AND status = 'offered'",
                assignment["task_id"],
            )
    else:
        updated = await connection.fetchrow(
            """
            UPDATE driver_task_assignments
            SET status = 'declined', responded_at = now()
            WHERE id = $1
            RETURNING id, task_id, driver_id, status
            """,
            assignment_id,
        )
        if job_id and route_vehicle_id:
            await connection.execute(
                "UPDATE route_stops SET status = 'planned', updated_at = now() WHERE planning_job_id = $1 AND vehicle_id = $2 AND status = 'offered'",
                job_id,
                route_vehicle_id,
            )
            route_order_ids = [
                row["order_id"]
                for row in await connection.fetch(
                    """
                    SELECT DISTINCT order_id
                    FROM route_stops
                    WHERE planning_job_id = $1 AND vehicle_id = $2
                      AND order_id IS NOT NULL AND stop_type = 'delivery'
                    """,
                    job_id,
                    route_vehicle_id,
                )
            ]
            await connection.execute(
                """
                UPDATE orders
                SET driver_allocation_status = 'searching',
                    driver_allocation_next_retry_at = now(),
                    updated_at = now()
                WHERE id = ANY($1::uuid[]) AND status = 'planning'
                """,
                route_order_ids,
            )
            await refresh_order_allocation_status(connection, job_id, route_order_ids)
        else:
            await connection.execute(
                "UPDATE route_stops SET status = 'planned', updated_at = now() WHERE task_id = $1 AND status = 'offered'",
                assignment["task_id"],
            )

    await connection.execute(
        """
        INSERT INTO outbox_events (
            aggregate_type, aggregate_id, event_type, payload, idempotency_key, request_hash
        ) VALUES ('driver_assignment', $1, $2, $3::jsonb, $4, $5)
        """,
        assignment_id,
        f"driver.assignment_{new_status}",
        json.dumps(
            {
                "assignment_id": str(assignment_id),
                "driver_id": str(assignment["driver_id"]),
                "status": new_status,
                "note": note,
            }
        ),
        idempotency_key,
        request_hash,
    )

    if new_status == "declined" and job_id:
        await allocate_driver_for_planning_job(connection, job_id)

    return dict(updated)


async def release_driver_capacity_for_order(
    connection: asyncpg.Connection,
    order_id: UUID,
    final_assignment_status: str = "completed",
) -> None:
    """Release driver capacity only when every delivery stop on the route is terminal."""
    assignments = await connection.fetch(
        """
        SELECT a.id, a.driver_id, a.status,
               NOT EXISTS (
                   SELECT 1
                   FROM route_stops pending
                   WHERE pending.planning_job_id = anchor.planning_job_id
                     AND pending.vehicle_id = anchor.vehicle_id
                     AND pending.stop_type = 'delivery'
                     AND pending.status NOT IN ('delivered', 'failed')
               ) AS route_finished,
               EXISTS (
                   SELECT 1
                   FROM route_stops failed
                   WHERE failed.planning_job_id = anchor.planning_job_id
                     AND failed.vehicle_id = anchor.vehicle_id
                     AND failed.stop_type = 'delivery'
                     AND failed.status = 'failed'
               ) AS route_failed
        FROM driver_task_assignments a
        JOIN route_stops anchor ON anchor.task_id = a.task_id
        WHERE a.status IN ('offered', 'accepted')
          AND EXISTS (
              SELECT 1
              FROM route_stops related
              WHERE related.order_id = $1
                AND related.planning_job_id = anchor.planning_job_id
                AND related.vehicle_id = anchor.vehicle_id
                AND related.stop_type = 'delivery'
          )
        FOR UPDATE OF a
        """,
        order_id,
    )
    for row in assignments:
        if not row["route_finished"]:
            continue
        target_status = (
            "cancelled"
            if row["route_failed"] or row["status"] == "offered"
            else final_assignment_status
        )
        await connection.execute(
            "UPDATE driver_task_assignments SET status = $2 WHERE id = $1",
            row["id"],
            target_status,
        )
        if row["status"] == "accepted":
            profile = await connection.fetchrow(
                "SELECT driver_id, active_task_count, max_concurrent_tasks FROM driver_profiles WHERE driver_id = $1 FOR UPDATE",
                row["driver_id"],
            )
            if profile is not None:
                new_active = max(0, int(profile["active_task_count"]) - 1)
                await connection.execute(
                    """
                    UPDATE driver_profiles
                    SET active_task_count = $2,
                        is_available = ($2 < max_concurrent_tasks),
                        updated_at = now()
                    WHERE driver_id = $1
                    """,
                    row["driver_id"],
                    new_active,
                )
    # Nudge pending_driver orders so the worker retries immediately now that capacity freed up.
    if assignments:
        await connection.execute(
            """
            UPDATE orders
            SET driver_allocation_next_retry_at = now()
            WHERE status = 'planning' AND driver_allocation_status = 'pending_driver'
            """
        )


async def process_expired_offers(pool: asyncpg.Pool) -> int:
    """Expire unaccepted driver offers past expires_at and trigger reallocation."""
    expired_count = 0
    async with pool.acquire() as connection:
        async with connection.transaction():
            stale = await connection.fetch(
                """
                SELECT a.id, a.task_id, a.driver_id, a.planning_job_id,
                       rs.planning_job_id AS stop_job_id, rs.vehicle_id AS route_vehicle_id
                FROM driver_task_assignments a
                LEFT JOIN route_stops rs ON rs.task_id = a.task_id
                WHERE a.status = 'offered'
                  AND a.expires_at IS NOT NULL
                  AND a.expires_at <= now()
                ORDER BY a.expires_at ASC
                LIMIT 20
                FOR UPDATE OF a SKIP LOCKED
                """
            )
            jobs_to_retry: list[UUID] = []
            for row in stale:
                expired_count += 1
                await connection.execute(
                    "UPDATE driver_task_assignments SET status = 'expired', expired_at = now() WHERE id = $1",
                    row["id"],
                )
                job_id = row["planning_job_id"] or row["stop_job_id"]
                if job_id and row["route_vehicle_id"]:
                    route_order_ids = [
                        item["order_id"]
                        for item in await connection.fetch(
                            """
                            SELECT DISTINCT order_id
                            FROM route_stops
                            WHERE planning_job_id = $1 AND vehicle_id = $2
                              AND order_id IS NOT NULL AND stop_type = 'delivery'
                            """,
                            job_id,
                            row["route_vehicle_id"],
                        )
                    ]
                    await connection.execute(
                        "UPDATE route_stops SET status = 'planned', updated_at = now() WHERE planning_job_id = $1 AND vehicle_id = $2 AND status = 'offered'",
                        job_id,
                        row["route_vehicle_id"],
                    )
                    await connection.execute(
                        """
                        UPDATE orders
                        SET driver_allocation_status = 'searching',
                            driver_allocation_next_retry_at = now(),
                            updated_at = now()
                        WHERE id = ANY($1::uuid[]) AND status = 'planning'
                        """,
                        route_order_ids,
                    )
                    await refresh_order_allocation_status(connection, job_id, route_order_ids)
                    if job_id not in jobs_to_retry:
                        jobs_to_retry.append(job_id)
                await connection.execute(
                    """
                    INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
                    VALUES ('driver_assignment', $1, 'driver.assignment_expired', $2::jsonb)
                    """,
                    row["id"],
                    json.dumps({"assignment_id": str(row["id"]), "driver_id": str(row["driver_id"])}),
                )
            for job_id in jobs_to_retry:
                await allocate_driver_for_planning_job(connection, job_id)
    return expired_count


async def process_pending_allocations(pool: asyncpg.Pool) -> int:
    """Retry automatic driver allocation for orders waiting in searching or pending_driver state."""
    retried = 0
    async with pool.acquire() as connection:
        async with connection.transaction():
            pending_jobs = await connection.fetch(
                """
                SELECT o.id, o.planning_job_id
                FROM orders o
                JOIN planning_jobs pj ON pj.id = o.planning_job_id
                WHERE o.status = 'planning'
                  AND pj.status = 'succeeded'
                  AND o.driver_allocation_status IN ('searching', 'pending_driver')
                  AND (o.driver_allocation_next_retry_at IS NULL OR o.driver_allocation_next_retry_at <= now())
                ORDER BY o.driver_allocation_next_retry_at NULLS FIRST, o.created_at, o.id
                LIMIT 50
                FOR UPDATE OF o SKIP LOCKED
                """
            )
            processed_jobs: set[UUID] = set()
            for row in pending_jobs:
                planning_job_id = row["planning_job_id"]
                if planning_job_id in processed_jobs:
                    continue
                processed_jobs.add(planning_job_id)
                retried += 1
                await allocate_driver_for_planning_job(connection, planning_job_id)
    return retried
