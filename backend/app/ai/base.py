"""AI Provider 基础接口"""

from dataclasses import dataclass
from typing import Optional, AsyncIterator


@dataclass
class AIProviderConfig:
    """AI 提供商配置"""
    provider: str
    base_url: str
    api_key: str
    model: str
    endpoint: Optional[str] = None
    extra_params: Optional[dict] = None
    config_id: Optional[int] = None


class VideoTaskNotFoundError(RuntimeError):
    """The upstream video provider definitively no longer knows the task."""


def merge_negative_prompts(*prompts: Optional[str]) -> str:
    """Merge comma-separated negative terms, retaining first occurrence order."""
    phrases: list[str] = []
    for prompt in prompts:
        for phrase in (prompt or "").split(","):
            normalized = phrase.strip()
            if normalized and normalized not in phrases:
                phrases.append(normalized)
    return ", ".join(phrases)


def append_negative_prompt_fallback(prompt: str, negative_prompt: Optional[str]) -> str:
    """Append one portable ``Avoid:`` clause when structured transport is absent."""
    negative = (negative_prompt or "").strip()
    if not negative:
        return prompt
    clause = f"Avoid: {negative}"
    return prompt if clause in prompt else f"{prompt.rstrip()}\n{clause}".strip()


class BaseAIProvider:
    """AI 提供商基类"""

    def __init__(self, config: AIProviderConfig):
        self.config = config

    async def generate_text(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 4096,
    ) -> str:
        """生成文本"""
        raise NotImplementedError

    async def generate_text_stream(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 4096,
    ) -> AsyncIterator[str]:
        """流式生成文本"""
        raise NotImplementedError

    async def generate_image(
        self,
        prompt: str,
        size: str = "1024x1024",
        n: int = 1,
        reference_images: Optional[list[str]] = None,
        negative_prompt: Optional[str] = None,
    ) -> list[str]:
        """生成图片，返回 URL 列表"""
        raise NotImplementedError

    async def synthesize_speech(
        self,
        text: str,
        output_path: str,
        voice: Optional[str] = None,
        style_prompt: Optional[str] = None,
    ) -> str:
        """语音合成，返回生成的音频文件路径"""
        raise NotImplementedError

    async def generate_video(
        self,
        prompt: str,
        image_url: Optional[str] = None,
        reference_images: Optional[list[str]] = None,
        face_id: Optional[str] = None,
    ) -> dict:
        """生成视频，返回 {"task_id": ..., "status": ...}"""
        raise NotImplementedError

    async def check_video_task(self, task_id: str) -> dict:
        """查询视频任务状态，返回 {"status": ..., "video_url": ..., "progress": ...}"""
        raise NotImplementedError
