"""Validation and server-owned scoring for formal editorial AI reviews."""

from __future__ import annotations

import math
from typing import Any, Iterable, Optional

from .episode_quality import (
    DETERMINISTIC_SCHEMA_VERSION,
    EDITORIAL_SCHEMA_VERSION,
    analyze_episode_script,
    script_fingerprint,
)


DIMENSION_WEIGHTS = {
    "opening_hook": 0.20,
    "pace": 0.20,
    "conflict_payoff": 0.20,
    "dialogue": 0.15,
    "continuity": 0.15,
    "producibility": 0.10,
}
PASS_THRESHOLD = 85
MAX_DETERMINISTIC_DURATION_SECONDS = 3_600.0
MAX_DETERMINISTIC_LINE_NUMBER = 1_000_000
_FALLBACK_STATUSES = {"fallback", "error", "failed", "unavailable"}


class _InvalidReview(ValueError):
    pass


def _bounded(value: Any, limit: int = 120) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _evidence(value: Any, *, fallback: str) -> list[str]:
    if not isinstance(value, list):
        raise _InvalidReview("evidence must be a list")
    items = [_bounded(item) for item in value if _bounded(item)]
    if not items:
        raise _InvalidReview("evidence is required")
    return items[:4] or [_bounded(fallback)]


def _dimension_for_code(code: str) -> str:
    if code.startswith("opening_"):
        return "opening_hook"
    if code.startswith("pace_"):
        return "pace"
    if code.startswith(("payoff_", "cliffhanger_", "conflict_")):
        return "conflict_payoff"
    if code.startswith(("dialogue_", "exposition_")):
        return "dialogue"
    if code.startswith("continuity_"):
        return "continuity"
    if code.startswith(("production_", "scene_duration_")):
        return "producibility"
    return "editorial"


def _normalize_finding(item: Any, *, severity: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise _InvalidReview("finding must be an object")
    code = _bounded(item.get("code"), 80)
    message = _bounded(
        item.get("message") or item.get("description") or item.get("instruction"),
        240,
    )
    if not code or not message:
        raise _InvalidReview("finding code and message are required")
    raw_evidence = item.get("evidence")
    if raw_evidence is None:
        evidence = [message]
    else:
        evidence = _evidence(raw_evidence, fallback=message)
    time_range = item.get("time_range")
    if not (
        isinstance(time_range, (list, tuple))
        and len(time_range) == 2
        and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in time_range)
    ):
        time_range = None
    line = item.get("line")
    if not isinstance(line, int) or isinstance(line, bool):
        line = None
    dimension = str(item.get("dimension") or _dimension_for_code(code))
    return {
        "code": code,
        "severity": severity,
        "dimension": dimension,
        "message": message,
        "line": line,
        "time_range": list(time_range) if time_range is not None else None,
        "evidence": evidence,
        "repair": _bounded(
            item.get("repair")
            or item.get("instruction")
            or item.get("suggestion")
            or message,
            240,
        ),
    }


def _normalize_repair_target(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise _InvalidReview("repair target must be an object")
    code = _bounded(item.get("code"), 80)
    instruction = _bounded(
        item.get("instruction") or item.get("repair") or item.get("message"), 240
    )
    if not code or not instruction:
        raise _InvalidReview("repair target code and instruction are required")
    result = {"code": code, "instruction": instruction}
    impact = item.get("impact")
    if isinstance(impact, (int, float)) and not isinstance(impact, bool) and math.isfinite(float(impact)):
        result["impact"] = float(impact)
    evidence = item.get("evidence")
    if evidence is not None:
        result["evidence"] = _evidence(evidence, fallback=instruction)
    return result


def _merge_findings(*groups: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            code = str(item.get("code") or "")
            if not code or code in seen:
                continue
            seen.add(code)
            merged.append(item)
    return merged


def _trusted_deterministic_findings(
    deterministic: Any, key: str, *, severity: str
) -> list[dict[str, Any]]:
    if not isinstance(deterministic, dict):
        return []
    raw_items = deterministic.get(key)
    if not isinstance(raw_items, list):
        return []
    findings: list[dict[str, Any]] = []
    for item in raw_items:
        try:
            findings.append(_normalize_finding(item, severity=severity))
        except _InvalidReview:
            continue
    return findings


def _validate_deterministic_finding(
    item: Any, *, severity: str, estimated_duration: float
) -> None:
    """Reject partial evidence instead of silently treating it as no finding."""

    if not isinstance(item, dict):
        raise _InvalidReview("deterministic finding must be an object")
    required = ("code", "severity", "dimension", "message", "line", "time_range", "evidence", "repair")
    if any(key not in item for key in required):
        raise _InvalidReview("deterministic finding is incomplete")
    if item["severity"] != severity:
        raise _InvalidReview("deterministic finding has wrong severity")
    if not all(isinstance(item[key], str) and item[key].strip() for key in ("code", "dimension", "message", "repair")):
        raise _InvalidReview("deterministic finding has invalid text fields")
    if item["line"] is not None and (
        not isinstance(item["line"], int)
        or isinstance(item["line"], bool)
        or not 1 <= item["line"] <= MAX_DETERMINISTIC_LINE_NUMBER
    ):
        raise _InvalidReview("deterministic finding has invalid line")
    time_range = item["time_range"]
    if time_range is not None and not (
        isinstance(time_range, list)
        and len(time_range) == 2
        and all(_finite_number(value, minimum=0.0) for value in time_range)
        and time_range[0] <= time_range[1] <= estimated_duration
    ):
        raise _InvalidReview("deterministic finding has invalid time range")
    evidence = item["evidence"]
    if not isinstance(evidence, list) or not evidence or not all(
        isinstance(value, str) and value.strip() for value in evidence
    ):
        raise _InvalidReview("deterministic finding has invalid evidence")


def _finite_number(
    value: Any, *, minimum: float = 0.0, maximum: float = MAX_DETERMINISTIC_DURATION_SECONDS
) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        numeric = float(value)
    except (OverflowError, TypeError, ValueError):
        return False
    return math.isfinite(numeric) and minimum <= numeric <= maximum


def _validate_timeline(timeline: list[Any], estimated_duration: float) -> None:
    for item in timeline:
        if not isinstance(item, dict):
            raise _InvalidReview("deterministic timeline item must be an object")
        if (
            not isinstance(item.get("line"), int)
            or isinstance(item["line"], bool)
            or not 1 <= item["line"] <= MAX_DETERMINISTIC_LINE_NUMBER
        ):
            raise _InvalidReview("deterministic timeline item has invalid line")
        for key in ("duration", "start", "end"):
            if not _finite_number(item.get(key), maximum=estimated_duration):
                raise _InvalidReview("deterministic timeline item has invalid timing")
        if item["start"] > item["end"]:
            raise _InvalidReview("deterministic timeline item has reversed timing")
        time_range = item.get("time_range")
        if not (
            isinstance(time_range, list)
            and len(time_range) == 2
            and all(_finite_number(value, maximum=estimated_duration) for value in time_range)
            and time_range[0] <= time_range[1]
        ):
            raise _InvalidReview("deterministic timeline item has invalid time range")
        for key in ("explicit_duration", "spoken_duration"):
            if key in item and not _finite_number(item[key], maximum=estimated_duration):
                raise _InvalidReview("deterministic timeline item has invalid duration")


def _validate_required_beats(deterministic: dict, estimated_duration: float) -> None:
    """Require analyzer-owned beat identities, not reviewer-invented roles."""
    beats = deterministic.get("required_beats")
    timeline = deterministic.get("timeline")
    if not isinstance(beats, list) or not isinstance(timeline, list):
        raise _InvalidReview("deterministic evidence has invalid required beats")
    observable = [item for item in timeline if item.get("type") != "scene"]
    if len(beats) != len(observable):
        raise _InvalidReview("required beats do not cover observable timeline")
    valid_roles = {"opening", "conflict", "payoff", "cliffhanger"}
    for index, (beat, item) in enumerate(zip(beats, observable)):
        if not isinstance(beat, dict):
            raise _InvalidReview("required beat must be an object")
        kind = str(item.get("kind") or item.get("type") or "required")
        expected_id = f"{item.get('line')}:{kind}:{index}"
        if beat.get("id") != expected_id or beat.get("event_index") != index:
            raise _InvalidReview("required beat has invalid identity")
        if beat.get("kind") != kind or beat.get("line") != item.get("line"):
            raise _InvalidReview("required beat does not match timeline event")
        if any(beat.get(key) != item.get(key) for key in ("start", "end", "time_range")):
            raise _InvalidReview("required beat has invalid timing")
        evidence = beat.get("evidence")
        if evidence != [str(item.get("text") or "").strip()] or not evidence[0]:
            raise _InvalidReview("required beat has invalid evidence")
        roles = beat.get("roles")
        if not isinstance(roles, list) or len(roles) != len(set(roles)) or not set(roles) <= valid_roles:
            raise _InvalidReview("required beat has invalid roles")
        if beat.get("required") is not True:
            raise _InvalidReview("required beat is not mandatory")


def _validate_deterministic_report(deterministic: Any, script: str) -> None:
    """Require a current, analyzer-shaped deterministic input at the public boundary."""

    if not isinstance(deterministic, dict):
        raise _InvalidReview("deterministic evidence must be an object")
    if deterministic.get("schema_version") != DETERMINISTIC_SCHEMA_VERSION:
        raise _InvalidReview("deterministic evidence has wrong schema")
    if deterministic.get("fingerprint") != script_fingerprint(script):
        raise _InvalidReview("deterministic evidence has stale fingerprint")
    canonical_required_beats = analyze_episode_script(script).get("required_beats")
    if deterministic.get("required_beats") != canonical_required_beats:
        raise _InvalidReview("required beats differ from server analysis")
    if not isinstance(deterministic.get("timeline"), list):
        raise _InvalidReview("deterministic evidence has invalid timeline")
    duration = deterministic.get("estimated_duration")
    if not _finite_number(duration):
        raise _InvalidReview("deterministic evidence has invalid duration")
    estimated_duration = float(duration)
    if not isinstance(deterministic.get("compliance"), dict):
        raise _InvalidReview("deterministic evidence has invalid compliance")
    scores = deterministic.get("scores")
    if not isinstance(scores, dict) or set(scores) != set(DIMENSION_WEIGHTS):
        raise _InvalidReview("deterministic evidence has invalid scores")
    for item in scores.values():
        if not isinstance(item, dict) or not _finite_number(
            item.get("score"), maximum=100.0
        ):
            raise _InvalidReview("deterministic score is invalid")
        evidence = item.get("evidence")
        if not isinstance(evidence, list) or not all(
            isinstance(value, str) for value in evidence
        ):
            raise _InvalidReview("deterministic score evidence is invalid")
    _validate_timeline(deterministic["timeline"], estimated_duration)
    _validate_required_beats(deterministic, estimated_duration)
    for key, severity in (("blockers", "blocker"), ("warnings", "warning")):
        findings = deterministic.get(key)
        if not isinstance(findings, list):
            raise _InvalidReview("deterministic findings must be lists")
        for finding in findings:
            _validate_deterministic_finding(
                finding, severity=severity, estimated_duration=estimated_duration
            )


def _merge_repair_targets(
    repair_targets: Iterable[dict[str, Any]], blockers: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Blocker repairs are authoritative; all remaining targets are code-unique."""

    blocked_codes = {str(item.get("code") or "") for item in blockers}
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in repair_targets:
        code = str(item.get("code") or "")
        if not code or code in blocked_codes or code in seen:
            continue
        seen.add(code)
        merged.append(item)
    return merged


def _empty_scores(message: str) -> dict[str, dict[str, Any]]:
    return {
        name: {"score": 0.0, "evidence": [message]}
        for name in DIMENSION_WEIGHTS
    }


def _failed_editorial_report(
    code: str,
    *,
    deterministic: dict,
    script: str,
    attempt: int,
    message: str,
) -> dict[str, Any]:
    deterministic_blockers = _trusted_deterministic_findings(
        deterministic, "blockers", severity="blocker"
    )
    deterministic_warnings = _trusted_deterministic_findings(
        deterministic, "warnings", severity="warning"
    )
    failure = _normalize_finding(
        {
            "code": code,
            "message": message,
            "evidence": [message],
            "repair": "重新调用正式 AI 编辑审核",
        },
        severity="blocker",
    )
    return {
        "source": "ai_review",
        "schema_version": EDITORIAL_SCHEMA_VERSION,
        "passed": False,
        "score": 0.0,
        "threshold": PASS_THRESHOLD,
        "scores": _empty_scores(message),
        "blockers": _merge_findings(deterministic_blockers, [failure]),
        "warnings": deterministic_warnings,
        "repair_targets": [
            {"code": code, "instruction": "重新调用正式 AI 编辑审核"}
        ],
        "deterministic": deterministic if isinstance(deterministic, dict) else {},
        "attempt": int(attempt),
        "attempts": [],
        "final_script_fingerprint": script_fingerprint(script),
    }


def _is_provider_fallback(raw: dict[str, Any]) -> bool:
    source = str(raw.get("source") or "").strip().lower()
    status = str(raw.get("status") or "").strip().lower()
    return bool(
        raw.get("fallback")
        or raw.get("provider_fallback")
        or "raw_text" in raw
        or source in {"fallback", "provider_fallback", "local_template"}
        or status in _FALLBACK_STATUSES
    )


def normalize_editorial_review(
    raw: dict,
    *,
    deterministic: dict,
    script: str,
    attempt: int,
) -> dict[str, Any]:
    """Validate AI evidence and compute a fingerprint-bound server score."""

    try:
        _validate_deterministic_report(deterministic, script)
        if not isinstance(raw, dict) or _is_provider_fallback(raw):
            raise _InvalidReview("provider response is not a formal review")
        raw_scores = raw.get("scores")
        if not isinstance(raw_scores, dict) or set(raw_scores) != set(DIMENSION_WEIGHTS):
            raise _InvalidReview("six exact dimensions are required")

        scores: dict[str, dict[str, Any]] = {}
        for name in DIMENSION_WEIGHTS:
            dimension = raw_scores.get(name)
            if not isinstance(dimension, dict):
                raise _InvalidReview("dimension must be an object")
            raw_score = dimension.get("score")
            if (
                not isinstance(raw_score, (int, float))
                or isinstance(raw_score, bool)
                or not math.isfinite(float(raw_score))
            ):
                raise _InvalidReview("dimension score must be finite numeric data")
            score = min(100.0, max(0.0, float(raw_score)))
            scores[name] = {
                "score": score,
                "evidence": _evidence(
                    dimension.get("evidence"), fallback=f"{name} 缺少证据"
                ),
            }

        score = round(
            sum(scores[name]["score"] * weight for name, weight in DIMENSION_WEIGHTS.items()),
            2,
        )
        supplied_total = raw.get("total_score", raw.get("score"))
        if supplied_total is not None:
            if (
                not isinstance(supplied_total, (int, float))
                or isinstance(supplied_total, bool)
                or not math.isfinite(float(supplied_total))
                or abs(float(supplied_total) - score) > 0.01
            ):
                raise _InvalidReview("provider total conflicts with server score")

        for key in ("blockers", "warnings", "repair_targets"):
            if not isinstance(raw.get(key), list):
                raise _InvalidReview(f"{key} must be a list")
        ai_blockers = [
            _normalize_finding(item, severity="blocker") for item in raw["blockers"]
        ]
        ai_warnings = [
            _normalize_finding(item, severity="warning") for item in raw["warnings"]
        ]
        repair_targets = [
            _normalize_repair_target(item) for item in raw["repair_targets"]
        ]
        deterministic_blockers = _trusted_deterministic_findings(
            deterministic, "blockers", severity="blocker"
        )
        deterministic_warnings = _trusted_deterministic_findings(
            deterministic, "warnings", severity="warning"
        )
        blockers = _merge_findings(deterministic_blockers, ai_blockers)
        blocker_codes = {item["code"] for item in blockers}
        warnings = [
            item
            for item in _merge_findings(deterministic_warnings, ai_warnings)
            if item["code"] not in blocker_codes
        ]
        repair_targets = _merge_repair_targets(repair_targets, blockers)
        report = {
            "source": "ai_review",
            "schema_version": EDITORIAL_SCHEMA_VERSION,
            "passed": bool(score >= PASS_THRESHOLD and not blockers),
            "score": score,
            "threshold": PASS_THRESHOLD,
            "scores": scores,
            "blockers": blockers,
            "warnings": warnings,
            "repair_targets": repair_targets,
            "deterministic": deterministic if isinstance(deterministic, dict) else {},
            "attempt": int(attempt),
            "attempts": [],
            "final_script_fingerprint": script_fingerprint(script),
        }
        metadata = raw.get("metadata")
        if isinstance(metadata, dict):
            report["provider_metadata"] = {
                key: _bounded(metadata[key], 120)
                for key in ("provider", "model", "request_id")
                if metadata.get(key)
            }
        return report
    except (TypeError, ValueError, _InvalidReview):
        return _failed_editorial_report(
            "editorial_review_invalid",
            deterministic=deterministic,
            script=script,
            attempt=attempt,
            message="AI 编辑审核结果缺失、畸形或不一致",
        )


__all__ = [
    "DIMENSION_WEIGHTS",
    "PASS_THRESHOLD",
    "normalize_editorial_review",
]
