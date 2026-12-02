"""Agnes Video 2.5 提示词模板的 Pydantic schema。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class AgnesMaterialSchema(BaseModel):
    index: int = Field(ge=1)
    kind: Literal["image", "video", "audio"]
    role: str
    description: str = ""
    is_keyframe_head: bool = False
    is_keyframe_tail: bool = False
    audio_lyrics: str = ""


class AgnesShotSchema(BaseModel):
    start_sec: float = Field(ge=0)
    end_sec: float = Field(gt=0)
    scale: str = "中景"
    camera: str = "固定"
    action: str = ""
    dialogue: str = ""
    dialogue_is_offscreen: bool = False
    continues_from_prev: bool = False
    sound: str = ""
    no_bgm: bool = True

    @field_validator("end_sec")
    @classmethod
    def _end_after_start(cls, v: float, info) -> float:
        start = info.data.get("start_sec")
        if start is not None and v <= start:
            raise ValueError("end_sec 必须大于 start_sec")
        return v


class AgnesPromptRequestSchema(BaseModel):
    mode: Literal["multimodal", "image_to_video", "text_only"] = "multimodal"
    duration_sec: float = Field(default=8.0, gt=0, le=60)
    aspect_ratio: Literal["9:16", "16:9", "1:1"] = "9:16"
    style: str = ""
    is_one_cut: bool = False
    subject: str = ""
    location: str = ""
    event: str = ""
    camera_special: str = ""
    materials: list[AgnesMaterialSchema] = Field(default_factory=list)
    shots: list[AgnesShotSchema] = Field(default_factory=list)
    no_bgm: bool = True
    no_readable_text: bool = False
    no_extra_people: bool = False
    extras: list[str] = Field(default_factory=list)


class AgnesPromptBatchItemSchema(AgnesPromptRequestSchema):
    """批量生成条目（每条独立生成一份提示词）。"""
    label: str = ""  # 给前端分组显示用，例如 shot_1 / shot_2


class AgnesPromptBatchSchema(BaseModel):
    items: list[AgnesPromptBatchItemSchema]


class AgnesPromptResponse(BaseModel):
    prompt: str
    mode: str
    duration_sec: float
    aspect_ratio: str
    fingerprint: str
    word_count: int


class AgnesPromptBatchResponse(BaseModel):
    items: list[AgnesPromptResponse]


class AgnesPresetSchema(BaseModel):
    """DramaForge 业务侧可直接选用的预设。"""
    key: str
    label: str
    style: str
    aspect_ratio: Literal["9:16", "16:9", "1:1"]
    is_one_cut: bool
    no_bgm: bool
    description: str = ""


__all__ = [
    "AgnesMaterialSchema",
    "AgnesShotSchema",
    "AgnesPromptRequestSchema",
    "AgnesPromptBatchItemSchema",
    "AgnesPromptBatchSchema",
    "AgnesPromptResponse",
    "AgnesPromptBatchResponse",
    "AgnesPresetSchema",
]
