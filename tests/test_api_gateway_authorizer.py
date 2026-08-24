"""Behavior tests for the fail-closed API Gateway Bearer authorizer."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
HANDLER_PATH = ROOT / "deploy" / "api-gateway" / "authorizer" / "handler.py"


def _load_handler() -> ModuleType:
    spec = importlib.util.spec_from_file_location("wb_api_gateway_authorizer", HANDLER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def authorizer(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = _load_handler()
    monkeypatch.setenv(module.TOKEN_ENVIRONMENT_VARIABLE, "expected-test-token")
    return module


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"headers": {}},
        {"headers": {"Authorization": "Basic expected-test-token"}},
        {"headers": {"Authorization": "Bearer"}},
        {"headers": {"Authorization": "Bearer  expected-test-token"}},
        {"headers": {"Authorization": "Bearer invalid-test-token"}},
    ],
)
def test_authorizer_rejects_missing_malformed_and_invalid_credentials(
    authorizer: ModuleType,
    event: object,
) -> None:
    assert authorizer.handler(event, None) == {"isAuthorized": False, "context": {}}


def test_authorizer_accepts_valid_bearer_case_insensitively(authorizer: ModuleType) -> None:
    response = authorizer.handler(
        {"headers": {"aUtHoRiZaTiOn": "bEaReR expected-test-token"}},
        None,
    )
    assert response == {
        "isAuthorized": True,
        "context": {"authentication": "bearer"},
    }


def test_authorizer_fails_closed_when_expected_secret_is_missing(
    authorizer: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(authorizer.TOKEN_ENVIRONMENT_VARIABLE)
    response = authorizer.handler(
        {"headers": {"Authorization": "Bearer expected-test-token"}},
        None,
    )
    assert response["isAuthorized"] is False


def test_authorizer_uses_constant_time_comparison(
    authorizer: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compared: list[tuple[bytes, bytes]] = []

    def compare_digest(left: bytes, right: bytes) -> bool:
        compared.append((left, right))
        return True

    monkeypatch.setattr(authorizer.hmac, "compare_digest", compare_digest)
    response = authorizer.handler(
        {"headers": {"Authorization": "Bearer supplied-test-token"}},
        None,
    )

    assert response["isAuthorized"] is True
    assert compared == [(b"supplied-test-token", b"expected-test-token")]
