"""Serverless entry point for POST /v1/agent/respond."""

from __future__ import annotations

import json
import logging
import os
import traceback
from collections.abc import Callable, Mapping
from enum import StrEnum

import httpx
from pydantic import ValidationError

from wb_insight.agent.gateway_client import GatewayClient, GatewayClientError
from wb_insight.agent.models import AgentRequest
from wb_insight.agent.orchestrator import (
    MAX_MODEL_ROUNDS,
    MAX_TOOL_CALLS,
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
_LIVE_MODEL_ROUNDS = 4
_LIVE_TOOL_CALLS = 8


class HandlerConfigurationError(RuntimeError):
    """The function runtime is missing required non-secret configuration."""


class AgentValidationStage(StrEnum):
    """Safe request-processing stages used by validation diagnostics."""

    HANDLER_REQUEST = "handler_request"
    DETERMINISTIC_ROUTER = "deterministic_router"
    DETERMINISTIC_EXECUTOR_REQUEST = "deterministic_executor_request"
    EVIDENCE_LEDGER_CONVERSION = "evidence_ledger_conversion"
    FACTUAL_DRAFT = "factual_draft"
    AGENT_RESPONSE_VALIDATION = "agent_response_validation"


def _runtime_limit(name: str, *, default: int, maximum: int) -> int:
    """Read a bounded positive runtime limit without leaking environment state."""

    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise HandlerConfigurationError(f"{name} is invalid") from exc
    if not 1 <= value <= maximum:
        raise HandlerConfigurationError(f"{name} is outside the supported range")
    return value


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
        max_rounds=_runtime_limit(
            "MAX_MODEL_ROUNDS",
            default=_LIVE_MODEL_ROUNDS,
            maximum=MAX_MODEL_ROUNDS,
        ),
        max_tool_calls=_runtime_limit(
            "MAX_TOOL_CALLS",
            default=_LIVE_TOOL_CALLS,
            maximum=MAX_TOOL_CALLS,
        ),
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


def _safe_validation_details(
    exc: ValidationError | ValueError,
) -> tuple[AgentValidationStage, tuple[str, ...], tuple[str, ...]]:
    """Return stage, field paths, and Pydantic codes without rejected values."""

    frame_names = {frame.name for frame in traceback.extract_tb(exc.__traceback__)}
    if frame_names & {"extend_from_tool_result", "walk"}:
        stage = AgentValidationStage.EVIDENCE_LEDGER_CONVERSION
    elif frame_names & {"_arguments", "validate_tool_arguments"}:
        stage = AgentValidationStage.DETERMINISTIC_EXECUTOR_REQUEST
    elif frame_names & {"route_request", "_years"}:
        stage = AgentValidationStage.DETERMINISTIC_ROUTER
    elif "deterministic_evidence_draft" in frame_names:
        stage = AgentValidationStage.FACTUAL_DRAFT
    elif "_request_payload" in frame_names:
        stage = AgentValidationStage.HANDLER_REQUEST
    else:
        stage = AgentValidationStage.AGENT_RESPONSE_VALIDATION

    if isinstance(exc, ValidationError):
        errors = exc.errors(include_input=False, include_url=False)
        request_fields = set(AgentRequest.model_fields)
        roots = {str(error.get("loc", ("",))[0]) for error in errors if error.get("loc")}
        if stage is AgentValidationStage.AGENT_RESPONSE_VALIDATION and roots <= request_fields:
            stage = AgentValidationStage.HANDLER_REQUEST
        field_paths = tuple(
            ".".join(str(part) for part in error.get("loc", ())) or "$" for error in errors
        )
        error_codes = tuple(str(error.get("type") or "validation_error") for error in errors)
    else:
        field_paths = ("data",) if stage is AgentValidationStage.EVIDENCE_LEDGER_CONVERSION else ()
        error_codes = ("value_error",)
    return stage, field_paths, error_codes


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
    except (ValidationError, ValueError) as exc:
        stage, field_paths, error_codes = _safe_validation_details(exc)
        logger.error(
            "AGENT_VALIDATION_ERROR stage=%s error_type=%s field_paths=%s error_codes=%s",
            stage.value,
            type(exc).__name__,
            json.dumps(field_paths, separators=(",", ":")),
            json.dumps(error_codes, separators=(",", ":")),
        )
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
    except AgentModelError as exc:
        logger.error(
            "Agent model dependency failure type=%s trace=%s",
            type(exc).__name__,
            _safe_traceback(exc),
        )
        return _response(
            503,
            {
                "error": {
                    "code": "agent_model_unavailable",
                    "message": "The analytical agent is temporarily unavailable.",
                }
            },
        )
    except GatewayClientError as exc:
        logger.error(
            "Agent tool dependency failure type=%s trace=%s",
            type(exc).__name__,
            _safe_traceback(exc),
        )
        return _response(
            503,
            {
                "error": {
                    "code": "agent_tools_unavailable",
                    "message": "The analytical agent is temporarily unavailable.",
                }
            },
        )
    except HandlerConfigurationError as exc:
        logger.error(
            "Agent configuration failure type=%s trace=%s",
            type(exc).__name__,
            _safe_traceback(exc),
        )
        return _response(
            503,
            {
                "error": {
                    "code": "agent_configuration_unavailable",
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
