"""Credential-safe client for the authenticated WB Insight Tool API Gateway."""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Mapping
from typing import Protocol, cast

import httpx

from wb_insight.agent.models import sanitize_mapping
from wb_insight.agent.tool_contracts import TOOL_CONTRACT_BY_NAME

DEFAULT_GATEWAY_URL_ENV = "WB_TOOL_API_GATEWAY_URL"
DEFAULT_GATEWAY_TOKEN_ENV = "WB_TOOL_API_BEARER_TOKEN"
_TRANSIENT_STATUS_CODES = {408, 425, 429, 502, 503, 504}
_SENSITIVE_TEXT = re.compile(
    r"(?i)(authorization|bearer|password|secret|token|credential)\s*[:=]\s*[^\s,;]+"
)


class GatewayClientError(RuntimeError):
    """Sanitized Tool API failure safe to surface to the orchestration layer."""


class GatewayTimeoutError(GatewayClientError):
    """The bounded Tool API request timed out."""


class HTTPClient(Protocol):
    """Minimal injectable transport implemented by ``httpx.Client``."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json: object | None,
        timeout: float,
    ) -> httpx.Response: ...


def redact_sensitive_text(value: str) -> str:
    """Redact common credential forms from defensive error handling."""

    return _SENSITIVE_TEXT.sub("[redacted]", value)


def environment_secret_provider(
    variable_name: str = DEFAULT_GATEWAY_TOKEN_ENV,
) -> Callable[[], str]:
    """Return a provider that reads an injected secret only when a request is sent."""

    def provide() -> str:
        token = os.getenv(variable_name)
        if not token:
            raise GatewayClientError("Tool API authentication is unavailable")
        return token

    return provide


class GatewayClient:
    """Bounded client that can call only current-run metadata and eight tools."""

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Callable[[], str],
        http_client: HTTPClient | None = None,
        timeout_seconds: float = 15.0,
        max_retries: int = 2,
    ) -> None:
        normalized = base_url.rstrip("/")
        if not normalized.startswith("https://"):
            raise ValueError("Tool API Gateway URL must use HTTPS")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if not 0 <= max_retries <= 3:
            raise ValueError("max_retries must be between zero and three")
        self._base_url = normalized
        self._token_provider = token_provider
        self._client = http_client or httpx.Client()
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries

    @classmethod
    def from_environment(
        cls,
        *,
        http_client: HTTPClient | None = None,
        timeout_seconds: float = 15.0,
        max_retries: int = 2,
    ) -> GatewayClient:
        """Build a client from runtime-injected, non-hard-coded configuration."""

        base_url = os.getenv(DEFAULT_GATEWAY_URL_ENV, "")
        if not base_url:
            raise GatewayClientError("Tool API Gateway configuration is unavailable")
        return cls(
            base_url=base_url,
            token_provider=environment_secret_provider(),
            http_client=http_client,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
        )

    def current_run(self) -> dict[str, object]:
        """Fetch active-run metadata outside the model's function allowlist."""

        return self._request("GET", "/v1/meta/current-run", payload=None)

    def invoke_tool(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
        """Invoke one allowlisted deterministic analytical tool."""

        contract = TOOL_CONTRACT_BY_NAME.get(name)
        if contract is None:
            raise GatewayClientError("The requested analytical tool is not allowed")
        return self._request("POST", contract.path, payload=dict(arguments))

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: object | None,
    ) -> dict[str, object]:
        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                token = self._token_provider()
                headers = {
                    "Accept": "application/json",
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                }
                try:
                    response = self._client.request(
                        method,
                        f"{self._base_url}{path}",
                        headers=headers,
                        json=payload,
                        timeout=self._timeout_seconds,
                    )
                finally:
                    headers.clear()
                    token = ""
            except (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError) as exc:
                last_error = exc
                if attempt < self._max_retries:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise GatewayClientError("Tool API transport failed after bounded retries") from exc
            except httpx.TimeoutException as exc:
                last_error = exc
                if attempt < self._max_retries:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise GatewayTimeoutError("Tool API request exceeded its timeout") from exc

            if response.status_code in _TRANSIENT_STATUS_CODES and attempt < self._max_retries:
                time.sleep(0.05 * (attempt + 1))
                continue
            if response.status_code >= 400:
                request_id = response.headers.get("X-Request-ID", "unknown")
                raise GatewayClientError(
                    f"Tool API rejected the request (status={response.status_code}, "
                    f"request_id={redact_sensitive_text(request_id)})"
                )
            return self._validated_envelope(response)

        raise GatewayClientError("Tool API request failed") from last_error  # pragma: no cover

    @staticmethod
    def _validated_envelope(response: httpx.Response) -> dict[str, object]:
        try:
            raw = response.json()
        except ValueError as exc:
            raise GatewayClientError("Tool API returned invalid JSON") from exc
        if not isinstance(raw, dict):
            raise GatewayClientError("Tool API returned an invalid response envelope")
        if not isinstance(raw.get("request_id"), str) or not isinstance(raw.get("data"), dict):
            raise GatewayClientError("Tool API returned an incomplete response envelope")
        sanitized = sanitize_mapping(raw)
        if not isinstance(sanitized, dict):  # pragma: no cover - guarded by raw type
            raise GatewayClientError("Tool API response sanitization failed")
        return cast(dict[str, object], sanitized)
