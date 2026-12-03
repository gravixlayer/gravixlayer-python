"""
Type definitions for Agent Deployment API.

Provides dataclasses for agent builds, deployments, endpoints, and invocations.
Types for the Gravix Layer agent build, deploy, and invoke APIs.
"""

import dataclasses
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field
from enum import Enum

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class AgentBuildStatus(str, Enum):
    """Build lifecycle status values."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class AgentBuildPhase(str, Enum):
    """Build phases reported by the API.

    Server emits ``building`` | ``uploading`` | ``completed``.
    Legacy names retained for compatibility.
    """

    BUILDING = "building"
    UPLOADING = "uploading"
    COMPLETED = "completed"
    INITIALIZING = "initializing"
    PREPARING = "preparing"
    FINALIZING = "finalizing"


class AgentDeployStatus(str, Enum):
    """Agent deployment status values."""

    STARTING = "starting"
    ACTIVE = "active"
    DELETING = "deleting"
    DELETED = "deleted"


class AgentDNSStatus(str, Enum):
    """DNS propagation status."""

    PENDING = "pending"
    PROPAGATING = "propagating"
    ACTIVE = "active"
    FAILED = "failed"


class AgentHealthStatus(str, Enum):
    """Agent health status values."""

    STARTING = "starting"
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    UNKNOWN = "unknown"


class AgentFramework(str, Enum):
    """Supported agent frameworks."""

    LANGGRAPH = "langgraph"
    LANGCHAIN = "langchain"
    CREWAI = "crewai"
    GOOGLE_ADK = "google-adk"
    OPENAI_AGENTS = "openai-agents"
    OPENAI = "openai-agents"
    ANTHROPIC = "anthropic"
    STRANDS = "strands"
    PYTHON = "python"


class AgentProtocol(str, Enum):
    """Supported agent transport and interoperability protocols."""

    HTTP = "http"
    A2A = "a2a"
    MCP = "mcp"


# ---------------------------------------------------------------------------
# Agent Card types (A2A v1.0 protocol)
# ---------------------------------------------------------------------------


@dataclass
class AgentSkill:
    """A skill advertised by an agent in its A2A Agent Card."""

    id: str
    name: str
    description: str = ""
    tags: List[str] = field(default_factory=list)
    examples: List[str] = field(default_factory=list)
    input_modes: List[str] = field(default_factory=list)
    output_modes: List[str] = field(default_factory=list)
    security_requirements: List[Dict[str, List[str]]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"id": self.id, "name": self.name}
        if self.description:
            result["description"] = self.description
        if self.tags:
            result["tags"] = self.tags
        if self.examples:
            result["examples"] = self.examples
        if self.input_modes:
            result["inputModes"] = self.input_modes
        if self.output_modes:
            result["outputModes"] = self.output_modes
        if self.security_requirements:
            result["securityRequirements"] = self.security_requirements
        return result


@dataclass
class AgentCapabilities:
    """Agent capabilities declaration (A2A spec)."""

    streaming: bool = False
    push_notifications: bool = False
    state_transition_history: bool = False
    extended_agent_card: bool = False

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        if self.streaming:
            result["streaming"] = self.streaming
        if self.push_notifications:
            result["pushNotifications"] = self.push_notifications
        if self.state_transition_history:
            result["stateTransitionHistory"] = self.state_transition_history
        if self.extended_agent_card:
            result["extendedAgentCard"] = self.extended_agent_card
        return result


@dataclass
class AgentCard:
    """A2A Agent Card describing agent capabilities."""

    name: str
    description: str
    version: str = ""
    skills: List[AgentSkill] = field(default_factory=list)
    capabilities: Optional[AgentCapabilities] = None
    default_input_modes: List[str] = field(default_factory=list)
    default_output_modes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"name": self.name, "description": self.description}
        if self.version:
            result["version"] = self.version
        if self.skills:
            result["skills"] = [s.to_dict() for s in self.skills]
        caps = self.capabilities or AgentCapabilities()
        result["capabilities"] = caps.to_dict()
        if self.default_input_modes:
            result["defaultInputModes"] = self.default_input_modes
        if self.default_output_modes:
            result["defaultOutputModes"] = self.default_output_modes
        return result


# ---------------------------------------------------------------------------
# Build request/response types
# ---------------------------------------------------------------------------


@dataclass
class AgentBuildRequest:
    """Parameters for POST /v1/agents/template/build-agent (multipart).

    Used by ``Agents.build()`` to upload agent project source.
    """

    name: str
    description: str = ""
    entrypoint: str = ""
    python_version: str = ""
    framework: str = ""
    ports: List[int] = field(default_factory=list)
    vcpu_count: int = 0
    memory_mb: int = 0
    disk_mb: int = 0
    environment: Dict[str, str] = field(default_factory=dict)
    start_cmd: str = ""
    start_user: str = ""
    ready_cmd: str = ""
    ready_timeout_secs: int = 0
    tags: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"name": self.name}
        if self.description:
            result["description"] = self.description
        if self.entrypoint:
            result["entrypoint"] = self.entrypoint
        if self.python_version:
            result["python_version"] = self.python_version
        if self.framework:
            result["framework"] = self.framework
        result["ports"] = self.ports if self.ports else [8000]
        if self.vcpu_count:
            result["vcpu_count"] = self.vcpu_count
        if self.memory_mb:
            result["memory_mb"] = self.memory_mb
        if self.disk_mb:
            result["disk_mb"] = self.disk_mb
        if self.environment:
            result["environment"] = self.environment
        if self.start_cmd:
            result["start_cmd"] = self.start_cmd
        if self.start_user:
            result["start_user"] = self.start_user
        if self.ready_cmd:
            result["ready_cmd"] = self.ready_cmd
        if self.ready_timeout_secs:
            result["ready_timeout_secs"] = self.ready_timeout_secs
        if self.tags:
            result["tags"] = self.tags
        return result


@dataclass
class AgentBuildResponse:
    """Response from POST /v1/agents/template/build-agent (202 Accepted)."""

    build_id: str
    template_id: str
    status: str
    message: str


@dataclass
class AgentBuildStatusResponse:
    """Response from GET /v1/agents/template/builds/:build_id/status."""

    build_id: str
    template_id: str
    status: str
    phase: str
    progress_percent: int
    error: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None

    @property
    def is_terminal(self) -> bool:
        return self.status in (
            AgentBuildStatus.COMPLETED.value,
            AgentBuildStatus.FAILED.value,
        )

    @property
    def is_success(self) -> bool:
        return self.status == AgentBuildStatus.COMPLETED.value


# ---------------------------------------------------------------------------
# Deploy request/response types
# ---------------------------------------------------------------------------


@dataclass
class AgentDeployRequest:
    """Parameters for POST /v1/agents/deploy."""

    template_id: str
    framework: str = ""
    entry_point: str = ""
    http_port: int = 0
    a2a_port: int = 0
    mcp_port: int = 0
    protocols: List[str] = field(default_factory=list)
    is_public: bool = False
    environment: Dict[str, str] = field(default_factory=dict)
    timeout: int = 0
    agent_card: Optional[AgentCard] = None

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"template_id": self.template_id}
        if self.framework:
            result["framework"] = self.framework
        if self.entry_point:
            result["entry_point"] = self.entry_point
        if self.http_port > 0:
            result["http_port"] = self.http_port
        if self.a2a_port:
            result["a2a_port"] = self.a2a_port
        if self.mcp_port:
            result["mcp_port"] = self.mcp_port
        if self.protocols:
            result["protocols"] = self.protocols
        if self.is_public:
            result["is_public"] = self.is_public
        if self.environment:
            result["environment"] = self.environment
        if self.timeout:
            result["timeout"] = self.timeout
        if self.agent_card is not None:
            result["agent_card"] = self.agent_card.to_dict()
        return result


@dataclass
class AgentDeployResponse:
    """Response from POST /v1/agents/deploy (201 Created)."""

    agent_id: str
    runtime_id: str
    endpoint: str
    a2a_endpoint: str
    mcp_endpoint: str
    agent_card_url: str
    internal_endpoint: str  # Private-network URL when provided by the platform
    status: str
    dns_status: str
    name: str = ""
    framework: str = ""
    created_at: str = ""


@dataclass
class AgentEndpoint:
    """Response from GET /v1/agents/:agent_id/endpoint."""

    agent_id: str
    endpoint: str
    internal_endpoint: str  # Private-network URL when provided by the platform
    protocols: Dict[str, str]
    agent_card_url: str
    health: str
    dns_status: str
    name: str = ""
    framework: str = ""
    a2a_endpoint: str = ""
    mcp_endpoint: str = ""
    status: str = ""
    created_at: str = ""
    updated_at: str = ""


@dataclass
class AgentDestroyResponse:
    """Response from DELETE /v1/agents/:agent_id."""

    agent_id: str
    status: str


# ---------------------------------------------------------------------------
# API response parsers
# ---------------------------------------------------------------------------


def _parse_build_response(data: Dict[str, Any]) -> AgentBuildResponse:
    return AgentBuildResponse(
        build_id=data["build_id"],
        template_id=data["template_id"],
        status=data.get("status", ""),
        message=data.get("message", ""),
    )


def _parse_build_status(data: Dict[str, Any]) -> AgentBuildStatusResponse:
    return AgentBuildStatusResponse(
        build_id=data["build_id"],
        template_id=data["template_id"],
        status=data.get("status", ""),
        phase=data.get("phase", ""),
        progress_percent=data.get("progress_percent", 0),
        error=data.get("error"),
        started_at=data.get("started_at"),
        completed_at=data.get("completed_at"),
    )


def _parse_deploy_response(data: Dict[str, Any]) -> AgentDeployResponse:
    return AgentDeployResponse(
        agent_id=data["agent_id"],
        runtime_id=data.get("runtime_id", ""),
        endpoint=data.get("endpoint", ""),
        a2a_endpoint=data.get("a2a_endpoint", ""),
        mcp_endpoint=data.get("mcp_endpoint", ""),
        agent_card_url=data.get("agent_card_url", ""),
        internal_endpoint=data.get("internal_endpoint", ""),
        status=data.get("status", ""),
        dns_status=data.get("dns_status", ""),
        name=data.get("name", ""),
        framework=data.get("framework", ""),
        created_at=data.get("created_at", ""),
    )


def _parse_agent_endpoint(data: Dict[str, Any]) -> AgentEndpoint:
    protocols = data.get("protocols") or {}
    a2a_endpoint = data.get("a2a_endpoint") or protocols.get("a2a", "")
    mcp_endpoint = data.get("mcp_endpoint") or protocols.get("mcp", "")
    return AgentEndpoint(
        agent_id=data["agent_id"],
        endpoint=data.get("endpoint", ""),
        internal_endpoint=data.get("internal_endpoint", ""),
        protocols=protocols,
        agent_card_url=data.get("agent_card_url", ""),
        health=data.get("health", ""),
        dns_status=data.get("dns_status", ""),
        name=data.get("name", ""),
        framework=data.get("framework", ""),
        a2a_endpoint=a2a_endpoint,
        mcp_endpoint=mcp_endpoint,
        status=data.get("status", ""),
        created_at=data.get("created_at", ""),
        updated_at=data.get("updated_at", ""),
    )


def _parse_destroy_response(data: Dict[str, Any]) -> AgentDestroyResponse:
    return AgentDestroyResponse(
        agent_id=data.get("agent_id", ""),
        status=data.get("status", ""),
    )

@dataclass
class Quota:
    """The account's resource quota: tier limits and live consumption.

    Returned by ``GET /v1/agents/quota`` — vCPU, memory, and disk limits with
    current usage, plus the API rate limits.
    """

    account_id: str = ""
    tier_id: str = ""
    tier_name: str = ""
    tier_display_name: str = ""
    is_custom_override: bool = False
    vcpu_limit: int = 0
    vcpu_used: int = 0
    ram_gb_limit: int = 0
    ram_mb_used: int = 0
    disk_gb_limit: int = 0
    disk_mb_used: int = 0
    disk_mb_runtimes: int = 0
    disk_mb_snapshots: int = 0
    disk_mb_templates: int = 0
    api_requests_per_min: int = 0
    runtime_creation_per_min: int = 0
    runtime_lifecycle_per_min: int = 0
    created_at: str = ""
    updated_at: str = ""


_QUOTA_FIELDS: frozenset = frozenset(f.name for f in dataclasses.fields(Quota))

@dataclass
class BillingSummary:
    """The account's usage and cost rollup for one billing period."""

    account_id: str = ""
    month: str = ""
    period_start: str = ""
    period_end: str = ""
    total_cpu_hours: float = 0.0
    total_ram_gb_hours: float = 0.0
    total_storage_gb_hours: float = 0.0
    cpu_cost: float = 0.0
    ram_cost: float = 0.0
    storage_cost: float = 0.0
    total_cost: float = 0.0
    total_runtimes: int = 0
    active_runtimes: int = 0
    cloud_breakdown: Dict[str, float] = field(default_factory=dict)
    region_breakdown: Dict[str, float] = field(default_factory=dict)
    template_breakdown: Dict[str, float] = field(default_factory=dict)


@dataclass
class BillingRecord:
    """One runtime's metered session within the billing history."""

    billing_id: str = ""
    runtime_id: str = ""
    account_id: str = ""
    session_start: str = ""
    session_end: str = ""
    duration_seconds: int = 0
    vcpu_count: int = 0
    memory_mb: int = 0
    storage_gb: float = 0.0
    avg_cpu_percent: float = 0.0
    avg_memory_percent: float = 0.0
    total_cpu_seconds: float = 0.0
    total_ram_gb_seconds: float = 0.0
    storage_gb_months: float = 0.0
    cpu_cost: float = 0.0
    ram_cost: float = 0.0
    storage_cost: float = 0.0
    total_cost: float = 0.0
    billing_status: str = ""
    error_message: str = ""
    created_at: str = ""
    updated_at: str = ""


@dataclass
class BillingHistory:
    """One page of metered runtime sessions."""

    records: List[BillingRecord] = field(default_factory=list)
    page: int = 0
    page_size: int = 0
    total: int = 0
    pages: int = 0


@dataclass
class UsageChartPoint:
    """One time-bucketed measurement in a usage chart.

    The breakdown object is present for the ``runtimes`` and ``costs`` kinds
    and carries the composition of the bucket's value.
    """

    timestamp: str = ""
    value: float = 0.0
    breakdown: Dict[str, float] = field(default_factory=dict)


@dataclass
class UsageChart:
    """A time-bucketed usage series.

    The summary keys depend on the chart kind: runtime counts for
    ``runtimes``, hours for ``cpu-hours``/``ram-hours``/``storage``, and
    costs for ``costs``.
    """

    period_start: str = ""
    period_end: str = ""
    granularity: str = ""
    data_points: List[UsageChartPoint] = field(default_factory=list)
    summary: Dict[str, Any] = field(default_factory=dict)


_BILLING_SUMMARY_FIELDS: frozenset = frozenset(f.name for f in dataclasses.fields(BillingSummary))
_BILLING_RECORD_FIELDS: frozenset = frozenset(f.name for f in dataclasses.fields(BillingRecord))


def _parse_billing_summary(data: Dict[str, Any]) -> BillingSummary:
    return BillingSummary(**{k: data[k] for k in _BILLING_SUMMARY_FIELDS if k in data})


def _parse_billing_record(data: Dict[str, Any]) -> BillingRecord:
    return BillingRecord(**{k: data[k] for k in _BILLING_RECORD_FIELDS if k in data})


def _parse_billing_history(data: Dict[str, Any]) -> BillingHistory:
    return BillingHistory(
        records=[_parse_billing_record(r) for r in (data.get("records") or [])],
        page=int(data.get("page", 0)),
        page_size=int(data.get("page_size", 0)),
        total=int(data.get("total", 0)),
        pages=int(data.get("pages", 0)),
    )


def _parse_usage_chart(data: Dict[str, Any]) -> UsageChart:
    points = [
        UsageChartPoint(
            timestamp=p.get("timestamp", ""),
            value=float(p.get("value", 0.0)),
            breakdown=dict(p.get("breakdown") or {}),
        )
        for p in (data.get("data_points") or [])
    ]
    return UsageChart(
        period_start=data.get("period_start", ""),
        period_end=data.get("period_end", ""),
        granularity=data.get("granularity", ""),
        data_points=points,
        summary=dict(data.get("summary") or {}),
    )

