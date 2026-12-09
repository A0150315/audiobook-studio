"""Voice bank built from the studio-mandarin seeds plus custom uploads.

The 16 VoiceDesign seeds in ``voice_seeds/studio-mandarin/casting.json`` are
tagged with generic archetypes (gender, age band, energy, median F0) so the same
bank can cast any book, not just the one the seeds were generated for.  Custom
uploads live under ``voice_seeds/custom`` as a WAV plus a companion JSON record;
their median F0 is estimated locally, with no network or extra dependencies.
"""

from __future__ import annotations

import array
import hashlib
import io
import json
import math
import re
import statistics
import sys
import wave
from pathlib import Path
from typing import Any

ENERGIES = ("steady", "neutral", "lively", "stern")

_AGE_ALIASES = {
    "young": "young",
    "youth": "young",
    "young_adult": "young",
    "young-adult": "young",
    "adult": "adult",
    "middle": "middle",
    "middle_aged": "middle",
    "middle-age": "middle",
    "middle_aged_adult": "middle",
    "older": "older",
    "senior": "older",
    "elderly": "older",
    "old": "older",
    "unknown": "unknown",
}
_GENDER_ALIASES = {
    "male": "male",
    "m": "male",
    "man": "male",
    "男": "male",
    "男性": "male",
    "female": "female",
    "f": "female",
    "woman": "female",
    "女": "female",
    "女性": "female",
}

_LIVELY_HINTS = (
    "活泼", "开朗", "爽朗", "热情", "健谈", "跳跃", "充沛", "生机", "明快",
    "欢快", "机灵", "殷勤", "风趣", "泼辣", "热闹", "洪亮",
    "lively", "gregarious", "eager", "happy", "playful", "playfulness",
    "voluble", "bonvivant", "enthusiastic", "cheerful",
)
_STERN_HINTS = (
    "严厉", "严肃", "冷峻", "威严", "傲慢", "刻板", "威胁", "阴冷", "强硬",
    "生硬", "居高临下", "暴躁", "愤怒",
    "stern", "haughty", "proud", "menacing", "angry", "severe", "cold", "authoritative",
)
_STEADY_HINTS = (
    "沉稳", "平稳", "沉静", "冷静", "克制", "谨慎", "温和", "从容", "镇定",
    "亲切", "拘谨", "怯懦", "缓慢",
    "calm", "steady", "composed", "courteous", "timid", "neutral", "gentle", "quiet",
)
_MALE_NAME_HINTS = ("先生", "上校", "将军", "伯爵", "博士", "爵士", "中尉", "神父", "父亲", "叔叔")
_FEMALE_NAME_HINTS = ("小姐", "太太", "夫人", "女士", "公主", "母亲", "妈妈", "婆婆", "婶", "姨")

_AGE_LABELS = {"young": "青年", "adult": "成年", "middle": "中年", "older": "年长", "unknown": "未定"}
_GENDER_LABELS = {"male": "男声", "female": "女声", "unknown": "中性"}
_ENERGY_LABELS = {"steady": "沉稳", "neutral": "中性", "lively": "活泼", "stern": "严厉"}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _as_float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_gender(value: Any) -> str:
    return _GENDER_ALIASES.get(str(value or "").strip().lower(), "unknown")


def normalize_age_band(value: Any, age: Any = None) -> str:
    key = str(value or "").strip().lower().replace(" ", "_")
    if key in _AGE_ALIASES:
        return _AGE_ALIASES[key]
    numeric = _as_int(age)
    if numeric is None:
        return "unknown"
    if numeric < 30:
        return "young"
    if numeric < 45:
        return "adult"
    if numeric < 60:
        return "middle"
    return "older"


def normalize_energy(value: Any) -> str:
    key = str(value or "").strip().lower()
    return key if key in ENERGIES else "neutral"


def infer_energy(entry: dict[str, Any]) -> str:
    explicit = normalize_energy(entry.get("energy")) if entry.get("energy") else ""
    if explicit:
        return explicit
    text = " ".join(
        str(entry.get(field) or "")
        for field in ("archetype", "personality", "emotion", "description", "voice_design_instruct")
    ).lower()
    scores = {
        "lively": sum(1 for hint in _LIVELY_HINTS if hint.lower() in text),
        "stern": sum(1 for hint in _STERN_HINTS if hint.lower() in text),
        "steady": sum(1 for hint in _STEADY_HINTS if hint.lower() in text),
    }
    best = max(scores.values())
    if best <= 0:
        return "neutral"
    for label in ("stern", "lively", "steady"):
        if scores[label] == best:
            return label
    return "neutral"


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")


def _digest(value: str) -> str:
    return hashlib.sha1(str(value or "").encode("utf-8")).hexdigest()[:8]


def _fallback_f0(gender: str, energy: str) -> float:
    base = {"male": 125.0, "female": 205.0}.get(gender, 165.0)
    if energy == "stern":
        base *= 0.9
    elif energy == "lively":
        base *= 1.12
    return round(base, 1)


def _pitch_label(f0: float) -> str:
    if f0 < 110:
        return "低"
    if f0 < 150:
        return "中低"
    if f0 < 190:
        return "中"
    if f0 < 240:
        return "中高"
    return "高"


def _describe(gender: str, age_band: str, energy: str, f0: float) -> str:
    return (
        f"{_GENDER_LABELS.get(gender, '中性')}，{_AGE_LABELS.get(age_band, '未定')}，"
        f"{_ENERGY_LABELS.get(energy, '中性')}，{_pitch_label(f0)}音区（{f0:.1f} Hz）"
    )


def _generic_name(gender: str, age_band: str, energy: str, position: int) -> str:
    return (
        f"{_GENDER_LABELS.get(gender, '中性')}·{_AGE_LABELS.get(age_band, '未定')}·"
        f"{_ENERGY_LABELS.get(energy, '中性')} {position:02d}"
    )


class VoiceBank:
    """A deterministic, read-only-on-load bank of seed and custom voices."""

    def __init__(self, seeds_dir: Path | str) -> None:
        self.seeds_dir = Path(seeds_dir)
        self.bank_dir, self.custom_dir = _resolve_paths(self.seeds_dir)
        self._voices: dict[str, dict[str, Any]] = {}
        self._order: list[str] = []
        self.reload()

    def reload(self) -> None:
        self._voices = {}
        self._order = []
        casting = self.bank_dir / "casting.json"
        if casting.is_file():
            self._load_casting(casting)
        self._load_custom()

    def _load_casting(self, casting_path: Path) -> None:
        data = _read_json(casting_path)
        speakers = data.get("speakers") or {}
        if not isinstance(speakers, dict):
            return
        for position, (key, entry) in enumerate(speakers.items(), start=1):
            if not isinstance(entry, dict):
                continue
            gender = normalize_gender(entry.get("gender"))
            age_band = normalize_age_band(entry.get("age_band"), entry.get("age"))
            energy = infer_energy(entry)
            f0 = _as_float(entry.get("median_f0_hz")) or _fallback_f0(gender, energy)
            slug = _slugify(str(entry.get("slug") or key))
            voice_id = slug or f"seed-{position:02d}"
            if voice_id in self._voices:
                voice_id = f"{voice_id}-{position:02d}"
            wav_name = str(entry.get("ref_audio") or f"{slug}.wav")
            wav_path = casting_path.parent / wav_name
            voice = {
                "id": voice_id,
                "name": _generic_name(gender, age_band, energy, position),
                "gender": gender,
                "age_band": age_band,
                "energy": energy,
                "median_f0_hz": round(f0, 1),
                "duration_s": _as_float(entry.get("duration_s")),
                "source": casting_path.parent.name,
                "wav_path": str(wav_path.resolve()) if wav_path.is_file() else None,
                "ref_text": str(entry.get("ref_text") or ""),
                "seed": _as_int(entry.get("seed")),
                "description": _describe(gender, age_band, energy, f0),
                "audio_url": f"/api/voices/{voice_id}/audio",
            }
            self._voices[voice_id] = voice
            self._order.append(voice_id)

    def _load_custom(self) -> None:
        if not self.custom_dir.is_dir():
            return
        paths = sorted(
            (path for path in self.custom_dir.iterdir() if path.suffix.lower() == ".wav"),
            key=lambda path: path.name.lower(),
        )
        for path in paths:
            meta = _read_json(path.with_suffix(".json"))
            name = str(meta.get("name") or path.stem)
            voice_id = str(meta.get("id") or f"custom-{_slugify(name) or _digest(name)}")
            if voice_id in self._voices:
                voice_id = f"{voice_id}-{_digest(str(path))}"
            gender = normalize_gender(meta.get("gender"))
            age_band = normalize_age_band(meta.get("age_band"), meta.get("age"))
            energy = normalize_energy(meta.get("energy")) if meta.get("energy") else "neutral"
            f0 = _as_float(meta.get("median_f0_hz")) or estimate_median_f0_hz(path) or _fallback_f0(gender, energy)
            duration = _as_float(meta.get("duration_s")) or _wav_duration(path)
            self._voices[voice_id] = {
                "id": voice_id,
                "name": name,
                "gender": gender,
                "age_band": age_band,
                "energy": energy,
                "median_f0_hz": round(f0, 1),
                "duration_s": round(duration, 3),
                "source": "custom",
                "wav_path": str(path.resolve()),
                "ref_text": str(meta.get("ref_text") or ""),
                "seed": _as_int(meta.get("seed")),
                "description": str(meta.get("description") or _describe(gender, age_band, energy, f0)),
                "audio_url": f"/api/voices/{voice_id}/audio",
            }
            self._order.append(voice_id)

    def list_voices(self) -> list[dict[str, Any]]:
        return [dict(self._voices[voice_id]) for voice_id in self._order if voice_id in self._voices]

    def get_voice(self, voice_id: str) -> dict[str, Any] | None:
        voice = self._voices.get(str(voice_id))
        return dict(voice) if voice else None

    def narrator_voice(self) -> dict[str, Any] | None:
        return self.get_voice("narrator") or next(
            (voice for voice in self.list_voices() if "旁白" in voice["name"]),
            None,
        )

    def add_custom_voice(
        self,
        name: str,
        wav_bytes: bytes,
        ref_text: str,
        gender: str,
        age_band: str,
        energy: str,
    ) -> dict[str, Any]:
        name = str(name or "").strip()
        if not name:
            raise ValueError("voice name must not be empty")
        if not isinstance(wav_bytes, (bytes, bytearray)) or not wav_bytes:
            raise ValueError("wav_bytes must contain a WAV file")
        ref_text = str(ref_text or "").strip()
        if not ref_text:
            raise ValueError("ref_text must not be empty")
        wav_bytes = bytes(wav_bytes)
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
                frames = reader.getnframes()
                rate = reader.getframerate()
        except (wave.Error, EOFError) as exc:
            raise ValueError("wav_bytes is not a readable PCM WAV file") from exc

        self.custom_dir.mkdir(parents=True, exist_ok=True)
        voice_id = f"custom-{_slugify(name) or _digest(name)}"
        while (self.custom_dir / f"{voice_id}.wav").exists():
            voice_id = f"{voice_id}-{_digest(name + voice_id)}"

        wav_path = self.custom_dir / f"{voice_id}.wav"
        wav_path.write_bytes(wav_bytes)
        gender = normalize_gender(gender)
        age_band = normalize_age_band(age_band)
        energy = normalize_energy(energy)
        f0 = estimate_median_f0_hz(wav_path) or _fallback_f0(gender, energy)
        duration = frames / rate if rate else 0.0
        voice = {
            "id": voice_id,
            "name": name,
            "gender": gender,
            "age_band": age_band,
            "energy": energy,
            "median_f0_hz": round(f0, 1),
            "duration_s": round(duration, 3),
            "source": "custom",
            "wav_path": str(wav_path.resolve()),
            "ref_text": ref_text,
            "seed": None,
            "description": _describe(gender, age_band, energy, f0),
            "audio_url": f"/api/voices/{voice_id}/audio",
        }
        _write_json(wav_path.with_suffix(".json"), {**voice, "wav_path": wav_path.name})
        self._voices[voice_id] = voice
        self._order.append(voice_id)
        return dict(voice)

    def __len__(self) -> int:
        return len(self._voices)


def _resolve_paths(seeds_dir: Path) -> tuple[Path, Path]:
    root = Path(seeds_dir)
    nested = root / "studio-mandarin"
    if (nested / "casting.json").is_file():
        return nested, root / "custom"
    if (root / "casting.json").is_file():
        custom = root.parent / "custom" if root.name == "studio-mandarin" else root / "custom"
        return root, custom
    if nested.is_dir():
        return nested, root / "custom"
    return root, root / "custom"


def _wav_duration(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as reader:
            rate = reader.getframerate()
            return reader.getnframes() / rate if rate else 0.0
    except (wave.Error, EOFError, OSError):
        return 0.0


def estimate_median_f0_hz(path: Path | str) -> float:
    """Estimate median F0 from a 16-bit PCM WAV using normalized autocorrelation."""
    try:
        with wave.open(str(path), "rb") as reader:
            channels = reader.getnchannels()
            width = reader.getsampwidth()
            rate = reader.getframerate()
            frames = reader.readframes(min(reader.getnframes(), max(1, int(rate * 4))))
    except (wave.Error, EOFError, OSError):
        return 0.0
    if width != 2 or rate <= 0 or not frames:
        return 0.0

    samples = array.array("h")
    samples.frombytes(frames[: len(frames) - (len(frames) % 2)])
    if sys.byteorder == "big":
        samples.byteswap()
    if channels > 1:
        samples = samples[::channels]

    step = max(1, rate // 8000)
    signal = [samples[index] / 32768.0 for index in range(0, len(samples), step)]
    sample_rate = rate / step
    frame_len = max(32, int(sample_rate * 0.04))
    if len(signal) < frame_len * 2:
        return 0.0
    min_lag = max(2, int(sample_rate / 400))
    max_lag = min(frame_len - 2, int(sample_rate / 60))
    if max_lag <= min_lag:
        return 0.0

    starts = list(range(0, len(signal) - frame_len, max(1, frame_len // 2)))
    if len(starts) > 60:
        stride = len(starts) / 60.0
        starts = [starts[int(index * stride)] for index in range(60)]

    f0s: list[float] = []
    for start in starts:
        frame = signal[start:start + frame_len]
        mean = sum(frame) / frame_len
        window = [value - mean for value in frame]
        energy = sum(value * value for value in window)
        if energy < 1e-5:
            continue
        best_score = 0.0
        lag_scores: list[tuple[float, int]] = []
        for lag in range(min_lag, max_lag + 1):
            numerator = 0.0
            left = 0.0
            right = 0.0
            limit = frame_len - lag
            for index in range(limit):
                first = window[index]
                second = window[index + lag]
                numerator += first * second
                left += first * first
                right += second * second
            denominator = math.sqrt(left * right)
            if denominator <= 0:
                continue
            score = numerator / denominator
            lag_scores.append((score, lag))
            if score > best_score:
                best_score = score
        # A pure tone correlates equally well at every period multiple; pick the
        # shortest near-best lag so the estimate is not an octave low.
        candidate = min(
            (lag for score, lag in lag_scores if score >= best_score * 0.92),
            default=None,
        )
        if candidate is None and best_score >= 0.3:
            candidate = max(lag_scores, key=lambda item: item[0])[1]
        if candidate and best_score >= 0.3:
            f0s.append(sample_rate / candidate)

    if len(f0s) < 3:
        return 0.0
    return round(statistics.median(f0s), 1)


def infer_gender_from_name(name: str) -> str:
    for hint in _FEMALE_NAME_HINTS:
        if hint in name:
            return "female"
    for hint in _MALE_NAME_HINTS:
        if hint in name:
            return "male"
    return "unknown"
