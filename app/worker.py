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
