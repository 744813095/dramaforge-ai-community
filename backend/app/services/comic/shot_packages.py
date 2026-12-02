"""Adapt comic storyboards into shared ShotPackage contracts and snapshots.

Field mapping
-------------
- ``intent``: non-empty ``description`` and ``action`` joined with ``；``.
- ``visual_prompt``: ``image_prompt`` then ``description`` then ``action``.
- ``visual_type``: stable token from Chinese/English shot type labels
  (``特写``→``close_up``, ``近景``→``medium_close``, ``中景``→``medium``,
  ``全景``→``full``, ``远景``→``wide``; unknown → ``medium``).
- ``spoken_text`` / ``caption_text``: dialogue with leading speaker labels
  (``Name：`` / ``Name:``) stripped per line.
- ``duration_policy``: ``audio_driven`` when cleaned spoken text is non-empty,
  otherwise ``declared_beat``.
- ``audio_intent``: ``{voice, bgm, sfx, dialogue}`` derived from cleaned speech
  and storyboard BGM/SFX fields.
- ``quality_policy``: shared thresholds 80 / 65 / 3 attempts; character shots
  require ``identity_lock``; key shots (``classify_key_shot``) also require
  ``premium_review``.
- ``reference_assets``: each involved character's canonical ``ordered_urls``
  (via Task 1 ``build_reference_group``), then scene-card image, then previous
  accepted frame. Deterministic character order, first-occurrence de-dupe.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from ...models.character import Character, Scene
from ...models.project import Episode
from ...models.quality_production import ArtifactVersion
from ...models.storyboard import Storyboard
from ..production.artifacts import ensure_job, register_artifact
from ..production.contracts import Domain, QualityPolicy, ShotPackage
from .reference_group import build_reference_group, normalize_reference_url
from .story_quality import classify_key_shot


_SPEAKER_LABEL = re.compile(
    r"^[㐀-䶿一-鿿A-Za-z0-9_·•．.\-]{1,24}\s*[：:]\s*"
)

_VISUAL_TYPE_MAP = {
    "特写": "close_up",
    "近景": "medium_close",
    "中景": "medium",
    "全景": "full",
    "远景": "wide",
    "close_up": "close_up",
    "closeup": "close_up",
    "medium_close": "medium_close",
    "medium": "medium",
    "full": "full",
    "wide": "wide",
    "long": "wide",
}

_ACCEPTED_IMAGE_STATUSES = frozenset(
    {
        "image_ready",
        "video_ready",
        "audio_ready",
        "composed",
        "done",
    }
)

_NEGATIVE_PROMPT = (
    "extra people, additional person, crowd, unwanted characters, "
    "fused fingers, fused limbs, extra fingers, deformed hands, "
    "face drift, identity change, face inconsistency, "
    "costume change, outfit change, clothing mismatch, "
    "readable text, watermark, logo, subtitle overlay, "
    "broken props, deformed objects, melted items, "
    "low quality, blurry, disfigured"
)

_SNAPSHOT_PATH_PREFIX = "snapshot://comic"


def clean_spoken_text(dialogue: Any) -> str:
    """Strip speaker labels and stage directions using shared media helper."""
    if not isinstance(dialogue, str):
        return ""
    from ..media.dialogue import strip_dialogue_noise

    lines: list[str] = []
    for raw_line in dialogue.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            if lines:
                lines.append("")
            continue
        # First drop speaker label, then shared noise (parentheticals/quotes).
        without_speaker = _SPEAKER_LABEL.sub("", stripped).strip()
        cleaned = strip_dialogue_noise(without_speaker)
        if cleaned:
            lines.append(cleaned)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines).strip()


def clean_caption_text(dialogue: Any) -> str:
    """Captions use the same speaker-label cleanup as spoken text."""
    return clean_spoken_text(dialogue)

def _text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()


def _visual_type(storyboard: Any) -> str:
    original = _text(getattr(storyboard, "shot_type", None))
    if not original:
        return "medium"
    if original in _VISUAL_TYPE_MAP:
        return _VISUAL_TYPE_MAP[original]
    normalized = original.lower().replace(" ", "_").replace("-", "_")
    return _VISUAL_TYPE_MAP.get(normalized, "medium")


def _audio_intent(storyboard: Any, spoken: str) -> dict[str, Any]:
    return {
        "voice": bool(spoken),
        "dialogue": spoken,
        "bgm": _text(getattr(storyboard, "bgm_prompt", None)),
        "sfx": _text(getattr(storyboard, "sound_effect", None)),
    }


def _sort_characters(characters: Iterable[Any]) -> list[Any]:
    items = list(characters or [])
    return sorted(
        items,
        key=lambda item: (
            int(getattr(item, "sort_order", 0) or 0),
            int(getattr(item, "id", 0) or 0),
        ),
    )


def _safe_url(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return normalize_reference_url(value)
    except ValueError:
        return None


def _accepted_previous_frame(previous_shot: Any) -> Optional[str]:
    if previous_shot is None:
        return None
    status = _text(getattr(previous_shot, "status", None))
    if status not in _ACCEPTED_IMAGE_STATUSES:
        return None
    return _safe_url(getattr(previous_shot, "first_frame_image", None))


def _build_reference_assets(
    characters: list[Any],
    scene_card: Any,
    previous_shot: Any,
) -> list[str]:
    assets: list[str] = []
    for character in _sort_characters(characters):
        group = build_reference_group(character)
        if not group.ready:
            name = group.character_name or str(group.character_id)
            missing = "、".join(group.missing) or "unknown"
            raise ValueError(
                f"角色「{name}」参考组不完整，无法构建 ShotPackage（缺少: {missing}）"
            )
        assets.extend(list(group.ordered_urls))

    if scene_card is not None:
        scene_url = _safe_url(getattr(scene_card, "image_url", None))
        if scene_url:
            assets.append(scene_url)

    previous_url = _accepted_previous_frame(previous_shot)
    if previous_url:
        assets.append(previous_url)

    # De-dupe while preserving first occurrence.
    return list(dict.fromkeys(assets))


def _quality_policy(
    storyboard: Any,
    characters: list[Any],
    *,
    position: int,
    total: int,
) -> QualityPolicy:
    capabilities: list[str] = []
    if characters:
        capabilities.append("identity_lock")
    decision = classify_key_shot(storyboard, position, total)
    if decision.is_key and "premium_review" not in capabilities:
        capabilities.append("premium_review")
    return QualityPolicy(
        pass_score=80,
        repair_floor=65,
        max_content_attempts=3,
        required_capabilities=list(capabilities),
        blocking_codes=[],
    )


def build_comic_shot_package(
    job_id: str,
    storyboard: Any,
    characters: Any,
    scene_card: Any,
    previous_shot: Any,
    *,
    position: Optional[int] = None,
    total: Optional[int] = None,
) -> ShotPackage:
    """Build an isolated ShotPackage for one comic storyboard."""
    character_list = list(characters or [])
    spoken = clean_spoken_text(getattr(storyboard, "dialogue", None))
    caption = clean_caption_text(getattr(storyboard, "dialogue", None))
    description = _text(getattr(storyboard, "description", None))
    action = _text(getattr(storyboard, "action", None))
    image_prompt = _text(getattr(storyboard, "image_prompt", None))
    intent_parts = [part for part in (description, action) if part]
    intent = "；".join(intent_parts)
    if not intent:
        # ShotPackage requires non-empty intent; fall back to any available text.
        intent = image_prompt or spoken or f"shot {getattr(storyboard, 'shot_number', 1)}"
    visual_prompt = image_prompt or description or action
    if not visual_prompt:
        visual_prompt = intent

    shot_number = int(getattr(storyboard, "shot_number") or 1)
    resolved_position = int(position) if position is not None else shot_number
    resolved_total = int(total) if total is not None else max(shot_number, resolved_position, 1)

    reference_assets = _build_reference_assets(character_list, scene_card, previous_shot)
    policy = _quality_policy(
        storyboard,
        character_list,
        position=resolved_position,
        total=resolved_total,
    )
    audio_intent = _audio_intent(storyboard, spoken)

    return ShotPackage(
        domain=Domain.COMIC,
        job_id=str(job_id),
        shot_id=str(storyboard.id),
        shot_number=shot_number,
        intent=intent,
        visual_type=_visual_type(storyboard),
        visual_prompt=visual_prompt,
        negative_prompt=_NEGATIVE_PROMPT,
        reference_assets=list(reference_assets),
        spoken_text=spoken,
        caption_text=caption,
        on_screen_text="",
        duration_policy="audio_driven" if spoken else "declared_beat",
        audio_intent=dict(audio_intent),
        quality_policy=policy,
        source_claims=[],
    )


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _character_snapshot_payload(character: Any) -> dict[str, Any]:
    group = build_reference_group(character)
    if not group.ready:
        name = group.character_name or str(group.character_id)
        missing = "、".join(group.missing) or "unknown"
        raise ValueError(
            f"角色「{name}」参考组不完整，无法注册 character_group（缺少: {missing}）"
        )
    payload = group.model_dump(mode="json")
    # ordered_urls is a computed field; include for inspectability.
    payload["ordered_urls"] = list(group.ordered_urls)
    return payload


def _scene_snapshot_payload(scene: Any) -> dict[str, Any]:
    return {
        "scene_id": int(getattr(scene, "id")),
        "name": _text(getattr(scene, "name", None)),
        "location": _text(getattr(scene, "location", None)),
        "time_of_day": _text(getattr(scene, "time_of_day", None)),
        "description": _text(getattr(scene, "description", None)),
        "atmosphere": _text(getattr(scene, "atmosphere", None)),
        "image_url": _safe_url(getattr(scene, "image_url", None)),
        "image_prompt": _text(getattr(scene, "image_prompt", None)),
    }


async def _current_slot(
    db,
    job_id: str,
    kind: str,
    shot_id: Optional[str],
) -> Optional[ArtifactVersion]:
    statement = select(ArtifactVersion).where(
        ArtifactVersion.job_id == job_id,
        ArtifactVersion.kind == kind,
        ArtifactVersion.is_current.is_(True),
    )
    if shot_id is None:
        statement = statement.where(ArtifactVersion.shot_id.is_(None))
    else:
        statement = statement.where(ArtifactVersion.shot_id == shot_id)
    return await db.scalar(statement.execution_options(populate_existing=True))


async def _register_or_reuse_snapshot(
    db,
    job_id: str,
    kind: str,
    shot_id: str,
    *,
    parameters: dict[str, Any],
    reference_assets: list[str],
    prompt: Optional[str] = None,
    negative_prompt: Optional[str] = None,
    dependency_ids: Optional[list[str]] = None,
) -> ArtifactVersion:
    params_copy = json.loads(json.dumps(parameters, ensure_ascii=False))
    refs_copy = list(reference_assets)
    deps_copy = list(dependency_ids or [])
    current = await _current_slot(db, job_id, kind, shot_id)
    if current is not None and not current.is_stale:
        current_params = current.parameters if isinstance(current.parameters, dict) else {}
        current_refs = list(current.reference_assets or [])
        current_deps = list(current.dependency_ids or [])
        if (
            _canonical_json(current_params) == _canonical_json(params_copy)
            and current_refs == refs_copy
            and current_deps == deps_copy
            and (current.prompt or None) == (prompt or None)
            and (current.negative_prompt or None) == (negative_prompt or None)
        ):
            return current

    path = f"{_SNAPSHOT_PATH_PREFIX}/{kind}/{shot_id}"
    return await register_artifact(
        db,
        job_id,
        kind,
        path,
        shot_id=shot_id,
        prompt=prompt,
        negative_prompt=negative_prompt,
        parameters=params_copy,
        reference_assets=refs_copy,
        dependency_ids=deps_copy,
        status="generated",
        make_current=True,
    )


async def _mark_orphan_packages_stale(
    db,
    job_id: str,
    keep_shot_ids: set[str],
) -> int:
    artifacts = list(
        (
            await db.execute(
                select(ArtifactVersion)
                .where(
                    ArtifactVersion.job_id == job_id,
                    ArtifactVersion.kind == "shot_package",
                    ArtifactVersion.is_current.is_(True),
                )
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    marked = 0
    for artifact in artifacts:
        if artifact.shot_id not in keep_shot_ids:
            artifact.is_current = False
            artifact.is_stale = True
            marked += 1
    if marked:
        await db.flush()
    return marked


async def emit_comic_shot_package_snapshots(db, episode_id: int) -> dict[str, Any]:
    """Register/reuse shared job snapshots for the episode's current storyboards.

    Does not commit — the caller owns the transaction.
    """
    episode = await db.get(Episode, episode_id)
    if episode is None:
        raise ValueError(f"episode not found: {episode_id}")

    storyboards = list(
        (
            await db.execute(
                select(Storyboard)
                .where(Storyboard.episode_id == episode_id)
                .options(selectinload(Storyboard.characters))
                .order_by(Storyboard.shot_number, Storyboard.id)
            )
        )
        .scalars()
        .unique()
        .all()
    )

    scene_ids = {sb.scene_id for sb in storyboards if sb.scene_id is not None}
    scenes_by_id: dict[int, Scene] = {}
    if scene_ids:
        scene_rows = list(
            (
                await db.execute(select(Scene).where(Scene.id.in_(scene_ids)))
            )
            .scalars()
            .all()
        )
        scenes_by_id = {scene.id: scene for scene in scene_rows}

    job = await ensure_job(db, Domain.COMIC.value, f"episode:{episode_id}")
    total = max(len(storyboards), 1)

    # Character groups used across shots — register once per character.
    involved_characters: dict[int, Character] = {}
    for storyboard in storyboards:
        for character in storyboard.characters or []:
            involved_characters[int(character.id)] = character

    character_artifacts: dict[int, ArtifactVersion] = {}
    for character in sorted(
        involved_characters.values(),
        key=lambda item: (int(item.sort_order or 0), int(item.id)),
    ):
        payload = _character_snapshot_payload(character)
        artifact = await _register_or_reuse_snapshot(
            db,
            job.id,
            "character_group",
            f"character:{character.id}",
            parameters=payload,
            reference_assets=list(payload.get("ordered_urls") or []),
        )
        character_artifacts[int(character.id)] = artifact

    scene_artifacts: dict[int, ArtifactVersion] = {}
    for scene_id, scene in sorted(scenes_by_id.items(), key=lambda item: item[0]):
        payload = _scene_snapshot_payload(scene)
        refs = [payload["image_url"]] if payload.get("image_url") else []
        artifact = await _register_or_reuse_snapshot(
            db,
            job.id,
            "scene_card",
            f"scene:{scene_id}",
            parameters=payload,
            reference_assets=refs,
        )
        scene_artifacts[scene_id] = artifact

    package_ids: list[str] = []
    keep_shot_ids: set[str] = set()
    previous: Optional[Storyboard] = None
    for index, storyboard in enumerate(storyboards, start=1):
        characters = list(storyboard.characters or [])
        scene = scenes_by_id.get(storyboard.scene_id) if storyboard.scene_id else None
        package = build_comic_shot_package(
            job.id,
            storyboard,
            characters,
            scene,
            previous,
            position=index,
            total=total,
        )
        dependency_ids: list[str] = []
        for character in _sort_characters(characters):
            artifact = character_artifacts.get(int(character.id))
            if artifact is not None and artifact.id not in dependency_ids:
                dependency_ids.append(artifact.id)
        if scene is not None and scene.id in scene_artifacts:
            scene_art = scene_artifacts[scene.id]
            if scene_art.id not in dependency_ids:
                dependency_ids.append(scene_art.id)

        package_payload = package.model_dump(mode="json")
        artifact = await _register_or_reuse_snapshot(
            db,
            job.id,
            "shot_package",
            str(storyboard.id),
            parameters=package_payload,
            reference_assets=list(package.reference_assets),
            prompt=package.visual_prompt,
            negative_prompt=package.negative_prompt,
            dependency_ids=dependency_ids,
        )
        package_ids.append(artifact.id)
        keep_shot_ids.add(str(storyboard.id))
        previous = storyboard

    orphans = await _mark_orphan_packages_stale(db, job.id, keep_shot_ids)
    return {
        "job_id": job.id,
        "package_count": len(package_ids),
        "package_ids": package_ids,
        "orphan_packages_marked": orphans,
    }


__all__ = [
    "build_comic_shot_package",
    "clean_caption_text",
    "clean_spoken_text",
    "emit_comic_shot_package_snapshots",
]
