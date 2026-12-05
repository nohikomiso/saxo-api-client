"""Utils for Saxo OpenAPI Authentication.

Migrated from saxo-apy (https://github.com/nohikomiso/saxo-apy).
Original copyright (c) 2022 Gid van der Ven, MIT License.
Modifications (c) 2025 nohikomiso, MIT License.
"""

from datetime import UTC, datetime
from typing import Any, TypeVar
from urllib.parse import urlencode

from loguru import logger
from pydantic import AnyHttpUrl, TypeAdapter

from .models import HttpsUrl, OpenAPIAppConfig

T = TypeVar("T")


def parse_obj_as(type_: type, obj: Any) -> Any:
    """Pydantic v1 compatibility shim using TypeAdapter.validate_python."""
    try:
        adapter = TypeAdapter(type_)
        return adapter.validate_python(obj)
    except Exception as e:
        logger.error(f"parse_obj_as互換関数でのエラー: {e}")
        raise


def configure_logger(log_sink: str, log_level: str) -> None:
    """Set defaults for log config."""
    logger.add(
        log_sink,
        format=("{time:YYYY-MM-DD HH:mm:ss.SSS!UTC}Z {thread:12} {level:8} {module:15} {line:3} {function:25} {message}"),
        level=log_level,
        enqueue=True,
    )


def unix_seconds_to_datetime(timestamp: int) -> datetime:
    """Convert unix seconds to human-readable timestamp."""
    return datetime.fromtimestamp(timestamp, tz=UTC)


def _coerce_redirect_url(url: AnyHttpUrl | str) -> AnyHttpUrl:
    if isinstance(url, str):
        return parse_obj_as(AnyHttpUrl, url)
    return url


def _redirect_url_in_config(app_config: OpenAPIAppConfig, redirect_url: AnyHttpUrl) -> bool:
    return any(str(redirect_url) == str(configured) for configured in app_config.redirect_urls)


def validate_redirect_url(
    app_config: OpenAPIAppConfig,
    redirect_url: AnyHttpUrl | str | None,
    *,
    default: AnyHttpUrl | str | None = None,
) -> AnyHttpUrl:
    """Check if provided redirect URL for login is valid — or resolve a default.

    Fallback order when ``redirect_url`` is None:
    1. ``default`` argument
    2. ``app_config.default_redirect_url``
    3. first entry in ``app_config.redirect_urls``
    """
    if redirect_url is not None:
        resolved = _coerce_redirect_url(redirect_url)
        if not _redirect_url_in_config(app_config, resolved):
            available = [str(url) for url in app_config.redirect_urls]
            raise AssertionError(
                f"redirect url {resolved} not available in app config - see client.available_redirect_urls: {available}"
            )
        return resolved

    for candidate in (default, app_config.default_redirect_url):
        if candidate is not None:
            resolved = _coerce_redirect_url(candidate)
            if _redirect_url_in_config(app_config, resolved):
                logger.debug("defaulting redirect URL to configured default: %s", resolved)
                return resolved

    if not app_config.redirect_urls:
        raise ValueError("no redirect URLs in app config")

    fallback = app_config.redirect_urls[0]
    logger.debug("no redirect URL provided - defaulting to first in config: %s", fallback)
    return fallback


def construct_auth_url(app_config: OpenAPIAppConfig, redirect_url: AnyHttpUrl, state: str) -> HttpsUrl:
    """Parse app_config to generate auth URL."""
    auth_request_query_params = {
        "response_type": "code",
        "client_id": app_config.client_id,
        "state": state,
        "redirect_uri": str(redirect_url),
    }

    return parse_obj_as(
        HttpsUrl,
        str(app_config.auth_endpoint) + "?" + urlencode(auth_request_query_params),
    )
