"""Content planning helpers for daily AI knowledge videos."""

from __future__ import annotations

import json
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from .speech import humanize_host_narration


VIDEO_TYPES = ("AI 新技术解读", "AI 工具教程", "AI 概念介绍")
DEFAULT_AUDIENCE = "AI 工具使用者 / 内容创作者"
DEFAULT_TONE = "自然口播：清楚、具体、短句、有停顿，不要套话"
PAGE_TRANSITIONS = ("fade", "slideleft", "slideright", "smoothleft", "wipeleft")
DEFAULT_PAGE_TRANSITION = "fade"
MAX_BULLETS = 3


class AiVideoStartRequest(BaseModel):
    """16:9 AI knowledge video request (recipe + optional approved draft)."""

    video_type: Literal["AI 新技术解读", "AI 工具教程", "AI 概念介绍"] = "AI 新技术解读"
    keyword: str = ""
    audience: str = DEFAULT_AUDIENCE
    tone: str = DEFAULT_TONE
    duration_seconds: int = Field(default=90, ge=60, le=180)
    width: int = Field(default=1920, ge=1280, le=3840)
    height: int = Field(default=1080, ge=720, le=2160)
    burn_subtitles: bool = True
    include_bgm: bool = True
    # When provided, production skips regenerating these stages.
    topic: Optional[dict[str, Any]] = None
    script: Optional[str] = None
    shots: Optional[list[dict[str, Any]]] = None
    text_config_id: Optional[int] = None
    source_urls: list[str] = Field(default_factory=list, max_length=20)
    research_mode: Literal["automatic", "provided_sources"] = "automatic"
    publish_profile: Literal["preview", "publish"] = "publish"

    @model_validator(mode="after")
    def force_horizontal_format(self):
        if self.width * 9 != self.height * 16:
            self.width = 1920
            self.height = 1080
        self.keyword = " ".join((self.keyword or "").split())
        self.audience = self.audience.strip() or DEFAULT_AUDIENCE
        self.tone = self.tone.strip() or DEFAULT_TONE
        if self.script is not None:
            self.script = self.script.strip()
        cleaned_urls: list[str] = []
        for item in self.source_urls or []:
            if not isinstance(item, str):
                continue
            url = item.strip()
            if url and url not in cleaned_urls:
                cleaned_urls.append(url)
        self.source_urls = cleaned_urls[:20]
        return self


class AiVideoIdeaRequest(BaseModel):
    """Generate or refresh a topic idea without starting a video task."""

    video_type: Literal["AI 新技术解读", "AI 工具教程", "AI 概念介绍"] = "AI 新技术解读"
    keyword: str = ""
    audience: str = DEFAULT_AUDIENCE
    tone: str = DEFAULT_TONE


class AiVideoDraftRequest(BaseModel):
    """Generate topic + full script + PPT page narrations for human review."""

    video_type: Literal["AI 新技术解读", "AI 工具教程", "AI 概念介绍"] = "AI 新技术解读"
    keyword: str = ""
    audience: str = DEFAULT_AUDIENCE
    tone: str = DEFAULT_TONE
    duration_seconds: int = Field(default=90, ge=60, le=180)
    text_config_id: Optional[int] = None

    @model_validator(mode="after")
    def normalize(self):
        self.keyword = " ".join((self.keyword or "").split())
        self.audience = self.audience.strip() or DEFAULT_AUDIENCE
        self.tone = self.tone.strip() or DEFAULT_TONE
        return self


class AiVideoReviseRequest(BaseModel):
    """Revise an existing draft with user feedback and optional AI config."""

    video_type: Literal["AI 新技术解读", "AI 工具教程", "AI 概念介绍"] = "AI 新技术解读"
    keyword: str = ""
    audience: str = DEFAULT_AUDIENCE
    tone: str = DEFAULT_TONE
    duration_seconds: int = Field(default=90, ge=60, le=180)
    topic: dict[str, Any]
    script: str
    shots: list[dict[str, Any]] = Field(default_factory=list)
    feedback: str = Field(..., min_length=1)
    text_config_id: Optional[int] = None
    revise_scope: Literal["script", "shots", "all"] = "all"

    @model_validator(mode="after")
    def normalize(self):
        self.keyword = " ".join((self.keyword or "").split())
        self.audience = self.audience.strip() or DEFAULT_AUDIENCE
        self.tone = self.tone.strip() or DEFAULT_TONE
        self.script = (self.script or "").strip()
        self.feedback = " ".join((self.feedback or "").split())
        if not self.feedback:
            raise ValueError("请填写修改意见")
        return self


def normalize_duration(value: int | float | None) -> int:
    if value is None:
        return 90
    return max(60, min(180, int(round(float(value)))))


def fallback_topic(req: AiVideoStartRequest | AiVideoIdeaRequest) -> dict:
    keyword = (req.keyword or "").strip()
    if keyword:
        title = f"{keyword}：普通人今天就能用上的 AI 方法"
        summary = f"围绕 {keyword}，用 90 秒讲清它的价值、使用场景和一个可执行的小步骤。"
    elif req.video_type == "AI 工具教程":
        title = "3 个 AI 工具组合，让内容生产快一倍"
        summary = "用选题、脚本、封面三个环节说明 AI 工具如何形成稳定的日更工作流。"
    elif req.video_type == "AI 概念介绍":
        title = "什么是 AI Agent？用一个生活例子讲明白"
        summary = "把 AI Agent 解释成会拆任务、会调用工具、会检查结果的数字助理。"
    else:
        title = "今天值得关注的 AI 新技术：从演示到可用工具"
        summary = "用创作者视角拆解一个 AI 新技术从概念、能力到落地用法的路径。"

    return {
        "title": title,
        "summary": summary,
        "angle": "用普通创作者能听懂、能操作的方式讲清 AI 价值。",
        "source": "local",
    }


def fallback_script(req: AiVideoStartRequest, topic: dict) -> str:
    title = topic.get("title") or fallback_topic(req)["title"]
    summary = topic.get("summary") or ""
    keyword = req.keyword.strip() or "这个 AI 话题"
    lines = [
        f"今天用一分钟，讲清楚：{title}。",
        "真正省时间的，不是换一个更贵的工具。",
        "而是把每天重复的动作，变成固定流程。",
        humanize_host_narration(summary) if summary else "少做重复劳动，多做判断和创意。",
        f"普通人可以先从一个小场景开始，比如用 {keyword} 整理资料。",
        "再让 AI 帮你拆成脚本提纲。",
        "最后，你只检查结果，不再从零开始。",
        "今天就选一个固定任务。",
        "写清楚输入、输出和检查标准。",
        "让 AI 连续跑三次。",
        "哪一次最接近你的要求，就把它保存成模板。",
        "AI 的红利，不在会不会炫技。",
        "而在你能不能把它变成每天可重复的流程。",
    ]
    return "\n".join(line for line in lines if line.strip())


def split_script_sentences(script: str) -> list[str]:
    text = re.sub(r"\s+", " ", script or "").strip()
    if not text:
        return []
    parts = re.split(r"(?<=[。！？!?])\s*", text)
    return [part.strip() for part in parts if part.strip()]


def _shot_count(duration_seconds: int) -> int:
    return max(6, min(10, round(normalize_duration(duration_seconds) / 12)))


def normalize_bullets(raw: Any, *, fallback_text: str = "", max_bullets: int = MAX_BULLETS) -> list[str]:
    bullets: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            text = _compact_text(str(item or ""), 22)
            if text and text not in bullets:
                bullets.append(text)
            if len(bullets) >= max_bullets:
                break
    if bullets:
        return bullets
    parts = [part.strip(" ，,。；;") for part in _split_phrases(fallback_text) if part.strip(" ，,。；;")]
    for part in parts:
        text = _compact_text(part, 22)
        if text and text not in bullets:
            bullets.append(text)
        if len(bullets) >= max_bullets:
            break
    while len(bullets) < min(max_bullets, 3):
        defaults = ["核心价值", "使用场景", "下一步行动"]
        candidate = defaults[len(bullets)]
        if candidate not in bullets:
            bullets.append(candidate)
    return bullets[:max_bullets]


def build_steps_from_narration(narration: str, bullets: list[str]) -> list[dict]:
    """Align spoken sentences to progressive reveal steps (title → bullet 1 → …)."""
    spoken = (narration or "").strip()
    sentences = split_script_sentences(spoken)
    clean_bullets = [b for b in bullets if str(b).strip()][:MAX_BULLETS]
    if not spoken and not clean_bullets:
        return [{"reveal": 0, "narration_slice": ""}]
    if not clean_bullets:
        return [{"reveal": 0, "narration_slice": spoken}]
    if not sentences:
        steps = [{"reveal": 0, "narration_slice": ""}]
        for index, bullet in enumerate(clean_bullets, start=1):
            steps.append({"reveal": index, "narration_slice": bullet})
        return steps

    step_count = 1 + len(clean_bullets)
    if len(sentences) == 1:
        return [{"reveal": step_count - 1, "narration_slice": sentences[0]}]

    allocated: list[list[str]] = [[] for _ in range(step_count)]
    allocated[0].append(sentences[0])
    remaining = sentences[1:]
    if not remaining:
        return [{"reveal": 0, "narration_slice": sentences[0]}]

    per_bullet = max(1, len(remaining) // len(clean_bullets))
    cursor = 0
    for bullet_index in range(len(clean_bullets)):
        reveal = bullet_index + 1
        if bullet_index == len(clean_bullets) - 1:
            chunk = remaining[cursor:]
        else:
            chunk = remaining[cursor : cursor + per_bullet]
            cursor += per_bullet
        allocated[reveal] = chunk or ([clean_bullets[bullet_index]] if clean_bullets[bullet_index] else [])

    steps: list[dict] = []
    for reveal, chunk in enumerate(allocated):
        slice_text = " ".join(part for part in chunk if part).strip()
        if reveal == 0 and not slice_text:
            continue
        if reveal > 0 and not slice_text:
            slice_text = clean_bullets[reveal - 1]
        steps.append({"reveal": reveal, "narration_slice": slice_text})
    return steps or [{"reveal": 0, "narration_slice": spoken}]


def normalize_transition(value: Any, *, index: int = 0) -> str:
    name = str(value or "").strip().lower()
    if name in PAGE_TRANSITIONS:
        return name
    # Alternate fade / slideleft for a more PPT-like page-turn feel.
    return "slideleft" if index % 2 else DEFAULT_PAGE_TRANSITION


def enrich_ppt_shot(shot: dict, *, index: int = 0) -> dict:
    """Ensure bullets / build_steps / transition exist on a slide dict."""
    item = dict(shot)
    narration = str(item.get("narration") or "").strip()
    on_screen = str(item.get("on_screen_text") or "").strip()
    bullets = normalize_bullets(
        item.get("bullets"),
        fallback_text=on_screen or narration or str(item.get("title") or ""),
    )
    item["bullets"] = bullets
    if not on_screen:
        item["on_screen_text"] = bullets[0] if bullets else _compact_text(narration, 22)
    raw_steps = item.get("build_steps")
    if isinstance(raw_steps, list) and raw_steps:
        steps: list[dict] = []
        for step in raw_steps:
            if not isinstance(step, dict):
                continue
            try:
                reveal = int(step.get("reveal", len(steps)))
            except (TypeError, ValueError):
                reveal = len(steps)
            reveal = max(0, min(len(bullets), reveal))
            slice_text = str(step.get("narration_slice") or step.get("narration") or "").strip()
            steps.append({"reveal": reveal, "narration_slice": slice_text})
        item["build_steps"] = steps or build_steps_from_narration(narration, bullets)
    else:
        item["build_steps"] = build_steps_from_narration(narration, bullets)
    item["transition"] = normalize_transition(item.get("transition"), index=index)
    item["build_step_count"] = len(item["build_steps"])
    return item


def _split_phrases(text: str) -> list[str]:
    separators = ["，", "。", "；", ";", "、", "：", ":"]
    normalized = text or ""
    for sep in separators:
        normalized = normalized.replace(sep, "|")
    return [part.strip() for part in normalized.split("|") if part.strip()]


def fallback_storyboard(req: AiVideoStartRequest, topic: dict, script: str) -> list[dict]:
    sentences = split_script_sentences(script)
    count = _shot_count(req.duration_seconds)
    while len(sentences) < count:
        sentences.append(topic.get("summary") or "用一个清晰的 AI 案例补充说明。")

    base_duration = normalize_duration(req.duration_seconds) / count
    shots: list[dict] = []
    for index in range(count):
        narration = sentences[index]
        if index == count - 1 and len(sentences) > count:
            narration = " ".join(sentences[index:])
        title = topic.get("title") or "AI 知识视频"
        on_screen = _compact_text(narration, 22)
        shot = {
            "shot_number": index + 1,
            "title": title if index == 0 else f"要点 {index}",
            "narration": narration,
            "on_screen_text": on_screen,
            "visual_prompt": (
                "16:9 horizontal knowledge-video visual, clean tech editorial style, "
                f"Chinese AI explainer about {title}, readable title card, no clutter"
            ),
            "duration": round(base_duration, 2),
            "motion": {"type": "still"},
        }
        shots.append(enrich_ppt_shot(shot, index=index))
    return shots


def build_timing_shots(shots: list[dict]) -> list[dict]:
    cursor = 0.0
    timed: list[dict] = []
    for shot in shots:
        duration = max(0.1, float(shot.get("duration") or 0))
        item = dict(shot)
        item["start"] = round(cursor, 3)
        cursor += duration
        item["end"] = round(cursor, 3)
        timed.append(item)
    return timed


def build_publish_package(
    *,
    topic: dict,
    req: AiVideoStartRequest,
    video_url: str,
    srt_url: str,
) -> dict:
    title = _compact_text(topic.get("title") or "AI 知识视频", 34)
    keyword = req.keyword.strip()
    base_tags = ["AI", "人工智能", "AI工具", "效率提升"]
    if keyword:
        base_tags.insert(1, keyword)
    return {
        "title": title,
        "description": (
            f"{topic.get('summary') or title}\n\n"
            "适合想用 AI 提升创作、学习和工作效率的人。"
        ).strip(),
        "tags": list(dict.fromkeys(base_tags)),
        "cover_prompt": (
            "16:9 横屏封面，科技感知识视频风格，醒目的中文标题："
            f"{title}，画面包含 AI 工作流、发光界面、清晰留白。"
        ),
        "video_url": video_url,
        "srt_url": srt_url,
        "platform": "西瓜视频 + 抖音横屏",
    }


def parse_json_object(raw: str) -> Optional[dict[str, Any]]:
    text = (raw or "").strip()
    if not text:
        return None
    candidates = [text]
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        candidates.insert(0, fenced.group(1))
    braced = re.search(r"(\{.*\})", text, re.S)
    if braced:
        candidates.append(braced.group(1))
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, dict):
            return data
    return None


def _compact_text(text: str, max_chars: int) -> str:
    value = re.sub(r"\s+", " ", text or "").strip()
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 1].rstrip() + "…"
