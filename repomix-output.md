This file is a merged representation of a subset of the codebase, containing files not matching ignore patterns, combined into a single document by Repomix.
The content has been processed where security check has been disabled.

# File Summary

## Purpose
This file contains a packed representation of a subset of the repository's contents that is considered the most important context.
It is designed to be easily consumable by AI systems for analysis, code review,
or other automated processes.

## File Format
The content is organized as follows:
1. This summary section
2. Repository information
3. Directory structure
4. Repository files (if enabled)
5. Multiple file entries, each consisting of:
  a. A header with the file path (## File: path/to/file)
  b. The full contents of the file in a code block

## Usage Guidelines
- This file should be treated as read-only. Any changes should be made to the
  original repository files, not this packed version.
- When processing this file, use the file path to distinguish
  between different files in the repository.
- Be aware that this file may contain sensitive information. Handle it with
  the same level of security as you would the original repository.

## Notes
- Some files may have been excluded based on .gitignore rules and Repomix's configuration
- Binary files are not included in this packed representation. Please refer to the Repository Structure section for a complete list of file paths, including binary files
- Files matching these patterns are excluded: .env, .env.*, report.pdf, report.tex, references.bib, static/images/**, ven/**, venv/**, .venv/**, **/__pycache__/**, **/*.pyc, **/.pytest_cache/**, *.log, repomix-output.md
- Files matching patterns in .gitignore are excluded
- Files matching default ignore patterns are excluded
- Security check has been disabled - content may contain sensitive information
- Files are sorted by Git change count (files with more changes are at the bottom)

# Directory Structure
````
app/
  allocation.py
  cache.py
  db.py
  driver_allocation.py
  fulfillment.py
  geocoding.py
  main.py
  notifications.py
  optimizer.py
  payments.py
  pricing.py
  schemas.py
  ui.py
  worker.py
migrations/
  001_route_solver.sql
  002_fair_pricing_allocation.sql
  003_platform_operations.sql
  004_frontend_accounts.sql
  005_customer_address_and_flexible_delivery.sql
  006_automatic_fulfillment.sql
  007_vendor_role_constraint.sql
  008_customer_checkout_fees_and_cod.sql
  009_payments_tracking_notifications.sql
  010_automatic_driver_allocation.sql
  011_customer_driver_display_name.sql
tests/
  test_automatic_driver_allocation.py
  test_contract.py
  test_customer_tracking.py
  test_fair_allocation.py
  test_fair_pricing.py
  test_farmer_product_validation.py
  test_fulfillment.py
  test_operations_dashboard.py
  test_optimizer.py
  test_workspace_sessions.py
.gitignore
driver_pipeline.png
extend.txt
fair_allocation.png
FarmFresh Delivery System Architecture.png
frontend.md
README_RUN.md
README.md
requirements.txt
schema.sql
seed_demo.sql
system_architecture.png
````

# Files

## File: app/driver_allocation.py
````python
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
````

## File: migrations/010_automatic_driver_allocation.sql
````sql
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
````

## File: migrations/011_customer_driver_display_name.sql
````sql
ALTER TABLE driver_profiles
    ADD COLUMN IF NOT EXISTS customer_display_name text;
````

## File: tests/test_automatic_driver_allocation.py
````python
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
````

## File: tests/test_customer_tracking.py
````python
from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.ui import (
    build_customer_tracking_payload,
    customer_tracking_timeline,
    customer_tracking_state,
    render_customer_tracking_page,
    render_customer_tracking_script,
)


def _payload(
    *,
    order_status: str = "planning",
    allocation_status: str = "searching",
    planning_status: str | None = "succeeded",
    assignments: list[dict] | None = None,
    eligible_count: int | None = 2,
    radius_m: int | None = 5000,
    delivery_route_count: int = 1,
    pickup_total: int = 1,
    pickup_completed: int = 0,
    approximate_location: dict | None = None,
):
    order = {
        "id": uuid4(),
        "status": order_status,
        "driver_allocation_status": allocation_status,
        "driver_allocation_attempts": 2,
        "driver_eligible_count": eligible_count,
        "driver_search_radius_m": radius_m,
        "delivery_address": "12 Example Road, Bengaluru",
        "estimated_total_paise": 12500,
        "items_subtotal_paise": 10000,
        "platform_fee_paise": 500,
        "delivery_fee_paise": 2000,
        "payment_method": "cash_on_delivery",
        "payment_status": "pending",
        "estimated_delivery_minutes": 35,
        "created_at": datetime(2026, 1, 2, tzinfo=timezone.utc),
        "has_delivery_location": True,
        "planning_status": planning_status,
        "delivery_route_count": delivery_route_count,
    }
    farms = [
        {
            "farm_name": "Demo Farm",
            "product_name": "Tomatoes",
            "requested_quantity": "2",
            "confirmed_quantity": "2",
            "unit": "kg",
            "status": "confirmed",
        }
    ]
    payload = build_customer_tracking_payload(
        order,
        [{"name": "Tomatoes", "quantity": "2", "unit": "kg"}],
        farms,
        {
            "pickup_total": pickup_total,
            "pickup_completed": pickup_completed,
            "delivery_total": 1,
            "delivery_completed": 0,
            "delivered_at": None,
        },
        assignments or [],
        approximate_location,
    )
    stage, message, detail = customer_tracking_state(payload)
    payload.update(
        stage=stage,
        message=message,
        detail=detail,
        timeline=customer_tracking_timeline(payload),
    )
    return payload


@pytest.mark.parametrize(
    ("payload", "expected_stage"),
    [
        (_payload(order_status="sourcing", allocation_status="not_started", planning_status=None), "supply"),
        (_payload(order_status="confirmed", allocation_status="not_started", planning_status="queued"), "route_planning"),
        (_payload(eligible_count=0), "searching"),
        (_payload(assignments=[{"status": "offered"}]), "offer_pending"),
        (_payload(assignments=[{"status": "declined"}]), "searching"),
        (_payload(assignments=[{"status": "expired"}]), "searching"),
        (_payload(assignments=[{"status": "accepted"}]), "driver_assigned"),
        (_payload(order_status="dispatched", assignments=[{"status": "accepted"}]), "picked_up"),
        (_payload(order_status="delivered", assignments=[{"status": "completed"}]), "delivered"),
        (_payload(order_status="needs_review", allocation_status="not_started", planning_status=None), "needs_review"),
    ],
)
def test_tracking_state_covers_order_and_assignment_lifecycle(payload, expected_stage):
    assert customer_tracking_state(payload)[0] == expected_stage
    assert customer_tracking_timeline(payload)[0] == {
        "id": "order_placed",
        "label": "Order placed",
        "state": "done",
    }


def test_pickup_timeline_distinguishes_waiting_from_active_pickup():
    waiting = _payload(assignments=[{"status": "accepted"}])
    assert waiting["timeline"][4] == {
        "id": "pickup",
        "label": "Waiting for farm pickup",
        "state": "current",
    }

    collecting = _payload(assignments=[{"status": "accepted"}], pickup_total=2, pickup_completed=1)
    assert collecting["stage"] == "pickup_in_progress"
    assert collecting["timeline"][4] == {
        "id": "pickup",
        "label": "Your order is being picked up",
        "state": "current",
    }


def test_tracking_payload_is_privacy_safe_and_only_shows_assignment_after_acceptance():
    pending = _payload(assignments=[{"status": "offered", "driver_id": uuid4(), "phone": "+15555550123"}])
    assert pending["assignment"]["drivers"] == []

    assigned = _payload(
        assignments=[
            {
                "status": "accepted",
                "driver_id": uuid4(),
                "customer_display_name": "Ravi",
                "vehicle_type": "bike",
                "phone": "+15555550123",
                "internal_score": 99,
            }
        ],
        approximate_location={
            "latitude": 12.345678,
            "longitude": 77.123456,
            "updated_at": datetime(2026, 1, 2, tzinfo=timezone.utc),
            "driver_id": uuid4(),
        },
    )
    serialized = json.dumps(assigned)
    assert assigned["assignment"]["drivers"] == [{"display_name": "Ravi", "vehicle_type": "bike"}]
    assert assigned["approximate_location"]["latitude"] == 12.35
    assert assigned["approximate_location"]["longitude"] == 77.12
    assert "+15555550123" not in serialized
    assert "internal_score" not in serialized
    assert "driver_id" not in serialized
    assert assigned["eta_minutes"] == 35


def test_search_ui_only_renders_backend_supplied_radius_and_count():
    payload = _payload(eligible_count=0, radius_m=15000)
    page = render_customer_tracking_page(payload)
    assert "Finding your delivery partner" in page
    assert "Latest search reached 15.0 km" in page
    assert "No available delivery partners matched the latest search" in page
    assert 'class="radar-sweep"' in page
    assert "driver-marker" not in page
    script = render_customer_tracking_script(payload, 7000)
    assert "previousSearchRadius" in script
    assert "checking a wider area now" in script

    unknown = _payload(eligible_count=None, radius_m=None, delivery_route_count=2)
    unknown_page = render_customer_tracking_page(unknown)
    initial_markup = unknown_page.split("<script>", 1)[0]
    assert "Latest search reached" not in initial_markup
    assert "eligible delivery partner" not in initial_markup


def test_assigned_driver_is_rendered_with_approximate_location_only():
    payload = _payload(
        assignments=[{"status": "accepted", "customer_display_name": "Ravi", "vehicle_type": "bike"}],
        approximate_location={
            "latitude": 12.345678,
            "longitude": 77.123456,
            "updated_at": datetime(2026, 1, 2, tzinfo=timezone.utc),
        },
    )
    page = render_customer_tracking_page(payload)
    assert "Ravi" in page
    assert "bike" in page
    assert "12.35" in page
    assert "12.345678" not in page
    assert "Track delivery" in page


def test_tracking_polling_has_retry_abort_and_unmount_cleanup():
    payload = _payload()
    script = render_customer_tracking_script(payload, 7000)
    page = render_customer_tracking_page(payload)
    assert "AbortController" in script
    assert 'id="tracking-retry"' in page
    assert "Retry status update" in page
    assert 'addEventListener("pagehide",stop' in script
    assert 'removeEventListener("visibilitychange",visibilityChange)' in script
````

## File: tests/test_farmer_product_validation.py
````python
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.ui import parse_farmer_product_form


def _form(**overrides):
    values = {
        "name": "Tomatoes",
        "category": "Vegetable",
        "unit": "kg",
        "quantity": "2",
        "price": "45.50",
        "harvest_date": date.today().isoformat(),
    }
    values.update(overrides)
    return values


def test_farmer_product_form_parses_valid_values():
    assert parse_farmer_product_form(_form()) == (
        "Tomatoes",
        "Vegetable",
        "kg",
        Decimal("2"),
        Decimal("45.50"),
        date.today(),
    )


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"quantity": ""}, "quantity must be a number"),
        ({"quantity": "0"}, "at least 0.001"),
        ({"price": "0"}, "greater than"),
        ({"harvest_date": ""}, "valid harvest date"),
        ({"harvest_date": (date.today() - timedelta(days=1)).isoformat()}, "cannot be before today"),
        ({"name": " "}, "product name"),
    ],
)
def test_farmer_product_form_reports_the_invalid_field(overrides, message):
    with pytest.raises(HTTPException) as error:
        parse_farmer_product_form(_form(**overrides))

    assert error.value.status_code == 422
    assert message in error.value.detail.lower()
````

## File: tests/test_fulfillment.py
````python
from __future__ import annotations

import asyncio

from app.fulfillment import road_matrices


def test_road_matrices_uses_development_estimate_without_routing_url(monkeypatch) -> None:
    monkeypatch.delenv("ROUTING_BASE_URL", raising=False)

    times, distances, provider = asyncio.run(
        road_matrices([(21.24, 81.32), (21.25, 81.33)])
    )

    assert len(times) == len(distances) == 2
    assert all(len(row) == 2 for row in times + distances)
    assert times[0][0] == times[1][1] == 0
    assert times[0][1] > 0
    assert distances[0][1] > 0
    assert "development estimate" in provider
````

## File: tests/test_operations_dashboard.py
````python
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
from fastapi import FastAPI
from starlette.requests import Request

from app import ui


class _Connection:
    async def fetch(self, query: str):
        if query.startswith("SELECT status,count(*)::int count FROM orders"):
            return [{"status": "planning", "count": 1}]
        if "FROM orders o JOIN platform_users customer" in query:
            return []
        if query.startswith("SELECT id,status,error,created_at FROM planning_jobs"):
            return []
        if query.startswith("SELECT id,name FROM farms"):
            return []
        if "FROM produce_offers o JOIN farms f" in query:
            return []
        if query.startswith("WITH daily AS"):
            return []
        if query.startswith("SELECT p.name,vc.status,count(*)::int requests"):
            return []
        if query.startswith("SELECT status,count(*)::int stop_count FROM route_stops"):
            return []
        if "WHERE u.role IN ('customer','farmer','driver')" in query:
            return [
                {
                    "id": uuid4(),
                    "full_name": "Test Customer",
                    "email": "customer@example.test",
                    "phone": "+10000000001",
                    "role": "customer",
                    "is_active": True,
                    "farm_id": None,
                    "farm_name": None,
                    "farm_status": None,
                    "is_available": None,
                    "active_task_count": None,
                    "vehicle_type": None,
                    "customer_order_count": 1,
                },
                {
                    "id": uuid4(),
                    "full_name": "Test Farmer",
                    "email": "farmer@example.test",
                    "phone": "+10000000002",
                    "role": "farmer",
                    "is_active": True,
                    "farm_id": None,
                    "farm_name": None,
                    "farm_status": None,
                    "is_available": None,
                    "active_task_count": None,
                    "vehicle_type": None,
                    "customer_order_count": 0,
                },
                {
                    "id": uuid4(),
                    "full_name": "Test Driver",
                    "email": "driver@example.test",
                    "phone": "+10000000003",
                    "role": "driver",
                    "is_active": True,
                    "farm_id": None,
                    "farm_name": None,
                    "farm_status": None,
                    "is_available": True,
                    "active_task_count": 0,
                    "vehicle_type": "van",
                    "customer_order_count": 0,
                },
            ]
        raise AssertionError(f"Unexpected operations query: {query}")


class _Pool:
    @asynccontextmanager
    async def acquire(self):
        yield _Connection()


def _dashboard_request(query_string: bytes = b"") -> Request:
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/ui/dashboard",
            "raw_path": b"/ui/dashboard",
            "query_string": query_string,
            "root_path": "",
            "headers": [(b"host", b"localhost:8000")],
            "client": ("127.0.0.1", 1234),
            "server": ("localhost", 8000),
        }
    )


def test_operations_overview_only_shows_dashboard_sections(monkeypatch):
    user = {
        "id": uuid4(),
        "full_name": "Operations",
        "role": "operations",
        "csrf": "test-csrf",
        "workspace_session_links": "",
    }

    async def fake_current_user(request):
        assert request.url.path == "/ui/dashboard"
        return user

    def fake_get_pool(request):
        assert request.url.path == "/ui/dashboard"
        return _Pool()

    monkeypatch.setattr(ui, "current_user", fake_current_user)
    monkeypatch.setattr(ui, "get_pool", fake_get_pool)

    response = asyncio.run(ui.dashboard(_dashboard_request()))
    html = response.body.decode()

    assert "Order status overview" in html
    assert 'href="/ui/dashboard?section=orders"' in html
    assert 'href="/ui/dashboard?section=people"' in html
    assert "Test Customer" not in html
    assert "Add a farm" not in html
    assert "Farm &amp; supply management" not in html
    assert "<h3>Add an account</h3>" not in html


def test_operations_people_section_shows_only_people_and_applications(monkeypatch):
    user = {
        "id": uuid4(),
        "full_name": "Operations",
        "role": "operations",
        "csrf": "test-csrf",
        "workspace_session_links": "",
    }

    async def fake_current_user(request):
        assert request.url.path == "/ui/dashboard"
        return user

    def fake_get_pool(request):
        assert request.url.path == "/ui/dashboard"
        return _Pool()

    monkeypatch.setattr(ui, "current_user", fake_current_user)
    monkeypatch.setattr(ui, "get_pool", fake_get_pool)

    app = FastAPI()
    app.include_router(ui.router)

    async def get_people_section():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await client.get("/ui/dashboard?section=people")

    response = asyncio.run(get_people_section())
    html = response.text

    assert "Customers, farmers & delivery agents" in html
    assert "Test Customer" in html
    assert "Test Farmer" in html
    assert "Test Driver" in html
    assert "Available for offers" in html
    assert "Order status overview" not in html
    assert "Add a farm" not in html
    assert "<h3>Add an account</h3>" not in html
````

## File: tests/test_workspace_sessions.py
````python
from __future__ import annotations

from starlette.requests import Request

from app.ui import page, workspace_links, workspace_url


def _request(host: str = "localhost:8000", scheme: str = "http") -> Request:
    hostname, _, port = host.partition(":")
    server = (hostname, int(port)) if port else (hostname, 80 if scheme == "http" else 443)
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": scheme,
            "path": "/ui",
            "raw_path": b"/ui",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", host.encode())],
            "client": ("127.0.0.1", 1234),
            "server": server,
        }
    )


def test_local_role_workspaces_use_separate_hosts_and_same_port():
    request = _request()

    assert workspace_url(request, "customer") == "http://customer.localhost:8000/ui"
    assert workspace_url(request, "driver") == "http://driver.localhost:8000/ui"
    assert "Open delivery agent workspace in a new tab" in workspace_links(request, ["driver"])


def test_workspace_links_are_configurable_for_deployment(monkeypatch):
    monkeypatch.setenv("CUSTOMER_WORKSPACE_URL", "https://shop.example.test/ignored?x=1")

    assert workspace_url(_request("farmfresh.example.test"), "customer") == "https://shop.example.test/ui"
    assert workspace_url(_request("farmfresh.example.test"), "driver") is None


def test_page_renders_role_switch_link_outside_the_header():
    response = page(
        "Dashboard",
        "<h1>Customer</h1>",
        {
            "full_name": "Customer",
            "role": "customer",
            "csrf": "csrf-token",
            "workspace_session_links": workspace_links(_request(), ["driver"]),
        },
    )

    assert 'href="http://driver.localhost:8000/ui"' in response.body.decode()
    assert 'target="_blank" rel="noopener noreferrer"' in response.body.decode()
    assert 'href="/ui#shop"' in response.body.decode()


def test_non_customer_header_only_links_to_dashboard():
    response = page(
        "Dashboard",
        "<h1>Operations</h1>",
        {
            "full_name": "Operations",
            "role": "operations",
            "csrf": "csrf-token",
            "workspace_session_links": "",
        },
    )
    header = response.body.decode().split("</header>", 1)[0]

    assert 'href="/ui/dashboard"' in header
    assert "Dashboard</a>" in header
    assert 'href="/ui#categories"' not in header
    assert 'href="/ui#shop"' not in header
    assert 'id="cart-link"' not in header
````

## File: .gitignore
````
/ven
.env

# Python
__pycache__/
*.py[cod]
*$py.class
*.so
.Python
venv/
.venv/
env/
ENV/
pip-wheel-metadata/
dist/
build/
*.egg-info/

# Virtual environments
.python-version

# Jupyter Notebook
.ipynb_checkpoints/

# IDEs and editors
.vscode/
.idea/
*.swp
*.swo
*~

# Operating system
.DS_Store
Thumbs.db
Desktop.ini

# Logs
*.log
logs/

# Testing and coverage
.pytest_cache/
.coverage
.coverage.*
htmlcov/
.tox/
.nox/

# Type checking and linting
.mypy_cache/
.pyright/
.ruff_cache/
````

## File: app/allocation.py
````python
from __future__ import annotations

from typing import Any
from uuid import UUID

from ortools.sat.python import cp_model

from app.schemas import DriverAllocationRequest


def solve_fair_allocation(
    request: DriverAllocationRequest,
    pay_quotes: dict[UUID, dict[str, Any]],
    prior_accepted_tasks_7d: dict[UUID, int] | None = None,
) -> dict[str, Any]:
    """Maximize covered tasks, then fit/response/cost while regularizing recent load."""
    task_by_id = {task.task_id: task for task in request.tasks}
    recent_load = prior_accepted_tasks_7d or {}
    eligible_edges: list[tuple[Any, dict[str, Any], int]] = []

    for candidate in request.candidates:
        if not candidate.available:
            continue
        quote = pay_quotes[candidate.pay_quote_id]
        if quote["task_id"] != candidate.task_id:
            raise ValueError("Pay quote task does not match allocation candidate task")
        if not quote["target_met"] and not task_by_id[candidate.task_id].allow_target_miss:
            continue
        compensation = int(quote["offered_compensation_cents"])
        if compensation > task_by_id[candidate.task_id].compensation_budget_cents:
            continue
        predicted_art = int(round(float(quote["predicted_acceptance_minutes"])))
        score = (
            candidate.fit_score * request.weights.fit
            - compensation * request.weights.compensation
            - predicted_art * request.weights.response_time
        )
        eligible_edges.append((candidate, quote, score))

    if not eligible_edges:
        return {
            "status": "optimal",
            "solver": "OR-Tools CP-SAT",
            "assigned_count": 0,
            "unassigned_task_ids": [str(task.task_id) for task in request.tasks],
            "assignments": [],
            "driver_loads": [
                {
                    "driver_id": str(driver.driver_id),
                    "prior_accepted_tasks_7d": recent_load.get(driver.driver_id, 0),
                    "assigned_this_round": 0,
                }
                for driver in request.drivers
            ],
            "objective_note": "No available candidate fits the task budgets.",
        }

    model = cp_model.CpModel()
    edge_variables: dict[tuple[UUID, UUID], cp_model.IntVar] = {}
    edge_data: dict[tuple[UUID, UUID], tuple[Any, dict[str, Any], int]] = {}
    for candidate, quote, score in eligible_edges:
        key = (candidate.task_id, candidate.driver_id)
        edge_variables[key] = model.NewBoolVar(f"assign_{candidate.task_id}_{candidate.driver_id}")
        edge_data[key] = (candidate, quote, score)

    for task in request.tasks:
        task_edges = [
            variable
            for (task_id, _), variable in edge_variables.items()
            if task_id == task.task_id
        ]
        if task_edges:
            model.Add(sum(task_edges) <= 1)

    slot_variables: dict[UUID, list[cp_model.IntVar]] = {}
    fairness_penalty_terms: list[Any] = []
    for driver in request.drivers:
        driver_edges = [
            variable
            for (_, driver_id), variable in edge_variables.items()
            if driver_id == driver.driver_id
        ]
        capacity = min(driver.max_tasks_this_round, len(driver_edges))
        slots = [model.NewBoolVar(f"load_{driver.driver_id}_{slot}") for slot in range(capacity)]
        slot_variables[driver.driver_id] = slots
        if slots:
            model.Add(sum(driver_edges) == sum(slots))
            for slot in range(1, len(slots)):
                model.Add(slots[slot] <= slots[slot - 1])
            prior = recent_load.get(driver.driver_id, 0)
            for slot, variable in enumerate(slots, start=1):
                marginal_square_load = 2 * prior + 2 * slot - 1
                fairness_penalty_terms.append(
                    marginal_square_load * request.weights.fairness * variable
                )

    maximum_edge_abs_score = max(abs(score) for _, _, score in eligible_edges)
    maximum_fairness_penalty = sum(
        request.weights.fairness
        * sum(
            2 * recent_load.get(driver_id, 0) + 2 * slot - 1
            for slot in range(1, len(slots) + 1)
        )
        for driver_id, slots in slot_variables.items()
    )
    coverage_reward = (
        2 * len(request.tasks) * maximum_edge_abs_score
        + maximum_fairness_penalty
        + 1
    )

    assignment_terms = [
        (coverage_reward + score) * edge_variables[key]
        for key, (_, _, score) in edge_data.items()
    ]
    model.Maximize(sum(assignment_terms) - sum(fairness_penalty_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = request.solver_time_limit_seconds
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 17
    status_code = solver.Solve(model)
    if status_code not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {
            "status": "failed",
            "solver": "OR-Tools CP-SAT",
            "assigned_count": 0,
            "unassigned_task_ids": [str(task.task_id) for task in request.tasks],
            "assignments": [],
            "driver_loads": [],
            "objective_note": "Solver stopped before finding a feasible allocation.",
        }

    assignments: list[dict[str, Any]] = []
    assigned_task_ids: set[UUID] = set()
    assigned_by_driver: dict[UUID, int] = {driver.driver_id: 0 for driver in request.drivers}
    for key, variable in edge_variables.items():
        if solver.Value(variable) != 1:
            continue
        candidate, quote, score = edge_data[key]
        assigned_task_ids.add(candidate.task_id)
        assigned_by_driver[candidate.driver_id] += 1
        assignments.append(
            {
                "task_id": str(candidate.task_id),
                "driver_id": str(candidate.driver_id),
                "pay_quote_id": str(candidate.pay_quote_id),
                "compensation_cents": int(quote["offered_compensation_cents"]),
                "predicted_acceptance_minutes": round(float(quote["predicted_acceptance_minutes"]), 2),
                "pay_target_met": bool(quote["target_met"]),
                "fit_score": candidate.fit_score,
                "edge_score": score,
            }
        )

    loads = [
        {
            "driver_id": str(driver.driver_id),
            "prior_accepted_tasks_7d": recent_load.get(driver.driver_id, 0),
            "assigned_this_round": assigned_by_driver[driver.driver_id],
            "combined_load": recent_load.get(driver.driver_id, 0) + assigned_by_driver[driver.driver_id],
        }
        for driver in request.drivers
    ]
    combined_loads = [load["combined_load"] for load in loads]
    return {
        "status": "optimal" if status_code == cp_model.OPTIMAL else "feasible_time_limited",
        "solver": "OR-Tools CP-SAT",
        "assigned_count": len(assignments),
        "unassigned_task_ids": [
            str(task.task_id) for task in request.tasks if task.task_id not in assigned_task_ids
        ],
        "assignments": assignments,
        "driver_loads": loads,
        "load_range_after_allocation": max(combined_loads) - min(combined_loads),
        "objective_note": (
            "Task coverage is lexicographically prioritized; among maximum-coverage solutions, "
            "the model trades fit, predicted response time, compensation cost, and recent workload balance."
        ),
        "best_objective_value": solver.ObjectiveValue(),
    }
````

## File: app/cache.py
````python
"""Optional shared Redis cache. Cache outages never block source-of-truth reads."""
from __future__ import annotations

import json
import logging
import os
from typing import Any

try:
    from redis.asyncio import Redis
    from redis.exceptions import RedisError
except ImportError:  # Keep Redis optional for existing local installations.
    Redis = None

    class RedisError(Exception):
        pass

log = logging.getLogger("fresh_produce_cache")


async def open_cache() -> Redis | None:
    url = os.getenv("REDIS_URL", "").strip()
    if not url:
        return None
    if Redis is None:
        log.warning("REDIS_URL is set but redis-py is not installed; shared cache disabled")
        return None
    client = Redis.from_url(
        url,
        decode_responses=True,
        max_connections=int(os.getenv("REDIS_POOL_MAX", "20")),
        socket_connect_timeout=1,
        socket_timeout=1,
        health_check_interval=30,
    )
    try:
        await client.ping()
        return client
    except RedisError as exc:
        log.warning("Shared cache unavailable (%s); continuing with PostgreSQL", type(exc).__name__)
        await client.aclose()
        return None


async def get_json(cache: Redis | None, key: str) -> Any | None:
    if cache is None:
        return None
    try:
        value = await cache.get(key)
        return json.loads(value) if value else None
    except (RedisError, ValueError, TypeError) as exc:
        log.warning("Shared cache read failed (%s)", type(exc).__name__)
        return None


async def set_json(cache: Redis | None, key: str, value: Any, ttl_seconds: int) -> None:
    if cache is None:
        return
    try:
        await cache.set(key, json.dumps(value, separators=(",", ":"), default=str), ex=ttl_seconds)
    except (RedisError, TypeError, ValueError) as exc:
        log.warning("Shared cache write failed (%s)", type(exc).__name__)


async def delete_keys(cache: Redis | None, *keys: str) -> None:
    if cache is None or not keys:
        return
    try:
        await cache.delete(*keys)
    except RedisError as exc:
        log.warning("Shared cache invalidation failed (%s)", type(exc).__name__)
````

## File: app/db.py
````python
from __future__ import annotations

import os
from collections.abc import AsyncIterator

import asyncpg
from fastapi import Request


async def open_pool() -> asyncpg.Pool:
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL must point to a PostgreSQL/PostGIS database")
    return await asyncpg.create_pool(
        dsn=database_url,
        min_size=1,
        max_size=int(os.environ.get("DB_POOL_MAX", "10")),
        command_timeout=8,
    )


async def get_connection(request: Request) -> AsyncIterator[asyncpg.Connection]:
    pool: asyncpg.Pool = request.app.state.db_pool
    async with pool.acquire() as connection:
        yield connection
````

## File: app/notifications.py
````python
"""Email and SMS delivery for durable order notification jobs."""
from __future__ import annotations

import asyncio
import base64
import os
import smtplib
import urllib.parse
import urllib.request
import urllib.error
from email.message import EmailMessage


class NotificationProviderError(RuntimeError):
    pass


def configured_channels() -> list[str]:
    channels=[]
    if os.getenv("SMTP_HOST") and os.getenv("SMTP_FROM"):
        channels.append("email")
    if os.getenv("TWILIO_ACCOUNT_SID") and os.getenv("TWILIO_AUTH_TOKEN") and os.getenv("TWILIO_FROM"):
        channels.append("sms")
    return channels


def _copy(event_type: str, order_id: str) -> tuple[str, str]:
    short=order_id[-8:]
    label=event_type.removeprefix("order.").replace("_"," ").title()
    if event_type.startswith("vendor."):
        subject=f"FarmFresh supply request {short}: {label}"
        body=f"FarmFresh supply request {short} update: {label}. Sign in to view the request."
    elif event_type.startswith("driver."):
        subject=f"FarmFresh delivery job {short}: {label}"
        body=f"FarmFresh delivery job {short} update: {label}. Sign in to view the job."
    else:
        subject=f"FarmFresh order {short}: {label}"
        body=f"Your FarmFresh order {short} update: {label}. Sign in to view order details."
    return subject,body


def _send_email(recipient: str, subject: str, body: str) -> None:
    message=EmailMessage()
    message["Subject"]=subject
    message["From"]=os.environ["SMTP_FROM"]
    message["To"]=recipient
    message.set_content(body)
    with smtplib.SMTP(os.environ["SMTP_HOST"],int(os.getenv("SMTP_PORT","587")),timeout=10) as client:
        client.starttls()
        if os.getenv("SMTP_USERNAME"):
            client.login(os.environ["SMTP_USERNAME"],os.environ["SMTP_PASSWORD"])
        client.send_message(message)


def _send_sms(recipient: str, body: str) -> None:
    account=os.environ["TWILIO_ACCOUNT_SID"]
    data=urllib.parse.urlencode({"To":recipient,"From":os.environ["TWILIO_FROM"],"Body":body}).encode()
    req=urllib.request.Request(f"https://api.twilio.com/2010-04-01/Accounts/{account}/Messages.json",data=data)
    token=base64.b64encode(f"{account}:{os.environ['TWILIO_AUTH_TOKEN']}".encode()).decode()
    req.add_header("Authorization",f"Basic {token}")
    with urllib.request.urlopen(req,timeout=10) as response:
        if response.status>=300:
            raise NotificationProviderError("SMS provider rejected notification")


async def deliver_order_notification(channel: str, recipient: str, event_type: str, order_id: str) -> None:
    subject,body=_copy(event_type,order_id)
    try:
        if channel=="email":
            await asyncio.to_thread(_send_email,recipient,subject,body)
        elif channel=="sms":
            await asyncio.to_thread(_send_sms,recipient,body)
        else:
            raise NotificationProviderError("Unsupported notification channel")
    except smtplib.SMTPAuthenticationError as exc:
        raise NotificationProviderError("SMTP authentication failed; check SMTP_USERNAME and SMTP_PASSWORD") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise NotificationProviderError("SMTP rejected the recipient address") from exc
    except smtplib.SMTPException as exc:
        raise NotificationProviderError(f"SMTP delivery failed ({type(exc).__name__})") from exc
    except urllib.error.HTTPError as exc:
        raise NotificationProviderError(f"Twilio rejected the request (HTTP {exc.code})") from exc
    except urllib.error.URLError as exc:
        reason = type(exc.reason).__name__ if exc.reason else "connection error"
        raise NotificationProviderError(f"Could not connect to notification provider ({reason})") from exc
    except (KeyError, ValueError) as exc:
        raise NotificationProviderError(f"Notification provider configuration is incomplete or invalid ({type(exc).__name__})") from exc
    except Exception as exc:
        raise NotificationProviderError(f"Notification provider failed ({type(exc).__name__})") from exc
````

## File: app/optimizer.py
````python
from __future__ import annotations

from typing import Any
from uuid import UUID

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from app.schemas import RoutingProblem, RoutingStopInput, RoutingStopType


def solve_routing_problem(
    problem: RoutingProblem,
    time_limit_seconds: int,
) -> dict[str, Any]:
    """Solve a pickup-and-delivery CVRPTW problem using supplied road matrices."""
    location_count = len(problem.locations)
    vehicle_count = len(problem.vehicles)
    manager = pywrapcp.RoutingIndexManager(
        location_count,
        vehicle_count,
        [vehicle.start_location_index for vehicle in problem.vehicles],
        [vehicle.end_location_index for vehicle in problem.vehicles],
    )
    routing = pywrapcp.RoutingModel(manager)
    stop_by_node = {stop.location_index: stop for stop in problem.stops}
    demand_grams = [0] * location_count
    for stop in problem.stops:
        quantity = int(stop.quantity_kg * 1000)
        demand_grams[stop.location_index] = quantity if stop.stop_type == RoutingStopType.PICKUP else -quantity

    def time_callback(from_index: int, to_index: int) -> int:
        from_node = manager.IndexToNode(from_index)
        to_node = manager.IndexToNode(to_index)
        service_minutes = stop_by_node.get(from_node)
        service = service_minutes.service_minutes if service_minutes else 0
        return problem.travel_time_matrix_minutes[from_node][to_node] + service

    time_callback_index = routing.RegisterTransitCallback(time_callback)
    routing.AddDimension(
        time_callback_index,
        2880,
        2880,
        False,
        "Time",
    )
    time_dimension = routing.GetDimensionOrDie("Time")

    for vehicle_index, vehicle in enumerate(problem.vehicles):
        start_index = routing.Start(vehicle_index)
        end_index = routing.End(vehicle_index)
        time_dimension.CumulVar(start_index).SetRange(
            vehicle.shift_start_minute,
            vehicle.shift_start_minute,
        )
        time_dimension.CumulVar(end_index).SetRange(
            vehicle.shift_start_minute,
            vehicle.shift_end_minute,
        )
        time_dimension.SetSlackCostCoefficientForVehicle(
            vehicle.cost_per_minute_cents,
            vehicle_index,
        )

        def cost_callback(from_index: int, to_index: int, vehicle_index: int = vehicle_index) -> int:
            from_node = manager.IndexToNode(from_index)
            to_node = manager.IndexToNode(to_index)
            vehicle_cost = problem.vehicles[vehicle_index]
            distance_cost = (
                problem.distance_matrix_metres[from_node][to_node]
                * vehicle_cost.cost_per_km_cents
                // 1000
            )
            stop = stop_by_node.get(from_node)
            service_minutes = stop.service_minutes if stop else 0
            paid_minutes = problem.travel_time_matrix_minutes[from_node][to_node] + service_minutes
            return distance_cost + paid_minutes * vehicle_cost.cost_per_minute_cents

        cost_callback_index = routing.RegisterTransitCallback(cost_callback)
        routing.SetArcCostEvaluatorOfVehicle(cost_callback_index, vehicle_index)
        routing.SetFixedCostOfVehicle(vehicle.fixed_cost_cents, vehicle_index)

    def demand_callback(from_index: int) -> int:
        node = manager.IndexToNode(from_index)
        return demand_grams[node]

    demand_callback_index = routing.RegisterUnaryTransitCallback(demand_callback)
    capacities = [int(vehicle.capacity_kg * 1000) for vehicle in problem.vehicles]
    routing.AddDimensionWithVehicleCapacity(
        demand_callback_index,
        0,
        capacities,
        True,
        "Capacity",
    )

    for stop in problem.stops:
        index = manager.NodeToIndex(stop.location_index)
        time_dimension.CumulVar(index).SetRange(
            stop.window_start_minute,
            stop.window_end_minute,
        )

    stop_pairs: dict[UUID, dict[RoutingStopType, RoutingStopInput]] = {}
    for stop in problem.stops:
        stop_pairs.setdefault(stop.pair_id, {})[stop.stop_type] = stop
    for pair in stop_pairs.values():
        pickup = pair[RoutingStopType.PICKUP]
        delivery = pair[RoutingStopType.DELIVERY]
        pickup_index = manager.NodeToIndex(pickup.location_index)
        delivery_index = manager.NodeToIndex(delivery.location_index)
        routing.AddPickupAndDelivery(pickup_index, delivery_index)
        solver = routing.solver()
        solver.Add(routing.VehicleVar(pickup_index) == routing.VehicleVar(delivery_index))
        solver.Add(
            time_dimension.CumulVar(pickup_index)
            <= time_dimension.CumulVar(delivery_index)
        )
        if delivery.max_transit_minutes is not None:
            solver.Add(
                time_dimension.CumulVar(delivery_index)
                - time_dimension.CumulVar(pickup_index)
                <= delivery.max_transit_minutes
            )

    search_parameters = pywrapcp.DefaultRoutingSearchParameters()
    search_parameters.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    search_parameters.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    search_parameters.time_limit.FromSeconds(time_limit_seconds)
    search_parameters.log_search = False
    assignment = routing.SolveWithParameters(search_parameters)
    if assignment is None:
        return {
            "status": "infeasible",
            "message": "No feasible route satisfies capacity, pairing, shift, time-window, and freshness constraints.",
            "routes": [],
            "objective_cost_cents": None,
        }

    routes: list[dict[str, Any]] = []
    total_distance_metres = 0
    total_drive_minutes = 0
    total_service_minutes = 0
    total_fixed_cost_cents = 0

    for vehicle_index, vehicle in enumerate(problem.vehicles):
        index = routing.Start(vehicle_index)
        sequence = 0
        route_stops: list[dict[str, Any]] = []
        route_distance = 0
        route_drive_minutes = 0
        route_service_minutes = 0
        while not routing.IsEnd(index):
            from_node = manager.IndexToNode(index)
            next_index = assignment.Value(routing.NextVar(index))
            to_node = manager.IndexToNode(next_index)
            route_distance += problem.distance_matrix_metres[from_node][to_node]
            route_drive_minutes += problem.travel_time_matrix_minutes[from_node][to_node]
            stop = stop_by_node.get(from_node)
            if stop is not None:
                arrival = assignment.Value(time_dimension.CumulVar(index))
                route_stops.append(
                    {
                        "stop_id": str(stop.stop_id),
                        "order_id": str(stop.order_id) if stop.order_id else None,
                        "stop_type": stop.stop_type.value,
                        "sequence_number": sequence,
                        "location_index": stop.location_index,
                        "arrival_minute": arrival,
                        "service_minutes": stop.service_minutes,
                    }
                )
                sequence += 1
                route_service_minutes += stop.service_minutes
            index = next_index
        used_vehicle = bool(route_stops)
        route_elapsed_minutes = (
            assignment.Value(time_dimension.CumulVar(routing.End(vehicle_index)))
            - vehicle.shift_start_minute
        )
        route_waiting_minutes = max(
            0,
            route_elapsed_minutes - route_drive_minutes - route_service_minutes,
        )
        fixed_cost = vehicle.fixed_cost_cents if used_vehicle else 0
        route_total_cost = fixed_cost
        route_total_cost += route_distance * vehicle.cost_per_km_cents // 1000
        route_total_cost += (
            route_drive_minutes + route_service_minutes + route_waiting_minutes
        ) * vehicle.cost_per_minute_cents
        if used_vehicle:
            total_fixed_cost_cents += fixed_cost
        routes.append(
            {
                "vehicle_id": str(vehicle.vehicle_id),
                "stops": route_stops,
                "distance_metres": route_distance,
                "drive_minutes": route_drive_minutes,
                "service_minutes": route_service_minutes,
                "waiting_minutes": route_waiting_minutes,
                "estimated_cost_cents": route_total_cost,
                "shift_start_minute": vehicle.shift_start_minute,
                "shift_end_minute": assignment.Value(time_dimension.CumulVar(routing.End(vehicle_index))),
            }
        )
        total_distance_metres += route_distance
        total_drive_minutes += route_drive_minutes
        total_service_minutes += route_service_minutes

    return {
        "status": "succeeded",
        "solver": "OR-Tools RoutingModel / guided local search",
        "planning_start_at": problem.planning_start_at.isoformat(),
        "travel_matrix_provider": problem.travel_matrix_provider,
        "travel_matrix_generated_at": problem.travel_matrix_generated_at.isoformat(),
        "objective_cost_cents": assignment.ObjectiveValue(),
        "cost_breakdown_cents": {
            "fixed_vehicle_cost": total_fixed_cost_cents,
            "distance_and_driver_time": assignment.ObjectiveValue() - total_fixed_cost_cents,
        },
        "total_distance_metres": total_distance_metres,
        "total_drive_minutes": total_drive_minutes,
        "total_service_minutes": total_service_minutes,
        "routes": routes,
    }
````

## File: app/payments.py
````python
"""Razorpay server-side order creation and signature verification helpers."""
from __future__ import annotations

import hashlib
import hmac
import os
from typing import Any

import httpx


class PaymentProviderError(RuntimeError):
    pass


def razorpay_configured() -> bool:
    return bool(
        os.getenv("RAZORPAY_KEY_ID", "").strip()
        and os.getenv("RAZORPAY_KEY_SECRET", "").strip()
        and os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
    )


def razorpay_key_id() -> str:
    return os.getenv("RAZORPAY_KEY_ID", "").strip()


async def create_razorpay_order(amount_paise: int, receipt: str) -> dict[str, Any]:
    if not razorpay_configured():
        raise PaymentProviderError("Online payments are not configured")
    try:
        async with httpx.AsyncClient(timeout=12, auth=(razorpay_key_id(), os.environ["RAZORPAY_KEY_SECRET"])) as client:
            response = await client.post(
                "https://api.razorpay.com/v1/orders",
                json={"amount": amount_paise, "currency": os.getenv("PAYMENT_CURRENCY", "INR"), "receipt": receipt[:40]},
            )
            response.raise_for_status()
            result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise PaymentProviderError("Could not create an online payment order") from exc
    if not result.get("id") or int(result.get("amount", -1)) != amount_paise:
        raise PaymentProviderError("Payment provider returned an invalid order")
    return result


async def fetch_razorpay_payment(payment_id: str) -> dict[str, Any]:
    if not razorpay_configured():
        raise PaymentProviderError("Online payments are not configured")
    try:
        async with httpx.AsyncClient(timeout=12, auth=(razorpay_key_id(), os.environ["RAZORPAY_KEY_SECRET"])) as client:
            response = await client.get(f"https://api.razorpay.com/v1/payments/{payment_id}")
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise PaymentProviderError("Could not verify payment with the provider") from exc


def verify_checkout_signature(provider_order_id: str, payment_id: str, signature: str) -> bool:
    secret = os.getenv("RAZORPAY_KEY_SECRET", "").encode()
    digest = hmac.new(secret, f"{provider_order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    return bool(secret and hmac.compare_digest(digest, signature))


def verify_webhook_signature(raw_body: bytes, signature: str) -> bool:
    secret = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").encode()
    digest = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    return bool(secret and hmac.compare_digest(digest, signature))
````

## File: app/pricing.py
````python
from __future__ import annotations

import math
from typing import Any

from app.schemas import PayQuoteRequest


def predict_acceptance_minutes(
    request: PayQuoteRequest,
    compensation_cents: int,
) -> float:
    """Predict acceptance response time using locally calibrated log-ART coefficients."""
    calibration = request.calibration
    pay_dollars = compensation_cents / 100.0
    pay_squared = pay_dollars * pay_dollars
    density = request.density_index
    unattended = request.unattended_share
    evening = 1.0 if request.is_evening else 0.0

    log_response_minutes = (
        calibration.intercept
        + calibration.pay_linear * pay_dollars
        + calibration.pay_quadratic * pay_squared
        + calibration.density_effect * density
        + calibration.unattended_effect * unattended
        + calibration.evening_effect * evening
        + calibration.pay_density * pay_dollars * density
        + calibration.pay_squared_density * pay_squared * density
        + calibration.pay_unattended * pay_dollars * unattended
        + calibration.pay_squared_unattended * pay_squared * unattended
        + calibration.pay_evening * pay_dollars * evening
        + calibration.pay_squared_evening * pay_squared * evening
    )
    return math.exp(min(20.0, max(-20.0, log_response_minutes)))


def calculate_pay_quote(request: PayQuoteRequest) -> dict[str, Any]:
    candidates = list(
        range(
            request.min_compensation_cents,
            request.max_compensation_cents + 1,
            request.step_cents,
        )
    )
    if candidates[-1] != request.max_compensation_cents:
        candidates.append(request.max_compensation_cents)

    chosen_cents = request.max_compensation_cents
    target_met = False
    predicted_minutes = predict_acceptance_minutes(request, chosen_cents)
    for compensation_cents in candidates:
        prediction = predict_acceptance_minutes(request, compensation_cents)
        if prediction <= request.target_acceptance_minutes:
            chosen_cents = compensation_cents
            predicted_minutes = prediction
            target_met = True
            break

    return {
        "task_id": str(request.task_id),
        "model_version": request.calibration.model_version,
        "training_region": request.calibration.training_region,
        "trained_at": request.calibration.trained_at.isoformat(),
        "offered_compensation_cents": chosen_cents,
        "offered_compensation_currency": round(chosen_cents / 100.0, 2),
        "predicted_acceptance_minutes": round(predicted_minutes, 2),
        "target_acceptance_minutes": request.target_acceptance_minutes,
        "target_met": target_met,
        "search": "lowest tested pay meeting target; otherwise configured maximum",
        "warning": "Prediction is only as transferable as the locally calibrated model.",
    }
````

## File: migrations/001_route_solver.sql
````sql
ALTER TABLE route_stops ADD COLUMN IF NOT EXISTS vehicle_id uuid;
ALTER TABLE route_stops ADD COLUMN IF NOT EXISTS task_id uuid;
ALTER TABLE route_stops ADD COLUMN IF NOT EXISTS arrival_minute integer;

UPDATE route_stops SET vehicle_id = gen_random_uuid() WHERE vehicle_id IS NULL;
UPDATE route_stops SET task_id = gen_random_uuid() WHERE task_id IS NULL;
UPDATE route_stops SET arrival_minute = 0 WHERE arrival_minute IS NULL;

ALTER TABLE route_stops ALTER COLUMN vehicle_id SET NOT NULL;
ALTER TABLE route_stops ALTER COLUMN task_id SET NOT NULL;
ALTER TABLE route_stops ALTER COLUMN arrival_minute SET NOT NULL;
ALTER TABLE route_stops DROP CONSTRAINT IF EXISTS route_stops_planning_job_id_sequence_number_key;
ALTER TABLE route_stops ADD CONSTRAINT route_stops_job_vehicle_sequence_key
    UNIQUE (planning_job_id, vehicle_id, sequence_number);
ALTER TABLE route_stops ADD CONSTRAINT route_stops_job_task_key
    UNIQUE (planning_job_id, task_id);
ALTER TABLE route_stops ADD CONSTRAINT route_stops_arrival_minute_check
    CHECK (arrival_minute >= 0);
````

## File: migrations/002_fair_pricing_allocation.sql
````sql
CREATE TABLE IF NOT EXISTS pay_quotes (
    id uuid PRIMARY KEY,
    task_id uuid NOT NULL,
    idempotency_key text NOT NULL UNIQUE,
    request_hash text NOT NULL,
    model_version text NOT NULL,
    calibration jsonb NOT NULL,
    context jsonb NOT NULL,
    offered_compensation_cents integer NOT NULL CHECK (offered_compensation_cents >= 0),
    predicted_acceptance_minutes double precision NOT NULL CHECK (predicted_acceptance_minutes > 0),
    target_acceptance_minutes double precision NOT NULL CHECK (target_acceptance_minutes > 0),
    target_met boolean NOT NULL,
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS pay_quotes_task_created_idx ON pay_quotes (task_id, created_at DESC);

CREATE TABLE IF NOT EXISTS allocation_runs (
    id uuid PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE,
    request_hash text NOT NULL,
    status text NOT NULL CHECK (status IN ('optimal', 'feasible_time_limited', 'failed')),
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS driver_task_assignments (
    id uuid PRIMARY KEY,
    allocation_run_id uuid NOT NULL REFERENCES allocation_runs(id),
    task_id uuid NOT NULL,
    driver_id uuid NOT NULL,
    pay_quote_id uuid NOT NULL REFERENCES pay_quotes(id),
    compensation_cents integer NOT NULL CHECK (compensation_cents >= 0),
    predicted_acceptance_minutes double precision NOT NULL CHECK (predicted_acceptance_minutes > 0),
    fit_score integer NOT NULL CHECK (fit_score BETWEEN 0 AND 100),
    status text NOT NULL DEFAULT 'offered' CHECK (status IN ('offered', 'accepted', 'declined', 'expired')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (allocation_run_id, task_id)
);
CREATE INDEX IF NOT EXISTS driver_task_assignments_driver_idx
    ON driver_task_assignments (driver_id, created_at DESC);
````

## File: migrations/003_platform_operations.sql
````sql
CREATE TABLE IF NOT EXISTS order_status_events (
    id bigserial PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    old_status text NOT NULL,
    new_status text NOT NULL,
    note text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS order_status_events_order_idx ON order_status_events(order_id, created_at DESC);

CREATE TABLE IF NOT EXISTS quality_checks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    offer_id uuid NOT NULL REFERENCES produce_offers(id) ON DELETE CASCADE,
    grade text NOT NULL,
    passed boolean NOT NULL,
    inspector text NOT NULL,
    notes text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS quality_checks_offer_idx ON quality_checks(offer_id, created_at DESC);

CREATE TABLE IF NOT EXISTS farm_photos (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    farm_id uuid NOT NULL REFERENCES farms(id) ON DELETE CASCADE,
    content_type text NOT NULL CHECK(content_type IN ('image/jpeg','image/png','image/webp')),
    caption varchar(240) NOT NULL DEFAULT '',
    data bytea NOT NULL CHECK(octet_length(data) BETWEEN 1 AND 8388608),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS farm_photos_farm_idx ON farm_photos(farm_id, created_at DESC);
CREATE INDEX IF NOT EXISTS orders_status_created_idx ON orders(status, created_at DESC);
CREATE INDEX IF NOT EXISTS vendor_commitments_delivery_status_idx ON vendor_commitments(delivery_date, status);
````

## File: migrations/004_frontend_accounts.sql
````sql
CREATE TABLE IF NOT EXISTS platform_users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    full_name text NOT NULL,
    email text NOT NULL UNIQUE,
    phone text NOT NULL UNIQUE,
    role text NOT NULL CHECK (role IN ('customer','farmer','vendor','driver','operations')),
    farm_id uuid REFERENCES farms(id) ON DELETE SET NULL,
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS login_challenges (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES platform_users(id) ON DELETE CASCADE,
    code_hash text NOT NULL,
    expires_at timestamptz NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    consumed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS login_challenges_user_created_idx ON login_challenges(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS platform_users_role_idx ON platform_users(role, is_active);
ALTER TABLE platform_users DROP CONSTRAINT IF EXISTS platform_users_role_check;
ALTER TABLE platform_users ADD CONSTRAINT platform_users_role_check
    CHECK (role IN ('customer','farmer','vendor','driver','operations'));
````

## File: migrations/005_customer_address_and_flexible_delivery.sql
````sql
ALTER TABLE orders ALTER COLUMN delivery_point DROP NOT NULL;
ALTER TABLE orders ALTER COLUMN delivery_window DROP NOT NULL;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_address text NOT NULL DEFAULT '';
````

## File: migrations/006_automatic_fulfillment.sql
````sql
ALTER TABLE farms ADD COLUMN IF NOT EXISTS address text NOT NULL DEFAULT '';
ALTER TABLE produce_offers ADD COLUMN IF NOT EXISTS unit_price_paise integer NOT NULL DEFAULT 0 CHECK (unit_price_paise >= 0);
ALTER TABLE orders ADD COLUMN IF NOT EXISTS estimated_total_paise bigint;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS estimated_delivery_minutes integer;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS estimated_route_distance_m integer;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS planning_job_id uuid REFERENCES planning_jobs(id) ON DELETE SET NULL;
ALTER TABLE vendor_commitments ADD COLUMN IF NOT EXISTS order_id uuid REFERENCES orders(id) ON DELETE SET NULL;
ALTER TABLE vendor_commitments ADD COLUMN IF NOT EXISTS order_line_id bigint REFERENCES order_lines(id) ON DELETE SET NULL;
ALTER TABLE vendor_commitments ADD COLUMN IF NOT EXISTS offer_id uuid REFERENCES produce_offers(id) ON DELETE SET NULL;
ALTER TABLE vendor_commitments DROP CONSTRAINT IF EXISTS vendor_commitments_status_check;
ALTER TABLE vendor_commitments ADD CONSTRAINT vendor_commitments_status_check CHECK (status IN ('requested','confirmed','shortfall','rejected','cancelled'));
CREATE INDEX IF NOT EXISTS vendor_commitments_order_idx ON vendor_commitments(order_id, status);
````

## File: migrations/007_vendor_role_constraint.sql
````sql
ALTER TABLE platform_users DROP CONSTRAINT IF EXISTS platform_users_role_check;
ALTER TABLE platform_users ADD CONSTRAINT platform_users_role_check
    CHECK (role IN ('customer','farmer','vendor','driver','operations'));
````

## File: migrations/008_customer_checkout_fees_and_cod.sql
````sql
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
````

## File: migrations/009_payments_tracking_notifications.sql
````sql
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
````

## File: tests/test_contract.py
````python
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.main import app
from app.schemas import (
    DriverAssignmentResponse,
    DriverAllocationRequest,
    DriverAssignmentResponse,
    DriverEventCreate,
    OrderCreate,
    ParcelSearch,
    PayQuoteRequest,
    VendorCommitmentResponse,
)


def valid_order() -> dict[str, object]:
    start = datetime.now(timezone.utc)
    return {
        "customer_id": str(uuid4()),
        "delivery_latitude": 49.2,
        "delivery_longitude": 16.6,
        "delivery_window_start": start.isoformat(),
        "delivery_window_end": (start + timedelta(hours=2)).isoformat(),
        "lines": [
            {"product_id": str(uuid4()), "quantity": "2.5", "unit": "kg"}
        ],
    }


def test_order_accepts_valid_timezone_window() -> None:
    order = OrderCreate.model_validate(valid_order())
    assert order.lines[0].quantity == 2.5


def test_order_rejects_out_of_range_coordinates() -> None:
    payload = valid_order()
    payload["delivery_latitude"] = 91
    with pytest.raises(ValidationError):
        OrderCreate.model_validate(payload)


def test_order_rejects_naive_delivery_window() -> None:
    payload = valid_order()
    payload["delivery_window_start"] = "2026-11-09T12:00:00"
    with pytest.raises(ValidationError):
        OrderCreate.model_validate(payload)


def test_driver_event_requires_both_coordinates() -> None:
    with pytest.raises(ValidationError):
        DriverEventCreate.model_validate(
            {
                "event_type": "arrived",
                "occurred_at": datetime.now(timezone.utc).isoformat(),
                "latitude": 49.2,
            }
        )


def test_parcel_search_requires_polygon_geojson() -> None:
    with pytest.raises(ValidationError):
        ParcelSearch.model_validate({"geometry": {"type": "Point", "coordinates": [16.6, 49.2]}})


def test_vendor_confirmation_requires_ready_time() -> None:
    with pytest.raises(ValidationError):
        VendorCommitmentResponse.model_validate(
            {"status": "confirmed", "confirmed_quantity": "3.0"}
        )


def test_openapi_exposes_expected_api_routes() -> None:
    paths = app.openapi()["paths"]
    assert "/v1/products" in paths
    assert "/v1/farms/search" in paths
    assert "/v1/parcels/search" in paths
    assert "/v1/orders" in paths
    assert "/v1/operations/vendor-commitments" in paths
    assert "/v1/vendor/commitments/{commitment_id}/response" in paths
    assert "/v1/operations/planning-jobs" in paths
    assert "/v1/driver/stops/{stop_id}/events" in paths
    assert "/v1/operations/pay-quotes" in paths
    assert "/v1/operations/driver-allocations" in paths
    assert "/v1/operations/driver-allocations/{allocation_run_id}" in paths
    assert "/v1/driver/assignments/{assignment_id}/response" in paths
    assert "/v1/operations/pay-quotes" in paths
    assert "/v1/operations/driver-allocations" in paths
    assert "/v1/operations/driver-allocations/{allocation_run_id}" in paths
    assert "/v1/driver/assignments/{assignment_id}/response" in paths


def test_pay_quote_request_requires_explicit_calibration_provenance() -> None:
    with pytest.raises(ValidationError):
        PayQuoteRequest.model_validate(
            {
                "task_id": str(uuid4()),
                "min_compensation_cents": 800,
                "max_compensation_cents": 2500,
                "target_acceptance_minutes": 20,
                "density_index": 0.4,
                "unattended_share": 0.6,
                "is_evening": True,
                "calibration": {},
            }
        )


def test_allocation_rejects_candidate_for_unknown_task_or_driver() -> None:
    with pytest.raises(ValidationError):
        DriverAllocationRequest.model_validate(
            {
                "tasks": [{"task_id": str(uuid4()), "compensation_budget_cents": 2000}],
                "drivers": [{"driver_id": str(uuid4())}],
                "candidates": [
                    {
                        "task_id": str(uuid4()),
                        "driver_id": str(uuid4()),
                        "pay_quote_id": str(uuid4()),
                        "fit_score": 80,
                    }
                ],
            }
        )


def test_driver_assignment_response_allows_only_accept_or_decline() -> None:
    accepted = DriverAssignmentResponse.model_validate({"status": "accepted"})
    assert accepted.status.value == "accepted"
    with pytest.raises(ValidationError):
        DriverAssignmentResponse.model_validate({"status": "maybe"})


def test_driver_assignment_response_limits_status_to_accept_or_decline() -> None:
    response = DriverAssignmentResponse.model_validate({"status": "accepted"})
    assert response.status.value == "accepted"
    with pytest.raises(ValidationError):
        DriverAssignmentResponse.model_validate({"status": "maybe"})
````

## File: tests/test_fair_allocation.py
````python
from __future__ import annotations

from uuid import uuid4

from app.allocation import solve_fair_allocation
from app.schemas import (
    AllocationCandidateInput,
    AllocationDriverInput,
    AllocationTaskInput,
    AllocationWeights,
    DriverAllocationRequest,
)


def test_allocator_maximizes_coverage_then_balances_recent_load() -> None:
    task_ids = [uuid4(), uuid4()]
    driver_ids = [uuid4(), uuid4()]
    quote_ids = [uuid4(), uuid4()]
    request = DriverAllocationRequest(
        tasks=[
            AllocationTaskInput(task_id=task_ids[index], compensation_budget_cents=2000)
            for index in range(2)
        ],
        drivers=[
            AllocationDriverInput(driver_id=driver_ids[0], max_tasks_this_round=2),
            AllocationDriverInput(driver_id=driver_ids[1], max_tasks_this_round=2),
        ],
        candidates=[
            AllocationCandidateInput(
                task_id=task_ids[task_index],
                driver_id=driver_ids[driver_index],
                pay_quote_id=quote_ids[task_index],
                fit_score=80,
            )
            for task_index in range(2)
            for driver_index in range(2)
        ],
        weights=AllocationWeights(fit=0, compensation=0, response_time=0, fairness=1000),
        solver_time_limit_seconds=2,
    )
    quotes = {
        quote_ids[index]: {
            "task_id": task_ids[index],
            "offered_compensation_cents": 1200,
            "predicted_acceptance_minutes": 12.0,
            "target_met": True,
        }
        for index in range(2)
    }

    result = solve_fair_allocation(request, quotes, {driver_ids[0]: 8, driver_ids[1]: 0})

    assert result["status"] == "optimal"
    assert result["assigned_count"] == 2
    assert len(result["unassigned_task_ids"]) == 0
    assert sorted(load["assigned_this_round"] for load in result["driver_loads"]) == [0, 2]
    assert result["driver_loads"][1]["combined_load"] == 2


def test_allocator_never_exceeds_driver_capacity() -> None:
    task_ids = [uuid4(), uuid4()]
    driver_id = uuid4()
    quote_ids = [uuid4(), uuid4()]
    request = DriverAllocationRequest(
        tasks=[AllocationTaskInput(task_id=task_id, compensation_budget_cents=2000) for task_id in task_ids],
        drivers=[AllocationDriverInput(driver_id=driver_id, max_tasks_this_round=1)],
        candidates=[
            AllocationCandidateInput(task_id=task_id, driver_id=driver_id, pay_quote_id=quote_id, fit_score=100)
            for task_id, quote_id in zip(task_ids, quote_ids, strict=True)
        ],
        solver_time_limit_seconds=2,
    )
    quotes = {
        quote_id: {
            "task_id": task_id,
            "offered_compensation_cents": 1000,
            "predicted_acceptance_minutes": 10.0,
            "target_met": True,
        }
        for task_id, quote_id in zip(task_ids, quote_ids, strict=True)
    }

    result = solve_fair_allocation(request, quotes)

    assert result["assigned_count"] == 1
    assert len(result["unassigned_task_ids"]) == 1


def test_unmet_quote_target_is_not_allocated_without_opt_in() -> None:
    task_id = uuid4()
    driver_id = uuid4()
    quote_id = uuid4()
    request = DriverAllocationRequest(
        tasks=[AllocationTaskInput(task_id=task_id, compensation_budget_cents=2000)],
        drivers=[AllocationDriverInput(driver_id=driver_id)],
        candidates=[
            AllocationCandidateInput(
                task_id=task_id,
                driver_id=driver_id,
                pay_quote_id=quote_id,
                fit_score=100,
            )
        ],
    )
    quote = {
        quote_id: {
            "task_id": task_id,
            "offered_compensation_cents": 1500,
            "predicted_acceptance_minutes": 60.0,
            "target_met": False,
        }
    }

    result = solve_fair_allocation(request, quote)
    assert result["assigned_count"] == 0

    allowed_request = request.model_copy(
        update={"tasks": [request.tasks[0].model_copy(update={"allow_target_miss": True})]}
    )
    allowed_result = solve_fair_allocation(allowed_request, quote)
    assert allowed_result["assigned_count"] == 1
````

## File: tests/test_fair_pricing.py
````python
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.pricing import calculate_pay_quote
from app.schemas import AcceptanceResponseCalibration, PayQuoteRequest


def calibration() -> AcceptanceResponseCalibration:
    return AcceptanceResponseCalibration(
        model_version="local-demo-v1",
        training_region="demo-region",
        trained_at=datetime.now(timezone.utc),
        intercept=4.094344562,
        pay_linear=-0.08,
        pay_quadratic=0.001,
        density_effect=0,
        unattended_effect=0,
        evening_effect=0,
        pay_density=0,
        pay_squared_density=0,
        pay_unattended=0,
        pay_squared_unattended=0,
        pay_evening=0,
        pay_squared_evening=0,
    )


def test_pay_quote_uses_lowest_tested_pay_meeting_target() -> None:
    request = PayQuoteRequest(
        task_id=uuid4(),
        min_compensation_cents=500,
        max_compensation_cents=3000,
        step_cents=100,
        target_acceptance_minutes=20,
        density_index=0.5,
        unattended_share=0.5,
        is_evening=False,
        calibration=calibration(),
    )

    result = calculate_pay_quote(request)

    assert result["target_met"] is True
    assert result["offered_compensation_cents"] == 1800
    assert result["predicted_acceptance_minutes"] <= 20


def test_pay_quote_returns_budget_max_when_target_cannot_be_met() -> None:
    request = PayQuoteRequest(
        task_id=uuid4(),
        min_compensation_cents=0,
        max_compensation_cents=100,
        step_cents=25,
        target_acceptance_minutes=1,
        density_index=0,
        unattended_share=0,
        is_evening=True,
        calibration=calibration(),
    )

    result = calculate_pay_quote(request)

    assert result["target_met"] is False
    assert result["offered_compensation_cents"] == 100


def test_pay_quote_rejects_unreasonable_search_size() -> None:
    with pytest.raises(ValidationError):
        PayQuoteRequest(
            task_id=uuid4(),
            min_compensation_cents=0,
            max_compensation_cents=100_000,
            step_cents=1,
            target_acceptance_minutes=20,
            density_index=0,
            unattended_share=0,
            is_evening=False,
            calibration=calibration(),
        )
````

## File: tests/test_optimizer.py
````python
from __future__ import annotations

from datetime import date, datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.optimizer import solve_routing_problem
from app.schemas import PlanningJobCreate, RoutingProblem


def routing_problem() -> RoutingProblem:
    pair_id = uuid4()
    return RoutingProblem.model_validate(
        {
            "planning_start_at": datetime.now(timezone.utc).isoformat(),
            "travel_matrix_provider": "test-road-matrix",
            "travel_matrix_generated_at": datetime.now(timezone.utc).isoformat(),
            "locations": [
                {"latitude": 49.2, "longitude": 16.6},
                {"latitude": 49.21, "longitude": 16.61},
                {"latitude": 49.22, "longitude": 16.62},
                {"latitude": 49.2, "longitude": 16.6},
            ],
            "stops": [
                {
                    "stop_id": str(uuid4()),
                    "location_index": 1,
                    "stop_type": "pickup",
                    "pair_id": str(pair_id),
                    "quantity_kg": "4.0",
                    "service_minutes": 5,
                    "window_start_minute": 30,
                    "window_end_minute": 60,
                },
                {
                    "stop_id": str(uuid4()),
                    "location_index": 2,
                    "stop_type": "delivery",
                    "pair_id": str(pair_id),
                    "quantity_kg": "4.0",
                    "service_minutes": 5,
                    "window_start_minute": 0,
                    "window_end_minute": 120,
                    "max_transit_minutes": 30,
                },
            ],
            "vehicles": [
                {
                    "vehicle_id": str(uuid4()),
                    "start_location_index": 0,
                    "end_location_index": 3,
                    "capacity_kg": "10.0",
                    "shift_start_minute": 0,
                    "shift_end_minute": 120,
                    "fixed_cost_cents": 500,
                    "cost_per_km_cents": 100,
                    "cost_per_minute_cents": 20,
                }
            ],
            "travel_time_matrix_minutes": [
                [0, 5, 20, 25],
                [5, 0, 10, 20],
                [20, 10, 0, 5],
                [25, 20, 5, 0],
            ],
            "distance_matrix_metres": [
                [0, 1000, 4000, 5000],
                [1000, 0, 2000, 4000],
                [4000, 2000, 0, 1000],
                [5000, 4000, 1000, 0],
            ],
        }
    )


def test_solver_returns_capacity_and_freshness_feasible_route() -> None:
    problem = routing_problem()
    result = solve_routing_problem(problem, time_limit_seconds=1)

    assert result["status"] == "succeeded"
    assert result["total_distance_metres"] > 0
    route = next(route for route in result["routes"] if route["stops"])
    assert [stop["stop_type"] for stop in route["stops"]] == ["pickup", "delivery"]
    assert route["waiting_minutes"] > 0
    assert route["estimated_cost_cents"] > 500


def test_solver_schema_rejects_mismatched_matrices() -> None:
    payload = routing_problem().model_dump(mode="json")
    payload["distance_matrix_metres"] = [[0, 1], [1, 0]]
    with pytest.raises(ValidationError):
        RoutingProblem.model_validate(payload)


def test_solver_schema_requires_freshness_limit_on_delivery() -> None:
    payload = routing_problem().model_dump(mode="json")
    payload["stops"][1]["max_transit_minutes"] = None
    with pytest.raises(ValidationError):
        RoutingProblem.model_validate(payload)


def test_solver_reports_capacity_violation_as_infeasible() -> None:
    problem = routing_problem().model_copy(deep=True)
    problem.vehicles[0].capacity_kg = 3

    result = solve_routing_problem(problem, time_limit_seconds=1)

    assert result["status"] == "infeasible"
    assert result["routes"] == []


def test_solver_reports_freshness_violation_as_infeasible() -> None:
    problem = routing_problem().model_copy(deep=True)
    problem.travel_time_matrix_minutes[1][2] = 45
    problem.stops[1].max_transit_minutes = 30

    result = solve_routing_problem(problem, time_limit_seconds=1)

    assert result["status"] == "infeasible"


def test_planning_job_requires_delivery_task_for_each_order() -> None:
    order_id = uuid4()
    payload = {
        "delivery_date": date.today().isoformat(),
        "zone_id": str(uuid4()),
        "order_ids": [str(order_id)],
        "problem": routing_problem().model_dump(mode="json"),
    }
    payload["problem"]["stops"][1]["order_id"] = str(order_id)

    job = PlanningJobCreate.model_validate(payload)
    assert job.problem.stops[1].order_id == order_id

    payload["order_ids"] = [str(uuid4())]
    with pytest.raises(ValidationError):
        PlanningJobCreate.model_validate(payload)
````

## File: extend.txt
````
Promotion Service - Discounts and promotional campaigns
Notification Service - Push notifications and alerts
Rating Service - Reviews and ratings management
Admin Service - Administrative operations and analytics
````

## File: frontend.md
````markdown
## Customer section

- Browse active produce and search for nearby farms by product, quantity, and location.
- View farm profiles, produce offers, harvest dates, quality grades, and farm photos.
- Build a basket, choose delivery location and time window, and place an order.
- View order status and delivery progress.
- Request substitutions where supported; show cancellation or issue reporting according to the platform’s policies.

## Farmer section

- View and manage their farm profile, land parcels, and produce offers.
- Upload farm and produce photos.
- Receive vendor commitment requests and confirm quantities, readiness times, shortfalls, or rejection.
- View quality check results and availability status.
- Track orders or pickups related to their produce.

The backend currently supports photo upload and operational quality checks, but it does not yet provide farmer login, offer-management endpoints, or farmer-specific authorization. Those need backend support before this section can be fully interactive.

## Driver section

- View offered assignments and accept or decline them.
- See assigned stops in order, with pickup and delivery details.
- Record arrival, pickup, delivery, failure, or quality-rejection events, with optional location and notes.
- View current route and assignment status.

The backend has assignment-response and stop-event endpoints. The frontend will also need a maps/navigation integration to show routes; the route planner currently receives road travel matrices from outside the backend.

## Platform Operations section

This section is central to your platform-maintainer perspective.

- Dashboard: orders by status, upcoming vendor commitments, route progress, and demand insights.
- Orders: inspect order details, advance lifecycle status, and handle orders needing review.
- Supply: search nearby farms, compare offers, request and review vendor commitments, and respond to shortfalls.
- Quality: record inspection outcomes and remove failed produce from availability.
- Dispatch: create planning jobs, monitor queued/running/succeeded/infeasible jobs, review routes, and allocate drivers.
- Demand and logistics: view the historical demand baseline and variability alongside supply commitments and route status.
- Demo data: generate seeded sample farms and offers for development or demonstrations.


## Vendor Section

This may add additional cost but may good to be have a middleman

 - Update the farms and products available to each and every farm.
 - Have to update the app every 1or2times/week.
````

## File: seed_demo.sql
````sql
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
````

## File: app/fulfillment.py
````python
"""Automatic order sourcing and route-job creation for the server-rendered UI."""
from __future__ import annotations

import hashlib
import json
import math
import logging
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import asyncpg
import httpx

from app.schemas import PlanningJobCreate

log=logging.getLogger("fresh_produce_fulfillment")


def haversine_metres(a: tuple[float, float], b: tuple[float, float]) -> int:
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return int(2 * 6_371_000 * math.asin(math.sqrt(h)))


async def quote_basket(connection: asyncpg.Connection, cart: dict[str, str], latitude: float | None, longitude: float | None, *, lock: bool = False) -> dict:
    """Select nearby offer slices and calculate an indicative basket and ETA."""
    plans: list[dict] = []
    total_paise = 0
    all_priced = True
    path: list[tuple[float, float]] = []
    missing: list[str] = []
    for product_raw, quantity_raw in cart.items():
        product_id = UUID(product_raw)
        remaining = Decimal(quantity_raw)
        if not remaining.is_finite() or remaining <= 0:
            continue
        sql = """SELECT o.id offer_id,o.farm_id,o.product_id,o.available_quantity,o.unit,o.unit_price_paise,o.ready_at,
                         f.name farm_name,ST_Y(f.location::geometry) farm_lat,ST_X(f.location::geometry) farm_lon
                  FROM produce_offers o JOIN farms f ON f.id=o.farm_id JOIN products p ON p.id=o.product_id
                  WHERE o.product_id=$1 AND o.unit=p.default_unit AND o.status='available' AND o.harvest_date>=CURRENT_DATE AND o.available_quantity>0
                    AND EXISTS(SELECT 1 FROM platform_users u WHERE u.farm_id=o.farm_id AND u.role IN ('farmer','vendor') AND u.is_active)
                  ORDER BY CASE WHEN $2::double precision IS NULL THEN 0 ELSE ST_Distance(f.location,ST_SetSRID(ST_MakePoint($3,$2),4326)::geography) END,
                           o.unit_price_paise,o.harvest_date,o.created_at"""
        if lock:
            sql += " FOR UPDATE OF o SKIP LOCKED"
        offers = await connection.fetch(sql, product_id, latitude, longitude)
        selected=[]
        for offer in offers:
            if remaining <= 0: break
            take=min(remaining,Decimal(offer['available_quantity']))
            if take<=0: continue
            selected.append({"offer":offer,"quantity":take})
            remaining-=take
            total_paise+=int(take*int(offer['unit_price_paise']))
            if int(offer['unit_price_paise'])<=0: all_priced=False
            path.append((float(offer['farm_lat']),float(offer['farm_lon'])))
        if remaining>0:
            product_name=await connection.fetchval("SELECT name FROM products WHERE id=$1",product_id)
            missing.append(f"{product_name or product_id}: {remaining} not currently offered")
        plans.append({"product_id":product_id,"quantity":Decimal(quantity_raw),"selected":selected,"missing":remaining})
    distance=0
    travel_minutes=0
    provider="Location required for delivery estimate"
    if latitude is not None and longitude is not None and path:
        customer=(latitude,longitude)
        # Build a simple pre-order route; exact stop sequencing is done after confirmations.
        path=list(dict.fromkeys(path))
        path.sort(key=lambda point:haversine_metres(point,customer))
        locations=path+[customer]
        times,metres,provider=await road_matrices(locations)
        distance=sum(metres[i][i+1] for i in range(len(locations)-1))
        travel_minutes=sum(times[i][i+1] for i in range(len(locations)-1))
    base_fee=int(os.getenv("DELIVERY_BASE_FEE_PAISE","3000"))
    per_km=int(os.getenv("DELIVERY_PER_KM_PAISE","500"))
    platform_fixed=int(os.getenv("PLATFORM_FEE_FIXED_PAISE","0"))
    platform_bps=int(os.getenv("PLATFORM_FEE_BPS","0"))
    if min(base_fee,per_km,platform_fixed,platform_bps)<0 or platform_bps>5000:
        raise ValueError("Fee configuration must be non-negative and platform fee cannot exceed 50%")
    delivery_fee=base_fee+((distance*per_km+999)//1000 if distance else 0)
    platform_fee=platform_fixed+((total_paise*platform_bps+9999)//10000)
    total=total_paise+platform_fee+delivery_fee if all_priced and not missing else None
    return {"plans":plans,"items_paise":total_paise,"platform_fee_paise":platform_fee,
            "delivery_fee_paise":delivery_fee,"total_paise":total,
            "distance_metres":distance,"eta_minutes":travel_minutes+60 if distance else None,
            "all_priced":all_priced,"missing":missing,
            "provider":provider}


async def road_matrices(locations: list[tuple[float, float]]) -> tuple[list[list[int]], list[list[int]], str]:
    """Use an operator-configured OSRM-compatible server, otherwise a labelled estimate."""
    base = os.getenv("ROUTING_BASE_URL", "").rstrip("/")
    fallback_provider="straight-line development estimate (1.3x distance, 25 km/h)"
    if base:
        try:
            coordinates = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in locations)
            async with httpx.AsyncClient(timeout=12) as client:
                response = await client.get(
                    f"{base}/table/v1/driving/{coordinates}",
                    params={"annotations": "duration,distance"},
                )
                response.raise_for_status()
                result = response.json()
            if result.get("code") != "Ok" or not result.get("durations") or not result.get("distances"):
                raise ValueError("Routing service did not return a complete duration and distance matrix")
            minutes = [[max(0, int((v + 59) // 60)) for v in row] for row in result["durations"]]
            metres = [[max(0, int(v)) for v in row] for row in result["distances"]]
            return minutes, metres, "OSRM road routing"
        except Exception:
            log.exception("Road routing provider failed; using a clearly marked development estimate")
            fallback_provider="development estimate (routing provider unavailable)"
    else:
        fallback_provider="straight-line development estimate (1.3x distance, 25 km/h)"

    metres = [[0 if i == j else int(haversine_metres(a, b) * 1.3) for j, b in enumerate(locations)] for i, a in enumerate(locations)]
    minutes = [[0 if i == j else max(1, int(d / (25_000 / 60))) for j, d in enumerate(row)] for i, row in enumerate(metres)]
    return minutes, metres, fallback_provider


async def queue_order_route(connection: asyncpg.Connection, order_id: UUID) -> UUID | None:
    """Queue one route once every requested vendor commitment is confirmed."""
    order = await connection.fetchrow(
        "SELECT id,status,delivery_point,planning_job_id FROM orders WHERE id=$1 FOR UPDATE", order_id
    )
    if not order or order["planning_job_id"] or order["status"] not in {"sourcing", "confirmed"}:
        return order["planning_job_id"] if order else None
    commitments = await connection.fetch(
        """SELECT vc.id,vc.farm_id,vc.requested_quantity,vc.confirmed_quantity,vc.unit,
                  ST_Y(f.location::geometry) farm_lat,ST_X(f.location::geometry) farm_lon,p.max_transit_minutes
           FROM vendor_commitments vc JOIN farms f ON f.id=vc.farm_id
           JOIN products p ON p.id=vc.product_id
           WHERE vc.order_id=$1 AND vc.status='confirmed'
             AND vc.confirmed_quantity >= vc.requested_quantity
           ORDER BY vc.created_at,vc.id""",
        order_id,
    )
    commitment_count = await connection.fetchval("SELECT count(*) FROM vendor_commitments WHERE order_id=$1", order_id)
    pending = await connection.fetchval("SELECT count(*) FROM vendor_commitments WHERE order_id=$1 AND status='requested'", order_id)
    rejected = await connection.fetchval("SELECT count(*) FROM vendor_commitments WHERE order_id=$1 AND status IN ('shortfall','rejected')", order_id)
    if pending:
        return None
    if rejected or not commitments or len(commitments) != commitment_count:
        old = order["status"]
        await connection.execute("UPDATE orders SET status='needs_review',updated_at=now() WHERE id=$1 AND status<>'needs_review'", order_id)
        if old != "needs_review":
            await connection.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,$2,'needs_review','Vendor reported a shortfall or rejection')", order_id, old)
        return None
    unmet_line = await connection.fetchval(
        """SELECT EXISTS(
             SELECT 1 FROM order_lines ol WHERE ol.order_id=$1 AND ol.quantity > coalesce(
               (SELECT sum(vc.confirmed_quantity) FROM vendor_commitments vc
                WHERE vc.order_line_id=ol.id AND vc.status='confirmed'),0))""",
        order_id,
    )
    if unmet_line:
        old=order["status"]
        await connection.execute("UPDATE orders SET status='needs_review',updated_at=now() WHERE id=$1",order_id)
        if old!='needs_review':
            await connection.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,$2,'needs_review','Confirmed vendor quantities do not cover every order line')",order_id,old)
        return None
    if order["status"] == "sourcing":
        await connection.execute("UPDATE orders SET status='confirmed',updated_at=now() WHERE id=$1", order_id)
        await connection.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'sourcing','confirmed','All vendor supply confirmed')", order_id)
    if order["delivery_point"] is None:
        return None
    vehicle_rows = await connection.fetch(
        "SELECT id, capacity_kg FROM vehicles WHERE is_active = true ORDER BY capacity_kg DESC, created_at ASC LIMIT 20"
    )
    if not vehicle_rows:
        vehicle_rows = [{"id": uuid4(), "capacity_kg": Decimal(os.getenv("DRIVER_VEHICLE_CAPACITY_KG", "500"))}]

    destination = await connection.fetchrow(
        "SELECT ST_Y(delivery_point::geometry) latitude,ST_X(delivery_point::geometry) longitude FROM orders WHERE id=$1",
        order_id,
    )
    start = (float(commitments[0]["farm_lat"]), float(commitments[0]["farm_lon"]))
    locations: list[tuple[float, float]] = [start]
    stop_payload: list[dict] = []
    from app.schemas import LocationInput, RoutingProblem, RoutingStopInput, RoutingStopType, VehicleInput

    customer = (float(destination["latitude"]), float(destination["longitude"]))
    for item in commitments:
        farm_point = (float(item["farm_lat"]), float(item["farm_lon"]))
        pickup_index = len(locations); locations.append(farm_point)
        delivery_index = len(locations); locations.append(customer)
        pair_id = uuid4()
        qty = Decimal(item["confirmed_quantity"])
        kg = qty if item["unit"].lower() in {"kg", "kilogram", "kilograms"} else qty
        stop_payload.extend([
            RoutingStopInput(stop_id=uuid4(), order_id=order_id, location_index=pickup_index,
                stop_type=RoutingStopType.PICKUP, pair_id=pair_id, quantity_kg=kg,
                service_minutes=8, window_start_minute=0, window_end_minute=1440),
            RoutingStopInput(stop_id=uuid4(), order_id=order_id, location_index=delivery_index,
                stop_type=RoutingStopType.DELIVERY, pair_id=pair_id, quantity_kg=kg,
                service_minutes=5, window_start_minute=0, window_end_minute=1440,
                max_transit_minutes=min(1440,item["max_transit_minutes"] or 720)),
        ])
    durations, distances, provider = await road_matrices(locations)
    now = datetime.now(timezone.utc) + timedelta(minutes=5)
    vehicles = [VehicleInput(
        vehicle_id=row["id"], start_location_index=0, end_location_index=0,
        capacity_kg=Decimal(row["capacity_kg"]),
        shift_start_minute=0, shift_end_minute=1440,
        fixed_cost_cents=int(os.getenv("DRIVER_FIXED_COST_CENTS", "0")),
        cost_per_km_cents=int(os.getenv("DRIVER_COST_PER_KM_CENTS", "0")),
        cost_per_minute_cents=int(os.getenv("DRIVER_COST_PER_MINUTE_CENTS", "0")),
    ) for row in vehicle_rows]
    problem = RoutingProblem(
        planning_start_at=now, travel_matrix_provider=provider, travel_matrix_generated_at=datetime.now(timezone.utc),
        locations=[LocationInput(latitude=lat, longitude=lon) for lat, lon in locations],
        stops=stop_payload, vehicles=vehicles,
        travel_time_matrix_minutes=durations, distance_matrix_metres=distances,
    )
    payload = PlanningJobCreate(
        delivery_date=date.today(), zone_id=uuid4(), order_ids=[order_id],
        solver_time_limit_seconds=5, problem=problem,
    ).model_dump(mode="json")
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    job_id = uuid4(); key = f"automatic-order-{order_id}"
    digest = hashlib.sha256(serialized.encode()).hexdigest()
    await connection.execute(
        "INSERT INTO planning_jobs(id,status,idempotency_key,request_hash,payload) VALUES($1,'queued',$2,$3,$4::jsonb)",
        job_id, key, digest, serialized,
    )
    await connection.execute("UPDATE orders SET status='planning',driver_allocation_status='searching',planning_job_id=$2,updated_at=now() WHERE id=$1", order_id, job_id)
    await connection.execute(
        "INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,$2,'planning','Vendor supply confirmed; route queued automatically')",
        order_id, order["status"],
    )
    await connection.execute(
        "INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('planning_job',$1,'planning.requested',$2::jsonb)",
        job_id, json.dumps({"planning_job_id": str(job_id), "order_id": str(order_id)}),
    )
    return job_id


async def release_order_offers(connection: asyncpg.Connection, order_id: UUID) -> None:
    rows = await connection.fetch("SELECT offer_id,requested_quantity FROM vendor_commitments WHERE order_id=$1 AND offer_id IS NOT NULL AND status IN ('requested','confirmed')", order_id)
    for row in rows:
        await connection.execute(
            "UPDATE produce_offers SET available_quantity=available_quantity+$2,status='available' WHERE id=$1",
            row["offer_id"], row["requested_quantity"],
        )


async def offer_route_to_next_driver(connection: asyncpg.Connection, planning_job_id: UUID, old_vehicle_id: UUID) -> UUID | None:
    """On decline, offer the persisted route to the next active, untried driver."""
    anchor = await connection.fetchrow(
        "SELECT task_id FROM route_stops WHERE planning_job_id=$1 AND vehicle_id=$2 ORDER BY sequence_number LIMIT 1",
        planning_job_id, old_vehicle_id,
    )
    if not anchor:
        return None
    candidates = await connection.fetch(
        """SELECT u.id FROM platform_users u
           WHERE u.role='driver' AND u.is_active
             AND NOT EXISTS(SELECT 1 FROM driver_task_assignments a WHERE a.task_id=$1 AND a.driver_id=u.id)
           ORDER BY (SELECT count(*) FROM driver_task_assignments a2 WHERE a2.driver_id=u.id AND a2.status='accepted'),u.created_at,u.id
           LIMIT 1""",
        anchor['task_id'],
    )
    if not candidates:
        return None
    new_driver=candidates[0]['id']
    job=await connection.fetchrow("SELECT result FROM planning_jobs WHERE id=$1",planning_job_id)
    result=job['result'] if job else None
    if isinstance(result,str): result=json.loads(result)
    route=next((r for r in (result or {}).get('routes',[]) if any(s.get('stop_id')==str(anchor['task_id']) for s in r.get('stops',[]))),None)
    if not route:
        return None
    distance_km=int(route.get('distance_metres',0))/1000
    minutes=int(route.get('drive_minutes',0))+int(route.get('service_minutes',0))
    compensation=min(100_000,int(os.getenv('DRIVER_PAY_BASE_CENTS','3000'))+
                     int(distance_km*int(os.getenv('DRIVER_PAY_PER_KM_CENTS','1000')))+
                     minutes*int(os.getenv('DRIVER_PAY_PER_MINUTE_CENTS','150')))
    quote_id=uuid4(); assignment_id=uuid4(); run_id=uuid4()
    key=f'auto-pay:{planning_job_id}:{new_driver}'
    quote={"task_id":str(anchor['task_id']),"model_version":"automatic-rate-card-v1",
           "offered_compensation_cents":compensation,"offered_compensation_currency":round(compensation/100,2),
           "predicted_acceptance_minutes":15,"target_acceptance_minutes":30,"target_met":True,
           "warning":"Compensation is generated from the configured route rate card; response time is a placeholder until locally calibrated."}
    request_hash=hashlib.sha256(f'{planning_job_id}:{anchor["task_id"]}:{new_driver}:{compensation}'.encode()).hexdigest()
    await connection.execute("""INSERT INTO pay_quotes(id,task_id,idempotency_key,request_hash,model_version,calibration,context,
        offered_compensation_cents,predicted_acceptance_minutes,target_acceptance_minutes,target_met,result)
        VALUES($1,$2,$3,$4,'automatic-rate-card-v1',$5::jsonb,$6::jsonb,$7,15,30,true,$8::jsonb)""",
        quote_id,anchor['task_id'],key,request_hash,json.dumps({"basis":"route rate card","currency":"INR"}),
        json.dumps({"distance_metres":route.get('distance_metres',0),"drive_minutes":route.get('drive_minutes',0)}),compensation,json.dumps(quote))
    allocation={"allocation_run_id":str(run_id),"status":"optimal","assignments":[{"task_id":str(anchor['task_id']),"driver_id":str(new_driver),"pay_quote_id":str(quote_id),"compensation_cents":compensation}]}
    await connection.execute("INSERT INTO allocation_runs(id,idempotency_key,request_hash,status,result) VALUES($1,$2,$3,'optimal',$4::jsonb)",run_id,f'auto-reoffer:{planning_job_id}:{new_driver}',hashlib.sha256(json.dumps(allocation,sort_keys=True).encode()).hexdigest(),json.dumps(allocation))
    await connection.execute("INSERT INTO driver_task_assignments(id,allocation_run_id,task_id,driver_id,pay_quote_id,compensation_cents,predicted_acceptance_minutes,fit_score) VALUES($1,$2,$3,$4,$5,$6,15,100)",assignment_id,run_id,anchor['task_id'],new_driver,quote_id,compensation)
    await connection.execute("UPDATE route_stops SET status='offered',updated_at=now() WHERE planning_job_id=$1 AND vehicle_id=$2",planning_job_id,old_vehicle_id)
    await connection.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('driver_assignment',$1,'driver.assignment_offered',$2::jsonb)",assignment_id,json.dumps({"assignment_id":str(assignment_id),"driver_id":str(new_driver),"planning_job_id":str(planning_job_id)}))
    return assignment_id
````

## File: app/geocoding.py
````python
"""Address lookup through an operator-configured geocoding service."""
from __future__ import annotations

import hashlib
import logging
import os
import time
import urllib.parse

import httpx
from app.cache import get_json, set_json

log = logging.getLogger("fresh_produce_geocoding")
_cache: dict[str, tuple[float, tuple[float, float]]] = {}
_reverse_cache: dict[str, tuple[float, str]] = {}


def _provider_url(value: str, setting: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{setting} must be a full URL beginning with http:// or https://")
    return value


async def reverse_geocode_point(latitude: float, longitude: float, shared_cache=None) -> str | None:
    """Resolve coordinates to a display address through the configured provider."""
    endpoint = os.getenv("GEOCODER_REVERSE_URL", os.getenv("GEOCODER_URL", "")).strip()
    if not endpoint:
        return None
    endpoint = _provider_url(endpoint, "GEOCODER_REVERSE_URL")
    cache_key = hashlib.sha256(f"{endpoint}|{latitude:.5f}|{longitude:.5f}".encode()).hexdigest()
    cached = _reverse_cache.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    shared = await get_json(shared_cache, f"geocode:reverse:{cache_key}")
    if isinstance(shared, str) and shared:
        _reverse_cache[cache_key] = (time.monotonic() + 86_400, shared)
        return shared
    if len(_reverse_cache) > 2000:
        _reverse_cache.clear()
    api_key = os.getenv("GEOCODER_API_KEY", "").strip()
    key_param = os.getenv("GEOCODER_API_KEY_PARAM", "key").strip()
    if "{latitude}" in endpoint or "{longitude}" in endpoint:
        url = endpoint.replace("{latitude}", str(latitude)).replace("{longitude}", str(longitude))
        params = {key_param: api_key} if api_key and key_param else None
    else:
        url = endpoint
        combined_param = os.getenv("GEOCODER_REVERSE_QUERY_PARAM", "").strip()
        if combined_param:
            params = {combined_param: f"{latitude},{longitude}"}
        else:
            params = {
                os.getenv("GEOCODER_REVERSE_LAT_PARAM", "lat").strip() or "lat": str(latitude),
                os.getenv("GEOCODER_REVERSE_LON_PARAM", "lon").strip() or "lon": str(longitude),
            }
        format_param = os.getenv("GEOCODER_FORMAT_PARAM", "format").strip()
        if format_param:
            params[format_param] = os.getenv("GEOCODER_FORMAT", "jsonv2")
        if api_key and key_param:
            params[key_param] = api_key
    headers = {"User-Agent": os.getenv("GEOCODER_USER_AGENT", "FarmFresh/1.0 (local development)")}
    api_key_header = os.getenv("GEOCODER_API_KEY_HEADER", "").strip()
    if api_key and api_key_header:
        headers[api_key_header] = api_key
    try:
        async with httpx.AsyncClient(timeout=8, headers=headers) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        # Provider URLs may contain API keys and query addresses; never log them.
        log.warning("Forward geocoding provider request failed (%s)", type(exc).__name__)
        raise
    if isinstance(payload, list):
        first = payload[0] if payload else {}
    elif isinstance(payload, dict):
        results = payload.get("results", payload.get("features", payload.get("items", [])))
        first = results[0] if results else payload
    else:
        return None
    properties = first.get("properties") or {}
    address = first.get("display_name") or first.get("formatted_address") or first.get("place_name") or properties.get("display_name")
    if not address:
        return None
    address = " ".join(str(address).split())[:500]
    _reverse_cache[cache_key] = (time.monotonic() + 86_400, address)
    await set_json(shared_cache, f"geocode:reverse:{cache_key}", address, 86_400)
    return address


async def geocode_address(address: str, shared_cache=None) -> tuple[float, float] | None:
    address = " ".join(address.split())
    endpoint = os.getenv("GEOCODER_URL", "").strip()
    if not endpoint or not address:
        return None
    endpoint = _provider_url(endpoint, "GEOCODER_URL")
    cache_key = hashlib.sha256(f"{endpoint}|{os.getenv('GEOCODER_COUNTRY_CODE', '')}|{address.casefold()}".encode()).hexdigest()
    cached = _cache.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    shared = await get_json(shared_cache, f"geocode:forward:{cache_key}")
    if isinstance(shared, list) and len(shared) == 2:
        try:
            point = (float(shared[0]), float(shared[1]))
            if -90 <= point[0] <= 90 and -180 <= point[1] <= 180:
                _cache[cache_key] = (time.monotonic() + 86_400, point)
                return point
        except (TypeError, ValueError):
            pass
    if len(_cache) > 2000:
        _cache.clear()
    api_key = os.getenv("GEOCODER_API_KEY", "").strip()
    key_param = os.getenv("GEOCODER_API_KEY_PARAM", "key").strip()
    if "{address}" in endpoint:
        url = endpoint.replace("{address}", urllib.parse.quote(address, safe=""))
        params = {key_param: api_key} if api_key and key_param else None
    else:
        url = endpoint
        query_param = os.getenv("GEOCODER_QUERY_PARAM", "q").strip() or "q"
        params = {query_param: address}
        if os.getenv("GEOCODER_FORMAT_PARAM", "format").strip():
            params[os.getenv("GEOCODER_FORMAT_PARAM", "format").strip()] = os.getenv("GEOCODER_FORMAT", "jsonv2")
        if os.getenv("GEOCODER_LIMIT_PARAM", "limit").strip():
            params[os.getenv("GEOCODER_LIMIT_PARAM", "limit").strip()] = "1"
        country = os.getenv("GEOCODER_COUNTRY_CODE", "").strip()
        if country:
            params[os.getenv("GEOCODER_COUNTRY_PARAM", "countrycodes").strip() or "countrycodes"] = country
        if api_key and key_param:
            params[key_param] = api_key
    headers = {"User-Agent": os.getenv("GEOCODER_USER_AGENT", "FarmFresh/1.0 (local development)")}
    api_key_header = os.getenv("GEOCODER_API_KEY_HEADER", "").strip()
    if api_key and api_key_header:
        headers[api_key_header] = api_key
    try:
        async with httpx.AsyncClient(timeout=8, headers=headers) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        log.warning("Reverse geocoding provider request failed (%s)", type(exc).__name__)
        raise
    if isinstance(payload, dict):
        results = payload.get("results", payload.get("features", payload.get("items", [payload])))
    else:
        results = payload
    if not results:
        return None
    first = results[0]
    if "geometry" in first:
        geometry = first.get("geometry") or {}
        coordinates = geometry.get("coordinates", [])
        if coordinates:
            lon, lat = coordinates[:2]
        elif isinstance(geometry.get("location"), dict):  # Google Geocoding API response shape
            lat = geometry["location"].get("lat")
            lon = geometry["location"].get("lng")
        else:
            return None
    else:
        lat, lon = first.get("lat", first.get("latitude")), first.get("lon", first.get("longitude"))
    if lat is None or lon is None:
        return None
    point = (float(lat), float(lon))
    if not (-90 <= point[0] <= 90 and -180 <= point[1] <= 180):
        return None
    _cache[cache_key] = (time.monotonic() + 86_400, point)
    await set_json(shared_cache, f"geocode:forward:{cache_key}", list(point), 86_400)
    return point
````

## File: app/schemas.py
````python
from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class OrderLineInput(BaseModel):
    product_id: UUID
    quantity: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3)]
    unit: Annotated[str, Field(min_length=1, max_length=24)]
    allow_substitution: bool = False


class OrderCreate(BaseModel):
    customer_id: UUID
    delivery_latitude: Annotated[float, Field(ge=-90, le=90)] | None = None
    delivery_longitude: Annotated[float, Field(ge=-180, le=180)] | None = None
    delivery_address: Annotated[str, Field(max_length=500)] | None = None
    delivery_window_start: datetime | None = None
    delivery_window_end: datetime | None = None
    lines: Annotated[list[OrderLineInput], Field(min_length=1, max_length=40)]

    @model_validator(mode="after")
    def validate_delivery_window(self) -> OrderCreate:
        start = self.delivery_window_start
        end = self.delivery_window_end
        if (self.delivery_latitude is None) != (self.delivery_longitude is None):
            raise ValueError("Delivery latitude and longitude must be supplied together")
        if self.delivery_latitude is None and not (self.delivery_address and self.delivery_address.strip()):
            raise ValueError("Provide a delivery address or a location pin")
        if (start is None) != (end is None):
            raise ValueError("Provide both delivery-window times or neither")
        if start is not None and end is not None:
            if start.tzinfo is None or end.tzinfo is None:
                raise ValueError("Delivery-window timestamps must include a timezone")
            if end <= start:
                raise ValueError("Delivery-window end must be after its start")
        return self


class FarmSearchResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    farm_id: UUID
    farm_name: str
    offer_id: UUID
    product_id: UUID
    available_quantity: Decimal
    unit: str
    harvest_date: date
    quality_grade: str | None
    distance_metres: float


class LocationInput(BaseModel):
    latitude: Annotated[float, Field(ge=-90, le=90)]
    longitude: Annotated[float, Field(ge=-180, le=180)]


class RoutingStopType(StrEnum):
    PICKUP = "pickup"
    DELIVERY = "delivery"


class RoutingStopInput(BaseModel):
    stop_id: UUID
    order_id: UUID | None = None
    location_index: int = Field(ge=0)
    stop_type: RoutingStopType
    pair_id: UUID
    quantity_kg: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3)]
    service_minutes: Annotated[int, Field(ge=0, le=240)] = 5
    window_start_minute: Annotated[int, Field(ge=0, le=2880)]
    window_end_minute: Annotated[int, Field(ge=0, le=2880)]
    max_transit_minutes: Annotated[int, Field(ge=1, le=1440)] | None = None

    @model_validator(mode="after")
    def validate_window_and_freshness(self) -> RoutingStopInput:
        if self.window_end_minute < self.window_start_minute:
            raise ValueError("Stop window must end after it starts")
        if self.stop_type == RoutingStopType.PICKUP and self.max_transit_minutes is not None:
            raise ValueError("max_transit_minutes belongs on the delivery stop")
        if self.stop_type == RoutingStopType.DELIVERY and self.max_transit_minutes is None:
            raise ValueError("Delivery stops require a max_transit_minutes freshness limit")
        return self


class VehicleInput(BaseModel):
    vehicle_id: UUID
    start_location_index: Annotated[int, Field(ge=0)]
    end_location_index: Annotated[int, Field(ge=0)]
    capacity_kg: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3)]
    shift_start_minute: Annotated[int, Field(ge=0, le=2880)]
    shift_end_minute: Annotated[int, Field(ge=1, le=2880)]
    fixed_cost_cents: Annotated[int, Field(ge=0, le=10_000_000)] = 0
    cost_per_km_cents: Annotated[int, Field(ge=0, le=100_000)] = 0
    cost_per_minute_cents: Annotated[int, Field(ge=0, le=100_000)] = 0

    @model_validator(mode="after")
    def validate_shift(self) -> VehicleInput:
        if self.shift_end_minute <= self.shift_start_minute:
            raise ValueError("Vehicle shift end must be after its start")
        return self


class RoutingProblem(BaseModel):
    planning_start_at: datetime
    travel_matrix_provider: Annotated[str, Field(min_length=1, max_length=80)]
    travel_matrix_generated_at: datetime
    locations: Annotated[list[LocationInput], Field(min_length=2, max_length=300)]
    stops: Annotated[list[RoutingStopInput], Field(min_length=2, max_length=250)]
    vehicles: Annotated[list[VehicleInput], Field(min_length=1, max_length=50)]
    travel_time_matrix_minutes: list[list[Annotated[int, Field(ge=0, le=2880)]]]
    distance_matrix_metres: list[list[Annotated[int, Field(ge=0, le=2_000_000)]]]

    @model_validator(mode="after")
    def validate_routing_problem(self) -> RoutingProblem:
        if self.planning_start_at.tzinfo is None or self.travel_matrix_generated_at.tzinfo is None:
            raise ValueError("Planning and matrix timestamps must include a timezone")
        location_count = len(self.locations)
        for matrix_name, matrix in (
            ("travel_time_matrix_minutes", self.travel_time_matrix_minutes),
            ("distance_matrix_metres", self.distance_matrix_metres),
        ):
            if len(matrix) != location_count or any(len(row) != location_count for row in matrix):
                raise ValueError(f"{matrix_name} must be a square matrix matching locations")
            if any(matrix[index][index] != 0 for index in range(location_count)):
                raise ValueError(f"{matrix_name} diagonal must be zero")

        stop_nodes = [stop.location_index for stop in self.stops]
        if any(node >= location_count for node in stop_nodes):
            raise ValueError("Every stop location_index must refer to a location")
        if len(set(stop_nodes)) != len(stop_nodes):
            raise ValueError("Each routing stop must have a unique location_index")

        depot_nodes: set[int] = set()
        for vehicle in self.vehicles:
            if vehicle.start_location_index >= location_count or vehicle.end_location_index >= location_count:
                raise ValueError("Vehicle depot index must refer to a location")
            depot_nodes.update((vehicle.start_location_index, vehicle.end_location_index))
        if depot_nodes.intersection(stop_nodes):
            raise ValueError("Vehicle start/end locations must be separate from stop locations")

        pairs: dict[UUID, list[RoutingStopInput]] = {}
        for stop in self.stops:
            pairs.setdefault(stop.pair_id, []).append(stop)
        for pair in pairs.values():
            if len(pair) != 2 or {stop.stop_type for stop in pair} != {
                RoutingStopType.PICKUP,
                RoutingStopType.DELIVERY,
            }:
                raise ValueError("Each pair_id must have exactly one pickup and one delivery")
            pickup = next(stop for stop in pair if stop.stop_type == RoutingStopType.PICKUP)
            delivery = next(stop for stop in pair if stop.stop_type == RoutingStopType.DELIVERY)
            if pickup.quantity_kg != delivery.quantity_kg:
                raise ValueError("Pickup and delivery quantities for a pair must match")

        covered_nodes = set(stop_nodes) | depot_nodes
        if covered_nodes != set(range(location_count)):
            raise ValueError("Every matrix location must be a stop or a vehicle depot")
        return self


class PlanningJobCreate(BaseModel):
    delivery_date: date
    zone_id: UUID
    order_ids: Annotated[list[UUID], Field(min_length=1, max_length=500)]
    solver_time_limit_seconds: Annotated[int, Field(ge=1, le=120)] = 20
    problem: RoutingProblem

    @model_validator(mode="after")
    def validate_order_tasks(self) -> PlanningJobCreate:
        order_ids = set(self.order_ids)
        task_orders = {stop.order_id for stop in self.problem.stops if stop.order_id is not None}
        if not task_orders.issubset(order_ids):
            raise ValueError("Every routing-stop order_id must appear in order_ids")
        delivered_orders = {
            stop.order_id
            for stop in self.problem.stops
            if stop.order_id is not None and stop.stop_type == RoutingStopType.DELIVERY
        }
        if not order_ids.issubset(delivered_orders):
            raise ValueError("Every order_id must have at least one delivery stop")
        return self


class AcceptanceResponseCalibration(BaseModel):
    model_version: Annotated[str, Field(min_length=1, max_length=80)]
    training_region: Annotated[str, Field(min_length=1, max_length=100)]
    trained_at: datetime
    intercept: float = Field(allow_inf_nan=False)
    pay_linear: float = Field(allow_inf_nan=False)
    pay_quadratic: float = Field(allow_inf_nan=False)
    density_effect: float = Field(allow_inf_nan=False)
    unattended_effect: float = Field(allow_inf_nan=False)
    evening_effect: float = Field(allow_inf_nan=False)
    pay_density: float = Field(allow_inf_nan=False)
    pay_squared_density: float = Field(allow_inf_nan=False)
    pay_unattended: float = Field(allow_inf_nan=False)
    pay_squared_unattended: float = Field(allow_inf_nan=False)
    pay_evening: float = Field(allow_inf_nan=False)
    pay_squared_evening: float = Field(allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_model_timestamp(self) -> AcceptanceResponseCalibration:
        if self.trained_at.tzinfo is None:
            raise ValueError("trained_at must include a timezone")
        return self


class PayQuoteRequest(BaseModel):
    task_id: UUID
    min_compensation_cents: Annotated[int, Field(ge=0, le=100_000)]
    max_compensation_cents: Annotated[int, Field(ge=1, le=100_000)]
    step_cents: Annotated[int, Field(ge=1, le=5_000)] = 25
    target_acceptance_minutes: Annotated[float, Field(gt=0, le=1440, allow_inf_nan=False)]
    density_index: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
    unattended_share: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
    is_evening: bool
    calibration: AcceptanceResponseCalibration

    @model_validator(mode="after")
    def validate_pay_search(self) -> PayQuoteRequest:
        if self.max_compensation_cents < self.min_compensation_cents:
            raise ValueError("max_compensation_cents must be at least min_compensation_cents")
        if (self.max_compensation_cents - self.min_compensation_cents) // self.step_cents > 5000:
            raise ValueError("Pay search may contain at most 5,001 candidate values")
        return self


class AllocationTaskInput(BaseModel):
    task_id: UUID
    compensation_budget_cents: Annotated[int, Field(ge=0, le=100_000)]
    allow_target_miss: bool = False


class AllocationDriverInput(BaseModel):
    driver_id: UUID
    max_tasks_this_round: Annotated[int, Field(ge=1, le=20)] = 1


class AllocationCandidateInput(BaseModel):
    task_id: UUID
    driver_id: UUID
    pay_quote_id: UUID
    fit_score: Annotated[int, Field(ge=0, le=100)]
    available: bool = True


class AllocationWeights(BaseModel):
    fit: Annotated[int, Field(ge=0, le=10_000)] = 100
    compensation: Annotated[int, Field(ge=0, le=100)] = 1
    response_time: Annotated[int, Field(ge=0, le=10_000)] = 10
    fairness: Annotated[int, Field(ge=0, le=10_000)] = 50


class DriverAllocationRequest(BaseModel):
    tasks: Annotated[list[AllocationTaskInput], Field(min_length=1, max_length=100)]
    drivers: Annotated[list[AllocationDriverInput], Field(min_length=1, max_length=100)]
    candidates: Annotated[list[AllocationCandidateInput], Field(max_length=5000)]
    weights: AllocationWeights = Field(default_factory=AllocationWeights)
    solver_time_limit_seconds: Annotated[int, Field(ge=1, le=10)] = 3

    @model_validator(mode="after")
    def validate_candidate_references(self) -> DriverAllocationRequest:
        task_ids = [task.task_id for task in self.tasks]
        driver_ids = [driver.driver_id for driver in self.drivers]
        if len(set(task_ids)) != len(task_ids):
            raise ValueError("task IDs must be unique")
        if len(set(driver_ids)) != len(driver_ids):
            raise ValueError("driver IDs must be unique")
        task_set = set(task_ids)
        driver_set = set(driver_ids)
        candidate_pairs: set[tuple[UUID, UUID]] = set()
        for candidate in self.candidates:
            if candidate.task_id not in task_set or candidate.driver_id not in driver_set:
                raise ValueError("Every candidate must reference a submitted task and driver")
            key = (candidate.task_id, candidate.driver_id)
            if key in candidate_pairs:
                raise ValueError("Duplicate task-driver candidate")
            candidate_pairs.add(key)
        return self


class DriverAssignmentResponseStatus(StrEnum):
    ACCEPTED = "accepted"
    DECLINED = "declined"


class DriverAssignmentResponse(BaseModel):
    status: DriverAssignmentResponseStatus
    note: Annotated[str, Field(max_length=500)] | None = None


class ParcelSearch(BaseModel):
    geometry: dict[str, Any]
    minimum_area_sq_m: Annotated[float, Field(gt=0)] | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 20
    offset: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def validate_geojson_type(self) -> ParcelSearch:
        if self.geometry.get("type") not in {"Polygon", "MultiPolygon"}:
            raise ValueError("geometry must be a GeoJSON Polygon or MultiPolygon")
        if "coordinates" not in self.geometry:
            raise ValueError("geometry must include GeoJSON coordinates")
        return self

class VendorCommitmentCreate(BaseModel):
    farm_id: UUID
    product_id: UUID
    delivery_date: date
    requested_quantity: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3)]
    unit: Annotated[str, Field(min_length=1, max_length=24)]
    ready_by: datetime

    @model_validator(mode="after")
    def validate_ready_by(self) -> VendorCommitmentCreate:
        if self.ready_by.tzinfo is None:
            raise ValueError("ready_by must include a timezone")
        return self


class VendorCommitmentStatus(StrEnum):
    CONFIRMED = "confirmed"
    SHORTFALL = "shortfall"
    REJECTED = "rejected"


class VendorCommitmentResponse(BaseModel):
    status: VendorCommitmentStatus
    confirmed_quantity: Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=3)] | None = None
    ready_at: datetime | None = None
    note: Annotated[str, Field(max_length=500)] | None = None

    @model_validator(mode="after")
    def validate_response(self) -> VendorCommitmentResponse:
        if self.status in {VendorCommitmentStatus.CONFIRMED, VendorCommitmentStatus.SHORTFALL}:
            if self.confirmed_quantity is None or self.ready_at is None:
                raise ValueError("confirmed quantity and timezone-aware ready_at are required")
            if self.ready_at.tzinfo is None:
                raise ValueError("ready_at must include a timezone")
        return self


class DriverEventType(StrEnum):
    ARRIVED = "arrived"
    PICKED_UP = "picked_up"
    DELIVERED = "delivered"
    FAILED = "failed"
    QUALITY_REJECTED = "quality_rejected"


class DriverEventCreate(BaseModel):
    event_type: DriverEventType
    occurred_at: datetime
    latitude: Annotated[float, Field(ge=-90, le=90)] | None = None
    longitude: Annotated[float, Field(ge=-180, le=180)] | None = None
    note: Annotated[str, Field(max_length=500)] | None = None

    @model_validator(mode="after")
    def validate_event(self) -> DriverEventCreate:
        if self.occurred_at.tzinfo is None:
            raise ValueError("occurred_at must include a timezone")
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude and longitude must be supplied together")
        return self


def canonical_order_payload(payload: OrderCreate) -> str:
    normalized = payload.model_dump(mode="json")
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"))
````

## File: app/ui.py
````python
"""Compact server-rendered role UI. Local OTP delivery is console-only in development."""
from __future__ import annotations

import hashlib
import hmac
import asyncio
import smtplib
import urllib.parse
import urllib.request
from email.message import EmailMessage
import json
import html
import logging
import math
import os
import re
import secrets
from decimal import Decimal, InvalidOperation
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
from app.driver_allocation import (
    ensure_driver_profile,
    release_driver_capacity_for_order,
    respond_to_assignment_atomic,
)
from app.fulfillment import quote_basket, queue_order_route, release_order_offers
from app.geocoding import geocode_address, reverse_geocode_point
from app.cache import delete_keys, get_json, set_json
from app.payments import PaymentProviderError, create_razorpay_order, fetch_razorpay_payment, razorpay_configured, razorpay_key_id, verify_checkout_signature
from app.schemas import PlanningJobCreate
from fastapi import APIRouter, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

log = logging.getLogger("fresh_produce_ui")
router = APIRouter()


def otp_digest(code: str) -> str:
    pepper = os.getenv("SESSION_SECRET") or os.getenv("API_KEY") or "local-development-only"
    return hmac.new(pepper.encode(), code.encode(), hashlib.sha256).hexdigest()


def is_image(content_type: str, data: bytes) -> bool:
    return (
        content_type == "image/jpeg" and data.startswith(b"\xff\xd8\xff")
        or content_type == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n")
        or content_type == "image/webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    )


def valid_quantity(value: Decimal, allow_zero: bool = False) -> bool:
    minimum = Decimal("0") if allow_zero else Decimal("0.001")
    return value.is_finite() and value >= minimum and value.as_tuple().exponent >= -3 and value.adjusted() < 9


def parse_farmer_product_form(form: Any) -> tuple[str, str, str, Decimal, Decimal, date]:
    name = str(form.get("name", "")).strip()[:120]
    category = str(form.get("category", "")).strip()[:80]
    unit = str(form.get("unit", "kg")).strip()[:24]
    if not name:
        raise HTTPException(422, "Enter a product name")
    if not category:
        raise HTTPException(422, "Enter a product category")
    if not unit:
        raise HTTPException(422, "Enter a unit such as kg or bunch")

    try:
        quantity = Decimal(str(form.get("quantity", "")).strip())
    except (InvalidOperation, ValueError):
        raise HTTPException(422, "Available quantity must be a number") from None
    if not valid_quantity(quantity):
        raise HTTPException(422, "Available quantity must be at least 0.001 with no more than 3 decimal places")

    try:
        price = Decimal(str(form.get("price", "")).strip())
    except (InvalidOperation, ValueError):
        raise HTTPException(422, "Price per unit must be a number") from None
    if not price.is_finite() or price <= 0 or price > Decimal("100000") or price.as_tuple().exponent < -2:
        raise HTTPException(422, "Price per unit must be greater than ₹0 and no more than ₹100,000, with up to 2 decimal places")

    try:
        harvest = date.fromisoformat(str(form.get("harvest_date", "")).strip())
    except ValueError:
        raise HTTPException(422, "Choose a valid harvest date") from None
    if harvest < date.today():
        raise HTTPException(422, "Harvest date cannot be before today")
    return name, category, unit, quantity, price, harvest


def esc(value) -> str:
    return html.escape(str(value if value is not None else ""))


def workspace_url(request: Request, role: str) -> str | None:
    setting = f"{role.upper()}_WORKSPACE_URL"
    configured = os.getenv(setting, "").strip()
    if configured:
        parsed = urllib.parse.urlsplit(configured)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise RuntimeError(f"{setting} must be an absolute http(s) URL")
        if os.getenv("APP_ENV") == "production" and parsed.scheme != "https":
            raise RuntimeError(f"{setting} must use https when APP_ENV=production")
        return parsed._replace(path="/ui", query="", fragment="").geturl()

    hostname = (request.url.hostname or "").lower()
    if hostname == "localhost" or hostname.endswith(".localhost") or hostname == "127.0.0.1":
        port = f":{request.url.port}" if request.url.port else ""
        return f"{request.url.scheme}://{role}.localhost{port}/ui"
    return None


def workspace_links(request: Request, roles: list[str]) -> str:
    links = []
    for role in roles:
        url = workspace_url(request, role)
        if url:
            label = {"customer": "customer", "farmer": "farmer", "driver": "delivery agent"}.get(role, role)
            links.append(
                f'<a class="secondary" target="_blank" rel="noopener noreferrer" '
                f'href="{esc(url)}">Open {label} workspace in a new tab ↗</a>'
            )
    return '<div class="workspace-links">' + "".join(links) + "</div>" if links else ""


def page(title: str, body: str, user: dict | None = None, notice: str = "", cart_count: int = 0) -> HTMLResponse:
    if user:
        dashboard_only = user["role"] != "customer"
        identity = f'<span class="identity">{esc(user["full_name"])} <small>{esc(user["role"])}</small></span>'
        if not dashboard_only:
            identity += '<a class="nav-button" href="/ui/dashboard">My dashboard</a>'
        identity += f'<form method="post" action="/ui/logout"><input type="hidden" name="csrf" value="{esc(user["csrf"])}"><button class="nav-button light">Sign out</button></form>'
        session_switch = user.get("workspace_session_links", "")
        brand_url = "/ui/dashboard" if dashboard_only else "/ui"
        if dashboard_only:
            navigation = '<nav class="role-dashboard"><a href="/ui/dashboard">Dashboard</a></nav>'
            cart_link = ""
        else:
            navigation = '<nav><a href="/ui">Home</a><a href="/ui#categories">Categories</a><a href="/ui#shop">Shop</a><a href="/ui#how">How it works</a></nav>'
            cart_link = f'<a class="cart-link" id="cart-link" href="/ui/cart">Cart <b id="cart-count">{cart_count}</b></a>'
    else:
        identity = '<a class="nav-button light" href="/ui/login">Sign in</a>'
        session_switch = ""
        brand_url = "/ui"
        navigation = '<nav><a href="/ui">Home</a><a href="/ui#categories">Categories</a><a href="/ui#shop">Shop</a><a href="/ui#how">How it works</a></nav>'
        cart_link = f'<a class="cart-link" id="cart-link" href="/ui/cart">Cart <b id="cart-count">{cart_count}</b></a>'
    nav = f'''<header class="site-header"><a class="brand" href="{brand_url}"><span class="brand-mark">♧</span><span><b>FarmFresh</b><small>Good food. Good life.</small></span></a>{navigation}<div class="header-actions">{cart_link}{identity}</div></header>'''
    message = f'<div class="notice">{esc(notice)}</div>' if notice else ""
    tracking_css = """
.order-tracking-page{max-width:1120px;margin:12px auto}.tracking-layout{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,.95fr);gap:18px;align-items:start}.tracking-summary,.tracking-side{min-width:0}.tracking-summary section,.tracking-side section{margin:0 0 16px}.tracking-id{display:inline-block;padding:6px 10px;border-radius:20px;background:#eef5e8;color:var(--green);font:600 12px ui-monospace,monospace;overflow-wrap:anywhere}.tracking-items{list-style:none;padding:0;margin:12px 0}.tracking-items li{display:flex;justify-content:space-between;gap:14px;padding:10px 0;border-bottom:1px solid var(--line)}.tracking-money{display:grid;gap:7px}.tracking-money div{display:flex;justify-content:space-between;gap:14px}.tracking-money .grand-total{border-top:1px solid var(--line);padding-top:10px;font-weight:750;color:var(--green)}.tracking-live{border:1px solid #dfe9d7;border-radius:14px;background:linear-gradient(145deg,#fbfcf8,#f0f5e9);padding:22px;min-height:220px}.tracking-live h2{margin-top:0;font-size:23px}.tracking-live p{color:#5d6e5f}.tracking-retry{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:12px}.tracking-retry button{margin:0}.tracking-error{color:#8f3829!important}.radar-wrap{display:grid;place-items:center;padding:8px 0 18px}.radar{--radar-size:160px;position:relative;width:var(--radar-size);height:var(--radar-size);border-radius:50%;background:radial-gradient(circle,rgba(46,108,67,.12),rgba(46,108,67,.025) 70%);transition:width .7s ease,height .7s ease}.radar-ring{position:absolute;inset:8%;border:1px solid rgba(46,108,67,.28);border-radius:50%}.radar-ring:nth-child(2){inset:23%;border-color:rgba(46,108,67,.34)}.radar-ring:nth-child(3){inset:39%;border-color:rgba(46,108,67,.42)}.radar-sweep{position:absolute;inset:0;border-radius:50%;background:conic-gradient(from 0deg,transparent 0 72%,rgba(75,139,82,.2) 85%,transparent 100%);animation:radar-scan 4s linear infinite}.radar-center{position:absolute;left:50%;top:50%;width:13px;height:13px;border:3px solid white;border-radius:50%;background:#c96d42;box-shadow:0 0 0 5px rgba(201,109,66,.18);transform:translate(-50%,-50%);animation:marker-pulse 2s ease-in-out infinite}.radar-legend{display:flex;justify-content:center;gap:18px;flex-wrap:wrap;font-size:12px;color:var(--muted)}.legend-dot{display:inline-block;width:10px;height:10px;border-radius:50%;background:#c96d42;margin-right:6px}.radius-note{display:inline-block;padding:7px 10px;border-radius:20px;background:#e8f1e2;color:#315b39;font-size:12px;font-weight:650}.timeline{list-style:none;margin:0;padding:0}.timeline-step{display:grid;grid-template-columns:30px 1fr;gap:12px;position:relative;padding:0 0 20px}.timeline-step:not(:last-child):before{content:"";position:absolute;left:14px;top:30px;bottom:0;width:2px;background:#dfe6dc}.timeline-icon{z-index:1;display:grid;place-items:center;width:30px;height:30px;border-radius:50%;background:#edf0e9;color:#819083;font-size:13px;font-weight:750}.timeline-step.done .timeline-icon{background:#e2efdc;color:#286641}.timeline-step.current .timeline-icon{background:#286641;color:white;box-shadow:0 0 0 4px #e4efe1}.timeline-step h3{margin:2px 0;font-size:14px}.timeline-step p{margin:0;color:var(--muted);font-size:12px}.assigned-driver{border:1px solid #dfebd8;border-radius:11px;padding:14px;margin-top:10px;background:#fff}.tracking-live .assigned-driver h3{margin:0 0 4px;font-size:16px}.tracking-farms li{padding:7px 0;border-bottom:1px solid var(--line);font-size:13px}.tracking-poll-note{font-size:12px;color:var(--muted)}.tracking-link{display:inline-flex;margin-top:8px}.order-summary-title{margin:4px 0 12px}
@keyframes radar-scan{to{transform:rotate(360deg)}}@keyframes marker-pulse{50%{box-shadow:0 0 0 9px rgba(201,109,66,.08)}}
@media(max-width:850px){.tracking-layout{grid-template-columns:1fr}.order-tracking-page{margin-top:0}.tracking-live{min-height:180px}}
@media(max-width:480px){.tracking-live{padding:17px}.tracking-summary section,.tracking-side section{padding:17px}.radar{--radar-size:145px}.tracking-items li{font-size:13px}}
@media(prefers-reduced-motion:reduce){.radar-sweep,.radar-center{animation:none!important}.radar{transition:none!important}*,*::before,*::after{animation-duration:.01ms!important;animation-iteration-count:1!important;transition-duration:.01ms!important;scroll-behavior:auto!important}}
"""
    ops_css = """
.ops-section-nav a[aria-current=page]{background:var(--green);border-color:var(--green);color:#fff}
.ops-dashboard-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px;margin:14px 0}
.ops-dashboard-card{display:flex;flex-direction:column;gap:7px;min-height:110px;padding:20px;border:1px solid var(--line);border-radius:14px;background:#fff;box-shadow:0 6px 24px #1a4c2608;color:var(--ink);transition:transform .18s ease,border-color .18s ease}
.ops-dashboard-card:hover{transform:translateY(-2px);border-color:#a9c5a6}
.ops-dashboard-card b{color:var(--green);font-size:17px}
.ops-dashboard-card span{color:var(--muted);font-size:13px}
"""
    return HTMLResponse(f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#164b2e"><title>{esc(title)} · FarmFresh</title><style>
*{{box-sizing:border-box}}:root{{--green:#154c2e;--green2:#2e6c43;--lime:#d8e7ba;--cream:#f8f8f2;--ink:#21342a;--muted:#718073;--line:#e5e9df}}body{{margin:0;background:var(--cream);color:var(--ink);font:15px/1.55 Inter,ui-sans-serif,system-ui,-apple-system,sans-serif}}a{{color:var(--green);text-decoration:none}}button{{font:inherit;cursor:pointer}}.site-header{{height:76px;background:#fff;display:flex;align-items:center;justify-content:space-between;padding:0 max(24px,calc((100vw - 1220px)/2));border-bottom:1px solid #edf0e9;gap:24px;position:sticky;top:0;z-index:5}}.brand{{display:flex;align-items:center;gap:9px;color:var(--green)}}.brand-mark{{display:grid;place-items:center;width:38px;height:38px;background:#eaf2e2;border-radius:50%;font-size:25px}}.brand b{{display:block;font:700 20px Georgia,serif;letter-spacing:-.3px}}.brand small{{display:block;font-size:10px;color:#67796a;line-height:1}}nav{{display:flex;gap:31px}}nav a{{font-size:13px;color:#39473d}}nav a:hover{{color:var(--green2)}}.header-actions{{display:flex;align-items:center;gap:12px}}.identity{{font-size:12px;text-align:right}}.identity small{{display:block;color:var(--muted)}}.cart-link{{font-size:13px;font-weight:650;padding:9px 13px;border:1px solid var(--line);border-radius:25px;transition:transform .2s ease,background-color .2s ease,border-color .2s ease}}.cart-link b{{display:inline-grid;place-items:center;background:var(--green);color:#fff;border-radius:50%;width:21px;height:21px;margin-left:4px}}@keyframes cartPop{{0%{{transform:scale(.85)}}45%{{transform:scale(1.18);box-shadow:0 0 0 8px rgba(21,76,46,.18)}}75%{{transform:scale(.96)}}100%{{transform:scale(1);box-shadow:0 0 0 0 rgba(21,76,46,0)}}}}@keyframes cartBump{{0%{{transform:scale(1)}}50%{{transform:scale(1.08)}}100%{{transform:scale(1)}}}}.cart-link.cart-pop{{animation:cartPop .55s cubic-bezier(.22,1.4,.36,1);background:#eef6eb;border-color:var(--green)}}.cart-link.cart-bump{{animation:cartBump .28s ease}}.cart-toast{{position:fixed;bottom:24px;right:24px;background:var(--green);color:#fff;padding:11px 16px;border-radius:12px;font-size:13px;font-weight:650;box-shadow:0 10px 26px rgba(21,76,46,.24);opacity:0;transform:translateY(14px) scale(.92);pointer-events:none;transition:opacity .22s ease,transform .25s cubic-bezier(.22,1.4,.36,1);z-index:20}}.cart-toast.show{{opacity:1;transform:translateY(0) scale(1)}}.nav-button,.button,.primary{{display:inline-flex;align-items:center;justify-content:center;gap:8px;border:0;background:var(--green);color:#fff;border-radius:9px;padding:11px 18px;font-weight:650;font-size:13px}}.nav-button.light{{background:#fff;color:var(--green);border:1px solid #d8e1d5}}header form{{margin:0}}main{{max-width:1220px;margin:26px auto 70px;padding:0 24px}}h1,h2,h3{{color:var(--green)}}h1{{font:700 clamp(34px,4vw,56px)/1.04 Georgia,serif;letter-spacing:-1.5px}}h2{{font:700 27px/1.2 Georgia,serif;margin:12px 0}}h3{{font-size:18px}}p{{margin:8px 0}}.muted,small{{color:var(--muted)}}section,.card{{background:#fff;border:1px solid var(--line);border-radius:15px;padding:21px;margin:14px 0;box-shadow:0 6px 24px #1a4c2608}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:16px}}label{{display:block;font-size:13px;font-weight:650;margin:12px 0 5px}}input,select,textarea{{width:100%;padding:12px;border:1px solid #d7dfd4;border-radius:9px;background:#fff;font:inherit}}input[type=checkbox]{{width:auto}}button{{margin-top:10px}}button:not(.nav-button),.primary{{background:var(--green);color:white;border:0;border-radius:9px;padding:12px 17px;font-weight:650}}button:hover,.primary:hover{{background:#27633d}}table{{width:100%;border-collapse:collapse;background:white}}td,th{{padding:11px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}}th{{font-size:12px;color:#5c6d5f}}.notice{{max-width:1170px;margin:18px auto 0;padding:12px 18px;border-radius:10px;background:#e5f2e4;color:var(--green)}}.error{{background:#fff0ed;color:#9b3326;padding:12px;border-radius:9px}}.hero{{display:grid;grid-template-columns:1fr 1fr;min-height:420px;background:#f2f3e9;border-radius:20px;overflow:hidden;margin-top:24px}}.hero-copy{{padding:52px 46px;align-self:center}}.eyebrow{{text-transform:uppercase;letter-spacing:2px;font-size:11px;color:#688047;font-weight:750}}.hero-copy h1{{margin:15px 0;color:#173f27}}.hero-copy p{{max-width:420px;color:#667367;font-size:16px;margin:0 0 22px}}.hero-actions{{display:flex;gap:11px;flex-wrap:wrap}}.secondary{{display:inline-flex;align-items:center;border:1px solid #cad4c6;border-radius:9px;padding:11px 18px;color:var(--green);background:#fff;font-size:13px;font-weight:650}}.hero-photo{{min-height:420px;background:#e5e9da;position:relative}}.hero-photo img{{width:100%;height:100%;position:absolute;inset:0;object-fit:cover}}.hero-note{{position:absolute;bottom:20px;left:20px;background:#fff;padding:12px 16px;border-radius:12px;box-shadow:0 8px 20px #0002;font-weight:650;color:var(--green)}}.trust-row{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;padding:20px 5px;color:#526650;font-size:13px}}.trust-row span{{display:flex;align-items:center;gap:9px}}.section-head{{text-align:center;margin:52px auto 23px}}.section-head .eyebrow{{font-size:10px}}.category-grid{{display:grid;grid-template-columns:repeat(5,1fr);gap:14px}}.category-card{{background:#fff;border:1px solid var(--line);border-radius:14px;overflow:hidden;color:var(--ink);transition:.18s transform}}.category-card:hover,.product-card:hover{{transform:translateY(-3px)}}.category-card img{{width:100%;height:135px;object-fit:cover}}.category-card div{{padding:12px 14px}}.category-card b{{display:block;font-size:13px}}.category-card small{{font-size:11px}}.product-grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:15px}}.product-card{{background:#fff;border:1px solid var(--line);border-radius:14px;overflow:hidden;transition:.18s transform}}.product-card img{{width:100%;height:160px;object-fit:cover;background:#eff3e8}}.product-info{{padding:15px}}.product-info h3{{margin:0;font:700 18px Georgia,serif}}.product-info p{{font-size:12px;color:var(--muted)}}.stock{{display:inline-block;color:#39744a;background:#eef5e8;padding:4px 8px;border-radius:20px;font-size:10px;font-weight:700;margin:5px 0}}.add-row{{display:flex;gap:8px;align-items:center}}.add-row input{{width:74px;padding:9px}}.add-row button{{margin:0;flex:1;padding:10px}}.how-grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}}.how-card{{padding:19px;border-radius:12px;background:#f7f8f2}}.how-card b{{color:var(--green)}}.site-footer{{background:var(--green);color:#eff5e9;padding:26px max(24px,calc((100vw - 1220px)/2));display:flex;justify-content:space-between;font-size:12px}}.form-narrow{{max-width:580px;margin:50px auto}}.form-narrow>section{{padding:30px}}.address-options{{display:flex;gap:10px;align-items:center;flex-wrap:wrap}}.address-options button{{margin:0}}.location-status{{font-size:12px;color:var(--green)}}
.cart-item{{display:flex;justify-content:space-between;gap:12px;align-items:center;border-bottom:1px solid var(--line);padding:14px 0}}.cart-item small{{display:block}}.cart-qty{{display:flex;align-items:center;gap:8px;width:135px}}.cart-qty input{{width:95px}}.sub-check{{font-size:12px;display:flex;align-items:center;gap:6px}}.sub-check input{{width:auto}}.checkout-layout{{display:grid;grid-template-columns:minmax(0,2fr) minmax(230px,1fr);gap:18px}}.checkout-layout aside{{align-self:start;position:sticky;top:95px}}@media(max-width:850px){{nav{{display:none}}.site-header{{padding:0 16px}}.hero{{grid-template-columns:1fr}}.hero-copy{{padding:38px 25px}}.hero-photo{{min-height:290px}}.category-grid{{grid-template-columns:repeat(2,1fr)}}.product-grid{{grid-template-columns:repeat(2,1fr)}}.trust-row{{grid-template-columns:1fr}}.how-grid{{grid-template-columns:1fr}}.checkout-layout{{grid-template-columns:1fr}}.checkout-layout aside{{position:static}}}}@media(max-width:480px){{.identity{{display:none}}main{{padding:0 14px}}.category-grid{{grid-template-columns:1fr 1fr}}.product-grid{{grid-template-columns:1fr 1fr;gap:9px}}.product-card img{{height:120px}}.product-info{{padding:10px}}}}
{tracking_css}{ops_css}.workspace-links{{display:flex;justify-content:center;gap:10px;flex-wrap:wrap;max-width:1220px;margin:12px auto 0;padding:0 24px}}.workspace-links a{{font-size:12px;padding:8px 12px}}.ops-heading{{margin:22px 0 14px}}.ops-heading h1{{font-size:40px;margin:4px 0}}.ops-section-nav{{display:flex;gap:8px;flex-wrap:wrap;margin:15px 0 20px}}.ops-section-nav a{{padding:8px 12px;border:1px solid var(--line);border-radius:20px;background:#fff;font-size:12px;font-weight:650}}.ops-status-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px}}.ops-kpi{{display:flex;justify-content:space-between;align-items:center;padding:13px 15px;border:1px solid var(--line);border-radius:12px;background:#fff}}.ops-kpi small{{text-transform:capitalize}}.ops-kpi b{{font-size:22px;color:var(--green)}}.ops-order-head{{display:flex;justify-content:space-between;gap:12px;align-items:flex-start}}.ops-order-head h3{{margin:4px 0}}.ops-order-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:4px 16px}}.ops-order-grid p{{margin:5px 0;overflow-wrap:anywhere}}.ops-details{{margin-top:12px;padding-top:10px;border-top:1px solid var(--line)}}.ops-details summary{{cursor:pointer;color:var(--green);font-weight:700}}.ops-tools{{margin-top:24px}}@media(max-width:850px){{.workspace-links{{margin:8px auto}}nav.role-dashboard{{display:flex;gap:4px}}.site-header{{gap:10px}}}}@media(max-width:480px){{.ops-heading h1{{font-size:32px}}.ops-section-nav{{gap:6px}}.ops-order-head{{display:block}}.site-header{{gap:8px;padding:0 10px}}.role-dashboard a{{font-size:12px;padding:7px}}}}
</style></head><body>{nav}{message}{session_switch}<main>{body}</main><div id="cart-toast" class="cart-toast" role="status" aria-live="polite"></div><footer class="site-footer"><span>FarmFresh · Fresh from local farms</span><span>Good food, delivered with care.</span></footer></body></html>''')


def get_pool(request: Request) -> asyncpg.Pool:
    return request.app.state.db_pool


def csrf_for(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        request.session["csrf"] = token
    return token


def check_csrf(request: Request, form) -> None:
    expected = request.session.get("csrf")
    supplied = form.get("csrf", "")
    if not expected or not secrets.compare_digest(expected, str(supplied)):
        raise HTTPException(403, "Invalid form token; reload and retry")


def login_view(request: Request, notice: str = "") -> HTMLResponse:
    csrf = csrf_for(request)
    csrf_value = esc(csrf)
    error = f'<p class="error" role="alert">{esc(notice)}</p>' if notice else ''
    role_links = workspace_links(request, ["customer", "farmer", "driver"])
    body = f'''<div class="form-narrow"><p class="eyebrow">Your fresh food account</p><h1 style="font-size:38px">Welcome to FarmFresh</h1><p class="muted">Sign in with the email and phone number registered to your account. Phone format: +911234567890.</p>{error}<section><h2>Sign in</h2><form method="post" action="/ui/login"><input type="hidden" name="csrf" value="{csrf_value}"><label>Email</label><input required type="email" name="email"><label>Phone number</label><input required type="tel" name="phone" placeholder="+911234567890"><button class="primary">Continue</button></form><h3>Using different roles in separate tabs?</h3><p class="muted">Open each workspace in its own tab; each workspace keeps a separate sign-in.</p>{role_links}</section><section><h2>Create a customer account</h2><p>Shop produce, place orders, and follow delivery progress.</p><form method="post" action="/ui/register"><input type="hidden" name="csrf" value="{csrf_value}"><input type="hidden" name="role" value="customer"><label>Your name</label><input required name="full_name" maxlength="120"><label>Email</label><input required type="email" name="email"><label>Phone number</label><input required type="tel" name="phone" maxlength="16" placeholder="+911234567890"><button class="primary">Create customer account</button></form></section><section><h2>Join as a farm or delivery partner</h2><p class="muted">Applications are reviewed by FarmFresh operations before the account is activated.</p><details><summary><b>Register as a farmer</b></summary><p class="muted">Register your farm location. Once approved, you can publish produce and manage stock.</p><form method="post" action="/ui/register"><input type="hidden" name="csrf" value="{csrf_value}"><input type="hidden" name="role" value="farmer"><label>Your name</label><input name="full_name" maxlength="120" required><label>Email</label><input type="email" name="email" required><label>Phone number</label><input type="tel" name="phone" maxlength="16" placeholder="+911234567890" required><label>Farm name</label><input name="farm_name" maxlength="160" required><label>Farm address</label><textarea name="farm_address" maxlength="500" required></textarea><p class="muted">Farm pin is required for delivery routing. Enter coordinates or use this device's location.</p><div class="grid"><div><label>Farm latitude</label><input id="farmer_lat" name="latitude" type="number" step="any" min="-90" max="90"></div><div><label>Farm longitude</label><input id="farmer_lon" name="longitude" type="number" step="any" min="-180" max="180"></div></div><button type="button" class="secondary" onclick="fillSignupLocation('farmer_lat','farmer_lon','farmer_location_status')">Use farm's current location</button><span id="farmer_location_status" class="location-status" aria-live="polite"></span><button class="primary">Submit farmer application</button></form></details><details><summary><b>Register as a delivery agent</b></summary><p class="muted">After approval, set or update your dispatch location from the driver dashboard to receive nearby route offers.</p><form method="post" action="/ui/register"><input type="hidden" name="csrf" value="{csrf_value}"><input type="hidden" name="role" value="driver"><label>Your name</label><input name="full_name" maxlength="120" required><label>Email</label><input type="email" name="email" required><label>Phone number</label><input type="tel" name="phone" maxlength="16" placeholder="+911234567890" required><label>Customer display name (optional)</label><input name="customer_display_name" maxlength="80" placeholder="Shown only after you accept a delivery"><p class="muted">You may provide a starting location now, or set it later after approval.</p><div class="grid"><div><label>Latitude (optional)</label><input id="driver_signup_lat" name="latitude" type="number" step="any" min="-90" max="90"></div><div><label>Longitude (optional)</label><input id="driver_signup_lon" name="longitude" type="number" step="any" min="-180" max="180"></div></div><button type="button" class="secondary" onclick="fillSignupLocation('driver_signup_lat','driver_signup_lon','driver_signup_location_status')">Use current location</button><span id="driver_signup_location_status" class="location-status" aria-live="polite"></span><button class="primary">Submit delivery-agent application</button></form></details></section><p class="muted">Platform owner? <a href="/ui/setup">First-time owner setup</a></p><p><a href="/ui">← Continue browsing</a></p></div><script>function fillSignupLocation(latId,lonId,statusId){{const s=document.getElementById(statusId);if(!navigator.geolocation){{s.textContent="This browser cannot read your location. Enter coordinates instead.";return}}if(!window.isSecureContext){{s.textContent="Browser location needs HTTPS (localhost works during development).";return}}s.textContent="Waiting for location permission…";navigator.geolocation.getCurrentPosition(p=>{{document.getElementById(latId).value=p.coords.latitude.toFixed(6);document.getElementById(lonId).value=p.coords.longitude.toFixed(6);s.textContent="Location filled in."}},e=>{{s.textContent=e.code===1?"Location permission denied. Enter coordinates instead.":"Location unavailable. Try again or enter coordinates."}},{{timeout:20000,maximumAge:60000,enableHighAccuracy:true}})}}</script>'''
    return page("Sign in", body, cart_count=len(request.session.get("cart", {})))


async def issue_challenge(request: Request, user_id: UUID) -> None:
    if os.getenv("APP_ENV") == "production" and not os.getenv("SESSION_SECRET"):
        raise HTTPException(503, "Configure SESSION_SECRET before enabling production sign-in")
    code = f"{secrets.randbelow(1_000_000):06d}"
    pool = get_pool(request)
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM login_challenges WHERE created_at < now()-interval '30 days'")
        recent = await conn.fetchval("SELECT count(*) FROM login_challenges WHERE user_id=$1 AND created_at>now()-interval '10 minutes'", user_id)
        had_wrong_code = await conn.fetchval("SELECT EXISTS(SELECT 1 FROM login_challenges WHERE user_id=$1 AND created_at>now()-interval '10 minutes' AND attempts>0)", user_id)
        # Wrong-code recovery bypasses the normal resend threshold, including
        # after replacement codes. A higher hard cap still limits provider abuse.
        if recent >= 10 or (recent >= 3 and not had_wrong_code):
            raise HTTPException(429, "Too many login codes requested. Wait ten minutes and try again.")
        await conn.execute("UPDATE login_challenges SET consumed_at=now() WHERE user_id=$1 AND consumed_at IS NULL", user_id)
        await conn.execute("INSERT INTO login_challenges(user_id,code_hash,expires_at) VALUES($1,$2,now()+interval '10 minutes')", user_id, otp_digest(code))
    user = await pool.fetchrow("SELECT email,phone FROM platform_users WHERE id=$1", user_id)
    smtp_host = os.getenv("SMTP_HOST")
    twilio_sid = os.getenv("TWILIO_ACCOUNT_SID")
    if smtp_host and twilio_sid and os.getenv("SMTP_FROM") and os.getenv("TWILIO_AUTH_TOKEN") and os.getenv("TWILIO_FROM"):
        try:
            await asyncio.to_thread(_deliver_codes, user["email"], user["phone"], code)
        except Exception as exc:
            log.warning("Login code delivery failed (%s)", type(exc).__name__)
            if os.getenv("APP_ENV", "development") == "development":
                # Keep the just-created challenge active: the code printed below
                # is the development fallback the user must be able to verify.
                log.warning("LOCAL DEVELOPMENT OTP for user %s: %s (valid 10 minutes)", user_id, code)
            else:
                async with pool.acquire() as conn:
                    await conn.execute("UPDATE login_challenges SET consumed_at=now() WHERE user_id=$1 AND consumed_at IS NULL", user_id)
                raise HTTPException(503, "Could not send the sign-in code. Check the SMTP and SMS provider settings, then retry.") from exc
    elif os.getenv("APP_ENV", "development") == "development":
        log.warning("LOCAL DEVELOPMENT OTP for user %s: %s (valid 10 minutes)", user_id, code)
    else:
        async with pool.acquire() as conn:
            await conn.execute("UPDATE login_challenges SET consumed_at=now() WHERE user_id=$1 AND consumed_at IS NULL", user_id)
        raise HTTPException(503, "Configure SMTP and SMS credentials before enabling sign-in outside development")
    request.session["pending_user"] = str(user_id)


def _deliver_codes(email: str, phone: str, code: str) -> None:
    message = EmailMessage()
    message["Subject"] = "Fresh Produce sign-in code"
    message["From"] = os.environ["SMTP_FROM"]
    message["To"] = email
    message.set_content(f"Your Fresh Produce sign-in code is {code}. It expires in 10 minutes.")
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "587")), timeout=10) as client:
        client.starttls()
        if os.getenv("SMTP_USERNAME"):
            client.login(os.environ["SMTP_USERNAME"], os.environ["SMTP_PASSWORD"])
        client.send_message(message)
    data = urllib.parse.urlencode({"To": phone, "From": os.environ["TWILIO_FROM"], "Body": f"Fresh Produce sign-in code: {code}. Expires in 10 minutes."}).encode()
    req = urllib.request.Request(f"https://api.twilio.com/2010-04-01/Accounts/{os.environ['TWILIO_ACCOUNT_SID']}/Messages.json", data=data)
    import base64
    auth = base64.b64encode(f"{os.environ['TWILIO_ACCOUNT_SID']}:{os.environ['TWILIO_AUTH_TOKEN']}".encode()).decode()
    req.add_header("Authorization", f"Basic {auth}")
    with urllib.request.urlopen(req, timeout=10) as response:
        if response.status >= 300:
            raise RuntimeError("SMS provider rejected the login code")


def code_view(request: Request, message: str = "Enter the six-digit code printed in the API server terminal.") -> HTMLResponse:
    csrf = csrf_for(request)
    resend = '<form method="post" action="/ui/resend-code"><input type="hidden" name="csrf" value="' + esc(csrf) + '"><button class="secondary" type="submit">Send me a new code</button></form>' if request.session.get("pending_user") else ''
    return page("Verify sign-in", f'''<h1>Verify your sign-in</h1><section><p>{esc(message)}</p><form method="post" action="/ui/verify"><input type="hidden" name="csrf" value="{esc(csrf)}"><label>One-time code</label><input required name="code" inputmode="numeric" pattern="[0-9]{{6}}" maxlength="6"><button>Verify and continue</button></form>{resend}<p class="muted">Code expires after 10 minutes.</p></section>''')


@router.post("/ui/resend-code")
async def resend_login_code(request: Request):
    form = await request.form(); check_csrf(request, form)
    pending_user = request.session.get("pending_user")
    if not pending_user:
        return login_view(request, "Your sign-in session expired. Enter your email and phone to start again.")
    try:
        user_id = UUID(str(pending_user))
    except ValueError:
        request.session.pop("pending_user", None)
        return login_view(request, "Your sign-in session expired. Enter your email and phone to start again.")
    await issue_challenge(request, user_id)
    return code_view(request, "A new sign-in code was sent. Use the newest code; previous codes no longer work.")


@router.get("/ui", response_class=HTMLResponse)
async def home(request: Request):
    user=await current_user(request)
    cache=request.app.state.cache
    products=await get_json(cache,"catalog:home:v1")
    if products is None:
        async with get_pool(request).acquire() as conn:
            rows=await conn.fetch("""SELECT p.id,p.name,p.category,p.default_unit,
            coalesce(sum(o.available_quantity) FILTER(WHERE o.status='available' AND o.harvest_date>=CURRENT_DATE AND EXISTS(SELECT 1 FROM platform_users u WHERE u.farm_id=o.farm_id AND u.role IN ('farmer','vendor') AND u.is_active)),0)::numeric stock,
            min(o.unit_price_paise) FILTER(WHERE o.status='available' AND o.harvest_date>=CURRENT_DATE AND o.available_quantity>0 AND EXISTS(SELECT 1 FROM platform_users u WHERE u.farm_id=o.farm_id AND u.role IN ('farmer','vendor') AND u.is_active)) price_paise,
            (SELECT fp.id FROM produce_offers po JOIN farm_photos fp ON fp.farm_id=po.farm_id WHERE po.product_id=p.id AND po.status='available' ORDER BY fp.created_at DESC LIMIT 1) photo_id
            FROM products p LEFT JOIN produce_offers o ON o.product_id=p.id WHERE p.status='active' GROUP BY p.id ORDER BY p.name LIMIT 16""")
        products=[dict(row) for row in rows]
        await set_json(cache,"catalog:home:v1",products,20)
    csrf=csrf_for(request)
    def asset(category):
        category=str(category or '').lower()
        if any(word in category for word in ('fruit','apple','berry')): return 'fruits.jpg'
        if any(word in category for word in ('dairy','egg','milk')): return 'dairy.jpg'
        if any(word in category for word in ('grain','pulse','rice','wheat')): return 'grains.jpg'
        if any(word in category for word in ('pantry','oil','spice')): return 'pantry.jpg'
        return 'vegetables.jpg'
    categories=[('Vegetables','Fresh from the soil','vegetables.jpg'),('Fruits','Sweet & seasonal','fruits.jpg'),('Dairy & Eggs','Farm fresh','dairy.jpg'),('Grains & Pulses','Everyday goodness','grains.jpg'),('Pantry Staples','Kitchen essentials','pantry.jpg')]
    category_cards=''.join(f'<a class="category-card" href="#shop"><img src="/ui-assets/images/{img}" alt="{esc(name)}"><div><b>{esc(name)}</b><small>{esc(sub)}</small></div></a>' for name,sub,img in categories)
    product_cards=''
    for p in products:
        img=f'/ui/photos/{esc(p["photo_id"])}' if p['photo_id'] else f'/ui-assets/images/{asset(p["category"])}'
        stock=float(p['stock'] or 0)
        stock_badge=f'<span class="stock">{stock:g} {esc(p["default_unit"])} available</span>' if stock>0 else '<span class="stock">Ask your local farm</span>'
        price=f'<p class="price">From ₹{int(p["price_paise"])/100:.2f} / {esc(p["default_unit"])}</p>' if p['price_paise'] is not None else '<p class="price">Price confirmed by farm</p>'
        product_cards+=f'''<article class="product-card"><img src="{img}" alt="Fresh {esc(p["name"])}"><div class="product-info"><small>{esc(p["category"])}</small><h3>{esc(p["name"])}</h3>{price}<p>Freshly sourced · Sold by {esc(p["default_unit"])}</p>{stock_badge}<form class="add-row" method="post" action="/ui/cart/add"><input type="hidden" name="csrf" value="{esc(csrf)}"><input type="hidden" name="product_id" value="{esc(p["id"])}"><input type="number" name="quantity" min="0.001" step="0.001" value="1" aria-label="Quantity"><button type="submit">Add to cart</button></form></div></article>'''
    if not product_cards:
        product_cards='<div class="card"><b>We are setting up the farm shelves.</b><p>Fresh products will show here soon.</p></div>'
    cart_script = '''<script>
(function(){
  let toastTimer = null;
  function showToast(msg){
    const toast = document.getElementById('cart-toast');
    if(!toast) return;
    toast.textContent = msg;
    toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove('show'), 2200);
  }
  function animateCart(isFirst){
    const link = document.getElementById('cart-link');
    if(!link) return;
    link.classList.remove('cart-pop', 'cart-bump');
    void link.offsetWidth;
    link.classList.add(isFirst ? 'cart-pop' : 'cart-bump');
  }
  document.querySelectorAll('form.add-row').forEach(form => {
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const btn = form.querySelector('button');
      const countEl = document.getElementById('cart-count');
      const prevCount = parseInt(countEl ? countEl.textContent : '0', 10) || 0;
      const origText = btn ? btn.textContent : '';
      if(btn){ btn.disabled = true; btn.textContent = 'Adding...'; }
      try {
        const res = await fetch('/ui/cart/add', {
          method: 'POST',
          body: new FormData(form),
          headers: { 'X-Requested-With': 'fetch', 'Accept': 'application/json' }
        });
        const data = await res.json().catch(() => ({}));
        if(!res.ok){
          showToast(data.detail || 'Could not add item to cart');
          if(btn){ btn.disabled = false; btn.textContent = origText; }
          return;
        }
        const nextCount = Number(data.cart_count || 0);
        if(countEl) countEl.textContent = String(nextCount);
        const isFirst = prevCount === 0 && nextCount > 0;
        animateCart(isFirst);
        showToast(isFirst ? 'Added first item to cart!' : 'Added to cart');
        if(btn){
          btn.textContent = 'Added ✓';
          setTimeout(() => { btn.disabled = false; btn.textContent = origText; }, 900);
        }
      } catch (_err) {
        showToast('Network error; please try again');
        if(btn){ btn.disabled = false; btn.textContent = origText; }
      }
    });
  });
})();
</script>'''
    body=f'''<section class="hero"><div class="hero-copy"><span class="eyebrow">Good food, closer to home</span><h1>Farm fresh.<br>Feel good.</h1><p>Seasonal produce from local farms, brought to your doorstep with care.</p><div class="hero-actions"><a class="primary" href="#shop">Shop fresh <span>→</span></a><a class="secondary" href="#categories">Explore categories</a></div><div class="trust-row"><span>🌿 Fresh from farms</span><span>🚚 Planned for your area</span><span>♻️ Thoughtfully sourced</span></div></div><div class="hero-photo"><img src="/ui-assets/images/produce-hero.jpg" alt="A colorful selection of fresh vegetables"><div class="hero-note">🌱 Picked with care</div></div></section><section id="categories"><div class="section-head"><span class="eyebrow">Shop by category</span><h2>Good things, grown nearby</h2><p class="muted">Choose what sounds good today.</p></div><div class="category-grid">{category_cards}</div></section><section id="shop"><div class="section-head"><span class="eyebrow">From local farms</span><h2>Fresh picks for your table</h2><p class="muted">Add what you need. Sign in when you are ready to order.</p></div><div class="product-grid">{product_cards}</div></section><section id="how"><div class="section-head"><span class="eyebrow">Simple from start to doorstep</span><h2>How FarmFresh works</h2></div><div class="how-grid"><div class="how-card"><b>1 · Pick your fresh food</b><p>Browse produce available through local farms.</p></div><div class="how-card"><b>2 · Add your delivery place</b><p>Share your location or enter an address and landmark.</p></div><div class="how-card"><b>3 · We plan the delivery</b><p>Our team coordinates farm supply and delivery routes.</p></div></div></section>{cart_script}'''
    count=len(request.session.get('cart',{}))
    return page("Farm fresh delivered",body,user,cart_count=count)


def session_cart(request: Request) -> dict[str, str]:
    cart=request.session.get('cart',{})
    return cart if isinstance(cart,dict) else {}


@router.post("/ui/cart/add")
async def cart_add(request: Request):
    form=await request.form(); check_csrf(request,form)
    try:
        product=UUID(str(form['product_id'])); quantity=Decimal(str(form['quantity']))
    except Exception: raise HTTPException(422,'Choose a valid product and quantity')
    if not valid_quantity(quantity): raise HTTPException(422,'Quantity must be positive and up to three decimal places')
    async with get_pool(request).acquire() as conn:
        exists=await conn.fetchval("SELECT EXISTS(SELECT 1 FROM products WHERE id=$1 AND status='active')",product)
    if not exists: raise HTTPException(404,'Product not found')
    cart=session_cart(request)
    key=str(product)
    new_quantity=Decimal(cart.get(key,'0'))+quantity
    if key not in cart and len(cart)>=20: raise HTTPException(422,'Your cart can contain up to 20 products')
    if not valid_quantity(new_quantity): raise HTTPException(422,'That quantity is too large')
    cart[key]=str(new_quantity); request.session['cart']=cart
    if request.headers.get('x-requested-with') == 'fetch' or 'application/json' in request.headers.get('accept', ''):
        return JSONResponse({'ok': True, 'cart_count': len(cart), 'item_quantity': cart[key]})
    return RedirectResponse('/ui#shop',303)


@router.get("/ui/cart",response_class=HTMLResponse)
async def cart_page(request: Request):
    user=await current_user(request); cart=session_cart(request); csrf=csrf_for(request)
    rows=[]
    if cart:
        async with get_pool(request).acquire() as conn:
            rows=await conn.fetch("SELECT id,name,default_unit FROM products WHERE id=ANY($1::uuid[]) AND status='active' ORDER BY name",[UUID(k) for k in cart])
    inputs=''.join(f'<div class="cart-item"><div><b>{esc(p["name"])}</b><small> · {esc(p["default_unit"])}</small></div><div class="cart-qty"><input aria-label="{esc(p["name"])} quantity" type="number" name="qty_{esc(p["id"])}" min="0" step="0.001" value="{esc(cart.get(str(p["id"]),"0"))}"><span>{esc(p["default_unit"])}</span></div></div>' for p in rows)
    if not rows:
        body='<div class="form-narrow"><section><h1 style="font-size:38px">Your cart is empty</h1><p class="muted">Add something fresh from the shop.</p><a class="primary" href="/ui#shop">Browse produce</a></section></div>'
    else:
        body=f'''<div class="form-narrow"><span class="eyebrow">Your selections</span><h1 style="font-size:40px">Shopping cart</h1><section><form method="post" action="/ui/cart/update"><input type="hidden" name="csrf" value="{esc(csrf)}">{inputs}<button class="secondary">Update quantities</button></form><p class="muted">Prices are confirmed by the platform after farm sourcing.</p><div class="hero-actions"><a class="secondary" href="/ui#shop">Continue shopping</a><a class="primary" href="/ui/checkout">Continue to delivery →</a></div></section></div>'''
    return page('Your cart',body,user,cart_count=len(cart))


@router.post("/ui/cart/update")
async def cart_update(request: Request):
    form=await request.form(); check_csrf(request,form); updated={}
    for product_id in session_cart(request):
        value=str(form.get(f'qty_{product_id}','0')).strip()
        try: qty=Decimal(value)
        except InvalidOperation: raise HTTPException(422,'Enter valid quantities')
        if qty==0: continue
        if not valid_quantity(qty): raise HTTPException(422,'Quantity must be positive and up to three decimal places')
        updated[product_id]=str(qty)
    request.session['cart']=updated
    return RedirectResponse('/ui/cart',303)


@router.get("/ui/checkout",response_class=HTMLResponse)
async def checkout(request: Request, notice: str = ""):
    user=await current_user(request)
    if not user:
        request.session['after_login']='checkout'
        return login_view(request,'Sign in or create a customer account to finish your order. Your cart will be kept.')
    if user['role']!='customer': return RedirectResponse('/ui/dashboard?notice=Customer+account+needed+to+checkout',303)
    cart=session_cart(request)
    if not cart: return RedirectResponse('/ui/cart',303)
    async with get_pool(request).acquire() as conn:
        products=await conn.fetch("SELECT id,name,default_unit FROM products WHERE id=ANY($1::uuid[]) AND status='active' ORDER BY name",[UUID(k) for k in cart])
    lines=''.join(f'<div class="cart-item"><div><b>{esc(p["name"])}</b><small> · {esc(cart.get(str(p["id"])))} {esc(p["default_unit"])}</small></div><input type="hidden" name="qty_{esc(p["id"])}" value="{esc(cart.get(str(p["id"])))}"><label class="sub-check"><input type="checkbox" name="substitute_{esc(p["id"])}"> Allow a similar replacement</label></div>' for p in products)
    csrf=esc(csrf_for(request))
    online_option='<option value="razorpay">Card / UPI (Razorpay)</option>' if razorpay_configured() else ''
    online_note='Online payment opens securely through Razorpay when your driver starts delivery.' if online_option else 'Online payment is unavailable until Razorpay credentials are configured.'
    body='''<div class="checkout-layout"><div><span class="eyebrow">Almost there</span><h1 style="font-size:40px">Where should we bring it?</h1><section><form method="post" action="/ui/customer/order"><input type="hidden" name="csrf" value="__CSRF__"><input type="hidden" id="latitude" name="lat"><input type="hidden" id="longitude" name="lon"><label>Delivery address or landmark</label><textarea id="delivery_address" name="delivery_address" rows="3" placeholder="Building, street, area, city, postal code or landmark"></textarea><div class="address-options"><button type="button" class="secondary" onclick="resolveAddress()">Find address</button><button type="button" class="secondary" onclick="useMyLocation()">◎ Use my current location</button><span id="location_status" class="location-status" aria-live="polite">Enter an address and choose Find address, or share your current location.</span></div><p class="muted">Delivery time is planned from farm availability and route planning.</p><div id="basket_estimate" class="card muted" aria-live="polite">Add a delivery location to see an estimated total and arrival time.</div><label>Payment method</label><select name="payment_method" required><option value="cash_on_delivery">Cash on delivery</option>__ONLINE_OPTION__</select><p class="muted">__ONLINE_NOTE__ Cash collection will be confirmed after delivery.</p><h3>Your items</h3>__LINES__<button class="primary" type="submit">Place my order</button></form></section></div><aside class="card"><h2>Good choice.</h2><p>We’ll ask nearby vendors to confirm the items, then build the route and offer it to a driver.</p><a href="/ui/cart">Edit your cart</a></aside></div><script>
const addressField=document.getElementById('delivery_address'),latField=document.getElementById('latitude'),lonField=document.getElementById('longitude'),locationStatus=document.getElementById('location_status'),estimateBox=document.getElementById('basket_estimate'),csrfToken=document.querySelector('input[name="csrf"]').value;
let resolvedAddress='';
async function updateEstimate(){const lat=latField.value,lon=lonField.value;if(!lat||!lon){estimateBox.textContent='Location found. Add a routable address or pin to estimate delivery.';return}estimateBox.textContent='Calculating your estimate…';try{const r=await fetch('/ui/estimate?lat='+encodeURIComponent(lat)+'&lon='+encodeURIComponent(lon));const q=await r.json();if(!r.ok)throw new Error(q.detail||'Estimate unavailable');const money=n=>'₹'+(n/100).toFixed(2);const rows='Produce: '+money(q.items_paise)+' · Platform fee: '+money(q.platform_fee_paise)+' · Delivery & driver fee: '+money(q.delivery_fee_paise);estimateBox.textContent=rows+(q.total_paise===null?' · Final total after stock and vendor price confirmation.':' · Estimated total: '+money(q.total_paise))+(q.eta_minutes?' · About '+q.eta_minutes+' min if vendors confirm.':'')+' · '+q.provider+(q.missing.length?' · Supply check: '+q.missing.join('; '):'')}catch(e){estimateBox.textContent='Estimate unavailable: '+e.message}}
async function resolveAddress(){const address=addressField.value.trim();if(!address){locationStatus.textContent='Enter a complete address first.';addressField.focus();return}locationStatus.textContent='Finding that address…';const data=new URLSearchParams({address,csrf:csrfToken});try{const r=await fetch('/ui/location/resolve',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:data});const result=await r.json();if(!r.ok)throw new Error(result.detail||'Address lookup failed');latField.value=result.latitude;lonField.value=result.longitude;resolvedAddress=address;locationStatus.textContent='Address found. Check the pin and estimated total below.';await updateEstimate()}catch(e){latField.value='';lonField.value='';resolvedAddress='';locationStatus.textContent=e.message}}
function useMyLocation(){if(!navigator.geolocation){locationStatus.textContent='This browser does not provide location. Enter your address and choose Find address.';return}if(!window.isSecureContext){locationStatus.textContent='Browser location needs HTTPS. Open this site over HTTPS or use localhost during development.';return}locationStatus.textContent='Waiting for location permission…';navigator.geolocation.getCurrentPosition(async p=>{latField.value=p.coords.latitude;lonField.value=p.coords.longitude;locationStatus.textContent='Location pin added (about '+Math.round(p.coords.accuracy)+' m accuracy). Looking up the street address…';await updateEstimate();try{const data=new URLSearchParams({lat:latField.value,lon:lonField.value,csrf:csrfToken});const r=await fetch('/ui/location/reverse',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:data});const result=await r.json();if(!r.ok)throw new Error(result.detail||'Reverse address lookup unavailable');if(!addressField.value.trim())addressField.value=result.address;locationStatus.textContent='Location and street address found. Add an apartment or landmark if helpful.'}catch(e){locationStatus.textContent='Location pin added. '+e.message+' Add a street address or landmark before ordering.'}},err=>{const messages={1:'Location permission was denied. Allow location in your browser settings, or enter your address.',2:'Your device could not determine its location. Try again outdoors or enter your address.',3:'Location request timed out. Try again or enter your address.'};locationStatus.textContent=messages[err.code]||'Location could not be read. Enter your address instead.'},{enableHighAccuracy:true,timeout:20000,maximumAge:60000})}
addressField.addEventListener('input',()=>{if(resolvedAddress&&addressField.value.trim()!==resolvedAddress){latField.value='';lonField.value='';resolvedAddress='';locationStatus.textContent='Address changed. Choose Find address again to update the delivery pin.'}});
</script>'''.replace('__CSRF__', csrf).replace('__LINES__', lines).replace('__ONLINE_OPTION__',online_option).replace('__ONLINE_NOTE__',online_note)
    return page('Delivery details',body,user,notice=notice,cart_count=len(cart))


@router.get("/ui/estimate")
async def customer_estimate(request: Request, lat: float, lon: float):
    user=await current_user(request)
    if not user or user['role']!='customer': raise HTTPException(401,'Sign in required')
    if not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180:
        raise HTTPException(422,'Invalid location')
    async with get_pool(request).acquire() as conn:
        quote=await quote_basket(conn,session_cart(request),lat,lon)
    return quote


@router.get("/ui/customer/orders/{order_id}/tracking")
async def customer_order_tracking(request: Request, order_id: UUID):
    user=await current_user(request)
    if not user or user['role']!='customer': raise HTTPException(401,'Sign in required')
    async with get_pool(request).acquire() as conn:
        payload=await load_customer_order_tracking(conn,user["id"],order_id)
    if payload is None: raise HTTPException(404,'Order not found')
    if payload["approximate_location"] is None:
        return JSONResponse(
            {"detail":"Approximate live location is not available yet."},
            headers={"Cache-Control":"no-store"},
        )
    return JSONResponse(
        {"approximate_location":payload["approximate_location"]},
        headers={"Cache-Control":"no-store"},
    )


@router.get("/ui/customer/order-progress")
async def customer_orders_progress(request: Request):
    user=await current_user(request)
    if not user or user['role']!='customer': raise HTTPException(401,'Sign in required')
    async with get_pool(request).acquire() as conn:
        orders=await conn.fetch("""SELECT o.id,o.status,o.driver_allocation_status,o.estimated_total_paise,o.items_subtotal_paise,o.platform_fee_paise,
            o.delivery_fee_paise,o.payment_status,o.estimated_delivery_minutes,pj.status planning_status,
            (SELECT dp.customer_display_name FROM driver_task_assignments a
             JOIN route_stops anchor ON anchor.task_id=a.task_id
             JOIN driver_profiles dp ON dp.driver_id=a.driver_id
             WHERE a.status IN ('accepted','completed')
               AND EXISTS(SELECT 1 FROM route_stops rs WHERE rs.planning_job_id=anchor.planning_job_id
                          AND rs.vehicle_id=anchor.vehicle_id AND rs.order_id=o.id AND rs.stop_type='delivery')
             ORDER BY a.created_at DESC LIMIT 1) assigned_driver_name
            FROM orders o LEFT JOIN planning_jobs pj ON pj.id=o.planning_job_id
            WHERE o.customer_id=$1 ORDER BY o.created_at DESC LIMIT 20""",user['id'])
        commitments=[]
        if orders:
            commitments=await conn.fetch("""SELECT vc.order_id,f.name farm_name,p.name product_name,
                vc.requested_quantity,vc.unit,vc.status,vc.confirmed_quantity
                FROM vendor_commitments vc JOIN farms f ON f.id=vc.farm_id JOIN products p ON p.id=vc.product_id
                WHERE vc.order_id=ANY($1::uuid[]) ORDER BY vc.created_at,vc.id""",[o['id'] for o in orders])
    by_order={}
    for row in commitments:
        by_order.setdefault(row['order_id'],[]).append({
            'farm_name':row['farm_name'],'product_name':row['product_name'],
            'requested_quantity':str(row['requested_quantity']),'unit':row['unit'],
            'status':row['status'],'confirmed_quantity':str(row['confirmed_quantity']) if row['confirmed_quantity'] is not None else None,
        })
    result=[]
    for order in orders:
        driver_confirmed = order['driver_allocation_status'] == 'accepted' or order['status'] in {'dispatched', 'delivered'}
        result.append({
            'id':str(order['id']),'status':order['status'],
            'driver_allocation_status':order['driver_allocation_status'],
            'planning_status':order['planning_status'],
            'assigned_driver_name':order['assigned_driver_name'] if driver_confirmed else None,
            'total_paise':int(order['estimated_total_paise']) if order['estimated_total_paise'] is not None else None,
            'items_paise':int(order['items_subtotal_paise']) if order['items_subtotal_paise'] is not None else None,
            'platform_paise':int(order['platform_fee_paise'] or 0) if order['items_subtotal_paise'] is not None else None,
            'delivery_paise':int(order['delivery_fee_paise'] or 0) if order['items_subtotal_paise'] is not None else None,
            'payment_status':order['payment_status'],
            'eta_minutes':order['estimated_delivery_minutes'] if driver_confirmed else None,
            'vendors':by_order.get(order['id'],[]),
        })
    return JSONResponse({'orders':result},headers={'Cache-Control':'no-store'})


async def load_customer_order_tracking(
    connection: asyncpg.Connection,
    customer_id: UUID,
    order_id: UUID,
) -> dict[str, Any] | None:
    order=await connection.fetchrow(
        """
        SELECT o.id,o.status,o.driver_allocation_status,o.driver_eligible_count,
               o.driver_search_radius_m,o.delivery_address,
               o.estimated_total_paise,o.items_subtotal_paise,o.platform_fee_paise,
               o.delivery_fee_paise,o.payment_method,o.payment_status,
               o.estimated_delivery_minutes,o.created_at,
               (o.delivery_point IS NOT NULL) AS has_delivery_location,
               pj.status AS planning_status,
               (SELECT count(DISTINCT rs.vehicle_id)::int FROM route_stops rs
                WHERE rs.planning_job_id=o.planning_job_id AND rs.order_id=o.id
                  AND rs.stop_type='delivery') AS delivery_route_count
        FROM orders o
        LEFT JOIN planning_jobs pj ON pj.id=o.planning_job_id
        WHERE o.id=$1 AND o.customer_id=$2
        """,
        order_id,
        customer_id,
    )
    if not order:
        return None
    items=await connection.fetch(
        """
        SELECT p.name,ol.quantity,ol.unit
        FROM order_lines ol JOIN products p ON p.id=ol.product_id
        WHERE ol.order_id=$1 ORDER BY p.name,ol.id
        """,
        order_id,
    )
    farms=await connection.fetch(
        """
        SELECT f.name AS farm_name,p.name AS product_name,vc.requested_quantity,
               vc.confirmed_quantity,vc.unit,vc.status
        FROM vendor_commitments vc
        JOIN farms f ON f.id=vc.farm_id
        JOIN products p ON p.id=vc.product_id
        WHERE vc.order_id=$1
        ORDER BY vc.created_at,vc.id
        """,
        order_id,
    )
    route_progress=await connection.fetchrow(
        """
        SELECT
            count(*) FILTER (WHERE rs.stop_type='pickup')::int AS pickup_total,
            count(*) FILTER (WHERE rs.stop_type='pickup' AND rs.status='picked_up')::int AS pickup_completed,
            count(*) FILTER (WHERE rs.stop_type='delivery')::int AS delivery_total,
            count(*) FILTER (WHERE rs.stop_type='delivery' AND rs.status='delivered')::int AS delivery_completed,
            (SELECT max(e.occurred_at)
             FROM delivery_events e JOIN route_stops delivered_stop ON delivered_stop.id=e.route_stop_id
             WHERE delivered_stop.order_id=$1 AND e.event_type='delivered') AS delivered_at
        FROM route_stops rs
        WHERE rs.order_id=$1
        """,
        order_id,
    )
    assignments=await connection.fetch(
        """
        SELECT a.status,a.created_at,
               dp.customer_display_name,v.vehicle_type
        FROM driver_task_assignments a
        JOIN route_stops anchor ON anchor.task_id=a.task_id
        LEFT JOIN driver_profiles dp ON dp.driver_id=a.driver_id
        LEFT JOIN vehicles v ON v.id=dp.vehicle_id
        WHERE EXISTS (
            SELECT 1 FROM route_stops delivery_stop
            WHERE delivery_stop.planning_job_id=anchor.planning_job_id
              AND delivery_stop.vehicle_id=anchor.vehicle_id
              AND delivery_stop.order_id=$1
              AND delivery_stop.stop_type='delivery'
        )
        ORDER BY a.created_at,a.id
        """,
        order_id,
    )
    approximate_location=None
    if any(row["status"] in {"accepted","completed"} for row in assignments):
        approximate_location=await connection.fetchrow(
            """
            SELECT ST_Y(l.location::geometry) AS latitude,
                   ST_X(l.location::geometry) AS longitude,l.updated_at
            FROM route_stops delivery_stop
            JOIN route_stops anchor
              ON anchor.planning_job_id=delivery_stop.planning_job_id
             AND anchor.vehicle_id=delivery_stop.vehicle_id
            JOIN driver_task_assignments a
              ON a.task_id=anchor.task_id AND a.status='accepted'
            JOIN driver_live_locations l
              ON l.driver_id=a.driver_id AND l.assignment_id=a.id
            WHERE delivery_stop.order_id=$1 AND delivery_stop.stop_type='delivery'
              AND delivery_stop.status NOT IN ('delivered','failed')
              AND l.updated_at>now()-interval '90 seconds'
            ORDER BY l.updated_at DESC LIMIT 1
            """,
            order_id,
        )
    payload=build_customer_tracking_payload(
        dict(order),
        [dict(row) for row in items],
        [dict(row) for row in farms],
        dict(route_progress),
        [dict(row) for row in assignments],
        dict(approximate_location) if approximate_location else None,
    )
    stage,title,detail=customer_tracking_state(payload)
    payload["stage"]=stage
    payload["message"]=title
    payload["detail"]=detail
    payload["timeline"]=customer_tracking_timeline(payload)
    return payload


@router.get("/ui/customer/orders/{order_id}/status")
async def customer_order_status_api(request: Request, order_id: UUID):
    user=await current_user(request)
    if not user or user["role"]!="customer": raise HTTPException(401,"Sign in required")
    async with get_pool(request).acquire() as conn:
        payload=await load_customer_order_tracking(conn,user["id"],order_id)
    if payload is None: raise HTTPException(404,"Order not found")
    return JSONResponse(payload,headers={"Cache-Control":"no-store"})


def order_status_poll_interval_ms() -> int:
    try:
        configured=int(os.getenv("ORDER_STATUS_POLL_INTERVAL_MS","7000"))
    except ValueError:
        configured=7000
    return max(5000,min(30000,configured))


def render_customer_tracking_timeline(payload: dict[str, Any]) -> str:
    icons={"done":"✓","current":"•","upcoming":"○"}
    return ''.join(
        f'<li class="timeline-step {esc(step["state"])}" data-timeline-step="{esc(step["id"])}" {"aria-current=step" if step["state"]=="current" else ""}>'
        f'<span class="timeline-icon" aria-hidden="true">{icons.get(step["state"],"○")}</span>'
        f'<div><h3>{esc(step["label"])}</h3></div></li>'
        for step in payload["timeline"]
    )


def render_customer_tracking_panel(payload: dict[str, Any]) -> str:
    stage,title,detail=customer_tracking_state(payload)
    search_html=''
    if stage=="searching":
        if payload["route"]["has_delivery_location"]:
            search_html=(
                '<div class="radar-wrap"><div class="radar" role="img" aria-label="Animated search centered on your delivery location">'
                '<span class="radar-ring"></span><span class="radar-ring"></span><span class="radar-ring"></span>'
                '<span class="radar-sweep"></span><span class="radar-center"></span></div>'
                '<div class="radar-legend"><span><i class="legend-dot"></i>Your delivery location</span><span>Searching nearby</span></div></div>'
            )
        else:
            search_html='<p class="radius-note">A delivery location pin is not available yet. The route will be searched when one is confirmed.</p>'
        radius=payload["route"]["search_radius_km"]
        if radius is not None:
            search_html+=f'<p><span class="radius-note">Latest search reached {esc(radius)} km</span></p>'
        count=payload["route"]["eligible_driver_count"]
        if count is not None:
            if count:
                search_html+=f'<p class="muted">Latest search found {esc(count)} eligible delivery partner{"s" if count != 1 else ""}.</p>'
    driver_html=''
    if stage in {"driver_assigned","pickup_in_progress","picked_up"}:
        for driver in payload["assignment"]["drivers"]:
            name=esc(driver["display_name"] or "Your delivery partner")
            vehicle=esc((driver["vehicle_type"] or "").replace("_"," ").title())
            driver_html+=f'<article class="assigned-driver"><h3>{name}</h3>{f"<p>{vehicle}</p>" if vehicle else ""}</article>'
        if payload["eta_minutes"] is not None:
            driver_html+=f'<p class="radius-note">Confirmed estimate: about {esc(payload["eta_minutes"])} minutes</p>'
        driver_html+='<a class="primary tracking-link" href="#live-tracking">Track delivery ↓</a>'
        if payload["approximate_location"]:
            driver_html+='<p class="muted">An approximate live position is available below.</p>'
        else:
            driver_html+='<p class="muted">Live location is not being shared yet. Delivery progress will continue to update here.</p>'
    if stage=="delivered":
        delivered_at=payload["delivery"]["delivered_at"]
        if delivered_at:
            driver_html=f'<p class="radius-note">Delivered at {esc(delivered_at)}</p>'
    progress=''
    delivery=payload["delivery"]
    if delivery["pickup_total"]:
        progress+=f'<p class="muted">Farm pickups completed: {delivery["pickup_completed"]} of {delivery["pickup_total"]}</p>'
    if delivery["delivery_total"]:
        progress+=f'<p class="muted">Delivery stops completed: {delivery["delivery_completed"]} of {delivery["delivery_total"]}</p>'
    return (
        f'<section class="tracking-live" id="assignment-panel" aria-live="polite" aria-atomic="true" data-stage="{esc(stage)}">'
        f'<span class="eyebrow">Live delivery status</span><h2>{esc(title)}</h2><p>{esc(detail)}</p>'
        f'<div class="tracking-dynamic">{search_html}{driver_html}{progress}</div></section>'
    )


def render_customer_tracking_script(payload: dict[str, Any], poll_ms: int) -> str:
    initial_json=json.dumps(payload,ensure_ascii=False,default=str).replace("<","\\u003c").replace(">","\\u003e").replace("&","\\u0026")
    return f'''<script>
(()=>{{
const root=document.querySelector("[data-order-tracking]"),initial={initial_json};
const panel=document.getElementById("assignment-panel"),timeline=document.getElementById("order-timeline");
const pollNote=document.getElementById("tracking-poll-note"),retryButton=document.getElementById("tracking-retry");
const statusUrl=root.dataset.statusUrl,pollInterval={poll_ms};
let timer=null,controller=null,failures=0,stopped=false,polling=false,lastRendered=null,previousSearchRadius=null;
const el=(tag,cls,text)=>{{const n=document.createElement(tag);if(cls)n.className=cls;if(text!==undefined)n.textContent=text;return n}};
function renderRadar(data,host){{
 if(!data.route.has_delivery_location){{host.append(el("p","radius-note","A delivery location pin is not available yet. The route will be searched when one is confirmed."));return}}
 const wrap=el("div","radar-wrap"),radar=el("div","radar");radar.setAttribute("role","img");radar.setAttribute("aria-label","Animated search centered on your delivery location");
 ["radar-ring","radar-ring","radar-ring","radar-sweep","radar-center"].forEach(c=>radar.append(el("span",c)));
 updateRadarSize(data,radar);
 wrap.append(radar);const legend=el("div","radar-legend");legend.append(el("span","", "Your delivery location"),el("span","","Searching nearby"));wrap.append(legend);host.append(wrap)
}}
function updateRadarSize(data,radar){{
 const radius=data.route.search_radius_km;
 if(radius!==null&&radius!==undefined){{const size=Math.max(145,Math.min(220,145+Number(radius)*1.5));radar.style.setProperty("--radar-size",size+"px")}}
}}
function appendSearchDetails(data,dynamic){{
 const radius=data.route.search_radius_km;
 if(radius!==null&&radius!==undefined)dynamic.append(el("p","radius-note","Latest search reached "+radius+" km"));
 const count=data.route.eligible_driver_count;
 if(count!==null&&count!==undefined&&count>0)dynamic.append(el("p","muted","Latest search found "+count+" eligible delivery partner"+(count===1?"":"s")+"."));
}}
function render(data){{
 const signature=JSON.stringify(data);if(signature===lastRendered)return;lastRendered=signature;
 const radius=data.route.search_radius_km;
 const radiusExpanded=data.stage==="searching"&&radius!==null&&radius!==undefined&&previousSearchRadius!==null&&Number(radius)>Number(previousSearchRadius);
 if(radius!==null&&radius!==undefined)previousSearchRadius=Number(radius);
 const detailText=radiusExpanded?"No nearby partner matched the earlier search. We’re checking a wider area now.":data.detail;
 const state=data.stage,detail=el("p","",detailText),sameSearch=state==="searching"&&panel.dataset.stage==="searching";
 let dynamic;
 if(sameSearch){{
  panel.children[1].textContent=data.message;panel.children[2].textContent=detailText;
  dynamic=panel.querySelector(".tracking-dynamic");
  const radarWrap=dynamic.querySelector(".radar-wrap");
  Array.from(dynamic.children).forEach(child=>{{if(child!==radarWrap)child.remove()}});
  if(radarWrap)updateRadarSize(data,radarWrap.querySelector(".radar"));
  else renderRadar(data,dynamic);
  appendSearchDetails(data,dynamic);
 }}else{{
  dynamic=el("div","tracking-dynamic");panel.dataset.stage=state;
  panel.replaceChildren(el("span","eyebrow","Live delivery status"),el("h2","",data.message),detail,dynamic);
  if(state==="searching"){{renderRadar(data,dynamic);appendSearchDetails(data,dynamic)}}
  if(state==="driver_assigned"||state==="pickup_in_progress"||state==="picked_up"){{
   for(const driver of data.assignment.drivers){{
    const card=el("article","assigned-driver"),name=el("h3","",driver.display_name||"Your delivery partner");
    card.append(name);if(driver.vehicle_type)card.append(el("p","",driver.vehicle_type.replace(/_/g," ")));dynamic.append(card)
   }}
   if(data.eta_minutes!==null&&data.eta_minutes!==undefined)dynamic.append(el("p","radius-note","Confirmed estimate: about "+data.eta_minutes+" minutes"));
   const track=el("a","primary tracking-link","Track delivery ↓");track.href="#live-tracking";dynamic.append(track);
   if(data.approximate_location)dynamic.append(el("p","muted","An approximate live position is available below."));
   else dynamic.append(el("p","muted","Live location is not being shared yet. Delivery progress will continue to update here."));
  }}
  if(state==="delivered"&&data.delivery.delivered_at)dynamic.append(el("p","radius-note","Delivered at "+data.delivery.delivered_at));
  if(data.delivery.pickup_total)dynamic.append(el("p","muted","Farm pickups completed: "+data.delivery.pickup_completed+" of "+data.delivery.pickup_total));
  if(data.delivery.delivery_total)dynamic.append(el("p","muted","Delivery stops completed: "+data.delivery.delivery_completed+" of "+data.delivery.delivery_total));
 }}
 for(const step of data.timeline){{
  const item=timeline.querySelector('[data-timeline-step="'+step.id+'"]');if(!item)continue;
  item.className="timeline-step "+step.state;
  if(step.state==="current")item.setAttribute("aria-current","step");else item.removeAttribute("aria-current");
  const icon=item.querySelector(".timeline-icon");if(icon)icon.textContent=step.state==="done"?"✓":step.state==="current"?"•":"○";
  const heading=item.querySelector("h3");if(heading)heading.textContent=step.label
 }}
 updateApproximateLocation(data.approximate_location);
 updateFarmAvailability(data.supply.farms);
 const total=document.getElementById("tracking-total");
 if(total)total.textContent=data.order.total_paise===null?"Price confirmed after vendor response":"₹"+(data.order.total_paise/100).toFixed(2);
 const payment=document.getElementById("payment-status");
 if(payment)payment.textContent=(data.order.payment_method||"Payment").replace(/_/g," ")+" · "+(data.order.payment_status||"pending");
}}
function updateFarmAvailability(farms){{
 const list=document.getElementById("tracking-farms");list.replaceChildren();
 if(!farms.length){{list.append(el("li","muted","Farm confirmations will appear here."));return}}
 for(const farm of farms){{
  const item=el("li"),name=el("b","",farm.farm_name);
  item.append(name,document.createTextNode(" · "+farm.product_name+" · "+farm.quantity+" "+farm.unit+" · "+farm.status.replace(/_/g," ").replace(/\\b\\w/g,c=>c.toUpperCase())));
  list.append(item)
 }}
}}
function updateApproximateLocation(location){{
 const box=document.getElementById("approximate-location");box.replaceChildren();
 if(!location){{box.append(el("p","muted","Approximate live location will appear here after your delivery partner shares it."));return}}
 const p=el("p","muted","Approximate position updated "+new Date(location.updated_at).toLocaleTimeString());
 const map=el("a","secondary","View approximate map");const url=new URL("https://www.openstreetmap.org/");
 url.searchParams.set("mlat",String(location.latitude));url.searchParams.set("mlon",String(location.longitude));
 url.hash="map=13/"+location.latitude+"/"+location.longitude;map.href=url.href;map.target="_blank";map.rel="noopener noreferrer";
 box.append(p,map)
}}
function schedule(delay){{if(stopped)return;clearTimeout(timer);timer=setTimeout(poll,delay)}}
async function poll(){{
 if(stopped||polling)return;if(document.hidden){{schedule(pollInterval);return}}
 polling=true;controller=new AbortController();
 try{{
  const response=await fetch(statusUrl,{{cache:"no-store",signal:controller.signal}});
  const data=await response.json();if(!response.ok)throw new Error(data.detail||"Status update failed");
  failures=0;render(data);pollNote.textContent="Live updates are on.";retryButton.hidden=true;
  if(data.order.status==="delivered"||data.order.status==="cancelled"){{stop();return}}
  schedule(pollInterval)
 }}catch(error){{
  if(error.name==="AbortError")return;failures++;
  pollNote.textContent="We couldn’t refresh your delivery status. Retrying shortly.";
  retryButton.hidden=false;schedule(Math.min(30000,pollInterval*Math.pow(2,Math.min(failures,2))))
 }}finally{{polling=false;controller=null}}
}}
function stop(){{stopped=true;clearTimeout(timer);if(controller)controller.abort();document.removeEventListener("visibilitychange",visibilityChange)}}
function visibilityChange(){{if(document.hidden)clearTimeout(timer);else if(!stopped)poll()}}
retryButton.addEventListener("click",()=>{{clearTimeout(timer);poll()}})
document.addEventListener("visibilitychange",visibilityChange);window.addEventListener("pagehide",stop,{{once:true}});
render(initial);pollNote.textContent="Live updates are on.";poll()
}})();
</script>'''


def render_customer_tracking_page(payload: dict[str, Any]) -> str:
    order=payload["order"]
    items=''.join(
        f'<li><span>{esc(item["name"])}</span><b>{esc(item["quantity"])} {esc(item["unit"])}</b></li>'
        for item in payload["items"]
    ) or '<li class="muted">No line items were recorded.</li>'
    money=lambda amount: "—" if amount is None else f'₹{int(amount)/100:.2f}'
    farms=''.join(
        f'<li><b>{esc(farm["farm_name"])}</b> · {esc(farm["product_name"])} · '
        f'{esc(farm["quantity"])} {esc(farm["unit"])} · {esc(farm["status"].replace("_"," ").title())}</li>'
        for farm in payload["supply"]["farms"]
    ) or '<li class="muted">Farm confirmations will appear here.</li>'
    timeline=render_customer_tracking_timeline(payload)
    panel=render_customer_tracking_panel(payload)
    delivery=payload["delivery"]
    live_location='<p class="muted">Approximate live location will appear here after your delivery partner shares it.</p>'
    if payload["approximate_location"]:
        point=payload["approximate_location"]
        map_url=f'https://www.openstreetmap.org/?mlat={esc(point["latitude"])}&mlon={esc(point["longitude"])}#map=13/{esc(point["latitude"])}/{esc(point["longitude"])}'
        live_location=f'<p class="muted">Approximate position updated {esc(point["updated_at"])}</p><a class="secondary" target="_blank" rel="noopener noreferrer" href="{map_url}">View approximate map</a>'
    poll_ms=order_status_poll_interval_ms()
    script=render_customer_tracking_script(payload,poll_ms)
    return (
        f'<div class="order-tracking-page" data-order-tracking data-status-url="/ui/customer/orders/{esc(order["id"])}/status" data-poll-ms="{poll_ms}">'
        '<div class="section-head"><span class="eyebrow">Order confirmation</span><h1 style="font-size:clamp(34px,4vw,48px)">Your order is in good hands.</h1>'
        f'<p class="muted">Order placed · {esc(order["created_at"])}</p><code class="tracking-id">Order ID {esc(order["id"])}</code></div>'
        '<div class="tracking-layout"><div class="tracking-summary">'
        '<section><span class="eyebrow">Your order</span><h2 class="order-summary-title">Order summary</h2><ul class="tracking-items">'
        +items+'</ul><h3>Delivery address</h3><p>'+esc(order["delivery_address"] or "Address not available")+'</p>'
        '<div class="tracking-money"><div><span>Produce</span><b>'+money(order["items_paise"])+'</b></div>'
        '<div><span>Platform fee</span><b>'+money(order["platform_paise"])+'</b></div>'
        '<div><span>Delivery &amp; driver</span><b>'+money(order["delivery_paise"])+'</b></div>'
        '<div class="grand-total"><span>Total</span><b id="tracking-total">'+money(order["total_paise"])+'</b></div></div>'
        f'<p id="payment-status" class="muted">{esc((order["payment_method"] or "Payment").replace("_"," ").title())} · {esc(order["payment_status"] or "pending")}</p></section>'
        '<section><h2>Farm availability</h2><ul id="tracking-farms" class="tracking-farms">'+farms+'</ul></section></div>'
        '<div class="tracking-side">'+panel+'<section><h2>Order progress</h2><ol id="order-timeline" class="timeline" aria-label="Order progress">'
        +timeline+'</ol><p id="tracking-poll-note" class="tracking-poll-note" role="status" aria-live="polite">Loading the latest status…</p>'
        '<div class="tracking-retry"><button id="tracking-retry" class="secondary" type="button" hidden>Retry status update</button><a class="secondary" href="/ui/dashboard">My orders</a></div></section>'
        '<section id="live-tracking"><h2>Delivery tracking</h2><p class="muted">Driver locations are approximate and appear only after a delivery partner accepts your route.</p>'
        '<div id="approximate-location">'+live_location+'</div>'
        f'<p class="muted">Pickup progress: {delivery["pickup_completed"]} of {delivery["pickup_total"]} · Delivery progress: {delivery["delivery_completed"]} of {delivery["delivery_total"]}</p>'
        '</section></div></div></div>'+script
    )


@router.get("/ui/customer/orders/{order_id}", response_class=HTMLResponse)
async def customer_order_detail(request: Request, order_id: UUID):
    user=await current_user(request)
    if not user or user["role"]!="customer":
        request.session["after_login"]=f"order:{order_id}"
        return login_view(request,"Sign in as the customer who placed this order to view its delivery status.")
    async with get_pool(request).acquire() as conn:
        payload=await load_customer_order_tracking(conn,user["id"],order_id)
    if payload is None: raise HTTPException(404,"Order not found")
    return page("Order tracking",render_customer_tracking_page(payload),user,cart_count=len(session_cart(request)))


@router.get("/ui/login", response_class=HTMLResponse)
async def login(request: Request):
    return login_view(request)


@router.get("/ui/setup", response_class=HTMLResponse)
async def first_owner_setup(request: Request, notice: str = ""):
    """Create the first operations account from the browser, without SQL."""
    pool = get_pool(request)
    if await pool.fetchval("SELECT EXISTS(SELECT 1 FROM platform_users WHERE role='operations')"):
        return RedirectResponse('/ui/login', 303)
    csrf = esc(csrf_for(request))
    key_field = '<label>Owner setup key</label><input name="setup_key" type="password" required>' if os.getenv('APP_ENV') == 'production' else ''
    body = f'''<div class="form-narrow"><span class="eyebrow">First time setup</span><h1 style="font-size:40px">Create your platform owner</h1><p class="muted">This one-time account manages farms, products, and team access.</p>{f'<p class="error">{esc(notice)}</p>' if notice else ''}<section><form method="post" action="/ui/setup"><input type="hidden" name="csrf" value="{csrf}"><label>Your name</label><input name="full_name" maxlength="120" required><label>Email</label><input name="email" type="email" required><label>Phone in international format</label><input name="phone" type="tel" placeholder="+911234567890" required>{key_field}<button>Create owner account</button></form></section><p><a href="/ui">← Back to the shop</a></p></div>'''
    return page('Platform setup', body)


@router.post("/ui/setup")
async def create_first_owner(request: Request):
    form = await request.form(); check_csrf(request, form)
    name = str(form.get('full_name', '')).strip()[:120]
    email = str(form.get('email', '')).strip().lower()
    phone = str(form.get('phone', '')).strip()
    setup_key = str(form.get('setup_key', ''))
    expected_key = os.getenv('OWNER_SETUP_KEY')
    if os.getenv('APP_ENV') == 'production' and (not expected_key or not secrets.compare_digest(setup_key, expected_key)):
        return await first_owner_setup(request, 'The owner setup key is missing or incorrect. Configure OWNER_SETUP_KEY and try again.')
    if not name or '@' not in email or not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        return await first_owner_setup(request, 'Enter your name, email, and phone in international format.')
    pool = get_pool(request)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(641932701)")
                if await conn.fetchval("SELECT EXISTS(SELECT 1 FROM platform_users WHERE role='operations')"):
                    return RedirectResponse('/ui/login?notice=Owner+setup+is+already+complete', 303)
                row = await conn.fetchrow("INSERT INTO platform_users(full_name,email,phone,role) VALUES($1,$2,$3,'operations') RETURNING id", name, email, phone)
    except asyncpg.UniqueViolationError:
        return await first_owner_setup(request, 'That email or phone is already registered.')
    await issue_challenge(request, row['id'])
    return code_view(request, 'Owner account created. Enter the six-digit code printed in the API server terminal.')


@router.post("/ui/login")
async def start_login(request: Request):
    form = await request.form(); check_csrf(request, form)
    email = str(form.get("email", "")).strip().lower(); phone = str(form.get("phone", "")).strip()
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        return login_view(request, "Enter the phone number in international format, for example +911234567890.")
    async with get_pool(request).acquire() as conn:
        user = await conn.fetchrow("SELECT id FROM platform_users WHERE lower(email)=$1 AND phone=$2 AND is_active", email, phone)
    if user is None:
        return login_view(request, "No active account matches that email and phone. Check the details or create a customer account.")
    await issue_challenge(request, user["id"])
    return code_view(request, "Enter the six-digit code sent to your registered email and phone. In local development, check the API terminal if provider delivery is unavailable.")


@router.post("/ui/register")
async def register(request: Request):
    form = await request.form(); check_csrf(request, form)
    name = str(form.get("full_name", "")).strip()[:120]
    email = str(form.get("email", "")).strip().lower()
    phone = str(form.get("phone", "")).strip()[:32]
    role = str(form.get("role", "customer"))
    if not name or "@" not in email or not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        return login_view(request, "Enter your name, valid email, and phone in international format such as +911234567890.")
    if role not in {"customer", "farmer", "driver"}:
        raise HTTPException(422, "Choose a supported account type")

    if role == "customer":
        async with get_pool(request).acquire() as conn:
            try:
                row = await conn.fetchrow("INSERT INTO platform_users(full_name,email,phone,role) VALUES($1,$2,$3,'customer') RETURNING id", name, email, phone)
            except asyncpg.UniqueViolationError:
                return login_view(request, "An account already uses that email or phone. Sign in instead.")
        await issue_challenge(request, row["id"])
        return code_view(request, "Customer account created. Enter the six-digit code printed in the API server terminal.")

    latitude = longitude = None
    raw_latitude = str(form.get("latitude", "")).strip()
    raw_longitude = str(form.get("longitude", "")).strip()
    if raw_latitude or raw_longitude:
        try:
            latitude, longitude = float(raw_latitude), float(raw_longitude)
            if not math.isfinite(latitude) or not math.isfinite(longitude) or not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
                raise ValueError()
        except ValueError:
            return login_view(request, "Enter both valid location coordinates, or leave both blank.")

    farm_name = str(form.get("farm_name", "")).strip()[:160]
    farm_address = str(form.get("farm_address", "")).strip()[:500]
    if role == "farmer":
        if not farm_name or not farm_address:
            return login_view(request, "Farmer applications need a farm name and address.")
        if latitude is None:
            try:
                point = await geocode_address(farm_address, request.app.state.cache)
            except Exception as exc:
                log.warning("Farmer application address lookup failed (%s)", type(exc).__name__)
                point = None
            if point:
                latitude, longitude = point
        if latitude is None or longitude is None:
            return login_view(request, "We could not locate that farm address. Enter the farm coordinates or use the device location button.")

    display_name = str(form.get("customer_display_name", "")).strip()[:80] or None
    pool = get_pool(request)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                farm_id = None
                if role == "farmer":
                    farm_id = await conn.fetchval(
                        """
                        INSERT INTO farms (name, address, location, status)
                        VALUES ($1, $2, ST_SetSRID(ST_MakePoint($3, $4), 4326)::geography, 'paused')
                        RETURNING id
                        """,
                        farm_name,
                        farm_address,
                        longitude,
                        latitude,
                    )
                row = await conn.fetchrow(
                    """
                    INSERT INTO platform_users (full_name, email, phone, role, farm_id, is_active)
                    VALUES ($1, $2, $3, $4, $5, false)
                    RETURNING id
                    """,
                    name,
                    email,
                    phone,
                    role,
                    farm_id,
                )
                if role == "driver":
                    await ensure_driver_profile(conn, row["id"], full_name=name)
                    await conn.execute(
                        """
                        UPDATE driver_profiles
                        SET customer_display_name = $2,
                            home_location = CASE WHEN $3::double precision IS NULL THEN home_location
                                ELSE ST_SetSRID(ST_MakePoint($4, $3), 4326)::geography END,
                            updated_at = now()
                        WHERE driver_id = $1
                        """,
                        row["id"],
                        display_name,
                        latitude,
                        longitude,
                    )
    except asyncpg.UniqueViolationError:
        return login_view(request, "An account already uses that email or phone. Sign in instead.")

    role_title = "Farmer" if role == "farmer" else "Delivery-agent"
    return page(
        "Application received",
        f'<div class="form-narrow"><section><span class="eyebrow">{role_title} application</span><h1 style="font-size:38px">Application submitted</h1><p>FarmFresh operations will review your details. You can sign in once your account is approved.</p><p class="muted">The application is pending review; it cannot publish stock or receive delivery offers yet.</p><a class="primary" href="/ui">Back to FarmFresh</a></section></div>',
    )


@router.post("/ui/verify")
async def verify(request: Request):
    form = await request.form(); check_csrf(request, form)
    user_id = request.session.get("pending_user"); code = str(form.get("code", ""))
    if not user_id or len(code) != 6 or not code.isdigit():
        return code_view(request, "Invalid or expired verification request. Start again.")
    pool = get_pool(request)
    async with pool.acquire() as conn:
        async with conn.transaction():
            challenge = await conn.fetchrow("SELECT id,code_hash,expires_at,attempts FROM login_challenges WHERE user_id=$1 AND consumed_at IS NULL ORDER BY created_at DESC LIMIT 1 FOR UPDATE", UUID(user_id))
            if challenge is None or challenge["expires_at"] < datetime.now(timezone.utc) or challenge["attempts"] >= 5:
                return code_view(request, "This code expired or reached its attempt limit. Send a new code below to continue.")
            digest = otp_digest(code)
            if not secrets.compare_digest(digest, challenge["code_hash"]):
                await conn.execute("UPDATE login_challenges SET attempts=attempts+1 WHERE id=$1", challenge["id"])
                return code_view(request, "That code is incorrect. Try again; five attempts are allowed.")
            user = await conn.fetchrow("SELECT id,full_name,email,phone,role,farm_id FROM platform_users WHERE id=$1 AND is_active", UUID(user_id))
            if user is None:
                return login_view(request, "Account is inactive.")
            await conn.execute("UPDATE login_challenges SET consumed_at=now() WHERE id=$1", challenge["id"])
    cart=request.session.get("cart",{})
    after_login=request.session.get("after_login")
    request.session.clear()
    if cart: request.session["cart"]=cart
    request.session["user_id"] = str(user["id"])
    request.session["csrf"] = secrets.token_urlsafe(24)
    destination="/ui/checkout" if after_login=="checkout" else "/ui/dashboard"
    if isinstance(after_login,str) and after_login.startswith("order:") and user["role"]=="customer":
        try:
            destination=f"/ui/customer/orders/{UUID(after_login[6:])}"
        except ValueError:
            pass
    return RedirectResponse(destination, status_code=303)


async def current_user(request: Request):
    user_id = request.session.get("user_id")
    if not user_id:
        return None
    async with get_pool(request).acquire() as conn:
        row = await conn.fetchrow("SELECT id,full_name,email,phone,role,farm_id FROM platform_users WHERE id=$1 AND is_active", UUID(user_id))
    if not row:
        request.session.clear(); return None
    data = dict(row); data["csrf"] = csrf_for(request)
    workspace_roles = {
        "customer": ["farmer", "driver"],
        "farmer": ["customer", "driver"],
        "driver": ["customer", "farmer"],
        "operations": ["customer", "farmer", "driver"],
    }.get(data["role"], [])
    data["workspace_session_links"] = workspace_links(request, workspace_roles)
    return data


def form_csrf(user):
    return f'<input type="hidden" name="csrf" value="{esc(user["csrf"])}">'


def table(rows, columns):
    if not rows: return '<p class="muted">No records yet.</p>'
    head = ''.join(f'<th>{esc(label)}</th>' for _, label in columns)
    body = ''.join('<tr>'+''.join(f'<td>{esc(row.get(key))}</td>' for key,_ in columns)+'</tr>' for row in rows)
    return f'<div style="overflow:auto"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def customer_order_status_label(status: str, allocation_status: str | None = None, planning_status: str | None = None, driver_name: str | None = None) -> str:
    if status == 'planning':
        if allocation_status == 'accepted':
            return f'Driver {driver_name} accepted your delivery. Preparing pickup.' if driver_name else 'Driver accepted your delivery. Preparing pickup.'
        if allocation_status in {'searching', 'offered', 'pending_driver'}:
            return 'Route planning complete. Searching for a nearby driver.'
        if planning_status == 'succeeded':
            return 'Route planning complete. Searching for a nearby driver.'
        return 'Farm supply confirmed. Planning your delivery route.'
    return {
        'received':'Order received. We’re checking farm availability.',
        'sourcing':'We’re matching your order to farm stock.',
        'confirmed':'Farm supply confirmed. Queuing route planning.',
        'dispatched':'Your order has been picked up and is on the way.',
        'delivered':'Your order has been delivered.',
        'cancelled':'This order was cancelled.',
        'needs_review':'Our team is checking availability or delivery details and will update this order.',
    }.get(status,'We’re processing your order.')


def build_customer_tracking_payload(
    order: dict[str, Any],
    items: list[dict[str, Any]],
    farms: list[dict[str, Any]],
    route_progress: dict[str, Any],
    assignments: list[dict[str, Any]],
    approximate_location: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create the customer-safe view; intentionally omit driver IDs, exact GPS, and allocation internals."""
    status = str(order["status"])
    allocation_status = str(order.get("driver_allocation_status") or "not_started")
    accepted = [a for a in assignments if a["status"] in {"accepted", "completed"}]
    offered_count = sum(a["status"] == "offered" for a in assignments)
    declined_count = sum(a["status"] == "declined" for a in assignments)
    expired_count = sum(a["status"] == "expired" for a in assignments)
    latest_offer_status = assignments[-1]["status"] if assignments else None
    has_location = bool(order.get("has_delivery_location"))
    route_count = int(order.get("delivery_route_count") or 0)
    driver_status = (
        "accepted" if accepted else
        "offer_pending" if offered_count else
        "reassigning" if declined_count or expired_count else
        "searching" if allocation_status in {"searching", "pending_driver", "failed"} else
        "not_started"
    )
    radius_m = order.get("driver_search_radius_m")
    search_active = driver_status in {"searching", "reassigning"}
    search_radius_km = (
        round(float(radius_m) / 1000, 1)
        if search_active and radius_m is not None and route_count == 1
        else None
    )
    eligible_count = (
        int(order.get("driver_eligible_count") or 0)
        if search_active and radius_m is not None and route_count == 1 and status == "planning"
        else None
    )
    supply_confirmed = status in {"confirmed", "planning", "dispatched", "delivered"}
    eta = order.get("estimated_delivery_minutes") if (accepted or status in {"dispatched", "delivered"}) else None
    drivers = [
        {
            "display_name": a.get("customer_display_name"),
            "vehicle_type": a.get("vehicle_type"),
        }
        for a in accepted
    ]
    approximate = None
    if approximate_location and accepted:
        approximate = {
            "latitude": round(float(approximate_location["latitude"]), 2),
            "longitude": round(float(approximate_location["longitude"]), 2),
            "updated_at": approximate_location["updated_at"].isoformat()
            if hasattr(approximate_location["updated_at"], "isoformat")
            else str(approximate_location["updated_at"]),
        }
    return {
        "order": {
            "id": str(order["id"]),
            "status": status,
            "created_at": order["created_at"].isoformat()
            if hasattr(order["created_at"], "isoformat")
            else str(order["created_at"]),
            "delivery_address": order.get("delivery_address") or "",
            "total_paise": int(order["estimated_total_paise"]) if order.get("estimated_total_paise") is not None else None,
            "items_paise": int(order["items_subtotal_paise"]) if order.get("items_subtotal_paise") is not None else None,
            "platform_paise": int(order.get("platform_fee_paise") or 0),
            "delivery_paise": int(order.get("delivery_fee_paise") or 0),
            "payment_method": order.get("payment_method"),
            "payment_status": order.get("payment_status"),
        },
        "items": [
            {"name": str(item["name"]), "quantity": str(item["quantity"]), "unit": str(item["unit"])}
            for item in items
        ],
        "supply": {
            "status": "confirmed" if supply_confirmed else "review" if status == "needs_review" else "checking",
            "farms": [
                {
                    "farm_name": str(farm["farm_name"]),
                    "product_name": str(farm["product_name"]),
                    "quantity": str(farm["confirmed_quantity"] if farm.get("confirmed_quantity") is not None else farm["requested_quantity"]),
                    "unit": str(farm["unit"]),
                    "status": str(farm["status"]),
                }
                for farm in farms
            ],
        },
        "route": {
            "status": order.get("planning_status"),
            "has_delivery_location": has_location,
            "search_radius_km": search_radius_km,
            "eligible_driver_count": eligible_count,
        },
        "assignment": {
            "status": driver_status,
            "active_offer_count": offered_count,
            "declined_offer_count": declined_count,
            "expired_offer_count": expired_count,
            "latest_offer_status": latest_offer_status,
            "drivers": drivers,
        },
        "delivery": {
            "pickup_total": int(route_progress.get("pickup_total") or 0),
            "pickup_completed": int(route_progress.get("pickup_completed") or 0),
            "delivery_total": int(route_progress.get("delivery_total") or 0),
            "delivery_completed": int(route_progress.get("delivery_completed") or 0),
            "delivered_at": route_progress.get("delivered_at").isoformat()
            if hasattr(route_progress.get("delivered_at"), "isoformat")
            else route_progress.get("delivered_at"),
        },
        "eta_minutes": int(eta) if eta is not None else None,
        "approximate_location": approximate,
    }


def customer_tracking_state(payload: dict[str, Any]) -> tuple[str, str, str]:
    order = payload["order"]
    assignment = payload["assignment"]
    route = payload["route"]
    status = order["status"]
    if status == "delivered":
        return "delivered", "Delivered", "Your order has been delivered. Thank you for supporting local farms."
    if status == "cancelled":
        return "cancelled", "Order cancelled", "This order was cancelled."
    if status == "needs_review":
        return "needs_review", "Our team is reviewing your order", "We’ll update you when the farm or delivery details are resolved."
    if status == "dispatched":
        return "picked_up", "Your order has been picked up", "Your delivery is on its way."
    if assignment["status"] == "accepted" and payload["delivery"]["pickup_completed"] > 0:
        return "pickup_in_progress", "Your order is being picked up", "Your delivery partner is collecting your items from the farms."
    if assignment["status"] == "accepted":
        return "driver_assigned", "Delivery partner confirmed", "Your delivery partner accepted the route. We’ll show delivery progress as the order moves."
    if assignment["status"] == "offer_pending":
        if assignment["declined_offer_count"] or assignment["expired_offer_count"]:
            return "offer_pending", "Waiting for another delivery partner to accept", "An earlier offer was not accepted. We’re arranging another available partner."
        return "offer_pending", "Waiting for a delivery partner to accept", "A route offer has been sent. Your order is not assigned until a partner accepts."
    if assignment["status"] in {"searching", "reassigning"}:
        if assignment["status"] == "reassigning":
            return "searching", "Finding another delivery partner", "An earlier offer was not accepted. We’re checking for another available partner."
        if route["eligible_driver_count"] == 0:
            return "searching", "Finding your delivery partner", "No available delivery partners matched the latest search. We’ll keep checking automatically."
        if route["search_radius_km"] is not None:
            return "searching", "Finding your delivery partner", "Looking for available delivery partners near your delivery location."
        return "searching", "Finding your delivery partner", "Looking for available delivery partners near your delivery location."
    if status in {"confirmed", "planning"} and route["status"] in {"queued", "running", None}:
        if not route["has_delivery_location"]:
            return "route_planning", "Confirming your delivery location", "Your order is saved while the delivery location is prepared for route planning."
        return "route_planning", "Planning your delivery route", "Farm supply is confirmed. We’re preparing a route before searching for a delivery partner."
    if payload["supply"]["status"] == "confirmed":
        return "route_planning", "Planning your delivery route", "Farm supply is confirmed. We’re preparing a route for your order."
    return "supply", "Confirming farm availability", "We’re checking that the farms can provide your selected items."


def customer_tracking_timeline(payload: dict[str, Any]) -> list[dict[str, str]]:
    stage, _, _ = customer_tracking_state(payload)
    status = payload["order"]["status"]
    route_done = payload["route"]["status"] == "succeeded" or payload["assignment"]["status"] in {
        "offer_pending", "accepted"
    } or status in {"dispatched", "delivered"}
    supply_done = payload["supply"]["status"] == "confirmed"
    driver_done = payload["assignment"]["status"] == "accepted" or status in {"dispatched", "delivered"}
    pickup_total = payload["delivery"]["pickup_total"]
    pickup_completed = payload["delivery"]["pickup_completed"]
    pickup_started = pickup_completed > 0
    pickup_done = status in {"dispatched", "delivered"} or (
        pickup_total > 0 and pickup_completed >= pickup_total
    )
    delivered = status == "delivered"
    pickup_label = (
        "Picked up" if pickup_done else
        "Your order is being picked up" if pickup_started else
        "Waiting for farm pickup"
    )
    steps = [
        ("order_placed", "Order placed", "done"),
        ("farm_supply", "Farm supply confirmed" if supply_done else "Confirming farm availability", "done" if supply_done else "current" if stage == "supply" else "upcoming"),
        ("route_planning", "Delivery route", "done" if route_done else "current" if stage == "route_planning" else "upcoming"),
        ("driver", "Delivery partner", "done" if driver_done else "current" if stage in {"searching", "offer_pending"} else "upcoming"),
        ("pickup", pickup_label, "done" if pickup_done else "current" if driver_done else "upcoming"),
        ("delivered", "Delivered", "done" if delivered else "current" if pickup_done else "upcoming"),
    ]
    return [{"id": key, "label": label, "state": state} for key, label, state in steps]


@router.get("/ui/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, notice: str = "", section: str = "overview"):
    user = await current_user(request)
    if not user: return RedirectResponse("/ui/login", status_code=303)
    pool = get_pool(request)
    async with pool.acquire() as conn:
        if user["role"] == "customer":
            orders = await conn.fetch("""SELECT o.id,o.status,o.driver_allocation_status,o.delivery_address,o.estimated_total_paise,o.items_subtotal_paise,o.platform_fee_paise,o.delivery_fee_paise,o.payment_method,o.payment_status,o.estimated_delivery_minutes,o.created_at,pj.status planning_status,
                (SELECT dp.customer_display_name FROM driver_task_assignments a JOIN route_stops rs ON rs.task_id=a.task_id JOIN driver_profiles dp ON dp.driver_id=a.driver_id
                 WHERE rs.order_id=o.id AND a.status IN ('accepted','completed') ORDER BY a.created_at DESC LIMIT 1) assigned_driver_name
                FROM orders o LEFT JOIN planning_jobs pj ON pj.id=o.planning_job_id
                WHERE o.customer_id=$1 ORDER BY o.created_at DESC LIMIT 20""", user["id"])
            commitments_by_order={}
            if orders:
                commitments=await conn.fetch("""SELECT vc.order_id,f.name farm_name,p.name product_name,vc.requested_quantity,vc.unit,
                    vc.status,vc.confirmed_quantity
                    FROM vendor_commitments vc JOIN farms f ON f.id=vc.farm_id JOIN products p ON p.id=vc.product_id
                    WHERE vc.order_id=ANY($1::uuid[]) ORDER BY vc.created_at,vc.id""",[o['id'] for o in orders])
                for commitment in commitments:
                    commitments_by_order.setdefault(commitment['order_id'],[]).append(commitment)
            order_cards=''
            for o in orders:
                cancel=''
                if o['status'] in {'received','sourcing','confirmed'}:
                    cancel=f'<form method="post" action="/ui/customer/cancel">{form_csrf(user)}<input type="hidden" name="id" value="{esc(o["id"])}"><button class="secondary">Cancel</button></form>'
                driver_confirmed = o['driver_allocation_status'] == 'accepted' or o['status'] in {'dispatched', 'delivered'}
                price=f'₹{int(o["estimated_total_paise"])/100:.2f} estimated' if o['estimated_total_paise'] is not None else 'Price confirmed after vendor response'
                eta=f'About {int(o["estimated_delivery_minutes"])} minutes' if (driver_confirmed and o['estimated_delivery_minutes'] is not None) else 'Delivery ETA will be confirmed once a driver accepts'
                breakdown=(f'Produce ₹{int(o["items_subtotal_paise"])/100:.2f} · Platform ₹{int(o["platform_fee_paise"] or 0)/100:.2f} · Delivery & driver ₹{int(o["delivery_fee_paise"] or 0)/100:.2f}' if o['items_subtotal_paise'] is not None else 'Fee breakdown unavailable for this older order')
                payment_action='Cash on delivery · '+('collected' if o['payment_status']=='paid' else 'due on delivery')
                if o['payment_method']=='razorpay' and o['payment_status'] in {'pending','failed'}:
                    if o['status']=='dispatched' and o['estimated_total_paise']:
                        payment_action=f'<button type="button" onclick="payOrder(\'{esc(o["id"])}\')">Pay ₹{int(o["estimated_total_paise"])/100:.2f} online</button>'
                    else:
                        payment_action='Online payment opens when your driver starts delivery.'
                elif o['payment_method']=='razorpay':
                    payment_action='Online payment · '+('paid' if o['payment_status']=='paid' else o['payment_status'])
                payment_html=payment_action if '<button' in payment_action else esc(payment_action)
                progress=customer_order_status_label(o['status'], o['driver_allocation_status'], o['planning_status'], o['assigned_driver_name'])
                farm_rows=commitments_by_order.get(o['id'],[])
                if farm_rows:
                    farm_progress=''.join(f'<li><b>{esc(c["farm_name"])}</b> · {esc(c["product_name"])}: {esc(c["confirmed_quantity"] if c["confirmed_quantity"] is not None else c["requested_quantity"])} {esc(c["unit"])} · {"Stock reserved" if c["status"]=="confirmed" else "Checking availability" if c["status"]=="requested" else "Unavailable; our team is reviewing options"}</li>' for c in farm_rows)
                    farms_html='<details><summary class="farm-summary">Farm stock · '+str(sum(1 for c in farm_rows if c['status']=='confirmed'))+'/'+str(len(farm_rows))+' reserved</summary><ul class="farm-list">'+farm_progress+'</ul></details>'
                elif o['status']=='needs_review':
                    farms_html='<p class="muted farm-list">We couldn’t automatically match every item to a farm. Our team is checking stock and delivery details.</p>'
                else:
                    farms_html='<p class="muted farm-list">Farm requests will appear here as soon as matching offers are found.</p>'
                tracking_html=f'<a class="secondary order-track-link" href="/ui/customer/orders/{esc(o["id"])}">View delivery status →</a>'
                order_cards+=f'<article class="card order-card" data-order-progress="{esc(o["id"])}"><div><small>Order · {esc(str(o["id"])[-8:])}</small><h3 class="order-status">{esc(progress)}</h3><p>{esc(o["delivery_address"] or "Delivery place pending")}</p><b class="order-total">Total: {price}</b><p class="order-breakdown">{breakdown}</p><p>{payment_html}</p><p class="order-eta">{eta}</p><h4>Farm availability</h4><div class="farm-list">{farms_html}</div>{tracking_html}<small>{esc(o["created_at"])}</small></div>{cancel}</article>'
            if not order_cards: order_cards='<p class="muted">No orders yet. Your cart is ready when you are.</p>'
            body='<div class="section-head"><span class="eyebrow">Your account</span><h1 style="font-size:40px">My orders</h1><p class="muted">Orders use current farm stock and delivery routes are planned automatically.</p><a class="primary" href="/ui#shop">Shop fresh →</a></div><section><h2>Order history</h2>'+order_cards+'</section>'
            if razorpay_configured():
                body+='<script src="https://checkout.razorpay.com/v1/checkout.js"></script><script>async function payOrder(id){const csrf='+json.dumps(user['csrf'])+';try{const init=await fetch(`/ui/customer/orders/${id}/payment-intent`,{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body:new URLSearchParams({csrf})});const data=await init.json();if(!init.ok)throw new Error(data.detail||"Could not start payment");const checkout=new Razorpay({key:data.key_id,amount:data.amount,currency:data.currency,name:"FarmFresh",description:"Produce order payment",order_id:data.provider_order_id,handler:async response=>{const body=new URLSearchParams({csrf,razorpay_order_id:response.razorpay_order_id,razorpay_payment_id:response.razorpay_payment_id,razorpay_signature:response.razorpay_signature});const verified=await fetch(`/ui/customer/orders/${id}/payment-verify`,{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body});const result=await verified.json();if(!verified.ok)throw new Error(result.detail||"Payment verification failed");alert(result.message);location.reload()},modal:{ondismiss:()=>{}},theme:{color:"#286641"}});checkout.open()}catch(error){alert(error.message)}}</script>'
            if user.get('role')=='customer':
                body+='<script>const orderStatusLabels={received:"Order received. We’re checking farm availability.",sourcing:"We’re matching your order to farm stock.",confirmed:"Farm supply confirmed. Queuing route planning.",planning:"Route planning complete. Searching for a nearby driver.",dispatched:"Your order has been picked up and is on the way.",delivered:"Your order has been delivered.",cancelled:"This order was cancelled.",needs_review:"Our team is checking availability or delivery details and will update this order."};function formatOrderProgress(o){if(o.status==="planning"){if(o.driver_allocation_status==="accepted")return o.assigned_driver_name?`Driver ${o.assigned_driver_name} accepted your delivery. Preparing pickup.`:"Driver accepted your delivery. Preparing pickup.";if(["searching","offered","pending_driver"].includes(o.driver_allocation_status)||o.planning_status==="succeeded")return "Route planning complete. Searching for a nearby driver.";return "Farm supply confirmed. Planning your delivery route."}return orderStatusLabels[o.status]||"We’re processing your order."}const orderMoney=n=>"₹"+(n/100).toFixed(2);async function refreshOrderProgress(){try{const r=await fetch("/ui/customer/order-progress",{cache:"no-store"});if(!r.ok)return;const data=await r.json();for(const o of data.orders){const card=document.querySelector(`[data-order-progress="${o.id}"]`);if(!card)continue;const heading=card.querySelector(".order-status");if(heading)heading.textContent=formatOrderProgress(o);const eta=card.querySelector(".order-eta");if(eta)eta.textContent=(o.eta_minutes!==null&&o.eta_minutes!==undefined)?"About "+o.eta_minutes+" minutes":"Delivery ETA will be confirmed once a driver accepts";const total=card.querySelector(".order-total");if(total)total.textContent="Total: "+(o.total_paise===null?"Price confirmed after vendor response":orderMoney(o.total_paise)+(o.payment_status==="paid"?" · paid":" · estimated"));const breakdown=card.querySelector(".order-breakdown");if(breakdown&&o.items_paise!==null)breakdown.textContent="Produce "+orderMoney(o.items_paise)+" · Platform "+orderMoney(o.platform_paise||0)+" · Delivery & driver "+orderMoney(o.delivery_paise||0);const box=card.querySelector(".farm-list");if(!box)continue;if(o.vendors.length){const details=document.createElement("details"),summary=document.createElement("summary"),list=document.createElement("ul");summary.className="farm-summary";const confirmed=o.vendors.filter(v=>v.status==="confirmed").length;summary.textContent="Farm stock · "+confirmed+"/"+o.vendors.length+" reserved";for(const v of o.vendors){const item=document.createElement("li"),name=document.createElement("b");name.textContent=v.farm_name;item.append(name,document.createTextNode(" · "+v.product_name+": "+(v.confirmed_quantity||v.requested_quantity)+" "+v.unit+" · "+(v.status==="confirmed"?"Stock reserved":v.status==="requested"?"Checking availability":"Unavailable; our team is reviewing options")));list.append(item)}details.append(summary,list);box.replaceChildren(details)}else if(o.status==="needs_review"){box.textContent="We couldn’t automatically match every item to a farm. Our team is checking stock and delivery details."}else{box.textContent="Farm requests will appear here as soon as matching offers are found."}}}refreshOrderProgress();setInterval(refreshOrderProgress,5000)</script>'
        elif user["role"] in {"farmer","vendor"}:
            if not user["farm_id"]:
                body='<h1>Farmer dashboard</h1><p class="error">This account is not linked to a farm yet. Ask an operations user to link your account using platform_users.farm_id.</p>'
            else:
                farm=await conn.fetchrow("SELECT id,name,address,status FROM farms WHERE id=$1",user["farm_id"])
                parcels=await conn.fetch("SELECT id,name,round(ST_Area(shape::geography)::numeric,1) area_sq_m FROM land_parcels WHERE farm_id=$1 ORDER BY name",user["farm_id"])
                products=await conn.fetch("SELECT id,name,default_unit FROM products WHERE status='active' ORDER BY name")
                product_opts=''.join(f'<option value="{esc(p["id"])}" data-unit="{esc(p["default_unit"])}">{esc(p["name"])} ({esc(p["default_unit"])})</option>' for p in products)
                offers=await conn.fetch("SELECT o.id,p.name,o.available_quantity,o.unit,o.unit_price_paise,o.harvest_date,o.quality_grade,o.status FROM produce_offers o JOIN products p ON p.id=o.product_id WHERE o.farm_id=$1 ORDER BY o.harvest_date DESC LIMIT 100",user["farm_id"])
                commits=await conn.fetch("SELECT vc.id,vc.order_id,p.name product_name,vc.delivery_date,vc.requested_quantity,vc.unit,vc.ready_by,vc.status FROM vendor_commitments vc JOIN products p ON p.id=vc.product_id WHERE vc.farm_id=$1 ORDER BY vc.created_at DESC LIMIT 50",user["farm_id"])
                photos=await conn.fetch("SELECT id,caption,created_at FROM farm_photos WHERE farm_id=$1 ORDER BY created_at DESC LIMIT 20",user["farm_id"])
                photo_list=''.join(f'<li><a href="/ui/photos/{esc(p["id"])}">{esc(p["caption"] or "Farm photo")}</a> · {esc(p["created_at"])}</li>' for p in photos) or '<li>No photos uploaded yet.</li>'
                offer_cards=''
                for o in offers:
                    withdraw=''
                    if o['status']=='available':
                        withdraw=f'<form method="post" action="/ui/farmer/withdraw">{form_csrf(user)}<input type="hidden" name="id" value="{esc(o["id"])}"><button class="secondary">Pause this offer</button></form>'
                    offer_cards+=f'<article class="card"><h3>{esc(o["name"])}</h3><p>{esc(o["available_quantity"])} {esc(o["unit"])} left to sell · harvest {esc(o["harvest_date"])}</p><span class="stock">₹{int(o["unit_price_paise"])/100:.2f} / {esc(o["unit"])}</span><p>{esc(o["status"].title())}</p><form method="post" action="/ui/farmer/offer/update">{form_csrf(user)}<input type="hidden" name="id" value="{esc(o["id"])}"><label>Available unreserved stock ({esc(o["unit"])})</label><input name="quantity" type="number" min="0" step="0.001" value="{esc(o["available_quantity"])}" required><label>Price per unit (₹)</label><input name="price" type="number" min="0.01" step="0.01" value="{int(o["unit_price_paise"])/100:.2f}" required><button class="secondary">Save stock and price</button></form>{withdraw}</article>'
                if not offer_cards: offer_cards='<p>No offers yet. Add your first fresh item below.</p>'
                commitment_cards=''
                for c in commits:
                    response=''
                    if c['status']=='requested':
                        response=f'<form method="post" action="/ui/farmer/commitment">{form_csrf(user)}<input type="hidden" name="id" value="{esc(c["id"])}"><label>Your response</label><select name="status"><option value="confirmed">I can provide this</option><option value="shortfall">I can provide less</option><option value="rejected">I cannot provide it</option></select><label>Quantity you can provide</label><input name="quantity" type="number" min="0" step="0.001"><label>When will it be ready?</label><input name="ready_at" type="datetime-local"><button>Send response</button></form>'
                    commitment_cards+=f'<article class="card"><small>{"Customer order · "+esc(str(c["order_id"])[-8:]) if c["order_id"] else "Platform request"}</small><h3>{esc(c["product_name"])}</h3><p>{esc(c["requested_quantity"])} {esc(c["unit"])} requested · needed {esc(c["ready_by"])}</p><b>{esc(c["status"].title())}</b>{response}</article>'
                if not commitment_cards: commitment_cards='<p class="muted">No stock reservations yet. Customers can order available offers linked to this farm. Keep your quantities and prices current so the storefront shows accurate availability.</p>'
                body = (
                    '<div class="section-head"><span class="eyebrow">Your farm space</span><h1 style="font-size:40px">Hello, ' + esc(user["full_name"].split()[0]) + '</h1><p>Manage your harvest and farm requests.</p></div><section><h2>Farm profile</h2>' + table([dict(farm)] if farm else [], [('name','Farm'),('address','Address'),('status','Status')]) + '<h3>Your land</h3>' + table([dict(r) for r in parcels], [('name','Parcel'),('area_sq_m','Area m²')]) + '</section>'
                    '<section><h2>Your produce</h2><p class="muted">Keep these quantities and prices current. Checkout reserves stock automatically, so you don’t need to approve each order.</p><div class="grid">' + offer_cards + '</div>' +
                    '</section><section><h2>Recent FarmFresh orders</h2><p class="muted">Orders reserve the stock shown above automatically. You don’t need to approve each one.</p><div class="grid">' + commitment_cards + '</div></section><section><h2>Upload farm photo</h2><form method="post" enctype="multipart/form-data" action="/ui/farmer/photo">' + form_csrf(user) +
                    '<label>Image (JPEG, PNG, WebP; max 8 MiB)</label><input name="file" type="file" accept="image/jpeg,image/png,image/webp" required>'
                    '<label>Caption</label><input name="caption" maxlength="240"><button>Upload</button></form><h3>Farm gallery</h3><ul>' + photo_list + '</ul></section>'
                    '<section><h2>Add a produce offer</h2><p class="muted">Set your price and available stock. Customers can order published stock directly.</p><form method="post" action="/ui/farmer/offer">' + form_csrf(user) +
                    f'<label>Product</label><select name="product_id" required>{product_opts}</select><label>Available quantity (in the product unit)</label><input type="number" name="quantity" min="0.001" step="0.001" required>'
                    '<label>Price per unit (₹)</label><input name="price" type="number" min="0.01" max="100000" step="0.01" required><p class="muted">Quantity supports up to 3 decimal places; price supports up to 2. Harvest date must be today or later.</p>' + f'<label>Harvest date</label><input name="harvest_date" type="date" min="{date.today().isoformat()}" required>'
                    '<label>Ready at (optional)</label><input name="ready_at" type="datetime-local"><button>Publish offer</button></form></section>'
                    '<section><h2>Add a new product</h2><form method="post" action="/ui/farmer/product">' + form_csrf(user) +
                    '<label>Product name</label><input name="name" maxlength="120" required><label>Category</label><input name="category" maxlength="80" required><label>Unit</label><input name="unit" value="kg" maxlength="24" required><label>Available quantity</label><input name="quantity" type="number" min="0.001" step="0.001" required><label>Price per unit (₹)</label><input name="price" type="number" min="0.01" max="100000" step="0.01" required><p class="muted">Quantity supports up to 3 decimal places; price supports up to 2. Harvest date must be today or later.</p>' + f'<label>Harvest date</label><input name="harvest_date" type="date" min="{date.today().isoformat()}" required><button>Add product and publish offer</button></form></section>'
                )
        elif user["role"] == "driver":
            driver_profile = await conn.fetchrow(
                """
                SELECT ST_Y(home_location::geometry) AS home_lat,
                       ST_X(home_location::geometry) AS home_lon,
                       customer_display_name
                FROM driver_profiles
                WHERE driver_id = $1
                """,
                user["id"],
            )
            home_lat = esc(driver_profile["home_lat"]) if driver_profile and driver_profile["home_lat"] is not None else ""
            home_lon = esc(driver_profile["home_lon"]) if driver_profile and driver_profile["home_lon"] is not None else ""
            customer_display_name = esc(driver_profile["customer_display_name"]) if driver_profile else ""
            assigns=await conn.fetch("""SELECT a.id assignment_id,a.task_id,a.status assignment_status,a.compensation_cents,a.created_at,a.expires_at,
                a.distance_metres,a.duration_minutes,a.search_radius_m,
                coalesce(a.planning_job_id,s.planning_job_id) planning_job_id,s.vehicle_id
                FROM driver_task_assignments a JOIN route_stops s ON s.task_id=a.task_id
                WHERE a.driver_id=$1 ORDER BY CASE WHEN a.status='offered' THEN 0 WHEN a.status='accepted' THEN 1 ELSE 2 END, a.created_at DESC LIMIT 50""",user["id"])
            pending_cards=''
            assignment_cards=''
            for assignment in assigns:
                stops=await conn.fetch("""SELECT rs.id stop_id,rs.stop_type,rs.sequence_number,rs.order_id,rs.arrival_minute,
                    ST_Y(rs.location::geometry) latitude,ST_X(rs.location::geometry) longitude,rs.status,
                    NOT EXISTS(SELECT 1 FROM route_stops pu WHERE pu.order_id=rs.order_id AND pu.stop_type='pickup' AND pu.status<>'picked_up') delivery_ready,
                    (SELECT string_agg(DISTINCT f.name, ', ') FROM vendor_commitments vc JOIN farms f ON f.id=vc.farm_id WHERE vc.order_id=rs.order_id) farm_names,
                    o.delivery_address
                    FROM route_stops rs LEFT JOIN orders o ON o.id=rs.order_id
                    WHERE rs.planning_job_id=$1 AND rs.vehicle_id=$2 ORDER BY rs.sequence_number""",assignment['planning_job_id'],assignment['vehicle_id'])
                stop_list=''
                for stop in stops:
                    lat=esc(stop['latitude']); lon=esc(stop['longitude'])
                    map_link=f'<a class="secondary" target="_blank" rel="noopener" href="https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=16/{lat}/{lon}">Map</a>'
                    event_form=''
                    if assignment['assignment_status']=='accepted':
                        if stop['stop_type']=='pickup':
                            if stop['status']=='picked_up':
                                event_form='<p class="stock">Pickup confirmed</p>'
                            else:
                                event_form=f'<form method="post" action="/ui/driver/event">{form_csrf(user)}<input type="hidden" name="id" value="{esc(stop["stop_id"])}"><input type="hidden" name="event" value="picked_up"><button>Confirm pickup</button></form>'
                        elif stop['stop_type']=='delivery':
                            if stop['status']=='delivered':
                                event_form='<p class="stock">Delivery complete</p>'
                            elif stop['delivery_ready']:
                                event_form=f'<form method="post" action="/ui/driver/event">{form_csrf(user)}<input type="hidden" name="id" value="{esc(stop["stop_id"])}"><input type="hidden" name="event" value="delivered"><button>Mark order delivered</button></form>'
                            else:
                                event_form='<p class="muted">Confirm all farm pickups before marking this delivery complete.</p>'
                        if stop['status'] not in {'delivered','failed','quality_rejected'}:
                            event_form+=f'<form method="post" action="/ui/driver/event">{form_csrf(user)}<input type="hidden" name="id" value="{esc(stop["stop_id"])}"><input type="hidden" name="event" value="failed"><button class="secondary">Report unable to complete</button></form>'
                    stop_label = esc(stop["farm_names"] or "Farm pickup") if stop["stop_type"] == "pickup" else esc(stop["delivery_address"] or f'Order {str(stop["order_id"])[-8:] if stop["order_id"] else ""}')
                    stop_list+=f'<article class="how-card"><b>Stop {esc(stop["sequence_number"]+1)} · {esc(stop["stop_type"].title())}</b><p>{stop_label} · about {esc(stop["arrival_minute"])} min</p><p>Status: {esc(stop["status"].replace("_"," ").title())} {map_link}</p>{event_form}</article>'
                dist_km = f'{int(assignment["distance_metres"])/1000:.1f} km' if assignment['distance_metres'] is not None else 'Distance pending'
                dur_min = f'{int(assignment["duration_minutes"])} min' if assignment['duration_minutes'] is not None else 'Duration pending'
                expiry_line = f'<p class="muted">Offer expires: {esc(assignment["expires_at"])}</p>' if assignment['assignment_status']=='offered' and assignment['expires_at'] else ''
                response_form=''
                if assignment['assignment_status']=='offered':
                    response_form=f'<form method="post" action="/ui/driver/response">{form_csrf(user)}<input type="hidden" name="id" value="{esc(assignment["assignment_id"])}"><button name="status" value="accepted">Accept this route</button><button class="secondary" name="status" value="declined">Decline</button></form>'
                live_share=''
                if assignment['assignment_status']=='accepted':
                    live_share=f'<button type="button" onclick="startDriverTracking(\'{esc(assignment["assignment_id"])}\')">Start live location sharing</button><button class="secondary" type="button" onclick="stopDriverTracking()">Stop sharing</button><span id="driver_tracking_status" class="location-status" aria-live="polite">Location is off until you start sharing.</span>'
                card_html=f'<article class="card"><small>Route offer · {esc(str(assignment["assignment_id"])[-8:])}</small><h3>₹{int(assignment["compensation_cents"])/100:.2f} compensation</h3><p><b>{dist_km}</b> · <b>{dur_min}</b> · Status: {esc(assignment["assignment_status"].replace("_"," ").title())}</p>{expiry_line}{live_share}<div class="grid">{stop_list}</div>{response_form}</article>'
                if assignment['assignment_status']=='offered':
                    pending_cards += card_html
                else:
                    assignment_cards += card_html
            if not pending_cards: pending_cards='<p class="muted">No pending route offers right now.</p>'
            if not assignment_cards: assignment_cards='<p class="muted">No accepted or past delivery jobs yet.</p>'
            body = (
                '<div class="section-head"><span class="eyebrow">Your delivery day</span><h1 style="font-size:40px">Driver jobs</h1><p>Review pending offers, check pickup farms and delivery stops, and tap what happened.</p></div>'
                '<section><h2>Dispatch location</h2><p class="muted">Set your starting location so the system can find you for nearby routes. This is separate from live location sharing, which you can start after accepting a route.</p>'
                '<form method="post" action="/ui/driver/home-location">' + form_csrf(user) +
                f'<label>Latitude</label><input id="driver_home_lat" name="latitude" type="number" step="any" min="-90" max="90" value="{home_lat}" required>'
                f'<label>Longitude</label><input id="driver_home_lon" name="longitude" type="number" step="any" min="-180" max="180" value="{home_lon}" required>'
                '<button type="button" class="secondary" onclick="setDriverHomeLocation()">Use current location</button> <button type="submit">Save dispatch location</button>'
                '<span id="driver_home_status" class="location-status" aria-live="polite"></span></form>'
                '<form method="post" action="/ui/driver/profile">' + form_csrf(user) +
                f'<label>Customer display name (optional)</label><input name="customer_display_name" maxlength="80" value="{customer_display_name}">'
                '<p class="muted">Only shown to your customer after you accept their route. Leave blank to use “Your delivery partner”.</p><button class="secondary">Save profile</button></form></section>'
                '<section><h2>Pending route offers</h2><div class="grid">' + pending_cards + '</div></section>'
                '<section><h2>Your routes</h2><div class="grid">' + assignment_cards + '</div></section>'
            )
            body+='<script>function setDriverHomeLocation(){const s=document.getElementById("driver_home_status");if(!navigator.geolocation){s.textContent="This browser cannot read your location.";return}if(!window.isSecureContext){s.textContent="Browser location needs HTTPS (localhost works for development).";return}s.textContent="Waiting for GPS permission…";navigator.geolocation.getCurrentPosition(p=>{document.getElementById("driver_home_lat").value=p.coords.latitude.toFixed(6);document.getElementById("driver_home_lon").value=p.coords.longitude.toFixed(6);s.textContent="Location filled in. Save it to receive nearby route offers."},e=>{s.textContent=e.code===1?"Location permission denied. Allow it in browser settings or enter coordinates.":"GPS unavailable; try again or enter coordinates."},{timeout:20000,maximumAge:60000,enableHighAccuracy:true})}const driverTrackingCsrf='+json.dumps(user['csrf'])+';let driverWatch=null;let lastDriverPing=0;function startDriverTracking(assignmentId){const s=document.getElementById("driver_tracking_status");if(!navigator.geolocation){s.textContent="This browser cannot share location.";return}if(!window.isSecureContext){s.textContent="Live location needs HTTPS (localhost works for development).";return}if(driverWatch!==null)navigator.geolocation.clearWatch(driverWatch);s.textContent="Waiting for GPS permission…";driverWatch=navigator.geolocation.watchPosition(async p=>{if(Date.now()-lastDriverPing<10000)return;lastDriverPing=Date.now();const body=new URLSearchParams({csrf:driverTrackingCsrf,assignment_id:assignmentId,latitude:p.coords.latitude,longitude:p.coords.longitude,accuracy:p.coords.accuracy});try{const r=await fetch("/ui/driver/location",{method:"POST",headers:{"Content-Type":"application/x-www-form-urlencoded"},body});const data=await r.json();if(!r.ok)throw new Error(data.detail||"Location update failed");s.textContent="Sharing live location · accuracy about "+Math.round(p.coords.accuracy)+" m."}catch(e){s.textContent=e.message}},e=>{s.textContent=e.code===1?"Location permission denied. Allow it in browser settings to share with your customer.":"GPS unavailable; try again outdoors."},{timeout:20000,maximumAge:5000,enableHighAccuracy:true})}function stopDriverTracking(){if(driverWatch!==null)navigator.geolocation.clearWatch(driverWatch);driverWatch=null;const s=document.getElementById("driver_tracking_status");if(s)s.textContent="Location sharing stopped."}</script>'
        else:
            if section not in {"overview", "orders", "logistics", "people", "reports"}:
                raise HTTPException(422, "Unknown operations dashboard section")
            counts=await conn.fetch("SELECT status,count(*)::int count FROM orders GROUP BY status ORDER BY status") if section == "overview" else []
            orders=await conn.fetch("""SELECT o.id,o.status,o.driver_allocation_status,o.driver_allocation_attempts,o.driver_eligible_count,o.driver_search_radius_m,o.driver_allocation_failure_reason,
                o.delivery_address,o.estimated_total_paise,o.items_subtotal_paise,o.platform_fee_paise,o.delivery_fee_paise,o.payment_method,o.payment_status,o.estimated_delivery_minutes,o.created_at,(o.delivery_point IS NOT NULL) location_pinned,
                customer.full_name customer_name,
                (SELECT string_agg(p.name||' '||ol.quantity||' '||ol.unit,', ' ORDER BY p.name) FROM order_lines ol JOIN products p ON p.id=ol.product_id WHERE ol.order_id=o.id) items,
                (SELECT count(*)::int FROM vendor_commitments vc WHERE vc.order_id=o.id) vendor_count,
                (SELECT count(*)::int FROM vendor_commitments vc WHERE vc.order_id=o.id AND vc.status='confirmed') confirmed_count,
                (SELECT string_agg(f.name||': '||p.name||' ('||vc.status||')',', ' ORDER BY f.name,p.name)
                 FROM vendor_commitments vc JOIN farms f ON f.id=vc.farm_id JOIN products p ON p.id=vc.product_id
                 WHERE vc.order_id=o.id) supplier_summary,
                (SELECT string_agg(u.full_name||' · ₹'||to_char(a.compensation_cents/100.0,'FM999999990.00')||' · '||a.status||coalesce(' (exp '||to_char(a.expires_at,'HH24:MI:SS')||')',''),', ' ORDER BY a.created_at)
                 FROM driver_task_assignments a JOIN route_stops rs ON rs.task_id=a.task_id JOIN platform_users u ON u.id=a.driver_id
                 WHERE rs.order_id=o.id) driver_offers,
                (SELECT u.full_name FROM driver_task_assignments a JOIN route_stops rs ON rs.task_id=a.task_id JOIN platform_users u ON u.id=a.driver_id
                 WHERE rs.order_id=o.id AND a.status IN ('accepted','completed') ORDER BY a.created_at DESC LIMIT 1) assigned_driver,
                (SELECT a.expires_at FROM driver_task_assignments a JOIN route_stops rs ON rs.task_id=a.task_id
                 WHERE rs.order_id=o.id AND a.status='offered' ORDER BY a.created_at DESC LIMIT 1) offer_expires_at,
                pj.status planning_status,pj.error planning_error
                FROM orders o JOIN platform_users customer ON customer.id=o.customer_id
                LEFT JOIN planning_jobs pj ON pj.id=o.planning_job_id ORDER BY o.created_at DESC LIMIT 50""") if section == "orders" else []
            jobs=await conn.fetch("SELECT id,status,error,created_at FROM planning_jobs ORDER BY created_at DESC LIMIT 20") if section == "logistics" else []
            farms=await conn.fetch("SELECT id,name FROM farms WHERE status='active' ORDER BY name LIMIT 100") if section == "people" else []
            demand=await conn.fetch("WITH daily AS (SELECT ol.product_id,ol.unit,date_trunc('day',o.created_at)::date d,sum(ol.quantity) qty FROM orders o JOIN order_lines ol ON ol.order_id=o.id WHERE o.status<>'cancelled' AND o.created_at>=now()-interval '28 days' GROUP BY ol.product_id,ol.unit,date_trunc('day',o.created_at)::date), pairs AS (SELECT DISTINCT product_id,unit FROM daily), calendar AS (SELECT generate_series(CURRENT_DATE-27,CURRENT_DATE,interval '1 day')::date d) SELECT p.name,pair.unit,round(avg(coalesce(d.qty,0))::numeric,2) daily_mean,round(stddev_pop(coalesce(d.qty,0))::numeric,2) daily_variability FROM pairs pair CROSS JOIN calendar c JOIN products p ON p.id=pair.product_id LEFT JOIN daily d ON d.product_id=pair.product_id AND d.unit=pair.unit AND d.d=c.d GROUP BY p.name,pair.unit ORDER BY daily_mean DESC LIMIT 20") if section == "reports" else []
            upcoming=await conn.fetch("SELECT p.name,vc.status,count(*)::int requests,coalesce(sum(vc.confirmed_quantity),0)::numeric confirmed_qty FROM vendor_commitments vc JOIN products p ON p.id=vc.product_id WHERE vc.delivery_date BETWEEN CURRENT_DATE AND CURRENT_DATE+7 GROUP BY p.name,vc.status ORDER BY p.name") if section == "reports" else []
            route_counts=await conn.fetch("SELECT status,count(*)::int stop_count FROM route_stops WHERE updated_at>=now()-interval '7 days' GROUP BY status ORDER BY status") if section == "logistics" else []
            users=await conn.fetch("""SELECT u.id,u.full_name,u.email,u.phone,u.role,u.is_active,u.farm_id,
                f.name farm_name,f.status farm_status,dp.is_available,dp.active_task_count,v.vehicle_type,
                (SELECT count(*)::int FROM orders o WHERE o.customer_id=u.id) customer_order_count
                FROM platform_users u
                LEFT JOIN farms f ON f.id=u.farm_id
                LEFT JOIN driver_profiles dp ON dp.driver_id=u.id
                LEFT JOIN vehicles v ON v.id=dp.vehicle_id
                WHERE u.role IN ('customer','farmer','driver')
                ORDER BY u.created_at DESC LIMIT 100""") if section == "people" else []
            insights=''.join(f'<article class="ops-kpi"><small>{esc(r["status"].replace("_"," "))}</small><b>{r["count"]}</b></article>' for r in counts)
            account_cards=''
            for account in users:
                relink=''
                details = ""
                role_label = {"customer": "Customer", "farmer": "Farmer", "driver": "Delivery agent"}.get(account["role"], account["role"].title())
                account_state = "Active" if account["is_active"] else "Pending approval" if account["role"] in {"farmer", "driver"} else "Inactive"
                if account['role'] == 'farmer':
                    farm_name=esc(account['farm_name'] or 'No farm linked')
                    choices=''.join(f'<option value="{esc(f["id"])}" {"selected" if account["farm_id"]==f["id"] else ""}>{esc(f["name"])}</option>' for f in farms)
                    details=f'<p><b>Farm:</b> {farm_name} · {esc(account["farm_status"] or "not linked")}</p>'
                    relink=f'<details class="ops-details"><summary>Change farm link</summary><form method="post" action="/ui/operations/users/{esc(account["id"])}/farm">{form_csrf(user)}<label>Farm</label><select name="farm_id" required>{choices}</select><button class="secondary">Save farm link</button></form></details>'
                elif account['role'] == 'customer':
                    details=f'<p><b>Orders:</b> {account["customer_order_count"]}</p>'
                elif account['role'] == 'driver':
                    active_routes = int(account["active_task_count"] or 0)
                    availability = "On an active route" if active_routes else "Available for offers" if account["is_available"] else "Unavailable" if account["is_available"] is not None else "Profile not set up"
                    vehicle = f' · {esc(account["vehicle_type"])}' if account["vehicle_type"] else ""
                    details=f'<p><b>Dispatch:</b> {availability}{vehicle} · {active_routes} active route(s)</p>'
                approval=''
                if not account['is_active'] and account['role'] in {'farmer','driver'}:
                    approval=f'<form method="post" action="/ui/operations/users/{esc(account["id"])}/approve">{form_csrf(user)}<button>Approve {esc(account["role"])} application</button></form>'
                account_cards+=f'<article class="card"><small>{role_label} · {account_state}</small><h3>{esc(account["full_name"])}</h3><p>{esc(account["email"])} · {esc(account["phone"])}</p>{details}{relink}{approval}</article>'
            if not account_cards: account_cards='<p class="muted">No customers, farmers, or delivery agents yet.</p>'
            order_cards=''
            for o in orders:
                price=f'₹{int(o["estimated_total_paise"])/100:.2f} estimated' if o['estimated_total_paise'] is not None else 'Price pending vendor offer'
                eta=f'~{int(o["estimated_delivery_minutes"])} min' if o['estimated_delivery_minutes'] is not None else 'ETA pending location/route'
                supply=f'{o["confirmed_count"]}/{o["vendor_count"]} vendors confirmed'
                driver_summary=esc(o['driver_offers']) if o['driver_offers'] else 'No offers sent yet'
                assigned_driver_str = esc(o['assigned_driver']) if o['assigned_driver'] else 'Unassigned'
                alloc_status = esc(o['driver_allocation_status'] or 'not_started')
                alloc_attempts = int(o['driver_allocation_attempts'] or 0)
                eligible_cnt = int(o['driver_eligible_count'] or 0)
                radius_str = f'{int(o["driver_search_radius_m"])/1000:.1f} km' if o['driver_search_radius_m'] else 'n/a'
                expiry_str = esc(o['offer_expires_at']) if o['offer_expires_at'] else 'n/a'
                failure_str = f'<p class="error">Allocation note: {esc(o["driver_allocation_failure_reason"])}</p>' if o['driver_allocation_failure_reason'] else ''
                supplier_summary = esc(o['supplier_summary']) if o['supplier_summary'] else 'No farm offers were reserved for this order'
                planning=(f'Route: {o["planning_status"]}' if o['planning_status'] else 'Route: waiting for vendor confirmations')
                if o['planning_error']: planning+=f' · {esc(o["planning_error"])}'
                pin_form=''
                if not o['location_pinned'] and o['delivery_address']:
                    pin_form=f'<form method="post" action="/ui/operations/order-location">{form_csrf(user)}<input type="hidden" name="id" value="{esc(o["id"])}"><label>Confirm delivery address</label><input name="address" value="{esc(o["delivery_address"])}" required><button class="secondary">Find address and continue routing</button></form>'
                breakdown=(f'Produce ₹{int(o["items_subtotal_paise"])/100:.2f} · Platform ₹{int(o["platform_fee_paise"] or 0)/100:.2f} · Delivery & driver ₹{int(o["delivery_fee_paise"] or 0)/100:.2f}' if o['items_subtotal_paise'] is not None else 'Fee breakdown unavailable for this older order')
                payment_form=''
                if o['status']=='delivered' and o['payment_method']=='cash_on_delivery' and o['payment_status']=='pending':
                    payment_form=f'<form method="post" action="/ui/operations/orders/{esc(o["id"])}/cash-collected">{form_csrf(user)}<button class="secondary">Confirm cash collected</button></form>'
                payment_method = "Cash on delivery" if o['payment_method'] == 'cash_on_delivery' else "Online payment"
                order_cards+=f'<article class="card ops-order-card"><div class="ops-order-head"><div><small>Order · {esc(str(o["id"])[-8:])} · {esc(o["created_at"])}</small><h3>{esc(o["status"].replace("_"," ").title())}</h3></div><b class="stock">{price}</b></div><div class="ops-order-grid"><p><b>Customer</b><br>{esc(o["customer_name"])}</p><p><b>Items</b><br>{esc(o["items"] or "No line items")}</p><p><b>Deliver to</b><br>{esc(o["delivery_address"] or "Address pending")}</p><p><b>Payment</b><br>{payment_method} · {esc(o["payment_status"])}</p><p><b>Fee breakdown</b><br>{breakdown}</p><p><b>Farm supply</b><br>{supply}</p><p><b>Driver</b><br>{assigned_driver_str}</p><p><b>Delivery estimate</b><br>{eta}</p></div><details class="ops-details"><summary>Farm supply and driver allocation details</summary><p><b>Farm commitments:</b> {supplier_summary}</p><p>{esc(planning)}</p><p>Allocation: <b>{alloc_status}</b> · {eligible_cnt} eligible · {radius_str} search radius · {alloc_attempts} attempt(s)</p><p>Offer expiry: {expiry_str}</p><p>Offer history: {driver_summary}</p>{failure_str}</details>{payment_form}{pin_form}</article>'
            if not order_cards: order_cards='<p>No customer orders yet.</p>'
            demo_tools = ''
            if os.getenv("APP_ENV") != "production":
                demo_tools = (
                    '<details class="ops-tools"><summary>Development tools</summary><form method="post" action="/ui/operations/simulate">' + form_csrf(user) +
                '<label>Farms</label><input name="farms" type="number" value="5" min="1" max="100">'
                '<label>Offers per farm</label><input name="offers" type="number" value="3" min="1" max="20">'
                '<label>Seed</label><input name="seed" type="number" value="42"><button>Generate demo data</button></form></details>'
                )
            operations_sections = [
                ("overview", "Overview"),
                ("orders", "Customer orders"),
                ("logistics", "Delivery logistics"),
                ("people", "People & applications"),
                ("reports", "Reports"),
            ]
            section_links = []
            for key, label in operations_sections:
                current = ' aria-current="page"' if section == key else ""
                section_links.append(f'<a href="/ui/dashboard?section={key}"{current}>{label}</a>')
            section_nav = '<div class="ops-section-nav" aria-label="Operations dashboard sections">' + ''.join(section_links) + '</div>'
            heading = (
                '<div class="ops-heading"><span class="eyebrow">Manage FarmFresh</span>'
                '<h1>Operations</h1><p class="muted">Review orders, delivery progress, and role applications.</p></div>'
                + section_nav
            )
            if section == "overview":
                section_cards = (
                    '<div class="ops-dashboard-grid">'
                    '<a class="ops-dashboard-card" href="/ui/dashboard?section=orders"><b>Customer orders</b><span>Review payments, farm confirmations, and assigned drivers.</span></a>'
                    '<a class="ops-dashboard-card" href="/ui/dashboard?section=logistics"><b>Delivery logistics</b><span>Monitor route planning, driver search, and delivery stops.</span></a>'
                    '<a class="ops-dashboard-card" href="/ui/dashboard?section=people"><b>People & applications</b><span>Manage customers and approve farmer or delivery-agent applications.</span></a>'
                    '<a class="ops-dashboard-card" href="/ui/dashboard?section=reports"><b>Reports</b><span>Review recent demand and upcoming farm commitments.</span></a>'
                    '</div>'
                )
                body = heading + '<section><h2>Order status overview</h2><div class="ops-status-grid">' + insights + '</div></section>' + section_cards + demo_tools
            elif section == "orders":
                body = heading + '<section><h2>Customer orders</h2><p class="muted">Order, payment, farm supply, and assigned delivery partner.</p><div class="grid">' + order_cards + '</div></section>'
            elif section == "logistics":
                body = heading + '<section><h2>Delivery logistics</h2><p class="muted">The route worker plans after farm confirmations, then searches for an available delivery agent and sends an offer. An offer is not an assignment until accepted.</p>' + table([dict(r) for r in jobs], [('status','Route status'),('error','Attention needed'),('created_at','Created')]) + '<h3>Route stops updated in the last 7 days</h3>' + table([dict(r) for r in route_counts], [('status','Status'),('stop_count','Stops')]) + '</section>'
            elif section == "people":
                body = heading + '<section><h2>Customers, farmers & delivery agents</h2><p class="muted">Customers place orders; farmers manage their own farms and produce; delivery agents receive offers after approval.</p><div class="grid">' + account_cards + '</div></section>'
            else:
                body = heading + '<section><h2>Demand & fulfillment reports</h2><p class="muted">Demand values are a historical baseline, not a trained forecast.</p>' + table([dict(r) for r in demand], [('name','Produce'),('unit','Unit'),('daily_mean','Daily mean'),('daily_variability','Variability')]) + '<h3>Farm commitments due in 7 days</h3>' + table([dict(r) for r in upcoming], [('name','Produce'),('status','Status'),('requests','Requests'),('confirmed_qty','Confirmed quantity')]) + '</section>'
    return page("Dashboard", body, user, notice)


@router.get("/ui/search", response_class=HTMLResponse)
async def search(request: Request, product_id: UUID, quantity: float, lat: float, lon: float):
    user=await current_user(request)
    if not user or user["role"]!="customer": return RedirectResponse("/ui/login",303)
    if not math.isfinite(quantity) or quantity<=0 or not -90<=lat<=90 or not -180<=lon<=180:
        raise HTTPException(422,"Enter a positive quantity and valid coordinates")
    async with get_pool(request).acquire() as conn:
        rows=await conn.fetch("""WITH origin AS(SELECT ST_SetSRID(ST_MakePoint($1,$2),4326)::geography p) SELECT f.name farm,o.id offer_id,o.available_quantity,o.unit,o.harvest_date,o.quality_grade,ST_Distance(f.location,origin.p)::int distance_m,(SELECT id FROM farm_photos WHERE farm_id=f.id ORDER BY created_at DESC LIMIT 1) photo_id FROM farms f JOIN produce_offers o ON o.farm_id=f.id CROSS JOIN origin WHERE f.status='active' AND o.status='available' AND o.harvest_date>=CURRENT_DATE AND o.product_id=$3 AND o.available_quantity >= $4 AND ST_DWithin(f.location,origin.p,25000) ORDER BY distance_m LIMIT 50""",lon,lat,product_id,quantity)
    cards = ''
    for r in rows:
        photo = f'<img alt="Farm photo" style="max-width:220px;max-height:150px" src="/ui/photos/{esc(r["photo_id"])}">' if r["photo_id"] else ''
        cards += f'<article class="card">{photo}<h2>{esc(r["farm"])}</h2><p>{esc(r["available_quantity"])} {esc(r["unit"])} · harvest {esc(r["harvest_date"])} · {esc(r["distance_m"])} m away</p><p>Quality grade: {esc(r["quality_grade"] or "Not checked")}</p></article>'
    if not cards:
        cards = '<p>No nearby farms matched this product and quantity.</p>'
    body='<h1>Nearby produce</h1><div class="grid">'+cards+'</div><p><a href="/ui/dashboard">Back to dashboard</a></p>'
    return page("Farm search",body,user)


@router.get("/ui/photos/{photo_id}")
async def ui_photo(request: Request, photo_id: UUID):
    from fastapi.responses import Response
    user=await current_user(request)
    if not user: return RedirectResponse('/ui/login',303)
    async with get_pool(request).acquire() as conn:
        row=await conn.fetchrow("SELECT content_type,data FROM farm_photos WHERE id=$1",photo_id)
    if not row: raise HTTPException(404,'Photo not found')
    return Response(bytes(row['data']),media_type=row['content_type'],headers={'Cache-Control':'private, max-age=300','X-Content-Type-Options':'nosniff'})


async def form_user(request, form, role=None):
    check_csrf(request,form); user=await current_user(request)
    if not user: raise HTTPException(401,"Sign in required")
    if role and user["role"] not in role: raise HTTPException(403,"Not authorized")
    return user


@router.post("/ui/customer/order")
async def customer_order(request: Request):
    form=await request.form(); user=await form_user(request,form,{"customer"})
    payment_method=str(form.get('payment_method','cash_on_delivery'))
    if payment_method not in {'cash_on_delivery','razorpay'} or (payment_method=='razorpay' and not razorpay_configured()):
        raise HTTPException(422,'Choose an available payment method')
    try:
        lat=float(form['lat']) if form.get('lat') else None
        lon=float(form['lon']) if form.get('lon') else None
        if (lat is None)!=(lon is None): raise ValueError()
        if lat is not None and (not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180): raise ValueError()
        address=str(form.get('delivery_address','')).strip()[:500]
        if lat is None and address:
            try:
                point=await geocode_address(address,request.app.state.cache)
                if point: lat,lon=point
            except Exception as exc:
                log.warning('Configured address lookup failed (%s)',type(exc).__name__)
                if os.getenv('APP_ENV') == 'production':
                    return RedirectResponse('/ui/checkout?notice=Address+lookup+failed.+Check+the+address+or+use+your+current+location',303)
        if lat is not None and not address:
            try: address=await reverse_geocode_point(lat,lon,request.app.state.cache) or ''
            except Exception as exc:
                log.warning('Configured reverse geocoder failed (%s)',type(exc).__name__)
                if os.getenv('APP_ENV') == 'production':
                    return RedirectResponse('/ui/checkout?notice=Could+not+find+a+street+address.+Enter+your+address+or+try+again',303)
        if not address and lat is None: raise ValueError()
        if not address: address='GPS location'
    except Exception: return RedirectResponse('/ui/checkout?notice=Add+an+address+or+allow+location',303)
    if os.getenv('APP_ENV') == 'production' and (lat is None or address == 'GPS location'):
        return RedirectResponse('/ui/checkout?notice=Find+your+address+or+share+your+current+location+and+add+a+street+address',303)
    lines=[]
    cart=session_cart(request)
    if not cart: raise HTTPException(422,'Your cart is empty')
    async with get_pool(request).acquire() as conn:
        products=await conn.fetch("SELECT id,default_unit FROM products WHERE status='active' AND id=ANY($1::uuid[])",[UUID(k) for k in cart])
    if len(products)!=len(cart): raise HTTPException(409,'An item in your cart is no longer available; remove it and try again')
    for product in products:
        try: qty=Decimal(cart.get(str(product["id"]),'0'))
        except InvalidOperation: raise HTTPException(422,'Enter valid product quantities')
        if not qty.is_finite() or qty<=0 or qty.as_tuple().exponent < -3 or qty.adjusted() >= 9:
            raise HTTPException(422,'Quantity must fit numeric(12,3) and be non-negative')
        lines.append((product['id'],qty,product['default_unit'],bool(form.get(f'substitute_{product["id"]}'))))
    if not lines: raise HTTPException(422,'Choose at least one product quantity')
    order_id=uuid4(); key='ui-'+secrets.token_urlsafe(18)
    hash_payload=json.dumps({"lines":[[str(x[0]),str(x[1]),x[3]] for x in lines],"address":address,"lat":lat,"lon":lon},sort_keys=True,separators=(',',':'))
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            cart={str(product):str(qty) for product,qty,_,_ in lines}
            quote=await quote_basket(conn,cart,lat,lon,lock=True)
            if quote['missing']:
                message='Stock is not available for every item: '+'; '.join(quote['missing'])+'. Update your cart and try again.'
                return RedirectResponse('/ui/checkout?notice='+urllib.parse.quote(message),303)
            if not quote['all_priced']:
                message='A farm has not set a price for every item. Please try again after the vendor updates its offer.'
                return RedirectResponse('/ui/checkout?notice='+urllib.parse.quote(message),303)
            has_commitments=any(plan['selected'] for plan in quote['plans'])
            stock_complete=has_commitments and not quote['missing']
            initial_status='confirmed' if stock_complete else 'needs_review'
            await conn.execute("INSERT INTO orders(id,customer_id,status,delivery_point,delivery_address,delivery_window,estimated_total_paise,items_subtotal_paise,platform_fee_paise,delivery_fee_paise,payment_method,payment_status,estimated_delivery_minutes,estimated_route_distance_m,idempotency_key,request_hash) VALUES($1,$2,$3,CASE WHEN $4::double precision IS NULL THEN NULL ELSE ST_SetSRID(ST_MakePoint($5,$4),4326)::geography END,$6,NULL,$7,$8,$9,$10,$11,'pending',$12,$13,$14,$15)",order_id,user['id'],initial_status,lat,lon,address,quote['total_paise'],quote['items_paise'],quote['platform_fee_paise'],quote['delivery_fee_paise'],payment_method,quote['eta_minutes'],quote['distance_metres'],key,hashlib.sha256(hash_payload.encode()).hexdigest())
            plan_by_product={plan['product_id']:plan for plan in quote['plans']}
            for product,qty,unit,substitute in lines:
                line_id=await conn.fetchval("INSERT INTO order_lines(order_id,product_id,quantity,unit,allow_substitution) VALUES($1,$2,$3,$4,$5) RETURNING id",order_id,product,qty,unit,substitute)
                plan=plan_by_product[product]
                for picked in plan['selected']:
                    offer=picked['offer']; take=picked['quantity']; commitment_id=uuid4()
                    changed=await conn.execute("UPDATE produce_offers SET available_quantity=available_quantity-$2,status=CASE WHEN available_quantity-$2<=0 THEN 'committed' ELSE status END WHERE id=$1 AND available_quantity >= $2",offer['offer_id'],take)
                    if changed!='UPDATE 1': raise HTTPException(409,'Produce availability changed; please review your cart and try again')
                    ckey=f'order:{order_id}:offer:{offer["offer_id"]}:line:{line_id}'
                    digest=hashlib.sha256(f'{order_id}:{line_id}:{offer["offer_id"]}:{take}'.encode()).hexdigest()
                    await conn.execute("""INSERT INTO vendor_commitments(id,farm_id,product_id,delivery_date,requested_quantity,confirmed_quantity,unit,ready_by,confirmed_ready_at,status,idempotency_key,request_hash,order_id,order_line_id,offer_id)
                        VALUES($1,$2,$3,CURRENT_DATE,$4,$4,$5,coalesce($6,now()+interval '6 hours'),coalesce($6,now()+interval '6 hours'),'confirmed',$7,$8,$9,$10,$11)""",
                        commitment_id,offer['farm_id'],product,take,unit,offer['ready_at'],ckey,digest,order_id,line_id,offer['offer_id'])
            if initial_status=='confirmed':
                await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'received','confirmed','Stock reserved from the vendor’s current inventory')",order_id)
                if lat is not None:
                    await queue_order_route(conn,order_id)
            else:
                await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'received','needs_review','No vendor offers are currently available')",order_id)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.received',$2::jsonb)",order_id,json.dumps({'order_id':str(order_id),'status':initial_status}))
    request.session['cart']={}
    return RedirectResponse(f'/ui/customer/orders/{order_id}',303)


@router.post("/ui/customer/orders/{order_id}/payment-intent")
async def customer_payment_intent(request: Request, order_id: UUID):
    form=await request.form(); user=await form_user(request,form,{"customer"})
    if not razorpay_configured(): raise HTTPException(503,'Online payments are not configured')
    pool=get_pool(request)
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                order=await conn.fetchrow("SELECT status,payment_method,payment_status,estimated_total_paise FROM orders WHERE id=$1 AND customer_id=$2 FOR UPDATE",order_id,user['id'])
                if not order: raise HTTPException(404,'Order not found')
                if order['payment_method']!='razorpay': raise HTTPException(409,'This order was placed with a different payment method')
                if order['status']!='dispatched': raise HTTPException(409,'Online payment opens when your driver starts delivery and the final route fee is known')
                if order['payment_status']=='paid': raise HTTPException(409,'This order is already paid')
                amount=int(order['estimated_total_paise'] or 0)
                if amount<=0: raise HTTPException(409,'The order has no final payable amount yet')
                existing=await conn.fetchrow("SELECT provider_order_id,amount_paise,currency FROM payment_transactions WHERE order_id=$1 AND status IN ('created','failed')",order_id)
                if existing:
                    if int(existing['amount_paise'])!=amount: raise HTTPException(409,'Order total changed; contact platform support before paying')
                    provider_order_id=existing['provider_order_id']; currency=existing['currency']
                    await conn.execute("UPDATE orders SET payment_status='pending' WHERE id=$1 AND payment_status='failed'",order_id)
                else:
                    try: remote=await create_razorpay_order(amount,str(order_id))
                    except PaymentProviderError as exc: raise HTTPException(502,str(exc)) from exc
                    provider_order_id=remote['id']; currency=remote.get('currency','INR')
                    await conn.execute("INSERT INTO payment_transactions(id,order_id,provider,provider_order_id,amount_paise,currency,status) VALUES($1,$2,'razorpay',$3,$4,$5,'created')",uuid4(),order_id,provider_order_id,amount,currency)
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(409,'Payment is already being initialized; refresh and try again') from exc
    return JSONResponse({'key_id':razorpay_key_id(),'provider_order_id':provider_order_id,'amount':amount,'currency':currency})


@router.post("/ui/customer/orders/{order_id}/payment-verify")
async def customer_payment_verify(request: Request, order_id: UUID):
    form=await request.form(); user=await form_user(request,form,{"customer"})
    payment_id=str(form.get('razorpay_payment_id','')).strip()
    callback_order_id=str(form.get('razorpay_order_id','')).strip()
    signature=str(form.get('razorpay_signature','')).strip()
    async with get_pool(request).acquire() as conn:
        txn=await conn.fetchrow("SELECT t.provider_order_id,t.amount_paise,t.currency,o.payment_status FROM payment_transactions t JOIN orders o ON o.id=t.order_id WHERE t.order_id=$1 AND o.customer_id=$2",order_id,user['id'])
    if not txn or not payment_id or callback_order_id!=txn['provider_order_id'] or not verify_checkout_signature(txn['provider_order_id'],payment_id,signature):
        raise HTTPException(400,'Payment signature could not be verified')
    try: payment=await fetch_razorpay_payment(payment_id)
    except PaymentProviderError as exc: raise HTTPException(502,str(exc)) from exc
    if payment.get('order_id')!=txn['provider_order_id'] or int(payment.get('amount',-1))!=int(txn['amount_paise']) or payment.get('currency')!=txn['currency']:
        raise HTTPException(400,'Payment details do not match this order')
    if payment.get('status')!='captured':
        return JSONResponse({'status':'pending','message':'Payment is awaiting the provider’s capture confirmation.'},status_code=202)
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            await conn.execute("UPDATE payment_transactions SET provider_payment_id=$2,status='captured',updated_at=now() WHERE order_id=$1",order_id,payment_id)
            await conn.execute("UPDATE orders SET payment_status='paid',updated_at=now() WHERE id=$1 AND payment_status<>'paid'",order_id)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload,idempotency_key,request_hash) VALUES('order',$1,'order.payment_captured',$2::jsonb,$3,$4) ON CONFLICT(idempotency_key) DO NOTHING",order_id,json.dumps({'order_id':str(order_id),'provider':'razorpay'}),f'payment-captured:{order_id}',hashlib.sha256(str(order_id).encode()).hexdigest())
    return JSONResponse({'status':'paid','message':'Payment verified successfully.'})


@router.post("/v1/payments/razorpay/webhook")
async def razorpay_webhook(request: Request):
    raw=await request.body()
    signature=request.headers.get('X-Razorpay-Signature','')
    event_id=request.headers.get('X-Razorpay-Event-Id') or hashlib.sha256(raw).hexdigest()
    from app.payments import verify_webhook_signature
    if not verify_webhook_signature(raw,signature): raise HTTPException(400,'Invalid payment webhook signature')
    try: payload=json.loads(raw); event_type=str(payload['event']); data=payload.get('payload',{})
    except Exception: raise HTTPException(400,'Invalid payment webhook payload')
    entity=None
    if event_type.startswith('payment.'):
        entity=(data.get('payment') or {}).get('entity')
    elif event_type=='refund.processed':
        entity=(data.get('refund') or {}).get('entity')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            inserted=await conn.fetchval("INSERT INTO payment_webhook_events(event_id,event_type) VALUES($1,$2) ON CONFLICT DO NOTHING RETURNING event_id",event_id,event_type)
            if not inserted: return {'received':True,'duplicate':True}
            txn=None
            if entity and event_type=='refund.processed':
                txn=await conn.fetchrow("SELECT order_id,amount_paise FROM payment_transactions WHERE provider_payment_id=$1 FOR UPDATE",entity.get('payment_id'))
            elif entity:
                txn=await conn.fetchrow("SELECT order_id,amount_paise FROM payment_transactions WHERE provider_order_id=$1 FOR UPDATE",entity.get('order_id'))
            if txn and event_type=='payment.captured' and int(entity.get('amount',-1))==int(txn['amount_paise']):
                await conn.execute("UPDATE payment_transactions SET provider_payment_id=$2,status='captured',updated_at=now() WHERE order_id=$1",txn['order_id'],entity.get('id'))
                await conn.execute("UPDATE orders SET payment_status='paid',updated_at=now() WHERE id=$1",txn['order_id'])
                await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload,idempotency_key,request_hash) VALUES('order',$1,'order.payment_captured',$2::jsonb,$3,$4) ON CONFLICT(idempotency_key) DO NOTHING",txn['order_id'],json.dumps({'order_id':str(txn['order_id']),'provider':'razorpay'}),f'payment-captured:{txn["order_id"]}',hashlib.sha256(str(txn['order_id']).encode()).hexdigest())
            elif txn and event_type=='payment.failed':
                await conn.execute("UPDATE payment_transactions SET provider_payment_id=$2,status='failed',updated_at=now() WHERE order_id=$1",txn['order_id'],entity.get('id'))
                await conn.execute("UPDATE orders SET payment_status='failed',updated_at=now() WHERE id=$1 AND payment_status='pending'",txn['order_id'])
            elif txn and event_type=='refund.processed' and int(entity.get('amount',0))>=int(txn['amount_paise']):
                await conn.execute("UPDATE payment_transactions SET status='refunded',updated_at=now() WHERE order_id=$1",txn['order_id'])
                await conn.execute("UPDATE orders SET payment_status='refunded',updated_at=now() WHERE id=$1",txn['order_id'])
            await conn.execute("UPDATE payment_webhook_events SET processed_at=now() WHERE event_id=$1",event_id)
    return {'received':True}


@router.post("/ui/location/resolve")
async def resolve_ui_location(request: Request):
    form=await request.form(); check_csrf(request,form)
    address=' '.join(str(form.get('address','')).split())[:500]
    if len(address)<5:
        return JSONResponse({'detail':'Enter a more complete delivery address.'},status_code=422)
    if not os.getenv('GEOCODER_URL','').strip():
        return JSONResponse({'detail':'Address lookup is not configured yet. Set GEOCODER_URL in .env, restart the app, or use your current location.'},status_code=503)
    try:
        point=await geocode_address(address,request.app.state.cache)
    except Exception as exc:
        log.warning('Address lookup provider failed (%s)',type(exc).__name__)
        return JSONResponse({'detail':'Address lookup service failed. Check the address or try your current location.'},status_code=502)
    if not point:
        return JSONResponse({'detail':'We could not match that address. Add the district, city, and postal code, or share your current location.'},status_code=404)
    return JSONResponse({'latitude':point[0],'longitude':point[1]})


@router.post("/ui/location/reverse")
async def reverse_ui_location(request: Request):
    form=await request.form(); check_csrf(request,form)
    try:
        lat=float(form.get('lat','')); lon=float(form.get('lon',''))
        if not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180: raise ValueError()
    except (TypeError,ValueError):
        return JSONResponse({'detail':'The browser location pin was invalid. Try sharing location again.'},status_code=422)
    if not os.getenv('GEOCODER_URL','').strip() and not os.getenv('GEOCODER_REVERSE_URL','').strip():
        return JSONResponse({'detail':'Reverse address lookup is not configured. Add a street address or landmark.'},status_code=503)
    try: address=await reverse_geocode_point(lat,lon,request.app.state.cache)
    except Exception as exc:
        log.warning('Reverse geocoder failed (%s)',type(exc).__name__)
        return JSONResponse({'detail':'Reverse address lookup failed. Add a street address or landmark.'},status_code=502)
    if not address:
        return JSONResponse({'detail':'No street address was found near this pin. Add a street address or landmark.'},status_code=404)
    return JSONResponse({'address':address})


@router.post("/ui/customer/cancel")
async def customer_cancel(request: Request):
    form=await request.form(); user=await form_user(request,form,{"customer"})
    try: oid=UUID(str(form['id']))
    except Exception: raise HTTPException(422,'Invalid order ID')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            old=await conn.fetchval("SELECT status FROM orders WHERE id=$1 AND customer_id=$2 FOR UPDATE",oid,user['id'])
            if old is None: raise HTTPException(404,'Order not found')
            if old not in {'received','sourcing','confirmed'}: raise HTTPException(409,'This order can no longer be cancelled from the customer portal')
            await conn.execute("UPDATE orders SET status='cancelled',updated_at=now() WHERE id=$1",oid)
            await release_order_offers(conn,oid)
            await release_driver_capacity_for_order(conn,oid,'cancelled')
            await conn.execute("UPDATE vendor_commitments SET status='cancelled',updated_at=now() WHERE order_id=$1 AND status IN ('requested','confirmed')",oid)
            await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,$2,'cancelled','Customer requested cancellation')",oid,old)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.cancelled',$2::jsonb)",oid,'{"order_id":"'+str(oid)+'"}')
    return RedirectResponse('/ui/dashboard?notice=Order+cancellation+recorded',303)


@router.post("/ui/farmer/commitment")
async def farmer_commitment(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    try:
        cid=UUID(str(form['id'])); state=str(form['status']); quantity=Decimal(str(form['quantity'])) if form.get('quantity') else None
        ready=datetime.fromisoformat(str(form['ready_at'])) if form.get('ready_at') else None
        if ready and ready.tzinfo is None: ready=ready.replace(tzinfo=timezone(timedelta(hours=5,minutes=30)))
        if state not in {'confirmed','shortfall','rejected'}: raise ValueError()
        if state in {'confirmed','shortfall'} and (quantity is None or not valid_quantity(quantity,True) or ready is None): raise ValueError()
    except Exception: raise HTTPException(422,'Check commitment response fields')
    async with get_pool(request).acquire() as conn:
        if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
        async with conn.transaction():
            row=await conn.fetchrow("UPDATE vendor_commitments SET status=$3,confirmed_quantity=$4,confirmed_ready_at=$5,response_note='Farmer portal response',updated_at=now() WHERE id=$1 AND farm_id=$2 AND status='requested' RETURNING id,order_id,offer_id,requested_quantity",cid,user['farm_id'],state,quantity,ready)
            if not row: raise HTTPException(404,'Request not found or already answered')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('vendor_commitment',$1,'vendor.commitment_responded',$2::jsonb)",cid,'{"commitment_id":"'+str(cid)+'","status":"'+state+'"}')
            if row['offer_id']:
                release=Decimal(row['requested_quantity'])-(quantity or Decimal(0))
                if release>0:
                    await conn.execute("UPDATE produce_offers SET available_quantity=available_quantity+$2,status='available' WHERE id=$1",row['offer_id'],release)
            if row['order_id']:
                await queue_order_route(conn,row['order_id'])
    return RedirectResponse('/ui/dashboard?notice=Commitment+response+saved',303)


@router.post("/ui/farmer/photo")
async def farmer_photo(request: Request, file: UploadFile=File(...), caption: str=Form(default=""), csrf: str=Form(...)):
    form={"csrf":csrf}; user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    if file.content_type not in {'image/jpeg','image/png','image/webp'}: raise HTTPException(415,'Upload JPEG, PNG, or WebP')
    data=await file.read(8*1024*1024+1)
    if not data or len(data)>8*1024*1024: raise HTTPException(413,'Photo limit is 8 MiB')
    if not is_image(file.content_type,data): raise HTTPException(415,'File contents do not match the selected image type')
    async with get_pool(request).acquire() as conn:
        await conn.execute("INSERT INTO farm_photos(farm_id,content_type,caption,data) VALUES($1,$2,$3,$4)",user['farm_id'],file.content_type,caption[:240],data)
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Photo+uploaded',303)


@router.post("/ui/farmer/offer")
async def farmer_offer(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    try:
        product=UUID(str(form['product_id'])); quantity=Decimal(str(form['quantity'])); harvest=datetime.fromisoformat(str(form['harvest_date'])).date()
        price=Decimal(str(form['price']))
        ready=datetime.fromisoformat(str(form['ready_at'])) if form.get('ready_at') else None
        if not valid_quantity(quantity) or not price.is_finite() or price<=0 or price>Decimal('100000') or harvest<datetime.now().date(): raise ValueError()
        if ready and ready.tzinfo is None: ready=ready.replace(tzinfo=timezone(timedelta(hours=5,minutes=30)))
    except Exception: raise HTTPException(422,'Check product, quantity, date, and readiness fields')
    async with get_pool(request).acquire() as conn:
        product_row=await conn.fetchrow("SELECT default_unit FROM products WHERE id=$1 AND status='active'",product)
        if not product_row: raise HTTPException(422,'Choose an active product')
        offer_id=uuid4()
        async with conn.transaction():
            await conn.execute("INSERT INTO produce_offers(id,farm_id,product_id,available_quantity,unit,unit_price_paise,harvest_date,ready_at,status) VALUES($1,$2,$3,$4,$5,$6,$7,$8,'available')",offer_id,user['farm_id'],product,quantity,product_row['default_unit'],int(price*100),harvest,ready)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.offer_created',$2::jsonb)",offer_id,'{"offer_id":"'+str(offer_id)+'"}')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Produce+offer+published',303)


@router.post("/ui/farmer/offer/update")
async def farmer_offer_update(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    try:
        offer_id=UUID(str(form['id'])); quantity=Decimal(str(form['quantity'])); price=Decimal(str(form['price']))
        if not quantity.is_finite() or quantity<0 or quantity.as_tuple().exponent < -3 or quantity.adjusted()>=9:
            raise ValueError()
        if not price.is_finite() or price<=0 or price>Decimal('100000') or price.as_tuple().exponent < -2:
            raise ValueError()
    except Exception: raise HTTPException(422,'Enter valid stock and a price with up to two decimal places')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            changed=await conn.fetchval("""UPDATE produce_offers SET available_quantity=$3,unit_price_paise=$4,
                status=CASE WHEN $3>0 THEN 'available' ELSE 'unavailable' END
                WHERE id=$1 AND farm_id=$2 RETURNING id""",offer_id,user['farm_id'],quantity,int(price*100))
            if not changed: raise HTTPException(404,'Offer not found for your farm')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.offer_stock_updated',$2::jsonb)",offer_id,json.dumps({'offer_id':str(offer_id),'available_quantity':str(quantity)}))
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Stock+and+price+updated',303)


@router.post("/ui/farmer/product")
async def farmer_product_create(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    name,category,unit,quantity,price,harvest=parse_farmer_product_form(form)
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            product_id=await conn.fetchval("INSERT INTO products(name,category,default_unit,max_transit_minutes) VALUES($1,$2,$3,720) ON CONFLICT(name) DO UPDATE SET status='active' RETURNING id",name,category,unit)
            offer_id=uuid4()
            await conn.execute("INSERT INTO produce_offers(id,farm_id,product_id,available_quantity,unit,unit_price_paise,harvest_date,status) VALUES($1,$2,$3,$4,$5,$6,$7,'available')",offer_id,user['farm_id'],product_id,quantity,unit,int(price*100),harvest)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.offer_created',$2::jsonb)",offer_id,json.dumps({'offer_id':str(offer_id),'product_id':str(product_id)}))
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Product+and+offer+published',303)


@router.post("/ui/farmer/withdraw")
async def farmer_withdraw_offer(request: Request):
    form=await request.form(); user=await form_user(request,form,{"farmer","vendor"})
    if not user['farm_id']: raise HTTPException(403,'Account is not linked to a farm')
    try: offer=UUID(str(form['id']))
    except Exception: raise HTTPException(422,'Invalid offer ID')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            row=await conn.fetchrow("UPDATE produce_offers SET status='unavailable' WHERE id=$1 AND farm_id=$2 AND status='available' RETURNING id",offer,user['farm_id'])
            if not row: raise HTTPException(404,'Available offer not found for your farm')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.offer_withdrawn',$2::jsonb)",offer,'{"offer_id":"'+str(offer)+'"}')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Offer+withdrawn',303)


@router.post("/ui/driver/response")
async def driver_response(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    try: aid=UUID(str(form['id'])); state=str(form['status'])
    except Exception: raise HTTPException(422,'Invalid assignment ID')
    if state not in {'accepted','declined'}: raise HTTPException(422,'Invalid response')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            try:
                await respond_to_assignment_atomic(
                    conn,
                    assignment_id=aid,
                    new_status=state,
                    driver_id=user['id'],
                )
            except KeyError as exc:
                raise HTTPException(404,'Assignment not found') from exc
            except ValueError as exc:
                raise HTTPException(409,str(exc)) from exc
    return RedirectResponse('/ui/dashboard?notice=Assignment+response+saved',303)


@router.post("/ui/driver/home-location")
async def driver_home_location(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    try:
        lat=float(form["latitude"]); lon=float(form["longitude"])
        if not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180:
            raise ValueError()
    except (KeyError,TypeError,ValueError):
        raise HTTPException(422,"Enter valid latitude and longitude")
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            await ensure_driver_profile(conn,user["id"],full_name=user["full_name"])
            await conn.execute(
                """
                UPDATE driver_profiles
                SET home_location=ST_SetSRID(ST_MakePoint($3,$2),4326)::geography,
                    updated_at=now()
                WHERE driver_id=$1
                """,
                user["id"],lat,lon,
            )
    return RedirectResponse("/ui/dashboard?notice=Dispatch+location+saved",303)


@router.post("/ui/driver/profile")
async def driver_profile_update(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    display_name=str(form.get("customer_display_name","")).strip()[:80] or None
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            await ensure_driver_profile(conn,user["id"],full_name=user["full_name"])
            await conn.execute(
                """
                UPDATE driver_profiles
                SET customer_display_name=$2, updated_at=now()
                WHERE driver_id=$1
                """,
                user["id"],
                display_name,
            )
    return RedirectResponse("/ui/dashboard?notice=Driver+profile+saved",303)


@router.post("/ui/driver/location")
async def driver_live_location(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    try:
        assignment_id=UUID(str(form['assignment_id']))
        lat=float(form['latitude']); lon=float(form['longitude']); accuracy=float(form.get('accuracy','0'))
        if not all(math.isfinite(v) for v in (lat,lon,accuracy)) or not -90<=lat<=90 or not -180<=lon<=180 or not 0<=accuracy<=10000: raise ValueError()
    except (KeyError,TypeError,ValueError): raise HTTPException(422,'Invalid driver location')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            assignment=await conn.fetchrow("""SELECT a.id,anchor.planning_job_id,anchor.vehicle_id FROM driver_task_assignments a
                JOIN route_stops anchor ON anchor.task_id=a.task_id
                WHERE a.id=$1 AND a.driver_id=$2 AND a.status='accepted'
                AND EXISTS(SELECT 1 FROM route_stops s WHERE s.planning_job_id=anchor.planning_job_id AND s.vehicle_id=anchor.vehicle_id AND s.status NOT IN ('delivered','failed'))""",assignment_id,user['id'])
            if not assignment: raise HTTPException(403,'No active accepted route is linked to this driver')
            order_ids=await conn.fetch("SELECT DISTINCT order_id FROM route_stops WHERE planning_job_id=$1 AND vehicle_id=$2 AND order_id IS NOT NULL AND stop_type='delivery' AND status NOT IN ('delivered','failed')",assignment['planning_job_id'],assignment['vehicle_id'])
            await conn.execute("""INSERT INTO driver_live_locations(driver_id,assignment_id,location,accuracy_metres,updated_at)
                VALUES($1,$2,ST_SetSRID(ST_MakePoint($3,$4),4326)::geography,$5,now())
                ON CONFLICT(driver_id) DO UPDATE SET assignment_id=EXCLUDED.assignment_id,location=EXCLUDED.location,accuracy_metres=EXCLUDED.accuracy_metres,updated_at=now()""",user['id'],assignment_id,lon,lat,accuracy)
            updated_at=datetime.now(timezone.utc).isoformat()
            tracking={'latitude':lat,'longitude':lon,'accuracy_metres':accuracy,'updated_at':updated_at}
            for item in order_ids:
                await set_json(request.app.state.cache,f"tracking:order:{item['order_id']}",tracking,45)
    return JSONResponse({'status':'sharing','updated_at':updated_at})


@router.post("/ui/driver/event")
async def driver_event(request: Request):
    form=await request.form(); user=await form_user(request,form,{"driver"})
    try: sid=UUID(str(form['id'])); event=str(form['event'])
    except Exception: raise HTTPException(422,'Invalid stop/event')
    if event not in {'arrived','picked_up','delivered','failed','quality_rejected'}: raise HTTPException(422,'Invalid event')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            row=await conn.fetchrow("""SELECT s.id,s.order_id,s.planning_job_id,s.vehicle_id,s.stop_type,s.status FROM route_stops s
                JOIN driver_task_assignments a ON a.driver_id=$2 AND a.status='accepted'
                JOIN route_stops anchor ON anchor.task_id=a.task_id AND anchor.planning_job_id=s.planning_job_id AND anchor.vehicle_id=s.vehicle_id
                WHERE s.id=$1""",sid,user['id'])
            if not row: raise HTTPException(404,'Assigned stop not found')
            if row['status'] in {'delivered','failed','quality_rejected'}:
                raise HTTPException(409,'This stop is already complete')
            if event=='picked_up' and row['stop_type']!='pickup':
                raise HTTPException(409,'Only a farm pickup stop can be confirmed as picked up')
            if event=='delivered':
                if row['stop_type']!='delivery':
                    raise HTTPException(409,'Only a delivery stop can be marked delivered')
                pickups_left=await conn.fetchval(
                    "SELECT count(*) FROM route_stops WHERE order_id=$1 AND stop_type='pickup' AND status<>'picked_up'",
                    row['order_id'],
                )
                if pickups_left:
                    raise HTTPException(409,'Confirm all farm pickups before marking this delivery complete')
            key='ui-'+secrets.token_urlsafe(18); eid=uuid4()
            await conn.execute("INSERT INTO delivery_events(id,route_stop_id,idempotency_key,request_hash,event_type,occurred_at,note) VALUES($1,$2,$3,$4,$5,now(),$6)",eid,sid,key,hashlib.sha256(f'{sid}:{event}:{form.get("note","")}'.encode()).hexdigest(),event,str(form.get('note',''))[:500])
            await conn.execute("UPDATE route_stops SET status=$2,updated_at=now() WHERE id=$1",sid,event)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('route_stop',$1,'delivery.event_recorded',$2::jsonb)",sid,'{"event_id":"'+str(eid)+'","event_type":"'+event+'"}')
            if event=='picked_up' and row['order_id']:
                pickups_left=await conn.fetchval(
                    "SELECT count(*) FROM route_stops WHERE order_id=$1 AND stop_type='pickup' AND status<>'picked_up'",
                    row['order_id'],
                )
                old=None
                if not pickups_left:
                    old=await conn.fetchval("UPDATE orders SET status='dispatched',updated_at=now() WHERE id=$1 AND status='planning' RETURNING status",row['order_id'])
                if old:
                    await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'planning','dispatched','Driver confirmed pickup')",row['order_id'])
                    await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.dispatched',$2::jsonb)",row['order_id'],json.dumps({'order_id':str(row['order_id'])}))
            if event=='delivered' and row['order_id']:
                remains=await conn.fetchval("SELECT count(*) FROM route_stops WHERE order_id=$1 AND stop_type='delivery' AND status<>'delivered'",row['order_id'])
                if remains==0:
                    old=await conn.fetchval("UPDATE orders SET status='delivered',updated_at=now() WHERE id=$1 AND status='dispatched' RETURNING status",row['order_id'])
                    if old:
                        await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'dispatched','delivered','All delivery stops completed')",row['order_id'])
                        await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.delivered',$2::jsonb)",row['order_id'],'{"order_id":"'+str(row['order_id'])+'"}')
                    await release_driver_capacity_for_order(conn,row['order_id'],'completed')
            if event=='failed' and row['order_id']:
                await release_driver_capacity_for_order(conn,row['order_id'],'cancelled')
    return RedirectResponse('/ui/dashboard?notice=Stop+event+recorded',303)


@router.post("/ui/operations/simulate")
async def operations_simulate(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try: farms=max(1,min(100,int(form['farms']))); offers=max(1,min(20,int(form['offers']))); seed=int(form['seed'])
    except Exception: raise HTTPException(422,'Invalid simulation values')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            product_count=await conn.fetchval("SELECT count(*) FROM products WHERE status='active'")
            if not product_count: raise HTTPException(409,'Add active products before generating demo data')
            frows=await conn.fetch("INSERT INTO farms(name,location) SELECT 'Demo Farm '||$1||'-'||n,ST_SetSRID(ST_MakePoint(77.0+((n*7919+$2)%1000)/10000.0,28.0+((n*3571+$2)%1000)/10000.0),4326)::geography FROM generate_series(1,$3) n RETURNING id",str(seed),seed,farms)
            ids=[r['id'] for r in frows]
            await conn.execute("INSERT INTO produce_offers(farm_id,product_id,available_quantity,unit,unit_price_paise,harvest_date,quality_grade) SELECT f.id,p.id,20+((g*37+$1)%181),p.default_unit,5000+((g*137+$1)%15000),CURRENT_DATE+((g*13+$1)%7)::int,'A' FROM unnest($2::uuid[]) WITH ORDINALITY f(id,fi) CROSS JOIN generate_series(1,$3) g CROSS JOIN LATERAL(SELECT id,default_unit FROM products WHERE status='active' ORDER BY id OFFSET ((f.fi+g+$1)%$4) LIMIT 1)p",seed,ids,offers,product_count)
    return RedirectResponse('/ui/dashboard?notice=Demo+farms+and+offers+created',303)


@router.post("/ui/operations/planning")
async def operations_planning(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try:
        raw=json.loads(str(form['payload']))
        payload=PlanningJobCreate.model_validate(raw)
    except Exception as exc:
        raise HTTPException(422,f'Invalid planning payload: {str(exc)[:500]}')
    job_id=uuid4(); key='ui-'+secrets.token_urlsafe(18)
    serialized=json.dumps(payload.model_dump(mode='json'),sort_keys=True,separators=(',',':'))
    digest=hashlib.sha256(serialized.encode()).hexdigest()
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            await conn.execute("INSERT INTO planning_jobs(id,status,idempotency_key,request_hash,payload) VALUES($1,'queued',$2,$3,$4::jsonb)",job_id,key,digest,serialized)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('planning_job',$1,'planning.requested',$2::jsonb)",job_id,'{"planning_job_id":"'+str(job_id)+'"}')
    return RedirectResponse('/ui/dashboard?notice=Planning+job+queued',303)


@router.post("/ui/operations/api-call", response_class=HTMLResponse)
async def operations_api_call(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    kind=str(form.get('kind',''))
    paths={'pay-quotes':'/v1/operations/pay-quotes','driver-allocations':'/v1/operations/driver-allocations'}
    if kind not in paths: raise HTTPException(422,'Unsupported operations action')
    try: payload=json.loads(str(form['payload']))
    except json.JSONDecodeError: raise HTTPException(422,'Request must be valid JSON')
    api_key=os.environ.get('API_KEY')
    if not api_key: raise HTTPException(503,'API_KEY is not configured')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=request.app),base_url='http://internal',timeout=15) as client:
        response=await client.post(paths[kind],json=payload,headers={'X-API-Key':api_key,'Idempotency-Key':'ui-'+secrets.token_urlsafe(18)})
    try: result=json.dumps(response.json(),indent=2,default=str)
    except Exception: result=response.text
    return page('Operations result',f'<h1>{esc(kind.replace("-"," ").title())} result</h1><section><p>HTTP {response.status_code}</p><pre style="white-space:pre-wrap;overflow-wrap:anywhere">{esc(result)}</pre><a href="/ui/dashboard">Back to operations</a></section>',await current_user(request))


@router.post("/ui/operations/order-status")
async def operations_order_status(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try: oid=UUID(str(form['id'])); target=str(form['status'])
    except Exception: raise HTTPException(422,'Invalid order/status')
    allowed={'received':{'sourcing','cancelled','needs_review'},'sourcing':{'confirmed','cancelled','needs_review'},'confirmed':{'planning','cancelled','needs_review'},'planning':{'dispatched','cancelled','needs_review'},'dispatched':{'delivered','needs_review'},'needs_review':{'sourcing','confirmed','planning','cancelled'}}
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            old=await conn.fetchval("SELECT status FROM orders WHERE id=$1 FOR UPDATE",oid)
            if old is None: raise HTTPException(404,'Order not found')
            if target not in allowed.get(old,set()): raise HTTPException(409,f'Invalid order transition {old} -> {target}')
            await conn.execute("UPDATE orders SET status=$2,updated_at=now() WHERE id=$1",oid,target)
            await conn.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,$2,$3,$4)",oid,old,target,str(form.get('note',''))[:500])
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,$2,$3::jsonb)",oid,'order.'+target,'{"order_id":"'+str(oid)+'"}')
    return RedirectResponse('/ui/dashboard?notice=Order+status+updated',303)


@router.post("/ui/operations/order-location")
async def operations_order_location(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    try:
        oid=UUID(str(form['id'])); address=str(form.get('address','')).strip()[:500]
        if not address: raise ValueError()
    except Exception: raise HTTPException(422,'Enter a valid order ID and delivery address')
    try:
        point=await geocode_address(address,request.app.state.cache)
    except (ValueError, httpx.HTTPError) as exc:
        log.warning("Operations delivery address lookup failed (%s)",type(exc).__name__)
        return RedirectResponse('/ui/dashboard?section=orders&notice=Address+lookup+failed.+Check+GEOCODER_URL+in+.env',303)
    if not point:
        return RedirectResponse('/ui/dashboard?section=orders&notice=Address+not+found.+Enter+a+full+street,+city,+and+postal+code',303)
    lat,lon=point
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            changed=await conn.fetchval("UPDATE orders SET delivery_address=$2,delivery_point=ST_SetSRID(ST_MakePoint($3,$4),4326)::geography,updated_at=now() WHERE id=$1 RETURNING id",oid,address,lon,lat)
            if not changed: raise HTTPException(404,'Order not found')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.delivery_location_added',$2::jsonb)",oid,json.dumps({"order_id":str(oid),"latitude":lat,"longitude":lon}))
            await queue_order_route(conn,oid)
    return RedirectResponse('/ui/dashboard?section=orders&notice=Delivery+pin+saved',303)


@router.post("/ui/operations/orders/{order_id}/cash-collected")
async def operations_cash_collected(request: Request, order_id: UUID):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            changed=await conn.fetchval("UPDATE orders SET payment_status='paid',updated_at=now() WHERE id=$1 AND status='delivered' AND payment_method='cash_on_delivery' AND payment_status='pending' RETURNING id",order_id)
            if not changed: raise HTTPException(409,'Only delivered cash-on-delivery orders awaiting collection can be marked paid')
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.cash_collected',$2::jsonb)",order_id,json.dumps({'order_id':str(order_id),'confirmed_by':str(user['id'])}))
    return RedirectResponse('/ui/dashboard?section=orders&notice=Cash+collection+recorded',303)


@router.post("/ui/operations/quality")
async def operations_quality(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try: offer=UUID(str(form['id'])); passed=str(form['passed'])=='true'; grade=str(form['grade'])[:40]; inspector=str(form['inspector'])[:120]
    except Exception: raise HTTPException(422,'Invalid check')
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            exists=await conn.fetchval("SELECT EXISTS(SELECT 1 FROM produce_offers WHERE id=$1)",offer)
            if not exists: raise HTTPException(404,'Offer not found')
            await conn.execute("INSERT INTO quality_checks(offer_id,grade,passed,inspector,notes) VALUES($1,$2,$3,$4,$5)",offer,grade,passed,inspector,str(form.get('notes',''))[:1000])
            if not passed: await conn.execute("UPDATE produce_offers SET status='unavailable' WHERE id=$1",offer)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,'produce.quality_checked',$2::jsonb)",offer,'{"offer_id":"'+str(offer)+'","passed":'+str(passed).lower()+'}')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Quality+check+saved',303)


@router.post("/ui/operations/commitment")
async def operations_commitment(request: Request):
    form=await request.form(); user=await form_user(request,form,{"operations"})
    try:
        farm=UUID(str(form['farm_id'])); product=UUID(str(form['product_id'])); qty=Decimal(str(form['quantity'])); day=datetime.fromisoformat(str(form['date'])).date(); ready=datetime.fromisoformat(str(form['ready_by']));
        if ready.tzinfo is None: ready=ready.replace(tzinfo=timezone(timedelta(hours=5,minutes=30)))
        if not valid_quantity(qty): raise ValueError()
    except Exception: raise HTTPException(422,'Check commitment fields')
    async with get_pool(request).acquire() as conn:
        cid=uuid4(); key='ui-'+secrets.token_urlsafe(18); digest=hashlib.sha256(f'{farm}:{product}:{day}:{qty}'.encode()).hexdigest()
        async with conn.transaction():
            await conn.execute("INSERT INTO vendor_commitments(id,farm_id,product_id,delivery_date,requested_quantity,unit,ready_by,status,idempotency_key,request_hash) VALUES($1,$2,$3,$4,$5,$6,$7,'requested',$8,$9)",cid,farm,product,day,qty,str(form['unit'])[:24],ready,key,digest)
            await conn.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('vendor_commitment',$1,'vendor.commitment_requested',$2::jsonb)",cid,'{"commitment_id":"'+str(cid)+'"}')
    return RedirectResponse('/ui/dashboard?notice=Commitment+request+created',303)


@router.post("/ui/operations/users")
async def operations_user_create(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    name=str(form.get('full_name','')).strip()[:120]; email=str(form.get('email','')).strip().lower(); phone=str(form.get('phone','')).strip()
    role=str(form.get('role',''))
    if not name or '@' not in email or not re.fullmatch(r"\+[1-9][0-9]{7,14}",phone) or role not in {'farmer','vendor','driver','operations'}:
        raise HTTPException(422,'Enter a name, valid email, international phone, and role')
    farm_id=UUID(str(form['farm_id'])) if form.get('farm_id') else None
    if role in {'farmer','vendor'} and not farm_id: raise HTTPException(422,'Farmer and vendor accounts must be linked to a farm')
    if role not in {'farmer','vendor'}: farm_id=None
    async with get_pool(request).acquire() as conn:
        try:
            new_user=await conn.fetchrow("INSERT INTO platform_users(full_name,email,phone,role,farm_id) VALUES($1,$2,$3,$4,$5) RETURNING id",name,email,phone,role,farm_id)
        except asyncpg.UniqueViolationError:
            raise HTTPException(409,'That email or phone is already registered')
        except asyncpg.CheckViolationError as exc:
            raise HTTPException(409,'The database role constraint is out of date. Apply migrations/007_vendor_role_constraint.sql, then retry.') from exc
        if role=='driver':
            await ensure_driver_profile(conn, new_user['id'], full_name=name)
            ready=await conn.fetch("SELECT id FROM orders WHERE status='confirmed' AND planning_job_id IS NULL AND delivery_point IS NOT NULL ORDER BY created_at LIMIT 100")
            for item in ready:
                try: await queue_order_route(conn,item['id'])
                except Exception: log.exception('Could not queue confirmed order %s after driver onboarding',item['id'])
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Role+account+created',303)


@router.post("/ui/operations/users/{account_id}/approve")
async def operations_user_approve(request: Request, account_id: UUID):
    form=await request.form(); await form_user(request,form,{"operations"})
    async with get_pool(request).acquire() as conn:
        async with conn.transaction():
            account=await conn.fetchrow(
                "SELECT id,role,farm_id,is_active FROM platform_users WHERE id=$1 FOR UPDATE",
                account_id,
            )
            if not account:
                raise HTTPException(404,"Account not found")
            if account["is_active"]:
                raise HTTPException(409,"This account is already active")
            if account["role"] not in {"farmer","driver"}:
                raise HTTPException(409,"Only farmer and delivery-agent applications can be approved here")
            if account["role"]=="farmer":
                if not account["farm_id"]:
                    raise HTTPException(409,"This farmer application has no registered farm")
                changed=await conn.execute(
                    "UPDATE farms SET status='active' WHERE id=$1 AND status='paused'",
                    account["farm_id"],
                )
                if changed!="UPDATE 1":
                    raise HTTPException(409,"The farm is not waiting for approval")
            else:
                await ensure_driver_profile(conn,account["id"])
            await conn.execute(
                "UPDATE platform_users SET is_active=true WHERE id=$1",
                account_id,
            )
    return RedirectResponse("/ui/dashboard?section=people&notice=Application+approved",303)


@router.post("/ui/operations/users/{account_id}/farm")
async def operations_user_farm_update(request: Request, account_id: UUID):
    form=await request.form(); await form_user(request,form,{"operations"})
    try: farm_id=UUID(str(form.get('farm_id','')))
    except (TypeError,ValueError): raise HTTPException(422,'Choose a valid farm')
    async with get_pool(request).acquire() as conn:
        exists=await conn.fetchval("SELECT EXISTS(SELECT 1 FROM farms WHERE id=$1 AND status='active')",farm_id)
        if not exists: raise HTTPException(422,'Choose an active farm')
        result=await conn.execute("UPDATE platform_users SET farm_id=$2 WHERE id=$1 AND role IN ('farmer','vendor')",account_id,farm_id)
        if result=='UPDATE 0': raise HTTPException(404,'Farmer or vendor account not found')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?section=people&notice=Farm+link+updated',303)


@router.post("/ui/operations/farm")
async def operations_farm_create(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    name=str(form.get('name','')).strip()[:160]
    address=str(form.get('address','')).strip()[:500]
    try:
        lat=float(form.get('lat','')) if form.get('lat') else None
        lon=float(form.get('lon','')) if form.get('lon') else None
        if (lat is None)!=(lon is None): raise ValueError()
    except (TypeError,ValueError): raise HTTPException(422,'Invalid farm location')
    if lat is None and address:
        try: point=await geocode_address(address,request.app.state.cache)
        except Exception as exc: raise HTTPException(422,'Farm address lookup failed; check GEOCODER_URL or use the device location') from exc
        if point: lat,lon=point
    if not name or not address or lat is None or lon is None or not math.isfinite(lat) or not math.isfinite(lon) or not -90<=lat<=90 or not -180<=lon<=180:
        raise HTTPException(422,'Enter the farm address and either allow this device location or configure GEOCODER_URL to look up addresses')
    async with get_pool(request).acquire() as conn:
        await conn.execute("INSERT INTO farms(name,address,location) VALUES($1,$2,ST_SetSRID(ST_MakePoint($3,$4),4326)::geography)",name,address,lon,lat)
    return RedirectResponse('/ui/dashboard?notice=Farm+created',303)


@router.post("/ui/operations/product")
async def operations_product_create(request: Request):
    form=await request.form(); await form_user(request,form,{"operations"})
    name=str(form.get('name','')).strip()[:120]
    category=str(form.get('category','')).strip()[:80]
    unit=str(form.get('unit','')).strip()[:24]
    try: transit=int(form.get('transit','240'))
    except (TypeError,ValueError): raise HTTPException(422,'Enter a valid maximum transit time')
    if not name or not category or not unit or transit<1 or transit>10080:
        raise HTTPException(422,'Enter product details and a transit time between 1 and 10080 minutes')
    async with get_pool(request).acquire() as conn:
        try: await conn.execute("INSERT INTO products(name,category,default_unit,max_transit_minutes) VALUES($1,$2,$3,$4)",name,category,unit,transit)
        except asyncpg.UniqueViolationError: raise HTTPException(409,'A product with that name already exists')
    await delete_keys(request.app.state.cache,"catalog:home:v1")
    return RedirectResponse('/ui/dashboard?notice=Product+created',303)


@router.post("/ui/logout")
async def logout(request: Request):
    form=await request.form(); check_csrf(request,form); request.session.clear()
    return RedirectResponse('/ui/login',303)
````

## File: app/main.py
````python
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID, uuid4

import asyncpg
from fastapi import Depends, FastAPI, Header, HTTPException, Query, UploadFile, File, Form, status
from fastapi.responses import Response
from starlette.middleware.sessions import SessionMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.db import get_connection, open_pool
from app.driver_allocation import release_driver_capacity_for_order, respond_to_assignment_atomic
from app.cache import open_cache
from app.allocation import solve_fair_allocation
from app.pricing import calculate_pay_quote
from app.schemas import (
    DriverAllocationRequest,
    DriverAssignmentResponse,
    DriverEventCreate,
    OrderCreate,
    ParcelSearch,
    PayQuoteRequest,
    PlanningJobCreate,
    VendorCommitmentCreate,
    VendorCommitmentResponse,
    canonical_order_payload,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.db_pool = await open_pool()
    app.state.cache = await open_cache()
    try:
        yield
    finally:
        if app.state.cache is not None:
            await app.state.cache.aclose()
        await app.state.db_pool.close()


app = FastAPI(
    title="Fresh Produce Fulfillment API",
    version="0.1.0",
    description=(
        "Fresh produce operations API and Python-rendered role UI for customer, farmer, "
        "driver, and operations workflows. Route optimization runs outside request handlers."
    ),
    lifespan=lifespan,
)
app.add_middleware(
    SessionMiddleware,
    # A stable development fallback keeps browser sessions valid through
    # `uvicorn --reload`. Production must supply a private SESSION_SECRET.
    secret_key=(
        os.environ.get("SESSION_SECRET")
        or os.environ.get("API_KEY")
        or ("local-only-change-before-deployment-session-secret" if os.environ.get("APP_ENV", "development") != "production" else secrets.token_urlsafe(32))
    ),
    same_site="lax",
    https_only=os.environ.get("APP_ENV") == "production",
)
from app.ui import router as ui_router

app.include_router(ui_router)
app.mount("/ui-assets", StaticFiles(directory=Path(__file__).resolve().parent.parent / "static"), name="ui-assets")

MAX_PHOTO_BYTES = 8 * 1024 * 1024
ALLOWED_PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp"}

Connection = Annotated[asyncpg.Connection, Depends(get_connection)]


async def require_api_key(
    x_api_key: Annotated[str | None, Header()] = None,
) -> None:
    expected = os.environ.get("API_KEY")
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API_KEY is not configured",
        )
    if x_api_key is None or not secrets.compare_digest(x_api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key",
        )


ApiKey = Annotated[None, Depends(require_api_key)]


def json_record(record: asyncpg.Record) -> dict[str, Any]:
    result = dict(record)
    for key, value in result.items():
        if isinstance(value, UUID):
            result[key] = str(value)
        elif hasattr(value, "isoformat"):
            result[key] = value.isoformat()
    return result


@app.get("/health")
async def health(connection: Connection) -> dict[str, str]:
    try:
        await connection.fetchval("SELECT 1")
    except asyncpg.PostgresError as error:
        raise HTTPException(status_code=503, detail="Database unavailable") from error
    return {"status": "ok", "database": "ok"}


@app.get("/v1/products", dependencies=[Depends(require_api_key)])
async def list_products(
    connection: Connection,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    rows = await connection.fetch(
        """
        SELECT id AS product_id, name, category, default_unit, max_transit_minutes
        FROM products
        WHERE status = 'active'
        ORDER BY name, id
        LIMIT $1 OFFSET $2
        """,
        limit,
        offset,
    )
    return {"items": [json_record(row) for row in rows], "limit": limit, "offset": offset}


@app.get("/v1/farms/search", dependencies=[Depends(require_api_key)])
async def search_farms(
    connection: Connection,
    latitude: Annotated[float, Query(ge=-90, le=90)],
    longitude: Annotated[float, Query(ge=-180, le=180)],
    product_id: UUID,
    quantity: Annotated[float, Query(gt=0)],
    radius_metres: Annotated[int, Query(ge=100, le=100_000)] = 25_000,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Return exact-radius matches; geography coordinates are lon/lat in WGS84."""
    rows = await connection.fetch(
        """
        WITH origin AS (
            SELECT ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography AS point
        )
        SELECT f.id AS farm_id, f.name AS farm_name, o.id AS offer_id,
               o.product_id, o.available_quantity, o.unit, o.harvest_date,
               o.quality_grade,
               ST_Distance(f.location, origin.point) AS distance_metres
        FROM farms AS f
        JOIN produce_offers AS o ON o.farm_id = f.id
        CROSS JOIN origin
        WHERE f.status = 'active'
          AND o.status = 'available'
          AND o.product_id = $3
          AND o.available_quantity >= $4
          AND o.harvest_date >= CURRENT_DATE
          AND ST_DWithin(f.location, origin.point, $5)
        ORDER BY distance_metres ASC, f.id ASC
        LIMIT $6 OFFSET $7
        """,
        longitude,
        latitude,
        product_id,
        quantity,
        radius_metres,
        limit,
        offset,
    )
    return {"items": [json_record(row) for row in rows], "limit": limit, "offset": offset}


@app.post("/v1/parcels/search", dependencies=[Depends(require_api_key)])
async def search_parcels(payload: ParcelSearch, connection: Connection) -> dict[str, Any]:
    """Find parcels intersecting a GeoJSON boundary using the GiST index."""
    try:
        rows = await connection.fetch(
            """
            WITH query_shape AS (
                SELECT ST_SetSRID(ST_GeomFromGeoJSON($1), 4326) AS shape
            )
            SELECT p.id AS parcel_id, p.farm_id, p.name,
                   ST_Area(p.shape::geography) AS area_sq_m
            FROM land_parcels AS p
            CROSS JOIN query_shape AS q
            WHERE ST_IsValid(q.shape)
              AND ST_Intersects(p.shape, q.shape)
              AND ($2::double precision IS NULL
                   OR ST_Area(p.shape::geography) >= $2)
            ORDER BY p.id
            LIMIT $3 OFFSET $4
            """,
            json.dumps(payload.geometry),
            payload.minimum_area_sq_m,
            payload.limit,
            payload.offset,
        )
    except asyncpg.PostgresError as error:
        raise HTTPException(status_code=422, detail="Invalid or unsupported GeoJSON geometry") from error
    return {"items": [json_record(row) for row in rows], "limit": payload.limit, "offset": payload.offset}


@app.post("/v1/orders", status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: OrderCreate,
    connection: Connection,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    _: ApiKey,
) -> dict[str, Any]:
    serialized = canonical_order_payload(payload)
    request_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    order_id = uuid4()

    async with connection.transaction():
        inserted = await connection.fetchrow(
            """
            INSERT INTO orders (
                id, customer_id, status, delivery_point, delivery_address, delivery_window,
                idempotency_key, request_hash
            ) VALUES (
                $1, $2, 'received',
                CASE WHEN $3::double precision IS NULL THEN NULL
                     ELSE ST_SetSRID(ST_MakePoint($3, $4), 4326)::geography END,
                $5, CASE WHEN $6::timestamptz IS NULL THEN NULL ELSE tstzrange($6, $7, '[)') END,
                $8, $9
            )
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id, status, created_at
            """,
            order_id,
            payload.customer_id,
            payload.delivery_longitude,
            payload.delivery_latitude,
            payload.delivery_address or "",
            payload.delivery_window_start,
            payload.delivery_window_end,
            idempotency_key,
            request_hash,
        )

        if inserted is None:
            existing = await connection.fetchrow(
                "SELECT id, status, created_at, request_hash FROM orders WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is None:
                raise HTTPException(status_code=409, detail="Idempotency conflict; retry request")
            if existing["request_hash"] != request_hash:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key was already used with a different order payload",
                )
            return {
                "order_id": str(existing["id"]),
                "status": existing["status"],
                "created_at": existing["created_at"].isoformat(),
                "replayed": True,
            }

        for line in payload.lines:
            await connection.execute(
                """
                INSERT INTO order_lines (order_id, product_id, quantity, unit, allow_substitution)
                VALUES ($1, $2, $3, $4, $5)
                """,
                inserted["id"],
                line.product_id,
                line.quantity,
                line.unit,
                line.allow_substitution,
            )

        await connection.execute(
            """
            INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
            VALUES ('order', $1, 'order.received', $2::jsonb)
            """,
            inserted["id"],
            json.dumps({"order_id": str(inserted["id"])}),
        )

    return {
        "order_id": str(inserted["id"]),
        "status": inserted["status"],
        "created_at": inserted["created_at"].isoformat(),
        "replayed": False,
    }


@app.get("/v1/orders/{order_id}", dependencies=[Depends(require_api_key)])
async def get_order(order_id: UUID, connection: Connection) -> dict[str, Any]:
    order = await connection.fetchrow(
        """
        SELECT id, customer_id, status, delivery_address, lower(delivery_window) AS delivery_window_start,
               upper(delivery_window) AS delivery_window_end, created_at
        FROM orders WHERE id = $1
        """,
        order_id,
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    lines = await connection.fetch(
        "SELECT product_id, quantity, unit, allow_substitution FROM order_lines WHERE order_id = $1",
        order_id,
    )
    return {**json_record(order), "lines": [json_record(line) for line in lines]}


@app.post("/v1/operations/vendor-commitments", status_code=status.HTTP_201_CREATED)
async def create_vendor_commitment(
    payload: VendorCommitmentCreate,
    connection: Connection,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    _: ApiKey,
) -> dict[str, Any]:
    serialized = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    request_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    commitment_id = uuid4()
    async with connection.transaction():
        inserted = await connection.fetchrow(
            """
            INSERT INTO vendor_commitments (
                id, farm_id, product_id, delivery_date, requested_quantity,
                unit, ready_by, status, idempotency_key, request_hash
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, 'requested', $8, $9)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id, status, created_at
            """,
            commitment_id,
            payload.farm_id,
            payload.product_id,
            payload.delivery_date,
            payload.requested_quantity,
            payload.unit,
            payload.ready_by,
            idempotency_key,
            request_hash,
        )
        if inserted is None:
            existing = await connection.fetchrow(
                "SELECT id, status, created_at, request_hash FROM vendor_commitments WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is None or existing["request_hash"] != request_hash:
                raise HTTPException(status_code=409, detail="Commitment idempotency-key conflict")
            inserted = existing
        else:
            await connection.execute(
                """
                INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
                VALUES ('vendor_commitment', $1, 'vendor.commitment_requested', $2::jsonb)
                """,
                inserted["id"],
                json.dumps({"commitment_id": str(inserted["id"])}),
            )
    return {
        "commitment_id": str(inserted["id"]),
        "status": inserted["status"],
        "created_at": inserted["created_at"].isoformat(),
    }


@app.patch("/v1/vendor/commitments/{commitment_id}/response")
async def respond_to_vendor_commitment(
    commitment_id: UUID,
    payload: VendorCommitmentResponse,
    connection: Connection,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    _: ApiKey,
) -> dict[str, Any]:
    serialized = json.dumps(
        {"commitment_id": str(commitment_id), **payload.model_dump(mode="json")},
        sort_keys=True,
        separators=(",", ":"),
    )
    request_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    async with connection.transaction():
        existing_event = await connection.fetchrow(
            "SELECT id, aggregate_id, request_hash FROM outbox_events WHERE idempotency_key = $1",
            idempotency_key,
        )
        if existing_event is not None:
            if existing_event["aggregate_id"] != commitment_id or existing_event["request_hash"] != request_hash:
                raise HTTPException(status_code=409, detail="Commitment-response idempotency-key conflict")
            row = await connection.fetchrow(
                "SELECT id, status, confirmed_quantity, confirmed_ready_at AS ready_at FROM vendor_commitments WHERE id = $1",
                commitment_id,
            )
            return json_record(row)

        row = await connection.fetchrow(
            """
            UPDATE vendor_commitments
            SET status = $2, confirmed_quantity = $3, confirmed_ready_at = $4,
                response_note = $5, updated_at = now()
                        WHERE id = $1 AND status = 'requested'
                            AND ($3::numeric IS NULL OR $3 <= requested_quantity)
            RETURNING id, status, confirmed_quantity, confirmed_ready_at AS ready_at
            """,
            commitment_id,
            payload.status.value,
            payload.confirmed_quantity,
            payload.ready_at,
            payload.note,
        )
        if row is None:
            existing_event = await connection.fetchrow(
                "SELECT aggregate_id, request_hash FROM outbox_events WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing_event is not None:
                if (
                    existing_event["aggregate_id"] != commitment_id
                    or existing_event["request_hash"] != request_hash
                ):
                    raise HTTPException(status_code=409, detail="Commitment-response idempotency-key conflict")
                replay = await connection.fetchrow(
                    "SELECT id, status, confirmed_quantity, confirmed_ready_at AS ready_at FROM vendor_commitments WHERE id = $1",
                    commitment_id,
                )
                return json_record(replay)

            existing = await connection.fetchrow(
                "SELECT requested_quantity, status FROM vendor_commitments WHERE id = $1",
                commitment_id,
            )
            if existing is None:
                raise HTTPException(status_code=404, detail="Vendor commitment not found")
            if (
                payload.confirmed_quantity is not None
                and payload.confirmed_quantity > existing["requested_quantity"]
            ):
                raise HTTPException(status_code=422, detail="Confirmed quantity exceeds requested quantity")
            raise HTTPException(status_code=409, detail="Vendor commitment is no longer awaiting response")
        await connection.execute(
            """
            INSERT INTO outbox_events (
                aggregate_type, aggregate_id, event_type, payload, idempotency_key, request_hash
            ) VALUES ('vendor_commitment', $1, 'vendor.commitment_responded', $2::jsonb, $3, $4)
            """,
            commitment_id,
            json.dumps({"commitment_id": str(commitment_id), "status": payload.status.value}),
            idempotency_key,
            request_hash,
        )
    return json_record(row)


@app.post("/v1/operations/planning-jobs", status_code=status.HTTP_202_ACCEPTED)
async def create_planning_job(
    payload: PlanningJobCreate,
    connection: Connection,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    _: ApiKey,
) -> dict[str, Any]:
    job_id = uuid4()
    job_payload = payload.model_dump(mode="json")
    serialized_payload = json.dumps(job_payload, sort_keys=True, separators=(",", ":"))
    request_hash = hashlib.sha256(serialized_payload.encode("utf-8")).hexdigest()
    async with connection.transaction():
        inserted = await connection.fetchrow(
            """
            INSERT INTO planning_jobs (id, status, idempotency_key, request_hash, payload)
            VALUES ($1, 'queued', $2, $3, $4::jsonb)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id, status, created_at
            """,
            job_id,
            idempotency_key,
            request_hash,
            serialized_payload,
        )
        if inserted is None:
            existing = await connection.fetchrow(
                "SELECT id, status, created_at, request_hash FROM planning_jobs WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is None:
                raise HTTPException(status_code=409, detail="Planning-job idempotency conflict")
            if existing["request_hash"] != request_hash:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key was already used with a different planning request",
                )
            inserted = existing
        else:
            await connection.execute(
                """
                INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
                VALUES ('planning_job', $1, 'planning.requested', $2::jsonb)
                """,
                inserted["id"],
                json.dumps({"planning_job_id": str(inserted["id"])}),
            )
    return {
        "planning_job_id": str(inserted["id"]),
        "status": inserted["status"],
        "created_at": inserted["created_at"].isoformat(),
        "status_url": f"/v1/operations/planning-jobs/{inserted['id']}",
    }


@app.post("/v1/operations/pay-quotes", status_code=status.HTTP_201_CREATED)
async def create_pay_quote(
    payload: PayQuoteRequest,
    connection: Connection,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    _: ApiKey,
) -> dict[str, Any]:
    serialized = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    request_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    quote_id = uuid4()
    quote_result = calculate_pay_quote(payload)
    quote_result["pay_quote_id"] = str(quote_id)

    async with connection.transaction():
        existing = await connection.fetchrow(
            "SELECT id, request_hash, result FROM pay_quotes WHERE idempotency_key = $1",
            idempotency_key,
        )
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise HTTPException(status_code=409, detail="Pay-quote Idempotency-Key conflict")
            result = existing["result"]
            if isinstance(result, str):
                result = json.loads(result)
            return {**result, "replayed": True}

        task_exists = await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM route_stops WHERE task_id = $1 AND status = 'planned')",
            payload.task_id,
        )
        if not task_exists:
            raise HTTPException(status_code=404, detail="Planned route task not found")

        inserted = await connection.fetchrow(
            """
            INSERT INTO pay_quotes (
                id, task_id, idempotency_key, request_hash, model_version,
                calibration, context, offered_compensation_cents,
                predicted_acceptance_minutes, target_acceptance_minutes,
                target_met, result
            ) VALUES (
                $1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, $8, $9, $10, $11, $12::jsonb
            )
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            quote_id,
            payload.task_id,
            idempotency_key,
            request_hash,
            payload.calibration.model_version,
            json.dumps(payload.calibration.model_dump(mode="json")),
            json.dumps({
                "density_index": payload.density_index,
                "unattended_share": payload.unattended_share,
                "is_evening": payload.is_evening,
                "target_acceptance_minutes": payload.target_acceptance_minutes,
            }),
            quote_result["offered_compensation_cents"],
            quote_result["predicted_acceptance_minutes"],
            payload.target_acceptance_minutes,
            quote_result["target_met"],
            json.dumps(quote_result),
        )
        if inserted is None:
            existing = await connection.fetchrow(
                "SELECT id, request_hash, result FROM pay_quotes WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is None or existing["request_hash"] != request_hash:
                raise HTTPException(status_code=409, detail="Pay-quote Idempotency-Key conflict")
            result = existing["result"]
            if isinstance(result, str):
                result = json.loads(result)
            return {**result, "replayed": True}

        await connection.execute(
            """
            INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
            VALUES ('pay_quote', $1, 'driver.pay_quote_created', $2::jsonb)
            """,
            quote_id,
            json.dumps({"pay_quote_id": str(quote_id), "task_id": str(payload.task_id)}),
        )
    return {**quote_result, "replayed": False}


@app.post("/v1/operations/driver-allocations", status_code=status.HTTP_201_CREATED)
async def create_driver_allocation(
    payload: DriverAllocationRequest,
    connection: Connection,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    _: ApiKey,
) -> dict[str, Any]:
    serialized = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    request_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    async with connection.transaction():
        existing_run = await connection.fetchrow(
            "SELECT id, request_hash, result FROM allocation_runs WHERE idempotency_key = $1",
            idempotency_key,
        )
        if existing_run is not None:
            if existing_run["request_hash"] != request_hash:
                raise HTTPException(status_code=409, detail="Allocation Idempotency-Key conflict")
            existing_result = existing_run["result"]
            if isinstance(existing_result, str):
                existing_result = json.loads(existing_result)
            return {**existing_result, "allocation_run_id": str(existing_run["id"]), "replayed": True}

    task_ids = [task.task_id for task in payload.tasks]
    known_tasks = await connection.fetch(
        "SELECT task_id FROM route_stops WHERE task_id = ANY($1::uuid[]) AND status = 'planned'",
        task_ids,
    )
    if {row["task_id"] for row in known_tasks} != set(task_ids):
        raise HTTPException(status_code=409, detail="All allocation tasks must be unassigned planned route stops")

    quote_ids = list({candidate.pay_quote_id for candidate in payload.candidates})
    quote_rows = await connection.fetch(
        """
        SELECT id, task_id, offered_compensation_cents, predicted_acceptance_minutes, target_met
        FROM pay_quotes WHERE id = ANY($1::uuid[])
        """,
        quote_ids,
    )
    quote_by_id = {row["id"]: dict(row) for row in quote_rows}
    if set(quote_by_id) != set(quote_ids):
        raise HTTPException(status_code=422, detail="Every candidate must reference a stored pay quote")
    task_by_id = {task.task_id: task for task in payload.tasks}
    for candidate in payload.candidates:
        quote = quote_by_id[candidate.pay_quote_id]
        if quote["task_id"] != candidate.task_id:
            raise HTTPException(status_code=422, detail="Pay quote does not belong to candidate task")
        if quote["offered_compensation_cents"] > task_by_id[candidate.task_id].compensation_budget_cents:
            raise HTTPException(status_code=422, detail="Pay quote exceeds task compensation budget")
        if not quote["target_met"] and not task_by_id[candidate.task_id].allow_target_miss:
            continue

    history_rows = await connection.fetch(
        """
        SELECT driver_id, count(*)::integer AS accepted_count
        FROM driver_task_assignments
        WHERE driver_id = ANY($1::uuid[])
          AND status = 'accepted'
          AND created_at >= now() - interval '7 days'
        GROUP BY driver_id
        """,
        [driver.driver_id for driver in payload.drivers],
    )
    recent_load = {row["driver_id"]: row["accepted_count"] for row in history_rows}
    result = await asyncio.to_thread(solve_fair_allocation, payload, quote_by_id, recent_load)
    run_id = uuid4()
    result["allocation_run_id"] = str(run_id)
    for assignment in result["assignments"]:
        assignment["assignment_id"] = str(uuid4())
    async with connection.transaction():
        inserted = await connection.fetchrow(
            """
            INSERT INTO allocation_runs (id, idempotency_key, request_hash, status, result)
            VALUES ($1, $2, $3, $4, $5::jsonb)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id
            """,
            run_id,
            idempotency_key,
            request_hash,
            result["status"],
            json.dumps(result),
        )
        if inserted is None:
            existing = await connection.fetchrow(
                "SELECT id, request_hash, result FROM allocation_runs WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is None or existing["request_hash"] != request_hash:
                raise HTTPException(status_code=409, detail="Allocation Idempotency-Key conflict")
            prior_result = existing["result"]
            if isinstance(prior_result, str):
                prior_result = json.loads(prior_result)
            return {**prior_result, "allocation_run_id": str(existing["id"]), "replayed": True}

        for assignment in result["assignments"]:
            task_id = UUID(assignment["task_id"])
            await connection.execute(
                """
                INSERT INTO driver_task_assignments (
                    id, allocation_run_id, task_id, driver_id, pay_quote_id,
                    compensation_cents, predicted_acceptance_minutes, fit_score
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                UUID(assignment["assignment_id"]), run_id, task_id, UUID(assignment["driver_id"]),
                UUID(assignment["pay_quote_id"]), assignment["compensation_cents"],
                assignment["predicted_acceptance_minutes"], assignment["fit_score"],
            )
            updated = await connection.execute(
                "UPDATE route_stops SET status = 'offered', updated_at = now() WHERE task_id = $1 AND status = 'planned'",
                task_id,
            )
            if updated != "UPDATE 1":
                raise HTTPException(status_code=409, detail="A route task was allocated concurrently; retry with a new key")
        await connection.execute(
            """
            INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
            VALUES ('allocation_run', $1, 'driver.allocation_created', $2::jsonb)
            """,
            run_id,
            json.dumps({
                "allocation_run_id": str(run_id),
                "assigned_count": result["assigned_count"],
                "status": result["status"],
            }),
        )
    return {**result, "replayed": False}


@app.patch("/v1/driver/assignments/{assignment_id}/response")
async def respond_to_driver_assignment(
    assignment_id: UUID,
    payload: DriverAssignmentResponse,
    connection: Connection,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    _: ApiKey,
) -> dict[str, Any]:
    serialized = json.dumps(
        {"assignment_id": str(assignment_id), **payload.model_dump(mode="json")},
        sort_keys=True,
        separators=(",", ":"),
    )
    request_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    async with connection.transaction():
        existing_event = await connection.fetchrow(
            "SELECT aggregate_id, request_hash FROM outbox_events WHERE idempotency_key = $1",
            idempotency_key,
        )
        if existing_event is not None:
            if existing_event["aggregate_id"] != assignment_id or existing_event["request_hash"] != request_hash:
                raise HTTPException(status_code=409, detail="Assignment-response Idempotency-Key conflict")
            row = await connection.fetchrow(
                "SELECT id, task_id, driver_id, status FROM driver_task_assignments WHERE id = $1",
                assignment_id,
            )
            if row is None:
                raise HTTPException(status_code=404, detail="Driver assignment not found")
            return {**json_record(row), "replayed": True}

        try:
            row = await respond_to_assignment_atomic(
                connection,
                assignment_id=assignment_id,
                new_status=payload.status.value,
                note=payload.note,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {**json_record(row), "replayed": False}


@app.get("/v1/operations/driver-allocations/{allocation_run_id}", dependencies=[Depends(require_api_key)])
async def get_driver_allocation(
    allocation_run_id: UUID,
    connection: Connection,
) -> dict[str, Any]:
    row = await connection.fetchrow(
        "SELECT id, status, result, created_at FROM allocation_runs WHERE id = $1",
        allocation_run_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Allocation run not found")
    result = row["result"]
    if isinstance(result, str):
        result = json.loads(result)
    return {**result, "allocation_run_id": str(row["id"]), "status": row["status"], "created_at": row["created_at"].isoformat()}


@app.get("/v1/operations/planning-jobs/{job_id}", dependencies=[Depends(require_api_key)])
async def get_planning_job(job_id: UUID, connection: Connection) -> dict[str, Any]:
    row = await connection.fetchrow(
        "SELECT id, status, payload, result, error, created_at, updated_at FROM planning_jobs WHERE id = $1",
        job_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Planning job not found")
    result = json_record(row)
    for field in ("payload", "result"):
        if isinstance(result[field], str):
            result[field] = json.loads(result[field])
    return result


@app.post("/v1/driver/stops/{stop_id}/events", status_code=status.HTTP_201_CREATED)
async def create_driver_event(
    stop_id: UUID,
    payload: DriverEventCreate,
    connection: Connection,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
    _: ApiKey,
) -> dict[str, Any]:
    event_id = uuid4()
    event_payload = {
        "route_stop_id": str(stop_id),
        **payload.model_dump(mode="json"),
    }
    serialized_payload = json.dumps(event_payload, sort_keys=True, separators=(",", ":"))
    request_hash = hashlib.sha256(serialized_payload.encode("utf-8")).hexdigest()
    async with connection.transaction():
        stop_exists = await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM route_stops WHERE id = $1)", stop_id
        )
        if not stop_exists:
            raise HTTPException(status_code=404, detail="Route stop not found")

        inserted = await connection.fetchrow(
            """
            INSERT INTO delivery_events (
                id, route_stop_id, idempotency_key, event_type, occurred_at,
                location, note, request_hash
            ) VALUES (
                $1, $2, $3, $4, $5,
                CASE WHEN $6::double precision IS NULL THEN NULL
                     ELSE ST_SetSRID(ST_MakePoint($6, $7), 4326)::geography END,
                $8, $9
            )
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id, event_type, occurred_at
            """,
            event_id,
            stop_id,
            idempotency_key,
            payload.event_type.value,
            payload.occurred_at,
            payload.longitude,
            payload.latitude,
            payload.note,
            request_hash,
        )
        if inserted is None:
            existing = await connection.fetchrow(
                "SELECT id, route_stop_id, event_type, occurred_at, request_hash FROM delivery_events WHERE idempotency_key = $1",
                idempotency_key,
            )
            if (
                existing is None
                or existing["route_stop_id"] != stop_id
                or existing["request_hash"] != request_hash
            ):
                raise HTTPException(status_code=409, detail="Idempotency-Key conflict")
            inserted = existing
        else:
            stop_state = await connection.fetchrow(
                "SELECT order_id,stop_type,status FROM route_stops WHERE id=$1",
                stop_id,
            )
            if not stop_state:
                raise HTTPException(status_code=404, detail="Route stop not found")
            if stop_state["status"] in {"delivered", "failed", "quality_rejected"}:
                raise HTTPException(status_code=409, detail="This stop is already complete")
            if payload.event_type.value == "picked_up" and stop_state["stop_type"] != "pickup":
                raise HTTPException(status_code=409, detail="Only a farm pickup stop can be confirmed as picked up")
            if payload.event_type.value == "delivered":
                if stop_state["stop_type"] != "delivery":
                    raise HTTPException(status_code=409, detail="Only a delivery stop can be marked delivered")
                pickups_left = await connection.fetchval(
                    "SELECT count(*) FROM route_stops WHERE order_id=$1 AND stop_type='pickup' AND status<>'picked_up'",
                    stop_state["order_id"],
                )
                if pickups_left:
                    raise HTTPException(status_code=409, detail="Confirm all farm pickups before marking this delivery complete")
            await connection.execute(
                "UPDATE route_stops SET status = $2, updated_at = now() WHERE id = $1",
                stop_id,
                payload.event_type.value,
            )
            if payload.event_type.value == "picked_up":
                order_id = stop_state["order_id"]
                if order_id is not None:
                    pickups_left = await connection.fetchval(
                        "SELECT count(*) FROM route_stops WHERE order_id=$1 AND stop_type='pickup' AND status<>'picked_up'",
                        order_id,
                    )
                    previous = None
                    if not pickups_left:
                        previous = await connection.fetchval("UPDATE orders SET status='dispatched', updated_at=now() WHERE id=$1 AND status='planning' RETURNING status", order_id)
                    if previous:
                        await connection.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'planning','dispatched','Driver confirmed pickup')", order_id)
                        await connection.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.dispatched',$2::jsonb)", order_id, json.dumps({"order_id":str(order_id)}))
            if payload.event_type.value == "delivered":
                order_id = stop_state["order_id"]
                if order_id is not None:
                    remaining = await connection.fetchval("SELECT count(*) FROM route_stops WHERE order_id=$1 AND stop_type='delivery' AND status <> 'delivered'", order_id)
                    if remaining == 0:
                        previous = await connection.fetchval("UPDATE orders SET status='delivered', updated_at=now() WHERE id=$1 AND status='dispatched' RETURNING status", order_id)
                        if previous:
                            await connection.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'dispatched','delivered','All delivery stops completed')", order_id)
                            await connection.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,'order.delivered',$2::jsonb)", order_id, json.dumps({"order_id":str(order_id)}))
                        await release_driver_capacity_for_order(connection, order_id, "completed")
            if payload.event_type.value == "failed":
                order_id = stop_state["order_id"]
                if order_id is not None:
                    await release_driver_capacity_for_order(connection, order_id, "cancelled")
            await connection.execute(
                """
                INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
                VALUES ('route_stop', $1, 'delivery.event_recorded', $2::jsonb)
                """,
                stop_id,
                json.dumps({"event_id": str(inserted["id"]), "event_type": payload.event_type.value}),
            )

    return {
        "event_id": str(inserted["id"]),
        "route_stop_id": str(stop_id),
        "event_type": inserted["event_type"],
        "occurred_at": inserted["occurred_at"].isoformat(),
        "replayed": inserted["id"] != event_id,
    }


class QualityCheckInput(BaseModel):
    grade: str = Field(min_length=1, max_length=40)
    passed: bool
    inspector: str = Field(min_length=1, max_length=120)
    notes: str | None = Field(default=None, max_length=1000)


class OrderStatusInput(BaseModel):
    status: str
    note: str | None = Field(default=None, max_length=500)


@app.post("/v1/operations/simulations", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_api_key)])
async def generate_simulation(connection: Connection,
    farms: Annotated[int, Query(ge=1, le=100)] = 10,
    offers_per_farm: Annotated[int, Query(ge=1, le=20)] = 4,
    seed: Annotated[int, Query(ge=0, le=2_147_483_647)] = 42,
) -> dict[str, Any]:
    """Create repeatable local/demo farms and offers from the active product catalog."""
    async with connection.transaction():
        farm_rows = await connection.fetch("""
            INSERT INTO farms (name, location)
            SELECT 'Demo Farm ' || $1 || '-' || n,
                   ST_SetSRID(ST_MakePoint(77.0 + ((n * 7919 + $2) % 1000) / 10000.0,
                                           28.0 + ((n * 3571 + $2) % 1000) / 10000.0), 4326)::geography
            FROM generate_series(1, $3) AS n RETURNING id
        """, seed, seed, farms)
        farm_ids = [r['id'] for r in farm_rows]
        product_ids = await connection.fetch("SELECT id, default_unit FROM products WHERE status='active' ORDER BY id")
        if not product_ids:
            raise HTTPException(status_code=409, detail="Add active products before generating demo offers")
        await connection.execute("""
            INSERT INTO produce_offers (farm_id, product_id, available_quantity, unit, harvest_date, ready_at, quality_grade)
            SELECT f.id, p.id, 20 + ((g * 37 + $1) % 181), p.default_unit,
                   CURRENT_DATE + ((g * 13 + $1) % 7)::integer,
                   now() + (((g * 17 + $1) % 48)::text || ' hours')::interval,
                   (ARRAY['A','B','A','A','B'])[((g + $1) % 5) + 1]
            FROM unnest($2::uuid[]) WITH ORDINALITY AS f(id, fi)
            CROSS JOIN generate_series(1, $3) AS g
            CROSS JOIN LATERAL (SELECT id, default_unit FROM products WHERE status='active'
                ORDER BY id OFFSET ((f.fi + g + $1) % (SELECT count(*) FROM products WHERE status='active')) LIMIT 1) p
        """, seed, farm_ids, offers_per_farm)
    return {"farm_count": len(farm_ids), "offer_count": len(farm_ids) * offers_per_farm, "seed": seed}


@app.patch("/v1/operations/orders/{order_id}/status", dependencies=[Depends(require_api_key)])
async def transition_order(order_id: UUID, payload: OrderStatusInput, connection: Connection) -> dict[str, Any]:
    allowed = {"received": {"sourcing", "cancelled", "needs_review"},
               "sourcing": {"confirmed", "cancelled", "needs_review"},
               "confirmed": {"planning", "cancelled", "needs_review"},
               "planning": {"dispatched", "cancelled", "needs_review"},
               "dispatched": {"delivered", "needs_review"},
               "needs_review": {"sourcing", "confirmed", "planning", "cancelled"}}
    async with connection.transaction():
        row = await connection.fetchrow("SELECT status FROM orders WHERE id=$1 FOR UPDATE", order_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Order not found")
        if payload.status not in allowed.get(row['status'], set()):
            raise HTTPException(status_code=409, detail=f"Invalid order transition: {row['status']} -> {payload.status}")
        await connection.execute("UPDATE orders SET status=$2, updated_at=now() WHERE id=$1", order_id, payload.status)
        await connection.execute("INSERT INTO order_status_events(order_id, old_status, new_status, note) VALUES($1,$2,$3,$4)", order_id, row['status'], payload.status, payload.note)
        await connection.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('order',$1,$2,$3::jsonb)", order_id, 'order.' + payload.status, json.dumps({"order_id":str(order_id),"from":row['status'],"to":payload.status,"note":payload.note}))
    return {"order_id": str(order_id), "previous_status": row['status'], "status": payload.status}


@app.post("/v1/operations/produce-offers/{offer_id}/quality-checks", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_api_key)])
async def create_quality_check(offer_id: UUID, payload: QualityCheckInput, connection: Connection) -> dict[str, Any]:
    async with connection.transaction():
        exists = await connection.fetchval("SELECT EXISTS(SELECT 1 FROM produce_offers WHERE id=$1)", offer_id)
        if not exists:
            raise HTTPException(status_code=404, detail="Produce offer not found")
        row = await connection.fetchrow("INSERT INTO quality_checks(offer_id,grade,passed,inspector,notes) VALUES($1,$2,$3,$4,$5) RETURNING id, created_at", offer_id, payload.grade, payload.passed, payload.inspector, payload.notes)
        if not payload.passed:
            await connection.execute("UPDATE produce_offers SET status='unavailable' WHERE id=$1", offer_id)
        await connection.execute("INSERT INTO outbox_events(aggregate_type,aggregate_id,event_type,payload) VALUES('produce_offer',$1,$2,$3::jsonb)", offer_id, 'produce.quality_checked', json.dumps({"offer_id":str(offer_id),"passed":payload.passed,"grade":payload.grade}))
    return {"quality_check_id":str(row['id']), "offer_id":str(offer_id), "passed":payload.passed, "created_at":row['created_at'].isoformat()}


@app.post("/v1/farms/{farm_id}/photos", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_api_key)])
async def upload_farm_photo(farm_id: UUID, connection: Connection, file: UploadFile = File(...), caption: str = Form(default="")) -> dict[str, Any]:
    if file.content_type not in ALLOWED_PHOTO_TYPES:
        raise HTTPException(status_code=415, detail="Upload JPEG, PNG, or WebP")
    content = await file.read(MAX_PHOTO_BYTES + 1)
    if not content or len(content) > MAX_PHOTO_BYTES:
        raise HTTPException(status_code=413, detail="Photo must be between 1 byte and 8 MiB")
    if not await connection.fetchval("SELECT EXISTS(SELECT 1 FROM farms WHERE id=$1)", farm_id):
        raise HTTPException(status_code=404, detail="Farm not found")
    row = await connection.fetchrow("INSERT INTO farm_photos(farm_id,content_type,caption,data) VALUES($1,$2,$3,$4) RETURNING id,created_at", farm_id, file.content_type, caption[:240], content)
    return {"photo_id":str(row['id']),"farm_id":str(farm_id),"content_type":file.content_type,"bytes":len(content),"url":f"/v1/farms/{farm_id}/photos/{row['id']}","created_at":row['created_at'].isoformat()}


@app.get("/v1/farms/{farm_id}/photos/{photo_id}", dependencies=[Depends(require_api_key)])
async def get_farm_photo(farm_id: UUID, photo_id: UUID, connection: Connection) -> Response:
    row = await connection.fetchrow("SELECT content_type,data FROM farm_photos WHERE id=$1 AND farm_id=$2", photo_id, farm_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Photo not found")
    return Response(content=bytes(row['data']), media_type=row['content_type'], headers={"Cache-Control":"private, max-age=300"})


@app.get("/v1/operations/insights", dependencies=[Depends(require_api_key)])
async def operations_insights(connection: Connection, days: Annotated[int, Query(ge=7, le=90)] = 28) -> dict[str, Any]:
    """Demand baseline and fulfillment/supply snapshot; forecasts use trailing weekday averages."""
    demand = await connection.fetch("""
        WITH daily AS (SELECT ol.product_id,ol.unit,date_trunc('day',o.created_at)::date day,sum(ol.quantity) qty
              FROM orders o JOIN order_lines ol ON ol.order_id=o.id
              WHERE o.created_at >= now()-($1::text || ' days')::interval AND o.status <> 'cancelled'
              GROUP BY ol.product_id,ol.unit,date_trunc('day',o.created_at)::date),
        pairs AS (SELECT DISTINCT product_id,unit FROM daily),
        calendar AS (SELECT generate_series(CURRENT_DATE-$1::integer+1,CURRENT_DATE,interval '1 day')::date day)
        SELECT p.id product_id,p.name product_name,pair.unit,
               round(avg(coalesce(d.qty,0))::numeric,3) AS forecast_daily_quantity,
               round(stddev_pop(coalesce(d.qty,0))::numeric,3) AS daily_variability,
               count(*)::int AS observed_days
        FROM pairs pair CROSS JOIN calendar c JOIN products p ON p.id=pair.product_id
        LEFT JOIN daily d ON d.product_id=pair.product_id AND d.unit=pair.unit AND d.day=c.day
        GROUP BY p.id,p.name,pair.unit ORDER BY forecast_daily_quantity DESC
    """, days)
    orders = await connection.fetch("SELECT status,count(*)::int count FROM orders WHERE created_at >= now()-($1::text || ' days')::interval GROUP BY status ORDER BY status", days)
    supply = await connection.fetch("SELECT status,count(*)::int count,coalesce(sum(confirmed_quantity),0)::numeric confirmed_quantity FROM vendor_commitments WHERE delivery_date BETWEEN CURRENT_DATE AND CURRENT_DATE+7 GROUP BY status ORDER BY status")
    routes = await connection.fetch("SELECT status,count(*)::int stop_count,coalesce(sum(arrival_minute),0)::int arrival_minute_total FROM route_stops WHERE updated_at >= now()-interval '7 days' GROUP BY status ORDER BY status")
    return {"window_days":days,"forecast_method":"mean daily ordered quantity over trailing window (baseline)","demand_forecast":[json_record(r) for r in demand],"orders_by_status":[json_record(r) for r in orders],"vendor_supply_next_7_days":[json_record(r) for r in supply],"route_execution_last_7_days":[json_record(r) for r in routes]}
````

## File: app/worker.py
````python
from __future__ import annotations

import argparse
import asyncio
import json
import hashlib
import logging
import os
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.db import open_pool
from app.driver_allocation import (
    allocate_driver_for_planning_job,
    process_expired_offers,
    process_pending_allocations,
)
from app.notifications import configured_channels, deliver_order_notification
from app.optimizer import solve_routing_problem
from app.schemas import PlanningJobCreate

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
LOGGER = logging.getLogger("fresh_produce_planner")


async def claim_job(
    pool: asyncpg.Pool,
    planning_job_id: UUID | None = None,
) -> tuple[UUID, dict[str, Any]] | None:
    async with pool.acquire() as connection:
        async with connection.transaction():
            await connection.execute(
                """
                UPDATE planning_jobs
                SET status = 'queued', updated_at = now()
                WHERE status = 'running' AND updated_at < now() - interval '10 minutes'
                  AND ($1::uuid IS NULL OR id = $1)
                """,
                planning_job_id,
            )
            job = await connection.fetchrow(
                """
                SELECT id, payload
                FROM planning_jobs
                WHERE status = 'queued'
                  AND ($1::uuid IS NULL OR id = $1)
                ORDER BY created_at, id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
                """,
                planning_job_id,
            )
            if job is None:
                return None
            await connection.execute(
                "UPDATE planning_jobs SET status = 'running', error = NULL, updated_at = now() WHERE id = $1",
                job["id"],
            )
    payload = job["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    return job["id"], payload


async def persist_result(
    pool: asyncpg.Pool,
    job_id: UUID,
    request: PlanningJobCreate,
    result: dict[str, Any],
) -> None:
    async with pool.acquire() as connection:
        async with connection.transaction():
            if result["status"] == "succeeded":
                await connection.execute("DELETE FROM route_stops WHERE planning_job_id = $1", job_id)
                stops_by_id = {str(stop.stop_id): stop for stop in request.problem.stops}
                locations = request.problem.locations
                for route in result["routes"]:
                    vehicle_id = UUID(route["vehicle_id"])
                    for stop_result in route["stops"]:
                        stop = stops_by_id[stop_result["stop_id"]]
                        location = locations[stop.location_index]
                        await connection.execute(
                            """
                            INSERT INTO route_stops (
                                planning_job_id, order_id, vehicle_id, task_id,
                                stop_type, sequence_number, status, location,
                                arrival_minute, updated_at
                            ) VALUES (
                                $1, $2, $3, $4, $5, $6, 'planned',
                                ST_SetSRID(ST_MakePoint($7, $8), 4326)::geography,
                                $9, now()
                            )
                            """,
                            job_id,
                            stop.order_id,
                            vehicle_id,
                            stop.stop_id,
                            stop.stop_type.value,
                            stop_result["sequence_number"],
                            location.longitude,
                            location.latitude,
                            stop_result["arrival_minute"],
                        )

                for route in result["routes"]:
                    route_stops = route.get("stops", [])
                    if not route_stops:
                        continue
                    route_orders = {UUID(stop['order_id']) for stop in route_stops if stop.get('order_id')}
                    distance = int(route.get('distance_metres', 0))
                    for order_id in route_orders:
                        item_quote = await connection.fetchrow(
                            """SELECT ord.items_subtotal_paise item_total, ord.platform_fee_paise platform_fee,
                               coalesce(bool_and(offer.unit_price_paise > 0), false) all_priced
                               FROM orders ord
                               LEFT JOIN vendor_commitments vc ON vc.order_id = ord.id AND vc.status = 'confirmed'
                               LEFT JOIN produce_offers offer ON offer.id = vc.offer_id
                               WHERE ord.id = $1
                               GROUP BY ord.items_subtotal_paise, ord.platform_fee_paise""",
                            order_id,
                        )
                        delivery_fee = int(os.getenv('DELIVERY_BASE_FEE_PAISE', '3000')) + ((distance * int(os.getenv('DELIVERY_PER_KM_PAISE', '500')) + 999) // 1000)
                        total = int(item_quote['item_total'] or 0) + int(item_quote['platform_fee'] or 0) + delivery_fee if item_quote and item_quote['all_priced'] else None
                        await connection.execute(
                            """UPDATE orders
                               SET estimated_total_paise = $2,
                                   delivery_fee_paise = $3,
                                   estimated_route_distance_m = $4,
                                   driver_allocation_status = 'searching',
                                   updated_at = now()
                               WHERE id = $1""",
                            order_id, total, delivery_fee, distance,
                        )
            else:
                order_ids = {stop.order_id for stop in request.problem.stops if stop.order_id is not None}
                for order_id in order_ids:
                    old = await connection.fetchval("UPDATE orders SET status='needs_review',updated_at=now() WHERE id=$1 AND status='planning' RETURNING status", order_id)
                    if old:
                        await connection.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'planning','needs_review',$2)", order_id, f"Automatic route planning {result['status']}: {result.get('message','')[:400]}")

            await connection.execute(
                """
                UPDATE planning_jobs
                SET status = $2, result = $3::jsonb, error = $4, updated_at = now()
                WHERE id = $1
                """,
                job_id,
                result["status"],
                json.dumps(result),
                result.get("message"),
            )
            await connection.execute(
                """
                INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
                VALUES ('planning_job', $1, $2, $3::jsonb)
                """,
                job_id,
                f"planning.{result['status']}",
                json.dumps({"planning_job_id": str(job_id), "status": result["status"]}),
            )
            if result["status"] == "succeeded":
                await allocate_driver_for_planning_job(connection, job_id)


async def process_one_job(pool: asyncpg.Pool, planning_job_id: UUID | None = None) -> bool:
    claimed = await claim_job(pool, planning_job_id)
    if claimed is None:
        return False
    job_id, payload = claimed
    try:
        request = PlanningJobCreate.model_validate(payload)
        result = await asyncio.to_thread(
            solve_routing_problem,
            request.problem,
            request.solver_time_limit_seconds,
        )
        await persist_result(pool, job_id, request, result)
        LOGGER.info("Planning job %s finished with status %s", job_id, result["status"])
    except Exception as error:
        LOGGER.exception("Planning job %s failed", job_id)
        async with pool.acquire() as connection:
            async with connection.transaction():
                await connection.execute(
                    "UPDATE planning_jobs SET status = 'failed', error = $2, updated_at = now() WHERE id = $1",
                    job_id,
                    str(error)[:1000],
                )
                order_ids=payload.get("order_ids", []) if isinstance(payload,dict) else []
                for raw_order_id in order_ids:
                    try: order_id=UUID(str(raw_order_id))
                    except (TypeError,ValueError): continue
                    old=await connection.fetchval("UPDATE orders SET status='needs_review',updated_at=now() WHERE id=$1 AND status='planning' RETURNING status",order_id)
                    if old:
                        await connection.execute("INSERT INTO order_status_events(order_id,old_status,new_status,note) VALUES($1,'planning','needs_review',$2)",order_id,f"Automatic route planning failed: {str(error)[:400]}")
                await connection.execute(
                    """
                    INSERT INTO outbox_events (aggregate_type, aggregate_id, event_type, payload)
                    VALUES ('planning_job', $1, 'planning.failed', $2::jsonb)
                    """,
                    job_id,
                    json.dumps({"planning_job_id": str(job_id), "status": "failed"}),
                )
    return True


async def process_one_notification(pool: asyncpg.Pool) -> bool:
    channels=configured_channels()
    if not channels and os.getenv("APP_ENV","development")!="production":
        channels=["console"]
    if not channels:
        return False
    async with pool.acquire() as connection:
        async with connection.transaction():
            events=await connection.fetch("""SELECT e.id,e.aggregate_id,e.event_type,u.id target_id,u.email,u.phone
                FROM outbox_events e JOIN orders o ON e.aggregate_type='order' AND e.aggregate_id=o.id
                JOIN platform_users u ON u.id=o.customer_id
                WHERE e.event_type LIKE 'order.%'
                  AND NOT EXISTS(SELECT 1 FROM notification_deliveries d WHERE d.outbox_event_id=e.id AND d.recipient IN (COALESCE(u.email,''),COALESCE(u.phone,''),u.id::text))
                UNION ALL
                SELECT e.id,vc.order_id,e.event_type,u.id,u.email,u.phone
                FROM outbox_events e JOIN vendor_commitments vc ON e.aggregate_type='vendor_commitment' AND e.aggregate_id=vc.id
                JOIN platform_users u ON u.farm_id=vc.farm_id AND u.role IN ('farmer','vendor') AND u.is_active
                WHERE e.event_type='vendor.commitment_requested'
                  AND NOT EXISTS(SELECT 1 FROM notification_deliveries d WHERE d.outbox_event_id=e.id AND d.recipient IN (COALESCE(u.email,''),COALESCE(u.phone,''),u.id::text))
                UNION ALL
                SELECT e.id,e.aggregate_id,e.event_type,u.id,u.email,u.phone
                FROM outbox_events e JOIN driver_task_assignments a ON e.aggregate_type='driver_assignment' AND e.aggregate_id=a.id
                JOIN platform_users u ON u.id=a.driver_id
                WHERE e.event_type='driver.assignment_offered'
                  AND NOT EXISTS(SELECT 1 FROM notification_deliveries d WHERE d.outbox_event_id=e.id AND d.recipient IN (COALESCE(u.email,''),COALESCE(u.phone,''),u.id::text))
                ORDER BY id LIMIT 50""")
            seeded=0
            for event in events:
                for channel in channels:
                    recipient=(event['email'] if channel=='email' else event['phone'] if channel=='sms' else str(event['target_id']))
                    if channel=='console' or recipient:
                        result=await connection.execute("INSERT INTO notification_deliveries(outbox_event_id,channel,recipient) VALUES($1,$2,$3) ON CONFLICT(outbox_event_id,channel,recipient) DO NOTHING",event['id'],channel,str(recipient))
                        seeded += int(result.rsplit(' ',1)[-1])
            await connection.execute("UPDATE notification_deliveries SET status='pending',next_attempt_at=now() WHERE status='sending' AND created_at<now()-interval '5 minutes'")
            delivery=await connection.fetchrow("""SELECT d.id,d.channel,d.recipient,d.attempts,e.event_type,e.aggregate_id
                FROM notification_deliveries d JOIN outbox_events e ON e.id=d.outbox_event_id
                WHERE d.status='pending' AND d.next_attempt_at<=now()
                ORDER BY d.id LIMIT 1 FOR UPDATE OF d SKIP LOCKED""")
            if not delivery:
                return seeded > 0
            attempts=int(delivery['attempts'])+1
            await connection.execute("UPDATE notification_deliveries SET status='sending',attempts=$2 WHERE id=$1",delivery['id'],attempts)
    try:
        if delivery['channel']=='console':
            LOGGER.info("LOCAL ORDER NOTIFICATION %s %s",str(delivery['aggregate_id'])[-8:],delivery['event_type'])
        else:
            await deliver_order_notification(delivery['channel'],delivery['recipient'],delivery['event_type'],str(delivery['aggregate_id']))
        async with pool.acquire() as connection:
            await connection.execute("UPDATE notification_deliveries SET status='sent',sent_at=now(),last_error=NULL WHERE id=$1",delivery['id'])
    except Exception as error:
        retry=attempts<8
        delay=min(3600,15*(2**min(attempts,8)))
        async with pool.acquire() as connection:
            await connection.execute("UPDATE notification_deliveries SET status=$2,next_attempt_at=now()+($3*interval '1 second'),last_error=$4 WHERE id=$1",delivery['id'],'pending' if retry else 'failed',delay,str(error)[:200])
        LOGGER.warning("Order notification delivery failed: channel=%s reason=%s retry=%s",delivery['channel'],str(error)[:200],retry)
    return True


async def run_worker(once: bool, poll_interval_seconds: float) -> None:
    pool = await open_pool()
    try:
        while True:
            processed = await process_one_job(pool)
            expired = await process_expired_offers(pool)
            retried = await process_pending_allocations(pool)
            notified = await process_one_notification(pool)
            if once:
                return
            if not processed and not expired and not retried and not notified:
                await asyncio.sleep(poll_interval_seconds)
    finally:
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Process queued fresh-produce route planning jobs")
    parser.add_argument("--once", action="store_true", help="process at most one queued job")
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    args = parser.parse_args()
    asyncio.run(run_worker(args.once, max(0.1, args.poll_seconds)))


if __name__ == "__main__":
    main()
````

## File: README_RUN.md
````markdown
# Run the Fresh Produce API locally

This guide starts the FastAPI service and its planning worker against PostgreSQL with PostGIS. The API needs a database; it does not start with an in-memory/demo database.

## 1. Prerequisites

- Python 3.11 or newer
- PostgreSQL with the PostGIS extension installed
- `psql`
- Optional for shared caching: Redis 7+

On Ubuntu, install the server, client, and PostGIS package with:

```bash
sudo apt update
sudo apt install postgresql postgresql-client postgresql-18-postgis-3
```

The package version above matches Ubuntu 26.04. On another Ubuntu release,
check its PostgreSQL major version with `apt-cache policy postgresql` and install
the matching `postgresql-<version>-postgis-3` package. Confirm the server is
running with `pg_lsclusters` (start it with `sudo pg_ctlcluster <version> main
start` if needed), and verify the client with `psql --version`.

Create a database and user if you do not already have them. For example, from a PostgreSQL administrator session:

```sql
CREATE USER produce WITH PASSWORD 'change-me';
CREATE DATABASE produce OWNER produce;
```

Connect to the new database as a user allowed to install PostGIS, then enable the extension:

```sql
CREATE EXTENSION postgis;
```

## 2. Create the schema

From the project directory, apply the checked-in base schema and the platform operations migration:

```bash
psql "postgresql://produce:change-me@localhost:5432/produce" -f schema.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/003_platform_operations.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/004_frontend_accounts.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/005_customer_address_and_flexible_delivery.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/006_automatic_fulfillment.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/007_vendor_role_constraint.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/008_customer_checkout_fees_and_cod.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/009_payments_tracking_notifications.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/010_automatic_driver_allocation.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/011_customer_driver_display_name.sql
```

`schema.sql` is the current full base schema, including the route-planning and pay/allocation tables. For a database created from an older version of this project, follow the migration sequence in [README.md](README.md), including migrations 001 and 002 as applicable.

If the database already exists, apply the address/order update after loading the environment:

```bash
set -a
source .env
set +a
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/005_customer_address_and_flexible_delivery.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/006_automatic_fulfillment.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/007_vendor_role_constraint.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/008_customer_checkout_fees_and_cod.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/009_payments_tracking_notifications.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/010_automatic_driver_allocation.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/011_customer_driver_display_name.sql
```

## 3. Configure and install

Create a virtual environment, install dependencies, and configure the connection settings:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
test -f .env || cp .env.example .env
```

Edit `.env` and set `DATABASE_URL` and a private `API_KEY`. Load those values in the current shell before starting the app:

```bash
set -a
source .env
set +a
```

The API reads environment variables directly; it does not automatically load `.env` files. The local session key stays stable across `uvicorn --reload`; use a private `SESSION_SECRET` in production.

Run the database-backed driver-allocation lifecycle test only against a disposable database with all migrations applied. Set `TEST_DATABASE_URL` to that database; do not use `DATABASE_URL` for this test.

## 4. Start the app and set up its first owner

Start the API and planning worker in separate terminals:

```bash
uvicorn app.main:app --reload
python -m app.worker
```

Open <http://127.0.0.1:8000/ui>. Customers can browse without signing in, then create an account or sign in with email and phone to place an order. In local development, the one-time sign-in code is printed in the API terminal.

Open <http://127.0.0.1:8000/ui/setup> once to create the first platform owner. In production, set a private `OWNER_SETUP_KEY` in the environment before opening setup; the first owner must enter it. After setup, this page redirects to sign-in and cannot create another owner. Customers create their own accounts; farmers and delivery agents apply from `/ui/login`, and an operations user approves those partner applications. The operations dashboard has separate Overview, Customer orders, Delivery logistics, People & applications, and Reports sections; it does not create farms or products. Farmers manage their own available stock and prices from the farm dashboard. Checkout reserves matching stock from the database and confirms the supply automatically; vendors do not need to approve each order. The route worker plans delivery and sends an accept/decline offer to the selected driver. If that driver declines, the app automatically tries another active driver. Keep the API and worker running for the full flow.

Drivers should sign in at `/ui`, set a dispatch location from the driver dashboard (browser GPS or entered coordinates), and save it before waiting for route offers. After accepting a route, they can separately start live location sharing.

### Separate role tabs

The local UI provides separate customer, farmer, and delivery-agent workspace links. They use `customer.localhost`, `farmer.localhost`, and `driver.localhost` on the same port, so the browser keeps each host-only sign-in cookie separate while all tabs use the same API and database. Open the roles you need and sign in to the corresponding account in each tab. Use these hosts consistently; `localhost` and `127.0.0.1` each have their own cookie scope too.

The customer order page polls persisted order status every seven seconds by default, so a driver's accept, pickup, or delivery action appears without refreshing the customer tab. This is lightweight polling, not a WebSocket; tune it with `ORDER_STATUS_POLL_INTERVAL_MS` if needed.

For production, point separate HTTPS hostnames at the same application and set `CUSTOMER_WORKSPACE_URL`, `FARMER_WORKSPACE_URL`, and `DRIVER_WORKSPACE_URL` to their base URLs (for example, `https://customer.example.com`, `https://farmer.example.com`, and `https://driver.example.com`). Configure DNS and the reverse proxy for the hosts you use, and keep the same private `SESSION_SECRET` on every API process.

After checkout, customers are sent directly to `/ui/customer/orders/<order-id>`. This persistent page shows the order summary and live supply, route, offer, pickup, and delivery status; customers can return to it from **My orders**. Status refresh defaults to every seven seconds and can be tuned with `ORDER_STATUS_POLL_INTERVAL_MS` (bounded to 5–30 seconds). Driver display names and vehicle type are shown only after a route offer is accepted; pre-assignment driver locations are never shown.

For local demonstrations, apply all migrations through 011, then run the seed script. On Windows PowerShell, if `$psql` already points to `psql.exe` and `DATABASE_URL` is loaded:

```powershell
& $psql "$env:DATABASE_URL" -v ON_ERROR_STOP=1 -f .\seed_demo.sql
```

This creates two demo drivers at the seeded Bengaluru farm locations; rerunning the script restores their demo availability without resetting active task counts. Sign in with `driver01@example.invalid` / `+19995550201` or `driver02@example.invalid` / `+19995550202`; as with other development accounts, retrieve the one-time code from the API terminal. Do not use demo accounts in production.

Customers can type an address and choose **Find address**, or share a browser location pin. The checkout now shows a specific error when lookup fails and updates the cost/ETA estimate after it finds a point. Browser GPS requires the customer to allow location and the page to be served over HTTPS; `http://localhost` is allowed for local development. For a public site, configure TLS at the reverse proxy/load balancer and set `APP_ENV=production`.

Address lookup is disabled until an operator configures a provider in `.env`. The adapter supports common response shapes from Nominatim/GeoJSON and Google Geocoding. Set `GEOCODER_URL`, `GEOCODER_USER_AGENT`, and, as needed, `GEOCODER_QUERY_PARAM`, `GEOCODER_API_KEY`, `GEOCODER_API_KEY_PARAM`, `GEOCODER_API_KEY_HEADER`, `GEOCODER_COUNTRY_CODE`, and the format/limit parameter overrides documented in `.env.example`. For reverse lookup, set `GEOCODER_REVERSE_URL` if the provider has a separate endpoint; for example, Nominatim uses `/reverse` while `/search` is used for address lookup. Restart the API after editing `.env`. For a local experiment, you can use the public OpenStreetMap Nominatim endpoints with a truthful identifying User-Agent and contact address, but its public server limits the whole app to at most one request per second and disallows autocomplete; it is not suitable for a large multi-user production site. Choose a paid/managed geocoder or host one for production. The API caches successful lookups in-process for 24 hours; that reduces repeated lookups within a process but is not a shared cache across multiple API workers.

For Google Geocoding v3, configure `GEOCODER_URL=https://maps.googleapis.com/maps/api/geocode/json`, `GEOCODER_QUERY_PARAM=address`, `GEOCODER_FORMAT_PARAM=`, `GEOCODER_LIMIT_PARAM=`, `GEOCODER_REVERSE_QUERY_PARAM=latlng`, `GEOCODER_API_KEY_PARAM=key`, and put the key in `GEOCODER_API_KEY`. Keep that key in the server `.env`, restrict it to the needed API, and do not put it in browser code. Google requires billing and an API key for Geocoding requests. For Mapbox Geocoding v5, use `GEOCODER_URL=https://api.mapbox.com/geocoding/v5/mapbox.places/{address}.json`, `GEOCODER_REVERSE_URL=https://api.mapbox.com/geocoding/v5/mapbox.places/{longitude},{latitude}.json`, `GEOCODER_API_KEY_PARAM=access_token`, and `GEOCODER_API_KEY=...`.

For real road-based ETA and route planning, configure `ROUTING_BASE_URL` to an OSRM-compatible service that returns duration and distance matrices. Without it, the app labels its straight-line estimate as a development estimate; do not present that as a production delivery promise. The driver pay offer uses the configured route rate card, not a trained acceptance model. Set `DRIVER_PAY_BASE_CENTS`, `DRIVER_PAY_PER_KM_CENTS`, and `DRIVER_PAY_PER_MINUTE_CENTS` for your market.

Checkout itemizes the produce subtotal, platform fee, and customer delivery/driver fee. Configure `PLATFORM_FEE_FIXED_PAISE` and `PLATFORM_FEE_BPS` (basis points: `100` = 1%) for the platform fee; configure `DELIVERY_BASE_FEE_PAISE` and `DELIVERY_PER_KM_PAISE` for the delivery fee. Defaults keep the platform fee at zero and use the existing delivery rate card. These are INR paise in this UI. The delivery fee is the customer-facing charge; driver compensation is a separately configured operational payout and is not necessarily equal to that charge. Cash on delivery works without a gateway; operations confirms collection after delivery. Online Razorpay checkout appears once matching stock is reserved when `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, and `RAZORPAY_WEBHOOK_SECRET` are configured. Create Razorpay webhooks for `payment.captured`, `payment.failed`, and `refund.processed` at `https://your-domain/v1/payments/razorpay/webhook`. Start with test keys. A payment is marked paid only after a verified checkout callback or signed webhook reports a captured amount matching the order. Refund status webhooks are recorded; refund initiation and automated cancellation refunds still need an operations workflow.

For shared caching across API processes, run Redis and set `REDIS_URL` (for example `redis://localhost:6379/0`). Redis is optional; the app falls back to PostgreSQL if it is missing or unavailable. Catalog pages and geocoder results use shared cache entries, while order availability and checkout totals continue to read PostgreSQL. Drivers can explicitly start location sharing from an accepted job; customers see recent, approximate updates on their own order page, which polls status and location every seven seconds by default. Serve the pages over HTTPS. Keep the planning/notification worker running to process route jobs and queued email/SMS status notifications. Configure SMTP and/or Twilio for delivery; failed notifications retry with backoff.

For a database created from an older schema, apply migrations 005 and 006 after migrations 003 and 004.

For local development, the one-time code is printed in the API terminal. When both providers are configured, the same short-lived code is sent to the registered email and phone. For real delivery, set `APP_ENV=production`, generate a separate `SESSION_SECRET` with `python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`, and configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, optional `SMTP_USERNAME`/`SMTP_PASSWORD`, plus `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_FROM`. Phone numbers must use international format, e.g. `+911234567890`. Production also requires HTTPS so the session cookie is secure. Do not use development console codes for a public deployment.

If the worker logs a notification delivery failure, the message now includes a safe provider reason (without recipient addresses or credentials). Check the latest delivery attempts in PostgreSQL:

```sql
SELECT id, channel, status, attempts, next_attempt_at, last_error
FROM notification_deliveries
ORDER BY id DESC
LIMIT 20;
```

Common causes are an incorrect SMTP host/port or app password, sender address not verified by the email provider, an invalid customer/vendor phone number, or Twilio trial restrictions. Restart the worker after changing `.env`. Failed deliveries retry automatically with backoff and stop after eight attempts; already failed records need an operator retry process.

If `POST /ui/login` fails with `socket.gaierror` or `No address associated with hostname`, the configured `SMTP_HOST` does not resolve in DNS. Set it to the exact SMTP server hostname from your email provider (for example `smtp.gmail.com` for Gmail), without `https://`, a path, or a placeholder such as `smtp.example.com`; confirm the provider's SMTP port and restart the API. In development, a mail/SMS outage now falls back to printing a one-time code in the API terminal instead of returning a server error. Production sign-in still requires functioning email and SMS delivery.

## 5. Check service health

The API and worker should still be running in the two terminals started above. Open <http://127.0.0.1:8000/docs> for the interactive API, or check database health:

```bash
curl http://127.0.0.1:8000/health
```

The worker is required to process submitted planning jobs. The customer storefront is at <http://127.0.0.1:8000/ui>.

## 6. Try the platform operations endpoints

Set the API key in your shell (replace the example value):

```bash
export API_KEY='replace-with-your-configured-key'
```

Generate reproducible demo farms and offers (products must exist first):

```bash
curl -X POST "http://127.0.0.1:8000/v1/operations/simulations?farms=5&offers_per_farm=3&seed=42" \
  -H "X-API-Key: $API_KEY"
```

Read platform demand and logistics summaries:

```bash
curl "http://127.0.0.1:8000/v1/operations/insights?days=28" \
  -H "X-API-Key: $API_KEY"
```

The simulation route creates data; call it again to create another batch. The insights demand value is a historical baseline, not a trained seasonal forecast. Quality-check, order lifecycle, and photo routes are documented in `/docs` and in [README.md](README.md).

## Troubleshooting

- **Database connection refused:** confirm PostgreSQL is running, the database exists, and `DATABASE_URL` uses the right host/port/user.
- **PostGIS extension missing:** install the PostGIS package for your PostgreSQL version and run `CREATE EXTENSION postgis;` in the target database.
- **API says `API_KEY is not configured`:** load `.env` in that terminal; `.env` is not loaded automatically.
- **`GET /v1/models` returns 404:** this application does not implement an OpenAI-compatible models endpoint. Use `/docs` for the FarmFresh API, or configure the external AI client with its provider's API base URL instead of this app.
- **Farmer product form returns 422:** check the response detail. The form requires a non-empty name, category, and unit; quantity of at least `0.001` with at most three decimal places; a positive price up to ₹100,000 with at most two decimal places; and a harvest date today or later.
- **Dashboard reports `column dp.customer_display_name does not exist`:** the database is missing migration 011. From PowerShell in the repository root, apply it with `psql "$env:DATABASE_URL" -v ON_ERROR_STOP=1 -f .\migrations\011_customer_driver_display_name.sql`, then restart the API. This migration adds the optional customer-facing driver display name.
- **Simulator says to add active products:** run the sample `INSERT` above or add products through your database process.
- **Photo form route fails to parse:** reinstall dependencies from `requirements.txt`; it includes `python-multipart`.
````

## File: README.md
````markdown
# Fresh Produce Fulfillment API

FastAPI MVP for the two uploaded design briefs. PostgreSQL/PostGIS is the
transactional source of truth; request handlers stay short and enqueue durable
events for background work.

## Included

- Exact nearby-farm and produce-offer search using `ST_DWithin` on indexed
  `geography(Point, 4326)` values. Request coordinates are latitude/longitude;
  PostGIS point construction deliberately uses longitude first.
- Parcel intersection search using GeoJSON polygons and the parcel GiST index.
- Operations/API vendor commitments and idempotent vendor confirmations,
  including shortfalls and readiness times; storefront orders use automatic
  inventory reservation instead of waiting for separate vendor approval.
- Idempotent storefront order intake. Order, lines, inventory reservations,
  confirmed supply rows, and `order.received` outbox event are committed in one
  database transaction. A route is queued when the order has a delivery point.
- Asynchronous planning-job submission and status lookup. The API persists a
  validated routing problem and `planning.requested` outbox event; the separate
  OR-Tools worker solves without blocking the HTTP request.
- Context-aware pay quotes for already planned route tasks, using an explicitly
  supplied locally calibrated acceptance-response model.
- CP-SAT driver-to-task matching that first maximizes covered tasks, then trades
  driver fit, quoted compensation, predicted response time, and recent accepted
  workload balance.
- Idempotent driver accept/decline responses, persisted so accepted work informs
  future allocation fairness.
- Idempotent driver events with an event history and current stop status.
- Driver-controlled GPS sharing for accepted routes; customers can view recent
  driver position only on their own active order.
- Durable email/SMS order notifications dispatched by the worker with retries
  when SMTP or Twilio is configured.
- Checkout fee breakdown, cash-on-delivery collection state, and optional
  Razorpay checkout with server-side signature verification and signed webhooks.
- A Python server-rendered storefront at `/ui`, styled around the supplied
  FarmFresh reference. Visitors can browse and build a bag before signing in;
  checkout requires a customer account. Customers can type a delivery address
  or share a browser location pin, with delivery timing planned by operations.
- Successful checkout opens a persistent customer order page at
  `/ui/customer/orders/{order_id}`; order history links back to the same page.
  It shows supply, route, driver-offer, pickup, and delivery progress, polling
  the authorized order status endpoint without exposing driver account details
  or pre-assignment locations.
- Farmers and vendors maintain their available stock and prices and upload
  photos. Storefront checkout reserves matching stock and confirms supply from
  live inventory automatically. Drivers receive route offers, can accept or
  decline, view stop maps, and record delivery events.
  Operations has separate overview, order, delivery-logistics, people/application,
  and report sections. Farmers and delivery agents register themselves; operations
  reviews applications instead of creating partner accounts or farms.
- Sourcing, route-job creation, driver pay offers, and driver reoffers run from
  order and vendor events without pasting planning JSON. Checkout shows an
  estimated basket price and arrival time when location and seller prices exist.
  Checkout can resolve a typed address through `GEOCODER_URL`; road matrices
  require an OSRM-compatible `ROUTING_BASE_URL`. Without road routing, local
  development uses a labelled straight-line ETA estimate.
- The first platform owner can be created at `/ui/setup` without SQL. In
  production, configure `OWNER_SETUP_KEY` for this one-time setup. Farmers and
  delivery agents apply from `/ui/login`; operations approves their applications.
  Configure SMTP and Twilio for actual OTP delivery outside local development.
- Local run and account-bootstrap instructions are in [README_RUN.md](README_RUN.md).

## Run locally

1. Create a PostgreSQL database with PostGIS installed.
2. Apply the schema: `psql "$DATABASE_URL" -f schema.sql`.
3. Create and activate a virtual environment, then install
  `pip install -r requirements.txt`.
4. Set `DATABASE_URL` and `API_KEY` from `.env.example` in the shell.
5. Apply `migrations/001_route_solver.sql` if upgrading a database created from
  an earlier version of this MVP.
6. Apply `migrations/002_fair_pricing_allocation.sql` when upgrading an earlier
  schema version to add allocation/pay audit tables.
7. Apply `migrations/003_platform_operations.sql` for quality, farm photos, and
   order lifecycle history.
8. Apply `migrations/004_frontend_accounts.sql` for role accounts and login challenges.
9. Apply `migrations/005_customer_address_and_flexible_delivery.sql` when upgrading
   an existing database to support address-only orders and operator-planned timing.
10. Apply `migrations/006_automatic_fulfillment.sql` for offer prices, farm
    addresses, order estimates, and vendor-to-order links.
11. Apply `migrations/007_vendor_role_constraint.sql` when upgrading a database
    whose `platform_users` role constraint predates the vendor role.
12. Apply `migrations/008_customer_checkout_fees_and_cod.sql` to add checkout fee
    breakdown and cash-on-delivery payment status fields.
13. Apply `migrations/009_payments_tracking_notifications.sql` for online
    payment, live tracking, and notification delivery records.
14. Apply `migrations/010_automatic_driver_allocation.sql` for separate
    `vehicles` and `driver_profiles`, PostGIS driver discovery, offer expiry,
    and order-level automatic allocation tracking.
15. Apply `migrations/011_customer_driver_display_name.sql` to let drivers
    explicitly choose the display name customers see after accepting a route.

### Automatic Driver Allocation Configuration

- `DRIVER_SEARCH_INITIAL_RADIUS_M` (default `5000`): Initial PostGIS search radius in metres around the route's first pickup.
- `DRIVER_SEARCH_MAX_RADIUS_M` (default `50000`): Maximum allowed search radius in metres; drivers outside this limit are never assigned.
- `DRIVER_SEARCH_EXPANSION_POLICY` (default `exponential`): Controlled radius expansion strategy when no eligible driver is found (`exponential`, `linear`, or `none`).
- `DRIVER_SEARCH_EXPANSION_FACTOR` (default `2.0`): Multiplier per expansion step when policy is `exponential`.
- `DRIVER_OFFER_EXPIRY_SECONDS` (default `180`): Seconds before an unanswered driver offer expires and triggers reallocation.
- `DRIVER_ALLOCATION_RETRY_SECONDS` (default `30`): Retry interval for orders in `pending_driver` state.
- `ORDER_STATUS_POLL_INTERVAL_MS` (default `7000`, clamped to 5000–30000): Customer order-page status refresh interval in milliseconds.

### Automation Boundaries

- **Fully Automated**: Storefront inventory reservation, OR-Tools route planning, PostGIS + road-matrix driver discovery with controlled radius expansion, CP-SAT fair allocation (`app/allocation.py`), pay-quote generation, offer creation, outbox notification seeding, offer expiry & automatic reassignment, `pending_driver` retries, and atomic capacity release on completion/cancellation.
- **External Provider Configuration**: Road-network distance/duration matrices (`ROUTING_BASE_URL` for OSRM; otherwise a labeled 1.3x straight-line 25 km/h fallback is used), email/SMS notifications (`SMTP_*` / `TWILIO_*`; otherwise logged to console in development), address geocoding (`GEOCODER_URL`), and online payments (`RAZORPAY_*`).
- **Manual Actions**: Drivers must save a dispatch location from their dashboard before they can receive nearby route offers. A live driver location is preferred for 15 minutes; after that, discovery falls back to the saved dispatch location. Drivers accept/decline route offers, record stop-level events, and control live GPS sharing; operations reviews `needs_review` orders.

The database-backed automatic-allocation lifecycle test uses `TEST_DATABASE_URL` and requires a disposable database with all migrations applied. Do not point it at a shared or production database.
16. From this directory run `uvicorn app.main:app --reload`.
17. In a separate process, run `python -m app.worker` to process planning jobs.
18. Open `/ui` for the storefront, `/docs` for the API contract, and `/health` to
    check the database. See [README_RUN.md](README_RUN.md) for account setup and
    local OTP instructions.

## API outline

- `GET /v1/farms/search`: exact radius query filtered by product and quantity.
- `GET /v1/products`: paginated active product catalog.
- `POST /v1/parcels/search`: exact parcel intersection search by GeoJSON boundary.
- `POST /v1/orders`: accepts `Idempotency-Key`, writes an order, and returns
  `received`; repeated identical requests replay the original order, while key
  reuse with a different body returns `409`.
- `GET /v1/orders/{order_id}`: retrieve status and order lines.
- `PATCH /v1/operations/orders/{order_id}/status`: validate and audit operational
  lifecycle changes; delivered driver stops complete their order automatically.
- `POST /v1/operations/simulations`: generate bounded, seeded demo farms and
  produce offers from the active product catalog.
- `POST /v1/operations/produce-offers/{offer_id}/quality-checks`: record a
  quality inspection; failed offers are removed from availability.
- `POST /v1/farms/{farm_id}/photos` and `GET /v1/farms/{farm_id}/photos/{photo_id}`:
  upload and retrieve JPEG, PNG, or WebP farm photographs (8 MiB maximum).
- `GET /v1/operations/insights`: trailing-window demand baseline and variability,
  order status, upcoming vendor commitments, and recent route execution counts.
- `POST /v1/operations/planning-jobs`: accepts a bounded dispatch batch and
  returns `202` plus a status URL. The request includes stops, pickup-delivery
  pairs, vehicle shifts/capacities/cost weights, and provider-produced road
  travel-time/distance matrices.
- `GET /v1/operations/planning-jobs/{job_id}`: poll job state/result.
- `POST /v1/operations/pay-quotes`: calculate and persist a task compensation
  quote using a caller-supplied calibrated ART model and operational context.
- `POST /v1/operations/driver-allocations`: match planned tasks to available
  driver candidates using stored pay quotes and recent accepted-task history.
- `GET /v1/operations/driver-allocations/{allocation_run_id}`: retrieve the
  persisted allocation result.
- `PATCH /v1/driver/assignments/{assignment_id}/response`: accept or decline an
  offered assignment; acceptance is counted in the following seven-day fairness
  history.
- `POST /v1/operations/vendor-commitments`: send a requested quantity and ready-by time.
- `PATCH /v1/vendor/commitments/{commitment_id}/response`: confirm quantity/readiness or report shortfall/rejection.
- `POST /v1/driver/stops/{stop_id}/events`: append an idempotent driver event.

All `/v1` endpoints except `/health` require `X-API-Key`. The `/ui` frontend uses
signed sessions and role checks. Pagination and result limits are enforced on
spatial search.

The insights demand number is a trailing daily mean with zero-order days included;
it is a baseline for evaluation, not a seasonal or promotion-aware forecast. Photo
bytes are stored in PostgreSQL for this MVP. For larger production photo volumes,
move image bytes to object storage and keep metadata in PostgreSQL. Redis is not
introduced: order/supply reads must remain authoritative and these operational
summaries are not yet shown to be hot enough to justify invalidation complexity.

## Research-paper design choices

- Manu: use the transactional outbox pattern to publish order, vendor, and
  planning events after database commits. This borrows a useful decoupling idea;
  it does not implement Manu's vector database system.
- FINGER and Fast-Convergent Proximity Graphs: these optimize approximate
  nearest-neighbor search over embedding vectors. They do not preserve the exact
  radius, polygon, inventory, and delivery constraints this workflow requires,
  so they are not used in the operational API.
- HARMONY: its distributed vector-search partitioning is not needed for this
  relational/geospatial workload. Revisit only if a measured embedding-search
  feature becomes a real requirement.

For route construction, use a vehicle-routing solver with pickup/delivery,
capacity, time-window, readiness, shift, and freshness constraints. The
ANN research papers do not solve that routing problem.

## Fair pricing and driver allocation

`POST /v1/operations/pay-quotes` takes a planned route task, a compensation
range, target acceptance-response time (ART), normalized task context, and a
versioned model calibration. The predictor uses the study-inspired form
`log(ART) = intercept + pay + pay^2 + context + pay x context + pay^2 x context`
for density, unattended-share, and evening context. It tests bounded pay steps
and selects the lowest tested offer whose predicted ART meets the target. If
none does, it returns the configured maximum with `target_met: false`. That
quote is never treated as a guaranteed driver response.

The paper reports empirical relationships and example effects; its coefficients
are not universal. The API therefore requires locally trained/calibrated
coefficients and their model version, region, and training date instead of
shipping invented defaults. Density must use the exact normalization used to
train that calibration. For production, persist model registry records and
restrict who can publish a calibration.

`POST /v1/operations/driver-allocations` takes tasks and compensation budgets,
drivers and per-round capacity, and eligible task-driver edges with suitability
scores and pay-quote IDs. The service verifies that tasks are still planned,
quotes belong to those tasks, and quotes fit budgets. CP-SAT uses a bounded
single-worker solve. Its objective lexicographically prioritizes assigning the
maximum number of feasible tasks, then considers suitability, pay cost,
predicted ART, and a convex penalty on recent accepted-task load. The history is
queried from the database for the previous seven days; clients cannot choose
their own fairness history. An unmet ART target is not allocated by default;
the task must explicitly set `allow_target_miss` to opt in.

The resulting `allocation_run`, assignment rows, route-stop `offered` statuses,
and outbox event are committed together. Drivers answer with the response
endpoint: accepted assignments change the route stop to `assigned`; declined
ones return it to `planned` for another round. Only `accepted` records count in
the future workload-balancing history. Each assignment response includes its
`assignment_id`, required by the driver's response endpoint. The fairness score is an operational
opportunity-balancing proxy, not a formal envy-free guarantee from the
unit-demand market paper.

The allocation request runs synchronously but has a 1--10 second CP-SAT limit
(default 3 seconds); `optimal` means CP-SAT proved the optimum for this encoded
objective, while a time-limited feasible result is labeled
`feasible_time_limited`. Database commands still use the 8-second asyncpg
timeout. Historical accepted counts are a proxy: if the product later needs
fair opportunity independent of acceptance, track offered exposure too.

Parcel boundaries are stored as validated WGS84 multipolygons in this MVP;
area is calculated with PostGIS `geography` in square metres. If local editing
or topology operations require a projected CRS, select it for the operating
region and transform at the database boundary rather than guessing an SRID.

## Planning worker and optimization model

The worker claims `queued` jobs with `FOR UPDATE SKIP LOCKED`, runs OR-Tools
guided local search with a bounded time limit, then persists route stops and the
objective breakdown. It enforces vehicle capacity, pickup-before-delivery,
vehicle shifts, stop windows, and each delivery pair's maximum transit/freshness
limit. All submitted stops are mandatory in this version; an infeasible batch is
reported as `infeasible` for operations to split, re-source, or review.
Jobs left in `running` for over ten minutes are returned to the queue after a
worker crash; the configured solve limit is at most two minutes.

The request must include square travel-time (minutes) and distance (metres)
matrices for its indexed locations, plus a provider name and timezone-aware
matrix-generation/planning timestamps. Generate matrices from the selected road
routing provider; this worker never substitutes straight-line distance for road
cost. Minute offsets are relative to `planning_start_at`. Cost is configured
per vehicle as fixed cents, cents per kilometre, and cents per paid minute,
including time-window waiting; the
response labels the objective in cents. Guided local search returns the best
feasible solution found before the time limit, not a proof of global optimality.
Saving route stops, updating job status, and writing `planning.succeeded`,
`planning.infeasible`, or `planning.failed` to the outbox happen transactionally.

The API/worker boundary is usable now, but this MVP expects the operations
planner to assemble confirmed orders, vendor pickups, vehicle data, and road
matrices into the planning-job payload. The automated sourcing-to-route data
assembler and maps-provider adapter remain integration work.

Farm-coordinate lookup is exact geospatial filtering, not vector ANN. The
vehicle-routing solver addresses the actual route problem; the FINGER and
proximity-graph papers do not optimize delivery routing.

## Before production

This is a production-oriented prototype, not a proven high-scale marketplace.
Before serving real customers, configure HTTPS, managed geocoding/routing,
Razorpay production keys and refund operations, SMTP/Twilio, Redis HA, stronger
authentication and role policies, rate limits, request tracing, audit and
retention policies, provider circuit breakers, backups/restore tests, and
operational dashboards. Payment capture verification and refund status
webhooks are implemented; refund initiation is not. Move farm photo bytes to
object storage. Tune indexes from representative `EXPLAIN (ANALYZE, BUFFERS)`
results and load/failure test the API, worker, PostgreSQL, Redis, and routing
provider before scaling them.
````

## File: requirements.txt
````
fastapi>=0.115,<1
uvicorn[standard]>=0.30,<1
asyncpg>=0.30,<1
ortools>=9.10,<10
pytest>=8,<9
httpx>=0.27,<1
python-multipart>=0.0.9,<1
itsdangerous>=2.2,<3
redis>=5,<7
````

## File: schema.sql
````sql
CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS farms (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL,
    address text NOT NULL DEFAULT '',
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'closed')),
    location geography(Point, 4326) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS farms_location_gist ON farms USING gist (location);
CREATE INDEX IF NOT EXISTS farms_status_idx ON farms (status);

CREATE TABLE IF NOT EXISTS products (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name text NOT NULL UNIQUE,
    category text NOT NULL,
    default_unit text NOT NULL,
    max_transit_minutes integer CHECK (max_transit_minutes > 0),
    status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive')),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS products_status_name_idx ON products (status, name);

CREATE TABLE IF NOT EXISTS produce_offers (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    farm_id uuid NOT NULL REFERENCES farms(id),
    product_id uuid NOT NULL REFERENCES products(id),
    available_quantity numeric(12, 3) NOT NULL CHECK (available_quantity >= 0),
    unit text NOT NULL,
    harvest_date date NOT NULL,
    ready_at timestamptz,
    unit_price_paise integer NOT NULL DEFAULT 0 CHECK (unit_price_paise >= 0),
    quality_grade text,
    status text NOT NULL DEFAULT 'available'
        CHECK (status IN ('available', 'committed', 'unavailable')),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS produce_offers_product_date_idx
    ON produce_offers (product_id, harvest_date, status);
CREATE INDEX IF NOT EXISTS produce_offers_farm_idx ON produce_offers (farm_id);

CREATE TABLE IF NOT EXISTS vendor_commitments (
    id uuid PRIMARY KEY,
    farm_id uuid NOT NULL REFERENCES farms(id),
    product_id uuid NOT NULL REFERENCES products(id),
    delivery_date date NOT NULL,
    requested_quantity numeric(12, 3) NOT NULL CHECK (requested_quantity > 0),
    confirmed_quantity numeric(12, 3) CHECK (confirmed_quantity >= 0),
    unit text NOT NULL,
    ready_by timestamptz NOT NULL,
    confirmed_ready_at timestamptz,
    response_note text,
    status text NOT NULL CHECK (status IN ('requested', 'confirmed', 'shortfall', 'rejected', 'cancelled')),
    idempotency_key text NOT NULL UNIQUE,
    request_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CHECK (confirmed_quantity IS NULL OR confirmed_quantity <= requested_quantity)
);
CREATE INDEX IF NOT EXISTS vendor_commitments_farm_status_idx
    ON vendor_commitments (farm_id, status, delivery_date);

CREATE TABLE IF NOT EXISTS land_parcels (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    farm_id uuid NOT NULL REFERENCES farms(id),
    name text NOT NULL,
    shape geometry(MultiPolygon, 4326) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (ST_IsValid(shape))
);
CREATE INDEX IF NOT EXISTS land_parcels_shape_gist ON land_parcels USING gist (shape);
CREATE INDEX IF NOT EXISTS land_parcels_farm_idx ON land_parcels (farm_id);

CREATE TABLE IF NOT EXISTS orders (
    id uuid PRIMARY KEY,
    customer_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN (
        'received', 'sourcing', 'confirmed', 'planning', 'dispatched',
        'delivered', 'cancelled', 'needs_review'
    )),
    delivery_point geography(Point, 4326),
    delivery_address text NOT NULL DEFAULT '',
    estimated_total_paise bigint,
    items_subtotal_paise bigint CHECK (items_subtotal_paise >= 0),
    platform_fee_paise bigint NOT NULL DEFAULT 0 CHECK (platform_fee_paise >= 0),
    delivery_fee_paise bigint NOT NULL DEFAULT 0 CHECK (delivery_fee_paise >= 0),
    payment_method text NOT NULL DEFAULT 'cash_on_delivery'
        CHECK (payment_method IN ('cash_on_delivery')),
    payment_status text NOT NULL DEFAULT 'pending'
        CHECK (payment_status IN ('pending', 'paid', 'failed', 'refunded')),
    estimated_delivery_minutes integer,
    estimated_route_distance_m integer,
    delivery_window tstzrange,
    idempotency_key text NOT NULL UNIQUE,
    request_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS orders_customer_created_idx ON orders (customer_id, created_at DESC);
CREATE INDEX IF NOT EXISTS orders_status_created_idx ON orders (status, created_at);
CREATE INDEX IF NOT EXISTS orders_delivery_window_gist ON orders USING gist (delivery_window);

CREATE TABLE IF NOT EXISTS order_lines (
    id bigserial PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    product_id uuid NOT NULL REFERENCES products(id),
    quantity numeric(12, 3) NOT NULL CHECK (quantity > 0),
    unit text NOT NULL,
    allow_substitution boolean NOT NULL DEFAULT false
);
CREATE INDEX IF NOT EXISTS order_lines_order_idx ON order_lines (order_id);
ALTER TABLE vendor_commitments ADD COLUMN IF NOT EXISTS order_id uuid REFERENCES orders(id) ON DELETE SET NULL;
ALTER TABLE vendor_commitments ADD COLUMN IF NOT EXISTS order_line_id bigint REFERENCES order_lines(id) ON DELETE SET NULL;
ALTER TABLE vendor_commitments ADD COLUMN IF NOT EXISTS offer_id uuid REFERENCES produce_offers(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS vendor_commitments_order_idx ON vendor_commitments(order_id, status);

CREATE TABLE IF NOT EXISTS planning_jobs (
    id uuid PRIMARY KEY,
    status text NOT NULL CHECK (status IN (
        'queued', 'running', 'succeeded', 'infeasible', 'failed', 'cancelled'
    )),
    idempotency_key text NOT NULL UNIQUE,
    request_hash text NOT NULL,
    payload jsonb NOT NULL,
    result jsonb,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS planning_jobs_queue_idx ON planning_jobs (created_at)
    WHERE status = 'queued';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS planning_job_id uuid REFERENCES planning_jobs(id) ON DELETE SET NULL;

CREATE TABLE IF NOT EXISTS route_stops (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    planning_job_id uuid NOT NULL REFERENCES planning_jobs(id),
    order_id uuid REFERENCES orders(id),
    vehicle_id uuid NOT NULL,
    task_id uuid NOT NULL,
    stop_type text NOT NULL CHECK (stop_type IN ('pickup', 'delivery', 'depot')),
    sequence_number integer NOT NULL CHECK (sequence_number >= 0),
    status text NOT NULL DEFAULT 'planned',
    location geography(Point, 4326) NOT NULL,
    service_window tstzrange,
    arrival_minute integer NOT NULL CHECK (arrival_minute >= 0),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (planning_job_id, vehicle_id, sequence_number),
    UNIQUE (planning_job_id, task_id)
);

CREATE TABLE IF NOT EXISTS delivery_events (
    id uuid PRIMARY KEY,
    route_stop_id uuid NOT NULL REFERENCES route_stops(id),
    idempotency_key text NOT NULL UNIQUE,
    request_hash text NOT NULL,
    event_type text NOT NULL CHECK (event_type IN (
        'arrived', 'picked_up', 'delivered', 'failed', 'quality_rejected'
    )),
    occurred_at timestamptz NOT NULL,
    location geography(Point, 4326),
    note text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS delivery_events_stop_idx ON delivery_events (route_stop_id, occurred_at);

CREATE TABLE IF NOT EXISTS outbox_events (
    id bigserial PRIMARY KEY,
    aggregate_type text NOT NULL,
    aggregate_id uuid NOT NULL,
    event_type text NOT NULL,
    payload jsonb NOT NULL,
    idempotency_key text UNIQUE,
    request_hash text,
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
);
CREATE INDEX IF NOT EXISTS outbox_unpublished_idx ON outbox_events (id)
    WHERE published_at IS NULL;

CREATE TABLE IF NOT EXISTS pay_quotes (
    id uuid PRIMARY KEY,
    task_id uuid NOT NULL,
    idempotency_key text NOT NULL UNIQUE,
    request_hash text NOT NULL,
    model_version text NOT NULL,
    calibration jsonb NOT NULL,
    context jsonb NOT NULL,
    offered_compensation_cents integer NOT NULL CHECK (offered_compensation_cents >= 0),
    predicted_acceptance_minutes double precision NOT NULL CHECK (predicted_acceptance_minutes > 0),
    target_acceptance_minutes double precision NOT NULL CHECK (target_acceptance_minutes > 0),
    target_met boolean NOT NULL,
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS pay_quotes_task_created_idx ON pay_quotes (task_id, created_at DESC);

CREATE TABLE IF NOT EXISTS allocation_runs (
    id uuid PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE,
    request_hash text NOT NULL,
    status text NOT NULL CHECK (status IN ('optimal', 'feasible_time_limited', 'failed')),
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS driver_task_assignments (
    id uuid PRIMARY KEY,
    allocation_run_id uuid NOT NULL REFERENCES allocation_runs(id),
    task_id uuid NOT NULL,
    driver_id uuid NOT NULL,
    pay_quote_id uuid NOT NULL REFERENCES pay_quotes(id),
    compensation_cents integer NOT NULL CHECK (compensation_cents >= 0),
    predicted_acceptance_minutes double precision NOT NULL CHECK (predicted_acceptance_minutes > 0),
    fit_score integer NOT NULL CHECK (fit_score BETWEEN 0 AND 100),
    status text NOT NULL DEFAULT 'offered' CHECK (status IN ('offered', 'accepted', 'declined', 'expired')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (allocation_run_id, task_id)
);
CREATE INDEX IF NOT EXISTS driver_task_assignments_driver_idx
    ON driver_task_assignments (driver_id, created_at DESC);
````
