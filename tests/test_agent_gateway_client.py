"""Credential-safety and transport tests for the Tool API Gateway client."""

from __future__ import annotations

from collections.abc import Mapping

import httpx
import pytest

from wb_insight.agent.gateway_client import (
    GatewayClient,
    GatewayClientError,
    GatewayTimeoutError,
)


class FakeHTTPClient:
    def __init__(self, responses: list[httpx.Response | Exception]) -> None:
        self.responses = responses
        self.calls: list[dict[str, object]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json: object | None,
        timeout: float,
    ) -> httpx.Response:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "json": json,
                "timeout": timeout,
            }
        )
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _success(**data: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "request_id": "req-1",
            "tool": "test",
            "elapsed_ms": 1.0,
            "data": data,
        },
    )


def test_gateway_adds_bearer_only_to_request_and_preserves_envelope() -> None:
    transport = FakeHTTPClient([_success(run_id="run-1", warnings=["partial"])])
    client = GatewayClient(
        base_url="https://gateway.example.test",
        token_provider=lambda: "test-secret-value",
        http_client=transport,
        max_retries=0,
    )

    result = client.current_run()

    assert result["request_id"] == "req-1"
    assert result["data"] == {"run_id": "run-1", "warnings": ["partial"]}
    assert transport.calls[0]["headers"] == {
        "Accept": "application/json",
        "Authorization": "Bearer test-secret-value",
        "Content-Type": "application/json",
    }
    assert "test-secret-value" not in repr(result)


def test_gateway_retries_only_bounded_transient_failures() -> None:
    transport = FakeHTTPClient([httpx.Response(503), _success(run_id="run-1")])
    client = GatewayClient(
        base_url="https://gateway.example.test",
        token_provider=lambda: "secret",
        http_client=transport,
        max_retries=1,
    )

    assert client.current_run()["data"] == {"run_id": "run-1"}
    assert len(transport.calls) == 2


def test_gateway_errors_never_include_response_body_or_credential() -> None:
    transport = FakeHTTPClient(
        [
            httpx.Response(
                403,
                headers={"X-Request-ID": "token=should-not-leak"},
                json={"error": {"message": "password=also-secret"}},
            )
        ]
    )
    client = GatewayClient(
        base_url="https://gateway.example.test",
        token_provider=lambda: "supplied-secret",
        http_client=transport,
        max_retries=0,
    )

    with pytest.raises(GatewayClientError) as caught:
        client.current_run()

    message = str(caught.value)
    assert "supplied-secret" not in message
    assert "should-not-leak" not in message
    assert "also-secret" not in message
    assert "[redacted]" in message


def test_gateway_sanitizes_defensive_secret_fields() -> None:
    transport = FakeHTTPClient(
        [_success(run_id="run-1", token="hidden", nested={"password": "hidden", "value": 1})]
    )
    client = GatewayClient(
        base_url="https://gateway.example.test",
        token_provider=lambda: "secret",
        http_client=transport,
        max_retries=0,
    )

    result = client.current_run()

    assert result["data"] == {"run_id": "run-1", "nested": {"value": 1}}


def test_gateway_rejects_non_https_and_unknown_tools() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        GatewayClient(base_url="http://gateway.test", token_provider=lambda: "secret")
    client = GatewayClient(
        base_url="https://gateway.test",
        token_provider=lambda: "secret",
        http_client=FakeHTTPClient([]),
    )
    with pytest.raises(GatewayClientError, match="not allowed"):
        client.invoke_tool("fetch_arbitrary_url", {"url": "https://example.test"})


def test_environment_configuration_is_required_and_read_at_request_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WB_TOOL_API_GATEWAY_URL", raising=False)
    with pytest.raises(GatewayClientError, match="configuration"):
        GatewayClient.from_environment()

    transport = FakeHTTPClient([_success(run_id="run-1")])
    monkeypatch.setenv("WB_TOOL_API_GATEWAY_URL", "https://gateway.example.test")
    monkeypatch.setenv("WB_TOOL_API_BEARER_TOKEN", "runtime-secret")
    client = GatewayClient.from_environment(http_client=transport, max_retries=0)

    assert client.current_run()["data"] == {"run_id": "run-1"}
    assert transport.calls[0]["headers"]["Authorization"] == "Bearer runtime-secret"


def test_transport_timeout_and_invalid_envelopes_are_sanitized() -> None:
    timeout_client = GatewayClient(
        base_url="https://gateway.example.test",
        token_provider=lambda: "secret",
        http_client=FakeHTTPClient([httpx.ReadTimeout("password=hidden")]),
        max_retries=0,
    )
    with pytest.raises(GatewayTimeoutError, match="exceeded"):
        timeout_client.current_run()

    invalid_json = GatewayClient(
        base_url="https://gateway.example.test",
        token_provider=lambda: "secret",
        http_client=FakeHTTPClient([httpx.Response(200, content=b"not-json")]),
        max_retries=0,
    )
    with pytest.raises(GatewayClientError, match="invalid JSON"):
        invalid_json.current_run()

    incomplete = GatewayClient(
        base_url="https://gateway.example.test",
        token_provider=lambda: "secret",
        http_client=FakeHTTPClient([httpx.Response(200, json={"request_id": "req-1"})]),
        max_retries=0,
    )
    with pytest.raises(GatewayClientError, match="incomplete"):
        incomplete.current_run()
