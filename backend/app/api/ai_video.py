"""AI knowledge video API.

独立于短剧项目的一键横屏知识视频生成入口。
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..ai.manager import AIManager
from ..config import DATA_DIR, STORAGE_DIR
from ..database import get_db, get_session_factory
from ..models.task import AIConfig
from ..services.ai_video.content import (
    AiVideoDraftRequest,
    AiVideoIdeaRequest,
    AiVideoReviseRequest,
    AiVideoStartRequest,
    build_publish_package,
    enrich_ppt_shot,
    fallback_script,
    fallback_storyboard,
    fallback_topic,
    normalize_bullets,
    normalize_transition,
    parse_json_object,
)
from ..services.ai_video.html_slide import find_chrome_executable
from ..services.ai_video.local_tts import build_local_tts_provider, find_say_executable
from ..services.ai_video.render import compose_ai_video, storage_url
from ..services.media.publish_composer import PublishComposeError
from ..services.production.artifacts import ensure_job
from ..services.production.publish_workflow import (
    attach_stage_dependencies,
    fail_final_stage,
    finish_final_stage,
    prepare_final_stage,
    reused_publish_fields,
)

router = APIRouter(prefix="/api/ai-video", tags=["ai-video"])
logger = logging.getLogger(__name__)

TASK_TYPE = "ai_knowledge_video"
STATUS_MAP = {
    "pending": "running",
    "processing": "running",
    "completed": "done",
    "failed": "failed",
}


class AiVideoTaskResponse(BaseModel):
    task_id: str


def _task_db_path() -> Path:
    return DATA_DIR / "dramaforge.db"


def _utc_now() -> str:
    return datetime.utcnow().isoformat(sep=" ")


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    try:
        return row[key]
    except Exception:
        return getattr(row, key, default)


def _read_task_result(task_id: str) -> dict:
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT result FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row:
        return {"logs": [], "warnings": []}
    raw = row["result"]
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(raw or "{}")
    except Exception:
        data = {}
    data.setdefault("logs", [])
    data.setdefault("warnings", [])
    return data


def _write_task(
    task_id: str,
    *,
    status: str,
    current: str,
    progress: int,
    result: Optional[dict] = None,
    error: Optional[str] = None,
) -> None:
    fields = [
        "status = ?",
        "task_name = ?",
        "progress = ?",
        "error_message = ?",
    ]
    values: list[Any] = [status, current, progress, error]
    if status == "processing":
        fields.append("started_at = COALESCE(started_at, ?)")
        values.append(_utc_now())
    if status in {"completed", "failed"}:
        fields.append("completed_at = ?")
        values.append(_utc_now())
    if result is not None:
        fields.append("result = ?")
        values.append(json.dumps(result, ensure_ascii=False))
    values.append(task_id)
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.execute(
            f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?",
            values,
        )
        conn.commit()


def _init_ai_video_task(req: AiVideoStartRequest) -> str:
    result = {
        "request": req.model_dump(),
        "logs": ["任务已创建"],
        "warnings": [],
        "platform": "西瓜视频 + 抖音横屏",
    }
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        cursor = conn.execute(
            """
            INSERT INTO tasks (
                task_type, task_name, status, progress, total_steps,
                result, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                TASK_TYPE,
                "等待生成 AI 知识视频",
                "pending",
                0,
                8,
                json.dumps(result, ensure_ascii=False),
                _utc_now(),
            ),
        )
        conn.commit()
        return str(cursor.lastrowid)


def _task_payload(row: Any) -> dict:
    raw_result = _row_get(row, "result") or "{}"
    if isinstance(raw_result, dict):
        result = raw_result
    else:
        try:
            result = json.loads(raw_result)
        except Exception:
            result = {"logs": [], "warnings": []}
    result.setdefault("logs", [])
    result.setdefault("warnings", [])
    status = _row_get(row, "status", "pending")
    return {
        "id": str(_row_get(row, "id")),
        "name": _row_get(row, "task_name", ""),
        "status": STATUS_MAP.get(status, status),
        "progress": int(_row_get(row, "progress", 0) or 0),
        "total": int(_row_get(row, "total_steps", 0) or 0),
        "error": _row_get(row, "error_message"),
        "result": result,
        "created_at": _row_get(row, "created_at"),
        "started_at": _row_get(row, "started_at"),
        "completed_at": _row_get(row, "completed_at"),
    }


async def _get_default_config(db: AsyncSession, service_type: str) -> Optional[AIConfig]:
    stmt = (
        select(AIConfig)
        .where(AIConfig.service_type == service_type, AIConfig.is_default == True)
        .order_by(AIConfig.priority.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def ai_video_preflight(req: AiVideoStartRequest, db: AsyncSession) -> dict:
    blocking: list[str] = []
    warnings: list[str] = []

    text_config = await _get_default_config(db, "text")
    image_config = await _get_default_config(db, "image")
    tts_config = await _get_default_config(db, "tts")

    if text_config is None:
        blocking.append("未配置默认文本 AI 服务，请先在 AI 配置页面添加并设为默认。")
    if not shutil.which("ffmpeg"):
        blocking.append("未检测到 FFmpeg，无法合成 1920x1080 MP4。")
    if image_config is None:
        warnings.append("未配置默认图片 AI 服务，将使用 HTML/PPT 风格画面。")
    if tts_config is None:
        if find_say_executable():
            warnings.append("未配置默认 TTS/语音服务，将使用本机离线语音（macOS say）合成口播。")
        else:
            warnings.append("未配置默认 TTS/语音服务且本机语音不可用，发布合成将失败。")
    if not find_chrome_executable():
        warnings.append("未检测到 Chrome/Chromium，HTML/PPT 画面将降级为本地卡片，观感会下降。")

    return {
        "ready": not blocking,
        "blocking": blocking,
        "warnings": warnings,
        "format": {"width": req.width, "height": req.height, "aspect_ratio": "16:9"},
        "estimated_steps": 8,
    }


async def _generate_topic(req: AiVideoStartRequest, text_provider: Any, result: dict) -> dict:
    fallback = fallback_topic(req)
    prompt = (
        "请为一条中文 AI 知识横屏视频生成选题，返回 JSON："
        '{"title": "...", "summary": "...", "angle": "..."}。'
        f"类型：{req.video_type}；关键词：{req.keyword or '自动'}；受众：{req.audience}；语气：{req.tone}。"
    )
    try:
        raw = await text_provider.generate_text(
            "你是擅长 AI 内容号选题的短视频策划。",
            prompt,
            temperature=0.75,
            max_tokens=900,
        )
        data = parse_json_object(raw) or {}
        topic = {
            "title": (data.get("title") or fallback["title"]).strip(),
            "summary": (data.get("summary") or fallback["summary"]).strip(),
            "angle": (data.get("angle") or fallback["angle"]).strip(),
            "source": "ai",
        }
    except Exception:
        topic = fallback
        result.setdefault("warnings", []).append("AI 选题失败，已使用本地安全兜底。")
    result["topic"] = topic
    result.setdefault("logs", []).append("选题已生成")
    return topic


async def _generate_script(
    req: AiVideoStartRequest,
    topic: dict,
    text_provider: Any,
    result: dict,
    fact_package: Any = None,
) -> str:
    # Prefer claim-linked grounded narration when a fact package is available.
    if fact_package is not None and getattr(fact_package, "claims", None):
        from ..services.ai_video.script import (
            GroundedScriptError,
            generate_grounded_script,
            script_to_plain_text,
        )

        try:
            grounded = await generate_grounded_script(
                None,  # deterministic allowed-wording packing; LLM optional later
                req,
                fact_package,
                allow_ungrounded_preview=req.publish_profile == "preview",
            )
            result["grounded_script"] = grounded.model_dump(mode="json")
            script = script_to_plain_text(grounded)
            result["script"] = script
            result.setdefault("logs", []).append("已生成 claim-linked 口播稿")
            return script
        except GroundedScriptError as exc:
            if req.publish_profile == "publish":
                raise
            result.setdefault("warnings", []).append(f"grounded script: {exc}")

    fallback = fallback_script(req, topic)
    if req.publish_profile == "publish" and fact_package is not None:
        # Publish without claims already failed above; without package keep legacy but mark.
        result.setdefault("warnings", []).append("publish 口播未绑定 fact package")
    prompt = (
        f"请写一条 {req.duration_seconds} 秒中文口播稿，用于 16:9 横屏 AI 知识视频。\n"
        "结构：开场直接点题（不要寒暄套话）、核心解释、一个具体例子、结尾给可执行下一步。\n"
        "不要写镜头编号，不要写 Markdown，不要分角色旁白。\n"
        "像真人博主在讲实用方法：清楚、具体、有停顿；不要新闻腔、不要说明书腔。\n"
        "每句尽量 8-18 个汉字，最多不超过 28 个汉字。\n"
        "禁止使用口头禅开场或凑句：不要写「你看」「注意」「重点来了」「简单说」「先别急着划走」。\n"
        "开场第一句就进入主题价值或问题，不要铺垫超过一句。\n"
        "避免长逗号串联，避免连续抽象名词，避免一句话塞三个以上信息点。\n"
        f"选题：{json.dumps(topic, ensure_ascii=False)}\n受众：{req.audience}\n语气：{req.tone}"
    )
    try:
        script = await text_provider.generate_text(
            "你是中文 AI 知识短视频编导，输出干净自然的口播稿，不要油腻口头禅。",
            prompt,
            temperature=0.7,
            max_tokens=1800,
        )
        script = script.strip() or fallback
    except Exception:
        script = fallback
        result.setdefault("warnings", []).append("AI 口播稿失败，已使用本地安全兜底。")
    result["script"] = script
    result.setdefault("logs", []).append("口播稿已生成")
    return script


async def _generate_storyboard(
    req: AiVideoStartRequest,
    topic: dict,
    script: str,
    text_provider: Any,
    result: dict,
    fact_package: Any = None,
) -> list[dict]:
    # Structured dense 3–6s storyboard when grounded script/fact package exists.
    grounded_payload = result.get("grounded_script")
    if grounded_payload or (fact_package is not None and getattr(fact_package, "claims", None)):
        from ..services.ai_video.script import KnowledgeScript, script_from_fact_package
        from ..services.ai_video.storyboard import (
            generate_knowledge_storyboard,
            storyboard_to_legacy_shots,
        )

        try:
            if grounded_payload:
                script_obj = KnowledgeScript.model_validate(grounded_payload)
            else:
                script_obj = script_from_fact_package(
                    fact_package, title=topic.get("title") or req.keyword or fact_package.topic
                )
            board = generate_knowledge_storyboard(
                script_obj,
                fact_package,
                duration=float(req.duration_seconds or 90),
                unverified=req.publish_profile == "preview"
                and not bool(getattr(fact_package, "claims", None)),
            )
            result["knowledge_storyboard"] = board.model_dump(mode="json")
            shots = storyboard_to_legacy_shots(board)
            result["shots"] = shots
            result.setdefault("logs", []).append("结构化密分镜已生成")
            return shots
        except Exception as exc:
            if req.publish_profile == "publish":
                result.setdefault("warnings", []).append(f"structured storyboard failed: {exc}")
            else:
                result.setdefault("warnings", []).append(f"structured storyboard failed: {exc}")

    fallback = fallback_storyboard(req, topic, script)
    if req.publish_profile == "publish":
        # Convert fallback into denser structured-like shots for publish safety.
        try:
            from ..services.ai_video.script import KnowledgeScript, NarrationSegment
            from ..services.ai_video.storyboard import (
                generate_knowledge_storyboard,
                storyboard_to_legacy_shots,
            )

            lines = [line.strip() for line in (script or "").splitlines() if line.strip()]
            if not lines:
                lines = [fallback_script(req, topic)]
            segments = [
                NarrationSegment(
                    segment_id=f"legacy-{i}",
                    text=line[:120],
                    claim_ids=[],
                    purpose="explain",
                )
                for i, line in enumerate(lines[:20], start=1)
            ]
            script_obj = KnowledgeScript(title=topic.get("title") or "知识视频", segments=segments)
            board = generate_knowledge_storyboard(
                script_obj,
                None,
                duration=float(req.duration_seconds or 90),
                unverified=True,
            )
            result["knowledge_storyboard"] = board.model_dump(mode="json")
            shots = storyboard_to_legacy_shots(board)
            result["shots"] = shots
            result.setdefault("warnings", []).append("publish 使用未核验结构化分镜")
            result.setdefault("logs", []).append("分镜已生成")
            return shots
        except Exception:
            pass

    prompt = (
        "请把口播稿拆成 6-10 页 16:9 横屏 PPT 幻灯片，返回 JSON："
        '{"shots":[{"title":"...","narration":"...","on_screen_text":"...",'
        '"bullets":["要点1","要点2","要点3"],'
        '"visual_prompt":"...","duration":10,"transition":"fade"}]}。\n'
        f"总时长：{req.duration_seconds} 秒。所有 visual_prompt 必须包含 16:9 horizontal。\n"
        "每页 bullets 最多 3 条，短句要点，适合 PPT 逐步显现。\n"
        "transition 可选 fade 或 slideleft。\n"
        "narration 要保留 AI 知识主播口吻：短句、自然停顿、像真人讲解。"
        "每个镜头 narration 尽量 1-3 个短句，不要写成长段落。\n"
        f"选题：{json.dumps(topic, ensure_ascii=False)}\n口播稿：{script}"
    )
    try:
        raw = await text_provider.generate_text(
            "你是短视频 PPT 分镜师，只返回可解析 JSON。",
            prompt,
            temperature=0.65,
            max_tokens=2800,
        )
        data = parse_json_object(raw) or {}
        shots = data.get("shots") if isinstance(data.get("shots"), list) else []
        shots = _normalize_ai_shots(shots, fallback, req.duration_seconds)
    except Exception:
        shots = fallback
        result.setdefault("warnings", []).append("AI 分镜失败，已使用本地安全兜底。")
    result["shots"] = shots
    result.setdefault("logs", []).append("PPT 分镜结构已生成")
    return shots


async def _generate_visuals(
    shots: list[dict],
    image_provider: Any,
    result: dict,
    *,
    publish_profile: str = "publish",
    work_dir: Any = None,
) -> list[dict]:
    """Render mixed visual forms via RendererRegistry; preview may use placeholders."""
    from pathlib import Path

    from ..services.ai_video.visual_renderers import VisualRenderError, registry

    out_dir = Path(work_dir) if work_dir else None
    if out_dir is None:
        # Deferred path: annotate intended renderer only (compose may re-render).
        reg = registry()
        for shot in shots:
            resolved = reg.resolve(shot)
            shot["renderer_id"] = resolved.renderer_id
            shot["image_source"] = resolved.renderer_id
        result.setdefault("logs", []).append("视觉渲染器已分配")
        return shots

    out_dir.mkdir(parents=True, exist_ok=True)
    reg = registry()
    accepted = 0
    review_required = 0
    context = {
        "publish_profile": publish_profile,
        "publish_mode": publish_profile == "publish",
        "total_slides": len(shots),
        "image_provider": image_provider,
    }
    for index, shot in enumerate(shots, start=1):
        context["slide_number"] = index
        resolved = reg.resolve(shot)
        if resolved.renderer_id in {"steps_html", "summary_html"}:
            shot["renderer_id"] = resolved.renderer_id
            shot["image_source"] = resolved.renderer_id
            continue
        target = out_dir / f"shot_{int(shot.get('shot_number') or index):03}.png"
        try:
            meta = await reg.render(shot, context, target)
            shot["image_path"] = str(target)
            shot["image_source"] = meta.get("renderer_id") or "registry"
            shot["renderer_id"] = meta.get("renderer_id")
            shot["visual_fingerprint"] = meta.get("fingerprint")
            if meta.get("placeholder"):
                result.setdefault("warnings", []).append(
                    f"shot {shot.get('shot_number')}: visual.placeholder"
                )
            accepted += 1
        except VisualRenderError as exc:
            if publish_profile == "publish":
                shot["html_slide_error"] = exc.code
                review_required += 1
                result.setdefault("warnings", []).append(str(exc))
            else:
                shot["image_source"] = "local_card"
                shot["renderer_id"] = "placeholder"
                result.setdefault("warnings", []).append(str(exc))
        except Exception as exc:
            shot["html_slide_error"] = "render.failed"
            result.setdefault("warnings", []).append(f"visual render failed: {exc}")
            if publish_profile == "publish":
                review_required += 1
    result["visual_accepted"] = accepted
    result["visual_review_required"] = review_required
    result.setdefault("logs", []).append(
        f"混合视觉已渲染 accepted={accepted} review_required={review_required}"
    )
    return shots


def _draft_start_req(req: AiVideoDraftRequest | AiVideoReviseRequest) -> AiVideoStartRequest:
    return AiVideoStartRequest(
        video_type=req.video_type,
        keyword=req.keyword,
        audience=req.audience,
        tone=req.tone,
        duration_seconds=req.duration_seconds,
        text_config_id=req.text_config_id,
    )


def _approved_draft(req: AiVideoStartRequest) -> bool:
    return bool((req.script or "").strip() and isinstance(req.shots, list) and req.shots)


async def _resolve_text_provider(db: AsyncSession, text_config_id: int | None = None) -> Any:
    manager = AIManager(db)
    try:
        return await (manager.get_text_provider(text_config_id) if text_config_id is not None else manager.get_text_provider())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


async def _build_draft(
    req: AiVideoStartRequest,
    text_provider: Any,
    *,
    topic: dict | None = None,
    script: str | None = None,
) -> dict:
    result: dict[str, Any] = {"logs": [], "warnings": []}
    topic = topic or await _generate_topic(req, text_provider, result)
    result["topic"] = topic
    script = script if script is not None else await _generate_script(req, topic, text_provider, result)
    result["script"] = script
    shots = await _generate_storyboard(req, topic, script, text_provider, result)
    result["shots"] = shots
    return result


async def _revise_draft(req: AiVideoReviseRequest, text_provider: Any) -> dict:
    start_req = _draft_start_req(req)
    result: dict[str, Any] = {
        "logs": [],
        "warnings": [],
        "topic": dict(req.topic or {}),
        "script": req.script,
        "shots": list(req.shots or []),
    }
    scope = req.revise_scope
    feedback = req.feedback

    if scope in {"script", "all"}:
        prompt = (
            f"请根据修改意见改写这条 {req.duration_seconds} 秒中文口播稿。\n"
            "只输出改写后的完整口播正文，不要解释，不要 Markdown。\n"
            "禁止「你看」「注意」「重点来了」「简单说」「先别急着划走」等油腻口头禅。\n"
            "开场直接点题，短句，自然停顿。\n"
            f"修改意见：{feedback}\n"
            f"选题：{json.dumps(req.topic, ensure_ascii=False)}\n"
            f"原口播稿：\n{req.script}"
        )
        try:
            revised = await text_provider.generate_text(
                "你是中文短视频编导，按意见改稿，保持可口播。",
                prompt,
                temperature=0.65,
                max_tokens=1800,
            )
            result["script"] = (revised or "").strip() or req.script
            result["logs"].append("已按意见改写口播稿")
        except Exception as exc:
            result["warnings"].append(f"口播稿改写失败，保留原文：{str(exc)[:80]}")

    if scope in {"shots", "all"}:
        prompt = (
            "请根据修改意见，把口播稿重新拆成 6-10 页 PPT 幻灯片，返回 JSON："
            '{"shots":[{"title":"...","narration":"...","on_screen_text":"...",'
            '"bullets":["要点1","要点2"],"visual_prompt":"...","duration":10,"transition":"fade"}]}。\n'
            "每页 narration 1-3 个短句；bullets 最多 3 条；visual_prompt 含 16:9 horizontal。\n"
            "禁止在 narration 里使用「你看」「注意」「重点来了」「简单说」。\n"
            f"修改意见：{feedback}\n"
            f"选题：{json.dumps(result['topic'], ensure_ascii=False)}\n"
            f"口播稿：{result['script']}\n"
            f"原分镜：{json.dumps(req.shots, ensure_ascii=False)}"
        )
        fallback = fallback_storyboard(start_req, result["topic"], result["script"])
        try:
            raw = await text_provider.generate_text(
                "你是短视频 PPT 分镜师，只返回可解析 JSON。",
                prompt,
                temperature=0.6,
                max_tokens=2800,
            )
            data = parse_json_object(raw) or {}
            shots = data.get("shots") if isinstance(data.get("shots"), list) else []
            result["shots"] = _normalize_ai_shots(shots, fallback, req.duration_seconds)
            result["logs"].append("已按意见改写 PPT 分镜文案")
        except Exception as exc:
            result["shots"] = fallback
            result["warnings"].append(f"分镜改写失败，已用本地重拆：{str(exc)[:80]}")
    elif scope == "script":
        # Keep page structure, but refresh narrations from new script when possible.
        fallback = fallback_storyboard(start_req, result["topic"], result["script"])
        if not result["shots"]:
            result["shots"] = fallback
        result["logs"].append("已保留原分镜结构")

    return result


async def _run_ai_video_task(task_id: str, req: AiVideoStartRequest) -> None:
    result = _read_task_result(task_id)
    result.update(
        {
            "production_job_id": None,
            "final_media_report": None,
            "delivery_score": 0,
            "publishable": False,
        }
    )
    production_job_id: Optional[str] = None
    publish_context: Optional[dict] = None

    def checkpoint(current: str, progress: int, *, status: str = "processing", error: str | None = None) -> None:
        _write_task(task_id, status=status, current=current, progress=progress, result=result, error=error)

    try:
        checkpoint("初始化 AI 知识视频任务", 5)
        session_factory = get_session_factory()
        async with session_factory() as db:
            production_job = await ensure_job(
                db, "knowledge_video", "task:%s" % task_id
            )
            production_job_id = production_job.id
            result["production_job_id"] = production_job_id
            fact_package = None
            # Research / fact package stage (knowledge quality loop).
            from ..services.ai_video.facts import persist_fact_package, validate_fact_package
            from ..services.ai_video.research import ResearchBlocked, research_topic

            try:
                fact_package = await research_topic(
                    db,
                    req.keyword or req.video_type,
                    provided_urls=list(req.source_urls or []),
                    mode=req.research_mode,
                )
                fact_result = await persist_fact_package(
                    db, task_id=task_id, package=fact_package
                )
                result["fact_package"] = fact_package.model_dump(mode="json")
                result["fact_package_artifact_id"] = fact_result.get("artifact_id")
                findings = validate_fact_package(fact_package)
                result["fact_package_publishable"] = not findings
                if findings and req.publish_profile == "publish":
                    result.setdefault("warnings", []).append(
                        "fact package has blocking findings; publishability disabled"
                    )
                    result["publishable"] = False
                result.setdefault("logs", []).append("事实包已生成")
            except ResearchBlocked as blocked:
                if req.publish_profile == "publish":
                    raise
                result.setdefault("warnings", []).append(f"research blocked: {blocked}")
                fact_package = None
            # Commit before checkpoint: shared SQLite task DB cannot lock against open async session.
            await db.commit()
            checkpoint("事实包已生成", 12)
            manager = AIManager(db)
            image_provider = None
            tts_provider = None
            try:
                image_provider = await manager.get_image_provider()
            except Exception:
                result.setdefault("warnings", []).append("未配置图片服务，将使用 HTML/PPT 风格画面。")
            try:
                tts_provider = await manager.get_tts_provider()
            except Exception:
                tts_provider = await build_local_tts_provider()
                if tts_provider is not None:
                    result.setdefault("warnings", []).append(
                        "未配置 TTS 服务，已改用本机离线语音（macOS say）合成口播。"
                    )
                else:
                    result.setdefault("warnings", []).append(
                        "未配置 TTS 服务且本机语音不可用，发布合成将失败。"
                    )

            if _approved_draft(req):
                topic = dict(req.topic or fallback_topic(req))
                script = str(req.script or "").strip()
                shots = [enrich_ppt_shot(dict(item), index=i) for i, item in enumerate(req.shots or [])]
                if not (6 <= len(shots) <= 10):
                    shots = fallback_storyboard(req, topic, script)
                result["topic"] = topic
                result["script"] = script
                result["shots"] = shots
                result.setdefault("logs", []).append("使用已确认文稿，跳过重新写稿")
                checkpoint("已确认文稿，准备合成", 40)
            else:
                text_provider = await (manager.get_text_provider(req.text_config_id) if req.text_config_id is not None else manager.get_text_provider())
                topic = await _generate_topic(req, text_provider, result)
                checkpoint("选题已生成", 18)
                script = await _generate_script(
                    req, topic, text_provider, result, fact_package=fact_package
                )
                checkpoint("口播稿已生成", 32)
                shots = await _generate_storyboard(
                    req, topic, script, text_provider, result, fact_package=fact_package
                )
                checkpoint("横屏分镜已生成", 46)
            # Emit shared shot packages for downstream quality routing when possible.
            if fact_package is not None and production_job_id:
                try:
                    from ..services.ai_video.shot_packages import build_knowledge_shot_package
                    from ..services.ai_video.storyboard_plan import KnowledgeBeat
                    from ..services.production.artifacts import register_artifact

                    package_ids = []
                    _FORM_MAP = {
                        "concept": "slide",
                        "steps": "diagram",
                        "comparison": "diagram",
                        "chart": "chart",
                        "ui_demo": "screencast",
                        "case": "broll",
                        "number": "slide",
                        "summary": "slide",
                        "slide": "slide",
                        "diagram": "diagram",
                        "broll": "broll",
                        "screencast": "screencast",
                    }
                    for shot in shots:
                        raw_form = str(shot.get("visual_type") or "slide")
                        visual_form = _FORM_MAP.get(raw_form, "slide")
                        beat = KnowledgeBeat(
                            beat_id=str(shot.get("shot_id") or f"b{shot.get('shot_number')}"),
                            claim_ids=list(shot.get("claim_ids") or []),
                            visual_form=visual_form,  # type: ignore[arg-type]
                            duration_seconds=float(
                                shot.get("planned_duration") or shot.get("duration") or 4
                            ),
                            on_screen_text=" ".join(shot.get("on_screen_text") or [])
                            if isinstance(shot.get("on_screen_text"), list)
                            else str(shot.get("on_screen_text") or shot.get("narration") or ""),
                            visual_prompt=str(shot.get("visual_prompt") or ""),
                            intent=str(shot.get("intent") or shot.get("title") or ""),
                        )
                        # Clamp duration for Beat model 3–6.
                        beat = beat.model_copy(
                            update={
                                "duration_seconds": max(
                                    3.0, min(6.0, float(beat.duration_seconds))
                                )
                            }
                        )
                        if not beat.claim_ids and fact_package.claims:
                            beat = beat.model_copy(
                                update={"claim_ids": [fact_package.claims[0].claim_id]}
                            )
                        pkg = build_knowledge_shot_package(
                            production_job_id,
                            beat,
                            fact_package,
                            shot_number=int(shot.get("shot_number") or 1),
                        )
                        art = await register_artifact(
                            db,
                            production_job_id,
                            "shot_package",
                            f"snapshot://knowledge/shot_package/{beat.beat_id}",
                            shot_id=str(beat.beat_id),
                            prompt=pkg.visual_prompt,
                            negative_prompt=pkg.negative_prompt,
                            parameters=pkg.model_dump(mode="json"),
                            reference_assets=list(pkg.reference_assets),
                            make_current=True,
                        )
                        package_ids.append(art.id)
                        shot["shot_package_id"] = art.id
                    result["shot_package_ids"] = package_ids
                    result.setdefault("logs", []).append("shared shot packages 已注册")
                    await db.commit()
                except Exception as exc:
                    result.setdefault("warnings", []).append(
                        f"shot package emit failed: {exc}"
                    )
            video_dir = STORAGE_DIR / "ai_videos" / f"task_{task_id}"
            video_dir.mkdir(parents=True, exist_ok=True)
            if any(shot.get("visual_type") for shot in shots):
                shots = await _generate_visuals(
                    shots, image_provider, result,
                    publish_profile=req.publish_profile, work_dir=video_dir / "visuals",
                )
            else:
                shots = await _generate_visuals(shots, image_provider, result)
            checkpoint("HTML PPT 页面已准备", 55)

            eligible_for_final = (
                req.publish_profile == "publish"
                and result.get("fact_package_publishable") is not False
                and not result.get("visual_review_required")
            )
            publish_context = await prepare_final_stage(
                db,
                "knowledge_video",
                "task:%s" % task_id,
                [],
                domain_inputs={
                    "task_id": str(task_id),
                    "request": req.model_dump(mode="json"),
                    "shots": [
                        {key: value for key, value in shot.items() if key != "shot_package_id"}
                        for shot in shots
                    ],
                    "claims": (result.get("fact_package") or {}).get("claims") or [],
                },
                render_parameters={
                    "tts_provider": type(tts_provider).__name__ if tts_provider else None,
                    "tts_model": getattr(tts_provider, "model", None) if tts_provider else None,
                    "burn_subtitles": req.burn_subtitles,
                    "include_bgm": req.include_bgm,
                    "size": [req.width, req.height],
                },
                policy_version="knowledge-video-final-gate:v1",
            ) if eligible_for_final else None

            out_path = video_dir / "ai_knowledge_video.mp4"

            def on_compose_progress(current: str, progress: int) -> None:
                mapped = 55 + int(max(0, min(40, progress)) * 0.4)
                checkpoint(current, mapped)

            if publish_context and publish_context["reuse"]:
                gate_fields = reused_publish_fields(publish_context)
                selected_video_path = gate_fields.pop("video_path")
                compose_result = dict(
                    ((publish_context["artifact"].parameters or {}).get("compose") or {})
                )
                compose_result["video_path"] = selected_video_path
                compose_result.setdefault("srt_path", selected_video_path.with_suffix(".srt"))
            else:
                compose_result = await compose_ai_video(
                    shots,
                    out_path,
                    video_dir / "work",
                    tts_provider=tts_provider,
                    burn_subtitles=req.burn_subtitles,
                    include_bgm=req.include_bgm,
                    size=(req.width, req.height),
                    publish_mode=req.publish_profile == "publish",
                    progress_callback=on_compose_progress,
                )
                gate_fields = {"publishable": False}
                if publish_context:
                    await attach_stage_dependencies(
                        db,
                        publish_context,
                        compose_result.get("artifact_dependencies") or [],
                    )
                    compose_summary = {
                        key: value
                        for key, value in compose_result.items()
                        if key
                        not in {
                            "video_path",
                            "srt_path",
                            "artifact_dependencies",
                            "caption_evidence",
                        }
                    }
                    compose_summary["srt_path"] = str(compose_result["srt_path"])
                    gate_fields = await finish_final_stage(
                        db,
                        publish_context,
                        Path(compose_result["video_path"]),
                        compose_result["caption_evidence"],
                        compose_summary,
                    )
                    compose_result["video_path"] = gate_fields.pop("video_path")

            result.setdefault("warnings", []).extend(compose_result.get("warnings") or [])
            video_url = storage_url(Path(compose_result["video_path"]))
            srt_url = storage_url(Path(compose_result["srt_path"]))
            result["video_url"] = video_url
            result["srt_url"] = srt_url
            result.update(gate_fields)
            result["publish"] = build_publish_package(
                topic=topic,
                req=req,
                video_url=video_url,
                srt_url=srt_url,
            )
            result["quality"] = {
                "width": req.width,
                "height": req.height,
                "aspect_ratio": "16:9",
                "duration": round(sum(compose_result.get("shot_durations") or []), 2),
                "has_audio": compose_result.get("has_audio", False),
                "has_subtitles": bool(srt_url),
                "burned_subtitles": compose_result.get("burned_subtitles", False),
                "slide_mode": compose_result.get("slide_mode"),
                "slide_count": compose_result.get("slide_count"),
                "build_step_counts": compose_result.get("build_step_counts"),
            }
            result.setdefault("logs", []).append("PPT 动画横屏 MP4 与发布包已生成")
            checkpoint("AI 知识视频生成完成", 100, status="completed")
    except Exception as exc:
        logger.exception("AI knowledge-video publish task failed")
        result.setdefault("logs", []).append("任务失败")
        if isinstance(exc, PublishComposeError):
            public_error = str(exc)
            public_error_code = exc.code
        else:
            public_error_code = "compose.failed"
            public_error = "compose.failed: 发布合成失败"
        result["error_code"] = public_error_code
        result["error"] = public_error
        result["publishable"] = False
        if publish_context:
            try:
                session_factory = get_session_factory()
                async with session_factory() as failure_db:
                    await fail_final_stage(
                        failure_db,
                        publish_context,
                        error_code=public_error_code,
                    )
            except Exception:
                logger.exception("Failed to close owned final-stage claim")
        checkpoint("AI 知识视频生成失败", 100, status="failed", error=public_error)


def _normalize_ai_shots(raw_shots: list, fallback: list[dict], duration_seconds: int) -> list[dict]:
    normalized: list[dict] = []
    for index, item in enumerate(raw_shots[:10]):
        if not isinstance(item, dict):
            continue
        narration = str(item.get("narration") or item.get("dialogue") or "").strip()
        if not narration:
            continue
        visual = str(item.get("visual_prompt") or "").strip()
        if "16:9" not in visual and "horizontal" not in visual.lower():
            visual = f"16:9 horizontal AI knowledge video visual, {visual or narration}"
        on_screen = str(item.get("on_screen_text") or narration[:24]).strip()
        shot = {
            "shot_number": index + 1,
            "title": str(item.get("title") or f"要点 {index + 1}").strip(),
            "narration": narration,
            "on_screen_text": on_screen,
            "bullets": normalize_bullets(item.get("bullets"), fallback_text=on_screen or narration),
            "visual_prompt": visual,
            "duration": max(4.0, float(item.get("duration") or duration_seconds / max(len(raw_shots), 1))),
            "motion": {"type": "still"},
            "transition": normalize_transition(item.get("transition"), index=index),
            "build_steps": item.get("build_steps") if isinstance(item.get("build_steps"), list) else None,
        }
        normalized.append(enrich_ppt_shot(shot, index=index))
    return normalized if 6 <= len(normalized) <= 10 else fallback


@router.post("/preflight")
async def preflight_ai_video(req: AiVideoStartRequest, db: AsyncSession = Depends(get_db)):
    return await ai_video_preflight(req, db)


@router.post("/idea")
async def generate_ai_video_idea(req: AiVideoIdeaRequest, db: AsyncSession = Depends(get_db)):
    start_req = AiVideoStartRequest(
        video_type=req.video_type,
        keyword=req.keyword,
        audience=req.audience,
        tone=req.tone,
    )
    config = await _get_default_config(db, "text")
    if config is None:
        idea = fallback_topic(start_req)
        idea["warning"] = "未配置默认文本 AI 服务，已使用本地兜底选题。"
        return {"idea": idea}
    try:
        provider = await AIManager(db).get_text_provider()
        result = {"logs": [], "warnings": []}
        idea = await _generate_topic(start_req, provider, result)
        if result.get("warnings"):
            idea["warning"] = result["warnings"][0]
        return {"idea": idea}
    except Exception as exc:
        idea = fallback_topic(start_req)
        idea["warning"] = f"AI 选题不可用，已使用本地兜底：{str(exc)[:80]}"
        return {"idea": idea}


@router.get("/text-models")
async def list_ai_video_text_models(db: AsyncSession = Depends(get_db)):
    stmt = (
        select(AIConfig)
        .where(AIConfig.service_type == "text")
        .order_by(AIConfig.is_default.desc(), AIConfig.priority.desc(), AIConfig.id.asc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return {
        "models": [
            {
                "id": row.id,
                "name": row.name,
                "provider": row.provider,
                "model": row.model,
                "is_default": bool(row.is_default),
            }
            for row in rows
        ]
    }


@router.post("/draft")
async def generate_ai_video_draft(req: AiVideoDraftRequest, db: AsyncSession = Depends(get_db)):
    start_req = _draft_start_req(req)
    text_config = await _get_default_config(db, "text") if req.text_config_id is None else None
    if req.text_config_id is None and text_config is None:
        topic = fallback_topic(start_req)
        script = fallback_script(start_req, topic)
        shots = fallback_storyboard(start_req, topic, script)
        return {
            "draft": {
                "topic": topic,
                "script": script,
                "shots": shots,
                "warnings": ["未配置默认文本 AI 服务，已使用本地兜底文稿。"],
                "logs": ["本地兜底文稿已生成"],
                "text_config_id": None,
            }
        }
    provider = await _resolve_text_provider(db, req.text_config_id)
    draft = await _build_draft(start_req, provider)
    draft["text_config_id"] = req.text_config_id
    return {"draft": draft}


@router.post("/draft/revise")
async def revise_ai_video_draft(req: AiVideoReviseRequest, db: AsyncSession = Depends(get_db)):
    provider = await _resolve_text_provider(db, req.text_config_id)
    draft = await _revise_draft(req, provider)
    draft["text_config_id"] = req.text_config_id
    draft["feedback"] = req.feedback
    return {"draft": draft}


@router.post("/start", response_model=AiVideoTaskResponse)
async def start_ai_video(
    req: AiVideoStartRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    check = await ai_video_preflight(req, db)
    if not check["ready"]:
        raise HTTPException(400, check["blocking"][0])
    if _approved_draft(req):
        # Validate/normalize approved shots before enqueue.
        topic = dict(req.topic or fallback_topic(req))
        script = str(req.script or "").strip()
        shots = [enrich_ppt_shot(dict(item), index=i) for i, item in enumerate(req.shots or [])]
        if not (6 <= len(shots) <= 10):
            shots = fallback_storyboard(req, topic, script)
        req.topic = topic
        req.script = script
        req.shots = shots
    task_id = _init_ai_video_task(req)
    result = _read_task_result(task_id)
    result["warnings"] = check.get("warnings", [])
    if _approved_draft(req):
        result["topic"] = req.topic
        result["script"] = req.script
        result["shots"] = req.shots
        result.setdefault("logs", []).append("已载入确认文稿")
    _write_task(
        task_id,
        status="pending",
        current="等待生成 AI 知识视频" if not _approved_draft(req) else "等待按确认文稿合成",
        progress=0,
        result=result,
    )
    background_tasks.add_task(_run_ai_video_task, task_id, req)
    return {"task_id": task_id}


@router.get("/tasks/recent")
async def list_recent_ai_video_tasks(limit: int = 8):
    safe_limit = max(1, min(50, int(limit or 8)))
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM tasks
             WHERE task_type = ?
             ORDER BY id DESC
             LIMIT ?
            """,
            (TASK_TYPE, safe_limit),
        ).fetchall()
    return {"tasks": [_task_payload(row) for row in rows]}


@router.get("/task/{task_id}")
async def get_ai_video_task(task_id: str):
    with sqlite3.connect(_task_db_path(), timeout=30) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if not row or row["task_type"] != TASK_TYPE:
        raise HTTPException(404, "AI 知识视频任务不存在")
    return _task_payload(row)
