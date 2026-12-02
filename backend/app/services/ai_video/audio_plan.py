"""Premium TTS + strict publish audio intent for knowledge videos."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class KnowledgeAudioLine(BaseModel):
    segment_id: str = ""
    text: str
    claim_ids: list[str] = Field(default_factory=list)
    planned_duration: float = 0.0
    driven_duration: float = 0.0


class KnowledgeAudioPlan(BaseModel):
    voice_id: str = "host-default"
    require_premium_tts: bool = True
    require_real_bgm: bool = True
    allow_local_tts: bool = False
    ducking_db: float = -10.0
    lines: list[KnowledgeAudioLine] = Field(default_factory=list)

    def apply_tts_duration(self, segment_id: str, duration: float) -> float:
        """Drive shot timing from measured TTS duration (not planned duration)."""
        measured = max(0.0, float(duration or 0.0))
        for line in self.lines:
            if line.segment_id == segment_id or (not segment_id and line.text):
                line.driven_duration = max(line.planned_duration, measured)
                return line.driven_duration
        return measured


def build_knowledge_audio_plan(
    narration_lines: list[Any],
    *,
    voice_id: str = "host-default",
    publish_profile: str = "publish",
    voice_config: Optional[dict[str, Any]] = None,
) -> KnowledgeAudioPlan:
    """Build publish/preview audio policy from script lines or grounded segments."""
    cfg = voice_config or {}
    lines: list[KnowledgeAudioLine] = []
    for index, raw in enumerate(narration_lines or []):
        if isinstance(raw, dict):
            text = str(raw.get("text") or raw.get("narration") or "").strip()
            segment_id = str(raw.get("segment_id") or raw.get("shot_id") or f"line-{index + 1}")
            claim_ids = [str(x) for x in (raw.get("claim_ids") or [])]
            planned = float(raw.get("planned_duration") or raw.get("duration") or 0.0)
        else:
            text = str(raw or "").strip()
            segment_id = f"line-{index + 1}"
            claim_ids = []
            planned = 0.0
        if not text:
            continue
        lines.append(
            KnowledgeAudioLine(
                segment_id=segment_id,
                text=text,
                claim_ids=claim_ids,
                planned_duration=planned,
            )
        )
    publish = publish_profile == "publish"
    return KnowledgeAudioPlan(
        voice_id=str(cfg.get("voice_id") or voice_id or "host-default"),
        require_premium_tts=publish,
        require_real_bgm=publish and bool(cfg.get("include_bgm", True)),
        allow_local_tts=not publish,
        ducking_db=float(cfg.get("ducking_db") or -10.0),
        lines=lines,
    )


def assert_publish_tts_provider(provider: Any, plan: KnowledgeAudioPlan) -> None:
    """Publish mode rejects missing TTS and local-only say fallback when require_premium_tts."""
    from ..media.publish_composer import PublishComposeError

    if not plan.require_premium_tts:
        return
    if provider is None:
        raise PublishComposeError("audio.missing", "发布模式需要已配置的 TTS 服务")
    name = type(provider).__name__.lower()
    # Local offline providers are preview-only under strict premium policy.
    if plan.require_premium_tts and ("local" in name or "say" in name):
        raise PublishComposeError(
            "audio.missing",
            "发布模式不能使用本机离线语音，请配置云端 TTS",
        )


__all__ = [
    "KnowledgeAudioLine",
    "KnowledgeAudioPlan",
    "assert_publish_tts_provider",
    "build_knowledge_audio_plan",
]
