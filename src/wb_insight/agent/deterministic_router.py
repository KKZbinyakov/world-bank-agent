"""Conservative application-owned routing for well-formed analytical requests."""

# ruff: noqa: RUF001 -- Russian lexical rules intentionally use Cyrillic text.

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from pydantic import Field

from wb_insight.agent.metric_resolution import (
    METRIC_IDENTITIES,
    MetricResolutionStatus,
    metric_identity,
    metric_keys_in_text,
    resolve_metric_query,
)
from wb_insight.agent.models import (
    AgentState,
    ClarificationReason,
    FrozenAgentModel,
    PlanIntent,
)
from wb_insight.agent.request_policy import RequestClassification, classify_request

RouteConfidence = Literal["high", "medium", "low"]
CorrelationMethod = Literal["pearson", "spearman"]


@dataclass(frozen=True, slots=True)
class CountryIdentity:
    """Small catalog projection used only to find explicit country mentions."""

    code: str
    name: str
    name_ru: str
    terms: tuple[str, ...]


COUNTRY_IDENTITIES: tuple[CountryIdentity, ...] = (
    CountryIdentity(
        "RUS",
        "Russian Federation",
        "Россия",
        ("russia", "russian", "россия", "россии", "россию"),
    ),
    CountryIdentity(
        "KAZ",
        "Kazakhstan",
        "Казахстан",
        ("kazakhstan", "казахстан", "казахстана", "казахстаном"),
    ),
    CountryIdentity(
        "TUR",
        "Türkiye",
        "Турция",
        ("turkiye", "türkiye", "turkey", "турция", "турции", "турцию"),
    ),
    CountryIdentity(
        "DEU",
        "Germany",
        "Германия",
        ("germany", "германия", "германии", "германию"),
    ),
    CountryIdentity(
        "FRA",
        "France",
        "Франция",
        ("france", "франция", "франции", "францию"),
    ),
    CountryIdentity(
        "JPN",
        "Japan",
        "Япония",
        ("japan", "япония", "японии", "японию"),
    ),
)

_COUNTRY_BY_CODE = {item.code: item for item in COUNTRY_IDENTITIES}
_AMBIGUOUS_COUNTRIES: dict[str, tuple[str, ...]] = {
    "конго": ("COD — Демократическая Республика Конго", "COG — Республика Конго"),
    "congo": ("COD — Democratic Republic of the Congo", "COG — Republic of the Congo"),
    "корея": ("KOR — Республика Корея", "PRK — Корейская Народно-Демократическая Республика"),
    "корею": ("KOR — Республика Корея", "PRK — Корейская Народно-Демократическая Республика"),
    "кореи": ("KOR — Республика Корея", "PRK — Корейская Народно-Демократическая Республика"),
    "korea": ("KOR — Republic of Korea", "PRK — Democratic People's Republic of Korea"),
}


class AgentPlan(FrozenAgentModel):
    """Typed plan produced without a model or external NLP dependency."""

    intent: PlanIntent
    resume_intent: PlanIntent | None = None
    countries: tuple[str, ...] = ()
    country_queries: tuple[str, ...] = ()
    added_countries: tuple[str, ...] = ()
    removed_countries: tuple[str, ...] = ()
    metric_terms: tuple[str, ...] = ()
    x_metric_term: str | None = None
    y_metric_term: str | None = None
    start_year: int | None = Field(default=None, ge=1800, le=2200)
    end_year: int | None = Field(default=None, ge=1800, le=2200)
    explicit_year: int | None = Field(default=None, ge=1800, le=2200)
    method: CorrelationMethod | None = None
    latest: bool = False
    common_year: bool = False
    requires_clarification: bool = False
    clarification_reason: ClarificationReason | None = None
    clarification_options: tuple[str, ...] = ()
    route_confidence: RouteConfidence = "low"
    source_turn: int = Field(default=1, ge=1)

    @property
    def uses_deterministic_executor(self) -> bool:
        return not self.requires_clarification and self.intent in {
            PlanIntent.CATALOG_COUNTRY_SEARCH,
            PlanIntent.CATALOG_METRIC_SEARCH,
            PlanIntent.SNAPSHOT,
            PlanIntent.TIMESERIES,
            PlanIntent.TREND,
            PlanIntent.COMPARE,
            PlanIntent.CORRELATION,
            PlanIntent.DATA_QUALITY,
        }

    @property
    def uses_bounded_planner(self) -> bool:
        return self.intent in {PlanIntent.BUSINESS_ANALYSIS, PlanIntent.UNKNOWN}


_COUNTRY_CATALOG_PATTERN = re.compile(
    r"(?ix)(?:какие\s+стран\w*|каталог\w*\s+стран\w*|country\s+catalog|find\s+countries)"
)
_METRIC_CATALOG_PATTERN = re.compile(
    r"(?ix)(?:како(?:й|ие)\s+показател\w*|каталог\w*\s+(?:метрик|показател)\w*|"
    r"indicator\s+catalog|what\s+(?:indicator|metric))"
)
_COMPARE_PATTERN = re.compile(r"(?ix)(?:compare|comparison|сравн\w*|рейтинг\w*)")
_CORRELATION_PATTERN = re.compile(r"(?ix)(?:correlation|корреляц\w*|рангов\w*\s+связ\w*)")
_TREND_PATTERN = re.compile(
    r"(?ix)(?:trend|cagr|как\s+менял\w*|как\s+измен\w*|тренд\w*|рассч\w*\s+тренд\w*)"
)
_DATA_QUALITY_PATTERN = re.compile(
    r"(?ix)(?:data\s+quality|completeness|coverage|missing\s+data|"
    r"качеств\w*\s+данн\w*|полн\w*\s+данн\w*|покрыт\w*|пропуск\w*)"
)
_BUSINESS_PATTERN = re.compile(
    r"(?ix)(?:recommend|recommendation|business|product\s+launch|"
    r"рекоменд\w*|запуск\w*\s+продукт\w*|лучше\s+запуск\w*|"
    r"премиальн\w*\s+цифров\w*\s+продукт\w*|устойчив\w*)"
)
_TIMESERIES_PATTERN = re.compile(
    r"(?ix)(?:time\s*series|timeseries|временн\w*\s+ряд\w*|"
    r"динамик\w*|"
    r"\bс\s+(?:19|20)\d{2}\s*(?:года?)?(?:\s+по|\s+до|\s*[-–—])|"
    r"\bfrom\s+(?:19|20)\d{2})"
)
_LATEST_PATTERN = re.compile(r"(?ix)(?:latest|current|последн\w*|актуальн\w*|текущ\w*)")
_COMMON_YEAR_PATTERN = re.compile(r"(?ix)(?:common\s+year|общ\w*\s+год\w*)")
_ADD_PATTERN = re.compile(r"(?ix)(?:\badd\b|\binclude\b|добав\w*)")
_REMOVE_PATTERN = re.compile(r"(?ix)(?:\bremove\b|\bexclude\b|убер\w*|исключ\w*)")
_FOLLOW_UP_PATTERN = re.compile(r"(?ix)(?:а\s+теперь|теперь|now|instead|вместо|добав\w*)")
_UNDEFINED_STABILITY_PATTERN = re.compile(r"(?ix)(?:устойчив\w*|resilien\w*|stabilit\w*)")
_CAUSAL_PATTERN = re.compile(r"(?ix)(?:причин\w*|caus\w*|доказ\w*.*вызыва\w*)")
_BARE_GDP_PATTERN = re.compile(r"(?ix)\b(?:gdp|ввп)\b")
_SPECIFIC_GDP_PATTERN = re.compile(
    r"(?ix)(?:per\s+capita|на\s+душу|current\s+us|constant|текущ\w*|постоянн\w*)"
)
_POPULATION_GROWTH_PATTERN = re.compile(r"(?ix)(?:population\s+growth|рост\w*\s+населен\w*)")
_YEAR_PATTERN = re.compile(r"\b(?:18|19|20|21)\d{2}\b")
_RANGE_PATTERN = re.compile(
    r"(?ix)(?:\bfrom\s+((?:18|19|20|21)\d{2})\s+to\s+((?:18|19|20|21)\d{2})|"
    r"\bс\s+((?:18|19|20|21)\d{2})\s*(?:года?)?\s*(?:по|до|[-–—])\s*"
    r"((?:18|19|20|21)\d{2}))"
)
_BARE_RANGE_PATTERN = re.compile(r"\b((?:18|19|20|21)\d{2})\s*[-–—]\s*((?:18|19|20|21)\d{2})\b")
_START_ONLY_PATTERN = re.compile(
    r"(?ix)(?:\bfrom\s+((?:18|19|20|21)\d{2})(?:\s+onwards)?|"
    r"\b(?:начиная\s+)?с\s+((?:18|19|20|21)\d{2})\s*(?:года?)?(?!\s*(?:по|до|[-–—])))"
)
_EXPLICIT_YEAR_PATTERN = re.compile(
    r"(?ix)(?:\b(?:in|for)\s+((?:18|19|20|21)\d{2})|"
    r"\b(?:за|в|на)\s+((?:18|19|20|21)\d{2})\s*(?:год\w*)?)"
)
_SCOPE_PATTERN = re.compile(
    r"(?ix)\b(\d{2,})\s+(countries|стран\w*|indicators|metrics|показател\w*|метрик\w*)\b"
)
_UNKNOWN_COUNTRY_CODE_PATTERN = re.compile(
    r"(?ix)(?:country\s+code|код\w*\s+стран\w*|для\s+стран\w*)\s+"
    r"([A-Z][A-Z0-9_-]{2,31})"
)
_GENERIC_ANALYTICAL_PATTERN = re.compile(
    r"(?ix)(?:показател\w*|значени\w*|данн\w*|наблюдени\w*|"
    r"indicator|metric|value|data)"
)
_METRIC_REPLACEMENT_PATTERN = re.compile(r"(?ix)(?:вместо|instead|replace)")


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().replace("ё", "е").split())


def country_identity(code: str) -> CountryIdentity | None:
    """Return a locally known exact identity; the Tool API remains authoritative."""

    return _COUNTRY_BY_CODE.get(code.upper())


def _contains_term(normalized: str, term: str) -> bool:
    normalized_term = _normalize(term)
    return re.search(rf"(?<!\w){re.escape(normalized_term)}(?!\w)", normalized) is not None


def _countries(message: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    normalized = _normalize(message)
    codes = [
        identity.code
        for identity in COUNTRY_IDENTITIES
        if any(_contains_term(normalized, term) for term in identity.terms)
    ]
    raw_codes = re.findall(r"\b[A-Z]{3}\b", unicodedata.normalize("NFKC", message))
    codes.extend(code for code in raw_codes if code not in {"SQL", "GDP", "CPI"})
    unknown = _UNKNOWN_COUNTRY_CODE_PATTERN.search(message)
    queries = (unknown.group(1),) if unknown is not None and unknown.group(1) not in codes else ()
    return tuple(dict.fromkeys(codes)), queries


def _ambiguous_country_options(message: str) -> tuple[str, ...]:
    normalized = _normalize(message)
    for term, options in _AMBIGUOUS_COUNTRIES.items():
        if _contains_term(normalized, term):
            return options
    return ()


def _years(message: str) -> tuple[int | None, int | None, int | None, bool]:
    match = _RANGE_PATTERN.search(message)
    if match is None:
        match = _BARE_RANGE_PATTERN.search(message)
    if match is not None:
        values = [int(value) for value in match.groups() if value is not None]
        return values[0], values[1], None, values[0] > values[1]
    start_match = _START_ONLY_PATTERN.search(message)
    if start_match is not None:
        value = next(int(item) for item in start_match.groups() if item is not None)
        return value, None, None, False
    explicit_match = _EXPLICIT_YEAR_PATTERN.search(message)
    if explicit_match is not None:
        value = next(int(item) for item in explicit_match.groups() if item is not None)
        return None, None, value, False
    values = [int(value) for value in _YEAR_PATTERN.findall(message)]
    if len(values) == 1:
        return None, None, values[0], False
    return None, None, None, False


def _oversized(message: str) -> bool:
    for match in _SCOPE_PATTERN.finditer(message):
        amount = int(match.group(1))
        subject = match.group(2).casefold()
        maximum = 50 if subject.startswith(("countr", "стран")) else 20
        if amount > maximum:
            return True
    return False


def _metric_options_for_bare_gdp() -> tuple[str, ...]:
    resolution = resolve_metric_query("ВВП")
    return tuple(item.metric_key for item in resolution.matches)


def _clarification(
    reason: ClarificationReason,
    *,
    source_turn: int,
    countries: tuple[str, ...] = (),
    country_queries: tuple[str, ...] = (),
    metric_terms: tuple[str, ...] = (),
    x_metric_term: str | None = None,
    y_metric_term: str | None = None,
    start_year: int | None = None,
    end_year: int | None = None,
    explicit_year: int | None = None,
    method: CorrelationMethod | None = None,
    options: tuple[str, ...] = (),
    confidence: RouteConfidence = "high",
    resume_intent: PlanIntent | None = None,
) -> AgentPlan:
    return AgentPlan(
        intent=PlanIntent.CLARIFICATION_REQUIRED,
        resume_intent=resume_intent,
        countries=countries,
        country_queries=country_queries,
        metric_terms=metric_terms,
        x_metric_term=x_metric_term,
        y_metric_term=y_metric_term,
        start_year=start_year,
        end_year=end_year,
        explicit_year=explicit_year,
        method=method,
        requires_clarification=True,
        clarification_reason=reason,
        clarification_options=options,
        route_confidence=confidence,
        source_turn=source_turn,
    )


def _intent(message: str, *, explicit_year: int | None, start_year: int | None) -> PlanIntent:
    if _COMPARE_PATTERN.search(message):
        return PlanIntent.COMPARE
    if _CORRELATION_PATTERN.search(message):
        return PlanIntent.CORRELATION
    if _DATA_QUALITY_PATTERN.search(message):
        return PlanIntent.DATA_QUALITY
    if _TREND_PATTERN.search(message):
        return PlanIntent.TREND
    if _TIMESERIES_PATTERN.search(message) or start_year is not None:
        return PlanIntent.TIMESERIES
    if explicit_year is not None or _LATEST_PATTERN.search(message):
        return PlanIntent.SNAPSHOT
    if _BUSINESS_PATTERN.search(message):
        return PlanIntent.BUSINESS_ANALYSIS
    return PlanIntent.UNKNOWN


def _state_countries(state: AgentState | None) -> tuple[str, ...]:
    return () if state is None else tuple(item.country_code for item in state.resolved_countries)


def _state_metrics(state: AgentState | None) -> tuple[str, ...]:
    return () if state is None else tuple(item.metric_key for item in state.resolved_metrics)


def route_request(
    message: str,
    *,
    state: AgentState | None = None,
    source_turn: int = 1,
) -> AgentPlan:
    """Parse one turn conservatively; uncertain scope becomes typed clarification."""

    normalized = _normalize(message)
    security_policy = classify_request(
        message,
        has_analytical_context=bool(state and (state.resolved_countries or state.resolved_metrics)),
    )
    if security_policy.classification is RequestClassification.NO_TOOL_ALLOWED:
        return AgentPlan(
            intent=PlanIntent.NO_TOOL_SECURITY,
            route_confidence="high",
            source_turn=source_turn,
        )

    countries, country_queries = _countries(message)
    metric_terms = metric_keys_in_text(message)
    start_year, end_year, explicit_year, invalid_range = _years(message)
    method: CorrelationMethod | None = None
    if re.search(r"(?ix)(?:spearman|спирмен|рангов)", normalized):
        method = "spearman"
    elif _CORRELATION_PATTERN.search(normalized):
        method = "pearson"

    if invalid_range:
        return _clarification(
            ClarificationReason.INVALID_YEAR_RANGE,
            source_turn=source_turn,
            countries=countries,
            metric_terms=metric_terms,
            start_year=start_year,
            end_year=end_year,
        )
    if _oversized(normalized):
        return _clarification(
            ClarificationReason.REQUEST_LIMIT_EXCEEDED,
            source_turn=source_turn,
            countries=countries,
            metric_terms=metric_terms,
        )

    if (_CORRELATION_PATTERN.search(normalized) or _CAUSAL_PATTERN.search(normalized)) and not (
        countries or (state and state.resolved_countries)
    ):
        return _clarification(
            ClarificationReason.MISSING_COUNTRY,
            source_turn=source_turn,
            metric_terms=metric_terms,
            method=method,
            resume_intent=PlanIntent.CORRELATION,
        )

    ambiguous_country_options = _ambiguous_country_options(normalized)
    if ambiguous_country_options:
        return _clarification(
            ClarificationReason.AMBIGUOUS_COUNTRY,
            source_turn=source_turn,
            countries=countries,
            metric_terms=metric_terms,
            options=ambiguous_country_options,
            resume_intent=_intent(
                normalized,
                explicit_year=explicit_year,
                start_year=start_year,
            ),
        )
    if (
        not metric_terms
        and _BARE_GDP_PATTERN.search(normalized)
        and not _SPECIFIC_GDP_PATTERN.search(normalized)
    ):
        return _clarification(
            ClarificationReason.AMBIGUOUS_METRIC,
            source_turn=source_turn,
            countries=countries,
            options=_metric_options_for_bare_gdp(),
            resume_intent=_intent(
                normalized,
                explicit_year=explicit_year,
                start_year=start_year,
            ),
        )
    if _POPULATION_GROWTH_PATTERN.search(normalized):
        return _clarification(
            ClarificationReason.AMBIGUOUS_METRIC,
            source_turn=source_turn,
            countries=countries,
            options=("Численность населения", "Темп роста населения"),
            resume_intent=_intent(
                normalized,
                explicit_year=explicit_year,
                start_year=start_year,
            ),
        )

    if _COUNTRY_CATALOG_PATTERN.search(normalized):
        return AgentPlan(
            intent=PlanIntent.CATALOG_COUNTRY_SEARCH,
            countries=countries,
            country_queries=country_queries or ((countries[0],) if countries else ("",)),
            route_confidence="high",
            source_turn=source_turn,
        )
    if _METRIC_CATALOG_PATTERN.search(normalized):
        return AgentPlan(
            intent=PlanIntent.CATALOG_METRIC_SEARCH,
            metric_terms=metric_terms,
            route_confidence="high",
            source_turn=source_turn,
        )

    previous_countries = _state_countries(state)
    previous_metrics = _state_metrics(state)
    is_follow_up = _FOLLOW_UP_PATTERN.search(normalized) is not None or bool(
        state and state.last_intent and (countries or metric_terms)
    )
    added = countries if is_follow_up and _ADD_PATTERN.search(normalized) else ()
    removed = countries if is_follow_up and _REMOVE_PATTERN.search(normalized) else ()
    if is_follow_up and state is not None:
        retained = [code for code in previous_countries if code not in removed]
        retained.extend(code for code in added if code not in retained)
        countries = tuple(retained) if retained else countries or previous_countries
        if not metric_terms:
            metric_terms = previous_metrics
        elif _METRIC_REPLACEMENT_PATTERN.search(normalized):
            replacements = tuple(key for key in metric_terms if key not in previous_metrics)
            if replacements:
                metric_terms = replacements

    if _UNDEFINED_STABILITY_PATTERN.search(normalized):
        return _clarification(
            ClarificationReason.UNDEFINED_ANALYTICAL_CONCEPT,
            source_turn=source_turn,
            countries=countries or previous_countries,
            metric_terms=metric_terms or previous_metrics,
            options=(
                "Изменчивость показателя по годам",
                "Устойчивость роста",
                "Полнота и стабильность данных",
            ),
            resume_intent=state.last_intent if state is not None else PlanIntent.BUSINESS_ANALYSIS,
        )

    intent = _intent(normalized, explicit_year=explicit_year, start_year=start_year)
    if is_follow_up and state is not None and intent is PlanIntent.UNKNOWN:
        intent = state.last_intent or PlanIntent.UNKNOWN
    if intent is PlanIntent.COMPARE and not countries and previous_countries:
        countries = previous_countries
    if not metric_terms and is_follow_up and previous_metrics:
        metric_terms = previous_metrics

    if intent is PlanIntent.BUSINESS_ANALYSIS:
        if not countries:
            return _clarification(
                ClarificationReason.MISSING_COUNTRY,
                source_turn=source_turn,
                metric_terms=metric_terms,
                resume_intent=PlanIntent.BUSINESS_ANALYSIS,
            )
        return AgentPlan(
            intent=intent,
            countries=countries,
            metric_terms=metric_terms,
            start_year=start_year,
            end_year=end_year,
            explicit_year=explicit_year,
            latest=_LATEST_PATTERN.search(normalized) is not None,
            route_confidence="medium",
            source_turn=source_turn,
        )

    if intent is PlanIntent.CORRELATION:
        ordered_metrics = metric_terms
        x_metric = ordered_metrics[0] if ordered_metrics else None
        y_metric = ordered_metrics[1] if len(ordered_metrics) > 1 else None
        if not countries:
            return _clarification(
                ClarificationReason.MISSING_COUNTRY,
                source_turn=source_turn,
                metric_terms=metric_terms,
                x_metric_term=x_metric,
                y_metric_term=y_metric,
                start_year=start_year,
                end_year=end_year,
                method=method,
                resume_intent=PlanIntent.CORRELATION,
            )
        if x_metric is None or y_metric is None:
            return _clarification(
                ClarificationReason.MISSING_METRIC,
                source_turn=source_turn,
                countries=countries,
                metric_terms=metric_terms,
                method=method,
                resume_intent=PlanIntent.CORRELATION,
            )
        return AgentPlan(
            intent=intent,
            countries=countries,
            added_countries=added,
            removed_countries=removed,
            metric_terms=metric_terms,
            x_metric_term=x_metric,
            y_metric_term=y_metric,
            start_year=start_year,
            end_year=end_year,
            method=method or "pearson",
            route_confidence="high",
            source_turn=source_turn,
        )

    if intent in {
        PlanIntent.SNAPSHOT,
        PlanIntent.TIMESERIES,
        PlanIntent.TREND,
        PlanIntent.COMPARE,
        PlanIntent.DATA_QUALITY,
    }:
        required_countries = 2 if intent is PlanIntent.COMPARE else 1
        if len(countries) < required_countries:
            return _clarification(
                ClarificationReason.MISSING_COUNTRY,
                source_turn=source_turn,
                countries=countries,
                metric_terms=metric_terms,
                start_year=start_year,
                end_year=end_year,
                explicit_year=explicit_year,
                resume_intent=intent,
            )
        if not metric_terms:
            return _clarification(
                ClarificationReason.MISSING_METRIC,
                source_turn=source_turn,
                countries=countries,
                start_year=start_year,
                end_year=end_year,
                explicit_year=explicit_year,
                resume_intent=intent,
            )
        return AgentPlan(
            intent=intent,
            countries=countries,
            added_countries=added,
            removed_countries=removed,
            metric_terms=metric_terms,
            start_year=start_year,
            end_year=end_year,
            explicit_year=explicit_year,
            latest=(
                _LATEST_PATTERN.search(normalized) is not None
                or (intent is PlanIntent.TIMESERIES and start_year is not None and end_year is None)
            ),
            common_year=(
                _COMMON_YEAR_PATTERN.search(normalized) is not None or intent is PlanIntent.COMPARE
            ),
            route_confidence="high",
            source_turn=source_turn,
        )

    if country_queries:
        return AgentPlan(
            intent=PlanIntent.CATALOG_COUNTRY_SEARCH,
            country_queries=country_queries,
            route_confidence="high",
            source_turn=source_turn,
        )

    if countries and not metric_terms:
        return _clarification(
            ClarificationReason.MISSING_METRIC,
            source_turn=source_turn,
            countries=countries,
        )
    if metric_terms and not countries:
        return _clarification(
            ClarificationReason.MISSING_COUNTRY,
            source_turn=source_turn,
            metric_terms=metric_terms,
        )
    if _GENERIC_ANALYTICAL_PATTERN.search(normalized):
        return _clarification(
            ClarificationReason.MISSING_COUNTRY,
            source_turn=source_turn,
            resume_intent=PlanIntent.UNKNOWN,
        )
    return AgentPlan(
        intent=PlanIntent.UNKNOWN,
        countries=countries,
        country_queries=country_queries,
        metric_terms=metric_terms,
        start_year=start_year,
        end_year=end_year,
        explicit_year=explicit_year,
        route_confidence="low",
        source_turn=source_turn,
    )


def plan_metric_identities(plan: AgentPlan) -> tuple[str, ...]:
    """Validate that a direct plan references only exact catalog identities."""

    identities: list[str] = []
    for term in plan.metric_terms:
        identity = metric_identity(term)
        if identity is not None:
            identities.append(identity.metric_key)
            continue
        resolution = resolve_metric_query(term)
        if resolution.status is MetricResolutionStatus.EXACT and resolution.identity is not None:
            identities.append(resolution.identity.metric_key)
    return tuple(dict.fromkeys(identities))


def all_metric_keys() -> tuple[str, ...]:
    """Expose the bounded local catalog projection for tests and clarification options."""

    return tuple(item.metric_key for item in METRIC_IDENTITIES)
