"""Deterministic certification and rendering of model-drafted analytical claims."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable

from wb_insight.agent.models import (
    DraftClaim,
    EvidenceItem,
    EvidenceLedger,
    StructuredDraft,
    VerificationIssue,
    VerificationResult,
)

_NUMBER_PATTERN = re.compile(r"(?<![\w.])-?\d+(?:[.,]\d+)?(?!\w|[.,]\d)")
_INTERNAL_PATTERN = re.compile(
    r"""(?ix)(?:
        \b(?:authorization|bearer|password|api[_ -]?token|secret|lockbox)\b
        |\b(?:10(?:\.\d{1,3}){3}|127(?:\.\d{1,3}){3}|169\.254(?:\.\d{1,3}){2}
          |172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|192\.168(?:\.\d{1,3}){2})\b
        |-----BEGIN\s+(?:RSA\s+|EC\s+|OPENSSH\s+)?PRIVATE\s+KEY-----
        |\b(?:select|insert|update|delete|create|drop|alter)\s+.+\s+(?:from|table|into)\b
    )"""
)
_CAUSAL_WORDS = re.compile(r"(?i)\b(?:cause[ds]?|causes|drives?|leads? to|причин\w*|вызыва\w*)\b")
_ASSOCIATION_WORDS = re.compile(r"(?i)\b(?:association|correlat\w*|связ\w*|корреляц\w*)\b")
_CAUSATION_WARNING = re.compile(
    r"(?i)(?:does not (?:establish|imply|prove) causation|не (?:означает|доказывает) причин)"
)


def numeric_tolerance(reference: float) -> float:
    """Allow ordinary display rounding, but not materially different values."""

    return max(0.005, abs(reference) * 0.0005)


def _numbers(text: str) -> tuple[float, ...]:
    return tuple(
        float(match.group(0).replace(",", ".")) for match in _NUMBER_PATTERN.finditer(text)
    )


def _matches_number(value: float, evidence: EvidenceItem) -> bool:
    if evidence.value is None:
        return False
    if evidence.value_kind == "percentage" and evidence.json_pointer.endswith("_ratio"):
        ratio_as_percent = evidence.value * 100
        return math.isclose(
            value,
            ratio_as_percent,
            rel_tol=0.0005,
            abs_tol=numeric_tolerance(ratio_as_percent),
        )
    return math.isclose(
        value, evidence.value, rel_tol=0.0005, abs_tol=numeric_tolerance(evidence.value)
    )


def _identity_matches(claim: DraftClaim, evidence: EvidenceItem) -> bool:
    if claim.country:
        expected = claim.country.casefold()
        if expected not in {
            (evidence.country_code or "").casefold(),
            (evidence.country_name or "").casefold(),
        }:
            return False
    if claim.metric_key:
        expected_metric = claim.metric_key.casefold()
        possible = {
            (evidence.metric_key or "").casefold(),
            (evidence.alias or "").casefold(),
            (evidence.indicator_code or "").casefold(),
            *(item.casefold() for item in evidence.related_metric_keys),
        }
        if expected_metric not in possible:
            return False
    if claim.year is not None and evidence.year != claim.year:
        return False
    if claim.unit:
        expected_unit = claim.unit.casefold()
        if expected_unit not in {
            (evidence.unit or "").casefold(),
            (evidence.display_unit or "").casefold(),
        }:
            return False
    return True


def _kind_matches(claim: DraftClaim, evidence: EvidenceItem) -> bool:
    expected = {
        "correlation": "correlation",
        "ranking": "ranking",
        "percentage": "percentage",
        "sample_size": "sample_size",
    }.get(claim.kind)
    return expected is None or evidence.value_kind == expected


def _has_causation_warning(draft: StructuredDraft, claim: DraftClaim) -> bool:
    combined = " ".join((*draft.warnings, claim.text))
    return _CAUSATION_WARNING.search(combined) is not None


class EvidenceVerifier:
    """Mandatory non-LLM gate between a structured draft and rendered text."""

    def verify(
        self,
        draft: StructuredDraft,
        ledger: EvidenceLedger,
        *,
        active_run_id: str,
    ) -> VerificationResult:
        issues: list[VerificationIssue] = []
        verified: list[str] = []
        evidence_by_id = {item.evidence_id: item for item in ledger.entries}
        section_text = " ".join(section.text for section in draft.sections)
        if _INTERNAL_PATTERN.search(f"{section_text} {' '.join(draft.warnings)}"):
            issues.append(
                VerificationIssue(
                    code="internal_detail",
                    message="draft contains a prohibited internal or credential-like detail",
                )
            )
        if any(_numbers(section.text) for section in draft.sections) or any(
            _numbers(warning) for warning in draft.warnings
        ):
            issues.append(
                VerificationIssue(
                    code="unstructured_number",
                    message="numbers must appear in structured claims with evidence",
                )
            )

        for claim in draft.claims:
            claim_issues = self._verify_claim(
                claim,
                draft,
                evidence_by_id,
                active_run_id=active_run_id,
            )
            issues.extend(claim_issues)
            if not claim_issues:
                verified.append(claim.claim_id)

        return VerificationResult(
            valid=not issues,
            issues=tuple(issues),
            verified_claim_ids=tuple(verified),
        )

    def _verify_claim(
        self,
        claim: DraftClaim,
        draft: StructuredDraft,
        evidence_by_id: dict[str, EvidenceItem],
        *,
        active_run_id: str,
    ) -> list[VerificationIssue]:
        issues: list[VerificationIssue] = []
        if _INTERNAL_PATTERN.search(claim.text):
            issues.append(self._issue("internal_detail", "claim exposes prohibited details", claim))

        missing_refs = [ref for ref in claim.evidence_refs if ref not in evidence_by_id]
        if missing_refs:
            issues.append(
                self._issue("missing_evidence", "claim references missing evidence", claim)
            )
        cited = tuple(evidence_by_id[ref] for ref in claim.evidence_refs if ref in evidence_by_id)
        if any(item.run_id != active_run_id for item in cited):
            issues.append(self._issue("stale_run", "claim cites a stale analytical run", claim))

        compatible = tuple(item for item in cited if _identity_matches(claim, item))
        if cited and not compatible:
            issues.append(
                self._issue(
                    "identity_mismatch",
                    "country, metric, year, or unit does not match cited evidence",
                    claim,
                )
            )

        if claim.numeric_value is not None:
            numeric_evidence = tuple(
                item
                for item in compatible
                if _kind_matches(claim, item) and _matches_number(claim.numeric_value or 0.0, item)
            )
            if not numeric_evidence:
                code = "unsupported_ranking" if claim.kind == "ranking" else "unsupported_number"
                issues.append(
                    self._issue(code, "numeric value is not supported by cited evidence", claim)
                )

        text_numbers = _numbers(claim.text)
        supported_values = [item for item in compatible if item.value is not None]
        for value in text_numbers:
            matches_year = claim.year is not None and value == float(claim.year)
            matches_evidence = any(_matches_number(value, item) for item in supported_values)
            if not matches_year and not matches_evidence:
                issues.append(
                    self._issue(
                        "unsupported_number",
                        "claim text contains a number absent from cited evidence",
                        claim,
                    )
                )
                break

        if claim.kind == "correlation":
            descriptive = _ASSOCIATION_WORDS.search(claim.text) is not None
            causal = _CAUSAL_WORDS.search(claim.text) is not None
            if causal or (not descriptive and not _has_causation_warning(draft, claim)):
                issues.append(
                    self._issue(
                        "causation_warning_required",
                        "correlation wording requires an explicit non-causation warning",
                        claim,
                    )
                )
        return issues

    @staticmethod
    def _issue(code: str, message: str, claim: DraftClaim) -> VerificationIssue:
        return VerificationIssue(code=code, message=message, claim_id=claim.claim_id)


def render_verified_draft(draft: StructuredDraft, verification: VerificationResult) -> str:
    """Render a draft only after deterministic verification succeeds."""

    if not verification.valid:
        raise ValueError("cannot render an unverified draft")
    claims = {claim.claim_id: claim for claim in draft.claims}
    rendered: list[str] = []
    for section in draft.sections:
        body_parts = [section.text.strip()] if section.text.strip() else []
        body_parts.extend(claims[claim_id].text for claim_id in section.claim_ids)
        body = "\n".join(body_parts).strip()
        if not body:
            continue
        if section.heading:
            rendered.append(f"{section.heading}\n{body}")
        else:
            rendered.append(body)
    if draft.warnings:
        rendered.append("\n".join(f"⚠ {warning}" for warning in draft.warnings))
    return "\n\n".join(rendered)


def deterministic_fallback(ledger: EvidenceLedger, warnings: Iterable[str] = ()) -> str:
    """Produce a conservative factual response using evidence, without a model."""

    facts: list[str] = []
    for item in ledger.entries:
        if item.value is None or item.value_kind in {"year", "count"}:
            continue
        subject = item.country_name or item.country_code or "Наблюдение"
        metric = item.alias or item.metric_key or item.indicator_code or "показатель"
        year = f", {item.year}" if item.year is not None else ""
        unit = item.display_unit or item.unit or ""
        suffix = f" {unit}" if unit else ""
        facts.append(f"{subject}: {metric}{year} — {item.value:g}{suffix}.")
        if len(facts) == 8:
            break
    if not facts:
        facts.append("Проверенных количественных результатов для ответа недостаточно.")
    notice = tuple(warnings)
    if notice:
        facts.append("Ограничения: " + "; ".join(notice))
    return "\n".join(facts)
