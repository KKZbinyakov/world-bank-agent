"""Explicit Responses API function-calling loop for the WB Insight agent."""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Callable, Mapping
from typing import Any, Protocol, cast

import httpx

from wb_insight.agent.gateway_client import GatewayClientError, HTTPClient
from wb_insight.agent.models import (
    AgentRequest,
    AgentResponse,
    AgentState,
    EvidenceLedger,
    EvidenceReference,
    FunctionCall,
    ResolvedCountry,
    ResolvedMetric,
    ResponsesTurnRequest,
    ResponsesTurnResult,
    StructuredDraft,
    ToolTraceEntry,
)
from wb_insight.agent.prompts import SYSTEM_POLICY, repair_prompt
from wb_insight.agent.tool_contracts import (
    ToolContractError,
    function_tool_definitions,
    validate_tool_arguments,
)
from wb_insight.agent.verifier import (
    EvidenceVerifier,
    deterministic_fallback,
    render_verified_draft,
)

DEFAULT_MODEL = "aliceai-llm"
FALLBACK_MODEL = "aliceai-llm-flash"
MAX_MODEL_ROUNDS = 8
MAX_TOOL_CALLS = 16


class AgentModelError(RuntimeError):
    """A sanitized model-provider failure."""


class AgentProtocolError(RuntimeError):
    """The model emitted an output that violates the local agent contract."""


class AgentLimitError(AgentProtocolError):
    """A configured model/tool execution limit was reached."""


class ToolGateway(Protocol):
    """The only external analytical boundary available to the orchestrator."""

    def current_run(self) -> dict[str, object]: ...

    def invoke_tool(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]: ...


class AIClient(Protocol):
    """Injectable Responses API abstraction used by offline tests."""

    def create_response(self, request: ResponsesTurnRequest) -> ResponsesTurnResult: ...


class ConversationStore(Protocol):
    """Persistence boundary compatible with a future Conversations API adapter."""

    def get(self, conversation_id: str) -> AgentState | None: ...

    def put(self, state: AgentState) -> None: ...


class InMemoryConversationStore:
    """Thread-safe offline conversation state with no assistant-prose memory."""

    def __init__(self) -> None:
        self._states: dict[str, AgentState] = {}
        self._lock = threading.Lock()

    def get(self, conversation_id: str) -> AgentState | None:
        with self._lock:
            return self._states.get(conversation_id)

    def put(self, state: AgentState) -> None:
        with self._lock:
            self._states[state.conversation_id] = state


class ResponsesAPIClient:
    """Small OpenAI-compatible Responses API adapter built on httpx."""

    def __init__(
        self,
        *,
        endpoint: str,
        authorization_provider: Callable[[], str],
        http_client: HTTPClient | None = None,
        timeout_seconds: float = 45.0,
    ) -> None:
        if not endpoint.startswith("https://"):
            raise ValueError("Responses API endpoint must use HTTPS")
        self._endpoint = endpoint
        self._authorization_provider = authorization_provider
        self._client = http_client or httpx.Client()
        self._timeout_seconds = timeout_seconds

    def create_response(self, request: ResponsesTurnRequest) -> ResponsesTurnResult:
        payload: dict[str, object] = {
            "model": request.model,
            "instructions": request.instructions,
            "input": list(request.input_items),
            "tools": list(request.tools),
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "wb_insight_structured_draft",
                    "strict": True,
                    "schema": request.response_schema,
                }
            },
        }
        if request.previous_response_id:
            payload["previous_response_id"] = request.previous_response_id
        token = self._authorization_provider()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            response = self._client.request(
                "POST",
                self._endpoint,
                headers=headers,
                json=payload,
                timeout=self._timeout_seconds,
            )
        except httpx.TimeoutException as exc:
            raise AgentModelError("AI model request timed out") from exc
        except httpx.HTTPError as exc:
            raise AgentModelError("AI model transport failed") from exc
        finally:
            headers.clear()
            token = ""
        if response.status_code >= 400:
            raise AgentModelError(f"AI model request failed with status {response.status_code}")
        try:
            raw = response.json()
        except ValueError as exc:
            raise AgentModelError("AI model returned invalid JSON") from exc
        return self._parse_response(raw)

    @staticmethod
    def _parse_response(raw: object) -> ResponsesTurnResult:
        if not isinstance(raw, dict) or not isinstance(raw.get("id"), str):
            raise AgentModelError("AI model returned an incomplete response")
        calls: list[FunctionCall] = []
        draft_payload: object | None = raw.get("output_text")
        output = raw.get("output", ())
        if not isinstance(output, list):
            raise AgentModelError("AI model output is malformed")
        for item in output:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "function_call":
                calls.append(
                    FunctionCall(
                        call_id=str(item.get("call_id") or item.get("id") or ""),
                        name=str(item.get("name") or ""),
                        arguments=cast(str | dict[str, Any], item.get("arguments") or {}),
                    )
                )
            if item.get("type") == "message":
                content = item.get("content", ())
                if isinstance(content, list):
                    for content_item in content:
                        if (
                            isinstance(content_item, dict)
                            and content_item.get("type") == "output_text"
                        ):
                            draft_payload = content_item.get("text")
        draft: StructuredDraft | None = None
        if not calls and draft_payload is not None:
            try:
                decoded = (
                    json.loads(draft_payload) if isinstance(draft_payload, str) else draft_payload
                )
                draft = StructuredDraft.model_validate(decoded)
            except (json.JSONDecodeError, ValueError) as exc:
                raise AgentModelError("AI model returned an invalid structured draft") from exc
        conversation = raw.get("conversation")
        conversation_id = (
            str(conversation.get("id"))
            if isinstance(conversation, dict) and conversation.get("id")
            else None
        )
        return ResponsesTurnResult(
            response_id=str(raw["id"]),
            conversation_id=conversation_id,
            function_calls=tuple(calls),
            draft=draft,
        )


class AgentOrchestrator:
    """Coordinate model calls, allowlisted tools, evidence, and verification."""

    def __init__(
        self,
        *,
        ai_client: AIClient,
        gateway: ToolGateway,
        model_uri: str = DEFAULT_MODEL,
        conversation_store: ConversationStore | None = None,
        verifier: EvidenceVerifier | None = None,
        max_rounds: int = MAX_MODEL_ROUNDS,
        max_tool_calls: int = MAX_TOOL_CALLS,
    ) -> None:
        if not 1 <= max_rounds <= MAX_MODEL_ROUNDS:
            raise ValueError(f"max_rounds must be between 1 and {MAX_MODEL_ROUNDS}")
        if not 1 <= max_tool_calls <= MAX_TOOL_CALLS:
            raise ValueError(f"max_tool_calls must be between 1 and {MAX_TOOL_CALLS}")
        self._ai_client = ai_client
        self._gateway = gateway
        self._model_uri = model_uri
        self._store = conversation_store or InMemoryConversationStore()
        self._verifier = verifier or EvidenceVerifier()
        self._max_rounds = max_rounds
        self._max_tool_calls = max_tool_calls

    def respond(self, request: AgentRequest) -> AgentResponse:
        """Answer one turn, certifying every quantitative claim before rendering."""

        current_run = self._gateway.current_run()
        run_data = current_run.get("data")
        if not isinstance(run_data, dict) or not isinstance(run_data.get("run_id"), str):
            raise GatewayClientError("Current-run metadata is incomplete")
        run_id = str(run_data["run_id"])
        state, run_changed = self._initial_state(request, run_id)
        ledger = EvidenceLedger()
        trace: list[ToolTraceEntry] = []
        warnings: list[str] = []
        seen_calls: set[str] = set()
        tool_call_count = 0
        previous_response_id = (
            None if run_changed else request.previous_response_id or state.previous_response_id
        )
        input_items: tuple[dict[str, Any], ...] = (
            {
                "role": "user",
                "content": [{"type": "input_text", "text": request.message}],
            },
        )
        last_response_id = previous_response_id or f"local-{uuid.uuid4().hex}"
        draft: StructuredDraft | None = None
        rounds_used = 0

        for round_number in range(1, self._max_rounds + 1):
            rounds_used = round_number
            turn = self._ai_client.create_response(
                ResponsesTurnRequest(
                    model=self._model_uri,
                    instructions=self._instructions(state),
                    input_items=input_items,
                    tools=function_tool_definitions(),
                    response_schema=StructuredDraft.model_json_schema(),
                    previous_response_id=previous_response_id,
                )
            )
            last_response_id = turn.response_id
            previous_response_id = turn.response_id
            if turn.draft is not None:
                draft = turn.draft
                break

            outputs: list[dict[str, Any]] = []
            for call in turn.function_calls:
                tool_call_count += 1
                if tool_call_count > self._max_tool_calls:
                    raise AgentLimitError("maximum analytical tool-call count exceeded")
                arguments = self._decode_arguments(call)
                call_key = json.dumps(
                    [run_id, call.name, arguments],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                if call_key in seen_calls:
                    trace.append(ToolTraceEntry(tool_name=call.name, status="rejected"))
                    raise AgentProtocolError("duplicate identical tool call rejected")
                seen_calls.add(call_key)
                try:
                    envelope = self._gateway.invoke_tool(call.name, arguments)
                except GatewayClientError:
                    trace.append(ToolTraceEntry(tool_name=call.name, status="error"))
                    warning = f"{call.name}: deterministic tool unavailable"
                    warnings.append(warning)
                    outputs.append(
                        {
                            "type": "function_call_output",
                            "call_id": call.call_id,
                            "output": json.dumps(
                                {"ok": False, "error": "tool_unavailable"},
                                separators=(",", ":"),
                            ),
                        }
                    )
                    continue
                previous_count = len(ledger.entries)
                ledger = ledger.extend_from_tool_result(
                    tool_name=call.name,
                    envelope=envelope,
                    active_run_id=run_id,
                )
                new_items = ledger.entries[previous_count:]
                evidence_ids = tuple(item.evidence_id for item in new_items)
                request_id = str(envelope["request_id"])
                trace.append(
                    ToolTraceEntry(
                        tool_name=call.name,
                        status="ok",
                        request_id=request_id,
                        evidence_ids=evidence_ids,
                    )
                )
                state = self._update_state(state, call.name, arguments, envelope, evidence_ids)
                output_payload = dict(envelope)
                output_payload["_agent_evidence_refs"] = list(evidence_ids)
                outputs.append(
                    {
                        "type": "function_call_output",
                        "call_id": call.call_id,
                        "output": json.dumps(
                            output_payload,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    }
                )
                data = envelope.get("data")
                if isinstance(data, dict):
                    data_warnings = data.get("warnings")
                    if isinstance(data_warnings, (list, tuple)):
                        warnings.extend(str(item) for item in data_warnings)
            input_items = tuple(outputs)

        if draft is None:
            raise AgentLimitError("maximum model/tool round count exceeded")

        verification = self._verifier.verify(draft, ledger, active_run_id=run_id)
        if not verification.valid:
            if rounds_used < self._max_rounds:
                issue_text = tuple(
                    f"{issue.code}: {issue.message}" for issue in verification.issues
                )
                repaired = self._ai_client.create_response(
                    ResponsesTurnRequest(
                        model=self._model_uri,
                        instructions=self._instructions(state),
                        input_items=(
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "input_text",
                                        "text": repair_prompt(issue_text),
                                    }
                                ],
                            },
                        ),
                        tools=(),
                        response_schema=StructuredDraft.model_json_schema(),
                        previous_response_id=last_response_id,
                    )
                )
                last_response_id = repaired.response_id
                if repaired.function_calls:
                    raise AgentProtocolError("tool calls are not allowed during draft repair")
                if repaired.draft is not None:
                    draft = repaired.draft
                    verification = self._verifier.verify(draft, ledger, active_run_id=run_id)
            if not verification.valid:
                warnings.append("Model draft failed deterministic evidence verification")
                answer = deterministic_fallback(ledger, warnings)
            else:
                answer = render_verified_draft(draft, verification)
        else:
            answer = render_verified_draft(draft, verification)

        used_refs = tuple(
            dict.fromkeys(ref for claim in draft.claims for ref in claim.evidence_refs)
        )
        if not verification.valid:
            used_refs = tuple(item.evidence_id for item in ledger.entries[:10])
        citations = tuple(
            EvidenceReference(
                evidence_id=item.evidence_id,
                tool_name=item.tool_name,
                request_id=item.request_id,
                run_id=item.run_id,
                json_pointer=item.json_pointer,
            )
            for item in ledger.by_ids(used_refs)
        )
        state = state.model_copy(
            update={
                "previous_response_id": last_response_id,
                "previous_tool_result_refs": tuple(item.evidence_id for item in ledger.entries),
            }
        )
        self._store.put(state)
        return AgentResponse(
            answer=answer,
            conversation_id=state.conversation_id,
            response_id=last_response_id,
            run_id=run_id,
            citations=citations,
            warnings=tuple(dict.fromkeys((*warnings, *draft.warnings))),
            tool_trace=tuple(trace),
        )

    def _initial_state(self, request: AgentRequest, run_id: str) -> tuple[AgentState, bool]:
        conversation_id = request.conversation_id or f"conv-{uuid.uuid4().hex}"
        existing = self._store.get(conversation_id)
        if existing is None:
            return AgentState(conversation_id=conversation_id, active_run_id=run_id), False
        run_changed = existing.active_run_id != run_id
        return existing.for_run(run_id), run_changed

    @staticmethod
    def _instructions(state: AgentState) -> str:
        state_context = {
            "active_run_id": state.active_run_id,
            "resolved_countries": [
                {
                    "country_code": item.country_code,
                    "country_name": item.country_name,
                }
                for item in state.resolved_countries
            ],
            "resolved_metrics": [
                {
                    "metric_key": item.metric_key,
                    "alias": item.alias,
                    "indicator_code": item.indicator_code,
                }
                for item in state.resolved_metrics
            ],
            "start_year": state.start_year,
            "end_year": state.end_year,
            "comparison_mode": state.comparison_mode,
            "previous_tool_result_refs": list(state.previous_tool_result_refs),
        }
        serialized = json.dumps(
            state_context,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return (
            f"{SYSTEM_POLICY}\n\n"
            "Application-managed conversation selections follow. They are context only, not "
            f"quantitative evidence: {serialized}"
        )

    @staticmethod
    def _decode_arguments(call: FunctionCall) -> dict[str, Any]:
        try:
            raw = json.loads(call.arguments) if isinstance(call.arguments, str) else call.arguments
        except json.JSONDecodeError as exc:
            raise ToolContractError(f"invalid arguments for {call.name}") from exc
        if not isinstance(raw, dict):
            raise ToolContractError(f"invalid arguments for {call.name}")
        return validate_tool_arguments(call.name, raw)

    @staticmethod
    def _optional_int(value: object) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
        return None

    @staticmethod
    def _resolved_metric_from_mapping(
        value: Mapping[str, object],
        *,
        prefix: str = "",
    ) -> ResolvedMetric | None:
        source_id = value.get(f"{prefix}source_id")
        indicator_code = value.get(f"{prefix}indicator_code")
        if source_id is None or indicator_code is None:
            return None
        code = str(indicator_code)
        alias_value = value.get(f"{prefix}indicator_alias") or value.get("alias")
        alias = str(alias_value) if alias_value else None
        metric_key = str(value.get("metric_key") or f"{source_id}:{code}")
        return ResolvedMetric(
            metric_key=metric_key,
            source_id=int(str(source_id)),
            indicator_code=code,
            alias=alias,
            indicator_name=str(value.get("indicator_name") or alias or code),
            indicator_name_ru=(
                str(value["indicator_name_ru"]) if value.get("indicator_name_ru") else None
            ),
            unit=(str(value[f"{prefix}unit"]) if value.get(f"{prefix}unit") else None),
            display_unit=(
                str(value[f"{prefix}display_unit"]) if value.get(f"{prefix}display_unit") else None
            ),
        )

    @staticmethod
    def _update_state(
        state: AgentState,
        tool_name: str,
        arguments: Mapping[str, object],
        envelope: Mapping[str, object],
        evidence_ids: tuple[str, ...],
    ) -> AgentState:
        data = envelope.get("data")
        countries = list(state.resolved_countries)
        metrics = list(state.resolved_metrics)
        if isinstance(data, dict) and tool_name == "search_countries_v1":
            matches = data.get("matches")
            if isinstance(matches, list) and len(matches) == 1 and isinstance(matches[0], dict):
                match = matches[0]
                resolved = ResolvedCountry(
                    country_code=str(match["country_code"]),
                    country_name=str(match["country_name"]),
                    country_name_ru=(
                        str(match["country_name_ru"]) if match.get("country_name_ru") else None
                    ),
                )
                countries = [
                    item for item in countries if item.country_code != resolved.country_code
                ]
                countries.append(resolved)
        if isinstance(data, dict) and tool_name == "search_indicators_v1":
            matches = data.get("matches")
            if isinstance(matches, list) and len(matches) == 1 and isinstance(matches[0], dict):
                match = matches[0]
                resolved_metric = ResolvedMetric(
                    metric_key=str(match["metric_key"]),
                    source_id=int(match["source_id"]),
                    indicator_code=str(match["indicator_code"]),
                    alias=str(match["alias"]) if match.get("alias") else None,
                    indicator_name=str(match["indicator_name"]),
                    indicator_name_ru=(
                        str(match["indicator_name_ru"]) if match.get("indicator_name_ru") else None
                    ),
                    unit=str(match["unit"]) if match.get("unit") else None,
                    display_unit=(
                        str(match["display_unit"]) if match.get("display_unit") else None
                    ),
                )
                metrics = [
                    item for item in metrics if item.metric_key != resolved_metric.metric_key
                ]
                metrics.append(resolved_metric)

        raw_country_codes = arguments.get("countries")
        if isinstance(raw_country_codes, (list, tuple)):
            country_codes = tuple(str(item).upper() for item in raw_country_codes)
        elif arguments.get("country") is not None:
            country_codes = (str(arguments["country"]).upper(),)
        else:
            country_codes = ()
        known_country_codes = {item.country_code for item in countries}
        for country_code in country_codes:
            if country_code not in known_country_codes:
                countries.append(
                    ResolvedCountry(country_code=country_code, country_name=country_code)
                )
                known_country_codes.add(country_code)

        resolved_from_data: list[ResolvedMetric] = []
        if isinstance(data, dict):
            raw_metrics = data.get("metrics")
            if isinstance(raw_metrics, list):
                for raw_metric in raw_metrics:
                    if isinstance(raw_metric, dict):
                        resolved_metric_item = AgentOrchestrator._resolved_metric_from_mapping(
                            raw_metric
                        )
                        if resolved_metric_item is not None:
                            resolved_from_data.append(resolved_metric_item)
            direct = AgentOrchestrator._resolved_metric_from_mapping(data)
            if direct is not None:
                resolved_from_data.append(direct)
            for prefix in ("x_", "y_"):
                correlated = AgentOrchestrator._resolved_metric_from_mapping(
                    data,
                    prefix=prefix,
                )
                if correlated is not None:
                    resolved_from_data.append(correlated)
        for resolved_metric in resolved_from_data:
            metrics = [item for item in metrics if item.metric_key != resolved_metric.metric_key]
            metrics.append(resolved_metric)

        selected = state.with_selections(
            countries=tuple(countries),
            metrics=tuple(metrics),
            start_year=(
                AgentOrchestrator._optional_int(arguments.get("start_year"))
                if "start_year" in arguments
                else state.start_year
            ),
            end_year=(
                AgentOrchestrator._optional_int(arguments.get("end_year"))
                if "end_year" in arguments
                else state.end_year
            ),
            comparison_mode=(
                str(arguments["mode"])
                if arguments.get("mode") is not None
                else state.comparison_mode
            ),
        )
        return selected.model_copy(
            update={
                "previous_tool_result_refs": (
                    *selected.previous_tool_result_refs,
                    *evidence_ids,
                )
            }
        )


def environment_model_uri() -> str:
    """Return a deployment-configurable model, defaulting to Alice AI LLM."""

    return os.getenv("WB_AI_MODEL_URI", DEFAULT_MODEL)
