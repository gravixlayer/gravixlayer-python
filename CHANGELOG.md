# Changelog

## [Unreleased]

- Wrong-region errors expose their correction contract: `region` and `api_base`/`apiBase` are readable on the SDK error type whenever the server names them, so a misconfigured client sees exactly which endpoint to use. No automatic repin or retry — the error tells the truth once and the user fixes the configuration once.
- Region-aware endpoint selection (sync + async): passing `region` to the client now derives the endpoint — `https://api.<region>.gravixlayer.ai` — so transport and placement always agree, and creates in that client carry the region. An explicit `base_url` still wins for custom deployments. Region names are validated on the derivation path, where the name interpolates into the endpoint authority.
- Regionless clients no longer hardcode a placement default: `GravixLayer()` keeps the well-known endpoint and create bodies omit `region` entirely, so the server resolves the platform default — the default lives in one place and can never drift client-side. `client.region` is now empty when no region was chosen (previously `"us-central-1"`); passing `region` explicitly is unchanged. The high-level `Runtime.create` convenience path follows the same contract: its `region` parameter now defaults to `None` (previously `"us-central-1"`), so a regionless `Runtime.create()` neither derives an endpoint nor pins a placement — behavior only changes for callers who relied on the implicit pin, and the explicit-region path is byte-identical.
- Cloud now follows the identical contract as region, everywhere: `GravixLayer()` no longer defaults `cloud` to `"gravix"` — `client.cloud` is empty when no cloud was chosen, and runtime/template create bodies omit `cloud` entirely, so the server resolves the platform default placement (empty cloud means the platform's own cloud today) in exactly one place. This eliminates the latent conflict class where a client-injected cloud could override residency pinning or conflict with a future non-default platform placement. Passing `cloud` explicitly — argument, `GRAVIXLAYER_CLOUD`, or client option — is carried into bodies exactly as before. The high-level `Runtime.create` convenience path follows: its `cloud` parameter now defaults to `None`. The async client (`AsyncGravixLayer`) — a parallel implementation — receives the same correction; previously it hardcoded the default independently. Behavior only changes for callers who relied on the implicit cloud pin, and explicit-cloud callers are byte-identical.


- `display` streaming artifact downloads (sync + async): `download_recording_video` / `download_recording_trajectory` / `download_archive_video` / `download_archive_trajectory` write to a local file in constant memory — artifacts run to multiple gigabytes at the encoder's bitrate ceiling over the duration cap, so prefer these over the bytes-returning variants for anything but small clips. A failed download removes the partial file.
- `display.type` (sync + async) accepts `secret_ref` — a runtime-attached secret typed without entering the caller's context; passing both text and secret_ref raises.
- Recording archives: `recording_archive` copies a recording's artifacts into durable platform storage; `recording_archives` lists the account inventory; `archive_video` / `archive_trajectory` download artifacts after the runtime is destroyed — sync and async.
- `display.act` (sync + async) accepts `a11y` — tree options fusing the semantic accessibility digest into the same round trip as the screenshot (`{settled, rev, screenshot, a11y}`); type actions document `secret_ref` resolution.
- `gravixlayer.computer_use` — computer-use drivers adapting model-native tool schemas onto the display surface: `AnthropicComputerDriver` / `AsyncAnthropicComputerDriver` (computer tool contract) and `OpenAIComputerDriver` / `AsyncOpenAIComputerDriver` (computer-use-preview contract). Inputs carry `coordinate_space: "screenshot"` so the platform inverse-maps model coordinates; each step is one `act` round trip — inputs, settle, and the observation together.

- `runtime.service(...)` / `web_url(...)`: `expires_in_seconds` now defaults to `None` — the service never expires unless a positive lifetime is passed. Explicit values are exact seconds, uncapped; pass `0` or omit for no expiry. `RuntimeWebService.expires_at` is `None` when the service never expires.

### Added
- `recording_start` accepts `format` — `mp4` (default) or `hls` — sync, async, and on the bound handle; absent preserves the exact prior wire shape.
- The bound browser handle (`runtime.browser.*`) reaches the full wave surface: `fill_form`, `fetch`, `pause_rules`, `captcha_solve`, `wait_control`, `action_status`, `action_cancel`, `bidi_endpoint`, and `bidi_endpoint_stop` — thin delegations to the resource client with identical signatures minus `runtime_id`. `open()` on the bound handle now forwards every open-time option (`stealth`, `allowed_domains`, `ignore_cert_errors`, `metadata`, `persona`, `fingerprint`, `block_resources`, `sign_agent_url`, `sign_key_seed`, `captcha_policy`, `captcha_solver`). The ergonomic pattern is no longer a second-class citizen.
- Browser `open()` completeness (sync + async): `stealth` (automation-surface hygiene init script on every document), `allowed_domains` (comma-separated main-frame navigation allowlist), `ignore_cert_errors` (test environments only), and `metadata` (operator key-value labels) — all presence-tracked so default calls are wire-identical to before.
- `downloads()` accepts the server's listing controls (sync + async): `filter` (substring match on filename/url), `state` (`in_progress`|`completed`|`canceled`), and `limit`/`offset` pagination.

### Fixed
- Concurrent first-use of `goto()`/auto-open no longer double-opens the default browser: the memoized open is now single-flight under a lock on both the sync (`threading.Lock`) and async (`asyncio.Lock`) resources. Previously, two threads/tasks entering `_ensure` together each opened a browser and one leaked.
- The SSE parser now implements the specification's multi-line `data:` concatenation and blank-line frame dispatch. The server emits one data line per frame — behavior on today's wire is unchanged — but a future multi-line frame can no longer parse corrupt.
- Wave-2 browser surfaces now carry wire-shape test coverage: open hardening fields, downloads filters, checksum threading, captcha-solver configuration, fingerprint pass-through, action cancel/fetch/pause rules, and async-mirror parity for the new parameters.

- Browser surface completeness: `BrowserFingerprint`, `TargetSpec`, and `CaptchaSolver` TypedDicts are exported from the package root, and both `open()` signatures are typed against them — the full hardware-coherence block (`screen_width`/`screen_height`/`device_pixel_ratio`/`hardware_concurrency`/`device_memory_gb`/`webgl_vendor`/`webgl_renderer`/`color_depth`) and the complete locator vocabulary (`label`/`placeholder`/`alt`/`title`/`testid`/`nth`/`exact`/`pierce`/`inner`) are now documented, IDE-completable shapes rather than pass-through folklore. Zero runtime behavior change: TypedDicts are dicts at runtime and every existing caller passes unchanged.
- `download()` gains `want_checksum` (sync + async) — the server's SHA-256 for integrity verification, composable with `meta_only` on one query string.

### Fixed
- Async domains surface parity: `AsyncDomains` now shares the sync resource's validation (`from .domains import` — the established `async_storage` pattern) instead of carrying a duplicated copy. The duplication had drifted in three ways: port-range validation was missing entirely on the async surface, the withdrawal docstring still claimed the API refuses deletion with live routes (no version of the API has ever enforced that), and the detach docstring was garbled. Client-side empty-identifier validation added on read/delete/action methods in both surfaces, matching the TypeScript, Go, and CLI clients.

### Added
- Corrected the `domains.delete` docstring: withdrawal is unconditional and existing routes keep serving — the previous text claimed the API refuses withdrawal while live routes exist, which no version of the API has ever enforced. Ownership, once proven and attached, is not hostage to the challenge row; withdrawal only stops new attaches.
- Client-side port-range validation on domain attach/repoint: `port` outside 1–65535 now raises `ValueError` before any HTTP call, matching the TypeScript and Go SDKs. Previously the invalid port reached the wire and the server rejected it.
- `VerifyResult.check_error` surfaces the verification-inconclusive signal: when verification does not complete, `check_error` true means the authoritative check itself could not run (retry — `records_seen` is empty because nothing was read), while false means the check completed and the token is genuinely absent (the DNS needs fixing). Previously the field was on the wire but dropped during parsing, making the two cases indistinguishable to callers.
- Browser extraction/enterprise surface (sync and async, `client.runtime.browser`): `wait_control` blocks until the control mode completes a human handoff; `captcha_solve` injects a solver-issued challenge token into the detected widget; `action_status` polls or long-polls an async command handle; `bidi_endpoint` / `bidi_endpoint_stop` manage the WebDriver-BiDi attach endpoint; `fill_form` fills many fields in one call with per-field outcomes. Actions accept exactly-once/async execution controls — every verb takes `idempotency_key` (browser-scoped dedupe with parameter-mismatch refusal) and `wait=False` (async acceptance, outcome collected through `action_status`); both are presence-tracked so default calls are wire-identical to before. `fill` accepts `totp_seed` for point-of-use RFC 6238 codes. `open` accepts `block_resources` bandwidth policy, `persona` seeded coherent fingerprints, and `sign_agent_url` / `sign_key_seed` request-signing identity.

- Browser platform depth surface (sync and async): `action_cancel` cooperatively cancels a running command with truthful terminal replay; `fetch` issues HTTP GET through the browser's own network stack (TLS fingerprint, context cookies, proxy chain); `pause_rules` sets declarative human-handoff triggers; `open` accepts the hardware-coherence fingerprint fields (`screen_width`, `screen_height`, `device_pixel_ratio`, `hardware_concurrency`, `device_memory_gb`, `webgl_vendor`, `webgl_renderer`, `color_depth`) and recording start accepts the packaging `format` selector.
- Credential collection (sync and async, `client.identity.collections`): mint one-time collection links so a human can type portal credentials into the hosted form — values land in a provider without ever crossing the agent's context. `create` returns the raw bearer exactly once; `list`/`get` are metadata-only; `revoke` kills a pending link.


## [0.1.125] - 2026-12-06

### Performance
- File uploads are raw streaming now: `file.upload` / `upload_file` (sync and async) send the payload bytes directly as the request body instead of a multipart frame, so large uploads no longer pay the multipart encode or the server-side buffered parse. Bodies at or above 1 MiB route to the HTTP/1.1 transport in both sync and async paths — multiplexed HTTP/2 lanes cap bulk transfers far below what streaming h1 sustains, while small control operations keep the lanes.
- Whole-file downloads parallelize: `file.download_file` / `download` (sync and async) probe with the first range, pin the exact size with one metadata call only when the probe comes back full, fetch the remaining exact ranges four ways concurrently, and assemble in order. Small files still complete in a single round trip exactly as before, explicit `offset`/`length` reads are unchanged, and downloads ride the h1 bulk path. Measured against production: 512 MiB downloads at 73-100 MiB/s versus the ~55 MiB/s single-stream ceiling, byte-identical output.
- Large whole-file uploads parallelize: `file.upload` with an in-memory payload of 16 MiB or more writes disjoint absolute ranges four ways concurrently — the first range lands serially so no writer races the file's creation, every later range carries its own position, completion order is irrelevant because the ranges never overlap, and retrying a range is idempotent because an absolute write always lands the same bytes. Range sizing is `min(64 MiB, size/4)` so mid-large files use the full writer count instead of straggling. Appending keeps the exact serial chained shape it has always had (an append has no stable position), small uploads stay a single round trip, and file-like streaming objects are unchanged. Sync and async paths behave identically.


### Added
- Custom domains (sync and async, `client.domains`): verification
  challenges with exact DNS instructions (`create` / `list` / `get` /
  `verify` / `delete`), and route lifecycle (`attach` / `list_routes` /
  `get_route` / `repoint` / `detach` / `refresh`). `verify` returns a
  `VerifyResult` whose `records_seen` carries the exact TXT records found
  when verification does not complete, so tenants can debug their own DNS.
  Attach validates exactly-one-target client-side — `runtime_id` + `port`
  for a web service or `agent_id` for an agent endpoint — before any HTTP
  call; responses parse into typed `DomainVerification` / `DomainRoute` /
  `DnsRecord` / `RouteTarget` objects.
- Idle auto-pause is a first-class runtime lifecycle surface (sync and async): `runtime.create(...)` accepts `auto_pause` and `idle_pause_seconds`, runtime objects read back `auto_pause` / `idle_pause_seconds` / `idle_paused`, and `runtime.set_idle_config(runtime_id, auto_pause=..., idle_pause_seconds=...)` (plus the bound `Runtime.set_idle_config(...)`) updates the posture of a live runtime — at least one field required client-side, absent fields keep current values; `runtime.fork(...)` accepts `auto_pause` / `idle_pause_seconds` overrides — absent, children inherit the parent's posture.
- `AsyncGravixLayer` now primes its HTTP/2 lanes in the background at construction: one lightweight request per lane opens every connection while the caller finishes starting up, so a burst's first wave no longer pays every handshake inside the measured requests. Construction without a running event loop defers the prime to context entry; prime failures never reach the caller, and `close()` cancels any prime still in flight. `warmup()` composes with the prime — it awaits outstanding priming before running its own verification round.
- `runtime.create` (sync and async) accepts `wait` and `mcp`. With
  `wait=False` the API acknowledges creation immediately and the runtime
  boots asynchronously — the response reports status `creating` until
  provisioning finishes. `mcp` passes an MCP attach spec
  (`{"servers": [...]}`) through at boot. `Runtime.create` passes both
  through as well.
- The runtime record carries `os`, `arch`, and `error_message`; the last
  holds the failure detail when a runtime enters the `error` state. The
  record also carries `wallet_paused` — true when the runtime was paused by
  wallet enforcement rather than by an explicit lifecycle call — and live
  metrics carry `network_egress_drops`, the count of packets dropped on
  egress by the guest network stack.
- `runtime.get_live_metrics` (sync and async) reads a single point-in-time
  system snapshot straight from the guest: load averages, file-descriptor
  usage, process count, kernel version, per-packet network counters, and
  disk operation counts alongside the core usage gauges.
- `RuntimeMetrics` additionally parses `load_avg_1m`/`load_avg_5m`/
  `load_avg_15m`, `uptime_seconds`, `process_count`, and `iowait_percent`
  when the API reports them.
- `agents.get_quota` (sync and async) reads the account's tier limits and
  live consumption across vCPU, memory, disk, and the API rate limits.
- `templates.retry_build` (sync and async) starts a fresh build from the
  same definition as a previous one, returning the new build's id.
- `identity.providers.list_by_type` (sync and async) lists the account's
  providers of one type (`oauth2`, `oidc`, or `api_key`).
- `identity.providers.list_api_keys` (sync and async) lists a provider's
  or project's redacted API-key credentials — metadata, usage counters,
  and revocation state; key material is never returned.
- `agents.get_billing_summary` (sync and async) reads the account's usage
  and cost rollup for one billing period — cpu/ram/storage hours and costs,
  runtime counts, and per-cloud/per-region breakdowns.
  `agents.get_billing_history` pages the metered runtime sessions, and
  `agents.get_usage_chart` reads time-bucketed usage series for the
  `runtimes`, `cpu-hours`, `ram-hours`, `storage`, and `costs` kinds.

### Fixed
- `runtime.file.download_file` (sync and async) no longer fails on files
  larger than the per-request response cap. A call with no `length` (or
  `0`) now pages fixed-size range requests and joins them, so whole files
  of any size come back in one call. An explicit `offset`/`length` keeps
  its single-request semantics.
- `Templates.build` docstring example now shows the `gravix` /
  `us-central-1` placement default.
- `runtime.file.upload` and `runtime.file.upload_file` (sync and async) now
  split payloads larger than the per-request upload cap into sequential
  appended requests, so files above the cap land complete instead of being
  rejected. `file.write`/`file.write_many` inherit the fix through
  `upload`. `upload_file` also streams its reads, so the whole file no
  longer needs to fit in memory.

## [0.1.121] - 2026-11-22

### Changed
- The default cloud and region are now `gravix` / `us-central-1` (were
  `aws` / `us-east-1`) on `GravixLayer`, `AsyncGravixLayer` and
  `Runtime.create`. Runtimes and template builds that name no placement, and
  set no `GRAVIXLAYER_CLOUD` / `GRAVIXLAYER_REGION`, land there. Pass `cloud` /
  `region` to keep another placement.
- `examples/templates/dockerfiles/base-osworld.Dockerfile`: the Chrome for
  Testing install no longer ships a hardcoded stale version. An empty
  `CHROME_FOR_TESTING_VERSION` (the default) resolves the current Stable
  channel release at image-build time, so builds always ship the latest
  stable browser; set the arg explicitly to pin a reproducible build.

## [0.1.120] - 2026-11-18

### Added
- `file.read` and `file.download_file` accept `offset`/`length` to page a
  byte range; the read response's `size` reports the file's total size.
- `file.write` accepts `append=True` to extend an existing file, and
  `file.upload`/`file.write_many` forward `append` to the upload endpoint.
- `file.write` routes content that would exceed the JSON request cap
  through the binary upload endpoint automatically — escape-heavy or
  multi-megabyte strings no longer fail with a payload error.

### Fixed
- `base-osworld` example Dockerfile builds again — rebased onto the
  Ubuntu 24.04 desktop base (matches `base-desktop`), drops noble's
  stock `ubuntu` user so uid 1000 belongs to `user`, and installs the
  in-guest server's Python deps with `pip --break-system-packages
  --ignore-installed` so debian-managed wheels without RECORD
  (blinker et al.) no longer abort the build. Also picks up the
  Firefox archive-mirror fallback and drops Thunderbird, which noble
  no longer needs a tarball workaround for.

## [0.1.119] - 2026-11-05

### Added
- `secret_providers.add_secret` / `update_secret` / `create` accept
  `allowed_origins` — origin-bind a secret so browser fills refuse off-origin.
- `browser.open(..., captcha_policy="handoff", fingerprint={...})` —
  captcha human-handoff and a coherent device persona.
- `browser.create_context(..., proxy_username=, proxy_password_secret_ref=,
  fingerprint=)` — authenticated upstream proxy (password resolved
  server-side) and per-context persona. Sync + async parity.
- `browser.set_control_mode(...)` (and `runtime.browser.set_control_mode`)
  — the browser plane's takeover mode `shared` | `human` | `agent`,
  symmetric with `desktop.set_control_mode`. Under `human` agent `action`
  calls are rejected while a human holds control; under `agent` viewer
  input is dropped. Browser status now carries `control_mode` plus a
  `viewers` presence roster — per-viewer `{id, name, color, agent}`
  identity and labeled cursor, including the agent's own cursor slot.

- `user=` on `runtimes.run_command`/`run_cmd`, `pty.create`, and
  `desktop.launch_app`/`open` — the guest login the process runs as;
  omitted keeps the session user.


### Changed
- `base-browser` template Dockerfile now installs Google Chrome from the
  official stable `.deb` channel for the build architecture (amd64 or
  arm64) instead of a Playwright Chromium build. Google's apt repo and
  daily refresh hook are disabled so the image stays immutable. The
  `google-chrome.desktop` entry carries `--no-first-run` /
  `--no-default-browser-check` so desktop-launched Chrome skips the
  first-run Terms of Service screen (which is flag-gated and ignores
  policies and prefs).
- `base-desktop` and `base-osworld` template Dockerfiles install Google
  Chrome from the official stable `.deb` channel for the build
  architecture (amd64 or arm64), same as `base-browser`; the desktop app
  entry keeps the `chromium.desktop` filename the dock favorites pin but
  now points at real Chrome with the `google-chrome` icon and
  `StartupWMClass=Google-chrome`. `base-osworld` additionally keeps a
  `/usr/local/bin/google-chrome` shim to a pinned Chrome for Testing
  build (now arch-selected `linux64`/`linux-arm64`, was amd64-only)
  because OSWorld task configs need `--remote-debugging-port` on the
  default profile, which branded Chrome ≥136 refuses.

- `start_user=` on `templates.build`/`AgentTemplate` and
  `agents.create` template params — the login the template entrypoint
  runs as, serialized as `start_user`.

### Fixed
- **`emulate` now serializes to the wire's flat fields** — `viewport`
  `{width, height, scale}` maps to `width`/`height`/`device_scale_factor`,
  `geolocation` to `geolocation_lat`/`geolocation_lon`/`geolocation_accuracy`,
  and `timezone` to `timezone_id`. Previously those convenience arguments
  were sent under keys the API does not read, so the overrides were
  silently dropped. Also added `mobile`, `context_id`, and `clear`
  (drops every override on the scope).
- **Missing scoping options added**: `target_id` on `intercept_clear`,
  `auth`, `replay`, and `fork`; `step_timeout_ms` on `replay`; `fps` and
  `quality` on `recording_start`; `url` filter on `cookies`; `content`
  accepts an omitted `target_id` for the active tab.

## [0.1.115] - 2026-11-01

### Added
- **Full wave A-D browser surface on `client.runtime.browser`** (sync and
  async resources, and the bound `runtime.browser` handle): emulation
  (`emulate`), request interception (`intercept`, `intercept_clear`),
  HTTP auth (`auth`, `secret_ref`-capable), extensions (`extension_load`,
  `extension_unload`), the compat CDP endpoint (`cdp_endpoint`,
  `cdp_endpoint_stop`), approvals (`approval_request`,
  `approval_resolve`), `content`, cookie ops (`cookies`, `set_cookie`,
  `delete_cookie`, `clear_cookies`), `download_delete`, per-target
  recording (`recording_start`, `recording_stop`) plus
  `recording_export`, browser profile archives (`profile_export`,
  `profile_import`), `replay`, and `fork`. New action verbs —
  `select`, `check`, `uncheck`, `focus`, `blur`, `scroll_into_view`,
  `drag_to`, `upload` — land on the same `actions/{verb}` route.

### Fixed
- **Concurrent requests no longer starve on a shared HTTP/2 lane.** The
  lanes transport let up to four in-flight requests share one connection,
  but a peer only guarantees per-connection ordering — a request parked
  on its response (a held stream or a long-running call) made every
  sibling on that connection wait until it finished. A lane is now
  saturated by a single in-flight request; bursts land on their own
  connections, the warm pool still fills at once for a burst, and
  oversized bursts grow lanes on demand up to 20 (the same ceiling as
  the plain HTTP/1.1 pool). Sync and async clients alike.

### Fixed
- **`dpi`/`dir` options on the bound `runtime.desktop` handle.** The
  resource-level `display.enable`/`resize`/`start_recording` accepted the
  new options but the `runtime.desktop` convenience wrapper dropped them;
  both surfaces now take `dpi=` and `dir=` respectively.

### Added
- **`dpi` option on `display.enable()` and `display.resize()`** (sync and
  async resources). `enable(dpi=...)` sets the screen's logical density at
  create time; `resize(dpi=...)` keeps an explicit density across a RandR
  resize instead of preserving the prior value. `dpi=0` keeps the current
  behavior. Values above 1000 are rejected.
- **`dir` option on `display.start_recording()`** (sync and async
  resources). An absolute guest path overrides the recording output
  directory for the MP4 artifact and the trajectory JSONL; recording
  metadata sidecars still live in the default directory so
  `list_recording`/`get_recording` keep working unchanged. Empty string
  keeps the default.

### Fixed
- **`view()` docstrings on the sync and async display and browser
  resources** described pre-rotation minting ("repeat calls return a
  token-less URL unless `rotate_token=True`"). The API now rotates on every
  call — the docs say so: every `view()` returns a working link, each mint
  invalidates the previous token, and `rotate_token` is accepted but no
  longer needed.

## [0.1.111] - 2026-10-30

### Added
- **`templates.list(include_inactive=True)`** on the sync and async
  resources. Unpublished templates — rows whose builds are pending,
  running, or failed — keep their name reserved; the flag surfaces them
  for retry or delete. `TemplateInfo` gains `is_active`,
  `latest_build_id`, and `latest_build_status` so the row explains its
  own state.

## [0.1.110] - 2026-10-29

### Added
- **Recording artifact downloads.** `runtime.desktop.recording_video(rec_id)`
  and `runtime.desktop.recording_trajectory(rec_id)` return the recording's
  MP4 / ndjson artifact bytes directly — `GET .../recordings/{rec}/video` and
  `/trajectory` — on both the sync and async resources and the bound
  `Runtime` object.

### Changed
- **Desktop template is Ubuntu 24.04.** `base-desktop.Dockerfile` builds on
  `ubuntu:24.04` (GNOME 46); `base-browser.Dockerfile` gains `xauth` and a
  fuller font set. New `base-osworld.Dockerfile` ships the OSWorld research
  desktop image.

## [0.1.109] - 2026-10-27

### Changed
- **Storage buckets are one public resource.** `storage.buckets.create`
  provisions a managed bucket, `storage.buckets.connect` connects an existing
  S3/S3-compatible bucket, and `list`/`get`/`verify`/`delete` operate on both
  through `source: "managed" | "external"`. Mounts take only
  `{kind: "bucket", bucket: "<id-or-name>"}`; `storage.links` and the mount
  `link` field are removed.
- **Mount validation rejects credential fields on bucket mounts.**
  `credential_provider`/`credential_secret` are git-mount fields; a bucket
  mount carrying them now fails locally instead of being silently ignored —
  matching the other stray-field refusals and the TS SDK and CLI.
- **Bound objects now mirror their resources exactly** —
  `RuntimeBrowserBound` and `RuntimeDesktopBound` signatures are the
  resource signatures minus `runtime_id`. Every named parameter
  (`modifiers`, `coordinate_space`, `click_count`, `mode`, `observe`,
  `window_id`, `uri`, `wait_window`, `cursor`, `priority`, …) is
  declared and forwarded instead of being absorbed by `**kwargs`, so
  positional calls that used to `TypeError` now work and IDE
  autocompletion lists the real surface. `goto` is explicit too:
  `goto(url, target_id="", wait_until="load", timeout_ms=30_000)`.
- **`runtime.desktop` is now the single computer-use surface** — it merges
  the pixel plane (screenshots, mouse, keyboard, windows, apps, clipboard,
  `act`, live view) with the session plane (`components`,
  `start_component`/`stop_component`/`restart_component`, `logs`). The
  `runtime.display` accessor is removed; all its methods are reachable
  under `runtime.desktop` unchanged. Simple button conveniences added:
  `left_click`/`double_click`/`right_click`/`middle_click`,
  `mouse_press`/`mouse_release`, `move_mouse`, and `write` (the `type`
  alias that doesn't shadow the builtin). The bound object follows the
  same shape: `runtime.desktop.*` on a `Runtime` returned by `create()`.
- **Browser bound fixes** — `rt.browser.fill(bid, target, text)` now takes
  `text` positionally (same shape as `type`), and `rt.browser.targets()`
  forwards `url`/`activate` so a bound handle can open a tab. Both were
  silently keyword-only before.

### Added
- `RuntimeBrowserBound` and `RuntimeDesktopBound` are now exported from the
  package root alongside the other bound handles.
- `runtime.browser.command(verb, target_id="")` — the generic target-verb
  method (``back``/``forward``/``reload``/``activate``, validated
  client-side), matching the TypeScript SDK and CLI surfaces. Available on
  the resource, the async resource, and the bound `rt.browser` handle.
- `templates.stream_build_events(build_id, after_seq=0)` — iterates the
  durable build event log (server-sent events): stored events replay first,
  then live `step`/`stdout`/`stderr`/`status` output until `stream_end`.
  Pass `after_seq` set to the last received `seq` to resume a disconnected
  consumer. Available on both `GravixLayer` and `AsyncGravixLayer` (the
  async variant is an async generator).
- **`runtime.desktop` accessibility plane** — `a11y_snapshot()` returns a
  flat digest of the desktop tree (`{rev, elements, truncated}`) with
  `d{n}` refs, role/name/value/bounds/states/actions, parent refs and
  `scope`/`visible_only`/`roles`/`name` filters plus `diff` mode against
  a prior `rev`; `a11y_find()` searches by role/name/ref scope;
  `a11y_action()` performs ref-addressed `click` | `focus` | `invoke` |
  `set_value` | `type` and returns `{ok, settled, rev}`.
- **`runtime.desktop` recordings + takeover** — `start_recording(include=…,
  label=…, window_id=…)`, `recordings()`, `recording(rec_id)`,
  `stop_recording()`, `mark_recording()`, `delete_recording()`; artifact
  paths read through the files plane. `set_control_mode("shared"|"human"|
  "agent")` gates agent input under human control while screenshots and
  status stay available.
- **`runtime.browser` events, contexts and storage state** —
  `events(since=…, wait_ms=…)` yields `{seq, kind, data}` frames off the
  SSE long-poll page (chain by passing the last `seq` back; also sent as
  `Last-Event-ID`); `create_context(proxy=…, storage_state=…)`,
  `contexts()`, `delete_context(cid)` manage isolated cookie/storage
  jars; `export_storage()`/`import_storage()` round-trip the
  Playwright-compatible `cookies`/`origins` shape; `targets()` accepts
  `context_id` to open tabs inside an isolated context. All available on
  both sync and async resources. The bound handles expose the same
  surface minus `runtime_id`: `rt.browser.events/contexts/storage` and
  `rt.desktop.a11y_*/start_recording/stop_recording/mark_recording/
  delete_recording/recordings/recording/set_control_mode`, plus
  `rt.browser.targets(context_id=…)`.

## [0.1.107] - 2026-10-24

### Added
- `runtime.display.enable(mode="spawn"|"attach"|"auto", display=…)` —
  attach to the image's session display or spawn a virtual one.
- `runtime.display.info()` (live geometry, dpi, attached state),
  `.position()` (live pointer coordinates) and `.keys()` (the key names
  `press`/`hotkey` accept).
- `runtime.display.screenshot(format="webp", max_width=…, max_height=…,
  cursor=True)` — aspect-fit bounds, pointer compositing, and the reply's
  `scale` factor for coordinate mapping.
- Pointer actions: `click(click_count=…, modifiers=[…],
  coordinate_space="screenshot")`, `down()`, `up()`, `drag(to_x, to_y,
  steps=…, duration_ms=…)`, `scroll(modifiers=[…])`.
- Keyboard: `press(modifiers=[…])`, `hotkey(modifiers=[…])`, and
  `type(mode="paste")` — clipboard-staged typing for large text blocks.
- `runtime.display.get_clipboard()` / `.set_clipboard(text)`.
- `runtime.display.view(role="watch")` mints a view-only link and returns
  `view_token` plus `watch_url` — the `browser_url` with `&vt=` already
  composed, ready to open; `.stop_view()` frees the view port.
- `runtime.desktop` — `status()`, `component(name, op)` /
  `start`/`stop`/`restart` helpers, and `logs(name, cursor=…, max_entries=…,
  priority=…)` journal paging on desktop-template runtimes. Available on
  the async client as `AsyncRuntimeDesktopResource`.
- `runtime.display.act(actions, settle_ms=…, timeout_ms=…, observe=…)` —
  one agent step in a single call: ordered inputs, settle, and the
  observation shot; replies `{settled, rev, screenshot}`.
- Frame revisions: `screenshot(if_rev=…)` replies `unchanged` with no
  image bytes when the frame matches a previous reply's `rev`;
  `wait_stable` replies carry `rev`.
- `runtime.display.resize(w, h)` live-resizes and returns the new
  geometry; `runtime.display.view(window_id=…)` streams one window's
  pixels.
- Windows and apps: `.windows(window_class=…)`, `.window_op(id, op)`,
  `focus_window`/`close_window`/`move_window`/`resize_window` helpers,
  `.apps()`, `.launch_app(app, uri=…, wait_window=…, timeout_ms=…)`, and
  `.open(target, wait_window=…)`.
- `.clipboard_image()` / `.set_clipboard_image(png_bytes)` — PNG payloads
  alongside the text clipboard. All methods ship on the async resource and
  the bound `runtime.display` view.
- `runtime.browser.view()` records now include `watch_url` (and
  `view_token` when one applies): headed browsers stream through the
  token-gated display view, so the ready-to-open link composes `&vt=` in;
  headless screencasts return the bare `browser_url` unchanged.
- `runtime.browser.view(role="watch")` mints a view-only link — the
  `view_token`/`watch_url` capability sees frames but can never inject
  input, matching `display.view`.

### Changed
- `create(..., agent_id=...)` now raises an explicit deprecation error
  instead of sending the removed field — the API rejects `agent_id`
  outright; per-runtime MCP policy attaches via the `mcp` spec.

### Fixed
- `runtime.browser` percent-encodes `browser_id`, `target_id`, and
  `download_id` in route paths — an id containing `/`, `?`, or `#`
  previously corrupted the route.
- `runtime.display.windows(window_class=...)` URL-encodes the filter —
  a class containing `&`, `#`, `+` or spaces previously corrupted the
  query string.
- `runtime.display.scroll(...)` (bound view) now accepts `dx`/`dy` and
  forwards them — the wire scrolls on deltas only, so the old `(x, y)`
  bound signature could never produce a scroll. Positional args are deltas,
  matching the TypeScript bound call shape; `x`/`y` remain the optional
  pointer position.
- `runtime.display.scroll(...)` sends `x`/`y` only when given — the server
  positions the pointer before the wheel, and `x=0`/`y=0` are now
  distinguishable from "unset" (previously both serialized as `0`).
- `runtime.display.enable(...)` defers to the platform display geometry
  when `width`/`height`/`depth` are left as `0` instead of hard-coding a
  client-side default; explicit values are sent unchanged.
- `runtime.display.view(...)` and `runtime.browser.view(...)` accept
  `rotate_token=True` to mint a fresh auth token for the watch URL
  (invalidates the previous one); their docstrings now correctly say only
  `browser_url` carries the token.

### Templates
- **`base-browser`** (`examples/templates/dockerfiles/base-browser.Dockerfile`) —
  the 0.1.105 `base-desktop.Dockerfile`, renamed; build steps unchanged.
  If you built `base-desktop.Dockerfile` for `browser.*` / `display.*`
  without a desktop session, build `base-browser.Dockerfile` instead.
- **`base-desktop`** (`examples/templates/dockerfiles/base-desktop.Dockerfile`) —
  new: a full Ubuntu 22.04 GNOME 42 desktop on a virtual display, up at
  boot. Ships Firefox ESR, Chromium, VS Code, LibreOffice (Calc, Writer,
  Impress), Files, Terminal, Text Editor, Document Viewer, Calculator and
  Image Viewer, with accessibility on for GTK, Qt, Chromium and VS Code.
  No screen lock, idle dimming, sleep, animations or first-run dialogs.
  Display, geometry and user are in `/etc/gravixlayer/desktop.json`.

## [0.1.106] - 2026-10-16
### Fixed
- `test_live_storage` tolerates the post-resume op-stream rebind window on
  pause/resume and fork children (reads retry inside a bounded loop instead
  of racing a single attempt).
### Tests
- `tests/integration_tests/test_live_storage.py` — opt-in live suite for the
  storage-mount surface: managed buckets, static-credential external buckets,
  public/private git mounts, pause/resume, fork inheritance, kill-detach,
  read-only enforcement, and guest credential hygiene. Skips unless
  `GRAVIXLAYER_API_KEY` is set; reads `~/.config/gravix-test/aws.env` for
  AWS/git test credentials.

## [0.1.105] - 2026-10-15
### Fixed
- `browser.screenshot(..., quality=)` accepts a JPEG quality parameter (was
  only reachable through raw requests).
- `browser.dialog()` answers the pending dialog by default —
  `auto_dismiss=True` now means "restore auto-dismiss policy and clear any
  pending dialog", not "dismiss instead of answering". Prompt dialogs can
  be filled via `prompt_text`.

### Templates

- **`base-desktop`** (`examples/templates/dockerfiles/base-desktop.Dockerfile`) —
  the desktop template: base toolchain + Chromium (Playwright build,
  amd64+arm64) + Xvfb + openbox + fonts + dbus/at-spi2-core/xdg-utils.
  `browser.open` / `display.enable` work out of the box; no GNOME/KDE or
  VNC — the framebuffer and view stream are served by the runtime itself.

## [0.1.104] - 2026-10-15
### Added
- `client.storage` — storage mounts end to end: `storage.buckets`
  (`create`/`list`/`get`/`delete` managed buckets),
  `storage.links` (`create`/`list`/`get`/`verify`/`delete` for S3 and
  S3-compatible buckets; static secret references or `oidc` role
  assumption — credential material never crosses the SDK), and
  `storage.mounts` (`attach`/`list`/`detach` on a running runtime).
  `sandbox.mounts` is bound on every `Runtime` object and
  `client.runtime.mounts` exposes the unbound resource, and
  `runtime.create(mounts=[...])` attaches bucket, link, and git mounts at
  boot. Mount requests are validated locally — bad paths, mixed
  bucket/link targets, non-https endpoints or git URLs fail before the
  request leaves the process. `AsyncGravixLayer` gets the same surface.
- `client.runtime.display` — the pixel plane: `enable`/`disable`/`status`,
  `screenshot` (`wait_stable_ms`, region, format), `click`/`move`/`scroll`,
  `type`/`press`/`hotkey`, `wait_stable`, `view`. Drives the runtime's screen
  for surfaces the DOM cannot address — dialogs, canvas, native windows.
- `client.runtime.browser` — the semantic plane: `open`/`close`/`list`/`status`,
  `navigate` (+`back`/`forward`/`reload`), `snapshot` (element digest with
  `ref` targets), `evaluate`, element actions `click`/`fill`/`type`/`press`/
  `hotkey`/`scroll` with actionability and post-action settle, `dialog`,
  `downloads` (+`wait_name`)/`download`, per-target `pdf`, `view`. `goto(url)` auto-opens
  the default browser on first use; `dblclick`/`hover` join `click`.
- `runtime.browser` / `runtime.display` on the `Runtime` object — bound
  handles that drop the `runtime_id` argument (same shape as ``runtime.git``
  / ``runtime.pty``). Actions
  accept a `ref` from `snapshot()`, a `{by, value}` selector, or `(x, y)`
  coords; `fill(..., secret_ref=...)` types a stored secret without sending
  it through the client. `AsyncGravixLayer` gets the same surface.
### Removed
- `gravixlayer.cli` — a broken, never-published module whose imports of
  `cmd_runtime`/`cmd_template` raised `ModuleNotFoundError`. It was not
  wired to a console script (`gravixlayer-runtime` is unaffected); the
  standalone `gravixlayer` binary is the product CLI.

### Fixed
- Error messages now carry the HTTP status when the API returns an
  empty or unparseable error body — `Request failed (HTTP 404).`
  instead of a bare `Request failed.` — so a routing mistake (for
  example a base URL that already ends in `/v1`) is diagnosable.

## [0.1.103] - 2026-10-07
### Added
- `runtime.create(timeout_seconds=)` is the sandbox lifetime in seconds,
  the same value as `timeout`. Set either one. Setting both to different
  values raises `ValueError`.
- `runtime.file.delete(runtime_id, path, recursive=False)` — sync and
  async resource plus the bound `rt.file.delete(path, recursive=)` —
  accepts `recursive=True` to remove a non-empty directory tree.

## [0.1.102] - 2026-10-07
### Changed
- `GravixLayer` / `AsyncGravixLayer` — HTTP/2 is now the default transport
  (`http2=True`) for HTTPS. Requests for an origin spread over a small pool
  of parallel HTTP/2 connections (up to 4 lanes): sequential callers keep
  one connection, while a burst — once the least-loaded lane has depth —
  opens the remaining lanes at once so concurrent calls stop serializing
  on a single connection. `http2=False` keeps a plain HTTP/1.1 pool.
- `warmup()` now opens every lane in parallel; the hostname lookup also
  warms during client construction, and all lanes share one TLS trust
  store (built at construction) so later connections can resume sessions.
- A lane whose connection fails is dropped and redialled; requests that
  never reached the wire may move lanes, while a request that may have
  been sent is never replayed. Origins that only answer HTTP/1.1 are
  learned and routed through a shared HTTP/1.1 pool.
- `examples/templates/dockerfiles/` — leaner base, dax, and agent images:
  diagnostics-only packages (dnsutils, ping, netcat, net-tools, traceroute),
  editors, and xz-utils removed; Node downloads the `.tar.gz` dist so xz is
  not needed; the redundant `openssh-sftp-server` entry is gone (the build's
  `openssh-server` already depends on it). `agent-codex` keeps `gawk` — the
  Codex installer's SHA-256 check fails on mawk.

## [0.1.101] - 2026-09-30
### Added
- `runtime.fork` / `async_runtime.fork` — fork a running runtime into
  `count` (1–100) independent children from one capture, with per-child
  results (`ForkResponse.runtimes` / `.errors`), child-only `timeout_seconds`,
  `persist_snapshot`+`name` to keep the capture, and `env_vars`/`metadata`
  overrides merged over the parent's.
- `snapshots.fork` / `async_snapshots.fork` — start `count` runtimes from an
  already-saved snapshot with no capture and no source-runtime requirement.
- `ForkResponse`, `ForkChild`, and `ForkError` types.

### Fixed
- `runtime.fork` docs: a persisted fork capture is not in the default
  snapshot list. Pass `source="fork"` to `snapshots.list()`, or fetch it
  by id or name.

- `runtime.git.clone`/`pull`/`push`/`fetch` accept `timeout_seconds` — a
  per-operation server-side deadline (default 300s, maximum 900s) so remote
  operations fail with a timeout error instead of holding the request.

## [0.1.100] - 2026-09-29
### Added
- `FileReadResponse.content_base64` — the exact file bytes for binary reads.
  `FileReadResponse.bytes()` decodes it when present and falls back to the
  UTF-8 text for text files.

### Fixed
- The internal benchmark examples keep the client's credential when they
  resize the HTTP connection pool. The rebuilt client used to drop the
  request-level auth, so every benchmark request failed authentication.

## [0.1.99] - 2026-09-24
### Changed
- The default telemetry endpoint is `https://otel.gravixlayer.ai:4318`. Set `OTEL_EXPORTER_OTLP_ENDPOINT` to point at a different collector.
- A command `timeout` of `0` keeps the client HTTP timeout. It is the server default, not a 30-second budget.

### Added
- `stream_cmd` yields command output as it arrives, on the sync client, the async client, and a bound runtime. The iterator stops at the `end` or `error` event.

### Fixed
- A streamed command keeps `error` from the `end` event, on `run_cmd`, `stream_cmd`, and the async client. A unary command already did.
- A background command that exits before it has a pid returns a handle with `pid` `None`. `wait()`, `refresh()`, and `kill()` return that result and do not call the command routes. Before, the handle stored pid `0` and those calls were rejected before the exit code could be read.
- A runtime returned by `AsyncGravixLayer` no longer treats `kill()`, `is_alive()`, or `with runtime` as success when the terminate request was never sent. Those calls raise `AsyncClientBoundError`. `async with runtime` sends the terminate request. `await client.runtime.kill(runtime_id)` is unchanged.
- A code stream that closes before its `end` event raises `GravixLayerConnectionError` instead of returning a successful result. A code `timeout` keeps the HTTP request open for that many seconds plus 30, including a streaming run.
- An HTTP redirect is reported as `GravixLayerError`. It was an `httpx.HTTPStatusError`.
- `disconnect()` during `wait()` or `connect()` closes the stream that opens in that window, for commands and PTY sessions.
- Configuring telemetry from more than one thread installs one trace provider and one log provider. Log records read `/run/gravixlayer/runtime_id` once; `GRAVIXLAYER_RUNTIME_ID` and `GRAVIXLAYER_AGENT_ID` are still read on every record.
- An agent source archive leaves out `.env`, `.env.*`, and `.envrc`. Those files were packed into the upload. `.env` and `gravixlayer/.env.local` are still loaded into the build environment.
- An error event from `file.watch` raises `GravixLayerError`.

## [0.1.98] - 2026-09-24
### Fixed
- A streaming response with an error status is read before the SDK raises, so a 429 or 400 on a command stream is reported instead of failing inside the HTTP client.
- A command stream waits at least 45 seconds between reads, which covers three of the server's keepalive pings. A client timeout shorter than the ping interval no longer cuts off a quiet command.
- `CommandHandle.disconnect()` closes every open `wait()` on the handle, not just the most recent one.
- The client's API key, or an `Authorization` header passed to the client, is sent only to the API's own origin. `agents.invoke` and `agents.stream` no longer send it to the agent's URL.
- A runtime web service handle raises `ValueError` for a path that resolves to another origin, so the service's access token is only sent to that service.

### Changed
- A background `run_cmd` with output callbacks no longer drops a failure while following the output. A broken stream or a callback that raises goes to the new `on_error` callback and stays on `handle.error`. Stopping the follow with `disconnect()` is not a failure. With the async client, an `on_error` that raises is reported to the event loop's exception handler.

### Added
- `on_error` on `run_cmd` and `run_command` (sync, async, and the bound runtime), and `error` on `CommandHandle` and `AsyncCommandHandle`.

## [0.1.97] - 2026-09-24
### Fixed
- POST and PATCH are no longer retried after a connection failure or a 502, 503, or 504. A retry could repeat work the server had already done. A 429 is still retried, because the server refused the call. GET, PUT, and DELETE keep their retries.

### Added
- `run_cmd(..., background=True)` returns a command handle with `wait`, `kill`,
  `refresh`, and `disconnect`. `client.runtime.command` and `sandbox.command`
  list, read, attach to, and stop those commands. The async client streams
  command output the same way as the sync client.
- Command results include `timed_out`. A live stream uses the server's
  `duration_ms` and fails if it closes before the command ends. When a command
  deadline is set, the HTTP request stays open for that deadline plus 30 seconds.
- `wait()` and `command.connect()` raise `GravixLayerConnectionError` when the
  stream breaks before the command ends, because a background command may
  still be running. A broken `run_cmd` stream still returns a failed result
  with the message on stderr. Callbacks passed with `background=True` on the
  sync client no longer print a traceback when following the output fails.
