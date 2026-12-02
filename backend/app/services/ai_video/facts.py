"""Strict fact packages for knowledge-video grounding."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from ..production.contracts import Domain, FindingSeverity, QualityFinding

_TIME_SENSITIVE = (
    "当前",
    "目前",
    "最新",
    "今天",
    "近日",
    "最近",
    "current",
    "latest",
    "today",
    "recent",
    "now",
)


class FactSource(BaseModel):
    source_id: str
    name: str
    url: str
    retrieved_at: str
    published_at: Optional[str] = None
    reachable: bool
    content_hash: Optional[str] = None
    excerpt: str = ""


class FactClaim(BaseModel):
    claim_id: str
    statement: str
    source_ids: list[str] = Field(min_length=1)
    importance: Literal["supporting", "important", "critical"]
    allowed_wording: str
    scope: str = ""
    uncertainty: str = ""


class FactPackage(BaseModel):
    topic: str
    sources: list[FactSource]
    claims: list[FactClaim]
    created_at: Optional[str] = None
    research_provider: Optional[str] = None

    @model_validator(mode="after")
    def validate_links(self):
        known = {source.source_id for source in self.sources}
        unknown = sorted(
            {
                source_id
                for claim in self.claims
                for source_id in claim.source_ids
                if source_id not in known
            }
        )
        if unknown:
            raise ValueError("unknown source ids: " + ", ".join(unknown))
        return self


def _parse_time(value: str) -> Optional[datetime]:
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _finding(code: str, message: str, *, claim_id: str | None = None) -> QualityFinding:
    return QualityFinding(
        code=code,
        severity=FindingSeverity.BLOCKING,
        domain=Domain.KNOWLEDGE_VIDEO,
        shot_id=claim_id,
        detector="knowledge.fact_package.v1",
        message=message,
        blocks_publish=True,
    )


def validate_fact_package(
    package: FactPackage,
    *,
    now: Optional[datetime] = None,
) -> list[QualityFinding]:
    """Return blocking findings for publish-unsafe fact packages."""
    now = now or datetime.now(timezone.utc)
    findings: list[QualityFinding] = []
    sources = {source.source_id: source for source in package.sources}

    if not package.claims:
        findings.append(_finding("knowledge.claim.missing", "事实包缺少可引用 claims"))

    for claim in package.claims:
        if not (claim.allowed_wording or "").strip():
            findings.append(
                _finding(
                    "knowledge.claim.wording_empty",
                    f"claim {claim.claim_id} 缺少 allowed_wording",
                    claim_id=claim.claim_id,
                )
            )
        if claim.importance in {"important", "critical"}:
            for source_id in claim.source_ids:
                source = sources.get(source_id)
                if source is None:
                    continue
                if not source.reachable:
                    findings.append(
                        _finding(
                            "knowledge.source.unreachable",
                            f"重要 claim {claim.claim_id} 引用不可达来源 {source_id}",
                            claim_id=claim.claim_id,
                        )
                    )
                retrieved = _parse_time(source.retrieved_at)
                text = f"{claim.statement} {claim.allowed_wording}".lower()
                if retrieved is not None and any(token in text for token in _TIME_SENSITIVE):
                    age_days = (now - retrieved).total_seconds() / 86400.0
                    if age_days > 7:
                        findings.append(
                            _finding(
                                "knowledge.source.stale",
                                f"时效性 claim {claim.claim_id} 来源检索超过 7 天",
                                claim_id=claim.claim_id,
                            )
                        )

    # Conflicting critical claims: same scope, contradictory polarity markers.
    critical = [c for c in package.claims if c.importance == "critical"]
    for index, left in enumerate(critical):
        for right in critical[index + 1 :]:
            if left.scope and right.scope and left.scope != right.scope:
                continue
            pair = f"{left.statement}||{right.statement}".lower()
            if ("不支持" in pair and "支持" in pair) or (
                "cannot" in pair and "can " in pair
            ):
                findings.append(
                    _finding(
                        "knowledge.claim.conflict",
                        f"关键 claims 冲突: {left.claim_id} vs {right.claim_id}",
                        claim_id=left.claim_id,
                    )
                )
    return findings


async def persist_fact_package(
    db: Any,
    *,
    task_id: str,
    package: FactPackage,
) -> dict[str, Any]:
    """Ensure knowledge-video job and register immutable fact_package artifact."""
    from ..production.artifacts import ensure_job, register_artifact
    from ..production.contracts import Domain

    findings = validate_fact_package(package)
    job = await ensure_job(db, Domain.KNOWLEDGE_VIDEO.value, f"task:{task_id}")
    payload = package.model_dump(mode="json")
    artifact = await register_artifact(
        db,
        job.id,
        "fact_package",
        f"snapshot://knowledge/fact_package/{task_id}",
        parameters={
            "package": payload,
            "findings": [item.model_dump(mode="json") for item in findings],
        },
        reference_assets=[source.url for source in package.sources if source.url],
        status="accepted" if not findings else "generated",
        make_current=True,
    )
    return {
        "production_job_id": job.id,
        "artifact_id": artifact.id,
        "findings": findings,
        "publishable": not findings,
    }


__all__ = [
    "FactClaim",
    "FactPackage",
    "FactSource",
    "persist_fact_package",
    "validate_fact_package",
]
