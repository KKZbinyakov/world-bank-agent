"""Serverless entry point for POST /v1/agent/respond."""

from __future__ import annotations

import json
import logging
import os
import traceback
from collections.abc import Callable, Mapping

import httpx
from pydantic import ValidationError

from wb_insight.agent.gateway_client import GatewayClient, GatewayClientError
from wb_insight.agent.models import AgentRequest
from wb_insight.agent.orchestrator import (
    AgentLimitError,
    AgentModelError,
    AgentOrchestrator,
    AgentProtocolError,
    ResponsesAPIClient,
    environment_model_uri,
)

logger = logging.getLogger(__name__)
_METADATA_TOKEN_URL = (
    "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
)
_orchestrator: AgentOrchestrator | None = None


class HandlerConfigurationError(RuntimeError):
    """The function runtime is missing required non-secret configuration."""


def _metadata_iam_token() -> str:
    """Fetch a short-lived IAM token from function metadata without logging it."""

    try:
        response = httpx.get(
            _METADATA_TOKEN_URL,
            headers={"Metadata-Flavor": "Google"},
            timeout=5.0,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HandlerConfigurationError("AI runtime identity is unavailable") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str):
        raise HandlerConfigurationError("AI runtime identity response is incomplete")
    return str(payload["access_token"])


def build_orchestrator_from_environment() -> AgentOrchestrator:
    """Build the production runtime from injected configuration and identities."""

    endpoint = os.getenv("YC_AI_RESPONSES_ENDPOINT")
    if not endpoint:
        raise HandlerConfigurationError("Responses API endpoint is not configured")
    return AgentOrchestrator(
        ai_client=ResponsesAPIClient(
            endpoint=endpoint,
            authorization_provider=_metadata_iam_token,
        ),
        gateway=GatewayClient.from_environment(),
        model_uri=environment_model_uri(),
    )


def configure_handler(orchestrator: AgentOrchestrator | None) -> None:
    """Inject an orchestrator for tests or reset warm-instance state."""

    global _orchestrator
    _orchestrator = orchestrator


def _response(status_code: int, payload: Mapping[str, object]) -> dict[str, object]:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
    }


def _request_payload(event: object) -> object:
    if not isinstance(event, Mapping):
        return event
    body = event.get("body")
    if body is None:
        return event
    if isinstance(body, str):
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise ValueError("request body is not valid JSON") from exc
    return body


def _safe_traceback(exc: BaseException) -> str:
    """Retain code locations without exception values or local variables."""

    frames = traceback.extract_tb(exc.__traceback__)
    return " | ".join(
        f"{os.path.basename(frame.filename)}:{frame.lineno}:{frame.name}" for frame in frames
    )


def handler(event: object, context: object) -> dict[str, object]:
    """Handle one Cloud Function request with sanitized public failures."""

    del context
    global _orchestrator
    try:
        request = AgentRequest.model_validate(_request_payload(event))
        if _orchestrator is None:
            _orchestrator = build_orchestrator_from_environment()
        result = _orchestrator.respond(request)
        return _response(200, result.model_dump(mode="json"))
    except (ValidationError, ValueError):
        return _response(
            400,
            {"error": {"code": "invalid_request", "message": "The request is invalid."}},
        )
    except (AgentLimitError, AgentProtocolError) as exc:
        logger.error(
            "Agent protocol failure type=%s trace=%s",
            type(exc).__name__,
            _safe_traceback(exc),
        )
        return _response(
            422,
            {
                "error": {
                    "code": "agent_request_rejected",
                    "message": "The analytical request could not be completed safely.",
                }
            },
        )
    except (AgentModelError, GatewayClientError, HandlerConfigurationError) as exc:
        logger.error(
            "Agent dependency failure type=%s trace=%s",
            type(exc).__name__,
            _safe_traceback(exc),
        )
        return _response(
            503,
            {
                "error": {
                    "code": "agent_unavailable",
                    "message": "The analytical agent is temporarily unavailable.",
                }
            },
        )
    except TimeoutError as exc:
        logger.error("Agent timeout trace=%s", _safe_traceback(exc))
        return _response(
            504,
            {"error": {"code": "agent_timeout", "message": "The analytical request timed out."}},
        )
    except Exception as exc:  # pragma: no cover - last-resort cloud boundary
        logger.error(
            "Unexpected agent failure type=%s trace=%s",
            type(exc).__name__,
            _safe_traceback(exc),
        )
        return _response(
            500,
            {"error": {"code": "internal_error", "message": "The request could not be completed."}},
        )


HandlerFactory = Callable[[], AgentOrchestrator]
