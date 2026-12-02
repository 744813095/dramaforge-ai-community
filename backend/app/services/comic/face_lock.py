"""主角锁脸：项目级 seed + 立绘参考 + 出图后简单质检与自动重出。"""

from __future__ import annotations

import hashlib
import inspect
import re
from typing import Any, Optional

from ...models.character import Character
from ...models.project import Project
from ...ai.base import append_negative_prompt_fallback
from ..bible.series import get_series_bible
from ..media.constants import COMIC_IMAGE_SIZE


def project_image_seed(project: Project, protagonist_name: str = "") -> int:
    """稳定 seed：同项目同主角可复现。"""
    bible = get_series_bible(project)
    lock = (bible.get("protagonist_lock") or protagonist_name or project.title or "comic").strip()
    digest = hashlib.sha256(f"comic_face:{project.id}:{lock}".encode()).hexdigest()
    return int(digest[:8], 16) % 2_147_483_647


def protagonist_for_shot(characters: list[Character], shot_names: list[str]) -> Optional[Character]:
    char_by = {c.name: c for c in characters}
    for name in shot_names:
        c = char_by.get(name)
        if c and c.role_type == "protagonist":
            return c
    for c in characters:
        if c.role_type == "protagonist":
            return c
    return characters[0] if characters else None


def portrait_refs_for_protagonist(
    protagonist: Optional[Character],
    extra_refs: list[str],
) -> list[str]:
    urls: list[str] = []
    if protagonist and protagonist.image_url:
        urls.append(protagonist.image_url.strip())
    for u in extra_refs:
        if u and u.strip():
            urls.append(u.strip())
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        key = u.split("?", 1)[0]
        if key in seen:
            continue
        seen.add(key)
        out.append(u)
    return out[:4]


# 出图质检合格线：得分低于此值触发重出；重试用尽仍低于此值 → 交人工复核（needs_human）。
IMAGE_QC_PASS_SCORE = 72


def score_shot_image_quality(
    *,
    has_protagonist_in_shot: bool,
    protagonist_has_portrait: bool,
    prompt_len: int,
    attempt: int,
    face_similarity: Optional[float] = None,
) -> tuple[int, list[str]]:
    """启发式 + 可选 InsightFace 脸相似度：用于决定是否重出。

    face_similarity 为 None 时（未启用/未检测到人脸）只走启发式，行为不变。
    """
    score = 85
    issues: list[str] = []
    if has_protagonist_in_shot and not protagonist_has_portrait:
        score -= 25
        issues.append("主角无立绘参考")
    if prompt_len < 80:
        score -= 15
        issues.append("出图 prompt 过短")

    from .face_compare import face_similarity_to_score

    delta, face_issue = face_similarity_to_score(face_similarity)
    score += delta
    if face_issue:
        issues.append(face_issue)

    if attempt > 1:
        score += 5  # 重试略放宽
    return max(0, min(100, score)), issues


def should_retry_image(score: int, attempt: int, max_attempts: int) -> bool:
    if attempt >= max_attempts:
        return False
    return score < IMAGE_QC_PASS_SCORE


def lock_face_prompt_suffix(protagonist: Optional[Character]) -> str:
    if not protagonist:
        return "Keep identical face, hairstyle and outfit for the lead character across shots."
    note = (protagonist.appearance or protagonist.role_description or protagonist.name)[:180]
    return (
        f"Lead character {protagonist.name} must match series design: {note}. "
        "Same face identity, no face swap, no costume change."
    )


async def generate_image_with_lock(
    provider,
    *,
    prompt: str,
    seed: int,
    size: str = COMIC_IMAGE_SIZE,
    reference_image_urls: Optional[list[str]] = None,
    preserve_references: bool = False,
) -> list[str]:
    """Compatibility wrapper for legacy callers that require a concrete seed."""
    return await generate_image_with_controls(
        provider,
        prompt=prompt,
        seed=seed,
        size=size,
        reference_image_urls=reference_image_urls,
        preserve_references=preserve_references,
    )


def _supports_generate_image_control(provider: Any, name: str) -> bool:
    """Determine capability before dispatch so provider-internal errors propagate."""
    try:
        parameters = inspect.signature(provider.generate_image).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == name or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


def _legacy_negative_prompt(prompt: str, negative_prompt: str) -> str:
    return append_negative_prompt_fallback(prompt, negative_prompt)


async def generate_image_with_controls(
    provider,
    *,
    prompt: str,
    negative_prompt: str = "",
    seed: int | None = None,
    size: str = COMIC_IMAGE_SIZE,
    reference_image_urls: Optional[list[str]] = None,
    preserve_references: bool = False,
) -> list[str]:
    """Send structured controls once, adapting only to declared provider support."""
    supports = lambda name: _supports_generate_image_control(provider, name)
    kwargs: dict[str, Any] = {"prompt": prompt, "size": size, "n": 1}
    if reference_image_urls and supports("reference_images"):
        kwargs["reference_images"] = reference_image_urls
    elif reference_image_urls and preserve_references:
        raise ValueError("当前首帧模型不接受角色参考图，请选择支持参考图的图片模型")

    extra = getattr(provider, "config", None)
    extra_params = getattr(extra, "extra_params", None) if extra else None
    if (
        seed is not None
        and supports("seed")
        and (not isinstance(extra_params, dict) or extra_params.get("supports_seed", True))
    ):
        kwargs["seed"] = seed

    if negative_prompt.strip() and supports("negative_prompt"):
        kwargs["negative_prompt"] = negative_prompt.strip()
    elif negative_prompt.strip():
        kwargs["prompt"] = _legacy_negative_prompt(prompt, negative_prompt)

    return await provider.generate_image(**kwargs)
