"""Saxo OpenAPI HTTP rate limiting — proactive waits and 429 retry policy.

Saxo returns ``X-RateLimit-{Dimension}-Remaining`` and ``-Reset`` on responses.
This module is the single place for parsing headers, choosing which dimension
limits the call, and how long to sleep before retrying.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from threading import Lock

logger = logging.getLogger(__name__)

# Dimensions we track once seen in headers (plus common Saxo defaults).
DEFAULT_DIMENSIONS = ("AppDay", "Session", "SessionOrders")

# Optimistic defaults until the first response refreshes headers.
DEFAULT_INITIAL_REMAINING: dict[str, int] = {
    "AppDay": 10_000_000,
    "Session": 120,
    "SessionOrders": 120,
}


@dataclass(frozen=True)
class RateLimitPolicy:
    """Tunable behavior for proactive throttling and 429 retries."""

    # Proactive: sleep when Remaining is at or below this (per dimension).
    proactive_thresholds: dict[str, int] = field(
        default_factory=lambda: {
            "AppDay": 1000,
            "Session": 1,
            "SessionOrders": 1,
        }
    )
    # When Session Remaining is low but above proactive threshold, add a small delay.
    session_low_remaining_threshold: int = 10
    session_low_remaining_delay_sec: float = 1.0

    max_429_retries: int = 5
    # 429: wait when Reset header is 0 (immediate bucket rollover).
    immediate_reset_wait_sec: float = 2.0
    # 429: add margin when Reset <= this many seconds.
    short_reset_margin_sec: float = 1.0
    short_reset_max_sec: int = 10
    # 429: cap wait when AppDay Reset is very large (seconds).
    appday_long_reset_cap_sec: float = 60.0
    appday_long_reset_min_sec: int = 300
    default_429_wait_sec: float = 60.0


@dataclass(frozen=True)
class RateLimitWaitDecision:
    wait_sec: float
    limiting_dimension: str
    reset_info: tuple[str, ...]
    reason: str


def dimension_from_remaining_header(header_name: str) -> str | None:
    prefix = "X-RateLimit-"
    suffix = "-Remaining"
    if header_name.startswith(prefix) and header_name.endswith(suffix):
        return header_name[len(prefix) : -len(suffix)]
    return None


def dimension_from_reset_header(header_name: str) -> str | None:
    prefix = "X-RateLimit-"
    suffix = "-Reset"
    if header_name.startswith(prefix) and header_name.endswith(suffix):
        return header_name[len(prefix) : -len(suffix)]
    return None


def parse_rate_limit_headers(headers: Mapping[str, str]) -> dict[str, dict[str, int]]:
    """Parse Remaining/Reset pairs from response headers."""
    out: dict[str, dict[str, int]] = {}
    for name, value in headers.items():
        dim = dimension_from_remaining_header(name)
        if dim is not None:
            out.setdefault(dim, {})["remaining"] = int(value)
    for name, value in headers.items():
        dim = dimension_from_reset_header(name)
        if dim is not None:
            out.setdefault(dim, {})["reset"] = int(value)
    return out


def detect_limiting_dimension(headers: Mapping[str, str], url: str) -> str:
    """Guess which rate-limit dimension caused HTTP 429."""
    remaining_counts: dict[str, int] = {}
    for header_name, header_value in headers.items():
        dim = dimension_from_remaining_header(header_name)
        if dim is not None:
            remaining_counts[dim] = int(header_value)

    exhausted_dimensions = [d for d, n in remaining_counts.items() if n == 0]

    if len(exhausted_dimensions) == 1:
        return exhausted_dimensions[0]

    if len(exhausted_dimensions) > 1:
        if "/orders" in url or "/trade/" in url:
            for dim in exhausted_dimensions:
                if any(keyword in dim.lower() for keyword in ("trade", "order", "post")):
                    return dim
            for dim in exhausted_dimensions:
                if "session" in dim.lower():
                    return dim
        else:
            for dim in exhausted_dimensions:
                if "session" in dim.lower():
                    return dim
        for dim in exhausted_dimensions:
            if dim != "AppDay":
                return dim
        return exhausted_dimensions[0]

    available_dimensions: list[str] = []
    for header_name in headers:
        dim = dimension_from_reset_header(header_name)
        if dim is not None:
            available_dimensions.append(dim)

    if "/orders" in url or "/trade/" in url:
        for dim in available_dimensions:
            if any(keyword in dim.lower() for keyword in ("trade", "order", "post")):
                return dim
        if "Session" in available_dimensions:
            return "Session"
    elif any(ep in url for ep in ("/positions", "/balances", "/portfolio")):
        if "Session" in available_dimensions:
            return "Session"

    for dim in available_dimensions:
        if dim != "AppDay":
            return dim
    if "AppDay" in available_dimensions:
        return "AppDay"
    return "Session"


def compute_429_wait(
    headers: Mapping[str, str],
    url: str,
    policy: RateLimitPolicy | None = None,
) -> RateLimitWaitDecision:
    """How long to sleep after HTTP 429 before retrying the same request."""
    policy = policy or RateLimitPolicy()
    limiting_dimension = detect_limiting_dimension(headers, url)

    wait_time = 0.0
    reset_info: list[str] = []
    display_dimension = limiting_dimension

    for header_name, header_value in headers.items():
        dim = dimension_from_reset_header(header_name)
        if dim is None:
            continue
        reset_time = int(header_value)
        reset_info.append(f"{dim}:{reset_time}s")

        if dim != limiting_dimension:
            continue

        if reset_time == 0:
            wait_time = policy.immediate_reset_wait_sec
            display_dimension = f"{dim} (immediate reset, {wait_time}s wait)"
        elif reset_time <= policy.short_reset_max_sec:
            wait_time = reset_time + policy.short_reset_margin_sec
            display_dimension = f"{dim} (short reset + margin)"
        elif dim == "AppDay" and reset_time > policy.appday_long_reset_min_sec:
            wait_time = policy.appday_long_reset_cap_sec
            display_dimension = "AppDay (capped long reset)"
        else:
            wait_time = float(reset_time)

    if wait_time == 0.0:
        if reset_info:
            all_reset_times: list[int] = []
            non_appday_times: list[int] = []
            for info in reset_info:
                dimension_name = info.split(":")[0]
                time_str = info.split(":")[1].rstrip("s")
                reset_time = int(time_str)
                all_reset_times.append(reset_time)
                if dimension_name != "AppDay":
                    non_appday_times.append(reset_time)

            if len(reset_info) == 1 and reset_info[0].startswith("AppDay:"):
                wait_time = policy.appday_long_reset_cap_sec
                display_dimension = "AppDay (fallback cap)"
            elif non_appday_times:
                wait_time = float(min(non_appday_times))
                display_dimension = "Unknown (minimum non-AppDay)"
            else:
                wait_time = float(min(all_reset_times))
                display_dimension = "Unknown (minimum)"
        else:
            wait_time = policy.default_429_wait_sec
            reset_info = [f"Default:{int(policy.default_429_wait_sec)}s"]
            display_dimension = "Default"

    return RateLimitWaitDecision(
        wait_sec=wait_time,
        limiting_dimension=display_dimension,
        reset_info=tuple(reset_info),
        reason="http_429",
    )


def rate_limit_headers_for_log(headers: Mapping[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for header_name, header_value in headers.items():
        lower = header_name.lower()
        if "rate" in lower or "limit" in lower:
            out[header_name] = header_value
    return out


class RateLimiter:
    """Thread-safe client-side throttle using Saxo rate-limit response headers."""

    def __init__(self, policy: RateLimitPolicy | None = None) -> None:
        self.policy = policy or RateLimitPolicy()
        self.limits: dict[str, dict[str, int]] = {
            dim: {"remaining": DEFAULT_INITIAL_REMAINING.get(dim, 10_000), "reset": 0}
            for dim in DEFAULT_DIMENSIONS
        }
        self.lock = Lock()

    def update_limits(self, headers: Mapping[str, str]) -> None:
        parsed = parse_rate_limit_headers(headers)
        with self.lock:
            for dimension, values in parsed.items():
                if dimension not in self.limits:
                    self.limits[dimension] = {"remaining": 10_000, "reset": 0}
                if "remaining" in values:
                    self.limits[dimension]["remaining"] = values["remaining"]
                if "reset" in values:
                    self.limits[dimension]["reset"] = values["reset"]

    def proactive_wait_seconds(self) -> tuple[float, str | None]:
        """Seconds to sleep before the next request (0 = send immediately)."""
        with self.lock:
            thresholds = self.policy.proactive_thresholds
            for dimension, limit_info in self.limits.items():
                remaining = limit_info["remaining"]
                threshold = thresholds.get(dimension, 1)
                if remaining <= threshold:
                    reset_time = limit_info["reset"]
                    if reset_time > 0:
                        return float(reset_time), dimension
                elif (
                    dimension == "Session"
                    and remaining <= self.policy.session_low_remaining_threshold
                ):
                    return self.policy.session_low_remaining_delay_sec, "Session (low remaining)"
        return 0.0, None

    def wait_if_needed(self) -> None:
        wait_sec, label = self.proactive_wait_seconds()
        if wait_sec <= 0:
            return
        logger.info(
            "Rate limit proactive wait for %s: %.1fs (policy thresholds)",
            label,
            wait_sec,
        )
        time.sleep(wait_sec)

    def plan_429_retry(self, headers: Mapping[str, str], url: str) -> RateLimitWaitDecision:
        return compute_429_wait(headers, url, self.policy)


def sleep_for_rate_limit(decision: RateLimitWaitDecision) -> None:
    logger.warning(
        "Rate limit exceeded (429) for dimension: %s. Reset times: %s. Waiting %.1f seconds",
        decision.limiting_dimension,
        ", ".join(decision.reset_info),
        decision.wait_sec,
    )
    time.sleep(decision.wait_sec)
