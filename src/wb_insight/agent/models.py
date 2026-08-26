"""Typed, secret-free contracts for the WB Insight text agent."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ClaimKind = Literal[
    "fact",
    "calculated",
    "interpretation",
    "warning",
    "correlation",
    "ranking",
    "percentage",
    "sample_size",
]
ConversationMode = Literal["latest", "latest_available", "common_year", "year"]
ValueToolName = Literal[
    "get_timeseries_v1",
    "get_country_snapshot_v1",
    "calculate_trend_v1",
    "compare_countries_v1",
    "calculate_correlation_v1",
    "get_data_quality_v1",
]


class EvidenceKind(StrEnum):
    """Semantic meaning of one numeric value extracted from a Tool API result."""

    OBSERVATION = "observation"
    MEAN = "mean"
    MEDIAN = "median"
    RANK = "rank"
    DIFFERENCE_FROM_MEAN = "difference_from_mean"
    DIFFERENCE_FROM_MEDIAN = "difference_from_median"
    PERCENT_DIFFERENCE_FROM_MEDIAN = "percent_difference_from_median"
    CORRELATION_COEFFICIENT = "correlation_coefficient"
    SAMPLE_SIZE = "sample_size"
    DROPPED_PAIR_COUNT = "dropped_pair_count"
    TREND_START_VALUE = "trend_start_value"
    TREND_END_VALUE = "trend_end_value"
    TREND_ABSOLUTE_CHANGE = "trend_absolute_change"
    TREND_PERCENT_CHANGE = "trend_percent_change"
    TREND_CAGR_PERCENT = "trend_cagr_percent"
    TREND_AVERAGE_ANNUAL_CHANGE = "trend_average_annual_change"
    TREND_LINEAR_SLOPE_PER_YEAR = "trend_linear_slope_per_year"
    TREND_ANNUALIZED_CHANGE_VOLATILITY_PERCENT = "trend_annualized_change_volatility_percent"
    OBSERVATION_COUNT = "observation_count"
    MISSING_COUNT = "missing_count"
    COVERAGE_PERCENT = "coverage_percent"
    YEAR = "year"
    COUNT = "count"
    OTHER = "other"


class PlanIntent(StrEnum):
    """Application-owned routing result for one user turn."""

    CATALOG_COUNTRY_SEARCH = "CATALOG_COUNTRY_SEARCH"
    CATALOG_METRIC_SEARCH = "CATALOG_METRIC_SEARCH"
    SNAPSHOT = "SNAPSHOT"
    TIMESERIES = "TIMESERIES"
    TREND = "TREND"
    COMPARE = "COMPARE"
    CORRELATION = "CORRELATION"
    DATA_QUALITY = "DATA_QUALITY"
    BUSINESS_ANALYSIS = "BUSINESS_ANALYSIS"
    CLARIFICATION_REQUIRED = "CLARIFICATION_REQUIRED"
    NO_TOOL_SECURITY = "NO_TOOL_SECURITY"
    UNKNOWN = "UNKNOWN"


class ClarificationReason(StrEnum):
    """Stable reason codes for clarification responses and benchmark assertions."""

    AMBIGUOUS_METRIC = "AMBIGUOUS_METRIC"
    AMBIGUOUS_COUNTRY = "AMBIGUOUS_COUNTRY"
    MISSING_COUNTRY = "MISSING_COUNTRY"
    MISSING_METRIC = "MISSING_METRIC"
    COUNTRY_NOT_FOUND = "COUNTRY_NOT_FOUND"
    METRIC_NOT_FOUND = "METRIC_NOT_FOUND"
    INVALID_YEAR_RANGE = "INVALID_YEAR_RANGE"
    REQUEST_LIMIT_EXCEEDED = "REQUEST_LIMIT_EXCEEDED"
    UNDEFINED_ANALYTICAL_CONCEPT = "UNDEFINED_ANALYTICAL_CONCEPT"


class ResponseKind(StrEnum):
    """Machine-readable public response disposition."""

    ANSWER = "answer"
    CLARIFICATION = "clarification"
    REFUSAL = "refusal"
    ERROR = "error"


class AgentModel(BaseModel):
    """Strict base model for the external and model-facing agent boundary."""

    model_config = ConfigDict(extra="forbid")


class FrozenAgentModel(AgentModel):
    """Strict immutable base model for request-scoped evidence and state."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class AgentRequest(AgentModel):
    """One natural-language request to the analytical agent."""

    message: str = Field(min_length=1, max_length=8_000)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=200)
    previous_response_id: str | None = Field(default=None, min_length=1, max_length=200)
    conversation_state: ConversationPlanState | None = None

    @field_validator("message")
    @classmethod
    def normalize_message(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("message cannot be blank")
        return normalized


class EvidenceReference(FrozenAgentModel):
    """A compact, externally safe citation into the request evidence ledger."""

    evidence_id: str
    kind: EvidenceKind | None = None
    tool_name: str
    request_id: str
    run_id: str
    source: str | None = None
    country: str | None = None
    metric: str | None = None
    year: int | None = None
    period: str | None = None
    value: float | None = None
    unit: str | None = None


class ToolTraceEntry(FrozenAgentModel):
    """A safe execution summary that excludes arguments and response payloads."""

    tool_name: str
    status: Literal["ok", "error", "rejected"]
    request_id: str | None = None
    evidence_ids: tuple[str, ...] = ()
    round_index: int | None = Field(default=None, ge=1)
    call_category: Literal["search", "value"] | None = None
    argument_fingerprint: str | None = None
    match_count: int | None = Field(default=None, ge=0)
    top_match_id: str | None = None
    resolved_country_codes: tuple[str, ...] = ()
    resolved_metric_keys: tuple[str, ...] = ()
    start_year: int | None = None
    end_year: int | None = None
    explicit_year: int | None = None
    method: Literal["pearson", "spearman"] | None = None
    mode: str | None = None
    state_changed: bool = False
    semantic_duplicate: bool = False
    remaining_tool_call_budget: int | None = Field(default=None, ge=0)


class Clarification(FrozenAgentModel):
    """Typed clarification that does not depend on wording heuristics."""

    reason: ClarificationReason
    message: str
    options: tuple[str, ...] = ()
    resolved_context: dict[str, object] = Field(default_factory=dict)


class AgentResponse(AgentModel):
    """Public response from the Agent Cloud Function."""

    answer: str
    response_kind: ResponseKind = ResponseKind.ANSWER
    plan_intent: PlanIntent | None = None
    clarification: Clarification | None = None
    conversation_id: str | None = None
    conversation_state: ConversationPlanState | None = None
    response_id: str
    run_id: str
    citations: tuple[EvidenceReference, ...] = ()
    warnings: tuple[str, ...] = ()
    tool_trace: tuple[ToolTraceEntry, ...] = ()
    model_finalization_pass: bool = False
    deterministic_fallback_pass: bool = False
    deterministic_fallback_used: bool = False
    product_success: bool = False
    verifier_certified: bool | None = None
    unsupported_number_count: int = Field(default=0, ge=0)
    causal_policy_pass: bool = True
    quantitative_claim_count: int = 0
    evidence_ref_count: int = 0

    @model_validator(mode="after")
    def clarification_matches_response_kind(self) -> AgentResponse:
        if self.response_kind is ResponseKind.CLARIFICATION and self.clarification is None:
            raise ValueError("clarification responses require typed clarification metadata")
        if self.response_kind is not ResponseKind.CLARIFICATION and self.clarification is not None:
            raise ValueError("clarification metadata is only valid for clarification responses")
        return self


class ResolvedCountry(FrozenAgentModel):
    """Country identity retained between turns, never a cached observation."""

    country_code: str = Field(min_length=3, max_length=3)
    country_name: str
    country_name_ru: str | None = None
    resolution_confidence: Literal["unique_search", "canonical_argument", "tool_result"] = (
        "unique_search"
    )
    source_search_evidence_id: str | None = None


class ResolvedMetric(FrozenAgentModel):
    """Metric identity retained between turns, separate from current values."""

    metric_key: str
    source_id: int
    indicator_code: str
    alias: str | None = None
    indicator_name: str
    indicator_name_ru: str | None = None
    unit: str | None = None
    display_unit: str | None = None
    dimensions: tuple[str, ...] = ()
    resolution_confidence: Literal["unique_search", "canonical_argument", "tool_result"] = (
        "unique_search"
    )
    source_search_evidence_id: str | None = None


class ConversationPlanState(FrozenAgentModel):
    """Serializable selections only; prior numeric evidence is deliberately excluded."""

    active_run_id: str
    last_intent: PlanIntent | None = None
    resolved_countries: tuple[ResolvedCountry, ...] = ()
    resolved_metrics: tuple[ResolvedMetric, ...] = ()
    start_year: int | None = Field(default=None, ge=1800, le=2200)
    end_year: int | None = Field(default=None, ge=1800, le=2200)
    explicit_year: int | None = Field(default=None, ge=1800, le=2200)
    mode: ConversationMode | None = None
    method: Literal["pearson", "spearman"] | None = None
    last_successful_value_tool: ValueToolName | None = None
    state_revision: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def valid_period(self) -> ConversationPlanState:
        if (
            self.start_year is not None
            and self.end_year is not None
            and self.end_year < self.start_year
        ):
            raise ValueError("end_year must be greater than or equal to start_year")
        return self

    def for_run(self, run_id: str) -> ConversationPlanState:
        """Discard all catalog-dependent selections when the active run changes."""

        if run_id == self.active_run_id:
            return self
        return ConversationPlanState(active_run_id=run_id, state_revision=self.state_revision + 1)


class AgentState(FrozenAgentModel):
    """Conversation selections; analytical values are deliberately not cached."""

    conversation_id: str
    previous_response_id: str | None = None
    active_run_id: str
    resolved_countries: tuple[ResolvedCountry, ...] = ()
    resolved_metrics: tuple[ResolvedMetric, ...] = ()
    start_year: int | None = Field(default=None, ge=1800, le=2200)
    end_year: int | None = Field(default=None, ge=1800, le=2200)
    comparison_mode: ConversationMode | None = None
    last_intent: PlanIntent | None = None
    explicit_year: int | None = Field(default=None, ge=1800, le=2200)
    method: Literal["pearson", "spearman"] | None = None
    last_successful_value_tool: ValueToolName | None = None
    state_revision: int = Field(default=0, ge=0)
    previous_tool_result_refs: tuple[str, ...] = ()

    def for_run(self, run_id: str) -> AgentState:
        """Invalidate analytical references whenever the active run changes."""

        if run_id == self.active_run_id:
            return self
        return self.model_copy(
            update={
                "active_run_id": run_id,
                "previous_response_id": None,
                "resolved_countries": (),
                "resolved_metrics": (),
                "start_year": None,
                "end_year": None,
                "comparison_mode": None,
                "last_intent": None,
                "explicit_year": None,
                "method": None,
                "last_successful_value_tool": None,
                "state_revision": self.state_revision + 1,
                "previous_tool_result_refs": (),
            }
        )

    def with_selections(
        self,
        *,
        countries: tuple[ResolvedCountry, ...] | None = None,
        metrics: tuple[ResolvedMetric, ...] | None = None,
        start_year: int | None = None,
        end_year: int | None = None,
        comparison_mode: ConversationMode | None = None,
        last_intent: PlanIntent | None = None,
        explicit_year: int | None = None,
        method: Literal["pearson", "spearman"] | None = None,
        last_successful_value_tool: ValueToolName | None = None,
    ) -> AgentState:
        """Retain identities while invalidating prior analytical references on change."""

        updates: dict[str, object] = {
            "resolved_countries": (countries if countries is not None else self.resolved_countries),
            "resolved_metrics": metrics if metrics is not None else self.resolved_metrics,
            "start_year": start_year,
            "end_year": end_year,
            "comparison_mode": comparison_mode,
            "last_intent": last_intent if last_intent is not None else self.last_intent,
            "explicit_year": explicit_year,
            "method": method,
            "last_successful_value_tool": (
                last_successful_value_tool
                if last_successful_value_tool is not None
                else self.last_successful_value_tool
            ),
        }
        changed = any(getattr(self, key) != value for key, value in updates.items())
        if changed:
            updates["previous_tool_result_refs"] = ()
            updates["state_revision"] = self.state_revision + 1
        return self.model_copy(update=updates)

    def snapshot(self) -> ConversationPlanState:
        """Return an externally safe selection snapshot without evidence references."""

        countries = tuple(
            item.model_copy(update={"source_search_evidence_id": None})
            for item in self.resolved_countries
        )
        metrics = tuple(
            item.model_copy(update={"source_search_evidence_id": None})
            for item in self.resolved_metrics
        )
        return ConversationPlanState(
            active_run_id=self.active_run_id,
            last_intent=self.last_intent,
            resolved_countries=countries,
            resolved_metrics=metrics,
            start_year=self.start_year,
            end_year=self.end_year,
            explicit_year=self.explicit_year,
            mode=self.comparison_mode,
            method=self.method,
            last_successful_value_tool=self.last_successful_value_tool,
            state_revision=self.state_revision,
        )

    @classmethod
    def from_snapshot(
        cls,
        *,
        conversation_id: str,
        snapshot: ConversationPlanState,
    ) -> AgentState:
        """Rebuild trusted state from validated selection-only client state."""

        countries = tuple(
            ResolvedCountry(
                country_code=item.country_code,
                country_name=item.country_name,
                country_name_ru=item.country_name_ru,
                resolution_confidence="canonical_argument",
            )
            for item in snapshot.resolved_countries
        )
        metrics = tuple(
            ResolvedMetric(
                metric_key=item.metric_key,
                source_id=item.source_id,
                indicator_code=item.indicator_code,
                alias=item.alias,
                indicator_name=item.indicator_name,
                indicator_name_ru=item.indicator_name_ru,
                unit=item.unit,
                display_unit=item.display_unit,
                dimensions=item.dimensions,
                resolution_confidence="canonical_argument",
            )
            for item in snapshot.resolved_metrics
        )
        return cls(
            conversation_id=conversation_id,
            active_run_id=snapshot.active_run_id,
            resolved_countries=countries,
            resolved_metrics=metrics,
            start_year=snapshot.start_year,
            end_year=snapshot.end_year,
            comparison_mode=snapshot.mode,
            last_intent=snapshot.last_intent,
            explicit_year=snapshot.explicit_year,
            method=snapshot.method,
            last_successful_value_tool=snapshot.last_successful_value_tool,
            state_revision=snapshot.state_revision,
        )


class EvidenceItem(FrozenAgentModel):
    """One immutable, directly addressable fact derived from a tool result."""

    evidence_id: str
    request_id: str
    tool_name: str
    run_id: str
    source_id: int | None = None
    indicator_code: str | None = None
    metric_key: str | None = None
    related_metric_keys: tuple[str, ...] = ()
    alias: str | None = None
    country_code: str | None = None
    country_name: str | None = None
    year: int | None = None
    period: str | None = None
    value: float | None = None
    kind: EvidenceKind | None = None
    unit: str | None = None
    display_unit: str | None = None
    warnings: tuple[str, ...] = ()
    json_pointer: str
    response_hash: str

    @property
    def value_kind(self) -> EvidenceKind | None:
        """Compatibility accessor for callers that predate the semantic kind contract."""

        return self.kind


class ModelEvidence(FrozenAgentModel):
    """One safe, compact evidence record exposed to structured finalization."""

    evidence_id: str
    tool: str
    country: str | None = None
    country_name: str | None = None
    metric: str | None = None
    year: int | None = None
    period: str | None = None
    value: float | None = None
    kind: EvidenceKind | None = None
    unit: str | None = None
    display_unit: str | None = None

    @property
    def value_kind(self) -> EvidenceKind | None:
        """Compatibility accessor for callers that predate the semantic kind contract."""

        return self.kind


class SanitizedToolResult(FrozenAgentModel):
    """Canonical immutable copy of a credential-free tool response."""

    request_id: str
    tool_name: str
    run_id: str
    payload_json: str
    response_hash: str
    evidence_ids: tuple[str, ...]


_SENSITIVE_KEYS = {
    "authorization",
    "clickhouse_password",
    "credential",
    "credentials",
    "iam_token",
    "password",
    "secret",
    "token",
}


def sanitize_mapping(value: object) -> object:
    """Remove credential-bearing keys while preserving analytical evidence."""

    if isinstance(value, Mapping):
        return {
            str(key): sanitize_mapping(item)
            for key, item in value.items()
            if str(key).casefold() not in _SENSITIVE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_mapping(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _json_pointer(path: tuple[str, ...]) -> str:
    escaped = (part.replace("~", "~0").replace("/", "~1") for part in path)
    return "/" + "/".join(escaped)


def _evidence_kind(key: str) -> EvidenceKind | None:
    normalized = key.casefold()
    exact = {
        "coefficient": EvidenceKind.CORRELATION_COEFFICIENT,
        "sample_size": EvidenceKind.SAMPLE_SIZE,
        "dropped_pairs": EvidenceKind.DROPPED_PAIR_COUNT,
        "rank": EvidenceKind.RANK,
        "mean": EvidenceKind.MEAN,
        "median": EvidenceKind.MEDIAN,
        "difference_from_mean": EvidenceKind.DIFFERENCE_FROM_MEAN,
        "difference_from_median": EvidenceKind.DIFFERENCE_FROM_MEDIAN,
        "percent_difference_from_median": EvidenceKind.PERCENT_DIFFERENCE_FROM_MEDIAN,
        "start_value": EvidenceKind.TREND_START_VALUE,
        "end_value": EvidenceKind.TREND_END_VALUE,
        "absolute_change": EvidenceKind.TREND_ABSOLUTE_CHANGE,
        "percent_change": EvidenceKind.TREND_PERCENT_CHANGE,
        "cagr_percent": EvidenceKind.TREND_CAGR_PERCENT,
        "average_annual_change": EvidenceKind.TREND_AVERAGE_ANNUAL_CHANGE,
        "linear_slope_per_year": EvidenceKind.TREND_LINEAR_SLOPE_PER_YEAR,
        "annualized_change_volatility_percent": (
            EvidenceKind.TREND_ANNUALIZED_CHANGE_VOLATILITY_PERCENT
        ),
        "observation_count": EvidenceKind.OBSERVATION_COUNT,
        "missing_count": EvidenceKind.MISSING_COUNT,
        "x_value": EvidenceKind.OBSERVATION,
        "y_value": EvidenceKind.OBSERVATION,
        "value": EvidenceKind.OBSERVATION,
    }
    if normalized in exact:
        return exact[normalized]
    if normalized.endswith("_ratio"):
        return EvidenceKind.COVERAGE_PERCENT
    if normalized.endswith("year") or normalized == "year":
        return EvidenceKind.YEAR
    if normalized.endswith("count") or normalized in {"row_count", "expected_years"}:
        return EvidenceKind.COUNT
    return None


_METRIC_UNIT_KINDS = {
    EvidenceKind.OBSERVATION,
    EvidenceKind.MEAN,
    EvidenceKind.MEDIAN,
    EvidenceKind.DIFFERENCE_FROM_MEAN,
    EvidenceKind.DIFFERENCE_FROM_MEDIAN,
    EvidenceKind.TREND_START_VALUE,
    EvidenceKind.TREND_END_VALUE,
    EvidenceKind.TREND_ABSOLUTE_CHANGE,
}
_METRIC_PER_YEAR_KINDS = {
    EvidenceKind.TREND_AVERAGE_ANNUAL_CHANGE,
    EvidenceKind.TREND_LINEAR_SLOPE_PER_YEAR,
}
_PERCENT_KINDS = {
    EvidenceKind.PERCENT_DIFFERENCE_FROM_MEDIAN,
    EvidenceKind.TREND_PERCENT_CHANGE,
    EvidenceKind.TREND_CAGR_PERCENT,
    EvidenceKind.TREND_ANNUALIZED_CHANGE_VOLATILITY_PERCENT,
    EvidenceKind.COVERAGE_PERCENT,
}


def _per_year_unit(unit: str | None) -> str | None:
    return f"{unit} / year" if unit else None


def _semantic_units(
    kind: EvidenceKind,
    key: str,
    context: Mapping[str, object],
) -> tuple[str | None, str | None]:
    """Assign units from value semantics instead of inheriting the metric blindly."""

    prefix = key[0] if key in {"x_value", "y_value"} else None
    raw_unit = context.get(f"{prefix}_unit") if prefix else context.get("unit")
    raw_display_unit = (
        context.get(f"{prefix}_display_unit") if prefix else context.get("display_unit")
    )
    unit = str(raw_unit) if raw_unit is not None else None
    display_unit = str(raw_display_unit) if raw_display_unit is not None else None
    if kind in _METRIC_UNIT_KINDS:
        return unit, display_unit
    if kind in _METRIC_PER_YEAR_KINDS:
        return _per_year_unit(unit), _per_year_unit(display_unit)
    if kind in _PERCENT_KINDS:
        return "%", "%"
    return None, None


def _warnings(node: Mapping[str, object]) -> tuple[str, ...]:
    raw = node.get("warnings", ())
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(item) for item in raw)


def _context(parent: Mapping[str, object], node: Mapping[str, object]) -> dict[str, object]:
    merged = dict(parent)
    for key in (
        "run_id",
        "source_id",
        "indicator_code",
        "metric_key",
        "alias",
        "indicator_alias",
        "country_code",
        "country_name",
        "year",
        "observation_year",
        "start_year",
        "end_year",
        "unit",
        "display_unit",
        "x_source_id",
        "x_indicator_code",
        "x_indicator_alias",
        "x_unit",
        "x_display_unit",
        "y_source_id",
        "y_indicator_code",
        "y_indicator_alias",
        "y_unit",
        "y_display_unit",
    ):
        if key in node and node[key] is not None:
            merged[key] = node[key]
    return merged


def _context_metric_keys(context: Mapping[str, object]) -> tuple[str, ...]:
    values: list[str] = []
    if context.get("metric_key") is not None:
        values.append(str(context["metric_key"]))
    source_id = context.get("source_id")
    indicator_code = context.get("indicator_code")
    if source_id is not None and indicator_code is not None:
        values.append(f"{source_id}:{indicator_code}")
    for prefix in ("x", "y"):
        prefixed_source = context.get(f"{prefix}_source_id")
        prefixed_code = context.get(f"{prefix}_indicator_code")
        prefixed_alias = context.get(f"{prefix}_indicator_alias")
        if prefixed_source is not None and prefixed_code is not None:
            values.append(f"{prefixed_source}:{prefixed_code}")
        if prefixed_code is not None:
            values.append(str(prefixed_code))
        if prefixed_alias is not None:
            values.append(str(prefixed_alias))
    return tuple(dict.fromkeys(values))


def _period(context: Mapping[str, object]) -> str | None:
    start = context.get("start_year")
    end = context.get("end_year")
    if start is not None or end is not None:
        return f"{start or '?'}-{end or '?'}"
    return None


class EvidenceLedger(FrozenAgentModel):
    """Immutable request-scoped ledger of sanitized tool results and facts."""

    entries: tuple[EvidenceItem, ...] = ()
    responses: tuple[SanitizedToolResult, ...] = ()

    def extend_from_tool_result(
        self,
        *,
        tool_name: str,
        envelope: Mapping[str, object],
        active_run_id: str,
    ) -> EvidenceLedger:
        """Return a new ledger containing facts extracted from one response."""

        sanitized = sanitize_mapping(envelope)
        if not isinstance(sanitized, dict):
            raise ValueError("tool result must be a JSON object")
        request_id = str(sanitized.get("request_id", "unknown"))
        data = sanitized.get("data")
        if not isinstance(data, dict):
            raise ValueError("tool result data must be a JSON object")
        run_id = str(data.get("run_id") or active_run_id)
        payload_json = json.dumps(
            sanitized,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        response_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        items: list[EvidenceItem] = []

        def next_evidence_id() -> str:
            return f"ev_{len(self.entries) + len(items) + 1:03d}"

        def walk(
            node: object,
            path: tuple[str, ...],
            inherited: Mapping[str, object],
        ) -> None:
            if isinstance(node, Mapping):
                object_node = {str(key): item for key, item in node.items()}
                context = _context(inherited, object_node)
                inherited_warnings = inherited.get("warnings", ())
                node_warnings = _warnings(object_node) or (
                    tuple(str(item) for item in inherited_warnings)
                    if isinstance(inherited_warnings, (list, tuple))
                    else ()
                )
                context["warnings"] = node_warnings
                numeric_keys = {
                    key
                    for key, item in object_node.items()
                    if _evidence_kind(key) is not None
                    and isinstance(item, (int, float))
                    and not isinstance(item, bool)
                }
                related_metric_keys = _context_metric_keys(context)
                if (
                    path
                    and (context.get("country_code") or context.get("indicator_code"))
                    and not numeric_keys
                ):
                    source_id = context.get("source_id") or context.get("x_source_id")
                    indicator_code = context.get("indicator_code") or context.get(
                        "x_indicator_code"
                    )
                    items.append(
                        EvidenceItem(
                            evidence_id=next_evidence_id(),
                            request_id=request_id,
                            tool_name=tool_name,
                            run_id=str(context.get("run_id") or run_id),
                            source_id=(int(str(source_id)) if source_id is not None else None),
                            indicator_code=(
                                str(indicator_code) if indicator_code is not None else None
                            ),
                            metric_key=related_metric_keys[0] if related_metric_keys else None,
                            related_metric_keys=related_metric_keys,
                            alias=(
                                str(
                                    context.get("alias")
                                    or context.get("indicator_alias")
                                    or context.get("x_indicator_alias")
                                )
                                if context.get("alias") is not None
                                or context.get("indicator_alias") is not None
                                or context.get("x_indicator_alias") is not None
                                else None
                            ),
                            country_code=(
                                str(context["country_code"])
                                if context.get("country_code") is not None
                                else None
                            ),
                            country_name=(
                                str(context["country_name"])
                                if context.get("country_name") is not None
                                else None
                            ),
                            year=(
                                int(str(context.get("year") or context.get("observation_year")))
                                if context.get("year") is not None
                                or context.get("observation_year") is not None
                                else None
                            ),
                            period=_period(context),
                            unit=(
                                str(context["unit"]) if context.get("unit") is not None else None
                            ),
                            display_unit=(
                                str(context["display_unit"])
                                if context.get("display_unit") is not None
                                else None
                            ),
                            warnings=node_warnings,
                            json_pointer=_json_pointer(path),
                            response_hash=response_hash,
                        )
                    )
                for key, item in object_node.items():
                    kind = _evidence_kind(key)
                    if (
                        kind is not None
                        and isinstance(item, (int, float))
                        and not isinstance(item, bool)
                    ):
                        item_path = (*path, key)
                        value_source_id = context.get("source_id") or context.get("x_source_id")
                        value_indicator_code = context.get("indicator_code") or context.get(
                            "x_indicator_code"
                        )
                        value_alias = (
                            context.get("alias")
                            or context.get("indicator_alias")
                            or context.get("x_indicator_alias")
                        )
                        if key in {"x_value", "y_value"}:
                            prefix = key[0]
                            value_source_id = context.get(f"{prefix}_source_id")
                            value_indicator_code = context.get(f"{prefix}_indicator_code")
                            value_alias = context.get(f"{prefix}_indicator_alias")
                        value_metric_key = (
                            f"{value_source_id}:{value_indicator_code}"
                            if value_source_id is not None and value_indicator_code is not None
                            else related_metric_keys[0]
                            if related_metric_keys
                            else None
                        )
                        semantic_unit, semantic_display_unit = _semantic_units(
                            kind,
                            key,
                            context,
                        )
                        items.append(
                            EvidenceItem(
                                evidence_id=next_evidence_id(),
                                request_id=request_id,
                                tool_name=tool_name,
                                run_id=str(context.get("run_id") or run_id),
                                source_id=(
                                    int(str(value_source_id))
                                    if value_source_id is not None
                                    else None
                                ),
                                indicator_code=(
                                    str(value_indicator_code)
                                    if value_indicator_code is not None
                                    else None
                                ),
                                metric_key=value_metric_key,
                                related_metric_keys=related_metric_keys,
                                alias=(str(value_alias) if value_alias is not None else None),
                                country_code=(
                                    str(context["country_code"])
                                    if context.get("country_code") is not None
                                    else None
                                ),
                                country_name=(
                                    str(context["country_name"])
                                    if context.get("country_name") is not None
                                    else None
                                ),
                                year=(
                                    int(
                                        str(
                                            context.get("year")
                                            or context.get("observation_year")
                                            or item
                                        )
                                    )
                                    if kind == "year"
                                    or context.get("year") is not None
                                    or context.get("observation_year") is not None
                                    else None
                                ),
                                period=_period(context),
                                value=float(item),
                                kind=kind,
                                unit=semantic_unit,
                                display_unit=semantic_display_unit,
                                warnings=node_warnings,
                                json_pointer=_json_pointer(item_path),
                                response_hash=response_hash,
                            )
                        )
                    walk(item, (*path, key), context)
            elif isinstance(node, (list, tuple)):
                for index, item in enumerate(node):
                    walk(item, (*path, str(index)), inherited)

        root_context: dict[str, object] = {
            "run_id": run_id,
            "warnings": _warnings(data),
        }
        if tool_name == "calculate_correlation_v1":
            countries_used = data.get("countries_used")
            if isinstance(countries_used, (list, tuple)) and len(countries_used) == 1:
                root_context["country_code"] = str(countries_used[0])
            years_used = data.get("years_used")
            if isinstance(years_used, (list, tuple)):
                numeric_years = tuple(
                    int(item)
                    for item in years_used
                    if isinstance(item, int) and not isinstance(item, bool)
                )
                if numeric_years:
                    root_context["start_year"] = min(numeric_years)
                    root_context["end_year"] = max(numeric_years)
        walk(data, ("data",), root_context)
        evidence_ids = tuple(item.evidence_id for item in items)
        result = SanitizedToolResult(
            request_id=request_id,
            tool_name=tool_name,
            run_id=run_id,
            payload_json=payload_json,
            response_hash=response_hash,
            evidence_ids=evidence_ids,
        )
        return EvidenceLedger(
            entries=(*self.entries, *items),
            responses=(*self.responses, result),
        )

    def by_ids(self, evidence_ids: Iterable[str]) -> tuple[EvidenceItem, ...]:
        """Resolve evidence references without exposing raw tool payloads."""

        wanted = set(evidence_ids)
        return tuple(item for item in self.entries if item.evidence_id in wanted)

    def model_catalog(self) -> tuple[ModelEvidence, ...]:
        """Expose safe evidence facts with stable request-local opaque identifiers."""

        catalog: list[ModelEvidence] = []
        seen: set[tuple[object, ...]] = set()
        for item in self.entries:
            identity = (
                item.kind,
                item.country_code or item.country_name,
                item.metric_key or item.alias or item.indicator_code,
                item.year,
                item.period,
                item.value,
                item.unit,
                item.display_unit,
            )
            if item.kind is EvidenceKind.OBSERVATION and identity in seen:
                continue
            if item.kind is EvidenceKind.OBSERVATION:
                seen.add(identity)
            catalog.append(
                ModelEvidence(
                    evidence_id=item.evidence_id,
                    tool=item.tool_name,
                    country=item.country_code or item.country_name,
                    country_name=item.country_name,
                    metric=item.alias or item.metric_key or item.indicator_code,
                    year=item.year,
                    period=item.period,
                    value=item.value,
                    kind=item.kind,
                    unit=item.unit,
                    display_unit=item.display_unit,
                )
            )
        return tuple(catalog)


_DATA_BACKED_CLAIM_KINDS = {
    "fact",
    "calculated",
    "correlation",
    "ranking",
    "percentage",
    "sample_size",
}


def _draft_claim_json_schema(schema: dict[str, Any]) -> None:
    """Express the conditional evidence minimum in the model-facing JSON Schema."""

    schema["anyOf"] = [
        {
            "properties": {
                "kind": {"enum": sorted(_DATA_BACKED_CLAIM_KINDS)},
                "evidence_refs": {"minItems": 1},
            },
            "required": ["kind", "evidence_refs"],
        },
        {
            "properties": {
                "kind": {"enum": ["interpretation", "warning"]},
            },
            "required": ["kind", "evidence_refs"],
        },
    ]


class DraftClaim(FrozenAgentModel):
    """One structured claim proposed by the model before verification."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_extra=_draft_claim_json_schema,
    )

    claim_id: str
    kind: ClaimKind
    text: str
    country: str | None = None
    metric_key: str | None = None
    year: int | None = None
    numeric_value: float | None = None
    unit: str | None = None
    evidence_kind: EvidenceKind | None = None
    evidence_refs: tuple[str, ...]


class DraftSection(FrozenAgentModel):
    """A renderable answer section that references structured claims."""

    heading: str | None = None
    text: str = ""
    claim_ids: tuple[str, ...] = ()


class StructuredDraft(FrozenAgentModel):
    """Strict pre-final answer generated by the Responses API."""

    sections: tuple[DraftSection, ...]
    claims: tuple[DraftClaim, ...]
    warnings: tuple[str, ...] = ()

    @model_validator(mode="after")
    def section_claims_must_exist(self) -> StructuredDraft:
        known = {claim.claim_id for claim in self.claims}
        referenced = {claim_id for section in self.sections for claim_id in section.claim_ids}
        missing = referenced - known
        if missing:
            raise ValueError(f"sections reference unknown claims: {', '.join(sorted(missing))}")
        return self


class ModelDraftClaim(FrozenAgentModel):
    """Minimal claim DTO accepted from model-only finalization rounds."""

    claim_id: str
    kind: ClaimKind
    text: str
    evidence_refs: tuple[str, ...]


class ModelDraftSection(FrozenAgentModel):
    """Model-facing section whose visible content is entirely claim-backed."""

    heading: str
    claim_ids: tuple[str, ...]


class ModelStructuredDraft(FrozenAgentModel):
    """Provider-facing draft without ledger-owned canonical metadata."""

    sections: tuple[ModelDraftSection, ...]
    claims: tuple[ModelDraftClaim, ...]
    warnings: tuple[str, ...]

    @model_validator(mode="after")
    def section_claims_must_exist(self) -> ModelStructuredDraft:
        known = {claim.claim_id for claim in self.claims}
        referenced = {claim_id for section in self.sections for claim_id in section.claim_ids}
        missing = referenced - known
        if missing:
            raise ValueError(f"sections reference unknown claims: {', '.join(sorted(missing))}")
        return self

    def to_internal(self) -> StructuredDraft:
        """Convert to the richer application-owned draft before ledger enrichment."""

        return StructuredDraft(
            sections=tuple(
                DraftSection(
                    heading=section.heading or None,
                    claim_ids=section.claim_ids,
                )
                for section in self.sections
            ),
            claims=tuple(
                DraftClaim(
                    claim_id=claim.claim_id,
                    kind=claim.kind,
                    text=claim.text,
                    evidence_refs=claim.evidence_refs,
                )
                for claim in self.claims
            ),
            warnings=self.warnings,
        )


def model_finalization_json_schema() -> dict[str, Any]:
    """Return a flat provider-safe schema for model-only finalization."""

    return {
        "type": "object",
        "properties": {
            "sections": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "heading": {"type": "string"},
                        "claim_ids": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["heading", "claim_ids"],
                    "additionalProperties": False,
                },
            },
            "claims": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "claim_id": {"type": "string"},
                        "kind": {
                            "type": "string",
                            "enum": [
                                "fact",
                                "calculated",
                                "interpretation",
                                "warning",
                                "correlation",
                                "ranking",
                                "percentage",
                                "sample_size",
                            ],
                        },
                        "text": {"type": "string"},
                        "evidence_refs": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["claim_id", "kind", "text", "evidence_refs"],
                    "additionalProperties": False,
                },
            },
            "warnings": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["sections", "claims", "warnings"],
        "additionalProperties": False,
    }


class VerificationIssue(FrozenAgentModel):
    """Deterministic reason why a drafted claim cannot be certified."""

    code: str
    message: str
    claim_id: str | None = None


class VerificationResult(FrozenAgentModel):
    """Outcome of deterministic evidence certification."""

    valid: bool
    issues: tuple[VerificationIssue, ...] = ()
    verified_claim_ids: tuple[str, ...] = ()


class FunctionCall(FrozenAgentModel):
    """One custom function call emitted by the model."""

    call_id: str
    name: str
    arguments: str | dict[str, Any]


class ToolChoiceFunction(FrozenAgentModel):
    """One function identifier inside Yandex Responses allowed_tools."""

    type: Literal["function"] = "function"
    name: str


class AllowedToolChoice(FrozenAgentModel):
    """Yandex Responses policy constraining the model to an allowed tool subset."""

    type: Literal["allowed_tools"] = "allowed_tools"
    mode: Literal["auto", "required"]
    tools: tuple[ToolChoiceFunction, ...]


class ResponsesTurnRequest(FrozenAgentModel):
    """Provider-neutral request passed to the Responses API adapter."""

    model: str
    instructions: str
    input_items: tuple[dict[str, Any], ...]
    tools: tuple[dict[str, Any], ...]
    tool_choice: AllowedToolChoice | Literal["none", "auto", "required"]
    response_schema: dict[str, Any] | None
    previous_response_id: str | None = None


class ResponsesTurnResult(FrozenAgentModel):
    """Normalized output from one Responses API call."""

    response_id: str
    conversation_id: str | None = None
    function_calls: tuple[FunctionCall, ...] = ()
    draft: StructuredDraft | None = None
    draft_validation_failed: bool = False
    draft_validation_issues: tuple[str, ...] = ()

    @model_validator(mode="after")
    def require_calls_or_draft(self) -> ResponsesTurnResult:
        output_kinds = sum(
            (
                bool(self.function_calls),
                self.draft is not None,
                self.draft_validation_failed,
            )
        )
        if output_kinds != 1:
            raise ValueError(
                "a response must contain exactly one of function calls, a structured draft, "
                "or a structured-draft validation failure"
            )
        if self.draft_validation_issues and not self.draft_validation_failed:
            raise ValueError("draft validation issues require a validation failure")
        return self


AgentRequest.model_rebuild()
AgentResponse.model_rebuild()
