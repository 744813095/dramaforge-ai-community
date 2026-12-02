"""Hard gates for the media file that is actually selected for publication.

The gate intentionally derives every decision from probe values.  Flags such as
``within_target`` in a caller supplied payload are useful diagnostics, but are
not trusted as evidence by themselves.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..production.contracts import (
    CaptionEvidence,
    Domain,
    FinalMediaReport,
    FindingSeverity,
    QualityFinding,
)
from .media_probe import probe_final_media


DETECTOR_VERSION = "final_media_gate:v1"
CAPTION_COVERAGE_TARGET = 0.95
TARGET_LUFS = -16.0
LUFS_TOLERANCE = 1.5
TARGET_TRUE_PEAK = -1.5

_VIDEO_CODES = {
    "video.resolution",
    "video.codec",
    "video.fps",
    "video.pixel_format",
    "video.black_frame",
    "video.freeze",
    "artifact.stale",
}
_AUDIO_CODES = {
    "audio.missing",
    "audio.codec",
    "audio.sample_rate",
    "audio.channels",
    "audio.loudness",
    "audio.true_peak",
    "audio.opening_silence",
    "audio.continuous_silence",
}

_REQUIRED_HARD_GATES = {
    "video_stream",
    "audio_stream",
    "metadata",
    "loudness",
    "opening_silence",
    "unintended_silence",
    "black_frames",
    "frozen_frames",
}
_HARD_GATE_FINDING_CODES = {
    "video_stream": "video.resolution",
    "audio_stream": "audio.missing",
    "metadata": "video.resolution",
    "loudness": "audio.loudness",
    "opening_silence": "audio.opening_silence",
    "unintended_silence": "audio.continuous_silence",
    "black_frames": "video.black_frame",
    "frozen_frames": "video.freeze",
}


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _integer(value: Any) -> Optional[int]:
    number = _finite(value)
    if number is None or not number.is_integer():
        return None
    return int(number)


def _domain(value: Any) -> Domain:
    if isinstance(value, Domain):
        return value
    try:
        return Domain(str(value))
    except (TypeError, ValueError):
        raise ValueError("unsupported production domain") from None


def _score(value: Any) -> float:
    number = _finite(value)
    if number is None:
        return 0.0
    return round(max(0.0, min(100.0, number)), 1)


def _intervals(media: Dict[str, Any], key: str) -> List[Tuple[float, float, float]]:
    output: List[Tuple[float, float, float]] = []
    raw = media.get(key)
    if not isinstance(raw, list):
        return output
    for item in raw:
        if not isinstance(item, dict):
            continue
        start = _finite(item.get("start"))
        end = _finite(item.get("end"))
        duration = _finite(item.get("duration"))
        if duration is None and start is not None and end is not None:
            duration = end - start
        if duration is None or duration < 0:
            continue
        if start is None:
            start = max(0.0, (end or duration) - duration)
        if end is None:
            end = start + duration
        if end < start:
            continue
        output.append((start, end, duration))
    return output


def _finding(
    code: str,
    domain: Domain,
    message: str,
    *,
    evidence: Optional[Dict[str, Any]] = None,
    threshold: Optional[float] = None,
    time_range: Optional[Tuple[float, float]] = None,
) -> QualityFinding:
    return QualityFinding(
        code=code,
        severity=FindingSeverity.BLOCKING,
        domain=domain,
        time_range=time_range,
        detector=DETECTOR_VERSION,
        threshold=threshold,
        message=message,
        evidence=evidence or {},
        blocks_publish=True,
    )


def _add_once(findings: List[QualityFinding], finding: QualityFinding) -> None:
    if not any(item.code == finding.code for item in findings):
        findings.append(finding)


def _caption_evidence(value: Any) -> CaptionEvidence:
    if isinstance(value, CaptionEvidence):
        return value
    return CaptionEvidence.model_validate(value)


def _probe_error_tokens(value: Any) -> List[str]:
    """Normalise the probe error field without trusting arbitrary values."""
    if value in (None, ""):
        return []
    if not isinstance(value, str):
        return ["<invalid_probe_error>"]
    tokens = [token.strip() for token in value.split(",") if token.strip()]
    return tokens or ["<invalid_probe_error>"]


async def evaluate_final_media(
    job_id: str,
    artifact_version_id: str,
    domain: Any,
    path: Path,
    captions: CaptionEvidence,
    domain_scores: Dict[str, Any],
    stale: bool = False,
    expected_size: Optional[tuple[int, int]] = None,
) -> FinalMediaReport:
    """Probe *path*, apply hard gates, and return a deterministic report."""
    domain_value = _domain(domain)
    caption_value = _caption_evidence(captions)
    media = await probe_final_media(Path(path))
    if not isinstance(media, dict):
        media = {}

    findings: List[QualityFinding] = []
    expected_size = expected_size or ((1080, 1920) if domain_value == Domain.COMIC else (1920, 1080))
    observed_width = _integer(media.get("width"))
    observed_height = _integer(media.get("height"))
    if (observed_width, observed_height) != expected_size:
        _add_once(
            findings,
            _finding(
                "video.resolution",
                domain_value,
                "成片分辨率不符合发布规格",
                evidence={"observed": [observed_width, observed_height], "expected": list(expected_size)},
            ),
        )

    codec = media.get("video_codec")
    if not isinstance(codec, str) or codec.lower() != "h264":
        _add_once(
            findings,
            _finding("video.codec", domain_value, "视频编码必须为 H.264", evidence={"observed": codec, "expected": "h264"}),
        )

    fps = _finite(media.get("fps"))
    if fps is None or not 24.0 <= fps <= 30.0:
        _add_once(
            findings,
            _finding("video.fps", domain_value, "视频帧率必须在 24–30 fps", evidence={"observed": fps, "expected": "24-30"}),
        )

    pixel_format = media.get("pixel_format")
    if not isinstance(pixel_format, str) or pixel_format.lower() != "yuv420p":
        _add_once(
            findings,
            _finding("video.pixel_format", domain_value, "视频像素格式必须为 yuv420p", evidence={"observed": pixel_format, "expected": "yuv420p"}),
        )

    audio_values = (media.get("audio_codec"), media.get("sample_rate"), media.get("channels"))
    audio_missing = all(value in (None, "") for value in audio_values)
    if audio_missing:
        _add_once(
            findings,
            _finding("audio.missing", domain_value, "成片缺少可用音轨", evidence={"audio_stream": False}),
        )
    else:
        audio_codec = media.get("audio_codec")
        if not isinstance(audio_codec, str) or audio_codec.lower() != "aac":
            _add_once(
                findings,
                _finding("audio.codec", domain_value, "音频编码必须为 AAC", evidence={"observed": audio_codec, "expected": "aac"}),
            )
        sample_rate = _integer(media.get("sample_rate"))
        if sample_rate != 48000:
            _add_once(
                findings,
                _finding("audio.sample_rate", domain_value, "采样率必须为 48 kHz", evidence={"observed": sample_rate, "expected": 48000}),
            )
        channels = _integer(media.get("channels"))
        if channels != 2:
            _add_once(
                findings,
                _finding("audio.channels", domain_value, "音频必须为双声道", evidence={"observed": channels, "expected": 2}),
            )

        integrated = _finite(media.get("integrated_lufs"))
        if integrated is None or abs(integrated - TARGET_LUFS) > LUFS_TOLERANCE:
            _add_once(
                findings,
                _finding(
                    "audio.loudness",
                    domain_value,
                    "综合响度必须为 -16 LUFS ±1.5",
                    evidence={"observed": integrated, "expected": TARGET_LUFS, "tolerance": LUFS_TOLERANCE},
                    threshold=LUFS_TOLERANCE,
                ),
            )
        true_peak = _finite(media.get("true_peak_db"))
        if true_peak is None or true_peak > TARGET_TRUE_PEAK:
            _add_once(
                findings,
                _finding(
                    "audio.true_peak",
                    domain_value,
                    "真实峰值不得高于 -1.5 dBTP",
                    evidence={"observed": true_peak, "expected_max": TARGET_TRUE_PEAK},
                    threshold=TARGET_TRUE_PEAK,
                ),
            )

        silence = _intervals(media, "silence_intervals")
        opening_from_intervals = max(
            (duration for start, _end, duration in silence if start <= 0.1),
            default=0.0,
        )
        opening = max(opening_from_intervals, _finite(media.get("opening_silence")) or 0.0)
        if opening > 0.8:
            _add_once(
                findings,
                _finding(
                    "audio.opening_silence",
                    domain_value,
                    "开头静音不得超过 0.8 秒",
                    evidence={"observed": round(opening, 3), "expected_max": 0.8},
                    threshold=0.8,
                    time_range=(0.0, opening),
                ),
            )
        longest = max(
            [duration for _start, _end, duration in silence]
            + [_finite(media.get("longest_unintended_silence")) or 0.0]
        )
        if longest > 1.2:
            _add_once(
                findings,
                _finding(
                    "audio.continuous_silence",
                    domain_value,
                    "连续静音不得超过 1.2 秒",
                    evidence={"observed": round(longest, 3), "expected_max": 1.2},
                    threshold=1.2,
                ),
            )

    for start, end, duration in _intervals(media, "black_intervals"):
        if duration >= 0.2:
            _add_once(
                findings,
                _finding(
                    "video.black_frame",
                    domain_value,
                    "成片包含持续黑帧",
                    evidence={"duration": round(duration, 3)},
                    threshold=0.2,
                    time_range=(round(start, 3), round(end, 3)),
                ),
            )
            break
    for start, end, duration in _intervals(media, "freeze_intervals"):
        if duration >= 1.0:
            _add_once(
                findings,
                _finding(
                    "video.freeze",
                    domain_value,
                    "成片包含持续冻结画面",
                    evidence={"duration": round(duration, 3)},
                    threshold=1.0,
                    time_range=(round(start, 3), round(end, 3)),
                ),
            )
            break

    if not caption_value.burned:
        _add_once(findings, _finding("caption.not_burned", domain_value, "字幕未烧录到最终媒体"))
    if caption_value.coverage < CAPTION_COVERAGE_TARGET:
        _add_once(
            findings,
            _finding(
                "caption.coverage",
                domain_value,
                "字幕覆盖率不足",
                evidence={"observed": caption_value.coverage, "expected_min": CAPTION_COVERAGE_TARGET},
                threshold=CAPTION_COVERAGE_TARGET,
            ),
        )
    if not caption_value.safe_region_ok:
        _add_once(findings, _finding("caption.safe_region", domain_value, "字幕超出安全区域"))

    if stale:
        _add_once(findings, _finding("artifact.stale", domain_value, "成片依赖已过期，禁止发布"))

    # Probe status and gate flags are also evidence.  A caller cannot turn a
    # failed/partial probe into a clean report simply by copying the parsed
    # metadata fields into a forged payload.
    probe_error_tokens = _probe_error_tokens(media.get("probe_error"))
    probe_error = ",".join(probe_error_tokens)
    status = media.get("measurement_status")
    incomplete = status != "complete" or bool(probe_error) or media.get("within_target") is not True
    hard_gates = media.get("hard_gates")
    probe_error_findings_start = len(findings)
    if incomplete:
        if audio_missing:
            _add_once(findings, _finding("audio.missing", domain_value, "音频探测未完成或缺少音轨"))
        elif "loudness" in probe_error or "audio" in probe_error or status != "complete":
            _add_once(findings, _finding("audio.loudness", domain_value, "音频响度探测未完成"))
        if "silence" in probe_error:
            _add_once(findings, _finding("audio.opening_silence", domain_value, "静音探测未完成"))
            _add_once(findings, _finding("audio.continuous_silence", domain_value, "连续静音探测未完成"))
        if "visual" in probe_error or "freeze" in probe_error or "black" in probe_error:
            _add_once(findings, _finding("video.black_frame", domain_value, "黑帧探测未完成"))
            _add_once(findings, _finding("video.freeze", domain_value, "冻结探测未完成"))
        if not probe_error and status != "complete":
            _add_once(findings, _finding("video.freeze", domain_value, "成片探测未完成"))
        if not probe_error and status == "complete" and media.get("within_target") is not True:
            _add_once(findings, _finding("audio.loudness", domain_value, "媒体探测未通过响度硬门禁"))
            _add_once(findings, _finding("video.freeze", domain_value, "媒体探测未通过画面硬门禁"))

    # Preserve the specific mappings above, but never let a non-empty probe
    # error disappear merely because its token is unfamiliar to this gate.
    # If the error did not already produce a blocking probe finding, add the
    # stable generic video.freeze finding so the report remains fail-closed.
    if probe_error_tokens and len(findings) == probe_error_findings_start:
        _add_once(
            findings,
            _finding(
                "video.freeze",
                domain_value,
                "媒体探测返回错误",
                evidence={"probe_error": probe_error},
            ),
        )
    if not isinstance(hard_gates, dict):
        _add_once(findings, _finding("video.freeze", domain_value, "媒体硬门禁证据缺失"))
    else:
        missing_hard_gates = _REQUIRED_HARD_GATES.difference(hard_gates)
        unknown_hard_gates = set(hard_gates).difference(_REQUIRED_HARD_GATES)
        if missing_hard_gates or unknown_hard_gates:
            _add_once(findings, _finding("video.freeze", domain_value, "媒体硬门禁证据不完整"))
        for gate_name, finding_code in _HARD_GATE_FINDING_CODES.items():
            if hard_gates.get(gate_name) is not True:
                _add_once(
                    findings,
                    _finding(
                        finding_code,
                        domain_value,
                        "媒体硬门禁未通过或证据未知",
                        evidence={"gate": gate_name, "observed": hard_gates.get(gate_name)},
                    ),
                )

    media_codes = {item.code for item in findings if item.code in _VIDEO_CODES or item.code in _AUDIO_CODES}
    caption_codes = {"caption.not_burned", "caption.coverage", "caption.safe_region"}
    final_media_score = 100.0 if not media_codes else 0.0
    caption_score = 100.0 if not (caption_codes & {item.code for item in findings}) else 0.0
    dimensions = {
        "final_media": final_media_score,
        "caption_sync": caption_score,
        "visual": _score((domain_scores or {}).get("visual")),
        "domain": _score((domain_scores or {}).get("domain")),
        "rhythm": _score((domain_scores or {}).get("rhythm")),
        "completeness": _score((domain_scores or {}).get("completeness")),
    }
    delivery_score = int(
        round(
            dimensions["final_media"] * 0.25
            + dimensions["caption_sync"] * 0.15
            + dimensions["visual"] * 0.20
            + dimensions["domain"] * 0.20
            + dimensions["rhythm"] * 0.10
            + dimensions["completeness"] * 0.10
        )
    )
    hard_gates_passed = not any(item.blocks_publish for item in findings)
    return FinalMediaReport(
        job_id=str(job_id),
        artifact_version_id=str(artifact_version_id),
        domain=domain_value,
        media=media,
        captions=caption_value,
        findings=findings,
        dimensions=dimensions,
        delivery_score=max(0, min(100, delivery_score)),
        grade=("A" if delivery_score >= 85 else "B" if delivery_score >= 70 else "C" if delivery_score >= 55 else "D"),
        hard_gates_passed=hard_gates_passed,
        publishable=False,
        detector_versions={"media_probe": "v1", "final_gate": "v1"},
    )


__all__ = ["evaluate_final_media"]
