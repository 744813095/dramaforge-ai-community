"""漫剧集交付质量分（发布就绪维度）。"""

from __future__ import annotations

import math
from typing import Any, Optional

from ..production.contracts import Domain, FinalMediaReport


def _grade(score: int) -> str:
    if score >= 85:
        return "A"
    if score >= 70:
        return "B"
    if score >= 55:
        return "C"
    return "D"


def comic_delivery_score(quality: dict[str, Any]) -> dict[str, Any]:
    """基于 build_comic_episode_quality 输出计算交付分。"""
    story_payload = quality.get("story_quality")
    story_rhythm = 0.0
    if isinstance(story_payload, dict):
        try:
            story_rhythm = float(story_payload.get("rhythm", 0))
        except (TypeError, ValueError, OverflowError):
            story_rhythm = 0.0
    if not math.isfinite(story_rhythm):
        story_rhythm = 0.0
    story_rhythm = max(0.0, min(100.0, story_rhythm))
    story_blocking = bool(
        isinstance(story_payload, dict)
        and story_payload.get("has_blocking_issues") is True
    )
    # A score from the structural preflight is not publication evidence.  Only
    # a persisted, schema-valid final-media report can unlock A/ready_to_publish.
    report_payload = quality.get("final_media_report")
    if report_payload is None and isinstance(quality.get("quality"), dict):
        report_payload = quality["quality"].get("final_media_report")
    if report_payload is not None:
        try:
            report = (
                report_payload
                if isinstance(report_payload, FinalMediaReport)
                else FinalMediaReport.model_validate(report_payload)
            )
            if report.domain != Domain.COMIC:
                raise ValueError("final media report domain mismatch")
        except Exception:
            report = None
        if report is not None:
            finding_codes = [finding.code for finding in report.findings if finding.blocks_publish]
            notes = ["最终媒体实测报告已校验"]
            notes.extend(f"最终媒体问题：{code}" for code in finding_codes)
            if story_blocking:
                notes.append("故事结构存在发布阻断项")
            return {
                "score": int(report.delivery_score),
                "grade": report.grade,
                "ready_to_publish": bool(report.publishable) and not story_blocking,
                "dimensions": dict(report.dimensions),
                "story_rhythm": story_rhythm,
                "notes": notes,
                "final_media_report": report.model_dump(mode="json"),
            }

    stats = quality.get("stats") or {}
    continuity = quality.get("continuity") or {}
    bible = quality.get("bible") or {}
    providers = quality.get("providers") or {}
    ffmpeg = quality.get("ffmpeg") or {}

    total = int(stats.get("storyboard_count") or 0)
    if total == 0:
        return {
            "score": 0,
            "grade": "D",
            "ready_to_publish": False,
            "dimensions": {"rhythm": story_rhythm},
            "story_rhythm": story_rhythm,
            "notes": ["尚未拆分镜", "缺少最终媒体实测报告"],
        }

    missing = stats.get("missing_image_shots") or []
    image_ratio = (total - len(missing)) / total
    cont_score = int(continuity.get("score") or 0)
    has_export = bool(stats.get("has_exported_video"))
    tts_ok = providers.get("tts", {}).get("configured", False)
    bible_ok = bible.get("configured", False)
    scene_count = int((quality.get("scene_cards") or {}).get("count") or 0)

    storyboard_pts = 100.0 if total >= 8 else round(min(100.0, total / 8.0 * 100.0), 1)
    dims = {
        "storyboard": storyboard_pts,
        "images": round(image_ratio * 100, 1),
        "continuity": float(cont_score),
        "bible": 100.0 if bible_ok else 40.0,
        "scenes": min(100.0, scene_count * 25.0) if scene_count else 50.0,
        "export": 100.0 if has_export else 0.0,
        "audio": 100.0 if tts_ok else 55.0,
        "ffmpeg": 100.0 if ffmpeg.get("subtitles_filter") else 70.0,
        "rhythm": story_rhythm,
    }

    score = int(
        dims["images"] * 0.28
        + dims["continuity"] * 0.22
        + dims["export"] * 0.20
        + dims["bible"] * 0.10
        + dims["storyboard"] * 0.08
        + dims["audio"] * 0.07
        + dims["scenes"] * 0.05
    )
    score = max(0, min(100, score))

    notes: list[str] = []
    report_invalid = report_payload is not None
    if report_invalid:
        notes.append("最终媒体实测报告格式无效")
    else:
        notes.append("缺少最终媒体实测报告")
    if missing:
        notes.append(f"缺图 {len(missing)} 镜")
    if not has_export:
        notes.append("未合成成片")
    if not tts_ok:
        notes.append("未配置 TTS")
    if not bible_ok:
        notes.append("未同步角色圣经")

    # Legacy structural quality can be useful for repair prioritisation, but it
    # must never masquerade as a publish-ready grade.
    score = min(score, 69)
    return {
        "score": score,
        "grade": _grade(score),
        "ready_to_publish": bool(quality.get("ready_to_publish")) and score >= 70,
        "dimensions": dims,
        "story_rhythm": story_rhythm,
        "notes": notes,
    }
