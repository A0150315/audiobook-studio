"""Profile-driven auto casting with same-chapter and adjacency constraints.

Each role's :class:`CharacterVoiceProfile` is scored against the voice bank:
gender must match when known, then age band, energy and pitch hint are rewarded
and the median-F0 distance to already cast co-occurring speakers is maximized.
A role may reuse a voice only when it never shares a chapter or an adjacent
dialogue line with the speaker already using it, so a feasible cast always
reports zero collisions.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from .voice_bank import (
    VoiceBank,
    infer_gender_from_name,
    normalize_age_band,
    normalize_energy,
    normalize_gender,
)

SCHEMA = "studio-casting/1"
NARRATOR = "narrator"

AGE_ORDER = {"young": 0, "adult": 1, "middle": 2, "older": 3}
PITCH_CENTERS = {"low": 95.0, "medium_low": 130.0, "medium": 175.0, "medium_high": 215.0, "high": 270.0}
AGE_LABELS = {"young": "青年", "adult": "成年", "middle": "中年", "older": "年长", "unknown": "未定"}
ENERGY_LABELS = {"steady": "沉稳", "neutral": "中性", "lively": "活泼", "stern": "严厉"}
REUSE_PENALTY = 3.0


def auto_cast(
    manifest: dict[str, Any],
    bank: VoiceBank,
    narrator_voice_id: str | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Assign a bank voice to every dialogue role, avoiding voice collisions."""
    voices = bank.list_voices()
    if not voices:
        raise ValueError("voice bank is empty; add seeds or upload a voice first")

    roles = _normalize_roles(manifest)
    analysis = _analyze(manifest)
    overrides = {str(key): str(value) for key, value in (overrides or {}).items()}

    narrator = _resolve_narrator(bank, narrator_voice_id, voices)
    narrator_voice_id = narrator["id"]
    pool = [voice for voice in voices if voice["id"] != narrator_voice_id]

    for role_id, voice_id in overrides.items():
        if role_id not in roles:
            raise ValueError(f"override role '{role_id}' is not in the manifest")
        if voice_id == narrator_voice_id:
            raise ValueError("the narrator voice cannot be used for a dialogue role")
        if bank.get_voice(voice_id) is None:
            raise ValueError(f"override voice '{voice_id}' is not in the bank")

    assignments, warnings = _assign(roles, analysis, pool, overrides)
    collisions = find_collisions(manifest, {**assignments, NARRATOR: narrator_voice_id})
    if collisions["same_chapter"] or collisions["adjacent_dialogue"]:
        warnings.append(
            f"{collisions['same_chapter']} same-chapter and "
            f"{collisions['adjacent_dialogue']} adjacent-dialogue collisions could not be avoided"
        )

    voice_by_id = {voice["id"]: voice for voice in voices}
    casting_roles: dict[str, dict[str, Any]] = {}
    for role_id in assignments:
        profile = _profile(roles[role_id])
        voice = voice_by_id[assignments[role_id]]
        neighbor_voices = _neighbor_voices(role_id, assignments, analysis["neighbors"], voice_by_id)
        casting_roles[role_id] = _cast_entry(
            role_id, roles[role_id], voice, profile, neighbor_voices, analysis["counts"].get(role_id, 0)
        )

    cast = sorted(
        casting_roles.values(),
        key=lambda item: (-item["unit_count"], item["speaker_id"]),
    )
    used_voice_ids = sorted({item["voice_id"] for item in casting_roles.values()} | {narrator_voice_id})
    return {
        "schema": SCHEMA,
        "narrator": {
            "speaker_id": NARRATOR,
            "role_name": "旁白",
            "voice_id": narrator_voice_id,
            "voice_name": narrator["name"],
            "gender": narrator["gender"],
            "age_band": narrator["age_band"],
            "energy": narrator["energy"],
            "median_f0_hz": narrator["median_f0_hz"],
            "unit_count": analysis["narrator_units"],
            "rationale": "旁白固定声线，不参与角色音色分配",
        },
        "roles": casting_roles,
        "cast": cast,
        "assignments": {**assignments, NARRATOR: narrator_voice_id},
        "voices": {voice_id: voice_by_id[voice_id] for voice_id in used_voice_ids},
        "collisions": collisions,
        "f0_spread": _f0_spread(manifest, {**assignments, NARRATOR: narrator_voice_id}, voice_by_id),
        "warnings": warnings,
    }


def find_collisions(manifest: dict[str, Any], assignments: dict[str, str]) -> dict[str, Any]:
    """Return same-chapter and adjacent-dialogue voice collisions in a cast."""
    same_chapter: list[dict[str, Any]] = []
    adjacent: list[dict[str, Any]] = []

    for chapter in manifest.get("chapters") or []:
        chapter_id = str(chapter.get("id") or "")
        speakers_by_voice: dict[str, list[str]] = defaultdict(list)
        for speaker in _chapter_speakers(chapter):
            voice_id = assignments.get(speaker)
            if voice_id:
                speakers_by_voice[voice_id].append(speaker)
        for voice_id, speakers in sorted(speakers_by_voice.items()):
            unique = sorted(set(speakers))
            if len(unique) > 1:
                same_chapter.append(
                    {"type": "same_chapter", "chapter_id": chapter_id, "voice_id": voice_id, "speakers": unique}
                )

        previous: str | None = None
        for unit in chapter.get("units") or []:
            if unit.get("kind") != "dialogue":
                previous = None
                continue
            speaker = str(unit.get("speaker") or "")
            if previous and previous != speaker:
                left = assignments.get(previous)
                right = assignments.get(speaker)
                if left and left == right:
                    adjacent.append(
                        {
                            "type": "adjacent_dialogue",
                            "chapter_id": chapter_id,
                            "voice_id": left,
                            "speakers": sorted([previous, speaker]),
                            "unit_key": str(unit.get("key") or ""),
                        }
                    )
            previous = speaker

    return {
        "same_chapter": len(same_chapter),
        "adjacent_dialogue": len(adjacent),
        "details": same_chapter + adjacent,
    }


def _normalize_roles(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = manifest.get("roles") or {}
    roles: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for role_id, entry in raw.items():
            if isinstance(entry, dict):
                roles[str(role_id)] = {**entry, "id": str(entry.get("id") or role_id)}
    elif isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict) and entry.get("id"):
                roles[str(entry["id"])] = dict(entry)

    for chapter in manifest.get("chapters") or []:
        for unit in chapter.get("units") or []:
            speaker = str(unit.get("speaker") or "")
            if not speaker or speaker == NARRATOR or speaker in roles:
                continue
            roles[speaker] = {
                "id": speaker,
                "name": str(unit.get("role_name") or speaker),
                "gender": "unknown",
                "age_band": "unknown",
                "energy": "neutral",
                "pitch_hint": "medium",
            }
    return roles


def _analyze(manifest: dict[str, Any]) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    first_seen: dict[str, int] = {}
    narrator_units = 0
    chapter_speakers: list[set[str]] = []
    adjacent_pairs: set[frozenset[str]] = set()

    for chapter in manifest.get("chapters") or []:
        speakers: set[str] = set()
        previous: str | None = None
        for unit in chapter.get("units") or []:
            speaker = str(unit.get("speaker") or "")
            kind = unit.get("kind")
            if kind == "narration":
                previous = None
                if speaker == NARRATOR:
                    narrator_units += 1
                continue
            if kind != "dialogue" or not speaker:
                previous = None
                continue
            if speaker == NARRATOR:
                narrator_units += 1
                previous = None
                continue
            counts[speaker] += 1
            first_seen.setdefault(speaker, len(first_seen))
            speakers.add(speaker)
            if previous and previous != speaker:
                adjacent_pairs.add(frozenset((previous, speaker)))
            previous = speaker
        chapter_speakers.append(speakers)

    neighbors: dict[str, set[str]] = defaultdict(set)
    for speakers in chapter_speakers:
        ordered = sorted(speakers)
        for index, role_id in enumerate(ordered):
            neighbors[role_id].update(ordered[:index] + ordered[index + 1:])
    for pair in adjacent_pairs:
        left, right = tuple(pair)
        neighbors[left].add(right)
        neighbors[right].add(left)

    return {
        "counts": counts,
        "first_seen": first_seen,
        "narrator_units": narrator_units,
        "chapter_speakers": chapter_speakers,
        "neighbors": {role_id: set(values) for role_id, values in neighbors.items()},
    }


def _resolve_narrator(
    bank: VoiceBank, narrator_voice_id: str | None, voices: list[dict[str, Any]]
) -> dict[str, Any]:
    if narrator_voice_id:
        narrator = bank.get_voice(narrator_voice_id)
        if narrator is None:
            raise ValueError(f"narrator voice '{narrator_voice_id}' is not in the bank")
        return narrator
    narrator = bank.narrator_voice()
    if narrator is None:
        narrator = voices[0]
    return narrator


def _profile(role: dict[str, Any]) -> dict[str, str]:
    gender = normalize_gender(role.get("gender"))
    if gender == "unknown":
        gender = infer_gender_from_name(str(role.get("name") or ""))
    age_band = normalize_age_band(role.get("age_band"))
    energy = normalize_energy(role.get("energy")) if role.get("energy") else "neutral"
    pitch_hint = _normalize_pitch_hint(role.get("pitch_hint"))
    return {"gender": gender, "age_band": age_band, "energy": energy, "pitch_hint": pitch_hint}


def _normalize_pitch_hint(value: Any) -> str:
    key = str(value or "").strip().lower().replace("-", "_")
    return {
        "low": "low",
        "medium_low": "medium_low",
        "mid_low": "medium_low",
        "medium": "medium",
        "mid": "medium",
        "medium_high": "medium_high",
        "mid_high": "medium_high",
        "high": "high",
    }.get(key, "medium")


def _assign(
    roles: dict[str, dict[str, Any]],
    analysis: dict[str, Any],
    pool: list[dict[str, Any]],
    overrides: dict[str, str],
) -> tuple[dict[str, str], list[str]]:
    voice_by_id = {voice["id"]: voice for voice in pool}
    neighbors = analysis["neighbors"]
    assignments: dict[str, str] = {}
    warnings: list[str] = []
    blocked: dict[str, set[str]] = defaultdict(set)

    def claim(role_id: str, voice_id: str) -> None:
        assignments[role_id] = voice_id
        for neighbor in neighbors.get(role_id, ()):  # type: ignore[arg-type]
            blocked[neighbor].add(voice_id)

    for role_id, voice_id in overrides.items():
        if role_id not in roles or voice_id not in voice_by_id:
            continue
        claim(role_id, voice_id)

    ordered = sorted(
        (
            role_id
            for role_id in roles
            if role_id not in assignments and analysis["counts"].get(role_id)
        ),
        key=lambda role_id: (
            -len(neighbors.get(role_id, ())),
            -analysis["counts"].get(role_id, 0),
            analysis["first_seen"].get(role_id, 10_000),
            role_id,
        ),
    )

    for role_id in ordered:
        profile = _profile(roles[role_id])
        candidates = [voice for voice in pool if voice["id"] not in blocked.get(role_id, set())]
        strict_gender = profile["gender"] != "unknown"
        if strict_gender:
            matching = [voice for voice in candidates if voice["gender"] == profile["gender"]]
            if matching:
                candidates = matching
            else:
                fallback = [voice for voice in pool if voice["gender"] == profile["gender"]]
                if fallback:
                    warnings.append(f"{role_id}: no free {profile['gender']} voice; reusing one already in a shared chapter")
                    candidates = fallback
                else:
                    warnings.append(f"{role_id}: voice bank has no {profile['gender']} voice; using a mismatched voice")
        if not candidates:
            candidates = list(pool)
            warnings.append(f"{role_id}: every voice is already used by a co-occurring role")

        neighbor_voices = _neighbor_voices(role_id, assignments, neighbors, voice_by_id)
        used_voices = set(assignments.values())
        scored = [
            (
                _score(profile, voice, neighbor_voices)
                - (REUSE_PENALTY if voice["id"] in used_voices else 0.0),
                _conflict_count(voice["id"], role_id, assignments, neighbors),
                voice,
            )
            for voice in candidates
        ]
        scored.sort(key=lambda item: (-item[0], item[1], item[2]["id"]))
        claim(role_id, scored[0][2]["id"])

    _improve(roles, analysis, pool, overrides, assignments)
    return assignments, warnings


def _improve(
    roles: dict[str, dict[str, Any]],
    analysis: dict[str, Any],
    pool: list[dict[str, Any]],
    overrides: dict[str, str],
    assignments: dict[str, str],
) -> None:
    voice_by_id = {voice["id"]: voice for voice in pool}
    neighbors = analysis["neighbors"]
    for _round in range(2):
        improved = False
        blocked = _build_blocked(assignments, neighbors)
        for role_id in sorted(assignments):
            if role_id in overrides:
                continue
            profile = _profile(roles[role_id])
            current = voice_by_id[assignments[role_id]]
            neighbor_voices = _neighbor_voices(role_id, assignments, neighbors, voice_by_id, exclude=role_id)
            used_by_others = {
                assigned_voice
                for assigned_role, assigned_voice in assignments.items()
                if assigned_role != role_id
            }
            current_score = _score(profile, current, neighbor_voices)
            if current["id"] in used_by_others:
                current_score -= REUSE_PENALTY
            for voice in pool:
                if voice["id"] == current["id"] or voice["id"] in blocked.get(role_id, set()):
                    continue
                if profile["gender"] != "unknown" and voice["gender"] != profile["gender"]:
                    continue
                candidate_score = _score(profile, voice, neighbor_voices)
                if voice["id"] in used_by_others:
                    candidate_score -= REUSE_PENALTY
                if candidate_score > current_score + 0.5:
                    assignments[role_id] = voice["id"]
                    blocked = _build_blocked(assignments, neighbors)
                    used_by_others = {
                        assigned_voice
                        for assigned_role, assigned_voice in assignments.items()
                        if assigned_role != role_id
                    }
                    current = voice
                    current_score = candidate_score
                    improved = True
        if not improved:
            return


def _build_blocked(assignments: dict[str, str], neighbors: dict[str, set[str]]) -> dict[str, set[str]]:
    blocked: dict[str, set[str]] = defaultdict(set)
    for role_id, voice_id in assignments.items():
        for neighbor in neighbors.get(role_id, ()):  # type: ignore[arg-type]
            blocked[neighbor].add(voice_id)
    return blocked


def _neighbor_voices(
    role_id: str,
    assignments: dict[str, str],
    neighbors: dict[str, set[str]],
    voice_by_id: dict[str, dict[str, Any]],
    exclude: str | None = None,
) -> list[dict[str, Any]]:
    result = []
    for neighbor in neighbors.get(role_id, ()):  # type: ignore[arg-type]
        if neighbor == exclude or neighbor not in assignments:
            continue
        voice = voice_by_id.get(assignments[neighbor])
        if voice is not None:
            result.append(voice)
    return result


def _conflict_count(
    voice_id: str,
    role_id: str,
    assignments: dict[str, str],
    neighbors: dict[str, set[str]],
) -> int:
    return sum(
        1
        for neighbor in neighbors.get(role_id, ())  # type: ignore[arg-type]
        if assignments.get(neighbor) == voice_id
    )


def _score(profile: dict[str, str], voice: dict[str, Any], neighbor_voices: list[dict[str, Any]]) -> float:
    if profile["gender"] != "unknown" and voice["gender"] != profile["gender"]:
        return -1000.0
    score = 10.0 if profile["gender"] != "unknown" else 0.0

    if profile["age_band"] in AGE_ORDER and voice["age_band"] in AGE_ORDER:
        difference = abs(AGE_ORDER[profile["age_band"]] - AGE_ORDER[voice["age_band"]])
        score += {0: 20.0, 1: 10.0, 2: 3.0}.get(difference, 0.0)
    else:
        score += 2.0

    if profile["energy"] == voice["energy"]:
        score += 24.0
    elif "neutral" in {profile["energy"], voice["energy"]}:
        score += 6.0

    center = PITCH_CENTERS.get(profile["pitch_hint"], 175.0)
    score += max(0.0, 6.0 - abs(float(voice["median_f0_hz"]) - center) / 30.0)

    neighbor_f0 = [float(voice_item["median_f0_hz"]) for voice_item in neighbor_voices if voice_item["median_f0_hz"]]
    if neighbor_f0:
        f0 = float(voice["median_f0_hz"])
        distances = [abs(f0 - value) for value in neighbor_f0]
        score += min(5.0, (sum(distances) / len(distances)) / 25.0)
        if min(distances) < 5:
            score -= 3.0
    return score


def _chapter_speakers(chapter: dict[str, Any]) -> set[str]:
    speakers = set()
    for unit in chapter.get("units") or []:
        speaker = str(unit.get("speaker") or "")
        if speaker:
            speakers.add(speaker)
    return speakers


def _f0_spread(
    manifest: dict[str, Any], assignments: dict[str, str], voice_by_id: dict[str, dict[str, Any]]
) -> dict[str, float]:
    co_occurring: list[float] = []
    adjacent: list[float] = []
    for chapter in manifest.get("chapters") or []:
        assigned = []
        for speaker in sorted(_chapter_speakers(chapter)):
            voice = voice_by_id.get(assignments.get(speaker, ""))
            if voice is not None and voice["median_f0_hz"]:
                assigned.append(float(voice["median_f0_hz"]))
        for index, left in enumerate(assigned):
            for right in assigned[index + 1:]:
                co_occurring.append(abs(left - right))

        previous: float | None = None
        previous_speaker: str | None = None
        for unit in chapter.get("units") or []:
            if unit.get("kind") != "dialogue":
                previous = None
                previous_speaker = None
                continue
            speaker = str(unit.get("speaker") or "")
            voice = voice_by_id.get(assignments.get(speaker, ""))
            current = float(voice["median_f0_hz"]) if voice and voice["median_f0_hz"] else None
            if previous is not None and current is not None and previous_speaker != speaker:
                adjacent.append(abs(current - previous))
            previous = current
            previous_speaker = speaker

    def summary(values: list[float]) -> dict[str, float]:
        if not values:
            return {"min_hz": 0.0, "mean_hz": 0.0}
        return {
            "min_hz": round(min(values), 1),
            "mean_hz": round(sum(values) / len(values), 1),
        }

    return {
        "co_occurring": summary(co_occurring),
        "adjacent_dialogue": summary(adjacent),
    }


def _cast_entry(
    role_id: str,
    role: dict[str, Any],
    voice: dict[str, Any],
    profile: dict[str, str],
    neighbor_voices: list[dict[str, Any]],
    unit_count: int,
) -> dict[str, Any]:
    matches = []
    if profile["gender"] != "unknown" and voice["gender"] == profile["gender"]:
        matches.append("性别一致")
    if profile["energy"] == voice["energy"]:
        matches.append(f"能量匹配（{ENERGY_LABELS.get(voice['energy'], voice['energy'])}）")
    if profile["age_band"] == voice["age_band"]:
        matches.append(f"年龄段匹配（{AGE_LABELS.get(voice['age_band'], voice['age_band'])}）")
    f0s = [float(item["median_f0_hz"]) for item in neighbor_voices if item["median_f0_hz"]]
    if f0s:
        matches.append(f"同章 F0 最小间隔 {min(abs(float(voice['median_f0_hz']) - value) for value in f0s):.1f} Hz")
    return {
        "speaker_id": role_id,
        "role_name": str(role.get("name") or role_id),
        "voice_id": voice["id"],
        "voice_name": voice["name"],
        "gender": voice["gender"],
        "age_band": voice["age_band"],
        "energy": voice["energy"],
        "median_f0_hz": voice["median_f0_hz"],
        "unit_count": int(unit_count),
        "rationale": "；".join(matches) or "按音色接近度分配",
    }
