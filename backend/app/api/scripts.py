"""编剧工作台 API — 核心创作接口"""

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db, get_session_factory
from ..models.project import Project, Episode
from ..models.character import Character, Scene
from ..models.task import Task
from ..ai.manager import AIManager
from ..ai.agents.script_writer import ScriptWriterAgent
from ..services import character_guard as guard
from ..services.editorial import (
    run_episode_editorial_gate,
    script_fingerprint,
    summary_matches_script,
)
from ..services.task_runner import get_public_task
from .schemas import CharacterVersionRef

router = APIRouter(prefix="/api/scripts", tags=["scripts"])


# ── SQLite 任务进度表 ──────────────────────────────────

TASK_STATUS_MAP = {"running": "processing", "done": "completed", "failed": "failed"}


def _task_db_path() -> Path:
    from ..config import DATA_DIR
    return DATA_DIR / "dramaforge.db"


def _task_progress(done: int, total: int, status: str) -> int:
    if status == "done":
        return 100
    if status == "failed":
        return 0
    if total <= 0:
        return 0
    return max(0, min(99, round(done / total * 100)))


def _init_task(task_type: str, total: int, label: str) -> str:
    now = datetime.utcnow().isoformat(sep=" ")
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (task_type, task_name, status, progress, total_steps, started_at, created_at)
            VALUES (?, ?, 'processing', 0, ?, ?, ?)
            """,
            (task_type, label, total, now, now),
        )
        return str(cur.lastrowid)


def _update_task(task_id: str, *, done: int = None, current: str = None, status: str = None, error: str = None):
    now = datetime.utcnow().isoformat(sep=" ")
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        row = conn.execute("SELECT status, task_name, total_steps FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            return
        cur_status = status or row[0]
        cur_name = current or row[1]
        total = row[2] or 1
        progress = _task_progress(done or 0, total, cur_status) if done is not None else None
        if progress is not None:
            conn.execute(
                """
                UPDATE tasks
                   SET status = ?, progress = ?, error_message = ?, task_name = ?,
                       completed_at = CASE WHEN ? IN ('done', 'failed') THEN ? ELSE completed_at END
                 WHERE id = ?
                """,
                (TASK_STATUS_MAP.get(cur_status, cur_status), progress, error, cur_name, cur_status, now, task_id),
            )
        else:
            conn.execute(
                """
                UPDATE tasks
                   SET status = ?, error_message = ?, task_name = ?,
                       completed_at = CASE WHEN ? IN ('done', 'failed') THEN ? ELSE completed_at END
                 WHERE id = ?
                """,
                (TASK_STATUS_MAP.get(cur_status, cur_status), error, cur_name, cur_status, now, task_id),
            )


# ── Request Models ──

class StoryPlanRequest(BaseModel):
    project_id: int
    extra_requirements: str = ""


class CharacterGenerateRequest(BaseModel):
    project_id: int
    targets: list[CharacterVersionRef] = []


class EpisodeGenerateRequest(BaseModel):
    project_id: int
    episode_number: int


class EpisodeReviewRequest(BaseModel):
    project_id: int
    episode_number: int


class EpisodePolishRequest(BaseModel):
    project_id: int
    episode_number: int


class BatchGenerateRequest(BaseModel):
    project_id: int
    start_episode: int = 1
    end_episode: int = 10
    skip_existing: bool = True


# ── Helper ──

async def _get_writer(db: AsyncSession) -> ScriptWriterAgent:
    manager = AIManager(db)
    provider = await manager.get_text_provider()
    return ScriptWriterAgent(provider)


def _story_plan_for_episode(project: Project) -> dict:
    """漫剧等项目可无故事骨架；用项目简介等拼最小 story_plan 供大纲/剧本生成。"""
    if project.story_structure:
        return project.story_structure
    return {
        "logline": (project.description or project.title or "竖屏短剧").strip()[:500],
        "core_conflict": "围绕主角身份反差与连续反转展开",
        "genre": project.genre or "都市情感",
        "audience": project.audience or "女频",
        "tone": project.tone or "爽燃",
        "note": "无完整故事骨架，请依据分集大纲与项目设定创作本集",
    }


# ── 后台生成任务 ──────────────────────────────────

async def _run_single_episode(task_id: str, project_id: int, episode_number: int):
    """后台生成单集"""
    factory = get_session_factory()
    async with factory() as db:
        try:
            _update_task(task_id, current=f"正在生成第 {episode_number} 集大纲...")

            # 获取项目
            project = await db.get(Project, project_id)
            if not project:
                _update_task(task_id, status="failed", error="项目不存在")
                return

            # 获取角色
            char_stmt = select(Character).where(Character.project_id == project_id)
            char_result = await db.execute(char_stmt)
            characters = char_result.scalars().all()
            characters_data = {
                "characters": [
                    {
                        "name": c.name,
                        "role_type": c.role_type,
                        "personality": c.personality,
                        "catchphrase": c.catchphrase,
                    }
                    for c in characters
                ]
            }

            writer = await _get_writer(db)

            # 获取或创建 Episode
            ep_stmt = select(Episode).where(
                Episode.project_id == project_id,
                Episode.episode_number == episode_number,
            )
            ep_result = await db.execute(ep_stmt)
            episode = ep_result.scalars().first()

            if not episode:
                episode = Episode(
                    project_id=project_id,
                    episode_number=episode_number,
                    status="draft",
                )
                db.add(episode)
                await db.flush()

            story_plan = _story_plan_for_episode(project)

            # 生成大纲
            if not episode.outline:
                outline = await writer.generate_episode_outline(
                    story_plan=story_plan,
                    characters=characters_data,
                    episode_number=episode_number,
                )
                episode.outline = outline
                episode.status = "outlined"
                await db.commit()

            _update_task(task_id, current=f"正在生成第 {episode_number} 集剧本...", done=1)

            # 获取上一集结构化摘要（优先）或截断原文
            prev_summary = ""
            if episode_number > 1:
                prev_stmt = select(Episode).where(
                    Episode.project_id == project_id,
                    Episode.episode_number == episode_number - 1,
                )
                prev_result = await db.execute(prev_stmt)
                prev_ep = prev_result.scalars().first()
                if prev_ep:
                    if summary_matches_script(prev_ep.summary, prev_ep.script_content or ""):
                        prev_summary = prev_ep.summary
                    elif prev_ep.script_content:
                        prev_summary = prev_ep.script_content[:500]

            # 生成完整剧本
            script = await writer.generate_episode_script(
                story_plan=story_plan,
                characters=characters_data,
                episode_number=episode_number,
                outline=episode.outline or "",
                prev_episode_summary=prev_summary,
            )
            episode.script_content = script
            episode.status = "written"
            await db.commit()

            # 生成结构化摘要
            _update_task(task_id, current=f"正在生成第 {episode_number} 集摘要...")
            try:
                summary_data = await writer.generate_episode_summary(
                    episode_number=episode_number,
                    script_content=script,
                )
                if "raw_text" not in summary_data:
                    summary_data = dict(summary_data)
                    summary_data["script_fingerprint"] = script_fingerprint(script)
                    episode.summary = json.dumps(summary_data, ensure_ascii=False)
                    await db.commit()
            except Exception:
                pass  # 摘要生成失败不影响主流程

            _update_task(task_id, status="done", done=1, current=f"第 {episode_number} 集生成完成")

        except Exception as e:
            _update_task(task_id, status="failed", error=str(e))


async def _run_batch_episodes(task_id: str, project_id: int, start: int, end: int, skip_existing: bool = True):
    """后台批量生成多集"""
    factory = get_session_factory()
    total = end - start + 1

    for i, ep_num in enumerate(range(start, end + 1)):
        _update_task(task_id, done=i, current=f"正在生成第 {ep_num} 集（{i + 1}/{total}）...")

        async with factory() as db:
            try:
                project = await db.get(Project, project_id)
                if not project:
                    _update_task(task_id, status="failed", error="项目不存在")
                    return

                # 查询是否已有剧本
                ep_stmt = select(Episode).where(
                    Episode.project_id == project_id,
                    Episode.episode_number == ep_num,
                )
                ep_result = await db.execute(ep_stmt)
                episode = ep_result.scalars().first()

                # 已有剧本且选择跳过
                if episode and episode.script_content and skip_existing:
                    _update_task(task_id, done=i + 1, current=f"第 {ep_num} 集已有剧本，跳过")
                    continue

                char_stmt = select(Character).where(Character.project_id == project_id)
                char_result = await db.execute(char_stmt)
                characters = char_result.scalars().all()
                characters_data = {
                    "characters": [
                        {
                            "name": c.name,
                            "role_type": c.role_type,
                            "personality": c.personality,
                            "catchphrase": c.catchphrase,
                        }
                        for c in characters
                    ]
                }

                writer = await _get_writer(db)
                story_plan = _story_plan_for_episode(project)

                if not episode:
                    episode = Episode(
                        project_id=project_id,
                        episode_number=ep_num,
                        status="draft",
                    )
                    db.add(episode)
                    await db.flush()

                # 大纲
                if not episode.outline:
                    outline = await writer.generate_episode_outline(
                        story_plan=story_plan,
                        characters=characters_data,
                        episode_number=ep_num,
                    )
                    episode.outline = outline
                    episode.status = "outlined"
                    await db.commit()

                # 剧本（使用结构化摘要保持跨集连贯性）
                prev_summary = ""
                if ep_num > 1:
                    prev_stmt = select(Episode).where(
                        Episode.project_id == project_id,
                        Episode.episode_number == ep_num - 1,
                    )
                    prev_result = await db.execute(prev_stmt)
                    prev_ep = prev_result.scalars().first()
                    if prev_ep:
                        if summary_matches_script(prev_ep.summary, prev_ep.script_content or ""):
                            prev_summary = prev_ep.summary
                        elif prev_ep.script_content:
                            prev_summary = prev_ep.script_content[:500]

                script = await writer.generate_episode_script(
                    story_plan=story_plan,
                    characters=characters_data,
                    episode_number=ep_num,
                    outline=episode.outline or "",
                    prev_episode_summary=prev_summary,
                )
                episode.script_content = script
                episode.status = "written"
                await db.commit()

                # 生成结构化摘要
                try:
                    summary_data = await writer.generate_episode_summary(
                        episode_number=ep_num,
                        script_content=script,
                    )
                    if "raw_text" not in summary_data:
                        summary_data = dict(summary_data)
                        summary_data["script_fingerprint"] = script_fingerprint(script)
                        episode.summary = json.dumps(summary_data, ensure_ascii=False)
                        await db.commit()
                except Exception:
                    pass  # 摘要生成失败不影响主流程

            except Exception as e:
                _update_task(task_id, current=f"第 {ep_num} 集失败: {str(e)[:50]}")
                # 继续下一集，不中断

    _update_task(task_id, status="done", done=total, current=f"全部 {total} 集生成完成")


# ── APIs ──

@router.post("/plan")
async def generate_story_plan(req: StoryPlanRequest, db: AsyncSession = Depends(get_db)):
    """生成故事骨架（/plan 阶段）。

    - 无剧本：从头创作骨架，并清空旧角色/空大纲/场景
    - 有剧本但无骨架：根据已有剧本反推骨架，保留剧本与角色
    - 有剧本且已有骨架：拒绝覆盖，避免与成稿冲突
    """
    stmt = select(Project).where(Project.id == req.project_id)
    result = await db.execute(stmt)
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(404, "项目不存在")

    ep_stmt = select(Episode).where(Episode.project_id == req.project_id).order_by(Episode.episode_number)
    ep_result = await db.execute(ep_stmt)
    existing_eps = list(ep_result.scalars().all())
    scripted_eps = [ep for ep in existing_eps if (ep.script_content or "").strip()]
    has_scripts = bool(scripted_eps)

    if has_scripts and project.story_structure:
        raise HTTPException(400, "已有剧本与故事骨架，不能重新生成。如需重做请先删除剧本。")

    writer = await _get_writer(db)

    if has_scripts:
        char_stmt = select(Character).where(Character.project_id == req.project_id)
        char_result = await db.execute(char_stmt)
        characters = [
            {
                "name": c.name,
                "role_type": c.role_type,
                "role_description": c.role_description,
                "personality": c.personality,
            }
            for c in char_result.scalars().all()
        ]
        story_plan = await writer.infer_story_plan_from_scripts(
            title=project.title or "未命名短剧",
            genre=project.genre or "都市情感",
            audience=project.audience or "全年龄",
            tone=project.tone or "爽燃",
            ending_type=project.ending_type or "大团圆",
            total_episodes=project.total_episodes or len(scripted_eps),
            episodes=[
                {
                    "episode_number": ep.episode_number,
                    "title": ep.title,
                    "outline": ep.outline,
                    "script_content": ep.script_content,
                }
                for ep in scripted_eps
            ],
            characters=characters,
            extra_requirements=req.extra_requirements,
        )
        project.story_structure = story_plan
        if project.status in (None, "", "draft"):
            project.status = "planning"
        await db.commit()
        return {"project_id": project.id, "story_plan": story_plan, "source": "scripts"}

    # 无剧本：从头创作。角色是正典写入口，creative 分支不再删除角色（P0-B §4.3）；
    # 仅清空空场景与未成稿分集，避免与新骨架冲突。
    for ep in existing_eps:
        if not ep.script_content:
            await db.delete(ep)

    scene_stmt = select(Scene).where(Scene.project_id == req.project_id)
    scene_result = await db.execute(scene_stmt)
    for s in scene_result.scalars().all():
        await db.delete(s)

    story_plan = await writer.generate_story_plan(
        genre=project.genre or "都市情感",
        audience=project.audience or "全年龄",
        tone=project.tone or "爽燃",
        ending_type=project.ending_type or "大团圆",
        total_episodes=project.total_episodes,
        extra_requirements=req.extra_requirements,
    )

    project.story_structure = story_plan
    project.status = "planning"
    await db.commit()

    return {"project_id": project.id, "story_plan": story_plan, "source": "creative"}


@router.post("/characters")
async def generate_characters(req: CharacterGenerateRequest, db: AsyncSession = Depends(get_db)):
    """生成角色体系（upsert，禁止 delete-all；P0-B §4.3）。

    - 按项目内唯一 ``name`` 匹配存量角色做 upsert，不再整表删除；
    - ``targets`` 携带的存量角色逐个 ``guard_sheet_writable`` 双 CAS；
    - confirmed（locked）角色不得被覆盖、重命名或同名重建。
    """
    from .characters import _build_character_out

    stmt = select(Project).where(Project.id == req.project_id)
    result = await db.execute(stmt)
    project = result.scalar_one_or_none()
    if not project or not project.story_structure:
        raise HTTPException(400, "请先生成故事骨架")

    existing = (
        await db.execute(select(Character).where(Character.project_id == req.project_id))
    ).scalars().all()
    by_name: dict[str, Character] = {}
    for c in existing:
        by_name.setdefault(c.name, c)

    # 存量 target 逐个 guard（双 CAS），确保 locked 不被覆盖、CAS 不陈旧。
    target_map: dict[int, CharacterVersionRef] = {}
    for t in req.targets:
        ch = await guard.guard_sheet_writable(
            db,
            t.character_id,
            expected_sheet_revision=t.expected_sheet_revision,
            expected_row_version=t.expected_row_version,
        )
        if ch.project_id != req.project_id:
            raise guard.TargetSetMismatch(
                "target character does not belong to project",
                details={"project_id": req.project_id, "character_id": t.character_id},
            )
        target_map[t.character_id] = t

    writer = await _get_writer(db)
    characters_data = await writer.generate_characters(
        story_plan=project.story_structure,
        total_episodes=project.total_episodes,
    )

    def _fields(char_data: dict) -> dict:
        return {
            "role_type": char_data.get("role_type", "supporting"),
            "age": char_data.get("age", ""),
            "role_description": char_data.get("public_identity", ""),
            "appearance": char_data.get("appearance", ""),
            "personality": json.dumps(char_data.get("personality", []), ensure_ascii=False),
            "motivation": char_data.get("motivation", ""),
            "conflict": char_data.get("core_conflict", ""),
            "satisfaction_role": char_data.get("satisfaction_role", ""),
            "catchphrase": char_data.get("catchphrase", ""),
        }

    persisted: list[Character] = []
    for char_data in characters_data.get("characters", []):
        name = char_data.get("name", "未命名")
        fields = _fields(char_data)
        cur = by_name.get(name)
        if cur is not None:
            # locked 角色不得被覆盖或同名重建。
            await guard.guard_sheet_writable(db, cur.id)
            t = target_map.get(cur.id)
            expected_rv = t.expected_row_version if t else cur.sheet_row_version
            await guard.cas_update_character_sheet(db, cur.id, expected_rv, **fields)
            persisted.append(cur)
        else:
            new_ch = Character(project_id=req.project_id, name=name, **fields)
            db.add(new_ch)
            await db.flush()
            persisted.append(new_ch)

    await db.commit()
    out = [await _build_character_out(db, c) for c in persisted]
    return {"project_id": req.project_id, "characters": out}


# ── 异步生成接口（后台运行 + 进度查询） ──────────

@router.post("/episode/async")
async def generate_episode_async(req: EpisodeGenerateRequest, background_tasks: BackgroundTasks):
    """异步生成单集，返回 task_id 供进度查询"""
    task_id = _init_task("single", total=1, label=f"第 {req.episode_number} 集")
    background_tasks.add_task(
        _run_single_episode, task_id, req.project_id, req.episode_number
    )
    return {"task_id": task_id, "episode_number": req.episode_number}


@router.post("/batch/async")
async def batch_generate_async(req: BatchGenerateRequest, background_tasks: BackgroundTasks):
    """异步批量生成，返回 task_id 供进度查询"""
    total = req.end_episode - req.start_episode + 1
    task_id = _init_task("batch", total=total, label=f"第 {req.start_episode}-{req.end_episode} 集")
    background_tasks.add_task(
        _run_batch_episodes, task_id, req.project_id, req.start_episode, req.end_episode, req.skip_existing
    )
    return {"task_id": task_id, "total": total}


@router.get("/task/{task_id}")
async def get_task_progress(task_id: str, db: AsyncSession = Depends(get_db)):
    """查询任务进度（委托统一 task service，附带兼容旧字段）。"""
    try:
        tid = int(task_id)
    except (TypeError, ValueError):
        raise guard.TaskNotFound(f"task {task_id} not found")
    public = await get_public_task(db, tid)  # raises TaskNotFound, redacts lease token
    legacy_status_map = {"processing": "running", "completed": "done", "pending": "running"}
    total_steps = public.get("total_steps") or 1
    progress = public.get("progress") or 0
    status = public.get("status")
    done_steps = total_steps if status == "completed" else round(progress / 100 * total_steps)
    return {
        "id": str(public.get("id")),
        "type": public.get("task_type"),
        "status": legacy_status_map.get(status, status),
        "total": total_steps,
        "done": min(total_steps, done_steps),
        "progress": progress,
        "current": public.get("task_name"),
        "label": public.get("task_name"),
        "error": public.get("error_message"),
        "started_at": public.get("started_at"),
        "task": public,
    }


@router.post("/review")
async def review_episode(req: EpisodeReviewRequest, db: AsyncSession = Depends(get_db)):
    """Run the same formal editorial review used by AutoPilot."""
    stmt = select(Episode).where(
        Episode.project_id == req.project_id,
        Episode.episode_number == req.episode_number,
    )
    result = await db.execute(stmt)
    episode = result.scalars().first()
    if not episode or not episode.script_content:
        raise HTTPException(400, "该集还没有剧本内容")
    project = await db.get(Project, req.project_id)
    if not project:
        raise HTTPException(404, "项目不存在")

    writer = await _get_writer(db)
    gate = await run_episode_editorial_gate(
        db,
        writer,
        project,
        episode,
        allow_rewrite=False,
    )
    return {"episode_number": req.episode_number, "review": gate.report}


@router.post("/polish")
async def polish_episode(req: EpisodePolishRequest, db: AsyncSession = Depends(get_db)):
    """按爆款短剧标准二次润色改写单集剧本"""
    stmt = select(Episode).where(
        Episode.project_id == req.project_id,
        Episode.episode_number == req.episode_number,
    )
    result = await db.execute(stmt)
    episode = result.scalars().first()
    if not episode or not episode.script_content:
        raise HTTPException(400, "该集还没有剧本内容")

    writer = await _get_writer(db)
    review_notes = json.dumps(episode.quality_score, ensure_ascii=False) if episode.quality_score else ""
    polished = await writer.polish_episode(
        episode_number=req.episode_number,
        script_content=episode.script_content,
        review_notes=review_notes,
    )

    old_report = dict(episode.quality_score or {})
    old_report.update({
        "passed": False,
        "stale": True,
        "stale_reason": "script_polished",
    })
    episode.script_content = polished
    episode.summary = None
    episode.status = "written"
    # Preserve formal evidence for diagnosis while retaining its old fingerprint,
    # which deliberately prevents it from authorizing the rewritten script.
    episode.quality_score = old_report
    episode.review_notes = "已执行发布前润色，请重新质量自检"
    return {"episode_number": req.episode_number, "script": polished}


@router.get("/genres")
async def list_genres():
    """获取所有题材列表"""
    from ..config import KNOWLEDGE_DIR
    filepath = KNOWLEDGE_DIR / "references" / "genre-guide.md"
    if filepath.exists():
        return {"genre_guide": filepath.read_text(encoding="utf-8")}
    return {"genre_guide": ""}


@router.get("")
async def list_scripts(project_id: int, db: AsyncSession = Depends(get_db)):
    """获取项目的所有剧本（按 episode_number 排序）。"""
    stmt = (
        select(Episode)
        .where(Episode.project_id == project_id)
        .order_by(Episode.episode_number)
    )
    result = await db.execute(stmt)
    episodes = result.scalars().all()
    return [
        {
            "id": ep.id,
            "episode_id": ep.episode_number,
            "title": ep.title or f"第{ep.episode_number}集",
            "content": ep.script_content or "",
            "outline": ep.outline or "",
            "status": ep.status or "draft",
            "updated_at": ep.updated_at.isoformat() if ep.updated_at else None,
        }
        for ep in episodes
    ]
