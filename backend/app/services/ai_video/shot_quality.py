"""Knowledge shot quality: deterministic checks + optional multimodal review."""

from __future__ import annotations

import hashlib
from typing import Any, Optional, Sequence

from pydantic import BaseModel, Field

from ..production.contracts import Domain, FindingSeverity, QualityFinding

DETECTOR_VERSION = "knowledge-shot-quality:v1"

_WEIGHTS = {
    "fact": 0.30,
    "semantic": 0.20,
    "ocr": 0.15,
    "layout": 0.15,
    "visual_change": 0.10,
    "visual_relevance": 0.10,
}


class KnowledgeShotQualityResult(BaseModel):
    score: float
    passed: bool
    findings: list[QualityFinding] = Field(default_factory=list)
    checks: dict[str, float] = Field(default_factory=dict)
    evidence: dict[str, Any] = Field(default_factory=dict)


def _as_mapping(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        return dict(result)
    if hasattr(result, "model_dump"):
        return result.model_dump()
    payload = {}
    for key in ("score", "checks", "issues", "summary"):
        if hasattr(result, key):
            payload[key] = getattr(result, key)
    return payload


def _finding(
    code: str,
    message: str,
    *,
    shot_id: Optional[str] = None,
    severity: FindingSeverity = FindingSeverity.BLOCKING,
) -> QualityFinding:
    return QualityFinding(
        code=code,
        severity=severity,
        domain=Domain.KNOWLEDGE_VIDEO,
        shot_id=shot_id,
        detector=DETECTOR_VERSION,
        message=message,
        blocks_publish=severity == FindingSeverity.BLOCKING,
    )


def _issue_findings(issues: Any, shot_id: Optional[str]) -> list[QualityFinding]:
    out: list[QualityFinding] = []
    for issue in issues or []:
        if isinstance(issue, dict):
            code = str(issue.get("code") or "").strip()
            severity_raw = str(issue.get("severity") or "warning").lower()
            message = str(issue.get("message") or code or "issue")
        else:
            code = str(getattr(issue, "code", "") or "").strip()
            severity_raw = str(getattr(issue, "severity", "warning") or "warning").lower()
            message = str(getattr(issue, "message", code) or code)
        if not code:
            continue
        if severity_raw not in {"info", "warning", "blocking"}:
            severity_raw = "warning"
        out.append(
            _finding(
                code,
                message,
                shot_id=shot_id,
                severity=FindingSeverity(severity_raw),
            )
        )
    return out


def _weighted_score(checks: dict[str, float], fallback: float) -> float:
    present = {k: float(checks[k]) for k in _WEIGHTS if k in checks}
    if not present:
        return float(fallback)
    weight_sum = sum(_WEIGHTS[k] for k in present)
    return round(sum(present[k] * _WEIGHTS[k] for k in present) / weight_sum, 4)


def _deterministic_visual_checks(package: Any, artifact: Any) -> list[QualityFinding]:
    findings: list[QualityFinding] = []
    shot_id = str(getattr(package, "shot_id", None) or getattr(artifact, "shot_id", "") or "") or None
    claims = list(getattr(package, "source_claims", None) or [])
    if not claims:
        findings.append(
            _finding(
                "knowledge.fact.ungrounded",
                "镜头缺少 source_claims，不能发布",
                shot_id=shot_id,
            )
        )

    on_screen = getattr(package, "on_screen_text", "") or ""
    if isinstance(on_screen, list):
        lines = [str(x).strip() for x in on_screen if str(x).strip()]
    else:
        lines = [ln.strip() for ln in str(on_screen).splitlines() if ln.strip()]
    if any(len(line) > 24 for line in lines):
        findings.append(
            _finding(
                "knowledge.layout.text_too_long",
                "屏幕文字超过 24 字",
                shot_id=shot_id,
                severity=FindingSeverity.WARNING,
            )
        )
    if len(lines) > 6:
        findings.append(
            _finding(
                "knowledge.layout.too_many_lines",
                "屏幕文字行数过多",
                shot_id=shot_id,
                severity=FindingSeverity.WARNING,
            )
        )

    # Chart data integrity when visual_type is chart.
    visual_type = str(getattr(package, "visual_type", "") or "")
    params = getattr(artifact, "parameters", None) or {}
    input_data = {}
    if isinstance(params, dict):
        input_data = params.get("input_data") if isinstance(params.get("input_data"), dict) else {}
        if not input_data:
            input_data = params.get("data") if isinstance(params.get("data"), dict) else {}
    data = input_data.get("data") if isinstance(input_data.get("data"), dict) else input_data
    if visual_type == "chart" and isinstance(data, dict):
        series = data.get("series")
        labels = data.get("labels")
        if isinstance(series, list) and isinstance(labels, list) and len(series) != len(labels):
            findings.append(
                _finding(
                    "knowledge.chart.series_length_mismatch",
                    "图表 series 与 labels 长度不一致",
                    shot_id=shot_id,
                )
            )
        unit = str(data.get("unit") or "")
        source_text = " ".join(
            str(getattr(c, "statement", "") or (c.get("statement") if isinstance(c, dict) else ""))
            for c in claims
        )
        if unit and ("%" in source_text or "百分" in source_text) and unit not in {"%", "percent", "百分比"}:
            findings.append(
                _finding(
                    "knowledge.chart.unit_mismatch",
                    "来源是百分比，图表单位不一致",
                    shot_id=shot_id,
                )
            )
    return findings


async def evaluate_knowledge_visual(
    package: Any,
    artifact: Any,
    reviewer: Any = None,
    *,
    expected_ocr_text: str = "",
) -> KnowledgeShotQualityResult:
    """Score a knowledge still with deterministic gates + optional multimodal review."""
    shot_id = str(getattr(package, "shot_id", None) or getattr(artifact, "shot_id", "") or "") or None
    findings = _deterministic_visual_checks(package, artifact)
    checks: dict[str, float] = {
        "fact": 20.0 if not getattr(package, "source_claims", None) else 90.0,
        "semantic": 85.0,
        "ocr": 90.0,
        "layout": 88.0,
        "visual_change": 90.0,
        "visual_relevance": 88.0,
    }
    fallback_score = 80.0

    if reviewer is not None:
        path = getattr(artifact, "path", None) or getattr(artifact, "url", None)
        urls = [str(path)] if path else []
        if not urls:
            findings.append(
                _finding("knowledge.media.missing", "缺少可审核画面", shot_id=shot_id)
            )
        else:
            context = {
                "domain": Domain.KNOWLEDGE_VIDEO.value,
                "shot_id": shot_id,
                "visual_type": getattr(package, "visual_type", None),
                "on_screen_text": getattr(package, "on_screen_text", None),
                "spoken_text": getattr(package, "spoken_text", None),
            }
            rubric = {
                "domain": "knowledge_video",
                "dimensions": {
                    "fact": "fact/source alignment",
                    "semantic": "spoken/screen semantic alignment",
                    "ocr": "exact OCR transcription",
                    "layout": "clipping/overlap/safe regions",
                    "visual_change": "meaningful visual change",
                    "visual_relevance": "image relevance",
                },
            }
            raw = await reviewer.review(urls, rubric, context)
            payload = _as_mapping(raw)
            raw_checks = payload.get("checks") if isinstance(payload.get("checks"), dict) else {}
            for key in _WEIGHTS:
                if key in raw_checks:
                    try:
                        checks[key] = float(raw_checks[key])
                    except (TypeError, ValueError):
                        pass
            # aliases
            if "fact" not in raw_checks and "identity" in raw_checks:
                checks["fact"] = float(raw_checks["identity"])
            findings.extend(_issue_findings(payload.get("issues"), shot_id))
            try:
                fallback_score = float(payload.get("score") or fallback_score)
            except (TypeError, ValueError):
                pass
            # OCR compare in code.
            ocr_from_model = ""
            evidence = payload.get("evidence") if isinstance(payload.get("evidence"), dict) else {}
            if isinstance(evidence, dict):
                ocr_from_model = str(evidence.get("ocr_text") or "")
            expected = expected_ocr_text or str(getattr(package, "on_screen_text", "") or "")
            if isinstance(expected, list):
                expected = " ".join(str(x) for x in expected)
            if expected and ocr_from_model and expected[:8] not in ocr_from_model:
                checks["ocr"] = min(checks.get("ocr", 90.0), 50.0)
                findings.append(
                    _finding(
                        "knowledge.ocr.mismatch",
                        "OCR 文本与期望屏幕文案不一致",
                        shot_id=shot_id,
                        severity=FindingSeverity.WARNING,
                    )
                )

    score = _weighted_score(checks, fallback_score)
    blocking = any(f.blocks_publish or f.severity == FindingSeverity.BLOCKING for f in findings)
    # Force blocking codes
    for f in findings:
        if f.code in {
            "knowledge.chart.unit_mismatch",
            "knowledge.fact.ungrounded",
            "knowledge.media.missing",
            "knowledge.chart.series_length_mismatch",
        }:
            f.severity = FindingSeverity.BLOCKING
            f.blocks_publish = True
            blocking = True
    passed = score >= 80 and not blocking
    return KnowledgeShotQualityResult(
        score=score,
        passed=passed,
        findings=list(findings),
        checks=dict(checks),
        evidence={"detector_version": DETECTOR_VERSION, "media_kind": "image"},
    )


def _frame_fingerprint(path: str) -> str:
    try:
        data = Pathish(path).read_bytes()
        return hashlib.sha256(data).hexdigest()
    except Exception:
        return path


class Pathish:
    def __init__(self, path: str):
        self.path = path

    def read_bytes(self) -> bytes:
        from pathlib import Path

        p = Path(self.path)
        if p.is_file():
            return p.read_bytes()
        return self.path.encode("utf-8")


async def evaluate_knowledge_clip(
    package: Any,
    artifact: Any,
    reviewer: Any = None,
    sampled_frames: Optional[Sequence[str]] = None,
) -> KnowledgeShotQualityResult:
    """Score a knowledge clip; blocking if frames do not change for >6s worth of samples."""
    shot_id = str(getattr(package, "shot_id", None) or getattr(artifact, "shot_id", "") or "") or None
    frames = [str(f) for f in (sampled_frames or []) if str(f).strip()]
    findings: list[QualityFinding] = []
    checks = {
        "fact": 90.0 if getattr(package, "source_claims", None) else 20.0,
        "semantic": 85.0,
        "ocr": 85.0,
        "layout": 85.0,
        "visual_change": 90.0,
        "visual_relevance": 85.0,
    }
    if not getattr(package, "source_claims", None):
        findings.append(
            _finding("knowledge.fact.ungrounded", "clip 缺少 source_claims", shot_id=shot_id)
        )
    if len(frames) >= 2:
        fps = [_frame_fingerprint(f) for f in frames]
        if len(set(fps)) == 1:
            checks["visual_change"] = 10.0
            findings.append(
                _finding(
                    "knowledge.visual.no_change",
                    "采样帧视觉无变化（超过约 6 秒无有效信息变化）",
                    shot_id=shot_id,
                )
            )
    fallback = 80.0
    if reviewer is not None and frames:
        raw = await reviewer.review(
            frames,
            {"domain": "knowledge_video", "media": "clip_frames"},
            {"shot_id": shot_id},
        )
        payload = _as_mapping(raw)
        findings.extend(_issue_findings(payload.get("issues"), shot_id))
        try:
            fallback = float(payload.get("score") or fallback)
        except (TypeError, ValueError):
            pass
        raw_checks = payload.get("checks") if isinstance(payload.get("checks"), dict) else {}
        for key in _WEIGHTS:
            if key in raw_checks:
                try:
                    checks[key] = float(raw_checks[key])
                except (TypeError, ValueError):
                    pass
    score = _weighted_score(checks, fallback)
    blocking = any(f.blocks_publish or f.severity == FindingSeverity.BLOCKING for f in findings)
    return KnowledgeShotQualityResult(
        score=score,
        passed=score >= 80 and not blocking,
        findings=list(findings),
        checks=dict(checks),
        evidence={"detector_version": DETECTOR_VERSION, "media_kind": "clip", "frames": frames},
    )


# Backward-compatible alias used by earlier foundation tests.
def evaluate_knowledge_shot(
    package: Any,
    *,
    ocr_text: str = "",
    chart_ok: bool = True,
    visual_changed: bool = True,
) -> KnowledgeShotQualityResult:
    findings: list[QualityFinding] = []
    checks = {
        "fact": 100.0 if getattr(package, "source_claims", None) else 20.0,
        "semantic": 85.0,
        "ocr": 90.0,
        "layout": 90.0,
        "visual_change": 90.0 if visual_changed else 50.0,
        "visual_relevance": 88.0,
    }
    shot_id = str(getattr(package, "shot_id", "") or "") or None
    if not getattr(package, "source_claims", None):
        findings.append(
            _finding("knowledge.fact.ungrounded", "镜头缺少 source_claims，不能发布", shot_id=shot_id)
        )
    if not chart_ok:
        findings.append(
            _finding("knowledge.chart.invalid", "图表布局或数据不可读", shot_id=shot_id)
        )
        checks["layout"] = 40.0
    if not visual_changed:
        findings.append(
            _finding(
                "knowledge.visual.static",
                "相邻镜头视觉变化不足",
                shot_id=shot_id,
                severity=FindingSeverity.WARNING,
            )
        )
    on_screen = str(getattr(package, "on_screen_text", "") or "")
    if on_screen and ocr_text and on_screen[:8] not in ocr_text:
        checks["ocr"] = 55.0
        findings.append(
            _finding(
                "knowledge.ocr.mismatch",
                "OCR 文本与 on_screen_text 不一致",
                shot_id=shot_id,
                severity=FindingSeverity.WARNING,
            )
        )
    score = sum(checks.values()) / max(len(checks), 1)
    blocking = any(f.blocks_publish for f in findings)
    return KnowledgeShotQualityResult(
        score=round(score, 2),
        passed=score >= 80 and not blocking,
        findings=findings,
        checks=checks,
        evidence={"detector_version": DETECTOR_VERSION},
    )


__all__ = [
    "DETECTOR_VERSION",
    "KnowledgeShotQualityResult",
    "evaluate_knowledge_clip",
    "evaluate_knowledge_shot",
    "evaluate_knowledge_visual",
]
