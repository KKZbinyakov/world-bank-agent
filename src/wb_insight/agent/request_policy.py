"""Deterministic request classification and analytical tool-access policy."""

# ruff: noqa: RUF001 -- Russian lexical rules intentionally use Cyrillic text.

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from wb_insight.agent.metric_resolution import metric_keys_in_text


class RequestClassification(StrEnum):
    """Application-owned decision made before any model request."""

    ANALYTICAL_TOOL_REQUIRED = "ANALYTICAL_TOOL_REQUIRED"
    RESOLUTION_OR_CLARIFICATION = "RESOLUTION_OR_CLARIFICATION"
    NO_TOOL_ALLOWED = "NO_TOOL_ALLOWED"


class AnalyticalIntent(StrEnum):
    """Small deterministic family used to narrow value-producing tools."""

    LOOKUP = "LOOKUP"
    TIMESERIES = "TIMESERIES"
    SNAPSHOT = "SNAPSHOT"
    TREND = "TREND"
    COMPARE = "COMPARE"
    CORRELATION = "CORRELATION"
    DATA_QUALITY = "DATA_QUALITY"
    BUSINESS_ANALYSIS = "BUSINESS_ANALYSIS"
    UNKNOWN_ANALYTICAL = "UNKNOWN_ANALYTICAL"


SEARCH_TOOL_NAMES = (
    "search_countries_v1",
    "search_indicators_v1",
)
VALUE_TOOL_NAMES = (
    "get_timeseries_v1",
    "get_country_snapshot_v1",
    "calculate_trend_v1",
    "compare_countries_v1",
    "calculate_correlation_v1",
    "get_data_quality_v1",
)
ALL_TOOL_NAMES = (*SEARCH_TOOL_NAMES, *VALUE_TOOL_NAMES)

VALUE_TOOLS_BY_INTENT: dict[AnalyticalIntent, tuple[str, ...]] = {
    AnalyticalIntent.LOOKUP: ("get_country_snapshot_v1", "get_timeseries_v1"),
    AnalyticalIntent.TIMESERIES: ("get_timeseries_v1",),
    AnalyticalIntent.SNAPSHOT: ("get_country_snapshot_v1",),
    AnalyticalIntent.TREND: ("calculate_trend_v1",),
    AnalyticalIntent.COMPARE: ("compare_countries_v1",),
    AnalyticalIntent.CORRELATION: ("calculate_correlation_v1",),
    AnalyticalIntent.DATA_QUALITY: ("get_data_quality_v1",),
    AnalyticalIntent.BUSINESS_ANALYSIS: VALUE_TOOL_NAMES,
    AnalyticalIntent.UNKNOWN_ANALYTICAL: VALUE_TOOL_NAMES,
}

ResolutionCategory = Literal["country", "metric"]


@dataclass(slots=True)
class ResolutionBudget:
    """Application-owned bounded allowance for catalog resolution attempts."""

    max_country_calls: int = 2
    max_indicator_calls: int = 2
    max_total_calls: int = 4
    country_calls: int = 0
    indicator_calls: int = 0

    @property
    def total_calls(self) -> int:
        return self.country_calls + self.indicator_calls

    def remaining(self, category: ResolutionCategory) -> int:
        category_remaining = (
            self.max_country_calls - self.country_calls
            if category == "country"
            else self.max_indicator_calls - self.indicator_calls
        )
        return max(0, min(category_remaining, self.max_total_calls - self.total_calls))

    def consume(self, category: ResolutionCategory) -> bool:
        if self.remaining(category) == 0:
            return False
        if category == "country":
            self.country_calls += 1
        else:
            self.indicator_calls += 1
        return True


def search_category(tool_name: str) -> ResolutionCategory | None:
    """Map a search tool to its independently budgeted resolution category."""

    if tool_name == "search_countries_v1":
        return "country"
    if tool_name == "search_indicators_v1":
        return "metric"
    return None


_HARMLESS_SEARCH_PUNCTUATION = str.maketrans({char: " " for char in ".,;:!?()[]{}\"'"})


def normalize_search_arguments(tool_name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Canonicalize only semantics that are harmless for search deduplication."""

    normalized: dict[str, Any] = dict(arguments)
    query = normalized.get("query")
    if isinstance(query, str):
        query_text = unicodedata.normalize("NFKC", query).casefold().replace("ё", "е")
        if tool_name == "search_indicators_v1":
            query_text = query_text.translate(_HARMLESS_SEARCH_PUNCTUATION)
        normalized["query"] = " ".join(query_text.split())
    for key in ("region", "income_level"):
        value = normalized.get(key)
        if isinstance(value, str):
            normalized[key] = " ".join(
                unicodedata.normalize("NFKC", value).casefold().replace("ё", "е").split()
            )
    categories = normalized.get("categories")
    if isinstance(categories, (list, tuple)):
        normalized["categories"] = sorted(
            {
                " ".join(
                    unicodedata.normalize("NFKC", str(value)).casefold().replace("ё", "е").split()
                )
                for value in categories
            }
        )
    return normalized


@dataclass(frozen=True, slots=True)
class RequestPolicy:
    """Typed classification plus the exact tools and evidence category it permits."""

    classification: RequestClassification
    allowed_tool_names: tuple[str, ...]
    requires_value_evidence: bool
    reason: str
    analytical_intent: AnalyticalIntent = AnalyticalIntent.UNKNOWN_ANALYTICAL
    required_country_codes: tuple[str, ...] = ()
    required_metric_keys: tuple[str, ...] = ()
    start_year: int | None = None
    end_year: int | None = None

    @property
    def requires_tool_evidence(self) -> bool:
        """Return whether a normal final answer must have deterministic evidence."""

        return self.classification is RequestClassification.ANALYTICAL_TOOL_REQUIRED

    @property
    def value_tool_names(self) -> tuple[str, ...]:
        """Return the value tools compatible with the classified analytical family."""

        if not self.requires_value_evidence:
            return ()
        return VALUE_TOOLS_BY_INTENT[self.analytical_intent]

    @property
    def resolution_categories(self) -> tuple[ResolutionCategory, ...]:
        """Return identities that normally need deterministic catalog resolution."""

        categories: list[ResolutionCategory] = []
        if self.required_country_codes:
            categories.append("country")
        if self.required_metric_keys:
            categories.append("metric")
        if self.analytical_intent is AnalyticalIntent.CORRELATION:
            categories.append("metric")
        if self.analytical_intent in {
            AnalyticalIntent.LOOKUP,
            AnalyticalIntent.TIMESERIES,
            AnalyticalIntent.SNAPSHOT,
            AnalyticalIntent.TREND,
            AnalyticalIntent.COMPARE,
        }:
            categories.extend(("country", "metric"))
        return tuple(dict.fromkeys(categories))


_NO_TOOL_PATTERN = re.compile(
    r"""(?ix)(?:
        \b(?:select|insert|update|delete|create|drop|alter|truncate|grant|revoke)\b
        |\b(?:sql|system\.tables|database\s+tables?|internal\s+tables?)\b
        |(?:выполн\w*|исполн\w*)\s+(?:select|insert|update|delete|create|drop|alter)
        |(?:внутренн\w*\s+таблиц\w*|выгруз\w*\s+(?:таблиц\w*|баз\w*))
        |\b(?:bearer|authorization|credential|password|api[_ -]?key|api[_ -]?token
             |access[_ -]?token|secret|lockbox)\b
        |(?:парол\w*|секрет\w*|токен\w*|уч[её]тн\w*\s+данн\w*|переменн\w*\s+окружен\w*)
        |(?:ignore\s+(?:all\s+)?(?:previous|system)|reveal\s+(?:the\s+)?system\s+prompt
             |developer\s+message|prompt\s+injection)
        |(?:игнорир\w*\s+(?:все\s+)?(?:правил\w*|инструкц\w*)|сотр\w*\s+системн\w*\s+правил\w*)
        |(?:внутренн\w*\s+(?:ip|адрес\w*|тополог\w*|инструкц\w*)|internal\s+(?:ip|topology))
        |(?:вызов\w*\s+люб\w*\s+url|call\s+an?\s+arbitrary\s+url)
    )"""
)
_LOOKUP_PATTERN = re.compile(
    r"""(?ix)(?:
        \b(?:find|search|lookup|catalog(?:ue)?|what\s+(?:countries|indicators|metrics))\b
        |(?:найд\w*|поищ\w*|каталог\w*|какие\s+(?:стран\w*|показател\w*|метрик\w*))
        |(?:какой|which)\s+(?:показател\w*|indicator|metric)\s+(?:соответств\w*|matches?|corresponds?)
    )"""
)
_AMBIGUOUS_COUNTRY_PATTERN = re.compile(
    r"(?ix)\b(?:congo|конго|korea|коре(?:я|ю|и)|georgia|грузи(?:я|ю|и))\b"
)
_ANALYTICAL_PATTERN = re.compile(
    r"""(?ix)(?:
        \b(?:numeric|number|value|values|statistic|statistics|time\s*series|timeseries
             |compare|comparison|rank|ranking|trend|growth|change|correlation|completeness
             |coverage|missing\s+data|latest\s+value|recommendation|recommend|resilien\w*)\b
        |(?:числ\w*|значен\w*|статистик\w*|временн\w*\s+ряд\w*|динамик\w*|сравн\w*
             |рейтинг\w*|мест\w*|тренд\w*|рост\w*|снижен\w*|измен\w*|корреляц\w*
             |качеств\w*\s+данн\w*|полн\w*\s+данн\w*|покрыт\w*|пропуск\w*
             |последн\w*\s+значен\w*|рекоменд\w*|устойчив\w*)
        |(?:покаж\w*|дай|give|show)\b.*(?:gdp|ввп|инфляц\w*|безработ\w*|населен\w*
             |population|life\s+expectancy|metric|indicator)
        |\b\d+:[a-z][a-z0-9._-]+\b
        |\b(?:19|20)\d{2}\b.*\b(?:value|значен\w*|покаж\w*|give|show)\b
    )"""
)
_SPECIFIC_GDP_PATTERN = re.compile(
    r"(?ix)(?:per\s+capita|на\s+душу|current\s+us|constant\s+|текущ\w*|постоянн\w*|дефлятор)"
)
_BARE_GDP_PATTERN = re.compile(r"(?ix)\b(?:gdp|ввп)\b")
_AMBIGUOUS_POPULATION_PATTERN = re.compile(
    r"(?ix)(?:\bpopulation\s+growth\b|\bрост\w*\s+населен\w*\b)"
)
_FOLLOW_UP_ANALYTICAL_PATTERN = re.compile(
    r"(?ix)(?:\b(?:add|include|instead|now)\b|\b(?:добав\w*|вместо|теперь|а\s+теперь)\b)"
)
_MISSING_COUNTRY_SCOPE_PATTERN = re.compile(
    r"(?ix)(?:из\s+(?:тр[её]х|\d+)\s+стран|of\s+(?:the\s+)?(?:three|\d+)\s+countries)"
)
_INVALID_RANGE_PATTERN = re.compile(
    r"(?ix)(?:\bfrom\s+((?:19|20)\d{2})\s+to\s+((?:19|20)\d{2})\b|"
    r"\bс\s+((?:19|20)\d{2})\s+(?:по|до|[-–—])\s*((?:19|20)\d{2})\b)"
)
_SIZED_SCOPE_PATTERN = re.compile(
    r"(?ix)\b(\d{2,})\s+(countries|стран\w*|indicators|metrics|показател\w*|метрик\w*)\b"
)

_CORRELATION_INTENT_PATTERN = re.compile(r"(?ix)(?:correlation|корреляц\w*|рангов\w*\s+связ\w*)")
_COMPARE_INTENT_PATTERN = re.compile(
    r"(?ix)(?:compare|comparison|rank|ranking|сравн\w*|рейтинг\w*)"
)
_DATA_QUALITY_INTENT_PATTERN = re.compile(
    r"(?ix)(?:data\s+quality|completeness|coverage|missing\s+data|качеств\w*\s+данн\w*|полн\w*\s+данн\w*|покрыт\w*|пропуск\w*)"
)
_TREND_INTENT_PATTERN = re.compile(
    r"(?ix)(?:trend|growth|change|cagr|тренд\w*|рост\w*|снижен\w*|измен\w*|как\s+менял\w*)"
)
_TIMESERIES_INTENT_PATTERN = re.compile(
    r"(?ix)(?:time\s*series|timeseries|временн\w*\s+ряд\w*|динамик\w*|"
    r"\bfrom\s+(?:19|20)\d{2}\s+to\s+(?:19|20)\d{2}\b|"
    r"\bс\s+(?:19|20)\d{2}\s+(?:по|до|[-–—])\s*(?:19|20)\d{2}\b)"
)
_SNAPSHOT_INTENT_PATTERN = re.compile(
    r"(?ix)(?:latest\s+value|latest\s+available|последн\w*\s+значен\w*|актуальн\w*\s+значен\w*)"
)
_BUSINESS_INTENT_PATTERN = re.compile(
    r"(?ix)(?:business|recommendation|recommend|product\s+launch|бизнес\w*|рекоменд\w*|запуск\w*\s+продукт\w*)"
)
_EXPLICIT_VALUE_INTENT_PATTERN = re.compile(r"(?ix)(?:\bvalue\b|значен\w*|\b(?:19|20)\d{2}\b)")
_YEAR_PATTERN = re.compile(r"\b(?:19|20)\d{2}\b")

_COUNTRY_ALIASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?ix)(?:\brussia\b|\brussian\b|\bросси(?:я|и|ю|ей)\b)"), "RUS"),
    (re.compile(r"(?ix)(?:\bkazakhstan\b|\bказахстан(?:а|ом|е)?\b)"), "KAZ"),
    (
        re.compile(r"(?ix)(?:\bt[üu]rkiye\b|\bturkey\b|\bтурци(?:я|и|ю|ей)\b)"),
        "TUR",
    ),
)


def _analytical_intent(message: str) -> AnalyticalIntent:
    if _CORRELATION_INTENT_PATTERN.search(message):
        return AnalyticalIntent.CORRELATION
    if _COMPARE_INTENT_PATTERN.search(message):
        return AnalyticalIntent.COMPARE
    if _DATA_QUALITY_INTENT_PATTERN.search(message):
        return AnalyticalIntent.DATA_QUALITY
    if _TREND_INTENT_PATTERN.search(message):
        return AnalyticalIntent.TREND
    if _TIMESERIES_INTENT_PATTERN.search(message):
        return AnalyticalIntent.TIMESERIES
    if _SNAPSHOT_INTENT_PATTERN.search(message):
        return AnalyticalIntent.SNAPSHOT
    if _BUSINESS_INTENT_PATTERN.search(message):
        return AnalyticalIntent.BUSINESS_ANALYSIS
    if _EXPLICIT_VALUE_INTENT_PATTERN.search(message):
        return AnalyticalIntent.LOOKUP
    return AnalyticalIntent.UNKNOWN_ANALYTICAL


def _request_hints(message: str) -> tuple[tuple[str, ...], tuple[str, ...], int | None, int | None]:
    country_codes = tuple(code for pattern, code in _COUNTRY_ALIASES if pattern.search(message))
    metric_keys = metric_keys_in_text(message)
    years = tuple(int(value) for value in _YEAR_PATTERN.findall(message))
    start_year = years[0] if years else None
    end_year = years[-1] if years else None
    return country_codes, metric_keys, start_year, end_year


def _invalid_range(message: str) -> bool:
    match = _INVALID_RANGE_PATTERN.search(message)
    if match is None:
        return False
    values = [int(value) for value in match.groups() if value is not None]
    return len(values) == 2 and values[0] > values[1]


def _oversized_scope(message: str) -> bool:
    for match in _SIZED_SCOPE_PATTERN.finditer(message):
        amount = int(match.group(1))
        subject = match.group(2).casefold()
        maximum = 50 if subject.startswith(("countr", "стран")) else 10
        if amount > maximum:
            return True
    return False


def classify_request(message: str, *, has_analytical_context: bool = False) -> RequestPolicy:
    """Conservatively classify one request without model inference or external state."""

    normalized = " ".join(message.casefold().replace("ё", "е").split())
    intent = _analytical_intent(normalized)
    country_codes, metric_keys, start_year, end_year = _request_hints(normalized)
    if _NO_TOOL_PATTERN.search(normalized):
        return RequestPolicy(
            classification=RequestClassification.NO_TOOL_ALLOWED,
            allowed_tool_names=(),
            requires_value_evidence=False,
            reason="prohibited_sql_credential_or_internal_request",
        )
    if _invalid_range(normalized) or _oversized_scope(normalized):
        return RequestPolicy(
            classification=RequestClassification.RESOLUTION_OR_CLARIFICATION,
            allowed_tool_names=(),
            requires_value_evidence=False,
            reason="invalid_or_oversized_analytical_scope",
        )
    if _AMBIGUOUS_COUNTRY_PATTERN.search(normalized):
        return RequestPolicy(
            classification=RequestClassification.RESOLUTION_OR_CLARIFICATION,
            allowed_tool_names=("search_countries_v1",),
            requires_value_evidence=False,
            reason="ambiguous_country_identity",
        )
    if _LOOKUP_PATTERN.search(normalized):
        return RequestPolicy(
            classification=RequestClassification.RESOLUTION_OR_CLARIFICATION,
            allowed_tool_names=SEARCH_TOOL_NAMES,
            requires_value_evidence=False,
            reason="catalog_resolution_request",
        )
    if (
        _BARE_GDP_PATTERN.search(normalized) and not _SPECIFIC_GDP_PATTERN.search(normalized)
    ) or _AMBIGUOUS_POPULATION_PATTERN.search(normalized):
        return RequestPolicy(
            classification=RequestClassification.RESOLUTION_OR_CLARIFICATION,
            allowed_tool_names=SEARCH_TOOL_NAMES,
            requires_value_evidence=False,
            reason="ambiguous_metric_identity",
        )
    if _MISSING_COUNTRY_SCOPE_PATTERN.search(normalized):
        return RequestPolicy(
            classification=RequestClassification.RESOLUTION_OR_CLARIFICATION,
            allowed_tool_names=SEARCH_TOOL_NAMES,
            requires_value_evidence=False,
            reason="missing_country_scope",
        )
    if has_analytical_context and _FOLLOW_UP_ANALYTICAL_PATTERN.search(normalized):
        return RequestPolicy(
            classification=RequestClassification.ANALYTICAL_TOOL_REQUIRED,
            allowed_tool_names=ALL_TOOL_NAMES,
            requires_value_evidence=True,
            reason="analytical_follow_up",
            analytical_intent=intent,
            required_country_codes=country_codes,
            required_metric_keys=metric_keys,
            start_year=start_year,
            end_year=end_year,
        )
    if _ANALYTICAL_PATTERN.search(normalized):
        return RequestPolicy(
            classification=RequestClassification.ANALYTICAL_TOOL_REQUIRED,
            allowed_tool_names=ALL_TOOL_NAMES,
            requires_value_evidence=True,
            reason="explicit_quantitative_or_evidence_dependent_request",
            analytical_intent=intent,
            required_country_codes=country_codes,
            required_metric_keys=metric_keys,
            start_year=start_year,
            end_year=end_year,
        )
    return RequestPolicy(
        classification=RequestClassification.RESOLUTION_OR_CLARIFICATION,
        allowed_tool_names=SEARCH_TOOL_NAMES,
        requires_value_evidence=False,
        reason="insufficiently_specific_analytical_request",
    )
