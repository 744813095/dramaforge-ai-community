"""Claim-linked narration generation for knowledge videos."""

from __future__ import annotations

from typing import Any

from .facts import FactPackage


def generate_claim_linked_narration(package: FactPackage, *, max_claims: int = 6) -> dict[str, Any]:
    """Produce host narration lines bound to claim IDs (no ungrounded copy)."""
    lines: list[dict[str, str]] = []
    for claim in (package.claims or [])[:max_claims]:
        wording = (claim.allowed_wording or claim.statement or "").strip()
        if not wording:
            continue
        lines.append(
            {
                "claim_id": claim.claim_id,
                "text": wording,
                "importance": claim.importance,
            }
        )
    narration = " ".join(item["text"] for item in lines).strip()
    return {
        "narration": narration,
        "lines": lines,
        "grounded": bool(lines),
        "ungrounded": False,
    }


__all__ = ["generate_claim_linked_narration"]
