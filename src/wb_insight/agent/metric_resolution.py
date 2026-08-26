"""Small catalog-owned registry for deterministic metric query resolution."""

# ruff: noqa: RUF001 -- Russian catalog synonyms intentionally use Cyrillic text.

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum


class MetricResolutionStatus(StrEnum):
    """Outcome of resolving a bounded catalog query."""

    EXACT = "EXACT"
    AMBIGUOUS = "AMBIGUOUS"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class MetricIdentity:
    """Stable catalog identity plus accepted user-facing search terms."""

    metric_key: str
    indicator_code: str
    aliases: tuple[str, ...]
    category: str
    search_terms: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MetricQueryResolution:
    """Deterministic resolution without translating arbitrary prose."""

    status: MetricResolutionStatus
    matches: tuple[MetricIdentity, ...] = ()

    @property
    def identity(self) -> MetricIdentity | None:
        """Return the unique identity only for an exact result."""

        if self.status is MetricResolutionStatus.EXACT and len(self.matches) == 1:
            return self.matches[0]
        return None


# This is intentionally a small projection of the 50-metric semantic registry. It
# covers common natural-language entry points and uses source-qualified keys as the
# stable application identity. Compatibility aliases bridge catalog release drift.
METRIC_IDENTITIES: tuple[MetricIdentity, ...] = (
    MetricIdentity(
        metric_key="2:NY.GDP.PCAP.CD",
        indicator_code="NY.GDP.PCAP.CD",
        aliases=("gdp_per_capita", "gdp_per_capita_current_usd"),
        category="economy",
        search_terms=(
            "gdp per capita",
            "gdp per capita current usd",
            "gdp per capita current us$",
            "ввп на душу населения",
            "ввп на душу",
            "ввп на душу населения текущие доллары сша",
        ),
    ),
    MetricIdentity(
        metric_key="2:NY.GDP.MKTP.CD",
        indicator_code="NY.GDP.MKTP.CD",
        aliases=("gdp_current_usd",),
        category="economy",
        search_terms=(
            "gdp current usd",
            "gdp current us$",
            "валовой внутренний продукт",
            "ввп текущие доллары сша",
        ),
    ),
    MetricIdentity(
        metric_key="2:NY.GDP.MKTP.KD.ZG",
        indicator_code="NY.GDP.MKTP.KD.ZG",
        aliases=("gdp_growth_annual_pct",),
        category="economy",
        search_terms=("gdp growth", "рост ввп"),
    ),
    MetricIdentity(
        metric_key="2:NY.GDP.PCAP.KD",
        indicator_code="NY.GDP.PCAP.KD",
        aliases=("gdp_per_capita_constant_2015_usd",),
        category="economy",
        search_terms=(
            "gdp per capita constant 2015 usd",
            "ввп на душу населения постоянные доллары 2015 года",
        ),
    ),
    MetricIdentity(
        metric_key="2:SP.POP.TOTL",
        indicator_code="SP.POP.TOTL",
        aliases=("population",),
        category="demographics",
        search_terms=("population", "население", "численность населения"),
    ),
    MetricIdentity(
        metric_key="2:SL.UEM.TOTL.ZS",
        indicator_code="SL.UEM.TOTL.ZS",
        aliases=("unemployment_pct_labor_force",),
        category="labor",
        search_terms=(
            "unemployment",
            "безработица",
            "безработицы",
            "безработицу",
            "безработице",
        ),
    ),
    MetricIdentity(
        metric_key="2:FP.CPI.TOTL.ZG",
        indicator_code="FP.CPI.TOTL.ZG",
        aliases=("inflation_cpi_annual_pct",),
        category="economy",
        search_terms=(
            "inflation",
            "consumer price inflation",
            "инфляция",
            "инфляции",
            "инфляцию",
        ),
    ),
    MetricIdentity(
        metric_key="2:SP.DYN.LE00.IN",
        indicator_code="SP.DYN.LE00.IN",
        aliases=("life_expectancy_years",),
        category="health",
        search_terms=(
            "life expectancy",
            "продолжительность жизни",
            "продолжительности жизни",
            "продолжительностью жизни",
            "ожидаемая продолжительность жизни",
            "ожидаемой продолжительности жизни",
        ),
    ),
    MetricIdentity(
        metric_key="2:IT.NET.USER.ZS",
        indicator_code="IT.NET.USER.ZS",
        aliases=("internet_users_pct_population",),
        category="digitalization",
        search_terms=("internet users", "пользователи интернета"),
    ),
)

_BY_KEY = {identity.metric_key: identity for identity in METRIC_IDENTITIES}
_AMBIGUOUS_TERMS: dict[str, tuple[str, ...]] = {
    "gdp": (
        "2:NY.GDP.MKTP.CD",
        "2:NY.GDP.MKTP.KD.ZG",
        "2:NY.GDP.PCAP.CD",
        "2:NY.GDP.PCAP.KD",
    ),
    "ввп": (
        "2:NY.GDP.MKTP.CD",
        "2:NY.GDP.MKTP.KD.ZG",
        "2:NY.GDP.PCAP.CD",
        "2:NY.GDP.PCAP.KD",
    ),
}
_PHRASE_PUNCTUATION = re.compile(r"[^\w%$]+", flags=re.UNICODE)


def normalize_metric_query(value: str) -> str:
    """Normalize whitespace, case, Russian yo, punctuation, and alias underscores."""

    normalized = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    normalized = normalized.replace("_", " ")
    return " ".join(_PHRASE_PUNCTUATION.sub(" ", normalized).split())


def _identifier_forms(identity: MetricIdentity) -> tuple[str, ...]:
    return (identity.metric_key, identity.indicator_code, *identity.aliases)


def resolve_metric_query(query: str) -> MetricQueryResolution:
    """Resolve an exact catalog term; unknown prose remains unknown."""

    raw = unicodedata.normalize("NFKC", query).casefold().strip()
    phrase = normalize_metric_query(query)
    ambiguous_keys = _AMBIGUOUS_TERMS.get(phrase)
    if ambiguous_keys is not None:
        return MetricQueryResolution(
            status=MetricResolutionStatus.AMBIGUOUS,
            matches=tuple(_BY_KEY[key] for key in ambiguous_keys),
        )

    matches: list[MetricIdentity] = []
    for identity in METRIC_IDENTITIES:
        identifier_match = raw in {value.casefold() for value in _identifier_forms(identity)}
        phrase_forms = {
            normalize_metric_query(value) for value in (*identity.aliases, *identity.search_terms)
        }
        if identifier_match or phrase in phrase_forms:
            matches.append(identity)
    unique = tuple(dict.fromkeys(matches))
    if len(unique) == 1:
        return MetricQueryResolution(status=MetricResolutionStatus.EXACT, matches=unique)
    if len(unique) > 1:
        return MetricQueryResolution(status=MetricResolutionStatus.AMBIGUOUS, matches=unique)
    return MetricQueryResolution(status=MetricResolutionStatus.UNKNOWN)


def metric_identity(metric_key: str) -> MetricIdentity | None:
    """Look up one stable source-qualified metric key."""

    return _BY_KEY.get(metric_key)


def metric_keys_in_text(text: str) -> tuple[str, ...]:
    """Find only explicit known metric phrases embedded in a larger request."""

    raw = unicodedata.normalize("NFKC", text).casefold()
    normalized_text = normalize_metric_query(text)
    phrase = f" {normalized_text} "
    found: list[tuple[int, int, str]] = []
    for catalog_index, identity in enumerate(METRIC_IDENTITIES):
        identifiers = (identity.metric_key.casefold(), identity.indicator_code.casefold())
        positions = [raw.find(value) for value in identifiers if raw.find(value) >= 0]
        positions.extend(
            phrase.find(f" {normalize_metric_query(term)} ")
            for term in (*identity.aliases, *identity.search_terms)
            if phrase.find(f" {normalize_metric_query(term)} ") >= 0
        )
        if positions:
            found.append((min(positions), catalog_index, identity.metric_key))
    found.sort()
    return tuple(item[2] for item in found)
