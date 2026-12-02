"""AI 自动制片 API

把现有的故事骨架、角色、剧本、分镜、视频与合成能力编排成一个任务。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import asyncio
import hashlib
import re
from datetime import date, datetime
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..ai.agents.script_writer import ScriptWriterAgent
from ..ai.agents.storyboard_artist import StoryboardArtistAgent
from ..ai.manager import AIManager
from ..ai.utils import clean_think_tags, extract_json
from ..config import DATA_DIR, STORAGE_DIR
from ..database import get_db, get_session_factory
from ..models.character import Character, Scene
from ..models.project import Episode, Project
from ..models.storyboard import Storyboard
from ..models.task import AIConfig
from ..services.continuity import (
    analyze_episode_continuity,
    build_character_consistency_prompt,
    build_continuity_image_prompt,
    build_continuity_video_prompt,
    build_scene_prompt,
    enforce_storyboard_scene_continuity,
)
from ..services import prompt_compiler
from ..services import prompt_compiler_registry

# Declare the publish-pack cover-image provider call site to the compiler facade.
prompt_compiler_registry.register_call_site(
    "api.autopilot._maybe_generate_cover_image.generate_image",
    __file__,
    1931,
    method="generate_image",
    kind="cover",
)
from .characters import _build_image_prompt, _build_ultra_safe_image_prompt, _is_content_filter_error
from ..services import character_guard as guard
from ..services.editorial import (
    run_episode_editorial_gate,
    script_fingerprint,
    summary_matches_script,
)
from .schemas import CharacterVersionRef
from .video import (
    _init_video_task,
    _load_persisted_task,
    _run_batch_video,
    _run_compose_episode,
    _run_export_project,
)
from .release import _check_episode

router = APIRouter(prefix="/api/autopilot", tags=["autopilot"])



class AutoPilotStartRequest(BaseModel):
    """一键制片请求。"""

    project_id: Optional[int] = None
    title: str = ""
    premise: str = ""
    genre: str = "都市情感"
    audience: str = "女频"
    tone: str = "爽燃"
    ending_type: str = "大团圆"
    total_episodes: int = Field(default=24, ge=1, le=120)
    start_episode: int = Field(default=1, ge=1)
    end_episode: int = Field(default=3, ge=1)
    depth: Literal[
        "script", "storyboard", "video", "full",
        "comic_storyboard", "comic_full",
    ] = "storyboard"
    skip_existing: bool = True
    auto_review: bool = True
    auto_polish: bool = False
    include_character_images: bool = False
    regenerate_plan: bool = False
    regenerate_characters: bool = False
    overwrite_storyboards: bool = False
    burn_subtitles: bool = True
    include_tts: bool = True
    include_bgm: bool = True
    include_ai_watermark: bool = True
    generate_publish_pack: bool = True
    include_cover_image: bool = False
    auto_repair: bool = True
    daily_plan_id: Optional[int] = None
    character_targets: "list[CharacterVersionRef]" = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_range(self):
        if self.end_episode < self.start_episode:
            raise ValueError("结束集数不能小于起始集数")
        if self.end_episode > self.total_episodes:
            self.end_episode = self.total_episodes
        return self


def _comic_pipeline_options_for_autopilot(project: Project, req: AutoPilotStartRequest):
    """Resolve AutoPilot comic options from the same project-aware boundary."""
    from ..services.comic.pipeline import comic_pipeline_options_for_project

    return comic_pipeline_options_for_project(
        project,
        profile="publish",
        overrides={
            "skip_existing_images": True,
            "burn_subtitles": req.burn_subtitles,
            "include_bgm": req.include_bgm,
        },
    )


class AutoPilotTaskResponse(BaseModel):
    task_id: str


class IdeaGenerateRequest(BaseModel):
    """短剧选题生成请求。"""

    genre: str = "都市情感"
    audience: str = "女频"
    tone: str = "爽燃"
    ending_type: str = "大团圆"
    seed_keyword: str = ""
    use_ai: bool = True


class DailyPlanRequest(BaseModel):
    name: str = "默认日更计划"
    enabled: bool = False
    run_time: str = "09:00"
    project_id: Optional[int] = None
    title_seed: str = ""
    premise_seed: str = ""
    genre: str = "都市情感"
    audience: str = "女频"
    tone: str = "爽燃"
    ending_type: str = "大团圆"
    total_episodes: int = Field(default=24, ge=1, le=120)
    next_episode: int = Field(default=1, ge=1)
    episodes_per_run: int = Field(default=1, ge=1, le=10)
    depth: Literal["script", "storyboard", "video", "full"] = "storyboard"
    auto_review: bool = True
    auto_polish: bool = False
    include_character_images: bool = False
    include_tts: bool = True
    include_bgm: bool = True
    include_ai_watermark: bool = True
    generate_publish_pack: bool = True
    include_cover_image: bool = False
    auto_repair: bool = True

    @model_validator(mode="after")
    def validate_daily_plan(self):
        if not self.run_time or len(self.run_time.split(":")) != 2:
            raise ValueError("运行时间格式应为 HH:MM")
        hour, minute = self.run_time.split(":")
        if not (hour.isdigit() and minute.isdigit() and 0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
            raise ValueError("运行时间格式应为 HH:MM")
        if self.next_episode > self.total_episodes:
            self.next_episode = self.total_episodes
        return self


class ContinuityRepairRequest(BaseModel):
    start_episode: int = Field(default=1, ge=1)
    end_episode: Optional[int] = Field(default=None, ge=1)
    depth: Literal["storyboard", "video", "full"] = "storyboard"
    include_tts: bool = False
    include_bgm: bool = False
    include_ai_watermark: bool = False
    burn_subtitles: bool = False


STATUS_MAP = {"processing": "running", "completed": "done", "failed": "failed", "pending": "running"}


DAILY_PRESETS = [
    {
        "id": "rookie_storyboard",
        "name": "新手日更",
        "badge": "推荐",
        "description": "每天先稳定产出 1 集剧本和分镜，确认质量后再生成视频。",
        "form": {
            "total_episodes": 24,
            "start_episode": 1,
            "end_episode": 1,
            "depth": "storyboard",
            "auto_review": True,
            "auto_polish": False,
            "include_character_images": False,
            "generate_publish_pack": True,
            "include_cover_image": False,
            "auto_repair": True,
            "skip_existing": True,
            "overwrite_storyboards": False,
        },
    },
    {
        "id": "batch_script_pack",
        "name": "先囤剧本",
        "badge": "省钱",
        "description": "一次生成 5 集剧本，适合先把故事跑顺，后面再分镜和视频。",
        "form": {
            "total_episodes": 24,
            "start_episode": 1,
            "end_episode": 5,
            "depth": "script",
            "auto_review": True,
            "auto_polish": True,
            "include_character_images": False,
            "generate_publish_pack": True,
            "include_cover_image": False,
            "auto_repair": True,
            "skip_existing": True,
            "overwrite_storyboards": False,
        },
    },
    {
        "id": "visual_ready",
        "name": "分镜成套",
        "badge": "高效",
        "description": "生成 3 集剧本和分镜，适合下午集中检查镜头并批量出视频。",
        "form": {
            "total_episodes": 24,
            "start_episode": 1,
            "end_episode": 3,
            "depth": "storyboard",
            "auto_review": True,
            "auto_polish": False,
            "include_character_images": False,
            "generate_publish_pack": True,
            "include_cover_image": False,
            "auto_repair": True,
            "skip_existing": True,
            "overwrite_storyboards": False,
        },
    },
    {
        "id": "full_episode",
        "name": "单集成片",
        "badge": "完整",
        "description": "自动跑 1 集到 MP4，依赖默认视频服务和本机 FFmpeg。",
        "form": {
            "total_episodes": 24,
            "start_episode": 1,
            "end_episode": 1,
            "depth": "full",
            "auto_review": True,
            "auto_polish": False,
            "include_character_images": True,
            "generate_publish_pack": True,
            "include_cover_image": True,
            "auto_repair": True,
            "skip_existing": True,
            "overwrite_storyboards": False,
        },
    },
]


def _task_db_path():
    return DATA_DIR / "dramaforge.db"


def _utc_now() -> str:
    return datetime.utcnow().isoformat(sep=" ")


def _local_now() -> datetime:
    return datetime.now()


def _bool_int(value: bool) -> int:
    return 1 if value else 0


def _row_bool(row: sqlite3.Row, key: str) -> bool:
    return bool(row[key])


def _ensure_default_daily_plan() -> sqlite3.Row:
    now = _utc_now()
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM autopilot_plans ORDER BY id LIMIT 1").fetchone()
        if row:
            return row
        cur = conn.execute(
            """
            INSERT INTO autopilot_plans (
                name, enabled, run_time, title_seed, premise_seed, genre, audience,
                tone, ending_type, total_episodes, next_episode, episodes_per_run,
                depth, auto_review, auto_polish, include_character_images,
                include_tts, include_bgm, include_ai_watermark,
                generate_publish_pack, include_cover_image, auto_repair,
                created_at, updated_at
            ) VALUES (
                '默认日更计划', 0, '09:00', '', '', '都市情感', '女频',
                '爽燃', '大团圆', 24, 1, 1,
                'storyboard', 1, 0, 0,
                1, 1, 1,
                1, 0, 1,
                ?, ?
            )
            """,
            (now, now),
        )
        return conn.execute("SELECT * FROM autopilot_plans WHERE id = ?", (cur.lastrowid,)).fetchone()


def _daily_plan_payload(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "enabled": _row_bool(row, "enabled"),
        "run_time": row["run_time"],
        "project_id": row["project_id"],
        "title_seed": row["title_seed"] or "",
        "premise_seed": row["premise_seed"] or "",
        "genre": row["genre"],
        "audience": row["audience"],
        "tone": row["tone"],
        "ending_type": row["ending_type"],
        "total_episodes": row["total_episodes"],
        "next_episode": row["next_episode"],
        "episodes_per_run": row["episodes_per_run"],
        "depth": row["depth"],
        "auto_review": _row_bool(row, "auto_review"),
        "auto_polish": _row_bool(row, "auto_polish"),
        "include_character_images": _row_bool(row, "include_character_images"),
        "include_tts": _row_bool(row, "include_tts"),
        "include_bgm": _row_bool(row, "include_bgm"),
        "include_ai_watermark": _row_bool(row, "include_ai_watermark"),
        "generate_publish_pack": _row_bool(row, "generate_publish_pack"),
        "include_cover_image": _row_bool(row, "include_cover_image"),
        "auto_repair": _row_bool(row, "auto_repair"),
        "last_run_task_id": row["last_run_task_id"],
        "last_run_at": row["last_run_at"],
        "last_run_date": row["last_run_date"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _update_daily_plan_from_request(plan_id: int, req: DailyPlanRequest) -> sqlite3.Row:
    now = _utc_now()
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            UPDATE autopilot_plans
               SET name = ?, enabled = ?, run_time = ?, project_id = ?,
                   title_seed = ?, premise_seed = ?, genre = ?, audience = ?,
                   tone = ?, ending_type = ?, total_episodes = ?, next_episode = ?,
                   episodes_per_run = ?, depth = ?, auto_review = ?, auto_polish = ?,
                   include_character_images = ?, include_tts = ?, include_bgm = ?,
                   include_ai_watermark = ?, generate_publish_pack = ?,
                   include_cover_image = ?, auto_repair = ?, updated_at = ?
             WHERE id = ?
            """,
            (
                req.name,
                _bool_int(req.enabled),
                req.run_time,
                req.project_id,
                req.title_seed,
                req.premise_seed,
                req.genre,
                req.audience,
                req.tone,
                req.ending_type,
                req.total_episodes,
                req.next_episode,
                req.episodes_per_run,
                req.depth,
                _bool_int(req.auto_review),
                _bool_int(req.auto_polish),
                _bool_int(req.include_character_images),
                _bool_int(req.include_tts),
                _bool_int(req.include_bgm),
                _bool_int(req.include_ai_watermark),
                _bool_int(req.generate_publish_pack),
                _bool_int(req.include_cover_image),
                _bool_int(req.auto_repair),
                now,
                plan_id,
            ),
        )
        return conn.execute("SELECT * FROM autopilot_plans WHERE id = ?", (plan_id,)).fetchone()


def _estimate_steps(req: AutoPilotStartRequest) -> int:
    episode_count = req.end_episode - req.start_episode + 1
    total = 3 + episode_count
    if req.auto_review:
        total += episode_count
    if req.depth in ("storyboard", "video", "full"):
        total += episode_count
    if req.depth in ("comic_storyboard", "comic_full"):
        total += episode_count
    if req.include_character_images:
        total += 1
    if req.depth in ("video", "full"):
        total += episode_count
    if req.depth == "comic_full":
        total += episode_count * 2
    if req.depth == "full":
        total += episode_count + 1
    if req.auto_repair:
        total += 1
    if req.generate_publish_pack or req.include_cover_image:
        total += 1
    return max(total, 1)


def _init_autopilot_task(req: AutoPilotStartRequest) -> str:
    now = _utc_now()
    total = _estimate_steps(req)
    label = req.title.strip() or "AI 自动制片"
    result = {
        "logs": [],
        "warnings": [],
        "episodes": [],
        "child_tasks": [],
        "depth": req.depth,
        "request": req.model_dump(),
    }
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (
                task_type, task_name, project_id, status, progress, total_steps,
                result, started_at, created_at
            ) VALUES (?, ?, ?, 'processing', 0, ?, ?, ?, ?)
            """,
            ("autopilot", label, req.project_id, total, json.dumps(result, ensure_ascii=False), now, now),
        )
        return str(cur.lastrowid)


def _read_task_result(task_id: str) -> dict:
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        row = conn.execute("SELECT result FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row or not row[0]:
        return {"logs": [], "warnings": [], "episodes": [], "child_tasks": []}
    try:
        return json.loads(row[0])
    except json.JSONDecodeError:
        return {"logs": [], "warnings": [], "episodes": [], "child_tasks": []}


def _task_payload(row: sqlite3.Row) -> dict:
    result = None
    if row["result"]:
        try:
            result = json.loads(row["result"])
        except json.JSONDecodeError:
            result = None

    total_steps = row["total_steps"] or 1
    progress = row["progress"] or 0
    return {
        "id": str(row["id"]),
        "status": STATUS_MAP.get(row["status"], row["status"]),
        "progress": progress,
        "total": total_steps,
        "done": min(total_steps, round(progress / 100 * total_steps)),
        "current": row["task_name"],
        "error": row["error_message"],
        "started_at": row["started_at"],
        "completed_at": row["completed_at"],
        "created_at": row["created_at"],
        "project_id": row["project_id"],
        "result": result,
    }


def _resume_request_from_task(row: sqlite3.Row) -> AutoPilotStartRequest:
    try:
        result = json.loads(row["result"] or "{}")
    except json.JSONDecodeError:
        result = {}

    raw_request = result.get("request")
    if not raw_request:
        raise HTTPException(400, "这个自动制片任务没有保存原始参数，无法自动续跑")

    raw_request = dict(raw_request)
    raw_request["project_id"] = raw_request.get("project_id") or row["project_id"] or result.get("project_id")
    raw_request["skip_existing"] = True
    raw_request["regenerate_plan"] = False
    raw_request["regenerate_characters"] = False
    raw_request["overwrite_storyboards"] = False
    if not raw_request.get("project_id"):
        raise HTTPException(400, "任务尚未创建项目，无法断点续跑，请重新开始自动制片")
    return AutoPilotStartRequest.model_validate(raw_request)


def _write_task(
    task_id: str,
    *,
    current: str,
    done: int,
    total: int,
    status: str = "processing",
    result: dict | None = None,
    error: str | None = None,
    project_id: int | None = None,
) -> None:
    progress = 100 if status == "completed" else max(0, min(99, round(done / max(total, 1) * 100)))
    if status == "failed":
        progress = max(0, min(progress, 99))
    now = _utc_now()
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.execute(
            """
            UPDATE tasks
               SET task_name = ?,
                   project_id = COALESCE(?, project_id),
                   status = ?,
                   progress = ?,
                   total_steps = ?,
                   error_message = ?,
                   result = ?,
                   completed_at = CASE WHEN ? IN ('completed', 'failed') THEN ? ELSE completed_at END
             WHERE id = ?
            """,
            (
                current,
                project_id,
                status,
                progress,
                total,
                error,
                json.dumps(result or {}, ensure_ascii=False),
                status,
                now,
                task_id,
            ),
        )


class AutoPilotProgress:
    def __init__(self, task_id: str, total: int):
        self.task_id = task_id
        self.total = total
        self.done = 0
        self.result = _read_task_result(task_id)

    def _log(self, message: str, level: str = "info") -> None:
        self.result.setdefault("logs", []).append({
            "time": datetime.now().strftime("%H:%M:%S"),
            "message": message,
            "level": level,
        })
        self.result["logs"] = self.result["logs"][-80:]

    def note(self, message: str, *, level: str = "info", project_id: int | None = None) -> None:
        self._log(message, level)
        _write_task(
            self.task_id,
            current=message,
            done=self.done,
            total=self.total,
            result=self.result,
            project_id=project_id,
        )

    def step(self, message: str, *, level: str = "success", project_id: int | None = None) -> None:
        self.done = min(self.done + 1, self.total)
        self._log(message, level)
        _write_task(
            self.task_id,
            current=message,
            done=self.done,
            total=self.total,
            result=self.result,
            project_id=project_id,
        )

    def warning(self, message: str) -> None:
        self.result.setdefault("warnings", []).append(message)
        self.note(message, level="warning")

    def finish(self, message: str) -> None:
        self._log(message, "success")
        _write_task(
            self.task_id,
            current=message,
            done=self.total,
            total=self.total,
            status="completed",
            result=self.result,
        )

    def fail(self, message: str) -> None:
        self._log(message, "error")
        _write_task(
            self.task_id,
            current="自动制片失败",
            done=self.done,
            total=self.total,
            status="failed",
            result=self.result,
            error=message,
        )


async def _require_default_config(db: AsyncSession, service_type: str, label: str) -> None:
    stmt = select(AIConfig.id).where(AIConfig.service_type == service_type, AIConfig.is_default == True)
    result = await db.execute(stmt)
    if result.scalar_one_or_none() is None:
        raise HTTPException(400, f"请先在 AI 配置中添加默认{label}服务")


async def _default_service_map(db: AsyncSession) -> dict:
    stmt = select(AIConfig).where(AIConfig.is_default == True)
    result = await db.execute(stmt)
    configs = result.scalars().all()
    return {
        config.service_type: {
            "id": config.id,
            "name": config.name,
            "provider": config.provider,
            "model": config.model,
        }
        for config in configs
    }


async def _project_autopilot_snapshot(db: AsyncSession, project_id: int) -> dict | None:
    project = await db.get(Project, project_id)
    if not project:
        return None

    ep_stmt = select(Episode).where(Episode.project_id == project_id)
    ep_result = await db.execute(ep_stmt)
    episodes = ep_result.scalars().all()
    episode_ids = [ep.id for ep in episodes]
    storyboard_count = 0
    composed_count = 0
    if episode_ids:
        sb_stmt = select(Storyboard).where(Storyboard.episode_id.in_(episode_ids))
        sb_result = await db.execute(sb_stmt)
        storyboards = sb_result.scalars().all()
        storyboard_count = len(storyboards)
        composed_count = len({sb.episode_id for sb in storyboards if sb.composed_video_url})

    char_stmt = select(Character.id).where(Character.project_id == project_id)
    char_result = await db.execute(char_stmt)
    character_count = len(char_result.scalars().all())

    return {
        "id": project.id,
        "title": project.title,
        "has_story_plan": bool(project.story_structure),
        "character_count": character_count,
        "episode_count": len(episodes),
        "script_count": sum(1 for ep in episodes if ep.script_content),
        "storyboard_count": storyboard_count,
        "composed_count": composed_count,
        "total_episodes": project.total_episodes,
    }


def _is_comic_depth(depth: str) -> bool:
    return depth in ("comic_storyboard", "comic_full")


def _autopilot_requirements(req: AutoPilotStartRequest) -> list[tuple[str, str]]:
    required = [("text", "文本生成")]
    if req.include_character_images or req.include_cover_image:
        required.append(("image", "图片生成"))
    if req.depth in ("comic_storyboard", "comic_full"):
        required.append(("image", "图片生成"))
    if req.depth in ("video", "full"):
        required.append(("video", "视频生成"))
    return required


def _estimate_runtime_label(req: AutoPilotStartRequest) -> str:
    episode_count = req.end_episode - req.start_episode + 1
    if req.depth == "script":
        return f"约 {max(8, episode_count * 4)}-{max(15, episode_count * 8)} 分钟，主要取决于文本模型速度"
    if req.depth == "storyboard":
        return f"约 {max(12, episode_count * 8)}-{max(25, episode_count * 15)} 分钟，主要取决于文本模型速度"
    if req.depth == "video":
        return f"约 {episode_count * 20}-{episode_count * 90} 分钟，主要取决于视频模型排队时间"
    return f"约 {episode_count * 30}-{episode_count * 120} 分钟，视频生成和 FFmpeg 合成耗时最长"


def _cost_level(req: AutoPilotStartRequest) -> str:
    if req.depth == "script":
        return "低"
    if req.depth == "storyboard":
        return "低到中"
    if req.depth == "video":
        return "高"
    return "高"


def _pick(items: list[dict] | list[str], key: str, offset: int = 0):
    digest = hashlib.sha256(f"{key}:{offset}".encode("utf-8")).hexdigest()
    return items[int(digest[:8], 16) % len(items)]


def _clean_short_text(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit].strip(" ，。；;")


def _fallback_idea(
    genre: str,
    audience: str,
    tone: str,
    ending_type: str,
    seed_keyword: str = "",
    date_key: str | None = None,
) -> dict:
    """本地兜底选题：用于无 AI、定时日更或 AI 返回不稳定时。"""
    genre = (genre or "都市情感").strip()
    audience = (audience or "女频").strip()
    tone = (tone or "爽燃").strip()
    ending_type = (ending_type or "大团圆").strip()
    keyword = _clean_short_text(seed_keyword, 12)
    key = "|".join([genre, audience, tone, ending_type, keyword, date_key or _local_now().date().isoformat()])

    hook_bank = {
        "霸道总裁": [
            {"lead": "被误认成替身的普通女孩", "secret": "其实是救过男主的匿名恩人", "enemy": "豪门未婚妻联盟", "turn": "她用一份旧病例揭开十年前换命真相"},
            {"lead": "被全公司轻视的实习助理", "secret": "暗中掌握集团最大危机证据", "enemy": "夺权的副总", "turn": "她在发布会现场反向收购"},
        ],
        "甜宠": [
            {"lead": "被迫相亲的甜品师", "secret": "是男主少年时期唯一的光", "enemy": "伪善闺蜜", "turn": "一盒旧糖纸让双向暗恋曝光"},
            {"lead": "嘴硬心软的急诊医生", "secret": "偷偷资助过男主妹妹", "enemy": "造谣的前同事", "turn": "一场急救直播洗清她的所有污名"},
        ],
        "重生穿越": [
            {"lead": "重生回订婚宴的落魄千金", "secret": "记得所有背叛者的下一步", "enemy": "假千金和渣未婚夫", "turn": "她先退婚再夺回母亲遗产"},
            {"lead": "穿进短剧结局的炮灰女配", "secret": "知道男主真正的软肋", "enemy": "原书主角团", "turn": "她改写第一场审判让全局反转"},
        ],
        "战神归来": [
            {"lead": "隐姓埋名的退役战神", "secret": "曾救过整座城市", "enemy": "欺辱家人的地方豪强", "turn": "他用一枚旧勋章召回旧部"},
            {"lead": "被妻家瞧不起的上门女婿", "secret": "真实身份是边境统帅", "enemy": "觊觎产业的豪门", "turn": "封赏仪式当天全城改口"},
        ],
        "家庭伦理": [
            {"lead": "被婆家逼净身出户的单亲妈妈", "secret": "藏着孩子身世的关键证据", "enemy": "重男轻女的婆家", "turn": "她在家宴上公开亲子鉴定"},
            {"lead": "照顾全家的长女", "secret": "早已拿到父亲遗嘱备份", "enemy": "贪心亲戚", "turn": "她用一段录音夺回家产"},
        ],
        "悬疑探案": [
            {"lead": "被停职的女刑警", "secret": "发现旧案和家人失踪有关", "enemy": "伪装成受害者的真凶", "turn": "她用一枚纽扣串起三起案件"},
            {"lead": "经营旧书店的侧写师", "secret": "能从留言中还原作案动机", "enemy": "模仿犯", "turn": "他在直播连线中锁定凶手"},
        ],
        "战神+萌宝": [
            {"lead": "带娃归来的单亲妈妈", "secret": "孩子父亲是失忆战神", "enemy": "抢孩子的豪门亲族", "turn": "萌宝一句童言唤醒战神记忆"},
            {"lead": "隐藏身份的战神爸爸", "secret": "女儿是破解阴谋的唯一证人", "enemy": "冒名顶替的亲戚", "turn": "亲子运动会变成身份揭晓现场"},
        ],
        "重生+复仇": [
            {"lead": "死后重回生日宴的女主", "secret": "知道谁换走了她的人生", "enemy": "白莲继妹和伪善父亲", "turn": "她用生日视频完成第一轮反杀"},
            {"lead": "重生到破产前夜的创业者", "secret": "掌握对手融资骗局", "enemy": "背刺合伙人", "turn": "他把陷阱改成公开审判"},
        ],
    }
    hooks = hook_bank.get(genre, hook_bank["家庭伦理"] if genre == "都市情感" else hook_bank["重生+复仇"])
    hook = _pick(hooks, key)

    title_bank = [
        f"{hook['lead']}不装了",
        f"{keyword}之后我翻盘了" if keyword else f"{hook['turn'].split('，')[0]}",
        f"被看轻那天，我让全场改口",
        f"真相曝光后，他们都跪了",
        f"第1集就反杀",
    ]
    title = _pick(title_bank, key, 1)

    if keyword and keyword not in title:
        premise_intro = f"围绕“{keyword}”展开，"
    else:
        premise_intro = ""
    ending_phrase = f"{ending_type}逆袭" if ending_type.endswith("式") else f"{ending_type}式逆袭"
    premise = (
        f"{premise_intro}{hook['lead']}被{hook['enemy']}步步紧逼，"
        f"所有人都以为她已经没有退路，却不知道她{hook['secret']}。"
        f"她决定先示弱再布局，最终{hook['turn']}，完成{ending_phrase}。"
    )

    selling_points = [
        "开场 30 秒给强羞辱和强反击钩子",
        f"{genre}+{tone}，适合竖屏短剧快速推进",
        "场景集中在家宴、发布会、公司、病房等低成本空间",
        f"按{audience}口味突出身份反差、情绪补偿和连续反转",
    ]
    return {
        "title": _clean_short_text(title, 32),
        "premise": _clean_short_text(premise, 260),
        "selling_points": selling_points,
        "audience_note": f"面向{audience}，每集结尾保留一个误会、证据或身份揭晓钩子。",
        "source": "local",
    }


def _normalize_idea_payload(data: dict, fallback: dict, source: str = "ai") -> dict:
    title = _clean_short_text(data.get("title"), 32) or fallback["title"]
    premise = _clean_short_text(data.get("premise"), 260) or fallback["premise"]
    points = data.get("selling_points")
    if isinstance(points, str):
        points = [part.strip(" -，。") for part in points.replace("；", "\n").split("\n") if part.strip()]
    elif not isinstance(points, list):
        points = []
    selling_points = [_clean_short_text(point, 80) for point in points if _clean_short_text(point, 80)]
    if not selling_points:
        selling_points = fallback["selling_points"]
    return {
        "title": title,
        "premise": premise,
        "selling_points": selling_points[:5],
        "audience_note": _clean_short_text(data.get("audience_note"), 120) or fallback["audience_note"],
        "source": source,
    }


def _clean_labeled_value(value: str, limit: int) -> str:
    text = re.sub(r"^[\"'“”‘’《<\s]+|[\"'“”‘’》>，。,;\s]+$", "", value or "")
    text = re.sub(r"^[：:=-]+", "", text).strip()
    return _clean_short_text(text, limit)


def _trim_before_next_label(value: str) -> str:
    next_label = re.search(
        r"[,，]\s*[\"'“”‘’]?(?:title|premise|selling_points|audience_note|剧名|标题|一句创意|创意|卖点|爆点|看点|受众说明|目标观众)[\"'“”‘’]?\s*[:：]",
        value,
        re.IGNORECASE,
    )
    return value[:next_label.start()] if next_label else value


def _extract_labeled_value(text: str, labels: list[str], limit: int) -> str:
    label_pattern = "|".join(re.escape(label) for label in labels)
    pattern = re.compile(
        rf"(?:^|\n)\s*(?:[-*]\s*)?[\"'“”‘’]?(?:{label_pattern})[\"'“”‘’]?\s*[:：]\s*(.+)",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        value = _trim_before_next_label(match.group(1).strip())
        if value:
            return _clean_labeled_value(value, limit)
    return ""


def _split_labeled_points(value: str) -> list[str]:
    if not value:
        return []
    parsed = extract_json(value)
    if isinstance(parsed, list):
        return [_clean_short_text(item, 80) for item in parsed if _clean_short_text(item, 80)]
    if isinstance(parsed, dict) and isinstance(parsed.get("selling_points"), list):
        return [_clean_short_text(item, 80) for item in parsed["selling_points"] if _clean_short_text(item, 80)]

    normalized = re.sub(r"[\[\]\"'“”‘’]", "", value)
    parts = re.split(r"(?:\n|；|;|、|\||/|(?:^|\s)\d+[.、)]\s*)", normalized)
    return [_clean_labeled_value(part, 80) for part in parts if _clean_labeled_value(part, 80)]


def _extract_labeled_points(text: str) -> list[str]:
    label_pattern = "|".join(re.escape(label) for label in ["selling_points", "selling points", "卖点", "爆点", "看点"])
    pattern = re.compile(
        rf"(?:^|\n)\s*(?:[-*]\s*)?[\"'“”‘’]?(?:{label_pattern})[\"'“”‘’]?\s*[:：]\s*(.+)",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        points = _split_labeled_points(match.group(1))
        if points:
            return points[:5]

    bullet_points = []
    for line in text.splitlines():
        line = line.strip()
        if re.match(r"^(?:[-*]|\d+[.、)])\s*", line):
            cleaned = _clean_labeled_value(re.sub(r"^(?:[-*]|\d+[.、)])\s*", "", line), 80)
            if cleaned and not any(key in cleaned for key in ["剧名", "一句创意", "受众说明"]):
                bullet_points.append(cleaned)
    return bullet_points[:5]


def _extract_natural_idea(text: str) -> dict:
    idea: dict = {}
    title_match = re.search(r"《([^》\n]{2,32})》\s*[:：，,]?\s*([^\n]{0,260})", text)
    if title_match:
        idea["title"] = _clean_short_text(title_match.group(1), 32)
        if title_match.group(2):
            idea["premise"] = _clean_labeled_value(title_match.group(2), 260)

    if not idea.get("title"):
        title_match = re.search(r"(?:名为|叫做|标题为|剧名为)\s*[《\"'“”‘’]?([^，。；;：:\n]{2,32})", text)
        if title_match:
            idea["title"] = _clean_labeled_value(title_match.group(1), 32)

    if not idea.get("premise"):
        premise_match = re.search(r"(讲述[^。！？\n]{12,240}[。！？]?)", text)
        if premise_match:
            idea["premise"] = _clean_labeled_value(premise_match.group(1), 260)

    if not idea.get("premise"):
        for line in text.splitlines():
            line = _clean_labeled_value(line, 260)
            if len(line) >= 24 and line != idea.get("title") and not any(key in line for key in ["卖点", "受众说明", "JSON"]):
                idea["premise"] = line
                break

    return idea


def _repair_idea_from_text(raw_text: str, fallback: dict) -> dict | None:
    text = clean_think_tags(raw_text)
    title = _extract_labeled_value(text, ["title", "剧名", "标题"], 32)
    premise = _extract_labeled_value(text, ["premise", "一句创意", "创意", "故事创意", "剧情梗概"], 260)
    audience_note = _extract_labeled_value(text, ["audience_note", "audience note", "受众说明", "目标观众"], 120)
    selling_points = _extract_labeled_points(text)

    natural = _extract_natural_idea(text)
    title = title or natural.get("title", "")
    premise = premise or natural.get("premise", "")

    if not title and not premise:
        return None

    return _normalize_idea_payload(
        {
            "title": title,
            "premise": premise,
            "selling_points": selling_points,
            "audience_note": audience_note,
        },
        fallback,
        source="ai_repaired",
    )


async def _generate_ai_idea(req: IdeaGenerateRequest, db: AsyncSession) -> dict:
    fallback = _fallback_idea(req.genre, req.audience, req.tone, req.ending_type, req.seed_keyword)
    if not req.use_ai:
        return fallback

    system_prompt = (
        "你是中文竖屏短剧平台的选题总监，擅长给新手创作者设计低成本、强钩子、可连续日更的短剧选题。"
        "只输出一行严格 JSON 对象，不要 Markdown，不要解释，不要在 JSON 前后添加任何文字。"
    )
    user_prompt = f"""
请为今天生成 1 个原创短剧选题，要求适合 AI 自动生产。

题材：{req.genre}
受众：{req.audience}
基调：{req.tone}
结局：{req.ending_type}
关键词或已有想法：{req.seed_keyword or "无"}

硬性要求：
1. 不碰真实公众人物、真实品牌、影视 IP 或已知小说剧情。
2. 主角、冲突、反转要清楚，第一集就能开爽点。
3. 场景尽量低成本，适合竖屏短剧自动分镜和视频生成。
4. 剧名不超过 16 个中文字符，一句创意不超过 120 个中文字符。

只输出一行严格 JSON，对象字段名必须固定为 title、premise、selling_points、audience_note：
{{
  "title": "剧名",
  "premise": "一句创意",
  "selling_points": ["卖点1", "卖点2", "卖点3"],
  "audience_note": "目标观众说明"
}}
"""
    provider = await AIManager(db).get_text_provider()
    raw = await provider.generate_text(system_prompt, user_prompt, temperature=0.65, max_tokens=900)
    cleaned = clean_think_tags(raw)
    data = extract_json(cleaned)
    if not isinstance(data, dict) or "raw_text" in data:
        repaired = _repair_idea_from_text(cleaned, fallback)
        if repaired:
            return repaired
        fallback["warning"] = "AI 返回无法识别，已使用本地兜底选题"
        return fallback
    return _normalize_idea_payload(data, fallback)


async def _create_daily_project(db: AsyncSession, plan: sqlite3.Row) -> Project:
    day = _local_now().strftime("%Y%m%d")
    idea = _fallback_idea(
        plan["genre"] or "都市情感",
        plan["audience"] or "女频",
        plan["tone"] or "爽燃",
        plan["ending_type"] or "大团圆",
        plan["premise_seed"] or plan["title_seed"] or "",
        date_key=day,
    )
    title_seed = (plan["title_seed"] or "").strip() or idea["title"]
    premise = (plan["premise_seed"] or "").strip() or idea["premise"]
    project = Project(
        title=f"{title_seed}_{day}",
        description=premise,
        genre=plan["genre"] or "都市情感",
        audience=plan["audience"] or "女频",
        tone=plan["tone"] or "爽燃",
        ending_type=plan["ending_type"] or "大团圆",
        total_episodes=plan["total_episodes"] or 24,
        language="zh-CN",
        status="draft",
    )
    db.add(project)
    await db.flush()
    await db.refresh(project)
    await db.commit()
    return project


async def _daily_plan_to_request(plan: sqlite3.Row, db: AsyncSession) -> AutoPilotStartRequest:
    project_id = plan["project_id"]
    next_episode = int(plan["next_episode"] or 1)
    total_episodes = int(plan["total_episodes"] or 24)

    project = await db.get(Project, project_id) if project_id else None
    if not project or next_episode > total_episodes:
        project = await _create_daily_project(db, plan)
        project_id = project.id
        next_episode = 1
        with sqlite3.connect(_task_db_path(), timeout=30) as conn:
            conn.execute(
                "UPDATE autopilot_plans SET project_id = ?, next_episode = 1, updated_at = ? WHERE id = ?",
                (project_id, _utc_now(), plan["id"]),
            )

    end_episode = min(total_episodes, next_episode + int(plan["episodes_per_run"] or 1) - 1)
    depth = plan["depth"] or "storyboard"
    if project and getattr(project, "production_mode", None) == "comic":
        depth = "comic_full"
    return AutoPilotStartRequest(
        daily_plan_id=plan["id"],
        project_id=project_id,
        title=project.title,
        premise=project.description or plan["premise_seed"] or "",
        genre=plan["genre"] or project.genre or "都市情感",
        audience=plan["audience"] or project.audience or "女频",
        tone=plan["tone"] or project.tone or "爽燃",
        ending_type=plan["ending_type"] or project.ending_type or "大团圆",
        total_episodes=total_episodes,
        start_episode=next_episode,
        end_episode=end_episode,
        depth=depth,
        skip_existing=True,
        auto_review=bool(plan["auto_review"]),
        auto_polish=bool(plan["auto_polish"]),
        include_character_images=bool(plan["include_character_images"]),
        regenerate_plan=False,
        regenerate_characters=False,
        overwrite_storyboards=False,
        burn_subtitles=True,
        include_tts=bool(plan["include_tts"]),
        include_bgm=bool(plan["include_bgm"]),
        include_ai_watermark=bool(plan["include_ai_watermark"]),
        generate_publish_pack=bool(plan["generate_publish_pack"]),
        include_cover_image=bool(plan["include_cover_image"]),
        auto_repair=bool(plan["auto_repair"]),
    )


def _mark_daily_plan_started(plan_id: int, task_id: str, project_id: int | None) -> None:
    now = _utc_now()
    today = _local_now().date().isoformat()
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.execute(
            """
            UPDATE autopilot_plans
               SET last_run_task_id = ?, last_run_at = ?, last_run_date = ?,
                   project_id = COALESCE(?, project_id), updated_at = ?
             WHERE id = ?
            """,
            (int(task_id), now, today, project_id, now, plan_id),
        )


def _advance_daily_plan(req: AutoPilotStartRequest) -> None:
    if not req.daily_plan_id:
        return
    now = _utc_now()
    next_episode = req.end_episode + 1
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.execute(
            """
            UPDATE autopilot_plans
               SET project_id = COALESCE(?, project_id),
                   next_episode = ?,
                   updated_at = ?
             WHERE id = ?
            """,
            (req.project_id, next_episode, now, req.daily_plan_id),
        )


async def _validate_autopilot_requirements(db: AsyncSession, req: AutoPilotStartRequest) -> None:
    await _require_default_config(db, "text", "文本生成")
    if req.include_character_images or req.include_cover_image:
        await _require_default_config(db, "image", "图片生成")
    if req.depth in ("video", "full"):
        await _require_default_config(db, "video", "视频生成")
    if req.depth in ("comic_storyboard", "comic_full"):
        await _require_default_config(db, "image", "图片生成")
    if req.depth in ("comic_full", "full") and not shutil.which("ffmpeg"):
        raise HTTPException(400, "缺少 FFmpeg，无法自动合成 MP4")


async def _ensure_project(db: AsyncSession, req: AutoPilotStartRequest) -> Project:
    if req.project_id:
        project = await db.get(Project, req.project_id)
        if not project:
            raise RuntimeError("项目不存在")
        return project

    idea = _fallback_idea(req.genre, req.audience, req.tone, req.ending_type, req.premise or req.title)
    title = req.title.strip() or idea["title"]
    description = req.premise.strip() or idea["premise"]
    project = Project(
        title=title,
        description=description,
        genre=req.genre,
        audience=req.audience,
        tone=req.tone,
        ending_type=req.ending_type,
        total_episodes=req.total_episodes,
        language="zh-CN",
        status="draft",
    )
    db.add(project)
    await db.flush()
    await db.refresh(project)
    await db.commit()
    return project


async def _get_writer(db: AsyncSession) -> ScriptWriterAgent:
    manager = AIManager(db)
    provider = await manager.get_text_provider()
    return ScriptWriterAgent(provider)


async def _ensure_story_plan(
    db: AsyncSession,
    writer: ScriptWriterAgent,
    project: Project,
    req: AutoPilotStartRequest,
) -> bool:
    if project.story_structure and not req.regenerate_plan:
        return False

    if req.regenerate_plan:
        stmt = select(Episode).where(Episode.project_id == project.id, Episode.script_content.is_not(None))
        result = await db.execute(stmt)
        if result.scalars().first():
            raise RuntimeError("已有剧本的项目不能自动重生成故事骨架，请新建项目或先清空剧本")

    extra = req.premise.strip()
    if extra:
        extra += "\n"
    extra += "请按低成本竖屏短剧设计，场景集中、人物不宜过多、每集都有强钩子，方便后续自动分镜和视频生成。"

    story_plan = await writer.generate_story_plan(
        genre=project.genre or req.genre,
        audience=project.audience or req.audience,
        tone=project.tone or req.tone,
        ending_type=project.ending_type or req.ending_type,
        total_episodes=project.total_episodes or req.total_episodes,
        extra_requirements=extra,
    )
    project.story_structure = story_plan
    project.status = "planning"
    await db.commit()
    return True


async def _ensure_characters(
    db: AsyncSession,
    writer: ScriptWriterAgent,
    project: Project,
    req: AutoPilotStartRequest,
) -> tuple[int, bool]:
    stmt = select(Character).where(Character.project_id == project.id).order_by(Character.sort_order)
    result = await db.execute(stmt)
    existing = result.scalars().all()
    if existing and not req.regenerate_characters:
        return len(existing), False

    if existing and req.regenerate_characters:
        ep_stmt = select(Episode.id).where(Episode.project_id == project.id)
        ep_result = await db.execute(ep_stmt)
        episode_ids = [row for row in ep_result.scalars().all()]
        if episode_ids:
            sb_stmt = select(Storyboard.id).where(Storyboard.episode_id.in_(episode_ids))
            sb_result = await db.execute(sb_stmt)
            if sb_result.scalars().first():
                raise RuntimeError("该项目已有分镜，不能自动重生成角色。请新建项目，或手动清理分镜后再试。")

    # P0-B §4.4: 角色是正典写入口，不得 delete-all。regenerate 时按 name upsert，
    # 逐个 guard_sheet_writable；task payload 携带的 character_targets 固化双 CAS。
    target_map: dict[int, CharacterVersionRef] = {
        t.character_id: t for t in (req.character_targets or [])
    }
    by_name: dict[str, Character] = {}
    for c in existing:
        by_name.setdefault(c.name, c)

    characters_data = await writer.generate_characters(
        story_plan=project.story_structure or {},
        total_episodes=project.total_episodes,
    )
    count = 0
    for index, char_data in enumerate(characters_data.get("characters", []), start=1):
        name = char_data.get("name", f"角色{index}")
        fields = {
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
        cur = by_name.get(name)
        if cur is not None:
            # confirmed 角色不得被覆盖/重命名；有 snapshot 时用其双 CAS。
            await guard.guard_sheet_writable(db, cur.id)
            t = target_map.get(cur.id)
            expected_rv = t.expected_row_version if t else cur.sheet_row_version
            await guard.cas_update_character_sheet(db, cur.id, expected_rv, **fields)
            count += 1
        else:
            char = Character(project_id=project.id, name=name, sort_order=index, **fields)
            db.add(char)
            count += 1
    await db.commit()
    return count, True


async def _characters_payload(db: AsyncSession, project_id: int) -> dict:
    stmt = select(Character).where(Character.project_id == project_id).order_by(Character.sort_order)
    result = await db.execute(stmt)
    characters = result.scalars().all()
    return {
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


async def _previous_episode_summary(db: AsyncSession, project_id: int, episode_number: int) -> str:
    if episode_number <= 1:
        return ""
    stmt = select(Episode).where(
        Episode.project_id == project_id,
        Episode.episode_number == episode_number - 1,
    )
    result = await db.execute(stmt)
    prev = result.scalars().first()
    if not prev:
        return ""
    if summary_matches_script(prev.summary, prev.script_content or ""):
        return prev.summary
    return (prev.script_content or "")[:500]


async def _ensure_episode_script(
    db: AsyncSession,
    writer: ScriptWriterAgent,
    project: Project,
    req: AutoPilotStartRequest,
    episode_number: int,
) -> Episode:
    stmt = select(Episode).where(
        Episode.project_id == project.id,
        Episode.episode_number == episode_number,
    )
    result = await db.execute(stmt)
    episode = result.scalars().first()
    if not episode:
        episode = Episode(project_id=project.id, episode_number=episode_number, status="draft")
        db.add(episode)
        await db.flush()

    if episode.script_content and req.skip_existing:
        return episode

    if episode.script_content and not req.skip_existing:
        old_stmt = select(Storyboard).where(Storyboard.episode_id == episode.id)
        old_result = await db.execute(old_stmt)
        for sb in old_result.scalars().all():
            await db.delete(sb)
        await db.flush()

    characters = await _characters_payload(db, project.id)
    if not episode.outline or not req.skip_existing:
        episode.outline = await writer.generate_episode_outline(
            story_plan=project.story_structure,
            characters=characters,
            episode_number=episode_number,
        )
        episode.status = "outlined"
        await db.commit()

    prev_summary = await _previous_episode_summary(db, project.id, episode_number)
    script = await writer.generate_episode_script(
        story_plan=project.story_structure,
        characters=characters,
        episode_number=episode_number,
        outline=episode.outline or "",
        prev_episode_summary=prev_summary,
    )
    episode.script_content = script
    episode.status = "written"
    project.status = "writing"
    await db.commit()

    try:
        summary = await writer.generate_episode_summary(episode_number, script)
        if "raw_text" not in summary:
            summary = dict(summary)
            summary["script_fingerprint"] = script_fingerprint(script)
            episode.summary = json.dumps(summary, ensure_ascii=False)
            episode.title = summary.get("title") or episode.title
            await db.commit()
    except Exception:
        pass
    return episode


async def _review_and_maybe_polish(
    db: AsyncSession,
    writer: ScriptWriterAgent,
    project: Project,
    episode: Episode,
    req: AutoPilotStartRequest,
) -> object | None:
    """Run the shared editorial gate before any paid episode work."""
    if not episode.script_content:
        return None

    # The shared gate must receive a caller session without pending writes. This
    # orchestration session owns its prior script-generation writes, so commit
    # them normally; read-only autobegin remains a valid gate entry.
    if db.new or db.dirty or db.deleted:
        await db.commit()
    return await run_episode_editorial_gate(
        db,
        writer,
        project,
        episode,
        allow_rewrite=req.auto_polish,
    )


def _eligible_episodes_for_media(
    episodes: list[Episode], blocked_episode_ids: set[int]
) -> list[Episode]:
    """Keep blocked episodes out of every per-episode paid-media loop."""

    return [episode for episode in episodes if episode.id not in blocked_episode_ids]


def _backup_storyboards_for_continuity_repair(episode: Episode, storyboards: list[Storyboard]) -> str:
    """Keep old storyboard/video links before replacing weak continuity work."""
    backup_dir = STORAGE_DIR / "backups" / "continuity"
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    path = backup_dir / f"episode_{episode.id}_{timestamp}.json"
    payload = {
        "episode_id": episode.id,
        "episode_number": episode.episode_number,
        "title": episode.title,
        "reason": "continuity_repair",
        "created_at": _utc_now(),
        "storyboards": [
            {
                "id": sb.id,
                "shot_number": sb.shot_number,
                "title": sb.title,
                "description": sb.description,
                "action": sb.action,
                "dialogue": sb.dialogue,
                "duration": sb.duration,
                "image_prompt": sb.image_prompt,
                "video_prompt": sb.video_prompt,
                "first_frame_image": sb.first_frame_image,
                "last_frame_image": sb.last_frame_image,
                "video_url": sb.video_url,
                "composed_video_url": sb.composed_video_url,
                "status": sb.status,
            }
            for sb in storyboards
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


async def _generate_storyboards_for_episode(
    db: AsyncSession,
    episode: Episode,
    req: AutoPilotStartRequest,
) -> int:
    old_stmt = select(Storyboard).where(Storyboard.episode_id == episode.id).order_by(Storyboard.shot_number)
    old_result = await db.execute(old_stmt)
    existing = old_result.scalars().all()
    if existing and not req.overwrite_storyboards:
        continuity = analyze_episode_continuity(existing)
        if not (req.auto_repair and continuity.get("needs_repair")):
            return len(existing)

    if existing:
        _backup_storyboards_for_continuity_repair(episode, existing)
    for sb in existing:
        await db.delete(sb)
    await db.flush()

    char_stmt = select(Character).where(Character.project_id == episode.project_id).order_by(Character.sort_order)
    char_result = await db.execute(char_stmt)
    characters = char_result.scalars().all()
    characters_text = "\n".join(f"- {c.name}: {c.role_type}, {c.personality}" for c in characters)
    char_prompt_map = {
        c.name: "，".join(filter(None, [c.name, c.age or "", c.appearance or "", c.role_description or ""]))[:300]
        for c in characters
    }
    char_name_map = {c.name: c for c in characters}
    anchor_character = next((c.name for c in characters if c.role_type == "protagonist"), "")
    anchor_character = anchor_character or (characters[0].name if characters else "")

    scene_stmt = select(Scene).where(Scene.project_id == episode.project_id)
    scene_result = await db.execute(scene_stmt)
    scenes = {s.name: s for s in scene_result.scalars().all()}
    scene_descriptions = "\n".join(
        f"- {s.name}: {s.location or ''}, {s.time_of_day or ''}, {s.description or ''}"
        for s in scenes.values()
    )

    provider = await AIManager(db).get_text_provider()
    artist = StoryboardArtistAgent(provider)
    data = await artist.generate_storyboards(
        script_content=episode.script_content or "",
        episode_number=episode.episode_number,
        characters=characters_text,
        scene_descriptions=scene_descriptions,
    )
    storyboards_data = data.get("storyboards", [])
    if not storyboards_data:
        raw = data.get("raw_text", "")[:200]
        raise RuntimeError(f"第 {episode.episode_number} 集分镜生成失败: {raw}")
    storyboards_data = enforce_storyboard_scene_continuity(
        storyboards_data,
        max_scene_transitions=2,
        anchor_character=anchor_character,
    )

    for idx, sb_data in enumerate(storyboards_data):
        sb_char_names = sb_data.get("characters", [])
        if not isinstance(sb_char_names, list):
            sb_char_names = [str(sb_char_names)] if sb_char_names else []
        if anchor_character and anchor_character not in sb_char_names:
            sb_char_names = [anchor_character, *sb_char_names]
            sb_data["characters"] = sb_char_names[:4]

        consistency_parts = [char_prompt_map[name] for name in sb_char_names if name in char_prompt_map]
        consistency_prompt = build_character_consistency_prompt(consistency_parts)

        scene_prompt = ""
        scene_id = None
        sb_scene = sb_data.get("scene", "")
        if sb_scene and sb_scene in scenes:
            scene = scenes[sb_scene]
            scene_id = scene.id
            scene_prompt = build_scene_prompt(scene.location, scene.time_of_day, scene.description, scene.atmosphere)
        elif sb_scene:
            scene_prompt = build_scene_prompt(sb_scene)

        prev_data = storyboards_data[idx - 1] if idx > 0 else None
        image_source = dict(sb_data)
        if sb_data.get("image_prompt"):
            image_source["image_prompt"] = sb_data.get("image_prompt")
        compiled_shot = prompt_compiler.compile_short_drama_shot(
            sb_data,
            image_source=image_source,
            prev_shot=prev_data,
            scene_prompt=scene_prompt,
            character_prompt=consistency_prompt,
        )
        video_prompt = compiled_shot.video_prompt
        image_prompt = compiled_shot.image_prompt

        sb = Storyboard(
            episode_id=episode.id,
            scene_id=scene_id,
            shot_number=sb_data.get("shot_number", 0),
            title=sb_data.get("title", ""),
            shot_type=sb_data.get("shot_type", "中景"),
            angle=sb_data.get("angle", "平视"),
            movement=sb_data.get("movement", "固定"),
            action=sb_data.get("action", ""),
            dialogue=sb_data.get("dialogue", ""),
            description=sb_data.get("description", ""),
            duration=sb_data.get("duration", 3.0),
            image_prompt=image_prompt,
            video_prompt=video_prompt,
            first_frame_image=sb_data.get("first_frame_image") or "",
            status="prepped",
        )
        for name in sb_char_names:
            if name in char_name_map:
                sb.characters.append(char_name_map[name])
        db.add(sb)

    await db.commit()
    return len(storyboards_data)


async def _generate_character_images(db: AsyncSession, project_id: int) -> tuple[int, list[str]]:
    from .characters import _persist_portrait

    stmt = select(Character).where(Character.project_id == project_id).order_by(Character.sort_order)
    result = await db.execute(stmt)
    characters = result.scalars().all()
    if not characters:
        return 0, ["该项目没有角色"]

    provider = await AIManager(db).get_image_provider()
    success = 0
    errors: list[str] = []
    for char in characters:
        if char.image_url:
            success += 1
            continue
        # 覆盖画像前 guard；confirmed 且无显式 unlock 只能 skip，不可覆盖（P0-B §4.4）。
        try:
            await guard.guard_sheet_writable(db, char.id)
        except guard.SheetLocked:
            errors.append(f"{char.name}: 已锁定，跳过画像覆盖")
            continue
        try:
            prompt = _build_image_prompt(char)
            # provider→localize→hash→record_provenance→CAS，全在同一事务。
            await _persist_portrait(db, char, prompt, provider)
            success += 1
            await db.commit()
        except Exception as exc:
            await db.rollback()
            errors.append(f"{char.name}: {str(exc)[:80]}")
    return success, errors


async def _episode_ids(db: AsyncSession, project_id: int, start: int, end: int) -> list[Episode]:
    stmt = select(Episode).where(
        Episode.project_id == project_id,
        Episode.episode_number >= start,
        Episode.episode_number <= end,
    ).order_by(Episode.episode_number)
    result = await db.execute(stmt)
    return result.scalars().all()


async def _episode_missing_video_numbers(episode_id: int) -> list[int]:
    """Read the DB after a child task finishes; task status alone is not enough."""
    factory = get_session_factory()
    async with factory() as db:
        result = await db.execute(
            select(Storyboard.shot_number).where(
                Storyboard.episode_id == episode_id,
                Storyboard.video_url.is_(None) | (Storyboard.video_url == ""),
            ).order_by(Storyboard.shot_number)
        )
        return [int(num) for num in result.scalars().all()]


async def _run_child_video_task(
    task_id: str,
    progress: AutoPilotProgress,
    episode: Episode,
    max_attempts: int = 3,
) -> None:
    last_error = ""
    for attempt in range(1, max_attempts + 1):
        child_id = _init_video_task(
            "autopilot_video",
            total=0,
            label=f"第 {episode.episode_number} 集视频生成",
            project_id=episode.project_id,
            episode_id=episode.id,
        )
        progress.result.setdefault("child_tasks", []).append({
            "type": "video",
            "episode_id": episode.id,
            "episode_number": episode.episode_number,
            "task_id": child_id,
            "attempt": attempt,
        })
        suffix = "" if attempt == 1 else f"（自动补跑第 {attempt} 次）"
        progress.note(f"第 {episode.episode_number} 集视频任务已启动{suffix}")
        await _run_batch_video(child_id, episode.id)
        child = await _load_persisted_task(child_id)
        missing = await _episode_missing_video_numbers(episode.id)
        if child and child.get("status") == "done" and not missing:
            return

        last_error = child.get("error") if child else "视频任务状态丢失"
        if missing:
            last_error = f"以下镜头还没有视频: {', '.join(map(str, missing))}"
        if attempt < max_attempts:
            progress.note(
                f"第 {episode.episode_number} 集视频未完整：{last_error[:80]}，正在自动补跑",
                project_id=episode.project_id,
            )

    raise RuntimeError(last_error or "视频任务失败")


async def _run_child_compose_task(task_id: str, progress: AutoPilotProgress, episode: Episode,
                                  req: AutoPilotStartRequest) -> dict:
    missing = await _episode_missing_video_numbers(episode.id)
    if missing and req.auto_repair:
        progress.note(
            f"合成前发现第 {episode.episode_number} 集缺少 {len(missing)} 个视频，先自动补齐",
            project_id=episode.project_id,
        )
        await _run_child_video_task(task_id, progress, episode)
        missing = await _episode_missing_video_numbers(episode.id)
    if missing:
        raise RuntimeError(f"以下镜头还没有视频: {', '.join(map(str, missing))}")

    child_id = _init_video_task(
        "autopilot_compose",
        total=0,
        label=f"第 {episode.episode_number} 集成片合成",
        project_id=episode.project_id,
        episode_id=episode.id,
    )
    progress.result.setdefault("child_tasks", []).append({
        "type": "compose",
        "episode_id": episode.id,
        "episode_number": episode.episode_number,
        "task_id": child_id,
    })
    progress.note(f"第 {episode.episode_number} 集合成任务已启动")
    await _run_compose_episode(
        child_id,
        episode.id,
        req.burn_subtitles,
        req.include_tts,
        req.include_bgm,
        req.include_ai_watermark,
    )
    child = await _load_persisted_task(child_id)
    if not child or child.get("status") != "done":
        raise RuntimeError(child.get("error") if child else "合成任务状态丢失")
    return child.get("result") or {}


async def _run_export_task(project_id: int, progress: AutoPilotProgress, req: AutoPilotStartRequest) -> dict:
    child_id = _init_video_task(
        "autopilot_export",
        total=0,
        label="自动制片全集导出",
        project_id=project_id,
    )
    progress.result.setdefault("child_tasks", []).append({
        "type": "export",
        "project_id": project_id,
        "task_id": child_id,
    })
    progress.note("全集导出任务已启动")
    await _run_export_project(child_id, project_id, req.start_episode, req.end_episode)
    child = await _load_persisted_task(child_id)
    if not child or child.get("status") != "done":
        raise RuntimeError(child.get("error") if child else "导出任务状态丢失")
    return child.get("result") or {}


def _quality_average(score: dict | None) -> float | None:
    if not score:
        return None
    if isinstance(score.get("total_score"), (int, float)):
        value = float(score["total_score"])
        return round(value if value <= 10 else value / 10, 1)
    values = []
    for item in (score.get("scores") or {}).values():
        if isinstance(item, dict) and isinstance(item.get("score"), (int, float)):
            values.append(float(item["score"]))
    if not values:
        return None
    return round(sum(values) / len(values), 1)


def _score_grade(score: int) -> str:
    if score >= 90:
        return "S"
    if score >= 80:
        return "A"
    if score >= 70:
        return "B"
    if score >= 60:
        return "C"
    return "D"


async def _score_episode_delivery(
    db: AsyncSession,
    episode: Episode,
    release_check: dict,
    req: AutoPilotStartRequest,
) -> dict:
    stmt = select(Storyboard).where(Storyboard.episode_id == episode.id).order_by(Storyboard.shot_number)
    result = await db.execute(stmt)
    storyboards = result.scalars().all()
    missing_videos = [sb.shot_number for sb in storyboards if not sb.video_url]
    composed_ready = any(sb.composed_video_url for sb in storyboards)
    quality_avg = _quality_average(episode.quality_score)
    continuity = release_check.get("continuity") or analyze_episode_continuity(storyboards)
    continuity_score = int(continuity.get("score") or 0)

    score = 100
    deductions: list[str] = []
    if not episode.script_content:
        score -= 30
        deductions.append("缺剧本")
    if not storyboards:
        score -= 24
        deductions.append("缺分镜")
    if req.depth in ("video", "full") and missing_videos:
        score -= min(25, 6 + len(missing_videos) * 3)
        deductions.append("分镜视频未齐")
    if req.depth == "full" and not composed_ready:
        score -= 22
        deductions.append("缺单集 MP4")
    if quality_avg is None:
        score -= 8
        deductions.append("缺质量自检")
    elif quality_avg < 7:
        score -= round((7 - quality_avg) * 5)
        deductions.append(f"剧本质量 {quality_avg}/10")
    if storyboards and continuity_score < 85:
        score -= min(24, 8 + round((85 - continuity_score) * 0.3))
        deductions.append(f"镜头连续性 {continuity_score}/100")

    score -= min(18, len(release_check.get("issues") or []) * 6)
    score -= min(9, len(release_check.get("warnings") or []) * 3)
    score = max(0, min(100, int(round(score))))
    return {
        "episode_id": episode.id,
        "episode_number": episode.episode_number,
        "title": episode.title,
        "score": score,
        "grade": _score_grade(score),
        "ready": release_check.get("ready", False),
        "script_quality": quality_avg,
        "continuity_score": continuity_score,
        "continuity_grade": continuity.get("grade"),
        "continuity_needs_repair": continuity.get("needs_repair", False),
        "continuity_issues": (continuity.get("issues") or []) + (continuity.get("warnings") or []),
        "storyboard_count": len(storyboards),
        "missing_video_count": len(missing_videos),
        "has_mp4": composed_ready,
        "deductions": deductions,
    }


async def _build_release_report(db: AsyncSession, project: Project, req: AutoPilotStartRequest) -> dict:
    episodes = await _episode_ids(db, project.id, req.start_episode, req.end_episode)
    checks = []
    scores = []
    for episode in episodes:
        check = await _check_episode(episode, db)
        checks.append(check)
        scores.append(await _score_episode_delivery(db, episode, check, req))

    ready_count = sum(1 for item in checks if item.get("ready"))
    average_score = round(sum(item["score"] for item in scores) / len(scores), 1) if scores else 0
    continuity_scores = [item.get("continuity_score") for item in scores if isinstance(item.get("continuity_score"), int)]
    continuity_average = round(sum(continuity_scores) / len(continuity_scores), 1) if continuity_scores else 0
    continuity_needs_repair = [
        {
            "episode_id": item["episode_id"],
            "episode_number": item["episode_number"],
            "title": item.get("title"),
            "score": item.get("continuity_score", 0),
            "issues": item.get("continuity_issues", [])[:5],
        }
        for item in scores
        if item.get("continuity_needs_repair")
    ]
    return {
        "project_id": project.id,
        "project_title": project.title,
        "depth": req.depth,
        "ready": bool(checks) and ready_count == len(checks),
        "ready_count": ready_count,
        "total_count": len(checks),
        "average_score": average_score,
        "grade": _score_grade(int(round(average_score))) if scores else "D",
        "continuity_average": continuity_average,
        "continuity_grade": _score_grade(int(round(continuity_average))) if scores else "D",
        "continuity_needs_repair": continuity_needs_repair,
        "episodes": checks,
        "scores": scores,
    }


def _fallback_publish_pack(project: Project, episodes: list[Episode]) -> dict:
    base_title = project.title or "今日短剧"
    hook = (project.description or "").strip()[:70] or "开局受辱，下一秒反转打脸"
    titles = [
        base_title,
        f"{base_title}：第1集就反转",
        f"所有人都看低我，真相曝光后全场沉默",
        f"她不装了，今晚开始反击",
    ]
    episode_title = episodes[0].title if episodes and episodes[0].title else "第一集"
    return {
        "recommended_title": titles[1],
        "titles": titles,
        "short_description": hook,
        "description": f"{hook}。{episode_title}直接进入冲突，适合竖屏短剧日更发布。",
        "cover_copy": "真相曝光，全场反转",
        "cover_prompt": (
            f"竖屏短剧海报，现代中国都市氛围，主角站在强冲突场景中央，"
            f"表情坚定，戏剧化光影，商业短剧封面质感，不要文字，不要真实品牌。题材：{project.genre or '都市情感'}。"
        ),
        "hashtags": ["短剧", project.genre or "都市情感", project.audience or "女频", "反转"],
        "selling_points": ["开场强冲突", "身份反差", "连续反转", "低成本竖屏可拍"],
        "source": "local",
    }


def _normalize_publish_pack(data: dict, fallback: dict) -> dict:
    titles = data.get("titles")
    if isinstance(titles, str):
        titles = [item.strip(" -，。") for item in titles.replace("；", "\n").split("\n") if item.strip()]
    if not isinstance(titles, list):
        titles = []
    clean_titles = [_clean_short_text(item, 36) for item in titles if _clean_short_text(item, 36)]
    hashtags = data.get("hashtags") if isinstance(data.get("hashtags"), list) else []
    selling_points = data.get("selling_points") if isinstance(data.get("selling_points"), list) else []
    return {
        "recommended_title": _clean_short_text(data.get("recommended_title"), 36)
        or (clean_titles[0] if clean_titles else fallback["recommended_title"]),
        "titles": (clean_titles or fallback["titles"])[:6],
        "short_description": _clean_short_text(data.get("short_description"), 90) or fallback["short_description"],
        "description": _clean_short_text(data.get("description"), 360) or fallback["description"],
        "cover_copy": _clean_short_text(data.get("cover_copy"), 22) or fallback["cover_copy"],
        "cover_prompt": _clean_short_text(data.get("cover_prompt"), 500) or fallback["cover_prompt"],
        "hashtags": [_clean_short_text(item, 16) for item in hashtags if _clean_short_text(item, 16)][:8]
        or fallback["hashtags"],
        "selling_points": [_clean_short_text(item, 60) for item in selling_points if _clean_short_text(item, 60)][:6]
        or fallback["selling_points"],
        "source": "ai",
    }


async def _generate_publish_pack(
    db: AsyncSession,
    project: Project,
    episodes: list[Episode],
    req: AutoPilotStartRequest,
) -> dict:
    fallback = _fallback_publish_pack(project, episodes)
    if not req.generate_publish_pack:
        fallback["source"] = "skipped"
        return fallback

    episode_brief = "\n".join(
        f"EP{ep.episode_number} {ep.title or ''}: {(ep.summary or ep.outline or ep.script_content or '')[:420]}"
        for ep in episodes
    )[:2600]
    system_prompt = "你是短剧发行运营，擅长生成合规、抓人的中文短剧发布标题、简介和封面方案。只返回 JSON。"
    user_prompt = f"""
请为这部竖屏短剧生成发布包。

剧名：{project.title}
题材：{project.genre}
受众：{project.audience}
基调：{project.tone}
一句创意：{project.description or ""}
分集摘要：
{episode_brief or "暂无"}

要求：
1. 标题要有短剧平台点击感，但不要低俗、涉政、真实品牌、真实公众人物或侵权 IP。
2. 简介要适合发布页，清楚主角、冲突、反转。
3. 封面提示词用于图片模型，必须是画面描述，不要要求生成可读中文大字。

返回 JSON：
{{
  "recommended_title": "最推荐标题",
  "titles": ["备选标题1", "备选标题2", "备选标题3"],
  "short_description": "80字内简介",
  "description": "发布页简介",
  "cover_copy": "封面短文案",
  "cover_prompt": "竖屏封面图片提示词",
  "hashtags": ["标签1", "标签2"],
  "selling_points": ["卖点1", "卖点2"]
}}
"""
    try:
        provider = await AIManager(db).get_text_provider()
        raw = await provider.generate_text(system_prompt, user_prompt, temperature=0.75, max_tokens=1400)
        data = extract_json(clean_think_tags(raw))
        if "raw_text" in data:
            fallback["warning"] = "AI 发布包格式不稳定，已使用本地兜底"
            return fallback
        return _normalize_publish_pack(data, fallback)
    except Exception as exc:
        fallback["warning"] = f"AI 发布包生成失败，已使用本地兜底：{str(exc)[:80]}"
        return fallback


async def _maybe_generate_cover_image(db: AsyncSession, publish_pack: dict, req: AutoPilotStartRequest) -> dict:
    if not req.include_cover_image:
        return publish_pack
    try:
        provider = await AIManager(db).get_image_provider()
        urls = await provider.generate_image(
            prompt=publish_pack.get("cover_prompt") or "竖屏短剧海报，现代都市氛围，主角坚定面对冲突，商业短剧封面质感，不要文字。",
            size="768x1344",
            n=1,
        )
        if urls:
            publish_pack["cover_image_url"] = urls[0]
    except Exception as exc:
        publish_pack["cover_warning"] = f"封面图生成失败：{str(exc)[:100]}"
    return publish_pack


async def _auto_repair_delivery_gaps(
    db: AsyncSession,
    progress: AutoPilotProgress,
    writer: ScriptWriterAgent,
    project: Project,
    req: AutoPilotStartRequest,
    blocked_episode_ids: set[int] | None = None,
) -> dict:
    report = {"attempted": False, "fixed": [], "failed": [], "skipped": []}
    blocked_episode_ids = blocked_episode_ids or set()
    if not req.auto_repair:
        report["skipped"].append("未开启失败自修复")
        return report

    episodes = await _episode_ids(db, project.id, req.start_episode, req.end_episode)
    if not episodes:
        report["skipped"].append("没有可修复的分集")
        return report

    for episode in episodes:
        if episode.id in blocked_episode_ids:
            report["skipped"].append(
                f"第 {episode.episode_number} 集正式编辑质检未通过，跳过自动修复"
            )
            continue
        try:
            if not episode.script_content:
                report["attempted"] = True
                progress.note(f"自修复：补写第 {episode.episode_number} 集剧本", project_id=project.id)
                await _ensure_episode_script(db, writer, project, req, episode.episode_number)
                report["fixed"].append(f"第 {episode.episode_number} 集剧本")

            sb_stmt = select(Storyboard).where(Storyboard.episode_id == episode.id).order_by(Storyboard.shot_number)
            sb_result = await db.execute(sb_stmt)
            storyboards = sb_result.scalars().all()
            if req.depth in ("storyboard", "video", "full") and not storyboards:
                report["attempted"] = True
                progress.note(f"自修复：补生成第 {episode.episode_number} 集分镜", project_id=project.id)
                count = await _generate_storyboards_for_episode(db, episode, req)
                report["fixed"].append(f"第 {episode.episode_number} 集分镜 {count} 个")
                sb_result = await db.execute(sb_stmt)
                storyboards = sb_result.scalars().all()

            continuity = analyze_episode_continuity(storyboards)
            if req.depth in ("storyboard", "video", "full") and storyboards and continuity.get("needs_repair"):
                report["attempted"] = True
                progress.note(
                    f"自修复：第 {episode.episode_number} 集连续性 {continuity.get('score', 0)}/100，重制分镜",
                    project_id=project.id,
                )
                repair_req = req.model_copy(update={"overwrite_storyboards": True})
                count = await _generate_storyboards_for_episode(db, episode, repair_req)
                report["fixed"].append(f"第 {episode.episode_number} 集连续性分镜 {count} 个")
                sb_result = await db.execute(sb_stmt)
                storyboards = sb_result.scalars().all()

            missing_videos = [sb for sb in storyboards if not sb.video_url]
            if req.depth in ("video", "full") and missing_videos:
                report["attempted"] = True
                progress.note(f"自修复：重试第 {episode.episode_number} 集视频生成", project_id=project.id)
                await _run_child_video_task(progress.task_id, progress, episode)
                report["fixed"].append(f"第 {episode.episode_number} 集视频")

            sb_result = await db.execute(sb_stmt)
            storyboards = sb_result.scalars().all()
            composed_ready = any(sb.composed_video_url for sb in storyboards)
            all_videos_ready = bool(storyboards) and all(sb.video_url for sb in storyboards)
            if req.depth == "full" and all_videos_ready and not composed_ready:
                report["attempted"] = True
                progress.note(f"自修复：重试第 {episode.episode_number} 集成片合成", project_id=project.id)
                await _run_child_compose_task(progress.task_id, progress, episode, req)
                report["fixed"].append(f"第 {episode.episode_number} 集 MP4")
        except Exception as exc:
            report["failed"].append(f"第 {episode.episode_number} 集：{str(exc)[:120]}")

    if not report["attempted"]:
        report["skipped"].append("未发现需要自动修复的缺口")
    return report


def _failure_repair_plan(error: str, req: AutoPilotStartRequest) -> dict:
    actions = ["在最近自动制片中点击“续跑”，系统会跳过已有内容从断点继续"]
    if "视频" in error or "video" in error.lower():
        actions.append("先把生产深度改为“分镜”，确认镜头后再单独跑视频")
    if "FFmpeg" in error or "ffmpeg" in error.lower():
        actions.append("安装或修复 FFmpeg 后再续跑成片合成")
    if "未配置" in error or "缺少" in error:
        actions.append("到 AI 配置补齐默认文本/图片/视频服务后再续跑")
    if req.depth == "full":
        actions.append("若视频排队失败，可先跑“视频”深度，再回到“成片”深度合成")
    return {
        "status": "failed",
        "error": error[:300],
        "resume_available": bool(req.project_id),
        "next_actions": actions,
    }


def _build_daily_report(
    project: Project,
    req: AutoPilotStartRequest,
    release_report: dict,
    publish_pack: dict,
    repair_report: dict,
) -> dict:
    ready = release_report.get("ready_count", 0)
    total = release_report.get("total_count", 0)
    next_episode = req.end_episode + 1
    return {
        "date": _local_now().date().isoformat(),
        "project_id": project.id,
        "project_title": project.title,
        "episodes": f"EP{req.start_episode}-EP{req.end_episode}",
        "summary": (
            f"今日完成 {total} 集自动生产检查，{ready}/{total} 集达到发布条件，"
            f"平均成片分 {release_report.get('average_score', 0)}，"
            f"连续性分 {release_report.get('continuity_average', 0)}。"
        ),
        "recommended_title": publish_pack.get("recommended_title"),
        "release_ready": release_report.get("ready", False),
        "average_score": release_report.get("average_score", 0),
        "continuity_average": release_report.get("continuity_average", 0),
        "grade": release_report.get("grade", "D"),
        "repair_fixed": repair_report.get("fixed", []),
        "repair_failed": repair_report.get("failed", []),
        "next_step": "可以发布" if release_report.get("ready") else "先处理发布检查里的缺口，再发布",
        "next_episode": next_episode if next_episode <= req.total_episodes else None,
    }


async def _run_autopilot(task_id: str, req: AutoPilotStartRequest) -> None:
    progress = AutoPilotProgress(task_id, _estimate_steps(req))
    factory = get_session_factory()

    try:
        async with factory() as db:
            progress.note("正在准备自动制片任务...")
            project = await _ensure_project(db, req)
            req.project_id = project.id
            progress.result["project_id"] = project.id
            progress.result["project_title"] = project.title
            progress.result["project_url"] = f"/project/{project.id}"
            progress.result.setdefault("request", req.model_dump())["project_id"] = project.id
            progress.step(f"项目已准备：{project.title}", project_id=project.id)

            writer = await _get_writer(db)
            quality_blocked_episode_ids: set[int] = set()

            created_plan = await _ensure_story_plan(db, writer, project, req)
            progress.step("故事骨架已生成" if created_plan else "沿用已有故事骨架", project_id=project.id)

            character_count, created_chars = await _ensure_characters(db, writer, project, req)
            progress.step(
                f"角色体系已生成：{character_count} 个角色" if created_chars else f"沿用已有角色：{character_count} 个",
                project_id=project.id,
            )

            for ep_num in range(req.start_episode, req.end_episode + 1):
                progress.note(f"正在生成第 {ep_num} 集剧本...", project_id=project.id)
                episode = await _ensure_episode_script(db, writer, project, req, ep_num)
                item = {
                    "episode_number": episode.episode_number,
                    "episode_id": episode.id,
                    "title": episode.title,
                    "script_ready": bool(episode.script_content),
                }
                progress.result.setdefault("episodes", []).append(item)
                progress.step(f"第 {ep_num} 集剧本已就绪", project_id=project.id)

                if req.auto_review:
                    progress.note(f"正在质检第 {ep_num} 集...", project_id=project.id)
                    gate = await _review_and_maybe_polish(
                        db, writer, project, episode, req
                    )
                    if gate is None:
                        quality_blocked_episode_ids.add(episode.id)
                        item["editorial_quality"] = {"status": "unavailable"}
                        item["quality_blocked"] = True
                        item["next_action"] = "补齐剧本后重新质检"
                        progress.result.setdefault("warnings", []).append(
                            f"第 {ep_num} 集无剧本，已阻断后续媒体生产"
                        )
                    else:
                        item["editorial_quality"] = gate.report
                        item["quality_blocked"] = not gate.passed
                        item["next_action"] = (
                            "按 repair_targets 修改并重新质检"
                            if not gate.passed
                            else "可进入分镜"
                        )
                        if not gate.passed:
                            quality_blocked_episode_ids.add(episode.id)
                            progress.result.setdefault("warnings", []).append(
                                f"第 {ep_num} 集正式编辑质检未通过，已跳过后续媒体生产"
                            )
                    progress.step(f"第 {ep_num} 集质量处理完成", project_id=project.id)
                else:
                    item["editorial_quality"] = {"status": "bypassed"}
                    item["quality_blocked"] = False
                    item["next_action"] = "编辑质检已跳过，沿用既有生产流程"
                    progress.result.setdefault("warnings", []).append(
                        f"第 {ep_num} 集 editorial_quality_bypassed：auto_review=False，沿用既有生产流程"
                    )

            if req.include_character_images:
                has_eligible_episode = bool(
                    _eligible_episodes_for_media(
                        await _episode_ids(
                            db, project.id, req.start_episode, req.end_episode
                        ),
                        quality_blocked_episode_ids,
                    )
                )
                if not req.auto_review or has_eligible_episode:
                    success, errors = await _generate_character_images(db, project.id)
                    if errors:
                        progress.result.setdefault("warnings", []).extend(errors)
                    progress.step(
                        f"角色画像处理完成：{success}/{max(character_count, 1)}",
                        project_id=project.id,
                    )
                else:
                    progress.result.setdefault("warnings", []).append(
                        "所有请求分集均未通过正式编辑质检，跳过角色画像生成"
                    )

            if req.depth in ("comic_storyboard", "comic_full"):
                from ..services.bible.series import merge_bible_from_characters, save_series_bible
                from ..services.comic.pipeline import run_comic_episode_pipeline

                project.production_mode = "comic"
                char_stmt = select(Character).where(Character.project_id == project.id).order_by(Character.sort_order)
                chars = list((await db.execute(char_stmt)).scalars().all())
                if chars:
                    bible = merge_bible_from_characters(project, chars, preserve_manual=True)
                    await save_series_bible(db, project, bible)
                await db.commit()

                pipe_depth = "prep" if req.depth == "comic_storyboard" else "full"
                opts = _comic_pipeline_options_for_autopilot(project, req)
                episodes = _eligible_episodes_for_media(
                    await _episode_ids(db, project.id, req.start_episode, req.end_episode),
                    quality_blocked_episode_ids,
                )
                for episode in episodes:
                    if not (episode.script_content or "").strip():
                        progress.result.setdefault("warnings", []).append(
                            f"第 {episode.episode_number} 集无剧本，跳过漫剧流水线"
                        )
                        continue
                    progress.note(
                        f"正在处理第 {episode.episode_number} 集漫剧（{pipe_depth}）...",
                        project_id=project.id,
                    )
                    pipe = await run_comic_episode_pipeline(db, episode.id, pipe_depth, opts)
                    for item in progress.result.setdefault("episodes", []):
                        if item.get("episode_id") == episode.id:
                            if pipe.prep:
                                item["storyboard_count"] = pipe.prep.get("shots")
                            if pipe.compose:
                                item["composed_video_url"] = pipe.compose.get("video_url")
                                item["srt_url"] = pipe.compose.get("subtitle_url")
                    progress.step(
                        f"第 {episode.episode_number} 集漫剧完成：{','.join(pipe.steps)}",
                        project_id=project.id,
                    )
                    progress.result.setdefault("warnings", []).extend(pipe.warnings)

            if req.depth in ("storyboard", "video", "full"):
                episodes = _eligible_episodes_for_media(
                    await _episode_ids(db, project.id, req.start_episode, req.end_episode),
                    quality_blocked_episode_ids,
                )
                for episode in episodes:
                    progress.note(f"正在生成第 {episode.episode_number} 集分镜...", project_id=project.id)
                    count = await _generate_storyboards_for_episode(db, episode, req)
                    for item in progress.result.setdefault("episodes", []):
                        if item["episode_id"] == episode.id:
                            item["storyboard_count"] = count
                    progress.step(f"第 {episode.episode_number} 集分镜已就绪：{count} 个镜头", project_id=project.id)

            if req.depth in ("video", "full"):
                episodes = _eligible_episodes_for_media(
                    await _episode_ids(db, project.id, req.start_episode, req.end_episode),
                    quality_blocked_episode_ids,
                )
                for episode in episodes:
                    await _run_child_video_task(task_id, progress, episode)
                    progress.step(f"第 {episode.episode_number} 集视频已生成", project_id=project.id)

            if req.depth == "full":
                episodes = _eligible_episodes_for_media(
                    await _episode_ids(db, project.id, req.start_episode, req.end_episode),
                    quality_blocked_episode_ids,
                )
                for episode in episodes:
                    compose_result = await _run_child_compose_task(task_id, progress, episode, req)
                    for item in progress.result.setdefault("episodes", []):
                        if item["episode_id"] == episode.id:
                            item["composed_video_url"] = compose_result.get("video_url")
                            item["srt_url"] = compose_result.get("srt_url")
                    progress.step(f"第 {episode.episode_number} 集成片已合成", project_id=project.id)

                if quality_blocked_episode_ids:
                    export_result = {
                        "status": "skipped",
                        "reason": "editorial_quality_blocked",
                        "blocked_episode_ids": sorted(quality_blocked_episode_ids),
                    }
                    progress.result.setdefault("warnings", []).append(
                        "请求范围含未通过正式编辑质检的分集，未生成全集导出包"
                    )
                else:
                    export_result = await _run_export_task(project.id, progress, req)
                progress.result["export"] = export_result
                progress.step(
                    "全集导出包已生成" if not quality_blocked_episode_ids else "全集导出包已跳过",
                    project_id=project.id,
                )

            repair_report = await _auto_repair_delivery_gaps(
                db,
                progress,
                writer,
                project,
                req,
                quality_blocked_episode_ids,
            )
            progress.result["auto_repair"] = repair_report
            progress.step("自动修复检查完成", project_id=project.id)

            episodes_for_report = await _episode_ids(db, project.id, req.start_episode, req.end_episode)
            release_report = await _build_release_report(db, project, req)
            progress.result["release_report"] = release_report
            progress.result["quality_report"] = {
                "average_score": release_report.get("average_score", 0),
                "grade": release_report.get("grade", "D"),
                "episodes": release_report.get("scores", []),
            }

            if quality_blocked_episode_ids:
                publish_pack = {
                    "status": "skipped",
                    "source": "skipped",
                    "reason": "editorial_quality_blocked",
                    "blocked_episode_ids": sorted(quality_blocked_episode_ids),
                }
                progress.result.setdefault("warnings", []).append(
                    "请求范围含未通过正式编辑质检的分集，未生成发布包"
                )
            else:
                publish_pack = await _generate_publish_pack(db, project, episodes_for_report, req)
                publish_pack = await _maybe_generate_cover_image(db, publish_pack, req)
            progress.result["publish_pack"] = publish_pack
            if quality_blocked_episode_ids:
                progress.step("爆款发布包已跳过", project_id=project.id)
            elif req.include_cover_image:
                progress.step("爆款发布包和封面已生成", project_id=project.id)
            else:
                progress.step("爆款发布包已生成", project_id=project.id)

            progress.result["daily_report"] = _build_daily_report(
                project,
                req,
                release_report,
                publish_pack,
                repair_report,
            )

            project.status = "done" if req.depth == "full" else "writing"
            await db.commit()
            _advance_daily_plan(req)
            progress.finish("自动制片完成")
    except Exception as exc:
        message = str(exc)[:1200]
        progress.result["auto_repair"] = _failure_repair_plan(message, req)
        progress.fail(message)


async def _prepare_daily_plan_run(plan_id: int, db: AsyncSession) -> tuple[AutoPilotStartRequest, dict]:
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        plan = conn.execute("SELECT * FROM autopilot_plans WHERE id = ?", (plan_id,)).fetchone()
    if not plan:
        raise HTTPException(404, "日更计划不存在")

    req = await _daily_plan_to_request(plan, db)
    await _validate_autopilot_requirements(db, req)
    return req, _daily_plan_payload(plan)


async def _start_daily_plan_run(plan_id: int, db: AsyncSession, background_tasks: BackgroundTasks | None = None) -> str:
    req, _ = await _prepare_daily_plan_run(plan_id, db)
    task_id = _init_autopilot_task(req)
    _mark_daily_plan_started(plan_id, task_id, req.project_id)
    if background_tasks is not None:
        background_tasks.add_task(_run_autopilot, task_id, req)
    else:
        asyncio.create_task(_run_autopilot(task_id, req))
    return task_id


async def _run_due_daily_plans() -> None:
    now = _local_now()
    today = now.date().isoformat()
    current_time = now.strftime("%H:%M")
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        plans = conn.execute(
            """
            SELECT * FROM autopilot_plans
             WHERE enabled = 1
               AND run_time <= ?
               AND (last_run_date IS NULL OR last_run_date != ?)
            """,
            (current_time, today),
        ).fetchall()

    if not plans:
        return

    factory = get_session_factory()
    for plan in plans:
        async with factory() as db:
            try:
                await _start_daily_plan_run(plan["id"], db)
            except Exception:
                continue


_daily_scheduler_task: asyncio.Task | None = None
_daily_scheduler_stop = False


async def _daily_scheduler_loop() -> None:
    global _daily_scheduler_stop
    while not _daily_scheduler_stop:
        try:
            await _run_due_daily_plans()
        except Exception:
            pass
        await asyncio.sleep(60)


def start_daily_scheduler() -> None:
    global _daily_scheduler_task, _daily_scheduler_stop
    if _daily_scheduler_task and not _daily_scheduler_task.done():
        return
    _daily_scheduler_stop = False
    _daily_scheduler_task = asyncio.create_task(_daily_scheduler_loop())


async def stop_daily_scheduler() -> None:
    global _daily_scheduler_stop
    _daily_scheduler_stop = True
    if _daily_scheduler_task and not _daily_scheduler_task.done():
        _daily_scheduler_task.cancel()
        try:
            await _daily_scheduler_task
        except asyncio.CancelledError:
            pass


@router.get("/daily-readiness")
async def get_daily_readiness(db: AsyncSession = Depends(get_db)):
    """日更守护体检：确认定时计划、AI 配置和本机守护状态。"""
    plan = _ensure_default_daily_plan()
    payload = _daily_plan_payload(plan)
    services = await _default_service_map(db)

    req = AutoPilotStartRequest(
        project_id=payload["project_id"],
        title=payload["title_seed"],
        premise=payload["premise_seed"],
        genre=payload["genre"],
        audience=payload["audience"],
        tone=payload["tone"],
        ending_type=payload["ending_type"],
        total_episodes=payload["total_episodes"],
        start_episode=payload["next_episode"],
        end_episode=min(
            payload["total_episodes"],
            payload["next_episode"] + payload["episodes_per_run"] - 1,
        ),
        depth=payload["depth"],
        auto_review=payload["auto_review"],
        auto_polish=payload["auto_polish"],
        include_character_images=payload["include_character_images"],
        include_tts=payload["include_tts"],
        include_bgm=payload["include_bgm"],
        include_ai_watermark=payload["include_ai_watermark"],
        generate_publish_pack=payload["generate_publish_pack"],
        include_cover_image=payload["include_cover_image"],
        auto_repair=payload["auto_repair"],
    )

    blocking: list[str] = []
    warnings: list[str] = []
    tips: list[str] = []
    if not payload["enabled"]:
        warnings.append("日更计划未启用")
    if payload["next_episode"] > payload["total_episodes"]:
        blocking.append("下次集数已超过全剧集数")
    for service_type, label in _autopilot_requirements(req):
        if service_type not in services:
            blocking.append(f"缺少默认{label}服务")
    if req.depth == "full" and not shutil.which("ffmpeg"):
        blocking.append("缺少 FFmpeg，无法自动合成 MP4")
    if req.depth == "full" and req.include_tts and "tts" not in services:
        warnings.append("未配置默认语音合成服务，将使用 macOS say 或静音兜底")

    scheduler_running = bool(_daily_scheduler_task and not _daily_scheduler_task.done() and not _daily_scheduler_stop)
    if not scheduler_running:
        blocking.append("后端日更调度器未运行")

    if not blocking:
        tips.append("后台服务运行时会每分钟检查一次日更计划")

    return {
        "ready": len(blocking) == 0,
        "blocking": blocking,
        "warnings": warnings,
        "tips": tips,
        "now": _local_now().isoformat(timespec="seconds"),
        "plan": payload,
        "services": services,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "scheduler": {
            "running": scheduler_running,
            "check_interval_seconds": 60,
        },
    }


@router.post("/idea")
async def generate_autopilot_idea(req: IdeaGenerateRequest, db: AsyncSession = Depends(get_db)):
    """生成今日短剧创意；AI 不可用时返回本地兜底创意。"""
    try:
        idea = await _generate_ai_idea(req, db)
    except Exception as exc:
        idea = _fallback_idea(req.genre, req.audience, req.tone, req.ending_type, req.seed_keyword)
        idea["warning"] = f"AI 选题不可用，已使用本地兜底：{str(exc)[:80]}"
    return {"idea": idea}


@router.get("/daily-plan")
async def get_daily_plan(db: AsyncSession = Depends(get_db)):
    plan = _ensure_default_daily_plan()
    payload = _daily_plan_payload(plan)
    if payload["project_id"]:
        payload["project"] = await _project_autopilot_snapshot(db, payload["project_id"])
    else:
        payload["project"] = None
    return {"plan": payload}


@router.put("/daily-plan")
async def save_daily_plan(req: DailyPlanRequest, db: AsyncSession = Depends(get_db)):
    plan = _ensure_default_daily_plan()
    if req.project_id:
        project = await db.get(Project, req.project_id)
        if not project:
            raise HTTPException(400, "项目不存在")
        req.total_episodes = project.total_episodes
        req.next_episode = min(req.next_episode, req.total_episodes)
    updated = _update_daily_plan_from_request(plan["id"], req)
    payload = _daily_plan_payload(updated)
    payload["project"] = await _project_autopilot_snapshot(db, payload["project_id"]) if payload["project_id"] else None
    return {"plan": payload}


@router.post("/daily-plan/run", response_model=AutoPilotTaskResponse)
async def run_daily_plan(background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    plan = _ensure_default_daily_plan()
    task_id = await _start_daily_plan_run(plan["id"], db, background_tasks)
    return {"task_id": task_id}


@router.get("/presets")
async def list_autopilot_presets():
    """返回适合日更生产的自动制片预设。"""
    return {"presets": DAILY_PRESETS}


@router.post("/preflight")
async def autopilot_preflight(req: AutoPilotStartRequest, db: AsyncSession = Depends(get_db)):
    """开跑前体检：检查配置、依赖、范围和预计工作量。"""
    services = await _default_service_map(db)
    blocking: list[str] = []
    warnings: list[str] = []
    tips: list[str] = []

    for service_type, label in _autopilot_requirements(req):
        if service_type not in services:
            blocking.append(f"缺少默认{label}服务")

    if req.depth == "full" and not shutil.which("ffmpeg"):
        blocking.append("缺少 FFmpeg，无法自动合成 MP4")

    if req.depth == "full" and req.include_tts and "tts" not in services:
        warnings.append("未配置默认语音合成服务，将使用 macOS say 或静音兜底")

    if req.depth in ("video", "full") and not req.include_character_images:
        warnings.append("未开启角色画像，视频会只依赖文字外貌描述，角色一致性会弱一些")

    if req.depth in ("video", "full"):
        tips.append("视频生成通常最慢，建议先用“分镜”模式确认故事和镜头，再跑成片")

    if req.auto_polish and req.depth in ("video", "full"):
        tips.append("爆款润色会让剧本更强，但润色后建议覆盖旧分镜")

    episode_count = req.end_episode - req.start_episode + 1
    if episode_count > 5 and req.depth in ("video", "full"):
        warnings.append("一次生成多集视频耗时很长，日更建议先跑 1 集成片")

    if not req.project_id and not (req.title.strip() or req.premise.strip()):
        tips.append("没有填写剧名或创意时，系统会自动生成一个本地兜底选题")

    project_snapshot = None
    if req.project_id:
        project_snapshot = await _project_autopilot_snapshot(db, req.project_id)
        if not project_snapshot:
            blocking.append("项目不存在")
        else:
            if req.start_episode > project_snapshot["total_episodes"]:
                blocking.append("起始集数超过项目总集数")
            if req.regenerate_plan and project_snapshot["script_count"] > 0:
                blocking.append("项目已有剧本，不能自动重生成故事骨架")
            if req.regenerate_characters and project_snapshot["storyboard_count"] > 0:
                blocking.append("项目已有分镜，不能自动重生成角色")
            if project_snapshot["script_count"] and req.skip_existing:
                tips.append("已开启跳过已有内容，已有剧本的集数会自动跳过")

    recommended_depth = req.depth
    if blocking and req.depth in ("video", "full") and "video" not in services:
        recommended_depth = "storyboard"
    elif req.depth == "full" and blocking and not shutil.which("ffmpeg"):
        recommended_depth = "video"

    return {
        "ready": len(blocking) == 0,
        "blocking": blocking,
        "warnings": warnings,
        "tips": tips,
        "services": services,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "episode_count": episode_count,
        "estimated_steps": _estimate_steps(req),
        "estimated_runtime": _estimate_runtime_label(req),
        "cost_level": _cost_level(req),
        "recommended_depth": recommended_depth,
        "project": project_snapshot,
    }


@router.post("/start", response_model=AutoPilotTaskResponse)
async def start_autopilot(
    req: AutoPilotStartRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """启动一键自动制片。"""
    await _require_default_config(db, "text", "文本生成")
    if req.include_character_images or req.include_cover_image:
        await _require_default_config(db, "image", "图片生成")
    if req.depth in ("video", "full"):
        await _require_default_config(db, "video", "视频生成")
    if req.depth == "full" and not shutil.which("ffmpeg"):
        raise HTTPException(400, "缺少 FFmpeg，无法自动合成 MP4")

    task_id = _init_autopilot_task(req)
    background_tasks.add_task(_run_autopilot, task_id, req)
    return {"task_id": task_id}


@router.get("/tasks/recent")
async def list_recent_autopilot_tasks(limit: int = 8):
    """最近的自动制片任务，用于页面恢复和失败续跑。"""
    limit = max(1, min(limit, 30))
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM tasks
             WHERE task_type = 'autopilot'
             ORDER BY created_at DESC, id DESC
             LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return {"tasks": [_task_payload(row) for row in rows]}


@router.post("/task/{task_id}/resume", response_model=AutoPilotTaskResponse)
async def resume_autopilot_task(
    task_id: str,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """从失败的自动制片任务断点续跑。"""
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row or row["task_type"] != "autopilot":
        raise HTTPException(404, "自动制片任务不存在")
    if row["status"] == "processing":
        raise HTTPException(400, "任务仍在运行中，无需续跑")
    if row["status"] == "completed":
        raise HTTPException(400, "任务已完成，无需续跑")

    req = _resume_request_from_task(row)
    await _require_default_config(db, "text", "文本生成")
    if req.include_character_images or req.include_cover_image:
        await _require_default_config(db, "image", "图片生成")
    if req.depth in ("video", "full"):
        await _require_default_config(db, "video", "视频生成")
    if req.depth == "full" and not shutil.which("ffmpeg"):
        raise HTTPException(400, "缺少 FFmpeg，无法自动合成 MP4")

    new_task_id = _init_autopilot_task(req)
    result = _read_task_result(new_task_id)
    result["resumed_from"] = task_id
    result.setdefault("logs", []).append({
        "time": datetime.now().strftime("%H:%M:%S"),
        "message": f"从任务 {task_id} 断点续跑，已有内容会自动跳过",
        "level": "info",
    })
    _write_task(
        new_task_id,
        current=f"从任务 {task_id} 断点续跑",
        done=0,
        total=_estimate_steps(req),
        result=result,
        project_id=req.project_id,
    )
    background_tasks.add_task(_run_autopilot, new_task_id, req)
    return {"task_id": new_task_id}


@router.post("/project/{project_id}/continuity-repair", response_model=AutoPilotTaskResponse)
async def start_project_continuity_repair(
    project_id: int,
    req: ContinuityRepairRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Start an autopilot pass focused on rebuilding weak continuity episodes."""
    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(404, "项目不存在")

    end_episode = req.end_episode or project.total_episodes
    end_episode = min(end_episode, project.total_episodes)
    repair_req = AutoPilotStartRequest(
        project_id=project.id,
        title=project.title,
        premise=project.description or "",
        genre=project.genre or "都市情感",
        audience=project.audience or "女频",
        tone=project.tone or "爽燃",
        ending_type=project.ending_type or "大团圆",
        total_episodes=project.total_episodes,
        start_episode=req.start_episode,
        end_episode=end_episode,
        depth=req.depth,
        skip_existing=True,
        auto_review=False,
        auto_polish=False,
        include_character_images=False,
        overwrite_storyboards=False,
        burn_subtitles=req.burn_subtitles,
        include_tts=req.include_tts,
        include_bgm=req.include_bgm,
        include_ai_watermark=req.include_ai_watermark,
        generate_publish_pack=False,
        include_cover_image=False,
        auto_repair=True,
    )
    await _validate_autopilot_requirements(db, repair_req)
    task_id = _init_autopilot_task(repair_req)
    result = _read_task_result(task_id)
    result.setdefault("logs", []).append({
        "time": datetime.now().strftime("%H:%M:%S"),
        "message": "连续性重制任务已启动，系统会只重制连续性不达标的旧分镜",
        "level": "info",
    })
    _write_task(
        task_id,
        current="连续性重制任务已启动",
        done=0,
        total=_estimate_steps(repair_req),
        result=result,
        project_id=project.id,
    )
    background_tasks.add_task(_run_autopilot, task_id, repair_req)
    return {"task_id": task_id}


@router.get("/task/{task_id}")
async def get_autopilot_task(task_id: str):
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row or row["task_type"] != "autopilot":
        raise HTTPException(404, "自动制片任务不存在")
    return _task_payload(row)
