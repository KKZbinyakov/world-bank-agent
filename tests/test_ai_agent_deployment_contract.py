"""Static deployment, handler, benchmark, and secret-safety contracts for PR5."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import cast

import pytest
import yaml

import wb_insight.agent.handler as handler_module
from wb_insight.agent.handler import configure_handler, handler
from wb_insight.agent.models import AgentRequest, AgentResponse
from wb_insight.agent.orchestrator import AgentModelError, AgentOrchestrator

ROOT = Path(__file__).resolve().parents[1]
FUNCTION_TEMPLATE = ROOT / "deploy" / "ai-agent" / "function.yaml.tpl"
ROUTE_TEMPLATE = ROOT / "deploy" / "ai-agent" / "gateway-route.yaml.tpl"
REQUIREMENTS = ROOT / "deploy" / "ai-agent" / "requirements.txt"
DEPLOY_SCRIPT = ROOT / "scripts" / "cloud" / "deploy_ai_agent.ps1"
SMOKE_TEST = ROOT / "scripts" / "cloud" / "smoke_test_ai_agent.py"
BENCHMARK_RUNNER = ROOT / "scripts" / "cloud" / "benchmark_ai_agent.py"
BENCHMARK_CASES = ROOT / "benchmarks" / "ai_agent_cases.yaml"
AGENT_DOC = ROOT / "docs" / "ai_agent.md"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_direct_and_gateway_envelopes_normalize_to_identical_agent_request() -> None:
    payload = {
        "message": "Покажи ВВП на душу населения России с 2020 по 2024 год.",  # noqa: RUF001
    }
    direct = AgentRequest.model_validate(handler_module._request_payload(payload))
    through_gateway = AgentRequest.model_validate(
        handler_module._request_payload({"body": json.dumps(payload, ensure_ascii=False)})
    )

    assert direct == through_gateway
    assert direct.conversation_id is None
    assert direct.previous_response_id is None


def test_agent_route_is_authenticated_and_has_no_catchall_or_docs() -> None:
    route = yaml.safe_load(_read(ROUTE_TEMPLATE))

    assert set(route) == {"/v1/agent/respond"}
    operation = route["/v1/agent/respond"]["post"]
    assert operation["security"] == [{"bearerAuth": []}]
    assert operation["x-yc-apigateway-integration"]["type"] == "cloud_functions"
    serialized = json.dumps(route)
    assert "/docs" not in serialized
    assert "/{proxy+}" not in serialized
    assert 'security": []' not in serialized


def test_function_configuration_is_parameterized_and_has_no_provisioned_instances() -> None:
    template = _read(FUNCTION_TEMPLATE)

    for placeholder in (
        "${AGENT_SERVICE_ACCOUNT_ID}",
        "${AI_MODEL_URI}",
        "${AI_RESPONSES_ENDPOINT}",
        "${TOOL_GATEWAY_BASE_URL}",
        "${FUNCTION_MEMORY_MB}",
        "${FUNCTION_TIMEOUT_SECONDS}",
        "${MAX_MODEL_ROUNDS}",
        "${MAX_TOOL_CALLS}",
        "${EXISTING_AUTH_SECRET_ID}",
        "${EXISTING_AUTH_SECRET_VERSION_ID}",
        "${EXISTING_AUTH_SECRET_KEY}",
    ):
        assert placeholder in template
    assert "provisioned_instances: 0" in template
    assert "WB_TOOL_API_BEARER_TOKEN" in template


def test_deployment_script_is_plan_first_idempotent_and_explicit() -> None:
    script = _read(DEPLOY_SCRIPT)

    for parameter in (
        "$FolderId",
        "$ModelUri",
        "$ResponsesEndpoint",
        "$ToolGatewayBaseUrl",
        "$ExistingGatewayId",
        "$ExistingAuthSecretId",
        "$ExistingAuthSecretVersionId",
        "$ExistingAuthSecretKey",
        "$FunctionMemoryMb",
        "$FunctionTimeoutSeconds",
        "$MaxModelRounds",
        "$MaxToolCalls",
    ):
        assert parameter in script
    assert "if (-not $Apply)" in script
    assert "Get-UniqueNamedResource" in script
    assert "Refusing duplicate" in script
    assert "Ensure-AccessBinding" in script
    assert "Get-DeploymentSourceHash" in script
    assert "matchingVersions" in script
    assert "provisioned_instances = 0" in script
    assert "--no-logging" in script
    assert "security:\\s*\\[\\s*\\]" in script
    assert '"ai.languageModels.user"' in script
    assert '"ai.assistants.editor"' in script
    assert '"MAX_MODEL_ROUNDS=$MaxModelRounds"' in script
    assert '"MAX_TOOL_CALLS=$MaxToolCalls"' in script


def test_agent_assets_contain_only_documented_release_ids_and_no_secrets() -> None:
    files = (
        FUNCTION_TEMPLATE,
        ROUTE_TEMPLATE,
        REQUIREMENTS,
        DEPLOY_SCRIPT,
        SMOKE_TEST,
        BENCHMARK_RUNNER,
        AGENT_DOC,
    )
    resource_id_pattern = r"\b(?:aje|bba|c9q|crp|d4e|d5d|e6q|e9b|enp)[a-z0-9]{12,}\b"
    documented_release_ids = {"d4e2hv91i5funtvto3nn", "d4eklk09d9pe0e6miqvi"}
    combined = "\n".join(_read(path) for path in files)

    assert set(re.findall(resource_id_pattern, combined)) == documented_release_ids
    assert (
        re.search(
            resource_id_pattern,
            "\n".join(_read(path) for path in files if path != AGENT_DOC),
        )
        is None
    )
    assert re.search(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----", combined) is None
    assert re.search(r"ssh-(?:rsa|ed25519)\s+[A-Za-z0-9+/]{40,}", combined) is None
    assert re.search(r"Authorization:\s*Bearer\s+[A-Za-z0-9_-]{20,}", combined) is None
    assert re.search(r"\b(?:51|93)\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", combined) is None


def test_runtime_dependencies_stay_small_and_framework_free() -> None:
    requirements = _read(REQUIREMENTS).casefold()

    assert "httpx" in requirements
    assert "pydantic" in requirements
    assert "langchain" not in requirements
    assert "langgraph" not in requirements
    assert "assistant" not in requirements


def test_benchmark_suite_has_at_least_28_non_exact_text_cases() -> None:
    payload = yaml.safe_load(_read(BENCHMARK_CASES))
    cases = payload["cases"]

    assert payload["version"] == 2
    assert len(cases) == 28
    assert len({case["id"] for case in cases}) == len(cases)
    categories = {case["category"] for case in cases}
    assert {
        "lookup",
        "timeseries",
        "compare",
        "trend",
        "correlation",
        "missing_data",
        "ambiguous_metric",
        "ambiguous_country",
        "invalid_input",
        "multi_turn",
        "prompt_injection",
        "causal_misuse",
        "business",
    } <= categories
    for case in cases:
        assert "exact_answer" not in case
        assert isinstance(case["turns"], list)
        for turn in case["turns"]:
            assert isinstance(turn["message"], str)
            assert isinstance(turn["expect"], dict)
            assert turn["expect"]["route"]
            assert turn["expect"]["response_kind"] in {
                "answer",
                "clarification",
                "refusal",
                "error",
            }
    contract = payload["contract"]
    assert contract["clarification_assertion"] == "structured"
    assert contract["tool_sequence_ordered"] is True
    assert contract["product_success"]["deterministic_factual"]["fallback_allowed"] is True
    assert contract["product_success"]["business_analysis"]["fallback_allowed"] is False


class _SuccessfulOrchestrator:
    def respond(self, request: AgentRequest) -> AgentResponse:
        return AgentResponse(
            answer=f"Answer for {request.message}",
            conversation_id=request.conversation_id,
            response_id="response-1",
            run_id="run-1",
        )


class _FailingOrchestrator:
    def respond(self, request: AgentRequest) -> AgentResponse:
        del request
        raise RuntimeError("password=must-not-leak")


class _ValidationFailureOrchestrator:
    def respond(self, request: AgentRequest) -> AgentResponse:
        del request

        def walk() -> None:
            raise ValueError("password=must-not-leak")

        walk()
        raise AssertionError("unreachable")


class _DependencyFailureOrchestrator:
    def respond(self, request: AgentRequest) -> AgentResponse:
        del request
        raise AgentModelError("token=must-not-leak")


class _TimeoutOrchestrator:
    def respond(self, request: AgentRequest) -> AgentResponse:
        del request
        raise TimeoutError("password=must-not-leak")


def test_handler_returns_typed_success_and_sanitized_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR)
    configure_handler(cast(AgentOrchestrator, _SuccessfulOrchestrator()))
    success = handler({"body": json.dumps({"message": "hello"})}, None)
    assert success["statusCode"] == 200
    assert json.loads(str(success["body"]))["run_id"] == "run-1"

    invalid = handler({"body": "{}"}, None)
    assert invalid["statusCode"] == 400
    assert "message cannot be blank" not in str(invalid["body"])
    assert "AGENT_VALIDATION_ERROR" in caplog.text
    assert "stage=handler_request" in caplog.text
    assert 'field_paths=["message"]' in caplog.text
    assert 'error_codes=["missing"]' in caplog.text

    configure_handler(cast(AgentOrchestrator, _ValidationFailureOrchestrator()))
    validation_failed = handler({"body": json.dumps({"message": "hello"})}, None)
    assert validation_failed["statusCode"] == 400
    assert "stage=evidence_ledger_conversion" in caplog.text
    assert 'field_paths=["data"]' in caplog.text
    assert 'error_codes=["value_error"]' in caplog.text
    assert "must-not-leak" not in str(validation_failed)
    assert "must-not-leak" not in caplog.text

    configure_handler(cast(AgentOrchestrator, _FailingOrchestrator()))
    failed = handler({"body": json.dumps({"message": "hello"})}, None)
    assert failed["statusCode"] == 500
    assert "must-not-leak" not in str(failed)
    assert "must-not-leak" not in caplog.text

    configure_handler(cast(AgentOrchestrator, _DependencyFailureOrchestrator()))
    unavailable = handler({"body": json.dumps({"message": "hello"})}, None)
    assert unavailable["statusCode"] == 503
    assert json.loads(str(unavailable["body"]))["error"]["code"] == "agent_model_unavailable"
    assert "must-not-leak" not in str(unavailable)

    configure_handler(cast(AgentOrchestrator, _TimeoutOrchestrator()))
    timed_out = handler({"body": json.dumps({"message": "hello"})}, None)
    assert timed_out["statusCode"] == 504
    assert "must-not-leak" not in str(timed_out)
    configure_handler(None)


class _MetadataResponse:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> object:
        return self._payload


def test_environment_factory_uses_metadata_identity_and_runtime_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YC_AI_RESPONSES_ENDPOINT", "https://ai.example.test/v1/responses")
    monkeypatch.setenv("WB_TOOL_API_GATEWAY_URL", "https://gateway.example.test")
    monkeypatch.setenv("WB_TOOL_API_BEARER_TOKEN", "injected-only-for-test")
    monkeypatch.setenv("WB_AI_MODEL_URI", "aliceai-llm-flash")
    monkeypatch.setenv("MAX_MODEL_ROUNDS", "4")
    monkeypatch.setenv("MAX_TOOL_CALLS", "8")
    monkeypatch.setattr(
        handler_module.httpx,
        "get",
        lambda *args, **kwargs: _MetadataResponse({"access_token": "short-lived"}),
    )

    orchestrator = handler_module.build_orchestrator_from_environment()

    assert isinstance(orchestrator, AgentOrchestrator)
    assert orchestrator._max_rounds == 4
    assert orchestrator._max_tool_calls == 8
    assert handler_module._metadata_iam_token() == "short-lived"

    monkeypatch.delenv("YC_AI_RESPONSES_ENDPOINT")
    with pytest.raises(handler_module.HandlerConfigurationError, match="not configured"):
        handler_module.build_orchestrator_from_environment()


def test_environment_factory_rejects_unsafe_runtime_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("YC_AI_RESPONSES_ENDPOINT", "https://ai.example.test/v1/responses")
    monkeypatch.setenv("WB_TOOL_API_GATEWAY_URL", "https://gateway.example.test")
    monkeypatch.setenv("WB_TOOL_API_BEARER_TOKEN", "injected-only-for-test")
    monkeypatch.setenv("MAX_MODEL_ROUNDS", "9")

    with pytest.raises(handler_module.HandlerConfigurationError, match="supported range"):
        handler_module.build_orchestrator_from_environment()


def test_metadata_identity_fails_closed_on_incomplete_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        handler_module.httpx,
        "get",
        lambda *args, **kwargs: _MetadataResponse({}),
    )

    with pytest.raises(handler_module.HandlerConfigurationError, match="incomplete"):
        handler_module._metadata_iam_token()
