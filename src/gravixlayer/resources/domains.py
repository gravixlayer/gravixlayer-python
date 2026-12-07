"""
Custom Domains resource for the synchronous GravixLayer client.

Maps to the Custom Domains API:
    POST   /v1/domains
    GET    /v1/domains
    GET    /v1/domains/:id
    POST   /v1/domains/:id/verify
    DELETE /v1/domains/:id
    POST   /v1/domains/routes
    GET    /v1/domains/routes
    GET    /v1/domains/routes/:id
    PATCH  /v1/domains/routes/:id
    DELETE /v1/domains/routes/:id
    POST   /v1/domains/routes/:id/refresh

Lifecycle: create a verification challenge, configure the TXT record it
returns, verify, then attach hostnames at or under the verified domain to
a public web service or an agent endpoint. Each attached route carries its
own DNS instructions (the CNAME target); once the record is in place, call
refresh to confirm and bring the hostname live.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..types.domains import DomainRoute, DomainVerification, VerifyResult


def _exactly_one_target(runtime_id: Optional[str], port: Optional[int], agent_id: Optional[str]) -> None:
    web = runtime_id is not None or port is not None
    agent = agent_id is not None
    if web == agent:
        raise ValueError(
            "exactly one target is required: runtime_id+port for a web service, "
            "or agent_id for an agent endpoint"
        )
    if runtime_id is not None and port is None:
        raise ValueError("port is required with runtime_id")
    if port is not None and runtime_id is None:
        raise ValueError("runtime_id is required with port")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"port must be an integer between 1 and 65535. Received {port}.")


def _validate_id(value: str, kind: str) -> None:
    """Refuse empty or blank identifiers client-side — matching the TS, Go,
    and CLI surfaces, so a malformed call never reaches the wire."""
    if not value or not value.strip():
        raise ValueError(f"{kind} is required")


class Domains:
    """Custom domains resource at ``client.domains``.

    Example:
        >>> from gravixlayer import GravixLayer
        >>> client = GravixLayer()
        >>> challenge = client.domains.create("example.com")
        >>> # configure TXT challenge.verification.name = challenge.verification.value
        >>> result = client.domains.verify(challenge.id)
        >>> assert result.completed
        >>> route = client.domains.attach(
        ...     "app.example.com", runtime_id=sandbox.runtime_id, port=8080,
        ... )
        >>> # configure CNAME route.dns.name -> route.dns.value, then:
        >>> client.domains.refresh(route.id)
    """

    def __init__(self, client):
        self.client = client

    def _make_domains_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ):
        return self.client._make_request(
            method, endpoint, data, _service="v1/domains", **kwargs
        )

    # -- Verification --------------------------------------------------------

    def create(self, domain: str) -> DomainVerification:
        """Create a verification challenge for ``domain``.

        Returns the challenge carrying the exact TXT record to configure:
        ``verification.name`` / ``verification.value``.
        """
        if not domain or not domain.strip():
            raise ValueError("domain is required")
        response = self._make_domains_request("POST", "", {"domain": domain.strip()})
        return DomainVerification.from_api(response.json())

    def list(self) -> List[DomainVerification]:
        """List the caller's domains and their verification state."""
        response = self._make_domains_request("GET", "")
        return [DomainVerification.from_api(d) for d in response.json().get("domains", [])]

    def get(self, verification_id: str) -> DomainVerification:
        """Verification detail including the DNS instructions."""
        _validate_id(verification_id, "verification_id")
        response = self._make_domains_request("GET", f"/{verification_id}")
        return DomainVerification.from_api(response.json())

    def verify(self, verification_id: str) -> VerifyResult:
        """Complete or refresh verification.

        When verification does not complete, ``records_seen`` carries the
        exact TXT records found at the challenge name so the tenant can
        debug propagation without support involvement.
        """
        _validate_id(verification_id, "verification_id")
        response = self._make_domains_request("POST", f"/{verification_id}/verify")
        return VerifyResult.from_api(response.json())

    def delete(self, verification_id: str) -> None:
        """Withdraw a verification.

        Existing routes keep serving — ownership, once proven and attached,
        is not hostage to the challenge row — but no new attaches are
        admitted until ownership is proven again.
        """
        _validate_id(verification_id, "verification_id")
        self._make_domains_request("DELETE", f"/{verification_id}")

    # -- Routes --------------------------------------------------------------

    def _target_body(
        self,
        hostname: str,
        runtime_id: Optional[str],
        port: Optional[int],
        agent_id: Optional[str],
        project_id: Optional[str],
    ) -> Dict[str, Any]:
        if not hostname or not hostname.strip():
            raise ValueError("hostname is required")
        _exactly_one_target(runtime_id, port, agent_id)
        body: Dict[str, Any] = {"hostname": hostname.strip()}
        if runtime_id is not None:
            body["runtime_id"] = runtime_id
            body["port"] = port
        if agent_id is not None:
            body["agent_id"] = agent_id
        if project_id is not None:
            body["project_id"] = project_id
        return body

    def attach(
        self,
        hostname: str,
        *,
        runtime_id: Optional[str] = None,
        port: Optional[int] = None,
        agent_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> DomainRoute:
        """Attach ``hostname`` to a public web service (``runtime_id`` +
        ``port``) or an agent endpoint (``agent_id``).

        The hostname must be the verified domain itself or beneath it. The
        returned route carries its CNAME instructions in ``dns``.
        """
        body = self._target_body(hostname, runtime_id, port, agent_id, project_id)
        response = self._make_domains_request("POST", "/routes", body)
        return DomainRoute.from_api(response.json())

    def list_routes(self) -> List[DomainRoute]:
        """List the caller's routes with DNS and certificate state."""
        response = self._make_domains_request("GET", "/routes")
        return [DomainRoute.from_api(r) for r in response.json().get("routes", [])]

    def get_route(self, route_id: str) -> DomainRoute:
        """Route detail including DNS instructions and any last error."""
        _validate_id(route_id, "route_id")
        response = self._make_domains_request("GET", f"/routes/{route_id}")
        return DomainRoute.from_api(response.json())

    def repoint(
        self,
        route_id: str,
        *,
        runtime_id: Optional[str] = None,
        port: Optional[int] = None,
        agent_id: Optional[str] = None,
        project_id: Optional[str] = None,
    ) -> DomainRoute:
        """Re-point a route at a new target — the way an ``unbound`` route
        (its runtime ended) is revived without touching DNS."""
        _validate_id(route_id, "route_id")
        _exactly_one_target(runtime_id, port, agent_id)
        body: Dict[str, Any] = {}
        if runtime_id is not None:
            body["runtime_id"] = runtime_id
            body["port"] = port
        if agent_id is not None:
            body["agent_id"] = agent_id
        if project_id is not None:
            body["project_id"] = project_id
        response = self._make_domains_request("PATCH", f"/routes/{route_id}", body)
        return DomainRoute.from_api(response.json())

    def detach(self, route_id: str) -> None:
        """Detach a route: the hostname stops serving and the route is torn
        down. Idempotent."""
        _validate_id(route_id, "route_id")
        self._make_domains_request("DELETE", f"/routes/{route_id}")

    def refresh(self, route_id: str) -> DomainRoute:
        """Confirm DNS is configured and nudge certificate validation —
        the call that takes a route from ``pending_dns`` toward ``active``
        once the CNAME is live."""
        _validate_id(route_id, "route_id")
        response = self._make_domains_request("POST", f"/routes/{route_id}/refresh")
        return DomainRoute.from_api(response.json())
