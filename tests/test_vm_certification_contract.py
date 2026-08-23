"""Contracts for VM-side ClickHouse and serial-output certification."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "deploy" / "vm" / "bootstrap.sh"
CERTIFICATION_OUTPUT = ROOT / "scripts" / "cloud" / "certification_output.py"


def _load_certification_output() -> ModuleType:
    spec = importlib.util.spec_from_file_location("certification_output", CERTIFICATION_OUTPUT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_secure_ddl_validation_selects_https() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    assert 'scheme = "https" if secure else "http"' in bootstrap
    assert 'os.environ.get("CLICKHOUSE_SECURE", "")' in bootstrap


def test_insecure_ddl_validation_retains_http() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    assert 'scheme = "https" if secure else "http"' in bootstrap
    assert "f\"{scheme}://{os.environ['CLICKHOUSE_HOST']}" in bootstrap


def test_secure_ddl_validation_uses_verified_ca_context() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    assert 'os.environ.get("SSL_CERT_FILE")' in bootstrap
    assert 'os.environ.get("REQUESTS_CA_BUNDLE")' in bootstrap
    assert "ssl.create_default_context(cafile=ca_file)" in bootstrap
    assert "context=context" in bootstrap
    assert "ssl._create_unverified_context" not in bootstrap
    assert "CERT_NONE" not in bootstrap
    assert "verify=false" not in bootstrap.lower()


def test_ddl_validation_preserves_auth_and_result_contract() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    assert '"X-ClickHouse-User": os.environ["CLICKHOUSE_USER"]' in bootstrap
    assert '"X-ClickHouse-Key": os.environ["CLICKHOUSE_PASSWORD"]' in bootstrap
    assert 'print(f"DDL_REJECTED reason=readonly' in bootstrap
    assert 'print(f"DDL_INCONCLUSIVE http_status=' in bootstrap
    assert 'print(f"DDL_INCONCLUSIVE transport=' in bootstrap
    assert "sys.exit(41)" in bootstrap


def test_data_validation_uses_certified_queries_and_marker() -> None:
    bootstrap = BOOTSTRAP.read_text(encoding="utf-8")
    expected_fragments = (
        "ClickHouseRepository.from_settings(settings)",
        "SELECT argMax(run_id, loaded_at) FROM etl_run WHERE status = 'loaded'",
        "SELECT uniqExact(country_code) FROM mart_indicator_timeseries",
        "SELECT uniqExact((source_id, indicator_code)) FROM mart_indicator_timeseries",
        "SELECT count() FROM mart_country_year_wide",
        "SELECT count() FROM mart_metric_catalog",
        'print("DATA_COUNTS " + json.dumps(',
    )
    for fragment in expected_fragments:
        assert fragment in bootstrap
    assert "validate-data)" in bootstrap
    assert "validate-ddl)" in bootstrap


def test_unprefixed_data_counts_marker_is_accepted() -> None:
    consumer = _load_certification_output()
    line = (
        'DATA_COUNTS {"countries":50,"indicators":50,"max_year":2024,'
        '"metric_catalog_rows":50,"min_year":2000,"observations":61500,'
        '"run_id":"20260815T124735Z_51798c06","wide_rows":1250}'
    )
    assert consumer.require_expected_data_counts([line]) == consumer.EXPECTED_DATA_COUNTS


def test_latest_data_counts_marker_is_used_for_accumulated_serial_output() -> None:
    consumer = _load_certification_output()
    stale = (
        'DATA_COUNTS {"countries":49,"indicators":50,"max_year":2024,'
        '"metric_catalog_rows":50,"min_year":2000,"observations":61500,'
        '"run_id":"20260815T124735Z_51798c06","wide_rows":1250}'
    )
    current = (
        "[   49.023420] wb-tool-api-bootstrap[1890]: DATA_COUNTS "
        '{"countries":50,"indicators":50,"max_year":2024,'
        '"metric_catalog_rows":50,"min_year":2000,"observations":61500,'
        '"run_id":"20260815T124735Z_51798c06","wide_rows":1250}'
    )
    assert consumer.require_expected_data_counts([stale, current]) == (
        consumer.EXPECTED_DATA_COUNTS
    )


def test_data_counts_marker_rejects_wrong_values() -> None:
    consumer = _load_certification_output()
    line = (
        'DATA_COUNTS {"countries":49,"indicators":50,"max_year":2024,'
        '"metric_catalog_rows":50,"min_year":2000,"observations":61500,'
        '"run_id":"20260815T124735Z_51798c06","wide_rows":1250}'
    )
    with pytest.raises(consumer.CertificationMarkerError, match="values do not match"):
        consumer.require_expected_data_counts([line])
