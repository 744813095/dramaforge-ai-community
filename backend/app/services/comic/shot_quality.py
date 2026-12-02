"""Comic shot detectors on top of shared paid multimodal visual review."""

from __future__ import annotations

from typing import Any, Optional, Sequence

from pydantic import BaseModel, Field

from ..production.contracts import Domain, FindingSeverity, QualityFinding
from .face_compare import compare_images, face_similarity_to_score

DETECTOR_VERSION = "comic-shot-quality:v1"

COMIC_IMAGE_RUBRIC: dict[str, Any] = {
    "domain": "comic",
    "media": "image",
    "dimensions": {
        "identity": "Role face, hairstyle, age feel, and outfit match references",
        "anatomy": "Hands, limbs, proportions, and no catastrophic deformation",
        "composition": "Framing, subject separation, and readable silhouette",
        "intent": "Shot matches the declared story intent and action",
        "style_continuity": "Line, color, and lighting continuity with prior comic style",
        "people_props": "Exact people count and key props without extras/missing items",
    },
    "blocking_rules": [
        "extra or missing person",
        "identity below 65",
        "catastrophic anatomy",
        "face or garment morph",
        "broken key prop",
        "media corruption",
    ],
}

COMIC_CLIP_RUBRIC: dict[str, Any] = {
    **COMIC_IMAGE_RUBRIC,
    "media": "clip_frames",
    "dimensions": {
        **COMIC_IMAGE_RUBRIC["dimensions"],
        "temporal_stability": "Face, outfit, and props remain stable across sampled frames",
    },
}

_IMAGE_WEIGHTS = {
    "identity": 0.30,
    "anatomy": 0.20,
    "composition": 0.15,
    "intent": 0.20,
    "style_continuity": 0.15,
}

_CLIP_WEIGHTS = {
    "identity": 0.25,
    "anatomy": 0.15,
    "composition": 0.10,
    "intent": 0.15,
    "style_continuity": 0.10,
    "temporal_stability": 0.25,
}

_BLOCKING_CODE_MARKERS = (
    "people.extra",
    "people.missing",
    "identity.drift",
    "identity.below",
    "anatomy.catastrophic",
    "anatomy.deform",
    "motion.morph",
    "garment.morph",
    "costume.morph",
    "prop.broken",
    "media.corrupt",
    "media.corruption",
)

_IDENTITY_THRESHOLD = 65.0
_PASS_SCORE = 80.0


class ComicShotQualityResult(BaseModel):
    score: float
    passed: bool
    findings: list[QualityFinding] = Field(default_factory=list)
    notes: list[QualityFinding] = Field(default_factory=list)
    checks: dict[str, float] = Field(default_factory=dict)
    evidence: dict[str, Any] = Field(default_factory=dict)
    quality_report: dict[str, Any] = Field(default_factory=dict)


def _as_mapping(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        return dict(result)
    if hasattr(result, "model_dump"):
        return result.model_dump()
    payload: dict[str, Any] = {}
    for key in (
        "score",
        "checks",
        "issues",
        "summary",
        "provider_config_id",
        "model",
        "request_fingerprint",
        "raw_response_hash",
        "estimated_cost",
    ):
        if hasattr(result, key):
            payload[key] = getattr(result, key)
    return payload


def _check_value(checks: dict[str, Any], *names: str, default: float = 0.0) -> float:
    for name in names:
        if name in checks:
            try:
                value = float(checks[name])
            except (TypeError, ValueError):
                continue
            if value == value:  # not NaN
                return max(0.0, min(100.0, value))
    return default


def _compute_weighted(checks: dict[str, Any], weights: dict[str, float], fallback: float) -> float:
    resolved: dict[str, float] = {}
    for key in weights:
        if key in checks:
            resolved[key] = _check_value(checks, key)
        elif key == "style_continuity" and "style" in checks:
            resolved[key] = _check_value(checks, "style")
    if not resolved:
        return float(fallback)
    weight_sum = sum(weights[k] for k in resolved)
    if weight_sum <= 0:
        return float(fallback)
    score = sum(resolved[k] * weights[k] for k in resolved) / weight_sum
    return round(float(score), 4)


def _issue_to_finding(issue: Any, *, shot_id: Optional[str], detector: str) -> Optional[QualityFinding]:
    if isinstance(issue, dict):
        code = str(issue.get("code") or "").strip()
        severity_raw = str(issue.get("severity") or "warning").strip().lower()
        message = str(issue.get("message") or code or "quality issue").strip()
        evidence = issue.get("evidence") if isinstance(issue.get("evidence"), dict) else {}
        time_range = issue.get("time_range")
    else:
        code = str(getattr(issue, "code", "") or "").strip()
        severity_raw = str(getattr(issue, "severity", "warning") or "warning").strip().lower()
        message = str(getattr(issue, "message", "") or code or "quality issue").strip()
        evidence = getattr(issue, "evidence", None)
        evidence = evidence if isinstance(evidence, dict) else {}
        time_range = getattr(issue, "time_range", None)
    if not code:
        return None
    if severity_raw not in {"info", "warning", "blocking"}:
        severity_raw = "warning"
    severity = FindingSeverity(severity_raw)
    tr = None
    if isinstance(time_range, (list, tuple)) and len(time_range) == 2:
        try:
            tr = (float(time_range[0]), float(time_range[1]))
        except (TypeError, ValueError):
            tr = None
    return QualityFinding(
        code=code,
        severity=severity,
        domain=Domain.COMIC,
        shot_id=shot_id,
        time_range=tr,
        detector=detector,
        message=message,
        evidence=dict(evidence),
        blocks_publish=severity == FindingSeverity.BLOCKING,
    )


def _code_is_blocking_marker(code: str) -> bool:
    lowered = code.lower()
    return any(marker in lowered for marker in _BLOCKING_CODE_MARKERS)


def _apply_blocking_rules(
    findings: list[QualityFinding],
    checks: dict[str, Any],
    *,
    shot_id: Optional[str],
    detector: str,
) -> list[QualityFinding]:
    out = list(findings)
    codes = {f.code for f in out}

    identity = _check_value(checks, "identity", default=100.0)
    if identity < _IDENTITY_THRESHOLD and "comic.identity.below_threshold" not in codes:
        out.append(
            QualityFinding(
                code="comic.identity.below_threshold",
                severity=FindingSeverity.BLOCKING,
                domain=Domain.COMIC,
                shot_id=shot_id,
                detector=detector,
                score=identity,
                threshold=_IDENTITY_THRESHOLD,
                message=f"身份一致性 {identity:.1f} 低于阈值 {_IDENTITY_THRESHOLD:.0f}",
                blocks_publish=True,
            )
        )

    # Promote known severe codes that arrived as non-blocking.
    promoted: list[QualityFinding] = []
    for finding in out:
        if finding.severity != FindingSeverity.BLOCKING and _code_is_blocking_marker(finding.code):
            promoted.append(
                finding.model_copy(
                    update={
                        "severity": FindingSeverity.BLOCKING,
                        "blocks_publish": True,
                    }
                )
            )
        else:
            promoted.append(finding)
    return promoted


def _image_urls_for_artifact(artifact: Any, sampled_frames: Optional[Sequence[str]] = None) -> list[str]:
    if sampled_frames:
        return [str(item) for item in sampled_frames if str(item).strip()]
    path = getattr(artifact, "path", None)
    if isinstance(path, str) and path.strip():
        return [path.strip()]
    url = getattr(artifact, "url", None)
    if isinstance(url, str) and url.strip():
        return [url.strip()]
    refs = getattr(artifact, "reference_assets", None) or []
    return [str(item) for item in refs if isinstance(item, str) and item.strip()][:1]


def _face_evidence(
    package: Any,
    artifact: Any,
    face_embedder: Any,
) -> tuple[Optional[float], list[QualityFinding], list[QualityFinding], str]:
    notes: list[QualityFinding] = []
    findings: list[QualityFinding] = []
    shot_id = str(getattr(package, "shot_id", None) or getattr(artifact, "shot_id", "") or "") or None

    if face_embedder is None:
        notes.append(
            QualityFinding(
                code="comic.face_detector_unavailable",
                severity=FindingSeverity.INFO,
                domain=Domain.COMIC,
                shot_id=shot_id,
                detector=DETECTOR_VERSION,
                message="人脸检测器不可用，仍要求多模态视觉审核",
                blocks_publish=False,
            )
        )
        return None, findings, notes, "unavailable"

    target = None
    urls = _image_urls_for_artifact(artifact)
    if urls:
        target = urls[0]
    refs = list(getattr(package, "reference_assets", None) or [])
    if not refs:
        refs = list(getattr(artifact, "reference_assets", None) or [])
    ref = next((item for item in refs if isinstance(item, str) and item.strip()), None)
    if not target or not ref:
        return None, findings, notes, "available"

    # compare_images expects local filesystem paths; when only storage URLs exist,
    # attempt comparison and tolerate failure as unavailable local media.
    try:
        similarity = compare_images(ref, target, embedder=face_embedder)
    except Exception:
        similarity = None

    if similarity is None:
        return None, findings, notes, "available"

    delta, problem = face_similarity_to_score(similarity)
    if problem:
        severity = (
            FindingSeverity.BLOCKING
            if similarity < 0.35
            else FindingSeverity.WARNING
        )
        findings.append(
            QualityFinding(
                code="comic.identity.face_similarity",
                severity=severity,
                domain=Domain.COMIC,
                shot_id=shot_id,
                detector=DETECTOR_VERSION,
                score=max(0.0, min(100.0, (similarity + 1.0) * 50.0)),
                message=problem,
                evidence={"similarity": similarity, "delta": delta},
                blocks_publish=severity == FindingSeverity.BLOCKING,
            )
        )
    return float(similarity), findings, notes, "available"


async def _evaluate(
    *,
    package: Any,
    artifact: Any,
    reviewer: Any,
    image_urls: list[str],
    rubric: dict[str, Any],
    weights: dict[str, float],
    face_embedder: Any = None,
    media_kind: str,
) -> ComicShotQualityResult:
    shot_id = str(getattr(package, "shot_id", None) or getattr(artifact, "shot_id", "") or "") or None
    context = {
        "domain": Domain.COMIC.value,
        "job_id": getattr(package, "job_id", None),
        "shot_id": shot_id,
        "shot_number": getattr(package, "shot_number", None),
        "intent": getattr(package, "intent", None),
        "visual_type": getattr(package, "visual_type", None),
        "media_kind": media_kind,
        "detector_version": DETECTOR_VERSION,
        "required_capabilities": list(
            getattr(getattr(package, "quality_policy", None), "required_capabilities", None)
            or []
        ),
    }
    raw = await reviewer.review(list(image_urls), dict(rubric), dict(context))
    payload = _as_mapping(raw)
    checks_raw = payload.get("checks") if isinstance(payload.get("checks"), dict) else {}
    checks = {
        str(key): float(value)
        for key, value in checks_raw.items()
        if isinstance(key, str)
        and not isinstance(value, bool)
        and isinstance(value, (int, float))
    }
    fallback_score = payload.get("score", 0)
    try:
        fallback_score_f = float(fallback_score)
    except (TypeError, ValueError):
        fallback_score_f = 0.0
    score = _compute_weighted(checks, weights, fallback_score_f)

    findings: list[QualityFinding] = []
    for issue in payload.get("issues") or []:
        finding = _issue_to_finding(issue, shot_id=shot_id, detector=DETECTOR_VERSION)
        if finding is not None:
            findings.append(finding)

    findings = _apply_blocking_rules(
        findings, checks, shot_id=shot_id, detector=DETECTOR_VERSION
    )

    face_similarity, face_findings, notes, face_status = _face_evidence(
        package, artifact, face_embedder
    )
    findings.extend(face_findings)

    # Blend mild face penalty into score when available.
    if face_similarity is not None and face_similarity < 0.45:
        score = round(min(score, max(0.0, score - 20.0)), 4)
        if face_similarity < 0.35:
            findings = _apply_blocking_rules(
                findings,
                {**checks, "identity": min(_check_value(checks, "identity", default=100.0), 50.0)},
                shot_id=shot_id,
                detector=DETECTOR_VERSION,
            )

    blocking = any(f.blocks_publish or f.severity == FindingSeverity.BLOCKING for f in findings)
    passed = score >= _PASS_SCORE and not blocking

    evidence = {
        "detector_version": DETECTOR_VERSION,
        "media_kind": media_kind,
        "provider_config_id": payload.get("provider_config_id"),
        "model": payload.get("model"),
        "request_fingerprint": payload.get("request_fingerprint"),
        "raw_response_hash": payload.get("raw_response_hash"),
        "estimated_cost": payload.get("estimated_cost"),
        "summary": payload.get("summary"),
        "image_urls": list(image_urls),
        "face_detector": face_status,
        "face_similarity": face_similarity,
        "reviewer_score": fallback_score_f,
        "weighted_score": score,
    }
    quality_report = {
        "detector_version": DETECTOR_VERSION,
        "score": score,
        "passed": passed,
        "checks": dict(checks),
        "findings": [f.model_dump(mode="json") for f in findings],
        "provider_config_id": payload.get("provider_config_id"),
        "model": payload.get("model"),
        "request_fingerprint": payload.get("request_fingerprint"),
        "raw_response_hash": payload.get("raw_response_hash"),
        "estimated_cost": payload.get("estimated_cost"),
        "face_detector": face_status,
        "face_similarity": face_similarity,
    }

    # Best-effort attach for callers that persist the artifact later.
    if hasattr(artifact, "quality_report"):
        try:
            artifact.quality_report = dict(quality_report)
        except Exception:
            pass

    return ComicShotQualityResult(
        score=score,
        passed=passed,
        findings=list(findings),
        notes=list(notes),
        checks=dict(checks),
        evidence=evidence,
        quality_report=quality_report,
    )


async def evaluate_comic_image(
    package: Any,
    artifact: Any,
    reviewer: Any,
    face_embedder: Any = None,
) -> ComicShotQualityResult:
    """Score a comic still with optional face embedding + multimodal review."""
    urls = _image_urls_for_artifact(artifact)
    if not urls:
        finding = QualityFinding(
            code="comic.media.missing",
            severity=FindingSeverity.BLOCKING,
            domain=Domain.COMIC,
            shot_id=str(getattr(package, "shot_id", "") or "") or None,
            detector=DETECTOR_VERSION,
            message="缺少可审核的分镜图片",
            blocks_publish=True,
        )
        return ComicShotQualityResult(
            score=0.0,
            passed=False,
            findings=[finding],
            checks={},
            evidence={"detector_version": DETECTOR_VERSION, "media_kind": "image"},
            quality_report={
                "detector_version": DETECTOR_VERSION,
                "score": 0.0,
                "passed": False,
                "findings": [finding.model_dump(mode="json")],
            },
        )
    return await _evaluate(
        package=package,
        artifact=artifact,
        reviewer=reviewer,
        image_urls=urls,
        rubric=COMIC_IMAGE_RUBRIC,
        weights=_IMAGE_WEIGHTS,
        face_embedder=face_embedder,
        media_kind="image",
    )


async def evaluate_comic_clip(
    package: Any,
    artifact: Any,
    reviewer: Any,
    sampled_frames: Sequence[str],
) -> ComicShotQualityResult:
    """Score a comic clip from first/25/50/75/final style frame samples."""
    frames = [str(item) for item in (sampled_frames or []) if str(item).strip()]
    if not frames:
        finding = QualityFinding(
            code="comic.media.missing",
            severity=FindingSeverity.BLOCKING,
            domain=Domain.COMIC,
            shot_id=str(getattr(package, "shot_id", "") or "") or None,
            detector=DETECTOR_VERSION,
            message="缺少可审核的镜头采样帧",
            blocks_publish=True,
        )
        return ComicShotQualityResult(
            score=0.0,
            passed=False,
            findings=[finding],
            checks={},
            evidence={"detector_version": DETECTOR_VERSION, "media_kind": "clip"},
            quality_report={
                "detector_version": DETECTOR_VERSION,
                "score": 0.0,
                "passed": False,
                "findings": [finding.model_dump(mode="json")],
            },
        )
    return await _evaluate(
        package=package,
        artifact=artifact,
        reviewer=reviewer,
        image_urls=frames,
        rubric=COMIC_CLIP_RUBRIC,
        weights=_CLIP_WEIGHTS,
        face_embedder=None,
        media_kind="clip",
    )


__all__ = [
    "COMIC_CLIP_RUBRIC",
    "COMIC_IMAGE_RUBRIC",
    "DETECTOR_VERSION",
    "ComicShotQualityResult",
    "evaluate_comic_clip",
    "evaluate_comic_image",
]
