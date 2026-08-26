"""Deterministic multilingual metric-resolution tests."""

# ruff: noqa: RUF001 -- Russian search examples intentionally use Cyrillic text.

from __future__ import annotations

import pytest

from wb_insight.agent.metric_resolution import (
    MetricResolutionStatus,
    metric_keys_in_text,
    normalize_metric_query,
    resolve_metric_query,
)


@pytest.mark.parametrize(
    "query",
    (
        "ВВП на душу населения",
        "  ввп   НА душу населения  ",
        "GDP per capita",
        "gdp_per_capita",
        "gdp_per_capita_current_usd",
        "2:NY.GDP.PCAP.CD",
        "NY.GDP.PCAP.CD",
    ),
)
def test_gdp_per_capita_terms_resolve_to_stable_metric_key(query: str) -> None:
    resolution = resolve_metric_query(query)

    assert resolution.status is MetricResolutionStatus.EXACT
    assert resolution.identity is not None
    assert resolution.identity.metric_key == "2:NY.GDP.PCAP.CD"
    assert resolution.identity.indicator_code == "NY.GDP.PCAP.CD"


def test_bare_gdp_remains_ambiguous_across_catalog_variants() -> None:
    resolution = resolve_metric_query("ВВП")

    assert resolution.status is MetricResolutionStatus.AMBIGUOUS
    assert tuple(item.metric_key for item in resolution.matches) == (
        "2:NY.GDP.MKTP.CD",
        "2:NY.GDP.MKTP.KD.ZG",
        "2:NY.GDP.PCAP.CD",
        "2:NY.GDP.PCAP.KD",
    )


@pytest.mark.parametrize(
    ("query", "metric_key"),
    (
        ("население", "2:SP.POP.TOTL"),
        ("population", "2:SP.POP.TOTL"),
        ("безработица", "2:SL.UEM.TOTL.ZS"),
        ("инфляция", "2:FP.CPI.TOTL.ZG"),
        ("продолжительность жизни", "2:SP.DYN.LE00.IN"),
        ("пользователи интернета", "2:IT.NET.USER.ZS"),
    ),
)
def test_common_catalog_terms_resolve_deterministically(query: str, metric_key: str) -> None:
    resolution = resolve_metric_query(query)

    assert resolution.status is MetricResolutionStatus.EXACT
    assert resolution.identity is not None
    assert resolution.identity.metric_key == metric_key


def test_unrelated_russian_text_does_not_guess_a_metric() -> None:
    resolution = resolve_metric_query("покажи что-нибудь интересное")

    assert resolution.status is MetricResolutionStatus.UNKNOWN
    assert resolution.matches == ()


def test_normalization_handles_yo_case_punctuation_and_alias_underscores() -> None:
    assert normalize_metric_query("  ЁЖИК, GDP_PER_CAPITA! ") == "ежик gdp per capita"


def test_embedded_request_hint_prefers_explicit_catalog_phrase_without_duplicates() -> None:
    keys = metric_keys_in_text(
        "Покажи ВВП на душу населения (gdp_per_capita) России с 2020 по 2024 год"
    )

    assert keys == ("2:NY.GDP.PCAP.CD",)


def test_bare_gdp_is_not_promoted_to_a_single_request_hint() -> None:
    assert metric_keys_in_text("Покажи ВВП России") == ()
