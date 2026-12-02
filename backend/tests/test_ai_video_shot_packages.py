from app.services.ai_video.facts import FactClaim, FactPackage, FactSource
from app.services.ai_video.shot_packages import build_knowledge_shot_package
from app.services.ai_video.storyboard_plan import KnowledgeBeat


def test_knowledge_shot_package_requires_source_claims():
    package = FactPackage(
        topic="ctx",
        sources=[
            FactSource(
                source_id="s1",
                name="docs",
                url="https://example.test/docs",
                retrieved_at="2026-07-16T00:00:00Z",
                reachable=True,
            )
        ],
        claims=[
            FactClaim(
                claim_id="c1",
                statement="supports long context",
                source_ids=["s1"],
                importance="important",
                allowed_wording="支持长上下文",
            )
        ],
    )
    beat = KnowledgeBeat(
        beat_id="b1",
        claim_ids=["c1"],
        visual_form="slide",
        duration_seconds=4,
        on_screen_text="支持长上下文",
        visual_prompt="slide about context",
        intent="explain context",
    )
    shot = build_knowledge_shot_package("job-k", beat, package, shot_number=1)
    assert shot.domain.value == "knowledge_video"
    assert shot.source_claims
    assert shot.source_claims[0].claim_id == "c1"
    assert shot.duration_policy == "audio_driven"
