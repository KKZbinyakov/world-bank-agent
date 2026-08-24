"""Offline Responses loop tests with injected model and Gateway fakes."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

import httpx
import pytest

from wb_insight.agent.models import (
    AgentRequest,
    DraftClaim,
    DraftSection,
    FunctionCall,
    ResponsesTurnRequest,
    ResponsesTurnResult,
    StructuredDraft,
)
from wb_insight.agent.orchestrator import (
    AgentLimitError,
    AgentModelError,
    AgentOrchestrator,
    AgentProtocolError,
    ResponsesAPIClient,
)
from wb_insight.agent.tool_contracts import ToolContractError


class FakeGateway:
    def __init__(self, run_id: str = "run-1") -> None:
        self.run_id = run_id
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.events: list[str] = []

    def current_run(self) -> dict[str, object]:
        self.events.append("current_run")
        return {
            "request_id": "req-meta",
            "tool": "get_current_run",
            "elapsed_ms": 1.0,
            "data": {"run_id": self.run_id},
        }

    def invoke_tool(
        self,
        name: str,
        arguments: Mapping[str, object],
    ) -> dict[str, object]:
        self.events.append(name)
        self.calls.append((name, dict(arguments)))
        return {
            "request_id": f"req-{len(self.calls)}",
            "tool": "get_timeseries",
            "elapsed_ms": 1.0,
            "data": {
                "run_id": self.run_id,
                "countries": ["KAZ"],
                "metrics": [],
                "start_year": 2024,
                "end_year": 2024,
                "points": [
                    {
                        "run_id": self.run_id,
                        "source_id": 2,
                        "indicator_code": "NY.GDP.PCAP.CD",
                        "indicator_alias": "gdp_per_capita_current_usd",
                        "country_code": "KAZ",
                        "country_name": "Kazakhstan",
                        "year": 2024,
                        "value": 100.04,
                        "unit": "current US$",
                        "display_unit": "USD/person",
                    }
                ],
                "coverage": [],
                "warnings": [],
            },
        }


TurnFactory = Callable[[ResponsesTurnRequest], ResponsesTurnResult]


class FakeAIClient:
    def __init__(self, turns: list[ResponsesTurnResult | TurnFactory]) -> None:
        self.turns = turns
        self.requests: list[ResponsesTurnRequest] = []

    def create_response(self, request: ResponsesTurnRequest) -> ResponsesTurnResult:
        self.requests.append(request)
        turn = self.turns.pop(0)
        return turn(request) if callable(turn) else turn


def _tool_call(
    *,
    response_id: str = "resp-call",
    call_id: str = "call-1",
    name: str = "get_timeseries_v1",
    arguments: object | None = None,
) -> ResponsesTurnResult:
    payload = arguments or {
        "countries": ["KAZ"],
        "metrics": ["gdp_per_capita_current_usd"],
        "start_year": 2024,
        "end_year": 2024,
    }
    return ResponsesTurnResult(
        response_id=response_id,
        function_calls=(
            FunctionCall(
                call_id=call_id,
                name=name,
                arguments=json.dumps(payload),
            ),
        ),
    )


def _valid_draft_from_output(request: ResponsesTurnRequest) -> ResponsesTurnResult:
    output = json.loads(str(request.input_items[0]["output"]))
    evidence_ref = output["_agent_evidence_refs"][-1]
    return ResponsesTurnResult(
        response_id="resp-final",
        draft=StructuredDraft(
            sections=(DraftSection(heading="Факты", claim_ids=("value",)),),
            claims=(
                DraftClaim(
                    claim_id="value",
                    kind="fact",
                    text="Kazakhstan: 100.0 USD/person in 2024.",
                    country="KAZ",
                    metric_key="gdp_per_capita_current_usd",
                    year=2024,
                    numeric_value=100.0,
                    unit="USD/person",
                    evidence_refs=(evidence_ref,),
                ),
            ),
        ),
    )


def test_explicit_loop_fetches_run_then_validates_and_calls_tool() -> None:
    gateway = FakeGateway()
    ai = FakeAIClient([_tool_call(), _valid_draft_from_output])
    orchestrator = AgentOrchestrator(ai_client=ai, gateway=gateway)

    response = orchestrator.respond(AgentRequest(message="Show Kazakhstan GDP."))

    assert gateway.events == ["current_run", "get_timeseries_v1"]
    assert response.run_id == "run-1"
    assert response.response_id == "resp-final"
    assert "100.0 USD/person" in response.answer
    assert response.citations
    assert response.tool_trace[0].tool_name == "get_timeseries_v1"
    assert ai.requests[0].previous_response_id is None
    assert ai.requests[1].previous_response_id == "resp-call"
    assert len(ai.requests[0].tools) == 8


def test_unknown_tool_and_invalid_arguments_are_rejected_before_gateway() -> None:
    gateway = FakeGateway()
    unknown = AgentOrchestrator(
        ai_client=FakeAIClient([_tool_call(name="fetch_arbitrary_url", arguments={"url": "x"})]),
        gateway=gateway,
    )
    with pytest.raises(ToolContractError, match="unknown analytical tool"):
        unknown.respond(AgentRequest(message="Call a URL."))
    assert not gateway.calls

    invalid = AgentOrchestrator(
        ai_client=FakeAIClient(
            [
                _tool_call(
                    arguments={
                        "countries": ["KAZ"],
                        "metrics": ["metric"],
                        "start_year": 2024,
                        "end_year": 2020,
                    }
                )
            ]
        ),
        gateway=gateway,
    )
    with pytest.raises(ToolContractError, match="invalid arguments"):
        invalid.respond(AgentRequest(message="Invalid range."))


def test_duplicate_identical_call_is_prevented() -> None:
    gateway = FakeGateway()
    ai = FakeAIClient(
        [
            _tool_call(response_id="response-1"),
            _tool_call(response_id="response-2", call_id="call-2"),
        ]
    )

    with pytest.raises(AgentProtocolError, match="duplicate"):
        AgentOrchestrator(ai_client=ai, gateway=gateway).respond(AgentRequest(message="Repeat it."))

    assert len(gateway.calls) == 1


def test_round_and_call_limits_are_enforced() -> None:
    with pytest.raises(AgentLimitError, match="round"):
        AgentOrchestrator(
            ai_client=FakeAIClient([_tool_call()]),
            gateway=FakeGateway(),
            max_rounds=1,
        ).respond(AgentRequest(message="Keep calling."))

    two_calls = ResponsesTurnResult(
        response_id="response-1",
        function_calls=(
            _tool_call(call_id="one").function_calls[0],
            _tool_call(
                call_id="two", arguments={"countries": ["KAZ"], "metrics": ["other"]}
            ).function_calls[0],
        ),
    )
    with pytest.raises(AgentLimitError, match="tool-call"):
        AgentOrchestrator(
            ai_client=FakeAIClient([two_calls]),
            gateway=FakeGateway(),
            max_tool_calls=1,
        ).respond(AgentRequest(message="Too many calls."))


def _unsupported_draft(request: ResponsesTurnRequest, response_id: str) -> ResponsesTurnResult:
    output_item = next(
        item for item in request.input_items if item.get("type") == "function_call_output"
    )
    output = json.loads(str(output_item["output"]))
    evidence_ref = output["_agent_evidence_refs"][-1]
    return ResponsesTurnResult(
        response_id=response_id,
        draft=StructuredDraft(
            sections=(DraftSection(claim_ids=("bad",)),),
            claims=(
                DraftClaim(
                    claim_id="bad",
                    kind="fact",
                    text="The value is 999 in 2024.",
                    year=2024,
                    numeric_value=999,
                    evidence_refs=(evidence_ref,),
                ),
            ),
        ),
    )


def test_failed_regeneration_uses_deterministic_evidence_fallback() -> None:
    def first_draft(request: ResponsesTurnRequest) -> ResponsesTurnResult:
        return _unsupported_draft(request, "resp-bad")

    def repaired_draft(request: ResponsesTurnRequest) -> ResponsesTurnResult:
        assert request.tools == ()
        return ResponsesTurnResult(
            response_id="resp-still-bad",
            draft=StructuredDraft(
                sections=(DraftSection(claim_ids=("bad",)),),
                claims=(
                    DraftClaim(
                        claim_id="bad",
                        kind="fact",
                        text="The value remains 999.",
                        numeric_value=999,
                        evidence_refs=("missing-ref",),
                    ),
                ),
            ),
        )

    orchestrator = AgentOrchestrator(
        ai_client=FakeAIClient([_tool_call(), first_draft, repaired_draft]),
        gateway=FakeGateway(),
    )

    response = orchestrator.respond(AgentRequest(message="Give me a number."))

    assert "100.04" in response.answer
    assert any(
        "failed deterministic evidence verification" in warning.casefold()
        for warning in response.warnings
    )


def test_trivial_nonquantitative_draft_needs_no_tool() -> None:
    draft = StructuredDraft(
        sections=(DraftSection(text="Нужно уточнить показатель."),),
        claims=(),
    )
    response = AgentOrchestrator(
        ai_client=FakeAIClient([ResponsesTurnResult(response_id="resp-1", draft=draft)]),
        gateway=FakeGateway(),
    ).respond(AgentRequest(message="Покажи ВВП."))

    assert response.answer == "Нужно уточнить показатель."
    assert response.tool_trace == ()


class _ResponsesHTTPClient:
    def __init__(self, response: httpx.Response | Exception) -> None:
        self.response = response
        self.request_payload: object | None = None
        self.request_headers: dict[str, str] = {}

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        json: object | None,
        timeout: float,
    ) -> httpx.Response:
        del method, url, timeout
        self.request_payload = json
        self.request_headers = dict(headers)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _responses_request() -> ResponsesTurnRequest:
    return ResponsesTurnRequest(
        model="aliceai-llm",
        instructions="policy",
        input_items=({"role": "user", "content": "hello"},),
        tools=(),
        response_schema=StructuredDraft.model_json_schema(),
        previous_response_id="previous-1",
    )


def test_responses_api_adapter_parses_function_calls_and_structured_drafts() -> None:
    function_transport = _ResponsesHTTPClient(
        httpx.Response(
            200,
            json={
                "id": "response-1",
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call-1",
                        "name": "search_countries_v1",
                        "arguments": '{"query":"Russia"}',
                    }
                ],
            },
        )
    )
    client = ResponsesAPIClient(
        endpoint="https://ai.example.test/v1/responses",
        authorization_provider=lambda: "short-lived-secret",
        http_client=function_transport,
    )

    called = client.create_response(_responses_request())

    assert called.function_calls[0].name == "search_countries_v1"
    assert function_transport.request_headers["Authorization"] == "Bearer short-lived-secret"
    assert isinstance(function_transport.request_payload, dict)
    assert function_transport.request_payload["previous_response_id"] == "previous-1"

    draft_payload = StructuredDraft(
        sections=(DraftSection(text="Need clarification."),),
        claims=(),
    ).model_dump_json()
    draft_transport = _ResponsesHTTPClient(
        httpx.Response(
            200,
            json={
                "id": "response-2",
                "conversation": {"id": "conversation-1"},
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": draft_payload}],
                    }
                ],
            },
        )
    )

    drafted = ResponsesAPIClient(
        endpoint="https://ai.example.test/v1/responses",
        authorization_provider=lambda: "secret",
        http_client=draft_transport,
    ).create_response(_responses_request())

    assert drafted.draft is not None
    assert drafted.conversation_id == "conversation-1"


def test_responses_api_adapter_sanitizes_provider_failures() -> None:
    transport = _ResponsesHTTPClient(httpx.Response(500, json={"error": "password=must-not-leak"}))
    client = ResponsesAPIClient(
        endpoint="https://ai.example.test/v1/responses",
        authorization_provider=lambda: "must-not-leak",
        http_client=transport,
    )

    with pytest.raises(AgentModelError) as caught:
        client.create_response(_responses_request())

    assert "must-not-leak" not in str(caught.value)

    timed_out = ResponsesAPIClient(
        endpoint="https://ai.example.test/v1/responses",
        authorization_provider=lambda: "secret",
        http_client=_ResponsesHTTPClient(httpx.ReadTimeout("token=must-not-leak")),
    )
    with pytest.raises(AgentModelError, match="timed out"):
        timed_out.create_response(_responses_request())
