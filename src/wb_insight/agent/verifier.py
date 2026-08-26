"""Deterministic certification and rendering of model-drafted analytical claims."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable

from wb_insight.agent.models import (
    ClaimKind,
    DraftClaim,
    DraftSection,
    EvidenceItem,
    EvidenceKind,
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
_DATA_BACKED_CLAIM_KINDS = {
    "fact",
    "calculated",
    "correlation",
    "ranking",
    "percentage",
    "sample_size",
}
_SUPPORTING_KINDS = {EvidenceKind.YEAR, EvidenceKind.COUNT}
_CALCULATED_KINDS = {
    EvidenceKind.MEAN,
    EvidenceKind.MEDIAN,
    EvidenceKind.DIFFERENCE_FROM_MEAN,
    EvidenceKind.DIFFERENCE_FROM_MEDIAN,
    EvidenceKind.DROPPED_PAIR_COUNT,
    EvidenceKind.TREND_START_VALUE,
    EvidenceKind.TREND_END_VALUE,
    EvidenceKind.TREND_ABSOLUTE_CHANGE,
    EvidenceKind.TREND_AVERAGE_ANNUAL_CHANGE,
    EvidenceKind.TREND_LINEAR_SLOPE_PER_YEAR,
    EvidenceKind.OBSERVATION_COUNT,
    EvidenceKind.MISSING_COUNT,
}
_PERCENTAGE_KINDS = {
    EvidenceKind.PERCENT_DIFFERENCE_FROM_MEDIAN,
    EvidenceKind.TREND_PERCENT_CHANGE,
    EvidenceKind.TREND_CAGR_PERCENT,
    EvidenceKind.TREND_ANNUALIZED_CHANGE_VOLATILITY_PERCENT,
    EvidenceKind.COVERAGE_PERCENT,
}
_EVIDENCE_KINDS_BY_CLAIM: dict[ClaimKind, set[EvidenceKind]] = {
    "fact": {EvidenceKind.OBSERVATION},
    "calculated": _CALCULATED_KINDS,
    "correlation": {EvidenceKind.CORRELATION_COEFFICIENT},
    "ranking": {EvidenceKind.RANK},
    "percentage": _PERCENTAGE_KINDS,
    "sample_size": {EvidenceKind.SAMPLE_SIZE, EvidenceKind.OBSERVATION_COUNT},
    "interpretation": set(EvidenceKind),
    "warning": set(EvidenceKind),
}
_PERCENT_TEXT = re.compile(r"(?i)(?:%|percent(?:age)?|процент\w*)")
_CURRENCY_TEXT = re.compile(r"(?i)(?:US\$|\bUSD\b|\bEUR\b|\bRUB\b|[$€₽]|доллар\w*|рубл\w*|евро)")
_TIME_UNIT_TEXT = re.compile(r"(?i)\b(?:years?|лет)\b")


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
    if evidence.kind is EvidenceKind.COVERAGE_PERCENT and evidence.json_pointer.endswith("_ratio"):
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
    if evidence.kind in _SUPPORTING_KINDS or evidence.value is None:
        return True
    if claim.evidence_kind is not None and evidence.kind is not claim.evidence_kind:
        return False
    return evidence.kind in _EVIDENCE_KINDS_BY_CLAIM[claim.kind]


def _unit_families(unit: str | None) -> set[str]:
    normalized = (unit or "").casefold()
    if not normalized:
        return {"dimensionless"}
    if "%" in normalized or "percent" in normalized or "процент" in normalized:
        return {"percent"}
    families: set[str] = set()
    if any(token in normalized for token in ("us$", "usd", "eur", "rub", "$", "€", "₽")):
        families.add("currency")
    if re.search(r"\b(?:years?)\b", normalized):
        families.add("time")
    return families or {"metric"}


def _text_unit_families(text: str) -> set[str]:
    families: set[str] = set()
    if _PERCENT_TEXT.search(text):
        families.add("percent")
    if _CURRENCY_TEXT.search(text):
        families.add("currency")
    if _TIME_UNIT_TEXT.search(text):
        families.add("time")
    return families


def _text_unit_matches(claim: DraftClaim, evidence: tuple[EvidenceItem, ...]) -> bool:
    detected = _text_unit_families(claim.text)
    if not detected:
        return True
    expected_units = {
        item.display_unit or item.unit
        for item in evidence
        if item.value is not None and item.kind not in _SUPPORTING_KINDS
    }
    if claim.unit is not None:
        expected_units.add(claim.unit)
    expected_families = {family for unit in expected_units for family in _unit_families(unit)}
    if not expected_families:
        expected_families = {"dimensionless"}
    return detected.issubset(expected_families)


def _has_causation_warning(draft: StructuredDraft, claim: DraftClaim) -> bool:
    combined = " ".join((*draft.warnings, claim.text))
    return _CAUSATION_WARNING.search(combined) is not None


def _has_causal_assertion(text: str) -> bool:
    """Ignore only an explicit non-causation phrase, not surrounding causal claims."""

    without_warning = _CAUSATION_WARNING.sub("", text)
    return _CAUSAL_WORDS.search(without_warning) is not None


def _only_distinct(values: Iterable[object | None]) -> object | None:
    distinct = tuple(dict.fromkeys(value for value in values if value is not None))
    return distinct[0] if len(distinct) == 1 else None


def _display_evidence_value(evidence: EvidenceItem) -> float:
    if evidence.value is None:  # pragma: no cover - guarded by the caller
        raise ValueError("display evidence requires a numeric value")
    if evidence.kind is EvidenceKind.COVERAGE_PERCENT and evidence.json_pointer.endswith("_ratio"):
        return evidence.value * 100
    return evidence.value


def enrich_draft_from_evidence(
    draft: StructuredDraft,
    ledger: EvidenceLedger,
) -> StructuredDraft:
    """Derive canonical claim metadata from opaque evidence references."""

    evidence_by_id = {item.evidence_id: item for item in ledger.entries}
    enriched: list[DraftClaim] = []
    for claim in draft.claims:
        cited = tuple(
            evidence_by_id[reference]
            for reference in claim.evidence_refs
            if reference in evidence_by_id
        )
        value_evidence = tuple(
            item for item in cited if item.value is not None and item.kind not in _SUPPORTING_KINDS
        )
        display_values = tuple(_display_evidence_value(item) for item in value_evidence)
        enriched.append(
            claim.model_copy(
                update={
                    "country": _only_distinct(
                        item.country_code or item.country_name for item in cited
                    ),
                    "metric_key": _only_distinct(
                        item.metric_key or item.alias or item.indicator_code for item in cited
                    ),
                    "year": _only_distinct(item.year for item in cited),
                    "numeric_value": _only_distinct(display_values),
                    "unit": _only_distinct(item.display_unit or item.unit for item in cited),
                    "evidence_kind": _only_distinct(item.kind for item in value_evidence),
                }
            )
        )
    return draft.model_copy(update={"claims": tuple(enriched)})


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

        evidence_required = claim.kind in _DATA_BACKED_CLAIM_KINDS or (
            claim.kind == "interpretation"
            and (claim.numeric_value is not None or bool(_numbers(claim.text)))
        )
        if evidence_required and not claim.evidence_refs:
            issues.append(
                self._issue(
                    "missing_evidence",
                    "data-backed or quantitative claim requires evidence",
                    claim,
                )
            )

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

        kind_compatible = tuple(item for item in cited if _kind_matches(claim, item))
        semantic_evidence = tuple(item for item in compatible if _kind_matches(claim, item))
        if (
            cited
            and not any(
                item.value is not None and item.kind not in _SUPPORTING_KINDS
                for item in kind_compatible
            )
            and claim.numeric_value is not None
        ):
            issues.append(
                self._issue(
                    "semantic_kind_mismatch",
                    "claim type is incompatible with the cited evidence quantity kind",
                    claim,
                )
            )
        if cited and not _text_unit_matches(claim, semantic_evidence or compatible):
            issues.append(
                self._issue(
                    "unit_mismatch",
                    "claim text uses a unit family incompatible with cited evidence",
                    claim,
                )
            )

        if claim.numeric_value is not None:
            numeric_evidence = tuple(
                item
                for item in semantic_evidence
                if item.kind not in _SUPPORTING_KINDS
                and _matches_number(claim.numeric_value or 0.0, item)
            )
            if not numeric_evidence:
                code = "unsupported_ranking" if claim.kind == "ranking" else "unsupported_number"
                issues.append(
                    self._issue(code, "numeric value is not supported by cited evidence", claim)
                )

        text_numbers = _numbers(claim.text)
        supported_values = [
            item
            for item in semantic_evidence
            if item.value is not None and item.kind not in _SUPPORTING_KINDS
        ]
        for value in text_numbers:
            matches_year = (claim.year is not None and value == float(claim.year)) or any(
                item.kind is EvidenceKind.YEAR and _matches_number(value, item)
                for item in compatible
            )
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
            causal = _has_causal_assertion(claim.text)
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
        if item.value is None or item.kind in _SUPPORTING_KINDS:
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


def deterministic_evidence_draft(
    ledger: EvidenceLedger,
    *,
    max_claims: int = 50,
) -> StructuredDraft:
    """Build a verifier-checkable factual draft directly from ledger value entries."""

    claims: list[DraftClaim] = []
    for item in ledger.entries:
        if item.value is None or item.kind in _SUPPORTING_KINDS:
            continue
        country = item.country_code or item.country_name
        metric = item.alias or item.metric_key or item.indicator_code
        display_country = item.country_name or item.country_code or "Наблюдение"
        display_metric = item.alias or item.indicator_code or "показатель"
        display_unit = item.display_unit or item.unit
        display_value = (
            item.value * 100
            if item.kind is EvidenceKind.COVERAGE_PERCENT and item.json_pointer.endswith("_ratio")
            else item.value
        )
        value_text = format(display_value, ".12g")
        year_text = f", {item.year}" if item.year is not None else ""
        unit_text = f" {display_unit}" if display_unit else ""
        if item.kind in _CALCULATED_KINDS:
            kind: ClaimKind = "calculated"
        elif item.kind in _PERCENTAGE_KINDS:
            kind = "percentage"
        elif item.kind is EvidenceKind.RANK:
            kind = "ranking"
        elif item.kind is EvidenceKind.CORRELATION_COEFFICIENT:
            kind = "correlation"
        elif item.kind is EvidenceKind.SAMPLE_SIZE:
            kind = "sample_size"
        else:
            kind = "fact"
        if kind == "correlation":
            claim_text = (
                f"Корреляция {display_country}: {display_metric}{year_text} — "
                f"{value_text}{unit_text}; связь не доказывает причинность."
            )
        else:
            claim_text = (
                f"{display_country}: {display_metric}{year_text} — {value_text}{unit_text}."
            )
        claim_id = f"fallback_{len(claims) + 1:03d}"
        claims.append(
            DraftClaim(
                claim_id=claim_id,
                kind=kind,
                text=claim_text,
                country=country,
                metric_key=metric,
                year=item.year,
                numeric_value=display_value,
                unit=display_unit,
                evidence_kind=item.kind,
                evidence_refs=(item.evidence_id,),
            )
        )
        if len(claims) == max_claims:
            break
    if not claims:
        return StructuredDraft(
            sections=(DraftSection(text="Проверенных количественных результатов недостаточно."),),
            claims=(),
        )
    return StructuredDraft(
        sections=(
            DraftSection(
                heading="Факты",
                claim_ids=tuple(claim.claim_id for claim in claims),
            ),
        ),
        claims=tuple(claims),
    )


def deterministic_compare_draft(ledger: EvidenceLedger) -> StructuredDraft:
    """Build a concise comparison from typed rows, not every response descendant."""

    response = next(
        (item for item in reversed(ledger.responses) if item.tool_name == "compare_countries_v1"),
        None,
    )
    if response is None:
        return deterministic_evidence_draft(ledger)
    payload = json.loads(response.payload_json)
    data = payload.get("data") if isinstance(payload, dict) else None
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return deterministic_evidence_draft(ledger)

    by_pointer = {item.json_pointer: item for item in ledger.entries}
    facts: list[DraftClaim] = []
    rankings: list[DraftClaim] = []
    for index, raw_entry in enumerate(entries):
        if not isinstance(raw_entry, dict):
            continue
        observation = by_pointer.get(f"/data/entries/{index}/value")
        if observation is None or observation.value is None:
            continue
        country_code = str(raw_entry.get("country_code") or observation.country_code or "") or None
        country_name = str(
            raw_entry.get("country_name")
            or observation.country_name
            or observation.country_code
            or "Наблюдение"
        )
        display_unit = observation.display_unit or observation.unit
        unit_text = f" {display_unit}" if display_unit else ""
        year_text = f", {observation.year}" if observation.year is not None else ""
        claim_id = f"compare_observation_{len(facts) + 1:03d}"
        facts.append(
            DraftClaim(
                claim_id=claim_id,
                kind="fact",
                text=f"{country_name}: {observation.value:.2f}{unit_text}{year_text}.",
                country=country_code,
                metric_key=observation.metric_key or observation.alias,
                year=observation.year,
                numeric_value=observation.value,
                unit=display_unit,
                evidence_kind=EvidenceKind.OBSERVATION,
                evidence_refs=(observation.evidence_id,),
            )
        )

        rank = by_pointer.get(f"/data/entries/{index}/rank")
        if rank is not None and rank.value is not None:
            rank_id = f"compare_rank_{len(rankings) + 1:03d}"
            rankings.append(
                DraftClaim(
                    claim_id=rank_id,
                    kind="ranking",
                    text=f"{country_name}: место {format(rank.value, '.12g')}.",
                    country=country_code,
                    metric_key=rank.metric_key or rank.alias,
                    year=rank.year,
                    numeric_value=rank.value,
                    evidence_kind=EvidenceKind.RANK,
                    evidence_refs=(rank.evidence_id,),
                )
            )

    claims = (*facts, *rankings)
    if not facts:
        return deterministic_evidence_draft(ledger)
    sections = [
        DraftSection(
            heading="Факты",
            claim_ids=tuple(claim.claim_id for claim in facts),
        )
    ]
    if rankings:
        sections.append(
            DraftSection(
                heading="Результаты сравнения",
                claim_ids=tuple(claim.claim_id for claim in rankings),
            )
        )
    return StructuredDraft(sections=tuple(sections), claims=claims)


def deterministic_correlation_draft(ledger: EvidenceLedger) -> StructuredDraft:
    """Build the minimum factual correlation product from immutable tool evidence."""

    response = next(
        (
            item
            for item in reversed(ledger.responses)
            if item.tool_name == "calculate_correlation_v1"
        ),
        None,
    )
    if response is None:
        return deterministic_evidence_draft(ledger)
    payload = json.loads(response.payload_json)
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return deterministic_evidence_draft(ledger)

    by_pointer = {item.json_pointer: item for item in ledger.entries}
    coefficient = by_pointer.get("/data/coefficient")
    sample_size = by_pointer.get("/data/sample_size")
    dropped_pairs = by_pointer.get("/data/dropped_pairs")
    year_items = tuple(
        item
        for item in ledger.entries
        if item.kind is EvidenceKind.YEAR and item.json_pointer.startswith("/data/pairs/")
    )
    start_item = min(year_items, key=lambda item: item.year or 0) if year_items else None
    end_item = max(year_items, key=lambda item: item.year or 0) if year_items else None

    method = str(data.get("method") or "pearson").capitalize()
    x_metric = str(data.get("x_indicator_alias") or data.get("x_indicator_code") or "X")
    y_metric = str(data.get("y_indicator_alias") or data.get("y_indicator_code") or "Y")
    countries = tuple(str(item) for item in data.get("countries_used", ()) if item)
    country_text = ", ".join(countries) or "заданной области"
    country = countries[0] if len(countries) == 1 else None
    years = tuple(
        int(item)
        for item in data.get("years_used", ())
        if isinstance(item, int) and not isinstance(item, bool)
    )
    period_text = f" за {min(years)}-{max(years)} годы" if years else ""
    period_refs = tuple(
        dict.fromkeys(item.evidence_id for item in (start_item, end_item) if item is not None)
    )

    coefficient_refs = tuple(
        dict.fromkeys(
            (
                *((coefficient.evidence_id,) if coefficient is not None else ()),
                *period_refs,
                *((sample_size.evidence_id,) if coefficient is None and sample_size else ()),
            )
        )
    )
    if coefficient is not None and coefficient.value is not None:
        coefficient_text = format(coefficient.value, ".12g")
        text = (
            f"Корреляция {method} между {x_metric} и {y_metric} для {country_text}"
            f"{period_text}: {coefficient_text}; связь не доказывает причинность."
        )
        numeric_value = coefficient.value
    else:
        text = (
            f"Коэффициент корреляции {method} между {x_metric} и {y_metric} для "
            f"{country_text}{period_text} не определён; связь не доказывает причинность."
        )
        numeric_value = None

    claims: list[DraftClaim] = []
    if coefficient_refs:
        claims.append(
            DraftClaim(
                claim_id="correlation_coefficient",
                kind="correlation",
                text=text,
                country=country,
                numeric_value=numeric_value,
                evidence_kind=(
                    EvidenceKind.CORRELATION_COEFFICIENT
                    if coefficient is not None and coefficient.value is not None
                    else None
                ),
                evidence_refs=coefficient_refs,
            )
        )
    if sample_size is not None and sample_size.value is not None:
        claims.append(
            DraftClaim(
                claim_id="correlation_sample_size",
                kind="sample_size",
                text=f"Размер сопоставленной выборки: {format(sample_size.value, '.12g')}.",
                country=country,
                numeric_value=sample_size.value,
                evidence_kind=EvidenceKind.SAMPLE_SIZE,
                evidence_refs=(sample_size.evidence_id,),
            )
        )
    if dropped_pairs is not None and dropped_pairs.value is not None:
        claims.append(
            DraftClaim(
                claim_id="correlation_dropped_pairs",
                kind="calculated",
                text=f"Исключено несовпадающих пар: {format(dropped_pairs.value, '.12g')}.",
                country=country,
                numeric_value=dropped_pairs.value,
                evidence_kind=EvidenceKind.DROPPED_PAIR_COUNT,
                evidence_refs=(dropped_pairs.evidence_id,),
            )
        )

    warnings = ["Корреляция описывает связь и не доказывает причинность."]
    for warning in data.get("warnings", ()):
        warning_text = str(warning)
        if _CAUSATION_WARNING.search(warning_text):
            continue
        if _numbers(warning_text):
            warnings.append(
                "Доступных сопоставленных наблюдений меньше настроенного минимального порога."
            )
        else:
            warnings.append(warning_text)
    return StructuredDraft(
        sections=(
            DraftSection(
                heading="Корреляция",
                claim_ids=tuple(claim.claim_id for claim in claims),
            ),
        ),
        claims=tuple(claims),
        warnings=tuple(dict.fromkeys(warnings)),
    )
