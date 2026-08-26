"""Contracts for the exact AI-facing analytical function allowlist."""

from __future__ import annotations

import json

import pytest

from wb_insight.agent.tool_contracts import (
    TOOL_CONTRACTS,
    TOOL_NAMES,
    ToolContractError,
    function_tool_definitions,
    strict_json_schema,
    validate_tool_arguments,
)

EXPECTED_TOOLS = (
    "search_countries_v1",
    "search_indicators_v1",
    "get_timeseries_v1",
    "get_country_snapshot_v1",
    "calculate_trend_v1",
    "compare_countries_v1",
    "calculate_correlation_v1",
    "get_data_quality_v1",
)


def test_exact_eight_tool_allowlist_and_generated_schemas() -> None:
    definitions = function_tool_definitions()

    assert TOOL_NAMES == EXPECTED_TOOLS
    assert len(definitions) == 8
    for contract, definition in zip(TOOL_CONTRACTS, definitions, strict=True):
        assert definition["type"] == "function"
        assert definition["name"] == contract.name
        assert definition["strict"] is True
        assert definition["parameters"] == strict_json_schema(
            contract.request_model.model_json_schema()
        )
        assert definition["parameters"]["additionalProperties"] is False
        assert set(definition["parameters"]["required"]) == set(
            definition["parameters"]["properties"]
        )


def test_strict_schema_normalization_preserves_source_required_arguments() -> None:
    for contract in TOOL_CONTRACTS:
        source = contract.request_model.model_json_schema()
        normalized = strict_json_schema(source)

        assert set(source.get("required", ())).issubset(normalized["required"])
        assert set(normalized["required"]) == set(normalized["properties"])


def test_tool_contracts_have_no_sql_table_or_url_escape_hatch() -> None:
    serialized = json.dumps(function_tool_definitions()).casefold()

    assert "query database" not in serialized
    assert "arbitrary sql" not in serialized
    assert "table_name" not in serialized
    assert '"url"' not in serialized
    assert all(contract.path.startswith("/v1/tools/") for contract in TOOL_CONTRACTS)


def test_arguments_are_validated_by_existing_pydantic_models() -> None:
    validated = validate_tool_arguments(
        "get_timeseries_v1",
        {
            "countries": ["KAZ"],
            "metrics": ["gdp_per_capita_current_usd"],
            "start_year": 2020,
            "end_year": 2024,
        },
    )

    assert validated["countries"] == ["KAZ"]
    assert validated["start_year"] == 2020
    with pytest.raises(ToolContractError, match="invalid arguments"):
        validate_tool_arguments(
            "get_timeseries_v1",
            {
                "countries": ["KAZ"],
                "metrics": ["gdp_per_capita_current_usd"],
                "start_year": 2024,
                "end_year": 2020,
            },
        )


def test_unknown_tools_and_extra_arguments_are_rejected() -> None:
    with pytest.raises(ToolContractError, match="unknown analytical tool"):
        validate_tool_arguments("query_database", {})
    with pytest.raises(ToolContractError, match="invalid arguments"):
        validate_tool_arguments("search_countries_v1", {"query": "Russia", "sql": "SELECT 1"})
