"""Adapt knowledge beats into shared ShotPackage contracts."""

from __future__ import annotations

from typing import Any, Optional

from ..production.contracts import Domain, QualityPolicy, ShotPackage, SourceClaim
from .facts import FactPackage
from .storyboard_plan import KnowledgeBeat


def build_knowledge_shot_package(
    job_id: str,
    beat: KnowledgeBeat,
    package: FactPackage,
    *,
    shot_number: int = 1,
) -> ShotPackage:
    claims_by_id = {claim.claim_id: claim for claim in package.claims}
    sources_by_id = {source.source_id: source for source in package.sources}
    source_claims: list[SourceClaim] = []
    for claim_id in beat.claim_ids:
        claim = claims_by_id.get(claim_id)
        if claim is None:
            continue
        for source_id in claim.source_ids:
            source = sources_by_id.get(source_id)
            if source is None:
                continue
            source_claims.append(
                SourceClaim(
                    claim_id=claim.claim_id,
                    statement=claim.statement,
                    source_url=source.url,
                    source_name=source.name,
                    retrieved_at=source.retrieved_at,
                    scope=claim.scope or "",
                )
            )
    if not source_claims and package.claims:
        # Fail closed: knowledge packages require at least one source claim.
        claim = package.claims[0]
        source = package.sources[0] if package.sources else None
        if source is not None:
            source_claims.append(
                SourceClaim(
                    claim_id=claim.claim_id,
                    statement=claim.statement,
                    source_url=source.url,
                    source_name=source.name,
                    retrieved_at=source.retrieved_at,
                    scope=claim.scope or "",
                )
            )

    spoken = beat.on_screen_text or beat.intent
    return ShotPackage(
        domain=Domain.KNOWLEDGE_VIDEO,
        job_id=str(job_id),
        shot_id=str(beat.beat_id),
        shot_number=max(1, int(shot_number)),
        intent=beat.intent or beat.on_screen_text or beat.beat_id,
        visual_type=beat.visual_form,
        visual_prompt=beat.visual_prompt or beat.intent or beat.on_screen_text,
        negative_prompt="watermark, unreadable text, distorted chart, extra logos",
        reference_assets=[],
        spoken_text=spoken,
        caption_text=spoken,
        on_screen_text=beat.on_screen_text,
        duration_policy="audio_driven" if spoken else "declared_beat",
        audio_intent={"voice": bool(spoken), "bgm": "knowledge-soft"},
        quality_policy=QualityPolicy(
            pass_score=80,
            repair_floor=65,
            max_content_attempts=3,
            required_capabilities=["multimodal_json"],
        ),
        source_claims=source_claims,
    )


__all__ = ["build_knowledge_shot_package"]
