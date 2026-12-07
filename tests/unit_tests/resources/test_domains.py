"""
Tests for sync and async custom domains resources.

Covers: verification CRUD, verify completion + records_seen debugging,
route attach/re-point/detach/refresh, exactly-one-target validation,
DNS-instruction parsing, and list shapes.
"""

from __future__ import annotations

import httpx
import pytest

from gravixlayer import AsyncGravixLayer, GravixLayer
from gravixlayer.types.domains import DomainRoute, DomainVerification, VerifyResult
from tests.utils import (
    DOMAINS_BASE,
    TEST_API_KEY,
    TEST_BASE_URL,
    VALID_UUID,
    make_domain_route_response,
    make_domain_verification_response,
)


# ===================================================================
# Sync verification
# ===================================================================


class TestSyncVerification:
    def test_create_returns_dns_instructions(self, client, mock_api):
        mock_api.post(DOMAINS_BASE).mock(
            return_value=httpx.Response(201, json=make_domain_verification_response())
        )
        v = client.domains.create("example.com")
        assert isinstance(v, DomainVerification)
        assert v.domain == "example.com"
        assert v.state == "pending"
        assert v.verification.type == "txt"
        assert v.verification.name == "_gravixlayer-verify.example.com"
        assert len(v.verification.value) == 32

    def test_create_rejects_empty_domain(self, client):
        with pytest.raises(ValueError, match="domain is required"):
            client.domains.create("")
        with pytest.raises(ValueError, match="domain is required"):
            client.domains.create("   ")

    def test_create_strips_whitespace(self, client, mock_api):
        route = mock_api.post(DOMAINS_BASE).mock(
            return_value=httpx.Response(201, json=make_domain_verification_response())
        )
        client.domains.create("  example.com  ")
        import json

        assert json.loads(route.calls[0].request.content) == {"domain": "example.com"}

    def test_list(self, client, mock_api):
        mock_api.get(DOMAINS_BASE).mock(
            return_value=httpx.Response(
                200, json={"domains": [make_domain_verification_response()]}
            )
        )
        rows = client.domains.list()
        assert len(rows) == 1
        assert rows[0].domain == "example.com"

    def test_list_empty(self, client, mock_api):
        mock_api.get(DOMAINS_BASE).mock(return_value=httpx.Response(200, json={"domains": []}))
        assert client.domains.list() == []

    def test_get(self, client, mock_api):
        mock_api.get(f"{DOMAINS_BASE}/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=make_domain_verification_response(state="verified"))
        )
        v = client.domains.get(VALID_UUID)
        assert v.state == "verified"

    def test_verify_completed(self, client, mock_api):
        body = make_domain_verification_response(state="verified")
        body["completed"] = True
        mock_api.post(f"{DOMAINS_BASE}/{VALID_UUID}/verify").mock(
            return_value=httpx.Response(200, json=body)
        )
        result = client.domains.verify(VALID_UUID)
        assert isinstance(result, VerifyResult)
        assert result.completed is True
        assert result.domain.state == "verified"
        assert result.records_seen == []

    def test_verify_incomplete_carries_records_seen(self, client, mock_api):
        body = make_domain_verification_response(state="pending")
        body["completed"] = False
        body["records_seen"] = ["wrong-token", "another-value"]
        mock_api.post(f"{DOMAINS_BASE}/{VALID_UUID}/verify").mock(
            return_value=httpx.Response(200, json=body)
        )
        result = client.domains.verify(VALID_UUID)
        assert result.completed is False
        assert result.records_seen == ["wrong-token", "another-value"]

    def test_verify_incomplete_carries_check_error_false_on_clean_miss(self, client, mock_api):
        body = make_domain_verification_response(state="pending")
        body["completed"] = False
        body["records_seen"] = []
        body["check_error"] = False
        mock_api.post(f"{DOMAINS_BASE}/{VALID_UUID}/verify").mock(
            return_value=httpx.Response(200, json=body)
        )
        result = client.domains.verify(VALID_UUID)
        assert result.completed is False
        assert result.check_error is False

    def test_verify_incomplete_check_error_true_means_retry(self, client, mock_api):
        body = make_domain_verification_response(state="pending")
        body["completed"] = False
        body["records_seen"] = []
        body["check_error"] = True
        mock_api.post(f"{DOMAINS_BASE}/{VALID_UUID}/verify").mock(
            return_value=httpx.Response(200, json=body)
        )
        result = client.domains.verify(VALID_UUID)
        assert result.check_error is True

    def test_verify_completed_has_no_check_error(self, client, mock_api):
        body = make_domain_verification_response(state="verified")
        body["completed"] = True
        mock_api.post(f"{DOMAINS_BASE}/{VALID_UUID}/verify").mock(
            return_value=httpx.Response(200, json=body)
        )
        result = client.domains.verify(VALID_UUID)
        assert result.completed is True
        assert result.check_error is None

    def test_delete(self, client, mock_api):
        mock_api.delete(f"{DOMAINS_BASE}/{VALID_UUID}").mock(return_value=httpx.Response(200, json={}))
        client.domains.delete(VALID_UUID)


# ===================================================================
# Sync routes
# ===================================================================


class TestSyncRoutes:
    def test_attach_web_service(self, client, mock_api):
        route = mock_api.post(f"{DOMAINS_BASE}/routes").mock(
            return_value=httpx.Response(201, json=make_domain_route_response())
        )
        r = client.domains.attach("app.example.com", runtime_id=VALID_UUID, port=8080)
        assert isinstance(r, DomainRoute)
        assert r.hostname == "app.example.com"
        assert r.state == "pending_dns"
        assert r.target.kind == "web_service"
        assert r.target.runtime_id == VALID_UUID
        assert r.target.port == 8080
        assert r.dns.type == "cname"
        assert r.dns.name == "app.example.com"
        assert r.dns.value.endswith("gravixlayer.app")
        import json

        sent = json.loads(route.calls[0].request.content)
        assert sent["runtime_id"] == VALID_UUID
        assert sent["port"] == 8080
        assert "agent_id" not in sent

    def test_attach_agent_endpoint(self, client, mock_api):
        body = make_domain_route_response(
            target={"kind": "agent_endpoint", "runtime_id": None, "port": None, "agent_id": "agent-1"}
        )
        route = mock_api.post(f"{DOMAINS_BASE}/routes").mock(
            return_value=httpx.Response(201, json=body)
        )
        r = client.domains.attach("agent.example.com", agent_id="agent-1")
        assert r.target.kind == "agent_endpoint"
        assert r.target.agent_id == "agent-1"
        import json

        sent = json.loads(route.calls[0].request.content)
        assert sent == {"hostname": "agent.example.com", "agent_id": "agent-1"}

    def test_attach_rejects_both_targets(self, client):
        with pytest.raises(ValueError, match="exactly one target"):
            client.domains.attach("app.example.com", runtime_id=VALID_UUID, port=8080, agent_id="a")
        with pytest.raises(ValueError, match="exactly one target"):
            client.domains.attach("app.example.com")

    def test_attach_rejects_partial_web_target(self, client):
        with pytest.raises(ValueError, match="port is required"):
            client.domains.attach("app.example.com", runtime_id=VALID_UUID)
        with pytest.raises(ValueError, match="runtime_id is required"):
            client.domains.attach("app.example.com", port=8080)

    def test_attach_rejects_port_out_of_range(self, client):
        # Validation is client-side in every SDK: a bad port never reaches the wire.
        for bad in (0, 65536, -1):
            with pytest.raises(ValueError, match="between 1 and 65535"):
                client.domains.attach("app.example.com", runtime_id=VALID_UUID, port=bad)
            with pytest.raises(ValueError, match="between 1 and 65535"):
                client.domains.repoint(VALID_UUID, runtime_id=VALID_UUID, port=bad)

    def test_attach_rejects_empty_hostname(self, client):
        with pytest.raises(ValueError, match="hostname is required"):
            client.domains.attach("", runtime_id=VALID_UUID, port=8080)

    def test_attach_passes_project_id(self, client, mock_api):
        route = mock_api.post(f"{DOMAINS_BASE}/routes").mock(
            return_value=httpx.Response(201, json=make_domain_route_response())
        )
        client.domains.attach(
            "app.example.com", runtime_id=VALID_UUID, port=8080, project_id=VALID_UUID
        )
        import json

        assert json.loads(route.calls[0].request.content)["project_id"] == VALID_UUID

    def test_list_routes(self, client, mock_api):
        mock_api.get(f"{DOMAINS_BASE}/routes").mock(
            return_value=httpx.Response(200, json={"routes": [make_domain_route_response()]})
        )
        rows = client.domains.list_routes()
        assert len(rows) == 1
        assert rows[0].hostname == "app.example.com"

    def test_get_route_with_last_error(self, client, mock_api):
        body = make_domain_route_response(state="error", last_error="provider rejected hostname")
        mock_api.get(f"{DOMAINS_BASE}/routes/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=body)
        )
        r = client.domains.get_route(VALID_UUID)
        assert r.state == "error"
        assert r.last_error == "provider rejected hostname"

    def test_unbound_route_has_no_target_fields(self, client, mock_api):
        body = make_domain_route_response(
            state="unbound",
            target={"kind": "web_service", "runtime_id": None, "port": None, "agent_id": None},
        )
        mock_api.get(f"{DOMAINS_BASE}/routes/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=body)
        )
        r = client.domains.get_route(VALID_UUID)
        assert r.state == "unbound"
        assert r.target.runtime_id is None
        assert r.target.port is None

    def test_repoint(self, client, mock_api):
        route = mock_api.patch(f"{DOMAINS_BASE}/routes/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=make_domain_route_response(state="attaching"))
        )
        r = client.domains.repoint(VALID_UUID, runtime_id=VALID_UUID, port=9090)
        assert r.state == "attaching"
        import json

        sent = json.loads(route.calls[0].request.content)
        assert sent == {"runtime_id": VALID_UUID, "port": 9090}

    def test_repoint_validates_target(self, client):
        with pytest.raises(ValueError, match="exactly one target"):
            client.domains.repoint(VALID_UUID)

    def test_detach(self, client, mock_api):
        mock_api.delete(f"{DOMAINS_BASE}/routes/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json={})
        )
        client.domains.detach(VALID_UUID)

    def test_refresh(self, client, mock_api):
        mock_api.post(f"{DOMAINS_BASE}/routes/{VALID_UUID}/refresh").mock(
            return_value=httpx.Response(200, json=make_domain_route_response(state="active"))
        )
        r = client.domains.refresh(VALID_UUID)
        assert r.state == "active"


# ===================================================================
# Async parity
# ===================================================================


class TestAsyncDomains:
    @pytest.mark.asyncio
    async def test_create_and_verify(self, mock_api):
        mock_api.post(DOMAINS_BASE).mock(
            return_value=httpx.Response(201, json=make_domain_verification_response())
        )
        body = make_domain_verification_response(state="verified")
        body["completed"] = True
        mock_api.post(f"{DOMAINS_BASE}/{VALID_UUID}/verify").mock(
            return_value=httpx.Response(200, json=body)
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            v = await client.domains.create("example.com")
            assert v.domain == "example.com"
            result = await client.domains.verify(v.id)
            assert result.completed is True

    @pytest.mark.asyncio
    async def test_attach_list_refresh_detach(self, mock_api):
        mock_api.post(f"{DOMAINS_BASE}/routes").mock(
            return_value=httpx.Response(201, json=make_domain_route_response())
        )
        mock_api.get(f"{DOMAINS_BASE}/routes").mock(
            return_value=httpx.Response(200, json={"routes": [make_domain_route_response()]})
        )
        mock_api.post(f"{DOMAINS_BASE}/routes/{VALID_UUID}/refresh").mock(
            return_value=httpx.Response(200, json=make_domain_route_response(state="active"))
        )
        mock_api.delete(f"{DOMAINS_BASE}/routes/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json={})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            r = await client.domains.attach("app.example.com", runtime_id=VALID_UUID, port=8080)
            assert r.state == "pending_dns"
            rows = await client.domains.list_routes()
            assert len(rows) == 1
            assert (await client.domains.refresh(VALID_UUID)).state == "active"
            await client.domains.detach(VALID_UUID)

    @pytest.mark.asyncio
    async def test_repoint_and_get(self, mock_api):
        mock_api.patch(f"{DOMAINS_BASE}/routes/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=make_domain_route_response())
        )
        mock_api.get(f"{DOMAINS_BASE}/routes/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=make_domain_route_response())
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            await client.domains.repoint(VALID_UUID, agent_id="agent-1")
            assert (await client.domains.get_route(VALID_UUID)).hostname == "app.example.com"

    @pytest.mark.asyncio
    async def test_validation_raises_before_any_request(self, mock_api):
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            with pytest.raises(ValueError, match="exactly one target"):
                await client.domains.attach("app.example.com")
        assert not mock_api.calls, "validation must fire before any HTTP call"

    @pytest.mark.asyncio
    async def test_async_port_range_is_validated_before_the_wire(self, mock_api):
        # The async surface shares the sync validator — the duplication that
        # once let this check exist only in sync is gone.
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            for bad in (0, 65536, -1):
                with pytest.raises(ValueError, match="between 1 and 65535"):
                    await client.domains.attach("app.example.com", runtime_id=VALID_UUID, port=bad)
                with pytest.raises(ValueError, match="between 1 and 65535"):
                    await client.domains.repoint(VALID_UUID, runtime_id=VALID_UUID, port=bad)
        assert not mock_api.calls

    @pytest.mark.asyncio
    async def test_async_rejects_empty_ids_before_the_wire(self, mock_api):
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            with pytest.raises(ValueError, match="verification_id is required"):
                await client.domains.get("")
            with pytest.raises(ValueError, match="verification_id is required"):
                await client.domains.verify("  ")
            with pytest.raises(ValueError, match="verification_id is required"):
                await client.domains.delete("")
            with pytest.raises(ValueError, match="route_id is required"):
                await client.domains.get_route("")
            with pytest.raises(ValueError, match="route_id is required"):
                await client.domains.detach("")
            with pytest.raises(ValueError, match="route_id is required"):
                await client.domains.refresh("  ")
            with pytest.raises(ValueError, match="route_id is required"):
                await client.domains.repoint("", agent_id="a")
        assert not mock_api.calls


class TestSyncIdValidation:
    def test_rejects_empty_ids_before_the_wire(self, client, mock_api):
        with pytest.raises(ValueError, match="verification_id is required"):
            client.domains.get("")
        with pytest.raises(ValueError, match="verification_id is required"):
            client.domains.verify("  ")
        with pytest.raises(ValueError, match="verification_id is required"):
            client.domains.delete("")
        with pytest.raises(ValueError, match="route_id is required"):
            client.domains.get_route("")
        with pytest.raises(ValueError, match="route_id is required"):
            client.domains.detach("")
        with pytest.raises(ValueError, match="route_id is required"):
            client.domains.refresh("  ")
        with pytest.raises(ValueError, match="route_id is required"):
            client.domains.repoint("", agent_id="a")
        assert not mock_api.calls
