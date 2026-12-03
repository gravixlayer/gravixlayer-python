"""
Parity-surface tests: async create (``wait``), ``mcp`` attach spec, extended
runtime record fields, live metrics, quota, build retry, provider by-type
listing, and API-key listing — across the sync and async clients.
"""

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from tests.utils import TEST_API_KEY, TEST_BASE_URL, AGENTS_BASE, VALID_UUID, make_runtime_response

from gravixlayer import GravixLayer, AsyncGravixLayer
from gravixlayer.types.agents import Quota
from gravixlayer.types.runtime import RuntimeLiveMetrics
from gravixlayer.types.secret_providers import IdentityAPIKeyList

SB = f"{AGENTS_BASE}/runtime"
IDENTITY_BASE = f"{TEST_BASE_URL}/v1/identity"


def _body(request: httpx.Request) -> dict:
    return json.loads(request.content.decode())


def _query(request: httpx.Request) -> dict:
    return parse_qs(urlparse(str(request.url)).query)


class TestCreateWaitAndMCP:
    def test_wait_false_and_mcp_are_sent(self, client, mock_api):
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(202, json={"id": VALID_UUID, "status": "creating"})
        )
        rt = client.runtime.create(
            wait=False,
            mcp={"servers": [{"server": "my-server", "allow": ["*"]}]},
        )
        body = _body(mock_api.calls[0].request)
        assert body["wait"] is False
        assert body["mcp"] == {"servers": [{"server": "my-server", "allow": ["*"]}]}
        assert rt.runtime_id == VALID_UUID
        assert rt.status == "creating"

    def test_wait_and_mcp_omitted_when_unset(self, client, mock_api):
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        client.runtime.create()
        body = _body(mock_api.calls[0].request)
        assert "wait" not in body
        assert "mcp" not in body

    @pytest.mark.asyncio
    async def test_async_create_sends_wait_and_mcp(self, mock_api):
        mock_api.post(f"{AGENTS_BASE}/runtime").mock(
            return_value=httpx.Response(202, json={"id": VALID_UUID, "status": "creating"})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            rt = await client.runtime.create(wait=False, mcp={"servers": []})
        body = _body(mock_api.calls[0].request)
        assert body["wait"] is False
        assert body["mcp"] == {"servers": []}
        assert rt.status == "creating"


class TestRuntimeInfoExtendedFields:
    def test_os_arch_error_message_parsed(self, client, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}").mock(
            return_value=httpx.Response(
                200,
                json=make_runtime_response(
                    status="error",
                    os="linux",
                    arch="x86_64",
                    error_message="guest kernel panic during boot",
                ),
            )
        )
        rt = client.runtime.get(VALID_UUID)
        assert rt.os == "linux"
        assert rt.arch == "x86_64"
        assert rt.error_message == "guest kernel panic during boot"


class TestMetrics:
    def test_extended_metrics_fields(self, client, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}/metrics").mock(
            return_value=httpx.Response(
                200,
                json={
                    "timestamp": "2026-01-01T00:00:00Z",
                    "cpu_usage": 5.5,
                    "memory_usage": 100.0,
                    "memory_total": 200.0,
                    "disk_read": 1,
                    "disk_write": 2,
                    "network_rx": 3,
                    "network_tx": 4,
                    "load_avg_1m": 0.1,
                    "load_avg_5m": 0.2,
                    "load_avg_15m": 0.3,
                    "uptime_seconds": 60.0,
                    "process_count": 12,
                    "iowait_percent": 0.5,
                },
            )
        )
        metrics = client.runtime.get_metrics(VALID_UUID)
        assert metrics.load_avg_1m == 0.1
        assert metrics.load_avg_5m == 0.2
        assert metrics.load_avg_15m == 0.3
        assert metrics.uptime_seconds == 60.0
        assert metrics.process_count == 12
        assert metrics.iowait_percent == 0.5

    def test_live_metrics(self, client, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}/metrics/live").mock(
            return_value=httpx.Response(
                200,
                json={
                    "cpu_usage_percent": 12.5,
                    "memory_total_bytes": 1073741824,
                    "memory_used_bytes": 134217728,
                    "memory_buffers_bytes": 1024,
                    "memory_cached_bytes": 2048,
                    "disk_total_bytes": 4294967296,
                    "disk_used_bytes": 268435456,
                    "disk_reads_completed": 42,
                    "disk_writes_completed": 43,
                    "disk_read_bytes": 4096,
                    "disk_write_bytes": 8192,
                    "network_rx_bytes": 1000,
                    "network_tx_bytes": 2000,
                    "network_rx_packets": 10,
                    "network_tx_packets": 20,
                    "process_count": 8,
                    "open_fds": 16,
                    "max_fds": 1024,
                    "uptime_seconds": 3600.5,
                    "load_avg_1m": 0.25,
                    "load_avg_5m": 0.5,
                    "load_avg_15m": 0.75,
                    "iowait_percent": 1.5,
                    "kernel_version": "6.1.0",
                },
            )
        )
        live = client.runtime.get_live_metrics(VALID_UUID)
        assert isinstance(live, RuntimeLiveMetrics)
        assert live.cpu_usage_percent == 12.5
        assert live.memory_total_bytes == 1073741824
        assert live.disk_reads_completed == 42
        assert live.network_rx_packets == 10
        assert live.open_fds == 16
        assert live.max_fds == 1024
        assert live.uptime_seconds == 3600.5
        assert live.load_avg_15m == 0.75
        assert live.iowait_percent == 1.5
        assert live.kernel_version == "6.1.0"

    @pytest.mark.asyncio
    async def test_live_metrics_async(self, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}/metrics/live").mock(
            return_value=httpx.Response(200, json={"cpu_usage_percent": 1.0, "kernel_version": "6.1.0"})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            live = await client.runtime.get_live_metrics(VALID_UUID)
        assert live.cpu_usage_percent == 1.0
        assert live.kernel_version == "6.1.0"


class TestQuota:
    def test_quota_parsing(self, client, mock_api):
        mock_api.get(f"{AGENTS_BASE}/quota").mock(
            return_value=httpx.Response(
                200,
                json={
                    "account_id": "acct-1",
                    "tier_id": "tier-0",
                    "tier_name": "tier-0",
                    "tier_display_name": "Tier 0",
                    "is_custom_override": True,
                    "vcpu_limit": 50000,
                    "vcpu_used": 10,
                    "ram_gb_limit": 50000,
                    "ram_mb_used": 2048,
                    "disk_gb_limit": 500000,
                    "disk_mb_used": 196608,
                    "disk_mb_runtimes": 1024,
                    "disk_mb_snapshots": 2048,
                    "disk_mb_templates": 193536,
                    "api_requests_per_min": 10000,
                    "runtime_creation_per_min": 10000,
                    "runtime_lifecycle_per_min": 10000,
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-02T00:00:00Z",
                },
            )
        )
        quota = client.agents.get_quota()
        assert isinstance(quota, Quota)
        assert quota.vcpu_limit == 50000
        assert quota.vcpu_used == 10
        assert quota.ram_mb_used == 2048
        assert quota.disk_mb_templates == 193536
        assert quota.disk_mb_runtimes == 1024
        assert quota.disk_mb_snapshots == 2048
        assert quota.is_custom_override is True
        assert quota.tier_display_name == "Tier 0"
        assert quota.api_requests_per_min == 10000
        assert quota.runtime_creation_per_min == 10000
        assert quota.runtime_lifecycle_per_min == 10000

    @pytest.mark.asyncio
    async def test_quota_async(self, mock_api):
        mock_api.get(f"{AGENTS_BASE}/quota").mock(
            return_value=httpx.Response(200, json={"vcpu_limit": 8, "account_id": "a"})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            quota = await client.agents.get_quota()
        assert quota.vcpu_limit == 8


class TestRetryBuild:
    def test_retry_returns_new_build(self, client, mock_api):
        mock_api.post(f"{AGENTS_BASE}/template/builds/build-1/retry").mock(
            return_value=httpx.Response(
                202,
                json={
                    "build_id": "build-2",
                    "template_id": "tmpl-1",
                    "status": "started",
                    "message": "Template build started.",
                },
            )
        )
        started = client.templates.retry_build("build-1")
        assert started.build_id == "build-2"
        assert started.status == "started"

    @pytest.mark.asyncio
    async def test_retry_async(self, mock_api):
        mock_api.post(f"{AGENTS_BASE}/template/builds/build-1/retry").mock(
            return_value=httpx.Response(
                202, json={"build_id": "build-2", "template_id": "t", "status": "started"}
            )
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            started = await client.templates.retry_build("build-1")
        assert started.build_id == "build-2"


class TestListByType:
    def test_list_by_type(self, client, mock_api):
        mock_api.get(f"{IDENTITY_BASE}/providers/by-type/api_key").mock(
            return_value=httpx.Response(
                200,
                json={
                    "providers": [
                        {"id": "p1", "name": "keys", "provider_type": "api_key", "is_active": True}
                    ],
                    "total": 1,
                },
            )
        )
        result = client.identity.providers.list_by_type("api_key", limit=50)
        assert len(result.providers) == 1
        assert result.providers[0].id == "p1"
        assert result.total == 1

    def test_list_by_type_rejects_empty(self, client, mock_api):
        with pytest.raises(ValueError):
            client.identity.providers.list_by_type("")

    @pytest.mark.asyncio
    async def test_list_by_type_async(self, mock_api):
        mock_api.get(f"{IDENTITY_BASE}/providers/by-type/oidc").mock(
            return_value=httpx.Response(200, json={"providers": [], "total": 0})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.identity.providers.list_by_type("oidc")
        assert result.total == 0


class TestListAPIKeys:
    def test_scope_and_pagination_query(self, client, mock_api):
        mock_api.get(f"{IDENTITY_BASE}/api-keys").mock(
            return_value=httpx.Response(
                200,
                json={
                    "api_keys": [
                        {
                            "id": "k1",
                            "provider_id": "prov-1",
                            "account_id": "acct-1",
                            "accessor": "acc",
                            "display_hint": "gl_sk_...xyz",
                            "name": "ci-key",
                            "description": "",
                            "scopes": [],
                            "metadata": {},
                            "expires_at": "",
                            "max_uses": 0,
                            "use_count": 7,
                            "last_used_at": "",
                            "last_used_ip": "",
                            "is_active": True,
                            "revoked_at": "",
                            "revoked_reason": "",
                            "created_at": "2026-01-01T00:00:00Z",
                            "updated_at": "",
                        }
                    ],
                    "total": 1,
                    "limit": 25,
                    "offset": 0,
                },
            )
        )
        result = client.identity.providers.list_api_keys(
            provider_id="prov-1", include_revoked=True, limit=25
        )
        query = _query(mock_api.calls[0].request)
        assert query["provider_id"] == ["prov-1"]
        assert query["include_revoked"] == ["true"]
        assert query["limit"] == ["25"]
        assert isinstance(result, IdentityAPIKeyList)
        assert len(result.api_keys) == 1
        key = result.api_keys[0]
        assert key.id == "k1"
        assert key.display_hint == "gl_sk_...xyz"
        assert key.use_count == 7
        assert key.is_active is True
        assert result.total == 1
        assert result.limit == 25

    def test_requires_scope(self, client, mock_api):
        with pytest.raises(ValueError):
            client.identity.providers.list_api_keys()

    def test_project_scope(self, client, mock_api):
        mock_api.get(f"{IDENTITY_BASE}/api-keys").mock(
            return_value=httpx.Response(200, json={"api_keys": [], "total": 0, "limit": 20, "offset": 0})
        )
        client.identity.providers.list_api_keys(project_id="proj-9")
        query = _query(mock_api.calls[0].request)
        assert query["project_id"] == ["proj-9"]
        assert "provider_id" not in query

    @pytest.mark.asyncio
    async def test_list_api_keys_async(self, mock_api):
        mock_api.get(f"{IDENTITY_BASE}/api-keys").mock(
            return_value=httpx.Response(200, json={"api_keys": [], "total": 0, "limit": 20, "offset": 0})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.identity.providers.list_api_keys(provider_id="prov-1")
        assert result.total == 0


class TestBillingAndUsage:
    def test_billing_summary(self, client, mock_api):
        mock_api.get(f"{AGENTS_BASE}/billing/summary").mock(
            return_value=httpx.Response(
                200,
                json={
                    "account_id": "acct-1",
                    "month": "2026-01",
                    "period_start": "2026-01-01T00:00:00Z",
                    "period_end": "2026-02-01T00:00:00Z",
                    "total_cpu_hours": 12.5,
                    "total_ram_gb_hours": 25.5,
                    "total_storage_gb_hours": 30.5,
                    "cpu_cost": 1.5,
                    "ram_cost": 2.5,
                    "storage_cost": 3.5,
                    "total_cost": 7.5,
                    "total_runtimes": 42,
                    "active_runtimes": 3,
                    "cloud_breakdown": {"gravix": 7.5},
                    "region_breakdown": {"us-central-1": 7.5},
                    "template_breakdown": {},
                },
            )
        )
        summary = client.agents.get_billing_summary(month="2026-01", project_id="proj-1")
        query = _query(mock_api.calls[0].request)
        assert query["month"] == ["2026-01"]
        assert query["project_id"] == ["proj-1"]
        assert summary.total_cpu_hours == 12.5
        assert summary.total_cost == 7.5
        assert summary.total_runtimes == 42
        assert summary.active_runtimes == 3
        assert summary.cloud_breakdown["gravix"] == 7.5

    def test_billing_history(self, client, mock_api):
        mock_api.get(f"{AGENTS_BASE}/billing/history").mock(
            return_value=httpx.Response(
                200,
                json={
                    "records": [
                        {
                            "billing_id": "b1",
                            "runtime_id": VALID_UUID,
                            "account_id": "acct-1",
                            "session_start": "2026-01-01T00:00:00Z",
                            "duration_seconds": 3600,
                            "vcpu_count": 2,
                            "memory_mb": 2048,
                            "storage_gb": 8.5,
                            "avg_cpu_percent": 12.5,
                            "avg_memory_percent": 30.0,
                            "total_cpu_seconds": 450.0,
                            "total_ram_gb_seconds": 900.0,
                            "storage_gb_months": 0.01,
                            "cpu_cost": 0.5,
                            "ram_cost": 0.25,
                            "storage_cost": 0.05,
                            "total_cost": 0.8,
                            "billing_status": "billed",
                        }
                    ],
                    "page": 2,
                    "page_size": 25,
                    "total": 51,
                    "pages": 3,
                },
            )
        )
        history = client.agents.get_billing_history(page=2, page_size=25, status="billed")
        query = _query(mock_api.calls[0].request)
        assert query["page"] == ["2"]
        assert query["page_size"] == ["25"]
        assert query["status"] == ["billed"]
        assert len(history.records) == 1
        assert history.total == 51
        assert history.pages == 3
        record = history.records[0]
        assert record.billing_id == "b1"
        assert record.duration_seconds == 3600
        assert record.total_cost == 0.8
        assert record.billing_status == "billed"

    def test_usage_chart(self, client, mock_api):
        mock_api.get(f"{AGENTS_BASE}/usage/charts/runtimes").mock(
            return_value=httpx.Response(
                200,
                json={
                    "period_start": "2026-01-01T00:00:00Z",
                    "period_end": "2026-01-02T00:00:00Z",
                    "granularity": "hourly",
                    "data_points": [
                        {"timestamp": "2026-01-01T01:00:00Z", "value": 3, "breakdown": {"total": 3, "started": 2}},
                        {"timestamp": "2026-01-01T02:00:00Z", "value": 5},
                    ],
                    "summary": {"total_runtimes": 8, "total_started": 8, "peak_active": 5},
                },
            )
        )
        chart = client.agents.get_usage_chart("runtimes", granularity="hourly")
        query = _query(mock_api.calls[0].request)
        assert query["granularity"] == ["hourly"]
        assert chart.granularity == "hourly"
        assert len(chart.data_points) == 2
        assert chart.data_points[0].value == 3
        assert chart.data_points[0].breakdown["started"] == 2
        assert chart.summary["total_runtimes"] == 8
        assert chart.summary["peak_active"] == 5

    def test_usage_chart_rejects_empty_kind(self, client, mock_api):
        with pytest.raises(ValueError):
            client.agents.get_usage_chart("")

    @pytest.mark.asyncio
    async def test_billing_summary_async(self, mock_api):
        mock_api.get(f"{AGENTS_BASE}/billing/summary").mock(
            return_value=httpx.Response(200, json={"total_cost": 1.5, "account_id": "a"})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            summary = await client.agents.get_billing_summary()
        assert summary.total_cost == 1.5

    @pytest.mark.asyncio
    async def test_usage_chart_async(self, mock_api):
        mock_api.get(f"{AGENTS_BASE}/usage/charts/costs").mock(
            return_value=httpx.Response(
                200,
                json={
                    "period_start": "2026-01-01T00:00:00Z",
                    "period_end": "2026-01-02T00:00:00Z",
                    "granularity": "daily",
                    "data_points": [{"timestamp": "t", "value": 1.0}],
                    "summary": {"total_cost": 1.0},
                },
            )
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            chart = await client.agents.get_usage_chart("costs")
        assert chart.summary["total_cost"] == 1.0


def test_runtime_record_decodes_wallet_paused():
    """The server emits wallet_paused on runtime records when wallet
    enforcement paused the runtime."""
    from gravixlayer.types.runtime import Runtime
    rt = Runtime.from_api({"runtime_id": "r1", "status": "paused", "wallet_paused": True, "os": "linux", "arch": "x86_64"})
    assert rt.wallet_paused is True
    rt2 = Runtime.from_api({"runtime_id": "r1", "status": "running"})
    assert rt2.wallet_paused is False


def test_live_metrics_decodes_network_egress_drops():
    from gravixlayer.types.runtime import RuntimeLiveMetrics
    import dataclasses
    fields = {f.name for f in dataclasses.fields(RuntimeLiveMetrics)}
    assert "network_egress_drops" in fields
    m = RuntimeLiveMetrics(network_egress_drops=9)
    assert m.network_egress_drops == 9
