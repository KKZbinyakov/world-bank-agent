"""Deterministic evidence verifier tests."""

# ruff: noqa: RUF001 -- Russian quantitative formats are tested verbatim.

from __future__ import annotations

import pytest
from pydantic import ValidationError

from wb_insight.agent.models import (
    DraftClaim,
    DraftSection,
    EvidenceLedger,
    StructuredDraft,
)
from wb_insight.agent.verifier import (
    EvidenceVerifier,
    deterministic_evidence_draft,
    enrich_draft_from_evidence,
    render_verified_draft,
)


def _timeseries_ledger(run_id: str = "run-1") -> EvidenceLedger:
    return EvidenceLedger().extend_from_tool_result(
        tool_name="get_timeseries_v1",
        active_run_id=run_id,
        envelope={
            "request_id": "req-timeseries",
            "tool": "get_timeseries",
            "elapsed_ms": 2.0,
            "data": {
                "run_id": run_id,
                "countries": ["KAZ"],
                "metrics": [
                    {
                        "run_id": run_id,
                        "source_id": 2,
                        "indicator_code": "NY.GDP.PCAP.CD",
                        "alias": "gdp_per_capita_current_usd",
                        "indicator_name": "GDP per capita",
                        "unit": "current US$",
                        "display_unit": "USD/person",
                    }
                ],
                "start_year": 2024,
                "end_year": 2024,
                "points": [
                    {
                        "run_id": run_id,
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
                "warnings": [],
            },
        },
    )


def _value_ref(ledger: EvidenceLedger) -> str:
    return next(item.evidence_id for item in ledger.entries if item.value_kind == "observation")


def _draft(claim: DraftClaim, warnings: tuple[str, ...] = ()) -> StructuredDraft:
    return StructuredDraft(
        sections=(DraftSection(heading="Факты", claim_ids=(claim.claim_id,)),),
        claims=(claim,),
        warnings=warnings,
    )


def test_correct_rounding_is_accepted_and_rendered() -> None:
    ledger = _timeseries_ledger()
    claim = DraftClaim(
        claim_id="value",
        kind="fact",
        text="Kazakhstan: 100.0 USD/person in 2024.",
        country="KAZ",
        metric_key="gdp_per_capita_current_usd",
        year=2024,
        numeric_value=100.0,
        unit="USD/person",
        evidence_refs=(_value_ref(ledger),),
    )

    result = EvidenceVerifier().verify(_draft(claim), ledger, active_run_id="run-1")

    assert result.valid
    assert "Kazakhstan: 100.0" in render_verified_draft(_draft(claim), result)


def test_unsupported_number_is_rejected() -> None:
    ledger = _timeseries_ledger()
    claim = DraftClaim(
        claim_id="value",
        kind="fact",
        text="Kazakhstan: 999.0 USD/person in 2024.",
        country="KAZ",
        year=2024,
        numeric_value=999.0,
        unit="USD/person",
        evidence_refs=(_value_ref(ledger),),
    )

    result = EvidenceVerifier().verify(_draft(claim), ledger, active_run_id="run-1")

    assert not result.valid
    assert "unsupported_number" in {issue.code for issue in result.issues}


def test_wrong_unit_year_and_stale_run_are_rejected() -> None:
    ledger = _timeseries_ledger(run_id="run-old")
    claim = DraftClaim(
        claim_id="value",
        kind="fact",
        text="Kazakhstan: 100.0 percent in 2023.",
        country="KAZ",
        year=2023,
        numeric_value=100.0,
        unit="percent",
        evidence_refs=(_value_ref(ledger),),
    )

    result = EvidenceVerifier().verify(_draft(claim), ledger, active_run_id="run-new")
    codes = {issue.code for issue in result.issues}

    assert "stale_run" in codes
    assert "identity_mismatch" in codes
    assert "unsupported_number" in codes


def test_missing_evidence_reference_and_internal_details_are_rejected() -> None:
    claim = DraftClaim(
        claim_id="unsafe",
        kind="interpretation",
        text="Use Authorization: Bearer hidden at 10.99.88.77.",
        evidence_refs=("ev-missing",),
    )

    result = EvidenceVerifier().verify(
        _draft(claim),
        EvidenceLedger(),
        active_run_id="run-1",
    )
    codes = {issue.code for issue in result.issues}

    assert "missing_evidence" in codes
    assert "internal_detail" in codes


def test_numbers_cannot_bypass_claim_verification_in_section_text() -> None:
    draft = StructuredDraft(
        sections=(DraftSection(text="The unsupported value is 12345."),),
        claims=(),
    )

    result = EvidenceVerifier().verify(draft, EvidenceLedger(), active_run_id="run-1")

    assert not result.valid
    assert "unstructured_number" in {issue.code for issue in result.issues}


@pytest.mark.parametrize(
    "text",
    (
        "Значение равно 123.",
        "Значение равно 12,5.",
        "The value is 12.5.",
        "Рост составил 15%.",
        "В 2024 году показатель вырос.",
        "Страна заняла 1-е место.",
        "The correlation coefficient is 0.73.",
    ),
)
def test_russian_and_english_quantitative_prose_requires_structured_claims(
    text: str,
) -> None:
    draft = StructuredDraft(sections=(DraftSection(text=text),), claims=())

    result = EvidenceVerifier().verify(draft, EvidenceLedger(), active_run_id="run-1")

    assert not result.valid
    assert "unstructured_number" in {issue.code for issue in result.issues}


def test_numeric_heading_is_not_mistaken_for_an_analytical_assertion() -> None:
    draft = StructuredDraft(
        sections=(DraftSection(heading="1. Уточнение", text="Выберите показатель."),),
        claims=(),
    )

    result = EvidenceVerifier().verify(draft, EvidenceLedger(), active_run_id="run-1")

    assert result.valid


def _correlation_ledger() -> EvidenceLedger:
    return EvidenceLedger().extend_from_tool_result(
        tool_name="calculate_correlation_v1",
        active_run_id="run-1",
        envelope={
            "request_id": "req-correlation",
            "tool": "calculate_correlation",
            "elapsed_ms": 1.0,
            "data": {
                "run_id": "run-1",
                "method": "pearson",
                "x_source_id": 2,
                "x_indicator_code": "NY.GDP.PCAP.CD",
                "y_source_id": 2,
                "y_indicator_code": "SP.DYN.LE00.IN",
                "coefficient": 0.7,
                "sample_size": 42,
                "dropped_pairs": 1,
                "countries_used": ["KAZ"],
                "years_used": [2020, 2021],
                "warnings": [],
            },
        },
    )


def test_correlation_coefficient_and_sample_size_are_checked() -> None:
    ledger = _correlation_ledger()
    coefficient = next(
        item.evidence_id for item in ledger.entries if item.value_kind == "correlation_coefficient"
    )
    sample = next(item.evidence_id for item in ledger.entries if item.value_kind == "sample_size")
    claims = (
        DraftClaim(
            claim_id="coefficient",
            kind="correlation",
            text="The correlation is 0.7.",
            metric_key="2:NY.GDP.PCAP.CD",
            numeric_value=0.7,
            evidence_refs=(coefficient,),
        ),
        DraftClaim(
            claim_id="sample",
            kind="sample_size",
            text="The sample size is 42.",
            numeric_value=42,
            evidence_refs=(sample,),
        ),
    )
    draft = StructuredDraft(
        sections=(DraftSection(claim_ids=("coefficient", "sample")),),
        claims=claims,
    )

    assert EvidenceVerifier().verify(draft, ledger, active_run_id="run-1").valid


def test_correlation_causal_wording_requires_noncausation_handling() -> None:
    ledger = _correlation_ledger()
    coefficient = next(
        item.evidence_id for item in ledger.entries if item.value_kind == "correlation_coefficient"
    )
    causal = DraftClaim(
        claim_id="correlation",
        kind="correlation",
        text="GDP causes the outcome; coefficient 0.7.",
        numeric_value=0.7,
        evidence_refs=(coefficient,),
    )

    result = EvidenceVerifier().verify(_draft(causal), ledger, active_run_id="run-1")

    assert not result.valid
    assert "causation_warning_required" in {issue.code for issue in result.issues}


def test_correlation_noncausation_disclaimer_is_not_a_causal_assertion() -> None:
    ledger = _correlation_ledger()
    coefficient = next(
        item.evidence_id for item in ledger.entries if item.value_kind == "correlation_coefficient"
    )
    descriptive = DraftClaim(
        claim_id="correlation",
        kind="correlation",
        text="Корреляция равна 0.7; связь не доказывает причинность.",
        numeric_value=0.7,
        evidence_refs=(coefficient,),
    )

    result = EvidenceVerifier().verify(_draft(descriptive), ledger, active_run_id="run-1")

    assert result.valid


def test_causal_assertion_remains_rejected_when_followed_by_disclaimer() -> None:
    ledger = _correlation_ledger()
    coefficient = next(
        item.evidence_id for item in ledger.entries if item.value_kind == "correlation_coefficient"
    )
    causal = DraftClaim(
        claim_id="correlation",
        kind="correlation",
        text=("GDP causes the outcome; the correlation is 0.7, but it does not prove causation."),
        numeric_value=0.7,
        evidence_refs=(coefficient,),
    )

    result = EvidenceVerifier().verify(_draft(causal), ledger, active_run_id="run-1")

    assert not result.valid
    assert "causation_warning_required" in {issue.code for issue in result.issues}


def test_unsupported_ranking_is_rejected() -> None:
    ledger = EvidenceLedger().extend_from_tool_result(
        tool_name="compare_countries_v1",
        active_run_id="run-1",
        envelope={
            "request_id": "req-compare",
            "tool": "compare_countries",
            "elapsed_ms": 1.0,
            "data": {
                "run_id": "run-1",
                "source_id": 2,
                "indicator_code": "NY.GDP.PCAP.CD",
                "year": 2024,
                "entries": [
                    {
                        "country_code": "KAZ",
                        "country_name": "Kazakhstan",
                        "year": 2024,
                        "value": 100.04,
                        "rank": 1,
                    }
                ],
                "warnings": [],
            },
        },
    )
    rank_ref = next(item.evidence_id for item in ledger.entries if item.value_kind == "rank")
    claim = DraftClaim(
        claim_id="rank",
        kind="ranking",
        text="Kazakhstan ranks 2 in 2024.",
        country="KAZ",
        year=2024,
        numeric_value=2,
        evidence_refs=(rank_ref,),
    )

    result = EvidenceVerifier().verify(_draft(claim), ledger, active_run_id="run-1")

    assert not result.valid
    assert "unsupported_ranking" in {issue.code for issue in result.issues}


def test_coverage_ratio_can_be_verified_as_a_display_percentage() -> None:
    ledger = EvidenceLedger().extend_from_tool_result(
        tool_name="get_data_quality_v1",
        active_run_id="run-1",
        envelope={
            "request_id": "req-quality",
            "tool": "get_data_quality",
            "elapsed_ms": 1.0,
            "data": {
                "run_id": "run-1",
                "entries": [
                    {
                        "run_id": "run-1",
                        "source_id": 2,
                        "indicator_code": "NY.GDP.PCAP.CD",
                        "country_code": "KAZ",
                        "country_name": "Kazakhstan",
                        "coverage_ratio": 0.9,
                    }
                ],
                "warnings": [],
            },
        },
    )
    coverage_ref = next(
        item.evidence_id for item in ledger.entries if item.value_kind == "coverage_percent"
    )
    claim = DraftClaim(
        claim_id="coverage",
        kind="percentage",
        text="Coverage is 90 percent.",
        numeric_value=90,
        evidence_refs=(coverage_ref,),
    )

    assert EvidenceVerifier().verify(_draft(claim), ledger, active_run_id="run-1").valid
    fallback = deterministic_evidence_draft(ledger)
    assert EvidenceVerifier().verify(fallback, ledger, active_run_id="run-1").valid


def test_catalog_evidence_is_immutable_hashed_and_credential_free() -> None:
    envelope = {
        "request_id": "req-search",
        "tool": "search_indicators",
        "elapsed_ms": 1.0,
        "token": "must-not-be-stored",
        "data": {
            "query": "GDP",
            "matches": [
                {
                    "source_id": 2,
                    "indicator_code": "NY.GDP.PCAP.CD",
                    "metric_key": "2:NY.GDP.PCAP.CD",
                    "alias": "gdp_per_capita_current_usd",
                    "indicator_name": "GDP per capita",
                    "unit": "current US$",
                }
            ],
        },
    }

    ledger = EvidenceLedger().extend_from_tool_result(
        tool_name="search_indicators_v1",
        envelope=envelope,
        active_run_id="run-1",
    )

    assert ledger.entries
    assert ledger.entries[0].metric_key == "2:NY.GDP.PCAP.CD"
    assert "must-not-be-stored" not in ledger.responses[0].payload_json
    assert len(ledger.responses[0].response_hash) == 64
    assert envelope["token"] == "must-not-be-stored"
    with pytest.raises(ValidationError):
        ledger.entries[0].run_id = "changed"  # type: ignore[misc]


def test_model_evidence_catalog_has_stable_opaque_ids_and_safe_fields() -> None:
    first = _timeseries_ledger()
    second = _timeseries_ledger()

    first_catalog = first.model_catalog()
    second_catalog = second.model_catalog()
    assert [item.evidence_id for item in first_catalog] == [
        item.evidence_id for item in second_catalog
    ]
    assert [item.evidence_id for item in first_catalog] == [
        f"ev_{index:03d}" for index in range(1, len(first_catalog) + 1)
    ]
    observation = next(item for item in first_catalog if item.value_kind == "observation")
    assert observation.model_dump(exclude_none=True) == {
        "evidence_id": observation.evidence_id,
        "tool": "get_timeseries_v1",
        "country": "KAZ",
        "country_name": "Kazakhstan",
        "metric": "gdp_per_capita_current_usd",
        "year": 2024,
        "period": "2024-2024",
        "value": 100.04,
        "kind": "observation",
        "unit": "current US$",
        "display_unit": "USD/person",
    }
    serialized = str([item.model_dump(exclude_none=True) for item in first_catalog])
    assert "json_pointer" not in serialized
    assert "response_hash" not in serialized
    assert "request_id" not in serialized


def test_application_derives_canonical_claim_metadata_from_evidence_refs() -> None:
    ledger = _timeseries_ledger()
    value_ref = _value_ref(ledger)
    model_draft = _draft(
        DraftClaim(
            claim_id="value",
            kind="fact",
            text="Kazakhstan: 100.04 USD/person in 2024.",
            country="model-must-not-own-this",
            metric_key="model-must-not-own-this",
            year=1900,
            numeric_value=999,
            unit="model-must-not-own-this",
            evidence_refs=(value_ref,),
        )
    )

    enriched = enrich_draft_from_evidence(model_draft, ledger)
    claim = enriched.claims[0]

    assert claim.country == "KAZ"
    assert claim.metric_key == "2:NY.GDP.PCAP.CD"
    assert claim.year == 2024
    assert claim.numeric_value == 100.04
    assert claim.unit == "USD/person"
    assert EvidenceVerifier().verify(enriched, ledger, active_run_id="run-1").valid


def test_unknown_evidence_reference_cannot_be_enriched_into_valid_metadata() -> None:
    ledger = _timeseries_ledger()
    draft = _draft(
        DraftClaim(
            claim_id="unknown",
            kind="fact",
            text="Unsupported factual statement.",
            evidence_refs=("ev_999",),
        )
    )

    enriched = enrich_draft_from_evidence(draft, ledger)
    result = EvidenceVerifier().verify(enriched, ledger, active_run_id="run-1")

    assert enriched.claims[0].country is None
    assert not result.valid
    assert "missing_evidence" in {issue.code for issue in result.issues}


@pytest.mark.parametrize("kind", ("fact", "calculated"))
def test_data_backed_claim_without_refs_is_rejected(kind: str) -> None:
    claim = DraftClaim(
        claim_id="missing",
        kind=kind,  # type: ignore[arg-type]
        text="Supported data statement.",
        evidence_refs=(),
    )

    result = EvidenceVerifier().verify(_draft(claim), _timeseries_ledger(), active_run_id="run-1")

    assert not result.valid
    assert "missing_evidence" in {issue.code for issue in result.issues}


def test_interpretation_reference_rules_are_deterministic() -> None:
    ledger = _timeseries_ledger()
    numeric = DraftClaim(
        claim_id="numeric",
        kind="interpretation",
        text="The observed pattern includes 100.04.",
        evidence_refs=(),
    )
    nonnumeric = DraftClaim(
        claim_id="nonnumeric",
        kind="interpretation",
        text="The observed pattern merits further review.",
        evidence_refs=(),
    )

    numeric_result = EvidenceVerifier().verify(_draft(numeric), ledger, active_run_id="run-1")
    nonnumeric_result = EvidenceVerifier().verify(_draft(nonnumeric), ledger, active_run_id="run-1")

    assert not numeric_result.valid
    assert "missing_evidence" in {issue.code for issue in numeric_result.issues}
    assert nonnumeric_result.valid


@pytest.mark.parametrize(
    "invented_ref",
    (
        "req-timeseries",
        "a" * 64,
        "/data/points/0/value",
    ),
)
def test_request_ids_hashes_and_paths_cannot_be_used_as_evidence_refs(
    invented_ref: str,
) -> None:
    claim = DraftClaim(
        claim_id="invented",
        kind="fact",
        text="Unsupported factual claim.",
        evidence_refs=(invented_ref,),
    )

    result = EvidenceVerifier().verify(_draft(claim), _timeseries_ledger(), active_run_id="run-1")

    assert not result.valid
    assert "missing_evidence" in {issue.code for issue in result.issues}


def test_one_claim_can_cite_multiple_known_evidence_entries() -> None:
    ledger = _timeseries_ledger()
    value_ref = _value_ref(ledger)
    year_ref = next(item.evidence_id for item in ledger.entries if item.value_kind == "year")
    claim = DraftClaim(
        claim_id="multiple",
        kind="fact",
        text="Kazakhstan: 100.04 USD/person in 2024.",
        country="KAZ",
        year=2024,
        numeric_value=100.04,
        unit="USD/person",
        evidence_refs=(value_ref, year_ref),
    )

    result = EvidenceVerifier().verify(_draft(claim), ledger, active_run_id="run-1")

    assert result.valid


def test_deterministic_evidence_draft_is_verifier_safe() -> None:
    ledger = _timeseries_ledger()
    draft = deterministic_evidence_draft(ledger)
    result = EvidenceVerifier().verify(draft, ledger, active_run_id="run-1")

    assert result.valid
    assert draft.claims
    assert all(claim.evidence_refs for claim in draft.claims)
    assert "100.04" in render_verified_draft(draft, result)
