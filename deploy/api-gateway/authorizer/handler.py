"""Fail-closed HTTP Bearer authorizer for Yandex API Gateway."""

from __future__ import annotations

import hmac
import os
from collections.abc import Mapping
from typing import Any

TOKEN_ENVIRONMENT_VARIABLE = "WB_API_BEARER_TOKEN"


def _bearer_token(event: object) -> str | None:
    if not isinstance(event, Mapping):
        return None
    headers = event.get("headers")
    if not isinstance(headers, Mapping):
        return None

    authorization: object | None = None
    for name, value in headers.items():
        if isinstance(name, str) and name.casefold() == "authorization":
            authorization = value
            break
    if not isinstance(authorization, str):
        return None

    scheme, separator, credential = authorization.partition(" ")
    if (
        not separator
        or scheme.casefold() != "bearer"
        or not credential
        or credential != credential.strip()
        or any(character.isspace() for character in credential)
    ):
        return None
    return credential


def handler(event: object, context: Any) -> dict[str, object]:
    """Authorize a request without logging either supplied or expected credentials."""
    del context
    expected = os.getenv(TOKEN_ENVIRONMENT_VARIABLE)
    supplied = _bearer_token(event)
    authorized = bool(
        expected
        and supplied
        and hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))
    )
    return {
        "isAuthorized": authorized,
        "context": {"authentication": "bearer"} if authorized else {},
    }
