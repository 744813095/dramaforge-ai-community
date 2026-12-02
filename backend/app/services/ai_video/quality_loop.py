"""Knowledge-video per-shot quality loop (shared comic loop + domain helpers)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Optional

from ..comic.quality_loop import ComicLoopResult, run_comic_quality_loop


async def run_knowledge_quality_loop(context: Any) -> ComicLoopResult:
    """Run shared quality loop for knowledge visuals.

    Context may include generate/evaluate/adopt/enqueue_review/db like comic.
    resume_from defaults to ``visuals``.
    """
    if getattr(context, "resume_from", None) is None:
        try:
            context.resume_from = "visuals"
        except Exception:
            context = SimpleNamespace(
                **{
                    **(
                        context.__dict__
                        if hasattr(context, "__dict__")
                        else {
                            "package": getattr(context, "package", None),
                            "generate": getattr(context, "generate", None),
                            "evaluate": getattr(context, "evaluate", None),
                            "adopt": getattr(context, "adopt", None),
                            "enqueue_review": getattr(context, "enqueue_review", None),
                            "db": getattr(context, "db", None),
                        }
                    ),
                    "resume_from": "visuals",
                }
            )
    return await run_comic_quality_loop(context)


async def run_shot_visual_quality_loop(
    *,
    package: Any,
    generate,
    evaluate,
    adopt=None,
    enqueue_review=None,
    db=None,
    initial_seed: int = 0,
) -> ComicLoopResult:
    return await run_knowledge_quality_loop(
        SimpleNamespace(
            package=package,
            generate=generate,
            evaluate=evaluate,
            adopt=adopt,
            enqueue_review=enqueue_review,
            db=db,
            resume_from="visuals",
            initial_seed=initial_seed,
        )
    )


__all__ = [
    "run_knowledge_quality_loop",
    "run_shot_visual_quality_loop",
]
