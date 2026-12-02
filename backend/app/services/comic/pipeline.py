"""漫剧单集编排（供 API / Autopilot 复用）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from ...ai.agents.comic_storyboard import generate_comic_breakdown
from ...ai.manager import AIManager
from ...config import DATA_DIR, STORAGE_DIR
from ...models.character import Character
from ...models.project import Episode, Project
from ...models.storyboard import Storyboard
from .. import prompt_compiler
from .. import media_artifact
from ..bible.scenes import load_scene_cards
from ..media.constants import COMIC_IMAGE_SIZE
from ..editorial import (
    STORYBOARD_THRESHOLD,
    evaluate_storyboard_quality,
    formal_report_matches_script,
    script_fingerprint,
    storyboard_report_matches_current_inputs,
)
from .compose import compose_comic_episode
from .authorization import StoryboardAuthorizationChanged
from .images import (
    append_reference_hints,
    LandscapeFrameReferences,
    landscape_frame_inputs,
    localize_generated_image,
    localize_image_url,
    resolve_local_image_path,
)
from .prompt_policy import (
    compose_positive_prompt_safely,
    merge_negative_prompts,
    resolve_comic_prompt_policy,
)
from .quality import (
    load_episode_characters,
    reference_urls_for_shot,
    resolve_comic_style,
    shots_from_enriched_breakdown,
)
from .story_quality import apply_story_review_hold, evaluate_story_structure

ComicDepth = Literal["prep", "images", "compose", "full"]

logger = logging.getLogger(__name__)
LANDSCAPE_QUEUE_RETRY_DELAYS = (60, 120)
MAX_AUTOMATIC_ADMISSION_WAIT = 900


@dataclass(frozen=True)
class FrozenCharacterSnapshot:
    """Provider-facing character values detached from mutable ORM state."""

    id: int
    project_id: int
    name: str
    role_type: str
    role_description: str
    age: str
    appearance: str
    image_url: str | None
    reference_images_json: str
    voice_style: str
    voice_provider: str
    voice_id: str
    sort_order: int

    @classmethod
    def from_character(cls, character: Character) -> "FrozenCharacterSnapshot":
        return cls(
            id=int(character.id),
            project_id=int(character.project_id),
            name=str(character.name or ""),
            role_type=str(character.role_type or ""),
            role_description=str(character.role_description or ""),
            age=str(character.age or ""),
            appearance=str(character.appearance or ""),
            image_url=character.image_url,
            reference_images_json=json.dumps(
                character.reference_images,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
            voice_style=str(character.voice_style or ""),
            voice_provider=str(character.voice_provider or ""),
            voice_id=str(character.voice_id or ""),
            sort_order=int(character.sort_order or 0),
        )

    @property
    def reference_images(self) -> Any:
        return json.loads(self.reference_images_json)


@dataclass(frozen=True)
class FrozenStoryboardSnapshot:
    """Immutable provider values copied from one authorized storyboard row."""

    id: int
    episode_id: int
    shot_number: int
    action: str
    description: str
    dialogue: str
    duration: float
    shot_type: str
    movement: str
    image_prompt: str
    video_prompt: str
    sound_effect: str
    first_frame_image: str | None
    last_frame_image: str | None
    video_url: str | None
    composed_video_url: str | None
    status: str
    media_generation_token: int
    qc_status: str | None
    qc_detail_json: str
    motion_json: str
    layers_json: str
    characters: tuple[FrozenCharacterSnapshot, ...]

    @classmethod
    def from_storyboard(cls, storyboard: Storyboard) -> "FrozenStoryboardSnapshot":
        return cls(
            id=int(storyboard.id),
            episode_id=int(storyboard.episode_id),
            shot_number=int(storyboard.shot_number),
            action=str(storyboard.action or ""),
            description=str(storyboard.description or ""),
            dialogue=str(storyboard.dialogue or ""),
            duration=float(storyboard.duration or 0.0),
            shot_type=str(storyboard.shot_type or ""),
            movement=str(storyboard.movement or ""),
            image_prompt=str(storyboard.image_prompt or ""),
            video_prompt=str(storyboard.video_prompt or ""),
            sound_effect=str(storyboard.sound_effect or ""),
            first_frame_image=storyboard.first_frame_image,
            last_frame_image=storyboard.last_frame_image,
            video_url=storyboard.video_url,
            composed_video_url=storyboard.composed_video_url,
            status=str(storyboard.status or ""),
            media_generation_token=int(storyboard.media_generation_token or 0),
            qc_status=storyboard.qc_status,
            qc_detail_json=json.dumps(storyboard.qc_detail, ensure_ascii=False, sort_keys=True),
            motion_json=json.dumps(
                storyboard.motion or {}, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"),
            ),
            layers_json=json.dumps(
                storyboard.layers, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"),
            ),
            characters=tuple(
                FrozenCharacterSnapshot.from_character(character)
                for character in sorted(
                    storyboard.characters or [],
                    key=lambda value: (value.sort_order or 0, value.id or 0),
                )
            ),
        )

    @property
    def qc_detail(self):
        return json.loads(self.qc_detail_json)

    @property
    def motion(self) -> dict[str, Any]:
        value = json.loads(self.motion_json)
        return value if isinstance(value, dict) else {}

    @property
    def layers(self) -> list[Any] | None:
        value = json.loads(self.layers_json)
        return value if isinstance(value, list) else None


@dataclass(frozen=True)
class PaidMediaAuthorization:
    """One exact DB snapshot approved for the immediately following media call."""

    blocker_codes: tuple[str, ...]
    storyboard_quality: dict[str, Any]
    storyboards: tuple[Storyboard, ...]
    storyboard_snapshot: tuple[FrozenStoryboardSnapshot, ...]
    character_snapshot: tuple[FrozenCharacterSnapshot, ...]
    token: str

    # Retain the public two-value unpacking contract for callers that only need
    # the audit result; secure paths use the named snapshot/token attributes.
    def __iter__(self):
        yield list(self.blocker_codes)
        yield self.storyboard_quality


def _paid_media_token(
    episode_id: int,
    script: str,
    storyboards: tuple[FrozenStoryboardSnapshot, ...],
    characters: tuple[FrozenCharacterSnapshot, ...],
) -> str:
    """Bind immutable downstream inputs; exclude video/compose outputs and status."""

    storyboard_values = [
        {
            "id": board.id,
            "episode_id": board.episode_id,
            "shot_number": board.shot_number,
            "action": board.action,
            "description": board.description,
            "dialogue": board.dialogue,
            "duration": board.duration,
            "shot_type": board.shot_type,
            "movement": board.movement,
            "image_prompt": board.image_prompt,
            "video_prompt": board.video_prompt,
            "sound_effect": board.sound_effect,
            "first_frame_image": board.first_frame_image,
            "last_frame_image": board.last_frame_image,
            "media_generation_token": board.media_generation_token,
            "motion": {key: value for key, value in board.motion.items() if key != "clip_source_frame"},
            "layers_json": board.layers_json,
            "character_ids": [character.id for character in board.characters],
        }
        for board in storyboards
    ]
    character_values = [
        {
            "id": character.id,
            "project_id": character.project_id,
            "name": character.name,
            "role_type": character.role_type,
            "role_description": character.role_description,
            "age": character.age,
            "appearance": character.appearance,
            "image_url": character.image_url,
            "reference_images_json": character.reference_images_json,
            "voice_style": character.voice_style,
            "voice_provider": character.voice_provider,
            "voice_id": character.voice_id,
            "sort_order": character.sort_order,
        }
        for character in characters
    ]
    encoded = json.dumps(
        {
            "episode_id": episode_id,
            "script_fingerprint": script_fingerprint(script or ""),
            "storyboards": storyboard_values,
            "characters": character_values,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass
class ComicPipelineOptions:
    style: Optional[str] = None
    landscape_drama: bool = False
    admission_wait_minutes: int = 0
    target_seconds: Optional[int] = None
    text_config_id: Optional[int] = None
    video_config_id: Optional[int] = None
    skip_existing_images: bool = True
    use_reference_chain: bool = True
    burn_subtitles: bool = True
    include_bgm: bool = True
    use_transitions: bool = True
    multi_voice: bool = True
    use_parallax: bool = True  # v3 默认开启真视差（之前是 False）
    profile: str = "publish"  # preview | publish
    hybrid_mode: bool = True
    hybrid_max_clips: int = 12  # v3：从 4 镜 → 12 镜图生视频（Agnes 免费，冲）
    face_lock: bool = True
    face_lock_max_retries: int = 2
    image_seed: Optional[int] = None
    dense_storyboard: bool = True
    min_shots: int = 12
    max_shots: int = 18
    lip_sync: bool = False
    lip_sync_engine: str = "none"
    lip_sync_on_hybrid_only: bool = True
    # v3 借鉴 Seedance Skill OS
    enable_ip_safe: bool = True  # 剧本 prep 前自动 IP 扫描+改写
    enable_recipe: bool = True  # 套用剧集类型模板
    enable_retry_protocol: bool = True  # 用 retry_protocol 决策树补充 face_lock 重试
    enable_sequence_state: bool = True  # 持久化集状态支持续写
    recipe_name: Optional[str] = None  # 例如 "xuanhuan" / "dushi" / None=不套用
    enable_visual_director: bool = True  # 默认追加漫剧视觉导演规则
    visual_director_name: Optional[str] = None  # None=按 recipe_name 自动选
    policy_warnings: list[str] = field(default_factory=list)


def _normalize_comic_prompt_profile(production: dict) -> tuple[dict, list[str]]:
    """Normalize persisted recipe/director selectors without aborting a run."""
    from .recipes import get_recipe
    from .visual_director import get_director

    normalized = dict(production)
    warnings: list[str] = []

    recipe_name = normalized.get("recipe_name")
    if recipe_name is None or (isinstance(recipe_name, str) and not recipe_name.strip()):
        normalized["recipe_name"] = None
    elif not isinstance(recipe_name, str):
        normalized["recipe_name"] = None
        warnings.append(f"comic_production.recipe_name 类型无效，已忽略：{type(recipe_name).__name__}")
    else:
        try:
            normalized["recipe_name"] = get_recipe(recipe_name.strip()).name
        except (TypeError, ValueError):
            normalized["recipe_name"] = None
            warnings.append(f"comic_production.recipe_name 值无效，已忽略：{recipe_name!r}")

    director_name = normalized.get("visual_director_name")
    if director_name is None or (isinstance(director_name, str) and not director_name.strip()):
        normalized["visual_director_name"] = None
    elif not isinstance(director_name, str):
        normalized["visual_director_name"] = None
        warnings.append(
            "comic_production.visual_director_name 类型无效，已忽略："
            f"{type(director_name).__name__}"
        )
    else:
        try:
            normalized["visual_director_name"] = get_director(director_name.strip()).name
        except (TypeError, ValueError):
            normalized["visual_director_name"] = None
            warnings.append(
                "comic_production.visual_director_name 值无效，已忽略："
                f"{director_name!r}"
            )
    return normalized, warnings


def comic_pipeline_options_from_production(
    prod: dict,
    *,
    style: Optional[str] = None,
    profile: Optional[str] = None,
    overrides: Optional[dict] = None,
) -> ComicPipelineOptions:
    from .production import DEFAULT_COMIC_PRODUCTION

    raw = {**DEFAULT_COMIC_PRODUCTION, **prod, **(overrides or {})}
    o, policy_warnings = _normalize_comic_prompt_profile(raw)
    return ComicPipelineOptions(
        style=style,
        video_config_id=o.get("video_config_id"),
        text_config_id=o.get("text_config_id"),
        landscape_drama=o.get("target") == "landscape_drama",
        admission_wait_minutes=o.get("admission_wait_minutes", 0) if o.get("target") == "landscape_drama" else 0,
        target_seconds=o.get("target_seconds") if o.get("target") == "landscape_drama" else None,
        skip_existing_images=bool(o.get("skip_existing_images", True)),
        burn_subtitles=bool(o.get("burn_subtitles", True)),
        include_bgm=bool(o.get("include_bgm", True)),
        use_transitions=bool(o.get("use_transitions", True)),
        multi_voice=bool(o.get("multi_voice", True)),
        use_parallax=bool(o.get("use_parallax", True)),
        profile=profile or str(o.get("default_profile", "publish")),
        hybrid_mode=bool(o.get("hybrid_mode", True)),
        hybrid_max_clips=int(o.get("hybrid_max_clips", 12)),
        face_lock=bool(o.get("face_lock", True)),
        face_lock_max_retries=int(o.get("face_lock_max_retries", 2)),
        image_seed=o.get("image_seed"),
        dense_storyboard=bool(o.get("dense_storyboard", True)),
        min_shots=int(o.get("min_shots", 12)),
        max_shots=int(o.get("max_shots", 18)),
        lip_sync=bool(o.get("lip_sync", False)),
        lip_sync_engine=str(o.get("lip_sync_engine", "none")),
        lip_sync_on_hybrid_only=bool(o.get("lip_sync_on_hybrid_only", True)),
        enable_ip_safe=bool(o.get("enable_ip_safe", True)),
        enable_recipe=bool(o.get("enable_recipe", True)),
        enable_retry_protocol=bool(o.get("enable_retry_protocol", True)),
        enable_sequence_state=bool(o.get("enable_sequence_state", True)),
        recipe_name=o.get("recipe_name"),
        enable_visual_director=bool(o.get("enable_visual_director", True)),
        visual_director_name=o.get("visual_director_name"),
        policy_warnings=policy_warnings,
    )


def comic_pipeline_options_for_project(
    project: Optional[Project],
    *,
    style: Optional[str] = None,
    profile: Optional[str] = None,
    overrides: Optional[dict] = None,
) -> ComicPipelineOptions:
    from .production import get_comic_production, infer_recipe_name_from_genre

    raw_production = dict(get_comic_production(project))
    raw_recipe = raw_production.get("recipe_name")
    recipe_was_unset = raw_recipe is None or (
        isinstance(raw_recipe, str) and not raw_recipe.strip()
    )
    production, profile_warnings = _normalize_comic_prompt_profile(raw_production)
    if recipe_was_unset:
        inferred_recipe = infer_recipe_name_from_genre(project.genre if project else None)
        if inferred_recipe:
            production["recipe_name"] = inferred_recipe
    options = comic_pipeline_options_from_production(
        production,
        style=style,
        profile=profile,
        overrides=overrides,
    )
    options.policy_warnings = [*profile_warnings, *options.policy_warnings]
    return options


def resolve_comic_pipeline_style(
    project: Optional[Project],
    opts: ComicPipelineOptions,
    *,
    explicit_style: Optional[str] = None,
) -> str:
    """Resolve one style consistently: explicit, valid recipe, then project."""
    selected = explicit_style or opts.style
    if selected:
        return selected
    if opts.enable_recipe and opts.recipe_name:
        from .recipes import get_recipe

        try:
            return get_recipe(opts.recipe_name).style
        except ValueError:
            pass
    return resolve_comic_style(project)


def apply_compose_profile(opts: ComicPipelineOptions) -> ComicPipelineOptions:
    if opts.profile == "preview":
        return replace(opts, burn_subtitles=False, include_bgm=False, use_transitions=False)
    return opts


from .images import resolve_local_image_path


async def prep_episode(
    db: AsyncSession,
    episode_id: int,
    *,
    style: Optional[str] = None,
    opts: Optional[ComicPipelineOptions] = None,
    on_segment_progress=None,
) -> dict:
    ep, characters = await load_episode_characters(db, episode_id)
    project = await db.get(Project, ep.project_id)
    o = opts or comic_pipeline_options_for_project(project, style=style)
    resolved_style = resolve_comic_pipeline_style(
        project,
        o,
        explicit_style=style,
    )
    prep_warnings: list[str] = list(o.policy_warnings)

    # v3 借鉴 #4：IP 安全扫描 + HIGH 风险词自动改写（失败降级为原样通过）
    if o.enable_ip_safe and ep.script_content:
        try:
            from .ip_safe import scan_and_rewrite

            ip_result = scan_and_rewrite(
                ep.script_content,
                replace_high=True,
                replace_medium=False,
            )
            if ip_result.high_count > 0:
                ep.script_content = ip_result.safe_text
                await db.commit()
                prep_warnings.append(f"IP扫描改写 {ip_result.high_count} 处HIGH风险词")
        except Exception as exc:
            logger.warning(f"IP扫描失败：{exc}")

    policy = resolve_comic_prompt_policy(
        style=resolved_style,
        enable_visual_director=o.enable_visual_director,
        visual_director_name=o.visual_director_name,
        recipe_name=o.recipe_name if o.enable_recipe else None,
    )
    prep_warnings.extend(warning for warning in policy.warnings if warning not in prep_warnings)

    from .timing import landscape_shot_range, plan_landscape_edits
    min_shots, max_shots = landscape_shot_range(o.target_seconds) if o.target_seconds else (o.min_shots, o.max_shots)
    segment_cache = None
    manager = AIManager(db)
    if o.landscape_drama and o.target_seconds and max_shots > 28:
        from .storyboard_checkpoints import StoryboardCheckpoints

        config = (await manager.get_text_provider(o.text_config_id)).config
        segment_cache = StoryboardCheckpoints(
            DATA_DIR / "comic_storyboard_checkpoints", episode_id, ep.script_content or "",
            (o.text_config_id, config.provider, config.model, config.base_url, config.endpoint),
        )
    last_segment = None

    async def report_segment(event):
        nonlocal last_segment
        if on_segment_progress:
            await on_segment_progress(event)
        last_segment = event

    raw_shots = await generate_comic_breakdown(
        ep.script_content or "",
        manager,
        character_names=[c.name for c in characters],
        min_shots=min_shots,
        max_shots=max_shots,
        dense_storyboard=o.dense_storyboard,
        landscape_drama=o.landscape_drama,
        target_seconds=o.target_seconds,
        text_config_id=o.text_config_id,
        on_segment_progress=report_segment,
        segment_cache=segment_cache,
    )
    scene_cards = await load_scene_cards(db, ep.project_id)
    shots = shots_from_enriched_breakdown(
        raw_shots,
        landscape_drama=o.landscape_drama,
        characters=characters,
        style=resolved_style,
        project=project,
        scene_cards=scene_cards,
    )
    if not shots:
        raise ValueError("未能从剧本解析出有效分镜")
    if o.landscape_drama and o.target_seconds:
        plan_landscape_edits(shots, o.target_seconds)

    char_by_name = {c.name: c for c in characters}
    old_stmt = select(Storyboard).where(Storyboard.episode_id == episode_id)
    old_result = await db.execute(old_stmt)
    for sb in old_result.scalars().all():
        await db.delete(sb)
    await db.flush()

    for idx, shot in enumerate(shots):
        sb = Storyboard(
            episode_id=episode_id,
            shot_number=idx + 1,
            scene_id=shot.get("scene_id"),
            description=shot.get("description") or "",
            shot_type=shot.get("shot_type") or "中景",
            movement=shot.get("movement") or "固定",
            image_prompt=shot.get("image_prompt"),
            video_prompt=shot.get("video_prompt"),
            motion={
                **({"landscape_drama": True, "script_hash": hashlib.sha256((ep.script_content or "").encode()).hexdigest()} if o.landscape_drama else {}),
                **({"frame_style": style} if o.landscape_drama and style else {}),
                **(shot.get("motion") or {"type": "static"}),
                **({"beat": shot["beat"]} if shot.get("beat") else {}),
            },
            dialogue=shot.get("dialogue", ""),
            duration=shot.get("duration", 3.0),
            status="prepped",
        )
        for name in shot.get("characters") or []:
            if name in char_by_name:
                sb.characters.append(char_by_name[name])
        if sb.image_prompt:
            sb.image_prompt, composition_warning = compose_positive_prompt_safely(
                sb.image_prompt,
                policy,
                shot_type=sb.shot_type,
            )
            if composition_warning and composition_warning not in prep_warnings:
                prep_warnings.append(composition_warning)
        db.add(sb)
    await db.flush()

    persisted_storyboards = list(
        (
            await db.execute(
                select(Storyboard)
                .where(Storyboard.episode_id == episode_id)
                .order_by(Storyboard.shot_number)
            )
        ).scalars().all()
    )
    story_report = evaluate_story_structure(persisted_storyboards)
    apply_story_review_hold(ep, story_report, profile=o.profile)

    if o.hybrid_mode or o.landscape_drama:
        from .hybrid import select_hybrid_shot_numbers

        hybrid_nums = set(
            select_hybrid_shot_numbers(
                persisted_storyboards,
                max_clips=o.hybrid_max_clips,
            )
        )
        for sb in persisted_storyboards:
            motion = dict(sb.motion or {"type": "static"})
            motion["render_mode"] = "i2v" if o.landscape_drama or sb.shot_number in hybrid_nums else "parallax"
            sb.motion = motion

    # Prep is intentionally allowed to persist a failing storyboard report so a
    # creator can inspect and repair it.  Only the paid stages consume the
    # result as a hard gate.
    stmt_quality = (
        select(Storyboard)
        .where(Storyboard.episode_id == episode_id)
        .order_by(Storyboard.shot_number)
    )
    prepared_storyboards = list((await db.execute(stmt_quality)).scalars().all())
    storyboard_quality = await persist_storyboard_quality_report(
        db, episode_id, prepared_storyboards,
    )
    await db.commit()

    if segment_cache:
        segment_cache.discard_after_commit()

    # v3 借鉴 #1：初始化 sequence state（文件系统持久化，失败降级）
    if o.enable_sequence_state:
        try:
            from .sequence_state import init_episode_state, save_state

            state = init_episode_state(
                episode_id=episode_id,
                episode_no=ep.episode_number or 0,
                project_id=ep.project_id,
                style=resolved_style,
                story_objective=(ep.title or "")[:30],
                final_story_outcome="",
                characters=[c.name for c in characters],
                total_shots=len(shots),
            )
            stmt_state = (
                select(Storyboard)
                .where(Storyboard.episode_id == episode_id)
                .order_by(Storyboard.shot_number)
            )
            hashes = {
                sb.shot_number: hashlib.sha256((sb.image_prompt or "").encode()).hexdigest()[:16]
                for sb in (await db.execute(stmt_state)).scalars().all()
            }
            for clip in state.pending_clips:
                if clip.shot_no in hashes:
                    clip.image_prompt_hash = hashes[clip.shot_no]
            save_state(state)
        except Exception as exc:
            logger.warning(f"sequence_state初始化失败：{exc}")

    hybrid_count = 0
    if o.hybrid_mode or o.landscape_drama:
        stmt_h = select(Storyboard).where(Storyboard.episode_id == episode_id)
        hybrid_count = sum(
            1
            for sb in (await db.execute(stmt_h)).scalars().all()
            if isinstance(sb.motion, dict) and sb.motion.get("render_mode") == "i2v"
        )
    stopped = o.profile == "publish" and story_report.has_blocking_issues
    return {
        "shots": len(shots),
        **({"storyboard_progress": last_segment} if last_segment else {}),
        "warnings": prep_warnings[:6],
        "style": resolved_style,
        "visual_director": policy.director_name,
        "hybrid_i2v_shots": hybrid_count,
        "story_quality": story_report.model_dump(mode="json"),
        "stopped": stopped,
        "review_required": stopped,
        "stop_reason": "story_structure" if stopped else None,
        "storyboard_quality": storyboard_quality,
    }


async def images_episode(
    db: AsyncSession,
    episode_id: int,
    *,
    skip_existing: bool = True,
    use_reference_chain: bool = True,
    opts: Optional[ComicPipelineOptions] = None,
    on_frame_progress=None,
) -> dict:
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise ValueError("集不存在")
    project = await db.get(Project, ep.project_id)
    o = opts or comic_pipeline_options_for_project(project)
    image_size = "1344x768" if o.landscape_drama else COMIC_IMAGE_SIZE
    resolved_style = resolve_comic_pipeline_style(project, o)
    policy = resolve_comic_prompt_policy(
        style=resolved_style,
        enable_visual_director=o.enable_visual_director,
        visual_director_name=o.visual_director_name,
        recipe_name=o.recipe_name if o.enable_recipe else None,
    )
    if o.landscape_drama:
        from .visual_director import visual_director_prompt_suffix

        policy = replace(policy, positive_suffix=(
            visual_director_prompt_suffix(policy.director_name) if policy.director_name else ""
        ))
    from .face_lock import (
        IMAGE_QC_PASS_SCORE,
        generate_image_with_controls,
        lock_face_prompt_suffix,
        portrait_refs_for_protagonist,
        project_image_seed,
        protagonist_for_shot,
        score_shot_image_quality,
        should_retry_image,
    )
    # Authorization always re-reads the database; do not feed this convenience
    # query back as a trusted snapshot.
    authorization = await paid_media_authorization(db, episode_id)
    gate_codes, storyboard_quality = authorization
    if gate_codes:
        return {
            "episode_id": episode_id,
            "generated": 0,
            "skipped": 0,
            "warnings": ["storyboard_quality_blocked: " + ",".join(gate_codes)],
            "storyboard_quality": storyboard_quality,
            "repair_codes": gate_codes,
        }
    storyboards = list(authorization.storyboard_snapshot) if isinstance(authorization, PaidMediaAuthorization) else []
    if not storyboards:
        # A monkeypatched legacy authorization is only used by tests; production
        # never treats an un-tokened result as permission to call a provider.
        return _authorization_changed_response(episode_id, storyboard_quality)
    storyboard_ids = tuple(sb.id for sb in storyboards)
    provider = await AIManager(db).get_image_provider()
    characters = list(authorization.character_snapshot)

    generated = 0
    skipped = 0
    retried = 0
    needs_human = 0
    warnings: list[str] = []
    failures = []
    warnings: list[str] = list(o.policy_warnings)
    warnings.extend(warning for warning in policy.warnings if warning not in warnings)
    prev_url: Optional[str] = None
    force = not skip_existing
    seed = int(o.image_seed) if o.image_seed is not None else (
        project_image_seed(project, "") if project and o.face_lock else 0
    )

    # InsightFace 脸对比（可选）：仅在装了 insightface 且开启 face_lock 时启用
    face_embedder = None
    portrait_cache: dict[str, Optional[str]] = {}
    if o.face_lock:
        from .face_compare import get_default_embedder

        face_embedder = get_default_embedder()

    async def _shot_face_similarity(candidate_url: str, protag) -> Optional[float]:
        if not face_embedder or not protag or not protag.image_url:
            return None
        from .face_compare import compare_images

        try:
            portrait_local = portrait_cache.get(protag.image_url)
            if portrait_local is None:
                portrait_local = str(await resolve_local_image_path(protag.image_url))
                portrait_cache[protag.image_url] = portrait_local
            shot_local = str(await resolve_local_image_path(candidate_url))
            return compare_images(portrait_local, shot_local, embedder=face_embedder)
        except Exception:
            return None

    frame_references = LandscapeFrameReferences()
    for index, sb in enumerate(storyboards):
        if on_frame_progress:
            await on_frame_progress(index, len(storyboards), sb.shot_number, generated, skipped, len(failures))
        if index and o.landscape_drama and use_reference_chain:
            await asyncio.to_thread(frame_references.observe, storyboards[index - 1])
        if not sb.image_prompt:
            if o.landscape_drama:
                failures.append({"shot_number": sb.shot_number, "error": "缺少首帧提示词，请检查分镜"})
            continue
        needs_new_frame = o.landscape_drama and sb.status in ("image_stale", "image_failed")
        if sb.first_frame_image and not force and not needs_new_frame:
            decision = await media_artifact.evaluate_reuse(
                db,
                kind="first_frame",
                storyboard_id=sb.id,
                expected_token=sb.media_generation_token,
            )
            if decision != media_artifact.REUSE_STALE:
                prev_url = sb.first_frame_image
                skipped += 1
                continue
        if not await paid_media_authorization_is_current(db, episode_id, authorization):
            return _authorization_changed_response(episode_id, storyboard_quality)
        names = [c.name for c in sb.characters]
        protag = protagonist_for_shot(characters, names) if o.face_lock else None
        if o.landscape_drama:
            if "frame_cast" in (sb.motion or {}):
                names = [p["name"] for p in sb.motion["frame_cast"]]
            protag = next((c for c in characters if c.name in names), None) if o.face_lock and len(names) == 1 else None
        max_attempts = (o.face_lock_max_retries + 1) if o.face_lock else 1
        urls: list[str] = []
        image_error = "图片服务未返回首帧"
        last_score: Optional[int] = None
        last_issues: list[str] = []
        retry_positive_overrides: list[str] = []
        retry_negative_override = ""
        suppress_refs = False  # v3：CHANGE_REFERENCE 决策后不再带参考图
        for attempt in range(1, max_attempts + 1):
            prompt = sb.image_prompt or ""
            localized_refs: list[str] = []
            if o.landscape_drama:
                prompt, localized_refs = await asyncio.to_thread(
                    landscape_frame_inputs, sb, characters, frame_references, use_reference_chain and not suppress_refs,
                    recipe_name=o.recipe_name if o.enable_recipe else None,
                    style=o.style,
                )
            elif use_reference_chain and not suppress_refs:
                refs = reference_urls_for_shot(names, characters, prev_url)
                if o.face_lock and protag:
                    refs = portrait_refs_for_protagonist(protag, refs)
                for ref in refs:
                    try:
                        localized_refs.append(localize_image_url(ref, "comic_refs"))
                    except Exception as exc:
                        warnings.append(f"镜{sb.shot_number}参考图失败：{str(exc)[:50]}")
            identity_parts: list[str] = []
            if localized_refs:
                identity_parts.append(append_reference_hints("", localized_refs))
            if o.face_lock:
                identity_parts.append(lock_face_prompt_suffix(protag))
            prompt, composition_warning = compose_positive_prompt_safely(
                prompt,
                policy,
                shot_type=sb.shot_type,
                retry_tail="\n".join(retry_positive_overrides),
                identity_tail="\n".join(identity_parts),
            )
            if composition_warning and composition_warning not in warnings:
                warnings.append(composition_warning)
            try:
                if not await paid_media_authorization_is_current(db, episode_id, authorization):
                    return _authorization_changed_response(episode_id, storyboard_quality)
                urls = await generate_image_with_controls(
                    provider,
                    prompt=prompt,
                    negative_prompt=merge_negative_prompts(
                        policy.negative_prompt,
                        retry_negative_override,
                    ),
                    seed=(seed + sb.shot_number + attempt) if o.face_lock and seed else None,
                    size=image_size,
                    preserve_references=o.landscape_drama,
                    reference_image_urls=localized_refs if localized_refs else None,
                )
            except Exception as exc:
                urls = []
                image_error = str(exc)[:160]
                warnings.append(f"镜{sb.shot_number}出图失败：{image_error}")
                break
            if not urls:
                warnings.append(f"镜{sb.shot_number}无图")
                break
            face_sim = await _shot_face_similarity(urls[0], protag)
            score, issues = score_shot_image_quality(
                has_protagonist_in_shot=bool(protag and names),
                protagonist_has_portrait=bool(protag and (protag.image_url or (o.landscape_drama and localized_refs))),
                prompt_len=len(prompt),
                attempt=attempt,
                face_similarity=face_sim,
            )
            last_score, last_issues = score, issues
            if should_retry_image(score, attempt, max_attempts):
                retried += 1
                # v3 借鉴 #2：retry_protocol 决策树补充 face_lock 重试（失败降级原行为）
                flag_human = False
                if o.enable_retry_protocol:
                    try:
                        from .retry_protocol import (
                            ActionType,
                            classify_failure,
                            decide_action,
                            retry_positive_prompt,
                            retry_negative_prompt,
                        )

                        failure = classify_failure(
                            quality_score=float(score) / 100.0 if score else None,
                            quality_flags=issues,
                        )
                        decision = decide_action(
                            failure=failure,
                            attempt_count=attempt,
                            max_attempts=max_attempts,
                        )
                        if decision.action == ActionType.FLAG_HUMAN_REVIEW:
                            warnings.append(
                                f"镜{sb.shot_number}失败{attempt}次转人工：{decision.human_review_reason}"
                            )
                            flag_human = True
                        elif decision.action == ActionType.SPLIT_INTO_TWO_SHOTS:
                            warnings.append(f"镜{sb.shot_number}构图冲突需拆镜（暂保留原图候选）")
                        elif decision.action == ActionType.CHANGE_REFERENCE:
                            suppress_refs = True
                            retry_positive = retry_positive_prompt(
                                failure=failure,
                                style=resolved_style,
                                focus_actor=names[0] if names else None,
                            )
                            if retry_positive not in retry_positive_overrides:
                                retry_positive_overrides.append(retry_positive)
                            retry_negative_override = merge_negative_prompts(
                                retry_negative_override,
                                retry_negative_prompt(
                                    failure,
                                    style=resolved_style,
                                    focus_actor=names[0] if names else None,
                                ),
                            )
                            warnings.append(f"镜{sb.shot_number}换参考图重试")
                        elif decision.action == ActionType.REWRITE_PROMPT:
                            retry_positive = retry_positive_prompt(
                                failure=failure,
                                style=resolved_style,
                                focus_actor=names[0] if names else None,
                            )
                            if retry_positive not in retry_positive_overrides:
                                retry_positive_overrides.append(retry_positive)
                            retry_negative_override = merge_negative_prompts(
                                retry_negative_override,
                                retry_negative_prompt(
                                    failure,
                                    style=resolved_style,
                                    focus_actor=names[0] if names else None,
                                ),
                            )
                        warnings.append(
                            f"镜{sb.shot_number}质检{score}分决策={decision.action.value}"
                        )
                    except Exception as exc:
                        logger.warning(f"retry_protocol失败：{exc}")
                        warnings.append(f"镜{sb.shot_number}质检{score}分重出：{';'.join(issues[:2])}")
                else:
                    warnings.append(f"镜{sb.shot_number}质检{score}分重出：{';'.join(issues[:2])}")
                # v3 借鉴 #1：记录失败次数到 sequence state
                if o.enable_sequence_state:
                    try:
                        from .sequence_state import mark_clip_rejected

                        mark_clip_rejected(
                            episode_id=episode_id,
                            shot_no=sb.shot_number,
                            failure_type="RETRY",
                        )
                    except Exception:
                        pass
                if flag_human:
                    break
                continue
            break
        if not urls:
            if o.landscape_drama:
                failures.append({"shot_number": sb.shot_number, "error": image_error})
                await db.execute(update(Storyboard).where(Storyboard.id == sb.id).values(status="image_failed"))
                await db.commit()
                authorization = await paid_media_authorization(db, episode_id)
            continue
        previous_frame = sb.first_frame_image
        try:
            image_url = await asyncio.to_thread(localize_generated_image, urls[0], episode_id, sb.shot_number)
        except Exception:
            image_url = urls[0]
        # 质检闭环终态：重试用尽仍未达标 → 标记 needs_human 交人工复核（图片仍保留兜底）。
        if o.face_lock and last_score is not None and last_score < IMAGE_QC_PASS_SCORE:
            status = "needs_human"
            needs_human += 1
            warnings.append(
                f"镜{sb.shot_number}质检{last_score}分仍不达标转人工：{';'.join(last_issues[:2])}"
            )
        else:
            status = "image_ready"
        await db.execute(
            update(Storyboard)
            .where(Storyboard.id == sb.id, Storyboard.episode_id == episode_id)
            .values(first_frame_image=image_url, status=status)
        )
        prev_url = image_url
        if o.landscape_drama:
            art = await media_artifact.record_and_finalize_current(
                db, kind="first_frame", generator="comic_images", generation_token=sb.media_generation_token,
                storyboard_id=sb.id, url=image_url,
            )
            values = {"first_frame_artifact_id": art.artifact_id}
            if previous_frame != image_url:
                values.update(video_url=None, composed_video_url=None)
                from .production_state import mark_downstream_stale
                await mark_downstream_stale(db, episode_id, "images", shot_numbers=[sb.shot_number],
                                            reason="首帧已更新")
            await db.execute(update(Storyboard).where(Storyboard.id == sb.id).values(**values))
        generated += 1
        await db.commit()
        authorization = await paid_media_authorization(db, episode_id)
        if authorization.blocker_codes:
            return {
                **_authorization_changed_response(
                    episode_id, authorization.storyboard_quality
                ),
                "repair_codes": list(authorization.blocker_codes),
                "warnings": [
                    "storyboard_quality_blocked: "
                    + ",".join(authorization.blocker_codes)
                ],
            }
        storyboard_quality = authorization.storyboard_quality
        characters = list(authorization.character_snapshot)

    # v3 借鉴 #1：每镜生成后更新 sequence state（失败降级不阻塞）
    if o.enable_sequence_state:
        try:
            from .sequence_state import load_state, mark_clip_accepted

            if load_state(episode_id) is not None:
                stmt_done = (
                    select(Storyboard)
                    .where(Storyboard.episode_id == episode_id)
                    .order_by(Storyboard.shot_number)
                )
                for sb in (await db.execute(stmt_done)).scalars().all():
                    if sb.first_frame_image and sb.status == "image_ready":
                        try:
                            mark_clip_accepted(
                                episode_id=episode_id,
                                shot_no=sb.shot_number,
                                image_url=sb.first_frame_image,
                                video_url=None,
                                observed_end_state=(sb.description or "")[:20],
                            )
                        except Exception:
                            pass  # 已 accepted 的镜重复标记会抛错，忽略
        except Exception as exc:
            logger.warning(f"sequence_state更新失败：{exc}")

    return {"generated": generated, "skipped": skipped, "retried": retried, "needs_human": needs_human,
            "warnings": warnings[:12], **({"failures": failures} if failures else {})}


async def render_landscape_shots(db, provider, storyboards, *, work_dir, characters, on_progress=None,
                                 audit_run_id=None, admission_wait_minutes=0, authorization=None):
    """每镜使用独立事务，仅重试未受理的队列满或账户速率限制。"""
    from .hybrid import VideoAdmissionDeferred, VideoBillingStop, ensure_hybrid_clip

    factory = async_sessionmaker(db.bind, expire_on_commit=False)
    slots = asyncio.Semaphore(2)
    items = {sb.shot_number: {"shot_number": sb.shot_number, "status": "waiting", "attempts": 0, "submissions": 0}
             for sb in storyboards}
    shot_ids = {sb.shot_number: sb.id for sb in storyboards}
    deadline = None
    billing_stop = None

    class AdmissionWaitExpired(TimeoutError):
        pass

    def remember_billing_stop(error):
        nonlocal billing_stop
        if billing_stop is None:
            billing_stop = error

    def check_submission_allowed():
        # Invoked only for a new POST; verified assets and accepted IDs can finish.
        if billing_stop is not None:
            raise VideoBillingStop(f"本轮暂停新提交：{billing_stop}")
        if deadline is not None and time.time() >= deadline:
            raise AdmissionWaitExpired("供应商拥塞等待时限已到，本镜未提交")

    def report(number, status, message):
        item = items[number]
        item.update(status=status, message=message)
        if status == "submitting":
            item["submissions"] += 1
        if on_progress:
            completed = sum(x["status"] in ("ready", "reused") for x in items.values())
            on_progress({"total": len(items), "completed": completed, "items": list(items.values())},
                        f"动作视频 {completed}/{len(items)} · 镜 {number} {message}")

    async def render(number):
        nonlocal deadline
        async with slots, factory() as session:
            item = items[number]
            item["attempts"] += 1
            item.pop("retry_at", None)
            report(number, "running", "检查已有视频和待处理任务")
            try:
                sb = (await session.execute(select(Storyboard).where(
                    Storyboard.id == shot_ids[number]
                ).options(selectinload(Storyboard.characters)))).scalar_one()
                frame, token, old_url = sb.first_frame_image, sb.media_generation_token, sb.video_url
                refs = reference_urls_for_shot([c.name for c in sb.characters], characters, None)
                # 渲染可能持续数分钟。编辑首帧或台词时，不能提交开始生成时的整份旧 motion。
                session.expunge(sb)
                sb.motion = {**(sb.motion or {}), "landscape_drama": True}
                await session.commit()

                async def authorize_submit():
                    return await paid_media_authorization_is_current(session, sb.episode_id, authorization)

                clip = await ensure_hybrid_clip(
                    provider, sb, work_dir=work_dir, reference_images=refs, db=session,
                    target_duration=min(8.0, max(5.0, float(sb.duration or 6.0))),
                    on_status=lambda state, note: report(number, state, note),
                    audit_run_id=audit_run_id,
                    before_submit=check_submission_allowed,
                    on_billing_stop=remember_billing_stop,
                    before_provider_submit=authorize_submit if authorization is not None else None,
                )
                if clip is None or not sb.video_url:
                    raise ValueError("缺少可用首帧或视频")
                # 释放复用检查的事务，并重新读取镜头，核对生成期间是否改稿。
                await session.commit()
                current = await session.get(Storyboard, sb.id)
                if (not current or current.first_frame_image != frame or current.media_generation_token != token
                        or current.video_url not in (old_url, sb.video_url)
                        or current.description != sb.description or current.dialogue != sb.dialogue):
                    raise ValueError("镜头在生成期间已修改，请按新分镜重试")
                reused = item["status"] == "reusing"
                if not reused:
                    current.motion = {**(current.motion or {}), "render_mode": "i2v", "clip_source_frame": frame}
                    current.video_url = sb.video_url
                    current.status = "video_ready"
                    art = await media_artifact.record_and_finalize_current(
                        session, kind="video", generator="comic_hybrid", generation_token=token,
                        url=current.video_url, storyboard_id=current.id,
                        metadata={"first_frame": frame, "model": getattr(getattr(provider, "config", None), "model", "")},
                    )
                    current.video_artifact_id = art.artifact_id
                    from .production_state import mark_downstream_stale
                    await mark_downstream_stale(session, current.episode_id, "clips", shot_numbers=[number],
                                                reason="横屏动作视频已更新")
                    await session.commit()
                item["video_url"] = sb.video_url
                report(number, "reused" if reused else "ready", "已复用" if reused else "已生成并保存")
            except Exception as exc:
                error = str(exc)[:500]
                item.setdefault("errors", []).append({"attempt": item["attempts"], "error": error})
                status = "wait_expired" if isinstance(exc, AdmissionWaitExpired) else "failed"
                if isinstance(exc, VideoBillingStop):
                    remember_billing_stop(exc)
                    status = "billing_blocked"
                elif isinstance(exc, VideoAdmissionDeferred):
                    status = exc.status
                    item["retry_at"] = exc.retry_at
                    if admission_wait_minutes in (30, 120) and deadline is None:
                        deadline = time.time() + admission_wait_minutes * 60
                if deadline is not None:
                    item["wait_deadline"] = deadline
                report(number, status, error)

    # 已受理的镜头优先进入查询，不让新提交的网络等待堵住恢复队列。
    remaining = sorted(items, key=lambda number: not any(work_dir.glob(f"shot_{number:03}_*.task")))
    retry_delays = iter(LANDSCAPE_QUEUE_RETRY_DELAYS)
    extended_delay = 60
    while remaining:
        await asyncio.gather(*(render(number) for number in remaining))
        if any(items[n]["status"] == "ready" for n in remaining):
            # A long episode may take many admissions. Back off on stalled rounds,
            # but a newly finished shot means the supplier is still making progress.
            retry_delays = iter(LANDSCAPE_QUEUE_RETRY_DELAYS)
            extended_delay = 60
        remaining = [number for number in remaining if items[number]["status"] in ("rate_limited", "queue_full")]
        if not remaining:
            break
        if billing_stop is not None:
            for number in remaining:
                report(number, "billing_blocked", f"本轮暂停新提交：{billing_stop}")
            break
        if deadline is not None and any(item["status"] == "failed" for item in items.values()):
            # A shot needs an edit or account repair before this episode can finish.
            break
        delay = extended_delay if deadline is not None else next(retry_delays, None)
        if delay is None:
            break
        now = time.time()
        retry_at = max(now + delay, *(items[n]["retry_at"] for n in remaining))
        wake_at = min(deadline, retry_at) if deadline is not None else retry_at
        delay = max(0, math.ceil(wake_at - now))
        for number in remaining:
            item = items[number]
            item["retry_at"] = retry_at
            next_step = (f"等候 {delay} 秒后自动重试" if deadline is not None or delay <= MAX_AUTOMATIC_ADMISSION_WAIT
                         else "等待时间超过自动重试上限，请在冷却结束后续跑")
            if deadline is not None and retry_at >= deadline:
                next_step = "下一次可提交时间在截止时刻之后，等待本次时限结束"
            report(number, item["status"], f"{item['errors'][-1]['error']} · {next_step}")
        if deadline is None and delay > MAX_AUTOMATIC_ADMISSION_WAIT:
            break
        await asyncio.sleep(delay)
        if deadline is not None and time.time() >= deadline:
            for number in remaining:
                reason = items[number]["errors"][-1]["error"]
                report(number, "wait_expired", f"供应商拥塞等待时限已到。{reason}")
            break
        extended_delay = min(600, extended_delay * 2)
    failures = [x for x in items.values() if x["status"] not in ("ready", "reused")]
    if failures:
        raise ValueError("图生视频未完成：" + "；".join(f"镜 {x['shot_number']} {x['message']}" for x in failures))
    return {"total": len(items), "completed": len(items), "items": list(items.values())}


async def compose_episode(db: AsyncSession, episode_id: int, opts: ComicPipelineOptions, *, on_clip_progress=None,
                          audit_run_id=None) -> dict:
    opts = apply_compose_profile(opts)
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise ValueError("集不存在")
    project = await db.get(Project, ep.project_id)
    genre = (project.genre or "") if project else ""

    authorization = await paid_media_authorization(db, episode_id)
    gate_codes, storyboard_quality = authorization
    if gate_codes:
        return {
            "episode_id": episode_id,
            "quality_blocked": True,
            "repair_codes": gate_codes,
            "storyboard_quality": storyboard_quality,
            "warnings": ["storyboard_quality_blocked: " + ",".join(gate_codes)],
        }
    storyboards = list(authorization.storyboard_snapshot) if isinstance(authorization, PaidMediaAuthorization) else []
    if not storyboards:
        return _authorization_changed_response(episode_id, storyboard_quality, compose=True)
    missing = [sb.shot_number for sb in storyboards if not sb.first_frame_image or
               (opts.landscape_drama and sb.status in ("image_stale", "image_failed"))]
    if missing:
        raise ValueError(f"缺图分镜: {missing}")

    characters = list(authorization.character_snapshot)

    export_dir = STORAGE_DIR / "exports" / f"comic_episode_{episode_id}"
    work_hybrid = export_dir / "hybrid_work"
    work_hybrid.mkdir(parents=True, exist_ok=True)
    hybrid_generated = 0
    hybrid_warnings: list[str] = []
    video_provider = None
    if opts.landscape_drama:
        from .quality_report import usable_drama_clip
        stmt = (select(Storyboard).where(Storyboard.episode_id == episode_id)
                .order_by(Storyboard.shot_number).options(selectinload(Storyboard.characters)))
        if not await paid_media_authorization_is_current(db, episode_id, authorization):
            return _authorization_changed_response(episode_id, storyboard_quality, compose=True)
        storyboards = list((await db.execute(stmt.execution_options(populate_existing=True))).scalars().all())
        video_provider = await AIManager(db).get_video_provider(opts.video_config_id)
        await db.commit()
        clips = await render_landscape_shots(db, video_provider, storyboards, work_dir=work_hybrid,
                                             characters=characters, on_progress=on_clip_progress, audit_run_id=audit_run_id,
                                             authorization=authorization,
                                             admission_wait_minutes=opts.admission_wait_minutes)
        hybrid_generated = sum(item["status"] == "ready" for item in clips["items"])
        storyboards = list((await db.execute(stmt.execution_options(populate_existing=True))).scalars().all())
        missing = [sb.shot_number for sb in storyboards if not usable_drama_clip(sb)]
        if missing:
            raise ValueError(f"合成前发现缺失或过期的动作视频，请修复镜头 {missing}")
        authorization = await paid_media_authorization(db, episode_id)
        if authorization.blocker_codes:
            return _authorization_changed_response(episode_id, authorization.storyboard_quality, compose=True)
        storyboards = list(authorization.storyboard_snapshot)
        if on_clip_progress:
            on_clip_progress(clips, "全部动作视频就绪，正在合成对白、字幕和画面")

    elif opts.hybrid_mode:
        try:
            if not await paid_media_authorization_is_current(db, episode_id, authorization):
                return _authorization_changed_response(episode_id, storyboard_quality, compose=True)
            manager = AIManager(db)
            video_provider = await (manager.get_video_provider(opts.video_config_id) if opts.video_config_id is not None else manager.get_video_provider())
        except ValueError as exc:
            hybrid_warnings.append(f"混剪跳过（无视频模型）: {str(exc)[:60]}")
        else:
            from .hybrid import generate_hybrid_batch

            # 收集需要 i2v 的 storyboard
            i2v_targets = [sb for sb in storyboards if isinstance(sb.motion, dict) and sb.motion.get("render_mode") == "i2v"]

            def _ref_fn(sb):
                names = [c.name for c in sb.characters]
                return reference_urls_for_shot(names, characters, None)

            def _dur_fn(sb):
                return min(8.0, max(5.0, float(sb.duration or 6.0)))

            dispatch_guard = asyncio.Lock()

            async def _before_hybrid_submit() -> bool:
                async with dispatch_guard:
                    return await paid_media_authorization_is_current(
                        db, episode_id, authorization
                    )

            if not await paid_media_authorization_is_current(db, episode_id, authorization):
                return _authorization_changed_response(episode_id, storyboard_quality, compose=True)
            results, errors = await generate_hybrid_batch(
                video_provider,
                i2v_targets,
                work_dir=work_hybrid,
                target_duration_fn=_dur_fn,
                reference_fn=_ref_fn,
                max_concurrency=2,
                before_provider_submit=_before_hybrid_submit,
                persist_results=False,
            )
            if any(isinstance(error, StoryboardAuthorizationChanged) for error in errors):
                return _authorization_changed_response(
                    episode_id, storyboard_quality, compose=True
                )
            hybrid_generated = sum(1 for r in results if r is not None)
            # 失败的镜 → 退回真视差
            for sb, clip, err in zip(i2v_targets, results, errors + [None] * (len(i2v_targets) - len(errors))):
                if clip is not None:
                    await db.execute(
                        update(Storyboard)
                        .where(
                            Storyboard.id == sb.id,
                            Storyboard.episode_id == episode_id,
                        )
                        .values(
                            video_url=(
                                f"/storage/comic/hybrid/{sb.episode_id}/"
                                f"shot_{sb.shot_number:03}.mp4"
                            ),
                            motion={**sb.motion, "render_mode": "i2v"},
                        )
                    )
                elif err is not None:
                    motion = {**sb.motion, "render_mode": "parallax"}
                    await db.execute(
                        update(Storyboard)
                        .where(
                            Storyboard.id == sb.id,
                            Storyboard.episode_id == episode_id,
                        )
                        .values(motion=motion)
                    )
                    hybrid_warnings.append(f"镜{sb.shot_number}图生视频失败，降级视差: {str(err)[:50]}")
            await db.commit()
            authorization = await paid_media_authorization(db, episode_id)
            if authorization.blocker_codes:
                return {
                    **_authorization_changed_response(
                        episode_id, authorization.storyboard_quality, compose=True
                    ),
                    "repair_codes": list(authorization.blocker_codes),
                    "warnings": [
                        "storyboard_quality_blocked: "
                        + ",".join(authorization.blocker_codes)
                    ],
                }
            storyboard_quality = authorization.storyboard_quality
            storyboards = list(authorization.storyboard_snapshot)
            characters = list(authorization.character_snapshot)

    shots = []
    for sb in storyboards:
        if not sb.first_frame_image:
            continue
        local = await resolve_local_image_path(sb.first_frame_image)
        if not local.exists():
            raise ValueError(f"分镜 {sb.shot_number} 本地图不存在")
        beat = sb.motion.get("beat") if isinstance(sb.motion, dict) else None
        motion = sb.motion or {"type": "static"}
        entry: dict[str, Any] = {
            "image": str(local),
            "dialogue": sb.dialogue or "",
            "motion": motion,
            "duration": sb.duration or 2.5,
            "beat": beat,
            "sound_effect": sb.sound_effect or "",
            "layers": sb.layers,
            "shot_number": sb.shot_number,
            "qc_status": sb.qc_status,
            "qc_detail": sb.qc_detail,
        }
        if sb.video_url:
            from ...api.video import _materialize_clip

            try:
                clip = await _materialize_clip(sb.video_url, work_hybrid / f"source_{sb.shot_number:03}.mp4")
            except Exception as exc:
                raise ValueError(f"分镜 {sb.shot_number} 的视频素材无法读取") from exc
            entry["pre_rendered_clip"] = str(clip)
        shots.append(entry)

    export_dir.mkdir(parents=True, exist_ok=True)
    out = export_dir / "episode.mp4"

    from .delivery_gate import (
        ComicDeliveryError,
        finish_compose_run,
        persist_compose_progress,
        resolve_comic_tts_provider,
    )
    from .production_state import create_run

    if not await paid_media_authorization_is_current(db, episode_id, authorization):
        return _authorization_changed_response(episode_id, storyboard_quality, compose=True)
    run = await create_run(db, episode_id, "compose", scope="all")
    await db.commit()

    async def _on_progress(checkpoint: dict, shot_update: Optional[dict]) -> None:
        await persist_compose_progress(episode_id, run.id, checkpoint, shot_update)

    tts_provider = await resolve_comic_tts_provider(db)

    try:
        result = await compose_comic_episode(
            shots,
            preserve_clip_duration=opts.landscape_drama,
            keep_version=True,
            reuse_voice=opts.landscape_drama,
            out_path=out,
            tts_provider=tts_provider,
            burn_subtitles=opts.burn_subtitles,
            include_bgm=opts.include_bgm,
            use_transitions=opts.use_transitions,
            multi_voice=opts.multi_voice,
            use_parallax=opts.use_parallax or opts.hybrid_mode,
            genre=genre,
            characters=characters,
            lip_sync=opts.lip_sync,
            lip_sync_engine=opts.lip_sync_engine,
            lip_sync_on_hybrid_only=opts.lip_sync_on_hybrid_only,
            on_progress=_on_progress,
            min_episode_seconds=0,
            size=(1920, 1080) if opts.landscape_drama else (1080, 1920),
            before_provider_submit=lambda: paid_media_authorization_is_current(db, episode_id, authorization),
            hongguo=opts.profile != "preview" and not opts.landscape_drama,
        )
    except StoryboardAuthorizationChanged:
        await finish_compose_run(run.id, status="failed")
        return _authorization_changed_response(episode_id, storyboard_quality, compose=True)
    except ComicDeliveryError as exc:
        await finish_compose_run(run.id, status="failed", error=exc)
        raise
    await finish_compose_run(run.id, status="succeeded")
    if opts.profile != "preview" and not opts.landscape_drama:
        from .hongguo import finalize_hongguo_release

        lufs = (result.audio_metrics or {}).get("integrated_lufs")
        await finalize_hongguo_release(db, episode_id, result.video_path, loudness_lufs=lufs)

    from .retention import estimate_retention_proxy

    total_dur = sum(float(s.duration or 2.5) for s in storyboards)
    retention = estimate_retention_proxy(storyboards, total_duration=total_dur)

    video_rel = result.video_path.relative_to(STORAGE_DIR)
    video_url = "/storage/" + video_rel.as_posix()
    res: dict[str, Any] = {
        "video_url": video_url,
        "profile": opts.profile,
        "audio_metrics": result.audio_metrics,
        "used_transitions": result.used_transitions,
        "multi_voice": result.multi_voice,
        "features": result.features,
        "hybrid_i2v_clips": hybrid_generated,
        "hybrid_warnings": hybrid_warnings[:6],
        "retention_proxy": retention,
    }
    if result.srt_path and result.srt_path.exists():
        srt_rel = result.srt_path.relative_to(STORAGE_DIR)
        res["subtitle_url"] = "/storage/" + srt_rel.as_posix()
    if getattr(result, "version_path", None):
        res["version_url"] = "/storage/" + result.version_path.relative_to(STORAGE_DIR).as_posix()
        first = next((sb for sb in storyboards if sb.first_frame_image), None)
        if first is not None:
            await db.execute(
                update(Storyboard)
                .where(Storyboard.id == first.id, Storyboard.episode_id == episode_id)
                .values(
                    composed_video_url=video_url,
                    subtitle_url=res.get("subtitle_url"),
                )
            )
        await db.commit()
    return res


@dataclass
class ComicPipelineResult:
    episode_id: int
    depth: str
    steps: list[str] = field(default_factory=list)
    prep: Optional[dict] = None
    images: Optional[dict] = None
    compose: Optional[dict] = None
    warnings: list[str] = field(default_factory=list)
    stopped: bool = False
    review_required: bool = False
    stop_reason: Optional[str] = None


def _paid_media_gate_codes(episode: Episode, storyboards: list | None = None) -> list[str]:
    """Return explicit evidence failures that must stop image-provider calls."""

    report = episode.quality_score if isinstance(episode.quality_score, dict) else {}
    codes: list[str] = []
    if not formal_report_matches_script(report, episode.script_content or ""):
        codes.append("storyboard_editorial_report_missing")
    elif not (
        report.get("passed") is True
        and isinstance(report.get("score"), (int, float))
        and float(report["score"]) >= 85
        and not report.get("stale")
        and not report.get("stale_reason")
    ):
        codes.append("storyboard_editorial_report_missing")

    storyboard_report = report.get("storyboard_quality")
    if not isinstance(storyboard_report, dict):
        codes.append("storyboard_quality_missing")
    elif storyboards is not None and not storyboard_report_matches_current_inputs(
        storyboard_report, episode.script_content or "", storyboards,
    ):
        existing_codes = [
            str(item.get("code"))
            for item in storyboard_report.get("blockers", [])
            if isinstance(item, dict) and item.get("code")
        ]
        codes.extend(existing_codes or ["storyboard_quality_failed"])
    elif storyboards is None and not (
        storyboard_report.get("passed") is True
        and isinstance(storyboard_report.get("score"), (int, float))
        and float(storyboard_report["score"]) >= STORYBOARD_THRESHOLD
        and isinstance(storyboard_report.get("blockers"), list)
        and isinstance(storyboard_report.get("warnings"), list)
        and isinstance(storyboard_report.get("timeline"), list)
        and isinstance(storyboard_report.get("mapped_beats"), list)
        and storyboard_report.get("threshold") == STORYBOARD_THRESHOLD
    ):
        existing_codes = [
            str(item.get("code"))
            for item in storyboard_report.get("blockers", [])
            if isinstance(item, dict) and item.get("code")
        ]
        codes.extend(existing_codes or ["storyboard_quality_failed"])
    return list(dict.fromkeys(codes))


async def persist_storyboard_quality_report(
    db: AsyncSession,
    episode_id: int,
    storyboards: list | None = None,
) -> dict[str, Any]:
    """CAS-merge only the named report, never overwriting a fresh formal review."""

    if storyboards is None:
        storyboards = list((await db.execute(
            select(Storyboard).where(Storyboard.episode_id == episode_id).order_by(Storyboard.shot_number)
        )).scalars().all()) if hasattr(db, "execute") else []
    for _attempt in range(3):
        current = (await db.execute(
            select(Episode).where(Episode.id == episode_id).execution_options(populate_existing=True)
        )).scalar_one()
        root = dict(current.quality_score or {})
        formal = root if formal_report_matches_script(root, current.script_content or "") else None
        storyboard_quality = evaluate_storyboard_quality(storyboards, formal)
        merged = dict(root)
        merged["storyboard_quality"] = storyboard_quality
        expected = Episode.quality_score.is_(None) if current.quality_score is None else Episode.quality_score == current.quality_score
        updated = await db.execute(
            update(Episode).where(Episode.id == episode_id, expected).values(quality_score=merged)
        )
        if updated.rowcount:
            await db.flush()
            return storyboard_quality
        # A concurrent session changed the JSON root after our read.  Re-read and
        # recompute against that formal fingerprint instead of assigning an old ORM snapshot.
        await db.refresh(current, attribute_names=["quality_score", "script_content"])
    # Fail closed if contention does not settle; callers still retain the storyboard.
    return evaluate_storyboard_quality(storyboards, None)


async def paid_media_authorization(
    db: AsyncSession,
    episode_id: int,
    storyboards: list | None = None,
) -> PaidMediaAuthorization:
    """Recompute canonical evidence before every paid/deeper media boundary.

    Persisted storyboard reports are audit artifacts, never authorization tokens:
    fingerprints prove identity but cannot prove somebody ran the evaluator.
    """
    # Never trust an old caller-owned ORM list.  This is the sole source of the
    # snapshot handed to paid provider loops.
    storyboards = list((await db.execute(
        select(Storyboard)
        .where(Storyboard.episode_id == episode_id)
        .order_by(Storyboard.shot_number)
        .options(selectinload(Storyboard.characters))
        .execution_options(populate_existing=True)
    )).scalars().all())
    episode = (await db.execute(
        select(Episode)
        .where(Episode.id == episode_id)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    characters = list((await db.execute(
        select(Character)
        .where(Character.project_id == episode.project_id)
        .order_by(Character.sort_order, Character.id)
        .execution_options(populate_existing=True)
    )).scalars().all()) if episode else []
    measured = await persist_storyboard_quality_report(db, episode_id, storyboards)
    blocker_codes = [
        str(item.get("code"))
        for item in measured.get("blockers", [])
        if isinstance(item, dict) and item.get("code")
    ]
    if measured.get("passed") is not True:
        blocker_codes.append("storyboard_quality_failed")
    storyboard_snapshot = tuple(
        FrozenStoryboardSnapshot.from_storyboard(board) for board in storyboards
    )
    character_snapshot = tuple(
        FrozenCharacterSnapshot.from_character(character) for character in characters
    )
    token = _paid_media_token(
        episode_id,
        (episode.script_content if episode else "") or "",
        storyboard_snapshot,
        character_snapshot,
    )
    return PaidMediaAuthorization(
        tuple(dict.fromkeys(blocker_codes)),
        measured,
        tuple(storyboards),
        storyboard_snapshot,
        character_snapshot,
        token,
    )


async def paid_media_authorization_is_current(
    db: AsyncSession, episode_id: int, authorization: PaidMediaAuthorization
) -> bool:
    """Revalidate the exact snapshot immediately before an external call."""
    if not isinstance(authorization, PaidMediaAuthorization):
        return False
    episode = (await db.execute(
        select(Episode)
        .where(Episode.id == episode_id)
        .execution_options(populate_existing=True)
    )).scalar_one_or_none()
    storyboards = list((await db.execute(
        select(Storyboard)
        .where(Storyboard.episode_id == episode_id)
        .order_by(Storyboard.shot_number)
        .options(selectinload(Storyboard.characters))
        .execution_options(populate_existing=True)
    )).scalars().all())
    characters = list((await db.execute(
        select(Character)
        .where(Character.project_id == episode.project_id)
        .order_by(Character.sort_order, Character.id)
        .execution_options(populate_existing=True)
    )).scalars().all()) if episode else []
    token = _paid_media_token(
        episode_id,
        (episode.script_content if episode else "") or "",
        tuple(FrozenStoryboardSnapshot.from_storyboard(board) for board in storyboards),
        tuple(FrozenCharacterSnapshot.from_character(character) for character in characters),
    )
    return token == authorization.token


def _authorization_changed_response(
    episode_id: int, storyboard_quality: dict[str, Any], *, compose: bool = False
) -> dict[str, Any]:
    codes = ["storyboard_quality_changed"]
    result = {
        "episode_id": episode_id,
        "repair_codes": codes,
        "storyboard_quality": storyboard_quality,
        "warnings": ["storyboard_quality_blocked: " + ",".join(codes)],
    }
    if compose:
        result["quality_blocked"] = True
    else:
        result.update({"generated": 0, "skipped": 0})
    return result


async def run_comic_episode_pipeline(
    db: AsyncSession,
    episode_id: int,
    depth: ComicDepth,
    options: Optional[ComicPipelineOptions] = None,
    *,
    on_progress: Optional[Any] = None,  # async (stage: str, progress: int, message: str) -> None
    on_segment_progress=None,
) -> ComicPipelineResult:
    """on_progress (可选)：每个主要阶段异步回调，用于实时更新进度条。"""
    if options is None:
        ep = await db.get(Episode, episode_id)
        project = await db.get(Project, ep.project_id) if ep else None
        opts = comic_pipeline_options_for_project(project)
    else:
        opts = options
    result = ComicPipelineResult(episode_id=episode_id, depth=depth)

    async def _emit(stage: str, progress: int, message: str) -> None:
        if on_progress:
            try:
                res = on_progress(stage, progress, message)
                if hasattr(res, "__await__"):
                    await res
            except Exception:
                pass

    if depth in ("prep", "full"):
        await _emit("prep", 15, "拆分镜…")
        ep = await db.get(Episode, episode_id)
        if not ep:
            raise ValueError("集不存在")
        if not (ep.script_content or "").strip():
            raise ValueError("该集无剧本，无法 prep")
        reuse_board = False
        if opts.landscape_drama and opts.skip_existing_images:
            motions = list((await db.execute(
                select(Storyboard.motion).where(Storyboard.episode_id == episode_id)
            )).scalars())
            script_hash = hashlib.sha256(ep.script_content.encode()).hexdigest()
            reuse_board = bool(motions) and all(
                (motion or {}).get("landscape_drama") and motion.get("script_hash", script_hash) == script_hash
                for motion in motions
            )
        if reuse_board:
            result.prep = {"reused": len(motions)}
        else:
            result.prep = await prep_episode(db, episode_id, style=opts.style, opts=opts,
                                             on_segment_progress=on_segment_progress)
        result.warnings.extend(result.prep.get("warnings") or [])
        result.steps.append("prep")
        await _emit("prep", 35, "分镜就绪")
        story_report = result.prep.get("story_quality") or {}
        if opts.profile == "publish" and story_report.get("has_blocking_issues") is True:
            result.stopped = True
            result.review_required = True
            result.stop_reason = "story_structure"
            result.warnings.extend(
                finding.get("message", "")
                for finding in story_report.get("findings") or []
                if finding.get("blocks_publish") and finding.get("message")
            )
            await _emit("review_required", 35, "故事结构需人工复核")
            return result

    if depth in ("images", "full"):
        ep = await db.get(Episode, episode_id)
        if not ep:
            raise ValueError("集不存在")
        if hasattr(db, "refresh"):
            await db.refresh(ep, attribute_names=["script_content", "quality_score"])
        authorization = await paid_media_authorization(db, episode_id)
        gate_codes, _audit = authorization
        if gate_codes:
            result.warnings.append(
                "storyboard_quality_blocked: " + ",".join(gate_codes)
            )
            return result
        await _emit("images", 40, "出图中…")
        async def frame_progress(index, total, number, generated, reused, failed):
            await _emit("images", 40 + round(24 * index / total),
                        f"首帧 {index}/{total} · 正在处理镜 {number}，已生成 {generated}、复用 {reused}、失败 {failed}")
        result.images = await images_episode(
            db,
            episode_id,
            skip_existing=opts.skip_existing_images,
            use_reference_chain=opts.use_reference_chain,
            opts=opts,
            on_frame_progress=frame_progress if opts.landscape_drama and on_progress else None,
        )
        if result.images.get("repair_codes"):
            result.warnings.extend(result.images.get("warnings") or [])
            return result
        if result.images.get("failures"):
            raise ValueError("首帧未完成：" + "；".join(
                f"镜 {item['shot_number']} {item['error']}" for item in result.images["failures"]))
        result.warnings.extend(result.images.get("warnings") or [])
        result.steps.append("images")
        await _emit("images", 65, f"出图完成 {result.images.get('generated', 0)} 张")

    if depth in ("compose", "full"):
        await _emit("compose", 70, "合成成片中…")
        result.compose = await compose_episode(db, episode_id, opts)
        if result.compose.get("quality_blocked"):
            result.warnings.extend(result.compose.get("warnings") or [])
            result.compose = None
            return result
        result.steps.append("compose")
        await _emit("compose", 95, "合成完成")

    return result
