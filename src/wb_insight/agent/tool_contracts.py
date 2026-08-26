"""Strict Responses API function contracts generated from Tool API models."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from wb_insight.tools import (
    CompareCountriesToolRequest,
    CorrelationToolRequest,
    DataQualityToolRequest,
    SearchCountriesRequest,
    SearchIndicatorsRequest,
    SnapshotToolRequest,
    TimeseriesToolRequest,
    TrendToolRequest,
)
from wb_insight.tools.schemas import ToolModel


class ToolContractError(ValueError):
    """Raised when a model selects an unknown tool or invalid arguments."""


def strict_json_schema(
    schema: dict[str, Any],
    *,
    preserve_conditionals: bool = False,
) -> dict[str, Any]:
    """Return a strict schema with every object property explicitly required."""

    normalized = copy.deepcopy(schema)

    def normalize(node: object, *, parent_keyword: str | None = None) -> None:
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                node["required"] = list(properties)
                if not preserve_conditionals or parent_keyword not in {
                    "allOf",
                    "anyOf",
                    "else",
                    "if",
                    "not",
                    "oneOf",
                    "then",
                }:
                    node["additionalProperties"] = False
            for key, value in node.items():
                normalize(value, parent_keyword=str(key))
        elif isinstance(node, list):
            for value in node:
                normalize(value, parent_keyword=parent_keyword)

    normalize(normalized)
    return normalized


@dataclass(frozen=True, slots=True)
class ToolContract:
    """One stable AI function mapped to a bounded Tool API route."""

    name: str
    path: str
    request_model: type[ToolModel]
    description: str

    def responses_definition(self) -> dict[str, Any]:
        """Generate a strict Responses API tool definition from Pydantic."""

        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": strict_json_schema(self.request_model.model_json_schema()),
            "strict": True,
        }


TOOL_CONTRACTS: tuple[ToolContract, ...] = (
    ToolContract(
        name="search_countries_v1",
        path="/v1/tools/search-countries",
        request_model=SearchCountriesRequest,
        description=(
            "Resolve user country terms to supported country codes before analytics. "
            "Use filters only to narrow ambiguity; search results are catalog metadata and "
            "must not be used for quantitative conclusions."
        ),
    ),
    ToolContract(
        name="search_indicators_v1",
        path="/v1/tools/search-indicators",
        request_model=SearchIndicatorsRequest,
        description=(
            "Resolve user terminology to a semantic alias or canonical source-qualified metric "
            "key. Ask for clarification if several plausible metrics remain; search results "
            "contain no analytical observations."
        ),
    ),
    ToolContract(
        name="get_timeseries_v1",
        path="/v1/tools/timeseries",
        request_model=TimeseriesToolRequest,
        description=(
            "Return factual World Bank observations for 1-50 countries, 1-20 resolved metrics, "
            "and an optional bounded year range. Cite returned evidence; use calculate_trend_v1 "
            "instead of mentally calculating trends."
        ),
    ),
    ToolContract(
        name="get_country_snapshot_v1",
        path="/v1/tools/country-snapshot",
        request_model=SnapshotToolRequest,
        description=(
            "Return a latest-available, common-year, or explicit-year snapshot. Prefer "
            "common_year for comparisons and disclose unequal observation years when using "
            "latest_available."
        ),
    ),
    ToolContract(
        name="calculate_trend_v1",
        path="/v1/tools/trend",
        request_model=TrendToolRequest,
        description=(
            "Calculate deterministic change, percent change, CAGR, slope, and volatility for "
            "one country and one resolved metric. Use returned statistics without recalculating "
            "them in the model."
        ),
    ),
    ToolContract(
        name="compare_countries_v1",
        path="/v1/tools/compare-countries",
        request_model=CompareCountriesToolRequest,
        description=(
            "Compare 2-50 countries for exactly one resolved metric at an explicit year or the "
            "latest common non-missing year. Preserve year, ranking, units, missing countries, "
            "and warnings."
        ),
    ),
    ToolContract(
        name="calculate_correlation_v1",
        path="/v1/tools/correlation",
        request_model=CorrelationToolRequest,
        description=(
            "Calculate Pearson or Spearman association over matched observations. Preserve the "
            "coefficient, sample size, countries, years, and warnings; never imply causation."
        ),
    ),
    ToolContract(
        name="get_data_quality_v1",
        path="/v1/tools/data-quality",
        request_model=DataQualityToolRequest,
        description=(
            "Return coverage and missingness metadata for selected series. Use only to discuss "
            "data quality, never as a source for underlying indicator values."
        ),
    ),
)

TOOL_CONTRACT_BY_NAME = {contract.name: contract for contract in TOOL_CONTRACTS}
TOOL_NAMES = tuple(contract.name for contract in TOOL_CONTRACTS)


def function_tool_definitions() -> tuple[dict[str, Any], ...]:
    """Return the exact allowlisted Responses API tool definitions."""

    return tuple(contract.responses_definition() for contract in TOOL_CONTRACTS)


def validate_tool_arguments(name: str, arguments: object) -> dict[str, Any]:
    """Validate model-generated arguments with the Tool API's own Pydantic model."""

    contract = TOOL_CONTRACT_BY_NAME.get(name)
    if contract is None:
        raise ToolContractError(f"unknown analytical tool: {name}")
    try:
        validated = contract.request_model.model_validate(arguments)
    except ValidationError as exc:
        raise ToolContractError(f"invalid arguments for {name}") from exc
    return validated.model_dump(mode="json", exclude_none=True)
