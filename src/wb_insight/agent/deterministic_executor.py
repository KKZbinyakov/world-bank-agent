"""Direct execution of typed analytical plans through the allowlisted Tool API."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Literal, Protocol, cast

from wb_insight.agent.deterministic_router import (
    AgentPlan,
    country_identity,
    plan_metric_identities,
)
from wb_insight.agent.metric_resolution import MetricIdentity, metric_identity
from wb_insight.agent.models import (
    AgentState,
    ClarificationReason,
    DraftClaim,
    DraftSection,
    EvidenceLedger,
    PlanIntent,
    ResolvedCountry,
    ResolvedMetric,
    StructuredDraft,
    ToolTraceEntry,
    ValueToolName,
)
from wb_insight.agent.request_policy import SEARCH_TOOL_NAMES, VALUE_TOOL_NAMES
from wb_insight.agent.tool_contracts import validate_tool_arguments


class DeterministicToolGateway(Protocol):
    """Narrow Tool API boundary used by the deterministic executor."""

    def invoke_tool(self, name: str, arguments: Mapping[str, object]) -> dict[str, object]: ...


class DeterministicPlanError(ValueError):
    """A typed plan cannot be executed without guessing arguments."""


class DeterministicExecutionResult:
    """Internal result containing only request-local analytical state."""

    def __init__(
        self,
        *,
        plan: AgentPlan,
        state: AgentState,
        ledger: EvidenceLedger,
        trace: tuple[ToolTraceEntry, ...],
        tool_name: str | None,
        arguments: Mapping[str, object] | None = None,
        clarification_reason: ClarificationReason | None = None,
        clarification_options: tuple[str, ...] = (),
    ) -> None:
        self.plan = plan
        self.state = state
        self.ledger = ledger
        self.trace = trace
        self.tool_name = tool_name
        self.arguments = dict(arguments or {})
        self.clarification_reason = clarification_reason
        self.clarification_options = clarification_options


DIRECT_TOOL_BY_INTENT: dict[PlanIntent, str] = {
    PlanIntent.CATALOG_COUNTRY_SEARCH: "search_countries_v1",
    PlanIntent.CATALOG_METRIC_SEARCH: "search_indicators_v1",
    PlanIntent.SNAPSHOT: "get_country_snapshot_v1",
    PlanIntent.TIMESERIES: "get_timeseries_v1",
    PlanIntent.TREND: "calculate_trend_v1",
    PlanIntent.COMPARE: "compare_countries_v1",
    PlanIntent.CORRELATION: "calculate_correlation_v1",
    PlanIntent.DATA_QUALITY: "get_data_quality_v1",
}


def _argument_fingerprint(tool_name: str, arguments: Mapping[str, object]) -> str:
    canonical = json.dumps(
        [tool_name, arguments],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _metric_model(identity: MetricIdentity) -> ResolvedMetric:
    source_id_text, _ = identity.metric_key.split(":", maxsplit=1)
    russian_name = next(
        (term for term in identity.search_terms if not term.isascii()),
        None,
    )
    english_name = next(
        (term for term in identity.search_terms if term.isascii()),
        identity.indicator_code,
    )
    return ResolvedMetric(
        metric_key=identity.metric_key,
        source_id=int(source_id_text),
        indicator_code=identity.indicator_code,
        alias=identity.aliases[0] if identity.aliases else None,
        indicator_name=english_name,
        indicator_name_ru=russian_name,
        resolution_confidence="canonical_argument",
    )


def _country_models(codes: tuple[str, ...]) -> tuple[ResolvedCountry, ...]:
    resolved: list[ResolvedCountry] = []
    for code in codes:
        identity = country_identity(code)
        if identity is None:
            raise DeterministicPlanError(f"country {code} is not an exact local identity")
        resolved.append(
            ResolvedCountry(
                country_code=identity.code,
                country_name=identity.name,
                country_name_ru=identity.name_ru,
                resolution_confidence="canonical_argument",
            )
        )
    return tuple(resolved)


def _metric_models(plan: AgentPlan) -> tuple[ResolvedMetric, ...]:
    keys = plan_metric_identities(plan)
    if len(keys) != len(plan.metric_terms):
        raise DeterministicPlanError("one or more metric terms are not exact catalog identities")
    resolved: list[ResolvedMetric] = []
    for key in keys:
        identity = metric_identity(key)
        if identity is None:
            raise DeterministicPlanError(f"metric {key} is not an exact local identity")
        resolved.append(_metric_model(identity))
    return tuple(resolved)


def _search_matches(envelope: Mapping[str, object]) -> tuple[Mapping[str, object], ...]:
    data = envelope.get("data")
    if not isinstance(data, Mapping):
        return ()
    matches = data.get("matches")
    if not isinstance(matches, (list, tuple)):
        return ()
    return tuple(item for item in matches if isinstance(item, Mapping))


class DeterministicExecutor:
    """Build validated tool arguments and execute without model tool selection."""

    def __init__(self, gateway: DeterministicToolGateway) -> None:
        self._gateway = gateway

    def execute(
        self,
        plan: AgentPlan,
        *,
        state: AgentState,
        run_id: str,
    ) -> DeterministicExecutionResult:
        if not plan.uses_deterministic_executor:
            raise DeterministicPlanError("plan is not eligible for deterministic execution")
        tool_name = DIRECT_TOOL_BY_INTENT[plan.intent]
        arguments = self._arguments(plan, tool_name)
        envelope = self._gateway.invoke_tool(tool_name, arguments)
        ledger = EvidenceLedger().extend_from_tool_result(
            tool_name=tool_name,
            envelope=envelope,
            active_run_id=run_id,
        )
        matches = _search_matches(envelope)
        clarification_reason: ClarificationReason | None = None
        clarification_options: tuple[str, ...] = ()
        if tool_name == "search_countries_v1" and plan.country_queries != ("",):
            if not matches:
                clarification_reason = ClarificationReason.COUNTRY_NOT_FOUND
            elif len(matches) > 1:
                clarification_reason = ClarificationReason.AMBIGUOUS_COUNTRY
                clarification_options = tuple(
                    str(item.get("country_code") or item.get("country_name")) for item in matches
                )
        if tool_name == "search_indicators_v1":
            if not matches:
                clarification_reason = ClarificationReason.METRIC_NOT_FOUND
            elif len(matches) > 1 and plan.intent is not PlanIntent.CATALOG_METRIC_SEARCH:
                clarification_reason = ClarificationReason.AMBIGUOUS_METRIC
                clarification_options = tuple(
                    str(item.get("metric_key") or item.get("indicator_code")) for item in matches
                )

        countries = (
            _country_models(plan.countries)
            if plan.countries and clarification_reason is None
            else state.resolved_countries
        )
        metrics = (
            _metric_models(plan)
            if plan.metric_terms and clarification_reason is None
            else state.resolved_metrics
        )
        updated = state.with_selections(
            countries=countries,
            metrics=metrics,
            start_year=plan.start_year,
            end_year=plan.end_year,
            comparison_mode=(
                "common_year" if plan.common_year else "latest" if plan.latest else None
            ),
            last_intent=plan.intent,
            explicit_year=plan.explicit_year,
            method=plan.method,
            last_successful_value_tool=(
                cast(ValueToolName, tool_name)
                if tool_name in VALUE_TOOL_NAMES
                else state.last_successful_value_tool
            ),
        ).model_copy(
            update={"previous_tool_result_refs": tuple(item.evidence_id for item in ledger.entries)}
        )
        trace = (
            ToolTraceEntry(
                tool_name=tool_name,
                status="ok",
                request_id=(str(envelope["request_id"]) if envelope.get("request_id") else None),
                evidence_ids=tuple(item.evidence_id for item in ledger.entries),
                round_index=1,
                call_category=(
                    "search"
                    if tool_name in SEARCH_TOOL_NAMES
                    else "value"
                    if tool_name in VALUE_TOOL_NAMES
                    else None
                ),
                argument_fingerprint=_argument_fingerprint(tool_name, arguments),
                match_count=len(matches) if tool_name in SEARCH_TOOL_NAMES else None,
                top_match_id=self._top_match_id(tool_name, matches),
                resolved_country_codes=tuple(item.country_code for item in countries),
                resolved_metric_keys=tuple(item.metric_key for item in metrics),
                start_year=self._optional_int(arguments.get("start_year")),
                end_year=self._optional_int(arguments.get("end_year")),
                explicit_year=self._optional_int(arguments.get("year")),
                method=(
                    cast(Literal["pearson", "spearman"], arguments["method"])
                    if arguments.get("method") in {"pearson", "spearman"}
                    else None
                ),
                mode=str(arguments["mode"]) if arguments.get("mode") is not None else None,
                state_changed=updated != state,
            ),
        )
        return DeterministicExecutionResult(
            plan=plan,
            state=updated,
            ledger=ledger,
            trace=trace,
            tool_name=tool_name,
            arguments=arguments,
            clarification_reason=clarification_reason,
            clarification_options=clarification_options,
        )

    @staticmethod
    def _arguments(plan: AgentPlan, tool_name: str) -> dict[str, object]:
        metrics = list(plan_metric_identities(plan))
        countries = list(plan.countries)
        raw: dict[str, object]
        if tool_name == "search_countries_v1":
            query = plan.country_queries[0] if plan.country_queries else countries[0]
            raw = {"query": query, "limit": 20}
        elif tool_name == "search_indicators_v1":
            if not plan.metric_terms:
                raise DeterministicPlanError("metric catalog search requires a metric term")
            identity = metric_identity(plan.metric_terms[0])
            raw = {
                "query": identity.indicator_code if identity is not None else plan.metric_terms[0],
                "categories": [identity.category] if identity is not None else [],
                "limit": 20,
            }
        elif tool_name == "get_timeseries_v1":
            raw = {
                "countries": countries,
                "metrics": metrics,
                "start_year": plan.start_year,
                "end_year": plan.end_year,
            }
        elif tool_name == "get_country_snapshot_v1":
            mode = (
                "year"
                if plan.explicit_year is not None
                else ("common_year" if plan.common_year else "latest_available")
            )
            raw = {
                "countries": countries,
                "metrics": metrics,
                "mode": mode,
                "year": plan.explicit_year if mode == "year" else None,
            }
        elif tool_name == "calculate_trend_v1":
            raw = {
                "country": countries[0],
                "metric": metrics[0],
                "start_year": plan.start_year,
                "end_year": plan.end_year,
            }
        elif tool_name == "compare_countries_v1":
            raw = {
                "countries": countries,
                "metric": metrics[0],
                "year": plan.explicit_year,
                "descending": True,
            }
        elif tool_name == "calculate_correlation_v1":
            raw = {
                "countries": countries,
                "x_metric": plan.x_metric_term,
                "y_metric": plan.y_metric_term,
                "start_year": plan.start_year,
                "end_year": plan.end_year,
                "method": plan.method or "pearson",
                "min_observations": 3,
            }
        elif tool_name == "get_data_quality_v1":
            raw = {"countries": countries, "metrics": metrics}
        else:  # pragma: no cover - mapping and allowlist are exhaustive
            raise DeterministicPlanError(f"unsupported deterministic tool: {tool_name}")
        return validate_tool_arguments(tool_name, raw)

    @staticmethod
    def _top_match_id(
        tool_name: str,
        matches: tuple[Mapping[str, object], ...],
    ) -> str | None:
        if not matches:
            return None
        first = matches[0]
        if tool_name == "search_countries_v1":
            return str(first.get("country_code")) if first.get("country_code") else None
        return str(first.get("metric_key")) if first.get("metric_key") else None

    @staticmethod
    def _optional_int(value: object) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) else None


def deterministic_catalog_draft(ledger: EvidenceLedger) -> StructuredDraft:
    """Render non-quantitative catalog matches as verifier-backed factual claims."""

    claims: list[DraftClaim] = []
    seen: set[tuple[str | None, str | None]] = set()
    for item in ledger.entries:
        identity = (item.country_code, item.indicator_code)
        if identity in seen or (identity == (None, None)):
            continue
        seen.add(identity)
        if item.country_code:
            text = f"{item.country_name or item.country_code} ({item.country_code})."
            country = item.country_code
            metric = None
        else:
            text = f"Показатель {item.alias or item.indicator_code}."
            country = None
            metric = item.metric_key or item.indicator_code
        claim_id = f"catalog_{len(claims) + 1:03d}"
        claims.append(
            DraftClaim(
                claim_id=claim_id,
                kind="fact",
                text=text,
                country=country,
                metric_key=metric,
                evidence_refs=(item.evidence_id,),
            )
        )
    return StructuredDraft(
        sections=(
            DraftSection(
                heading="Каталог",
                claim_ids=tuple(claim.claim_id for claim in claims),
            ),
        ),
        claims=tuple(claims),
    )
