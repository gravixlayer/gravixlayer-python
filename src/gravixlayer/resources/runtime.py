"""
Runtime API resource for synchronous client
"""

import json
import threading
from typing import Any, Dict, Iterator, List, Literal, Optional, Union, overload

import httpx

from .. import telemetry
from .._resource_utils import (
    build_list_endpoint,
    iter_sse_payloads,
    normalize_runtime_api_payload,
    parse_paginated_items,
    parse_total_items,
    sandbox_lifetime_seconds,
)
from ..types.exceptions import GravixLayerConnectionError
from ..types.snapshots import ForkResponse, _parse_fork_response
from ..types.runtime import (
    Runtime,
    RuntimeList,
    RuntimeLiveMetrics,
    RuntimeMetrics,
    RuntimeIdleResponse,
    RuntimeTimeoutResponse,
    SSHInfo,
    SSHStatus,
    CommandRunResponse,
    CodeRunResponse,
    CodeContext,
    CodeContextDeleteResponse,
    ExecutionError,
    ExecutionLogs,
    ExecutionResult,
    Template,
    TemplateList,
    RuntimeKillResponse,
    _validate_runtime_id,
    _LIVE_METRICS_FIELDS,
    _METRICS_FIELDS,
    _RUNTIME_DEFAULTS,
)

from .runtime_command import (
    CommandHandle,
    RuntimeCommandResource,
    _STREAM_HEADERS,
    command_request_timeout,
    fold_command_sse,
    iter_command_events,
    open_background_handle,
    stream_timeout,
)
from .runtime_git import RuntimeGitResource
from .runtime_files import RuntimeFileResource
from .runtime_pty import RuntimePtyResource
from .runtime_service import RuntimeServiceResource
from .runtime_desktop import RuntimeDesktopResource
from .runtime_browser import RuntimeBrowserResource

# Timeout for restoring a runtime from a snapshot (3 minutes).
_SNAPSHOT_RESTORE_TIMEOUT = httpx.Timeout(180.0)
# Fork captures the parent once, then starts every child — same ceiling as a
# snapshot capture plus bounded-parallel child creates.
_FORK_TIMEOUT = httpx.Timeout(600.0)


class Runtimes:
    """Runtimes resource for synchronous client"""

    def __init__(self, client):
        self.client = client
        self._git_resource: Optional["RuntimeGitResource"] = None
        self._file_resource: Optional[RuntimeFileResource] = None
        self._pty_resource: Optional[RuntimePtyResource] = None
        self._service_resource: Optional[RuntimeServiceResource] = None
        self._command_resource: Optional[RuntimeCommandResource] = None
        self._desktop_resource: Optional[RuntimeDesktopResource] = None
        self._browser_resource: Optional[RuntimeBrowserResource] = None
        self._mounts_resource: Optional["RuntimeMounts"] = None

    @property
    def file(self) -> RuntimeFileResource:
        """Filesystem operations: ``read``, ``write``, ``delete``, ``list``, ``upload``, ``write_many``, …"""
        if self._file_resource is None:
            self._file_resource = RuntimeFileResource(self)
        return self._file_resource

    @property
    def pty(self) -> RuntimePtyResource:
        """Programmatic PTY sessions: ``create``, ``send_input``, ``stream``, ``kill``, …"""
        if self._pty_resource is None:
            self._pty_resource = RuntimePtyResource(self)
        return self._pty_resource

    @property
    def desktop(self) -> RuntimeDesktopResource:
        """Desktop: ``screenshot``, mouse, keyboard, ``view``, windows, apps,
        clipboard, ``act`` — plus session components (``components``,
        ``start_component``/``stop_component``/``restart_component``, ``logs``)."""
        if self._desktop_resource is None:
            self._desktop_resource = RuntimeDesktopResource(self)
        return self._desktop_resource

    @property
    def browser(self) -> RuntimeBrowserResource:
        """Browser plane: ``open``, ``navigate``, ``snapshot``, element actions, ``pdf``, ``downloads``."""
        if self._browser_resource is None:
            self._browser_resource = RuntimeBrowserResource(self)
        return self._browser_resource

    @property
    def git(self) -> "RuntimeGitResource":
        """Git operations: ``client.runtime.git.clone(...)``, ``.pull``, etc."""
        if self._git_resource is None:
            self._git_resource = RuntimeGitResource(self)
        return self._git_resource

    @property
    def mounts(self) -> "RuntimeMounts":
        """Storage mounts: ``attach``, ``list``, ``detach`` on a runtime."""
        if self._mounts_resource is None:
            from .storage import RuntimeMounts

            self._mounts_resource = RuntimeMounts(self.client)
        return self._mounts_resource

    @property
    def service(self) -> RuntimeServiceResource:
        """Web services on ``*.service.gravixlayer.ai``."""
        if self._service_resource is None:
            self._service_resource = RuntimeServiceResource(self)
        return self._service_resource

    @property
    def command(self) -> RuntimeCommandResource:
        """Background commands: ``list``, ``get``, ``connect``, ``kill``."""
        if self._command_resource is None:
            self._command_resource = RuntimeCommandResource(self)
        return self._command_resource

    def _make_agents_request(self, method: str, endpoint: str, data: Optional[Dict[str, Any]] = None, **kwargs):
        """Make a request to the agents API (/v1/agents/...)"""
        return self.client._make_request(method, endpoint, data, _service="v1/agents", **kwargs)

    @staticmethod
    def _apply_defaults(data: Dict[str, Any], template: Optional[str] = None) -> Dict[str, Any]:
        """Fill in missing runtime fields with safe defaults."""
        normalize_runtime_api_payload(data)
        for key, default in _RUNTIME_DEFAULTS.items():
            if data.get(key) is None:
                data[key] = default
        if template and not data.get("template"):
            data["template"] = template
        return data

    # Runtime Lifecycle Methods

    def create(
        self,
        cloud: Optional[str] = None,
        region: Optional[str] = None,
        template: Optional[str] = "base-small",
        timeout: Optional[int] = None,
        env_vars: Optional[Dict[str, str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        internet_access: Optional[bool] = None,
        agent_id: Optional[str] = None,
        providers: Optional[List[str]] = None,
        network_policy_ids: Optional[List[str]] = None,
        mounts: Optional[List[Dict[str, Any]]] = None,
        provider: Optional[str] = None,
        snapshot: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        wait: Optional[bool] = None,
        mcp: Optional[Dict[str, Any]] = None,
        auto_pause: Optional[bool] = None,
        idle_pause_seconds: Optional[int] = None,
    ) -> Runtime:
        """Create a new runtime instance.

        Args:
            cloud: Cloud for placement (falls back to client.cloud if set;
                omitted entirely otherwise — the server resolves the default)
            region: Cloud region (falls back to client.region if not set)
            template: Template name or ID to use. Ignored when ``snapshot`` is set
                unless a non-default template is also passed (then ValueError).
            timeout: Runtime timeout in seconds (default: None = no timeout)
            timeout_seconds: Same lifetime in seconds. Use this or ``timeout``.
            env_vars: Environment variables for the runtime. Pass ``{}`` to set an
                explicit empty map (distinct from omitting the field).
            metadata: Metadata tags for the runtime
            internet_access: Whether to allow internet access (default: None = server default)
            agent_id: Removed — the API rejects ``agent_id`` on create. Attach MCP
                servers via the ``mcp`` attach spec instead; passing it raises
                ``ValueError`` instead of a server 400.
            providers: Optional secret provider IDs to attach at creation;
                their secrets are injected into the sandbox environment (never
                persisted decrypted by the platform).
            network_policy_ids: Optional network policy IDs to attach at creation
                (the system default is always attached).
            mounts: Optional storage mounts to attach at boot — dicts like
                ``{"kind": "bucket", "path": "/mnt/data", "mode": "rw",
                  "bucket": "<id-or-name>"}`` or ``{"kind": "git", "path": ...,
                  "url": "https://..."}``. At most 8; paths must be absolute
                and non-nesting. A mount is required by default — a failed
                attach fails the create; ``"required": False`` tolerates it.
            provider: Deprecated alias for ``cloud``.
            snapshot: Snapshot name or UUID. Mutually exclusive with an explicit
                ``template`` other than the default ``base-small``.
            wait: When False the API acknowledges creation immediately and the
                runtime boots asynchronously — the response reports status
                ``creating`` until provisioning finishes. Defaults to server
                behaviour (wait for boot).
            mcp: MCP servers to attach at boot, passed through verbatim, e.g.
                ``{"servers": [{"server": "my-server", "allow": ["*"]}]}``.
        """
        if provider is not None and cloud is None:
            cloud = provider
        resolved_cloud = (cloud or self.client.cloud).strip()
        resolved_region = region or self.client.region
        if snapshot and template not in (None, "base-small"):
            raise ValueError("template and snapshot are mutually exclusive")

        data: Dict[str, Any] = {}
        # Cloud and region share one contract: carried only when the caller
        # chose one — the endpoint and the body then agree by construction.
        # Unset, the server resolves the platform default placement: the
        # default lives in one place and the client never hardcodes it.
        if resolved_cloud:
            data["cloud"] = resolved_cloud
        if resolved_region:
            data["region"] = resolved_region
        if snapshot:
            data["snapshot"] = snapshot
        else:
            data["template"] = template or "base-small"
        lifetime = sandbox_lifetime_seconds(timeout, timeout_seconds)
        if lifetime is not None:
            data["timeout"] = lifetime
        if env_vars is not None:
            data["env_vars"] = env_vars
        if metadata is not None:
            data["metadata"] = metadata
        if internet_access is not None:
            data["internet_access"] = internet_access
        if agent_id is not None:
            raise ValueError(
                "agent_id was removed from runtime create — attach MCP servers via the "
                "'mcp' attach spec instead"
            )
        if providers is not None:
            data["providers"] = providers
        if network_policy_ids is not None:
            data["network_policy_ids"] = network_policy_ids
        if mounts is not None:
            if len(mounts) > 8:
                raise ValueError(f"at most 8 mounts per runtime, got {len(mounts)}")
            from ..types.storage import build_mount_spec

            data["mounts"] = [build_mount_spec(m) for m in mounts]
        if wait is not None:
            data["wait"] = wait
        if mcp is not None:
            data["mcp"] = mcp
        if auto_pause is not None:
            data["auto_pause"] = auto_pause
        if idle_pause_seconds is not None:
            data["idle_pause_seconds"] = idle_pause_seconds

        with telemetry.runtime_span("create", "") as span:
            if snapshot:
                response = self._make_agents_request(
                    "POST", "runtime", data, timeout=_SNAPSHOT_RESTORE_TIMEOUT
                )
            else:
                response = self._make_agents_request("POST", "runtime", data)
            result = self._apply_defaults(response.json(), template=template)
            rt = Runtime.from_api(result)
            rt._client = self.client
            if span is not None:
                rid = getattr(rt, "runtime_id", None) or ""
                if rid:
                    span.set_attribute(telemetry.ATTR_RUNTIME_ID, rid)
                telemetry.record_outputs(
                    span,
                    {
                        "runtime_id": rid,
                        "status": getattr(rt, "status", None),
                        "template": getattr(rt, "template", template),
                    },
                )
            return rt

    def list(self, limit: Optional[int] = 100, offset: Optional[int] = 0) -> RuntimeList:
        """List all runtimes"""
        endpoint = build_list_endpoint("runtime", limit=limit, offset=offset)
        response = self._make_agents_request("GET", endpoint)
        result = response.json()

        runtimes_list, total = parse_total_items(
            result,
            "runtimes",
            lambda s: Runtime.from_api(self._apply_defaults(s)),
        )
        for runtime_obj in runtimes_list:
            runtime_obj._client = self.client
        return RuntimeList(runtimes=runtimes_list, total=total)

    def get(self, runtime_id: str) -> Runtime:
        """Get detailed information about a specific runtime."""
        _validate_runtime_id(runtime_id)
        response = self._make_agents_request("GET", f"runtime/{runtime_id}")
        result = self._apply_defaults(response.json())
        rt = Runtime.from_api(result)
        rt._client = self.client
        return rt

    def kill(self, runtime_id: str) -> RuntimeKillResponse:
        """Terminate a running runtime immediately."""
        _validate_runtime_id(runtime_id)
        with telemetry.runtime_span("kill", runtime_id) as span:
            response = self._make_agents_request("DELETE", f"runtime/{runtime_id}")
            result = response.json()
            body_rid = result.get("runtime_id")
            message = result.get("message")
            killed = RuntimeKillResponse(
                message="" if message is None else str(message),
                runtime_id=runtime_id if body_rid is None else body_rid,
            )
            if span is not None:
                telemetry.record_outputs(
                    span,
                    {
                        "runtime_id": killed.runtime_id,
                        "message": getattr(killed, "message", None),
                    },
                )
            return killed

    def connect(self, runtime_id: str) -> Dict[str, Any]:
        """Connect to an existing runtime.

        Args:
            runtime_id: Target runtime ID.

        Returns:
            Dict with runtime_id, status, domain, and message.
        """
        _validate_runtime_id(runtime_id)
        response = self._make_agents_request("POST", f"runtime/{runtime_id}/connect")
        return response.json()

    # Runtime Configuration Methods

    def set_timeout(self, runtime_id: str, timeout: int) -> RuntimeTimeoutResponse:
        """Update the timeout for a running runtime."""
        _validate_runtime_id(runtime_id)
        data = {"timeout": timeout}
        response = self._make_agents_request("POST", f"runtime/{runtime_id}/timeout", data)
        result = response.json()
        return RuntimeTimeoutResponse(**result)

    def set_idle_config(
        self,
        runtime_id: str,
        auto_pause: Optional[bool] = None,
        idle_pause_seconds: Optional[int] = None,
    ) -> "RuntimeIdleResponse":
        """Update idle auto-pause configuration for a running runtime.

        At least one field is required — an empty update raises ``ValueError``
        client-side rather than round-tripping a guaranteed 400. An unset
        field keeps its current value. ``idle_pause_seconds`` is bounded
        300–43200 by the server; opting out with ``auto_pause=False`` stops
        sweep eligibility on the next cycle.
        """
        _validate_runtime_id(runtime_id)
        if auto_pause is None and idle_pause_seconds is None:
            raise ValueError("at least one of auto_pause or idle_pause_seconds is required")
        data: Dict[str, Any] = {}
        if auto_pause is not None:
            data["auto_pause"] = auto_pause
        if idle_pause_seconds is not None:
            data["idle_pause_seconds"] = idle_pause_seconds
        response = self._make_agents_request("POST", f"runtime/{runtime_id}/idle", data)
        result = response.json()
        return RuntimeIdleResponse(**result)

    def get_metrics(self, runtime_id: str) -> RuntimeMetrics:
        """Get current resource usage metrics for a runtime."""
        _validate_runtime_id(runtime_id)
        response = self._make_agents_request("GET", f"runtime/{runtime_id}/metrics")
        result = response.json()
        return RuntimeMetrics(**{k: result[k] for k in _METRICS_FIELDS if k in result})

    def get_live_metrics(self, runtime_id: str) -> RuntimeLiveMetrics:
        """Read a single point-in-time system snapshot straight from the guest.

        Unlike the metrics series this is one fresh sample: load averages,
        file-descriptor usage, process count, kernel version, and per-packet
        network counters alongside the core usage gauges.
        """
        _validate_runtime_id(runtime_id)
        response = self._make_agents_request("GET", f"runtime/{runtime_id}/metrics/live")
        result = response.json()
        return RuntimeLiveMetrics(**{k: result[k] for k in _LIVE_METRICS_FIELDS if k in result})

    # Command Execution Methods

    @overload
    def run_cmd(
        self,
        runtime_id: str,
        command: str,
        args: Optional[List[str]] = None,
        working_dir: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        on_stdout: Optional[Any] = None,
        on_stderr: Optional[Any] = None,
        on_exit: Optional[Any] = None,
        *,
        background: Literal[True],
        on_error: Optional[Any] = None,
        user: Optional[str] = None,
    ) -> CommandHandle: ...

    @overload
    def run_cmd(
        self,
        runtime_id: str,
        command: str,
        args: Optional[List[str]] = None,
        working_dir: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        on_stdout: Optional[Any] = None,
        on_stderr: Optional[Any] = None,
        on_exit: Optional[Any] = None,
        *,
        background: Literal[False] = ...,
    ) -> CommandRunResponse: ...

    def run_cmd(
        self,
        runtime_id: str,
        command: str,
        args: Optional[List[str]] = None,
        working_dir: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        on_stdout: Optional[Any] = None,
        on_stderr: Optional[Any] = None,
        on_exit: Optional[Any] = None,
        background: bool = False,
        on_error: Optional[Any] = None,
        user: Optional[str] = None,
    ) -> Union[CommandRunResponse, CommandHandle]:
        """Execute a shell command in the runtime.

        Returns a :class:`~gravixlayer.types.runtime.CommandRunResponse`. The
        :meth:`Runtime.run_cmd` helper wraps this in :class:`~gravixlayer.types.runtime.Execution`.

        Args:
            runtime_id: Target runtime ID.
            command: The command string to execute.
            args: Additional arguments.
            working_dir: Working directory.
            environment: Environment variables.
            timeout: Maximum execution time in **seconds** (converted to ms for the API).
            on_stdout: Optional callable invoked with each incremental stdout chunk
                (``str``) as the command runs. Enables streaming mode.
            on_stderr: Optional callable invoked with each incremental stderr chunk (``str``).
            on_exit: Optional callable invoked with the integer exit code once the
                command finishes.
            background: Start the command and return a handle while it keeps running.
            on_error: With ``background``, invoked with the exception if following
                the output fails. The command keeps running, and the exception is
                also kept on the handle's ``error``.
            user: Login name to run the command as (e.g. ``"root"``). Omit for
                the runtime's default identity.
        """
        _validate_runtime_id(runtime_id)
        data: Dict[str, Any] = {"command": command}
        if args is not None:
            data["args"] = args
        if working_dir is not None:
            data["working_dir"] = working_dir
        if environment is not None:
            data["environment"] = environment
        if timeout is not None:
            # Backend expects milliseconds; SDK interface uses seconds
            data["timeout"] = timeout * 1000
        if background:
            data["background"] = True
        if user is not None:
            data["user"] = user

        request_timeout = command_request_timeout(timeout)
        streaming = (
            not background
            and (on_stdout is not None or on_stderr is not None or on_exit is not None)
        )
        with telemetry.runtime_span("command.run", runtime_id) as span:
            if background:
                response = self._make_agents_request(
                    "POST", f"runtime/{runtime_id}/commands/run", data, **request_timeout
                )
                handle = open_background_handle(
                    self,
                    runtime_id,
                    response.json(),
                    command=command,
                    args=args,
                    working_dir=working_dir,
                    asynchronous=False,
                )
                if on_stdout is not None or on_stderr is not None or on_exit is not None:
                    threading.Thread(
                        target=handle._follow,
                        args=(on_stdout, on_stderr, on_exit, on_error),
                        daemon=True,
                    ).start()
                result = handle
            elif streaming:
                result = self._run_cmd_streaming(
                    runtime_id, data, on_stdout, on_stderr, on_exit, request_timeout,
                )
            else:
                response = self._make_agents_request(
                    "POST", f"runtime/{runtime_id}/commands/run", data, **request_timeout
                )
                result = CommandRunResponse.from_api(response.json())
            if span is not None and not background:
                span.set_attribute("process.exit_code", int(getattr(result, "exit_code", 0) or 0))
                telemetry.record_outputs(
                    span,
                    {
                        "exit_code": getattr(result, "exit_code", None),
                        "success": getattr(result, "success", True),
                        "stdout_preview": (getattr(result, "stdout", "") or "")[:500],
                        "stderr_preview": (getattr(result, "stderr", "") or "")[:500],
                    },
                )
                if not getattr(result, "success", True):
                    telemetry.mark_span_error(span, f"exit_code={result.exit_code}")
            return result

    def _run_cmd_streaming(
        self,
        runtime_id: str,
        data: Dict[str, Any],
        on_stdout: Optional[Any],
        on_stderr: Optional[Any],
        on_exit: Optional[Any],
        request_timeout: Dict[str, Any],
    ) -> CommandRunResponse:
        """Stream a run_cmd response as Server-Sent Events.

        Collects full stdout/stderr while also invoking the caller's callbacks
        for each incremental chunk. The returned :class:`CommandRunResponse`
        mirrors the unary response shape so callers can switch between modes
        without changing downstream code.
        """
        endpoint = f"runtime/{runtime_id}/commands/run?stream=true"
        budget = request_timeout or stream_timeout(self.client.timeout)
        response = self._make_agents_request(
            "POST", endpoint, data, stream=True, headers=_STREAM_HEADERS, **budget
        )
        try:
            return fold_command_sse(
                iter_sse_payloads(response.iter_lines()), on_stdout, on_stderr, on_exit
            )
        finally:
            response.close()

    def stream_cmd(
        self,
        runtime_id: str,
        command: str,
        args: Optional[List[str]] = None,
        working_dir: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Run a command and yield each output event as it arrives.

        The iterator ends after the ``end`` or ``error`` event. A stream that
        closes before either raises :class:`~gravixlayer.types.exceptions.GravixLayerConnectionError`.
        """
        _validate_runtime_id(runtime_id)
        data: Dict[str, Any] = {"command": command}
        if args is not None:
            data["args"] = args
        if working_dir is not None:
            data["working_dir"] = working_dir
        if environment is not None:
            data["environment"] = environment
        if timeout is not None:
            data["timeout"] = timeout * 1000
        endpoint = f"runtime/{runtime_id}/commands/run?stream=true"
        budget = command_request_timeout(timeout) or stream_timeout(self.client.timeout)
        response = self._make_agents_request(
            "POST", endpoint, data, stream=True, headers=_STREAM_HEADERS, **budget
        )
        try:
            yield from iter_command_events(iter_sse_payloads(response.iter_lines()))
        finally:
            response.close()

    # Code Execution Methods

    def run_code(
        self,
        runtime_id: str,
        code: str,
        language: Optional[str] = "python",
        context_id: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        on_stdout: Optional[Any] = None,
        on_stderr: Optional[Any] = None,
        on_result: Optional[Any] = None,
        on_error: Optional[Any] = None,
    ) -> CodeRunResponse:
        """Execute code in the runtime.

        Returns a :class:`~gravixlayer.types.runtime.CodeRunResponse` (not
        :class:`~gravixlayer.types.runtime.Execution`). Use
        ``Execution(client.runtime.run_code(...))`` if you want the unified
        wrapper used by :meth:`Runtime.run_code`.

        Passing any of the ``on_*`` callbacks switches to streaming mode, where output
        is delivered incrementally as the code runs instead of only at completion. The
        return value has the same shape in both modes.

        Args:
            runtime_id: Target runtime ID.
            code: Code to execute.
            language: Language (default: "python").
            context_id: Execution context ID for state persistence.
            environment: Environment variables.
            timeout: Maximum execution time in **seconds** (API expects seconds for code execution).
            on_stdout: Optional callable invoked with each incremental stdout chunk (``str``).
            on_stderr: Optional callable invoked with each incremental stderr chunk (``str``).
            on_result: Optional callable invoked with each
                :class:`~gravixlayer.types.runtime.ExecutionResult` as it is produced.
            on_error: Optional callable invoked with the
                :class:`~gravixlayer.types.runtime.ExecutionError` if execution raises.
        """
        _validate_runtime_id(runtime_id)
        data: Dict[str, Any] = {"code": code}
        if language is not None:
            data["language"] = language
        if context_id is not None:
            data["context_id"] = context_id
        if environment is not None:
            data["environment"] = environment
        if timeout is not None:
            data["timeout"] = timeout

        streaming = (
            on_stdout is not None
            or on_stderr is not None
            or on_result is not None
            or on_error is not None
        )
        with telemetry.runtime_span("code.run", runtime_id) as span:
            budget = command_request_timeout(timeout)
            if streaming:
                result = self._run_code_streaming(
                    runtime_id, data, budget, on_stdout, on_stderr, on_result, on_error,
                )
            else:
                response = self._make_agents_request(
                    "POST", f"runtime/{runtime_id}/code/run", data, **budget
                )
                result = CodeRunResponse.from_api(response.json())
            if span is not None:
                text = getattr(result, "text", None) or getattr(result, "stdout", "") or ""
                telemetry.record_outputs(
                    span,
                    {
                        "text_preview": (text[:500] + "...") if len(text) > 500 else text,
                        "error": getattr(result, "error", None),
                    },
                )
                if getattr(result, "error", None):
                    telemetry.mark_span_error(span, str(result.error))
            return result

    def _run_code_streaming(
        self,
        runtime_id: str,
        data: Dict[str, Any],
        request_timeout: Dict[str, Any],
        on_stdout: Optional[Any],
        on_stderr: Optional[Any],
        on_result: Optional[Any],
        on_error: Optional[Any],
    ) -> CodeRunResponse:
        """Stream a run_code response as Server-Sent Events.

        Accumulates the same fields the unary endpoint returns while invoking the
        caller's callbacks for each incremental event, so callers can switch between
        streaming and buffered modes without changing downstream code.
        """
        endpoint = f"runtime/{runtime_id}/code/run?stream=true"
        budget = request_timeout or stream_timeout(self.client.timeout)
        response = self._make_agents_request(
            "POST", endpoint, data, stream=True, headers=_STREAM_HEADERS, **budget
        )

        logs = ExecutionLogs()
        results: List[ExecutionResult] = []
        error: Optional[ExecutionError] = None
        finished = False

        try:
            for payload in iter_sse_payloads(response.iter_lines()):
                try:
                    evt = json.loads(payload)
                except json.JSONDecodeError:
                    continue

                evt_type = evt.get("type")
                if evt_type == "stdout":
                    chunk = evt.get("text", "")
                    logs.stdout.append(chunk)
                    if on_stdout is not None:
                        on_stdout(chunk)
                elif evt_type == "stderr":
                    chunk = evt.get("text", "")
                    logs.stderr.append(chunk)
                    if on_stderr is not None:
                        on_stderr(chunk)
                elif evt_type == "result":
                    raw = evt.get("result") or {}
                    item = ExecutionResult(
                        text=raw.get("text", ""),
                        html=raw.get("html", ""),
                        json=raw.get("json"),
                        png=raw.get("png", ""),
                        jpeg=raw.get("jpeg", ""),
                        svg=raw.get("svg", ""),
                        markdown=raw.get("markdown", ""),
                        chart=raw.get("chart"),
                    )
                    results.append(item)
                    if on_result is not None:
                        on_result(item)
                elif evt_type == "error":
                    raw = evt.get("error") or {}
                    if isinstance(raw, dict):
                        error = ExecutionError(
                            name=raw.get("name", ""),
                            value=raw.get("value", ""),
                            traceback=raw.get("traceback", ""),
                        )
                    else:
                        error = ExecutionError(value=str(evt.get("message") or raw))
                    if on_error is not None:
                        on_error(error)
                elif evt_type == "end":
                    finished = True
                    break
        finally:
            response.close()

        if not finished:
            raise GravixLayerConnectionError("code stream ended before the run finished")
        return CodeRunResponse(results=results, logs=logs, error=error)

    def create_context(
        self, runtime_id: str, language: Optional[str] = "python", cwd: Optional[str] = None
    ) -> CodeContext:
        """Create an isolated execution context.

        State persists across :meth:`run_code` calls that pass the returned
        ``context_id``. A call without ``context_id`` is one-shot.
        """
        _validate_runtime_id(runtime_id)
        data = {}
        if language:
            data["language"] = language
        if cwd:
            data["cwd"] = cwd

        response = self._make_agents_request("POST", f"runtime/{runtime_id}/code/contexts", data)
        result = response.json()

        mapped_result = {
            "context_id": result.get("id") or result.get("context_id", ""),
            "language": result.get("language", language or "python"),
            "cwd": result.get("cwd") or cwd or "/workspace",
        }

        return CodeContext(**mapped_result)

    def get_context(self, runtime_id: str, context_id: str) -> CodeContext:
        """Get metadata for an execution context."""
        _validate_runtime_id(runtime_id)
        response = self._make_agents_request("GET", f"runtime/{runtime_id}/code/contexts/{context_id}")
        result = response.json()

        mapped_result = {
            "context_id": result.get("id") or result.get("context_id", ""),
            "language": result.get("language", "python"),
            "cwd": result.get("cwd") or "/workspace",
        }

        return CodeContext(**mapped_result)

    def delete_context(self, runtime_id: str, context_id: str) -> CodeContextDeleteResponse:
        """Delete an execution context and release its kernel session."""
        _validate_runtime_id(runtime_id)
        response = self._make_agents_request("DELETE", f"runtime/{runtime_id}/code/contexts/{context_id}")
        result = response.json()
        return CodeContextDeleteResponse(**result)

    # SSH Methods

    def enable_ssh(self, runtime_id: str, regenerate_keys: bool = False) -> SSHInfo:
        """Enable SSH access on a runtime.

        Args:
            runtime_id: Target runtime ID.
            regenerate_keys: If True, regenerate SSH keys even if already enabled.

        Returns:
            SSHInfo with connection details.
        """
        _validate_runtime_id(runtime_id)
        endpoint = f"runtime/{runtime_id}/ssh/enable"
        if regenerate_keys:
            endpoint += "?regenerate_keys=true"
        response = self._make_agents_request("POST", endpoint)
        result = response.json()
        return SSHInfo(
            runtime_id=result.get("runtime_id", runtime_id),
            enabled=result.get("enabled", True),
            port=result.get("port", 0),
            username=result.get("username", ""),
            connect_cmd=result.get("connect_cmd", ""),
            private_key=result.get("private_key"),
            public_key=result.get("public_key"),
            ssh_config=result.get("ssh_config"),
            message=result.get("message"),
        )

    def disable_ssh(self, runtime_id: str) -> None:
        """Disable SSH access on a runtime."""
        _validate_runtime_id(runtime_id)
        self._make_agents_request("POST", f"runtime/{runtime_id}/ssh/disable")

    def ssh_status(self, runtime_id: str) -> SSHStatus:
        """Get current SSH status for a runtime."""
        _validate_runtime_id(runtime_id)
        response = self._make_agents_request("GET", f"runtime/{runtime_id}/ssh/status")
        result = response.json()
        return SSHStatus(
            runtime_id=result.get("runtime_id", runtime_id),
            enabled=result.get("enabled", False),
            port=result.get("port", 0),
            username=result.get("username", ""),
            daemon_running=result.get("daemon_running", False),
        )

    # State Management Methods

    def pause(self, runtime_id: str) -> None:
        """Pause a running runtime."""
        _validate_runtime_id(runtime_id)
        self._make_agents_request("POST", f"runtime/{runtime_id}/pause")

    def resume(self, runtime_id: str) -> None:
        """Resume a paused runtime."""
        _validate_runtime_id(runtime_id)
        self._make_agents_request("POST", f"runtime/{runtime_id}/resume")

    def fork(
        self,
        runtime_id: str,
        count: int = 1,
        timeout_seconds: Optional[int] = None,
        persist_snapshot: bool = False,
        name: Optional[str] = None,
        env_vars: Optional[Dict[str, str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        auto_pause: Optional[bool] = None,
        idle_pause_seconds: Optional[int] = None,
    ) -> "ForkResponse":
        """Fork a running runtime into ``count`` independent children.

        The parent's state is captured once, then every child restores from
        that capture — the parent keeps running with its own ID, timeout, and
        placement. Results are per-child: each entry in
        ``ForkResponse.children`` is a ``Runtime`` or a ``ForkError``.

        Args:
            runtime_id: Parent runtime UUID. Must be running.
            count: Number of children (1–100).
            timeout_seconds: Timeout applied to each child (not the parent).
            persist_snapshot: Keep the capture as a named snapshot for later
                reuse. It is omitted from the default snapshot list; pass
                ``source="fork"`` to ``snapshots.list()``, or fetch it by
                id or name.
            name: Optional name for the persisted snapshot. Only meaningful
                with ``persist_snapshot=True``.
            env_vars: Extra environment variables on every child — merged
                over the parent's create-time env.
            metadata: Extra metadata merged over the parent's on each child.
        """
        _validate_runtime_id(runtime_id)
        payload: Dict[str, Any] = {"count": count}
        if timeout_seconds is not None:
            payload["timeout_seconds"] = timeout_seconds
        if persist_snapshot:
            payload["persist_snapshot"] = True
        if name is not None:
            payload["name"] = name
        if env_vars is not None:
            payload["env_vars"] = env_vars
        if metadata is not None:
            payload["metadata"] = metadata
        if auto_pause is not None:
            payload["auto_pause"] = auto_pause
        if idle_pause_seconds is not None:
            payload["idle_pause_seconds"] = idle_pause_seconds
        response = self._make_agents_request(
            "POST",
            f"runtime/{runtime_id}/fork",
            payload,
            timeout=_FORK_TIMEOUT,
        )
        return _parse_fork_response(response.json())


class RuntimeTemplates:
    """Runtime Templates resource for synchronous client"""

    def __init__(self, client):
        self.client = client

    def _make_agents_request(self, method: str, endpoint: str, data: Optional[Dict[str, Any]] = None, **kwargs):
        """Make a request to the agents API (/v1/agents/...)"""
        return self.client._make_request(method, endpoint, data, _service="v1/agents", **kwargs)

    def list(self, limit: Optional[int] = 100, offset: Optional[int] = 0) -> TemplateList:
        """List available sandbox/runtime templates (excludes agent templates)."""
        endpoint = build_list_endpoint(
            "template",
            limit=limit,
            offset=offset,
            extra_params={"kind": "sandbox"},
        )
        response = self._make_agents_request("GET", endpoint)
        result = response.json()

        default_limit = 100 if limit is None else limit
        default_offset = 0 if offset is None else offset
        templates, page_limit, page_offset = parse_paginated_items(
            result,
            "templates",
            lambda template: Template.from_api(template),
            default_limit=default_limit,
            default_offset=default_offset,
        )
        return TemplateList(templates=templates, limit=page_limit, offset=page_offset)


class RuntimeResource:
    """Main Runtime resource — the public API surface at ``client.runtime``.

    All runtime operations are available directly::

        client.runtime.create()  # defaults to template="base-small"
        client.runtime.run_code(runtime_id, "print('hi')")
        client.runtime.kill(runtime_id)
        client.runtime.file.write(runtime_id, path, content)

    Template listing is available via ``client.runtime.templates.list()``.
    """

    def __init__(self, client):
        self.client = client
        self._runtimes = Runtimes(client)
        self.templates = RuntimeTemplates(client)

    @property
    def file(self) -> RuntimeFileResource:
        """Nested filesystem API: ``client.runtime.file.read``, ``.write``, ``.delete``, …"""
        return self._runtimes.file

    @property
    def git(self) -> "RuntimeGitResource":
        """Git operations inside the runtime: ``client.runtime.git.clone``, …"""
        return self._runtimes.git

    @property
    def service(self) -> RuntimeServiceResource:
        """Web services on ``*.service.gravixlayer.ai``."""
        return self._runtimes.service

    def __getattr__(self, name: str):
        """Delegate any attribute not on this class to the underlying Runtimes instance."""
        attr = getattr(self._runtimes, name)
        self.__dict__[name] = attr
        return attr
