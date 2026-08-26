"""Direct Tool API execution tests for typed analytical plans."""

# ruff: noqa: RUF001 -- Russian routing examples are intentional.

from __future__ import annotations

from collections.abc import Mapping

import pytest

from wb_insight.agent.deterministic_executor import (
    DIRECT_TOOL_BY_INTENT,
    DeterministicExecutor,
    DeterministicPlanError,
)
from wb_insight.agent.deterministic_router import AgentPlan, route_request
from wb_insight.agent.models import AgentState, PlanIntent
from wb_insight.agent.orchestrator import AgentOrchestrator
from wb_insight.agent.tool_contracts import TOOL_CONTRACT_BY_NAME
from wb_insight.agent.verifier import (
    EvidenceVerifier,
    deterministic_correlation_draft,
    deterministic_evidence_draft,
)
from wb_insight.analytics.models import TimeseriesPoint
from wb_insight.analytics.statistics import calculate_correlation, calculate_trend


class RecordingGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def invoke_tool(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
        self.calls.append((name, dict(arguments)))
        if name == "search_countries_v1":
            matches = (
                []
                if arguments.get("query") == "XXXNOTREAL"
                else [{"country_code": "RUS", "country_name": "Russian Federation"}]
            )
            data: dict[str, object] = {"run_id": "run-1", "matches": matches}
        elif name == "search_indicators_v1":
            data = {
                "run_id": "run-1",
                "matches": [
                    {
                        "source_id": 2,
                        "indicator_code": "NY.GDP.PCAP.CD",
                        "metric_key": "2:NY.GDP.PCAP.CD",
                        "indicator_name": "GDP per capita",
                    }
                ],
            }
        else:
            data = {
                "run_id": "run-1",
                "country_code": "RUS",
                "country_name": "Russian Federation",
                "source_id": 2,
                "indicator_code": "NY.GDP.PCAP.CD",
                "metric_key": "2:NY.GDP.PCAP.CD",
                "year": 2024,
                "value": 100.0,
                "unit": "USD/person",
                "warnings": [],
            }
        return {
            "request_id": f"request-{len(self.calls)}",
            "tool": name,
            "elapsed_ms": 1.0,
            "data": data,
        }


class TrendGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def invoke_tool(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
        self.calls.append((name, dict(arguments)))
        points = tuple(
            TimeseriesPoint(
                run_id="run-1",
                country_code="RUS",
                country_name="Russian Federation",
                source_id=2,
                indicator_code="NY.GDP.PCAP.CD",
                indicator_alias="gdp_per_capita",
                indicator_name="GDP per capita (current US$)",
                unit="current US$",
                display_unit="USD/person",
                dimensions_json="{}",
                year=year,
                value=float(10_000 + (year - 2010) * 100),
                is_missing=False,
            )
            for year in range(2010, 2025)
        )
        return {
            "request_id": "trend-request",
            "tool": "calculate_trend",
            "elapsed_ms": 1.0,
            "data": calculate_trend(points).model_dump(mode="json"),
        }


class CorrelationGateway:
    def __init__(self, *, insufficient_sample: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        years = range(2000, 2001) if insufficient_sample else range(2000, 2025)
        self.x_points = tuple(
            TimeseriesPoint(
                run_id="run-1",
                country_code="RUS",
                country_name="Russian Federation",
                source_id=2,
                indicator_code="NY.GDP.PCAP.CD",
                indicator_alias="gdp_per_capita",
                indicator_name="GDP per capita (current US$)",
                unit="current US$",
                display_unit="USD/person",
                dimensions_json="{}",
                year=year,
                value=float(10_000 + (year - 2000) * 500),
                is_missing=False,
            )
            for year in years
        )
        self.y_points = tuple(
            TimeseriesPoint(
                run_id="run-1",
                country_code="RUS",
                country_name="Russian Federation",
                source_id=2,
                indicator_code="SP.DYN.LE00.IN",
                indicator_alias="life_expectancy",
                indicator_name="Life expectancy at birth",
                unit="years",
                display_unit="years",
                dimensions_json="{}",
                year=year,
                value=float(65 + (year - 2000) * 0.2),
                is_missing=False,
            )
            for year in years
        )

    def invoke_tool(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]:
        self.calls.append((name, dict(arguments)))
        result = calculate_correlation(
            self.x_points,
            self.y_points,
            method="pearson",
            min_observations=3,
        )
        return {
            "request_id": "correlation-request",
            "tool": "calculate_correlation",
            "elapsed_ms": 1.0,
            "data": result.model_dump(mode="json"),
        }


@pytest.mark.parametrize(
    ("message", "expected_tool"),
    (
        (
            "Покажи ВВП на душу населения России с 2020 по 2024 год.",
            "get_timeseries_v1",
        ),
        ("Покажи последнее значение инфляции России.", "get_country_snapshot_v1"),
        (
            "Как менялся ВВП на душу населения России с 2010 по 2024 год?",
            "calculate_trend_v1",
        ),
        (
            "Сравни Россию и Казахстан по ВВП на душу населения.",
            "compare_countries_v1",
        ),
        (
            "Рассчитай корреляцию инфляции и безработицы России методом Спирмена.",
            "calculate_correlation_v1",
        ),
        ("Покажи качество данных по инфляции России.", "get_data_quality_v1"),
        ("Найди Россию в каталоге стран.", "search_countries_v1"),
        (
            "Какой показатель соответствует ВВП на душу населения?",
            "search_indicators_v1",
        ),
    ),
)
def test_direct_intents_invoke_exactly_one_expected_allowlisted_tool(
    message: str, expected_tool: str
) -> None:
    plan = route_request(message)
    gateway = RecordingGateway()

    result = DeterministicExecutor(gateway).execute(
        plan,
        state=AgentState(conversation_id="conversation", active_run_id="run-1"),
        run_id="run-1",
    )

    assert [name for name, _ in gateway.calls] == [expected_tool]
    assert result.tool_name == expected_tool
    assert result.trace[0].status == "ok"
    assert result.trace[0].argument_fingerprint
    assert set(DIRECT_TOOL_BY_INTENT) == {
        PlanIntent.CATALOG_COUNTRY_SEARCH,
        PlanIntent.CATALOG_METRIC_SEARCH,
        PlanIntent.SNAPSHOT,
        PlanIntent.TIMESERIES,
        PlanIntent.TREND,
        PlanIntent.COMPARE,
        PlanIntent.CORRELATION,
        PlanIntent.DATA_QUALITY,
    }


def test_timeseries_arguments_are_canonical_and_pydantic_validated() -> None:
    plan = route_request("Покажи ВВП на душу населения России с 2020 по 2024 год.")
    gateway = RecordingGateway()

    result = DeterministicExecutor(gateway).execute(
        plan,
        state=AgentState(conversation_id="conversation", active_run_id="run-1"),
        run_id="run-1",
    )

    assert result.arguments == {
        "countries": ["RUS"],
        "metrics": ["2:NY.GDP.PCAP.CD"],
        "start_year": 2020,
        "end_year": 2024,
    }
    assert result.state.last_successful_value_tool == "get_timeseries_v1"
    assert result.state.resolved_countries[0].country_code == "RUS"
    assert result.state.resolved_metrics[0].metric_key == "2:NY.GDP.PCAP.CD"
    assert result.ledger.entries


def test_live_russian_trend_builds_verified_evidence_without_value_error() -> None:
    plan = route_request("Как изменился ВВП на душу населения России с 2010 по 2024 год?")
    gateway = TrendGateway()

    result = DeterministicExecutor(gateway).execute(
        plan,
        state=AgentState(conversation_id="conversation", active_run_id="run-1"),
        run_id="run-1",
    )
    draft = deterministic_evidence_draft(result.ledger)
    verification = EvidenceVerifier().verify(draft, result.ledger, active_run_id="run-1")
    request_model = TOOL_CONTRACT_BY_NAME["calculate_trend_v1"].request_model
    validated_request = request_model.model_validate(result.arguments)

    assert plan.intent is PlanIntent.TREND
    assert plan.countries == ("RUS",)
    assert plan.metric_terms == ("2:NY.GDP.PCAP.CD",)
    assert (plan.start_year, plan.end_year) == (2010, 2024)
    assert gateway.calls == [
        (
            "calculate_trend_v1",
            {
                "country": "RUS",
                "metric": "2:NY.GDP.PCAP.CD",
                "start_year": 2010,
                "end_year": 2024,
            },
        )
    ]
    assert request_model.__name__ == "TrendToolRequest"
    assert validated_request.model_dump(mode="json", exclude_none=True) == result.arguments
    slope = next(
        item
        for item in result.ledger.entries
        if item.json_pointer.endswith("/linear_slope_per_year")
    )
    assert slope.value_kind == "trend_linear_slope_per_year"
    assert slope.year is None
    assert result.tool_name == "calculate_trend_v1"
    assert result.ledger.entries
    assert draft.claims
    assert verification.valid


def test_live_russian_correlation_builds_verified_product_contract() -> None:
    plan = route_request(
        "Посчитай корреляцию Пирсона между ВВП на душу населения и "
        "продолжительностью жизни для России за 2000–2024 годы."
    )
    gateway = CorrelationGateway()

    result = DeterministicExecutor(gateway).execute(
        plan,
        state=AgentState(conversation_id="conversation", active_run_id="run-1"),
        run_id="run-1",
    )
    draft = deterministic_correlation_draft(result.ledger)
    verification = EvidenceVerifier().verify(draft, result.ledger, active_run_id="run-1")
    refs = tuple(dict.fromkeys(ref for claim in draft.claims for ref in claim.evidence_refs))
    citations = AgentOrchestrator._citations(result.ledger, refs)
    request_model = TOOL_CONTRACT_BY_NAME["calculate_correlation_v1"].request_model

    assert plan.intent is PlanIntent.CORRELATION
    assert plan.countries == ("RUS",)
    assert plan.x_metric_term == "2:NY.GDP.PCAP.CD"
    assert plan.y_metric_term == "2:SP.DYN.LE00.IN"
    assert (plan.start_year, plan.end_year, plan.method) == (2000, 2024, "pearson")
    assert gateway.calls == [
        (
            "calculate_correlation_v1",
            {
                "countries": ["RUS"],
                "x_metric": "2:NY.GDP.PCAP.CD",
                "y_metric": "2:SP.DYN.LE00.IN",
                "start_year": 2000,
                "end_year": 2024,
                "method": "pearson",
                "min_observations": 3,
            },
        )
    ]
    assert (
        request_model.model_validate(result.arguments).model_dump(mode="json", exclude_none=True)
        == result.arguments
    )
    assert any(item.value_kind == "correlation_coefficient" for item in result.ledger.entries)
    assert any(item.value_kind == "sample_size" for item in result.ledger.entries)
    assert any(item.json_pointer.endswith("/dropped_pairs") for item in result.ledger.entries)
    y_value = next(
        item for item in result.ledger.entries if item.json_pointer.endswith("/pairs/0/y_value")
    )
    assert y_value.metric_key == "2:SP.DYN.LE00.IN"
    assert {claim.kind for claim in draft.claims} >= {"correlation", "sample_size"}
    assert any("не доказывает причинность" in warning for warning in draft.warnings)
    assert verification.valid
    assert citations
    assert AgentOrchestrator._direct_product_success(
        plan,
        draft=draft,
        verification=verification,
        citations=citations,
        trace=result.trace,
    )


def test_insufficient_correlation_sample_returns_verified_factual_draft() -> None:
    plan = route_request(
        "Посчитай корреляцию Пирсона между ВВП на душу населения и "
        "продолжительностью жизни для России за 2000 год."
    )
    result = DeterministicExecutor(CorrelationGateway(insufficient_sample=True)).execute(
        plan,
        state=AgentState(conversation_id="conversation", active_run_id="run-1"),
        run_id="run-1",
    )

    draft = deterministic_correlation_draft(result.ledger)
    verification = EvidenceVerifier().verify(draft, result.ledger, active_run_id="run-1")

    assert any(claim.kind == "correlation" for claim in draft.claims)
    assert any(claim.kind == "sample_size" for claim in draft.claims)
    assert any("минимального порога" in warning for warning in draft.warnings)
    assert verification.valid
    assert verification.valid


def test_unknown_country_search_becomes_typed_not_found_without_guessing() -> None:
    plan = route_request("Покажи показатель для страны XXXNOTREAL.")
    gateway = RecordingGateway()

    result = DeterministicExecutor(gateway).execute(
        plan,
        state=AgentState(conversation_id="conversation", active_run_id="run-1"),
        run_id="run-1",
    )

    assert result.clarification_reason is not None
    assert result.clarification_reason.value == "COUNTRY_NOT_FOUND"
    assert gateway.calls == [("search_countries_v1", {"query": "XXXNOTREAL", "limit": 20})]


def test_executor_rejects_unknown_or_incomplete_plan_before_gateway() -> None:
    gateway = RecordingGateway()
    plan = AgentPlan(intent=PlanIntent.UNKNOWN)

    with pytest.raises(DeterministicPlanError):
        DeterministicExecutor(gateway).execute(
            plan,
            state=AgentState(conversation_id="conversation", active_run_id="run-1"),
            run_id="run-1",
        )

    assert gateway.calls == []
