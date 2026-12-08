"""
Browser plane — semantic control of the runtime's browser.

``client.runtime.browser`` drives the browser that lives inside the runtime.
Actions are element-first: pass a ref from ``snapshot()`` (``"e3"``) or a
``{"by": ..., "value": ...}`` selector, and the runtime resolves, checks
actionability, dispatches, and waits for the page to settle before returning.
Coordinates work too when the surface isn't an element (canvas, WebGL).
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import TYPE_CHECKING, Any, AsyncIterator, Dict, Iterator, List, Optional, Tuple

try:
    from typing import NotRequired, TypedDict
except ImportError:  # Python < 3.11
    from typing_extensions import NotRequired, TypedDict
from urllib.parse import quote

from ..types.runtime import _validate_runtime_id

if TYPE_CHECKING:
    from .runtime import Runtimes
    from .async_runtime import AsyncRuntimes


def _q(seg: Any) -> str:
    """Percent-encode one URL path segment — caller-supplied ids (browser,
    target, download) must never carry ``/``, ``?`` or ``#`` into a path."""
    return quote(str(seg), safe="-_.")


def _iter_event_frames(lines: Any) -> Iterator[Dict[str, Any]]:
    """Fold an SSE line iterator into ``{seq, kind, data}`` dicts.

    Each frame is ``id: {seq}`` + ``event: {kind}`` + ``data: {entry}``;
    comment keep-alives and blank lines are skipped. ``data`` is JSON
    decoded when it parses, otherwise carried verbatim."""
    seq: Optional[int] = None
    kind = "message"
    data_lines: List[str] = []

    def dispatch() -> Optional[Dict[str, Any]]:
        nonlocal seq, kind, data_lines
        if not data_lines:
            return None
        joined = "\n".join(data_lines)
        try:
            data: Any = json.loads(joined)
        except json.JSONDecodeError:
            data = joined
        frame = {"seq": seq, "kind": kind, "data": data}
        seq = None
        kind = "message"
        data_lines = []
        return frame

    for raw in lines:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        line = line.rstrip("\r").rstrip("\n")
        if not line:
            # blank line — frame boundary per the SSE spec
            frame = dispatch()
            if frame is not None:
                yield frame
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.lstrip(" ")
        if field == "id":
            try:
                seq = int(value)
            except ValueError:
                pass
        elif field == "event":
            kind = value or "message"
        elif field == "data":
            data_lines.append(value)
    frame = dispatch()
    if frame is not None:
        yield frame


async def _aiter_event_frames(lines: Any) -> AsyncIterator[Dict[str, Any]]:
    """Async counterpart of :func:`_iter_event_frames`."""
    seq: Optional[int] = None
    kind = "message"
    data_lines: List[str] = []

    def dispatch() -> Optional[Dict[str, Any]]:
        nonlocal seq, kind, data_lines
        if not data_lines:
            return None
        joined = "\n".join(data_lines)
        try:
            data: Any = json.loads(joined)
        except json.JSONDecodeError:
            data = joined
        frame = {"seq": seq, "kind": kind, "data": data}
        seq = None
        kind = "message"
        data_lines = []
        return frame

    async for raw in lines:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        line = line.rstrip("\r").rstrip("\n")
        if not line:
            frame = dispatch()
            if frame is not None:
                yield frame
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.lstrip(" ")
        if field == "id":
            try:
                seq = int(value)
            except ValueError:
                pass
        elif field == "event":
            kind = value or "message"
        elif field == "data":
            data_lines.append(value)
    frame = dispatch()
    if frame is not None:
        yield frame


def _target(target: Any) -> Optional[Dict[str, Any]]:
    """Normalize an element target: a ref string, an (x, y) coords pair, or the
    full ``{by, value, attrs, exact, pierce, inner}`` selector dict."""
    if target is None:
        return None
    if isinstance(target, str):
        return {"by": "ref", "value": target}
    if isinstance(target, (tuple, list)) and len(target) == 2:
        return {"by": "coords", "attrs": {"x": str(target[0]), "y": str(target[1])}}
    return dict(target)


class BrowserFingerprint(TypedDict, total=False):
    """Coherent device persona claims for a browser's default context. Every
    field is optional; generated personas (``persona`` seed) draw the hardware
    block as one correlated tuple, and explicit claims override per field.

    Wire documentation for the hardware block: ``screen_width`` /
    ``screen_height`` are CSS pixels, ``device_pixel_ratio`` the DPR,
    ``hardware_concurrency`` navigator.hardwareConcurrency,
    ``device_memory_gb`` navigator.deviceMemory (power of two),
    ``webgl_vendor`` / ``webgl_renderer`` the UNMASKED_*_WEBGL pair (use the
    ANGLE forms real Chrome reports), ``color_depth`` screen.colorDepth."""

    user_agent: str
    platform: str
    ua_full_version: str
    locale: str
    timezone_id: str
    geolocation_lat: float
    geolocation_lon: float
    geolocation_accuracy: float
    mobile: bool
    screen_width: int
    screen_height: int
    device_pixel_ratio: float
    hardware_concurrency: int
    device_memory_gb: int
    webgl_vendor: str
    webgl_renderer: str
    color_depth: int


class TargetSpec(TypedDict, total=False):
    """Full element-target selector. Most callers pass a ref string or an
    ``(x, y)`` pair instead — this is the complete vocabulary for everything
    else.

    ``by`` values: ``ref`` (snapshot reference), ``css``, ``xpath``, ``text``,
    ``role``, ``label`` (associated label text), ``placeholder``, ``alt``,
    ``title``, ``testid`` (data-testid), ``coords``, ``frame`` (iframe descent).
    ``attrs`` carries the role/name for role selectors and x/y for coords.
    ``exact`` demands a full-string match; ``nth`` selects among multiple
    matches; ``pierce`` crosses shadow roots; ``inner`` chains a target inside
    the matched frame/host."""

    by: str
    value: str
    attrs: Dict[str, str]
    exact: bool
    nth: int
    pierce: bool
    inner: "TargetSpec"


class CaptchaSolver(TypedDict, total=False):
    """Autonomous captcha-solving configuration. The key is a vault secret
    reference — never the key material itself. Either a vendor preset or an
    explicit endpoint."""

    key_secret_ref: str
    vendor: str
    endpoint: str


_COMMAND_VERBS = frozenset({"back", "forward", "reload", "activate"})


def _open_body(
    engine: str,
    headless: bool,
    profile_dir: str,
    args: Optional[List[str]],
    url: str,
    captcha_policy: str = "",
    fingerprint: Optional[BrowserFingerprint] = None,
    block_resources: Optional[List[str]] = None,
    sign_agent_url: str = "",
    sign_key_seed: str = "",
    persona: str = "",
    captcha_solver: Optional[CaptchaSolver] = None,
    stealth: bool = False,
    allowed_domains: str = "",
    ignore_cert_errors: bool = False,
    metadata: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"engine": engine, "headless": headless}
    if profile_dir:
        body["profile_dir"] = profile_dir
    if args:
        body["args"] = args
    if url:
        body["url"] = url
    if captcha_policy:
        body["captcha_policy"] = captcha_policy
    if captcha_solver is not None:
        body["captcha_solver"] = captcha_solver
    if fingerprint:
        body["fingerprint"] = fingerprint
    if block_resources:
        body["block_resources"] = block_resources
    if sign_agent_url:
        body["sign_agent_url"] = sign_agent_url
    if sign_key_seed:
        body["sign_key_seed"] = sign_key_seed
    if persona:
        body["persona"] = persona
    if stealth:
        body["stealth"] = True
    if allowed_domains:
        body["allowed_domains"] = allowed_domains
    if ignore_cert_errors:
        body["ignore_cert_errors"] = True
    if metadata:
        body["metadata"] = metadata
    return body


def _shot_body(
    target_id: str, format: str, full_page: bool, element: Any, quality: int, wait_stable_ms: int, timeout_ms: int
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"target_id": target_id, "format": format, "full_page": full_page}
    if element is not None:
        body["element"] = _target(element)
    if quality:
        body["quality"] = quality
    if wait_stable_ms:
        body["wait_stable_ms"] = wait_stable_ms
        body["timeout_ms"] = timeout_ms or wait_stable_ms * 4
    return body


def _act(
    verb: str,
    target_id: str,
    target: Any,
    settle: bool,
    extra: Dict[str, Any],
    force: bool = False,
    settle_timeout_ms: int = 0,
    target_timeout_ms: int = 0,
    idempotency_key: str = "",
    wait: Optional[bool] = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "verb": verb,
        "target_id": target_id,
        "settle": settle,
        "force": force,
        "settle_timeout_ms": settle_timeout_ms,
        "target_timeout_ms": target_timeout_ms,
    }
    if target is not None:
        body["target"] = _target(target)
    body.update(extra)
    if idempotency_key:
        body["idempotency_key"] = idempotency_key
    if wait is not None:
        # Presence-tracked on the wire: absent preserves synchronous behavior;
        # explicit False opts into async execution collected via action_status.
        body["wait"] = wait
    return body


class RuntimeBrowserResource:
    """Browser operations under ``client.runtime.browser``.

    Design note — the ``POST .../browser/{bid}/mcp`` endpoint is deliberately
    not exposed here. That route is a protocol adaptation of the browser tool
    surface for MCP-native clients (agent runtimes speaking JSON-RPC), not a
    capability: every one of its tools maps 1:1 onto operations this resource
    already exposes in typed, first-class form. Calling through it would give
    SDK users strictly less — untyped JSON-RPC envelopes instead of typed
    methods, presence semantics, and validation. SDKs model capabilities, not
    protocol bindings. A raw passthrough for users building MCP gateways is a
    documented deferred decision, not an oversight."""

    __slots__ = ("_rt", "_default", "_default_lock")

    def __init__(self, runtimes: "Runtimes"):
        self._rt = runtimes
        self._default: Dict[str, str] = {}
        self._default_lock = threading.Lock()

    def _ensure(self, runtime_id: str) -> str:
        """The default browser for a runtime — opened on first use. The lock
        keeps concurrent first-use from double-opening: one caller opens, the
        rest reuse."""
        bid = self._default.get(runtime_id)
        if bid:
            return bid
        with self._default_lock:
            bid = self._default.get(runtime_id)
            if not bid:
                bid = self.open(runtime_id)["browser_id"]
                self._default[runtime_id] = bid
        return bid

    def goto(
        self, runtime_id: str, url: str, target_id: str = "", wait_until: str = "load", timeout_ms: int = 30_000
    ) -> Dict[str, Any]:
        """Auto-opens a browser if needed and navigates it — the simple path.
        If the remembered browser died, reopen and retry once."""
        _validate_runtime_id(runtime_id)
        from gravixlayer.types.exceptions import GravixLayerError

        bid = self._ensure(runtime_id)
        try:
            return self.navigate(
                runtime_id, bid, url, target_id=target_id, wait_until=wait_until, timeout_ms=timeout_ms
            )
        except GravixLayerError as e:
            if e.status != 404 or self._default.get(runtime_id) != bid:
                raise
            self._default.pop(runtime_id, None)
            return self.navigate(
                runtime_id,
                self._ensure(runtime_id),
                url,
                target_id=target_id,
                wait_until=wait_until,
                timeout_ms=timeout_ms,
            )

    def _j(self, method: str, endpoint: str, data: Optional[Dict[str, Any]] = None):
        return self._rt._make_agents_request(method, endpoint, data).json()

    def _action(self, runtime_id: str, browser_id: str, verb: str, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/actions/{verb}", body)

    # -- lifecycle -------------------------------------------------------------

    def open(
        self,
        runtime_id: str,
        engine: str = "chromium",
        headless: bool = False,
        profile_dir: str = "",
        args: Optional[List[str]] = None,
        url: str = "",
        captcha_policy: str = "",
        fingerprint: Optional[BrowserFingerprint] = None,
        block_resources: Optional[List[str]] = None,
        sign_agent_url: str = "",
        sign_key_seed: str = "",
        persona: str = "",
        captcha_solver: Optional[CaptchaSolver] = None,
        stealth: bool = False,
        allowed_domains: str = "",
        ignore_cert_errors: bool = False,
        metadata: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Open a browser. Headed by default — the window is on the runtime's
        display, so ``view()`` and pixel actions work on it.

        ``captcha_policy="handoff"`` transfers live control to a human when
        a captcha challenge is detected. ``fingerprint`` applies a coherent
        device persona (``user_agent``, ``platform``, ``ua_full_version``,
        ``locale``, ``timezone_id``, ``geolocation_*``, ``mobile``).

        ``stealth`` installs the automation-surface hygiene init script on
        every document. ``allowed_domains`` is a comma-separated main-frame
        navigation allowlist (empty = unrestricted). ``ignore_cert_errors``
        accepts invalid certificates — test environments only, never
        production. ``metadata`` attaches operator key-value labels."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST", f"runtime/{runtime_id}/browser/open", _open_body(
                engine, headless, profile_dir, args, url, captcha_policy, fingerprint,
                block_resources, sign_agent_url, sign_key_seed, persona, captcha_solver,
                stealth, allowed_domains, ignore_cert_errors, metadata,
            )
        )

    def close(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        if self._default.get(runtime_id) == browser_id:
            self._default.pop(runtime_id, None)
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/close")

    def list(self, runtime_id: str) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return self._j("GET", f"runtime/{runtime_id}/browser")

    def status(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return self._j("GET", f"runtime/{runtime_id}/browser/{_q(browser_id)}/status")

    # -- navigation -------------------------------------------------------------

    def navigate(
        self,
        runtime_id: str,
        browser_id: str,
        url: str,
        target_id: str = "",
        wait_until: str = "load",
        timeout_ms: int = 30_000,
    ) -> Dict[str, Any]:
        """Navigate a target; returns once the page settles."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/navigate",
            {"target_id": target_id, "url": url, "wait_until": wait_until, "timeout_ms": timeout_ms},
        )

    def _command(self, runtime_id: str, browser_id: str, verb: str, target_id: str) -> Dict[str, Any]:
        return self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/{verb}", {"target_id": target_id, "verb": verb}
        )

    def command(self, runtime_id: str, browser_id: str, verb: str, target_id: str = "") -> Dict[str, Any]:
        """Generic target verb — ``back``/``forward``/``reload``/``activate``.
        The named methods cover the same set; this is the escape hatch."""
        _validate_runtime_id(runtime_id)
        if verb not in _COMMAND_VERBS:
            raise ValueError(f"verb must be one of {sorted(_COMMAND_VERBS)}")
        return self._command(runtime_id, browser_id, verb, target_id)

    def activate(self, runtime_id: str, browser_id: str, target_id: str) -> Dict[str, Any]:
        """Bring a target (tab) to the front."""
        _validate_runtime_id(runtime_id)
        return self._command(runtime_id, browser_id, "activate", target_id)

    def back(self, runtime_id: str, browser_id: str, target_id: str = "") -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return self._command(runtime_id, browser_id, "back", target_id)

    def forward(self, runtime_id: str, browser_id: str, target_id: str = "") -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return self._command(runtime_id, browser_id, "forward", target_id)

    def reload(self, runtime_id: str, browser_id: str, target_id: str = "") -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return self._command(runtime_id, browser_id, "reload", target_id)

    # -- observation -------------------------------------------------------------

    def screenshot(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str = "",
        format: str = "png",
        full_page: bool = False,
        element: Any = None,
        quality: int = 0,
        wait_stable_ms: int = 0,
        timeout_ms: int = 0,
    ) -> Dict[str, Any]:
        """Page screenshot — viewport default; ``full_page`` or ``element`` for a
        scoped clip. ``quality`` applies to JPEG (0–100). Data is base64."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/screenshot",
            _shot_body(target_id, format, full_page, element, quality, wait_stable_ms, timeout_ms),
        )

    def snapshot(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str = "",
        viewport_only: bool = True,
        diff: str = "",
        filter_role: str = "",
        filter_name: str = "",
    ) -> Dict[str, Any]:
        """Interactable-element digest ``{ref, role, name, rect, ...}`` — the
        model's ground truth for targeting."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/snapshot",
            {
                "target_id": target_id,
                "viewport_only": viewport_only,
                "diff": diff,
                "filter_role": filter_role,
                "filter_name": filter_name,
            },
        )

    def evaluate(
        self,
        runtime_id: str,
        browser_id: str,
        expression: str,
        target_id: str = "",
        await_promise: bool = True,
        timeout_ms: int = 30_000,
        world: str = "isolated",
    ) -> Dict[str, Any]:
        """The escape hatch: run JavaScript in the page, get the JSON result.
        ``world`` selects the isolated world (default) or the page's main world."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/evaluate",
            {
                "target_id": target_id,
                "expression": expression,
                "await_promise": await_promise,
                "timeout_ms": timeout_ms,
                "world": world,
            },
        )

    # -- actions -------------------------------------------------------------

    def click(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        button: str = "left",
        click_count: int = 1,
        settle: bool = True,
        settle_timeout_ms: int = 0,
        force: bool = False,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Click an element (ref/selector/coords) — resolve, actionability,
        dispatch, settle."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "click",
            _act(
                "click",
                target_id,
                target,
                settle,
                {"button": button, "click_count": click_count},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def dblclick(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        button: str = "left",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Double-click an element."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "dblclick",
            _act(
                "dblclick",
                target_id,
                target,
                settle,
                {"button": button},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def hover(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Move the pointer onto an element (triggers :hover / tooltips)."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "hover",
            _act(
                "hover",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def fill(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        text: str = "",
        target_id: str = "",
        secret_ref: str = "",
        totp_seed: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Clear + insert text. ``secret_ref`` types from the secrets store so the
        value never crosses the client."""
        _validate_runtime_id(runtime_id)
        extra: Dict[str, Any] = {"secret_ref": secret_ref} if secret_ref else {"text": text}
        if totp_seed:
            extra["totp_seed"] = totp_seed
        return self._action(
            runtime_id,
            browser_id,
            "fill",
            _act(
                "fill",
                target_id,
                target,
                settle,
                extra,
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def type(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        text: str,
        target_id: str = "",
        delay_ms: int = 0,
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "type",
            _act(
                "type",
                target_id,
                target,
                settle,
                {"text": text, "delay_ms": delay_ms},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def press(
        self,
        runtime_id: str,
        browser_id: str,
        key: str,
        target: Any = None,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "press",
            _act(
                "press",
                target_id,
                target,
                settle,
                {"key": key},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def hotkey(
        self,
        runtime_id: str,
        browser_id: str,
        keys: List[str],
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "hotkey",
            _act(
                "hotkey",
                target_id,
                None,
                settle,
                {"keys": keys},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def scroll(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any = None,
        target_id: str = "",
        dx: int = 0,
        dy: int = 0,
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Scroll — page-level by default, or the element's box when targeted."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "scroll",
            _act(
                "scroll",
                target_id,
                target,
                settle,
                {"dx": dx, "dy": dy},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    # -- dialogs / downloads / pdf / view -------------------------------------------------------------

    def dialog(
        self,
        runtime_id: str,
        browser_id: str,
        accept: bool = True,
        prompt_text: str = "",
        auto_dismiss: bool = False,
        target_id: str = "",
    ) -> Dict[str, Any]:
        """Answer a pending alert/confirm/prompt (``prompt_text`` fills prompt
        dialogs). ``auto_dismiss=True`` instead restores auto-dismiss policy
        and clears any pending dialog."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/dialog",
            {"target_id": target_id, "accept": accept, "prompt_text": prompt_text, "auto_dismiss": auto_dismiss},
        )

    def targets(
        self, runtime_id: str, browser_id: str, url: str = "", activate: bool = True, context_id: str = ""
    ) -> Dict[str, Any]:
        """List targets, or open one (``url`` non-empty → new tab).
        ``context_id`` opens the target inside an isolated context from
        :meth:`create_context` — ``""`` is the default context."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"url": url, "activate": activate}
        if context_id:
            body["context_id"] = context_id
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/targets", body)

    def downloads(
        self,
        runtime_id: str,
        browser_id: str,
        wait_name: str = "",
        timeout_ms: int = 0,
        filter: str = "",
        state: str = "",
        limit: int = 0,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """List downloads; ``wait_name`` blocks until that file lands.
        ``filter`` substring-matches filename/url, ``state`` selects
        in_progress|completed|canceled (empty = all), ``limit``/``offset``
        paginate (limit 0 = all)."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if wait_name:
            body["wait_name"] = wait_name
            body["timeout_ms"] = timeout_ms or 30_000
        if filter:
            body["filter"] = filter
        if state:
            body["state"] = state
        if limit:
            body["limit"] = limit
        if offset:
            body["offset"] = offset
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/downloads", body)

    def download(self, runtime_id: str, browser_id: str, download_id: str, meta_only: bool = False, want_checksum: bool = False) -> Dict[str, Any]:
        """Entry + file bytes (base64). ``meta_only`` returns the entry only;
        ``want_checksum`` includes the file's SHA-256 for integrity verification."""
        _validate_runtime_id(runtime_id)
        ep = f"runtime/{runtime_id}/browser/{_q(browser_id)}/downloads/{_q(download_id)}"
        qs = []
        if meta_only:
            qs.append("meta_only=true")
        if want_checksum:
            qs.append("want_checksum=true")
        if qs:
            ep += "?" + "&".join(qs)
        return self._j("GET", ep)

    def pdf(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str,
        landscape: bool = False,
        print_background: bool = True,
        page_ranges: str = "",
        paper_width_in: float = 0.0,
        paper_height_in: float = 0.0,
        margins_in: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        """Render a target to PDF. Data is base64.

        ``margins_in``: ``{"top": 0.4, "bottom": ..., "left": ..., "right": ...}`` inches.
        """
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {
            "landscape": landscape,
            "print_background": print_background,
            "page_ranges": page_ranges,
            "paper_width_in": paper_width_in,
            "paper_height_in": paper_height_in,
        }
        if margins_in:
            for k in ("top", "bottom", "left", "right"):
                if k in margins_in:
                    body[f"margin_{k}_in"] = margins_in[k]
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/targets/{_q(target_id)}/pdf", body)

    def view(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str = "",
        fps: int = 0,
        quality: int = 0,
        role: str = "",
        rotate_token: bool = False,
    ) -> Dict[str, Any]:
        """Live view — returns the watch record. ``browser_url`` carries a
        fresh auth token and is what a human opens; every call mints one, so
        repeat calls always return a working link (each mint invalidates the
        previous token — already-open viewers keep their live sockets).
        ``rotate_token`` is accepted but no longer needed. ``role="watch"``
        mints a view-only link: ``view_token``/``watch_url`` carry a ``vt=``
        capability that sees frames but can never inject input. Headed
        browsers stream through the display's token-gated view where ``vt=``
        is required."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"target_id": target_id, "fps": fps, "quality": quality}
        if role:
            body["role"] = role
        if rotate_token:
            body["rotate_token"] = True
        from gravixlayer.resources.runtime_display import _with_watch_url

        return _with_watch_url(self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/view", body))

    def set_control_mode(self, runtime_id: str, browser_id: str, mode: str) -> Dict[str, Any]:
        """Live-view takeover mode ``shared`` | ``human`` | ``agent`` →
        ``{mode}`` — same contract as the display plane. Under ``human`` the
        browser keeps answering screenshots/status but rejects agent
        ``action`` calls until the mode returns to ``shared``/``agent``."""
        _validate_runtime_id(runtime_id)
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/view/control",
                       {"mode": mode})

    # -- events, contexts, storage state --------------------------------------

    def events(self, runtime_id: str, browser_id: str, since: int = 0, wait_ms: int = 0) -> Iterator[Dict[str, Any]]:
        """Yield browser events ``{seq, kind, data}`` until the current
        long-poll page ends.

        ``since`` resumes strictly after that sequence number (sent as the
        ``Last-Event-ID`` header); ``wait_ms`` bounds the page (server
        default 25 s, cap 30 s). An idle page ends after one keep-alive.
        Chain pages by passing the last yielded ``seq`` back as ``since`` —
        a fabric error arrives as a terminal ``kind="error"`` frame."""
        _validate_runtime_id(runtime_id)
        params: Dict[str, Any] = {}
        if since:
            params["since"] = since
        if wait_ms:
            params["wait_ms"] = wait_ms
        headers = {"Accept": "text/event-stream"}
        if since:
            headers["Last-Event-ID"] = str(since)
        response = self._rt._make_agents_request(
            "GET", f"runtime/{runtime_id}/browser/{_q(browser_id)}/events", params=params, stream=True, headers=headers
        )
        try:
            yield from _iter_event_frames(response.iter_lines())
        finally:
            response.close()

    def create_context(
        self,
        runtime_id: str,
        browser_id: str,
        proxy: str = "",
        storage_state: Optional[Dict[str, Any]] = None,
        proxy_username: str = "",
        proxy_password_secret_ref: str = "",
        fingerprint: Optional[BrowserFingerprint] = None,
    ) -> Dict[str, Any]:
        """Open an isolated browser context (separate cookie/storage jars)
        → ``{context_id}``. ``proxy`` is a proxy server URL;
        ``storage_state`` seeds the context's cookies and origins in the
        Playwright-compatible export shape.

        ``proxy_username`` + ``proxy_password_secret_ref`` authenticate an
        upstream proxy via secret reference — the password is resolved
        server-side and never crosses the client. ``fingerprint`` applies a
        per-context device persona."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if proxy:
            body["proxy"] = proxy
        if storage_state is not None:
            body["storage_state"] = storage_state
        if proxy_username:
            body["proxy_username"] = proxy_username
        if proxy_password_secret_ref:
            body["proxy_password_secret_ref"] = proxy_password_secret_ref
        if fingerprint:
            body["fingerprint"] = fingerprint
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/context", body)

    def contexts(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        """Caller-created contexts → ``{contexts: [...]}``; the implicit
        default context does not list."""
        _validate_runtime_id(runtime_id)
        return self._j("GET", f"runtime/{runtime_id}/browser/{_q(browser_id)}/contexts")

    def delete_context(self, runtime_id: str, browser_id: str, context_id: str) -> Dict[str, Any]:
        """Delete an isolated context and its jars. The default context
        rejects guest-side."""
        _validate_runtime_id(runtime_id)
        return self._j("DELETE", f"runtime/{runtime_id}/browser/{_q(browser_id)}/context/{_q(context_id)}")

    def export_storage(self, runtime_id: str, browser_id: str, context_id: str = "") -> Dict[str, Any]:
        """Export a context's cookies and local storage → ``{storage_state}``
        (Playwright-compatible ``cookies``/``origins`` shape). An empty
        ``context_id`` addresses the default context."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"context_id": context_id} if context_id else {}
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/storage/export", body)

    def import_storage(
        self, runtime_id: str, browser_id: str, storage_state: Any, context_id: str = ""
    ) -> Dict[str, Any]:
        """Load cookies/origins into a context. ``storage_state`` may be the
        exported object or a pre-serialized JSON string; ``context_id``
        behaves as in :meth:`export_storage`."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"storage_state": storage_state}
        if context_id:
            body["context_id"] = context_id
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/storage/import", body)

    # -- form + advanced verbs ---------------------------------------------------

    def select(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        option: str,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Pick a ``<select>`` option by value, label text, or index."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "select",
            _act(
                "select",
                target_id,
                target,
                settle,
                {"option": option},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def check(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Check a checkbox/radio — a real click, only when state differs."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "check",
            _act(
                "check",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def uncheck(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Uncheck a checkbox — no-op when already unchecked."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "uncheck",
            _act(
                "uncheck",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def focus(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Move DOM focus onto an element."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "focus",
            _act(
                "focus",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def blur(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Remove DOM focus from an element."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "blur",
            _act(
                "blur",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def scroll_into_view(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Scroll an element into the viewport (nearest block/inline)."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "scroll_into_view",
            _act(
                "scroll_into_view",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def drag_to(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        drop_target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Drag ``target`` onto ``drop_target`` — stepped pointer move so
        intermediate ``dragover`` handlers fire."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "drag_to",
            _act(
                "drag_to",
                target_id,
                target,
                settle,
                {"drop_target": _target(drop_target)},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    def upload(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        paths: List[str],
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Set files on a ``<input type=file>`` element. ``paths`` are guest
        paths — ship customer files first via the files API ``write``."""
        _validate_runtime_id(runtime_id)
        return self._action(
            runtime_id,
            browser_id,
            "upload",
            _act(
                "upload",
                target_id,
                target,
                settle,
                {"paths": list(paths)},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    # -- emulation, network, auth ------------------------------------------------

    def emulate(
        self,
        runtime_id: str,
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
    ) -> Dict[str, Any]:
        """Apply emulation overrides to a target — ``viewport``
        ``{width, height, scale}``, ``geolocation`` ``{latitude, longitude,
        accuracy?}``, ``timezone`` (IANA), ``locale`` (also sets
        accept-language), ``user_agent``, ``mobile``, ``touch``,
        ``color_scheme`` (``light``/``dark``). Only the keys carried are
        overridden; overrides persist across target re-attach. ``clear``
        drops every override on the scope."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if target_id:
            body["target_id"] = target_id
        if context_id:
            body["context_id"] = context_id
        if viewport is not None:
            if viewport.get("width"):
                body["width"] = viewport["width"]
            if viewport.get("height"):
                body["height"] = viewport["height"]
            if viewport.get("scale"):
                body["device_scale_factor"] = viewport["scale"]
        if geolocation is not None:
            if geolocation.get("latitude") is not None:
                body["geolocation_lat"] = geolocation["latitude"]
            if geolocation.get("longitude") is not None:
                body["geolocation_lon"] = geolocation["longitude"]
            if geolocation.get("accuracy") is not None:
                body["geolocation_accuracy"] = geolocation["accuracy"]
        for key, value in (
            ("timezone_id", timezone),
            ("locale", locale),
            ("user_agent", user_agent),
            ("color_scheme", color_scheme),
        ):
            if value:
                body[key] = value
        if mobile is not None:
            body["mobile"] = mobile
        if touch is not None:
            body["touch"] = touch
        if clear:
            body["clear"] = True
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/emulate", body)

    def intercept(
        self, runtime_id: str, browser_id: str, rules: List[Dict[str, Any]], target_id: str = ""
    ) -> Dict[str, Any]:
        """Install request-interception rules — each ``{url_pattern,
        action: "continue"|"block"|"mock", resource_type?, mock_status?,
        mock_headers?, mock_body_b64?}``. Matching runs in the runtime; the
        network tap stays off while no rules exist → ``{rule_ids}``."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/intercept", {"target_id": target_id, "rules": rules}
        )

    def intercept_clear(
        self, runtime_id: str, browser_id: str, rule_ids: Optional[List[str]] = None, target_id: str = ""
    ) -> Dict[str, Any]:
        """Remove interception rules — ``rule_ids`` for specific rules, empty
        clears all."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if rule_ids:
            body["rule_ids"] = rule_ids
        if target_id:
            body["target_id"] = target_id
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/intercept/clear", body)

    def auth(
        self,
        runtime_id: str,
        browser_id: str,
        username: str = "",
        password: str = "",
        secret_ref: str = "",
        clear: bool = False,
        target_id: str = "",
    ) -> Dict[str, Any]:
        """Answer HTTP basic/digest challenges in-page. ``secret_ref``
        resolves the password server-side; ``clear`` disarms the handler."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if username:
            body["username"] = username
        if secret_ref:
            body["secret_ref"] = secret_ref
        elif password:
            body["password"] = password
        if clear:
            body["clear"] = True
        if target_id:
            body["target_id"] = target_id
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/auth", body)

    # -- extensions + CDP ------------------------------------------------------

    def extension_load(self, runtime_id: str, browser_id: str, path: str) -> Dict[str, Any]:
        """Hot-load an unpacked extension from a guest directory (must live
        under ``/workspace``) → ``{extension_id}``."""
        _validate_runtime_id(runtime_id)
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/extensions/load", {"path": path})

    def extension_unload(self, runtime_id: str, browser_id: str, extension_id: str) -> Dict[str, Any]:
        """Unload an extension by the id ``extension_load`` returned."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/extensions/unload", {"extension_id": extension_id}
        )

    def cdp_endpoint(self, runtime_id: str, browser_id: str, port: int = 0, token: str = "") -> Dict[str, Any]:
        """Start a tokened CDP WebSocket bridge → ``{port, path, token}`` —
        the attach point for external drivers. Raw protocol semantics: the
        bridge bypasses targeting/actionability."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if port:
            body["port"] = port
        if token:
            body["token"] = token
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cdp_endpoint", body)

    def cdp_endpoint_stop(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        """Tear down the CDP bridge."""
        _validate_runtime_id(runtime_id)
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cdp_endpoint/stop", {})

    def bidi_endpoint(self, runtime_id: str, browser_id: str, port: int = 0, token: str = "") -> Dict[str, Any]:
        """Start a tokened WebDriver-BiDi WebSocket endpoint → ``{port, path, token}`` —
        the attach point for BiDi-speaking drivers. Same endpoint mechanics as
        ``cdp_endpoint``: token-gated, loopback on the runtime."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if port:
            body["port"] = port
        if token:
            body["token"] = token
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/bidi_endpoint", body)

    def bidi_endpoint_stop(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        """Tear down the BiDi endpoint."""
        _validate_runtime_id(runtime_id)
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/bidi_endpoint/stop", {})

    def wait_control(
        self, runtime_id: str, browser_id: str, mode: str, timeout_ms: int = 0
    ) -> Dict[str, Any]:
        """Block until the browser's control mode becomes ``mode``
        (``shared``|``human``|``agent``) → ``{mode}``. The wait half of the
        human-handoff loop: a captcha handoff or an operator taking control
        pauses agent input; this call is how the driver learns the operator
        finished. ``timeout_ms`` 0 uses the server default (120s, capped 1h);
        a timeout returns the live mode rather than an error."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"mode": mode}
        if timeout_ms:
            body["timeout_ms"] = timeout_ms
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/wait_control", body)

    def captcha_solve(
        self, runtime_id: str, browser_id: str, token: str, target_id: str = ""
    ) -> Dict[str, Any]:
        """Inject a solver-issued challenge token into the detected captcha
        widget → ``{injected, callback_fired, provider}``. Obtain the token
        from your solver service for the sitekey/provider carried on the
        ``captcha`` event; tokens are short-lived secrets and never appear in
        any response. Unknown providers are refused — use the human-handoff
        loop (``wait_control``) instead."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"token": token, "target_id": target_id}
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/captcha_solve", body)

    def action_status(
        self, runtime_id: str, browser_id: str, command_id: str, wait_ms: int = 0
    ) -> Dict[str, Any]:
        """Poll or block for an async command's outcome — the companion to
        actions run with ``wait=False``. ``wait_ms`` 0 is a non-blocking poll;
        otherwise the call long-polls to terminal state or the deadline.
        Returns the same shape the action itself returns, with ``state``
        running|done|error|canceled."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"command_id": command_id}
        if wait_ms:
            body["wait_ms"] = wait_ms
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/action_status", body)

    def action_cancel(
        self, runtime_id: str, browser_id: str, command_id: str, grace_ms: int = 0
    ) -> Dict[str, Any]:
        """Cooperatively cancel a running command — cancellation is observed
        at input-safe checkpoints, partial progress reports honestly, and the
        terminal record reads ``state`` canceled. Canceling a finished command
        replays its terminal outcome; unknown handles error."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"command_id": command_id}
        if grace_ms:
            body["grace_ms"] = grace_ms
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/action_cancel", body)

    def fetch(
        self,
        runtime_id: str,
        browser_id: str,
        url: str,
        target_id: str = "",
        timeout_ms: int = 0,
        max_bytes: int = 0,
        disable_cache: bool = False,
    ) -> Dict[str, Any]:
        """HTTP GET through the browser's own network stack — the browser's
        TLS fingerprint, the context's cookie jar, and the proxy chain apply
        exactly as they do to navigation. Returns ``{success, status,
        headers, body_base64, truncated, error, bytes_total}``."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"method": "GET", "url": url, "target_id": target_id}
        if timeout_ms:
            body["timeout_ms"] = timeout_ms
        if max_bytes:
            body["max_bytes"] = max_bytes
        if disable_cache:
            body["disable_cache"] = True
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/fetch", body)

    def pause_rules(
        self, runtime_id: str, browser_id: str, rules: List[Dict[str, str]]
    ) -> Dict[str, Any]:
        """Set declarative human-handoff triggers — ``kind`` is captcha,
        dialog, url, or selector; ``pattern`` carries the url substring or
        css selector for those kinds. The first match flips control to human
        and disarms (one-shot). Replace semantics; an empty list clears."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"rules": rules}
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/pause_rules", body)

    def fill_form(
        self,
        runtime_id: str,
        browser_id: str,
        fields: List[Dict[str, Any]],
        target_id: str = "",
        settle: bool = True,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Fill many fields in one call — every field resolved,
        actionability-gated, and filled sharing a single settle. Each entry:
        ``{target, text?, secret_value?, allowed_origins?, totp_seed?}`` where
        ``target`` is the usual ref/selector/coords shape. Per-field outcomes
        ride ``field_results`` in the response — one bad field does not block
        the rest; a dialog interruption stops the batch honestly with partial
        progress."""
        _validate_runtime_id(runtime_id)
        built = []
        for f in fields:
            entry: Dict[str, Any] = {}
            if f.get("target") is not None:
                entry["target"] = _target(f["target"])
            for k in ("text", "secret_value", "allowed_origins", "totp_seed"):
                if f.get(k) is not None:
                    entry[k] = f[k]
            built.append(entry)
        body: Dict[str, Any] = {
            "verb": "fill_form",
            "target_id": target_id,
            "fields": built,
            "settle": settle,
            "settle_timeout_ms": settle_timeout_ms,
            "target_timeout_ms": target_timeout_ms,
        }
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        if wait is not None:
            body["wait"] = wait
        return self._action(runtime_id, browser_id, "fill_form", body)

    # -- approvals --------------------------------------------------------------

    def approval_request(self, runtime_id: str, browser_id: str, message: str, timeout_ms: int = 0) -> Dict[str, Any]:
        """Ask an operator for approval — parks until resolved or
        ``timeout_ms`` lapses → ``{approval_id, resolved, approved?}``.
        Resolve from another call, or watch ``approval_request`` events."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"message": message}
        if timeout_ms:
            body["timeout_ms"] = timeout_ms
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/approvals", body)

    def approval_resolve(
        self, runtime_id: str, browser_id: str, approval_id: str, approved: bool, note: str = ""
    ) -> Dict[str, Any]:
        """Resolve a pending approval — the parked ``approval_request`` wakes
        with the answer."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"approved": approved}
        if note:
            body["note"] = note
        return self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/approvals/{_q(approval_id)}/resolve", body
        )

    # -- reads: content + cookies ------------------------------------------------

    def content(self, runtime_id: str, browser_id: str, target_id: str = "", format: str = "") -> Dict[str, Any]:
        """Serialized page content — rendered HTML by default, ``format``
        selects the extraction."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"target_id": target_id}
        if format:
            body["format"] = format
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/content", body)

    def cookies(self, runtime_id: str, browser_id: str, context_id: str = "", url: str = "") -> Dict[str, Any]:
        """List the context's cookies — empty ``context_id`` is the default
        context."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if context_id:
            body["context_id"] = context_id
        if url:
            body["url"] = url
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cookies", body)

    def set_cookie(
        self,
        runtime_id: str,
        browser_id: str,
        name: str,
        value: str,
        url: str = "",
        context_id: str = "",
        attrs: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Set one cookie — ``url`` scopes it, ``attrs`` carries
        domain/path/secure/expiry fields."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"op": "set", "name": name, "value": value}
        if url:
            body["url"] = url
        if context_id:
            body["context_id"] = context_id
        if attrs:
            body["attrs"] = attrs
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cookies", body)

    def delete_cookie(
        self, runtime_id: str, browser_id: str, name: str, url: str = "", context_id: str = ""
    ) -> Dict[str, Any]:
        """Delete one cookie by name (``url`` scopes the match)."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"op": "delete", "name": name}
        if url:
            body["url"] = url
        if context_id:
            body["context_id"] = context_id
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cookies", body)

    def clear_cookies(self, runtime_id: str, browser_id: str, context_id: str = "") -> Dict[str, Any]:
        """Clear every cookie in the context."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"op": "clear"}
        if context_id:
            body["context_id"] = context_id
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cookies", body)

    # -- downloads, recording, profile, replay, fork -----------------------------

    def download_delete(
        self, runtime_id: str, browser_id: str, download_id: str, delete_file: bool = False
    ) -> Dict[str, Any]:
        """Drop a download record; ``delete_file`` also removes the guest
        file."""
        _validate_runtime_id(runtime_id)
        endpoint = f"runtime/{runtime_id}/browser/{_q(browser_id)}" f"/downloads/{_q(download_id)}"
        if delete_file:
            endpoint += "?delete_file=true"
        return self._j("DELETE", endpoint)

    def recording_start(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str,
        fps: int = 0,
        quality: int = 0,
        format: str = "",
    ) -> Dict[str, Any]:
        """Start a per-target video recording (works headless) → recording
        handle. ``format`` is ``mp4`` (default — the single-file archival
        form) or ``hls`` (the keyframe-aligned segment package for streaming
        playback), fixed for the recording's life."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/targets/{_q(target_id)}/recording/start",
            {k: v for k, v in (("fps", fps), ("quality", quality)) if v}
            | ({"format": format} if format else {}),
        )

    def recording_stop(self, runtime_id: str, browser_id: str, target_id: str) -> Dict[str, Any]:
        """Stop a target recording → sealed artifact metadata."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/targets/{_q(target_id)}/recording/stop", {}
        )

    def recording_export(self, runtime_id: str, browser_id: str, recording_id: str, dest_dir: str) -> Dict[str, Any]:
        """Copy a finished recording's artifacts into ``dest_dir`` (guest
        path under ``/workspace``)."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/recordings/export",
            {"recording_id": recording_id, "dest_dir": dest_dir},
        )

    def profile_export(self, runtime_id: str, browser_id: str, dest_path: str = "") -> Dict[str, Any]:
        """Quiesce and tar the browser's profile (cookies, storage, prefs —
        durable auth) → ``dest_path`` under ``/workspace``."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if dest_path:
            body["dest_path"] = dest_path
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/profile/export", body)

    def profile_import(self, runtime_id: str, browser_id: str, archive_path: str) -> Dict[str, Any]:
        """Respawn the browser against a previously exported profile tar."""
        _validate_runtime_id(runtime_id)
        return self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/profile/import", {"archive_path": archive_path}
        )

    def replay(
        self,
        runtime_id: str,
        browser_id: str,
        steps: List[Dict[str, Any]],
        stop_on_fail: bool = False,
        step_timeout_ms: int = 0,
        target_id: str = "",
    ) -> Dict[str, Any]:
        """Replay recorded action steps with per-step effect checks —
        ``steps`` are ``{action, expect_url_contains?/expect_selector?/
        expect_eval?}`` entries; ``stop_on_fail`` halts the cohort on the
        first failed check; ``step_timeout_ms`` caps each step."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"steps": steps, "stop_on_fail": stop_on_fail}
        if step_timeout_ms:
            body["step_timeout_ms"] = step_timeout_ms
        if target_id:
            body["target_id"] = target_id
        return self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/replay",
            body,
        )

    def fork(
        self, runtime_id: str, browser_id: str, count: int = 1, url: str = "", target_id: str = ""
    ) -> Dict[str, Any]:
        """Fork the page into a cohort of identical targets (1–8) for
        best-of-N runs → ``{target_ids: [...]}``."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"count": count}
        if url:
            body["url"] = url
        if target_id:
            body["target_id"] = target_id
        return self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/fork", body)


class AsyncRuntimeBrowserResource:
    """Async browser operations under ``client.runtime.browser``."""

    __slots__ = ("_rt", "_default", "_default_lock")

    def __init__(self, runtimes: "AsyncRuntimes"):
        self._rt = runtimes
        self._default: Dict[str, str] = {}
        self._default_lock: Optional[asyncio.Lock] = None

    async def _ensure(self, runtime_id: str) -> str:
        """The default browser for a runtime — opened on first use. The lock
        keeps concurrent first-use from double-opening: one caller opens, the
        rest reuse. Lazy-created because asyncio.Lock binds to the running
        loop."""
        bid = self._default.get(runtime_id)
        if bid:
            return bid
        if self._default_lock is None:
            self._default_lock = asyncio.Lock()
        async with self._default_lock:
            bid = self._default.get(runtime_id)
            if not bid:
                bid = (await self.open(runtime_id))["browser_id"]
                self._default[runtime_id] = bid
        return bid

    async def goto(
        self, runtime_id: str, url: str, target_id: str = "", wait_until: str = "load", timeout_ms: int = 30_000
    ) -> Dict[str, Any]:
        """Auto-opens a browser if needed and navigates it — the simple path.
        If the remembered browser died, reopen and retry once."""
        _validate_runtime_id(runtime_id)
        from gravixlayer.types.exceptions import GravixLayerError

        bid = await self._ensure(runtime_id)
        try:
            return await self.navigate(
                runtime_id, bid, url, target_id=target_id, wait_until=wait_until, timeout_ms=timeout_ms
            )
        except GravixLayerError as e:
            if e.status != 404 or self._default.get(runtime_id) != bid:
                raise
            self._default.pop(runtime_id, None)
            return await self.navigate(
                runtime_id,
                await self._ensure(runtime_id),
                url,
                target_id=target_id,
                wait_until=wait_until,
                timeout_ms=timeout_ms,
            )

    async def _j(self, method: str, endpoint: str, data: Optional[Dict[str, Any]] = None):
        r = await self._rt._make_agents_request(method, endpoint, data)
        return r.json()

    async def _action(self, runtime_id: str, browser_id: str, verb: str, body: Dict[str, Any]) -> Dict[str, Any]:
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/actions/{verb}", body)

    async def open(
        self,
        runtime_id: str,
        engine: str = "chromium",
        headless: bool = False,
        profile_dir: str = "",
        args: Optional[List[str]] = None,
        url: str = "",
        captcha_policy: str = "",
        fingerprint: Optional[BrowserFingerprint] = None,
        block_resources: Optional[List[str]] = None,
        sign_agent_url: str = "",
        sign_key_seed: str = "",
        persona: str = "",
        captcha_solver: Optional[CaptchaSolver] = None,
        stealth: bool = False,
        allowed_domains: str = "",
        ignore_cert_errors: bool = False,
        metadata: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST", f"runtime/{runtime_id}/browser/open", _open_body(
                engine, headless, profile_dir, args, url, captcha_policy, fingerprint,
                block_resources, sign_agent_url, sign_key_seed, persona, captcha_solver,
                stealth, allowed_domains, ignore_cert_errors, metadata,
            )
        )

    async def close(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        if self._default.get(runtime_id) == browser_id:
            self._default.pop(runtime_id, None)
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/close")

    async def list(self, runtime_id: str) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._j("GET", f"runtime/{runtime_id}/browser")

    async def status(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._j("GET", f"runtime/{runtime_id}/browser/{_q(browser_id)}/status")

    async def navigate(
        self,
        runtime_id: str,
        browser_id: str,
        url: str,
        target_id: str = "",
        wait_until: str = "load",
        timeout_ms: int = 30_000,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/navigate",
            {"target_id": target_id, "url": url, "wait_until": wait_until, "timeout_ms": timeout_ms},
        )

    async def _command(self, runtime_id: str, browser_id: str, verb: str, target_id: str) -> Dict[str, Any]:
        return await self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/{verb}", {"target_id": target_id, "verb": verb}
        )

    async def command(self, runtime_id: str, browser_id: str, verb: str, target_id: str = "") -> Dict[str, Any]:
        """Generic target verb — ``back``/``forward``/``reload``/``activate``.
        The named methods cover the same set; this is the escape hatch."""
        _validate_runtime_id(runtime_id)
        if verb not in _COMMAND_VERBS:
            raise ValueError(f"verb must be one of {sorted(_COMMAND_VERBS)}")
        return await self._command(runtime_id, browser_id, verb, target_id)

    async def activate(self, runtime_id: str, browser_id: str, target_id: str) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._command(runtime_id, browser_id, "activate", target_id)

    async def back(self, runtime_id: str, browser_id: str, target_id: str = "") -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._command(runtime_id, browser_id, "back", target_id)

    async def forward(self, runtime_id: str, browser_id: str, target_id: str = "") -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._command(runtime_id, browser_id, "forward", target_id)

    async def reload(self, runtime_id: str, browser_id: str, target_id: str = "") -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._command(runtime_id, browser_id, "reload", target_id)

    async def screenshot(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str = "",
        format: str = "png",
        full_page: bool = False,
        element: Any = None,
        quality: int = 0,
        wait_stable_ms: int = 0,
        timeout_ms: int = 0,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/screenshot",
            _shot_body(target_id, format, full_page, element, quality, wait_stable_ms, timeout_ms),
        )

    async def snapshot(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str = "",
        viewport_only: bool = True,
        diff: str = "",
        filter_role: str = "",
        filter_name: str = "",
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/snapshot",
            {
                "target_id": target_id,
                "viewport_only": viewport_only,
                "diff": diff,
                "filter_role": filter_role,
                "filter_name": filter_name,
            },
        )

    async def evaluate(
        self,
        runtime_id: str,
        browser_id: str,
        expression: str,
        target_id: str = "",
        await_promise: bool = True,
        timeout_ms: int = 30_000,
        world: str = "isolated",
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/evaluate",
            {
                "target_id": target_id,
                "expression": expression,
                "await_promise": await_promise,
                "timeout_ms": timeout_ms,
                "world": world,
            },
        )

    async def click(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        button: str = "left",
        click_count: int = 1,
        settle: bool = True,
        settle_timeout_ms: int = 0,
        force: bool = False,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "click",
            _act(
                "click",
                target_id,
                target,
                settle,
                {"button": button, "click_count": click_count},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def dblclick(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        button: str = "left",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "dblclick",
            _act(
                "dblclick",
                target_id,
                target,
                settle,
                {"button": button},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def hover(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "hover",
            _act(
                "hover",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def fill(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        text: str = "",
        target_id: str = "",
        secret_ref: str = "",
        totp_seed: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        extra: Dict[str, Any] = {"secret_ref": secret_ref} if secret_ref else {"text": text}
        if totp_seed:
            extra["totp_seed"] = totp_seed
        return await self._action(
            runtime_id,
            browser_id,
            "fill",
            _act(
                "fill",
                target_id,
                target,
                settle,
                extra,
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def type(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        text: str,
        target_id: str = "",
        delay_ms: int = 0,
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "type",
            _act(
                "type",
                target_id,
                target,
                settle,
                {"text": text, "delay_ms": delay_ms},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def press(
        self,
        runtime_id: str,
        browser_id: str,
        key: str,
        target: Any = None,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "press",
            _act(
                "press",
                target_id,
                target,
                settle,
                {"key": key},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def hotkey(
        self,
        runtime_id: str,
        browser_id: str,
        keys: List[str],
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "hotkey",
            _act(
                "hotkey",
                target_id,
                None,
                settle,
                {"keys": keys},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def scroll(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any = None,
        target_id: str = "",
        dx: int = 0,
        dy: int = 0,
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "scroll",
            _act(
                "scroll",
                target_id,
                target,
                settle,
                {"dx": dx, "dy": dy},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def dialog(
        self,
        runtime_id: str,
        browser_id: str,
        accept: bool = True,
        prompt_text: str = "",
        auto_dismiss: bool = False,
        target_id: str = "",
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/dialog",
            {"target_id": target_id, "accept": accept, "prompt_text": prompt_text, "auto_dismiss": auto_dismiss},
        )

    async def targets(
        self, runtime_id: str, browser_id: str, url: str = "", activate: bool = True, context_id: str = ""
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"url": url, "activate": activate}
        if context_id:
            body["context_id"] = context_id
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/targets", body)

    async def downloads(
        self,
        runtime_id: str,
        browser_id: str,
        wait_name: str = "",
        timeout_ms: int = 0,
        filter: str = "",
        state: str = "",
        limit: int = 0,
        offset: int = 0,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if wait_name:
            body["wait_name"] = wait_name
            body["timeout_ms"] = timeout_ms or 30_000
        if filter:
            body["filter"] = filter
        if state:
            body["state"] = state
        if limit:
            body["limit"] = limit
        if offset:
            body["offset"] = offset
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/downloads", body)

    async def download(
        self, runtime_id: str, browser_id: str, download_id: str, meta_only: bool = False, want_checksum: bool = False
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        ep = f"runtime/{runtime_id}/browser/{_q(browser_id)}/downloads/{_q(download_id)}"
        qs = []
        if meta_only:
            qs.append("meta_only=true")
        if want_checksum:
            qs.append("want_checksum=true")
        if qs:
            ep += "?" + "&".join(qs)
        return await self._j("GET", ep)

    async def pdf(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str,
        landscape: bool = False,
        print_background: bool = True,
        page_ranges: str = "",
        paper_width_in: float = 0.0,
        paper_height_in: float = 0.0,
        margins_in: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {
            "landscape": landscape,
            "print_background": print_background,
            "page_ranges": page_ranges,
            "paper_width_in": paper_width_in,
            "paper_height_in": paper_height_in,
        }
        if margins_in:
            for k in ("top", "bottom", "left", "right"):
                if k in margins_in:
                    body[f"margin_{k}_in"] = margins_in[k]
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/targets/{_q(target_id)}/pdf", body)

    async def view(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str = "",
        fps: int = 0,
        quality: int = 0,
        role: str = "",
        rotate_token: bool = False,
    ) -> Dict[str, Any]:
        """Live view — returns the watch record. ``browser_url`` carries a
        fresh auth token and is what a human opens; every call mints one, so
        repeat calls always return a working link (each mint invalidates the
        previous token — already-open viewers keep their live sockets).
        ``rotate_token`` is accepted but no longer needed. ``role="watch"``
        mints a view-only link: ``view_token``/``watch_url`` carry a ``vt=``
        capability that sees frames but can never inject input. Headed
        browsers stream through the display's token-gated view where ``vt=``
        is required."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"target_id": target_id, "fps": fps, "quality": quality}
        if role:
            body["role"] = role
        if rotate_token:
            body["rotate_token"] = True
        from gravixlayer.resources.runtime_display import _with_watch_url

        return _with_watch_url(await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/view", body))

    async def set_control_mode(self, runtime_id: str, browser_id: str, mode: str) -> Dict[str, Any]:
        """Async variant of the sync ``set_control_mode`` — live-view
        takeover mode ``shared`` | ``human`` | ``agent`` → ``{mode}``."""
        _validate_runtime_id(runtime_id)
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/view/control",
                             {"mode": mode})

    # -- events, contexts, storage state --------------------------------------

    async def events(
        self, runtime_id: str, browser_id: str, since: int = 0, wait_ms: int = 0
    ) -> AsyncIterator[Dict[str, Any]]:
        """Async variant of the sync ``events`` — yields ``{seq, kind,
        data}`` until the long-poll page ends; chain by passing the last
        ``seq`` back as ``since``."""
        _validate_runtime_id(runtime_id)
        params: Dict[str, Any] = {}
        if since:
            params["since"] = since
        if wait_ms:
            params["wait_ms"] = wait_ms
        headers = {"Accept": "text/event-stream"}
        if since:
            headers["Last-Event-ID"] = str(since)
        response = await self._rt._make_agents_request(
            "GET", f"runtime/{runtime_id}/browser/{_q(browser_id)}/events", params=params, stream=True, headers=headers
        )
        try:
            async for frame in _aiter_event_frames(response.aiter_lines()):
                yield frame
        finally:
            await response.aclose()

    async def create_context(
        self,
        runtime_id: str,
        browser_id: str,
        proxy: str = "",
        storage_state: Optional[Dict[str, Any]] = None,
        proxy_username: str = "",
        proxy_password_secret_ref: str = "",
        fingerprint: Optional[BrowserFingerprint] = None,
    ) -> Dict[str, Any]:
        """Open an isolated browser context (separate cookie/storage jars)
        → ``{context_id}``. ``proxy`` is a proxy server URL. Upstream proxy
        credentials come from ``proxy_username`` + ``proxy_password_secret_ref``
        (resolved server-side); ``fingerprint`` sets a per-context persona."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if proxy:
            body["proxy"] = proxy
        if storage_state is not None:
            body["storage_state"] = storage_state
        if proxy_username:
            body["proxy_username"] = proxy_username
        if proxy_password_secret_ref:
            body["proxy_password_secret_ref"] = proxy_password_secret_ref
        if fingerprint:
            body["fingerprint"] = fingerprint
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/context", body)

    async def contexts(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        """Caller-created contexts → ``{contexts: [...]}``."""
        _validate_runtime_id(runtime_id)
        return await self._j("GET", f"runtime/{runtime_id}/browser/{_q(browser_id)}/contexts")

    async def delete_context(self, runtime_id: str, browser_id: str, context_id: str) -> Dict[str, Any]:
        """Delete an isolated context and its jars."""
        _validate_runtime_id(runtime_id)
        return await self._j("DELETE", f"runtime/{runtime_id}/browser/{_q(browser_id)}/context/{_q(context_id)}")

    async def export_storage(self, runtime_id: str, browser_id: str, context_id: str = "") -> Dict[str, Any]:
        """Export a context's cookies and local storage → ``{storage_state}``."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"context_id": context_id} if context_id else {}
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/storage/export", body)

    async def import_storage(
        self, runtime_id: str, browser_id: str, storage_state: Any, context_id: str = ""
    ) -> Dict[str, Any]:
        """Load cookies/origins into a context — object or JSON string."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"storage_state": storage_state}
        if context_id:
            body["context_id"] = context_id
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/storage/import", body)

    # -- form + advanced verbs ---------------------------------------------------

    async def select(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        option: str,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Pick a ``<select>`` option by value, label text, or index."""
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "select",
            _act(
                "select",
                target_id,
                target,
                settle,
                {"option": option},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def check(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Check a checkbox/radio — a real click, only when state differs."""
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "check",
            _act(
                "check",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def uncheck(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Uncheck a checkbox — no-op when already unchecked."""
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "uncheck",
            _act(
                "uncheck",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def focus(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Move DOM focus onto an element."""
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "focus",
            _act(
                "focus",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def blur(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Remove DOM focus from an element."""
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "blur",
            _act(
                "blur",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def scroll_into_view(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Scroll an element into the viewport (nearest block/inline)."""
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "scroll_into_view",
            _act(
                "scroll_into_view",
                target_id,
                target,
                settle,
                {},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def drag_to(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        drop_target: Any,
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Drag ``target`` onto ``drop_target`` — stepped pointer move so
        intermediate ``dragover`` handlers fire."""
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "drag_to",
            _act(
                "drag_to",
                target_id,
                target,
                settle,
                {"drop_target": _target(drop_target)},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    async def upload(
        self,
        runtime_id: str,
        browser_id: str,
        target: Any,
        paths: List[str],
        target_id: str = "",
        settle: bool = True,
        force: bool = False,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Set files on a ``<input type=file>`` element — ``paths`` are guest
        paths (ship files first via the files API ``write``)."""
        _validate_runtime_id(runtime_id)
        return await self._action(
            runtime_id,
            browser_id,
            "upload",
            _act(
                "upload",
                target_id,
                target,
                settle,
                {"paths": list(paths)},
                force=force,
                settle_timeout_ms=settle_timeout_ms,
                target_timeout_ms=target_timeout_ms,
                idempotency_key=idempotency_key,
                wait=wait,
            ),
        )

    # -- emulation, network, auth ------------------------------------------------

    async def emulate(
        self,
        runtime_id: str,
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
    ) -> Dict[str, Any]:
        """Async mirror of :meth:`RuntimeBrowser.emulate`."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if target_id:
            body["target_id"] = target_id
        if context_id:
            body["context_id"] = context_id
        if viewport is not None:
            if viewport.get("width"):
                body["width"] = viewport["width"]
            if viewport.get("height"):
                body["height"] = viewport["height"]
            if viewport.get("scale"):
                body["device_scale_factor"] = viewport["scale"]
        if geolocation is not None:
            if geolocation.get("latitude") is not None:
                body["geolocation_lat"] = geolocation["latitude"]
            if geolocation.get("longitude") is not None:
                body["geolocation_lon"] = geolocation["longitude"]
            if geolocation.get("accuracy") is not None:
                body["geolocation_accuracy"] = geolocation["accuracy"]
        for key, value in (
            ("timezone_id", timezone),
            ("locale", locale),
            ("user_agent", user_agent),
            ("color_scheme", color_scheme),
        ):
            if value:
                body[key] = value
        if mobile is not None:
            body["mobile"] = mobile
        if touch is not None:
            body["touch"] = touch
        if clear:
            body["clear"] = True
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/emulate", body)

    async def intercept(
        self, runtime_id: str, browser_id: str, rules: List[Dict[str, Any]], target_id: str = ""
    ) -> Dict[str, Any]:
        """Install request-interception rules — ``{url_pattern, action:
        "continue"|"block"|"mock", ...}`` with caller-set ``id`` → ``{ok: true}``."""
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/intercept", {"target_id": target_id, "rules": rules}
        )

    async def intercept_clear(
        self, runtime_id: str, browser_id: str, rule_ids: Optional[List[str]] = None, target_id: str = ""
    ) -> Dict[str, Any]:
        """Remove interception rules — empty clears all."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if rule_ids:
            body["rule_ids"] = rule_ids
        if target_id:
            body["target_id"] = target_id
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/intercept/clear", body)

    async def auth(
        self,
        runtime_id: str,
        browser_id: str,
        username: str = "",
        password: str = "",
        secret_ref: str = "",
        clear: bool = False,
        target_id: str = "",
    ) -> Dict[str, Any]:
        """Answer HTTP basic/digest challenges — ``secret_ref`` resolves the
        password server-side; ``clear`` disarms."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if username:
            body["username"] = username
        if secret_ref:
            body["secret_ref"] = secret_ref
        elif password:
            body["password"] = password
        if clear:
            body["clear"] = True
        if target_id:
            body["target_id"] = target_id
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/auth", body)

    # -- extensions + CDP ------------------------------------------------------

    async def extension_load(self, runtime_id: str, browser_id: str, path: str) -> Dict[str, Any]:
        """Hot-load an unpacked extension from a guest directory →
        ``{extension_id}``."""
        _validate_runtime_id(runtime_id)
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/extensions/load", {"path": path})

    async def extension_unload(self, runtime_id: str, browser_id: str, extension_id: str) -> Dict[str, Any]:
        """Unload an extension by id."""
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/extensions/unload", {"extension_id": extension_id}
        )

    async def cdp_endpoint(self, runtime_id: str, browser_id: str, port: int = 0, token: str = "") -> Dict[str, Any]:
        """Start a tokened CDP WebSocket bridge → ``{port, path, token}`` —
        raw-protocol attach for external drivers."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if port:
            body["port"] = port
        if token:
            body["token"] = token
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cdp_endpoint", body)

    async def cdp_endpoint_stop(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        """Tear down the CDP bridge."""
        _validate_runtime_id(runtime_id)
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cdp_endpoint/stop", {})

    async def bidi_endpoint(self, runtime_id: str, browser_id: str, port: int = 0, token: str = "") -> Dict[str, Any]:
        """Start a tokened WebDriver-BiDi WebSocket endpoint → ``{port, path, token}`` —
        the attach point for BiDi-speaking drivers. Same endpoint mechanics as
        ``cdp_endpoint``: token-gated, loopback on the runtime."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if port:
            body["port"] = port
        if token:
            body["token"] = token
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/bidi_endpoint", body)

    async def bidi_endpoint_stop(self, runtime_id: str, browser_id: str) -> Dict[str, Any]:
        """Tear down the BiDi endpoint."""
        _validate_runtime_id(runtime_id)
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/bidi_endpoint/stop", {})

    async def wait_control(
        self, runtime_id: str, browser_id: str, mode: str, timeout_ms: int = 0
    ) -> Dict[str, Any]:
        """Block until the browser's control mode becomes ``mode``
        (``shared``|``human``|``agent``) → ``{mode}``. The wait half of the
        human-handoff loop: a captcha handoff or an operator taking control
        pauses agent input; this call is how the driver learns the operator
        finished. ``timeout_ms`` 0 uses the server default (120s, capped 1h);
        a timeout returns the live mode rather than an error."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"mode": mode}
        if timeout_ms:
            body["timeout_ms"] = timeout_ms
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/wait_control", body)

    async def captcha_solve(
        self, runtime_id: str, browser_id: str, token: str, target_id: str = ""
    ) -> Dict[str, Any]:
        """Inject a solver-issued challenge token into the detected captcha
        widget → ``{injected, callback_fired, provider}``. Obtain the token
        from your solver service for the sitekey/provider carried on the
        ``captcha`` event; tokens are short-lived secrets and never appear in
        any response. Unknown providers are refused — use the human-handoff
        loop (``wait_control``) instead."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"token": token, "target_id": target_id}
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/captcha_solve", body)

    async def action_status(
        self, runtime_id: str, browser_id: str, command_id: str, wait_ms: int = 0
    ) -> Dict[str, Any]:
        """Poll or block for an async command's outcome — the companion to
        actions run with ``wait=False``. ``wait_ms`` 0 is a non-blocking poll;
        otherwise the call long-polls to terminal state or the deadline.
        Returns the same shape the action itself returns, with ``state``
        running|done|error|canceled."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"command_id": command_id}
        if wait_ms:
            body["wait_ms"] = wait_ms
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/action_status", body)

    async def action_cancel(
        self, runtime_id: str, browser_id: str, command_id: str, grace_ms: int = 0
    ) -> Dict[str, Any]:
        """Cooperatively cancel a running command — the terminal record
        reads ``state`` canceled; terminal-cancel replays its outcome."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"command_id": command_id}
        if grace_ms:
            body["grace_ms"] = grace_ms
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/action_cancel", body)

    async def fetch(
        self,
        runtime_id: str,
        browser_id: str,
        url: str,
        target_id: str = "",
        timeout_ms: int = 0,
        max_bytes: int = 0,
        disable_cache: bool = False,
    ) -> Dict[str, Any]:
        """HTTP GET through the browser's own network stack — TLS
        fingerprint, cookie jar, and proxy chain exactly as navigation."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"method": "GET", "url": url, "target_id": target_id}
        if timeout_ms:
            body["timeout_ms"] = timeout_ms
        if max_bytes:
            body["max_bytes"] = max_bytes
        if disable_cache:
            body["disable_cache"] = True
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/fetch", body)

    async def pause_rules(
        self, runtime_id: str, browser_id: str, rules: List[Dict[str, str]]
    ) -> Dict[str, Any]:
        """Set declarative human-handoff triggers; the first match flips
        control to human and disarms. Replace semantics; empty clears."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"rules": rules}
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/pause_rules", body)

    async def fill_form(
        self,
        runtime_id: str,
        browser_id: str,
        fields: List[Dict[str, Any]],
        target_id: str = "",
        settle: bool = True,
        settle_timeout_ms: int = 0,
        target_timeout_ms: int = 0,
        idempotency_key: str = "",
        wait: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Fill many fields in one call — every field resolved,
        actionability-gated, and filled sharing a single settle. Each entry:
        ``{target, text?, secret_value?, allowed_origins?, totp_seed?}`` where
        ``target`` is the usual ref/selector/coords shape. Per-field outcomes
        ride ``field_results`` in the response — one bad field does not block
        the rest; a dialog interruption stops the batch honestly with partial
        progress."""
        _validate_runtime_id(runtime_id)
        built = []
        for f in fields:
            entry: Dict[str, Any] = {}
            if f.get("target") is not None:
                entry["target"] = _target(f["target"])
            for k in ("text", "secret_value", "allowed_origins", "totp_seed"):
                if f.get(k) is not None:
                    entry[k] = f[k]
            built.append(entry)
        body: Dict[str, Any] = {
            "verb": "fill_form",
            "target_id": target_id,
            "fields": built,
            "settle": settle,
            "settle_timeout_ms": settle_timeout_ms,
            "target_timeout_ms": target_timeout_ms,
        }
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        if wait is not None:
            body["wait"] = wait
        return await self._action(runtime_id, browser_id, "fill_form", body)

    # -- approvals --------------------------------------------------------------

    async def approval_request(
        self, runtime_id: str, browser_id: str, message: str, timeout_ms: int = 0
    ) -> Dict[str, Any]:
        """Ask an operator for approval — parks until resolved or the
        timeout lapses → ``{approval_id, resolved, approved?}``."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"message": message}
        if timeout_ms:
            body["timeout_ms"] = timeout_ms
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/approvals", body)

    async def approval_resolve(
        self, runtime_id: str, browser_id: str, approval_id: str, approved: bool, note: str = ""
    ) -> Dict[str, Any]:
        """Resolve a pending approval."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"approved": approved}
        if note:
            body["note"] = note
        return await self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/approvals/{_q(approval_id)}/resolve", body
        )

    # -- reads: content + cookies ------------------------------------------------

    async def content(self, runtime_id: str, browser_id: str, target_id: str = "", format: str = "") -> Dict[str, Any]:
        """Serialized page content — rendered HTML by default."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"target_id": target_id}
        if format:
            body["format"] = format
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/content", body)

    async def cookies(self, runtime_id: str, browser_id: str, context_id: str = "", url: str = "") -> Dict[str, Any]:
        """List the context's cookies."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if context_id:
            body["context_id"] = context_id
        if url:
            body["url"] = url
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cookies", body)

    async def set_cookie(
        self,
        runtime_id: str,
        browser_id: str,
        name: str,
        value: str,
        url: str = "",
        context_id: str = "",
        attrs: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Set one cookie — ``url`` scopes it, ``attrs`` carries
        domain/path/secure/expiry fields."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"op": "set", "name": name, "value": value}
        if url:
            body["url"] = url
        if context_id:
            body["context_id"] = context_id
        if attrs:
            body["attrs"] = attrs
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cookies", body)

    async def delete_cookie(
        self, runtime_id: str, browser_id: str, name: str, url: str = "", context_id: str = ""
    ) -> Dict[str, Any]:
        """Delete one cookie by name."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"op": "delete", "name": name}
        if url:
            body["url"] = url
        if context_id:
            body["context_id"] = context_id
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cookies", body)

    async def clear_cookies(self, runtime_id: str, browser_id: str, context_id: str = "") -> Dict[str, Any]:
        """Clear every cookie in the context."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"op": "clear"}
        if context_id:
            body["context_id"] = context_id
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/cookies", body)

    # -- downloads, recording, profile, replay, fork -----------------------------

    async def download_delete(
        self, runtime_id: str, browser_id: str, download_id: str, delete_file: bool = False
    ) -> Dict[str, Any]:
        """Drop a download record; ``delete_file`` removes the guest file."""
        _validate_runtime_id(runtime_id)
        endpoint = f"runtime/{runtime_id}/browser/{_q(browser_id)}" f"/downloads/{_q(download_id)}"
        if delete_file:
            endpoint += "?delete_file=true"
        return await self._j("DELETE", endpoint)

    async def recording_start(
        self,
        runtime_id: str,
        browser_id: str,
        target_id: str,
        fps: int = 0,
        quality: int = 0,
        format: str = "",
    ) -> Dict[str, Any]:
        """Async variant of the sync ``recording_start`` — ``format`` selects
        ``mp4`` (default) or ``hls``, fixed for the recording's life."""
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/targets/{_q(target_id)}/recording/start",
            {k: v for k, v in (("fps", fps), ("quality", quality)) if v}
            | ({"format": format} if format else {}),
        )

    async def recording_stop(self, runtime_id: str, browser_id: str, target_id: str) -> Dict[str, Any]:
        """Stop a target recording → sealed artifact metadata."""
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/targets/{_q(target_id)}/recording/stop", {}
        )

    async def recording_export(
        self, runtime_id: str, browser_id: str, recording_id: str, dest_dir: str
    ) -> Dict[str, Any]:
        """Copy a finished recording's artifacts into ``dest_dir``."""
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/recordings/export",
            {"recording_id": recording_id, "dest_dir": dest_dir},
        )

    async def profile_export(self, runtime_id: str, browser_id: str, dest_path: str = "") -> Dict[str, Any]:
        """Quiesce and tar the browser's profile → ``dest_path``."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {}
        if dest_path:
            body["dest_path"] = dest_path
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/profile/export", body)

    async def profile_import(self, runtime_id: str, browser_id: str, archive_path: str) -> Dict[str, Any]:
        """Respawn the browser against a previously exported profile tar."""
        _validate_runtime_id(runtime_id)
        return await self._j(
            "POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/profile/import", {"archive_path": archive_path}
        )

    async def replay(
        self,
        runtime_id: str,
        browser_id: str,
        steps: List[Dict[str, Any]],
        stop_on_fail: bool = False,
        step_timeout_ms: int = 0,
        target_id: str = "",
    ) -> Dict[str, Any]:
        """Replay recorded action steps with per-step effect checks."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"steps": steps, "stop_on_fail": stop_on_fail}
        if step_timeout_ms:
            body["step_timeout_ms"] = step_timeout_ms
        if target_id:
            body["target_id"] = target_id
        return await self._j(
            "POST",
            f"runtime/{runtime_id}/browser/{_q(browser_id)}/replay",
            body,
        )

    async def fork(
        self, runtime_id: str, browser_id: str, count: int = 1, url: str = "", target_id: str = ""
    ) -> Dict[str, Any]:
        """Fork the page into a cohort of identical targets (1–8)."""
        _validate_runtime_id(runtime_id)
        body: Dict[str, Any] = {"count": count}
        if url:
            body["url"] = url
        if target_id:
            body["target_id"] = target_id
        return await self._j("POST", f"runtime/{runtime_id}/browser/{_q(browser_id)}/fork", body)
