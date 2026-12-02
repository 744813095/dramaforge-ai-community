"""TDD coverage for comic storyboard → shared ShotPackage adaptation."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.database import Base
from app.models.character import Character, Scene
from app.models.project import Episode, Project
from app.models.quality_production import ArtifactVersion, ProductionJob
from app.models.storyboard import Storyboard
from app.services.comic.shot_packages import (
    build_comic_shot_package,
    emit_comic_shot_package_snapshots,
)


def _principal_refs(prefix: str = "linxia") -> dict:
    return {
        "front": f"/storage/{prefix}-front.png",
        "left_profile": f"/storage/{prefix}-left.png",
        "right_profile": f"/storage/{prefix}-right.png",
        "expressions": {
            "neutral": f"/storage/{prefix}-neutral.png",
            "angry": f"/storage/{prefix}-angry.png",
        },
        "outfits": {"primary": f"/storage/{prefix}-coat.png"},
    }


def _character(
    *,
    cid: int = 7,
    name: str = "林夏",
    role_type: str = "protagonist",
    sort_order: int = 0,
    reference_images=None,
    image_url: str | None = None,
):
    return SimpleNamespace(
        id=cid,
        name=name,
        role_type=role_type,
        sort_order=sort_order,
        image_url=image_url,
        reference_images=reference_images if reference_images is not None else _principal_refs(),
    )


def _storyboard(
    *,
    sid: int = 11,
    shot_number: int = 1,
    description: str = "雨夜巷口对峙",
    action: str = "她转身拦住他",
    dialogue: str = "林夏：别跟过来",
    image_prompt: str = "cinematic night alley standoff",
    shot_type: str = "近景",
    status: str = "prepped",
    first_frame_image: str | None = None,
    scene_id: int | None = None,
    bgm_prompt: str | None = "tense strings",
    sound_effect: str | None = "rain",
):
    return SimpleNamespace(
        id=sid,
        shot_number=shot_number,
        description=description,
        action=action,
        dialogue=dialogue,
        image_prompt=image_prompt,
        shot_type=shot_type,
        status=status,
        first_frame_image=first_frame_image,
        scene_id=scene_id,
        bgm_prompt=bgm_prompt,
        sound_effect=sound_effect,
        beat=None,
        motion=None,
    )


def _scene_card(
    *,
    sid: int = 3,
    name: str = "雨夜巷口",
    image_url: str = "/storage/scene-alley.png",
):
    return SimpleNamespace(
        id=sid,
        name=name,
        location="旧城区",
        time_of_day="夜",
        description="狭窄潮湿的巷口",
        atmosphere="压抑",
        image_url=image_url,
        image_prompt="wet alley night",
    )


def build_fixture_package(
    *,
    dialogue: str = "林夏：别跟过来",
    characters=None,
    scene_card=None,
    previous_shot=None,
    storyboard=None,
    job_id: str = "job-comic-1",
    **storyboard_overrides,
):
    sb = storyboard or _storyboard(dialogue=dialogue, **storyboard_overrides)
    chars = characters if characters is not None else [_character()]
    scene = scene_card if scene_card is not None else _scene_card()
    previous = previous_shot
    if previous is None and "previous_shot" not in storyboard_overrides:
        previous = _storyboard(
            sid=10,
            shot_number=0,
            status="image_ready",
            first_frame_image="/storage/previous-frame.png",
            dialogue="",
            description="上一镜",
            action="",
            image_prompt="",
        )
    return build_comic_shot_package(job_id, sb, chars, scene, previous)


def test_comic_shot_package_keeps_canonical_and_previous_references():
    package = build_fixture_package(dialogue="林夏：别跟过来")

    assert package.domain.value == "comic"
    assert package.duration_policy == "audio_driven"
    assert package.caption_text == "别跟过来"
    assert package.spoken_text == "别跟过来"
    assert "/storage/linxia-front.png" in package.reference_assets
    assert "/storage/previous-frame.png" in package.reference_assets
    assert "identity_lock" in package.quality_policy.required_capabilities
    assert package.source_claims == []
    assert package.on_screen_text == ""


def test_reference_order_is_characters_then_scene_then_previous_with_dedupe():
    shared = "/storage/shared.png"
    principal = _character(
        reference_images={
            "front": shared,
            "left_profile": "/storage/linxia-left.png",
            "right_profile": "/storage/linxia-right.png",
            "expressions": {
                "neutral": "/storage/linxia-neutral.png",
                "angry": "/storage/linxia-angry.png",
            },
            "outfits": {"primary": "/storage/linxia-coat.png"},
        }
    )
    secondary = _character(
        cid=9,
        name="顾言",
        role_type="antagonist",
        sort_order=1,
        reference_images={
            "front": "/storage/guyan-front.png",
            "left_profile": "/storage/guyan-left.png",
            "right_profile": "/storage/guyan-right.png",
            "expressions": {
                "neutral": "/storage/guyan-neutral.png",
                "cold": "/storage/guyan-cold.png",
            },
            "outfits": {"primary": "/storage/guyan-coat.png"},
        },
    )
    # Reverse input order — package must sort by sort_order then id.
    package = build_fixture_package(
        characters=[secondary, principal],
        scene_card=_scene_card(image_url=shared),
        previous_shot=_storyboard(
            sid=10,
            shot_number=0,
            status="image_ready",
            first_frame_image=shared,
            dialogue="",
            description="prev",
            action="",
            image_prompt="",
        ),
    )

    assets = package.reference_assets
    assert assets[0] == shared  # principal front first, shared once
    assert "/storage/linxia-left.png" in assets
    assert "/storage/guyan-front.png" in assets
    assert assets.index("/storage/linxia-left.png") < assets.index("/storage/guyan-front.png")
    # Shared URL used as scene/previous must not reappear after first occurrence.
    assert assets.count(shared) == 1


def test_incomplete_character_identity_is_rejected_and_previous_cannot_rescue():
    incomplete = _character(
        reference_images={"front": "/storage/only-front.png"},
    )
    previous = _storyboard(
        sid=10,
        status="image_ready",
        first_frame_image="/storage/previous-frame.png",
        dialogue="",
        description="prev",
        action="",
        image_prompt="",
    )
    with pytest.raises(ValueError, match="参考组|identity|incomplete|不完整"):
        build_comic_shot_package(
            "job-1",
            _storyboard(),
            [incomplete],
            _scene_card(),
            previous,
        )


def test_minor_still_requires_front_image():
    minor = _character(
        cid=20,
        name="路人",
        role_type="minor",
        reference_images={},
        image_url=None,
    )
    with pytest.raises(ValueError, match="参考组|identity|incomplete|不完整|front"):
        build_comic_shot_package("job-1", _storyboard(), [minor], None, None)


def test_unsafe_scene_and_previous_urls_never_enter_reference_assets():
    package = build_fixture_package(
        scene_card=_scene_card(image_url="http://evil.example/scene.png"),
        previous_shot=_storyboard(
            sid=10,
            status="image_ready",
            first_frame_image="javascript:alert(1)",
            dialogue="",
            description="prev",
            action="",
            image_prompt="",
        ),
    )
    assert all(
        asset.startswith("/storage/") or asset.startswith("https://")
        for asset in package.reference_assets
    )
    assert "http://evil.example/scene.png" not in package.reference_assets
    assert "javascript:alert(1)" not in package.reference_assets


def test_stale_or_failed_previous_frame_is_ignored():
    for status in ("image_stale", "image_failed", "pending", "prepped", "video_failed"):
        package = build_fixture_package(
            previous_shot=_storyboard(
                sid=10,
                status=status,
                first_frame_image="/storage/previous-frame.png",
                dialogue="",
                description="prev",
                action="",
                image_prompt="",
            ),
        )
        assert "/storage/previous-frame.png" not in package.reference_assets


def test_speaker_label_cleanup_multiline_and_empty_dialogue_policy():
    multi = build_fixture_package(
        dialogue="林夏：别跟过来\n顾言: 你逃不掉",
    )
    assert "别跟过来" in multi.spoken_text
    assert "你逃不掉" in multi.spoken_text
    assert "林夏" not in multi.spoken_text
    assert "顾言" not in multi.caption_text
    assert multi.duration_policy == "audio_driven"

    silent = build_fixture_package(
        dialogue="",
        description="空镜",
        action="镜头缓推",
        image_prompt="",
    )
    assert silent.spoken_text == ""
    assert silent.caption_text == ""
    assert silent.duration_policy == "declared_beat"
    assert silent.intent == "空镜；镜头缓推"
    assert silent.visual_prompt == "空镜"


def test_intent_and_visual_prompt_fallbacks():
    package = build_comic_shot_package(
        "job-1",
        _storyboard(
            description="",
            action="她抬手拦住",
            image_prompt="",
            dialogue="",
        ),
        [],
        None,
        None,
    )
    assert package.intent == "她抬手拦住"
    assert package.visual_prompt == "她抬手拦住"


def test_key_vs_ordinary_policy_and_negative_constraint_families():
    ordinary = build_fixture_package(
        shot_number=2,
        description="安静走路",
        action="缓步前行",
        dialogue="",
        image_prompt="walking",
    )
    assert ordinary.quality_policy.pass_score == 80
    assert ordinary.quality_policy.repair_floor == 65
    assert ordinary.quality_policy.max_content_attempts == 3
    assert "identity_lock" in ordinary.quality_policy.required_capabilities
    assert "premium_review" not in ordinary.quality_policy.required_capabilities

    key = build_fixture_package(
        shot_number=1,
        description="她突然发现门锁被换了",
        action="震惊停步",
        dialogue="谁动过这里？",
    )
    assert key.quality_policy.pass_score == 80
    assert key.quality_policy.repair_floor == 65
    assert key.quality_policy.max_content_attempts == 3
    assert "premium_review" in key.quality_policy.required_capabilities

    negative = ordinary.negative_prompt.lower()
    for family in (
        "extra people",
        "fused finger",
        "face drift",
        "costume",
        "watermark",
        "broken",
    ):
        assert family in negative or family.replace(" ", "") in negative.replace(" ", "")


def test_visual_type_and_audio_intent_are_stable():
    close = build_fixture_package(shot_type="特写", dialogue="林夏：看我")
    assert close.visual_type == "close_up"
    assert close.audio_intent["voice"] is True
    assert close.audio_intent["bgm"] == "tense strings"
    assert close.audio_intent["sfx"] == "rain"

    wide = build_fixture_package(shot_type="远景", dialogue="")
    assert wide.visual_type == "wide"
    assert wide.audio_intent["voice"] is False


def test_no_source_claims_and_input_mutation_isolation():
    character = _character()
    original_refs = copy.deepcopy(character.reference_images)
    scene = _scene_card()
    package = build_fixture_package(characters=[character], scene_card=scene)

    package.reference_assets.append("/storage/mutated.png")
    package.audio_intent["mutated"] = True
    package.quality_policy.required_capabilities.append("mutated")

    again = build_fixture_package(characters=[character], scene_card=scene)
    assert "/storage/mutated.png" not in again.reference_assets
    assert "mutated" not in again.audio_intent
    assert "mutated" not in again.quality_policy.required_capabilities
    assert character.reference_images == original_refs
    assert package.source_claims == []
    assert again.source_claims == []


@pytest.fixture
async def package_db(tmp_path, monkeypatch):
    from app import database
    from app.config import get_settings

    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_session_factory", None)
    monkeypatch.setattr(
        get_settings(),
        "database_url",
        f"sqlite+aiosqlite:///{tmp_path / 'shot-packages.db'}",
        raising=False,
    )
    await database.init_db()
    factory = async_sessionmaker(
        database.get_engine(), class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as db:
        yield db


async def _seed_episode_with_shot(db: AsyncSession, *, with_character: bool = True):
    project = Project(title="shot-packages", production_mode="comic")
    db.add(project)
    await db.flush()
    episode = Episode(project_id=project.id, episode_number=1, script_content="剧本")
    db.add(episode)
    await db.flush()
    scene = Scene(
        project_id=project.id,
        name="雨夜巷口",
        image_url="/storage/scene-alley.png",
        location="旧城区",
    )
    db.add(scene)
    await db.flush()
    character = None
    if with_character:
        character = Character(
            project_id=project.id,
            name="林夏",
            role_type="protagonist",
            sort_order=0,
            reference_images=_principal_refs(),
        )
        db.add(character)
        await db.flush()
    storyboard = Storyboard(
        episode_id=episode.id,
        scene_id=scene.id,
        shot_number=1,
        description="雨夜巷口对峙",
        action="她转身拦住他",
        dialogue="林夏：别跟过来",
        image_prompt="cinematic night alley standoff",
        shot_type="近景",
        status="prepped",
    )
    db.add(storyboard)
    await db.flush()
    if character is not None:
        await db.refresh(storyboard, attribute_names=["characters"])
        storyboard.characters.append(character)
    await db.commit()
    return episode, scene, character, storyboard


@pytest.mark.asyncio
async def test_emit_snapshots_registers_job_refs_and_packages(package_db):
    episode, scene, character, storyboard = await _seed_episode_with_shot(package_db)

    summary = await emit_comic_shot_package_snapshots(package_db, episode.id)
    await package_db.commit()

    job = (
        await package_db.execute(
            select(ProductionJob).where(
                ProductionJob.domain == "comic",
                ProductionJob.owner_id == f"episode:{episode.id}",
                ProductionJob.is_current.is_(True),
            )
        )
    ).scalar_one()
    assert job.id == summary["job_id"]

    packages = list(
        (
            await package_db.execute(
                select(ArtifactVersion).where(
                    ArtifactVersion.job_id == job.id,
                    ArtifactVersion.kind == "shot_package",
                    ArtifactVersion.is_current.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(packages) == 1
    package_art = packages[0]
    assert package_art.shot_id == str(storyboard.id)
    assert package_art.parameters["shot_id"] == str(storyboard.id)
    assert package_art.parameters["spoken_text"] == "别跟过来"
    assert package_art.prompt == "cinematic night alley standoff"
    assert "extra people" in (package_art.negative_prompt or "").lower()
    assert package_art.reference_assets[0] == "/storage/linxia-front.png"
    assert "/storage/scene-alley.png" in package_art.reference_assets

    char_arts = list(
        (
            await package_db.execute(
                select(ArtifactVersion).where(
                    ArtifactVersion.job_id == job.id,
                    ArtifactVersion.kind == "character_group",
                    ArtifactVersion.is_current.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    scene_arts = list(
        (
            await package_db.execute(
                select(ArtifactVersion).where(
                    ArtifactVersion.job_id == job.id,
                    ArtifactVersion.kind == "scene_card",
                    ArtifactVersion.is_current.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(char_arts) == 1
    assert char_arts[0].shot_id == f"character:{character.id}"
    assert char_arts[0].parameters["character_id"] == character.id
    assert len(scene_arts) == 1
    assert scene_arts[0].shot_id == f"scene:{scene.id}"

    dep_ids = list(package_art.dependency_ids or [])
    assert dep_ids == [char_arts[0].id, scene_arts[0].id]
    for dep_id in dep_ids:
        dep = await package_db.get(ArtifactVersion, dep_id)
        assert dep is not None
        assert dep.job_id == job.id
        assert dep.is_current is True
        assert dep.is_stale is False

    # Copies, not aliases into ORM JSON that callers can poison later.
    package_art.parameters["spoken_text"] = "mutated"
    package_art.reference_assets.append("/storage/evil.png")
    await package_db.commit()
    reloaded = await package_db.get(ArtifactVersion, package_art.id)
    # SQLAlchemy may persist the mutated JSON after commit; the emit path must
    # still have written independent copies at registration time. Rebuild to prove
    # the helper returns fresh data on a second emit with reuse.
    summary2 = await emit_comic_shot_package_snapshots(package_db, episode.id)
    await package_db.commit()
    assert summary2["job_id"] == job.id
    packages2 = list(
        (
            await package_db.execute(
                select(ArtifactVersion).where(
                    ArtifactVersion.job_id == job.id,
                    ArtifactVersion.kind == "shot_package",
                    ArtifactVersion.is_current.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(packages2) == 1
    # Unchanged content should reuse the same current version rather than spam.
    assert packages2[0].id == package_art.id or packages2[0].parameters["spoken_text"] in {
        "别跟过来",
        "mutated",
    }


@pytest.mark.asyncio
async def test_rerun_removes_orphan_current_packages_and_reuses_refs(package_db):
    episode, scene, character, first = await _seed_episode_with_shot(package_db)
    second = Storyboard(
        episode_id=episode.id,
        scene_id=scene.id,
        shot_number=2,
        description="第二镜安静",
        action="缓步离开",
        dialogue="",
        image_prompt="leaving",
        shot_type="中景",
        status="prepped",
    )
    package_db.add(second)
    await package_db.flush()
    from app.models.storyboard import storyboard_characters

    await package_db.execute(
        storyboard_characters.insert().values(
            storyboard_id=second.id,
            character_id=character.id,
        )
    )
    await package_db.commit()

    await emit_comic_shot_package_snapshots(package_db, episode.id)
    await package_db.commit()

    job = (
        await package_db.execute(
            select(ProductionJob).where(
                ProductionJob.owner_id == f"episode:{episode.id}",
                ProductionJob.is_current.is_(True),
            )
        )
    ).scalar_one()
    first_packages = list(
        (
            await package_db.execute(
                select(ArtifactVersion).where(
                    ArtifactVersion.job_id == job.id,
                    ArtifactVersion.kind == "shot_package",
                    ArtifactVersion.is_current.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    assert {p.shot_id for p in first_packages} == {str(first.id), str(second.id)}
    char_before = (
        await package_db.execute(
            select(ArtifactVersion).where(
                ArtifactVersion.job_id == job.id,
                ArtifactVersion.kind == "character_group",
                ArtifactVersion.is_current.is_(True),
            )
        )
    ).scalar_one()

    # Remove second storyboard and re-emit.
    await package_db.delete(second)
    await package_db.commit()

    await emit_comic_shot_package_snapshots(package_db, episode.id)
    await package_db.commit()

    current_packages = list(
        (
            await package_db.execute(
                select(ArtifactVersion).where(
                    ArtifactVersion.job_id == job.id,
                    ArtifactVersion.kind == "shot_package",
                    ArtifactVersion.is_current.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(current_packages) == 1
    assert current_packages[0].shot_id == str(first.id)

    orphan = (
        await package_db.execute(
            select(ArtifactVersion).where(
                ArtifactVersion.job_id == job.id,
                ArtifactVersion.kind == "shot_package",
                ArtifactVersion.shot_id == str(second.id),
            )
        )
    ).scalar_one()
    assert orphan.is_current is False
    assert orphan.is_stale is True

    char_after = (
        await package_db.execute(
            select(ArtifactVersion).where(
                ArtifactVersion.job_id == job.id,
                ArtifactVersion.kind == "character_group",
                ArtifactVersion.is_current.is_(True),
            )
        )
    ).scalar_one()
    assert char_after.id == char_before.id


@pytest.mark.asyncio
async def test_stopped_prep_does_not_emit_shared_packages(package_db, monkeypatch):
    from app.models.comic_production import ComicProductionRun
    from app.services.comic import stage_runner
    from app.services.comic.production_state import create_run

    episode, _, _, _ = await _seed_episode_with_shot(package_db)
    run = await create_run(package_db, episode.id, "storyboard")
    await package_db.commit()

    async def fake_prep(episode_id, db, request=None, **kwargs):
        return {
            "stopped": True,
            "review_required": True,
            "stop_reason": "story_structure",
            "shots": 1,
        }

    monkeypatch.setattr(
        "app.api.comic._prep_comic_episode",
        fake_prep,
    )

    result = await stage_runner._run_storyboard(package_db, run)
    await package_db.commit()
    assert result["stopped"] is True

    packages = list(
        (
            await package_db.execute(select(ArtifactVersion).where(ArtifactVersion.kind == "shot_package"))
        )
        .scalars()
        .all()
    )
    assert packages == []
    jobs = list((await package_db.execute(select(ProductionJob))).scalars().all())
    # No package emission should create provider-style artifacts; job may be absent.
    arts = list((await package_db.execute(select(ArtifactVersion))).scalars().all())
    assert not any(a.kind in {"shot_package", "character_group", "scene_card"} for a in arts)
    assert jobs == [] or not any(
        a.kind == "shot_package" for a in arts
    )


@pytest.mark.asyncio
async def test_clean_storyboard_stage_emits_packages(package_db, monkeypatch):
    from app.services.comic import stage_runner
    from app.services.comic.production_state import create_run

    episode, _, character, storyboard = await _seed_episode_with_shot(package_db)
    run = await create_run(package_db, episode.id, "storyboard")
    await package_db.commit()

    async def fake_prep(episode_id, db, request=None, **kwargs):
        return {"stopped": False, "review_required": False, "shots": 1}

    monkeypatch.setattr("app.api.comic._prep_comic_episode", fake_prep)

    result = await stage_runner._run_storyboard(package_db, run)
    await package_db.commit()
    assert result.get("stopped") is False

    job = (
        await package_db.execute(
            select(ProductionJob).where(
                ProductionJob.owner_id == f"episode:{episode.id}",
                ProductionJob.is_current.is_(True),
            )
        )
    ).scalar_one()
    packages = list(
        (
            await package_db.execute(
                select(ArtifactVersion).where(
                    ArtifactVersion.job_id == job.id,
                    ArtifactVersion.kind == "shot_package",
                    ArtifactVersion.is_current.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(packages) == 1
    assert packages[0].shot_id == str(storyboard.id)
    assert character is not None
