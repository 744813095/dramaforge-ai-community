"""漫剧（动态漫）API：分镜准备 / 出图 / 整集合成。

编排链路：comic 服务 + AIManager。不依赖 app/api/video.py。
"""

import asyncio
import hashlib
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..config import STORAGE_DIR
from ..database import get_db
from ..models.character import Character
from ..models.project import Episode, Project
from ..models.storyboard import Storyboard
from ..models.comic_production import ComicProductionArtifact, ComicProductionRun
from ..ai.manager import AIManager
from ..ai.agents.comic_storyboard import generate_comic_breakdown
from ..services.comic.compose import compose_comic_episode
from ..services.comic.delivery_gate import (
    ComicDeliveryError,
    comic_publish_block_reason,
    finish_compose_run,
    persist_compose_progress,
    reclaim_stale_comic_runs,
    resolve_comic_tts_provider,
    voice_tag_path,
)
from ..services.comic.images import (
    append_reference_hints,
    LandscapeFrameReferences,
    is_remote_image,
    localize_generated_image,
    localize_image_url,
)
from ..services.comic.characters import generate_portraits_for_project
from .schemas import CharacterVersionRef
from ..services.comic.quality import (
    load_episode_characters,
    reference_urls_for_shot,
    shots_from_enriched_breakdown,
)
from ..services.comic.repair import repair_episode_storyboards
from ..services.comic.quality_report import (
    build_comic_episode_quality,
    missing_clip_shot_numbers,
    portrait_status_for_characters,
)
from ..services.bible.scenes import load_scene_cards
from ..services.bible.series import (
    get_series_bible,
    merge_bible_from_characters,
    save_series_bible,
)
from ..database import get_session_factory
from ..services.comic.dashboard import comic_dashboard
from ..services.comic.pipeline import (
    ComicDepth,
    ComicPipelineOptions,
    comic_pipeline_options_for_project,
    comic_pipeline_options_from_production,
    _paid_media_gate_codes,
    paid_media_authorization,
    paid_media_authorization_is_current,
    PaidMediaAuthorization,
    StoryboardAuthorizationChanged,
    persist_storyboard_quality_report,
    resolve_comic_pipeline_style,
    run_comic_episode_pipeline,
    compose_episode,
)
from ..services.comic.prompt_policy import (
    ComicPromptPolicy,
    compose_positive_prompt_safely,
    resolve_comic_prompt_policy,
)
from ..services.comic.face_lock import (
    generate_image_with_controls,
    lock_face_prompt_suffix,
    portrait_refs_for_protagonist,
    project_image_seed,
    protagonist_for_shot,
)
from ..services.comic.export_pack import build_episode_release_zip, build_project_release_zip
from ..services.comic.ab_compare import build_ab_compare_report
from ..services.comic.production import get_comic_production, save_comic_production
from ..services.comic.publish_pack import build_comic_publish_pack, scan_publish_pack_sensitive
from ..services.comic.tasks import claim_comic_task, comic_task_history, get_comic_task, latest_comic_task, update_comic_task
from ..services.media.constants import DEFAULT_SUBTITLE_MARGIN_V, HEAD_PAD
from ..services.media.publish_composer import PublishComposeError
from ..services.comic.production_state import (
    build_episode_production_state,
    create_run as create_production_run,
    mark_downstream_stale,
    serialize_run as serialize_production_run,
)
from ..services.comic.stage_runner import execute_stage_run
from ..services.comic.reference_group import (
    CharacterReferenceGroup,
    CharacterReferenceGroupUpdate,
    build_reference_group,
)
from ..services.comic.story_quality import (
    apply_story_review_hold,
    evaluate_story_structure,
)

router = APIRouter(prefix="/api/comic", tags=["comic"])


class ComicPrepRequest(BaseModel):
    style: Optional[str] = Field(default=None, description="manga | manhua | realistic")


class ComicImagesRequest(BaseModel):
    force: bool = False
    use_reference_chain: bool = True
    shot_numbers: Optional[list[int]] = None


class ComicComposeRequest(BaseModel):
    burn_subtitles: bool = True
    include_bgm: bool = True
    subtitle_margin_v: int = Field(default=DEFAULT_SUBTITLE_MARGIN_V, ge=40, le=160)
    use_transitions: bool = True
    multi_voice: bool = True
    use_parallax: bool = False
    profile: str = Field(default="publish", pattern="^(preview|publish)$")
    require_pre_rendered_clips: bool = False
    reuse_voice: bool = False


class ComicDialoguePatch(BaseModel):
    dialogue: str = ""


class ComicQcOverrideRequest(BaseModel):
    note: str = Field(min_length=1, max_length=200)


class ComicStageRunRequest(BaseModel):
    scope: Literal["all", "missing", "failed", "selected"] = "missing"
    mode: Optional[Literal["local", "ai"]] = None
    shot_numbers: list[int] = Field(default_factory=list)
    options: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_selection(self):
        if self.scope == "selected" and not self.shot_numbers:
            raise ValueError("selected 模式必须选择至少一个镜头")
        return self


class ComicEpisodeAutopilotRequest(BaseModel):
    depth: str = Field(default="full", pattern="^(prep|images|compose|full)$")
    skip_existing_images: bool = True
    style: Optional[str] = None
    burn_subtitles: bool = True
    include_bgm: bool = True
    use_transitions: bool = True
    multi_voice: bool = True
    use_parallax: bool = False
    profile: str = Field(default="publish", pattern="^(preview|publish)$")
    async_run: bool = False


class ComicProductionUpdate(BaseModel):
    comic_production: dict

    @model_validator(mode="after")
    def validate_admission_wait(self):
        value = self.comic_production.get("admission_wait_minutes", 0)
        if type(value) is not int or value not in (0, 30, 120):
            raise ValueError("供应商拥塞等待须选择快速失败、30 分钟或 120 分钟")
        return self


class ComicPortraitsGenerateRequest(BaseModel):
    character_ids: Optional[list[int]] = None
    skip_existing: bool = True
    targets: list[CharacterVersionRef] = Field(default_factory=list)


class ComicBibleUpdate(BaseModel):
    series_bible: dict


class ComicPrepRepairRequest(BaseModel):
    rebuild_image_prompts: bool = True
    max_scene_transitions: int = Field(default=3, ge=1, le=6)
    style: Optional[str] = Field(default=None, description="manga | manhua | realistic | live")
    stale_shot_numbers: list[int] = Field(default_factory=list)


@router.put(
    "/characters/{character_id}/reference-group",
    response_model=CharacterReferenceGroup,
)
async def update_character_reference_group(
    character_id: int,
    body: CharacterReferenceGroupUpdate,
    db: AsyncSession = Depends(get_db),
):
    character = await db.get(Character, character_id)
    if not character:
        raise HTTPException(404, "角色不存在")
    character.reference_images = body.stored_structure(character.reference_images)
    await db.flush()
    return build_reference_group(character)


def _provider_config_detail(exc: ValueError, provider_label: str) -> str:
    message = str(exc) or f"未配置默认{provider_label} AI 服务"
    if "Settings" not in message:
        message = f"{message}，请在 Settings 配置{provider_label} provider"
    return message


def _episode_value_error(exc: ValueError, *, validation_status: int = 422) -> HTTPException:
    message = str(exc) or "请求校验失败"
    if message == "集不存在":
        return HTTPException(404, "集不存在")
    return HTTPException(validation_status, message)


def _download_remote_image_sync(url: str, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    parsed = urlparse(url)
    suffix = Path(parsed.path).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
        suffix = ".png"
    filename = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + suffix
    out = dest_dir / filename
    if out.exists() and out.stat().st_size > 0:
        return out

    req = Request(url, headers={"User-Agent": "DramaForge/0.1"})
    with urlopen(req, timeout=60) as resp:
        data = resp.read()
    if not data:
        raise RuntimeError("远程图片为空")
    out.write_bytes(data)
    return out


async def _download_remote_image(url: str, dest_dir: Path) -> Path:
    return await asyncio.to_thread(_download_remote_image_sync, url, dest_dir)


async def _resolve_image_path(img: str) -> Path:
    if img.startswith("/storage/"):
        return STORAGE_DIR / img[len("/storage/") :]
    if is_remote_image(img):
        return await _download_remote_image(img, STORAGE_DIR / "comic_sources")
    return Path(img)


@router.get("/episodes/{episode_id}/production-state")
async def comic_production_state(episode_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await build_episode_production_state(db, episode_id)
    except ValueError as exc:
        raise _episode_value_error(exc) from exc


@router.get("/production-runs/{run_id}")
async def comic_production_run(run_id: str, db: AsyncSession = Depends(get_db)):
    run = await db.get(ComicProductionRun, run_id)
    if not run:
        raise HTTPException(404, "生产运行不存在")
    return serialize_production_run(run)


@router.get("/episodes/{episode_id}/artifacts")
async def comic_production_artifacts(
    episode_id: int,
    stage: Optional[str] = None,
    include_history: bool = True,
    db: AsyncSession = Depends(get_db),
):
    stmt = select(ComicProductionArtifact).where(ComicProductionArtifact.episode_id == episode_id)
    if stage:
        stmt = stmt.where(ComicProductionArtifact.stage == stage)
    if not include_history:
        stmt = stmt.where(ComicProductionArtifact.is_current.is_(True))
    artifacts = list((await db.execute(stmt.order_by(ComicProductionArtifact.created_at.desc()))).scalars().all())
    return {"episode_id": episode_id, "artifacts": [{
        "id": item.id, "run_id": item.run_id, "stage": item.stage, "kind": item.kind,
        "storyboard_id": item.storyboard_id, "shot_number": item.shot_number,
        "url": item.url, "metadata": item.metadata_json or {}, "is_current": item.is_current,
        "is_stale": item.is_stale, "stale_reason": item.stale_reason,
        "created_at": item.created_at.isoformat(),
    } for item in artifacts]}


async def _active_production_run(db: AsyncSession, episode_id: int) -> Optional[ComicProductionRun]:
    return (await db.execute(select(ComicProductionRun).where(
        ComicProductionRun.episode_id == episode_id,
        ComicProductionRun.status.in_(["queued", "running"]),
    ))).scalars().first()


@router.post("/episodes/{episode_id}/stages/{stage}/runs")
async def comic_start_stage_run(
    episode_id: int,
    stage: str,
    body: ComicStageRunRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    if stage not in {"script", "storyboard", "images", "clips", "compose"}:
        raise HTTPException(422, "未知生产步骤")
    if stage == "clips" and body.mode not in {"local", "ai"}:
        raise HTTPException(422, "镜头视频步骤必须选择 local 或 ai 模式")
    episode = await db.get(Episode, episode_id)
    if not episode:
        raise HTTPException(404, "集不存在")
    if stage == "clips" and body.mode == "local":
        project = await db.get(Project, episode.project_id)
        if get_comic_production(project).get("target") == "landscape_drama":
            raise HTTPException(422, "横屏剧情漫剧需要选择 AI 视频模式")
    await reclaim_stale_comic_runs(db)
    await db.commit()
    active = await _active_production_run(db, episode_id)
    if active:
        raise HTTPException(409, {"message": "该集已有生产步骤运行中", "run_id": active.id})
    run = await create_production_run(
        db, episode_id, stage, mode=body.mode, scope=body.scope,
        shot_numbers=body.shot_numbers, parameters=body.options,
    )
    await db.commit()
    background_tasks.add_task(execute_stage_run, run.id)
    return serialize_production_run(run)


@router.post("/production-runs/{run_id}/cancel")
async def comic_cancel_production_run(run_id: str, db: AsyncSession = Depends(get_db)):
    run = await db.get(ComicProductionRun, run_id)
    if not run:
        raise HTTPException(404, "生产运行不存在")
    if run.status in {"queued", "running"}:
        run.status = "cancelled"
        run.current_item = "用户已请求取消"
        await db.commit()
    return serialize_production_run(run)


@router.post("/production-runs/{run_id}/retry")
async def comic_retry_production_run(
    run_id: str, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db),
):
    await reclaim_stale_comic_runs(db)
    await db.commit()
    previous = await db.get(ComicProductionRun, run_id)
    if not previous:
        raise HTTPException(404, "生产运行不存在")
    active = await _active_production_run(db, previous.episode_id)
    if active:
        raise HTTPException(409, {"message": "该集已有生产步骤运行中", "run_id": active.id})

    failed_shots: list[int] = []
    summary = previous.output_summary or {}
    for failure in summary.get("failures") or []:
        if isinstance(failure, dict) and isinstance(failure.get("shot_number"), int):
            failed_shots.append(failure["shot_number"])
    context = previous.error_context or {}
    for key in ("failed_shot_numbers", "missing_shot_numbers"):
        failed_shots.extend(shot for shot in context.get(key) or [] if isinstance(shot, int))
    failed_shots = list(dict.fromkeys(failed_shots))
    parameters = dict(previous.parameters or {})
    if previous.stage == "compose":
        parameters["reuse_voice"] = True
    if failed_shots:
        retry_scope = "selected"
        retry_shots = failed_shots
        if previous.stage == "images" and previous.scope == "all":
            parameters["force"] = True
    else:
        retry_scope = previous.scope if previous.scope != "failed" else "missing"
        retry_shots = list(previous.shot_numbers or [])
    retry = await create_production_run(
        db, previous.episode_id, previous.stage, mode=previous.mode, scope=retry_scope,
        shot_numbers=retry_shots, parameters=parameters,
    )
    await db.commit()
    background_tasks.add_task(execute_stage_run, retry.id)
    return serialize_production_run(retry)


async def _render_storyboard_image(
    sb: Any,
    *,
    episode_id: int,
    characters: list[Any],
    provider,
    prev_url: Optional[str],
    use_chain: bool,
    force: bool,
    frame_references: Optional[LandscapeFrameReferences] = None,
    production: Optional[dict] = None,
    policy: ComicPromptPolicy,
    face_lock: bool,
    seed: Optional[int],
    diagnostics: list[str],
    before_provider_submit=None,
) -> tuple[Optional[str], Optional[str]]:
    """返回 (new_prev_url, warning_or_none)。"""
    if not sb.image_prompt:
        return prev_url, None
    if sb.first_frame_image and not force:
        return sb.first_frame_image, None

    landscape = bool((sb.motion or {}).get("landscape_drama"))
    prompt = sb.image_prompt
    names = [c.name for c in sb.characters]
    protagonist = protagonist_for_shot(characters, names) if face_lock else None
    localized_refs = []
    if landscape:
        from ..services.comic.images import landscape_frame_inputs
        from ..services.comic.visual_director import visual_director_prompt_suffix

        preset = production or {}
        recipe_name = preset.get("recipe_name") if preset.get("enable_recipe", True) else None
        director_enabled = preset.get("enable_visual_director") is not False
        director_name = (preset.get("visual_director_name") or recipe_name) if director_enabled else None
        landscape_policy = resolve_comic_prompt_policy(
            style="", recipe_name=recipe_name, visual_director_name=director_name,
            enable_visual_director=director_enabled,
        )
        prompt, localized_refs = await asyncio.to_thread(
            landscape_frame_inputs, sb, characters, frame_references or LandscapeFrameReferences(), use_chain,
            recipe_name=recipe_name,
        )
        name = landscape_policy.director_name
        policy = ComicPromptPolicy(
            name, visual_director_prompt_suffix(name) if name else "", landscape_policy.negative_prompt,
        )
    elif use_chain:
        refs = reference_urls_for_shot(names, characters, prev_url or (sb.motion or {}).get("direction_reference"))
        if face_lock and protagonist:
            refs = portrait_refs_for_protagonist(protagonist, refs)
        for ref in refs:
            try:
                localized_refs.append(localize_image_url(ref, "comic_refs"))
            except Exception as exc:
                return prev_url, f"镜{sb.shot_number}参考图下载失败：{str(exc)[:60]}"

    identity_parts: list[str] = []
    if localized_refs:
        identity_parts.append(append_reference_hints("", localized_refs))
    if face_lock:
        identity_parts.append(lock_face_prompt_suffix(protagonist))
    prompt, composition_warning = compose_positive_prompt_safely(
        prompt,
        policy,
        shot_type=sb.shot_type,
        identity_tail="\n".join(identity_parts),
    )
    if composition_warning and composition_warning not in diagnostics:
        diagnostics.append(composition_warning)

    if before_provider_submit is not None and not await before_provider_submit():
        raise StoryboardAuthorizationChanged("storyboard_quality_changed")
    try:
        urls = await generate_image_with_controls(
            provider,
            prompt=prompt,
            negative_prompt=policy.negative_prompt,
            seed=(seed + sb.shot_number) if seed is not None else None,
            size="1344x768" if landscape else "768x1344",
            preserve_references=landscape,
            reference_image_urls=localized_refs if localized_refs else None,
        )
    except Exception as exc:
        return prev_url, f"镜{sb.shot_number}出图失败：{str(exc)[:80]}"

    if not urls:
        return prev_url, f"镜{sb.shot_number}：模型未返回图片"

    try:
        image_url = localize_generated_image(urls[0], episode_id, sb.shot_number)
    except Exception:
        image_url = urls[0]
    return image_url, None


@router.get("/projects/{project_id}/bible")
async def comic_get_bible(project_id: int, db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    return {"project_id": project_id, "series_bible": get_series_bible(project)}


@router.put("/projects/{project_id}/bible")
async def comic_put_bible(
    project_id: int,
    body: ComicBibleUpdate,
    db: AsyncSession = Depends(get_db),
):
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    saved = await save_series_bible(db, project, body.series_bible)
    return {"project_id": project_id, "series_bible": saved}


@router.post("/projects/{project_id}/bible/sync-from-characters")
async def comic_sync_bible(project_id: int, db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    stmt = select(Character).where(Character.project_id == project_id).order_by(Character.sort_order)
    result = await db.execute(stmt)
    characters = list(result.scalars().all())
    merged = merge_bible_from_characters(project, characters, preserve_manual=True)
    saved = await save_series_bible(db, project, merged)
    return {"project_id": project_id, "series_bible": saved, "character_count": len(characters)}


@router.post("/episodes/{episode_id}/prep/repair")
async def comic_prep_repair(
    episode_id: int,
    db: AsyncSession = Depends(get_db),
    body: Optional[ComicPrepRepairRequest] = None,
):
    try:
        return await repair_episode_storyboards(
            db,
            episode_id,
            max_scene_transitions=body.max_scene_transitions if body else 3,
            rebuild_image_prompts=body.rebuild_image_prompts if body else True,
            style=body.style if body else None,
            stale_shot_numbers=body.stale_shot_numbers if body else [],
        )
    except ValueError as exc:
        raise _episode_value_error(exc) from exc


@router.get("/episodes/{episode_id}/quality")
async def comic_episode_quality(episode_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await build_comic_episode_quality(db, episode_id)
    except ValueError as exc:
        raise _episode_value_error(exc, validation_status=400) from exc


@router.get("/episodes/{episode_id}/face-consistency")
async def comic_face_consistency(episode_id: int, db: AsyncSession = Depends(get_db)):
    """InsightFace 角色一致性体检：逐镜对比主角立绘与分镜图主脸。

    未安装 InsightFace 时 available=false（不报错，前端据此提示）。
    """
    from ..services.comic.face_compare import evaluate_episode_face_consistency

    try:
        return await evaluate_episode_face_consistency(db, episode_id)
    except ValueError as exc:
        raise _episode_value_error(exc, validation_status=400) from exc


@router.get("/episodes/{episode_id}/images/status")
async def comic_images_status(episode_id: int, db: AsyncSession = Depends(get_db)):
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise HTTPException(404, "集不存在")
    stmt = (
        select(Storyboard)
        .where(Storyboard.episode_id == episode_id)
        .order_by(Storyboard.shot_number)
    )
    result = await db.execute(stmt)
    storyboards = result.scalars().all()

    shots = []
    pending = []
    for sb in storyboards:
        shots.append({
            "storyboard_id": sb.id,
            "shot_number": sb.shot_number,
            "status": sb.status,
            "first_frame_image": sb.first_frame_image,
        })
        if not sb.first_frame_image:
            pending.append(sb.shot_number)
    return {
        "episode_id": episode_id,
        "shots": shots,
        "pending_shot_numbers": pending,
    }


@router.get("/projects/{project_id}/portraits/status")
async def comic_portraits_status(project_id: int, db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    stmt = select(Character).where(Character.project_id == project_id).order_by(Character.sort_order)
    result = await db.execute(stmt)
    characters = list(result.scalars().all())
    return {"project_id": project_id, **portrait_status_for_characters(characters)}


@router.post("/projects/{project_id}/portraits/generate")
async def comic_portraits_generate(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    body: Optional[ComicPortraitsGenerateRequest] = None,
):
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    try:
        return await generate_portraits_for_project(
            db,
            project_id,
            character_ids=body.character_ids if body else None,
            skip_existing=body.skip_existing if body else True,
            targets=body.targets if body else None,
        )
    except ValueError as exc:
        raise HTTPException(400, _provider_config_detail(exc, "图片")) from exc


@router.post("/episodes/{episode_id}/prep")
async def prep_comic_episode(
    episode_id: int,
    db: AsyncSession = Depends(get_db),
    body: Optional[ComicPrepRequest] = None,
):
    """从剧本拆解漫剧分镜，写入 storyboards（含角色绑定与高质量 image_prompt）。"""
    return await _prep_comic_episode(episode_id, db, body)


async def _prep_comic_episode(episode_id, db, body, *, on_segment_progress=None):
    try:
        ep, characters = await load_episode_characters(db, episode_id)
    except ValueError:
        raise HTTPException(404, "集不存在") from None

    project = await db.get(Project, ep.project_id)
    production = get_comic_production(project)
    if production.get("target") == "landscape_drama":
        from ..services.comic.pipeline import prep_episode
        selected_style = body.style if body else None
        options = comic_pipeline_options_from_production(production, style=selected_style)
        try:
            return await prep_episode(db, episode_id, style=selected_style, opts=options, on_segment_progress=on_segment_progress)
        except ValueError as exc:
            raise _episode_value_error(exc) from exc
        except RuntimeError as exc:
            raise HTTPException(502, str(exc)) from exc
    requested_style = body.style if body and body.style else None
    options = comic_pipeline_options_for_project(project, style=requested_style)
    style = resolve_comic_pipeline_style(
        project,
        options,
        explicit_style=requested_style,
    )
    policy = resolve_comic_prompt_policy(
        style=style,
        enable_visual_director=options.enable_visual_director,
        visual_director_name=options.visual_director_name,
        recipe_name=options.recipe_name if options.enable_recipe else None,
    )
    prep_warnings = list(options.policy_warnings)
    prep_warnings.extend(
        warning for warning in policy.warnings if warning not in prep_warnings
    )
    char_names = [c.name for c in characters]

    try:
        raw_shots = await generate_comic_breakdown(
            ep.script_content or "",
            AIManager(db),
            character_names=char_names,
        )
    except ValueError as exc:
        raise HTTPException(400, _provider_config_detail(exc, "文本")) from exc
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc

    scene_cards = await load_scene_cards(db, ep.project_id)
    try:
        shots = shots_from_enriched_breakdown(
            raw_shots,
            characters=characters,
            style=style,
            project=project,
            scene_cards=scene_cards,
        )
    except ValueError as exc:
        raise _episode_value_error(exc) from exc
    if not shots:
        raise HTTPException(400, "未能从剧本解析出有效分镜")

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
    apply_story_review_hold(ep, story_report, profile="publish")
    await db.commit()
    stopped = story_report.has_blocking_issues
    storyboard_quality = await persist_storyboard_quality_report(db, episode_id)
    await db.commit()
    return {
        "episode_id": episode_id,
        "episode_status": ep.status,
        "shots": len(shots),
        "style": style,
        "visual_director": policy.director_name,
        "quality": "high",
        "character_count": len(characters),
        "story_quality": story_report.model_dump(mode="json"),
        "stopped": stopped,
        "review_required": stopped,
        "stop_reason": "story_structure" if stopped else None,
        "storyboard_quality": storyboard_quality,
        "warnings": prep_warnings[:10],
    }


def _native_voice_video(sb: Storyboard) -> Path:
    from ..services.comic.quality_report import usable_drama_clip
    if not (sb.motion or {}).get("landscape_drama") or not usable_drama_clip(sb) or not sb.video_url.startswith("/storage/"):
        raise HTTPException(422, f"镜 {sb.shot_number} 缺少当前可用的横屏动作视频")
    return STORAGE_DIR / sb.video_url.removeprefix("/storage/")


class NativeVoiceSelection(BaseModel):
    sha256: str = Field(min_length=64, max_length=64)
    dialogue: str
    start: float = Field(ge=0)
    end: float = Field(gt=0)


@router.get("/episodes/{episode_id}/shots/{shot_number}/native-dialogue")
async def inspect_comic_native_voice(episode_id: int, shot_number: int, db: AsyncSession = Depends(get_db)):
    from ..services.comic.native_dialogue import inspect_native_dialogue
    sb = await db.scalar(select(Storyboard).where(Storyboard.episode_id == episode_id, Storyboard.shot_number == shot_number))
    if sb is None or not (sb.dialogue or "").strip():
        raise HTTPException(422, f"镜 {shot_number} 没有可核对的对白")
    try:
        result = await inspect_native_dialogue(_native_voice_video(sb))
    except ValueError as exc:
        raise HTTPException(422, f"镜 {shot_number}：{exc}") from exc
    return {**result, "video_url": sb.video_url, "dialogue": sb.dialogue.strip()}


@router.put("/episodes/{episode_id}/shots/{shot_number}/native-dialogue")
async def select_comic_native_voice(episode_id: int, shot_number: int, body: Optional[NativeVoiceSelection] = None,
                                    db: AsyncSession = Depends(get_db)):
    from ..services.comic.native_dialogue import validate_native_review
    sb = await db.scalar(select(Storyboard).where(Storyboard.episode_id == episode_id, Storyboard.shot_number == shot_number))
    if sb is None:
        raise HTTPException(404, "分镜不存在")
    motion = dict(sb.motion or {})
    if body:
        info = await inspect_comic_native_voice(episode_id, shot_number, db)
        review = body.model_dump()
        try:
            validate_native_review(info, review, info["dialogue"])
            cut = motion.get("dialogue_cut_at")
            if cut is not None and not review["start"] < cut < review["end"]:
                raise ValueError("现有跨镜切点不在原声选区内，请先调整切点")
        except ValueError as exc:
            raise HTTPException(422, f"镜 {shot_number}：{exc}") from exc
        motion["native_dialogue"] = review
    else:
        motion.pop("native_dialogue", None)
    sb.motion = motion
    await mark_downstream_stale(db, episode_id, "clips", shot_numbers=[shot_number], reason="对白声源已修改")
    await db.commit()
    return {"shot_number": shot_number, "voice_source": "clip" if body else "tts"}


@router.post("/episodes/{episode_id}/shots/{shot_number}/voice-preview")
async def preview_comic_voice(episode_id: int, shot_number: int, db: AsyncSession = Depends(get_db)):
    from ..services.comic.tts import render_voiced_line, retime_voiced_line

    sb = (await db.execute(select(Storyboard).where(
        Storyboard.episode_id == episode_id, Storyboard.shot_number == shot_number
    ))).scalar_one_or_none()
    if not sb or not (sb.dialogue or "").strip():
        raise HTTPException(400, "此镜没有对白")
    review = (sb.motion or {}).get("native_dialogue")
    if review:
        from ..services.comic.native_dialogue import extract_native_dialogue
        try:
            path = await extract_native_dialogue(_native_voice_video(sb), STORAGE_DIR / "exports" / f"comic_episode_{episode_id}" / "voices",
                                                review, sb.dialogue)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(422, f"镜 {shot_number}：{exc}") from exc
        return {"audio_url": "/storage/" + path.relative_to(STORAGE_DIR).as_posix()}
    provider = await resolve_comic_tts_provider(db)
    if provider is None:
        raise HTTPException(400, "没有可用配音服务")
    path = await render_voiced_line(
        STORAGE_DIR / "exports" / f"comic_episode_{episode_id}" / "voices", sb.dialogue,
        (sb.motion or {}).get("voice_id") or "", provider,
    )
    path = await retime_voiced_line(path, path.parent, (sb.motion or {}).get("voice_rate", 1.0))
    return {"audio_url": "/storage/" + path.relative_to(STORAGE_DIR).as_posix()}


class ComicReframe(BaseModel):
    zoom: float = Field(ge=1, le=3)
    center_x: float = Field(ge=0, le=1)
    center_y: float = Field(ge=0, le=1)


class ComicShotDirection(BaseModel):
    reframe: Optional[ComicReframe] = None
    performance_direction: Optional[str] = Field(default=None, max_length=1400)
    dialogue_cut_at: Optional[float] = Field(default=None, gt=0, le=10)
    edit_seconds: Optional[float] = Field(default=None, ge=0.8, le=5)
    description: Optional[str] = Field(default=None, min_length=1, max_length=3000)
    shot_type: Optional[str] = None
    voice_id: Optional[str] = None
    voice_start: Optional[float] = Field(default=None, ge=0, le=10)
    voice_rate: Optional[float] = Field(default=None, ge=0.8, le=1.25)


@router.put("/episodes/{episode_id}/shots/{shot_number}/direction")
async def update_shot_direction(episode_id: int, shot_number: int, body: ComicShotDirection,
                                db: AsyncSession = Depends(get_db)):
    shot = (await db.execute(select(Storyboard).where(
        Storyboard.episode_id == episode_id, Storyboard.shot_number == shot_number
    ))).scalar_one_or_none()
    if shot is None:
        raise HTTPException(404, "分镜不存在")
    if "reframe" in body.model_fields_set:
        motion = dict(shot.motion or {})
        if not motion.get("landscape_drama"):
            raise HTTPException(422, "局部取景仅用于横屏剧情动作镜头")
        framing = body.reframe.model_dump() if body.reframe and body.reframe.zoom > 1 else None
        if motion.get("reframe") != framing:
            if framing:
                motion["reframe"] = framing
            else:
                motion.pop("reframe", None)
            shot.motion = motion
            await mark_downstream_stale(db, episode_id, "clips", shot_numbers=[shot_number], reason="镜头取景已修改")
    direction = body.description.strip() if body.description is not None else shot.description
    if body.description is not None and not direction:
        raise HTTPException(422, "请输入镜头动作")
    if shot.description != direction or (body.shot_type and shot.shot_type != body.shot_type):
        if shot.first_frame_image:
            shot.motion = {**(shot.motion or {}), "direction_reference": shot.first_frame_image}
        shot.motion = {k: v for k, v in (shot.motion or {}).items() if k not in {"first_frame_pose", "performance_direction"}}
        shot.description = direction
        shot.shot_type = body.shot_type or shot.shot_type
        shot.first_frame_image = None
        shot.video_url = None
        shot.status = "image_stale"
        await mark_downstream_stale(db, episode_id, "storyboard", shot_numbers=[shot_number], reason="镜头调度已修改")
    if body.performance_direction is not None:
        shot.motion = {**(shot.motion or {}), "performance_direction": body.performance_direction}
        shot.video_url = None
        await mark_downstream_stale(db, episode_id, "images", shot_numbers=[shot_number], reason="表演动作已修改")
    if "dialogue_cut_at" in body.model_fields_set or body.voice_start is not None:
        motion = dict(shot.motion or {})
        cut_at = body.dialogue_cut_at if "dialogue_cut_at" in body.model_fields_set else motion.get("dialogue_cut_at")
        if cut_at is not None:
            if not (shot.dialogue or "").strip():
                raise HTTPException(422, f"镜 {shot_number} 没有对白，无法设置跨镜切点")
            start = body.voice_start if body.voice_start is not None else motion.get("voice_start", HEAD_PAD)
            if motion.get("native_dialogue"):
                start = motion["native_dialogue"]["start"]
            if cut_at <= start:
                raise HTTPException(422, f"镜 {shot_number} 的切点必须晚于开口时间 {start:g} 秒")
            if "dialogue_cut_at" in body.model_fields_set:
                next_shot = await db.scalar(select(Storyboard.id).where(
                    Storyboard.episode_id == episode_id, Storyboard.shot_number > shot_number
                ).limit(1))
                if next_shot is None:
                    raise HTTPException(422, f"镜 {shot_number} 是最后一镜，后面没有承接对白的镜头")
        if "dialogue_cut_at" in body.model_fields_set and motion.get("dialogue_cut_at") != cut_at:
            if cut_at is None:
                motion.pop("dialogue_cut_at", None)
            else:
                motion["dialogue_cut_at"] = cut_at
            shot.motion = motion
            await mark_downstream_stale(db, episode_id, "clips", shot_numbers=[shot_number], reason="对白切点已修改")
    if body.voice_start is not None:
        shot.motion = {**(shot.motion or {}), "voice_start": body.voice_start}
    if body.voice_rate is not None:
        shot.motion = {**(shot.motion or {}), "voice_rate": body.voice_rate}
    if body.edit_seconds is not None and body.edit_seconds != (shot.motion or {}).get("edit_seconds"):
        shot.duration = body.edit_seconds
        shot.motion = {**(shot.motion or {}), "edit_seconds": body.edit_seconds}
        await mark_downstream_stale(db, episode_id, "clips", shot_numbers=[shot_number], reason="镜头剪辑长度已修改")
    if body.voice_start is not None or body.voice_rate is not None or body.voice_id is not None:
        await mark_downstream_stale(db, episode_id, "clips", shot_numbers=[shot_number], reason="镜头配音已修改")
    if body.voice_id is not None:
        shot.motion = {**(shot.motion or {}), "voice_id": body.voice_id}
    await db.commit()
    return {"shot_number": shot_number, "status": shot.status}


@router.post("/episodes/{episode_id}/images")
async def generate_comic_images(
    episode_id: int,
    db: AsyncSession = Depends(get_db),
    body: Optional[ComicImagesRequest] = None,
):
    return await _generate_comic_images(episode_id, db, body)


async def _generate_comic_images(episode_id, db, body=None, *, persist_result=True):
    """顺序出图：上一镜 + 角色立绘参考链，提升跨镜一致性。"""
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise HTTPException(404, "集不存在")

    project = await db.get(Project, ep.project_id)
    options = comic_pipeline_options_for_project(project)
    resolved_style = resolve_comic_pipeline_style(project, options)
    policy = resolve_comic_prompt_policy(
        style=resolved_style,
        enable_visual_director=options.enable_visual_director,
        visual_director_name=options.visual_director_name,
        recipe_name=options.recipe_name if options.enable_recipe else None,
    )
    seed = (
        int(options.image_seed)
        if options.image_seed is not None
        else project_image_seed(project, "") if project and options.face_lock else None
    )

    force = bool(body.force) if body else False
    use_chain = body.use_reference_chain if body else True
    shot_filter = set(body.shot_numbers) if body and body.shot_numbers else None

    authorization = await paid_media_authorization(db, episode_id)
    gate_codes, storyboard_quality = authorization
    if gate_codes:
        return {
            "episode_id": episode_id,
            "generated": 0,
            "skipped": 0,
            "reference_chain": use_chain,
            "shot_numbers": list(shot_filter) if shot_filter else None,
            "warnings": ["storyboard_quality_blocked: " + ",".join(gate_codes)],
            "storyboard_quality": storyboard_quality,
            "repair_codes": gate_codes,
        }
    if not isinstance(authorization, PaidMediaAuthorization):
        return {
            "episode_id": episode_id, "generated": 0, "skipped": 0,
            "warnings": ["storyboard_quality_blocked: storyboard_quality_changed"],
            "storyboard_quality": storyboard_quality,
            "repair_codes": ["storyboard_quality_changed"],
        }
    storyboards = list(authorization.storyboard_snapshot)
    storyboard_ids = tuple(sb.id for sb in storyboards)

    story_report = evaluate_story_structure(storyboards)
    apply_story_review_hold(ep, story_report, profile="publish")
    if story_report.has_blocking_issues:
        await db.commit()
        raise HTTPException(
            409,
            {
                "code": "comic.story_structure.blocked",
                "message": "故事结构未通过，待人工复核",
                "review_required": True,
                "stop_reason": "story_structure",
                "story_quality": story_report.model_dump(mode="json"),
            },
        )

    characters = list(authorization.character_snapshot)

    try:
        provider = await AIManager(db).get_image_provider()
    except ValueError as exc:
        raise HTTPException(400, _provider_config_detail(exc, "图片")) from exc

    generated = 0
    skipped = 0
    candidates = {}
    prev_url: Optional[str] = None
    warnings: list[str] = []
    production = get_comic_production(await db.get(Project, ep.project_id))
    warnings: list[str] = list(options.policy_warnings)
    warnings.extend(warning for warning in policy.warnings if warning not in warnings)

    frame_references = LandscapeFrameReferences()
    for index, sb in enumerate(storyboards):
        if index and use_chain and (sb.motion or {}).get("landscape_drama"):
            await asyncio.to_thread(frame_references.observe, storyboards[index - 1])
        if shot_filter is not None and sb.shot_number not in shot_filter:
            if sb.first_frame_image:
                prev_url = sb.first_frame_image
            continue
        if not sb.image_prompt:
            continue
        if sb.first_frame_image and not force:
            prev_url = sb.first_frame_image
            skipped += 1
            continue

        previous_image = sb.first_frame_image
        if not await paid_media_authorization_is_current(db, episode_id, authorization):
            return {
                "episode_id": episode_id, "generated": generated, "skipped": skipped,
                "warnings": ["storyboard_quality_blocked: storyboard_quality_changed"],
                "storyboard_quality": storyboard_quality,
                "repair_codes": ["storyboard_quality_changed"],
            }
        try:
            new_prev, warn = await _render_storyboard_image(
                sb,
                episode_id=episode_id,
                characters=characters,
                provider=provider,
                prev_url=prev_url,
                frame_references=frame_references,
                production=production,
                use_chain=use_chain,
                force=force,
                policy=policy,
                face_lock=options.face_lock,
                seed=seed,
                diagnostics=warnings,
                before_provider_submit=lambda: paid_media_authorization_is_current(
                    db, episode_id, authorization
                ),
            )
        except StoryboardAuthorizationChanged:
            return {
                "episode_id": episode_id, "generated": generated, "skipped": skipped,
                "warnings": ["storyboard_quality_blocked: storyboard_quality_changed"],
                "storyboard_quality": storyboard_quality,
                "repair_codes": ["storyboard_quality_changed"],
            }
        if warn:
            warnings.append(warn)
            if sb.first_frame_image:
                prev_url = sb.first_frame_image
            continue
        if new_prev and new_prev != previous_image:
            if not await paid_media_authorization_is_current(db, episode_id, authorization):
                return {"episode_id": episode_id, "generated": generated, "skipped": skipped,
                        "warnings": ["storyboard_quality_blocked: storyboard_quality_changed"],
                        "storyboard_quality": storyboard_quality, "repair_codes": ["storyboard_quality_changed"]}
            candidates[sb.shot_number] = new_prev
            if not persist_result:
                generated += 1
                prev_url = new_prev
                continue
            values = {"first_frame_image": new_prev, "status": "image_ready"}
            if (sb.motion or {}).get("landscape_drama"):
                from ..services import media_artifact
                artifact = await media_artifact.record_and_finalize_current(
                    db, kind="first_frame", generator="comic_images", generation_token=sb.media_generation_token,
                    storyboard_id=sb.id, url=new_prev,
                )
                values.update(first_frame_artifact_id=artifact.artifact_id, video_url=None, composed_video_url=None)
            generated += 1
            await db.execute(
                update(Storyboard)
                .where(Storyboard.id == sb.id, Storyboard.episode_id == episode_id)
                .values(**values)
            )
            await mark_downstream_stale(
                db,
                episode_id,
                "images",
                shot_numbers=[sb.shot_number],
                reason="分镜图片已更新",
            )
            await db.commit()
            authorization = await paid_media_authorization(db, episode_id)
            if authorization.blocker_codes:
                return {
                    "episode_id": episode_id, "generated": generated, "skipped": skipped,
                    "warnings": [
                        "storyboard_quality_blocked: "
                        + ",".join(authorization.blocker_codes)
                    ],
                    "storyboard_quality": authorization.storyboard_quality,
                    "repair_codes": list(authorization.blocker_codes),
                }
            storyboard_quality = authorization.storyboard_quality
            characters = list(authorization.character_snapshot)
        prev_url = new_prev or prev_url

    return {
        "episode_id": episode_id,
        "generated": generated,
        "skipped": skipped,
        "reference_chain": use_chain,
        "shot_numbers": list(shot_filter) if shot_filter else None,
        "warnings": warnings[:10],
        **({"candidates": candidates} if not persist_result else {}),
    }


@router.post("/episodes/{episode_id}/compose")
async def compose_comic(
    episode_id: int,
    db: AsyncSession = Depends(get_db),
    body: Optional[ComicComposeRequest] = None,
    run_id: Optional[str] = None,
):
    """把该集所有已出图分镜合成为整集漫剧视频（字幕 + BGM + 外挂 SRT）。"""
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise HTTPException(404, "集不存在")

    profile = body.profile if body else "publish"
    if profile == "preview":
        burn_subtitles = False
        include_bgm = False
        use_transitions = False
    else:
        burn_subtitles = body.burn_subtitles if body else True
        include_bgm = body.include_bgm if body else True
        use_transitions = body.use_transitions if body else True
    subtitle_margin_v = body.subtitle_margin_v if body else DEFAULT_SUBTITLE_MARGIN_V
    multi_voice = body.multi_voice if body else True
    use_parallax = body.use_parallax if body else False

    quality = await build_comic_episode_quality(db, episode_id)
    missing = quality.get("stats", {}).get("missing_image_shots") or []
    if missing:
        raise HTTPException(
            400,
            detail={
                "message": "存在未出图分镜，无法合成",
                "missing_image_shots": missing,
            },
        )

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
    if not isinstance(authorization, PaidMediaAuthorization):
        return {
            "episode_id": episode_id, "quality_blocked": True,
            "repair_codes": ["storyboard_quality_changed"],
            "storyboard_quality": storyboard_quality,
            "warnings": ["storyboard_quality_blocked: storyboard_quality_changed"],
        }
    storyboards = list(authorization.storyboard_snapshot)

    project = await db.get(Project, ep.project_id)
    landscape_drama = get_comic_production(project).get("target") == "landscape_drama"
    if landscape_drama or (body and body.require_pre_rendered_clips):
        from ..services.comic.quality_report import usable_drama_clip
        missing_clips = ([sb.shot_number for sb in storyboards if not usable_drama_clip(sb)]
                         if landscape_drama else missing_clip_shot_numbers(storyboards))
        if missing_clips:
            raise HTTPException(400, detail={
                "error_code": "prerequisite_missing",
                "message": f"{len(missing_clips)} 个镜头缺少镜头视频，无法合成",
                "error_context": {
                    "required_stage": "clips",
                    "missing_shot_numbers": missing_clips,
                },
            })

    genre = (project.genre or "") if project else ""
    characters = list(authorization.character_snapshot)

    shots = []
    source_files: list[dict] = []
    clip_materialize_dir = STORAGE_DIR / "comic_sources" / f"episode_{episode_id}_clips"
    for sb in storyboards:
        img = sb.first_frame_image
        if not img:
            continue
        try:
            local = await _resolve_image_path(img)
        except Exception as exc:
            raise HTTPException(400, f"分镜 {sb.shot_number} 图片不可用：{exc}") from exc
        if not local.exists():
            raise HTTPException(400, f"分镜 {sb.shot_number} 本地图片不存在")
        beat = None
        if sb.motion and isinstance(sb.motion, dict):
            beat = sb.motion.get("beat")
        shot_data = {
            "image": str(local),
            "dialogue": sb.dialogue or "",
            "motion": sb.motion or {"type": "static"},
            "duration": sb.duration or 2.5,
            "beat": beat,
            "sound_effect": sb.sound_effect or "",
            "layers": sb.layers,
            "shot_number": sb.shot_number,
            "qc_status": sb.qc_status,
            "qc_detail": sb.qc_detail,
        }
        source_files.append(
            {"kind": "shot_image", "shot_id": sb.shot_number, "path": str(local)}
        )
        if sb.video_url:
            from .video import _materialize_clip
            clip_target = clip_materialize_dir / f"shot_{sb.shot_number:03}.mp4"
            try:
                shot_data["pre_rendered_clip"] = str(await _materialize_clip(sb.video_url, clip_target))
            except Exception as exc:
                raise HTTPException(400, detail={
                    "message": f"分镜 {sb.shot_number} 的视频素材无法读取，请修复后重试",
                    "error_context": {"required_stage": "clips", "missing_shot_numbers": [sb.shot_number]},
                }) from exc
            source_files.append(
                {
                    "kind": "shot_video",
                    "shot_id": sb.shot_number,
                    "path": shot_data["pre_rendered_clip"],
                }
            )
        shots.append(shot_data)

    if not shots:
        raise HTTPException(400, "该集没有可合成的分镜图")

    export_dir = STORAGE_DIR / "exports" / f"comic_episode_{episode_id}"
    export_dir.mkdir(parents=True, exist_ok=True)
    out = export_dir / "episode.mp4"

    owns_run = run_id is None
    if owns_run:
        created = await create_production_run(
            db,
            episode_id,
            "compose",
            scope="all",
            parameters=body.model_dump() if body else {},
        )
        await db.commit()
        run_id = created.id

    if not await paid_media_authorization_is_current(db, episode_id, authorization):
        return {
            "episode_id": episode_id, "quality_blocked": True,
            "repair_codes": ["storyboard_quality_changed"], "storyboard_quality": storyboard_quality,
            "warnings": ["storyboard_quality_blocked: storyboard_quality_changed"],
        }
    async def _on_progress(checkpoint: dict, shot_update: Optional[dict]) -> None:
        await persist_compose_progress(episode_id, run_id, checkpoint, shot_update)

    tts_provider = await resolve_comic_tts_provider(db)
    publish_context = None
    if profile == "publish":
        from ..services.comic.stage_runner import prepare_comic_publish_stage

        publish_context = await prepare_comic_publish_stage(
            db,
            episode_id,
            source_files,
            {
                "burn_subtitles": burn_subtitles,
                "include_bgm": include_bgm,
                "subtitle_margin_v": subtitle_margin_v,
                "use_transitions": use_transitions,
                "multi_voice": multi_voice,
                "use_parallax": use_parallax,
                "landscape_drama": landscape_drama,
                "reuse_voice": bool(body and body.reuse_voice),
                "shot_configuration": [{key: shot.get(key) for key in ("motion", "sound_effect", "layers")} for shot in shots],
                "dialogue_timing": [
                    {
                        "dialogue": shot.get("dialogue") or "",
                        "duration": shot.get("duration") or 0,
                    }
                    for shot in shots
                ],
                "tts_provider": type(tts_provider).__name__ if tts_provider else None,
                "tts_model": getattr(tts_provider, "model", None) if tts_provider else None,
            },
        )

    result = None
    reused_fields = None
    if publish_context and publish_context["reuse"]:
        from ..services.comic.stage_runner import reused_comic_publish_fields

        reused_fields = reused_comic_publish_fields(publish_context)
        selected_video_path = reused_fields.pop("video_path")
        compose_values = dict(
            ((publish_context["artifact"].parameters or {}).get("compose") or {})
        )
    else:
        try:
            result = await compose_comic_episode(
                shots,
                out_path=out,
                tts_provider=tts_provider,
                burn_subtitles=burn_subtitles,
                include_bgm=include_bgm,
                subtitle_margin_v=subtitle_margin_v,
                use_transitions=use_transitions,
                multi_voice=multi_voice,
                use_parallax=use_parallax,
                genre=genre,
                characters=characters,
                publish_mode=profile == "publish",
                before_provider_submit=lambda: paid_media_authorization_is_current(db, episode_id, authorization),
                reuse_voice=bool(body and body.reuse_voice),
                on_progress=_on_progress,
                min_episode_seconds=0,
                size=(1920, 1080) if landscape_drama else (1080, 1920),
                preserve_clip_duration=landscape_drama,
                keep_version=True,
                hongguo=profile != "preview" and not landscape_drama,
            )
        except Exception as exc:
            if publish_context:
                await db.rollback()
                from ..services.comic.stage_runner import fail_comic_publish_stage

                await fail_comic_publish_stage(
                    db,
                    publish_context,
                    error_code=(
                        exc.code
                        if isinstance(exc, PublishComposeError)
                        else "compose.failed"
                    ),
                )
            if isinstance(exc, ComicDeliveryError):
                if owns_run:
                    await finish_compose_run(run_id, status="failed", error=exc)
                raise HTTPException(409, detail=exc.http_detail()) from exc
            if isinstance(exc, StoryboardAuthorizationChanged):
                if owns_run:
                    await finish_compose_run(run_id, status="failed")
                return {"episode_id": episode_id, "quality_blocked": True,
                        "repair_codes": ["storyboard_quality_changed"], "storyboard_quality": storyboard_quality,
                        "warnings": ["storyboard_quality_blocked: storyboard_quality_changed"]}
            if owns_run:
                await finish_compose_run(run_id, status="failed")
            raise
        selected_video_path = result.video_path
        compose_values = {
            "episode_id": episode_id,
            "burned_subtitles": result.burned_subtitles,
            "included_bgm": result.included_bgm,
            "audio_metrics": result.audio_metrics,
            "used_transitions": result.used_transitions,
            "multi_voice": result.multi_voice,
            "used_parallax": result.used_parallax,
            "features": result.features,
            "srt_path": str(result.srt_path) if result.srt_path else None,
        }

    gate_fields = reused_fields
    if profile == "publish" and reused_fields is None:
        from ..services.comic.stage_runner import (
            attach_comic_publish_dependencies,
            fail_comic_publish_stage,
            finish_comic_publish_stage,
        )

        spoken_durations = [
            float(shot.get("duration") or 0)
            for shot in shots
            if (shot.get("dialogue") or "").strip()
        ]
        caption_evidence = getattr(
            result,
            "caption_evidence",
            {
                "burned": bool(result.burned_subtitles),
                "spoken_duration": sum(spoken_durations),
                "covered_duration": sum(spoken_durations),
                "safe_region_ok": bool(result.burned_subtitles),
                "cue_count": len(spoken_durations),
            },
        )
        try:
            await attach_comic_publish_dependencies(
                db,
                publish_context,
                list(getattr(result, "artifact_dependencies", []) or []),
            )
            gate_fields = await finish_comic_publish_stage(
                db,
                publish_context,
                selected_video_path,
                caption_evidence,
                compose_values,
                **({"expected_size": (1920, 1080)} if landscape_drama else {}),
            )
            selected_video_path = Path(gate_fields.pop("video_path"))
        except Exception as exc:
            await db.rollback()
            await fail_comic_publish_stage(
                db,
                publish_context,
                error_code=(
                    exc.code
                    if isinstance(exc, PublishComposeError)
                    else "compose.failed"
                ),
            )
            raise

    hongguo_manifest = None
    if profile == "publish" and not landscape_drama and gate_fields and gate_fields.get("publishable"):
        from ..services.comic.hongguo import finalize_hongguo_release

        lufs = (compose_values.get("audio_metrics") or {}).get("integrated_lufs")
        hongguo_manifest = await finalize_hongguo_release(db, episode_id, out, loudness_lufs=lufs)

    video_rel = selected_video_path.relative_to(STORAGE_DIR)
    res = {
        "episode_id": episode_id,
        "video_url": "/storage/" + video_rel.as_posix(),
        "burned_subtitles": bool(compose_values.get("burned_subtitles")),
        "included_bgm": bool(compose_values.get("included_bgm")),
        "quality": "high",
        "profile": profile,
        "audio_metrics": compose_values.get("audio_metrics"),
        "used_transitions": bool(compose_values.get("used_transitions")),
        "multi_voice": bool(compose_values.get("multi_voice")),
        "used_parallax": bool(compose_values.get("used_parallax")),
        "features": compose_values.get("features") or {},
        "hongguo": hongguo_manifest,
    }
    selected_srt_path = (
        result.srt_path
        if result is not None
        else (
            Path(compose_values["srt_path"])
            if compose_values.get("srt_path")
            else None
        )
    )
    if selected_srt_path and selected_srt_path.exists():
        srt_rel = selected_srt_path.relative_to(STORAGE_DIR)
        res["subtitle_url"] = "/storage/" + srt_rel.as_posix()
    if getattr(result, "version_path", None):
        res["version_url"] = "/storage/" + result.version_path.relative_to(STORAGE_DIR).as_posix()
        first = next((sb for sb in storyboards if sb.first_frame_image), None)
        if first is not None:
            await db.execute(
                update(Storyboard)
                .where(Storyboard.id == first.id, Storyboard.episode_id == episode_id)
                .values(
                    composed_video_url=res["video_url"],
                    subtitle_url=res.get("subtitle_url"),
                )
            )
        await db.commit()

    if profile == "publish":
        res.update(gate_fields)
    else:
        res.update(
            {
                "production_job_id": None,
                "final_media_report": None,
                "delivery_score": 0,
                "publishable": False,
            }
        )

    if owns_run:
        await finish_compose_run(run_id, status="succeeded")
    return res


@router.get("/episodes/{episode_id}/review-candidates")
async def comic_review_candidates(episode_id: int, db: AsyncSession = Depends(get_db)):
    if not await db.get(Episode, episode_id):
        raise HTTPException(404, "集不存在")
    runs = (await db.execute(select(ComicProductionRun).where(
        ComicProductionRun.episode_id == episode_id, ComicProductionRun.stage == "compose",
        ComicProductionRun.status == "failed", ComicProductionRun.error_code == "delivery_blocked",
    ).order_by(ComicProductionRun.created_at.desc()))).scalars()
    directory = STORAGE_DIR / "exports" / f"comic_episode_{episode_id}"
    candidates = []
    for run in runs:
        context = run.error_context or {}
        relative = Path(context.get("candidate_relative_path") or "")
        if len(relative.parts) != 3 or relative.parts[0] != "rejected" or relative.name != "episode.mp4":
            continue
        file = (directory / relative).resolve()
        if not file.is_relative_to((directory / "rejected").resolve()) or not file.is_file() or file.stat().st_size == 0:
            continue
        candidates.append({
            "run_id": run.id, "finished_at": run.completed_at.isoformat() + "Z" if run.completed_at else None,
            "video_url": "/storage/" + file.relative_to(STORAGE_DIR.resolve()).as_posix(),
            "message": run.error_message, "issues": context.get("issues") or [],
            "failed_shot_numbers": context.get("failed_shot_numbers") or [],
        })
    return {"episode_id": episode_id, "candidates": candidates}


@router.get("/episodes/{episode_id}/publish-pack")
async def comic_publish_pack(episode_id: int, db: AsyncSession = Depends(get_db), use_ai: bool = False):
    try:
        pack = await build_comic_publish_pack(db, episode_id, use_ai=use_ai)
        pack["sensitive_scan"] = scan_publish_pack_sensitive(pack)
        return pack
    except ValueError as exc:
        raise _episode_value_error(exc, validation_status=400) from exc


@router.post("/episodes/{episode_id}/autopilot")
async def comic_episode_autopilot(
    episode_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    body: Optional[ComicEpisodeAutopilotRequest] = None,
):
    """单集漫剧流水线：prep / images / compose / full。async_run=true 时返回 task_id。"""
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise HTTPException(404, "集不存在")
    project = await db.get(Project, ep.project_id)
    if project and getattr(project, "production_mode", "video") != "comic":
        raise HTTPException(400, "该项目不是漫剧模式")

    req = body or ComicEpisodeAutopilotRequest()
    depth = req.depth  # type: ignore[arg-type]
    if depth == "images":
        try:
            await AIManager(db).get_image_provider()
        except ValueError as exc:
            raise HTTPException(400, _provider_config_detail(exc, "图片")) from exc

    prod = get_comic_production(project)
    opts = comic_pipeline_options_from_production(
        prod,
        style=req.style,
        profile=req.profile,
        overrides={
            "skip_existing_images": req.skip_existing_images,
            "burn_subtitles": req.burn_subtitles,
            "include_bgm": req.include_bgm,
            "use_transitions": req.use_transitions,
            "multi_voice": req.multi_voice,
            "use_parallax": req.use_parallax,
        },
    )

    if req.async_run:
        task_id, claimed = claim_comic_task(episode_id, depth)
        if not claimed:
            return get_comic_task(task_id)
        background_tasks.add_task(_run_comic_autopilot_task, task_id, episode_id, depth, opts)
        return {"task_id": task_id, "episode_id": episode_id, "depth": depth, "status": "pending"}

    try:
        pipe = await run_comic_episode_pipeline(db, episode_id, depth, opts)  # type: ignore[arg-type]
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    out: dict = {
        "episode_id": episode_id,
        "depth": depth,
        "steps": pipe.steps,
        "warnings": pipe.warnings,
        "stopped": pipe.stopped,
        "review_required": pipe.review_required,
        "stop_reason": pipe.stop_reason,
    }
    if pipe.prep:
        out["prep"] = pipe.prep
    if pipe.images:
        out["images"] = pipe.images
    if pipe.compose:
        out.update(pipe.compose)
    quality = await build_comic_episode_quality(db, episode_id)
    out["delivery_score"] = quality.get("delivery_score")
    out["episode_status"] = quality.get("episode_status")
    return out


async def _run_comic_autopilot_task(
    task_id: str,
    episode_id: int,
    depth: str,
    opts: ComicPipelineOptions,
) -> None:
    factory = get_session_factory()
    try:
        update_comic_task(task_id, status="running", progress=5, message="流水线启动中…")

        # 分两个独立 session，避免 compose 异常回滚 images 的 commit
        pipe = None
        clip_result: dict = {}
        compose_result: dict = {}
        planning_result: dict = {}
        if depth in ("prep", "images", "full"):
            async with factory() as db_img:
                async def _on_img_progress(stage: str, progress: int, message: str) -> None:
                    update_comic_task(task_id, status="running", progress=progress, message=message)

                async def segment_progress(event):
                    planning_result["storyboard_progress"] = event
                    progress = 15 + round(19 * event["completed_segments"] / event["total_segments"])
                    if not update_comic_task(task_id, status="running", progress=progress,
                                             message=event["message"], result=planning_result):
                        raise RuntimeError("该分镜任务已结束")
                if depth == "full":
                    pipe = await run_comic_episode_pipeline(db_img, episode_id, "prep", opts, on_progress=_on_img_progress,
                                                            on_segment_progress=segment_progress)
                    if not (getattr(pipe, "stopped", False) or getattr(pipe, "review_required", False)):
                        image_pipe = await run_comic_episode_pipeline(db_img, episode_id, "images", opts, on_progress=_on_img_progress)
                        pipe.images = image_pipe.images
                        pipe.warnings.extend(image_pipe.warnings)
                        pipe.steps.extend(image_pipe.steps)
                else:
                    pipe = await run_comic_episode_pipeline(
                        db_img, episode_id, depth, opts, on_progress=_on_img_progress, on_segment_progress=segment_progress
                    )  # type: ignore[arg-type]
                await db_img.commit()  # 确保 images 结果持久化

        gate_warning = next((
            warning for warning in (pipe.warnings if pipe else [])
            if isinstance(warning, str) and warning.startswith("storyboard_quality_blocked:")
        ), None)
        if gate_warning:
            repair_codes = [code for code in gate_warning.partition(":")[2].strip().split(",") if code]
            quality_blocked = {
                "quality_blocked": True,
                "repair_codes": repair_codes,
                "warnings": pipe.warnings if pipe else [gate_warning],
                "prep": pipe.prep if pipe else None,
                "images": None,
                "clips": None,
                "compose": None,
            }
            if pipe and pipe.prep:
                quality_blocked["storyboard_quality"] = pipe.prep.get("storyboard_quality")
            update_comic_task(
                task_id, status="done", progress=100, message="质量门禁阻断", result=quality_blocked,
            )
            return

        stopped_for_review = bool(
            pipe and (getattr(pipe, "stopped", False) or getattr(pipe, "review_required", False))
        )

        if depth == "full" and not opts.landscape_drama and not stopped_for_review:
            update_comic_task(task_id, status="running", progress=68, message="生成本地镜头视频中…")
            from ..services.comic.clips import render_local_clips
            async with factory() as db_clips:
                authorization = await paid_media_authorization(db_clips, episode_id)
                codes, storyboard_quality = authorization
                if codes or not isinstance(authorization, PaidMediaAuthorization):
                    repair_codes = list(codes) or ["storyboard_quality_changed"]
                    clip_result = {
                        "total": 0, "completed": 0, "failed": 0,
                        "failures": [], "items": [], "quality_blocked": True,
                        "repair_codes": repair_codes,
                        "warnings": [
                            "storyboard_quality_blocked: " + ",".join(repair_codes)
                        ],
                        "storyboard_quality": storyboard_quality,
                    }
                elif not await paid_media_authorization_is_current(
                    db_clips, episode_id, authorization
                ):
                    clip_result = {
                        "total": 0, "completed": 0, "failed": 0,
                        "failures": [], "items": [], "quality_blocked": True,
                        "repair_codes": ["storyboard_quality_changed"],
                        "warnings": [
                            "storyboard_quality_blocked: storyboard_quality_changed"
                        ],
                        "storyboard_quality": storyboard_quality,
                    }
                else:
                    clip_result = await render_local_clips(
                        db_clips,
                        episode_id,
                        force=False,
                        use_parallax=opts.use_parallax,
                        storyboards=authorization.storyboard_snapshot,
                        authorization=authorization,
                    )
                await db_clips.commit()
            if clip_result.get("repair_codes"):
                repair_codes = list(clip_result["repair_codes"])
                quality_blocked = {
                    "quality_blocked": True,
                    "repair_codes": repair_codes,
                    "warnings": list(clip_result.get("warnings") or []),
                    "storyboard_quality": clip_result.get("storyboard_quality"),
                    "prep": pipe.prep if pipe else None,
                    "images": pipe.images if pipe else None,
                    "clips": None,
                    "compose": None,
                }
                update_comic_task(
                    task_id,
                    status="done",
                    progress=100,
                    message="质量门禁阻断",
                    result=quality_blocked,
                )
                return
            if pipe:
                pipe.steps.append("clips")

        if depth == "compose" or (depth == "full" and not stopped_for_review):
            update_comic_task(task_id, status="running", progress=68,
                              message="检查横屏动作镜头" if opts.landscape_drama else "合成成片中…")

            def clip_progress(summary, message):
                nonlocal clip_result
                clip_result = summary
                done, total = summary["completed"], max(1, summary["total"])
                update_comic_task(task_id, status="running", progress=68 + round(20 * done / total),
                                  message=message, result={**planning_result, "clips": summary})

            async with factory() as db_cmp:
                if depth == "full" and not opts.landscape_drama:
                    compose_result = await compose_comic(
                        episode_id,
                        db_cmp,
                        ComicComposeRequest(
                            burn_subtitles=opts.burn_subtitles,
                            include_bgm=opts.include_bgm,
                            use_transitions=opts.use_transitions,
                            multi_voice=opts.multi_voice,
                            use_parallax=opts.use_parallax,
                            profile=opts.profile,
                            require_pre_rendered_clips=True,
                        ),
                    )
                elif opts.landscape_drama:
                    compose_result = await compose_episode(db_cmp, episode_id, opts, on_clip_progress=clip_progress,
                                                           audit_run_id=task_id)
                    if pipe:
                        pipe.steps.append("clips")
                else:
                    compose_result = await compose_episode(db_cmp, episode_id, opts)
                await db_cmp.commit()
            if pipe:
                pipe.compose = compose_result
                pipe.steps.append("compose")

        update_comic_task(task_id, status="running", progress=95, message="生成质量报告…")
        async with factory() as db_q:
            quality = await build_comic_episode_quality(db_q, episode_id)

        result = {
            **planning_result,
            "steps": pipe.steps if pipe else [],
            "warnings": pipe.warnings if pipe else [],
            "prep": pipe.prep if pipe else None,
            "images": pipe.images if pipe else None,
            "clips": clip_result or None,
            "compose": pipe.compose if pipe else compose_result,
            "delivery_score": quality.get("delivery_score"),
            "stopped": bool(getattr(pipe, "stopped", False)),
            "review_required": bool(getattr(pipe, "review_required", False)),
            "stop_reason": getattr(pipe, "stop_reason", None),
            "episode_status": quality.get("episode_status"),
        }
        composed = pipe.compose if pipe else compose_result
        if isinstance(composed, dict) and composed.get("video_url"):
            result["video_url"] = composed["video_url"]

        update_comic_task(
            task_id,
            status="done",
            progress=100,
            message=(
                "待人工复核"
                if stopped_for_review or quality.get("episode_status") == "review_required"
                else "完成"
            ),
            result=result,
        )
    except Exception as exc:
        reason = str(exc)[:800]
        update_comic_task(task_id, status="failed", message="制片失败", error=reason)


@router.get("/episodes/{episode_id}/storyboards")
async def comic_episode_storyboards(episode_id: int, db: AsyncSession = Depends(get_db)):
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise HTTPException(404, "集不存在")
    stmt = (
        select(Storyboard)
        .where(Storyboard.episode_id == episode_id)
        .order_by(Storyboard.shot_number)
        .options(selectinload(Storyboard.characters))
    )
    storyboards = list((await db.execute(stmt)).scalars().all())
    shots = []
    cursor = 0.0
    for sb in storyboards:
        dur = float(sb.duration or 2.5)
        shots.append({
            "shot_number": sb.shot_number,
            "storyboard_id": sb.id,
            "title": sb.title or "",
            "description": sb.description or "",
            "image_prompt": sb.image_prompt or "",
            "status": sb.status,
            "duration": dur,
            "timeline_start": round(cursor, 2),
            "timeline_end": round(cursor + dur, 2),
            "dialogue": sb.dialogue or "",
            "first_frame_image": sb.first_frame_image,
            "video_url": sb.video_url,
            "shot_type": sb.shot_type,
            "movement": sb.movement,
            "motion": sb.motion,
            "characters": [c.name for c in sb.characters],
        })
        cursor += dur
    return {
        "episode_id": episode_id,
        "total_duration": round(cursor, 2),
        "shots": shots,
    }


@router.patch("/storyboards/{storyboard_id}")
async def patch_comic_storyboard_dialogue(
    storyboard_id: int,
    body: ComicDialoguePatch,
    db: AsyncSession = Depends(get_db),
):
    sb = await db.get(Storyboard, storyboard_id)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    ordered = list(
        (
            await db.execute(
                select(Storyboard)
                .where(Storyboard.episode_id == sb.episode_id)
                .order_by(Storyboard.shot_number)
            )
        ).scalars().all()
    )
    index = next((i for i, row in enumerate(ordered) if row.id == sb.id), None)
    sb.dialogue = body.dialogue
    if sb.qc_status in {"qc_needs_human", "qc_passed_override"}:
        sb.qc_status = "qc_pending"
        sb.qc_detail = None
        if index is not None:
            tag = voice_tag_path(sb.episode_id, index)
            try:
                tag.unlink(missing_ok=True)
            except OSError:
                pass
    await db.commit()
    return {
        "storyboard_id": sb.id,
        "shot_number": sb.shot_number,
        "dialogue": sb.dialogue or "",
        "qc_status": sb.qc_status,
        "qc_detail": sb.qc_detail,
    }


@router.post("/storyboards/{storyboard_id}/qc-override")
async def override_comic_storyboard_qc(
    storyboard_id: int,
    body: ComicQcOverrideRequest,
    db: AsyncSession = Depends(get_db),
):
    from datetime import datetime

    sb = await db.get(Storyboard, storyboard_id)
    if not sb:
        raise HTTPException(404, "分镜不存在")
    if sb.qc_status != "qc_needs_human":
        raise HTTPException(409, "只有待修镜头可以人工放行")
    detail = dict(sb.qc_detail or {})
    detail["override_note"] = body.note.strip()
    detail["overridden_at"] = datetime.utcnow().isoformat()
    sb.qc_detail = detail
    sb.qc_status = "qc_passed_override"
    await db.commit()
    return {
        "storyboard_id": sb.id,
        "shot_number": sb.shot_number,
        "qc_status": sb.qc_status,
        "qc_detail": sb.qc_detail,
    }


@router.get("/episodes/{episode_id}/repair-queue")
async def comic_repair_queue(episode_id: int, db: AsyncSession = Depends(get_db)):
    if not await db.get(Episode, episode_id):
        raise HTTPException(404, "集不存在")
    rows = list(
        (
            await db.execute(
                select(Storyboard)
                .where(Storyboard.episode_id == episode_id)
                .order_by(Storyboard.shot_number)
            )
        ).scalars().all()
    )
    shots = [
        {
            "storyboard_id": sb.id,
            "shot_number": sb.shot_number,
            "dialogue": sb.dialogue or "",
            "qc_status": sb.qc_status,
            "qc_detail": sb.qc_detail or {},
        }
        for sb in rows
        if sb.qc_status == "qc_needs_human"
    ]
    latest = (
        await db.execute(
            select(ComicProductionRun)
            .where(
                ComicProductionRun.episode_id == episode_id,
                ComicProductionRun.stage == "compose",
            )
            .order_by(ComicProductionRun.created_at.desc())
        )
    ).scalars().first()
    blockers = []
    if latest is not None and latest.status == "failed":
        for issue in (latest.error_context or {}).get("issues") or []:
            if not isinstance(issue, dict):
                continue
            if issue.get("code") in {"low_motion", "low_motion_shots"}:
                continue
            blockers.append({
                "code": issue.get("code"),
                "detail": issue.get("detail") or issue.get("message") or "",
            })
    return {
        "episode_id": episode_id,
        "shots": shots,
        "episode_blockers": blockers,
        "compose_run_id": latest.id if latest else None,
        "compose_run_status": latest.status if latest else None,
    }


@router.get("/episodes/{episode_id}/export.zip")
async def comic_episode_export_zip(episode_id: int, db: AsyncSession = Depends(get_db)):
    try:
        zip_path = await build_episode_release_zip(db, episode_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=f"comic_episode_{episode_id}.zip",
    )


@router.get("/projects/{project_id}/export.zip")
async def comic_project_export_zip(
    project_id: int,
    from_episode: int = 1,
    to_episode: int = 99,
    db: AsyncSession = Depends(get_db),
):
    try:
        zip_path = await build_project_release_zip(
            db, project_id, from_episode=from_episode, to_episode=to_episode,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=f"comic_project_{project_id}.zip",
    )


@router.get("/dashboard")
async def comic_ops_dashboard(project_id: Optional[int] = None, db: AsyncSession = Depends(get_db)):
    return await comic_dashboard(db, project_id)


@router.get("/projects/{project_id}/production")
async def comic_get_production(project_id: int, db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    return {"project_id": project_id, "comic_production": get_comic_production(project)}


@router.get("/projects/{project_id}/composed-videos")
async def comic_project_composed_videos(project_id: int, db: AsyncSession = Depends(get_db)):
    """返回项目下所有集已合成的视频 URL（按集数排序）。用于前端跨集展示历史成片。"""
    stmt = (
        select(Episode)
        .where(Episode.project_id == project_id)
        .order_by(Episode.episode_number)
    )
    eps = list((await db.execute(stmt)).scalars().all())
    if not eps:
        return {"project_id": project_id, "videos": []}
    ep_ids = [e.id for e in eps]
    sb_stmt = (
        select(Storyboard)
        .where(Storyboard.episode_id.in_(ep_ids))
        .where(Storyboard.composed_video_url.is_not(None))
    )
    sbs = list((await db.execute(sb_stmt)).scalars().all())
    # 每集取第一个有 URL 的分镜
    by_ep: dict[int, str] = {}
    for sb in sbs:
        if sb.episode_id not in by_ep and sb.composed_video_url:
            by_ep[sb.episode_id] = sb.composed_video_url
    out = []
    for e in eps:
        url = by_ep.get(e.id)
        if url:
            out.append({
                "episode_id": e.id,
                "episode_number": e.episode_number,
                "title": e.title,
                "video_url": url,
                "shot_count": sum(1 for sb in sbs if sb.episode_id == e.id and sb.composed_video_url),
            })
    return {"project_id": project_id, "videos": out}


@router.put("/projects/{project_id}/production")
async def comic_put_production(
    project_id: int,
    body: ComicProductionUpdate,
    db: AsyncSession = Depends(get_db),
):
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")
    saved = await save_comic_production(db, project, body.comic_production)
    return {"project_id": project_id, "comic_production": saved}


class AbCompareRequest(BaseModel):
    run_comic_full: bool = True
    video_arm: Optional[dict] = None


@router.post("/episodes/{episode_id}/ab-compare")
async def comic_ab_compare(
    episode_id: int,
    body: Optional[AbCompareRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    """同一集：跑漫剧 full（可选）并生成对比报告；video 臂可事后填入 body.video_arm。"""
    ep = await db.get(Episode, episode_id)
    if not ep:
        raise HTTPException(404, "集不存在")
    project = await db.get(Project, ep.project_id)
    req = body or AbCompareRequest()
    opts = comic_pipeline_options_for_project(project)
    if not req.run_comic_full and not req.video_arm:
        raise HTTPException(400, "请 run_comic_full=true 或提供 video_arm")
    try:
        return await build_ab_compare_report(
            db,
            episode_id,
            comic_opts=opts if req.run_comic_full else None,
            video_arm=req.video_arm,
            skip_comic_run=not req.run_comic_full,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/episodes/{episode_id}/retention-proxy")
async def comic_retention_proxy(episode_id: int, db: AsyncSession = Depends(get_db)):
    from ..services.comic.retention import estimate_retention_proxy

    stmt = select(Storyboard).where(Storyboard.episode_id == episode_id).order_by(Storyboard.shot_number)
    sbs = list((await db.execute(stmt)).scalars().all())
    if not sbs:
        raise HTTPException(404, "无分镜")
    total = sum(float(s.duration or 2.5) for s in sbs)
    return estimate_retention_proxy(sbs, total_duration=total)


@router.get("/episodes/{episode_id}/latest-task")
async def comic_episode_latest_task(episode_id: int):
    return {"task": latest_comic_task(episode_id)}


@router.get("/episodes/{episode_id}/task-history")
async def comic_episode_task_history(episode_id: int):
    from ..services.comic.video_receipts import episode_video_receipts
    return {"episode_id": episode_id, "tasks": comic_task_history(episode_id),
            "video_receipts": episode_video_receipts(episode_id)}


@router.get("/tasks/{task_id}")
async def comic_task_status(task_id: str):
    task = get_comic_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return task
    return out
