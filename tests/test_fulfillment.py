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
