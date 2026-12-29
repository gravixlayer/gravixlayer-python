"""
Tests for GravixLayer sync and async client scaffolding.

Covers: initialization, auth, URL normalization, retry logic, error handling,
context managers, headers, and resource attributes.
"""

import pytest
import httpx
import respx

from tests.utils import TEST_API_KEY, TEST_BASE_URL, AGENTS_BASE, VALID_UUID, make_runtime_response

from gravixlayer import GravixLayer, AsyncGravixLayer
from gravixlayer.types.exceptions import (
    GravixLayerError,
    GravixLayerAuthenticationError,
    GravixLayerRateLimitError,
    GravixLayerServerError,
    GravixLayerBadRequestError,
    GravixLayerConnectionError,
)


# ===================================================================
# Sync Client — Initialization
# ===================================================================


class TestSyncClientInit:
    def test_requires_api_key(self):
        with pytest.raises(ValueError, match="API key must be provided"):
            GravixLayer(api_key=None, base_url=TEST_BASE_URL)

    def test_api_key_from_env(self, monkeypatch):
        monkeypatch.setenv("GRAVIXLAYER_API_KEY", "env-key")
        client = GravixLayer(base_url=TEST_BASE_URL)
        assert client.api_key == "env-key"
        client.close()

    def test_explicit_api_key_overrides_env(self, monkeypatch):
        monkeypatch.setenv("GRAVIXLAYER_API_KEY", "env-key")
        client = GravixLayer(api_key="explicit-key", base_url=TEST_BASE_URL)
        assert client.api_key == "explicit-key"
        client.close()

    def test_default_base_url(self, monkeypatch):
        monkeypatch.delenv("GRAVIXLAYER_BASE_URL", raising=False)
        client = GravixLayer(api_key=TEST_API_KEY)
        assert client.base_url == "https://api.gravixlayer.ai"
        client.close()

    def test_base_url_from_env(self, monkeypatch):
        monkeypatch.setenv("GRAVIXLAYER_API_KEY", TEST_API_KEY)
        monkeypatch.setenv("GRAVIXLAYER_BASE_URL", "https://custom.api.com")
        client = GravixLayer()
        assert client.base_url == "https://custom.api.com"
        client.close()

    def test_base_url_invalid_scheme(self):
        with pytest.raises(ValueError, match="must start with http"):
            GravixLayer(api_key=TEST_API_KEY, base_url="ftp://invalid.com")

    def test_base_url_preserves_path(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url="https://api.example.com/v1/inference")
        assert client.base_url == "https://api.example.com/v1/inference"
        client.close()

    def test_base_url_strips_trailing_slash(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url="https://api.example.com/")
        assert not client.base_url.endswith("/")
        client.close()

    def test_cloud_region_defaults(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        # No cloud and no region are deliberate defaults: creates carry
        # neither, and the server resolves the platform default placement —
        # which lives in exactly one place, never client-side.
        assert client.cloud == ""
        assert client.region == ""
        client.close()

    def test_region_derives_the_endpoint(self):
        client = GravixLayer(api_key=TEST_API_KEY, region="eu-west-1")
        assert client.base_url == "https://api.eu-west-1.gravixlayer.ai"
        assert client.region == "eu-west-1"
        client.close()

    def test_explicit_base_url_wins_over_region_derivation(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, region="eu-west-1")
        assert client.base_url == TEST_BASE_URL
        assert client.region == "eu-west-1"
        client.close()

    def test_region_shape_enforced_on_the_derivation_path(self):
        with pytest.raises(ValueError, match="region must be"):
            GravixLayer(api_key=TEST_API_KEY, region="evil.com/x")
        # …but an explicit endpoint bypasses derivation, so operator-defined
        # region names outside the cloud shape still pass into create bodies.
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, region="custom_Region")
        assert client.region == "custom_Region"
        client.close()

    def test_cloud_region_from_env(self, monkeypatch):
        monkeypatch.setenv("GRAVIXLAYER_CLOUD", "aws")
        monkeypatch.setenv("GRAVIXLAYER_REGION", "us-west-2")
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        assert client.cloud == "aws"
        assert client.region == "us-west-2"
        client.close()

    def test_custom_timeout(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, timeout=120.0)
        assert client.timeout == 120.0
        client.close()

    def test_custom_max_retries(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=5)
        assert client.max_retries == 5
        client.close()

    def test_has_runtimes_resource(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        assert hasattr(client, "runtime")
        client.close()

    def test_has_templates_resource(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        assert hasattr(client, "templates")
        client.close()

    def test_has_agents_resource(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        assert hasattr(client, "agents")
        client.close()

    def test_has_identity_and_network_policies_resources(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        assert hasattr(client, "identity")
        assert hasattr(client.identity, "providers")
        assert hasattr(client, "network_policies")
        client.close()

    def test_user_agent_header_contains_version(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        ua = client._http_client.headers.get("User-Agent", "")
        assert ua.startswith("gravixlayer-python/")
        client.close()

    def test_custom_headers_merged(self):
        custom = {"X-Custom": "value"}
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, headers=custom)
        assert client._http_client.headers.get("X-Custom") == "value"
        client.close()

    @respx.mock
    def test_api_key_is_sent_to_the_api_only(self):
        route = respx.get(f"{AGENTS_BASE}/runtime").mock(return_value=httpx.Response(200, json={}))
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        client._make_request("GET", "runtime", _service="v1/agents")
        assert route.calls.last.request.headers["Authorization"] == f"Bearer {TEST_API_KEY}"
        assert "Authorization" not in client._http_client.headers
        client.close()

    @respx.mock
    def test_custom_authorization_replaces_the_api_key(self):
        route = respx.get(f"{AGENTS_BASE}/runtime").mock(return_value=httpx.Response(200, json={}))
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, headers={"authorization": "Token t"})
        client._make_request("GET", "runtime", _service="v1/agents")
        assert route.calls.last.request.headers["Authorization"] == "Token t"
        client.close()

    def test_http2_defaults_to_lanes(self):
        from gravixlayer._lanes import LanesTransport

        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        transport = client._http_client._transport
        assert isinstance(transport, LanesTransport)
        assert transport._http2 is True
        client.close()

    def test_http2_false_uses_plain_pool(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, http2=False)
        pool = client._http_client._transport._pool
        assert pool._http2 is False
        assert pool._http1 is True
        client.close()


# ===================================================================
# Sync Client — warmup (cold TLS / connection pool)
# ===================================================================


class TestSyncWarmup:
    def test_warmup_succeeds_on_200(self, mock_api):
        mock_api.get(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(200, json={"runtimes": [], "total": 0})
        )
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        c.warmup()
        c.close()

    def test_warmup_401_raises(self, mock_api):
        mock_api.get(f"{AGENTS_BASE}/runtime").mock(return_value=httpx.Response(401))
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        with pytest.raises(GravixLayerAuthenticationError):
            c.warmup()
        c.close()

    def test_warmup_redirect_raises_sdk_error(self, mock_api):
        mock_api.get(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(302, headers={"location": "https://example.com/elsewhere"})
        )
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        with pytest.raises(GravixLayerError) as raised:
            c.warmup()
        assert raised.value.status == 302
        c.close()

    def test_warmup_on_init_calls_list_endpoint(self, mock_api):
        route = mock_api.get(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(200, json={"runtimes": [], "total": 0})
        )
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, warmup_on_init=True)
        c.close()
        assert route.called


# ===================================================================
# Sync Client — Context Manager
# ===================================================================


class TestSyncClientContextManager:
    def test_context_manager(self):
        with GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            assert client.api_key == TEST_API_KEY

    def test_close_is_idempotent(self):
        client = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        client.close()
        client.close()  # should not raise


# ===================================================================
# Sync Client — _make_request and Error Handling
# ===================================================================


class TestSyncClientRequest:
    def test_401_raises_auth_error(self, client, mock_api):
        mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
            return_value=httpx.Response(401, json={"error": "Unauthorized"})
        )
        with pytest.raises(GravixLayerAuthenticationError):
            client.runtime.get(VALID_UUID)

    def test_redirect_raises_sdk_error(self, client, mock_api):
        mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
            return_value=httpx.Response(302, headers={"location": "https://example.com/elsewhere"})
        )
        with pytest.raises(GravixLayerError) as raised:
            client.runtime.get(VALID_UUID)
        assert raised.value.status == 302
        assert not isinstance(raised.value, httpx.HTTPStatusError)

    def test_429_raises_rate_limit_after_retries(self, mock_api):
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=0)
        mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
            return_value=httpx.Response(429, text="Too Many Requests")
        )
        with pytest.raises(GravixLayerRateLimitError):
            c.runtime.get(VALID_UUID)
        c.close()

    def test_post_503_is_not_replayed(self, mock_api):
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=3)
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(503, text="unavailable")
        )
        with pytest.raises(GravixLayerServerError):
            c.runtime.create()
        assert len(mock_api.calls) == 1
        c.close()

    def test_403_does_not_retry(self, mock_api):
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=3)
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(
                403,
                json={
                    "error": "Runtime quota exceeded",
                    "code": "quota_exceeded",
                    "message": "CPU quota exceeded. Reduce running runtimes or upgrade your tier.",
                    "exceeded": ["vcpu"],
                },
            )
        )
        with pytest.raises(GravixLayerBadRequestError) as caught:
            c.runtime.create()
        err = caught.value
        assert str(err) == "CPU quota exceeded. Reduce running runtimes or upgrade your tier."
        assert err.status == 403
        assert err.code == "quota_exceeded"
        assert err.body["exceeded"] == ["vcpu"]
        assert len(mock_api.calls) == 1
        c.close()

    def test_402_does_not_retry(self, mock_api):
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=3)
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(402, text="empty wallet")
        )
        with pytest.raises(GravixLayerBadRequestError):
            c.runtime.create()
        assert len(mock_api.calls) == 1
        c.close()

    def test_429_retries_regardless_of_body(self, mock_api):
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=1)
        mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
            side_effect=[
                httpx.Response(
                    429,
                    json={"error": "Runtime quota exceeded", "exceeded": ["vcpu"]},
                    headers={"Retry-After": "0"},
                ),
                httpx.Response(200, json=make_runtime_response()),
            ]
        )
        assert c.runtime.get(VALID_UUID).runtime_id == VALID_UUID
        assert len(mock_api.calls) == 2
        c.close()

    def test_400_raises_bad_request(self, client, mock_api):
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(400, text="Bad Request")
        )
        with pytest.raises(GravixLayerBadRequestError):
            client.runtime.create()

    def test_500_raises_server_error_after_retries(self, mock_api):
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=0)
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(500, text="Internal Server Error")
        )
        with pytest.raises(GravixLayerServerError):
            c.runtime.create()
        c.close()

    def test_connection_error_raises_after_retries(self, mock_api):
        c = GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=0)
        mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
            side_effect=httpx.ConnectError("Connection refused")
        )
        with pytest.raises(GravixLayerConnectionError):
            c.runtime.get(VALID_UUID)
        c.close()

    def test_successful_request_returns_response(self, client, mock_api):
        mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        rt = client.runtime.get(VALID_UUID)
        assert rt.runtime_id == VALID_UUID
        assert rt.status == "running"

    def test_absolute_url_endpoint(self, client, mock_api):
        abs_url = "https://other.api.com/custom"
        mock_api.get(abs_url).mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        resp = client._make_request("GET", abs_url)
        assert resp.json() == {"ok": True}


# ===================================================================
# Async Client — Initialization
# ===================================================================


class TestAsyncClientInit:
    def test_requires_api_key(self):
        with pytest.raises(ValueError, match="API key must be provided"):
            AsyncGravixLayer(api_key=None, base_url=TEST_BASE_URL)

    def test_api_key_from_env(self, monkeypatch):
        monkeypatch.setenv("GRAVIXLAYER_API_KEY", "env-key")
        c = AsyncGravixLayer(base_url=TEST_BASE_URL)
        assert c.api_key == "env-key"

    def test_cloud_region_defaults(self, monkeypatch):
        monkeypatch.delenv("GRAVIXLAYER_CLOUD", raising=False)
        monkeypatch.delenv("GRAVIXLAYER_REGION", raising=False)
        c = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        # Neither dimension is a client default — the server resolves the
        # platform default placement, in exactly one place.
        assert c.cloud == ""
        assert c.region == ""

    def test_region_derives_the_endpoint(self):
        c = AsyncGravixLayer(api_key=TEST_API_KEY, region="ap-south-1")
        assert c.base_url == "https://api.ap-south-1.gravixlayer.ai"

    def test_base_url_preserves_path(self):
        c = AsyncGravixLayer(api_key=TEST_API_KEY, base_url="https://api.example.com/v1/files")
        assert c.base_url == "https://api.example.com/v1/files"

    def test_base_url_invalid_scheme(self):
        with pytest.raises(ValueError, match="must start with http"):
            AsyncGravixLayer(api_key=TEST_API_KEY, base_url="ftp://bad.com")

    def test_has_runtimes_and_templates(self):
        c = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        assert hasattr(c, "runtime")
        assert hasattr(c, "templates")

    def test_has_agents_resource(self):
        c = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        assert hasattr(c, "agents")

    def test_has_identity_and_network_policies_resources(self):
        c = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        assert hasattr(c, "identity")
        assert hasattr(c.identity, "providers")
        assert hasattr(c, "network_policies")

    def test_user_agent_contains_version(self):
        c = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        ua = c._http_client.headers.get("User-Agent", "")
        assert "gravixlayer-python/" in ua

    @pytest.mark.asyncio
    @respx.mock
    async def test_api_key_is_sent_to_the_api_only(self):
        route = respx.get(f"{AGENTS_BASE}/runtime").mock(return_value=httpx.Response(200, json={}))
        async with AsyncGravixLayer(
            api_key=TEST_API_KEY, base_url=TEST_BASE_URL, headers={"X-Custom": "value"}
        ) as client:
            await client._make_request("GET", "runtime", _service="v1/agents")
            assert "Authorization" not in client._http_client.headers
        request = route.calls.last.request
        assert request.headers["Authorization"] == f"Bearer {TEST_API_KEY}"
        assert request.headers["X-Custom"] == "value"

    @pytest.mark.asyncio
    async def test_http2_defaults_to_lanes(self):
        from gravixlayer._lanes import AsyncLanesTransport

        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            transport = client._http_client._transport
            assert isinstance(transport, AsyncLanesTransport)
            assert transport._http2 is True

    @pytest.mark.asyncio
    async def test_http2_false_uses_plain_pool(self):
        async with AsyncGravixLayer(
            api_key=TEST_API_KEY, base_url=TEST_BASE_URL, http2=False
        ) as client:
            pool = client._http_client._transport._pool
            assert pool._http2 is False
            assert pool._http1 is True


# ===================================================================
# Async Client — warmup
# ===================================================================


class TestAsyncWarmup:
    @pytest.mark.asyncio
    async def test_warmup_succeeds_on_200(self, mock_api):
        mock_api.get(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(200, json={"runtimes": [], "total": 0})
        )
        c = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL)
        await c.warmup()
        await c.aclose()


# ===================================================================
# Async Client — Context Manager
# ===================================================================


class TestAsyncClientContextManager:
    @pytest.mark.asyncio
    async def test_async_context_manager(self):
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            assert client.api_key == TEST_API_KEY


# ===================================================================
# Async Client — Error Handling
# ===================================================================


class TestAsyncClientErrors:
    @pytest.mark.asyncio
    async def test_401_raises_auth_error(self, mock_api):
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
                return_value=httpx.Response(401, json={"error": "Unauthorized"})
            )
            with pytest.raises(GravixLayerAuthenticationError):
                await client.runtime.get(VALID_UUID)

    @pytest.mark.asyncio
    async def test_429_raises_rate_limit(self, mock_api):
        client = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=0)
        mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
            return_value=httpx.Response(429, text="Too Many Requests")
        )
        with pytest.raises(GravixLayerRateLimitError):
            await client.runtime.get(VALID_UUID)
        await client.aclose()

    @pytest.mark.asyncio
    async def test_403_does_not_retry(self, mock_api):
        client = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=3)
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(
                403,
                json={
                    "error": "Runtime quota exceeded",
                    "code": "quota_exceeded",
                    "message": "CPU quota exceeded. Reduce running runtimes or upgrade your tier.",
                    "exceeded": ["ram_gb"],
                },
            )
        )
        with pytest.raises(GravixLayerBadRequestError) as caught:
            await client.runtime.create()
        err = caught.value
        assert str(err) == "CPU quota exceeded. Reduce running runtimes or upgrade your tier."
        assert err.status == 403
        assert err.code == "quota_exceeded"
        assert len(mock_api.calls) == 1
        await client.aclose()

    @pytest.mark.asyncio
    async def test_429_retries_regardless_of_body(self, mock_api):
        client = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=1)
        mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
            side_effect=[
                httpx.Response(
                    429,
                    json={"error": "Runtime quota exceeded", "exceeded": ["vcpu"]},
                    headers={"Retry-After": "0"},
                ),
                httpx.Response(200, json=make_runtime_response()),
            ]
        )
        runtime = await client.runtime.get(VALID_UUID)
        assert runtime.runtime_id == VALID_UUID
        assert len(mock_api.calls) == 2
        await client.aclose()

    @pytest.mark.asyncio
    async def test_500_raises_server_error(self, mock_api):
        client = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=0)
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(500, text="Server Error")
        )
        with pytest.raises(GravixLayerServerError):
            await client.runtime.create()
        await client.aclose()

    @pytest.mark.asyncio
    async def test_connection_error(self, mock_api):
        client = AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, max_retries=0)
        mock_api.get(f"{AGENTS_BASE}/runtime/{VALID_UUID}").mock(
            side_effect=httpx.ConnectError("Connection refused")
        )
        with pytest.raises(GravixLayerConnectionError):
            await client.runtime.get(VALID_UUID)
        await client.aclose()


# ===================================================================
# Exception Hierarchy
# ===================================================================


class TestExceptionHierarchy:
    def test_all_exceptions_inherit_base(self):
        assert issubclass(GravixLayerAuthenticationError, GravixLayerError)
        assert issubclass(GravixLayerRateLimitError, GravixLayerError)
        assert issubclass(GravixLayerServerError, GravixLayerError)
        assert issubclass(GravixLayerBadRequestError, GravixLayerError)
        assert issubclass(GravixLayerConnectionError, GravixLayerError)

    def test_base_inherits_exception(self):
        assert issubclass(GravixLayerError, Exception)

    def test_exception_message(self):
        err = GravixLayerAuthenticationError("auth failed")
        assert str(err) == "auth failed"
