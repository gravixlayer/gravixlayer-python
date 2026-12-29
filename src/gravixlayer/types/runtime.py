"""Type definitions for the Runtime API."""

import dataclasses
import inspect
import os
import re
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Union
from dataclasses import dataclass, field

from .._resource_utils import sandbox_lifetime_seconds
from .storage import RuntimeMount, RuntimeMountList

# ---------------------------------------------------------------------------
# Input validation helpers
# ---------------------------------------------------------------------------

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _validate_runtime_id(runtime_id: str) -> None:
    """Validate that a runtime ID is a well-formed UUID."""
    if not runtime_id or len(runtime_id) != 36 or _UUID_RE.match(runtime_id) is None:
        raise ValueError(f"Invalid runtime_id: expected UUID, got {runtime_id!r}")


def _validate_path(path: str) -> None:
    """Validate a filesystem path is non-empty, has no null bytes, and no traversal."""
    if not path:
        raise ValueError("Path must not be empty")
    if "\x00" in path:
        raise ValueError("Path must not contain null bytes")
    # After normpath, ``/a/../b`` is ``/b`` (allowed). A remaining ``..`` component
    # is traversal. Check both separators so Windows paths still fail on POSIX
    # ``/`` splits and POSIX paths with literal backslashes are not rewritten.
    normalized = os.path.normpath(path)
    if ".." in normalized.split(os.sep) or ".." in normalized.split("/"):
        raise ValueError("Path must not contain directory traversal (..)")


def _validate_template_id(template_id: str) -> None:
    """Validate a template identifier (UUID or name)."""
    if not template_id or not template_id.strip():
        raise ValueError("Template ID must not be empty")


_ASYNC_BOUND = (
    "This runtime is bound to AsyncGravixLayer. "
    "await client.runtime.<method>(runtime_id, ...) instead of the bound method, "
    "or use `async with runtime` to terminate it."
)


class AsyncClientBoundError(TypeError):
    """A synchronous bound call was made on a runtime from ``AsyncGravixLayer``."""


class _AsyncClientFacade:
    """Presents an async client to synchronous bound methods.

    Calling one closes the unused coroutine and raises, so ``kill()`` cannot
    report success without sending the request.
    """

    def __init__(self, inner: Any) -> None:
        object.__setattr__(self, "_inner", inner)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(object.__getattribute__(self, "_inner"), name)
        if inspect.isroutine(attr):

            def call(*args: Any, **kwargs: Any) -> Any:
                result = attr(*args, **kwargs)
                if inspect.isasyncgen(result):
                    closer = result.aclose()
                    closer.close()
                    raise AsyncClientBoundError(_ASYNC_BOUND)
                if inspect.isawaitable(result):
                    close = getattr(result, "close", None)
                    if callable(close):
                        close()
                    raise AsyncClientBoundError(_ASYNC_BOUND)
                return result

            return call
        if attr is None or isinstance(attr, (str, int, float, bool, bytes)):
            return attr
        if hasattr(attr, "__dict__"):
            return _AsyncClientFacade(attr)
        return attr


def bind_async_client(client: Any) -> Any:
    """Wrap ``client`` so bound runtime methods cannot drop an unawaited call."""
    return client if isinstance(client, _AsyncClientFacade) else _AsyncClientFacade(client)


def unwrap_client(client: Any) -> Any:
    """The client behind :func:`bind_async_client`, or ``client`` itself."""
    if isinstance(client, _AsyncClientFacade):
        return object.__getattribute__(client, "_inner")
    return client


@dataclass
class Runtime:
    """Runtime object returned by the API.

    Fields match the Gravix Layer runtime API response.
    """

    runtime_id: str
    status: str
    template: Optional[str] = None
    template_id: Optional[str] = None
    cloud: Optional[str] = None
    region: Optional[str] = None
    started_at: Optional[str] = None
    timeout_at: Optional[str] = None
    cpu_count: Optional[int] = None
    memory_mb: Optional[int] = None
    disk_size_mb: Optional[int] = None
    metadata: Optional[Dict[str, Any]] = None
    ended_at: Optional[str] = None
    ip_address: Optional[str] = None
    ssh_enabled: Optional[bool] = None
    os: Optional[str] = None
    arch: Optional[str] = None
    error_message: Optional[str] = None
    wallet_paused: bool = False
    auto_pause: Optional[bool] = None
    idle_pause_seconds: Optional[int] = None
    idle_paused: bool = False

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "Runtime":
        """Create a Runtime from an API response dict, ignoring unknown fields."""
        filtered = {k: data[k] for k in _RUNTIME_KNOWN_FIELDS if k in data}
        if filtered.get("cloud") is None:
            provider = data.get("provider")
            if provider is not None:
                filtered["cloud"] = provider
        return cls(**filtered)

    def __post_init__(self):
        """Initialize client reference after dataclass creation"""
        self._client = None
        self._alive = True
        self._timeout_seconds = None
        self._owns_client = False

    def _require_alive(self) -> None:
        """Guard: raise if runtime is terminated or client is missing."""
        if not self._alive:
            raise RuntimeError("Runtime has been terminated")
        if self._client is None:
            raise RuntimeError("Client not initialized. Use Runtime.create() or client.runtime.create() instead.")

    def close(self) -> None:
        """Close the underlying HTTP client if this Runtime owns it.

        Only closes the client when the Runtime was created via
        ``Runtime.create()`` without passing an existing client.
        """
        if self._owns_client and self._client is not None:
            self._client.close()
            self._client = None

    def __del__(self):
        # Best-effort cleanup for unclosed sessions
        if getattr(self, "_owns_client", False) and self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass

    @property
    def timeout(self) -> Optional[int]:
        """Get the timeout value in seconds"""
        return self._timeout_seconds

    @classmethod
    def create(
        cls,
        template: str = "base-small",
        cloud: Optional[str] = None,
        region: Optional[str] = None,
        timeout: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
        internet_access: Optional[bool] = None,
        env_vars: Optional[Dict[str, str]] = None,
        providers: Optional[List[str]] = None,
        network_policy_ids: Optional[List[str]] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        client: Optional[Any] = None,
        snapshot: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        wait: Optional[bool] = None,
        mcp: Optional[Dict[str, Any]] = None,
        auto_pause: Optional[bool] = None,
        idle_pause_seconds: Optional[int] = None,
    ) -> "Runtime":
        """
        Create a new runtime instance with simplified interface.

        Args:
            template: Template to use (default: "base-small")
            cloud: Cloud for placement. Omitted, the create carries none and
                the server resolves the platform default — same contract as region
            region: Region to deploy in. Omitted, the client keeps the well-known
                endpoint and the server resolves the placement default; supplied,
                the endpoint derives from it (``https://api.<region>.gravixlayer.ai``)
            timeout: Timeout in seconds (default: None = no timeout). Pass 0 to explicitly disable timeout.
            timeout_seconds: Same lifetime in seconds. Use this or ``timeout``.
            metadata: Optional metadata tags
            internet_access: Whether to allow internet access (default: None = server default)
            env_vars: Environment variables for the runtime
            providers: Optional secret provider IDs to attach at creation
            network_policy_ids: Optional network policy IDs to attach at creation
                (the system default empty allowlist is always attached; attach an
                ``allow_all`` or allowlist policy for guest egress such as PyPI)
            api_key: API key (uses GRAVIXLAYER_API_KEY env var if not provided)
            base_url: Base URL (uses GRAVIXLAYER_BASE_URL env var if not provided)
            client: Existing GravixLayer client to reuse (avoids creating a new session)

        Returns:
            Runtime instance ready for code execution
        """
        lifetime = sandbox_lifetime_seconds(timeout, timeout_seconds)
        if client is None:
            from ..client import GravixLayer

            client = GravixLayer(api_key=api_key, base_url=base_url, cloud=cloud, region=region)
            owns_client = True
        else:
            owns_client = False

        runtime_response = client.runtime.create(
            template=template,
            timeout=lifetime,
            metadata=metadata or {},
            internet_access=internet_access,
            env_vars=env_vars,
            providers=providers,
            network_policy_ids=network_policy_ids,
            snapshot=snapshot,
            wait=wait,
            mcp=mcp,
            auto_pause=auto_pause,
            idle_pause_seconds=idle_pause_seconds,
        )

        instance = cls(
            runtime_id=runtime_response.runtime_id,
            status=runtime_response.status,
            template=runtime_response.template,
            template_id=runtime_response.template_id,
            cloud=runtime_response.cloud,
            region=runtime_response.region,
            started_at=runtime_response.started_at,
            timeout_at=runtime_response.timeout_at,
            cpu_count=runtime_response.cpu_count,
            memory_mb=runtime_response.memory_mb,
            disk_size_mb=runtime_response.disk_size_mb,
            metadata=runtime_response.metadata,
            ended_at=runtime_response.ended_at,
            ip_address=runtime_response.ip_address,
            ssh_enabled=runtime_response.ssh_enabled,
        )

        instance._client = client
        instance._timeout_seconds = lifetime
        instance._owns_client = owns_client
        return instance

    @classmethod
    def connect(
        cls,
        runtime_id: str,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        client: Optional[Any] = None,
    ) -> "Runtime":
        """Connect to an existing running runtime by ID.

        Use this to reconnect to a runtime that was created earlier — e.g.
        after saving the ``runtime_id`` and coming back later, or to share a
        runtime across multiple processes.

        Args:
            runtime_id: The ID of the running runtime to reconnect to.
            api_key: API key (uses GRAVIXLAYER_API_KEY env var if not provided).
            base_url: Base URL (uses GRAVIXLAYER_BASE_URL env var if not provided).
            client: Existing GravixLayer client to reuse.

        Returns:
            Runtime instance with all convenience methods available.

        Raises:
            ValueError: If runtime_id is not a valid UUID.
            GravixLayerNotFoundError: If the runtime does not exist.
            RuntimeError: If the runtime is not in a usable state.

        Example::

            # In one process — save the ID
            sandbox = Runtime.create()  # defaults to template="base-small"
            saved_id = sandbox.runtime_id

            # Later, in the same or a different process — reconnect
            sandbox = Runtime.connect(saved_id)
            result = sandbox.run_cmd("whoami")
        """
        _validate_runtime_id(runtime_id)

        if client is None:
            from ..client import GravixLayer

            client = GravixLayer(api_key=api_key, base_url=base_url)
            owns_client = True
        else:
            owns_client = False

        runtime_response = client.runtime.get(runtime_id)

        instance = cls(
            runtime_id=runtime_response.runtime_id,
            status=runtime_response.status,
            template=runtime_response.template,
            template_id=runtime_response.template_id,
            cloud=runtime_response.cloud,
            region=runtime_response.region,
            started_at=runtime_response.started_at,
            timeout_at=runtime_response.timeout_at,
            cpu_count=runtime_response.cpu_count,
            memory_mb=runtime_response.memory_mb,
            disk_size_mb=runtime_response.disk_size_mb,
            metadata=runtime_response.metadata,
            ended_at=runtime_response.ended_at,
            ip_address=runtime_response.ip_address,
            ssh_enabled=runtime_response.ssh_enabled,
        )

        instance._client = client
        instance._owns_client = owns_client
        return instance

    def run_code(
        self,
        code: str,
        language: str = "python",
        context_id: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        on_stdout: Optional[Callable[[str], None]] = None,
        on_stderr: Optional[Callable[[str], None]] = None,
        on_result: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[Any], None]] = None,
    ) -> "Execution":
        """Execute code in the runtime.

        A call without ``context_id`` is one-shot: globals from earlier calls
        are not reused. Pass a ``context_id`` from :meth:`create_context` to
        keep interpreter state across calls, including pause and resume.

        Args:
            code: Source to execute.
            language: Language of the source (default: "python").
            context_id: Persistent execution context. Omit for a one-shot run.
            environment: Extra environment variables for this run.
            timeout: Maximum execution time in seconds.
            on_stdout: Optional callback invoked with each incremental stdout chunk.
                Providing any callback streams the execution over SSE.
            on_stderr: Optional callback invoked with each incremental stderr chunk.
            on_result: Optional callback invoked with each ``ExecutionResult``.
            on_error: Optional callback invoked with the ``ExecutionError`` on failure.
        """
        self._require_alive()
        response = self._client.runtime.run_code(
            self.runtime_id,
            code=code,
            language=language,
            context_id=context_id,
            environment=environment,
            timeout=timeout,
            on_stdout=on_stdout,
            on_stderr=on_stderr,
            on_result=on_result,
            on_error=on_error,
        )
        return Execution(response)

    def create_context(
        self,
        language: str = "python",
        cwd: Optional[str] = None,
    ) -> "CodeContext":
        """Create a persistent execution context on this runtime."""
        self._require_alive()
        return self._client.runtime.create_context(self.runtime_id, language=language, cwd=cwd)

    def get_context(self, context_id: str) -> "CodeContext":
        """Return metadata for an execution context on this runtime."""
        self._require_alive()
        return self._client.runtime.get_context(self.runtime_id, context_id)

    def delete_context(self, context_id: str) -> "CodeContextDeleteResponse":
        """Delete an execution context on this runtime."""
        self._require_alive()
        return self._client.runtime.delete_context(self.runtime_id, context_id)

    def run_cmd(
        self,
        command: str,
        args: Optional[List[str]] = None,
        working_dir: Optional[str] = None,
        timeout: Optional[int] = None,
        on_stdout: Optional[Callable[[str], None]] = None,
        on_stderr: Optional[Callable[[str], None]] = None,
        on_exit: Optional[Callable[[int], None]] = None,
        environment: Optional[Dict[str, str]] = None,
        background: bool = False,
        on_error: Optional[Callable[[Exception], None]] = None,
    ) -> Union["Execution", Any]:
        """Execute a shell command in the runtime.

        ``background=True`` returns a command handle as soon as the process is
        running. Otherwise the return value is an :class:`Execution`.

        Args:
            command: The command string to execute.
            args: Additional arguments to append.
            working_dir: Working directory for the command.
            timeout: Maximum execution time in seconds.
            on_stdout: Optional callback invoked with each stdout chunk. When any
                callback is provided the command is streamed over SSE.
            on_stderr: Optional callback invoked with each stderr chunk.
            on_exit: Optional callback invoked with the final exit code.
            environment: Environment variables for this command only.
            background: Start the command and return while it keeps running.
            on_error: With ``background``, invoked with the exception if following
                the output fails. The command keeps running.
        """
        self._require_alive()
        response = self._client.runtime.run_cmd(
            self.runtime_id,
            command=command,
            args=args or [],
            working_dir=working_dir,
            timeout=timeout,
            on_stdout=on_stdout,
            on_stderr=on_stderr,
            on_exit=on_exit,
            environment=environment,
            background=background,
            on_error=on_error,
        )
        if background:
            return response
        return Execution(response)

    def stream_cmd(
        self,
        command: str,
        args: Optional[List[str]] = None,
        working_dir: Optional[str] = None,
        timeout: Optional[int] = None,
        environment: Optional[Dict[str, str]] = None,
    ) -> Any:
        """Yield command output events until the command finishes."""
        self._require_alive()
        return self._client.runtime.stream_cmd(
            self.runtime_id,
            command=command,
            args=args,
            working_dir=working_dir,
            timeout=timeout,
            environment=environment,
        )

    def run_command(
        self,
        command: str,
        args: Optional[List[str]] = None,
        working_dir: Optional[str] = None,
        timeout: Optional[int] = None,
        on_stdout: Optional[Callable[[str], None]] = None,
        on_stderr: Optional[Callable[[str], None]] = None,
        on_exit: Optional[Callable[[int], None]] = None,
        environment: Optional[Dict[str, str]] = None,
        background: bool = False,
        on_error: Optional[Callable[[Exception], None]] = None,
    ) -> Union["Execution", Any]:
        """Execute a shell command in the runtime.

        Alias for :meth:`run_cmd`.
        """
        return self.run_cmd(
            command=command,
            args=args,
            working_dir=working_dir,
            timeout=timeout,
            on_stdout=on_stdout,
            on_stderr=on_stderr,
            on_exit=on_exit,
            environment=environment,
            background=background,
            on_error=on_error,
        )

    def kill(self) -> None:
        """Terminate the runtime and clean up resources.

        On a runtime from :class:`gravixlayer.AsyncGravixLayer` this raises
        :class:`AsyncClientBoundError`. Use ``async with runtime`` or
        ``await client.runtime.kill(runtime_id)`` so the request is sent.
        """
        if not self._alive or self._client is None:
            return
        try:
            self._client.runtime.kill(self.runtime_id)
        except AsyncClientBoundError:
            raise
        except Exception:
            pass
        self._alive = False

    def is_alive(self) -> bool:
        """Check if the runtime is still running."""
        if not self._alive or self._client is None:
            return False
        try:
            info = self._client.runtime.get(self.runtime_id)
            return info.status == "running"
        except AsyncClientBoundError:
            raise
        except Exception:
            self._alive = False
            return False

    # -- SSH ---------------------------------------------------------------

    def enable_ssh(self, regenerate_keys: bool = False) -> "SSHInfo":
        """Enable SSH access on the runtime.

        Args:
            regenerate_keys: If True, regenerate SSH keys even if already enabled.

        Returns:
            SSHInfo with connection details.
        """
        self._require_alive()
        return self._client.runtime.enable_ssh(self.runtime_id, regenerate_keys=regenerate_keys)

    def disable_ssh(self) -> None:
        """Disable SSH access on the runtime."""
        self._require_alive()
        self._client.runtime.disable_ssh(self.runtime_id)

    def ssh_status(self) -> "SSHStatus":
        """Get current SSH status for the runtime."""
        self._require_alive()
        return self._client.runtime.ssh_status(self.runtime_id)

    @property
    def git(self) -> "RuntimeGit":
        """Git operations in the runtime (clone, status, pull, push, etc.)."""
        self._require_alive()
        return RuntimeGit(self._client, self.runtime_id)

    @property
    def mounts(self) -> "RuntimeMountsBound":
        """Storage mounts on this runtime: ``attach``, ``list``, ``detach``."""
        self._require_alive()
        return RuntimeMountsBound(self)

    # -- State management --------------------------------------------------

    def pause(self) -> None:
        """Pause the running runtime."""
        self._require_alive()
        self._client.runtime.pause(self.runtime_id)

    def resume(self) -> None:
        """Resume a paused runtime."""
        self._require_alive()
        self._client.runtime.resume(self.runtime_id)

    def set_idle_config(
        self,
        auto_pause: Optional[bool] = None,
        idle_pause_seconds: Optional[int] = None,
    ) -> "RuntimeIdleResponse":
        """Update idle auto-pause configuration on this runtime.

        At least one field is required. An unset field keeps its current
        value; the new posture takes effect on the next sweep cycle.
        """
        self._require_alive()
        return self._client.runtime.set_idle_config(
            self.runtime_id, auto_pause=auto_pause, idle_pause_seconds=idle_pause_seconds
        )

    def show_info(self) -> None:
        """Display runtime information"""
        print(f"Created runtime: {self.runtime_id}")
        print(f"Template: {self.template}")
        print(f"Status: {self.status}")
        cpu_display = f"{self.cpu_count} CPU" if self.cpu_count else "Unknown CPU"
        memory_display = f"{self.memory_mb}MB RAM" if self.memory_mb else "Unknown RAM"
        print(f"Resources: {cpu_display}, {memory_display}")
        print(f"Started: {self.started_at}")
        print(f"Timeout: {self.timeout_at}")

    def __enter__(self):
        """Context manager entry"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - automatically terminate runtime"""
        self.kill()

    async def __aenter__(self):
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Terminate the runtime, awaiting the request when the client is async."""
        client = unwrap_client(self._client)
        if not self._alive or client is None:
            return
        result = client.runtime.kill(self.runtime_id)
        self._alive = False
        if inspect.isawaitable(result):
            try:
                await result
            except Exception:
                pass

    @property
    def file(self) -> "RuntimeFileBound":
        """Filesystem API for this runtime (same as ``client.runtime.file``, without ``runtime_id``)."""
        return RuntimeFileBound(self)

    @property
    def pty(self) -> "RuntimePtyBound":
        """PTY session API for this runtime (same as ``client.runtime.pty``, without ``runtime_id``)."""
        return RuntimePtyBound(self)

    @property
    def command(self) -> "RuntimeCommandBound":
        """Background commands on this runtime."""
        return RuntimeCommandBound(self)

    @property
    def browser(self) -> "RuntimeBrowserBound":
        """Browser on this runtime (same as ``client.runtime.browser``, without ``runtime_id``)."""
        return RuntimeBrowserBound(self)

    @property
    def desktop(self) -> "RuntimeDesktopBound":
        """Desktop on this runtime (same as ``client.runtime.desktop``, without ``runtime_id``)."""
        return RuntimeDesktopBound(self)

    def service(
        self,
        port: int,
        *,
        expires_in_seconds: Optional[int] = None,
        is_public: bool = False,
        rotate_token: bool = False,
    ) -> Any:
        """Open a web service for a guest HTTP port on ``*.service.gravixlayer.ai``."""
        self._require_alive()
        return self._client.runtime.service(
            self.runtime_id,
            port,
            expires_in_seconds=expires_in_seconds,
            is_public=is_public,
            rotate_token=rotate_token,
        )


class RuntimeCommandBound:
    """Bound view of :attr:`Runtime.command`."""

    __slots__ = ("_runtime",)

    def __init__(self, runtime: "Runtime") -> None:
        object.__setattr__(self, "_runtime", runtime)

    def _rc(self) -> tuple[str, Any]:
        runtime = object.__getattribute__(self, "_runtime")
        runtime._require_alive()
        return runtime.runtime_id, runtime._client

    def list(self) -> List["CommandInfo"]:
        runtime_id, client = self._rc()
        return client.runtime.command.list(runtime_id)

    def get(self, pid: int) -> "CommandInfo":
        runtime_id, client = self._rc()
        return client.runtime.command.get(runtime_id, pid)

    def connect(
        self,
        pid: int,
        on_stdout: Optional[Callable[[str], None]] = None,
        on_stderr: Optional[Callable[[str], None]] = None,
        on_exit: Optional[Callable[[int], None]] = None,
    ) -> "CommandRunResponse":
        runtime_id, client = self._rc()
        return client.runtime.command.connect(
            runtime_id, pid, on_stdout=on_stdout, on_stderr=on_stderr, on_exit=on_exit
        )

    def kill(self, pid: int, signal: Optional[str] = None) -> "CommandInfo":
        runtime_id, client = self._rc()
        return client.runtime.command.kill(runtime_id, pid, signal)


class RuntimeFileBound:
    """Bound view of :attr:`Runtime.file` — mirrors ``client.runtime.file.*`` signatures minus ``runtime_id``."""

    __slots__ = ("_runtime",)

    def __init__(self, runtime: "Runtime") -> None:
        object.__setattr__(self, "_runtime", runtime)

    def _rc(self) -> tuple[str, Any]:
        r = object.__getattribute__(self, "_runtime")
        r._require_alive()
        return r.runtime_id, r._client

    def read(self, path: str) -> "FileReadResponse":
        rid, client = self._rc()
        return client.runtime.file.read(rid, path)

    def write(self, path: str, content: str) -> "FileWriteResponse":
        rid, client = self._rc()
        return client.runtime.file.write(rid, path, content)

    def delete(self, path: str, recursive: bool = False) -> "FileDeleteResponse":
        rid, client = self._rc()
        return client.runtime.file.delete(rid, path, recursive)

    def list(self, path: str = "/workspace") -> "FileListResponse":
        rid, client = self._rc()
        return client.runtime.file.list(rid, path)

    def upload(
        self,
        path: str,
        data: Union[str, bytes, Any],
        user: Optional[str] = None,
        mode: Optional[int] = None,
    ) -> "WriteResult":
        rid, client = self._rc()
        return client.runtime.file.upload(rid, path, data, user=user, mode=mode)

    def write_many(
        self,
        entries: List["WriteEntry"],
        user: Optional[str] = None,
        concurrency: int = 8,
    ) -> "WriteFilesResponse":
        rid, client = self._rc()
        return client.runtime.file.write_many(rid, entries, user=user, concurrency=concurrency)

    def create_directory(
        self,
        path: str,
        *,
        recursive: bool = True,
        mode: Optional[str] = None,
    ) -> "DirectoryCreateResponse":
        rid, client = self._rc()
        return client.runtime.file.create_directory(rid, path, recursive=recursive, mode=mode)

    def get_info(self, path: str) -> "FileGetInfoResponse":
        rid, client = self._rc()
        return client.runtime.file.get_info(rid, path)

    def set_permissions(self, path: str, mode: str) -> "SetPermissionsResponse":
        rid, client = self._rc()
        return client.runtime.file.set_permissions(rid, path, mode)

    def move(self, source: str, destination: str, overwrite: bool = False) -> "FileMoveResponse":
        rid, client = self._rc()
        return client.runtime.file.move(rid, source, destination, overwrite=overwrite)

    def copy(
        self,
        source: str,
        destination: str,
        recursive: bool = False,
        overwrite: bool = False,
    ) -> "FileCopyResponse":
        rid, client = self._rc()
        return client.runtime.file.copy(rid, source, destination, recursive=recursive, overwrite=overwrite)

    def chown(
        self,
        path: str,
        user: Optional[str] = None,
        group: Optional[str] = None,
        recursive: bool = False,
    ) -> "ChangeOwnerResponse":
        rid, client = self._rc()
        return client.runtime.file.chown(rid, path, user=user, group=group, recursive=recursive)

    def watch(
        self,
        path: str,
        recursive: bool = False,
        on_event: Optional[Callable[["WatchEvent"], None]] = None,
    ) -> Any:
        """Watch a directory for filesystem changes. Returns an iterator of ``WatchEvent``."""
        rid, client = self._rc()
        return client.runtime.file.watch(rid, path, recursive=recursive, on_event=on_event)

    def find(
        self,
        path: str,
        pattern: Optional[str] = None,
        glob: Optional[str] = None,
        *,
        regex: bool = False,
        case_sensitive: bool = False,
        include_hidden: bool = False,
        max_results: Optional[int] = None,
        max_depth: Optional[int] = None,
    ) -> "FileFindResponse":
        rid, client = self._rc()
        return client.runtime.file.find(
            rid,
            path,
            pattern=pattern,
            glob=glob,
            regex=regex,
            case_sensitive=case_sensitive,
            include_hidden=include_hidden,
            max_results=max_results,
            max_depth=max_depth,
        )

    def replace(
        self,
        path: str,
        pattern: str,
        replacement: str,
        glob: Optional[str] = None,
        *,
        regex: bool = False,
        case_sensitive: bool = False,
        include_hidden: bool = False,
        max_depth: Optional[int] = None,
        dry_run: bool = False,
    ) -> "FileReplaceResponse":
        rid, client = self._rc()
        return client.runtime.file.replace(
            rid,
            path,
            pattern,
            replacement,
            glob=glob,
            regex=regex,
            case_sensitive=case_sensitive,
            include_hidden=include_hidden,
            max_depth=max_depth,
            dry_run=dry_run,
        )

    def upload_file(self, file: BinaryIO, path: Optional[str] = None) -> "FileUploadResponse":
        rid, client = self._rc()
        return client.runtime.file.upload_file(rid, file, path=path)

    def download_file(self, path: str) -> bytes:
        rid, client = self._rc()
        return client.runtime.file.download_file(rid, path)


class RuntimeMountsBound:
    """Bound view of ``client.storage.mounts`` — forwards ``runtime_id``.

    With :class:`gravixlayer.GravixLayer` these return values directly;
    with :class:`gravixlayer.AsyncGravixLayer` they return awaitables.
    """

    __slots__ = ("_runtime",)

    def __init__(self, runtime: "Runtime") -> None:
        object.__setattr__(self, "_runtime", runtime)

    def _rc(self) -> tuple[str, Any]:
        r = object.__getattribute__(self, "_runtime")
        r._require_alive()
        return r.runtime_id, r._client

    def attach(self, mount: Dict[str, Any]) -> RuntimeMount:
        """Attach a bucket or git mount at a guest path."""
        rid, client = self._rc()
        return client.storage.mounts.attach(rid, mount)

    def list(self) -> RuntimeMountList:
        """List this runtime's mounts and their states."""
        rid, client = self._rc()
        return client.storage.mounts.list(rid)

    def detach(self, attachment_id: str) -> bool:
        """Detach a mount by attachment id."""
        rid, client = self._rc()
        return client.storage.mounts.detach(rid, attachment_id)


class RuntimePtyBound:
    """Bound view of :attr:`Runtime.pty` - mirrors ``client.runtime.pty.*`` minus ``runtime_id``."""

    __slots__ = ("_runtime",)

    def __init__(self, runtime: "Runtime") -> None:
        object.__setattr__(self, "_runtime", runtime)

    def _rc(self) -> tuple[str, Any]:
        r = object.__getattribute__(self, "_runtime")
        r._require_alive()
        return r.runtime_id, r._client

    def create(
        self,
        shell: Optional[str] = None,
        args: Optional[List[str]] = None,
        working_dir: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        cols: Optional[int] = None,
        rows: Optional[int] = None,
    ) -> "PtySession":
        rid, client = self._rc()
        return client.runtime.pty.create(
            rid,
            shell=shell,
            args=args,
            working_dir=working_dir,
            environment=environment,
            cols=cols,
            rows=rows,
        )

    def list(self) -> List["PtySession"]:
        rid, client = self._rc()
        return client.runtime.pty.list(rid)

    def get(self, session_id: str) -> "PtySession":
        rid, client = self._rc()
        return client.runtime.pty.get(rid, session_id)

    def send_input(self, session_id: str, data: Any) -> "PtyInputResponse":
        rid, client = self._rc()
        return client.runtime.pty.send_input(rid, session_id, data)

    def resize(self, session_id: str, cols: int, rows: int) -> bool:
        rid, client = self._rc()
        return client.runtime.pty.resize(rid, session_id, cols, rows)

    def send_signal(self, session_id: str, signal: str) -> bool:
        rid, client = self._rc()
        return client.runtime.pty.send_signal(rid, session_id, signal)

    def stream(
        self,
        session_id: str,
        on_data: Optional[Callable[[bytes], None]] = None,
        on_exit: Optional[Callable[[int, str], None]] = None,
    ) -> Any:
        """Stream the session's output. Returns an iterator of event dicts."""
        rid, client = self._rc()
        return client.runtime.pty.stream(rid, session_id, on_data=on_data, on_exit=on_exit)

    def kill(self, session_id: str) -> bool:
        rid, client = self._rc()
        return client.runtime.pty.kill(rid, session_id)

    def handle(self, session_id: str) -> Any:
        """Return a connection-managing PTY handle for ``session_id``.

        The handle adds ``connect``, ``wait_for_connection``, ``wait_for_completion``,
        ``is_connected`` and ``disconnect`` on top of the stateless calls above.
        """
        rid, client = self._rc()
        return client.runtime.pty.handle(rid, session_id)


@dataclass
class RuntimeList:
    """List of runtimes response"""

    runtimes: List[Runtime]
    total: int


@dataclass
class RuntimeMetrics:
    """Runtime resource usage metrics"""

    timestamp: str = ""
    cpu_usage: float = 0.0
    memory_usage: float = 0.0
    memory_total: float = 0.0
    disk_read: int = 0
    disk_write: int = 0
    network_rx: int = 0
    network_tx: int = 0
    load_avg_1m: float = 0.0
    load_avg_5m: float = 0.0
    load_avg_15m: float = 0.0
    uptime_seconds: float = 0.0
    process_count: int = 0
    iowait_percent: float = 0.0


@dataclass
class RuntimeLiveMetrics:
    """A single point-in-time system snapshot read straight from the guest.

    Returned by ``GET /v1/agents/runtime/{id}/metrics/live`` — unlike the
    metrics history series, this is one fresh sample with load averages,
    file-descriptor usage, process count, kernel version, and per-packet
    network counters alongside the core usage gauges.
    """

    cpu_usage_percent: float = 0.0
    memory_total_bytes: int = 0
    memory_used_bytes: int = 0
    memory_buffers_bytes: int = 0
    memory_cached_bytes: int = 0
    disk_total_bytes: int = 0
    disk_used_bytes: int = 0
    disk_reads_completed: int = 0
    disk_writes_completed: int = 0
    disk_read_bytes: int = 0
    disk_write_bytes: int = 0
    network_rx_bytes: int = 0
    network_tx_bytes: int = 0
    network_rx_packets: int = 0
    network_tx_packets: int = 0
    process_count: int = 0
    open_fds: int = 0
    max_fds: int = 0
    uptime_seconds: float = 0.0
    load_avg_1m: float = 0.0
    load_avg_5m: float = 0.0
    load_avg_15m: float = 0.0
    iowait_percent: float = 0.0
    kernel_version: str = ""
    network_egress_drops: int = 0


@dataclass
class RuntimeTimeout:
    """Runtime timeout update request"""

    timeout: int


@dataclass
class RuntimeTimeoutResponse:
    """Runtime timeout update response"""

    message: str
    timeout: Optional[int] = None
    timeout_at: Optional[str] = None


@dataclass
class RuntimeIdleResponse:
    """Idle auto-pause configuration update response"""

    message: str
    auto_pause: Optional[bool] = None
    idle_pause_seconds: Optional[int] = None


@dataclass
class RuntimeWebService:
    """Public HTTPS web service for a guest HTTP port (*.service.gravixlayer.ai)."""

    runtime_id: str
    port: int
    url: str
    web_url: str
    browser_url: str
    service_url: str
    expires_at: str
    is_public: bool = False
    token: Optional[str] = None
    subdomain: Optional[str] = None

    @classmethod
    def from_api(cls, data: dict) -> "RuntimeWebService":
        url = data.get("web_url") or data.get("url") or ""
        service_url = data.get("service_url") or (url if url.endswith("/") else url + "/")
        return cls(
            runtime_id=str(data.get("runtime_id") or ""),
            port=int(data.get("port") or 0),
            url=url,
            web_url=url,
            browser_url=str(data.get("browser_url") or url),
            service_url=service_url,
            expires_at=data.get("expires_at") or None,
            is_public=bool(data.get("is_public")),
            token=data.get("token"),
            subdomain=data.get("subdomain"),
        )


# ---------------------------------------------------------------------------
# SSH types (enable / status API responses)
# ---------------------------------------------------------------------------


@dataclass
class SSHInfo:
    """SSH connection info returned when SSH is enabled."""

    runtime_id: str
    enabled: bool
    port: int
    username: str
    connect_cmd: str
    private_key: Optional[str] = None
    public_key: Optional[str] = None
    ssh_config: Optional[str] = None
    message: Optional[str] = None


@dataclass
class SSHStatus:
    """SSH status for a runtime."""

    runtime_id: str
    enabled: bool
    port: int = 0
    username: str = ""
    daemon_running: bool = False


@dataclass
class FileReadResponse:
    """File read response."""

    content: str
    path: Optional[str] = None
    size: Optional[int] = None
    content_base64: Optional[str] = None

    def bytes(self) -> bytes:
        """Exact file bytes: decode ``content_base64`` when present, else UTF-8."""
        if self.content_base64 is not None:
            import base64

            return base64.b64decode(self.content_base64)
        return self.content.encode("utf-8")


@dataclass
class FileWriteResponse:
    """File write response."""

    message: str
    path: Optional[str] = None
    bytes_written: Optional[int] = None


@dataclass
class FileInfo:
    """File information.

    Maps API FileInfo fields: name, size, mode, mod_time, is_dir.

    ``size`` is the file length in **bytes**. ``modified_at`` is last modification time
    as an ISO 8601 string (typically UTC, suffix ``Z``).
    """

    name: str
    size: int
    is_dir: bool
    modified_at: str = ""
    mode: Optional[str] = None
    path: Optional[str] = None
    permissions: Optional[str] = None


@dataclass
class FileListResponse:
    """File list response."""

    files: List[FileInfo]


@dataclass
class FileDeleteResponse:
    """File delete response."""

    message: str
    path: Optional[str] = None


@dataclass
class DirectoryCreateResponse:
    """Directory create response."""

    message: str
    path: Optional[str] = None
    success: Optional[bool] = None


@dataclass
class FileGetInfoResponse:
    """Response from ``runtime.file.get_info`` (native stat)."""

    exists: bool
    info: Optional["FileInfo"] = None


@dataclass
class SetPermissionsResponse:
    """Response from ``runtime.file.set_permissions``."""

    message: str
    success: bool = True


@dataclass
class FileMoveResponse:
    """Response from ``runtime.file.move`` (native ``rename``/``renameat2``)."""

    success: bool
    source: str
    destination: str
    entry: Optional["FileInfo"] = None


@dataclass
class FileCopyResponse:
    """Response from ``runtime.file.copy``."""

    success: bool
    source: str
    destination: str
    entry: Optional["FileInfo"] = None


@dataclass
class ChangeOwnerResponse:
    """Response from ``runtime.file.chown``."""

    success: bool
    path: str
    message: str = ""


@dataclass
class WatchEvent:
    """A single filesystem notification from ``runtime.file.watch``.

    ``type`` is one of ``start``, ``create``, ``write``, ``remove``, ``rename`` or
    ``chmod``. ``new_path`` is only populated for ``rename``. The first event of a
    stream is always ``start``, which confirms the watch is armed.
    """

    type: str
    name: str = ""
    path: str = ""
    new_path: Optional[str] = None
    watcher_id: Optional[str] = None
    timestamp: Optional[int] = None

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "WatchEvent":
        return cls(
            type=str(data.get("type") or ""),
            name=str(data.get("name") or ""),
            path=str(data.get("path") or ""),
            new_path=data.get("new_path") or None,
            watcher_id=data.get("watcher_id") or None,
            timestamp=data.get("timestamp"),
        )


@dataclass
class FileSearchMatch:
    """A single hit from ``runtime.file.find``.

    For a pure name search (no ``pattern`` supplied) ``line`` is ``0`` and
    ``content`` is empty: the match is the file itself. For a content search
    ``line`` and ``column`` are 1-based and ``content`` is the matching line,
    truncated to a bounded length.
    """

    path: str
    line: int = 0
    column: int = 0
    content: str = ""

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "FileSearchMatch":
        return cls(
            path=str(data.get("path") or ""),
            line=int(data.get("line") or 0),
            column=int(data.get("column") or 0),
            content=str(data.get("content") or ""),
        )


@dataclass
class FileFindResponse:
    """Response from ``runtime.file.find``.

    ``truncated`` is ``True`` when the result limit was reached before the walk
    finished, meaning more matches exist than were returned.
    """

    success: bool
    matches: List[FileSearchMatch] = field(default_factory=list)
    truncated: bool = False
    files_scanned: int = 0

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "FileFindResponse":
        raw = data.get("matches") or []
        return cls(
            success=bool(data.get("success", True)),
            matches=[FileSearchMatch.from_api(m) for m in raw if isinstance(m, dict)],
            truncated=bool(data.get("truncated", False)),
            files_scanned=int(data.get("files_scanned") or 0),
        )

    def __len__(self) -> int:
        return len(self.matches)

    def __iter__(self):
        return iter(self.matches)


@dataclass
class FileReplaceEntry:
    """Per-file replacement count from ``runtime.file.replace``."""

    path: str
    replacements: int = 0

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "FileReplaceEntry":
        return cls(
            path=str(data.get("path") or ""),
            replacements=int(data.get("replacements") or 0),
        )


@dataclass
class FileReplaceResponse:
    """Response from ``runtime.file.replace``.

    When ``dry_run`` is set the counts describe what *would* have changed and no
    file on the guest was modified.
    """

    success: bool
    files: List[FileReplaceEntry] = field(default_factory=list)
    total_replacements: int = 0
    files_scanned: int = 0
    dry_run: bool = False

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "FileReplaceResponse":
        raw = data.get("files") or []
        return cls(
            success=bool(data.get("success", True)),
            files=[FileReplaceEntry.from_api(f) for f in raw if isinstance(f, dict)],
            total_replacements=int(data.get("total_replacements") or 0),
            files_scanned=int(data.get("files_scanned") or 0),
            dry_run=bool(data.get("dry_run", False)),
        )

    def __len__(self) -> int:
        return len(self.files)

    def __iter__(self):
        return iter(self.files)


@dataclass
class GitOperationResult:
    """Result of a git operation (stdout/stderr from ``git`` inside the runtime)."""

    success: bool
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    error: str = ""

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "GitOperationResult":
        return cls(
            success=bool(data.get("success")),
            exit_code=int(data.get("exit_code", 0)),
            stdout=str(data.get("stdout") or ""),
            stderr=str(data.get("stderr") or ""),
            error=str(data.get("error") or ""),
        )


class RuntimeGit:
    """Git operations for a bound :class:`Runtime` (uses ``/v1/agents/runtime/:id/git/*``).

    Only the synchronous :class:`gravixlayer.GravixLayer` client is supported here.
    With :class:`gravixlayer.AsyncGravixLayer`, use ``await client.runtime.git.clone(...)`` (etc.) instead.
    """

    def __init__(self, client: Any, runtime_id: str):
        self._client = client
        self._runtime_id = runtime_id

    @staticmethod
    def _sync_git_result(result: Any) -> GitOperationResult:
        if inspect.isawaitable(result):
            raise TypeError(
                "runtime.git only works with the synchronous GravixLayer client. "
                "With AsyncGravixLayer, use await client.runtime.git.clone(...) and related methods."
            )
        return result

    def clone(
        self,
        url: str,
        path: str,
        branch: Optional[str] = None,
        depth: Optional[int] = None,
        auth_token: Optional[str] = None,
    ) -> GitOperationResult:
        """Clone into ``path`` on the runtime.

        ``url`` must be ``http://``, ``https://``, ``ssh://``, ``git://``, or SCP-style
        (e.g. ``git@github.com:org/repo.git``). ``file://`` is not allowed.

        ``auth_token`` authenticates this clone only and is not stored in the
        checkout, so ``pull``, ``fetch``, and ``push`` each take their own token.
        """
        return self._sync_git_result(
            self._client.runtime.git.clone(
                self._runtime_id,
                url=url,
                path=path,
                branch=branch,
                depth=depth,
                auth_token=auth_token,
            )
        )

    def status(self, repository_path: str) -> GitOperationResult:
        return self._sync_git_result(self._client.runtime.git.status(self._runtime_id, repository_path=repository_path))

    def branch_list(self, repository_path: str, scope: Optional[str] = None) -> GitOperationResult:
        return self._sync_git_result(
            self._client.runtime.git.branch_list(self._runtime_id, repository_path, scope=scope)
        )

    def checkout(self, repository_path: str, ref_name: str) -> GitOperationResult:
        return self._sync_git_result(
            self._client.runtime.git.checkout(self._runtime_id, repository_path=repository_path, ref_name=ref_name)
        )

    def pull(
        self,
        repository_path: str,
        remote: Optional[str] = None,
        branch: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> GitOperationResult:
        """Pull from a remote. Pass ``auth_token`` for a private HTTPS remote."""
        return self._sync_git_result(
            self._client.runtime.git.pull(
                self._runtime_id,
                repository_path=repository_path,
                remote=remote,
                branch=branch,
                auth_token=auth_token,
            )
        )

    def push(
        self,
        repository_path: str,
        remote: Optional[str] = None,
        refspec: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> GitOperationResult:
        """Push to a remote.

        ``auth_token`` is the usual credential for a forge and takes precedence
        when ``username``/``password`` are also given.
        """
        return self._sync_git_result(
            self._client.runtime.git.push(
                self._runtime_id,
                repository_path=repository_path,
                remote=remote,
                refspec=refspec,
                username=username,
                password=password,
                auth_token=auth_token,
            )
        )

    def fetch(
        self,
        repository_path: str,
        remote: Optional[str] = None,
        auth_token: Optional[str] = None,
    ) -> GitOperationResult:
        """Fetch from a remote. Pass ``auth_token`` for a private HTTPS remote."""
        return self._sync_git_result(
            self._client.runtime.git.fetch(
                self._runtime_id, repository_path=repository_path, remote=remote, auth_token=auth_token
            )
        )

    def add(self, repository_path: str, paths: Optional[List[str]] = None) -> GitOperationResult:
        return self._sync_git_result(
            self._client.runtime.git.add(self._runtime_id, repository_path=repository_path, paths=paths)
        )

    def commit(
        self,
        repository_path: str,
        message: str,
        author_name: Optional[str] = None,
        author_email: Optional[str] = None,
        allow_empty: Optional[bool] = None,
    ) -> GitOperationResult:
        return self._sync_git_result(
            self._client.runtime.git.commit(
                self._runtime_id,
                repository_path=repository_path,
                message=message,
                author_name=author_name,
                author_email=author_email,
                allow_empty=allow_empty,
            )
        )

    def create_branch(
        self,
        repository_path: str,
        branch_name: str,
        start_point: Optional[str] = None,
    ) -> GitOperationResult:
        return self._sync_git_result(
            self._client.runtime.git.create_branch(
                self._runtime_id,
                repository_path=repository_path,
                branch_name=branch_name,
                start_point=start_point,
            )
        )

    def delete_branch(
        self,
        repository_path: str,
        branch_name: str,
        force: Optional[bool] = None,
    ) -> GitOperationResult:
        return self._sync_git_result(
            self._client.runtime.git.delete_branch(
                self._runtime_id,
                repository_path=repository_path,
                branch_name=branch_name,
                force=force,
            )
        )


@dataclass
class FileUploadResponse:
    """File upload response"""

    message: str
    path: Optional[str] = None
    size: Optional[int] = None


@dataclass
class WriteEntry:
    """Entry for a batch file write.

    Args:
        path: Destination path inside the runtime (absolute, or relative to /workspace/)
        data: File content as str, bytes, or file-like object (BinaryIO)
        mode: Optional file permissions as octal int (e.g. 0o755)
    """

    path: str
    data: Union[str, bytes, Any]  # str | bytes | BinaryIO
    mode: Optional[int] = None


@dataclass
class WriteResult:
    """Result for a single file in a batch write"""

    path: str
    name: str
    type: str
    size: Optional[int] = None
    error: Optional[str] = None


@dataclass
class WriteFilesResponse:
    """Response from multipart ``upload`` / ``write_many`` operations."""

    files: List[WriteResult]
    partial_failure: bool = False


@dataclass
class CommandRunResponse:
    """Command execution response.

    Maps the Gravix Layer command-run API response.
    """

    stdout: str
    stderr: str
    exit_code: int
    duration_ms: int
    success: bool
    error: Optional[str] = None
    timed_out: bool = False

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "CommandRunResponse":
        """Build from an API dict, ignoring unknown fields."""
        exit_code = int(data.get("exit_code", 0))
        return cls(
            stdout=str(data.get("stdout", "")),
            stderr=str(data.get("stderr", "")),
            exit_code=exit_code,
            duration_ms=int(data.get("duration_ms", 0)),
            success=bool(data["success"]) if "success" in data else exit_code == 0,
            error=data.get("error"),
            timed_out=bool(data.get("timed_out", False)),
        )


@dataclass
class CommandInfo:
    """A command that is running, or retained after it exited.

    ``pid`` is ``None`` when the command exited before it had a process id.
    """

    pid: Optional[int] = None
    command: str = ""
    args: List[str] = field(default_factory=list)
    working_dir: str = ""
    background: bool = False
    status: str = ""
    exit_code: Optional[int] = None
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    duration_ms: Optional[int] = None
    timed_out: bool = False

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "CommandInfo":
        raw_pid = data.get("pid")
        if isinstance(raw_pid, bool):
            pid = None
        elif isinstance(raw_pid, int):
            pid = raw_pid if raw_pid > 0 else None
        elif isinstance(raw_pid, str) and raw_pid.strip():
            try:
                parsed = int(raw_pid)
            except ValueError:
                pid = None
            else:
                pid = parsed if parsed > 0 else None
        else:
            pid = None
        raw_exit = data.get("exit_code")
        raw_duration = data.get("duration_ms")
        args = data.get("args")
        return cls(
            pid=pid,
            command=str(data.get("command", "")),
            args=[str(item) for item in args] if isinstance(args, list) else [],
            working_dir=str(data.get("working_dir", "")),
            background=bool(data.get("background", False)),
            status=str(data.get("status", "")),
            exit_code=None if raw_exit is None else int(raw_exit),
            started_at=data.get("started_at") if isinstance(data.get("started_at"), str) else None,
            ended_at=data.get("ended_at") if isinstance(data.get("ended_at"), str) else None,
            duration_ms=None if raw_duration is None else int(raw_duration),
            timed_out=bool(data.get("timed_out", False)),
        )


# ---------------------------------------------------------------------------
# Code execution types (Execution / Result / Logs API shapes)
# ---------------------------------------------------------------------------


@dataclass
class ExecutionResult:
    """A single result from code execution.

    Maps the API Result payload: text, html, json, png, jpeg, svg,
    markdown, chart.
    """

    text: str = ""
    html: str = ""
    json: Optional[Any] = None
    png: str = ""
    jpeg: str = ""
    svg: str = ""
    markdown: str = ""
    chart: Optional[Dict[str, Any]] = None


@dataclass
class ExecutionError:
    """Error from code execution.

    Maps the API ExecutionError payload: name, value, traceback.
    """

    name: str = ""
    value: str = ""
    traceback: str = ""


@dataclass
class ExecutionLogs:
    """Stdout/stderr from code execution.

    Maps the API Logs payload.
    """

    stdout: List[str] = field(default_factory=list)
    stderr: List[str] = field(default_factory=list)


@dataclass
class CodeRunResponse:
    """Code execution response.

    Maps the API Execution payload. Provides convenience properties
    for common access patterns so users don't need to dig into nested dicts.
    """

    results: List[ExecutionResult] = field(default_factory=list)
    logs: ExecutionLogs = field(default_factory=ExecutionLogs)
    error: Optional[ExecutionError] = None

    @property
    def text(self) -> str:
        """The primary textual result.

        A cell reports its outputs in the order they were produced, so the last
        one carries the value the code evaluated to. Code that printed instead
        of returning a value falls back to its standard output.
        """
        for result in reversed(self.results):
            if result.text:
                return result.text
        return self.stdout_text

    @property
    def stdout_text(self) -> str:
        """Get stdout as a single string."""
        return "\n".join(self.logs.stdout or [])

    @property
    def stderr_text(self) -> str:
        """Get stderr as a single string."""
        return "\n".join(self.logs.stderr or [])

    @property
    def success(self) -> bool:
        """True if no error occurred."""
        return self.error is None

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "CodeRunResponse":
        """Parse an Execution JSON dict into a typed CodeRunResponse."""
        # Parse results list
        raw_results = data.get("results") or []
        results: List[ExecutionResult] = []
        if isinstance(raw_results, list):
            for r in raw_results:
                if isinstance(r, dict):
                    results.append(
                        ExecutionResult(
                            text=r.get("text", ""),
                            html=r.get("html", ""),
                            json=r.get("json"),
                            png=r.get("png", ""),
                            jpeg=r.get("jpeg", ""),
                            svg=r.get("svg", ""),
                            markdown=r.get("markdown", ""),
                            chart=r.get("chart"),
                        )
                    )

        # Parse logs
        raw_logs = data.get("logs") or {}
        logs = ExecutionLogs(
            stdout=(raw_logs.get("stdout") or []) if isinstance(raw_logs, dict) else [],
            stderr=(raw_logs.get("stderr") or []) if isinstance(raw_logs, dict) else [],
        )

        # Parse error
        error = None
        raw_error = data.get("error")
        if raw_error and isinstance(raw_error, dict):
            error = ExecutionError(
                name=raw_error.get("name", ""),
                value=raw_error.get("value", ""),
                traceback=raw_error.get("traceback", ""),
            )
        elif raw_error and isinstance(raw_error, str):
            error = ExecutionError(value=raw_error)

        return cls(results=results, logs=logs, error=error)


@dataclass
class CodeContext:
    """Persistent execution context in a runtime.

    ``context_id`` is returned from :meth:`~gravixlayer.resources.runtime.Runtimes.create_context`
    or :meth:`Runtime.create_context` and passed to :meth:`run_code` as
    ``context_id``. A run without a context is one-shot.
    """

    context_id: str
    language: str
    cwd: str


@dataclass
class CodeContextDeleteResponse:
    """Response from deleting an execution context."""

    message: str
    context_id: Optional[str] = None


@dataclass
class Template:
    """Runtime template.

    Maps the template API response. Identical fields to TemplateInfo
    in types/templates.py — kept as a convenience alias for runtime-centric code.
    """

    id: str
    name: str
    description: str
    vcpu_count: int
    memory_mb: int
    disk_size_mb: int
    visibility: str
    created_at: str
    updated_at: str
    cloud: Optional[str] = None
    region: Optional[str] = None

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "Template":
        """Create a Template from an API response dict, ignoring unknown fields."""
        if data.get("cloud") is None and data.get("provider") is not None:
            data = {**data, "cloud": data["provider"]}
        known = {f.name for f in dataclasses.fields(cls)}
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)


@dataclass
class TemplateList:
    """List of templates response"""

    templates: List[Template]
    limit: int
    offset: int


@dataclass
class RuntimeKillResponse:
    """Runtime kill response"""

    message: str
    runtime_id: Optional[str] = None


@dataclass
class PtySession:
    """A programmatic PTY session running inside a runtime.

    The session is owned by the execution plane, not by the connection that created
    it, so it survives client disconnects and can be re-attached to at any time.
    ``status`` is ``running`` or ``exited``; ``exit_code`` is only meaningful once the
    session has exited.
    """

    session_id: str
    runtime_id: str
    pid: int = 0
    shell: str = ""
    args: List[str] = field(default_factory=list)
    working_dir: str = ""
    cols: int = 0
    rows: int = 0
    status: str = ""
    exit_code: int = 0
    created_at: Optional[str] = None

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "PtySession":
        return cls(
            session_id=str(data.get("session_id") or ""),
            runtime_id=str(data.get("runtime_id") or ""),
            pid=int(data.get("pid") or 0),
            shell=str(data.get("shell") or ""),
            args=list(data.get("args") or []),
            working_dir=str(data.get("working_dir") or ""),
            cols=int(data.get("cols") or 0),
            rows=int(data.get("rows") or 0),
            status=str(data.get("status") or ""),
            exit_code=int(data.get("exit_code") or 0),
            created_at=data.get("created_at"),
        )


@dataclass
class PtyInputResponse:
    """Response from ``runtime.pty.send_input``."""

    success: bool
    bytes_written: int = 0


class Execution:
    """Unified result wrapper for code or command execution.

    Wraps either a CodeRunResponse or CommandRunResponse, providing a
    consistent interface regardless of execution type. Uses a cached type
    check for fast property access.
    """

    __slots__ = ("_response", "_is_command")

    def __init__(self, response: Union[CodeRunResponse, CommandRunResponse]):
        self._response = response
        self._is_command = isinstance(response, CommandRunResponse)

    @property
    def logs(self) -> Dict[str, List[str]]:
        """Get execution logs with stdout and stderr."""
        if not self._is_command:
            resp: CodeRunResponse = self._response
            return {
                "stdout": list(resp.logs.stdout),
                "stderr": list(resp.logs.stderr),
            }
        cmd_resp: CommandRunResponse = self._response
        result: Dict[str, List[str]] = {"stdout": [], "stderr": []}
        if cmd_resp.stdout:
            result["stdout"] = cmd_resp.stdout.split("\n")
        if cmd_resp.stderr:
            result["stderr"] = cmd_resp.stderr.split("\n")
        return result

    @property
    def stdout(self) -> str:
        """Get standard output as a string."""
        if self._is_command:
            return self._response.stdout or ""
        return self._response.stdout_text

    @property
    def stderr(self) -> str:
        """Get standard error as a string."""
        if self._is_command:
            return self._response.stderr or ""
        return self._response.stderr_text

    @property
    def text(self) -> str:
        """Get the primary text output."""
        if self._is_command:
            return self._response.stdout or ""
        return self._response.text

    @property
    def exit_code(self) -> int:
        """Get the exit code of the execution."""
        return self._response.exit_code if self._is_command else 0

    @property
    def success(self) -> bool:
        """Check if execution was successful."""
        if self._is_command:
            return self._response.success
        return self._response.error is None

    @property
    def error(self) -> Optional[Any]:
        """Get execution error if any."""
        return self._response.error

    @property
    def results(self) -> List[ExecutionResult]:
        """Get rich results (only for code execution)."""
        if self._is_command:
            return []
        return self._response.results

    @property
    def duration_ms(self) -> int:
        """Get execution duration in milliseconds (command execution only)."""
        if self._is_command:
            return self._response.duration_ms
        return 0

    @property
    def timed_out(self) -> bool:
        """True when a command was killed because it reached its deadline."""
        if self._is_command:
            return bool(getattr(self._response, "timed_out", False))
        return False

    def __repr__(self) -> str:
        kind = "command" if self._is_command else "code"
        return f"Execution(type={kind}, success={self.success})"


# ---------------------------------------------------------------------------
# Module-level constants (computed once at import time, shared by resources)
# ---------------------------------------------------------------------------

_RUNTIME_KNOWN_FIELDS: frozenset = frozenset(f.name for f in dataclasses.fields(Runtime) if not f.name.startswith("_"))

_METRICS_FIELDS: frozenset = frozenset(f.name for f in dataclasses.fields(RuntimeMetrics))
_LIVE_METRICS_FIELDS: frozenset = frozenset(f.name for f in dataclasses.fields(RuntimeLiveMetrics))

_RUNTIME_DEFAULTS: Dict[str, Any] = {
    "metadata": {},
    "template": None,
    "template_id": None,
    "started_at": None,
    "timeout_at": None,
    "cpu_count": None,
    "memory_mb": None,
    "ended_at": None,
}


class RuntimeBrowserBound:
    """Bound view of ``client.runtime.browser`` minus ``runtime_id``.

    First-class computer-use: ``runtime.browser.goto(url)`` auto-opens the
    default browser and navigates; actions accept a ref (``"e3"``), a
    selector dict, or ``(x, y)`` coords.
    """

    __slots__ = ("_runtime",)

    def __init__(self, runtime: "Runtime") -> None:
        object.__setattr__(self, "_runtime", runtime)

    def _rc(self) -> tuple[str, Any]:
        r = object.__getattribute__(self, "_runtime")
        r._require_alive()
        return r.runtime_id, r._client

    def open(
        self,
        engine: str = "chromium",
        headless: bool = False,
        profile_dir: str = "",
        args: Optional[List[str]] = None,
        url: str = "",
        captcha_policy: str = "",
        fingerprint: Any = None,
        block_resources: Optional[List[str]] = None,
        sign_agent_url: str = "",
        sign_key_seed: str = "",
        persona: str = "",
        captcha_solver: Any = None,
        stealth: bool = False,
        allowed_domains: str = "",
        ignore_cert_errors: bool = False,
        metadata: Optional[Dict[str, str]] = None,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.open(
            rid,
            engine=engine,
            headless=headless,
            profile_dir=profile_dir,
            args=args,
            url=url,
            captcha_policy=captcha_policy,
            fingerprint=fingerprint,
            block_resources=block_resources,
            sign_agent_url=sign_agent_url,
            sign_key_seed=sign_key_seed,
            persona=persona,
            captcha_solver=captcha_solver,
            stealth=stealth,
            allowed_domains=allowed_domains,
            ignore_cert_errors=ignore_cert_errors,
            metadata=metadata,
        )

    def goto(self, url: str, target_id: str = "", wait_until: str = "load", timeout_ms: int = 30_000) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.goto(rid, url, target_id=target_id, wait_until=wait_until, timeout_ms=timeout_ms)

    def close(self, browser_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.close(rid, browser_id)

    def list(self) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.list(rid)

    def status(self, browser_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.status(rid, browser_id)

    def navigate(
        self, browser_id: str, url: str, target_id: str = "", wait_until: str = "load", timeout_ms: int = 30_000
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.navigate(
            rid, browser_id, url, target_id=target_id, wait_until=wait_until, timeout_ms=timeout_ms
        )

    def command(self, browser_id: str, verb: str, target_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.command(rid, browser_id, verb, target_id)

    def back(self, browser_id: str, target_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.back(rid, browser_id, target_id)

    def forward(self, browser_id: str, target_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.forward(rid, browser_id, target_id)

    def reload(self, browser_id: str, target_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.reload(rid, browser_id, target_id)

    def activate(self, browser_id: str, target_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.activate(rid, browser_id, target_id)

    def screenshot(
        self,
        browser_id: str,
        target_id: str = "",
        format: str = "png",
        full_page: bool = False,
        element: Any = None,
        quality: int = 0,
        wait_stable_ms: int = 0,
        timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.screenshot(
            rid,
            browser_id,
            target_id=target_id,
            format=format,
            full_page=full_page,
            element=element,
            quality=quality,
            wait_stable_ms=wait_stable_ms,
            timeout_ms=timeout_ms,
        )

    def snapshot(
        self,
        browser_id: str,
        target_id: str = "",
        viewport_only: bool = True,
        diff: str = "",
        filter_role: str = "",
        filter_name: str = "",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.snapshot(
            rid,
            browser_id,
            target_id=target_id,
            viewport_only=viewport_only,
            diff=diff,
            filter_role=filter_role,
            filter_name=filter_name,
        )

    def evaluate(
        self,
        browser_id: str,
        expression: str,
        target_id: str = "",
        await_promise: bool = True,
        timeout_ms: int = 30_000,
        world: str = "isolated",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.evaluate(
            rid,
            browser_id,
            expression,
            target_id=target_id,
            await_promise=await_promise,
            timeout_ms=timeout_ms,
            world=world,
        )

    def click(
        self,
        browser_id: str,
        target: Any,
        target_id: str = "",
        button: str = "left",
        click_count: int = 1,
        settle: bool = True,
        settle_timeout_ms: int = 0,
        force: bool = False,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.click(
            rid,
            browser_id,
            target,
            target_id=target_id,
            button=button,
            click_count=click_count,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def dblclick(
        self,
        browser_id: str,
        target: Any,
        target_id: str = "",
        button: str = "left",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.dblclick(
            rid,
            browser_id,
            target,
            target_id=target_id,
            button=button,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def hover(
        self,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.hover(
            rid,
            browser_id,
            target,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def fill(
        self,
        browser_id: str,
        target: Any,
        text: str = "",
        target_id: str = "",
        secret_ref: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.fill(
            rid,
            browser_id,
            target,
            text,
            target_id=target_id,
            secret_ref=secret_ref,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def type(
        self,
        browser_id: str,
        target: Any,
        text: str,
        target_id: str = "",
        delay_ms: int = 0,
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.type(
            rid,
            browser_id,
            target,
            text,
            target_id=target_id,
            delay_ms=delay_ms,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def press(
        self,
        browser_id: str,
        key: str,
        target: Any = None,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.press(
            rid,
            browser_id,
            key,
            target=target,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def hotkey(
        self,
        browser_id: str,
        keys: List[str],
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.hotkey(
            rid,
            browser_id,
            keys,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def scroll(
        self,
        browser_id: str,
        target: Any = None,
        target_id: str = "",
        dx: int = 0,
        dy: int = 0,
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.scroll(
            rid,
            browser_id,
            target=target,
            target_id=target_id,
            dx=dx,
            dy=dy,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def dialog(
        self,
        browser_id: str,
        accept: bool = True,
        prompt_text: str = "",
        auto_dismiss: bool = False,
        target_id: str = "",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.dialog(
            rid, browser_id, accept=accept, prompt_text=prompt_text, auto_dismiss=auto_dismiss, target_id=target_id
        )

    def targets(self, browser_id: str, url: str = "", activate: bool = True, context_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.targets(rid, browser_id, url=url, activate=activate, context_id=context_id)

    def events(self, browser_id: str, since: int = 0, wait_ms: int = 0) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.events(rid, browser_id, since=since, wait_ms=wait_ms)

    def create_context(self, browser_id: str, proxy: str = "", storage_state: Any = None) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.create_context(rid, browser_id, proxy=proxy, storage_state=storage_state)

    def contexts(self, browser_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.contexts(rid, browser_id)

    def delete_context(self, browser_id: str, context_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.delete_context(rid, browser_id, context_id)

    def export_storage(self, browser_id: str, context_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.export_storage(rid, browser_id, context_id=context_id)

    def import_storage(self, browser_id: str, storage_state: Any, context_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.import_storage(rid, browser_id, storage_state, context_id=context_id)

    def downloads(self, browser_id: str, wait_name: str = "", timeout_ms: int = 0) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.downloads(rid, browser_id, wait_name=wait_name, timeout_ms=timeout_ms)

    def download(self, browser_id: str, download_id: str, meta_only: bool = False) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.download(rid, browser_id, download_id, meta_only=meta_only)

    def pdf(
        self,
        browser_id: str,
        target_id: str,
        landscape: bool = False,
        print_background: bool = True,
        page_ranges: str = "",
        paper_width_in: float = 0.0,
        paper_height_in: float = 0.0,
        margins_in: Optional[Dict[str, float]] = None,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.pdf(
            rid,
            browser_id,
            target_id,
            landscape=landscape,
            print_background=print_background,
            page_ranges=page_ranges,
            paper_width_in=paper_width_in,
            paper_height_in=paper_height_in,
            margins_in=margins_in,
        )

    def view(
        self,
        browser_id: str,
        target_id: str = "",
        fps: int = 0,
        quality: int = 0,
        role: str = "",
        rotate_token: bool = False,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.view(
            rid, browser_id, target_id=target_id, fps=fps, quality=quality, role=role, rotate_token=rotate_token
        )

    def set_control_mode(self, browser_id: str, mode: str) -> Any:
        """Live-view takeover mode ``shared`` | ``human`` | ``agent`` —
        same contract as the desktop's control mode."""
        rid, client = self._rc()
        return client.runtime.browser.set_control_mode(rid, browser_id, mode)

    def select(
        self,
        browser_id: str,
        target: Any,
        option: str,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.select(
            rid,
            browser_id,
            target,
            option,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def check(
        self,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.check(
            rid,
            browser_id,
            target,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def uncheck(
        self,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.uncheck(
            rid,
            browser_id,
            target,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def focus(
        self,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.focus(
            rid,
            browser_id,
            target,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def blur(
        self,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.blur(
            rid,
            browser_id,
            target,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def scroll_into_view(
        self,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.scroll_into_view(
            rid,
            browser_id,
            target,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def drag_to(
        self,
        browser_id: str,
        target: Any,
        drop_target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.drag_to(
            rid,
            browser_id,
            target,
            drop_target,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def upload(
        self,
        browser_id: str,
        target: Any,
        paths: List[str],
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.upload(
            rid,
            browser_id,
            target,
            paths,
            target_id=target_id,
            settle=settle,
            force=force,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
        )

    def emulate(
        self,
        browser_id: str,
        target_id: str = "",
        viewport: Optional[Dict[str, Any]] = None,
        geolocation: Optional[Dict[str, Any]] = None,
        timezone: str = "",
        locale: str = "",
        user_agent: str = "",
        mobile: Optional[bool] = None,
        touch: Optional[bool] = None,
        color_scheme: str = "",
        context_id: str = "",
        clear: bool = False,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.emulate(
            rid,
            browser_id,
            target_id=target_id,
            viewport=viewport,
            geolocation=geolocation,
            timezone=timezone,
            locale=locale,
            user_agent=user_agent,
            mobile=mobile,
            touch=touch,
            color_scheme=color_scheme,
            context_id=context_id,
            clear=clear,
        )

    def intercept(self, browser_id: str, rules: List[Dict[str, Any]], target_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.intercept(rid, browser_id, rules, target_id=target_id)

    def intercept_clear(self, browser_id: str, rule_ids: Optional[List[str]] = None, target_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.intercept_clear(rid, browser_id, rule_ids=rule_ids, target_id=target_id)

    def auth(
        self,
        browser_id: str,
        username: str = "",
        password: str = "",
        secret_ref: str = "",
        clear: bool = False,
        target_id: str = "",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.auth(
            rid,
            browser_id,
            username=username,
            password=password,
            secret_ref=secret_ref,
            clear=clear,
            target_id=target_id,
        )

    def extension_load(self, browser_id: str, path: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.extension_load(rid, browser_id, path)

    def extension_unload(self, browser_id: str, extension_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.extension_unload(rid, browser_id, extension_id)

    def cdp_endpoint(self, browser_id: str, port: int = 0, token: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.cdp_endpoint(rid, browser_id, port=port, token=token)

    def cdp_endpoint_stop(self, browser_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.cdp_endpoint_stop(rid, browser_id)

    def approval_request(self, browser_id: str, message: str, timeout_ms: int = 0) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.approval_request(rid, browser_id, message, timeout_ms=timeout_ms)

    def approval_resolve(self, browser_id: str, approval_id: str, approved: bool, note: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.approval_resolve(rid, browser_id, approval_id, approved, note=note)

    def content(self, browser_id: str, target_id: str = "", format: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.content(rid, browser_id, target_id, format=format)

    def cookies(self, browser_id: str, context_id: str = "", url: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.cookies(rid, browser_id, context_id=context_id, url=url)

    def set_cookie(
        self,
        browser_id: str,
        name: str,
        value: str,
        url: str = "",
        context_id: str = "",
        attrs: Optional[Dict[str, Any]] = None,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.set_cookie(
            rid, browser_id, name, value, url=url, context_id=context_id, attrs=attrs
        )

    def delete_cookie(self, browser_id: str, name: str, url: str = "", context_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.delete_cookie(rid, browser_id, name, url=url, context_id=context_id)

    def clear_cookies(self, browser_id: str, context_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.clear_cookies(rid, browser_id, context_id=context_id)

    def download_delete(self, browser_id: str, download_id: str, delete_file: bool = False) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.download_delete(rid, browser_id, download_id, delete_file=delete_file)

    def recording_start(self, browser_id: str, target_id: str, fps: int = 0, quality: int = 0, format: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.recording_start(
            rid, browser_id, target_id, fps=fps, quality=quality, format=format
        )

    def recording_stop(self, browser_id: str, target_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.recording_stop(rid, browser_id, target_id)

    def recording_export(self, browser_id: str, recording_id: str, dest_dir: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.recording_export(rid, browser_id, recording_id, dest_dir)

    def profile_export(self, browser_id: str, dest_path: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.profile_export(rid, browser_id, dest_path=dest_path)

    def profile_import(self, browser_id: str, archive_path: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.profile_import(rid, browser_id, archive_path)

    def replay(
        self,
        browser_id: str,
        steps: List[Dict[str, Any]],
        stop_on_fail: bool = False,
        step_timeout_ms: int = 0,
        target_id: str = "",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.replay(
            rid, browser_id, steps, stop_on_fail=stop_on_fail, step_timeout_ms=step_timeout_ms, target_id=target_id
        )

    def fork(self, browser_id: str, count: int = 1, url: str = "", target_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.fork(rid, browser_id, count=count, url=url, target_id=target_id)

    def fill_form(
        self,
        browser_id: str,
        fields: List[Dict[str, Any]],
        target_id: str = "",
        settle: bool = True,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.fill_form(
            rid,
            browser_id,
            fields,
            target_id=target_id,
            settle=settle,
            settle_timeout_ms=settle_timeout_ms,
            target_timeout_ms=target_timeout_ms,
            idempotency_key=idempotency_key,
            wait=wait,
        )

    def fetch(
        self,
        browser_id: str,
        url: str,
        target_id: str = "",
        timeout_ms: int = 0,
        max_bytes: int = 0,
        disable_cache: bool = False,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.fetch(
            rid,
            browser_id,
            url,
            target_id=target_id,
            timeout_ms=timeout_ms,
            max_bytes=max_bytes,
            disable_cache=disable_cache,
        )

    def pause_rules(self, browser_id: str, rules: List[Dict[str, str]]) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.pause_rules(rid, browser_id, rules)

    def captcha_solve(self, browser_id: str, token: str, target_id: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.captcha_solve(rid, browser_id, token, target_id=target_id)

    def wait_control(self, browser_id: str, mode: str, timeout_ms: int = 0) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.wait_control(rid, browser_id, mode, timeout_ms=timeout_ms)

    def action_status(self, browser_id: str, command_id: str, wait_ms: int = 0) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.action_status(rid, browser_id, command_id, wait_ms=wait_ms)

    def action_cancel(self, browser_id: str, command_id: str, grace_ms: int = 0) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.action_cancel(rid, browser_id, command_id, grace_ms=grace_ms)

    def bidi_endpoint(self, browser_id: str, port: int = 0, token: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.browser.bidi_endpoint(rid, browser_id, port=port, token=token)

    def bidi_endpoint_stop(self, browser_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.browser.bidi_endpoint_stop(rid, browser_id)


class RuntimeDesktopBound:
    """Bound view of ``client.runtime.desktop`` minus ``runtime_id``."""

    __slots__ = ("_runtime",)

    def __init__(self, runtime: "Runtime") -> None:
        object.__setattr__(self, "_runtime", runtime)

    def _rc(self) -> tuple[str, Any]:
        r = object.__getattribute__(self, "_runtime")
        r._require_alive()
        return r.runtime_id, r._client

    def enable(
        self,
        width: int = 0,
        height: int = 0,
        depth: int = 0,
        wm: str = "",
        display: str = "",
        mode: str = "",
        dpi: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.enable(
            rid, width=width, height=height, depth=depth, wm=wm, display=display, mode=mode, dpi=dpi
        )

    def disable(self) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.disable(rid)

    def status(self) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.status(rid)

    def info(self) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.info(rid)

    def position(self) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.position(rid)

    def keys(self) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.keys(rid)

    def screenshot(
        self,
        format: str = "png",
        region: Optional[Dict[str, int]] = None,
        quality: int = 0,
        scale_pct: int = 0,
        wait_stable_ms: int = 0,
        timeout_ms: int = 0,
        max_width: int = 0,
        max_height: int = 0,
        cursor: bool = False,
        if_rev: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.screenshot(
            rid,
            format=format,
            region=region,
            quality=quality,
            scale_pct=scale_pct,
            wait_stable_ms=wait_stable_ms,
            timeout_ms=timeout_ms,
            max_width=max_width,
            max_height=max_height,
            cursor=cursor,
            if_rev=if_rev,
        )

    def click(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        click_count: int = 0,
        modifiers: Optional[List[str]] = None,
        coordinate_space: str = "",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.click(
            rid, x, y, button, click_count=click_count, modifiers=modifiers, coordinate_space=coordinate_space
        )

    def down(
        self,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        modifiers: Optional[List[str]] = None,
        coordinate_space: str = "",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.down(rid, x, y, button, modifiers=modifiers, coordinate_space=coordinate_space)

    def up(
        self,
        button: str = "left",
        x: Optional[int] = None,
        y: Optional[int] = None,
        modifiers: Optional[List[str]] = None,
        coordinate_space: str = "",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.up(rid, button, x=x, y=y, modifiers=modifiers, coordinate_space=coordinate_space)

    def drag(
        self,
        to_x: int,
        to_y: int,
        x: Optional[int] = None,
        y: Optional[int] = None,
        button: str = "left",
        steps: int = 0,
        duration_ms: int = 0,
        modifiers: Optional[List[str]] = None,
        coordinate_space: str = "",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.drag(
            rid,
            to_x,
            to_y,
            x=x,
            y=y,
            button=button,
            steps=steps,
            duration_ms=duration_ms,
            modifiers=modifiers,
            coordinate_space=coordinate_space,
        )

    def move(self, x: int, y: int, coordinate_space: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.move(rid, x, y, coordinate_space=coordinate_space)

    def scroll(
        self,
        dx: int = 0,
        dy: int = 0,
        x: Optional[int] = None,
        y: Optional[int] = None,
        modifiers: Optional[List[str]] = None,
        coordinate_space: str = "",
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.scroll(rid, x, y, dx, dy, modifiers=modifiers, coordinate_space=coordinate_space)

    def type(self, text: str, delay_ms: int = 0, mode: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.type(rid, text, delay_ms=delay_ms, mode=mode)

    def press(self, key: str, modifiers: Optional[List[str]] = None) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.press(rid, key, modifiers=modifiers)

    def hotkey(self, keys: List[str], modifiers: Optional[List[str]] = None) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.hotkey(rid, keys, modifiers=modifiers)

    def get_clipboard(self) -> str:
        rid, client = self._rc()
        return client.runtime.desktop.get_clipboard(rid)

    def set_clipboard(self, text: str) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.set_clipboard(rid, text)

    def wait_stable(self, stable_ms: int = 300, timeout_ms: int = 10_000) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.wait_stable(rid, stable_ms, timeout_ms)

    def view(
        self, fps: int = 0, quality: int = 0, rotate_token: bool = False, role: str = "", window_id: int = 0
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.view(
            rid, fps=fps, quality=quality, rotate_token=rotate_token, role=role, window_id=window_id
        )

    def stop_view(self) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.stop_view(rid)

    # -- agent step ---------------------------------------------------------

    def act(
        self,
        actions: List[Dict[str, Any]],
        settle_ms: int = 0,
        timeout_ms: int = 0,
        observe: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """One agent step: batched inputs → settle → observation."""
        rid, client = self._rc()
        return client.runtime.desktop.act(rid, actions, settle_ms=settle_ms, timeout_ms=timeout_ms, observe=observe)

    # -- geometry / windows / apps ------------------------------------------

    def resize(self, width: int, height: int, dpi: int = 0) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.resize(rid, width, height, dpi=dpi)

    def windows(self, window_class: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.windows(rid, window_class)

    def window_op(self, window_id: int, op: str, x: int = 0, y: int = 0, w: int = 0, h: int = 0) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.window_op(rid, window_id, op, x=x, y=y, w=w, h=h)

    def focus_window(self, window_id: int) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.focus_window(rid, window_id)

    def close_window(self, window_id: int) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.close_window(rid, window_id)

    def move_window(self, window_id: int, x: int, y: int) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.move_window(rid, window_id, x, y)

    def resize_window(self, window_id: int, w: int, h: int) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.resize_window(rid, window_id, w, h)

    def apps(self) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.apps(rid)

    def launch_app(
        self, app: str, uri: str = "", wait_window: bool = False, timeout_ms: int = 0, user: Optional[str] = None
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.launch_app(
            rid, app, uri=uri, wait_window=wait_window, timeout_ms=timeout_ms, user=user
        )

    def open(self, target: str, wait_window: bool = False, timeout_ms: int = 0, user: Optional[str] = None) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.open(rid, target, wait_window=wait_window, timeout_ms=timeout_ms, user=user)

    # -- session plane -------------------------------------------------------

    def components(self) -> Any:
        """Component states: ``{present, display, user, components: [...]}``."""
        rid, client = self._rc()
        return client.runtime.desktop.components(rid)

    def component(self, name: str, op: str) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.component(rid, name, op)

    def start_component(self, name: str) -> Any:
        return self.component(name, "start")

    def stop_component(self, name: str) -> Any:
        return self.component(name, "stop")

    def restart_component(self, name: str) -> Any:
        return self.component(name, "restart")

    def logs(self, name: str, cursor: str = "", max_entries: int = 0, priority: str = "") -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.logs(rid, name, cursor=cursor, max_entries=max_entries, priority=priority)

    # -- simple mouse/keyboard conveniences ----------------------------------

    def left_click(self, x: Optional[int] = None, y: Optional[int] = None, **kwargs) -> Any:
        return self.click(x, y, "left", **kwargs)

    def double_click(self, x: Optional[int] = None, y: Optional[int] = None, **kwargs) -> Any:
        return self.click(x, y, "left", click_count=2, **kwargs)

    def right_click(self, x: Optional[int] = None, y: Optional[int] = None, **kwargs) -> Any:
        return self.click(x, y, "right", **kwargs)

    def middle_click(self, x: Optional[int] = None, y: Optional[int] = None, **kwargs) -> Any:
        return self.click(x, y, "middle", **kwargs)

    def mouse_press(self, button: str = "left", x: Optional[int] = None, y: Optional[int] = None, **kwargs) -> Any:
        return self.down(x, y, button, **kwargs)

    def mouse_release(self, button: str = "left", x: Optional[int] = None, y: Optional[int] = None, **kwargs) -> Any:
        return self.up(button, x=x, y=y, **kwargs)

    def move_mouse(self, x: int, y: int, **kwargs) -> Any:
        return self.move(x, y, **kwargs)

    def write(self, text: str, delay_ms: int = 0, mode: str = "") -> Any:
        """Type text — same as ``type`` without shadowing the builtin."""
        return self.type(text, delay_ms=delay_ms, mode=mode)

    def clipboard_image(self) -> bytes:
        rid, client = self._rc()
        return client.runtime.desktop.clipboard_image(rid)

    def set_clipboard_image(self, png: bytes) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.set_clipboard_image(rid, png)

    # -- accessibility, recordings, takeover -----------------------------------

    def a11y_snapshot(
        self,
        scope: str = "",
        app: str = "",
        pid: int = 0,
        max_depth: int = 0,
        limit: int = 0,
        visible_only: Optional[bool] = None,
        roles: Optional[List[str]] = None,
        name: str = "",
        diff: bool = False,
        rev: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.a11y_snapshot(
            rid,
            scope=scope,
            app=app,
            pid=pid,
            max_depth=max_depth,
            limit=limit,
            visible_only=visible_only,
            roles=roles,
            name=name,
            diff=diff,
            rev=rev,
        )

    def a11y_find(self, role: str = "", name: str = "", ref: str = "", max: int = 0) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.a11y_find(rid, role=role, name=name, ref=ref, max=max)

    def a11y_action(
        self,
        op: str,
        ref: str,
        action: str = "",
        action_index: int = 0,
        text: str = "",
        value: Optional[float] = None,
        timeout_ms: int = 0,
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.a11y_action(
            rid, op, ref, action=action, action_index=action_index, text=text, value=value, timeout_ms=timeout_ms
        )

    def start_recording(
        self, include: Optional[List[str]] = None, label: str = "", window_id: int = 0, dir: str = ""
    ) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.start_recording(rid, include=include, label=label, window_id=window_id, dir=dir)

    def recordings(self) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.recordings(rid)

    def recording(self, rec_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.recording(rid, rec_id)

    def stop_recording(self, rec_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.stop_recording(rid, rec_id)

    def mark_recording(self, rec_id: str, label: str) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.mark_recording(rid, rec_id, label)

    def delete_recording(self, rec_id: str) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.delete_recording(rid, rec_id)

    def recording_video(self, rec_id: str) -> bytes:
        """The recording's MP4 bytes (playable while still recording)."""
        rid, client = self._rc()
        return client.runtime.desktop.recording_video(rid, rec_id)

    def recording_trajectory(self, rec_id: str) -> bytes:
        """The recording's event trajectory (ndjson) as bytes."""
        rid, client = self._rc()
        return client.runtime.desktop.recording_trajectory(rid, rec_id)

    def set_control_mode(self, mode: str) -> Any:
        rid, client = self._rc()
        return client.runtime.desktop.set_control_mode(rid, mode)
