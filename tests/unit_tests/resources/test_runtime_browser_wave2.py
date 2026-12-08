"""
Wave-2 browser surface wire-shape tests — open hardening fields, downloads
listing filters, checksum integrity, captcha solver config, and the
async-execution control plane (action cancel, fetch, pause rules).
"""

import json

import httpx
import pytest

from tests.utils import AGENTS_BASE, TEST_API_KEY, TEST_BASE_URL, VALID_UUID

from gravixlayer import AsyncGravixLayer

SB = f"{AGENTS_BASE}/runtime"
BID = "b1"


class TestOpenHardeningFields:
    def test_open_sends_stealth_allowlist_and_metadata(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/open").mock(
            return_value=httpx.Response(200, json={"browser_id": BID, "engine": "chromium", "headless": False})
        )
        client.runtime.browser.open(
            VALID_UUID,
            stealth=True,
            allowed_domains="example.com,cdn.example.com",
            metadata={"team": "qa", "run": "r1"},
        )
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["stealth"] is True
        assert body["allowed_domains"] == "example.com,cdn.example.com"
        assert body["metadata"] == {"team": "qa", "run": "r1"}

    def test_open_omits_absent_hardening_fields(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/open").mock(
            return_value=httpx.Response(200, json={"browser_id": BID})
        )
        client.runtime.browser.open(VALID_UUID)
        body = json.loads(mock_api.calls[-1].request.content)
        # absent stays absent — the server's defaults apply
        assert "stealth" not in body
        assert "allowed_domains" not in body
        assert "ignore_cert_errors" not in body
        assert "metadata" not in body

    def test_open_sends_ignore_cert_errors(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/open").mock(
            return_value=httpx.Response(200, json={"browser_id": BID})
        )
        client.runtime.browser.open(VALID_UUID, ignore_cert_errors=True)
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["ignore_cert_errors"] is True


class TestOpenFingerprintAndSolver:
    def test_open_captcha_solver_wire_shape(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/open").mock(
            return_value=httpx.Response(200, json={"browser_id": BID})
        )
        client.runtime.browser.open(
            VALID_UUID,
            captcha_solver={"key_secret_ref": "vault://solver-key", "vendor": "preset-x", "endpoint": "https://solver"},
        )
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["captcha_solver"] == {
            "key_secret_ref": "vault://solver-key",
            "vendor": "preset-x",
            "endpoint": "https://solver",
        }

    def test_open_fingerprint_passes_verbatim(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/open").mock(
            return_value=httpx.Response(200, json={"browser_id": BID})
        )
        fp = {"user_agent": "UA/1.0", "screen_width": 1920, "hardware_concurrency": 8, "mobile": False}
        client.runtime.browser.open(VALID_UUID, fingerprint=fp)
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["fingerprint"] == fp


class TestDownloadsListingFilters:
    def test_downloads_send_filter_state_limit_offset(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/downloads").mock(
            return_value=httpx.Response(200, json={"downloads": []})
        )
        client.runtime.browser.downloads(VALID_UUID, BID, filter="report", state="completed", limit=10, offset=20)
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["filter"] == "report"
        assert body["state"] == "completed"
        assert body["limit"] == 10
        assert body["offset"] == 20

    def test_downloads_omit_absent_filters(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/downloads").mock(
            return_value=httpx.Response(200, json={"downloads": []})
        )
        client.runtime.browser.downloads(VALID_UUID, BID)
        body = json.loads(mock_api.calls[-1].request.content)
        assert "filter" not in body and "state" not in body and "limit" not in body and "offset" not in body

    def test_downloads_wait_name_still_threads_timeout(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/downloads").mock(
            return_value=httpx.Response(200, json={"downloads": []})
        )
        client.runtime.browser.downloads(VALID_UUID, BID, wait_name="invoice", timeout_ms=5000)
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["wait_name"] == "invoice" and body["timeout_ms"] == 5000


class TestDownloadChecksum:
    def test_want_checksum_query_param(self, client, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}/browser/{BID}/downloads/d1").mock(
            return_value=httpx.Response(200, json={"entry": {"download_id": "d1"}, "data": "", "sha256": "abc"})
        )
        r = client.runtime.browser.download(VALID_UUID, BID, "d1", want_checksum=True)
        assert "want_checksum=true" in str(mock_api.calls[-1].request.url)
        assert r["sha256"] == "abc"

    def test_no_checksum_param_by_default(self, client, mock_api):
        mock_api.get(f"{SB}/{VALID_UUID}/browser/{BID}/downloads/d1").mock(
            return_value=httpx.Response(200, json={"entry": {"download_id": "d1"}})
        )
        client.runtime.browser.download(VALID_UUID, BID, "d1")
        assert "want_checksum" not in str(mock_api.calls[-1].request.url)


class TestAsyncExecutionControlPlane:
    def test_action_cancel_posts_command_id(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/action_cancel").mock(
            return_value=httpx.Response(200, json={"ok": True, "canceled": True})
        )
        r = client.runtime.browser.action_cancel(VALID_UUID, BID, "op-9")
        assert r["canceled"] is True
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["command_id"] == "op-9"
        assert "grace_ms" not in body  # absent stays absent

    def test_action_cancel_threads_grace_ms(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/action_cancel").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        client.runtime.browser.action_cancel(VALID_UUID, BID, "op-9", grace_ms=1500)
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["command_id"] == "op-9" and body["grace_ms"] == 1500

    def test_fetch_posts_url_and_wait(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/fetch").mock(
            return_value=httpx.Response(200, json={"status": 200, "body": "OK"})
        )
        client.runtime.browser.fetch(VALID_UUID, BID, "https://example.com/api")
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["url"] == "https://example.com/api"

    def test_pause_rules_roundtrip(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/pause_rules").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        rules = [{"kind": "url", "pattern": "checkout"}]
        client.runtime.browser.pause_rules(VALID_UUID, BID, rules)
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["rules"] == rules

    def test_action_async_threads_idempotency_key(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/actions/click").mock(
            return_value=httpx.Response(202, json={"command_id": "op-1", "state": "running"})
        )
        client.runtime.browser.click(
            VALID_UUID, BID, {"css": "#go"}, wait=False, idempotency_key="key-1"
        )
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["wait"] is False and body["idempotency_key"] == "key-1"

    def test_action_wait_absent_by_default(self, client, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/actions/click").mock(
            return_value=httpx.Response(200, json={"ok": True})
        )
        client.runtime.browser.click(VALID_UUID, BID, {"css": "#go"})
        body = json.loads(mock_api.calls[-1].request.content)
        # presence-tracked: absent keeps the server's legacy synchronous default
        assert "wait" not in body
        assert "idempotency_key" not in body


class TestAsyncMirrorWave2:
    @pytest.mark.asyncio
    async def test_async_open_sends_hardening_fields(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/open").mock(
            return_value=httpx.Response(200, json={"browser_id": BID})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            await client.runtime.browser.open(
                VALID_UUID, stealth=True, allowed_domains="x.com", ignore_cert_errors=True, metadata={"a": "b"}
            )
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["stealth"] is True
        assert body["allowed_domains"] == "x.com"
        assert body["ignore_cert_errors"] is True
        assert body["metadata"] == {"a": "b"}

    @pytest.mark.asyncio
    async def test_async_downloads_filters(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/downloads").mock(
            return_value=httpx.Response(200, json={"downloads": []})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            await client.runtime.browser.downloads(VALID_UUID, BID, filter="f", state="canceled", limit=5, offset=1)
        body = json.loads(mock_api.calls[-1].request.content)
        assert body == {"filter": "f", "state": "canceled", "limit": 5, "offset": 1}

class TestRecordingFormat:
    def test_recording_start_threads_format(self, client, mock_api):
        """format rides the recording-start body when set."""
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/targets/t1/recording/start").mock(
            return_value=httpx.Response(200, json={"recording_id": "trec-1", "path": "/x", "started": True})
        )
        client.runtime.browser.recording_start(VALID_UUID, BID, "t1", fps=15, format="hls")
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["format"] == "hls"
        assert body["fps"] == 15

    def test_recording_start_omits_format_when_unset(self, client, mock_api):
        """absent format preserves the legacy wire exactly."""
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/targets/t1/recording/start").mock(
            return_value=httpx.Response(200, json={"recording_id": "trec-1", "path": "/x", "started": True})
        )
        client.runtime.browser.recording_start(VALID_UUID, BID, "t1")
        body = json.loads(mock_api.calls[-1].request.content)
        assert "format" not in body

    @pytest.mark.asyncio
    async def test_recording_start_threads_format_async(self, mock_api):
        mock_api.post(f"{SB}/{VALID_UUID}/browser/{BID}/targets/t1/recording/start").mock(
            return_value=httpx.Response(200, json={"recording_id": "trec-1", "path": "/x", "started": True})
        )
        async with AsyncGravixLayer(api_key=TEST_API_KEY, base_url=TEST_BASE_URL) as client:
            await client.runtime.browser.recording_start(VALID_UUID, BID, "t1", format="hls")
        body = json.loads(mock_api.calls[-1].request.content)
        assert body["format"] == "hls"

