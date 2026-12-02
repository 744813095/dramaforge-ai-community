"""Single deterministic prompt-compiler facade (P0-C Batch 4).

Every shot image/video prompt must be produced here. Raw LLM/continuity text is
only ever an *input* (``frame_content``); it can never become the final prompt
on its own. The facade:

* compiles ``character + view + scene + action + camera`` into one deterministic
  prompt string plus an ordered reference manifest (``compile_shot_prompt``);
* stamps a stable ``compiler_version`` and a SHA-256 ``hash`` used for auditing,
  de-duplication and the runtime marker defense;
* refuses pre-compiled bypass parameters (``prompt_str=...``) so no caller can
  smuggle a hand-written final prompt around the compiler;
* exposes strategy wrappers (``compile_short_drama_shot`` /
  ``compile_comic_shot_prompts``) so the scattered short-drama and comic paths
  route through one entry point while preserving their existing visual output.

The heavy continuity / comic builders are imported lazily inside the strategy
wrappers to avoid import cycles.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from . import prompt_compiler_registry as registry

COMPILER_VERSION_V1 = "DRAMAFORGE_PROMPT_V1"
COMIC_STRATEGY_VERSION = "COMIC_PROMPT_V1"

VIEW_MARKER_PREFIX = "[VIEW:"
IDENTITY_MATCH_MARKER = "Match the provided reference"
LOCKED_IDENTITY_AUTHORITY = (
    "LOCKED CAST — HIGHEST PRIORITY: Ignore any conflicting age, face, hair, "
    "eyewear, wardrobe or accessories in the scene description. Use the locked "
    "cast identities below exactly."
)

# Kwargs that would smuggle an already-compiled prompt past the compiler.
_BYPASS_KWARGS = frozenset(
    {"prompt_str", "compiled_prompt", "final_prompt", "raw_prompt", "prompt"}
)

_current_version = COMPILER_VERSION_V1


class PromptCompilerError(Exception):
    """Base class for compiler-enforcement errors."""

    code = "PROMPT_COMPILER_REQUIRED"


class PromptNotCompiledError(PromptCompilerError):
    """Raised when a caller bypasses the compiler or rewrites without a hash."""

    code = "PROMPT_NOT_COMPILED"


def current_version() -> str:
    return _current_version


def set_compiler_version(version: str) -> str:
    """Bump the active compiler version (used when the compiler is upgraded)."""
    global _current_version
    previous = _current_version
    _current_version = version
    return previous


def reset_compiler_version() -> None:
    global _current_version
    _current_version = COMPILER_VERSION_V1


@dataclass(frozen=True)
class CompiledPrompt:
    prompt: str
    negative_prompt: str
    refs: list[dict]
    hash: str
    compiler_version: str
    bypass_attempt: bool = False
    strategy: str = "short_drama"
    # Optional per-target prompts populated by strategy wrappers.
    image_prompt: str = ""
    video_prompt: str = ""
    metadata: dict = field(default_factory=dict)

    @property
    def is_stale(self) -> bool:
        return registry.is_stale(self.hash, current_version())


def _text(value: Any, limit: int | None = None) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = "、".join(str(v) for v in value if v)
    text = " ".join(str(value).split())
    if limit and len(text) > limit:
        return text[:limit].rstrip()
    return text


def _primary_anchor(character_refs: list[dict], view_state: dict) -> str:
    explicit = _text(view_state.get("primary_view") or view_state.get("view_anchor"))
    if explicit:
        return explicit
    for ref in character_refs:
        purpose = _text(ref.get("purpose") or ref.get("kind"))
        if purpose:
            return purpose
    return "primary"


def _ref_purpose(ref: dict) -> str:
    purpose = _text(ref.get("purpose"))
    if purpose:
        return purpose
    kind = _text(ref.get("kind"))
    identity_kinds = {"sheet_view", "face45", "front", "face"}
    return "identity" if kind in identity_kinds else "optional"


def _normalize_refs(character_refs: list[dict]) -> list[dict]:
    refs: list[dict] = []
    for ref in character_refs or []:
        if not isinstance(ref, dict):
            raise PromptCompilerError("character_refs must be a list of dicts")
        refs.append(
            {
                "character_id": ref.get("character_id"),
                "view_id": ref.get("view_id"),
                "purpose": _ref_purpose(ref),
            }
        )
    return refs


def _locked_trait(ref: dict, view_state: dict, key: str) -> str:
    return _text(ref.get(key) or view_state.get(key))


def _identity_block(ref: dict, view_state: dict) -> str:
    parts: list[str] = []
    view_id = _text(ref.get("view_id"))
    marker = f"{VIEW_MARKER_PREFIX}{view_id or _ref_purpose(ref)}]"
    parts.append(marker)
    name = _text(ref.get("name") or ref.get("character_name"))
    if name:
        parts.append(f"角色 {name}")
    appearance = _locked_trait(ref, view_state, "appearance")
    costume = _locked_trait(ref, view_state, "costume")
    hairstyle = _locked_trait(ref, view_state, "hairstyle")
    accessories = _locked_trait(ref, view_state, "accessories")
    if appearance:
        parts.append(f"外貌：{appearance}")
    if costume:
        parts.append(f"服装：{costume}")
    if hairstyle:
        parts.append(f"发型：{hairstyle}")
    if accessories:
        parts.append(f"配饰：{accessories}")
    parts.append(IDENTITY_MATCH_MARKER)
    return " ".join(parts)


def _build_prompt(
    shot_ctx: dict,
    refs: list[dict],
    raw_refs: list[dict],
    view_state: dict,
    style: str,
) -> str:
    anchor = _primary_anchor(raw_refs, view_state)
    lines: list[str] = []
    # 1. format / safety
    lines.append(f"{VIEW_MARKER_PREFIX}{anchor}]")
    lines.append(f"STYLE:{_text(style) or 'default'}")
    lines.append("竖屏 9:16，保持安全构图，人物完整可辨认。")
    # 2. identity block (never truncated away)
    for raw in raw_refs:
        lines.append(_identity_block(raw, view_state))
    # 3. current action
    action = _text(shot_ctx.get("action"))
    if action:
        lines.append(f"当前动作：{action}")
    # 4. scene / continuity
    scene = _text(shot_ctx.get("scene"))
    if scene:
        lines.append(f"场景：{scene}")
    for key, label in (
        ("shot_type", "镜头"),
        ("camera", "运镜"),
        ("emotion", "情绪"),
        ("lighting", "光线"),
    ):
        value = _text(shot_ctx.get(key))
        if value:
            lines.append(f"{label}：{value}")
    # 5. secondary LLM frame content
    frame_content = _text(shot_ctx.get("frame_content"))
    if frame_content:
        lines.append(f"画面内容：{frame_content}")
    identity_refs = [ref for ref in raw_refs if _ref_purpose(ref) == "identity"]
    if identity_refs:
        lines.append(LOCKED_IDENTITY_AUTHORITY)
        for ref in identity_refs:
            lines.append(_identity_block(ref, view_state))
    return "\n".join(lines)


def negative_prompt_for_style(style: str | None) -> str:
    """Return the compiler's style-level negative constraint string."""
    base = "禁止多余头部或肢体、换脸、换衣、分身、水印、可读大字、黑屏、字幕卡。"
    if _text(style) == "live":
        return base + " 保持真人实拍，不要卡通化。"
    return base


def _build_negative(style: str) -> str:
    return negative_prompt_for_style(style)


def _hash(version: str, prompt: str, negative: str, refs: list[dict]) -> str:
    payload = json.dumps(
        {
            "version": version,
            "prompt": prompt,
            "negative": negative,
            "refs": refs,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compile_shot_prompt(
    shot_ctx: dict,
    character_refs: list[dict] | None = None,
    view_state: dict | None = None,
    style: str | None = None,
    **bypass: Any,
) -> CompiledPrompt:
    """Compile one shot into a deterministic ``CompiledPrompt``.

    ``bypass`` captures any attempt to pass an already-compiled prompt; its
    presence is a hard error (``PROMPT_NOT_COMPILED``).
    """
    if bypass:
        offending = sorted(set(bypass) & _BYPASS_KWARGS) or sorted(bypass)
        raise PromptNotCompiledError(
            "compiler does not accept pre-compiled prompts: " + ", ".join(offending)
        )
    if shot_ctx is None or not isinstance(shot_ctx, dict):
        raise PromptCompilerError("shot_ctx must be a dict")
    if isinstance(shot_ctx.get("prompt"), str) and shot_ctx.get("prompt"):
        raise PromptNotCompiledError("shot_ctx.prompt bypass is not allowed")

    raw_refs = list(character_refs or [])
    view_state = dict(view_state or {})
    style = _text(style)

    refs = _normalize_refs(raw_refs)
    prompt = _build_prompt(shot_ctx, refs, raw_refs, view_state, style)
    negative = _build_negative(style)
    version = current_version()
    prompt_hash = _hash(version, prompt, negative, refs)

    registry.mark_compiled(prompt_hash, version)

    return CompiledPrompt(
        prompt=prompt,
        negative_prompt=negative,
        refs=refs,
        hash=prompt_hash,
        compiler_version=version,
        bypass_attempt=False,
        strategy="short_drama",
        metadata={
            "view_anchor": _primary_anchor(raw_refs, view_state),
            "sheet_phase": view_state.get("sheet_phase"),
            "sheet_revision": view_state.get("sheet_revision"),
        },
    )


def assert_compiled(prompt_hash: str) -> None:
    """Runtime defense: any rewrite must present a previously compiled hash."""
    if not registry.is_compiled(prompt_hash):
        raise PromptNotCompiledError(f"prompt hash not compiled: {prompt_hash}")


# --------------------------------------------------------------------------- #
# Strategy wrappers — single entry point for the scattered paths.
# These preserve the existing builder output byte-for-byte while recording a
# compiled mark, so the whole pipeline routes through this facade.
# --------------------------------------------------------------------------- #
def compile_short_drama_shot(
    shot: dict,
    *,
    image_source: dict | None = None,
    prev_shot: dict | None = None,
    scene_prompt: str = "",
    character_prompt: str = "",
    character_refs: list[dict] | None = None,
    view_state: dict | None = None,
    style: str = "short_drama",
) -> CompiledPrompt:
    from .continuity import (
        build_continuity_image_prompt,
        build_continuity_video_prompt,
    )

    video_prompt = build_continuity_video_prompt(
        shot,
        prev_shot=prev_shot,
        scene_prompt=scene_prompt,
        character_prompt=character_prompt,
    )
    image_prompt = build_continuity_image_prompt(
        image_source if image_source is not None else shot,
        prev_shot=prev_shot,
        scene_prompt=scene_prompt,
        character_prompt=character_prompt,
    )
    shot_ctx = {
        "scene": shot.get("scene"),
        "action": shot.get("story_action") or shot.get("action") or shot.get("description"),
        "shot_type": shot.get("shot_type"),
        "camera": shot.get("movement"),
        "emotion": shot.get("emotion"),
        "frame_content": image_prompt,
    }
    compiled = compile_shot_prompt(shot_ctx, character_refs, view_state, style)
    return CompiledPrompt(
        prompt=compiled.prompt,
        negative_prompt=compiled.negative_prompt,
        refs=compiled.refs,
        hash=compiled.hash,
        compiler_version=compiled.compiler_version,
        strategy="short_drama",
        image_prompt=image_prompt,
        video_prompt=video_prompt,
        metadata=compiled.metadata,
    )


def compile_comic_shot_prompts(
    compiled_shot: dict,
    *,
    prev_shot: dict | None,
    characters: list,
    style: str,
    bible: dict | None = None,
    scene_card: Any | None = None,
    character_refs: list[dict] | None = None,
    view_state: dict | None = None,
    landscape_drama: bool = False,
) -> CompiledPrompt:
    from .comic.prompt_compiler import build_comic_video_prompt
    from .comic.quality import build_shot_image_prompt

    image_prompt = build_shot_image_prompt(
        compiled_shot,
        prev_shot_data=prev_shot,
        characters=characters,
        style=style,
        bible=bible or {},
        scene_card=scene_card,
        landscape_drama=landscape_drama,
    )
    video_prompt = build_comic_video_prompt(compiled_shot, prev_shot, style)
    shot_ctx = {
        "scene": compiled_shot.get("scene"),
        "action": compiled_shot.get("story_action") or compiled_shot.get("description"),
        "shot_type": compiled_shot.get("shot_type"),
        "camera": compiled_shot.get("movement"),
        "emotion": compiled_shot.get("emotion"),
        "frame_content": image_prompt,
    }
    compiled = compile_shot_prompt(shot_ctx, character_refs, view_state, style)
    return CompiledPrompt(
        prompt=compiled.prompt,
        negative_prompt=compiled.negative_prompt,
        refs=compiled.refs,
        hash=compiled.hash,
        compiler_version=COMIC_STRATEGY_VERSION,
        strategy="comic",
        image_prompt=image_prompt,
        video_prompt=video_prompt,
        metadata=compiled.metadata,
    )
