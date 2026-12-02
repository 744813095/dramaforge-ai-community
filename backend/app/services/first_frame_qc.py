"""Post-generation quality gate for short-drama first frames.

Runs after the image provider returns and before artifact finalize.
Fail-closed on hard defects (duplicate faces, face drift, wrong aspect)
when a working face embedder is available; degrades to aspect-only checks
when InsightFace is unavailable.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import numpy as np

from .comic.face_compare import FACE_RETRY_THRESHOLD, cosine_similarity
from .face_consistency.bridge import FaceEmbedUnavailable, get_working_embedder

# 9:16 vertical short-drama target (width / height)
TARGET_ASPECT = 9.0 / 16.0
ASPECT_TOLERANCE = 0.10
MAX_QC_RETRIES = 2  # provider retries after first failure → 3 total attempts


@dataclass
class FirstFrameQCResult:
    passed: bool
    flags: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    face_count: Optional[int] = None
    min_similarity: Optional[float] = None
    rewritten_prompt_suffix: str = ""

    @property
    def failure_summary(self) -> str:
        if self.passed:
            return ""
        return "; ".join(self.flags) or "qc_failed"


class FirstFrameQCFailed(RuntimeError):
    """Raised when a first frame fails the quality gate after retries."""

    code = "FIRST_FRAME_QC_FAILED"

    def __init__(self, message: str, *, result: FirstFrameQCResult):
        super().__init__(message)
        self.result = result
        self.details = {
            "flags": list(result.flags),
            "face_count": result.face_count,
            "min_similarity": result.min_similarity,
            **result.details,
        }


def image_aspect_ratio(path: str | Path) -> Optional[float]:
    try:
        from PIL import Image

        with Image.open(path) as im:
            w, h = im.size
        if h <= 0:
            return None
        return float(w) / float(h)
    except Exception:
        return None


def normalize_to_vertical_9_16(path: str | Path) -> bool:
    """Center-crop (or letterbox) a local image to 9:16 in place.

    Returns True when the file was rewritten. Prefer cropping the longer
    dimension so we keep the subject without inventing pixels.
    """
    try:
        from PIL import Image

        src = Path(path)
        with Image.open(src) as im:
            image = im.convert("RGB")
            w, h = image.size
            if w <= 0 or h <= 0:
                return False
            current = w / h
            if abs(current - TARGET_ASPECT) <= ASPECT_TOLERANCE:
                return False
            if current > TARGET_ASPECT:
                # too wide → crop width
                new_w = max(1, int(round(h * TARGET_ASPECT)))
                left = max(0, (w - new_w) // 2)
                image = image.crop((left, 0, left + new_w, h))
            else:
                # too tall → crop height
                new_h = max(1, int(round(w / TARGET_ASPECT)))
                top = max(0, (h - new_h) // 2)
                image = image.crop((0, top, w, top + new_h))
            image.save(src)
        return True
    except Exception:
        return False


# Ignore tiny faces (posters / reflections). Keep faces ≥ this fraction of
# the largest face area, and ≥ this absolute share of the frame.
# The relative bar is the main clone filter (a background/poster face next to
# a closeup subject is far below 35% of the subject's face). The absolute bar
# must stay low: in a wide establishing shot real cast faces occupy only
# ~0.3-0.6% of the frame, so anything above that silently blinds face counting.
_MIN_FACE_AREA_RATIO_OF_LARGEST = 0.35
_MIN_FACE_AREA_OF_IMAGE = 0.0015


def _significant_faces(
    faces: list[dict],
    *,
    image_area: Optional[float] = None,
) -> list[dict]:
    """Drop background/poster faces so closeups aren't false-flagged as clones."""
    if not faces:
        return []
    scored: list[tuple[float, dict]] = []
    for item in faces:
        bbox = item.get("bbox") or []
        if len(bbox) == 4:
            x1, y1, x2, y2 = bbox
            area = max(0.0, float(x2 - x1)) * max(0.0, float(y2 - y1))
        else:
            area = 0.0
        scored.append((area, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    largest = scored[0][0] or 1.0
    kept: list[dict] = []
    for area, item in scored:
        if area < largest * _MIN_FACE_AREA_RATIO_OF_LARGEST:
            continue
        if image_area and image_area > 0 and area < image_area * _MIN_FACE_AREA_OF_IMAGE:
            continue
        kept.append(item)
    return kept or [scored[0][1]]


def _image_area(path: str) -> Optional[float]:
    try:
        from PIL import Image

        with Image.open(path) as im:
            w, h = im.size
        return float(w * h)
    except Exception:
        return None


def _embed_all_faces(path: str) -> tuple[Optional[int], list[np.ndarray]]:
    """Return (face_count, embeddings largest-first).

    Uses the working embedder. When only single-face embed is available,
    face_count is 0/1. Prefer SubprocessFaceAnalyzer when present.
    Tiny background faces are filtered so closeups aren't false-flagged.
    """
    embedder = get_working_embedder()
    if embedder is None:
        return None, []

    analyze = getattr(embedder, "analyze", None)
    if callable(analyze):
        try:
            payload = analyze(path)
        except FaceEmbedUnavailable:
            return None, []
        except Exception:
            return None, []
        if not isinstance(payload, dict):
            return None, []
        status = payload.get("status")
        if status == "no_face":
            return 0, []
        if status != "ready":
            return None, []
        significant = _significant_faces(
            list(payload.get("faces") or []),
            image_area=_image_area(path),
        )
        vecs: list[np.ndarray] = []
        for item in significant:
            raw = item.get("embedding")
            if raw is None:
                continue
            vecs.append(np.asarray(raw, dtype=np.float32).ravel())
        return len(vecs), vecs

    try:
        vec = embedder.embed(path)
    except FaceEmbedUnavailable:
        return None, []
    except Exception:
        return None, []
    if vec is None:
        return 0, []
    return 1, [np.asarray(vec, dtype=np.float32).ravel()]


def _best_match_similarities(
    cast_embeddings: list[np.ndarray],
    face_embeddings: list[np.ndarray],
) -> list[float]:
    """Greedy one-to-one matching; returns similarity per cast member."""
    remaining = list(enumerate(face_embeddings))
    scores: list[float] = []
    for cast_vec in cast_embeddings:
        best_i = -1
        best_sim = -1.0
        for idx, (orig_i, face_vec) in enumerate(remaining):
            sim = cosine_similarity(cast_vec, face_vec)
            if sim > best_sim:
                best_sim = sim
                best_i = idx
        if best_i < 0:
            scores.append(0.0)
            continue
        scores.append(float(best_sim))
        remaining.pop(best_i)
    return scores


def prompt_suffix_for_flags(flags: list[str]) -> str:
    """Deterministic rewrite hints injected on QC retry."""
    parts: list[str] = []
    if "duplicate_character" in flags or "extra_faces" in flags:
        parts.append(
            "CRITICAL: Render each cast member exactly once. "
            "No clones, no twin, no duplicate faces, "
            "no character turnaround sheet, no multi-view contact strip."
        )
    if "missing_face" in flags:
        parts.append(
            "CRITICAL: Every named cast member must be clearly visible with a readable face."
        )
    if "low_face_similarity" in flags or "face_drift" in flags:
        parts.append(
            "CRITICAL: Match the locked cast reference faces exactly — "
            "same age, glasses, hairstyle and facial structure."
        )
    if "wrong_aspect_ratio" in flags:
        parts.append("CRITICAL: Strict vertical 9:16 framing, full body or bust as specified.")
    if "background_pollution" in flags:
        parts.append(
            "CRITICAL: Ignore studio/gray backdrop from reference photos. "
            "Render the described showroom scene only."
        )
    return " ".join(parts)


def evaluate_first_frame_qc(
    image_path: str | Path,
    *,
    expected_face_count: int,
    cast_embeddings: list[np.ndarray] | None = None,
    min_similarity: float | None = None,
    require_face_qc: bool = False,
) -> FirstFrameQCResult:
    """Score one localized first-frame image.

    ``expected_face_count`` is the number of bound cast members (0 for prop-only).
    When face tooling is unavailable and ``require_face_qc`` is False, face checks
    are skipped (aspect still enforced after soft normalize).
    """
    path = Path(image_path)
    flags: list[str] = []
    details: dict[str, Any] = {}

    if not path.is_file():
        return FirstFrameQCResult(
            passed=False,
            flags=["missing_image"],
            details={"path": str(path)},
        )

    # Soft aspect repair first — cheap, no provider round-trip.
    normalize_to_vertical_9_16(path)
    aspect = image_aspect_ratio(path)
    details["aspect_ratio"] = aspect
    if aspect is None:
        flags.append("unreadable_image")
    elif abs(aspect - TARGET_ASPECT) > ASPECT_TOLERANCE:
        flags.append("wrong_aspect_ratio")

    cast_embeddings = list(cast_embeddings or [])
    # Wide multi-cast faces are smaller / more angled — slightly softer bar.
    if min_similarity is None:
        min_similarity = (
            FACE_RETRY_THRESHOLD if expected_face_count <= 1 else max(0.22, FACE_RETRY_THRESHOLD - 0.10)
        )
    face_count, face_vecs = _embed_all_faces(str(path))
    details["face_tooling"] = "available" if face_count is not None else "unavailable"
    details["min_similarity_threshold"] = min_similarity

    if face_count is None:
        if require_face_qc:
            flags.append("face_qc_unavailable")
        # Aspect-only degrade path.
        passed = not flags
        return FirstFrameQCResult(
            passed=passed,
            flags=flags,
            details=details,
            face_count=None,
            min_similarity=None,
            rewritten_prompt_suffix=prompt_suffix_for_flags(flags),
        )

    details["face_count"] = face_count
    expected = max(0, int(expected_face_count))

    if expected == 0:
        # Prop / empty-cast shot: allow 0–1 incidental face, reject crowds/clones.
        if face_count >= 2:
            flags.append("extra_faces")
            flags.append("duplicate_character")
    else:
        if face_count > expected:
            flags.append("extra_faces")
            flags.append("duplicate_character")
        # Wide / multi-cast shots often hide a profile face — allow at most one
        # missing detection. Single-cast closeups must still show their face.
        if face_count == 0:
            flags.append("missing_face")
        elif face_count < expected and expected == 1:
            flags.append("missing_face")
        elif face_count < expected - 1:
            flags.append("missing_face")

        if cast_embeddings and face_vecs:
            sims = _best_match_similarities(cast_embeddings, face_vecs)
            details["per_cast_similarity"] = sims
            # Score only cast members that received a face. Unmatched slots
            # (faces < cast) stay in sims as 0.0 — exclude those from the
            # similarity floor so occlusion isn't double-counted as drift.
            matched_count = min(len(cast_embeddings), len(face_vecs))
            matched = sorted(sims, reverse=True)[:matched_count]
            min_sim = min(matched) if matched else None
            if min_sim is not None and min_sim < min_similarity:
                flags.append("low_face_similarity")
                flags.append("face_drift")
            return FirstFrameQCResult(
                passed=not flags,
                flags=sorted(set(flags)),
                details=details,
                face_count=face_count,
                min_similarity=min_sim,
                rewritten_prompt_suffix=prompt_suffix_for_flags(flags),
            )

    return FirstFrameQCResult(
        passed=not flags,
        flags=sorted(set(flags)),
        details=details,
        face_count=face_count,
        min_similarity=None,
        rewritten_prompt_suffix=prompt_suffix_for_flags(flags),
    )


__all__ = [
    "ASPECT_TOLERANCE",
    "FirstFrameQCFailed",
    "FirstFrameQCResult",
    "MAX_QC_RETRIES",
    "TARGET_ASPECT",
    "evaluate_first_frame_qc",
    "normalize_to_vertical_9_16",
    "prompt_suffix_for_flags",
]
