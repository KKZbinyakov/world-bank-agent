"""Validate authenticated and unauthorized access to the WB Tool API Gateway."""

from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import os
import sys
from pathlib import Path
from types import ModuleType
from urllib.parse import urlsplit

import httpx


def _load_vm_smoke() -> ModuleType:
    path = Path(__file__).with_name("smoke_test_vm.py")
    spec = importlib.util.spec_from_file_location("wb_gateway_vm_smoke", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load the shared Tool API smoke implementation")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_VM_SMOKE = _load_vm_smoke()
ExpectedDataset = _VM_SMOKE.ExpectedDataset
SmokeFailure = _VM_SMOKE.SmokeFailure
run_smoke = _VM_SMOKE.run_smoke


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-url",
        default=os.getenv("WB_API_GATEWAY_URL"),
        help="HTTPS Gateway base URL; defaults to WB_API_GATEWAY_URL.",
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
    parser.add_argument(
        "--local-address",
        default=os.getenv("WB_CLIENT_LOCAL_ADDRESS"),
        help="Optional local IPv4 source address for split-routed validation.",
    )
    args = parser.parse_args()
    if not args.base_url:
        parser.error("--base-url or WB_API_GATEWAY_URL is required")
    if not args.expected_run_id:
        parser.error("--expected-run-id or WB_EXPECTED_RUN_ID is required")
    parsed_url = urlsplit(args.base_url)
    if (
        parsed_url.scheme != "https"
        or not parsed_url.hostname
        or parsed_url.username
        or parsed_url.password
        or parsed_url.query
        or parsed_url.fragment
    ):
        parser.error("Gateway base URL must be credential-free HTTPS without query or fragment")
    if args.local_address:
        try:
            address = ipaddress.ip_address(args.local_address)
        except ValueError:
            parser.error("local address must be an IPv4 address")
        if address.version != 4:
            parser.error("local address must be an IPv4 address")
    return args


def assert_unauthorized(base_url: str, timeout: float, local_address: str | None = None) -> None:
    transport = httpx.HTTPTransport(local_address=local_address) if local_address else None
    with httpx.Client(
        base_url=base_url.rstrip("/"),
        timeout=httpx.Timeout(timeout),
        transport=transport,
        trust_env=False,
    ) as client:
        missing = client.get("/health/live")
        invalid = client.get(
            "/health/live",
            headers={"Authorization": "Bearer deliberately-invalid-credential"},
        )
    for label, response in (("missing", missing), ("invalid", invalid)):
        if response.status_code not in {401, 403}:
            raise SmokeFailure(
                f"{label} Bearer credential returned HTTP {response.status_code}, expected 401/403"
            )
        print(f"PASS unauthorized={label} status={response.status_code}")


def main() -> int:
    args = parse_args()
    credential = os.environ.pop("WB_API_GATEWAY_TOKEN", None)
    if not credential:
        print("FAIL WB_API_GATEWAY_TOKEN is required", file=sys.stderr)
        return 2

    expected = ExpectedDataset(
        run_id=args.expected_run_id,
        countries=args.expected_countries,
        indicators=args.expected_indicators,
        observations=args.expected_observations,
        start_year=args.expected_start_year,
        end_year=args.expected_end_year,
    )
    try:
        assert_unauthorized(args.base_url, args.timeout, args.local_address)
        run_smoke(
            args.base_url,
            expected,
            args.timeout,
            headers={"Authorization": f"Bearer {credential}"},
            local_address=args.local_address,
        )
    except (SmokeFailure, httpx.HTTPError) as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 1
    finally:
        credential = None

    print("PASS complete authenticated Tool API Gateway smoke test")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
