"""
Secret Providers resource for the asynchronous GravixLayer client.

Same endpoints as :mod:`gravixlayer.resources.secret_providers`.
"""

from __future__ import annotations

from urllib.parse import urlencode

from typing import Any, Dict, List, Optional

from .._resource_utils import build_list_endpoint
from ..types.secret_providers import (
    SecretInfo,
    SecretList,
    SecretProvider,
    SecretProviderList,
    SuccessResponse,
    _parse_provider,
    _parse_secret,
    IdentityAPIKey,
    IdentityAPIKeyList,
)


class AsyncProviders:
    """Async Identity providers resource at ``client.identity.providers``."""

    def __init__(self, client):
        self.client = client

    async def _make_identity_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ):
        return await self.client._make_request(
            method, endpoint, data, _service="v1/identity", **kwargs
        )

    async def create(
        self,
        name: str,
        provider_type: str = "api_key",
        secrets: Optional[List[Dict[str, str]]] = None,
        project_id: Optional[str] = None,
    ) -> SecretProvider:
        body: Dict[str, Any] = {
            "name": name,
            "provider_type": provider_type,
        }
        if secrets:
            body["secrets"] = [
                {
                    "key": s["key"],
                    "value": s["value"],
                    **(
                        {"allowed_origins": s["allowed_origins"]}
                        if s.get("allowed_origins")
                        else {}
                    ),
                }
                for s in secrets
            ]
        endpoint = "providers"
        if project_id:
            endpoint = f"providers?project_id={project_id}"
        response = await self._make_identity_request("POST", endpoint, body)
        return _parse_provider(response.json()["provider"])

    async def list(
        self,
        limit: int = 100,
        offset: int = 0,
        project_id: Optional[str] = None,
        search: Optional[str] = None,
    ) -> SecretProviderList:
        endpoint = build_list_endpoint(
            "providers",
            limit=limit,
            offset=offset,
            extra_params={"project_id": project_id, "search": search},
        )
        response = await self._make_identity_request("GET", endpoint)
        data = response.json()
        providers = [_parse_provider(p) for p in (data.get("providers") or [])]
        return SecretProviderList(providers=providers, total=int(data.get("total", 0)))

    async def list_by_type(
        self,
        provider_type: str,
        limit: int = 100,
        offset: int = 0,
    ) -> SecretProviderList:
        """List the account's providers of one type — ``oauth2``, ``oidc``, or ``api_key``."""
        if not provider_type or not provider_type.strip():
            raise ValueError("provider_type must not be empty")
        endpoint = build_list_endpoint(
            f"providers/by-type/{provider_type}",
            limit=limit,
            offset=offset,
        )
        response = await self._make_identity_request("GET", endpoint)
        data = response.json()
        providers = [_parse_provider(p) for p in (data.get("providers") or [])]
        return SecretProviderList(providers=providers, total=int(data.get("total", 0)))

    async def list_api_keys(
        self,
        provider_id: Optional[str] = None,
        project_id: Optional[str] = None,
        include_revoked: bool = False,
        limit: Optional[int] = None,
        offset: Optional[int] = None,
    ) -> IdentityAPIKeyList:
        """List the redacted API keys of a provider or project.

        Key material is never returned — the listing carries metadata, usage
        counters, and revocation state. Exactly one of ``provider_id`` or
        ``project_id`` is required; ``provider_id`` wins when both are set.
        """
        if not provider_id and not project_id:
            raise ValueError("provider_id or project_id is required")
        params: Dict[str, Any] = {}
        if provider_id:
            params["provider_id"] = provider_id
        elif project_id:
            params["project_id"] = project_id
        if include_revoked:
            params["include_revoked"] = "true"
        if limit is not None:
            params["limit"] = limit
        if offset is not None:
            params["offset"] = offset
        endpoint = f"api-keys?{urlencode(params)}" if params else "api-keys"
        response = await self._make_identity_request("GET", endpoint)
        data = response.json()
        return IdentityAPIKeyList(
            api_keys=[IdentityAPIKey.from_api(k) for k in (data.get("api_keys") or [])],
            total=int(data.get("total", 0)),
            limit=int(data.get("limit", 0)),
            offset=int(data.get("offset", 0)),
        )

    async def get(self, provider_id: str) -> SecretProvider:
        response = await self._make_identity_request(
            "GET", f"providers/{provider_id}"
        )
        return _parse_provider(response.json()["provider"])

    async def update(
        self,
        provider_id: str,
        name: Optional[str] = None,
        provider_type: Optional[str] = None,
        is_active: Optional[bool] = None,
        project_id: Optional[str] = None,
    ) -> SecretProvider:
        body: Dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if provider_type is not None:
            body["provider_type"] = provider_type
        if is_active is not None:
            body["is_active"] = is_active
        endpoint = f"providers/{provider_id}"
        if project_id:
            endpoint = f"{endpoint}?project_id={project_id}"
        response = await self._make_identity_request("PATCH", endpoint, body)
        return _parse_provider(response.json()["provider"])

    async def delete(
        self, provider_id: str, project_id: Optional[str] = None
    ) -> SuccessResponse:
        endpoint = f"providers/{provider_id}"
        if project_id:
            endpoint = f"{endpoint}?project_id={project_id}"
        response = await self._make_identity_request("DELETE", endpoint)
        data = response.json()
        return SuccessResponse(success=bool(data.get("success", True)))

    async def add_secret(
        self,
        provider_id: str,
        key: str,
        value: str,
        allowed_origins: Optional[List[str]] = None,
        project_id: Optional[str] = None,
    ) -> SecretInfo:
        endpoint = f"providers/{provider_id}/secrets"
        if project_id:
            endpoint = f"{endpoint}?project_id={project_id}"
        body: Dict[str, Any] = {"key": key, "value": value}
        if allowed_origins is not None:
            body["allowed_origins"] = allowed_origins
        response = await self._make_identity_request("POST", endpoint, body)
        return _parse_secret(response.json()["secret"])

    async def list_secrets(self, provider_id: str) -> SecretList:
        response = await self._make_identity_request(
            "GET", f"providers/{provider_id}/secrets"
        )
        data = response.json()
        return SecretList(
            secrets=[_parse_secret(s) for s in (data.get("secrets") or [])]
        )

    async def update_secret(
        self,
        provider_id: str,
        secret_id: str,
        key: Optional[str] = None,
        value: Optional[str] = None,
        allowed_origins: Optional[List[str]] = None,
        project_id: Optional[str] = None,
    ) -> SecretInfo:
        body: Dict[str, Any] = {}
        if key is not None:
            body["key"] = key
        if value is not None:
            body["value"] = value
        if allowed_origins is not None:
            body["allowed_origins"] = allowed_origins
        endpoint = f"providers/{provider_id}/secrets/{secret_id}"
        if project_id:
            endpoint = f"{endpoint}?project_id={project_id}"
        response = await self._make_identity_request("PATCH", endpoint, body)
        return _parse_secret(response.json()["secret"])

    async def delete_secret(
        self,
        provider_id: str,
        secret_id: str,
        project_id: Optional[str] = None,
    ) -> SuccessResponse:
        endpoint = f"providers/{provider_id}/secrets/{secret_id}"
        if project_id:
            endpoint = f"{endpoint}?project_id={project_id}"
        response = await self._make_identity_request("DELETE", endpoint)
        data = response.json()
        return SuccessResponse(success=bool(data.get("success", True)))

    async def attach(
        self,
        provider_id: str,
        runtime_id: str,
        project_id: Optional[str] = None,
    ) -> SuccessResponse:
        endpoint = f"providers/{provider_id}/attach"
        if project_id:
            endpoint = f"{endpoint}?project_id={project_id}"
        response = await self._make_identity_request(
            "POST", endpoint, {"runtime_id": runtime_id}
        )
        data = response.json()
        return SuccessResponse(success=bool(data.get("success", True)))

    async def detach(
        self,
        provider_id: str,
        runtime_id: str,
        project_id: Optional[str] = None,
    ) -> SuccessResponse:
        endpoint = f"providers/{provider_id}/attach/{runtime_id}"
        if project_id:
            endpoint = f"{endpoint}?project_id={project_id}"
        response = await self._make_identity_request("DELETE", endpoint)
        data = response.json()
        return SuccessResponse(success=bool(data.get("success", True)))

    async def list_for_runtime(self, runtime_id: str) -> SecretProviderList:
        response = await self._make_identity_request(
            "GET", f"runtimes/{runtime_id}/providers"
        )
        data = response.json()
        providers = [_parse_provider(p) for p in (data.get("providers") or [])]
        return SecretProviderList(providers=providers, total=len(providers))


class AsyncCollections:
    """Async credential-collection sessions at ``client.identity.collections``."""

    def __init__(self, client):
        self.client = client

    async def _make_identity_request(self, method, endpoint, data=None, **kwargs):
        return await self.client._make_request(
            method, endpoint, data, _service="v1/identity", **kwargs
        )

    async def create(
        self,
        name: str,
        keys: List[str],
        allowed_origins: Optional[List[str]] = None,
        runtime_id: Optional[str] = None,
        ttl_ms: Optional[int] = None,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Mint a one-time collection link. The response carries ``token``
        exactly once — the raw bearer is never stored server-side."""
        body: Dict[str, Any] = {"name": name, "keys": keys}
        if allowed_origins is not None:
            body["allowed_origins"] = allowed_origins
        if runtime_id is not None:
            body["runtime_id"] = runtime_id
        if ttl_ms is not None:
            body["ttl_ms"] = ttl_ms
        if project_id is not None:
            body["project_id"] = project_id
        response = await self._make_identity_request("POST", "collections", body)
        return response.json()

    async def list(self) -> Dict[str, Any]:
        """List collection sessions — metadata only, never tokens."""
        response = await self._make_identity_request("GET", "collections")
        return response.json()

    async def get(self, collection_id: str) -> Dict[str, Any]:
        """Get one collection session's status."""
        response = await self._make_identity_request("GET", f"collections/{collection_id}")
        return response.json()

    async def revoke(self, collection_id: str) -> bool:
        """Revoke a pending collection link."""
        response = await self._make_identity_request("DELETE", f"collections/{collection_id}")
        data = response.json()
        return bool(data.get("success", True))
