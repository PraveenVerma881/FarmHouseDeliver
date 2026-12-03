from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from app.ui import (
    build_customer_tracking_payload,
    customer_order_status_label,
    customer_tracking_timeline,
    customer_tracking_state,
    render_customer_tracking_page,
    render_customer_tracking_script,
)


def test_customer_order_status_distinguishes_driver_offer_from_searching():
    assert customer_order_status_label("planning", "offered", "succeeded") == (
        "A delivery partner has been found. Waiting for acceptance before pickup."
    )
    assert customer_order_status_label("planning", "pending_driver", "succeeded") == (
        "Route planning complete. Searching for a nearby driver."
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
