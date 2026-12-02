"""Quality-routed comic image generation for one storyboard shot."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Optional

from .quality_loop import ComicLoopResult, run_comic_quality_loop

GenerateImageFn = Callable[[Any, Any], Awaitable[Any]]
EvaluateImageFn = Callable[[Any, Any], Awaitable[Any]]


async def run_comic_image_quality_for_shot(
    *,
    package: Any,
    generate_image: GenerateImageFn,
    evaluate_image: EvaluateImageFn,
    adopt: Optional[Callable[[Any], Awaitable[Any]]] = None,
    enqueue_review: Optional[Callable[..., Awaitable[Any]]] = None,
    initial_seed: int = 0,
    initial_config_id: Optional[int] = 1,
    db: Any = None,
) -> dict[str, Any]:
    """Run the shared comic quality loop for a single image shot.

    Returns a stage-friendly summary with accepted/review counters and per-item
    artifact version history. Rejected URLs are never exposed as image_url.
    """

    result: ComicLoopResult = await run_comic_quality_loop(
        SimpleNamespace(
            package=package,
            generate=generate_image,
            evaluate=evaluate_image,
            adopt=adopt,
            enqueue_review=enqueue_review,
            resume_from="images",
            kind="shot_image",
            initial_seed=initial_seed,
            initial_config_id=initial_config_id,
            db=db,
        )
    )

    content_attempts = 0
    for attempt in result.attempts:
        if attempt.action in {"repair_prompt", "switch_premium", "accept", "review"}:
            # Count generations that consumed a content decision slot.
            content_attempts = max(content_attempts, attempt.content_attempt)
    # Generations equal artifact count for content path.
    content_attempts = max(content_attempts, len(result.artifact_version_ids))

    item: dict[str, Any] = {
        "shot_id": getattr(package, "shot_id", None),
        "shot_number": getattr(package, "shot_number", None),
        "content_attempts": content_attempts,
        "artifact_version_ids": list(result.artifact_version_ids),
        "attempts": [
            {
                "action": a.action,
                "reason": a.reason,
                "score": a.score,
                "content_attempt": a.content_attempt,
                "artifact_id": a.artifact_id,
            }
            for a in result.attempts
        ],
        "total_cost": result.total_cost,
    }

    if result.accepted and result.accepted_artifact is not None:
        url = (
            getattr(result.accepted_artifact, "url", None)
            or getattr(result.accepted_artifact, "path", None)
        )
        item["status"] = "image_ready"
        item["image_url"] = url
        item["accepted_artifact_id"] = getattr(result.accepted_artifact, "id", None)
    else:
        item["status"] = "quality_review"
        item["image_url"] = None
        item["review_item_id"] = getattr(result.review_item, "id", None)

    return {
        "accepted": 1 if result.accepted else 0,
        "review_required": 0 if result.accepted else 1,
        "retrying": 0,
        "average_cost": result.total_cost,
        "items": [item],
        "accepted_artifact": result.accepted_artifact,
        "review_item": result.review_item,
        "loop": result,
    }


__all__ = ["run_comic_image_quality_for_shot"]
