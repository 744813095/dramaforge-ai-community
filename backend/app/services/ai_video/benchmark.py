"""Knowledge video benchmark aggregation."""

from __future__ import annotations

from typing import Any

from ..comic.benchmark import acceptance_ok, aggregate_benchmark_results


def aggregate_knowledge_benchmark(cases: list[dict[str, Any]]) -> dict[str, Any]:
    report = aggregate_benchmark_results(cases)
    report["domain"] = "knowledge_video"
    return report


__all__ = ["acceptance_ok", "aggregate_knowledge_benchmark"]
