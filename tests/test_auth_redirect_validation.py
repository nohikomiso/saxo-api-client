"""Tests for OpenAPIAppConfig redirect URLs and DefaultRedirectUrl validation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from saxo_api_client.auth.client import SaxoAuthClient
from saxo_api_client.auth.utils import validate_redirect_url


@pytest.fixture
def lan_config_path(tmp_path: Path) -> Path:
    config = {
        "AppName": "test-app",
        "AppKey": "c9821647ef2242b59ca2b3d1283216b7",
        "AuthorizationEndpoint": "https://sim.logonvalidation.net/authorize",
        "TokenEndpoint": "https://sim.logonvalidation.net/token",
        "GrantType": "Code",
        "OpenApiBaseUrl": "https://gateway.saxobank.com/sim/openapi/",
        "RedirectUrls": [
            "http://192.168.1.155:12321/redirect",
            "http://192.168.1.155:12322/redirect",
        ],
        "DefaultRedirectUrl": "http://192.168.1.155:12322/redirect",
        "AppSecret": "c698bb976d9c44ee838d3d34f71f8faa",
    }
    path = tmp_path / "app_config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def test_validate_redirect_url_uses_app_config_default_without_localhost(lan_config_path: Path) -> None:
    client = SaxoAuthClient(app_config=str(lan_config_path))
    resolved = validate_redirect_url(client._app_config, None)
    assert str(resolved) == "http://192.168.1.155:12322/redirect"


def test_validate_redirect_url_explicit_default_overrides_config_default(lan_config_path: Path) -> None:
    client = SaxoAuthClient(app_config=str(lan_config_path))
    resolved = validate_redirect_url(
        client._app_config,
        None,
        default="http://192.168.1.155:12321/redirect",
    )
    assert str(resolved) == "http://192.168.1.155:12321/redirect"


def test_validate_redirect_url_rejects_unlisted_url(lan_config_path: Path) -> None:
    client = SaxoAuthClient(app_config=str(lan_config_path))
    with pytest.raises(AssertionError, match="not available in app config"):
        validate_redirect_url(client._app_config, "http://localhost:9999/cb")
