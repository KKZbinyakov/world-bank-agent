"""Production-shaped semantic evidence regressions for deterministic comparisons."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from wb_insight.agent.models import (
    AgentRequest,
    DraftClaim,
    DraftSection,
    EvidenceKind,
    EvidenceLedger,
    ResponsesTurnRequest,
    ResponsesTurnResult,
    StructuredDraft,
)
from wb_insight.agent.orchestrator import AgentOrchestrator
from wb_insight.agent.verifier import (
    EvidenceVerifier,
    deterministic_compare_draft,
    deterministic_correlation_draft,
    deterministic_evidence_draft,
    render_verified_draft,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "compare_rus_kaz_gdp_per_capita_2024.json"
RUN_ID = "run-compare-sanitized"


def _compare_envelope() -> dict[str, object]:
    loaded = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _compare_ledger() -> EvidenceLedger:
    return EvidenceLedger().extend_from_tool_result(
        tool_name="compare_countries_v1",
        envelope=_compare_envelope(),
        active_run_id=RUN_ID,
    )


def _draft(*claims: DraftClaim) -> StructuredDraft:
    return StructuredDraft(
        sections=(DraftSection(claim_ids=tuple(claim.claim_id for claim in claims)),),
        claims=claims,
    )


def test_compare_fixture_preserves_exact_quantity_semantics_and_units() -> None:
    ledger = _compare_ledger()
    by_pointer = {item.json_pointer: item for item in ledger.entries}

    assert by_pointer["/data/mean"].value == 14558.26497837255
    assert by_pointer["/data/mean"].kind is EvidenceKind.MEAN
    assert by_pointer["/data/median"].kind is EvidenceKind.MEDIAN
    assert by_pointer["/data/entries/0/value"].value == 14961.8974609375
    assert by_pointer["/data/entries/1/value"].value == 14154.6324958076
    assert by_pointer["/data/entries/0/value"].kind is EvidenceKind.OBSERVATION
    assert by_pointer["/data/entries/1/value"].kind is EvidenceKind.OBSERVATION

    for pointer in ("/data/entries/0/rank", "/data/entries/1/rank"):
        assert by_pointer[pointer].kind is EvidenceKind.RANK
        assert by_pointer[pointer].unit is None
        assert by_pointer[pointer].display_unit is None
    assert by_pointer["/data/entries/0/rank"].value == 1
    assert by_pointer["/data/entries/1/rank"].value == 2

    for index in (0, 1):
        percent = by_pointer[f"/data/entries/{index}/percent_difference_from_median"]
        assert percent.kind is EvidenceKind.PERCENT_DIFFERENCE_FROM_MEDIAN
        assert percent.unit == "%"
        assert percent.display_unit == "%"
        for field, kind in (
            ("difference_from_mean", EvidenceKind.DIFFERENCE_FROM_MEAN),
            ("difference_from_median", EvidenceKind.DIFFERENCE_FROM_MEDIAN),
        ):
            difference = by_pointer[f"/data/entries/{index}/{field}"]
            assert difference.kind is kind
            assert difference.display_unit == "US$ / person"


def test_compare_draft_renders_observations_once_without_internal_schema_dump() -> None:
    ledger = _compare_ledger()
    draft = deterministic_compare_draft(ledger)
    verification = EvidenceVerifier().verify(draft, ledger, active_run_id=RUN_ID)

    assert verification.valid
    rendered = render_verified_draft(draft, verification)
    assert rendered.count("14961.90 US$ / person, 2024") == 1
    assert rendered.count("14154.63 US$ / person, 2024") == 1
    assert "1 US$ / person" not in rendered
    assert "2 US$ / person" not in rendered
    assert "403.632" not in rendered
    assert "2.772531" not in rendered
    assert "14558.264" not in rendered
    assert [claim.kind for claim in draft.claims].count("fact") == 2
    assert [claim.kind for claim in draft.claims].count("ranking") == 2


def test_verifier_rejects_rank_or_percent_as_gdp_observation() -> None:
    ledger = _compare_ledger()
    by_pointer = {item.json_pointer: item for item in ledger.entries}
    rank = by_pointer["/data/entries/0/rank"]
    percent = by_pointer["/data/entries/0/percent_difference_from_median"]

    wrong_rank = DraftClaim(
        claim_id="wrong-rank",
        kind="fact",
        text="Russian Federation GDP per capita = 1 US$ / person in 2024.",
        country="RUS",
        metric_key="2:NY.GDP.PCAP.CD",
        year=2024,
        numeric_value=1,
        unit="US$ / person",
        evidence_kind=EvidenceKind.OBSERVATION,
        evidence_refs=(rank.evidence_id,),
    )
    wrong_percent = DraftClaim(
        claim_id="wrong-percent",
        kind="calculated",
        text="Difference = 2.7725315012783307 US$ / person in 2024.",
        country="RUS",
        metric_key="2:NY.GDP.PCAP.CD",
        year=2024,
        numeric_value=2.7725315012783307,
        unit="US$ / person",
        evidence_kind=EvidenceKind.DIFFERENCE_FROM_MEAN,
        evidence_refs=(percent.evidence_id,),
    )

    result = EvidenceVerifier().verify(
        _draft(wrong_rank, wrong_percent),
        ledger,
        active_run_id=RUN_ID,
    )
    codes = {issue.code for issue in result.issues}
    assert not result.valid
    assert "semantic_kind_mismatch" in codes
    assert "unsupported_number" in codes


def test_verifier_accepts_correctly_typed_compare_claims() -> None:
    ledger = _compare_ledger()
    by_pointer = {item.json_pointer: item for item in ledger.entries}
    observation = by_pointer["/data/entries/0/value"]
    percent = by_pointer["/data/entries/0/percent_difference_from_median"]
    claims = (
        DraftClaim(
            claim_id="observation",
            kind="fact",
            text="Russian Federation: 14961.90 US$ / person in 2024.",
            country="RUS",
            metric_key="2:NY.GDP.PCAP.CD",
            year=2024,
            numeric_value=observation.value,
            unit="US$ / person",
            evidence_kind=EvidenceKind.OBSERVATION,
            evidence_refs=(observation.evidence_id,),
        ),
        DraftClaim(
            claim_id="percent",
            kind="percentage",
            text="Deviation from the median: 2.7725315012783307% in 2024.",
            country="RUS",
            metric_key="2:NY.GDP.PCAP.CD",
            year=2024,
            numeric_value=percent.value,
            unit="%",
            evidence_kind=EvidenceKind.PERCENT_DIFFERENCE_FROM_MEDIAN,
            evidence_refs=(percent.evidence_id,),
        ),
    )

    assert EvidenceVerifier().verify(_draft(*claims), ledger, active_run_id=RUN_ID).valid


def test_compare_citations_are_typed_and_duplicate_observations_are_removed() -> None:
    ledger = _compare_ledger()
    duplicate_observation_refs = tuple(
        item.evidence_id for item in ledger.entries if item.kind is EvidenceKind.OBSERVATION
    )

    citations = AgentOrchestrator._citations(ledger, duplicate_observation_refs)

    assert len(duplicate_observation_refs) == 4
    assert len(citations) == 2
    assert {citation.country for citation in citations} == {"RUS", "KAZ"}
    assert {citation.kind for citation in citations} == {EvidenceKind.OBSERVATION}
    assert {citation.unit for citation in citations} == {"US$ / person"}


class _CompareGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def current_run(self) -> dict[str, object]:
        return {"request_id": "req-run", "data": {"run_id": RUN_ID}}

    def invoke_tool(
        self,
        name: str,
        arguments: Mapping[str, object],
    ) -> dict[str, object]:
        self.calls.append((name, dict(arguments)))
        return _compare_envelope()


class _InvalidFinalizer:
    def create_response(self, request: ResponsesTurnRequest) -> ResponsesTurnResult:
        del request
        return ResponsesTurnResult(response_id="model-final", draft_validation_failed=True)


def test_exact_compare_response_remains_a_successful_verified_product() -> None:
    gateway = _CompareGateway()
    response = AgentOrchestrator(ai_client=_InvalidFinalizer(), gateway=gateway).respond(
        AgentRequest(message="Сравни Россию и Казахстан по ВВП на душу населения.")
    )

    assert gateway.calls == [
        (
            "compare_countries_v1",
            {
                "countries": ["RUS", "KAZ"],
                "metric": "2:NY.GDP.PCAP.CD",
                "descending": True,
            },
        )
    ]
    assert response.product_success
    assert response.verifier_certified
    assert response.unsupported_number_count == 0
    assert response.deterministic_fallback_used
    assert response.answer.count("14961.90 US$ / person, 2024") == 1
    assert response.answer.count("14154.63 US$ / person, 2024") == 1
    assert len(response.citations) == 4


def test_shared_ledger_semantics_for_timeseries_trend_and_correlation() -> None:
    timeseries = EvidenceLedger().extend_from_tool_result(
        tool_name="get_timeseries_v1",
        active_run_id="run-1",
        envelope={
            "request_id": "req-series",
            "data": {
                "run_id": "run-1",
                "start_year": 2024,
                "end_year": 2024,
                "points": [
                    {
                        "run_id": "run-1",
                        "source_id": 2,
                        "indicator_code": "NY.GDP.PCAP.CD",
                        "indicator_alias": "gdp_per_capita",
                        "unit": "current US$",
                        "display_unit": "US$ / person",
                        "country_code": "RUS",
                        "country_name": "Russian Federation",
                        "year": 2024,
                        "value": 14961.8974609375,
                    }
                ],
            },
        },
    )
    timeseries_value = next(
        item for item in timeseries.entries if item.kind is EvidenceKind.OBSERVATION
    )
    assert timeseries_value.display_unit == "US$ / person"
    assert (
        EvidenceVerifier()
        .verify(deterministic_evidence_draft(timeseries), timeseries, active_run_id="run-1")
        .valid
    )

    trend = EvidenceLedger().extend_from_tool_result(
        tool_name="calculate_trend_v1",
        active_run_id="run-1",
        envelope={
            "request_id": "req-trend",
            "data": {
                "run_id": "run-1",
                "country_code": "RUS",
                "source_id": 2,
                "indicator_code": "NY.GDP.PCAP.CD",
                "indicator_alias": "gdp_per_capita",
                "unit": "current US$",
                "display_unit": "US$ / person",
                "start_year": 2020,
                "end_year": 2024,
                "start_value": 10000.0,
                "end_value": 14961.8974609375,
                "observation_count": 5,
                "missing_count": 0,
                "absolute_change": 4961.8974609375,
                "percent_change": 49.618974609375,
                "cagr_percent": 10.590312,
                "average_annual_change": 1240.474365234375,
                "linear_slope_per_year": 1200.0,
                "annualized_change_volatility_percent": 2.5,
                "evidence": [],
            },
        },
    )
    trend_by_kind = {item.kind: item for item in trend.entries if item.value is not None}
    assert trend_by_kind[EvidenceKind.TREND_ABSOLUTE_CHANGE].display_unit == "US$ / person"
    assert (
        trend_by_kind[EvidenceKind.TREND_LINEAR_SLOPE_PER_YEAR].display_unit
        == "US$ / person / year"
    )
    assert trend_by_kind[EvidenceKind.TREND_PERCENT_CHANGE].display_unit == "%"
    assert trend_by_kind[EvidenceKind.OBSERVATION_COUNT].unit is None
    assert (
        EvidenceVerifier()
        .verify(deterministic_evidence_draft(trend), trend, active_run_id="run-1")
        .valid
    )

    correlation = EvidenceLedger().extend_from_tool_result(
        tool_name="calculate_correlation_v1",
        active_run_id="run-1",
        envelope={
            "request_id": "req-correlation",
            "data": {
                "run_id": "run-1",
                "method": "pearson",
                "x_source_id": 2,
                "x_indicator_code": "NY.GDP.PCAP.CD",
                "x_indicator_alias": "gdp_per_capita",
                "x_unit": "current US$",
                "x_display_unit": "US$ / person",
                "y_source_id": 2,
                "y_indicator_code": "SP.DYN.LE00.IN",
                "y_indicator_alias": "life_expectancy",
                "y_unit": "years",
                "y_display_unit": "years",
                "coefficient": 0.8,
                "sample_size": 3,
                "dropped_pairs": 0,
                "countries_used": ["RUS"],
                "years_used": [2022, 2023, 2024],
                "pairs": [
                    {"country_code": "RUS", "year": 2022, "x_value": 10.0, "y_value": 70.0},
                    {"country_code": "RUS", "year": 2023, "x_value": 11.0, "y_value": 71.0},
                    {"country_code": "RUS", "year": 2024, "x_value": 12.0, "y_value": 72.0},
                ],
                "warnings": ["Correlation does not imply causation."],
            },
        },
    )
    coefficient = next(
        item for item in correlation.entries if item.kind is EvidenceKind.CORRELATION_COEFFICIENT
    )
    sample = next(item for item in correlation.entries if item.kind is EvidenceKind.SAMPLE_SIZE)
    x_value = next(item for item in correlation.entries if item.json_pointer.endswith("/x_value"))
    y_value = next(item for item in correlation.entries if item.json_pointer.endswith("/y_value"))
    assert coefficient.unit is None
    assert sample.unit is None
    assert x_value.display_unit == "US$ / person"
    assert y_value.display_unit == "years"
    assert (
        EvidenceVerifier()
        .verify(deterministic_correlation_draft(correlation), correlation, active_run_id="run-1")
        .valid
    )
