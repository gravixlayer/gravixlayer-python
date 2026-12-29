"""
Tests for sync and async runtime resources.

Covers: create, list, get, kill, connect, set_timeout, get_metrics,
``client.runtime.service.*``, ``client.runtime.file.*``, git (``client.runtime.git.*``), command/code execution,
SSH, pause/resume, code contexts.
"""

import asyncio
import io
import json
import threading
from urllib.parse import parse_qs, urlparse

import pytest
import httpx
import respx

from tests.utils import (
    TEST_API_KEY,
    TEST_BASE_URL,
    AGENTS_BASE,
    VALID_UUID,
    make_runtime_response,
    make_list_response,
    make_metrics_response,
    make_code_run_response,
    make_cmd_run_response,
)

from gravixlayer import GravixLayer, AsyncGravixLayer
from gravixlayer.resources.runtime_files import _file_read_response, _write_result_from_upload
from gravixlayer.resources.runtime_command import (
    AsyncCommandHandle,
    CommandHandle,
    _parse_list,
    afold_command_sse,
    command_request_timeout,
    fold_command_sse,
    stream_timeout,
)
from gravixlayer.types.exceptions import (
    GravixLayerBadRequestError,
    GravixLayerConnectionError,
    GravixLayerError,
)
from gravixlayer.types.runtime import (
    AsyncClientBoundError,
    Runtime,
    RuntimeList,
    RuntimeMetrics,
    RuntimeTimeoutResponse,
    RuntimeKillResponse,
    SSHInfo,
    SSHStatus,
    FileReadResponse,
    FileWriteResponse,
    FileInfo,
    DirectoryCreateResponse,
    CommandRunResponse,
    CodeRunResponse,
    CodeContext,
    CodeContextDeleteResponse,
    WriteEntry,
    WriteResult,
    WriteFilesResponse,
    GitOperationResult,
)


SB = f"{AGENTS_BASE}/runtime"

_GIT_OK = {"success": True, "exit_code": 0, "stdout": "ok\n", "stderr": "", "error": ""}


def _uploaded_path(request: httpx.Request) -> str:
    """The destination the client asked for, read back off the query string."""
    return parse_qs(urlparse(str(request.url)).query)["path"][0]


def _echo_upload(request: httpx.Request) -> httpx.Response:
    """Answer an upload the way the API does: with the path it wrote."""
    path = _uploaded_path(request)
    return httpx.Response(
        200, json=[{"path": path, "name": path.rsplit("/", 1)[-1], "type": "file"}]
    )


# ===================================================================
# Sync Runtime Resource — Lifecycle
# ===================================================================


class TestSyncRuntimeLifecycle:
    def test_create(self, client, mock_api):
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        rt = client.runtime.create(template="base-small")
        assert isinstance(rt, Runtime)
        assert rt.runtime_id == VALID_UUID
        assert rt.status == "running"
        assert rt._client is client

    def test_create_normalizes_go_runtime_response_keys(self, client, mock_api):
        """API JSON may use id / compute_* / tags; SDK maps to runtime model fields."""
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": VALID_UUID,
                    "status": "running",
                    "template_id": "tmpl-001",
                    "compute_provider": "gravix",
                    "compute_region": "us-central-1",
                    "tags": {"team": "preview"},
                },
            )
        )
        rt = client.runtime.create(template="base-small")
        assert rt.runtime_id == VALID_UUID
        assert rt.cloud == "gravix"
        assert rt.region == "us-central-1"
        assert rt.metadata == {"team": "preview"}

    def test_create_with_all_params(self, client, mock_api):
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        rt = client.runtime.create(
            cloud="gravix",
            region="us-west-2",
            template="node-v1",
            timeout=600,
            env_vars={"NODE_ENV": "production"},
            metadata={"team": "ml"},
            internet_access=True,
            providers=["provider-uuid-1"],
            network_policy_ids=["policy-uuid-1", "policy-uuid-2"],
        )
        assert isinstance(rt, Runtime)

        # Verify the request payload
        request = mock_api.calls[-1].request
        import json
        body = json.loads(request.content)
        assert body["cloud"] == "gravix"
        assert body["region"] == "us-west-2"
        assert body["template"] == "node-v1"
        assert body["timeout"] == 600
        assert body["env_vars"] == {"NODE_ENV": "production"}
        assert body["internet_access"] is True
        assert body["providers"] == ["provider-uuid-1"]
        assert body["network_policy_ids"] == ["policy-uuid-1", "policy-uuid-2"]

    def test_create_without_placement_omits_both_keys(self, client, mock_api):
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        client.runtime.create(template="base-small")
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        # The client chose neither cloud nor region, so the body carries
        # neither — placement resolves server-side to the platform default.
        assert "region" not in body
        assert "cloud" not in body

    def test_client_region_flows_into_the_body(self, client, mock_api):
        client.region = "eu-west-1"
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        client.runtime.create(template="base-small")
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["region"] == "eu-west-1"

    def test_client_cloud_flows_into_the_body(self, client, mock_api):
        # Cloud follows the identical contract: carried when chosen.
        client.cloud = "aws"
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        client.runtime.create(template="base-small")
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["cloud"] == "aws"
        assert "region" not in body

    def test_call_cloud_overrides_the_client_default(self, client, mock_api):
        client.cloud = "aws"
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        client.runtime.create(template="base-small", cloud="gcp")
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["cloud"] == "gcp"

    def test_create_agent_id_is_rejected_client_side(self, client, mock_api):
        # agent_id was removed from the create contract — the SDK fails
        # fast instead of shipping a field the API 400s on.
        import pytest

        with pytest.raises(ValueError, match="agent_id was removed"):
            client.runtime.create(agent_id="agent-001")
        assert len(mock_api.calls) == 0

    def test_create_timeout_seconds_is_the_same_lifetime(self, client, mock_api):
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        client.runtime.create(template="base-small", timeout_seconds=45)
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["timeout"] == 45

        client.runtime.create(template="base-small", timeout=45, timeout_seconds=45)
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["timeout"] == 45

        with pytest.raises(ValueError, match="timeout and timeout_seconds"):
            client.runtime.create(template="base-small", timeout=10, timeout_seconds=45)

    def test_list(self, client, mock_api):
        mock_api.get(url__regex=rf"{SB}\?").mock(
            return_value=httpx.Response(200, json=make_list_response(3))
        )
        result = client.runtime.list(limit=10)
        assert isinstance(result, RuntimeList)
        assert result.total == 3
        assert len(result.runtimes) == 3

    def test_get(self, client, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        rt = client.runtime.get(VALID_UUID)
        assert rt.runtime_id == VALID_UUID

    def test_get_invalid_id_raises(self, client, mock_api):
        with pytest.raises(ValueError, match="Invalid runtime_id"):
            client.runtime.get("not-a-uuid")

    def test_kill(self, client, mock_api):
        mock_api.delete(f"{SB}/{VALID_UUID}").mock(
            return_value=httpx.Response(
                200,
                json={"message": "Terminated", "runtime_id": VALID_UUID, "status": "killed"},
            )
        )
        result = client.runtime.kill(VALID_UUID)
        assert isinstance(result, RuntimeKillResponse)
        assert result.message == "Terminated"
        assert result.runtime_id == VALID_UUID

    def test_connect(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/connect").mock(
            return_value=httpx.Response(200, json={"runtime_id": VALID_UUID, "status": "connected"})
        )
        result = client.runtime.connect(VALID_UUID)
        assert result["status"] == "connected"


# ===================================================================
# Sync Runtime Resource — Configuration
# ===================================================================


class TestSyncRuntimeConfig:
    def test_set_timeout(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/timeout").mock(
            return_value=httpx.Response(200, json={"message": "Updated", "timeout": 300})
        )
        result = client.runtime.set_timeout(VALID_UUID, 300)
        assert isinstance(result, RuntimeTimeoutResponse)
        assert result.timeout == 300

    def test_get_metrics(self, client, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}/metrics").mock(
            return_value=httpx.Response(200, json=make_metrics_response())
        )
        metrics = client.runtime.get_metrics(VALID_UUID)
        assert isinstance(metrics, RuntimeMetrics)
        assert metrics.cpu_usage == 45.2
        assert metrics.memory_total == 512.0

    def test_service_web_url_and_handle(self, client, mock_api):
        payload = {
            "runtime_id": VALID_UUID,
            "port": 3000,
            "url": "https://3000-abc.service.gravixlayer.ai",
            "web_url": "https://3000-abc.service.gravixlayer.ai",
            "browser_url": "https://3000-abc.service.gravixlayer.ai/_ws/auth?token=t",
            "service_url": "https://3000-abc.service.gravixlayer.ai/",
            "token": "t",
            "is_public": False,
            "expires_at": "2026-07-18T12:00:00Z",
            "subdomain": "3000-abc",
        }
        mock_api.post(f"{SB}/{VALID_UUID}/services").mock(
            return_value=httpx.Response(200, json=payload)
        )
        info = client.runtime.service.web_url(VALID_UUID, 3000)
        assert info.port == 3000
        assert info.token == "t"
        handle = client.runtime.service(VALID_UUID, 3000)
        assert handle.web_url.endswith("service.gravixlayer.ai")
        handle.close()


# ===================================================================
# Sync Runtime Resource — Git (nested client.runtime.git.*)
# ===================================================================


class TestSyncRuntimeGit:
    def test_span_helpers_omit_credentials(self):
        from gravixlayer.resources.runtime_git import (
            _git_span_attributes,
            _git_span_inputs,
        )

        data = {
            "url": "https://github.com/foo/bar.git",
            "path": "/workspace/bar",
            "auth_token": "secret",
            "username": "user",
            "password": "pass",
        }
        inputs = _git_span_inputs(data)
        assert "auth_token" not in inputs
        assert "username" not in inputs
        assert "password" not in inputs
        assert inputs["auth"] is True
        assert inputs["url"] == data["url"]
        attrs = _git_span_attributes(data)
        assert attrs["git.repository_url"] == data["url"]
        assert attrs["file.path"] == data["path"]

    def test_git_clone(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/clone").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        r = client.runtime.git.clone(
            VALID_UUID,
            "https://github.com/foo/bar.git",
            "/workspace/bar",
            branch="main",
            depth=1,
            auth_token="tok",
        )
        assert isinstance(r, GitOperationResult)
        assert r.success is True
        req = mock_api.calls[-1].request
        import json
        body = json.loads(req.content)
        assert body["url"].endswith("bar.git")
        assert body["path"] == "/workspace/bar"
        assert body["branch"] == "main"
        assert body["depth"] == 1
        assert body["auth_token"] == "tok"
        assert "timeout_seconds" not in body

    def test_git_clone_timeout_seconds(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/clone").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        client.runtime.git.clone(
            VALID_UUID,
            "https://github.com/foo/bar.git",
            "/workspace/bar",
            timeout_seconds=45,
        )
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["timeout_seconds"] == 45

    def test_git_remote_ops_send_timeout_seconds(self, client, mock_api):
        for op, kwargs in (
            ("pull", {"remote": "origin"}),
            ("push", {"refspec": "HEAD:main"}),
            ("fetch", {}),
        ):
            mock_api.post(f"{SB}/{VALID_UUID}/git/{op}").mock(
                return_value=httpx.Response(200, json=_GIT_OK)
            )
            getattr(client.runtime.git, op)(
                VALID_UUID, "/workspace/repo", timeout_seconds=20, **kwargs
            )
            import json
            body = json.loads(mock_api.calls[-1].request.content)
            assert body["timeout_seconds"] == 20, op

    def test_git_status_and_pull(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/status").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        mock_api.post(f"{SB}/{VALID_UUID}/git/pull").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        st = client.runtime.git.status(VALID_UUID, "/workspace/repo")
        assert st.exit_code == 0
        pl = client.runtime.git.pull(VALID_UUID, "/workspace/repo", remote="origin", branch="main")
        assert pl.success
        req = mock_api.calls[-1].request
        import json
        body = json.loads(req.content)
        assert body["repository_path"] == "/workspace/repo"
        assert body["remote"] == "origin"
        assert body["branch"] == "main"

    def test_git_branch_list(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/branches").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        r = client.runtime.git.branch_list(VALID_UUID, "/workspace/repo")
        assert r.success
        import json

        body = json.loads(mock_api.calls[-1].request.content)
        assert body["repository_path"] == "/workspace/repo"
        assert "scope" not in body

        r2 = client.runtime.git.branch_list(VALID_UUID, "/workspace/repo", scope="remote")
        assert r2.success
        body2 = json.loads(mock_api.calls[-1].request.content)
        assert body2["scope"] == "remote"

    def test_git_property_cached(self, client, mock_api):
        g1 = client.runtime.git
        g2 = client.runtime.git
        assert g1 is g2

    def test_git_create_branch(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/branch/create").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        r = client.runtime.git.create_branch(
            VALID_UUID, "/workspace/r", "feature-x", start_point="main"
        )
        assert r.success
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["repository_path"] == "/workspace/r"
        assert body["branch_name"] == "feature-x"
        assert body["start_point"] == "main"

    def test_git_delete_branch(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/branch/delete").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        r = client.runtime.git.delete_branch(VALID_UUID, "/workspace/r", "old", force=True)
        assert r.success
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["branch_name"] == "old"
        assert body["force"] is True


# ===================================================================
# Sync Runtime Resource — File Operations
# ===================================================================


class TestSyncRuntimeFiles:
    def test_read_file(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/read").mock(
            return_value=httpx.Response(200, json={"content": "hello world", "path": "/tmp/f.txt"})
        )
        result = client.runtime.file.read(VALID_UUID, "/tmp/f.txt")
        assert result.content == "hello world"
        assert result.size == 11

    def test_watch_error_is_sdk_error(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/watch").mock(
            return_value=httpx.Response(
                200,
                text='data: {"type": "error", "message": "boom"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        )
        with pytest.raises(GravixLayerError, match="boom") as raised:
            list(client.runtime.file.watch(VALID_UUID, "/workspace"))
        assert type(raised.value) is GravixLayerError

    def test_read_file_utf8_size_without_server_size(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/read").mock(
            return_value=httpx.Response(200, json={"content": "é", "path": "/tmp/e.txt"})
        )
        result = client.runtime.file.read(VALID_UUID, "/tmp/e.txt")
        assert result.size == 2

    def test_file_read_response_ignores_unknown_fields(self):
        parsed = _file_read_response(
            {"content": "hi", "path": "/tmp/a", "encoding": "utf-8"},
            "/tmp/fallback",
        )
        assert parsed.content == "hi"
        assert parsed.path == "/tmp/a"
        assert parsed.size == 2
        assert not hasattr(parsed, "encoding")

    def test_write_file(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/write").mock(
            return_value=httpx.Response(200, json={"message": "Written", "path": "/tmp/f.txt"})
        )
        result = client.runtime.file.write(VALID_UUID, "/tmp/f.txt", "content")
        assert result.message == "Written"

    def test_write_file_append_flag(self, client, mock_api):
        route = mock_api.post(f"{SB}/{VALID_UUID}/files/write").mock(
            return_value=httpx.Response(200, json={"message": "Written", "path": "/tmp/f.txt"})
        )
        client.runtime.file.write(VALID_UUID, "/tmp/f.txt", "more", append=True)
        assert json.loads(route.calls.last.request.content) == {
            "path": "/tmp/f.txt",
            "content": "more",
            "append": True,
        }

    def test_write_file_large_routes_to_upload(self, client, mock_api):
        write_route = mock_api.post(f"{SB}/{VALID_UUID}/files/write").mock(
            return_value=httpx.Response(200, json={})
        )
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(
                200, json={"files": [{"path": "/tmp/big.bin", "name": "big.bin", "type": "file"}]}
            )
        )
        result = client.runtime.file.write(VALID_UUID, "/tmp/big.bin", "x" * (1024 * 1024))
        assert not write_route.called
        assert result.path == "/tmp/big.bin"
        assert result.bytes_written == 1024 * 1024

    def test_write_file_large_append_carries_flag(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(
                200, json={"files": [{"path": "/tmp/big.bin", "name": "big.bin", "type": "file"}]}
            )
        )
        client.runtime.file.write(VALID_UUID, "/tmp/big.bin", "x" * (1024 * 1024), append=True)
        assert mock_api.calls.last.request.url.params.get("append") == "true"

    def test_write_file_escape_heavy_routes_to_upload(self, client, mock_api):
        write_route = mock_api.post(f"{SB}/{VALID_UUID}/files/write").mock(
            return_value=httpx.Response(200, json={})
        )
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json={"files": [{"path": "/tmp/log.txt"}]})
        )
        # 800 KiB of newlines JSON-encode to ~1.6 MB.
        client.runtime.file.write(VALID_UUID, "/tmp/log.txt", "\n" * (800 * 1024))
        assert not write_route.called

    def test_read_file_range(self, client, mock_api):
        route = mock_api.post(f"{SB}/{VALID_UUID}/files/read").mock(
            return_value=httpx.Response(
                200, json={"content": "ell", "path": "/tmp/f.txt", "size": 11}
            )
        )
        result = client.runtime.file.read(VALID_UUID, "/tmp/f.txt", offset=1, length=3)
        assert json.loads(route.calls.last.request.content) == {
            "path": "/tmp/f.txt",
            "offset": 1,
            "length": 3,
        }
        assert result.size == 11

    def test_upload_append_query(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json={"files": [{"path": "/tmp/f.bin"}]})
        )
        client.runtime.file.upload(VALID_UUID, "/tmp/f.bin", b"data", append=True)
        assert mock_api.calls.last.request.url.params.get("append") == "true"

    def test_upload_append_over_part_cap_stays_serial_appended(self, client, mock_api):
        # Appending has no stable position to write at, so a large append
        # keeps the exact serial chained shape it has always had.
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json={"files": [{"path": "/tmp/big.bin"}]})
        )
        chunk = 64 * 1024 * 1024
        result = client.runtime.file.upload(VALID_UUID, "/tmp/big.bin", b"x" * (chunk + 8), append=True)
        assert len(route.calls) == 2
        first, second = route.calls
        assert first.request.url.params.get("append") == "true"
        assert second.request.url.params.get("append") == "true"
        assert first.request.url.params.get("offset") is None
        assert second.request.url.params.get("offset") is None
        assert len(first.request.content) == chunk
        assert len(second.request.content) == 8
        assert result.size == chunk + 8

    def test_upload_large_parallel_writes_disjoint_positioned_ranges(self, client, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json={"files": [{"path": "/tmp/big.bin"}]})
        )
        size = 64 * 1024 * 1024 + 8
        payload = bytes((i * 7 + 13) % 251 for i in range(size))
        result = client.runtime.file.upload(VALID_UUID, "/tmp/big.bin", payload)
        range_bytes = min(64 * 1024 * 1024, -(-size // 4))
        ranges = -(-size // range_bytes)
        assert len(route.calls) == ranges
        # The first range carries no offset and no append — the plain
        # truncate-and-create write; every later range carries exactly its
        # absolute position and never an append flag.
        ordered = sorted(route.calls, key=lambda c: int(c.request.url.params.get("offset") or 0))
        assert ordered[0].request.url.params.get("offset") is None
        assert ordered[0].request.url.params.get("append") is None
        reassembled = bytearray()
        for index, call in enumerate(ordered):
            if index > 0:
                assert int(call.request.url.params["offset"]) == index * range_bytes
                assert call.request.url.params.get("append") is None
            reassembled += call.request.content
        # Disjoint ranges concatenated in offset order are the exact payload
        # — the composition invariant parallel upload relies on.
        assert bytes(reassembled) == payload
        assert result.size == size

    def test_upload_below_parallel_threshold_stays_serial(self, client, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json={"files": [{"path": "/tmp/s.bin"}]})
        )
        client.runtime.file.upload(VALID_UUID, "/tmp/s.bin", b"x" * (16 * 1024 * 1024 - 1))
        assert len(route.calls) == 1
        assert route.calls[0].request.url.params.get("offset") is None

    def test_upload_exactly_part_cap_parallelizes_into_quarter_ranges(self, client, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json={"files": [{"path": "/tmp/c.bin"}]})
        )
        client.runtime.file.upload(VALID_UUID, "/tmp/c.bin", b"x" * (64 * 1024 * 1024))
        # 64 MiB splits into quarter ranges of 16 MiB — full writer count.
        assert len(route.calls) == 4

    def test_upload_exactly_part_cap_parallelizes_into_quarter_ranges(self, client, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json={"files": [{"path": "/tmp/e.bin"}]})
        )
        client.runtime.file.upload(VALID_UUID, "/tmp/e.bin", b"x" * (64 * 1024 * 1024))
        # 64 MiB splits into quarter ranges of 16 MiB — full writer count.
        assert len(route.calls) == 4

    def test_upload_split_honors_caller_append_on_first_part(self, client, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json={"files": [{"path": "/tmp/big.bin"}]})
        )
        client.runtime.file.upload(
            VALID_UUID, "/tmp/big.bin", b"x" * (64 * 1024 * 1024 + 1), append=True
        )
        assert [c.request.url.params.get("append") for c in route.calls] == ["true", "true"]

    def test_upload_file_splits_into_appended_requests(self, client, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload").mock(
            return_value=httpx.Response(
                200, json={"message": "ok", "path": "/tmp/big.bin", "size": 1}
            )
        )
        client.runtime.file.upload_file(
            VALID_UUID, file=io.BytesIO(b"x" * (64 * 1024 * 1024 + 1)), path="/tmp/big.bin"
        )
        assert len(route.calls) == 2
        first, second = route.calls
        assert first.request.url.params.get("append") is None
        assert second.request.url.params.get("append") == "true"

    def test_upload_file_empty_still_posts_once(self, client, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload").mock(
            return_value=httpx.Response(200, json={"message": "ok", "path": "/tmp/e.bin"})
        )
        client.runtime.file.upload_file(VALID_UUID, file=io.BytesIO(b""), path="/tmp/e.bin")
        assert len(route.calls) == 1

    def test_download_file_range(self, client, mock_api):
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/download").mock(
            return_value=httpx.Response(200, content=b"e")
        )
        result = client.runtime.file.download_file(VALID_UUID, "/tmp/f.bin", offset=10, length=1)
        assert mock_api.calls.last.request.url.params.get("offset") == "10"
        assert mock_api.calls.last.request.url.params.get("length") == "1"
        assert result == b"e"

    def test_list_files(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/list").mock(
            return_value=httpx.Response(200, json={
                "files": [
                    {"name": "main.py", "size": 256, "is_dir": False, "mod_time": "2025-01-01"},
                    {"name": "src", "size": 0, "is_dir": True, "modified_at": "2025-01-01"},
                ]
            })
        )
        result = client.runtime.file.list(VALID_UUID, "/workspace")
        assert len(result.files) == 2
        assert result.files[0].name == "main.py"
        assert result.files[1].is_dir is True

    def test_delete_file(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/delete").mock(
            return_value=httpx.Response(200, json={"message": "Deleted", "path": "/tmp/f.txt"})
        )
        result = client.runtime.file.delete(VALID_UUID, "/tmp/f.txt")
        assert result.message == "Deleted"
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["recursive"] is False

    def test_delete_file_recursive_forwards_flag(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/delete").mock(
            return_value=httpx.Response(200, json={"message": "Deleted", "path": "/tmp/dir"})
        )
        client.runtime.file.delete(VALID_UUID, "/tmp/dir", recursive=True)
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["path"] == "/tmp/dir"
        assert body["recursive"] is True

    def test_make_directory(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/create-directory").mock(
            return_value=httpx.Response(
                200,
                json={
                    "success": True,
                    "message": "Created",
                    "path": "/tmp/newdir",
                },
            )
        )
        result = client.runtime.file.create_directory(VALID_UUID, "/tmp/newdir")
        assert result.message == "Created"

    def test_upload_file(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/upload").mock(
            return_value=httpx.Response(200, json={"message": "Uploaded", "path": "/tmp/upload.bin"})
        )
        f = io.BytesIO(b"binary data")
        result = client.runtime.file.upload_file(VALID_UUID, file=f, path="/tmp/upload.bin")
        assert result.message == "Uploaded"

    def test_download_file(self, client, mock_api):
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/download").mock(
            return_value=httpx.Response(200, content=b"file bytes")
        )
        result = client.runtime.file.download_file(VALID_UUID, "/tmp/f.bin")
        assert result == b"file bytes"

    def test_download_file_pages_past_response_cap(self, client, mock_api):
        chunk = 64 * 1024 * 1024
        data = b"\x01" * (chunk + 8)

        def serve(request):
            params = request.url.params
            off = int(params.get("offset", "0"))
            length = params.get("length")
            end = len(data) if length is None else min(len(data), off + int(length))
            return httpx.Response(200, content=data[off:end])

        route = mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/download").mock(side_effect=serve)
        result = client.runtime.file.download_file(VALID_UUID, "/tmp/big.bin")

        assert len(route.calls) == 2
        assert route.calls[0].request.url.params.get("length") == str(chunk)
        assert route.calls[1].request.url.params.get("offset") == str(chunk)
        assert result == data

    def test_download_file_offset_pages_to_eof(self, client, mock_api):
        data = bytes(range(16))

        def serve(request):
            params = request.url.params
            off = int(params.get("offset", "0"))
            length = params.get("length")
            end = len(data) if length is None else min(len(data), off + int(length))
            return httpx.Response(200, content=data[off:end])

        route = mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/download").mock(side_effect=serve)
        result = client.runtime.file.download_file(VALID_UUID, "/tmp/f.bin", offset=5)

        assert len(route.calls) == 1
        assert route.calls[0].request.url.params.get("offset") == "5"
        assert result == data[5:]

    def test_download_file_parallel_exact_ranges(self, client, mock_api):
        chunk = 64 * 1024 * 1024
        data = bytes((i % 251 for i in range(4096))) * ((chunk * 2 + 100) // 4096 + 1)
        data = data[: chunk * 2 + 100]

        def serve(request):
            params = request.url.params
            off = int(params.get("offset", "0"))
            length = params.get("length")
            end = len(data) if length is None else min(len(data), off + int(length))
            return httpx.Response(200, content=data[off:end])

        route = mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/download").mock(side_effect=serve)
        mock_api.post(f"{SB}/{VALID_UUID}/files/info").mock(
            return_value=httpx.Response(
                200,
                json={
                    "exists": True,
                    "info": {
                        "name": "big.bin",
                        "size": len(data),
                        "is_dir": False,
                        "modified_at": "2026-01-01T00:00:00Z",
                    },
                },
            )
        )
        result = client.runtime.file.download_file(VALID_UUID, "/tmp/big.bin")

        # probe + exactly two exact ranges — no speculative empty tail read
        assert len(route.calls) == 3
        offsets = sorted(int(c.request.url.params.get("offset", "0")) for c in route.calls)
        assert offsets == [0, chunk, chunk * 2]
        lengths = sorted(int(c.request.url.params.get("length", "0")) for c in route.calls)
        assert lengths == [100, chunk, chunk]
        assert result == data

    def test_download_file_inconsistent_stat_falls_back_to_serial(self, client, mock_api):
        # Virtual filesystems report size 0 for files that yield content:
        # a stat contradicting the probe cannot be trusted.
        chunk = 64 * 1024 * 1024
        data = b"z" * (chunk + 8)

        def serve(request):
            params = request.url.params
            off = int(params.get("offset", "0"))
            length = params.get("length")
            end = len(data) if length is None else min(len(data), off + int(length))
            return httpx.Response(200, content=data[off:end])

        route = mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/download").mock(side_effect=serve)
        mock_api.post(f"{SB}/{VALID_UUID}/files/info").mock(
            return_value=httpx.Response(
                200,
                json={
                    "exists": True,
                    "info": {
                        "name": "virt",
                        "size": 0,
                        "is_dir": False,
                        "modified_at": "2026-01-01T00:00:00Z",
                    },
                },
            )
        )
        result = client.runtime.file.download_file(VALID_UUID, "/proc/virt")

        # serial paging: probe plus one more full read plus the short tail
        assert len(route.calls) == 2
        assert result == data

    def test_path_validation_empty(self, client, mock_api):
        with pytest.raises(ValueError, match="must not be empty"):
            client.runtime.file.read(VALID_UUID, "")

    def test_path_validation_relative_traversal(self, client, mock_api):
        with pytest.raises(ValueError, match="traversal"):
            client.runtime.file.read(VALID_UUID, "../../../etc/passwd")


# ===================================================================
# Sync Runtime Resource — Write / WriteFiles (Multipart)
# ===================================================================


class TestSyncRuntimeWrite:
    def test_write_string(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json=[{"path": "/tmp/f.py", "name": "f.py", "type": "file"}])
        )
        result = client.runtime.file.upload(VALID_UUID, "/tmp/f.py", "print('hi')")
        assert isinstance(result, WriteResult)
        assert result.path == "/tmp/f.py"

    def test_upload_object_files_shape(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "path": "/workspace/project/config.json",
                            "name": "config.json",
                            "type": "file",
                            "size": 21,
                        }
                    ],
                    "partial_failure": False,
                },
            )
        )
        result = client.runtime.file.upload(
            VALID_UUID, "/workspace/project/config.json", '{"debug": true}'
        )
        assert result.path == "/workspace/project/config.json"
        assert result.name == "config.json"
        assert result.size == 21

    def test_write_result_from_upload_shapes(self):
        listed = _write_result_from_upload(
            [{"path": "/a", "name": "a", "type": "file", "size": 3}],
            "/fallback",
            "fb",
            9,
        )
        assert listed.path == "/a"
        assert listed.size == 3
        single = _write_result_from_upload(
            {"path": "/b", "name": "b", "error": "denied"}, "/fallback", "fb", 4
        )
        assert single.path == "/b"
        assert single.error == "denied"
        assert single.size == 4
        empty = _write_result_from_upload({"files": []}, "/c", "c", 2)
        assert empty.path == "/c"
        assert empty.size == 2
        none = _write_result_from_upload(None, "/d", "d", 1)
        assert none.path == "/d"
        assert none.name == "d"

    def test_write_bytes(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json=[{"path": "/tmp/data.bin", "name": "data.bin", "type": "file"}])
        )
        result = client.runtime.file.upload(VALID_UUID, "/tmp/data.bin", b"\x00\x01\x02")
        assert result.name == "data.bin"

    def test_write_file_like(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json=[{"path": "/tmp/f.txt", "name": "f.txt", "type": "file"}])
        )
        f = io.BytesIO(b"file content")
        result = client.runtime.file.upload(VALID_UUID, "/tmp/f.txt", f)
        assert result.type == "file"

    def test_write_with_mode_and_user(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json=[{"path": "/tmp/run.sh", "name": "run.sh", "type": "file"}])
        )
        result = client.runtime.file.upload(VALID_UUID, "/tmp/run.sh", "#!/bin/bash", user="root", mode=0o755)
        assert result is not None

    def test_write_files_multiple(self, client, mock_api):
        """Every entry keeps its own destination, including the directory."""
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload").mock(
            side_effect=_echo_upload
        )
        entries = [
            WriteEntry(path="/workspace/project/a.py", data="code_a"),
            WriteEntry(path="/workspace/project/src/b.py", data="code_b"),
        ]
        resp = client.runtime.file.write_many(VALID_UUID, entries)
        assert isinstance(resp, WriteFilesResponse)
        assert [f.path for f in resp.files] == [
            "/workspace/project/a.py",
            "/workspace/project/src/b.py",
        ]
        assert resp.partial_failure is False
        assert sorted(_uploaded_path(call.request) for call in route.calls) == [
            "/workspace/project/a.py",
            "/workspace/project/src/b.py",
        ]

    def test_write_files_per_entry_mode(self, client, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload").mock(
            side_effect=_echo_upload
        )
        client.runtime.file.write_many(
            VALID_UUID, [WriteEntry(path="/workspace/run.sh", data="#!/bin/sh\n", mode=0o755)]
        )
        query = parse_qs(urlparse(str(route.calls[0].request.url)).query)
        assert query["mode"] == ["0755"]

    def test_write_files_empty_list(self, client, mock_api):
        resp = client.runtime.file.write_many(VALID_UUID, [])
        assert resp.files == []
        assert resp.partial_failure is False

    def test_write_files_partial_failure(self, client, mock_api):
        def respond(request: httpx.Request) -> httpx.Response:
            if _uploaded_path(request).endswith("fail.py"):
                return httpx.Response(403, text="permission denied")
            return _echo_upload(request)

        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload").mock(side_effect=respond)
        entries = [
            WriteEntry(path="/workspace/ok.py", data="ok"),
            WriteEntry(path="/workspace/fail.py", data="fail"),
        ]
        resp = client.runtime.file.write_many(VALID_UUID, entries)
        assert resp.partial_failure is True
        assert resp.files[0].error is None
        assert resp.files[1].path == "/workspace/fail.py"
        assert "permission denied" in resp.files[1].error

    def test_write_files_all_rejected_raises(self, client, mock_api):
        """Nothing was written, so this is a failed call rather than a report."""
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload").mock(
            return_value=httpx.Response(403, text="permission denied")
        )
        entries = [
            WriteEntry(path="/workspace/a.py", data="a"),
            WriteEntry(path="/workspace/b.py", data="b"),
        ]
        with pytest.raises(GravixLayerBadRequestError, match="permission denied"):
            client.runtime.file.write_many(VALID_UUID, entries)

    def test_write_files_rejects_bad_concurrency(self, client):
        with pytest.raises(ValueError, match="concurrency must be positive"):
            client.runtime.file.write_many(
                VALID_UUID, [WriteEntry(path="/workspace/a.py", data="a")], concurrency=0
            )

    def test_coerce_invalid_type_raises(self, client):
        from gravixlayer.resources.runtime_files import RuntimeFileResource

        with pytest.raises(TypeError, match="Expected str, bytes"):
            RuntimeFileResource._coerce_to_bytes(12345)


# ===================================================================
# Sync Runtime Resource — Command / Code Execution
# ===================================================================


class TestSyncRuntimeExecution:
    def test_run_cmd(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(200, json=make_cmd_run_response())
        )
        result = client.runtime.run_cmd(VALID_UUID, "ls -la")
        assert isinstance(result, CommandRunResponse)
        assert result.success is True
        assert result.exit_code == 0
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert "args" not in body

    def test_run_cmd_with_timeout_converts_to_ms(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(200, json=make_cmd_run_response())
        )
        client.runtime.run_cmd(VALID_UUID, "sleep 5", timeout=10)
        import json
        request = mock_api.calls[-1].request
        body = json.loads(request.content)
        assert body["timeout"] == 10000  # 10s -> 10000ms

    def test_run_cmd_streaming_callbacks(self, client, mock_api):
        sse = (
            'data: {"type": "stdout", "data": "hello"}\n\n'
            'data: {"type": "stderr", "data": "warn"}\n\n'
            "data: not-json\n\n"
            "event: ping\n\n"
            'data: {"type": "end", "exit_code": 0}\n\n'
        )
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200,
                text=sse,
                headers={"content-type": "text/event-stream"},
            )
        )
        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        exits: list[int] = []
        result = client.runtime.run_cmd(
            VALID_UUID,
            "echo hi",
            args=["-n"],
            working_dir="/tmp",
            environment={"A": "1"},
            on_stdout=stdout_chunks.append,
            on_stderr=stderr_chunks.append,
            on_exit=exits.append,
        )
        assert result.success is True
        assert result.stdout == "hello"
        assert result.stderr == "warn"
        assert stdout_chunks == ["hello"]
        assert stderr_chunks == ["warn"]
        assert exits == [0]
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["args"] == ["-n"]
        assert body["working_dir"] == "/tmp"
        assert body["environment"] == {"A": "1"}
        assert "stream=true" in str(mock_api.calls[-1].request.url)

    def test_stream_cmd_yields_events(self, client, mock_api):
        sse = (
            'data: {"type": "stdout", "data": "hi"}\n\n'
            'data: {"type": "ping"}\n\n'
            'data: {"type": "end", "exit_code": 0, "duration_ms": 5, "timed_out": false}\n\n'
        )
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200, text=sse, headers={"content-type": "text/event-stream"}
            )
        )
        events = list(client.runtime.stream_cmd(VALID_UUID, "echo hi"))
        assert events[0] == {"type": "stdout", "data": "hi"}
        assert events[1]["exit_code"] == 0
        assert events[1]["timed_out"] is False

    def test_stream_cmd_keeps_the_end_error(self, client, mock_api):
        sse = (
            'data: {"type": "stderr", "data": "/tmp/gl-not-exec: permission denied\\n"}\n\n'
            'data: {"type": "end", "exit_code": 126, "duration_ms": 2, '
            '"timed_out": false, "error": "permission denied"}\n\n'
        )
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200, text=sse, headers={"content-type": "text/event-stream"}
            )
        )
        result = client.runtime.run_cmd(VALID_UUID, "/tmp/gl-not-exec", on_stderr=lambda _chunk: None)
        assert result.exit_code == 126
        assert result.success is False
        assert result.error == "permission denied"
        assert result.stderr == "/tmp/gl-not-exec: permission denied\n"
        assert result.duration_ms == 2
        events = list(client.runtime.stream_cmd(VALID_UUID, "/tmp/gl-not-exec"))
        assert events[-1]["error"] == "permission denied"
        assert events[-1]["exit_code"] == 126

    def test_background_start_without_a_pid_is_finished(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200,
                json={
                    "stdout": "",
                    "stderr": "/no/such: command not found\n",
                    "exit_code": 127,
                    "duration_ms": 4,
                    "success": False,
                    "timed_out": False,
                    "error": "command not found",
                },
            )
        )
        stderr: list[str] = []
        exits: list[int] = []
        followed = threading.Event()

        def on_exit(code: int) -> None:
            exits.append(code)
            followed.set()

        handle = client.runtime.run_cmd(
            VALID_UUID,
            "/no/such",
            working_dir="/workspace",
            background=True,
            on_stderr=stderr.append,
            on_exit=on_exit,
        )
        assert handle.pid is None
        assert followed.wait(2)
        assert exits == [127]
        assert stderr == ["/no/such: command not found\n"]
        waited: list[int] = []
        again = handle.wait(on_exit=waited.append)
        assert waited == [127]
        assert again.exit_code == 127
        assert again.error == "command not found"
        assert again.stderr == "/no/such: command not found\n"
        assert again.success is False
        info = handle.refresh()
        assert info.pid is None
        assert info.command == "/no/such"
        assert info.working_dir == "/workspace"
        assert info.status == "exited"
        assert info.exit_code == 127
        killed = handle.kill("KILL")
        assert killed.exit_code == 127
        assert killed.status == "exited"
        assert len(mock_api.calls) == 1

    def test_stream_cmd_without_end_raises(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200,
                text='data: {"type": "stdout", "data": "partial"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        )
        with pytest.raises(GravixLayerConnectionError, match="command stream ended"):
            list(client.runtime.stream_cmd(VALID_UUID, "echo hi"))

    def test_run_cmd_streaming_error_event(self, client, mock_api):
        sse = 'data: {"type": "error", "message": "boom"}\n\n'
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200,
                text=sse,
                headers={"content-type": "text/event-stream"},
            )
        )
        stderr_chunks: list[str] = []
        exits: list[int] = []
        result = client.runtime.run_cmd(
            VALID_UUID,
            "fail",
            on_stderr=stderr_chunks.append,
            on_exit=exits.append,
        )
        assert result.success is False
        assert result.exit_code == 1
        assert result.stderr == "boom"
        assert stderr_chunks == ["boom"]
        assert exits == [1]

    def test_run_cmd_background_and_followups(self, client, mock_api):
        started = {
            "pid": 42,
            "command": "sleep",
            "args": ["30"],
            "background": True,
            "status": "running",
        }
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(201, json=started)
        )
        mock_api.get(f"{SB}/{VALID_UUID}/commands").mock(
            return_value=httpx.Response(200, json={"commands": [started]})
        )
        mock_api.get(f"{SB}/{VALID_UUID}/commands/42").mock(
            return_value=httpx.Response(200, json=started)
        )
        mock_api.delete(url__regex=rf"{SB}/{VALID_UUID}/commands/42").mock(
            return_value=httpx.Response(
                200, json={**started, "status": "killed", "exit_code": 137}
            )
        )
        handle = client.runtime.run_cmd(VALID_UUID, "sleep", args=["30"], background=True)
        assert isinstance(handle, CommandHandle)
        assert handle.pid == 42
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["background"] is True
        listed = client.runtime.command.list(VALID_UUID)
        assert listed[0].pid == 42
        assert client.runtime.command.get(VALID_UUID, 42).status == "running"
        killed = handle.kill("TERM")
        assert killed.exit_code == 137
        assert "signal=TERM" in str(mock_api.calls[-1].request.url)
        assert handle.refresh().pid == 42
        with pytest.raises(ValueError):
            client.runtime.command.kill(VALID_UUID, 42, "STOP")

    def test_run_cmd_stream_duration_and_missing_end(self, client, mock_api):
        sse = (
            'data: {"type": "start", "pid": 1}\n\n'
            'data: {"type": "ping"}\n\n'
            'data: {"type": "end", "exit_code": 124, "duration_ms": 15, "timed_out": true}\n\n'
        )
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200, text=sse, headers={"content-type": "text/event-stream"}
            )
        )
        result = client.runtime.run_cmd(VALID_UUID, "sleep", on_stdout=lambda _chunk: None)
        assert result.exit_code == 124
        assert result.duration_ms == 15
        assert result.timed_out is True
        assert result.success is False
        assert mock_api.calls[-1].request.headers["accept"] == "text/event-stream"

        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200,
                text='data: {"type": "stdout", "data": "x"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        )
        with pytest.raises(GravixLayerConnectionError):
            client.runtime.run_cmd(VALID_UUID, "sleep", on_stdout=lambda _chunk: None)

    def test_command_connect_and_bad_signal(self, client, mock_api):
        sse = 'data: {"type": "end", "exit_code": 0, "duration_ms": 3}\n\n'
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/4/stream").mock(
            return_value=httpx.Response(
                200, text=sse, headers={"content-type": "text/event-stream"}
            )
        )
        finished = client.runtime.command.connect(VALID_UUID, 4)
        assert finished.exit_code == 0
        assert finished.duration_ms == 3
        with pytest.raises(ValueError, match="signal"):
            client.runtime.command.kill(VALID_UUID, 4, "STOP")

    @pytest.mark.parametrize(
        "sse",
        [
            'data: {"type": "stdout", "data": "x"}\n\n'
            'data: {"type": "error", "message": "stream interrupted"}\n\n',
            'data: {"type": "stdout", "data": "x"}\n\n',
        ],
    )
    def test_wait_raises_when_stream_breaks(self, client, mock_api, sse):
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/5/stream").mock(
            return_value=httpx.Response(
                200, text=sse, headers={"content-type": "text/event-stream"}
            )
        )
        exits: list[int] = []
        with pytest.raises(GravixLayerConnectionError):
            CommandHandle(client.runtime, VALID_UUID, 5).wait(on_exit=exits.append)
        assert exits == []

    def test_run_cmd_background_callbacks_follow_output(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(201, json={"pid": 7, "status": "running"})
        )
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/7/stream").mock(
            return_value=httpx.Response(
                200,
                text=(
                    'data: {"type": "stdout", "data": "tick"}\n\n'
                    'data: {"type": "end", "exit_code": 0}\n\n'
                ),
                headers={"content-type": "text/event-stream"},
            )
        )
        done = threading.Event()
        chunks: list[str] = []
        handle = client.runtime.run_cmd(
            VALID_UUID,
            "server",
            background=True,
            on_stdout=chunks.append,
            on_exit=lambda _code: done.set(),
        )
        assert isinstance(handle, CommandHandle)
        assert done.wait(5)
        assert chunks == ["tick"]
        handle.disconnect()
        assert _parse_list({"commands": "nope"}) == []

    def test_background_follow_reports_a_broken_stream(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(201, json={"pid": 6, "status": "running"})
        )
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/6/stream").mock(
            return_value=httpx.Response(
                200,
                text='data: {"type": "error", "message": "stream interrupted"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        )
        failed = threading.Event()
        errors: list[Exception] = []
        exits: list[int] = []

        def on_error(exc: Exception) -> None:
            errors.append(exc)
            failed.set()

        handle = client.runtime.run_cmd(
            VALID_UUID, "server", background=True, on_exit=exits.append, on_error=on_error
        )
        assert failed.wait(5)
        assert isinstance(errors[0], GravixLayerConnectionError)
        assert handle.error is errors[0]
        assert exits == []

        quiet = CommandHandle(client.runtime, VALID_UUID, 6)
        assert quiet._follow(None, None, exits.append, None) is None
        assert isinstance(quiet.error, GravixLayerConnectionError)

    def test_disconnect_stops_a_background_follow_without_an_error(self, client, mock_api):
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/6/stream").mock(
            return_value=httpx.Response(
                200,
                text=(
                    'data: {"type": "stdout", "data": "tick"}\n\n'
                    'data: {"type": "error", "message": "stream interrupted"}\n\n'
                ),
                headers={"content-type": "text/event-stream"},
            )
        )
        handle = CommandHandle(client.runtime, VALID_UUID, 6)
        errors: list[Exception] = []
        assert handle._follow(lambda _chunk: handle.disconnect(), None, None, errors.append) is None
        assert errors == []
        assert handle.error is None

    def test_stream_reads_outlast_the_keepalive_ping(self):
        short = stream_timeout(5.0)["timeout"]
        assert short.read == 45.0
        assert short.connect == 5.0
        assert stream_timeout(120.0)["timeout"].read == 120.0

    def test_zero_command_timeout_keeps_the_client_budget(self):
        assert command_request_timeout(None) == {}
        assert command_request_timeout(0) == {}
        assert command_request_timeout(10)["timeout"].read == 40.0

    def test_wait_and_stream_use_the_keepalive_read_window(self, mock_api):
        reads: list[float] = []

        def sse(request: httpx.Request) -> httpx.Response:
            reads.append(request.extensions["timeout"]["read"])
            return httpx.Response(
                200,
                text='data: {"type": "end", "exit_code": 0}\n\n',
                headers={"content-type": "text/event-stream"},
            )

        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/5/stream").mock(side_effect=sse)
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run\?stream=true").mock(
            side_effect=sse
        )
        with GravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL, timeout=5.0) as client:
            handle = CommandHandle(client.runtime, VALID_UUID, 5)
            assert handle.wait().exit_code == 0
            assert handle._responses == set()
            client.runtime.run_cmd(VALID_UUID, "echo", on_stdout=lambda _chunk: None)
            client.runtime.run_cmd(VALID_UUID, "echo", timeout=1, on_stdout=lambda _chunk: None)
        assert reads == [45.0, 45.0, 31.0]

    def test_disconnect_closes_every_open_wait(self, client):
        class Open:
            closed = False

            def close(self) -> None:
                self.closed = True

        handle = CommandHandle(client.runtime, VALID_UUID, 5)
        first, second = Open(), Open()
        handle._responses.update({first, second})
        handle.disconnect()
        assert first.closed and second.closed

    def test_wait_closes_a_stream_opened_after_disconnect(self):
        opened: list[object] = []

        class Open:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class Runtimes:
            client = type("Client", (), {"timeout": 60.0})()

            def _make_agents_request(self, *_args: object, **_kwargs: object) -> Open:
                handle.disconnect()
                response = Open()
                opened.append(response)
                return response

        handle = CommandHandle(Runtimes(), VALID_UUID, 5)
        with pytest.raises(GravixLayerConnectionError, match="command stream closed"):
            handle.wait()
        assert opened[0].closed is True
        assert handle._responses == set()

    def test_run_code(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/code/run").mock(
            return_value=httpx.Response(200, json=make_code_run_response())
        )
        result = client.runtime.run_code(VALID_UUID, "print('hello')")
        assert isinstance(result, CodeRunResponse)
        assert result.text == "Hello, World!"
        assert result.success is True

    def test_run_code_with_context(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/code/run").mock(
            return_value=httpx.Response(200, json=make_code_run_response())
        )
        client.runtime.run_code(VALID_UUID, "x = 42", context_id="ctx-1")
        import json
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["context_id"] == "ctx-1"

    def test_run_code_stream_without_end_raises(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/code/run").mock(
            return_value=httpx.Response(
                200,
                text='data: {"type": "stdout", "text": "partial"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        )
        with pytest.raises(GravixLayerConnectionError, match="code stream ended"):
            client.runtime.run_code(VALID_UUID, "print(1)", on_stdout=lambda _chunk: None)

    def test_run_code_timeout_extends_the_http_budget(self, client, mock_api):
        seen: list[float] = []

        def respond(request: httpx.Request) -> httpx.Response:
            seen.append(request.extensions["timeout"]["read"])
            return httpx.Response(200, json=make_code_run_response())

        mock_api.post(f"{SB}/{VALID_UUID}/code/run").mock(side_effect=respond)
        client.runtime.run_code(VALID_UUID, "print(1)", timeout=120)
        assert seen == [150.0]


# ===================================================================
# Sync Runtime Resource — Code Contexts
# ===================================================================


class TestSyncRuntimeCodeContexts:
    def test_create_context(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/code/contexts").mock(
            return_value=httpx.Response(200, json={"id": "ctx-1", "language": "python", "cwd": "/workspace"})
        )
        ctx = client.runtime.create_context(VALID_UUID)
        assert isinstance(ctx, CodeContext)
        assert ctx.context_id == "ctx-1"

    def test_get_context(self, client, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}/code/contexts/ctx-1").mock(
            return_value=httpx.Response(200, json={"id": "ctx-1", "language": "python", "cwd": "/workspace"})
        )
        ctx = client.runtime.get_context(VALID_UUID, "ctx-1")
        assert ctx.language == "python"

    def test_delete_context(self, client, mock_api):
        mock_api.delete(f"{SB}/{VALID_UUID}/code/contexts/ctx-1").mock(
            return_value=httpx.Response(200, json={"message": "Deleted", "context_id": "ctx-1"})
        )
        result = client.runtime.delete_context(VALID_UUID, "ctx-1")
        assert result.message == "Deleted"


# ===================================================================
# Sync Runtime Resource — SSH
# ===================================================================


class TestSyncRuntimeSSH:
    def test_enable_ssh(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/ssh/enable").mock(
            return_value=httpx.Response(200, json={
                "runtime_id": VALID_UUID, "enabled": True, "port": 22,
                "username": "user", "connect_cmd": "ssh user@host",
                "private_key": "key", "public_key": "pub",
            })
        )
        info = client.runtime.enable_ssh(VALID_UUID)
        assert isinstance(info, SSHInfo)
        assert info.enabled is True
        assert info.private_key == "key"

    def test_enable_ssh_regenerate(self, client, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/ssh/enable\?regenerate_keys=true").mock(
            return_value=httpx.Response(200, json={
                "runtime_id": VALID_UUID, "enabled": True, "port": 22,
                "username": "user", "connect_cmd": "ssh user@host",
            })
        )
        info = client.runtime.enable_ssh(VALID_UUID, regenerate_keys=True)
        assert info.enabled is True

    def test_disable_ssh(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/ssh/disable").mock(
            return_value=httpx.Response(200, json={})
        )
        client.runtime.disable_ssh(VALID_UUID)

    def test_ssh_status(self, client, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}/ssh/status").mock(
            return_value=httpx.Response(200, json={
                "runtime_id": VALID_UUID, "enabled": True, "port": 22,
                "username": "user", "daemon_running": True,
            })
        )
        status = client.runtime.ssh_status(VALID_UUID)
        assert isinstance(status, SSHStatus)
        assert status.daemon_running is True


# ===================================================================
# Sync Runtime Resource — State Management
# ===================================================================


class TestSyncRuntimeState:
    def test_pause(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/pause").mock(
            return_value=httpx.Response(200, json={})
        )
        client.runtime.pause(VALID_UUID)

    def test_resume(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/resume").mock(
            return_value=httpx.Response(200, json={})
        )
        client.runtime.resume(VALID_UUID)


# ===================================================================
# Sync Runtime Resource — RuntimeResource Delegation
# ===================================================================


class TestSyncRuntimeResourceDelegation:
    def test_delegates_to_runtimes(self, client, mock_api):
        """RuntimeResource.__getattr__ should delegate to the inner Runtimes."""
        mock_api.get(f"{SB}/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        # client.runtime is RuntimeResource; calling .get() should delegate
        rt = client.runtime.get(VALID_UUID)
        assert rt.runtime_id == VALID_UUID

    def test_templates_accessible(self, client, mock_api):
        """RuntimeResource.templates should be a RuntimeTemplates instance."""
        mock_api.get(url__regex=rf"{AGENTS_BASE}/template").mock(
            return_value=httpx.Response(200, json={
                "templates": [
                    {"id": "t1", "name": "python-v1", "description": "", "vcpu_count": 2,
                     "memory_mb": 512, "disk_size_mb": 4096, "visibility": "public",
                     "created_at": "2025-01-01", "updated_at": "2025-01-01"},
                ],
                "limit": 100,
                "offset": 0,
            })
        )
        result = client.runtime.templates.list()
        assert len(result.templates) == 1


# ===================================================================
# Async Runtime Resource — Lifecycle
# ===================================================================


class TestAsyncRuntimeLifecycle:
    @pytest.mark.asyncio
    async def test_create(self, mock_api):
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            rt = await client.runtime.create(template="base-small")
            assert isinstance(rt, Runtime)
            assert rt.runtime_id == VALID_UUID

    @pytest.mark.asyncio
    async def test_create_timeout_seconds_is_the_same_lifetime(self, mock_api):
        mock_api.post(f"{SB}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            await client.runtime.create(template="base-small", timeout_seconds=45)
            import json
            body = json.loads(mock_api.calls[-1].request.content)
            assert body["timeout"] == 45
            with pytest.raises(ValueError, match="timeout and timeout_seconds"):
                await client.runtime.create(
                    template="base-small", timeout=10, timeout_seconds=45
                )

    @pytest.mark.asyncio
    async def test_list(self, mock_api):
        mock_api.get(url__regex=rf"{SB}\?").mock(
            return_value=httpx.Response(200, json=make_list_response(2))
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.list()
            assert result.total == 2

    @pytest.mark.asyncio
    async def test_get(self, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json=make_runtime_response())
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            rt = await client.runtime.get(VALID_UUID)
            assert rt.status == "running"

    @pytest.mark.asyncio
    async def test_kill(self, mock_api):
        mock_api.delete(f"{SB}/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json={"message": "Terminated", "runtime_id": VALID_UUID})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.kill(VALID_UUID)
            assert result.message == "Terminated"

    @pytest.mark.asyncio
    async def test_bound_kill_does_not_drop_the_request(self, mock_api):
        mock_api.post(f"{SB}").mock(return_value=httpx.Response(200, json=make_runtime_response()))
        mock_api.delete(f"{SB}/{VALID_UUID}").mock(
            return_value=httpx.Response(200, json={"message": "Terminated", "runtime_id": VALID_UUID})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            rt = await client.runtime.create(template="base-small")
            with pytest.raises(AsyncClientBoundError):
                rt.kill()
            assert rt._alive is True
            assert not any(call.request.method == "DELETE" for call in mock_api.calls)
            with pytest.raises(AsyncClientBoundError):
                rt.is_alive()
            assert rt._alive is True
            async with rt:
                pass
            assert rt._alive is False
        assert any(call.request.method == "DELETE" for call in mock_api.calls)

    @pytest.mark.asyncio
    async def test_connect(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/connect").mock(
            return_value=httpx.Response(200, json={"status": "connected"})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.connect(VALID_UUID)
            assert result["status"] == "connected"


# ===================================================================
# Async Runtime Resource — Git (nested client.runtime.git.*)
# ===================================================================


class TestAsyncRuntimeGit:
    @pytest.mark.asyncio
    async def test_git_fetch(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/fetch").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            r = await client.runtime.git.fetch(VALID_UUID, "/workspace/repo", remote="origin")
            assert isinstance(r, GitOperationResult)
            assert r.success

    @pytest.mark.asyncio
    async def test_git_branch_list(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/branches").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            r = await client.runtime.git.branch_list(VALID_UUID, "/w/r", scope="all")
            assert r.success
            import json

            body = json.loads(mock_api.calls[-1].request.content)
            assert body["scope"] == "all"

    @pytest.mark.asyncio
    async def test_git_create_branch(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/branch/create").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            r = await client.runtime.git.create_branch(VALID_UUID, "/w/r", "b1")
            assert r.success

    @pytest.mark.asyncio
    async def test_git_property_cached(self, mock_api):
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            g1 = client.runtime.git
            g2 = client.runtime.git
            assert g1 is g2


# ===================================================================
# Async Runtime Resource — File Operations
# ===================================================================


class TestAsyncRuntimeFiles:
    @pytest.mark.asyncio
    async def test_read_file(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/read").mock(
            return_value=httpx.Response(200, json={"content": "async content"})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.file.read(VALID_UUID, "/tmp/f.txt")
            assert result.content == "async content"

    @pytest.mark.asyncio
    async def test_write_file(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/write").mock(
            return_value=httpx.Response(200, json={"message": "Written"})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.file.write(VALID_UUID, "/tmp/f.txt", "data")
            assert result.message == "Written"

    @pytest.mark.asyncio
    async def test_download_file_pages_past_response_cap(self, mock_api):
        chunk = 64 * 1024 * 1024
        data = b"\x01" * (chunk + 8)

        def serve(request):
            params = request.url.params
            off = int(params.get("offset", "0"))
            length = params.get("length")
            end = len(data) if length is None else min(len(data), off + int(length))
            return httpx.Response(200, content=data[off:end])

        route = mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/download").mock(side_effect=serve)
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.file.download_file(VALID_UUID, "/tmp/big.bin")

        assert len(route.calls) == 2
        assert route.calls[1].request.url.params.get("offset") == str(chunk)
        assert result == data

    @pytest.mark.asyncio
    async def test_run_code(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/code/run").mock(
            return_value=httpx.Response(200, json=make_code_run_response())
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.run_code(VALID_UUID, "1+1")
            assert result.success is True

    @pytest.mark.asyncio
    async def test_run_code_stream_without_end_raises(self, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/code/run").mock(
            return_value=httpx.Response(
                200,
                text='data: {"type": "stdout", "text": "partial"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            with pytest.raises(GravixLayerConnectionError, match="code stream ended"):
                await client.runtime.run_code(VALID_UUID, "print(1)", on_stdout=lambda _chunk: None)

    @pytest.mark.asyncio
    async def test_run_cmd(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(200, json=make_cmd_run_response())
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.run_cmd(VALID_UUID, "echo hi")
            assert result.success is True

    @pytest.mark.asyncio
    async def test_background_start_without_a_pid_is_finished(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200,
                json={
                    "stdout": "",
                    "stderr": "/no/such: command not found\n",
                    "exit_code": 127,
                    "duration_ms": 4,
                    "success": False,
                    "error": "command not found",
                },
            )
        )
        stderr: list[str] = []
        exits: list[int] = []

        async def on_stderr(chunk: str) -> None:
            stderr.append(chunk)

        async def on_exit(code: int) -> None:
            exits.append(code)

        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            handle = await client.runtime.run_cmd(
                VALID_UUID,
                "/no/such",
                working_dir="/workspace",
                background=True,
                on_stderr=on_stderr,
                on_exit=on_exit,
            )
            assert handle.pid is None
            for _ in range(50):
                if exits:
                    break
                await asyncio.sleep(0.01)
            assert exits == [127]
            assert stderr == ["/no/such: command not found\n"]
            again = await handle.wait()
            assert again.exit_code == 127
            assert again.error == "command not found"
            info = await handle.refresh()
            assert info.pid is None
            assert info.status == "exited"
            assert info.exit_code == 127
            killed = await handle.kill()
            assert killed.exit_code == 127
        assert len(mock_api.calls) == 1

    @pytest.mark.asyncio
    async def test_afold_keeps_the_end_error(self):
        async def payloads():
            yield '{"type": "stderr", "data": "denied\\n"}'
            yield (
                '{"type": "end", "exit_code": 126, "duration_ms": 2, '
                '"error": "permission denied"}'
            )

        result = await afold_command_sse(payloads(), None, None, None)
        assert result.exit_code == 126
        assert result.error == "permission denied"
        assert result.stderr == "denied\n"
        assert result.duration_ms == 2

        blank = fold_command_sse(
            iter(['{"type": "end", "exit_code": 1, "error": ""}']),
            None,
            None,
            None,
        )
        assert blank.error is None
        assert blank.exit_code == 1

    @pytest.mark.asyncio
    async def test_run_cmd_optional_fields(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(200, json=make_cmd_run_response())
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.run_cmd(
                VALID_UUID,
                "ls",
                args=["-la"],
                working_dir="/workspace",
                environment={"FOO": "bar"},
                timeout=5,
            )
            assert result.success is True
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["args"] == ["-la"]
        assert body["working_dir"] == "/workspace"
        assert body["environment"] == {"FOO": "bar"}
        assert body["timeout"] == 5000

    @pytest.mark.asyncio
    async def test_run_cmd_background(self, mock_api):
        started = {"pid": 9, "command": "sleep", "status": "running", "background": True}
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(201, json=started)
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            handle = await client.runtime.run_cmd(VALID_UUID, "sleep", background=True)
            assert isinstance(handle, AsyncCommandHandle)
            assert handle.pid == 9

    @pytest.mark.asyncio
    async def test_async_wait_uses_the_keepalive_read_window(self, mock_api):
        reads: list[float] = []

        def sse(request: httpx.Request) -> httpx.Response:
            reads.append(request.extensions["timeout"]["read"])
            return httpx.Response(
                200,
                text='data: {"type": "end", "exit_code": 0}\n\n',
                headers={"content-type": "text/event-stream"},
            )

        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/9/stream").mock(side_effect=sse)
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run\?stream=true").mock(
            side_effect=sse
        )
        async with AsyncGravixLayer(
            api_key=TEST_API_KEY, base_url=TEST_BASE_URL, timeout=5.0
        ) as client:
            handle = AsyncCommandHandle(client.runtime, VALID_UUID, 9)
            assert (await handle.wait()).exit_code == 0
            assert handle._responses == set()
            await client.runtime.run_cmd(VALID_UUID, "echo", on_stdout=lambda _chunk: None)
        assert reads == [45.0, 45.0]

        class Open:
            closed = False

            async def aclose(self) -> None:
                self.closed = True

        first, second = Open(), Open()
        handle._responses.update({first, second})
        await handle.disconnect()
        assert first.closed and second.closed

    @pytest.mark.asyncio
    async def test_run_cmd_background_callbacks_and_handle(self, mock_api):
        started = {"pid": 9, "command": "sleep", "status": "running", "background": True}
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(201, json=started)
        )
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/9/stream").mock(
            return_value=httpx.Response(
                200,
                text=(
                    "data: not-json\n\n"
                    'data: {"type": "stdout", "data": "out"}\n\n'
                    'data: {"type": "stderr", "data": "err"}\n\n'
                    'data: {"type": "end", "exit_code": 3}\n\n'
                ),
                headers={"content-type": "text/event-stream"},
            )
        )
        mock_api.get(f"{SB}/{VALID_UUID}/commands/9").mock(
            return_value=httpx.Response(200, json=started)
        )
        mock_api.delete(url__regex=rf"{SB}/{VALID_UUID}/commands/9").mock(
            return_value=httpx.Response(200, json={**started, "status": "killed", "exit_code": 143})
        )
        out: list[str] = []
        err: list[str] = []

        async def on_stdout(chunk: str) -> None:
            out.append(chunk)

        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            handle = await client.runtime.run_cmd(
                VALID_UUID, "sleep", background=True, on_stdout=on_stdout, on_stderr=err.append
            )
            result = await handle._wait_task
            assert (out, err, result.exit_code) == (["out"], ["err"], 3)
            assert handle.error is None
            assert (await handle.refresh()).status == "running"
            assert (await handle.kill("TERM")).exit_code == 143
            assert "signal=TERM" in str(mock_api.calls[-1].request.url)
            await handle.disconnect()

    @pytest.mark.asyncio
    async def test_async_background_follow_reports_failures(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(201, json={"pid": 9, "status": "running"})
        )
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/9/stream").mock(
            return_value=httpx.Response(
                200,
                text=(
                    'data: {"type": "stdout", "data": "tick"}\n\n'
                    'data: {"type": "error", "message": "stream interrupted"}\n\n'
                ),
                headers={"content-type": "text/event-stream"},
            )
        )
        errors: list[Exception] = []

        async def on_error(exc: Exception) -> None:
            errors.append(exc)

        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            handle = await client.runtime.run_cmd(
                VALID_UUID, "server", background=True, on_exit=lambda _code: None, on_error=on_error
            )
            assert await handle._wait_task is None
            assert isinstance(errors[0], GravixLayerConnectionError)
            assert handle.error is errors[0]

            async def stop(_chunk: str) -> None:
                await stopped.disconnect()

            stopped = AsyncCommandHandle(client.runtime, VALID_UUID, 9)
            assert await stopped._follow(stop, None, None, errors.append) is None
            assert stopped.error is None and len(errors) == 1

            loop = asyncio.get_running_loop()
            reported: list[dict] = []
            loop.set_exception_handler(lambda _loop, context: reported.append(context))
            try:

                def broken(_exc: Exception) -> None:
                    raise RuntimeError("callback bug")

                handle = await client.runtime.run_cmd(
                    VALID_UUID, "server", background=True, on_exit=lambda _code: None, on_error=broken
                )
                with pytest.raises(RuntimeError):
                    await handle._wait_task
                await asyncio.sleep(0)
            finally:
                loop.set_exception_handler(None)
            assert isinstance(reported[0]["exception"], RuntimeError)
            assert reported[0]["task"] is handle._wait_task

    @pytest.mark.asyncio
    async def test_run_cmd_stream(self, mock_api):
        sse = (
            'data: {"type": "stdout", "data": "hi"}\n\n'
            'data: {"type": "end", "exit_code": 0, "duration_ms": 4}\n\n'
        )
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200, text=sse, headers={"content-type": "text/event-stream"}
            )
        )
        chunks: list[str] = []
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.run_cmd(VALID_UUID, "echo", on_stdout=chunks.append)
            assert result.stdout == "hi"
            assert result.duration_ms == 4
            assert chunks == ["hi"]

    @pytest.mark.asyncio
    async def test_command_list_get_kill(self, mock_api):
        info = {"pid": 4, "command": "sleep", "status": "running", "background": True}
        mock_api.get(f"{SB}/{VALID_UUID}/commands").mock(
            return_value=httpx.Response(200, json={"commands": [info]})
        )
        mock_api.get(f"{SB}/{VALID_UUID}/commands/4").mock(
            return_value=httpx.Response(200, json=info)
        )
        mock_api.delete(url__regex=rf"{SB}/{VALID_UUID}/commands/4").mock(
            return_value=httpx.Response(200, json={**info, "status": "killed", "exit_code": 137})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            listed = await client.runtime.command.list(VALID_UUID)
            assert listed[0].pid == 4
            current = await client.runtime.command.get(VALID_UUID, 4)
            assert current.status == "running"
            killed = await client.runtime.command.kill(VALID_UUID, 4)
            assert killed.exit_code == 137

    @pytest.mark.asyncio
    async def test_wait_raises_when_stream_breaks(self, mock_api):
        mock_api.get(url__regex=rf"{SB}/{VALID_UUID}/commands/5/stream").mock(
            return_value=httpx.Response(
                200,
                text='data: {"type": "error", "message": "stream interrupted"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            with pytest.raises(GravixLayerConnectionError):
                await client.runtime.command.connect(VALID_UUID, 5)

    @pytest.mark.asyncio
    async def test_run_cmd_stream_error_is_a_failed_result(self, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/commands/run").mock(
            return_value=httpx.Response(
                200,
                text='data: {"type": "error", "message": "boom"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        )
        errors: list[str] = []
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.run_cmd(VALID_UUID, "x", on_stderr=errors.append)
            assert result.exit_code == 1
            assert result.stderr == "boom"
            assert errors == ["boom"]


# ===================================================================
# Async Runtime Resource — SSH
# ===================================================================


class TestAsyncRuntimeSSH:
    @pytest.mark.asyncio
    async def test_enable_ssh(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/ssh/enable").mock(
            return_value=httpx.Response(200, json={
                "runtime_id": VALID_UUID, "enabled": True, "port": 22,
                "username": "user", "connect_cmd": "ssh user@host",
            })
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            info = await client.runtime.enable_ssh(VALID_UUID)
            assert info.enabled is True

    @pytest.mark.asyncio
    async def test_ssh_status(self, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}/ssh/status").mock(
            return_value=httpx.Response(200, json={
                "runtime_id": VALID_UUID, "enabled": False, "port": 0,
                "username": "", "daemon_running": False,
            })
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            status = await client.runtime.ssh_status(VALID_UUID)
            assert status.enabled is False


# ===================================================================
# Async Runtime Resource — State Management
# ===================================================================


class TestAsyncRuntimeState:
    @pytest.mark.asyncio
    async def test_pause(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/pause").mock(
            return_value=httpx.Response(200, json={})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            await client.runtime.pause(VALID_UUID)

    @pytest.mark.asyncio
    async def test_resume(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/resume").mock(
            return_value=httpx.Response(200, json={})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            await client.runtime.resume(VALID_UUID)


# ===================================================================
# Async Runtime Resource — Write / WriteFiles
# ===================================================================


class TestAsyncRuntimeWrite:
    @pytest.mark.asyncio
    async def test_write(self, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json=[{"path": "/tmp/f.py", "name": "f.py", "type": "file"}])
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.file.upload(VALID_UUID, "/tmp/f.py", "code")
            assert result.path == "/tmp/f.py"

    @pytest.mark.asyncio
    async def test_upload_large_parallel_writes_disjoint_positioned_ranges(self, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(200, json={"files": [{"path": "/tmp/big.bin"}]})
        )
        size = 64 * 1024 * 1024 + 8
        payload = bytes((i * 7 + 13) % 251 for i in range(size))
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.file.upload(VALID_UUID, "/tmp/big.bin", payload)
        range_bytes = min(64 * 1024 * 1024, -(-size // 4))
        ranges = -(-size // range_bytes)
        assert len(route.calls) == ranges
        ordered = sorted(route.calls, key=lambda c: int(c.request.url.params.get("offset") or 0))
        assert ordered[0].request.url.params.get("offset") is None
        reassembled = bytearray()
        for index, call in enumerate(ordered):
            if index > 0:
                assert int(call.request.url.params["offset"]) == index * range_bytes
                assert call.request.url.params.get("append") is None
            reassembled += call.request.content
        assert bytes(reassembled) == payload
        assert result.size == size

    @pytest.mark.asyncio
    async def test_upload_file_splits_into_appended_requests(self, mock_api):
        route = mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload").mock(
            return_value=httpx.Response(
                200, json={"message": "ok", "path": "/tmp/big.bin", "size": 1}
            )
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            await client.runtime.file.upload_file(
                VALID_UUID, file=io.BytesIO(b"x" * (64 * 1024 * 1024 + 1)), path="/tmp/big.bin"
            )
        assert len(route.calls) == 2
        first, second = route.calls
        assert first.request.url.params.get("append") is None
        assert second.request.url.params.get("append") == "true"

    @pytest.mark.asyncio
    async def test_upload_object_files_shape(self, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload\?").mock(
            return_value=httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "path": "/workspace/project/run.sh",
                            "name": "run.sh",
                            "type": "file",
                            "size": 12,
                        }
                    ],
                    "partial_failure": False,
                },
            )
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            result = await client.runtime.file.upload(
                VALID_UUID, "/workspace/project/run.sh", "#!/bin/sh\n"
            )
            assert result.path == "/workspace/project/run.sh"
            assert result.size == 12

    @pytest.mark.asyncio
    async def test_write_files(self, mock_api):
        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload").mock(side_effect=_echo_upload)
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            entries = [
                WriteEntry(path="/workspace/project/a.py", data="code_a"),
                WriteEntry(path="/workspace/project/src/b.py", data="code_b"),
            ]
            resp = await client.runtime.file.write_many(VALID_UUID, entries)
            assert [f.path for f in resp.files] == [
                "/workspace/project/a.py",
                "/workspace/project/src/b.py",
            ]

    @pytest.mark.asyncio
    async def test_write_files_partial_failure(self, mock_api):
        def respond(request: httpx.Request) -> httpx.Response:
            if _uploaded_path(request).endswith("fail.py"):
                return httpx.Response(403, text="permission denied")
            return _echo_upload(request)

        mock_api.post(url__regex=rf"{SB}/{VALID_UUID}/upload").mock(side_effect=respond)
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            entries = [
                WriteEntry(path="/workspace/ok.py", data="ok"),
                WriteEntry(path="/workspace/fail.py", data="fail"),
            ]
            resp = await client.runtime.file.write_many(VALID_UUID, entries)
            assert resp.partial_failure is True
            assert "permission denied" in resp.files[1].error

    @pytest.mark.asyncio
    async def test_write_files_empty(self, mock_api):
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            resp = await client.runtime.file.write_many(VALID_UUID, [])
            assert resp.files == []


# ===================================================================
# Sync — previously missing file / git ops
# ===================================================================


class TestSyncRuntimeFileMeta:
    def test_get_info_exists(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/info").mock(
            return_value=httpx.Response(
                200,
                json={
                    "exists": True,
                    "info": {
                        "name": "f.txt",
                        "path": "/tmp/f.txt",
                        "size": 12,
                        "is_dir": False,
                        "mod_time": "2025-01-01T00:00:00Z",
                    },
                },
            )
        )
        result = client.runtime.file.get_info(VALID_UUID, "/tmp/f.txt")
        assert result.exists is True
        assert result.info is not None
        assert result.info.name == "f.txt"

    def test_get_info_missing(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/info").mock(
            return_value=httpx.Response(200, json={"exists": False})
        )
        result = client.runtime.file.get_info(VALID_UUID, "/tmp/missing")
        assert result.exists is False
        assert result.info is None

    def test_set_permissions(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/set-mode").mock(
            return_value=httpx.Response(
                200, json={"success": True, "message": "mode set"}
            )
        )
        result = client.runtime.file.set_permissions(VALID_UUID, "/tmp/f.txt", "644")
        assert result.success is True
        body = json.loads(mock_api.calls[-1].request.content)
        assert body == {"path": "/tmp/f.txt", "mode": "644"}

    def test_set_permissions_empty_mode_raises(self, client, mock_api):
        with pytest.raises(ValueError, match="mode"):
            client.runtime.file.set_permissions(VALID_UUID, "/tmp/f.txt", "  ")


class TestSyncRuntimeGitWriteOps:
    def test_git_checkout(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/checkout").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        result = client.runtime.git.checkout(VALID_UUID, "/repo", "main")
        assert result.success is True
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["ref_name"] == "main"

    def test_git_fetch(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/fetch").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        result = client.runtime.git.fetch(VALID_UUID, "/repo", remote="origin")
        assert result.success is True

    def test_git_push(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/push").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        result = client.runtime.git.push(
            VALID_UUID, "/repo", remote="origin", refspec="main"
        )
        assert result.success is True

    def test_git_add(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/add").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        result = client.runtime.git.add(VALID_UUID, "/repo", paths=["a.py"])
        assert result.success is True
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["paths"] == ["a.py"]

    def test_git_commit(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/git/commit").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        result = client.runtime.git.commit(
            VALID_UUID,
            "/repo",
            message="init",
            author_name="Dev",
            author_email="dev@example.com",
        )
        assert result.success is True
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["message"] == "init"
        assert body["author_name"] == "Dev"


# ===================================================================
# Async — previously missing lifecycle / file / git ops
# ===================================================================


class TestAsyncRuntimeConfig:
    @pytest.mark.asyncio
    async def test_set_timeout_metrics_service_web_url(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/timeout").mock(
            return_value=httpx.Response(
                200, json={"message": "Updated", "timeout": 600}
            )
        )
        mock_api.get(f"{SB}/{VALID_UUID}/metrics").mock(
            return_value=httpx.Response(200, json=make_metrics_response())
        )
        mock_api.post(f"{SB}/{VALID_UUID}/services").mock(
            return_value=httpx.Response(
                200,
                json={
                    "runtime_id": VALID_UUID,
                    "port": 8080,
                    "url": "https://8080-host.service.gravixlayer.ai",
                    "web_url": "https://8080-host.service.gravixlayer.ai",
                    "browser_url": "https://8080-host.service.gravixlayer.ai/_ws/auth?token=x",
                    "service_url": "https://8080-host.service.gravixlayer.ai/",
                    "token": "x",
                    "is_public": False,
                    "expires_at": "2026-07-18T12:00:00Z",
                    "subdomain": "8080-host",
                },
            )
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            timeout = await client.runtime.set_timeout(VALID_UUID, 600)
            assert timeout.timeout == 600
            metrics = await client.runtime.get_metrics(VALID_UUID)
            assert metrics.cpu_usage == 45.2
            svc = await client.runtime.service.web_url(VALID_UUID, 8080)
            assert "8080" in svc.url
            assert svc.token == "x"


class TestAsyncRuntimeContextsAndSSH:
    @pytest.mark.asyncio
    async def test_contexts_and_disable_ssh(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/code/contexts").mock(
            return_value=httpx.Response(
                200, json={"id": "ctx-1", "language": "python", "cwd": "/"}
            )
        )
        mock_api.get(f"{SB}/{VALID_UUID}/code/contexts/ctx-1").mock(
            return_value=httpx.Response(
                200, json={"id": "ctx-1", "language": "python", "cwd": "/"}
            )
        )
        mock_api.delete(f"{SB}/{VALID_UUID}/code/contexts/ctx-1").mock(
            return_value=httpx.Response(
                200, json={"context_id": "ctx-1", "message": "Deleted"}
            )
        )
        mock_api.post(f"{SB}/{VALID_UUID}/ssh/disable").mock(
            return_value=httpx.Response(200, json={})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            ctx = await client.runtime.create_context(VALID_UUID)
            assert ctx.context_id == "ctx-1"
            got = await client.runtime.get_context(VALID_UUID, "ctx-1")
            assert got.context_id == "ctx-1"
            deleted = await client.runtime.delete_context(VALID_UUID, "ctx-1")
            assert deleted.context_id == "ctx-1"
            await client.runtime.disable_ssh(VALID_UUID)


class TestAsyncRuntimeFileMetaAndGit:
    @pytest.mark.asyncio
    async def test_file_meta_and_git_ops(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/files/info").mock(
            return_value=httpx.Response(
                200,
                json={
                    "exists": True,
                    "info": {
                        "name": "f.txt",
                        "path": "/tmp/f.txt",
                        "size": 1,
                        "is_dir": False,
                    },
                },
            )
        )
        mock_api.post(f"{SB}/{VALID_UUID}/files/set-mode").mock(
            return_value=httpx.Response(200, json={"success": True, "message": "ok"})
        )
        mock_api.post(f"{SB}/{VALID_UUID}/files/delete").mock(
            return_value=httpx.Response(
                200, json={"message": "Deleted", "path": "/tmp/f.txt"}
            )
        )
        mock_api.post(f"{SB}/{VALID_UUID}/files/list").mock(
            return_value=httpx.Response(200, json={"files": []})
        )
        mock_api.post(f"{SB}/{VALID_UUID}/files/create-directory").mock(
            return_value=httpx.Response(
                200, json={"path": "/tmp/d", "success": True, "message": "ok"}
            )
        )
        mock_api.post(f"{SB}/{VALID_UUID}/git/checkout").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        mock_api.post(f"{SB}/{VALID_UUID}/git/push").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        mock_api.post(f"{SB}/{VALID_UUID}/git/add").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        mock_api.post(f"{SB}/{VALID_UUID}/git/commit").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        mock_api.post(f"{SB}/{VALID_UUID}/git/clone").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        mock_api.post(f"{SB}/{VALID_UUID}/git/status").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        mock_api.post(f"{SB}/{VALID_UUID}/git/pull").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )
        mock_api.post(f"{SB}/{VALID_UUID}/git/branch/delete").mock(
            return_value=httpx.Response(200, json=_GIT_OK)
        )

        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            info = await client.runtime.file.get_info(VALID_UUID, "/tmp/f.txt")
            assert info.exists is True
            perms = await client.runtime.file.set_permissions(
                VALID_UUID, "/tmp/f.txt", "755"
            )
            assert perms.success is True
            await client.runtime.file.delete(VALID_UUID, "/tmp/f.txt")
            listed = await client.runtime.file.list(VALID_UUID, "/tmp")
            assert listed.files == []
            await client.runtime.file.create_directory(VALID_UUID, "/tmp/d")

            assert (
                await client.runtime.git.clone(
                    VALID_UUID, "https://example.com/r.git", "/repo"
                )
            ).success
            assert (await client.runtime.git.status(VALID_UUID, "/repo")).success
            assert (await client.runtime.git.pull(VALID_UUID, "/repo")).success
            assert (
                await client.runtime.git.checkout(VALID_UUID, "/repo", "main")
            ).success
            assert (await client.runtime.git.push(VALID_UUID, "/repo")).success
            assert (
                await client.runtime.git.add(VALID_UUID, "/repo", paths=["a.py"])
            ).success
            assert (await client.runtime.git.commit(VALID_UUID, "/repo", "msg")).success
            assert (
                await client.runtime.git.delete_branch(VALID_UUID, "/repo", "old")
            ).success


# ===================================================================
# Fork — POST /v1/agents/runtime/:id/fork
# ===================================================================


class TestRuntimeFork:
    _RESP = {
        "snapshot_id": VALID_UUID,
        "snapshot_persisted": False,
        "parent_runtime_id": VALID_UUID,
        "children": [
            {"runtime": make_runtime_response(runtime_id="aaaaaaaa-1111-1111-1111-111111111111")},
            {"error": "quota_exceeded", "code": "quota_exceeded"},
        ],
    }

    def test_fork_sends_body_and_parses_children(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/fork").mock(
            return_value=httpx.Response(200, json=self._RESP)
        )
        res = client.runtime.fork(
            VALID_UUID,
            count=2,
            timeout_seconds=600,
            persist_snapshot=True,
            name="kept",
            env_vars={"A": "b"},
            metadata={"k": 1},
        )
        body = json.loads(mock_api.calls.last.request.content)
        assert body == {
            "count": 2,
            "timeout_seconds": 600,
            "persist_snapshot": True,
            "name": "kept",
            "env_vars": {"A": "b"},
            "metadata": {"k": 1},
        }
        assert res.snapshot_persisted is False
        assert res.parent_runtime_id == VALID_UUID
        assert res.succeeded == 1
        assert res.failed == 1
        assert res.runtimes[0].runtime_id == "aaaaaaaa-1111-1111-1111-111111111111"
        assert res.errors[0].code == "quota_exceeded"

    def test_fork_defaults(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/fork").mock(
            return_value=httpx.Response(200, json=self._RESP)
        )
        res = client.runtime.fork(VALID_UUID)
        assert json.loads(mock_api.calls.last.request.content) == {"count": 1}
        assert len(res.children) == 2

    def test_fork_rejects_bad_runtime_id(self, client):
        with pytest.raises(ValueError):
            client.runtime.fork("not-a-uuid")

    @pytest.mark.asyncio
    async def test_fork_async(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/fork").mock(
            return_value=httpx.Response(200, json=self._RESP)
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            res = await client.runtime.fork(VALID_UUID, count=4)
        body = json.loads(mock_api.calls.last.request.content)
        assert body == {"count": 4}
        assert res.succeeded == 1
        assert res.failed == 1


class TestAsyncSnapshotFork:
    @pytest.mark.asyncio
    async def test_fork_async(self, mock_api):
        mock_api.post(f"{AGENTS_BASE}/snapshots/ckpt-1/fork").mock(
            return_value=httpx.Response(
                200,
                json={
                    "snapshot_id": VALID_UUID,
                    "snapshot_persisted": True,
                    "children": [
                        {"runtime": make_runtime_response(runtime_id="cccccccc-cccc-cccc-cccc-cccccccccccc")}
                    ],
                },
            )
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            res = await client.snapshots.fork("ckpt-1", count=1)
        assert res.succeeded == 1
        assert res.runtimes[0].runtime_id == "cccccccc-cccc-cccc-cccc-cccccccccccc"
