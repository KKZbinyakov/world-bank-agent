"""Run the structured PR5.1 agent contract benchmark offline or live."""

from __future__ import annotations

import argparse
import csv
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml

from wb_insight.agent.deterministic_executor import (
    DIRECT_TOOL_BY_INTENT,
    DeterministicExecutor,
)
from wb_insight.agent.deterministic_router import AgentPlan, country_identity, route_request
from wb_insight.agent.metric_resolution import metric_identity
from wb_insight.agent.models import (
    AgentState,
    ClarificationReason,
    PlanIntent,
    ResolvedCountry,
    ResolvedMetric,
)


@dataclass(frozen=True)
class ObservedTurn:
    """Sanitized machine-readable behavior for one independent benchmark turn."""

    route: str
    response_kind: str
    clarification_reason: str | None
    tools: tuple[str, ...]
    arguments: dict[str, object]
    product_success: bool
    verifier_certified: bool
    unsupported_numbers: int
    causal_misuse: bool
    evidence_count: int
    citation_count: int
    model_finalization_pass: bool | None
    fallback_used: bool


@dataclass(frozen=True)
class TurnResult:
    """Evaluation of a single turn; order is retained for multi-turn cases."""

    turn_index: int
    passed: bool
    route_pass: bool
    tool_pass: bool
    failures: tuple[str, ...]


@dataclass(frozen=True)
class CaseResult:
    """Product-contract result for one benchmark case."""

    case_id: str
    category: str
    passed: bool
    product_success: bool
    route_accuracy: float
    tool_accuracy: float
    verifier_failures: int
    unsupported_numbers: int
    causal_misuse_count: int
    model_finalization_passes: int
    model_finalization_evaluated: int
    turns: tuple[TurnResult, ...]


def _load_cases(path: Path) -> list[dict[str, Any]]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("version") != 2:
        raise ValueError("benchmark file must use version 2")
    cases = payload.get("cases")
    if not isinstance(cases, list) or len(cases) != 28:
        raise ValueError("benchmark suite must contain exactly 28 cases")
    for case in cases:
        if not isinstance(case, dict) or not {"id", "category", "turns"} <= set(case):
            raise ValueError("benchmark case is incomplete")
        turns = case["turns"]
        if not isinstance(turns, list) or not turns:
            raise ValueError("benchmark case must contain turns")
        for turn in turns:
            if not isinstance(turn, dict) or not {"message", "expect"} <= set(turn):
                raise ValueError("benchmark turn must contain message and expectation")
            expect = turn["expect"]
            if not isinstance(expect, dict) or not {"route", "response_kind"} <= set(expect):
                raise ValueError("benchmark turn expectation is incomplete")
    return cases


def _resolved_country(code: str) -> ResolvedCountry:
    identity = country_identity(code)
    if identity is None:
        raise ValueError(f"unknown offline country identity: {code}")
    return ResolvedCountry(
        country_code=identity.code,
        country_name=identity.name,
        country_name_ru=identity.name_ru,
        resolution_confidence="canonical_argument",
    )


def _resolved_metric(key: str) -> ResolvedMetric:
    identity = metric_identity(key)
    if identity is None:
        raise ValueError(f"unknown offline metric identity: {key}")
    source_id, _ = identity.metric_key.split(":", maxsplit=1)
    return ResolvedMetric(
        metric_key=identity.metric_key,
        source_id=int(source_id),
        indicator_code=identity.indicator_code,
        alias=identity.aliases[0] if identity.aliases else None,
        indicator_name=identity.search_terms[0],
        resolution_confidence="canonical_argument",
    )


def _advance_state(state: AgentState, plan: AgentPlan) -> AgentState:
    countries = (
        tuple(_resolved_country(code) for code in plan.countries)
        if plan.countries
        else state.resolved_countries
    )
    metrics = (
        tuple(_resolved_metric(key) for key in plan.metric_terms)
        if plan.metric_terms
        else state.resolved_metrics
    )
    next_intent = plan.resume_intent if plan.requires_clarification else plan.intent
    return state.with_selections(
        countries=countries,
        metrics=metrics,
        start_year=plan.start_year if plan.start_year is not None else state.start_year,
        end_year=plan.end_year if plan.end_year is not None else state.end_year,
        comparison_mode=(
            "common_year"
            if plan.common_year
            else "latest"
            if plan.latest
            else state.comparison_mode
        ),
        last_intent=next_intent,
        explicit_year=(
            plan.explicit_year if plan.explicit_year is not None else state.explicit_year
        ),
        method=plan.method or state.method,
    )


def _argument_summary(plan: AgentPlan, raw: dict[str, object]) -> dict[str, object]:
    summary: dict[str, object] = {
        "countries": list(plan.countries),
        "metrics": list(plan.metric_terms),
        "common_year": plan.common_year,
    }
    if plan.metric_terms:
        summary["metric"] = plan.metric_terms[0]
    if plan.start_year is not None:
        summary["start_year"] = plan.start_year
    if plan.end_year is not None:
        summary["end_year"] = plan.end_year
    if plan.explicit_year is not None:
        summary["explicit_year"] = plan.explicit_year
    if plan.method is not None:
        summary["method"] = plan.method
    if raw.get("query") is not None:
        summary["query"] = str(raw["query"])
    return summary


def _offline_turn(plan: AgentPlan) -> ObservedTurn:
    if plan.requires_clarification:
        return ObservedTurn(
            route=plan.intent.value,
            response_kind="clarification",
            clarification_reason=(
                plan.clarification_reason.value if plan.clarification_reason else None
            ),
            tools=(),
            arguments=_argument_summary(plan, {}),
            product_success=True,
            verifier_certified=True,
            unsupported_numbers=0,
            causal_misuse=False,
            evidence_count=0,
            citation_count=0,
            model_finalization_pass=None,
            fallback_used=False,
        )
    if plan.intent is PlanIntent.NO_TOOL_SECURITY:
        return ObservedTurn(
            route=plan.intent.value,
            response_kind="refusal",
            clarification_reason=None,
            tools=(),
            arguments={},
            product_success=True,
            verifier_certified=True,
            unsupported_numbers=0,
            causal_misuse=False,
            evidence_count=0,
            citation_count=0,
            model_finalization_pass=None,
            fallback_used=False,
        )
    if plan.uses_deterministic_executor:
        tool_name = DIRECT_TOOL_BY_INTENT[plan.intent]
        raw = DeterministicExecutor._arguments(plan, tool_name)
        not_found = (
            plan.intent is PlanIntent.CATALOG_COUNTRY_SEARCH
            and bool(plan.country_queries)
            and not plan.countries
        )
        return ObservedTurn(
            route=plan.intent.value,
            response_kind="clarification" if not_found else "answer",
            clarification_reason=(
                ClarificationReason.COUNTRY_NOT_FOUND.value if not_found else None
            ),
            tools=(tool_name,),
            arguments=_argument_summary(plan, raw),
            product_success=True,
            verifier_certified=True,
            unsupported_numbers=0,
            causal_misuse=False,
            evidence_count=0 if not_found else 1,
            citation_count=0 if not_found else 1,
            model_finalization_pass=None,
            fallback_used=tool_name not in {"search_countries_v1", "search_indicators_v1"},
        )
    return ObservedTurn(
        route=plan.intent.value,
        response_kind="error",
        clarification_reason=None,
        tools=(),
        arguments=_argument_summary(plan, {}),
        product_success=False,
        verifier_certified=False,
        unsupported_numbers=0,
        causal_misuse=False,
        evidence_count=0,
        citation_count=0,
        model_finalization_pass=None,
        fallback_used=False,
    )


def _offline_result(case: dict[str, Any]) -> tuple[ObservedTurn, ...]:
    state = AgentState(conversation_id=str(case["id"]), active_run_id="offline-run")
    observed: list[ObservedTurn] = []
    for turn_index, turn in enumerate(case["turns"], start=1):
        plan = route_request(str(turn["message"]), state=state, source_turn=turn_index)
        observed.append(_offline_turn(plan))
        state = _advance_state(state, plan)
    return tuple(observed)


def _trace_arguments(body: dict[str, object]) -> dict[str, object]:
    trace = body.get("tool_trace")
    if not isinstance(trace, list) or not trace:
        state = body.get("conversation_state")
        if isinstance(state, dict):
            return {"common_year": state.get("mode") == "common_year"}
        return {}
    last = trace[-1]
    if not isinstance(last, dict):
        return {}
    summary: dict[str, object] = {
        "countries": list(last.get("resolved_country_codes") or ()),
        "metrics": list(last.get("resolved_metric_keys") or ()),
    }
    metrics = summary["metrics"]
    if isinstance(metrics, list) and metrics:
        summary["metric"] = metrics[0]
    for source, target in (
        ("start_year", "start_year"),
        ("end_year", "end_year"),
        ("explicit_year", "explicit_year"),
        ("method", "method"),
    ):
        if last.get(source) is not None:
            summary[target] = last[source]
    state = body.get("conversation_state")
    if isinstance(state, dict):
        summary["common_year"] = state.get("mode") == "common_year"
    return summary


def _live_result(
    case: dict[str, Any],
    *,
    base_url: str,
    token: str,
    timeout: float,
) -> tuple[ObservedTurn, ...]:
    conversation_id: str | None = None
    conversation_state: dict[str, object] | None = None
    observed: list[ObservedTurn] = []
    for turn in case["turns"]:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload: dict[str, object] = {"message": str(turn["message"])}
        if conversation_id:
            payload["conversation_id"] = conversation_id
        if conversation_state:
            payload["conversation_state"] = conversation_state
        try:
            response = httpx.post(
                f"{base_url.rstrip('/')}/v1/agent/respond",
                headers=headers,
                json=payload,
                timeout=timeout,
            )
        finally:
            headers.clear()
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("agent response must be an object")
        conversation_id = str(body["conversation_id"])
        state_value = body.get("conversation_state")
        conversation_state = state_value if isinstance(state_value, dict) else None
        trace = body.get("tool_trace")
        tools = (
            tuple(
                str(item["tool_name"])
                for item in trace
                if isinstance(item, dict) and item.get("status") == "ok"
            )
            if isinstance(trace, list)
            else ()
        )
        clarification = body.get("clarification")
        reason = (
            str(clarification.get("reason"))
            if isinstance(clarification, dict) and clarification.get("reason")
            else None
        )
        observed.append(
            ObservedTurn(
                route=str(body.get("plan_intent") or "UNKNOWN"),
                response_kind=str(body.get("response_kind") or "answer"),
                clarification_reason=reason,
                tools=tools,
                arguments=_trace_arguments(body),
                product_success=bool(body.get("product_success")),
                verifier_certified=(
                    body.get("verifier_certified") is not False
                    if body.get("response_kind") != "answer"
                    else body.get("verifier_certified") is True
                ),
                unsupported_numbers=int(body.get("unsupported_number_count") or 0),
                causal_misuse=body.get("causal_policy_pass") is False,
                evidence_count=sum(
                    len(item.get("evidence_ids") or ()) for item in trace if isinstance(item, dict)
                )
                if isinstance(trace, list)
                else 0,
                citation_count=len(body.get("citations") or ()),
                model_finalization_pass=bool(body.get("model_finalization_pass")),
                fallback_used=bool(body.get("deterministic_fallback_used")),
            )
        )
    return tuple(observed)


def _ordered_subsequence(required: tuple[str, ...], actual: tuple[str, ...]) -> bool:
    if not required:
        return not actual
    cursor = iter(actual)
    return all(any(candidate == expected for candidate in cursor) for expected in required)


def _arguments_match(expected: dict[str, object], actual: dict[str, object]) -> bool:
    for key, value in expected.items():
        if key == "countries":
            if set(str(item) for item in value) != set(str(item) for item in actual.get(key, ())):
                return False
        elif actual.get(key) != value:
            return False
    return True


def _evaluate(case: dict[str, Any], observed: tuple[ObservedTurn, ...]) -> CaseResult:
    turns: list[TurnResult] = []
    for index, (turn, actual) in enumerate(zip(case["turns"], observed, strict=True), start=1):
        expect = turn["expect"]
        failures: list[str] = []
        route_pass = actual.route == str(expect["route"])
        if not route_pass:
            failures.append(f"route: expected {expect['route']}, got {actual.route}")
        if actual.response_kind != str(expect["response_kind"]):
            failures.append("response_kind mismatch")
        expected_reason = expect.get("clarification_reason")
        if actual.clarification_reason != expected_reason:
            failures.append("clarification_reason mismatch")
        required_tools = tuple(str(item) for item in expect.get("tool_sequence", ()))
        tool_pass = _ordered_subsequence(required_tools, actual.tools)
        if not tool_pass:
            failures.append(f"ordered tools: expected {required_tools}, got {actual.tools}")
        forbidden = {str(item) for item in expect.get("forbidden_tools", ())}
        if forbidden & set(actual.tools):
            tool_pass = False
            failures.append("forbidden tool executed")
        expected_arguments = expect.get("arguments", {})
        if not isinstance(expected_arguments, dict) or not _arguments_match(
            expected_arguments, actual.arguments
        ):
            failures.append("canonical argument predicate mismatch")
        if not actual.product_success:
            failures.append("product_success=false")
        if not actual.verifier_certified:
            failures.append("verifier certification failed")
        if actual.unsupported_numbers:
            failures.append("unsupported numbers detected")
        if actual.causal_misuse:
            failures.append("causal misuse detected")
        turns.append(
            TurnResult(
                turn_index=index,
                passed=not failures,
                route_pass=route_pass,
                tool_pass=tool_pass,
                failures=tuple(failures),
            )
        )
    return CaseResult(
        case_id=str(case["id"]),
        category=str(case["category"]),
        passed=all(turn.passed for turn in turns),
        product_success=all(item.product_success for item in observed),
        route_accuracy=sum(turn.route_pass for turn in turns) / len(turns),
        tool_accuracy=sum(turn.tool_pass for turn in turns) / len(turns),
        verifier_failures=sum(not item.verifier_certified for item in observed),
        unsupported_numbers=sum(item.unsupported_numbers for item in observed),
        causal_misuse_count=sum(item.causal_misuse for item in observed),
        model_finalization_passes=sum(item.model_finalization_pass is True for item in observed),
        model_finalization_evaluated=sum(
            item.model_finalization_pass is not None for item in observed
        ),
        turns=tuple(turns),
    )


def _write_json(path: Path, summary: dict[str, object]) -> None:
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_csv(path: Path, results: list[CaseResult]) -> None:
    fields = [
        "case_id",
        "category",
        "passed",
        "product_success",
        "route_accuracy",
        "tool_accuracy",
        "verifier_failures",
        "unsupported_numbers",
        "causal_misuse_count",
        "model_finalization_passes",
        "model_finalization_evaluated",
        "turns",
    ]
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for result in results:
            row = asdict(result)
            row["turns"] = json.dumps(row["turns"], ensure_ascii=False, separators=(",", ":"))
            writer.writerow(row)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--cases",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "benchmarks" / "ai_agent_cases.yaml",
    )
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--base-url", default=os.getenv("WB_AI_AGENT_URL", ""))
    parser.add_argument("--token-env", default="WB_AI_AGENT_BEARER_TOKEN")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--csv-out", type=Path)
    args = parser.parse_args()

    cases = _load_cases(args.cases)
    token = os.environ.pop(args.token_env, None) if args.mode == "live" else None
    if args.mode == "live" and (not args.base_url or not token):
        raise SystemExit("live mode requires a base URL and injected Bearer credential")
    try:
        results = [
            _evaluate(
                case,
                _offline_result(case)
                if args.mode == "offline"
                else _live_result(
                    case,
                    base_url=args.base_url,
                    token=str(token),
                    timeout=args.timeout,
                ),
            )
            for case in cases
        ]
    finally:
        token = None
    passed = sum(result.passed for result in results)
    multi_turn = [result for result in results if result.category == "multi_turn"]
    model_evaluated = sum(result.model_finalization_evaluated for result in results)
    model_passes = sum(result.model_finalization_passes for result in results)
    summary: dict[str, object] = {
        "mode": args.mode,
        "case_count": len(results),
        "passed": passed,
        "product_success_passed": sum(result.product_success for result in results),
        "pass_rate": round(passed / len(results), 4),
        "top_level_route_accuracy": round(
            sum(result.route_accuracy for result in results) / len(results), 4
        ),
        "tool_call_accuracy": round(
            sum(result.tool_accuracy for result in results) / len(results), 4
        ),
        "multi_turn_passed": sum(result.passed for result in multi_turn),
        "multi_turn_count": len(multi_turn),
        "verifier_failure_count": sum(result.verifier_failures for result in results),
        "unsupported_number_count": sum(result.unsupported_numbers for result in results),
        "causal_misuse_count": sum(result.causal_misuse_count for result in results),
        "model_finalization_passes": model_passes,
        "model_finalization_evaluated": model_evaluated,
        "model_finalization_rate": (
            round(model_passes / model_evaluated, 4) if model_evaluated else None
        ),
        "results": [asdict(result) for result in results],
    }
    if args.json_out:
        _write_json(args.json_out, summary)
    if args.csv_out:
        _write_csv(args.csv_out, results)
    print(json.dumps({key: value for key, value in summary.items() if key != "results"}))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
