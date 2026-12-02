"""DramaForge — AI 短剧创作平台"""

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .config import get_settings, STORAGE_DIR
from .database import init_db

# ── 模式选择 ──────────────────────────────────────────────
# DF_MINIMAL=1  → 极简模式：跳过重型后台任务（日更调度器、表情嵌入、sheet视图）
# DF_MINIMAL=0  → 完整模式：所有后台服务 + 实验性功能
IS_MINIMAL = os.getenv("DF_MINIMAL", "0") == "1"
# ─────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期"""
    # 启动
    STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    Path("./data").mkdir(exist_ok=True)
    await init_db()

    if IS_MINIMAL:
        print("🎬 DramaForge 极简模式启动（DF_MINIMAL=1）")
        # 极简模式跳过重型后台任务：日更调度器 / sheet 视图 worker / 人脸嵌入 worker。
        # ⚠️ 但 **视频轮询恢复不能跳** —— 跳过它会让上一次崩掉时在途的上游任务永远收不回来
        #    （实测代价：Agnes 已计费的成片没人去取）。只在确认事件循环冲突时才另行处理。
        await video.recover_pending_video_tasks()
    else:
        # 顺序有测试守着：先恢复在途视频轮询，再起后台 worker，最后才打「启动成功」。
        await video.recover_pending_video_tasks()

        from .api import autopilot

        autopilot.start_daily_scheduler()

        from .services.sheet_views_worker import start_sheet_views_worker

        from .services.face_consistency.embedding_worker import start_face_embedding_worker

        start_sheet_views_worker()
        start_face_embedding_worker()
        print("🎬 DramaForge 启动成功！")

    from .database import get_session_factory
    from .services.comic.delivery_gate import reclaim_stale_comic_runs
    from .services.comic.tasks import recover_interrupted_comic_tasks

    recover_interrupted_comic_tasks()
    async with get_session_factory()() as session:
        await reclaim_stale_comic_runs(session)
        await session.commit()

    print("   后端地址: http://localhost:8000")
    print("   API 文档: http://localhost:8000/docs")
    yield
    # 关闭：先停视频轮询，再停其余 worker（同样有测试守着顺序）
    await video.stop_video_poll_tasks()
    if not IS_MINIMAL:
        from .api import autopilot

        from .services.sheet_views_worker import stop_sheet_views_worker

        from .services.face_consistency.embedding_worker import stop_face_embedding_worker

        await stop_face_embedding_worker()
        await stop_sheet_views_worker()
        await autopilot.stop_daily_scheduler()


settings = get_settings()
app = FastAPI(
    title="DramaForge" + (" (精简版)" if IS_MINIMAL else ""),
    description="AI 短剧创作平台" + (" — 从创意到成片一站式完成" if not IS_MINIMAL else " — 极简模式"),
    version=settings.app_version,
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 静态文件（生成的资源）
app.mount("/storage", StaticFiles(directory=str(STORAGE_DIR), check_dir=False), name="storage")

# ── 核心路由（极简 + 完整都加载）──────────────────────────
from .api.errors import register_error_handlers
from .api import projects, scripts, storyboards, settings as settings_api, release, tasks, autopilot, video
app.include_router(projects.router)
app.include_router(scripts.router)
app.include_router(storyboards.router)
app.include_router(settings_api.router)
app.include_router(release.router)
app.include_router(tasks.router)
app.include_router(autopilot.router)
app.include_router(video.router)

# ── 实验性功能路由（仅完整模式加载）───────────────────────
if not IS_MINIMAL:
    from .api import characters, compliance, comic, comic_recipes, comic_ip_safe, ai_video, media_artifacts, agnes_prompt
    app.include_router(characters.router)
    app.include_router(compliance.router)
    app.include_router(comic.router)
    app.include_router(comic_recipes.router)
    app.include_router(comic_ip_safe.router)
    from .api import quality
    app.include_router(ai_video.router)
    app.include_router(quality.router)
    app.include_router(media_artifacts.router)
    app.include_router(agnes_prompt.router)

register_error_handlers(app)


@app.get("/api/health")
async def health():
    return {
        "status": "ok",
        "version": app.version,
        "mode": "minimal" if IS_MINIMAL else "full",
    }
