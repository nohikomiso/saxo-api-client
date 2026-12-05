"""Exceptions and Saxo OpenAPI error / response classification helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class StreamTerminated(Exception):
    """StreamTerminated."""


class OpenAPIError(Exception):
    """Generic error class.

    In case of HTTP response codes >= 400 this class can be used
    to raise an exception representing that error.
    """

    def __init__(self, code: int, reason: str, content: str | None = None) -> None:
        """Instantiate an OpenAPIError.

        Parameters
        ----------
        code : int (required)
            the HTTP-code of the response

        reason : str (required)
            the reason of the exceptions

        content : str (optional)
            the content
        """
        self.code = code
        self.reason = reason
        self.content = content

        message = f"HTTP error: {code}, reason: {reason}"
        # if error content is returned, include in exception
        if self.content:
            message += f", errorcontent: {content}"

        super().__init__(message)


def is_order_not_found_error(exc: BaseException) -> bool:
    """True when DELETE/PATCH on an order returns 404 OrderNotFound (terminal)."""
    if not isinstance(exc, OpenAPIError):
        return False
    if int(getattr(exc, "code", 0) or 0) != 404:
        return False
    content = str(getattr(exc, "content", "") or "")
    return not content or "OrderNotFound" in content or "NotFound" in content


def is_position_already_closed_error(exc: BaseException) -> tuple[bool, str]:
    """True when exception indicates the target position is already closed or missing."""
    if isinstance(exc, OpenAPIError):
        code = int(getattr(exc, "code", 0) or 0)
        content = str(getattr(exc, "content", "") or "")
        msg = str(exc)
        if "OrderRelatedPositionIsClosed" in content or "OrderRelatedPositionIsClosed" in msg:
            return True, "OrderRelatedPositionIsClosed"
        if code in (400, 404) and ("PositionNotFound" in content or "position not found" in content.lower()):
            return True, "PositionNotFound"
        if code == 400 and ("IllegalRequest" in content or "IllegalRequest" in msg):
            return True, "IllegalRequest"
    if isinstance(exc, ValueError):
        msg = str(exc)
        if "not found among open positions" in msg:
            return True, "not_found_among_open_positions"
        if "is not ForceOpen" in msg:
            return True, "not_force_open"
    return False, ""


def is_illegal_instrument_error(exc: BaseException) -> bool:
    """True when Saxo rejects an instrument subscription with IllegalInstrumentId / 404."""
    text = str(exc)
    if "IllegalInstrumentId" in text:
        return True
    if isinstance(exc, OpenAPIError):
        content = str(getattr(exc, "content", "") or "")
        if "IllegalInstrumentId" in content:
            return True
        if int(getattr(exc, "code", 0) or 0) == 404 and "Instrument not found" in (content + text):
            return True
    return False


def is_wrong_side_of_market_message(message: str | None) -> bool:
    """True when error text indicates Stop/Limit price sits on the wrong side of market."""
    if not message:
        return False
    lower = message.lower()
    return "onwrongsideofmarket" in lower or "wrong side of market" in lower or "wrongsideofmarket" in lower


def is_position_not_closeable_message(message: str | None) -> bool:
    """True when error text indicates CanBeClosed=false."""
    if not message:
        return False
    lower = message.lower()
    return "canbeclosed" in lower and "false" in lower


def is_not_tradeable_message(message: str | None) -> bool:
    """True when error text indicates NotTradeable / NoAccess."""
    if not message:
        return False
    lower = message.lower()
    return "nottradeable" in lower or "not tradeable" in lower or "noaccess" in lower


def extract_order_id_from_response(resp: Mapping[str, Any] | None) -> str:
    """Extract OrderId from top-level response or first nested Orders[] element."""
    if not isinstance(resp, Mapping):
        return ""
    top = str(resp.get("OrderId") or "").strip()
    if top:
        return top
    orders = resp.get("Orders")
    if not isinstance(orders, list):
        return ""
    for row in orders:
        if isinstance(row, Mapping):
            nested = str(row.get("OrderId") or "").strip()
            if nested:
                return nested
    return ""

