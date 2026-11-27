"""Batched Redis eligibility and post-presence pagination checks."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from redis.exceptions import ConnectionError as RedisConnectionError

from app.services import host_availability_service
from app.services.presence_service import PresenceService, PresenceStorageUnavailable


class FakePipeline:
    def __init__(self, results):
        self.results = results
        self.commands = []
        self.execute = AsyncMock(side_effect=self._execute)

    def eval(self, *args):
        self.commands.append(args)
        return self

    async def _execute(self):
        return self.results


def test_available_host_ids_refreshes_presence_in_one_redis_pipeline():
    host_ids = [uuid4() for _ in range(5)]
    results = [
        [1, "available", "1", "", 1, 0],
        [1, "offline", "1", "", 0, 1],
        [1, "online", "0", "", 1, 0],
        [1, "busy", "1", "call-id", 1, 0],
        [1, "offline", "1", "", 0, 0],
    ]
    pipeline = FakePipeline(results)
    redis = MagicMock()
    redis.pipeline.return_value = pipeline
    service = PresenceService(redis)

    available = asyncio.run(service.get_available_host_ids(host_ids))

    assert available == {host_ids[0]}
    redis.pipeline.assert_called_once_with(transaction=False)
    assert len(pipeline.commands) == len(host_ids)
    assert pipeline.execute.await_count == 1
    assert all(command[1] == 4 for command in pipeline.commands)


def test_available_host_ids_fails_closed_when_redis_pipeline_fails():
    pipeline = FakePipeline([])
    pipeline.execute.side_effect = RedisConnectionError("redis unavailable")
    redis = MagicMock()
    redis.pipeline.return_value = pipeline
    service = PresenceService(redis)
    with pytest.raises(PresenceStorageUnavailable):
        asyncio.run(service.get_available_host_ids([uuid4()]))


def test_availability_paginates_after_redis_filter_and_counts_all_eligible(monkeypatch):
    hosts = [
        SimpleNamespace(
            id=uuid4(), display_name=f"Host {index}", profile_picture=None,
            audio_enabled=True, video_enabled=False, audio_coins_per_minute=10,
            video_coins_per_minute=None, is_active=True,
        )
        for index in range(4)
    ]
    batches = [hosts[:3], hosts[3:], []]
    calls = 0

    def fetch_batch(_db, **_kwargs):
        nonlocal calls
        batch = batches[calls]
        calls += 1
        return batch

    class FakePresence:
        async def get_available_host_ids(self, host_ids):
            # Only original positions 1 and 3 are available. Pagination must
            # select the second eligible host after filtering.
            return {hosts[1].id, hosts[3].id}.intersection(host_ids)

    monkeypatch.setattr(host_availability_service, "_fetch_active_host_batch", fetch_batch)
    result = asyncio.run(host_availability_service.list_available_hosts(
        None, FakePresence(), limit=1, offset=1,
    ))
    assert [item.id for item in result["items"]] == [hosts[3].id]
    assert result["pagination"] == {
        "page": 2, "limit": 1, "offset": 1, "total": 2,
        "total_pages": 2, "has_next": False, "has_previous": True,
    }
    assert calls == 3  # two candidate batches and one exhaustion check


def test_availability_maps_redis_failure_to_503(monkeypatch):
    host = SimpleNamespace(
        id=uuid4(), display_name="Host", profile_picture=None,
        audio_enabled=True, video_enabled=False, audio_coins_per_minute=10,
        video_coins_per_minute=None, is_active=True,
    )
    batches = iter([[host], []])
    monkeypatch.setattr(host_availability_service, "_fetch_active_host_batch", lambda *_a, **_k: next(batches))

    class FailedPresence:
        async def get_available_host_ids(self, _ids):
            raise PresenceStorageUnavailable("unavailable")

    with pytest.raises(HTTPException) as error:
        asyncio.run(host_availability_service.list_available_hosts(None, FailedPresence()))
    assert error.value.status_code == 503


def test_openapi_exposes_real_time_availability_and_distinct_activation_path():
    from app.main import app
    from app.api.routes.host_presence import router as presence_router
    from app.api.routes.hosts import router as hosts_router

    paths = app.openapi()["paths"]
    assert "get" in paths["/api/v1/hosts/available"]
    assert "patch" in paths["/api/v1/hosts/me/availability"]
    assert "patch" in paths["/api/v1/hosts/me/activation"]
    matching_routes = [
        route
        for router in (presence_router, hosts_router)
        for route in router.routes
        if getattr(route, "path", None) == "/api/v1/hosts/me/availability"
        and "PATCH" in getattr(route, "methods", set())
    ]
    assert len(matching_routes) == 1
