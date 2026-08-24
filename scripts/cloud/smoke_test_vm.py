"""Validate the complete WB Tool API surface over HTTP without credentials."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx


@dataclass(frozen=True)
class ExpectedDataset:
    run_id: str
    countries: int
    indicators: int
    observations: int
    start_year: int
    end_year: int


class SmokeFailure(RuntimeError):
    """Raised when a public API validation gate fails."""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.getenv("WB_TOOL_API_URL"),
        help="Tool API base URL; defaults to WB_TOOL_API_URL.",
    )
    parser.add_argument(
        "--expected-run-id",
        default=os.getenv("WB_EXPECTED_RUN_ID"),
        help="Required current run ID; defaults to WB_EXPECTED_RUN_ID.",
    )
    parser.add_argument("--expected-countries", type=int, default=50)
    parser.add_argument("--expected-indicators", type=int, default=50)
    parser.add_argument("--expected-observations", type=int, default=61_500)
    parser.add_argument("--expected-start-year", type=int, default=2000)
    parser.add_argument("--expected-end-year", type=int, default=2024)
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()
    if not args.base_url:
        parser.error("--base-url or WB_TOOL_API_URL is required")
    if not args.expected_run_id:
        parser.error("--expected-run-id or WB_EXPECTED_RUN_ID is required")
    parsed_url = urlsplit(args.base_url)
    if (
        parsed_url.scheme not in {"http", "https"}
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
        or parsed_url.query
        or parsed_url.fragment
    ):
        parser.error("base URL must be credential-free HTTP(S) without query or fragment")
    return args


def checked_json(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = client.request(method, path, json=body)
    if response.status_code != 200:
        raise SmokeFailure(f"{method} {path} returned HTTP {response.status_code}")
    try:
        payload = response.json()
    except ValueError as exc:
        raise SmokeFailure(f"{method} {path} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise SmokeFailure(f"{method} {path} did not return an object")
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise SmokeFailure(f"{method} {path} omitted request_id")
    if "data" not in payload:
        raise SmokeFailure(f"{method} {path} omitted data")
    print(f"PASS {method} {path} status=200 request_id={request_id}")
    return payload


def assert_run_ids(values: list[Any], expected_run_id: str) -> None:
    observed = {str(value) for value in values if value is not None}
    if not observed or observed != {expected_run_id}:
        raise SmokeFailure(f"evidence run IDs did not match the expected run: {sorted(observed)}")


def run_smoke(
    base_url: str,
    expected: ExpectedDataset,
    timeout: float,
    *,
    headers: Mapping[str, str] | None = None,
    local_address: str | None = None,
) -> None:
    transport = httpx.HTTPTransport(local_address=local_address) if local_address else None
    with httpx.Client(
        base_url=base_url.rstrip("/"),
        headers=headers,
        timeout=httpx.Timeout(timeout),
        transport=transport,
        trust_env=False,
    ) as client:
        live = checked_json(client, "GET", "/health/live")
        if live["data"].get("status") != "ok":
            raise SmokeFailure("liveness payload did not report status=ok")
        ready = checked_json(client, "GET", "/health/ready")
        if (
            ready["data"].get("ready") is not True
            or ready["data"].get("current_run_id") != expected.run_id
        ):
            raise SmokeFailure("readiness payload did not report the expected active run")
        current = checked_json(client, "GET", "/v1/meta/current-run")
        current_data = current["data"]
        expected_current = {
            "run_id": expected.run_id,
            "country_count": expected.countries,
            "indicator_count": expected.indicators,
            "observation_count": expected.observations,
            "start_year": expected.start_year,
            "end_year": expected.end_year,
        }
        for key, value in expected_current.items():
            if current_data.get(key) != value:
                raise SmokeFailure(
                    f"current-run field {key!r} was {current_data.get(key)!r}, expected {value!r}"
                )

        countries_response = checked_json(
            client,
            "POST",
            "/v1/tools/search-countries",
            body={"query": "", "limit": 3},
        )
        countries = [match["country_code"] for match in countries_response["data"]["matches"][:3]]
        if len(countries) < 2:
            raise SmokeFailure("country search returned fewer than two countries")

        gdp_search = checked_json(
            client,
            "POST",
            "/v1/tools/search-indicators",
            body={"query": "GDP per capita", "limit": 10},
        )
        unemployment_search = checked_json(
            client,
            "POST",
            "/v1/tools/search-indicators",
            body={"query": "Unemployment", "limit": 10},
        )
        gdp_key = "2:NY.GDP.PCAP.CD"
        unemployment_key = "2:SL.UEM.TOTL.ZS"
        if gdp_key not in {match.get("metric_key") for match in gdp_search["data"]["matches"]}:
            raise SmokeFailure(f"indicator search did not resolve {gdp_key}")
        if unemployment_key not in {
            match.get("metric_key") for match in unemployment_search["data"]["matches"]
        }:
            raise SmokeFailure(f"indicator search did not resolve {unemployment_key}")

        query_start_year = max(expected.start_year, expected.end_year - 4)
        common_timeseries_body = {
            "countries": countries,
            "start_year": query_start_year,
            "end_year": expected.end_year,
        }
        alias_timeseries = checked_json(
            client,
            "POST",
            "/v1/tools/timeseries",
            body={
                **common_timeseries_body,
                "metrics": ["gdp_per_capita_current_usd"],
            },
        )
        canonical_timeseries = checked_json(
            client,
            "POST",
            "/v1/tools/timeseries",
            body={**common_timeseries_body, "metrics": [gdp_key]},
        )
        alias_points = alias_timeseries["data"]["points"]
        canonical_points = canonical_timeseries["data"]["points"]
        if not alias_points or not canonical_points:
            raise SmokeFailure("alias or canonical GDP timeseries was empty")
        for points in (alias_points, canonical_points):
            if any(
                point.get("source_id") != 2 or point.get("indicator_code") != "NY.GDP.PCAP.CD"
                for point in points
            ):
                raise SmokeFailure("GDP selector resolved to an unexpected metric")
        point_fields = ("country_code", "year", "value", "dimensions_json")
        alias_signatures = {
            tuple(point.get(field) for field in point_fields) for point in alias_points
        }
        canonical_signatures = {
            tuple(point.get(field) for field in point_fields) for point in canonical_points
        }
        if alias_signatures != canonical_signatures:
            raise SmokeFailure("alias and canonical GDP selectors returned different points")

        snapshot = checked_json(
            client,
            "POST",
            "/v1/tools/country-snapshot",
            body={"countries": countries, "metrics": [gdp_key], "mode": "common_year"},
        )
        trend = checked_json(
            client,
            "POST",
            "/v1/tools/trend",
            body={
                "country": countries[0],
                "metric": gdp_key,
                "start_year": query_start_year,
                "end_year": expected.end_year,
            },
        )
        comparison = checked_json(
            client,
            "POST",
            "/v1/tools/compare-countries",
            body={"countries": countries, "metric": gdp_key},
        )
        correlation = checked_json(
            client,
            "POST",
            "/v1/tools/correlation",
            body={
                "countries": countries,
                "x_metric": gdp_key,
                "y_metric": unemployment_key,
                "start_year": query_start_year,
                "end_year": expected.end_year,
                "min_observations": 3,
            },
        )
        quality = checked_json(
            client,
            "POST",
            "/v1/tools/data-quality",
            body={"countries": countries, "metrics": [gdp_key, unemployment_key]},
        )

        evidence_groups = [
            snapshot["data"]["points"],
            trend["data"]["evidence"],
            comparison["data"]["evidence"],
            correlation["data"]["pairs"],
            quality["data"]["entries"],
        ]
        if any(not group for group in evidence_groups):
            raise SmokeFailure("one or more analytical evidence collections were empty")
        if correlation["data"].get("sample_size", 0) < 3:
            raise SmokeFailure("correlation did not contain enough matched observations")

        run_ids = [
            alias_timeseries["data"].get("run_id"),
            canonical_timeseries["data"].get("run_id"),
            trend["data"].get("run_id"),
            comparison["data"].get("run_id"),
            correlation["data"].get("run_id"),
        ]
        run_ids.extend(point.get("run_id") for point in alias_points)
        run_ids.extend(point.get("run_id") for point in canonical_points)
        run_ids.extend(point.get("run_id") for point in snapshot["data"]["points"])
        run_ids.extend(point.get("run_id") for point in trend["data"]["evidence"])
        run_ids.extend(point.get("run_id") for point in comparison["data"]["evidence"])
        run_ids.extend(entry.get("run_id") for entry in quality["data"]["entries"])
        assert_run_ids(run_ids, expected.run_id)


def main() -> int:
    args = parse_args()
    expected = ExpectedDataset(
        run_id=args.expected_run_id,
        countries=args.expected_countries,
        indicators=args.expected_indicators,
        observations=args.expected_observations,
        start_year=args.expected_start_year,
        end_year=args.expected_end_year,
    )
    try:
        run_smoke(args.base_url, expected, args.timeout)
    except (SmokeFailure, httpx.HTTPError) as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 1
    print("PASS complete Tool API VM smoke test")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
