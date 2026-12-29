"""
Template Build Pipeline resource for synchronous client.

Provides methods for creating, building, polling, listing, and
deleting templates via the Gravix Layer API.
"""

import json
import sys
import time
import logging
from typing import Dict, Any, Iterator, Optional, Union

from .._cli_progress import PhaseSpinner, fmt_duration, next_display_stage
from .._resource_utils import build_list_endpoint, parse_paginated_items
from ..types.templates import (
    TemplateBuilder,
    TemplateBuildEvent,
    TemplateBuildResponse,
    TemplateBuildStatus,
    TemplateBuildStatusEnum,
    TemplateInfo,
    TemplateSnapshot,
    TemplateListResponse,
    TemplateDeleteResponse,
    BuildLogEntry,
    BuildLogCallback,
    template_build_display_name,
    _parse_build_event,
    _parse_build_response,
    _parse_build_status,
    _parse_template_info,
    _parse_snapshot,
)

logger = logging.getLogger(__name__)


def _attach_placement(
    payload: Dict[str, Any],
    client,
    cloud: Optional[str] = None,
    region: Optional[str] = None,
) -> Dict[str, Any]:
    """Fill cloud/region from the client unless the payload already has them.

    Same contract as runtime create: either dimension is carried only when
    the payload, the caller, or the client chose it — unset, the server
    resolves the platform default placement. A copy is returned so a
    caller-owned dict is not mutated.
    """
    out = dict(payload)
    resolved_cloud = str(out.get("cloud") or cloud or getattr(client, "cloud", "") or "").strip()
    resolved_region = str(out.get("region") or region or getattr(client, "region", "") or "").strip()
    if resolved_cloud:
        out["cloud"] = resolved_cloud
    else:
        out.pop("cloud", None)
    if resolved_region:
        out["region"] = resolved_region
    else:
        out.pop("region", None)
    return out


class TemplateBuildError(Exception):
    """Raised when a template build fails."""

    def __init__(self, build_id: str, message: str, status: Optional[TemplateBuildStatus] = None):
        self.build_id = build_id
        self.status = status
        super().__init__(f"Template build {build_id} failed: {message}")


class TemplateBuildTimeoutError(TemplateBuildError):
    """Raised when a template build exceeds the timeout."""

    def __init__(self, build_id: str, timeout_secs: int, status: Optional[TemplateBuildStatus] = None):
        self.timeout_secs = timeout_secs
        super().__init__(
            build_id,
            f"Build did not complete within {timeout_secs}s",
            status=status,
        )


class Templates:
    """Template Build Pipeline resource.

    Exposes methods for the Gravix Layer template API:
        POST   /v1/agents/template/build
        GET    /v1/agents/template/builds/:build_id/status
        GET    /v1/agents/template
        GET    /v1/agents/template/:id
        GET    /v1/agents/template/:id/snapshot
        DELETE /v1/agents/template/:id

    Example:
        >>> from gravixlayer import GravixLayer
        >>> from gravixlayer.types.templates import TemplateBuilder
        >>>
        >>> client = GravixLayer(api_key="...", cloud="gravix", region="us-central-1")
        >>> templates = Templates(client)
        >>>
        >>> builder = (
        ...     TemplateBuilder("my-ml-env")
        ...     .from_image("python:3.12-slim")
        ...     .apt_install("git", "curl")
        ...     .pip_install("numpy", "pandas")
        ...     .start_cmd("python /app/serve.py")
        ... )
        >>>
        >>> # Blocking build with status polling
        >>> status = templates.build_and_wait(builder, timeout_secs=900)
        >>> print(status.template_id)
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
        return self.client._make_request(method, endpoint, data, _service="v1/agents", **kwargs)

    # -- Build operations ---------------------------------------------------

    def build(
        self,
        builder: Union[TemplateBuilder, Dict[str, Any]],
        *,
        cloud: Optional[str] = None,
        region: Optional[str] = None,
    ) -> TemplateBuildResponse:
        """Start an asynchronous template build.

        Args:
            builder: A TemplateBuilder instance or a raw dict matching
                     the BuildTemplateRequest schema.
            cloud: Cloud to build in. Defaults to the client's cloud
                   (``gravix``, or ``GRAVIXLAYER_CLOUD``).
            region: Region to build in. Defaults to the client's region when
                    one is configured; otherwise the server resolves the
                    placement default.

        Returns:
            TemplateBuildResponse with build_id for status polling.
        """
        if isinstance(builder, TemplateBuilder):
            payload = builder.to_dict()
        else:
            payload = dict(builder)

        payload = _attach_placement(payload, self.client, cloud=cloud, region=region)
        response = self._make_agents_request("POST", "template/build", payload)
        return _parse_build_response(response.json())

    def retry_build(self, build_id: str) -> TemplateBuildResponse:
        """Start a fresh build from the same definition as a previous one.

        The response carries the **new** build's id — the original build's
        history and status are untouched.

        Args:
            build_id: The build ID whose definition is rebuilt.

        Returns:
            TemplateBuildResponse with the new build_id for status polling.
        """
        response = self._make_agents_request("POST", f"template/builds/{build_id}/retry")
        return _parse_build_response(response.json())

    def get_build_status(self, build_id: str) -> TemplateBuildStatus:
        """Poll the status of a running template build.

        Args:
            build_id: The build ID returned by build().

        Returns:
            TemplateBuildStatus with current phase and progress.
        """
        response = self._make_agents_request("GET", f"template/builds/{build_id}/status")
        return _parse_build_status(response.json())

    def stream_build_events(self, build_id: str, after_seq: int = 0) -> Iterator[TemplateBuildEvent]:
        """Stream a build's durable event log as server-sent events.

        The stream replays stored events (``seq > after_seq``), then follows
        live output until the build reaches a terminal state and the stream
        closes with a ``stream_end`` event. Reconnect with ``after_seq`` set
        to the last received ``seq`` to resume without losing lines.

        Args:
            build_id: The build ID returned by build().
            after_seq: Resume point — only events with seq greater than
                       this are delivered (default 0, replay everything).

        Yields:
            TemplateBuildEvent for each frame until ``stream_end``.
        """
        response = self._make_agents_request(
            "GET",
            f"template/builds/{build_id}/events?after_seq={after_seq}",
            stream=True,
            headers={"Accept": "text/event-stream"},
        )
        try:
            last = after_seq
            data_lines: list = []
            for line in response.iter_lines():
                if line.startswith("id: "):
                    try:
                        last = max(last, int(line[4:]))
                    except ValueError:
                        pass
                elif line.startswith("data: "):
                    data_lines.append(line[6:])
                elif line == "" and data_lines:
                    event = _parse_build_event(json.loads("\n".join(data_lines)), last)
                    data_lines.clear()
                    yield event
                    if event.kind == "stream_end":
                        return
        finally:
            response.close()

    def build_and_wait(
        self,
        builder: Union[TemplateBuilder, Dict[str, Any]],
        poll_interval_secs: float = 5.0,
        timeout_secs: int = 900,
        on_status: Optional[BuildLogCallback] = None,
        cloud: Optional[str] = None,
        region: Optional[str] = None,
    ) -> TemplateBuildStatus:
        """Start a build and block until it completes or fails.

        On a TTY, shows BUILDING / VERIFYING stages (spinner and elapsed
        times; implemented in the SDK, not in user code). Pass ``on_status``
        to disable the built-in display and handle updates yourself.

        Args:
            builder: A TemplateBuilder or raw dict for the build request.
            poll_interval_secs: Seconds between status polls (default 5).
            timeout_secs: Maximum seconds to wait (default 900).
            on_status: Optional callback on each **phase change** (not every poll).
            cloud: Cloud to build in. Defaults to the client's cloud.
            region: Region to build in. Defaults to the client's region.

        Returns:
            Final TemplateBuildStatus when the build reaches a terminal state.

        Raises:
            TemplateBuildError: If the build fails.
            TemplateBuildTimeoutError: If the build exceeds timeout.
        """
        display_name = template_build_display_name(builder)
        build_response = self.build(builder, cloud=cloud, region=region)
        build_id = build_response.build_id

        logger.info(
            "Template build started: build_id=%s template_id=%s",
            build_id,
            build_response.template_id,
        )

        if on_status:
            on_status(
                BuildLogEntry(
                    level="info",
                    message=f"Build started: {build_response.message}",
                )
            )

        deadline = time.monotonic() + timeout_secs
        last_phase_raw = ""
        last_display_label = ""
        phase_start = time.monotonic()
        build_start = time.monotonic()

        show_spinner = on_status is None and sys.stderr.isatty()
        spinner = PhaseSpinner() if show_spinner else None

        if show_spinner:
            sys.stderr.write(f"\nBuilding template {display_name}...\n\n")
            sys.stderr.flush()

        while True:
            if time.monotonic() > deadline:
                if spinner:
                    spinner.stop()
                try:
                    final = self.get_build_status(build_id)
                except Exception:
                    final = None
                raise TemplateBuildTimeoutError(build_id, timeout_secs, status=final)

            status = self.get_build_status(build_id)

            if status.phase != last_phase_raw:
                last_phase_raw = status.phase
                logger.info(
                    "Build %s: phase=%s progress=%d%%",
                    build_id,
                    status.phase,
                    status.progress_percent,
                )
                if on_status:
                    on_status(
                        BuildLogEntry(
                            level="info",
                            message=f"Phase: {status.phase} ({status.progress_percent}%)",
                        )
                    )

            if status.is_terminal:
                elapsed_s = time.monotonic() - phase_start
                total_s = time.monotonic() - build_start
                if status.is_success:
                    if spinner:
                        spinner.finish(
                            last_display_label,
                            elapsed_s,
                            total_s,
                            ready_message="Template build successful",
                        )
                        sys.stderr.write(f"  Template ID: {status.template_id}\n")
                        sys.stderr.flush()
                    else:
                        logger.info("Build %s completed successfully", build_id)
                        if on_status:
                            on_status(
                                BuildLogEntry(
                                    level="info",
                                    message="Build completed successfully",
                                )
                            )
                    return status

                error_msg = status.error or "Unknown build failure"
                if spinner:
                    spinner.stop()
                    sys.stderr.write(f"\r  FAILED: {error_msg} ({fmt_duration(total_s)})\n")
                    sys.stderr.flush()
                else:
                    logger.error("Build %s failed: %s", build_id, error_msg)
                    if on_status:
                        on_status(
                            BuildLogEntry(
                                level="error",
                                message=f"Build failed: {error_msg}",
                            )
                        )
                raise TemplateBuildError(build_id, error_msg, status=status)

            current_display = next_display_stage(last_display_label, status.phase)
            if current_display is not None:
                now = time.monotonic()
                elapsed_s = now - phase_start
                if spinner:
                    spinner.update(current_display, now, elapsed_s, last_display_label)
                elif on_status is None and last_display_label:
                    logger.info("%s: DONE (%s)", last_display_label, fmt_duration(elapsed_s))
                phase_start = now
                last_display_label = current_display

            time.sleep(poll_interval_secs)

    # -- Template CRUD ------------------------------------------------------

    def list(
        self,
        limit: int = 100,
        offset: int = 0,
        project_id: Optional[str] = None,
        include_inactive: bool = False,
    ) -> TemplateListResponse:
        """List available sandbox/runtime templates.

        Agent templates are not included; use the agents API for those.
        Kind is set by the build endpoint — callers do not pass it.

        Args:
            include_inactive: Also return the account's unpublished
                templates — rows whose builds are pending, running, or
                failed and still hold their name — for retry or delete.
                Their ``latest_build_status`` field carries the reason.
        """
        endpoint = build_list_endpoint(
            "template",
            limit=limit,
            offset=offset,
            extra_params={
                "project_id": project_id,
                "kind": "sandbox",
                "include_inactive": "true" if include_inactive else None,
            },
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

    def get(self, template_id: str) -> TemplateInfo:
        """Get a single template by ID.

        Args:
            template_id: The template UUID.

        Returns:
            TemplateInfo with full template metadata.
        """
        response = self._make_agents_request("GET", f"template/{template_id}")
        return _parse_template_info(response.json())

    def get_snapshot(self, template_id: str) -> TemplateSnapshot:
        """Get template snapshot information.

        Args:
            template_id: The template UUID.

        Returns:
            TemplateSnapshot with snapshot metadata.
        """
        response = self._make_agents_request("GET", f"template/{template_id}/snapshot")
        return _parse_snapshot(response.json())

    def delete(self, template_id: str) -> TemplateDeleteResponse:
        """Delete a template and its snapshot.

        Args:
            template_id: The template UUID.

        Returns:
            TemplateDeleteResponse confirming deletion.
        """
        self._make_agents_request("DELETE", f"template/{template_id}")
        # Backend returns 204 No Content
        return TemplateDeleteResponse(template_id=template_id, deleted=True)
