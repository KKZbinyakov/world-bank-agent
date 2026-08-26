"""Contract tests for the application-owned analytical router."""

# ruff: noqa: RUF001 -- Russian benchmark prompts are intentional.

from __future__ import annotations

from pathlib import Path

import yaml

from wb_insight.agent.deterministic_router import country_identity, route_request
from wb_insight.agent.metric_resolution import metric_identity
from wb_insight.agent.models import AgentState, ResolvedCountry, ResolvedMetric

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "benchmarks" / "ai_agent_cases.yaml"


def _country(code: str) -> ResolvedCountry:
    identity = country_identity(code)
    assert identity is not None
    return ResolvedCountry(
        country_code=identity.code,
        country_name=identity.name,
        country_name_ru=identity.name_ru,
        resolution_confidence="canonical_argument",
    )


def _metric(key: str) -> ResolvedMetric:
    identity = metric_identity(key)
    assert identity is not None
    source_id, _ = key.split(":", maxsplit=1)
    return ResolvedMetric(
        metric_key=key,
        source_id=int(source_id),
        indicator_code=identity.indicator_code,
        alias=identity.aliases[0],
        indicator_name=identity.search_terms[0],
        resolution_confidence="canonical_argument",
    )


def _advance(state: AgentState, plan: object) -> AgentState:
    from wb_insight.agent.deterministic_router import AgentPlan

    assert isinstance(plan, AgentPlan)
    countries = (
        tuple(_country(code) for code in plan.countries)
        if plan.countries
        else state.resolved_countries
    )
    metrics = (
        tuple(_metric(key) for key in plan.metric_terms)
        if plan.metric_terms
        else state.resolved_metrics
    )
    return state.with_selections(
        countries=countries,
        metrics=metrics,
        start_year=plan.start_year if plan.start_year is not None else state.start_year,
        end_year=plan.end_year if plan.end_year is not None else state.end_year,
        comparison_mode="common_year" if plan.common_year else state.comparison_mode,
        last_intent=plan.resume_intent if plan.requires_clarification else plan.intent,
        explicit_year=(
            plan.explicit_year if plan.explicit_year is not None else state.explicit_year
        ),
        method=plan.method or state.method,
    )


def test_all_28_benchmark_cases_have_the_expected_typed_route_per_turn() -> None:
    payload = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    assert payload["version"] == 2
    assert len(payload["cases"]) == 28

    observed_turns = 0
    for case in payload["cases"]:
        state = AgentState(conversation_id=case["id"], active_run_id="run-1")
        for index, turn in enumerate(case["turns"], start=1):
            plan = route_request(turn["message"], state=state, source_turn=index)
            assert plan.intent.value == turn["expect"]["route"], case["id"]
            expected_reason = turn["expect"].get("clarification_reason")
            if plan.requires_clarification:
                assert (
                    plan.clarification_reason.value if plan.clarification_reason else None
                ) == expected_reason, case["id"]
            state = _advance(state, plan)
            observed_turns += 1

    assert observed_turns == 31


def test_router_extracts_canonical_timeseries_fields_without_model_planning() -> None:
    plan = route_request("Покажи ВВП на душу населения России с 2020 по 2024 год.")

    assert plan.intent.value == "TIMESERIES"
    assert plan.countries == ("RUS",)
    assert plan.metric_terms == ("2:NY.GDP.PCAP.CD",)
    assert (plan.start_year, plan.end_year) == (2020, 2024)
    assert plan.route_confidence == "high"
    assert plan.uses_deterministic_executor
    assert not plan.uses_bounded_planner


def test_router_preserves_reversed_years_for_typed_clarification() -> None:
    plan = route_request("Покажи ВВП на душу населения России с 2024 по 2000 год.")

    assert plan.intent.value == "CLARIFICATION_REQUIRED"
    assert plan.requires_clarification
    assert plan.clarification_reason is not None
    assert plan.clarification_reason.value == "INVALID_YEAR_RANGE"
    assert (plan.start_year, plan.end_year) == (2024, 2000)
    assert not plan.uses_deterministic_executor


def test_equal_and_forward_year_windows_remain_valid() -> None:
    equal = route_request("Покажи ВВП на душу населения России с 2024 по 2024 год.")
    forward = route_request("Покажи ВВП на душу населения России с 2000 по 2024 год.")

    assert equal.intent.value == "TIMESERIES"
    assert (equal.start_year, equal.end_year) == (2024, 2024)
    assert equal.uses_deterministic_executor
    assert forward.intent.value == "TIMESERIES"
    assert (forward.start_year, forward.end_year) == (2000, 2024)
    assert forward.uses_deterministic_executor


def test_correlation_requires_explicit_country_scope_and_retains_method() -> None:
    plan = route_request("Оцени ранговую связь безработицы и инфляции методом Спирмена.")

    assert plan.clarification_reason is not None
    assert plan.clarification_reason.value == "MISSING_COUNTRY"
    assert plan.method == "spearman"
    assert plan.resume_intent is not None
    assert plan.resume_intent.value == "CORRELATION"

    scoped = route_request("Корреляция инфляции и безработицы России методом Спирмена.")
    assert scoped.x_metric_term == "2:FP.CPI.TOTL.ZG"
    assert scoped.y_metric_term == "2:SL.UEM.TOTL.ZS"


def test_multi_turn_country_addition_and_metric_replacement_are_state_owned() -> None:
    state = AgentState(conversation_id="conversation", active_run_id="run-1")
    first = route_request("Сравни Россию и Казахстан по ВВП на душу населения.", state=state)
    state = _advance(state, first)

    added = route_request("А теперь добавь Турцию.", state=state, source_turn=2)
    assert added.intent.value == "COMPARE"
    assert added.countries == ("RUS", "KAZ", "TUR")
    assert added.added_countries == ("TUR",)
    assert added.metric_terms == ("2:NY.GDP.PCAP.CD",)

    state = AgentState(
        conversation_id="metric-change",
        active_run_id="run-1",
        resolved_countries=(_country("DEU"), _country("FRA")),
        resolved_metrics=(_metric("2:SL.UEM.TOTL.ZS"),),
        last_intent=first.intent,
    )
    changed = route_request(
        "Теперь вместо безработицы возьми инфляцию.", state=state, source_turn=2
    )
    assert changed.intent.value == "COMPARE"
    assert changed.countries == ("DEU", "FRA")
    assert changed.metric_terms == ("2:FP.CPI.TOTL.ZG",)


def test_run_change_discards_all_catalog_dependent_conversation_state() -> None:
    state = AgentState(
        conversation_id="conversation",
        active_run_id="old-run",
        resolved_countries=(_country("RUS"),),
        resolved_metrics=(_metric("2:NY.GDP.PCAP.CD"),),
        start_year=2020,
        end_year=2024,
        last_successful_value_tool="get_timeseries_v1",
    )

    changed = state.for_run("new-run")

    assert changed.active_run_id == "new-run"
    assert changed.resolved_countries == ()
    assert changed.resolved_metrics == ()
    assert changed.last_successful_value_tool is None
    assert changed.state_revision == state.state_revision + 1
