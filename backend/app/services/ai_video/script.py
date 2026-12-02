"""Claim-linked grounded narration for knowledge videos."""

from __future__ import annotations

import json
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .facts import FactPackage


class GroundedScriptError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


class NarrationSegment(BaseModel):
    segment_id: str
    text: str = Field(min_length=1, max_length=120)
    claim_ids: list[str] = Field(default_factory=list)
    purpose: Literal["hook", "explain", "example", "transition", "summary", "action"] = "explain"


class KnowledgeScript(BaseModel):
    title: str
    segments: list[NarrationSegment] = Field(min_length=1)

    @field_validator("segments")
    @classmethod
    def non_empty_segments(cls, value: list[NarrationSegment]) -> list[NarrationSegment]:
        if not value:
            raise ValueError("script requires at least one segment")
        return value


_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?%?|\d{4}年")


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        raise GroundedScriptError("knowledge.script.invalid_json", "empty provider response")
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(text[start : end + 1])
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError as exc:
            raise GroundedScriptError(
                "knowledge.script.invalid_json", "provider response is not JSON"
            ) from exc
    raise GroundedScriptError("knowledge.script.invalid_json", "provider response is not JSON")


def validate_grounded_script(script: KnowledgeScript, fact_package: FactPackage) -> None:
    known = {claim.claim_id for claim in fact_package.claims}
    claim_wording = {
        claim.claim_id: f"{claim.statement} {claim.allowed_wording}"
        for claim in fact_package.claims
    }
    for segment in script.segments:
        unknown = set(segment.claim_ids) - known
        if unknown:
            raise GroundedScriptError(
                "knowledge.script.unknown_claim",
                f"segment {segment.segment_id} references unknown claims: {sorted(unknown)}",
            )
        # Numeric / year / percent assertions must be claim-linked.
        if _NUMBER_RE.search(segment.text) and not segment.claim_ids:
            raise GroundedScriptError(
                "knowledge.script.unmapped_claim",
                f"segment {segment.segment_id} contains numbers without claim_ids",
            )
        # Soft check: numbers should appear in allowed wording of mapped claims.
        if segment.claim_ids:
            allowed = " ".join(claim_wording.get(cid, "") for cid in segment.claim_ids)
            for match in _NUMBER_RE.findall(segment.text):
                if match and match not in allowed:
                    raise GroundedScriptError(
                        "knowledge.script.unmapped_claim",
                        f"segment {segment.segment_id} number {match!r} is not grounded in claim wording",
                    )


def script_from_fact_package(fact_package: FactPackage, *, title: str = "") -> KnowledgeScript:
    """Deterministic grounded script without a text provider."""
    segments: list[NarrationSegment] = []
    if fact_package.claims:
        segments.append(
            NarrationSegment(
                segment_id="seg-hook",
                text=(title or fact_package.topic or "今天我们讲一个 AI 知识点")[:120],
                claim_ids=[fact_package.claims[0].claim_id],
                purpose="hook",
            )
        )
        for index, claim in enumerate(fact_package.claims[:8], start=1):
            wording = (claim.allowed_wording or claim.statement).strip()[:120]
            if not wording:
                continue
            segments.append(
                NarrationSegment(
                    segment_id=f"seg-{index}",
                    text=wording,
                    claim_ids=[claim.claim_id],
                    purpose="explain" if index < len(fact_package.claims) else "summary",
                )
            )
        segments.append(
            NarrationSegment(
                segment_id="seg-action",
                text="如果你在用 AI 做内容，可以把这一点马上用到工作流里。",
                claim_ids=[fact_package.claims[-1].claim_id],
                purpose="action",
            )
        )
    else:
        segments = [
            NarrationSegment(
                segment_id="seg-preview",
                text="以下内容尚未完成事实核验，仅供预览。",
                claim_ids=[],
                purpose="hook",
            )
        ]
    script = KnowledgeScript(title=title or fact_package.topic or "AI 知识短视频", segments=segments)
    if fact_package.claims:
        validate_grounded_script(script, fact_package)
    return script


async def generate_grounded_script(
    provider: Any,
    request: Any,
    fact_package: FactPackage,
    *,
    allow_ungrounded_preview: bool = False,
) -> KnowledgeScript:
    """Generate claim-linked narration; publish mode never invents unmapped numbers."""
    title = str(getattr(request, "keyword", None) or fact_package.topic or "AI 知识短视频")
    publish_profile = str(getattr(request, "publish_profile", "publish") or "publish")

    if not fact_package.claims:
        if publish_profile == "publish" and not allow_ungrounded_preview:
            raise GroundedScriptError(
                "knowledge.script.missing_claims",
                "publish mode requires a fact package with claims",
            )
        return script_from_fact_package(fact_package, title=title)

    # Prefer deterministic packing of allowed wording; optional LLM rewrite later.
    if provider is None:
        return script_from_fact_package(fact_package, title=title)

    payload = {
        "topic": fact_package.topic,
        "audience": getattr(request, "audience", ""),
        "tone": getattr(request, "tone", ""),
        "claims": [claim.model_dump(mode="json") for claim in fact_package.claims],
    }
    prompt = (
        "根据事实包生成中文口播 JSON，字段 title 与 segments。"
        "每个 segment 需要 segment_id,text,claim_ids,purpose。"
        "不得输出未映射 claim 的数字/日期。只返回 JSON。\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    try:
        if hasattr(provider, "generate_text"):
            raw = await provider.generate_text(prompt)
        elif hasattr(provider, "complete"):
            raw = await provider.complete(prompt)
        else:
            return script_from_fact_package(fact_package, title=title)
    except Exception as exc:
        raise GroundedScriptError("provider_unavailable", "text provider failed") from exc

    if isinstance(raw, dict):
        data = raw
    else:
        data = _extract_json_object(str(raw))

    segments_raw = data.get("segments") or []
    segments: list[NarrationSegment] = []
    for index, item in enumerate(segments_raw):
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        purpose = item.get("purpose") or "explain"
        if purpose not in {"hook", "explain", "example", "transition", "summary", "action"}:
            purpose = "explain"
        segments.append(
            NarrationSegment(
                segment_id=str(item.get("segment_id") or f"seg-{index + 1}"),
                text=text[:120],
                claim_ids=[str(cid) for cid in (item.get("claim_ids") or [])],
                purpose=purpose,  # type: ignore[arg-type]
            )
        )
    if not segments:
        return script_from_fact_package(fact_package, title=str(data.get("title") or title))

    script = KnowledgeScript(title=str(data.get("title") or title)[:200], segments=segments)
    validate_grounded_script(script, fact_package)
    return script


def script_to_plain_text(script: KnowledgeScript) -> str:
    return "\n".join(segment.text for segment in script.segments)


__all__ = [
    "GroundedScriptError",
    "KnowledgeScript",
    "NarrationSegment",
    "generate_grounded_script",
    "script_from_fact_package",
    "script_to_plain_text",
    "validate_grounded_script",
]
