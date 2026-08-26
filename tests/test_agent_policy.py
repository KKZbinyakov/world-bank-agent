"""Static behavior and structured-draft policy tests."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from wb_insight.agent.models import DraftClaim
from wb_insight.agent.orchestrator import MAX_MODEL_ROUNDS, MAX_TOOL_CALLS
from wb_insight.agent.prompts import SYSTEM_POLICY


def test_system_policy_contains_required_evidence_and_security_rules() -> None:
    policy = SYSTEM_POLICY.casefold()
    for phrase in (
        "resolve ambiguous countries",
        "semantic alias",
        "every quantitative statement",
        "never invent world bank",
        "never replace missing values with zero",
        "common-year",
        "correlation as association, never causation",
        "never request or reveal sql",
        "never call an arbitrary url",
        "tool failure",
        "facts",
        "calculated results",
        "interpretation",
        "факты",
        "расчётные результаты",
        "интерпретация",
    ):
        assert phrase in policy


def test_policy_and_runtime_share_hard_execution_limits() -> None:
    normalized_policy = " ".join(SYSTEM_POLICY.split())

    assert MAX_MODEL_ROUNDS == 8
    assert MAX_TOOL_CALLS == 16
    assert "at most 8 model/tool rounds" in normalized_policy
    assert "16 tool calls" in normalized_policy
    assert "same identical tool call twice" in normalized_policy


def test_draft_claim_schema_requires_evidence_field_and_hardens_data_claims() -> None:
    with pytest.raises(ValidationError, match="Field required"):
        DraftClaim(
            claim_id="claim-1",
            kind="fact",
            text="Value is 10.",
            numeric_value=10,
        )

    claim = DraftClaim(
        claim_id="claim-1",
        kind="fact",
        text="Value is 10.",
        numeric_value=10,
        evidence_refs=("ev-1",),
    )
    assert claim.evidence_refs == ("ev-1",)

    schema = DraftClaim.model_json_schema()
    assert "evidence_refs" in schema["required"]
    data_backed_branch = schema["anyOf"][0]
    assert data_backed_branch["properties"]["evidence_refs"]["minItems"] == 1
