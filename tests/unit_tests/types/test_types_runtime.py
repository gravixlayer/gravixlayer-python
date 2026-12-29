"""
Tests for runtime type definitions.

Covers: Runtime dataclass, from_api(), create() classmethod, input validation,
Execution wrapper, CodeRunResponse, CommandRunResponse, and all supporting types.
"""

import io
import os
import pytest
from unittest.mock import MagicMock, patch

from gravixlayer.types.runtime import (
    Runtime,
    RuntimeList,
    RuntimeMetrics,
    RuntimeTimeout,
    RuntimeTimeoutResponse,
    RuntimeWebService,
    RuntimeKillResponse,
    SSHInfo,
    SSHStatus,
    FileReadResponse,
    FileWriteResponse,
    FileInfo,
    FileListResponse,
    FileDeleteResponse,
    DirectoryCreateResponse,
    FileUploadResponse,
    WriteEntry,
    WriteResult,
    WriteFilesResponse,
    CommandRunResponse,
    CodeRunResponse,
    CodeContext,
    CodeContextDeleteResponse,
    ExecutionResult,
    ExecutionError,
    ExecutionLogs,
    Execution,
    Template,
    TemplateList,
    _validate_runtime_id,
    _validate_path,
    _validate_template_id,
)

# ===================================================================
# Input Validation
# ===================================================================


class TestValidateRuntimeId:
    def test_valid_uuid(self):
        _validate_runtime_id("12345678-1234-5678-1234-567812345678")

    def test_valid_uuid_uppercase(self):
        _validate_runtime_id("ABCDEF12-3456-7890-ABCD-EF1234567890")

    def test_empty_string_raises(self):
        with pytest.raises(ValueError, match="Invalid runtime_id"):
            _validate_runtime_id("")

    def test_none_raises(self):
        with pytest.raises((ValueError, TypeError)):
            _validate_runtime_id(None)

    def test_short_string_raises(self):
        with pytest.raises(ValueError, match="Invalid runtime_id"):
            _validate_runtime_id("not-a-uuid")

    def test_missing_hyphens_raises(self):
        with pytest.raises(ValueError, match="Invalid runtime_id"):
            _validate_runtime_id("12345678123456781234567812345678")

    def test_wrong_hex_at_uuid_length_raises(self):
        with pytest.raises(ValueError, match="Invalid runtime_id"):
            _validate_runtime_id("12345678-1234-5678-1234-56781234567z")

    def test_uuid_length_mismatch_raises(self):
        with pytest.raises(ValueError, match="Invalid runtime_id"):
            _validate_runtime_id("12345678-1234-5678-1234-56781234567")


class TestValidatePath:
    def test_valid_path(self):
        _validate_path("/workspace/file.py")

    def test_relative_path(self):
        _validate_path("file.py")

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="must not be empty"):
            _validate_path("")

    def test_null_bytes_raises(self):
        with pytest.raises(ValueError, match="null bytes"):
            _validate_path("/workspace/file\x00.py")

    def test_traversal_absolute_normalized(self):
        # os.path.normpath resolves /home/../../../etc/passwd to /etc/passwd
        # so the .. is eliminated — this path passes validation.
        _validate_path("/home/../../../etc/passwd")  # normpath removes ..

    def test_relative_dotdot_raises(self):
        with pytest.raises(ValueError, match="traversal"):
            _validate_path("../secret")

    def test_literal_backslash_dotdot_matches_os_normpath(self):
        # Do not rewrite ``\\`` into ``/`` before the component check: on POSIX a
        # backslash is a filename character, and ``foo\\..\\bar`` is not traversal.
        path = "foo\\..\\bar"
        normalized = os.path.normpath(path)
        if ".." in normalized.split(os.sep) or ".." in normalized.split("/"):
            with pytest.raises(ValueError, match="traversal"):
                _validate_path(path)
        else:
            _validate_path(path)


class TestValidateTemplateId:
    def test_valid_template_id(self):
        _validate_template_id("base-small")

    def test_valid_uuid(self):
        _validate_template_id("12345678-1234-5678-1234-567812345678")

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="must not be empty"):
            _validate_template_id("")

    def test_whitespace_only_raises(self):
        with pytest.raises(ValueError, match="must not be empty"):
            _validate_template_id("   ")


# ===================================================================
# Runtime Dataclass
# ===================================================================


class TestRuntimeDataclass:
    def test_basic_creation(self):
        rt = Runtime(runtime_id="abc-123", status="running")
        assert rt.runtime_id == "abc-123"
        assert rt.status == "running"
        assert rt.template is None
        assert rt.metadata is None

    def test_from_api(self):
        data = {
            "runtime_id": "uuid-1",
            "status": "running",
            "template": "base-small",
            "cpu_count": 4,
            "memory_mb": 1024,
            "ip_address": "10.0.0.5",
        }
        rt = Runtime.from_api(data)
        assert rt.runtime_id == "uuid-1"
        assert rt.cpu_count == 4
        assert rt.memory_mb == 1024

    def test_from_api_ignores_unknown_fields(self):
        data = {
            "runtime_id": "uuid-2",
            "status": "running",
            "unknown_field": "should_be_ignored",
            "another_unknown": 42,
        }
        rt = Runtime.from_api(data)
        assert rt.runtime_id == "uuid-2"
        assert not hasattr(rt, "unknown_field")

    def test_from_api_maps_provider_to_cloud(self):
        data = {"runtime_id": "uuid-p", "status": "running", "provider": "gcp"}
        rt = Runtime.from_api(data)
        assert rt.cloud == "gcp"
        assert "cloud" not in data

    def test_post_init_sets_internal_state(self):
        rt = Runtime(runtime_id="uuid-3", status="running")
        assert rt._client is None
        assert rt._alive is True
        assert rt._timeout_seconds is None
        assert rt._owns_client is False

    def test_require_alive_no_client_raises(self):
        rt = Runtime(runtime_id="uuid-4", status="running")
        with pytest.raises(RuntimeError, match="Client not initialized"):
            rt._require_alive()

    def test_require_alive_terminated_raises(self):
        rt = Runtime(runtime_id="uuid-5", status="running")
        rt._alive = False
        with pytest.raises(RuntimeError, match="terminated"):
            rt._require_alive()

    def test_known_fields_constant(self):
        from gravixlayer.types.runtime import _RUNTIME_KNOWN_FIELDS

        assert isinstance(_RUNTIME_KNOWN_FIELDS, frozenset)
        assert "runtime_id" in _RUNTIME_KNOWN_FIELDS
        assert "status" in _RUNTIME_KNOWN_FIELDS

    def test_context_manager(self):
        rt = Runtime(runtime_id="uuid-6", status="running")
        with rt as r:
            assert r is rt

    def test_timeout_property(self):
        rt = Runtime(runtime_id="uuid-7", status="running")
        assert rt.timeout is None
        rt._timeout_seconds = 300
        assert rt.timeout == 300

    def test_show_info_prints(self, capsys):
        rt = Runtime(
            runtime_id="uuid-8",
            status="running",
            template="test-tmpl",
            cpu_count=2,
            memory_mb=512,
            started_at="2025-01-01T00:00:00Z",
            timeout_at=None,
        )
        rt.show_info()
        captured = capsys.readouterr()
        assert "uuid-8" in captured.out
        assert "test-tmpl" in captured.out
        assert "running" in captured.out


# ===================================================================
# Runtime Instance Methods (with mocked client)
# ===================================================================


class TestRuntimeInstanceMethods:
    def _make_runtime_with_client(self):
        rt = Runtime(runtime_id="12345678-1234-5678-1234-567812345678", status="running")
        mock_client = MagicMock()
        rt._client = mock_client
        return rt, mock_client

    def test_run_code_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.run_code.return_value = CodeRunResponse(
            results=[ExecutionResult(text="42")],
            logs=ExecutionLogs(),
        )
        result = rt.run_code("print(42)")
        mock_client.runtime.run_code.assert_called_once_with(
            rt.runtime_id,
            code="print(42)",
            language="python",
            context_id=None,
            environment=None,
            timeout=None,
            on_stdout=None,
            on_stderr=None,
            on_result=None,
            on_error=None,
        )
        assert isinstance(result, Execution)
        assert result.text == "42"

    def test_run_cmd_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.run_cmd.return_value = CommandRunResponse(
            stdout="output", stderr="", exit_code=0, duration_ms=10, success=True
        )
        result = rt.run_cmd("ls -la")
        mock_client.runtime.run_cmd.assert_called_once_with(
            rt.runtime_id,
            command="ls -la",
            args=[],
            working_dir=None,
            timeout=None,
            on_stdout=None,
            on_stderr=None,
            on_exit=None,
            environment=None,
            background=False,
            on_error=None,
        )
        assert isinstance(result, Execution)
        assert result.stdout == "output"

    def test_run_cmd_background_returns_handle(self):
        rt, mock_client = self._make_runtime_with_client()
        handle = MagicMock()
        mock_client.runtime.run_cmd.return_value = handle
        assert rt.run_cmd("sleep", background=True) is handle
        on_error = MagicMock()
        assert rt.run_command("sleep", background=True, on_error=on_error) is handle
        assert mock_client.runtime.run_cmd.call_args.kwargs["on_error"] is on_error

    def test_command_list_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.command.list.return_value = []
        assert rt.command.list() == []
        mock_client.runtime.command.list.assert_called_once_with(rt.runtime_id)

    def test_run_command_is_alias(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.run_cmd.return_value = CommandRunResponse(
            stdout="ok", stderr="", exit_code=0, duration_ms=5, success=True
        )
        result = rt.run_command("echo hi")
        assert isinstance(result, Execution)

    def test_file_write_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        rt.file.write("/tmp/test.py", "print('hello')")
        mock_client.runtime.file.write.assert_called_once_with(rt.runtime_id, "/tmp/test.py", "print('hello')")

    def test_file_read_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.file.read.return_value = FileReadResponse(content="hello world")
        result = rt.file.read("/tmp/test.txt")
        assert result.content == "hello world"

    def test_file_list_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.file.list.return_value = FileListResponse(
            files=[FileInfo(name="file.py", size=100, is_dir=False)]
        )
        listing = rt.file.list()
        assert len(listing.files) == 1
        assert listing.files[0].name == "file.py"

    def test_file_delete_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        rt.file.delete("/tmp/test.py")
        mock_client.runtime.file.delete.assert_called_once()

    def test_kill_marks_not_alive(self):
        rt, mock_client = self._make_runtime_with_client()
        rt.kill()
        assert rt._alive is False
        mock_client.runtime.kill.assert_called_once_with(rt.runtime_id)

    def test_kill_when_already_dead(self):
        rt, mock_client = self._make_runtime_with_client()
        rt._alive = False
        rt.kill()
        mock_client.runtime.kill.assert_not_called()

    def test_is_alive_true(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.get.return_value = Runtime(runtime_id=rt.runtime_id, status="running")
        assert rt.is_alive() is True

    def test_is_alive_false_when_stopped(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.get.return_value = Runtime(runtime_id=rt.runtime_id, status="stopped")
        assert rt.is_alive() is False

    def test_is_alive_false_on_error(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.get.side_effect = Exception("connection lost")
        assert rt.is_alive() is False
        assert rt._alive is False

    def test_enable_ssh_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.enable_ssh.return_value = SSHInfo(
            runtime_id=rt.runtime_id, enabled=True, port=22, username="user", connect_cmd="ssh user@host"
        )
        info = rt.enable_ssh()
        assert info.enabled is True

    def test_disable_ssh_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        rt.disable_ssh()
        mock_client.runtime.disable_ssh.assert_called_once()

    def test_ssh_status_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.ssh_status.return_value = SSHStatus(
            runtime_id=rt.runtime_id, enabled=True, port=22, username="user", daemon_running=True
        )
        status = rt.ssh_status()
        assert status.daemon_running is True

    def test_pause_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        rt.pause()
        mock_client.runtime.pause.assert_called_once_with(rt.runtime_id)

    def test_resume_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        rt.resume()
        mock_client.runtime.resume.assert_called_once_with(rt.runtime_id)

    def test_file_upload_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.file.upload.return_value = WriteResult(path="/tmp/f.py", name="f.py", type="file")
        result = rt.file.upload("/tmp/f.py", "content")
        assert result.path == "/tmp/f.py"

    def test_file_write_many_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        entries = [WriteEntry(path="/tmp/a.py", data="code")]
        mock_client.runtime.file.write_many.return_value = WriteFilesResponse(
            files=[WriteResult(path="/tmp/a.py", name="a.py", type="file")],
            partial_failure=False,
        )
        resp = rt.file.write_many(entries)
        assert len(resp.files) == 1

    def test_run_code_forwards_context_id(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.run_code.return_value = CodeRunResponse(
            results=[ExecutionResult(text="42")],
            logs=ExecutionLogs(),
        )
        result = rt.run_code(
            "print(x)",
            context_id="ctx-1",
            environment={"A": "1"},
            timeout=12,
        )
        mock_client.runtime.run_code.assert_called_once_with(
            rt.runtime_id,
            code="print(x)",
            language="python",
            context_id="ctx-1",
            environment={"A": "1"},
            timeout=12,
            on_stdout=None,
            on_stderr=None,
            on_result=None,
            on_error=None,
        )
        assert isinstance(result, Execution)

    def test_create_builds_its_client_in_the_default_placement(self):
        with patch("gravixlayer.client.GravixLayer") as client_cls:
            client_cls.return_value.runtime.create.return_value = Runtime(
                runtime_id="uuid-d", status="running", cloud="gravix", region="us-central-1"
            )
            rt = Runtime.create(api_key="k")
        # Placement-less construction: neither dimension is passed, so the
        # client keeps the well-known endpoint, creates carry neither key,
        # and the server resolves the placement default.
        client_cls.assert_called_once_with(api_key="k", base_url=None, cloud=None, region=None)
        assert (rt.cloud, rt.region) == ("gravix", "us-central-1")

    def test_create_regionless_hits_the_well_known_endpoint_without_region(self):
        import json as jsonlib

        import respx
        import httpx
        from tests.utils import make_runtime_response

        with respx.mock(assert_all_called=True) as router:
            route = router.post("https://api.gravixlayer.ai/v1/agents/runtime").mock(
                return_value=httpx.Response(200, json=make_runtime_response())
            )
            rt = Runtime.create(api_key="k", wait=False)
        assert route.called, "the regionless create must hit the well-known endpoint"
        body = jsonlib.loads(route.calls[0].request.content)
        assert "region" not in body, body
        assert rt.runtime_id

    def test_create_with_region_hits_the_derived_endpoint_and_carries_region(self):
        import json as jsonlib

        import respx
        import httpx
        from tests.utils import make_runtime_response

        with respx.mock(assert_all_called=True) as router:
            route = router.post("https://api.eu-west-1.gravixlayer.ai/v1/agents/runtime").mock(
                return_value=httpx.Response(200, json=make_runtime_response())
            )
            Runtime.create(api_key="k", region="eu-west-1", wait=False)
        assert route.called, "the regional create must hit the derived endpoint"
        body = jsonlib.loads(route.calls[0].request.content)
        assert body.get("region") == "eu-west-1", body

    def test_create_passes_a_supplied_region_through(self):
        with patch("gravixlayer.client.GravixLayer") as client_cls:
            client_cls.return_value.runtime.create.return_value = Runtime(
                runtime_id="uuid-e", status="running", cloud="gravix", region="eu-west-1"
            )
            Runtime.create(api_key="k", region="eu-west-1")
        client_cls.assert_called_once_with(api_key="k", base_url=None, cloud=None, region="eu-west-1")

    def test_create_context_delegates(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.create_context.return_value = CodeContext(
            context_id="ctx-1", language="python", cwd="/workspace"
        )
        ctx = rt.create_context(language="javascript", cwd="/app")
        mock_client.runtime.create_context.assert_called_once_with(rt.runtime_id, language="javascript", cwd="/app")
        assert ctx.context_id == "ctx-1"

    def test_get_and_delete_context_delegate(self):
        rt, mock_client = self._make_runtime_with_client()
        mock_client.runtime.get_context.return_value = CodeContext(
            context_id="ctx-1", language="python", cwd="/workspace"
        )
        mock_client.runtime.delete_context.return_value = CodeContextDeleteResponse(
            message="Deleted", context_id="ctx-1"
        )
        assert rt.get_context("ctx-1").language == "python"
        assert rt.delete_context("ctx-1").message == "Deleted"


# ===================================================================
# Execution Wrapper
# ===================================================================


class TestExecution:
    def test_code_execution_properties(self):
        code_resp = CodeRunResponse(
            results=[ExecutionResult(text="42")],
            logs=ExecutionLogs(stdout=["42"], stderr=[]),
            error=None,
        )
        ex = Execution(code_resp)
        assert ex.text == "42"
        assert ex.stdout == "42"
        assert ex.stderr == ""
        assert ex.exit_code == 0
        assert ex.success is True
        assert ex.error is None
        assert len(ex.results) == 1
        assert ex.duration_ms == 0
        assert "code" in repr(ex)

    def test_command_execution_properties(self):
        cmd_resp = CommandRunResponse(
            stdout="hello\nworld",
            stderr="warn",
            exit_code=0,
            duration_ms=150,
            success=True,
        )
        ex = Execution(cmd_resp)
        assert ex.text == "hello\nworld"
        assert ex.stdout == "hello\nworld"
        assert ex.stderr == "warn"
        assert ex.exit_code == 0
        assert ex.success is True
        assert ex.duration_ms == 150
        assert ex.results == []
        assert "command" in repr(ex)

    def test_failed_command(self):
        cmd_resp = CommandRunResponse(
            stdout="", stderr="error: not found", exit_code=1, duration_ms=5, success=False, error="command not found"
        )
        ex = Execution(cmd_resp)
        assert ex.success is False
        assert ex.exit_code == 1
        assert ex.error == "command not found"

    def test_code_with_error(self):
        code_resp = CodeRunResponse(
            results=[],
            logs=ExecutionLogs(stdout=[], stderr=["Traceback..."]),
            error=ExecutionError(name="NameError", value="x is not defined", traceback="..."),
        )
        ex = Execution(code_resp)
        assert ex.success is False
        assert ex.error.name == "NameError"

    def test_logs_dict_for_code(self):
        code_resp = CodeRunResponse(
            results=[],
            logs=ExecutionLogs(stdout=["line1", "line2"], stderr=["err1"]),
        )
        ex = Execution(code_resp)
        logs = ex.logs
        assert logs["stdout"] == ["line1", "line2"]
        assert logs["stderr"] == ["err1"]

    def test_logs_dict_for_command(self):
        cmd_resp = CommandRunResponse(
            stdout="line1\nline2",
            stderr="err",
            exit_code=0,
            duration_ms=10,
            success=True,
        )
        ex = Execution(cmd_resp)
        logs = ex.logs
        assert "line1" in logs["stdout"]
        assert "line2" in logs["stdout"]


# ===================================================================
# CodeRunResponse
# ===================================================================


class TestCodeRunResponse:
    def test_from_api_full(self):
        data = {
            "results": [{"text": "hello", "html": "<p>hello</p>"}],
            "logs": {"stdout": ["hello"], "stderr": []},
            "error": None,
        }
        resp = CodeRunResponse.from_api(data)
        assert resp.text == "hello"
        assert resp.success is True
        assert resp.results[0].html == "<p>hello</p>"

    def test_from_api_with_error_dict(self):
        data = {
            "results": [],
            "logs": {"stdout": [], "stderr": ["error"]},
            "error": {"name": "ValueError", "value": "bad", "traceback": "tb"},
        }
        resp = CodeRunResponse.from_api(data)
        assert resp.success is False
        assert resp.error.name == "ValueError"

    def test_from_api_with_error_string(self):
        data = {
            "results": [],
            "logs": {},
            "error": "something went wrong",
        }
        resp = CodeRunResponse.from_api(data)
        assert resp.success is False
        assert resp.error.value == "something went wrong"

    def test_from_api_missing_fields(self):
        data = {}
        resp = CodeRunResponse.from_api(data)
        assert resp.results == []
        assert resp.logs.stdout == []
        assert resp.error is None

    def test_text_prefers_the_value_the_cell_evaluated_to(self):
        # A cell that prints and then evaluates something reports both, in
        # order. The value it ended on is the one callers mean by "the result".
        resp = CodeRunResponse(
            results=[ExecutionResult(text="printed"), ExecutionResult(text="42")],
            logs=ExecutionLogs(stdout=["printed", "42"]),
        )
        assert resp.text == "42"

    def test_text_falls_back_to_stdout(self):
        resp = CodeRunResponse(results=[], logs=ExecutionLogs(stdout=["a", "b"]))
        assert resp.text == "a\nb"

    def test_stdout_text_property(self):
        resp = CodeRunResponse(
            results=[],
            logs=ExecutionLogs(stdout=["a", "b", "c"]),
        )
        assert resp.stdout_text == "a\nb\nc"

    def test_stderr_text_property(self):
        resp = CodeRunResponse(
            results=[],
            logs=ExecutionLogs(stderr=["err1", "err2"]),
        )
        assert resp.stderr_text == "err1\nerr2"

    def test_text_property_prefers_result(self):
        resp = CodeRunResponse(
            results=[ExecutionResult(text="from_result")],
            logs=ExecutionLogs(stdout=["from_stdout"]),
        )
        assert resp.text == "from_result"

    def test_text_property_fallback_to_stdout(self):
        resp = CodeRunResponse(
            results=[ExecutionResult(text="")],
            logs=ExecutionLogs(stdout=["fallback"]),
        )
        assert resp.text == "fallback"


class TestCommandRunResponse:
    def test_from_api_ignores_unknown_fields(self):
        resp = CommandRunResponse.from_api(
            {
                "stdout": "out",
                "stderr": "",
                "exit_code": 0,
                "duration_ms": 3,
                "success": True,
                "pid": 99,
            }
        )
        assert resp.stdout == "out"
        assert resp.duration_ms == 3
        assert resp.timed_out is False
        assert not hasattr(resp, "pid")

    def test_from_api_defaults_missing_fields(self):
        from gravixlayer.types.runtime import CommandInfo

        resp = CommandRunResponse.from_api({"exit_code": 7})
        assert resp.stdout == ""
        assert resp.duration_ms == 0
        assert resp.success is False
        assert resp.timed_out is False
        info = CommandInfo.from_api({"pid": 3, "status": "running"})
        assert info.exit_code is None
        assert info.args == []
        assert info.timed_out is False
        execution = Execution(
            CommandRunResponse(stdout="", stderr="", exit_code=124, duration_ms=1, success=False, timed_out=True)
        )
        assert execution.timed_out is True


# ===================================================================
# Supporting Dataclasses
# ===================================================================


class TestSupportingTypes:
    def test_runtime_list(self):
        rl = RuntimeList(runtimes=[], total=0)
        assert rl.total == 0

    def test_runtime_metrics(self):
        m = RuntimeMetrics(cpu_usage=50.0, memory_usage=256.0, memory_total=512.0)
        assert m.cpu_usage == 50.0

    def test_runtime_timeout(self):
        t = RuntimeTimeout(timeout=300)
        assert t.timeout == 300

    def test_runtime_timeout_response(self):
        r = RuntimeTimeoutResponse(message="Timeout updated", timeout=300, timeout_at="2025-01-01T01:00:00Z")
        assert r.message == "Timeout updated"

    def test_runtime_web_service(self):
        h = RuntimeWebService.from_api(
            {
                "runtime_id": "uuid-1",
                "port": 8080,
                "url": "https://8080-uuid.service.gravixlayer.ai",
                "web_url": "https://8080-uuid.service.gravixlayer.ai",
                "browser_url": "https://8080-uuid.service.gravixlayer.ai/",
                "service_url": "https://8080-uuid.service.gravixlayer.ai/",
                "expires_at": "2026-07-18T12:00:00Z",
                "is_public": False,
            }
        )
        assert h.url.startswith("https://")
        assert h.port == 8080

    def test_runtime_kill_response(self):
        k = RuntimeKillResponse(message="Terminated", runtime_id="uuid-1")
        assert k.message == "Terminated"

    def test_ssh_info(self):
        info = SSHInfo(
            runtime_id="uuid-1",
            enabled=True,
            port=22,
            username="user",
            connect_cmd="ssh user@host",
            private_key="key-data",
            public_key="pub-data",
        )
        assert info.private_key == "key-data"

    def test_ssh_status(self):
        s = SSHStatus(runtime_id="uuid-1", enabled=True, port=22, username="user", daemon_running=True)
        assert s.daemon_running is True

    def test_file_read_response(self):
        r = FileReadResponse(content="file contents", path="/tmp/f.txt", size=13)
        assert r.content == "file contents"

    def test_file_write_response(self):
        r = FileWriteResponse(message="Written", path="/tmp/f.txt", bytes_written=5)
        assert r.bytes_written == 5

    def test_file_info(self):
        f = FileInfo(name="test.py", size=1024, is_dir=False, modified_at="2025-01-01", mode="0644")
        assert f.name == "test.py"
        assert f.is_dir is False

    def test_directory_create_response(self):
        r = DirectoryCreateResponse(message="Created", path="/tmp/newdir")
        assert r.path == "/tmp/newdir"

    def test_file_upload_response(self):
        r = FileUploadResponse(message="Uploaded", path="/tmp/f.bin", size=2048)
        assert r.size == 2048

    def test_write_entry(self):
        e = WriteEntry(path="/tmp/f.py", data="code", mode=0o755)
        assert e.mode == 0o755

    def test_write_result(self):
        r = WriteResult(path="/tmp/f.py", name="f.py", type="file", size=100)
        assert r.error is None

    def test_write_result_with_error(self):
        r = WriteResult(path="/tmp/f.py", name="f.py", type="file", error="permission denied")
        assert r.error == "permission denied"

    def test_write_files_response(self):
        r = WriteFilesResponse(
            files=[WriteResult(path="/tmp/a", name="a", type="file")],
            partial_failure=False,
        )
        assert len(r.files) == 1
        assert r.partial_failure is False

    def test_code_context(self):
        c = CodeContext(context_id="ctx-1", language="python", cwd="/workspace")
        assert c.context_id == "ctx-1"

    def test_code_context_delete_response(self):
        r = CodeContextDeleteResponse(message="Deleted", context_id="ctx-1")
        assert r.context_id == "ctx-1"

    def test_template(self):
        t = Template(
            id="tmpl-1",
            name="python-v1",
            description="Python template",
            vcpu_count=2,
            memory_mb=512,
            disk_size_mb=4096,
            visibility="public",
            created_at="2025-01-01",
            updated_at="2025-01-01",
        )
        assert t.name == "python-v1"

    def test_template_list(self):
        tl = TemplateList(templates=[], limit=100, offset=0)
        assert tl.limit == 100


class TestRuntimeBrowserBoundWaveMethods:
    """Bound browser handle delegates the wave surfaces — the ergonomic
    ``runtime.browser.*`` pattern must reach every shipped feature."""

    def _make(self):
        rt = Runtime(runtime_id="12345678-1234-5678-1234-567812345678", status="running")
        mock_client = MagicMock()
        rt._client = mock_client
        return rt, mock_client

    def test_fill_form_delegates(self):
        rt, mc = self._make()
        fields = [{"target": {"by": "css", "value": "#e"}, "text": "ops@example.com"}]
        rt.browser.fill_form("b1", fields, idempotency_key="form-1", wait=False)
        mc.runtime.browser.fill_form.assert_called_once_with(
            rt.runtime_id,
            "b1",
            fields,
            target_id="",
            settle=True,
            settle_timeout_ms=0,
            target_timeout_ms=0,
            idempotency_key="form-1",
            wait=False,
        )

    def test_fetch_delegates(self):
        rt, mc = self._make()
        rt.browser.fetch("b1", "https://example.com/api", max_bytes=1000, disable_cache=True)
        mc.runtime.browser.fetch.assert_called_once_with(
            rt.runtime_id,
            "b1",
            "https://example.com/api",
            target_id="",
            timeout_ms=0,
            max_bytes=1000,
            disable_cache=True,
        )

    def test_pause_rules_delegates(self):
        rt, mc = self._make()
        rules = [{"kind": "captcha"}, {"kind": "url", "pattern": "/checkout"}]
        rt.browser.pause_rules("b1", rules)
        mc.runtime.browser.pause_rules.assert_called_once_with(rt.runtime_id, "b1", rules)

    def test_captcha_solve_delegates(self):
        rt, mc = self._make()
        rt.browser.captcha_solve("b1", "tok-1", target_id="t1")
        mc.runtime.browser.captcha_solve.assert_called_once_with(rt.runtime_id, "b1", "tok-1", target_id="t1")

    def test_wait_control_delegates(self):
        rt, mc = self._make()
        rt.browser.wait_control("b1", "shared", timeout_ms=60_000)
        mc.runtime.browser.wait_control.assert_called_once_with(rt.runtime_id, "b1", "shared", timeout_ms=60_000)

    def test_action_status_delegates(self):
        rt, mc = self._make()
        rt.browser.action_status("b1", "op-1", wait_ms=5000)
        mc.runtime.browser.action_status.assert_called_once_with(rt.runtime_id, "b1", "op-1", wait_ms=5000)

    def test_action_cancel_delegates(self):
        rt, mc = self._make()
        rt.browser.action_cancel("b1", "op-1", grace_ms=2000)
        mc.runtime.browser.action_cancel.assert_called_once_with(rt.runtime_id, "b1", "op-1", grace_ms=2000)

    def test_bidi_endpoint_delegates(self):
        rt, mc = self._make()
        rt.browser.bidi_endpoint("b1", port=9222)
        mc.runtime.browser.bidi_endpoint.assert_called_once_with(rt.runtime_id, "b1", port=9222, token="")

    def test_bidi_endpoint_stop_delegates(self):
        rt, mc = self._make()
        rt.browser.bidi_endpoint_stop("b1")
        mc.runtime.browser.bidi_endpoint_stop.assert_called_once_with(rt.runtime_id, "b1")

    def test_open_forwards_hardening_and_persona_options(self):
        rt, mc = self._make()
        rt.browser.open(
            url="https://example.com",
            stealth=True,
            allowed_domains="example.com",
            metadata={"team": "qa"},
            persona="seed-1",
            block_resources=["image"],
            sign_agent_url="https://keys.example.com",
            sign_key_seed="seed",
            captcha_policy="handoff",
            ignore_cert_errors=True,
        )
        mc.runtime.browser.open.assert_called_once_with(
            rt.runtime_id,
            engine="chromium",
            headless=False,
            profile_dir="",
            args=None,
            url="https://example.com",
            captcha_policy="handoff",
            fingerprint=None,
            block_resources=["image"],
            sign_agent_url="https://keys.example.com",
            sign_key_seed="seed",
            persona="seed-1",
            captcha_solver=None,
            stealth=True,
            allowed_domains="example.com",
            ignore_cert_errors=True,
            metadata={"team": "qa"},
        )
