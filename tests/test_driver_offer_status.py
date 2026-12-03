from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import ui


class _Connection:
    def __init__(self, offer_ids):
        self.offer_ids = offer_ids
        self.query = None
        self.arguments = None

    async def fetch(self, query, *arguments):
        self.query = query
        self.arguments = arguments
        return [{"id": offer_id} for offer_id in self.offer_ids]


class _Pool:
    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def acquire(self):
        yield self.connection


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/ui/driver/offers/status",
            "raw_path": b"/ui/driver/offers/status",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"localhost:8000")],
            "client": ("127.0.0.1", 1234),
            "server": ("localhost", 8000),
        }
    )


def test_driver_offer_status_requires_authentication(monkeypatch):
    async def fake_current_user(request):
        return None

    monkeypatch.setattr(ui, "current_user", fake_current_user)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(ui.driver_offer_status(_request()))

    assert exc_info.value.status_code == 401


def test_driver_offer_status_rejects_non_drivers(monkeypatch):
    async def fake_current_user(request):
        return {"role": "customer"}

    monkeypatch.setattr(ui, "current_user", fake_current_user)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(ui.driver_offer_status(_request()))

    assert exc_info.value.status_code == 403


def test_driver_offer_status_returns_only_the_signed_in_drivers_offers(monkeypatch):
    driver_id = uuid4()
    offer_ids = [uuid4(), uuid4()]
    connection = _Connection(offer_ids)
    pool = _Pool(connection)

    async def fake_current_user(request):
        return {"id": driver_id, "role": "driver"}

    monkeypatch.setattr(ui, "current_user", fake_current_user)
    monkeypatch.setattr(ui, "get_pool", lambda request: pool)

    response = asyncio.run(ui.driver_offer_status(_request()))

    assert response.status_code == 200
    assert response.body == (
        '{"offer_ids":['
        + ",".join(f'"{offer_id}"' for offer_id in offer_ids)
        + "]}"
    ).encode()
    assert response.headers["cache-control"] == "no-store"
    assert "a.driver_id = $1 AND a.status = 'offered'" in connection.query
    assert connection.arguments == (driver_id,)
