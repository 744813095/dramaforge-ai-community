"""合规检查 API"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..models.project import Episode
from ..services.compliance import run_full_compliance_check

router = APIRouter(prefix="/api/compliance", tags=["compliance"])


class ComplianceCheckRequest(BaseModel):
    project_id: int
    episode_number: int


@router.post("/check")
async def check_compliance(req: ComplianceCheckRequest, db: AsyncSession = Depends(get_db)):
    """对指定集进行合规检查（敏感词 + 台词 + 节奏结构）"""
    stmt = select(Episode).where(
        Episode.project_id == req.project_id,
        Episode.episode_number == req.episode_number,
    )
    result = await db.execute(stmt)
    episode = result.scalars().first()
    if not episode or not episode.script_content:
        raise HTTPException(400, "该集还没有剧本内容")

    check_result = run_full_compliance_check(episode.script_content)
    return {
        "episode_number": req.episode_number,
        **check_result,
    }


@router.post("/check-text")
async def check_compliance_text(body: dict):
    """对任意文本进行合规检查（用于预览）"""
    text = body.get("text", "")
    if not text:
        raise HTTPException(400, "请提供 text 字段")
    return run_full_compliance_check(text)
