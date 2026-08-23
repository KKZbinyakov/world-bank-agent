"""Static security and reproducibility contracts for API Gateway deployment."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
OPENAPI = ROOT / "deploy" / "api-gateway" / "openapi.yaml"
HANDLER = ROOT / "deploy" / "api-gateway" / "authorizer" / "handler.py"
DEPLOY_SCRIPT = ROOT / "scripts" / "cloud" / "deploy_api_gateway.ps1"
SMOKE_TEST = ROOT / "scripts" / "cloud" / "smoke_test_api_gateway.py"
DEPLOYMENT_DOC = ROOT / "docs" / "deployment_yandex_cloud.md"

EXPECTED_ROUTES = {
    "/health/live": "get",
    "/health/ready": "get",
    "/v1/meta/current-run": "get",
    "/v1/tools/search-countries": "post",
    "/v1/tools/search-indicators": "post",
    "/v1/tools/timeseries": "post",
    "/v1/tools/country-snapshot": "post",
    "/v1/tools/trend": "post",
    "/v1/tools/compare-countries": "post",
    "/v1/tools/correlation": "post",
    "/v1/tools/data-quality": "post",
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _spec() -> dict[str, object]:
    parsed = yaml.safe_load(_read(OPENAPI))
    assert isinstance(parsed, dict)
    return parsed


def test_openapi_defines_only_the_expected_authenticated_routes() -> None:
    spec = _spec()
    assert spec["security"] == [{"bearerAuth": []}]
    paths = spec["paths"]
    assert isinstance(paths, dict)
    assert set(paths) == set(EXPECTED_ROUTES)
    assert "/docs" not in paths
    assert all("{" not in path and "}" not in path for path in paths)

    for path, method in EXPECTED_ROUTES.items():
        path_item = paths[path]
        assert isinstance(path_item, dict)
        assert set(path_item) == {method}
        operation = path_item[method]
        assert isinstance(operation, dict)
        assert operation.get("security", [{"bearerAuth": []}]) == [{"bearerAuth": []}]


def test_function_bearer_authorizer_is_mandatory_and_parameterized() -> None:
    spec = _spec()
    components = spec["components"]
    assert isinstance(components, dict)
    security_schemes = components["securitySchemes"]
    assert isinstance(security_schemes, dict)
    bearer = security_schemes["bearerAuth"]
    assert bearer["type"] == "http"
    assert bearer["scheme"] == "bearer"
    authorizer = bearer["x-yc-apigateway-authorizer"]
    assert authorizer["type"] == "function"
    assert authorizer["function_id"] == "${var.authorizer_function_id}"
    assert authorizer["service_account_id"] == "${var.authorizer_service_account_id}"
    assert 1 <= authorizer["authorizer_result_ttl_in_seconds"] <= 300


def test_http_integrations_preserve_routes_and_strip_bearer_credential() -> None:
    paths = _spec()["paths"]
    assert isinstance(paths, dict)
    for path, method in EXPECTED_ROUTES.items():
        integration = paths[path][method]["x-yc-apigateway-integration"]
        assert integration["type"] == "http"
        assert integration["url"] == f"${{var.backend_base_url}}{path}"
        assert integration["method"] == method.upper()
        assert integration["headers"]["*"] == "*"
        assert integration["headers"]["Authorization"] == ""
        assert integration["query"]["*"] == "*"
        assert integration["omitEmptyHeaders"] is True


def test_backend_and_cloud_resource_values_are_deployment_parameters() -> None:
    spec = _spec()
    gateway_variables = spec["x-yc-apigateway"]["variables"]
    assert gateway_variables["backend_base_url"]["default"] == "http://127.0.0.1:8000"
    assert "[string]$BackendBaseUrl" in _read(DEPLOY_SCRIPT)
    assert '"--variables", $gatewayVariables' in _read(DEPLOY_SCRIPT)

    combined = "\n".join(
        _read(path) for path in (OPENAPI, HANDLER, DEPLOY_SCRIPT, SMOKE_TEST, DEPLOYMENT_DOC)
    )
    assert re.search(r"\b(?:aje|bba|c9q|crp|e6q|e9b|enp)[a-z0-9]{12,}\b", combined) is None
    allowed_addresses = {"0.0.0.0", "127.0.0.1", "198.19.0.0"}
    addresses = set(re.findall(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", combined))
    assert addresses <= allowed_addresses


def test_gateway_assets_have_no_secret_literals_or_world_open_ingress() -> None:
    combined = "\n".join(_read(path) for path in (OPENAPI, HANDLER, DEPLOY_SCRIPT, SMOKE_TEST))
    prohibited = {
        "private key": r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
        "literal bearer": r"Authorization:\s*Bearer\s+[A-Za-z0-9_-]{32,}",
        "JWT-like secret": r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}",
        "world-open ingress": r"0\.0\.0\.0/0",
    }
    for label, pattern in prohibited.items():
        assert re.search(pattern, combined, flags=re.IGNORECASE) is None, label


def test_deployer_is_idempotent_and_uses_direct_secret_injection() -> None:
    script = _read(DEPLOY_SCRIPT)
    for name in (
        "wb-insight-api-gateway",
        "wb-insight-api-authorizer",
        "wb-api-gateway-auth",
        "wb-insight-api-auth",
    ):
        assert name in script
    assert "Refusing duplicate" in script
    assert "-AllowMissing" in script
    assert "[Security.Cryptography.RandomNumberGenerator]::Fill" in script
    assert "[byte[]]::new(32)" in script
    assert '"--payload", "-"' in script
    assert "environment-variable=WB_API_BEARER_TOKEN" in script
    assert '"--no-logging"' in script
    assert "functions.functionInvoker" in script
    assert "lockbox.payloadViewer" in script
    assert "folder-wide" not in script.lower()


def test_authorizer_fails_closed_and_uses_constant_time_comparison() -> None:
    handler = _read(HANDLER)
    assert "hmac.compare_digest" in handler
    assert "os.getenv(TOKEN_ENVIRONMENT_VARIABLE)" in handler
    assert '"isAuthorized": authorized' in handler
    assert "print(" not in handler
    assert "import logging" not in handler
    assert "logger." not in handler


def test_smoke_test_requires_token_from_process_environment() -> None:
    smoke = _read(SMOKE_TEST)
    assert 'os.environ.pop("WB_API_GATEWAY_TOKEN", None)' in smoke
    assert "--token" not in smoke
    assert '("missing", missing)' in smoke
    assert '("invalid", invalid)' in smoke
    assert 'print(f"PASS unauthorized={label} status={response.status_code}")' in smoke
