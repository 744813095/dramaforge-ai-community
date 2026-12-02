"""Comic IP Safe API: 剧本 IP 安全扫描与改写"""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from ..services.comic.ip_safe import scan_and_rewrite

router = APIRouter(prefix="/api/comic", tags=["comic-ip-safe"])


class ScanRequest(BaseModel):
    text: str
    replace_high: bool = True
    replace_medium: bool = False


@router.post("/ip-safe/scan")
def api_scan_ip(body: ScanRequest) -> dict:
    """扫描并可选改写文本中的 IP 关键词"""
    result = scan_and_rewrite(
        body.text,
        replace_high=body.replace_high,
        replace_medium=body.replace_medium,
    )
    return {
        "original_text": result.original_text,
        "safe_text": result.safe_text,
        "flags": [
            {
                "original": f.original,
                "risk": f.risk.value,
                "category": f.category,
                "replacement": f.replacement,
                "source_ip": f.source_ip,
                "context": f.context,
            }
            for f in result.flags
        ],
        "high_count": result.high_count,
        "medium_count": result.medium_count,
    }
