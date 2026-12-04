"""
Shared test utilities for the GravixLayer SDK.

Constants and API response factories for unit tests. Import as
``from tests.utils import ...``.

Fixtures stay in :file:`tests/conftest.py` — do not import ``conftest``.

``pytest.register_assert_rewrite("tests.utils")`` is registered in ``conftest.py``
so future custom assertion helpers in this module get improved failure messages.
"""

from __future__ import annotations

import os
import sys

# ---------------------------------------------------------------------------
# Ensure ``src/`` is importable when running pytest without an editable install
# ---------------------------------------------------------------------------

_SDK_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _SDK_ROOT not in sys.path:
    sys.path.insert(0, _SDK_ROOT)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

TEST_API_KEY = "tg_test_key_abc123"
TEST_BASE_URL = "https://api.gravixlayer.ai"
VALID_UUID = "12345678-1234-5678-1234-567812345678"
AGENTS_BASE = f"{TEST_BASE_URL}/v1/agents"


# ---------------------------------------------------------------------------
# Sample API response factories (unit tests; no network I/O)
# ---------------------------------------------------------------------------


def make_runtime_response(**overrides):
    """Return a minimal valid runtime API response dict."""
    data = {
        "runtime_id": VALID_UUID,
        "status": "running",
        "template": "base-small",
        "template_id": "tmpl-001",
        "cloud": "gravix",
        "region": "us-central-1",
        "started_at": "2025-01-01T00:00:00Z",
        "timeout_at": None,
        "cpu_count": 2,
        "memory_mb": 512,
        "disk_size_mb": 4096,
        "metadata": {},
        "ended_at": None,
        "ip_address": "10.0.0.1",
        "ssh_enabled": False,
    }
    data.update(overrides)
    return data


def make_list_response(count=2):
    """Return a runtime list API response."""
    return {
        "runtimes": [make_runtime_response(runtime_id=f"{VALID_UUID[:-1]}{i}") for i in range(count)],
        "total": count,
    }


def make_metrics_response():
    return {
        "timestamp": "2025-01-01T00:00:00Z",
        "cpu_usage": 45.2,
        "memory_usage": 256.0,
        "memory_total": 512.0,
        "disk_read": 1024,
        "disk_write": 2048,
        "network_rx": 4096,
        "network_tx": 8192,
    }


def make_code_run_response(**overrides):
    data = {
        "results": [{"text": "Hello, World!", "html": "", "json": None}],
        "logs": {"stdout": ["Hello, World!"], "stderr": []},
        "error": None,
    }
    data.update(overrides)
    return data


def make_cmd_run_response(**overrides):
    data = {
        "stdout": "file1.txt\nfile2.py",
        "stderr": "",
        "exit_code": 0,
        "duration_ms": 42,
        "success": True,
        "error": None,
    }
    data.update(overrides)
    return data


def make_template_info(**overrides):
    data = {
        "id": "tmpl-001",
        "name": "base-small",
        "description": "Python 3.11 base template",
        "vcpu_count": 2,
        "memory_mb": 512,
        "disk_size_mb": 4096,
        "visibility": "public",
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-01T00:00:00Z",
        "cloud": "gravix",
        "region": "us-central-1",
    }
    data.update(overrides)
    return data


def make_build_response(**overrides):
    data = {
        "build_id": "build-001",
        "template_id": "tmpl-001",
        "status": "pending",
        "message": "Build queued",
    }
    data.update(overrides)
    return data


def make_build_status(status="completed", **overrides):
    data = {
        "build_id": "build-001",
        "template_id": "tmpl-001",
        "status": status,
        "phase": "completed" if status == "completed" else "building",
        "progress_percent": 100 if status == "completed" else 50,
        "error": None,
        "started_at": "2025-01-01T00:00:00Z",
        "completed_at": "2025-01-01T00:01:00Z" if status == "completed" else None,
    }
    data.update(overrides)
    return data


def make_network_policy_response(**overrides):
    """Return a minimal valid network policy API object."""
    data = {
        "id": VALID_UUID,
        "account_id": "acct-001",
        "project_id": "proj-001",
        "name": "openai-only",
        "egress_mode": "allowlist",
        "description": "Allow OpenAI HTTPS",
        "is_default": False,
        "is_system": False,
        "is_active": True,
        "rule_count": 1,
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-01T00:00:00Z",
    }
    data.update(overrides)
    return data


def make_network_policy_rule_response(**overrides):
    """Return a minimal valid network policy rule API object."""
    data = {
        "id": "87654321-4321-8765-4321-876543218765",
        "policy_id": VALID_UUID,
        "account_id": "acct-001",
        "destination": "api.openai.com",
        "port": 443,
        "protocol": "tcp",
        "description": None,
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-01T00:00:00Z",
    }
    data.update(overrides)
    return data


NP_BASE = f"{TEST_BASE_URL}/v1/network-policies"


def make_secret_provider_response(**overrides):
    """Return a minimal valid identity secret provider API object."""
    data = {
        "id": VALID_UUID,
        "account_id": "acct-001",
        "project_id": "proj-001",
        "name": "OpenAI",
        "provider_type": "api_key",
        "is_active": True,
        "is_system": False,
        "secret_count": 1,
        "secrets": [
            {
                "id": "87654321-4321-8765-4321-876543218765",
                "key": "OPENAI_API_KEY",
                "value_set": True,
                "masked": "••••••••",
                "created_at": "2025-01-01T00:00:00Z",
                "updated_at": "2025-01-01T00:00:00Z",
            }
        ],
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-01T00:00:00Z",
    }
    data.update(overrides)
    return data


def make_secret_info_response(**overrides):
    """Return a minimal masked secret API object."""
    data = {
        "id": "87654321-4321-8765-4321-876543218765",
        "key": "OPENAI_API_KEY",
        "value_set": True,
        "masked": "••••••••",
        "created_at": "2025-01-01T00:00:00Z",
        "updated_at": "2025-01-01T00:00:00Z",
    }
    data.update(overrides)
    return data


IDENTITY_BASE = f"{TEST_BASE_URL}/v1/identity"


DOMAINS_BASE = f"{TEST_BASE_URL}/v1/domains"


def make_domain_verification_response(**overrides):
    """Minimal valid domain verification API response."""
    data = {
        "id": VALID_UUID,
        "domain": "example.com",
        "state": "pending",
        "verification": {
            "type": "txt",
            "name": "_gravixlayer-verify.example.com",
            "value": "0123456789abcdef0123456789abcdef",
        },
        "verified_at": None,
        "last_checked_at": None,
        "last_seen_at": None,
        "created_at": "2027-01-05T00:00:00Z",
    }
    data.update(overrides)
    return data


def make_domain_route_response(**overrides):
    """Minimal valid domain route API response."""
    data = {
        "id": VALID_UUID,
        "hostname": "app.example.com",
        "state": "pending_dns",
        "target": {
            "kind": "web_service",
            "runtime_id": VALID_UUID,
            "port": 8080,
            "agent_id": None,
        },
        "region": "us-east-1",
        "dns": {
            "type": "cname",
            "name": "app.example.com",
            "value": "customers.gravixlayer.app",
        },
        "created_at": "2027-01-05T00:00:00Z",
    }
    data.update(overrides)
    return data
