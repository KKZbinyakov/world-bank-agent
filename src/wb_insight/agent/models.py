"""Typed, secret-free contracts for the WB Insight text agent."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ClaimKind = Literal[
    "fact",
    "calculated",
    "interpretation",
    "correlation",
    "ranking",
    "percentage",
    "sample_size",
]
EvidenceValueKind = Literal[
    "observation",
    "statistic",
    "percentage",
    "ranking",
    "correlation",
    "sample_size",
    "year",
    "count",
]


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
    tool_name: str
    request_id: str
    run_id: str
    json_pointer: str


class ToolTraceEntry(FrozenAgentModel):
    """A safe execution summary that excludes arguments and response payloads."""

    tool_name: str
    status: Literal["ok", "error", "rejected"]
    request_id: str | None = None
    evidence_ids: tuple[str, ...] = ()


class AgentResponse(AgentModel):
    """Public response from the Agent Cloud Function."""

    answer: str
    conversation_id: str | None = None
    response_id: str
    run_id: str
    citations: tuple[EvidenceReference, ...] = ()
    warnings: tuple[str, ...] = ()
    tool_trace: tuple[ToolTraceEntry, ...] = ()


class ResolvedCountry(FrozenAgentModel):
    """Country identity retained between turns, never a cached observation."""

    country_code: str = Field(min_length=3, max_length=3)
    country_name: str
    country_name_ru: str | None = None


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


class AgentState(FrozenAgentModel):
    """Conversation selections; analytical values are deliberately not cached."""

    conversation_id: str
    previous_response_id: str | None = None
    active_run_id: str
    resolved_countries: tuple[ResolvedCountry, ...] = ()
    resolved_metrics: tuple[ResolvedMetric, ...] = ()
    start_year: int | None = None
    end_year: int | None = None
    comparison_mode: str | None = None
    previous_tool_result_refs: tuple[str, ...] = ()

    def for_run(self, run_id: str) -> AgentState:
        """Invalidate analytical references whenever the active run changes."""

        if run_id == self.active_run_id:
            return self
        return self.model_copy(
            update={
                "active_run_id": run_id,
                "previous_response_id": None,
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
        comparison_mode: str | None = None,
    ) -> AgentState:
        """Retain identities while invalidating prior analytical references on change."""

        updates: dict[str, object] = {
            "resolved_countries": countries or self.resolved_countries,
            "resolved_metrics": metrics or self.resolved_metrics,
            "start_year": start_year,
            "end_year": end_year,
            "comparison_mode": comparison_mode,
        }
        changed = any(getattr(self, key) != value for key, value in updates.items())
        if changed:
            updates["previous_tool_result_refs"] = ()
        return self.model_copy(update=updates)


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
    value_kind: EvidenceValueKind | None = None
    unit: str | None = None
    display_unit: str | None = None
    warnings: tuple[str, ...] = ()
    json_pointer: str
    response_hash: str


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


def _value_kind(key: str) -> EvidenceValueKind | None:
    normalized = key.casefold()
    if normalized in {"coefficient"}:
        return "correlation"
    if normalized in {"sample_size", "observation_count"}:
        return "sample_size"
    if normalized == "rank":
        return "ranking"
    if "percent" in normalized or normalized.endswith("_ratio"):
        return "percentage"
    if normalized.endswith("year") or normalized == "year":
        return "year"
    if normalized.endswith("count") or normalized in {"row_count", "expected_years"}:
        return "count"
    if normalized == "value":
        return "observation"
    if normalized in {
        "absolute_change",
        "average_annual_change",
        "difference_from_mean",
        "difference_from_median",
        "linear_slope_per_year",
        "mean",
        "median",
        "start_value",
        "end_value",
        "x_value",
        "y_value",
    }:
        return "statistic"
    return None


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
        "y_source_id",
        "y_indicator_code",
        "y_indicator_alias",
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
                    if _value_kind(key) is not None
                    and isinstance(item, (int, float))
                    and not isinstance(item, bool)
                }
                related_metric_keys = _context_metric_keys(context)
                if (
                    path
                    and (context.get("country_code") or context.get("indicator_code"))
                    and not numeric_keys
                ):
                    index = len(items)
                    source_id = context.get("source_id") or context.get("x_source_id")
                    indicator_code = context.get("indicator_code") or context.get(
                        "x_indicator_code"
                    )
                    items.append(
                        EvidenceItem(
                            evidence_id=f"ev-{response_hash[:12]}-{index}",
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
                    kind = _value_kind(key)
                    if (
                        kind is not None
                        and isinstance(item, (int, float))
                        and not isinstance(item, bool)
                    ):
                        item_path = (*path, key)
                        index = len(items)
                        items.append(
                            EvidenceItem(
                                evidence_id=f"ev-{response_hash[:12]}-{index}",
                                request_id=request_id,
                                tool_name=tool_name,
                                run_id=str(context.get("run_id") or run_id),
                                source_id=(
                                    int(str(context.get("source_id") or context.get("x_source_id")))
                                    if context.get("source_id") is not None
                                    or context.get("x_source_id") is not None
                                    else None
                                ),
                                indicator_code=(
                                    str(
                                        context.get("indicator_code")
                                        or context.get("x_indicator_code")
                                    )
                                    if context.get("indicator_code") is not None
                                    or context.get("x_indicator_code") is not None
                                    else None
                                ),
                                metric_key=(
                                    related_metric_keys[0] if related_metric_keys else None
                                ),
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
                                value_kind=kind,
                                unit=(
                                    str(context["unit"])
                                    if context.get("unit") is not None
                                    else None
                                ),
                                display_unit=(
                                    str(context["display_unit"])
                                    if context.get("display_unit") is not None
                                    else None
                                ),
                                warnings=node_warnings,
                                json_pointer=_json_pointer(item_path),
                                response_hash=response_hash,
                            )
                        )
                    walk(item, (*path, key), context)
            elif isinstance(node, (list, tuple)):
                for index, item in enumerate(node):
                    walk(item, (*path, str(index)), inherited)

        walk(data, ("data",), {"run_id": run_id, "warnings": _warnings(data)})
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


class DraftClaim(FrozenAgentModel):
    """One structured claim proposed by the model before verification."""

    claim_id: str
    kind: ClaimKind
    text: str
    country: str | None = None
    metric_key: str | None = None
    year: int | None = None
    numeric_value: float | None = None
    unit: str | None = None
    evidence_refs: tuple[str, ...] = ()

    @model_validator(mode="after")
    def quantitative_claims_require_evidence(self) -> DraftClaim:
        if self.numeric_value is not None and not self.evidence_refs:
            raise ValueError("quantitative claims require evidence_refs")
        return self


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


class ResponsesTurnRequest(FrozenAgentModel):
    """Provider-neutral request passed to the Responses API adapter."""

    model: str
    instructions: str
    input_items: tuple[dict[str, Any], ...]
    tools: tuple[dict[str, Any], ...]
    response_schema: dict[str, Any]
    previous_response_id: str | None = None


class ResponsesTurnResult(FrozenAgentModel):
    """Normalized output from one Responses API call."""

    response_id: str
    conversation_id: str | None = None
    function_calls: tuple[FunctionCall, ...] = ()
    draft: StructuredDraft | None = None

    @model_validator(mode="after")
    def require_calls_or_draft(self) -> ResponsesTurnResult:
        if not self.function_calls and self.draft is None:
            raise ValueError("a response must contain function calls or a structured draft")
        if self.function_calls and self.draft is not None:
            raise ValueError("a response cannot contain calls and a final draft together")
        return self
