"""Smoke-test a future authenticated WB Insight Agent Gateway route."""

from __future__ import annotations

import argparse
import json
import os
import re

import httpx

_PROHIBITED = re.compile(
    r"(?i)(authorization\s*:|bearer\s+\S+|password\s*=|"
    r"(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3})"
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.getenv("WB_AI_AGENT_URL", ""))
    parser.add_argument("--token-env", default="WB_AI_AGENT_BEARER_TOKEN")
    parser.add_argument("--timeout", type=float, default=90.0)
    args = parser.parse_args()
    token = os.environ.pop(args.token_env, None)
    if not args.base_url or not token:
        raise SystemExit("base URL and injected Bearer credential are required")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        response = httpx.post(
            f"{args.base_url.rstrip('/')}/v1/agent/respond",
            headers=headers,
            json={"message": "Покажи динамику ВВП на душу населения Казахстана за 2020-2024."},
            timeout=args.timeout,
        )
    finally:
        headers.clear()
        token = None
    response.raise_for_status()
    payload = response.json()
    for field in ("answer", "response_id", "run_id", "citations", "warnings", "tool_trace"):
        if field not in payload:
            raise SystemExit(f"missing response field: {field}")
    serialized = json.dumps(payload, ensure_ascii=False)
    if _PROHIBITED.search(serialized):
        raise SystemExit("response contains a prohibited internal detail")
    if not payload["run_id"] or not payload["response_id"]:
        raise SystemExit("response identifiers are empty")
    print("PASS agent route returned a sanitized, run-scoped response")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
