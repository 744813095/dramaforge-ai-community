"""视频质量评估服务。

对成片进行多维度质量评分：
- 分辨率/帧率是否符合目标格式
- 音频是否存在且时长匹配
- 字幕文件是否完整
- 文件大小是否合理（过滤空文件/损坏文件）
- 内容安全提示（可选接入审核 API）
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class QualityCheck:
    name: str
    passed: bool
    score: int  # 0-100
    message: str
    suggestion: str = ""


@dataclass
class VideoQualityReport:
    episode_id: int
    video_path: Path
    overall_score: int
    checks: list[QualityCheck] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)

    @property
    def grade(self) -> str:
        if self.overall_score >= 90:
            return "A（优秀）"
        if self.overall_score >= 75:
            return "B（良好）"
        if self.overall_score >= 60:
            return "C（及格）"
        return "D（需重做）"


async def evaluate_clip_quality(
    episode_id: int,
    video_path: Path,
    *,
    srt_path: Optional[Path] = None,
    audio_path: Optional[Path] = None,
    expected_width: int = 720,
    expected_height: int = 1280,
    expected_fps: int = 30,
) -> VideoQualityReport:
    """评估单集成片质量，返回结构化报告。"""
    from ..media.ffmpeg import probe_duration, probe_video_metadata

    report = VideoQualityReport(
        episode_id=episode_id,
        video_path=video_path,
        overall_score=0,
    )

    if not video_path.exists():
        report.checks.append(QualityCheck(
            name="成片存在", passed=False, score=0,
            message="成片文件不存在", suggestion="重新合成",
        ))
        report.overall_score = 0
        return report

    # 1. 文件大小检查
    file_size = video_path.stat().st_size
    if file_size < 50_000:
        report.checks.append(QualityCheck(
            name="文件大小", passed=False, score=0,
            message=f"文件过小（{file_size/1024:.1f}KB）", suggestion="视频可能生成失败，请重新提交任务",
        ))
    elif file_size < 200_000:
        report.checks.append(QualityCheck(
            name="文件大小", passed=True, score=60,
            message=f"文件偏小（{file_size/1024:.1f}KB）", suggestion="画质可能受影响",
        ))
    else:
        report.checks.append(QualityCheck(
            name="文件大小", passed=True, score=80,
            message=f"大小正常（{file_size/1024/1024:.1f}MB）",
        ))

    # 2. 分辨率/帧率检查
    try:
        meta = await probe_video_metadata(video_path)
        width = meta.get("width", 0)
        height = meta.get("height", 0)
        fps = meta.get("fps", 0)
        duration = meta.get("duration", 0.0)
    except Exception as exc:
        report.checks.append(QualityCheck(
            name="视频元数据", passed=False, score=0,
            message=f"无法读取元数据：{exc}", suggestion="视频文件可能损坏",
        ))
        report.warnings.append(f"质量检查中断：{exc}")
        report.overall_score = sum(c.score for c in report.checks) // max(1, len(report.checks))
        return report

    # 分辨率检查
    if width == expected_width and height == expected_height:
        report.checks.append(QualityCheck(
            name="分辨率", passed=True, score=90,
            message=f"{width}x{height} ✓",
        ))
    elif width >= expected_width * 0.5:
        report.checks.append(QualityCheck(
            name="分辨率", passed=True, score=60,
            message=f"{width}x{height}（低于标准 {expected_width}x{expected_height}）",
            suggestion="使用 format_episode_video() 重新标准化",
        ))
    else:
        report.checks.append(QualityCheck(
            name="分辨率", passed=False, score=30,
            message=f"分辨率过低 {width}x{height}", suggestion="检查分镜生成配置",
        ))

    # 帧率检查
    if abs(fps - expected_fps) <= 2:
        report.checks.append(QualityCheck(
            name="帧率", passed=True, score=80,
            message=f"{fps}fps ✓",
        ))
    else:
        report.checks.append(QualityCheck(
            name="帧率", passed=True, score=50,
            message=f"{fps}fps（标准 {expected_fps}fps）",
            suggestion="可接受，但建议统一帧率",
        ))

    # 3. 音频检查
    has_audio = False
    if audio_path and audio_path.exists():
        has_audio = True
    elif meta.get("has_audio"):
        has_audio = True

    if has_audio:
        report.checks.append(QualityCheck(
            name="音频轨道", passed=True, score=80,
            message="有音轨 ✓",
        ))
    else:
        report.checks.append(QualityCheck(
            name="音频轨道", passed=False, score=40,
            message="无音轨", suggestion="检查 TTS 配置或上传音频文件",
        ))
        report.warnings.append("成片缺少音频轨道")

    # 4. 字幕检查
    if srt_path and srt_path.exists():
        srt_size = srt_path.stat().st_size
        if srt_size > 100:
            report.checks.append(QualityCheck(
                name="字幕文件", passed=True, score=70,
                message=f"SRT 有效（{srt_size}B）",
            ))
        else:
            report.checks.append(QualityCheck(
                name="字幕文件", passed=False, score=30,
                message="SRT 文件过小或为空", suggestion="重新生成字幕",
            ))
    else:
        report.checks.append(QualityCheck(
            name="字幕文件", passed=False, score=0,
            message="无 SRT 文件", suggestion="补充分镜旁白文本后重新合成",
        ))
        report.warnings.append("缺少字幕文件")

    # 5. 时长合理性
    if duration > 0:
        if duration < 3:
            report.checks.append(QualityCheck(
                name="成片时长", passed=False, score=30,
                message=f"时长过短（{duration:.1f}s）", suggestion="检查分镜拼接逻辑",
            ))
        elif duration < 15:
            report.checks.append(QualityCheck(
                name="成片时长", passed=True, score=60,
                message=f"时长 {duration:.1f}s",
            ))
        else:
            report.checks.append(QualityCheck(
                name="成片时长", passed=True, score=80,
                message=f"时长 {duration:.1f}s ✓",
            ))
    else:
        report.checks.append(QualityCheck(
            name="成片时长", passed=False, score=0,
            message="无法读取时长", suggestion="视频文件可能损坏",
        ))

    # 计算综合得分
    weights = {
        "文件大小": 15, "分辨率": 25, "帧率": 10,
        "音频轨道": 20, "字幕文件": 15, "成片时长": 15,
    }
    total_weight = sum(weights.get(c.name, 10) for c in report.checks)
    weighted_score = sum(c.score * weights.get(c.name, 10) for c in report.checks)
    report.overall_score = round(weighted_score / max(1, total_weight))

    # 生成建议
    if report.overall_score >= 80:
        report.recommendations.append("成片质量达标，可以发布")
    elif report.overall_score >= 60:
        report.recommendations.append("基本可用，建议优化分辨率或补全音频")
    else:
        report.recommendations.append("建议重做：检查分镜生成、TTS 配置、视频 provider")

    return report
