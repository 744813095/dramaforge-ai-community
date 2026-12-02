"""Layered comic audio plan: voice, ambience, SFX, and dialogue ducking."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class SfxCue(BaseModel):
    name: str
    lavfi: Optional[str] = None


class ShotAudioLayer(BaseModel):
    shot_id: str
    voice_id: Optional[str] = None
    voice_provider: Optional[str] = None
    spoken_text: str = ""
    ambience_asset: Optional[str] = None
    sfx_cues: list[SfxCue] = Field(default_factory=list)
    ducking_db: float = -10.0
    duration_policy: str = "declared_beat"
    require_ambience_or_music: bool = True


class ComicAudioPlan(BaseModel):
    shots: list[ShotAudioLayer] = Field(default_factory=list)
    default_ducking_db: float = -10.0


_AMBIENCE_TAGS = {
    "雨": "steady-rain",
    "rain": "steady-rain",
    "夜": "night-bed",
    "街道": "city-street",
    "街": "city-street",
    "办公室": "office-hum",
    "室内": "room-tone",
}


def _character_voice_map(characters: list[Any]) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    for character in characters or []:
        name = str(getattr(character, "name", "") or "").strip()
        if not name:
            continue
        mapping[name] = character
        mapping[name.lower()] = character
    return mapping


def _dialogue_of(shot: Any) -> str:
    if isinstance(shot, dict):
        return str(shot.get("dialogue") or shot.get("spoken_text") or "")
    return str(getattr(shot, "dialogue", None) or getattr(shot, "spoken_text", "") or "")


def _resolve_voice(shot: Any, characters: list[Any]) -> tuple[Optional[str], Optional[str]]:
    voice_map = _character_voice_map(characters)
    dialogue = _dialogue_of(shot)
    # Prefer explicit speaker in "Name：text"
    speaker = None
    for sep in ("：", ":"):
        if sep in dialogue:
            speaker = dialogue.split(sep, 1)[0].strip()
            break
    character = None
    if speaker:
        character = voice_map.get(speaker) or voice_map.get(speaker.lower())
    if character is None and characters:
        # Fall back to first principal-like character.
        for item in characters:
            role = str(getattr(item, "role_type", "") or "").lower()
            if role in {"protagonist", "supporting", "antagonist"}:
                character = item
                break
        character = character or characters[0]
    if character is None:
        return None, None
    return (
        getattr(character, "voice_id", None),
        getattr(character, "voice_provider", None),
    )


def _scene_ambience(scene_name: str, scene_cards: list[Any]) -> Optional[str]:
    text = (scene_name or "").lower()
    for card in scene_cards or []:
        name = str(getattr(card, "name", "") or "")
        ambience = getattr(card, "ambience", None) or getattr(card, "atmosphere", None)
        if name and name in (scene_name or ""):
            if isinstance(ambience, str) and ambience.strip():
                return ambience.strip()
        card_text = f"{name} {ambience or ''}".lower()
        text = f"{text} {card_text}"
    for token, asset in _AMBIENCE_TAGS.items():
        if token in text:
            return asset
    # Explicit ambience field on matching card already handled; default rain/street tags.
    return None


def _sfx_cues(sound_effect: str) -> list[SfxCue]:
    from .sfx import pick_sfx_lavfi

    text = (sound_effect or "").strip()
    if not text:
        return []
    return [SfxCue(name=text, lavfi=pick_sfx_lavfi(text))]


def build_comic_audio_plan(
    shots: list[Any],
    characters: list[Any] | None = None,
    scene_cards: list[Any] | None = None,
) -> ComicAudioPlan:
    """Build per-shot layered audio intent for publish composition."""
    characters = list(characters or [])
    scene_cards = list(scene_cards or [])
    layers: list[ShotAudioLayer] = []
    for raw in shots or []:
        if isinstance(raw, dict):
            shot_id = str(raw.get("shot_id") or raw.get("id") or raw.get("shot_number") or "")
            dialogue = str(raw.get("dialogue") or raw.get("spoken_text") or "")
            scene = str(raw.get("scene") or raw.get("scene_name") or "")
            sound_effect = str(raw.get("sound_effect") or "")
            duration_policy = str(raw.get("duration_policy") or ("audio_driven" if dialogue.strip() else "declared_beat"))
        else:
            shot_id = str(getattr(raw, "shot_id", None) or getattr(raw, "id", None) or getattr(raw, "shot_number", "") or "")
            dialogue = str(getattr(raw, "dialogue", None) or getattr(raw, "spoken_text", "") or "")
            scene = str(getattr(raw, "scene", None) or getattr(raw, "scene_name", "") or "")
            sound_effect = str(getattr(raw, "sound_effect", "") or "")
            duration_policy = str(
                getattr(raw, "duration_policy", None)
                or ("audio_driven" if dialogue.strip() else "declared_beat")
            )
        voice_id, voice_provider = _resolve_voice(
            raw if not isinstance(raw, dict) else raw,
            characters,
        )
        # dict path speaker resolution
        if isinstance(raw, dict) and not voice_id:
            voice_id, voice_provider = _resolve_voice(raw, characters)
        ambience = _scene_ambience(scene, scene_cards)
        spoken = dialogue
        for sep in ("：", ":"):
            if sep in spoken:
                spoken = spoken.split(sep, 1)[1].strip()
                break
        ducking = -10.0 if spoken else -8.0
        layers.append(
            ShotAudioLayer(
                shot_id=shot_id or "unknown",
                voice_id=voice_id,
                voice_provider=voice_provider,
                spoken_text=spoken,
                ambience_asset=ambience,
                sfx_cues=_sfx_cues(sound_effect),
                ducking_db=ducking,
                duration_policy=duration_policy,
                require_ambience_or_music=True,
            )
        )
    return ComicAudioPlan(shots=layers, default_ducking_db=-10.0)


__all__ = ["ComicAudioPlan", "ShotAudioLayer", "SfxCue", "build_comic_audio_plan"]
