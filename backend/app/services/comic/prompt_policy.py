"""Pure policy for comic recipe/director prompt rules and budgeting."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256

from ..prompt_compiler import negative_prompt_for_style
from .recipes import RECIPES, recipe_negative_prompt, recipe_prompt_suffix
from .visual_director import (
    COVERAGE_BY_SIZE,
    DIRECTORS,
    coverage_for_shot,
    get_director,
    visual_director_negative_prompt,
    visual_director_prompt_suffix,
)

_SEPARATORS = "，,;；\n\t "
_JOINER = "\n"

# Recognize complete generated v0.1.0 lines in saved storyboards. Exact
# matches let edited notes and any preceding user-authored lines survive.
_V1_GENERATED_LINES = {
    "855282629bb2d86b14bfe34f2c632339808613e65a8d85695093d73512a648f5",
    "21277f563f2a47edf351735bab0390cedca90514a640e2d71d638c335f5ce8b8",
    "935e5440d4accc70be8d8c4f318093845f2b67988e6f56a5692b806aeff18b4c",
    "c5c5d751c9cf49db5eda6cbcf2bd0b52a0cc261e7cd50011f2b0ccec98899173",
    "39c141c5f4fbfc4c75a1f9ccd9410796bab02d7e223e084a7767cf972ee6c45c",
    "a69907f52996bff978bd434502097960c979eff39a7f801dac27b35c9c333e12",
    "0fb2a8e3df765b04ea001415f7302b6c0a9b6c2ddebf821b47bf1a6c1ff6c2f0",
    "d138592c313ad017fe67c104e7c29116f34daba66f3bc0991297f90d582b7f98",
    "d0669e82d5bcf3a1f53d1fde6c9d33fc995d8dede3101f4b40cffb9307d39c74",
    "c985c0ff5006af30b375d38d6bb970fced54f0ddad359a708386ad062493506b",
    "f16c809dabf4bd77116dc66e0b7a0eff9bf642d8ac9374a127d37dac11025b0a",
    "4591cf2183484d845dd3605c388aa7491258e0969ab79c38918db37dcc8d0aeb",
    "8a0c9baa5c9cd030d69984753eea4566cef39e32eb1acc0555a2d6aadab18d34",
    "7e5cee7636b5eb9753d20c8ad233558944c9bfa43937c9c14bc7e4f55ae16ad1",
    "47333b15d6f577c355004780396caa61675cf8f4ac8e7554b4db9489750448e6",
    "7d079ee64fd000cf39d16baa005eacb8509600dd6736e688fd800f8369b6904b",
    "75cdd1373ec4663b96abb846e4b966d626cc426885b2fe24a5b69f33e3edf94b",
}



@dataclass(frozen=True)
class ComicPromptPolicy:
    """Resolved comic prompt additions for one request."""

    director_name: str | None
    positive_suffix: str
    negative_prompt: str
    warnings: tuple[str, ...] = ()


def _ordered_unique(values: list[str]) -> list[str]:
    """Keep the first nonempty exact phrase; de-duplication is case-sensitive."""
    unique: list[str] = []
    for value in values:
        phrase = value.strip()
        if phrase and phrase not in unique:
            unique.append(phrase)
    return unique


def _negative_phrases(prompt: str) -> list[str]:
    return [part.strip() for part in (prompt or "").split(",") if part.strip()]


def merge_negative_prompts(*prompts: str) -> str:
    """Merge clean comma-separated negative controls in stable order."""
    phrases: list[str] = []
    for prompt in prompts:
        phrases.extend(_negative_phrases(prompt))
    return ", ".join(_ordered_unique(phrases))


def _join_positive(*parts: str) -> str:
    return _JOINER.join(part.strip() for part in parts if part and part.strip())


def resolve_comic_prompt_policy(
    *,
    style: str,
    enable_visual_director: bool,
    visual_director_name: str | None,
    recipe_name: str | None,
) -> ComicPromptPolicy:
    """Resolve recipe and director rules without selecting an implicit fallback."""
    warnings: list[str] = []
    recipe_suffix = ""
    recipe_negative = ""
    if recipe_name:
        try:
            recipe_suffix = recipe_prompt_suffix(recipe_name)
            recipe_negative = recipe_negative_prompt(recipe_name)
        except ValueError:
            # Callers validate persisted names, but an old invalid value must not
            # change the scene into a different profile.
            pass
        except Exception as exc:
            warnings.append(f"recipe 提示词策略不可用，已安全降级：{exc}")

    director_name: str | None = None
    director_suffix = ""
    director_negative = ""
    if enable_visual_director:
        for candidate in (visual_director_name, recipe_name):
            if not candidate:
                continue
            try:
                director = get_director(candidate)
            except ValueError:
                continue
            except Exception as exc:
                warnings.append(f"视觉导演选择失败，已安全降级：{exc}")
                continue
            try:
                resolved_suffix = visual_director_prompt_suffix(director.name)
                resolved_negative = visual_director_negative_prompt(director.name)
            except Exception as exc:
                warnings.append(f"视觉导演提示词策略不可用，已安全降级：{exc}")
                continue
            director_name = director.name
            director_suffix = resolved_suffix
            director_negative = resolved_negative
            break

    try:
        style_negative = negative_prompt_for_style(style)
    except Exception as exc:
        warnings.append(f"风格负面提示词不可用，已安全降级：{exc}")
        style_negative = (
            "blurry, low quality, deformed hands, extra fingers, "
            "inconsistent face, watermark, text overlay"
        )
    negatives = _ordered_unique(
        _negative_phrases(style_negative)
        + _negative_phrases(recipe_negative)
        + _negative_phrases(director_negative)
    )
    return ComicPromptPolicy(
        director_name=director_name,
        positive_suffix=_join_positive(recipe_suffix, director_suffix),
        negative_prompt=", ".join(negatives),
        warnings=tuple(warnings),
    )


def _policy_positive_parts(policy: ComicPromptPolicy) -> tuple[str, str]:
    """Recover recipe and director pieces so each can be budgeted independently."""
    positive = (policy.positive_suffix or "").strip()
    if not policy.director_name:
        return positive, ""
    try:
        director_suffix = visual_director_prompt_suffix(policy.director_name)
    except ValueError:
        return positive, ""
    if positive.endswith(director_suffix):
        recipe_suffix = positive[: -len(director_suffix)].rstrip(_SEPARATORS)
        return recipe_suffix, director_suffix
    return positive, ""


def _recognizable_policy_tails(policy: ComicPromptPolicy) -> tuple[str, ...]:
    tails = [policy.positive_suffix, *COVERAGE_BY_SIZE.values()]
    tails.extend(recipe_prompt_suffix(name) for name in RECIPES)
    tails.extend(visual_director_prompt_suffix(name) for name in DIRECTORS)
    return tuple(sorted({tail for tail in tails if tail}, key=len, reverse=True))


def _strip_policy_tails(base_prompt: str, policy: ComicPromptPolicy) -> str:
    """Remove only known appended tails so retries rebuild one policy instance."""
    prompt = (base_prompt or "").rstrip()
    tails = _recognizable_policy_tails(policy)
    while prompt:
        for tail in tails:
            if prompt.endswith(tail):
                prompt = prompt[: -len(tail)].rstrip(_SEPARATORS)
                break
        else:
            preceding, _, line = prompt.rpartition("\n")
            if sha256(line.encode()).hexdigest() not in _V1_GENERATED_LINES:
                break
            prompt = preceding.rstrip()
    return prompt


def compose_positive_prompt(
    base_prompt: str,
    policy: ComicPromptPolicy,
    *,
    shot_type: str | None = None,
    retry_tail: str = "",
    identity_tail: str = "",
    limit: int = 2800,
) -> str:
    """Compose a budgeted positive prompt without truncating protected suffixes."""
    if limit <= 0:
        raise ValueError("提示词长度上限必须大于 0")

    recipe_suffix, director_suffix = _policy_positive_parts(policy)
    coverage = coverage_for_shot(shot_type) if policy.director_name else ""
    policy_positive = _join_positive(recipe_suffix, director_suffix, coverage)
    retry = _join_positive(
        *(part for part in (retry_tail or "").splitlines() if part.strip() not in policy_positive)
    )
    identity = (identity_tail or "").strip()
    protected = _join_positive(policy_positive, retry, identity)
    if len(protected) > limit:
        raise ValueError("身份、视觉导演和 recipe 约束超过提示词长度上限")

    base = _strip_policy_tails(base_prompt, policy)
    if not base:
        return protected
    available = limit - len(protected) - (len(_JOINER) if protected else 0)
    if available <= 0:
        return protected
    return _join_positive(base[:available].rstrip(), protected)


def compose_positive_prompt_safely(
    base_prompt: str,
    policy: ComicPromptPolicy,
    *,
    shot_type: str | None = None,
    retry_tail: str = "",
    identity_tail: str = "",
    limit: int = 2800,
) -> tuple[str, str | None]:
    """Compose for production, preserving a usable prompt on policy failures."""
    try:
        return (
            compose_positive_prompt(
                base_prompt,
                policy,
                shot_type=shot_type,
                retry_tail=retry_tail,
                identity_tail=identity_tail,
                limit=limit,
            ),
            None,
        )
    except Exception as exc:
        warning = f"提示词策略合成失败，已使用安全回退：{exc}"
        try:
            base = _strip_policy_tails(base_prompt, policy)
        except Exception:
            base = (base_prompt or "").strip()
        protected = _join_positive(retry_tail, identity_tail)
        if len(protected) >= limit:
            return protected[-limit:], warning
        available = limit - len(protected) - (len(_JOINER) if protected else 0)
        return _join_positive(base[:available].rstrip(), protected), warning


__all__ = [
    "ComicPromptPolicy",
    "compose_positive_prompt",
    "compose_positive_prompt_safely",
    "merge_negative_prompts",
    "resolve_comic_prompt_policy",
]
