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


