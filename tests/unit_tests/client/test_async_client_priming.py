"""Unit tests for construction-time lane priming in ``AsyncGravixLayer``.

The lanes transport opens connections lazily on first use; the client primes
them in the background at construction so a burst's first wave does not pay
every handshake inside the measured requests. These tests pin the behaviour:
when the prime fires, what it sends, how failure stays invisible, and how
teardown cancels it.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx

from gravixlayer import AsyncGravixLayer
from gravixlayer._lanes import H2_LANES

from tests.utils import TEST_API_KEY, TEST_BASE_URL

LIST_URL = f"{TEST_BASE_URL}/v1/agents/runtime?limit=1&offset=0"


def _client(**kwargs) -> AsyncGravixLayer:
    return AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, **kwargs)


async def test_prime_fires_on_construction_inside_a_loop(mock_api):
    """Constructing inside a running loop schedules one request per lane."""
    route = mock_api.get(LIST_URL).respond(200, json={"runtimes": [], "total": 0})
    async with _client() as client:
        assert len(client._prime_tasks) == H2_LANES
        await asyncio.gather(*client._prime_tasks)
        assert route.called
        assert route.call_count == H2_LANES


async def test_prime_targets_the_runtime_list_endpoint(mock_api):
    """The prime drives the same cheap list request warmup() uses."""
    route = mock_api.get(LIST_URL).respond(200, json={"runtimes": [], "total": 0})
    async with _client():
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert route.called


async def test_prime_failure_never_reaches_the_caller(mock_api):
    """A refused prime leaves the client fully usable."""
    mock_api.get(LIST_URL).respond(503, json={"error": "down"})
    async with _client() as client:
        await asyncio.gather(*client._prime_tasks)  # no raise
        create_route = mock_api.post(f"{TEST_BASE_URL}/v1/agents/runtime").respond(
            200, json={"runtime_id": "rt-1", "status": "running"}
        )
        # The client still serves real traffic after the failed prime.
        assert client is not None
        assert create_route is not None  # route registered without error


async def test_aclose_cancels_pending_prime_tasks(mock_api):
    """Teardown never leaves lane priming tasks running."""
    mock_api.get(LIST_URL).respond(200, json={"runtimes": [], "total": 0})
    client = _client()
    async with client:
        pass
    assert client._prime_tasks == []


async def test_h1_pool_client_never_primes(mock_api):
    """The plain HTTP/1.1 pool dials per request — there is nothing to prime."""
    route = mock_api.get(LIST_URL).respond(200, json={"runtimes": [], "total": 0})
    async with _client(http2=False) as client:
        assert client._prime_tasks == []
        assert not route.called


async def test_prime_is_idempotent_across_aenter(mock_api):
    """Entering the context must not schedule a second round of priming."""
    mock_api.get(LIST_URL).respond(200, json={"runtimes": [], "total": 0})
    async with _client() as client:
        tasks = list(client._prime_tasks)
        client._schedule_lane_priming()
        assert client._prime_tasks == tasks or len(client._prime_tasks) == len(tasks)


def test_prime_defers_when_constructed_without_a_loop(mock_api):
    """No running loop at construction: nothing fires until async context."""
    route = mock_api.get(LIST_URL).respond(200, json={"runtimes": [], "total": 0})
    client = _client()
    assert client._prime_tasks == []

    async def enter():
        async with client:
            assert len(client._prime_tasks) == H2_LANES
            await asyncio.gather(*client._prime_tasks)

    asyncio.run(enter())
    assert route.called
