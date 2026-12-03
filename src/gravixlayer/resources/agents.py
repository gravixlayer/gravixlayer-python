"""
Agent Deployment resource for synchronous client.

Provides methods for building agent templates from source, deploying agents,
invoking deployed agents, and managing agent lifecycle.

API endpoints:
    POST   /v1/agents/template/build-agent   (multipart: archive + metadata)
    GET    /v1/agents/template/builds/:build_id/status
    POST   /v1/agents/deploy
    GET    /v1/agents/:agent_id/endpoint
    DELETE /v1/agents/:agent_id
"""

import io
from urllib.parse import urlencode
import json
import os
import shlex
import sys
import tarfile
import time
import logging
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Union


def _load_dotenv(source_dir: Path) -> Dict[str, str]:
    """Read a .env file from the source directory and return key-value pairs.

    Supports KEY=VALUE lines, quoted values, and comments. Skips blank lines
    and lines starting with '#'. Does NOT modify ``os.environ``.
    """
    result: Dict[str, str] = {}
    for env_file in (source_dir / ".env", source_dir / "gravixlayer" / ".env.local"):
        if not env_file.is_file():
            continue
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if key:
                result[key] = value
    return result


def _normalize_framework(framework: str) -> str:
    normalized = framework.strip().lower().replace("_", "-")
    if normalized in {"a2a", "a2a-native"}:
        raise ValueError(
            "a2a is a protocol, not an agent framework; use framework langgraph, "
            "langchain, google-adk, or python and enable A2A separately"
        )
    aliases = {
        "google-adk": "google-adk",
        "google_adk": "google-adk",
        "openai": "openai-agents",
        "openai-agents": "openai-agents",
        "claude": "anthropic",
        "claude-agent": "anthropic",
        "claude-agent-sdk": "anthropic",
        "strands-agents": "strands",
    }
    return aliases.get(normalized, normalized)


def _infer_agent_source(source_dir: Path) -> Dict[str, Any]:
    inferred: Dict[str, Any] = {"ports": []}
    langgraph = _read_langgraph_config(source_dir)
    if langgraph:
        inferred.update(langgraph)
        inferred["framework"] = "langgraph"

    deps = _read_dependency_names(source_dir)
    if not inferred.get("framework"):
        inferred["framework"] = _infer_framework_from_dependencies(deps)
    if not inferred.get("ports") and inferred.get("framework") in {"langgraph", "langchain", "google-adk"}:
        inferred["ports"] = [8000]
    return inferred


def _read_langgraph_config(source_dir: Path) -> Dict[str, Any]:
    path = source_dir / "langgraph.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text())
    result: Dict[str, Any] = {}
    python_version = str(data.get("python_version") or "").strip()
    if python_version:
        result["python_version"] = ".".join(python_version.split(".")[:2])
    graphs = data.get("graphs") or {}
    if isinstance(graphs, dict):
        selected = graphs.get("agent") if "agent" in graphs else next(iter(graphs.values()), None)
        target = _target_from_langgraph_value(selected)
        if target:
            result["target"] = target
    return result


def _target_from_langgraph_value(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return str(value.get("path") or "").strip()
    return ""


def _read_dependency_names(source_dir: Path) -> list[str]:
    deps: list[str] = []
    requirements = source_dir / "requirements.txt"
    if requirements.is_file():
        for line in requirements.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("-"):
                continue
            deps.append(_normalize_dependency_name(line))
    pyproject = source_dir / "pyproject.toml"
    if pyproject.is_file():
        raw = pyproject.read_text().lower()
        for dep in (
            "langgraph",
            "langchain",
            "langchain-core",
            "crewai",
            "google-adk",
            "openai-agents",
            "anthropic",
            "claude-agent-sdk",
            "strands-agents",
        ):
            if dep in raw:
                deps.append(dep)
    return sorted(set(deps))


def _normalize_dependency_name(spec: str) -> str:
    name = spec.strip().split("[")[0]
    for marker in (">", "<", "=", "!", "~", ";", " "):
        name = name.split(marker)[0]
    return name.lower().replace("_", "-")


def _infer_framework_from_dependencies(deps: list[str]) -> str:
    if "langgraph" in deps:
        return "langgraph"
    if "crewai" in deps:
        return "crewai"
    if "google-adk" in deps:
        return "google-adk"
    if "openai-agents" in deps:
        return "openai-agents"
    if "strands-agents" in deps:
        return "strands"
    if "claude-agent-sdk" in deps:
        return "anthropic"
    if any(dep == "langchain" or dep.startswith("langchain-") for dep in deps):
        return "langchain"
    return "python"


# Production runtime is invoked as a Python module so it resolves through the
# same interpreter that installed `gravixlayer` (no shell wrapper, no console
# script dependency, no PATH ambiguity).
_AGENT_RUNTIME_PREFIX = ("python", "-m", "gravixlayer.runtime.autoserve")

# Default HTTP listen port when the caller does not specify ports / http_port.
DEFAULT_AGENT_HTTP_PORT = 8000


def _normalize_ports(ports: Optional[list]) -> list:
    """Return a non-empty ports list; empty becomes [DEFAULT_AGENT_HTTP_PORT]."""
    if ports:
        return list(ports)
    return [DEFAULT_AGENT_HTTP_PORT]


def _resolve_primary_http_port(http_port: int = 0, ports: Optional[list] = None) -> int:
    """Resolve the primary HTTP port: explicit value, else first port, else default."""
    if http_port and int(http_port) > 0:
        return int(http_port)
    for p in ports or []:
        if p is not None and int(p) > 0:
            return int(p)
    return DEFAULT_AGENT_HTTP_PORT


def _native_autoserve_entrypoint(
    framework: str,
    ports: Optional[list],
    target: str = "",
    protocols: Optional[list] = None,
) -> str:
    canonical = _normalize_framework(framework)
    if canonical not in {"langgraph", "langchain", "google-adk"}:
        return ""
    port = _resolve_primary_http_port(0, ports)
    command = [
        *_AGENT_RUNTIME_PREFIX,
        "--framework",
        canonical,
        "--root",
        "/app",
        "--host",
        "0.0.0.0",
        "--port",
        str(port),
    ]
    protocol_values = []
    for protocol in protocols or []:
        value = str(protocol).strip().lower()
        if value and value not in protocol_values:
            protocol_values.append(value)
    if protocol_values:
        command.extend(["--protocols", ",".join(protocol_values)])
    if canonical == "langgraph" and target:
        command.extend(["--target", target])
    return " ".join(shlex.quote(part) for part in command)


from .._cli_progress import AGENT_BUILD_PHASE_LABELS, PhaseSpinner, fmt_duration, next_display_stage
from ..types.agents import (
    AgentBuildRequest,
    AgentBuildResponse,
    AgentBuildStatusResponse,
    AgentBuildStatus,
    AgentDeployRequest,
    AgentDeployResponse,
    AgentEndpoint,
    AgentDestroyResponse,
    AgentCard,
    _parse_build_response,
    _parse_build_status,
    _parse_deploy_response,
    _parse_agent_endpoint,
    _parse_destroy_response,
    Quota,
    _QUOTA_FIELDS,
    BillingSummary,
    BillingHistory,
    UsageChart,
    _parse_billing_summary,
    _parse_billing_history,
    _parse_usage_chart,
)

logger = logging.getLogger(__name__)

# Default patterns to exclude when archiving agent project source.
_ARCHIVE_EXCLUDE_PATTERNS = frozenset({
    "__pycache__",
    ".git",
    ".venv",
    "venv",
    "env",
    ".env",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
    "*.egg-info",
    ".DS_Store",
})


class AgentBuildError(Exception):
    """Raised when an agent template build fails."""

    def __init__(
        self,
        build_id: str,
        message: str,
        status: Optional[AgentBuildStatusResponse] = None,
    ):
        self.build_id = build_id
        self.status = status
        super().__init__(f"Agent build {build_id} failed: {message}")


class AgentBuildTimeoutError(AgentBuildError):
    """Raised when an agent template build exceeds the timeout."""

    def __init__(
        self,
        build_id: str,
        timeout_secs: int,
        status: Optional[AgentBuildStatusResponse] = None,
    ):
        self.timeout_secs = timeout_secs
        super().__init__(
            build_id,
            f"Build did not complete within {timeout_secs}s",
            status=status,
        )


def _excluded_archive_name(name: str) -> bool:
    """Secret env files stay out of the archive.

    ``.env`` and ``gravixlayer/.env.local`` are still loaded into the build environment.
    """
    return name == ".env" or name.startswith(".env.") or name == ".envrc"


def _create_source_archive(source: Union[str, Path]) -> bytes:
    """Create a tar.gz archive from a local directory.

    Args:
        source: Path to the agent project directory.

    Returns:
        Bytes of the tar.gz archive.

    Raises:
        FileNotFoundError: If the source directory does not exist.
        ValueError: If the source is not a directory.
    """
    source_path = Path(source).resolve()
    if not source_path.exists():
        raise FileNotFoundError(f"Source directory not found: {source_path}")
    if not source_path.is_dir():
        raise ValueError(f"Source must be a directory: {source_path}")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for entry in sorted(source_path.rglob("*")):
            rel = entry.relative_to(source_path)
            # Skip excluded patterns
            if any(
                part in _ARCHIVE_EXCLUDE_PATTERNS or _excluded_archive_name(part) for part in rel.parts
            ):
                continue
            if any(entry.name.endswith(p.lstrip("*")) for p in _ARCHIVE_EXCLUDE_PATTERNS if p.startswith("*")):
                continue
            arcname = str(rel)
            tar.add(str(entry), arcname=arcname, recursive=False)

    return buf.getvalue()


class Agents:
    """Agent Deployment resource.

    Provides build-from-source, deploy, invoke, stream, and lifecycle
    management for deployed agents.

    Example:
        >>> from gravixlayer import GravixLayer
        >>> client = GravixLayer(api_key="...")
        >>>
        >>> # Deploy from source (unified build + deploy)
        >>> deployment = client.agents.deploy(
        ...     source="./my_agent/", name="my-agent", framework="langgraph",
        ... )
        >>> print(deployment.endpoint)
        >>>
        >>> # Deploy from pre-built template
        >>> deployment = client.agents.deploy(template_id="uuid-here")
        >>>
        >>> # Standalone build only
        >>> build = client.agents.build("./my_agent/", name="my-agent")
        >>> status = client.agents.wait_for_build(build.build_id)
        >>>
        >>> # Invoke deployed agent
        >>> response = client.agents.invoke(deployment.agent_id, input={"prompt": "Hello"})
    """

    def __init__(self, client):
        self.client = client

    # -- Helpers -----------------------------------------------------------

    def _make_agents_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ):
        """Issue a request against the agents API (/v1/agents/...)."""
        return self.client._make_request(
            method, endpoint, data, _service="v1/agents", **kwargs
        )

    # -- Build operations ---------------------------------------------------

    def build(
        self,
        source: Union[str, Path],
        *,
        name: str,
        description: str = "",
        entrypoint: str = "",
        python_version: str = "",
        framework: str = "",
        ports: Optional[list] = None,
        vcpu_count: int = 0,
        memory_mb: int = 0,
        disk_mb: int = 0,
        environment: Optional[Dict[str, str]] = None,
        start_cmd: str = "",
        start_user: str = "",
        ready_cmd: str = "",
        ready_timeout_secs: int = 0,
        tags: Optional[Dict[str, str]] = None,
        target: str = "",
    ) -> AgentBuildResponse:
        """Start an agent template build from local project source.

        Uploads the source directory as a tar.gz archive along with build
        metadata to ``POST /v1/agents/template/build-agent``.

        Args:
            source: Path to the agent project directory.
            name: Name for the template (required).
            description: Optional template description.
            entrypoint: Application entrypoint (e.g. ``"main:app"``).
            python_version: Python version (e.g. ``"3.14"``).
            framework: Agent framework (langgraph, crewai, google-adk, etc.).
            ports: Ports the agent listens on (default ``[8000]``).
            vcpu_count: Number of vCPUs (default determined by the API).
            memory_mb: Memory in MB (default determined by the API).
            disk_mb: Disk size in MB (default determined by the API).
            environment: Environment variables for the agent.
            start_cmd: Custom start command.
            start_user: Login name ``start_cmd`` runs as during the build.
            ready_cmd: Readiness check command.
            ready_timeout_secs: Readiness timeout in seconds.
            tags: Metadata tags.

        Returns:
            AgentBuildResponse with build_id for status polling.
        """
        source_path = Path(source).resolve()
        inferred = _infer_agent_source(source_path)
        framework = framework or inferred.get("framework", "")
        framework = _normalize_framework(framework) if framework else ""
        python_version = python_version or inferred.get("python_version", "")
        ports = _normalize_ports(ports or inferred.get("ports") or [])
        target = target or inferred.get("target", "")
        entrypoint = entrypoint or _native_autoserve_entrypoint(framework, ports, target)

        archive_bytes = _create_source_archive(source_path)

        metadata = AgentBuildRequest(
            name=name,
            description=description,
            entrypoint=entrypoint,
            python_version=python_version,
            framework=framework,
            ports=ports,
            vcpu_count=vcpu_count,
            memory_mb=memory_mb,
            disk_mb=disk_mb,
            environment=environment or {},
            start_cmd=start_cmd,
            start_user=start_user,
            ready_cmd=ready_cmd,
            ready_timeout_secs=ready_timeout_secs,
            tags=tags or {},
        )

        files = [
            ("archive", ("project.tar.gz", archive_bytes, "application/gzip")),
        ]
        form_data = {"metadata": json.dumps(metadata.to_dict())}

        response = self._make_agents_request(
            "POST",
            "template/build-agent",
            data=form_data,
            files=files,
        )
        return _parse_build_response(response.json())

    def get_build_status(self, build_id: str) -> AgentBuildStatusResponse:
        """Poll the status of a running agent template build.

        Args:
            build_id: The build ID returned by ``build()``.

        Returns:
            AgentBuildStatusResponse with current phase and progress.
        """
        response = self._make_agents_request(
            "GET", f"template/builds/{build_id}/status"
        )
        return _parse_build_status(response.json())

    def wait_for_build(
        self,
        build_id: str,
        *,
        poll_interval_secs: float = 5.0,
        timeout_secs: int = 600,
        on_status: Optional[Any] = None,
    ) -> AgentBuildStatusResponse:
        """Block until an agent template build completes or fails.

        By default, prints a live spinner with phase progress to stderr.
        Pass ``on_status`` to suppress the built-in display and handle
        status updates yourself.

        Args:
            build_id: The build ID to monitor.
            poll_interval_secs: Seconds between status polls (default 5).
            timeout_secs: Maximum seconds to wait (default 600).
            on_status: Optional callback invoked on each poll with an
                       AgentBuildStatusResponse. Suppresses built-in display.

        Returns:
            Final AgentBuildStatusResponse when build reaches terminal state.

        Raises:
            AgentBuildError: If the build fails.
            AgentBuildTimeoutError: If the build exceeds timeout.
        """
        logger.info("Waiting for agent build: build_id=%s", build_id)

        deadline = time.monotonic() + timeout_secs
        last_label = ""
        phase_start = time.monotonic()
        build_start = time.monotonic()

        show_spinner = on_status is None and sys.stderr.isatty()
        spinner = PhaseSpinner() if show_spinner else None

        while True:
            if time.monotonic() > deadline:
                if spinner:
                    spinner.stop()
                try:
                    final = self.get_build_status(build_id)
                except Exception:
                    final = None
                raise AgentBuildTimeoutError(
                    build_id, timeout_secs, status=final
                )

            time.sleep(poll_interval_secs)
            status = self.get_build_status(build_id)

            if on_status is not None:
                on_status(status)

            current_label = next_display_stage(
                last_label, status.phase, AGENT_BUILD_PHASE_LABELS
            )
            if current_label is not None:
                now = time.monotonic()
                elapsed_s = now - phase_start
                if spinner:
                    spinner.update(current_label, now, elapsed_s, last_label)
                elif on_status is None and last_label:
                    logger.info("%s: DONE (%s)", last_label, fmt_duration(elapsed_s))
                phase_start = now
                last_label = current_label

            if status.is_terminal:
                elapsed_s = time.monotonic() - phase_start
                total_s = time.monotonic() - build_start
                if status.is_success:
                    if spinner:
                        spinner.finish(
                            last_label,
                            elapsed_s,
                            total_s,
                            ready_message="Deployment successful",
                        )
                    elif on_status is None:
                        logger.info(
                            "%s: Deployment successful (%s)",
                            current_label,
                            fmt_duration(total_s),
                        )
                    return status

                error_msg = status.error or "Unknown build failure"
                if spinner:
                    spinner.stop()
                    sys.stderr.write(f"\r  FAILED: {error_msg} ({fmt_duration(total_s)})\n")
                    sys.stderr.flush()
                elif on_status is None:
                    logger.error("FAILED: %s (%s)", error_msg, fmt_duration(total_s))
                raise AgentBuildError(build_id, error_msg, status=status)

    # -- Deploy operations --------------------------------------------------

    def deploy(
        self,
        source: Optional[Union[str, Path]] = None,
        *,
        template_id: Optional[str] = None,
        name: str = "",
        description: str = "",
        entrypoint: str = "",
        python_version: str = "",
        framework: str = "",
        ports: Optional[list] = None,
        vcpu_count: int = 0,
        memory_mb: int = 0,
        disk_mb: int = 0,
        environment: Optional[Dict[str, str]] = None,
        start_cmd: str = "",
        start_user: str = "",
        ready_cmd: str = "",
        ready_timeout_secs: int = 0,
        tags: Optional[Dict[str, str]] = None,
        target: str = "",
        entry_point: str = "",
        http_port: int = 0,
        a2a_port: int = 0,
        mcp_port: int = 0,
        protocols: Optional[list] = None,
        is_public: bool = False,
        deploy_environment: Optional[Dict[str, str]] = None,
        timeout: int = 0,
        agent_card: Optional[AgentCard] = None,
        build_poll_interval_secs: float = 5.0,
        build_timeout_secs: int = 600,
        on_build_status: Optional[Any] = None,
    ) -> AgentDeployResponse:
        """Deploy an agent from source or from a pre-built template.

        **From source** (unified build + deploy):
            Pass ``source`` (path to project directory) and ``name``.
            Builds a template, waits for completion, then deploys.

        **From template**:
            Pass ``template_id`` only. Deploys from an existing template.

        Exactly one of ``source`` or ``template_id`` must be provided.

        Args:
            source: Path to agent project directory (triggers build + deploy).
            template_id: UUID of a pre-built template (deploy only).
            name: Template name (required when ``source`` is provided).
            description: Template description (build only).
            entrypoint: Application entrypoint for build (e.g. ``"main:app"``).
            python_version: Python version for build (e.g. ``"3.14"``).
            framework: Agent framework (langgraph, crewai, google-adk, etc.).
            ports: Ports the agent listens on (build only, default ``[8000]``).
            vcpu_count: Number of vCPUs (build only).
            memory_mb: Memory in MB (build only).
            disk_mb: Disk size in MB (build only).
            environment: Build-time environment variables.
            start_cmd: Custom start command (build only).
            ready_cmd: Readiness check command (build only).
            ready_timeout_secs: Readiness timeout (build only).
            tags: Metadata tags (build only).
            entry_point: Application entrypoint for deploy.
            http_port: HTTP port (default assigned by the API).
            a2a_port: A2A protocol port.
            mcp_port: MCP protocol port.
            protocols: Protocols to enable (default ``["http"]``).
            is_public: Whether the endpoint is publicly accessible.
            deploy_environment: Runtime environment variables for deploy.
            timeout: Agent runtime timeout in seconds.
            agent_card: A2A Agent Card configuration.
            build_poll_interval_secs: Build status poll interval (source only).
            build_timeout_secs: Max time to wait for build (source only).
            on_build_status: Callback for build status updates (source only).

        Returns:
            AgentDeployResponse with agent_id, endpoint URL, and status.

        Raises:
            ValueError: If neither or both of ``source`` and ``template_id``
                are provided, or if ``name`` is missing when ``source`` is set.
            AgentBuildError: If the build fails (source path only).
            AgentBuildTimeoutError: If the build exceeds timeout (source only).
        """
        if source is not None and template_id is not None:
            raise ValueError("Provide either 'source' or 'template_id', not both")
        if source is None and template_id is None:
            raise ValueError("Either 'source' (build + deploy) or 'template_id' (deploy only) is required")

        if source is not None:
            if not name:
                raise ValueError("'name' is required when deploying from source")

            # Auto-load .env file from source directory. Explicit environment
            # variables take precedence over .env values.
            source_path = Path(source).resolve()
            inferred = _infer_agent_source(source_path)
            framework = framework or inferred.get("framework", "")
            framework = _normalize_framework(framework) if framework else ""
            python_version = python_version or inferred.get("python_version", "")
            ports = _normalize_ports(ports or inferred.get("ports") or [])
            target = target or inferred.get("target", "")
            protocols = protocols or []
            entrypoint = entrypoint or _native_autoserve_entrypoint(
                framework,
                ports,
                target,
                protocols,
            )
            http_port = _resolve_primary_http_port(http_port, ports)
            dotenv_vars = _load_dotenv(source_path)
            if dotenv_vars:
                merged = {**dotenv_vars, **(environment or {})}
                environment = merged

            show_output = on_build_status is None and sys.stderr.isatty()
            if show_output:
                display_name = name or source_path.name
                sys.stderr.write(f"\nDeploying {display_name}...\n\n")
                sys.stderr.flush()

            build_response = self.build(
                source,
                name=name,
                description=description,
                entrypoint=entrypoint,
                python_version=python_version,
                framework=framework,
                ports=ports,
                vcpu_count=vcpu_count,
                memory_mb=memory_mb,
                disk_mb=disk_mb,
                environment=environment,
                start_cmd=start_cmd,
            start_user=start_user,
                ready_cmd=ready_cmd,
                ready_timeout_secs=ready_timeout_secs,
                tags=tags,
                target=target,
            )

            build_status = self.wait_for_build(
                build_response.build_id,
                poll_interval_secs=build_poll_interval_secs,
                timeout_secs=build_timeout_secs,
                on_status=on_build_status,
            )

            template_id = build_status.template_id
            if not entry_point and entrypoint:
                entry_point = entrypoint

        request = AgentDeployRequest(
            template_id=template_id,
            framework=framework,
            entry_point=entry_point,
            http_port=http_port,
            a2a_port=a2a_port,
            mcp_port=mcp_port,
            protocols=protocols or [],
            is_public=is_public,
            environment=deploy_environment or environment or {},
            timeout=timeout,
            agent_card=agent_card,
        )

        response = self._make_agents_request("POST", "deploy", request.to_dict())
        result = _parse_deploy_response(response.json())
        if source is not None and on_build_status is None and sys.stderr.isatty():
            sys.stderr.write(f"  Agent Endpoint: {result.endpoint}\n")
            sys.stderr.flush()
        return result

    def list_templates(
        self,
        limit: int = 100,
        offset: int = 0,
        project_id: Optional[str] = None,
    ):
        """List agent templates for this project.

        Uses the same templates API with ``kind=agent``. Callers never set kind
        at build time — ``agents.build`` / ``agents.deploy`` always create agent templates.
        """
        from .._resource_utils import build_list_endpoint, parse_paginated_items
        from ..types.templates import TemplateListResponse, _parse_template_info

        endpoint = build_list_endpoint(
            "template",
            limit=limit,
            offset=offset,
            extra_params={"project_id": project_id, "kind": "agent"},
        )
        response = self._make_agents_request("GET", endpoint)
        data = response.json()
        templates, page_limit, page_offset = parse_paginated_items(
            data,
            "templates",
            _parse_template_info,
            default_limit=limit,
            default_offset=offset,
        )
        return TemplateListResponse(
            templates=templates,
            limit=page_limit,
            offset=page_offset,
        )

    def get_billing_summary(
        self,
        month: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> BillingSummary:
        """Read the account's usage and cost rollup for one billing period.

        Args:
            month: Billing period in YYYY-MM form. Defaults to the current period.
            project_id: Scope the rollup to one project.
        """
        params: Dict[str, Any] = {}
        if month:
            params["month"] = month
        if project_id:
            params["project_id"] = project_id
        endpoint = f"billing/summary?{urlencode(params)}" if params else "billing/summary"
        response = self._make_agents_request("GET", endpoint)
        return _parse_billing_summary(response.json())

    def get_billing_history(
        self,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        runtime_id: Optional[str] = None,
        status: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> BillingHistory:
        """Read one page of the account's metered runtime sessions."""
        params: Dict[str, Any] = {}
        if page is not None:
            params["page"] = page
        if page_size is not None:
            params["page_size"] = page_size
        if start_time:
            params["start_time"] = start_time
        if end_time:
            params["end_time"] = end_time
        if runtime_id:
            params["runtime_id"] = runtime_id
        if status:
            params["status"] = status
        if project_id:
            params["project_id"] = project_id
        endpoint = f"billing/history?{urlencode(params)}" if params else "billing/history"
        response = self._make_agents_request("GET", endpoint)
        return _parse_billing_history(response.json())

    def get_usage_chart(
        self,
        kind: str,
        granularity: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> UsageChart:
        """Read a time-bucketed usage series.

        Args:
            kind: One of ``runtimes``, ``cpu-hours``, ``ram-hours``,
                ``storage``, or ``costs``.
            granularity: One of 15m, 30m, hourly, daily, weekly, monthly,
                quarterly. Server default daily.
        """
        if not kind or not kind.strip():
            raise ValueError("kind must not be empty")
        params: Dict[str, Any] = {}
        if granularity:
            params["granularity"] = granularity
        if start_time:
            params["start_time"] = start_time
        if end_time:
            params["end_time"] = end_time
        if project_id:
            params["project_id"] = project_id
        endpoint = f"usage/charts/{kind}"
        if params:
            endpoint = f"{endpoint}?{urlencode(params)}"
        response = self._make_agents_request("GET", endpoint)
        return _parse_usage_chart(response.json())

    def get_quota(self) -> Quota:
        """Read the account's resource quota — tier limits and live consumption.

        Returns vCPU, memory, and disk limits with current usage, plus the
        API rate limits.
        """
        response = self._make_agents_request("GET", "quota")
        result = response.json()
        return Quota(**{k: result[k] for k in _QUOTA_FIELDS if k in result})

    def get(self, agent_id: str) -> AgentEndpoint:
        """Get agent endpoint information.

        Args:
            agent_id: The agent ID (e.g. ``"ag-abc123..."``).

        Returns:
            AgentEndpoint with health, DNS status, and protocol URLs.
        """
        response = self._make_agents_request("GET", f"{agent_id}/endpoint")
        return _parse_agent_endpoint(response.json())

    def destroy(self, agent_id: str) -> AgentDestroyResponse:
        """Destroy a deployed agent.

        Terminates the runtime, removes DNS records, and deletes the
        agent endpoint.

        Args:
            agent_id: The agent ID to destroy.

        Returns:
            AgentDestroyResponse confirming destruction.
        """
        response = self._make_agents_request("DELETE", agent_id)
        return _parse_destroy_response(response.json())

    # -- Invocation operations ----------------------------------------------

    def invoke(
        self,
        agent_id: str,
        *,
        input: Optional[Dict[str, Any]] = None,
        session_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        resume: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Invoke a deployed agent synchronously.

        Sends a request to the agent's public HTTPS endpoint.

        Args:
            agent_id: The agent ID to invoke.
            input: Input payload for the agent.
            session_id: Optional session/thread ID for stateful conversations.
            metadata: Optional metadata to pass to the agent.

        Returns:
            Agent response as a dictionary.
        """
        endpoint_info = self.get(agent_id)
        agent_url = endpoint_info.endpoint.rstrip("/")

        payload: Dict[str, Any] = {}
        if input is not None:
            payload["input"] = input
        if session_id is not None:
            payload["session_id"] = session_id
        if resume is not None:
            payload["resume"] = resume
        if metadata is not None:
            payload["metadata"] = metadata

        response = self.client._make_request(
            "POST",
            f"{agent_url}/invoke",
            payload,
            _service="",
        )
        return response.json()

    def stream(
        self,
        agent_id: str,
        *,
        input: Optional[Dict[str, Any]] = None,
        session_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        resume: Optional[Any] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Invoke a deployed agent with streaming response.

        Returns an iterator of server-sent events from the agent.

        Args:
            agent_id: The agent ID to invoke.
            input: Input payload for the agent.
            session_id: Optional session/thread ID.
            metadata: Optional metadata.

        Yields:
            Parsed SSE event dictionaries from the agent.
        """
        endpoint_info = self.get(agent_id)
        agent_url = endpoint_info.endpoint.rstrip("/")

        payload: Dict[str, Any] = {}
        if input is not None:
            payload["input"] = input
        if session_id is not None:
            payload["session_id"] = session_id
        if resume is not None:
            payload["resume"] = resume
        if metadata is not None:
            payload["metadata"] = metadata

        response = self.client._make_request(
            "POST",
            f"{agent_url}/stream",
            payload,
            _service="",
            stream=True,
        )

        try:
            for line in response.iter_lines():
                if not line:
                    continue
                if line.startswith("data: "):
                    data = line[6:]
                    if data == "[DONE]":
                        break
                    try:
                        yield json.loads(data)
                    except json.JSONDecodeError:
                        yield {"raw": data}
        finally:
            response.close()
