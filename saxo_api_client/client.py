"""SAXO API wrapper for SAXO Bank OpenAPI."""

import json
import logging
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import requests  # type: ignore

from .environment import TRADING_ENVIRONMENTS, resolve_api_environment
from .exceptions import OpenAPIError
from .rate_limit import RateLimiter, rate_limit_headers_for_log, sleep_for_rate_limit
from .trace import ApiTraceWriter, resolve_trace_writer

ITER_LINES_CHUNKSIZE = 60

DEFAULT_HEADERS = {"Accept-Encoding": "gzip, deflate"}
DEFAULT_CONNECT_TIMEOUT_S = 10.0
DEFAULT_READ_TIMEOUT_S = 30.0
DEFAULT_HTTP_TIMEOUT: tuple[float, float] = (DEFAULT_CONNECT_TIMEOUT_S, DEFAULT_READ_TIMEOUT_S)
DEFAULT_IDLE_RESET_S = 90.0

logger = logging.getLogger(__name__)


class IdleResettingSession(requests.Session):
    """requests.Session that drops pooled connections after long idle or transport errors.

    VM pause / NAT idle timeout leaves half-open keep-alive sockets; reusing them blocks
    until the read timeout. Closing the adapters forces a fresh TCP/TLS connect.
    """

    def __init__(
        self,
        *,
        idle_reset_s: float = DEFAULT_IDLE_RESET_S,
        default_timeout: float | tuple[float, float] = DEFAULT_HTTP_TIMEOUT,
        clock: Any = None,
    ) -> None:
        super().__init__()
        self.idle_reset_s = float(idle_reset_s)
        self.default_timeout = default_timeout
        self._clock = clock or time.monotonic
        self._last_used: float | None = None
        self.reset_count = 0

    def _reset_pool(self, reason: str) -> None:
        self.reset_count += 1
        logger.info("saxo http pool reset reason=%s count=%s", reason, self.reset_count)
        for adapter in self.adapters.values():
            adapter.close()

    def request(self, method: str | bytes, url: str | bytes, *args: Any, **kwargs: Any) -> requests.Response:
        now = self._clock()
        if self._last_used is not None and self.idle_reset_s > 0 and (now - self._last_used) >= self.idle_reset_s:
            self._reset_pool(f"idle>={self.idle_reset_s:.0f}s")
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self.default_timeout
        try:
            return super().request(method, url, *args, **kwargs)
        except (requests.ConnectionError, requests.Timeout):
            self._reset_pool("transport_error")
            raise
        finally:
            self._last_used = self._clock()


def is_idempotent_price_subscription_conflict(status_code: int, url: str, body_text: str) -> bool:
    """価格ストリーミング REST 購読で ReferenceId 重複による 400 か（呼び出し側で冪等扱いする想定）。"""
    if status_code != 400:
        return False
    if "prices/subscriptions" not in url:
        return False
    lower = body_text.lower()
    return "already in use" in lower or ("subscription key" in lower and "reference id" in lower)


def mk_endpoint(endpoint: Any, env: str, ep_type: str) -> str:
    base = TRADING_ENVIRONMENTS[env][ep_type]
    # endpointがインスタンスなら.urlまたは.URL属性を使う。なければstr(endpoint)でパス扱い
    if hasattr(endpoint, "url"):
        path = endpoint.url
    elif hasattr(endpoint, "URL"):
        path = endpoint.URL
    else:
        path = str(endpoint)
    if env == "simulation":
        return f"{base}/sim/{path.lstrip('/')}"
    else:
        return f"{base}/{path.lstrip('/')}"


class API:
    r"""API - class to handle APIRequests objects to access API endpoints."""

    def __init__(
        self,
        access_token: str | None = None,
        environment: str | None = None,
        headers: dict[str, str] | None = None,
        request_params: dict[str, Any] | None = None,
        trace_dir: str | Path | None = None,
        trace_enabled: bool | None = None,
        auth_client: Any | None = None,
        base_uri: str | None = None,
        *,
        timeout: float | tuple[float, float] | None = None,
        idle_reset_seconds: float | None = None,
    ) -> None:
        """Instantiate an API-client instance of saxo_api_client API wrapper.

        Parameters
        ----------
        access_token : string
            Provide a valid access token. Optional if auth_client is provided.

        auth_client : SaxoAuthClient (optional)
            Provide an authenticated SaxoAuthClient instance. If provided, the API
            will dynamically fetch the latest access_token from this client.
            When ``environment`` is omitted, LIVE/SIM is inferred from ``app_config``.

        environment : str, optional
            ``simulation`` (default when not inferable) or ``live``.
            Omit only when ``auth_client``, ``base_uri``, or token filename hints apply.

        base_uri : str, optional
            OAuth token ``base_uri`` field. Used to infer environment when
            ``environment`` is omitted and ``auth_client`` is not provided.

        headers : dict (optional)
            Provide request headers to be set for a request.

        .. note::

            ``access_token`` alone without ``environment`` / ``base_uri`` / ``auth_client``
            uses the **simulation** gateway. Live tokens then return 401 — pass
            ``environment=\"live\"`` or use :meth:`SaxoClient.from_token_file`.

        request_params : (optional)
            parameters to be passed to the request. This can be used to apply
            for instance a timeout value:

               request_params={"timeout": 0.1}

            See specs of the requests module for full details of possible
            parameters.

        trace_dir : str or Path, optional
            Directory root for API exchange traces (e.g. ``api_traces``).
            When set, tracing is enabled unless ``trace_enabled=False``.

        trace_enabled : bool, optional
            Force trace on/off. When ``None``, uses environment variable
            ``SAXO_OPENAPI_TRACE`` (1/true/yes/on).

        .. warning::
            parameters belonging to a request need to be set on the
            requestinstance and are NOT passed via the client.

        """
        resolved_environment = resolve_api_environment(
            explicit=environment,
            auth_client=auth_client,
            base_uri=base_uri,
        )
        logger.info("setting up API-client for environment %s", resolved_environment)
        try:
            TRADING_ENVIRONMENTS[resolved_environment]
        except KeyError as e:
            logger.error("unkown environment %s", resolved_environment)
            raise KeyError(f"Unknown environment: {resolved_environment}") from e
        else:
            self.environment = resolved_environment

        self.access_token = access_token
        self.auth_client = auth_client

        if not self.access_token and not self.auth_client:
            raise ValueError("Either 'access_token' or 'auth_client' must be provided.")

        params_copy: dict[str, Any] = dict(request_params) if request_params else {}
        resolved_timeout = timeout if timeout is not None else params_copy.get("timeout", DEFAULT_HTTP_TIMEOUT)
        params_copy.setdefault("timeout", resolved_timeout)
        idle_reset_s = idle_reset_seconds if idle_reset_seconds is not None else DEFAULT_IDLE_RESET_S

        self.client: requests.Session = IdleResettingSession(
            idle_reset_s=idle_reset_s,
            default_timeout=resolved_timeout,
        )
        self.client.stream = False
        self._request_params = params_copy
        self.rate_limiter = RateLimiter()

        # initial personal token authentication (if auth_client is provided, this will be dynamically updated in __request)
        if self.access_token:
            self.client.headers["Authorization"] = "Bearer " + self.access_token
        elif self.auth_client and getattr(self.auth_client, "logged_in", False):
            self.client.headers["Authorization"] = "Bearer " + self.auth_client.access_token

        self.client.headers.update(DEFAULT_HEADERS)
        if headers:
            self.client.headers.update(headers)
            logger.info("applying headers %s", ",".join(headers.keys()))

        self._trace_writer: ApiTraceWriter | None = resolve_trace_writer(trace_dir, trace_enabled)

    @property
    def request_params(self) -> dict[str, Any]:
        """request_params property."""
        return self._request_params

    def __request(
        self,
        method: str,
        url: str,
        request_args: dict[str, Any],
        headers: dict[str, str] | None = None,
        stream: bool = False,
        retry_on_rate_limit: bool = True,
    ) -> requests.Response:
        """__request.

        make the actual request. This method is called by the
        request method in case of 'regular' API-calls. Or indirectly by
        the __stream_request method if it concerns a 'streaming' call.
        """
        func = getattr(self.client, method)
        headers = headers if headers else {}
        response: requests.Response

        if getattr(self, "auth_client", None) and getattr(self.auth_client, "logged_in", False):
            self.client.headers["Authorization"] = "Bearer " + self.auth_client.access_token

        max_429_retries = self.rate_limiter.policy.max_429_retries
        attempt = 0
        while True:
            self.rate_limiter.wait_if_needed()
            logger.info("performing (%s) request %s", method, url)
            try:
                response = func(url, stream=stream, headers=headers, **request_args)
                self.rate_limiter.update_limits(response.headers)
            except requests.RequestException as err:
                logger.error("request %s failed [%s]", url, err)
                raise err

            if response.status_code != 429:
                break
            if not retry_on_rate_limit:
                break

            if attempt >= max_429_retries:
                logger.error(
                    "Rate limit (429) persists after %d retries for %s",
                    max_429_retries,
                    url,
                )
                break

            logger.warning(
                "Rate limit exceeded (429). Headers: %s",
                rate_limit_headers_for_log(response.headers),
            )
            decision = self.rate_limiter.plan_429_retry(response.headers, url)
            sleep_for_rate_limit(decision)
            attempt += 1

        # Handle other error responses
        if response.status_code >= 400:
            body_text = response.content.decode("utf-8")
            if is_idempotent_price_subscription_conflict(response.status_code, url, body_text):
                logger.info(
                    "[SaxoAPI] idempotent_subscription_conflict %s [%d] (caller may treat as success)",
                    url,
                    response.status_code,
                )
            else:
                logger.error(
                    "request %s failed [%d,%s]",
                    url,
                    response.status_code,
                    body_text,
                )
            raise OpenAPIError(response.status_code, response.reason, body_text)
        return response

    def __stream_request(
        self,
        method: str,
        url: str,
        request_args: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> Iterator[Any]:
        """__stream_request.

        make a 'stream' request. This method is called by
        the 'request' method after it has determined which
        call applies: regular or streaming.
        """
        headers = headers if headers else {}
        response = self.__request(method, url, request_args, headers=headers, stream=True)
        lines = response.iter_lines(ITER_LINES_CHUNKSIZE)
        for line in lines:
            if line:
                data = json.loads(line.decode("utf-8"))
                yield data

    def request(self, endpoint: Any, *, retry_on_rate_limit: bool = True) -> Any:
        """Perform a request for the APIRequest instance 'endpoint'.

        Parameters
        ----------
        endpoint : APIRequest
            The endpoint parameter contains an instance of an APIRequest
            containing the endpoint, method and optionally other parameters
            or body data.
        retry_on_rate_limit : bool
            When False, HTTP 429 raises immediately (no sleep/retry). ENS fill
            lookup uses this so OMS slices are not blocked for tens of seconds.

        Raises
        ------
            OpenAPIError in case of HTTP response code >= 400
        """
        method = endpoint.method
        method = method.lower()
        params = None
        try:
            params = endpoint.params
        except AttributeError:
            # request does not have params
            params = {}

        headers = {}
        if hasattr(endpoint, "HEADERS"):
            headers = endpoint.HEADERS

        request_args = {}

        if method in ["get", "delete", "patch"]:
            request_args["params"] = params

        if hasattr(endpoint, "data") and endpoint.data:
            if hasattr(endpoint, "RequestModel") and endpoint.RequestModel is not None:
                # Validate and serialize with Pydantic FlexModel (Layer 1) before sending
                validated_model = endpoint.RequestModel.model_validate(endpoint.data)
                request_args["json"] = validated_model.model_dump(by_alias=True, exclude_none=True)
            else:
                request_args["json"] = endpoint.data

        # if any parameter for request then merge them
        request_args.update(self._request_params)

        # which API to access ?
        if not (hasattr(endpoint, "STREAM") and endpoint.STREAM is True):
            url = mk_endpoint(endpoint, self.environment, "api")
            pending = None
            if self._trace_writer is not None:
                pending = self._trace_writer.begin(endpoint, method=method, url=url, request_args=request_args)

            started = time.perf_counter()
            try:
                response = self.__request(
                    method, url, request_args, headers=headers, retry_on_rate_limit=retry_on_rate_limit
                )
                if hasattr(endpoint, "RESPONSE_DATA") and endpoint.RESPONSE_DATA is None:
                    content = None

                elif not (hasattr(endpoint, "RESPONSE_DATA") and endpoint.RESPONSE_DATA == "text"):
                    # if not explicitely set to 'text' asume JSON
                    if hasattr(endpoint, "ResponseModel") and endpoint.ResponseModel is not None:
                        # 💡 ResponseModel がある場合は、JSON文字列から直接Pydanticモデルにパース（高速）
                        content = endpoint.ResponseModel.model_validate_json(response.content)
                    else:
                        # 後方互換性：Pydantic未対応のエンドポイントはdictを返す
                        content = response.content.decode("utf-8")
                        content = json.loads(content)

                else:
                    content = response.content.decode("utf-8")

                if pending is not None and self._trace_writer is not None:
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    self._trace_writer.write_success(
                        pending,
                        status_code=response.status_code,
                        response_headers=response.headers,
                        body=content,
                        duration_ms=elapsed_ms,
                    )

                # update endpoint
                endpoint.response = content
                endpoint.status_code = response.status_code

                return content
            except OpenAPIError as err:
                if pending is not None and self._trace_writer is not None:
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    self._trace_writer.write_openapi_error(pending, exc=err, duration_ms=elapsed_ms)
                raise
            except requests.RequestException as err:
                if pending is not None and self._trace_writer is not None:
                    elapsed_ms = (time.perf_counter() - started) * 1000.0
                    self._trace_writer.write_request_exception(pending, exc=err, duration_ms=elapsed_ms)
                raise

        else:
            url = mk_endpoint(endpoint, self.environment, "stream")
            if self._trace_writer is not None:
                self._trace_writer.write_stream_skipped(endpoint, url=url, method=method)
            endpoint.response = self.__stream_request(method, url, request_args, headers=headers)
            return endpoint.response

    def update_access_token(self, new_token: str) -> bool:
        """アクセストークンを更新し、HTTPヘッダーを更新する

        Args:
            new_token: 新しいアクセストークン

        Returns:
            bool: 更新成功かどうか
        """
        try:
            self.access_token = new_token
            self.client.headers["Authorization"] = "Bearer " + new_token
            logger.info("Access token updated successfully")
            return True
        except Exception as e:
            logger.error(f"Failed to update access token: {e}")
            return False

    def get_token_info(self) -> dict:
        """現在のトークン情報を返却する

        Returns:
            dict: トークン情報（期限等）
        """
        try:
            # JWT トークンをデコードして期限情報を取得
            import base64
            import json
            from datetime import datetime

            if not hasattr(self, "access_token") or not self.access_token:
                return {"valid": False, "error": "No access token available"}

            # JWTの構造: header.payload.signature
            token_parts = self.access_token.split(".")
            if len(token_parts) != 3:
                return {"valid": False, "error": "Invalid token format"}

            # payloadをデコード（padding調整）
            payload = token_parts[1]
            padding = 4 - len(payload) % 4
            if padding != 4:
                payload += "=" * padding

            decoded_payload = base64.urlsafe_b64decode(payload)
            claims = json.loads(decoded_payload.decode("utf-8"))

            current_time = int(time.time())
            exp_time = int(claims.get("exp", 0))

            return {
                "valid": current_time < exp_time,
                "expires_at": exp_time,
                "expires_at_readable": datetime.fromtimestamp(exp_time).strftime("%Y-%m-%d %H:%M:%S"),
                "time_to_expiry": max(0, exp_time - current_time),
                "client_key": claims.get("cid"),
                "session_id": claims.get("sid"),
            }
        except Exception as e:
            logger.error(f"Failed to get token info: {e}")
            return {"valid": False, "error": str(e)}

    def reauthorize_streaming_context_with_status(self, context_id: str) -> tuple[bool, int | None]:
        """WebSocketストリーミング接続の再認証を実行する（HTTPステータス付き）。

        Args:
            context_id: WebSocketのコンテキストID

        Returns:
            tuple[bool, int | None]: (再認証成功かどうか, HTTPステータスコード)
        """
        try:
            logger.info(f"Attempting to reauthorize streaming context: {context_id}")

            # ベースURLの構築 (再認証のPUTリクエストはストリーミングサーバーではなくAPIゲートウェイへ送る)
            base_url = TRADING_ENVIRONMENTS[self.environment]["api"]
            path = "streamingws/authorize"

            url = (
                f"{base_url}/sim/openapi/{path}?contextid={context_id}"
                if self.environment == "simulation"
                else f"{base_url}/openapi/{path}?contextid={context_id}"
            )

            headers = {
                "Authorization": f"Bearer {self.access_token}",
                "Content-Type": "application/json",
            }

            response = requests.put(url, headers=headers, timeout=10)

            if response.status_code == 202:
                logger.info(f"Successfully reauthorized streaming context: {context_id}")
                return True, response.status_code

            logger.error(f"Failed to reauthorize streaming context. Status: {response.status_code}, Response: {response.text}")
            return False, response.status_code

        except Exception as e:
            logger.error(f"Error during streaming context reauthorization: {e}")
            return False, None

    def reauthorize_streaming_context(self, context_id: str) -> bool:
        """WebSocketストリーミング接続の再認証を実行する。

        既存互換のため bool だけを返すラッパー。
        """
        ok, _ = self.reauthorize_streaming_context_with_status(context_id)
        return ok
