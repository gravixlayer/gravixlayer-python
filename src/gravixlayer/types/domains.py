"""Types for the Custom Domains API (/v1/domains)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

# Verification lifecycle states.
STATE_PENDING = "pending"
STATE_VERIFIED = "verified"
STATE_LAPSED = "lapsed"

# Route lifecycle states.
ROUTE_ATTACHING = "attaching"
ROUTE_PENDING_DNS = "pending_dns"
ROUTE_ACTIVE = "active"
ROUTE_UNBOUND = "unbound"
ROUTE_ERROR = "error"
ROUTE_DETACHING = "detaching"
ROUTE_DISABLED = "disabled"


@dataclass
class DnsRecord:
    """One DNS record the tenant must configure."""

    type: str
    name: str
    value: str

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "DnsRecord":
        return cls(type=data["type"], name=data["name"], value=data["value"])


@dataclass
class DomainVerification:
    """A domain ownership verification challenge and its state."""

    id: str
    domain: str
    state: str
    verification: DnsRecord
    verified_at: Optional[str] = None
    last_checked_at: Optional[str] = None
    last_seen_at: Optional[str] = None
    created_at: Optional[str] = None

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "DomainVerification":
        return cls(
            id=data["id"],
            domain=data["domain"],
            state=data["state"],
            verification=DnsRecord.from_api(data["verification"]),
            verified_at=data.get("verified_at"),
            last_checked_at=data.get("last_checked_at"),
            last_seen_at=data.get("last_seen_at"),
            created_at=data.get("created_at"),
        )


@dataclass
class VerifyResult:
    """Outcome of a verification attempt: completion plus the exact TXT
    records seen when verification did not complete, so tenants can debug
    their DNS without contacting support.

    ``check_error`` is present only in the incomplete branch: true when the
    authoritative check itself could not run (network failure, timeout,
    SERVFAIL) — retry, do not change DNS, since ``records_seen`` is empty
    because nothing was read; false when the check completed and the token
    is genuinely absent — the DNS needs fixing.
    """

    completed: bool
    domain: DomainVerification
    records_seen: List[str]
    check_error: Optional[bool] = None

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "VerifyResult":
        return cls(
            completed=bool(data.get("completed", False)),
            domain=DomainVerification.from_api(data),
            records_seen=list(data.get("records_seen") or []),
            check_error=data.get("check_error"),
        )


@dataclass
class RouteTarget:
    """What a custom hostname serves: a web-service port on a runtime, or
    an agent endpoint. All fields are absent once the route is unbound."""

    kind: str
    runtime_id: Optional[str] = None
    port: Optional[int] = None
    agent_id: Optional[str] = None

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "RouteTarget":
        return cls(
            kind=data["kind"],
            runtime_id=data.get("runtime_id"),
            port=data.get("port"),
            agent_id=data.get("agent_id"),
        )


@dataclass
class DomainRoute:
    """A custom hostname attached to a target, with its DNS instructions."""

    id: str
    hostname: str
    state: str
    target: RouteTarget
    region: str
    dns: DnsRecord
    created_at: Optional[str] = None
    last_error: Optional[str] = None

    @classmethod
    def from_api(cls, data: Dict[str, Any]) -> "DomainRoute":
        return cls(
            id=data["id"],
            hostname=data["hostname"],
            state=data["state"],
            target=RouteTarget.from_api(data["target"]),
            region=data.get("region", ""),
            dns=DnsRecord.from_api(data["dns"]),
            created_at=data.get("created_at"),
            last_error=data.get("last_error"),
        )
