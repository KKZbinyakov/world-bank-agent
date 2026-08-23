"""Deterministic evidence verifier tests."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from wb_insight.agent.models import (
    DraftClaim,
    DraftSection,
    EvidenceLedger,
    StructuredDraft,
)
from wb_insight.agent.verifier import EvidenceVerifier, render_verified_draft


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
        item.evidence_id for item in ledger.entries if item.value_kind == "correlation"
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
        item.evidence_id for item in ledger.entries if item.value_kind == "correlation"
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
    rank_ref = next(item.evidence_id for item in ledger.entries if item.value_kind == "ranking")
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
        item.evidence_id for item in ledger.entries if item.value_kind == "percentage"
    )
    claim = DraftClaim(
        claim_id="coverage",
        kind="percentage",
        text="Coverage is 90 percent.",
        numeric_value=90,
        evidence_refs=(coverage_ref,),
    )

    assert EvidenceVerifier().verify(_draft(claim), ledger, active_run_id="run-1").valid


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
