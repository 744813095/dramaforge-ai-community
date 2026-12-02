"""Post-generation face QC for completed shot videos.

The first-frame gate can only see frame zero. Video models still fail
mid-clip: a look-alike "clone" walks in, or the actor's identity drifts
away from the locked cast reference. This module samples frames from a
finished clip and reuses the first-frame face tooling (detection,
significance filtering, embedding similarity) to catch those defects
before the clip is marked video_ready.

Fail-open when face tooling is unavailable, mirroring the first-frame
gate's non-strict mode.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Any, Optional

import numpy as np

from .comic.face_compare import FACE_RETRY_THRESHOLD
from .first_frame_qc import (
    _best_match_similarities,
    _embed_all_faces,
    prompt_suffix_for_flags,
)

SAMPLE_FPS = 2.0
MAX_SAMPLE_FRAMES = 12
MAX_VIDEO_QC_RETRIES = 2
# A single noisy frame (motion blur, detector hiccup) must not fail a clip;
# require extra faces on at least this many sampled frames.
_EXTRA_FACE_MIN_FRAMES = 2
# Video frames are blurrier than stills - soften the similarity bar a bit.
_VIDEO_SIMILARITY_DISCOUNT = 0.05
_VIDEO_SIMILARITY_FLOOR = 0.18


@dataclass
class VideoFaceQCResult:
    passed: bool
    flags: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    sampled_frames: int = 0
    max_face_count: Optional[int] = None
    min_similarity: Optional[float] = None
    rewritten_prompt_suffix: str = ""

    @property
    def failure_summary(self) -> str:
        if self.passed:
            return ""
        return "; ".join(self.flags) or "video_qc_failed"


async def _extract_sample_frames(
    video_path: str | Path,
    out_dir: Path,
    *,
    fps: float = SAMPLE_FPS,
    max_frames: int = MAX_SAMPLE_FRAMES,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("vqc_*.png"):
        try:
            old.unlink()
        except OSError:
            pass
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error",
        "-i", str(video_path),
        "-vf", f"fps={fps}",
        "-frames:v", str(max_frames),
        "-y", str(out_dir / "vqc_%03d.png"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    return sorted(out_dir.glob("vqc_*.png"))


def video_min_similarity(expected_face_count: int) -> float:
    base = (
        FACE_RETRY_THRESHOLD
        if expected_face_count <= 1
        else max(0.22, FACE_RETRY_THRESHOLD - 0.10)
    )
    return max(_VIDEO_SIMILARITY_FLOOR, base - _VIDEO_SIMILARITY_DISCOUNT)


def score_sampled_frames(
    frame_stats: list[dict[str, Any]],
    *,
    expected_face_count: int,
    min_similarity: float,
) -> VideoFaceQCResult:
    """Aggregate per-frame face stats into one clip verdict.

    ``frame_stats`` items: {"face_count": int | None, "similarities": [float]}
    where similarities are the per-cast best-match scores for that frame
    (already one-to-one matched, unmatched cast slots excluded).
    """
    flags: list[str] = []
    details: dict[str, Any] = {
        "expected_face_count": expected_face_count,
        "min_similarity_threshold": min_similarity,
    }
    valid = [s for s in frame_stats if s.get("face_count") is not None]
    details["sampled_frames"] = len(frame_stats)
    details["analyzed_frames"] = len(valid)
    if not valid:
        details["face_tooling"] = "unavailable"
        return VideoFaceQCResult(
            passed=True,
            flags=[],
            details=details,
            sampled_frames=len(frame_stats),
        )
    details["face_tooling"] = "available"
    expected = max(0, int(expected_face_count))
    counts = [int(s["face_count"]) for s in valid]
    details["face_counts"] = counts
    max_count = max(counts)

    extra_limit = expected if expected > 0 else 1
    extra_frames = sum(1 for c in counts if c > extra_limit)
    details["extra_face_frames"] = extra_frames
    if extra_frames >= min(_EXTRA_FACE_MIN_FRAMES, len(valid)):
        flags.append("extra_faces")

    # Actors may legitimately turn away mid-clip; only flag missing when the
    # cast never shows a face in any sampled frame.
    if expected >= 1 and all(c == 0 for c in counts):
        flags.append("missing_face")

    frame_minima: list[float] = []
    for s in valid:
        sims = [float(v) for v in (s.get("similarities") or [])]
        if sims:
            frame_minima.append(min(sims))
    min_sim: Optional[float] = None
    if frame_minima:
        min_sim = min(frame_minima)
        med = median(frame_minima)
        details["frame_min_similarities"] = [round(v, 4) for v in frame_minima]
        details["median_min_similarity"] = round(med, 4)
        # Median over frames: one blurry frame shouldn't fail, sustained
        # identity drift should.
        if med < min_similarity:
            flags.append("low_face_similarity")
            flags.append("face_drift")

    flags = sorted(set(flags))
    suffix = prompt_suffix_for_flags(flags)
    if "extra_faces" in flags:
        suffix = (
            f"{suffix} CRITICAL: no additional person may enter the frame, walk in "
            "from off-screen or appear in the background at any time during the clip."
        ).strip()
    return VideoFaceQCResult(
        passed=not flags,
        flags=flags,
        details=details,
        sampled_frames=len(frame_stats),
        max_face_count=max_count,
        min_similarity=min_sim,
        rewritten_prompt_suffix=suffix,
    )


async def evaluate_video_face_qc(
    video_path: str | Path,
    *,
    expected_face_count: int,
    cast_embeddings: list[np.ndarray] | None = None,
    work_dir: Path,
    min_similarity: float | None = None,
    sample_fps: float = SAMPLE_FPS,
    max_frames: int = MAX_SAMPLE_FRAMES,
) -> VideoFaceQCResult:
    """Sample frames from a clip and score cast presence/identity."""
    frames = await _extract_sample_frames(
        video_path, work_dir, fps=sample_fps, max_frames=max_frames
    )
    if not frames:
        return VideoFaceQCResult(
            passed=True,
            flags=[],
            details={"warning": "no_frames_extracted", "video": str(video_path)},
            sampled_frames=0,
        )

    cast = list(cast_embeddings or [])
    if min_similarity is None:
        min_similarity = video_min_similarity(expected_face_count)

    frame_stats: list[dict[str, Any]] = []
    for frame in frames:
        face_count, face_vecs = await asyncio.to_thread(_embed_all_faces, str(frame))
        sims: list[float] = []
        if face_count is not None and cast and face_vecs:
            all_sims = _best_match_similarities(cast, face_vecs)
            matched_count = min(len(cast), len(face_vecs))
            sims = sorted(all_sims, reverse=True)[:matched_count]
        frame_stats.append({"face_count": face_count, "similarities": sims})

    return score_sampled_frames(
        frame_stats,
        expected_face_count=expected_face_count,
        min_similarity=min_similarity,
    )


__all__ = [
    "MAX_SAMPLE_FRAMES",
    "MAX_VIDEO_QC_RETRIES",
    "SAMPLE_FPS",
    "VideoFaceQCResult",
    "evaluate_video_face_qc",
    "score_sampled_frames",
    "video_min_similarity",
]
