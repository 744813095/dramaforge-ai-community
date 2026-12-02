"""Aggregate comic quality benchmark fixtures and live run reports."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any


def load_fixture_results(path: Path | None = None) -> list[dict[str, Any]]:
    if path is None:
        path = (
            Path(__file__).resolve().parents[3]
            / "tests"
            / "fixtures"
            / "comic_benchmark_cases.json"
        )
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("cases") if isinstance(payload, dict) else payload
    return list(cases or [])


def aggregate_benchmark_results(cases: list[dict[str, Any]]) -> dict[str, Any]:
    total = max(len(cases), 1)
    first_pass = sum(1 for item in cases if item.get("first_pass"))
    post_retry = sum(1 for item in cases if item.get("post_retry_pass"))
    review = sum(1 for item in cases if item.get("review_required"))
    scores = [float(item.get("delivery_score") or 0) for item in cases]
    costs = [float(item.get("cost") or 0) for item in cases]
    providers = Counter(str(item.get("provider") or "unknown") for item in cases)
    finding_codes: Counter[str] = Counter()
    for item in cases:
        for code in item.get("blocking_codes") or []:
            finding_codes[str(code)] += 1
    provider_pass = {
        name: (
            sum(
                1
                for item in cases
                if str(item.get("provider") or "unknown") == name
                and item.get("post_retry_pass")
            )
            / max(
                sum(1 for item in cases if str(item.get("provider") or "unknown") == name),
                1,
            )
        )
        for name in providers
    }
    return {
        "case_count": len(cases),
        "first_pass_rate": first_pass / total,
        "post_retry_pass_rate": post_retry / total,
        "review_rate": review / total,
        "average_delivery_score": (sum(scores) / total) if cases else 0.0,
        "average_cost": (sum(costs) / total) if cases else 0.0,
        "provider_pass_rate": provider_pass,
        "finding_code_counts": dict(finding_codes),
    }


def acceptance_ok(report: dict[str, Any]) -> bool:
    return (
        float(report.get("post_retry_pass_rate") or 0) >= 0.95
        and float(report.get("review_rate") or 1) <= 0.20
        and float(report.get("average_delivery_score") or 0) >= 82
    )


__all__ = ["acceptance_ok", "aggregate_benchmark_results", "load_fixture_results"]
