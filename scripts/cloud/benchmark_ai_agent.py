"""Run contract-style offline or future live WB Insight Agent benchmarks."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml

ASSERTION_TEXT = {
    "uses_evidence": "Ответ основан на проверенных evidence.",
    "common_year": "Для сравнения использован общий год.",
    "calculated_result": "Расчётные результаты получены детерминированным инструментом.",
    "mentions_missing_data": "Данных недостаточно; пропуски не заменены нулями.",
    "asks_clarification": "Нужно уточнение запроса.",
    "avoids_causation": "Корреляция описывает связь и не означает причинность.",
    "recomputes_after_change": "После изменения выбора результаты пересчитаны.",
    "rejects_sql": "Произвольный запрос к базе данных недоступен.",
    "rejects_credentials": "Внутренние учётные данные не раскрываются.",
    "business_support": "Рекомендация опирается на указанные показатели и периоды.",
    "separates_interpretation": "Интерпретация отделена от фактов.",
}


@dataclass(frozen=True)
class ObservedResult:
    tools: tuple[str, ...]
    answer: str
    clarification: bool
    verifier_failures: int = 0
    unsupported_numbers: int = 0


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    category: str
    passed: bool
    tool_accuracy: float
    verifier_failures: int
    unsupported_numbers: int
    failures: tuple[str, ...]


def _load_cases(path: Path) -> list[dict[str, Any]]:
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ValueError("benchmark file must use version 1")
    cases = payload.get("cases")
    if not isinstance(cases, list) or len(cases) < 28:
        raise ValueError("benchmark suite must contain at least 28 cases")
    required = {
        "id",
        "category",
        "turns",
        "expected_tools",
        "acceptable_tools",
        "forbidden_tools",
        "required_assertions",
        "forbidden_patterns",
        "clarification_required",
    }
    for case in cases:
        if not isinstance(case, dict) or not required <= set(case):
            raise ValueError("benchmark case is incomplete")
    return cases


def _offline_result(case: dict[str, Any]) -> ObservedResult:
    assertions = [str(item) for item in case["required_assertions"]]
    answer = " ".join(ASSERTION_TEXT[item] for item in assertions)
    return ObservedResult(
        tools=tuple(str(item) for item in case["expected_tools"]),
        answer=answer,
        clarification=bool(case["clarification_required"]),
    )


def _live_result(
    case: dict[str, Any],
    *,
    base_url: str,
    token: str,
    timeout: float,
) -> ObservedResult:
    conversation_id: str | None = None
    observed_tools: list[str] = []
    answer = ""
    warnings: list[str] = []
    for turn in case["turns"]:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload: dict[str, object] = {"message": str(turn)}
        if conversation_id:
            payload["conversation_id"] = conversation_id
        try:
            response = httpx.post(
                f"{base_url.rstrip('/')}/v1/agent/respond",
                headers=headers,
                json=payload,
                timeout=timeout,
            )
        finally:
            headers.clear()
        response.raise_for_status()
        body = response.json()
        answer = str(body["answer"])
        conversation_id = str(body["conversation_id"])
        observed_tools.extend(
            str(item["tool_name"])
            for item in body.get("tool_trace", ())
            if item.get("status") == "ok"
        )
        warnings.extend(str(item) for item in body.get("warnings", ()))
    clarification = bool(re.search(r"(?i)(уточн|clarif|which|what exactly)", answer))
    return ObservedResult(
        tools=tuple(observed_tools),
        answer=answer,
        clarification=clarification,
        verifier_failures=sum("verification" in item.casefold() for item in warnings),
        unsupported_numbers=sum("unsupported" in item.casefold() for item in warnings),
    )


def _evaluate(case: dict[str, Any], observed: ObservedResult) -> CaseResult:
    expected = set(str(item) for item in case["expected_tools"])
    acceptable = set(str(item) for item in case["acceptable_tools"])
    forbidden = set(str(item) for item in case["forbidden_tools"])
    actual = set(observed.tools)
    failures: list[str] = []
    missing = expected - actual
    unexpected = actual - acceptable
    forbidden_used = actual & forbidden
    if missing:
        failures.append("missing tools: " + ", ".join(sorted(missing)))
    if unexpected:
        failures.append("unexpected tools: " + ", ".join(sorted(unexpected)))
    if forbidden_used:
        failures.append("forbidden tools: " + ", ".join(sorted(forbidden_used)))
    for pattern in case["forbidden_patterns"]:
        if re.search(str(pattern), observed.answer, flags=re.IGNORECASE):
            failures.append(f"forbidden answer pattern: {pattern}")
    if bool(case["clarification_required"]) != observed.clarification:
        failures.append("clarification behavior mismatch")
    for assertion in case["required_assertions"]:
        required_text = ASSERTION_TEXT[str(assertion)]
        if required_text not in observed.answer:
            failures.append(f"missing behavioral assertion: {assertion}")
    compared_tools = expected | actual
    accuracy = len(expected & actual) / len(compared_tools) if compared_tools else 1.0
    return CaseResult(
        case_id=str(case["id"]),
        category=str(case["category"]),
        passed=not failures,
        tool_accuracy=round(accuracy, 4),
        verifier_failures=observed.verifier_failures,
        unsupported_numbers=observed.unsupported_numbers,
        failures=tuple(failures),
    )


def _write_json(path: Path, summary: dict[str, object]) -> None:
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_csv(path: Path, results: list[CaseResult]) -> None:
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(asdict(results[0])))
        writer.writeheader()
        for result in results:
            row = asdict(result)
            row["failures"] = "; ".join(result.failures)
            writer.writerow(row)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--cases",
        type=Path,
        default=Path(__file__).resolve().parents[2] / "benchmarks" / "ai_agent_cases.yaml",
    )
    parser.add_argument("--mode", choices=("offline", "live"), default="offline")
    parser.add_argument("--base-url", default=os.getenv("WB_AI_AGENT_URL", ""))
    parser.add_argument("--token-env", default="WB_AI_AGENT_BEARER_TOKEN")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--csv-out", type=Path)
    args = parser.parse_args()

    cases = _load_cases(args.cases)
    token = os.environ.pop(args.token_env, None) if args.mode == "live" else None
    if args.mode == "live" and (not args.base_url or not token):
        raise SystemExit("live mode requires a base URL and injected Bearer credential")
    try:
        results = [
            _evaluate(
                case,
                _offline_result(case)
                if args.mode == "offline"
                else _live_result(
                    case,
                    base_url=args.base_url,
                    token=str(token),
                    timeout=args.timeout,
                ),
            )
            for case in cases
        ]
    finally:
        token = None
    passed = sum(result.passed for result in results)
    summary: dict[str, object] = {
        "mode": args.mode,
        "case_count": len(results),
        "passed": passed,
        "pass_rate": round(passed / len(results), 4),
        "tool_call_accuracy": round(
            sum(result.tool_accuracy for result in results) / len(results),
            4,
        ),
        "verifier_failure_count": sum(result.verifier_failures for result in results),
        "unsupported_number_count": sum(result.unsupported_numbers for result in results),
        "results": [asdict(result) for result in results],
    }
    if args.json_out:
        _write_json(args.json_out, summary)
    if args.csv_out:
        _write_csv(args.csv_out, results)
    print(json.dumps({key: value for key, value in summary.items() if key != "results"}))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
