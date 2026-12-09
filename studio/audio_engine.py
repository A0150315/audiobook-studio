"""Host-side render engine for the audiobook studio.

``AudioEngine`` turns a ``studio-manifest/1`` script into finished audio:

* copies voice seeds into a container clone job and runs ``clone_bridge.py``
  through Docker (WSL on Windows, native Docker elsewhere);
* resumes atomically from ``checkpoint.json`` and reuses WAVs only while their
  sha256, sample count, text hash and voice key still match the plan;
* levels every unit to ``-18 dBFS`` active-speech RMS with a ``-1.5 dBFS``
  peak ceiling while preserving the exact sample count;
* exports per-chapter 192 kbps MP3 (ID3 + optional cover), ``chapters.zip``,
  a chaptered AAC ``book.m4b``, ``book.vtt``, ``audit.json`` and an optional
  Audiobookshelf library copy;
* supports single-unit re-rolls and single-speaker recasts.

Both manifest modes are accepted: ``multi_role`` (narrator + roles) and
``single_narrator`` (every unit is narration spoken by ``narrator``).

Casting entries may use any of ``wav_path``/``ref_audio``, and a
``voice_id``/``id``/``name``/``voice_name`` label; a deterministic seed is
derived per speaker when none is supplied.
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import wave
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

MODEL_ID = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
LANGUAGE = "Chinese"
DEFAULT_CONTAINER = "alexandria-alexandria-1"
DEFAULT_WSL_DISTRO = "Ubuntu"
BRIDGE_PROTOCOL = "studio-clone/1"
CONTEXT_SCHEMA = "studio-render-context/1"
CHECKPOINT_SCHEMA = "studio-checkpoint/1"
AUDIT_SCHEMA = "studio-audit/1"
MANIFEST_SCHEMA = "studio-manifest/1"

SR = 24000
UNIT_PAUSE_MS = 300
CHAPTER_PAUSE_MS = 900
TARGET_ACTIVE_DBFS = -18.0
PEAK_CEILING_DBFS = -1.5
MAX_GAIN_DB = 12.0
GATE_DBFS = -45.0
FRAME_MS = 20
MP3_BITRATE = "192k"
M4B_BITRATE = "128k"
FFMPEG_TIMEOUT = 900.0
CHAPTER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
UNIT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
MARKER_RE = re.compile(r"〔[^〕]*〕")
BRIDGE_OK_RE = re.compile(r"^\[bridge\] ok (\S+) \(([\d.]+)s, seed (\d+)\)$")


class EngineError(RuntimeError):
    """A render, assembly or validation failure."""


class CancelledError(EngineError):
    """Raised when the caller's cancellation event was set."""


ProgressFn = Callable[[str, str, float, dict[str, Any]], None]


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def sha_json(value: Any) -> str:
    return sha_bytes(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def _atomic_replace(temporary: Path, path: Path) -> None:
    # Retry briefly on Windows when Defender or an indexer holds a transient read lock.
    delay = 0.02
    for attempt in range(12):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt >= 11:
                raise
            time.sleep(delay)
            delay = min(0.5, delay * 1.6)


def atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                              encoding="utf-8", newline="\n")
        _atomic_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise EngineError(f"cannot read {path}: {exc}") from exc


def emit(progress: ProgressFn | None, stage: str, label: str, fraction: float, detail: dict[str, Any] | None = None) -> None:
    if progress is None:
        return
    progress(stage, label, max(0.0, min(1.0, float(fraction))), detail or {})


def safe_filename(name: str, fallback: str = "chapter") -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name)).strip(" .")
    return (cleaned[:80] or fallback)


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise CancelledError("render cancelled")


# ---------------------------------------------------------------------------
# WAV reading, leveling and validation
# ---------------------------------------------------------------------------


@dataclass
class WavData:
    samples: array.array
    rate: int
    channels: int
    sampwidth: int
    params: tuple[Any, ...]

    @property
    def frames(self) -> int:
        return len(self.samples) // max(1, self.channels)

    @property
    def duration_s(self) -> float:
        return self.frames / self.rate if self.rate else 0.0


def read_wav(path: Path) -> WavData:
    try:
        with wave.open(str(path), "rb") as handle:
            params = handle.getparams()
            raw = handle.readframes(handle.getnframes())
    except (OSError, EOFError, wave.Error) as exc:
        raise EngineError(f"{path}: not a valid WAV: {exc}") from exc
    if params.sampwidth != 2:
        raise EngineError(f"{path}: expected 16-bit PCM, got {params.sampwidth * 8}-bit")
    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder == "big":
        samples.byteswap()
    return WavData(samples, params.framerate, params.nchannels, params.sampwidth, tuple(params))


def write_wav(path: Path, samples: array.array, params: tuple[Any, ...]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    payload = array.array("h", samples)
    if sys.byteorder == "big":
        payload.byteswap()
    try:
        with wave.open(str(temporary), "wb") as handle:
            handle.setparams(params)
            handle.writeframes(payload.tobytes())
        _atomic_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def parse_wav(path: Path) -> tuple[int, int, str]:
    """Return ``(samples, duration_ms, sha256)`` for a 24 kHz mono PCM16 WAV."""
    data = read_wav(path)
    if (data.channels, data.sampwidth, data.rate) != (1, 2, SR):
        raise EngineError(f"{path}: expected 24000 Hz mono PCM16")
    frames = data.frames
    if frames <= 0:
        raise EngineError(f"{path}: empty WAV")
    return frames, int(round(frames * 1000.0 / SR)), sha_file(path)


def _frame_rms(samples: array.array, frame_len: int) -> list[float]:
    values: list[float] = []
    for start in range(0, len(samples), frame_len):
        chunk = samples[start:start + frame_len]
        if chunk:
            values.append(math.sqrt(sum(value * value for value in chunk) / len(chunk)))
    return values


def active_rms_dbfs(samples: array.array, rate: int = SR, *, frame_ms: int = FRAME_MS,
                    gate_dbfs: float = GATE_DBFS) -> float:
    """Active-speech RMS in dBFS: silent frames below the gate are ignored."""
    if not samples:
        return -120.0
    frame_len = max(1, int(rate * frame_ms / 1000.0))
    frame_rms = _frame_rms(samples, frame_len)
    gate = 32767.0 * (10.0 ** (gate_dbfs / 20.0))
    active = [value for value in frame_rms if value >= gate]
    if not active and frame_rms:
        ranked = sorted(frame_rms)
        active = ranked[len(ranked) // 2:]
    if not active:
        return -120.0
    mean = math.sqrt(sum(value * value for value in active) / len(active))
    return 20.0 * math.log10(mean / 32767.0) if mean > 0 else -120.0


def peak_dbfs(samples: array.array) -> float:
    peak = max((abs(value) for value in samples), default=0)
    return 20.0 * math.log10(peak / 32767.0) if peak > 0 else -120.0


def level_pcm(samples: array.array, rate: int = SR, *, target_dbfs: float = TARGET_ACTIVE_DBFS,
              peak_ceiling_dbfs: float = PEAK_CEILING_DBFS, max_gain_db: float = MAX_GAIN_DB,
              frame_ms: int = FRAME_MS, gate_dbfs: float = GATE_DBFS) -> tuple[array.array, float]:
    """Level active speech to ``target_dbfs`` without exceeding the peak ceiling."""
    if not samples:
        return array.array("h"), 0.0
    current_rms = active_rms_dbfs(samples, rate, frame_ms=frame_ms, gate_dbfs=gate_dbfs)
    peak = max(abs(value) for value in samples)
    target_rms = 32767.0 * (10.0 ** (target_dbfs / 20.0))
    ceiling = 32767.0 * (10.0 ** (peak_ceiling_dbfs / 20.0))
    reference = 32767.0 * (10.0 ** (current_rms / 20.0))
    if reference <= 1.0 or peak <= 0:
        gain = 1.0
    else:
        limit = 10.0 ** (max_gain_db / 20.0)
        gain = max(1.0 / limit, min(limit, target_rms / reference))
        if peak * gain > ceiling:
            gain = ceiling / peak
    gained = array.array("h", (max(-32768, min(32767, int(round(value * gain)))) for value in samples))
    return gained, 20.0 * math.log10(gain) if gain > 0 else 0.0


def level_wav(src: Path, dst: Path, **options: Any) -> dict[str, Any]:
    """Level one WAV and write it to ``dst`` preserving the exact sample count."""
    data = read_wav(src)
    before = active_rms_dbfs(data.samples, data.rate)
    leveled, gain_db = level_pcm(data.samples, data.rate, **options)
    if len(leveled) != len(data.samples):
        raise EngineError(f"{src}: leveling changed the sample count")
    write_wav(dst, leveled, data.params)
    return {
        "samples": len(leveled),
        "gain_db": round(gain_db, 3),
        "rms_dbfs_before": round(before, 3),
        "rms_dbfs_after": round(active_rms_dbfs(leveled, data.rate), 3),
        "peak_dbfs_after": round(peak_dbfs(leveled), 3),
    }


# ---------------------------------------------------------------------------
# Manifest, casting and plan normalization
# ---------------------------------------------------------------------------


def _speaker_name(roles: dict[str, Any], speaker: str, fallback: str | None = None) -> str:
    role = roles.get(speaker) if isinstance(roles, dict) else None
    if isinstance(role, dict):
        return str(role.get("name") or role.get("role_name") or fallback or speaker)
    return fallback or speaker


def normalize_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Validate a ``studio-manifest/1`` document and normalize its units."""
    if not isinstance(manifest, dict):
        raise EngineError("manifest must be an object")
    schema = manifest.get("schema")
    if schema != MANIFEST_SCHEMA:
        raise EngineError(f"manifest schema must be {MANIFEST_SCHEMA!r}")
    mode = manifest.get("mode")
    if mode not in ("multi_role", "single_narrator"):
        raise EngineError("manifest mode must be 'multi_role' or 'single_narrator'")
    roles = manifest.get("roles") or {}
    if not isinstance(roles, dict):
        raise EngineError("manifest roles must be an object")
    raw_chapters = manifest.get("chapters")
    if not isinstance(raw_chapters, list) or not raw_chapters:
        raise EngineError("manifest has no chapters")
    chapters: list[dict[str, Any]] = []
    seen_chapters: set[str] = set()
    for position, raw in enumerate(raw_chapters, 1):
        if not isinstance(raw, dict):
            raise EngineError("manifest chapters must be objects")
        chapter_id = raw.get("id") or raw.get("chapter_id")
        if not isinstance(chapter_id, str) or not CHAPTER_ID_RE.match(chapter_id):
            raise EngineError(f"unsafe chapter id {chapter_id!r}")
        if chapter_id in seen_chapters:
            raise EngineError(f"duplicate chapter id {chapter_id!r}")
        seen_chapters.add(chapter_id)
        raw_units = raw.get("units")
        if not isinstance(raw_units, list) or not raw_units:
            raise EngineError(f"chapter {chapter_id!r} has no units")
        units: list[dict[str, Any]] = []
        seen_units: set[str] = set()
        for number, item in enumerate(raw_units, 1):
            if not isinstance(item, dict):
                raise EngineError(f"chapter {chapter_id!r} has a non-object unit")
            key = item.get("key") or f"u-{number:04d}"
            if not isinstance(key, str) or not UNIT_KEY_RE.match(key):
                raise EngineError(f"chapter {chapter_id!r} has an unsafe unit key {key!r}")
            if key in seen_units:
                raise EngineError(f"chapter {chapter_id!r} has duplicate unit key {key!r}")
            seen_units.add(key)
            text = item.get("text")
            if not isinstance(text, str) or not text.strip():
                raise EngineError(f"{chapter_id}/{key}: empty text")
            spoken = item.get("spoken_text")
            if spoken is not None and (not isinstance(spoken, str) or not spoken.strip()):
                spoken = None
            kind = item.get("kind") or "narration"
            if kind not in ("narration", "dialogue"):
                raise EngineError(f"{chapter_id}/{key}: kind must be narration or dialogue")
            speaker = item.get("speaker")
            if kind == "narration":
                speaker = "narrator"
            elif not isinstance(speaker, str) or not speaker.strip():
                raise EngineError(f"{chapter_id}/{key}: dialogue needs a speaker")
            if mode == "single_narrator":
                speaker = "narrator"
            role_name = item.get("role_name") or _speaker_name(roles, speaker)
            units.append({
                "key": key,
                "kind": kind,
                "speaker": speaker,
                "role_name": role_name,
                "text": text,
                "spoken_text": spoken,
            })
        chapters.append({
            "id": chapter_id,
            "index": int(raw.get("index") or position),
            "part": str(raw.get("part") or ""),
            "title": str(raw.get("title") or chapter_id),
            "units": units,
        })
    book = manifest.get("book") if isinstance(manifest.get("book"), dict) else {}
    return {
        "schema": MANIFEST_SCHEMA,
        "book": dict(book),
        "mode": mode,
        "roles": roles,
        "chapters": chapters,
        "review_summary": manifest.get("review_summary") or {},
    }


def _resolve_seed(entry: dict[str, Any], speaker: str) -> int:
    seed = entry.get("seed")
    if seed is None:
        seed = int(hashlib.sha256(speaker.encode()).hexdigest()[:8], 16) % 100000
    if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
        raise EngineError(f"speaker {speaker!r} seed must be an int >= 0")
    return seed


def _resolve_wav(entry: dict[str, Any], seeds_dir: Path | None) -> Path:
    raw = entry.get("wav_path") or entry.get("ref_audio") or entry.get("path")
    if not isinstance(raw, str) or not raw.strip():
        raise EngineError("casting entry needs a wav_path or ref_audio")
    candidate = Path(raw)
    lookups = [candidate] if candidate.is_absolute() else (
        [seeds_dir / candidate, Path.cwd() / candidate] if seeds_dir else [Path.cwd() / candidate]
    )
    for item in lookups:
        if item.is_file() and item.stat().st_size > 44:
            return item.resolve()
    raise EngineError(f"voice reference WAV not found: {raw}")


def normalize_voice_entry(speaker: str, entry: dict[str, Any], manifest: dict[str, Any],
                          seeds_dir: Path | None = None) -> dict[str, Any]:
    """Normalize one casting entry (shared by casting, re-roll and recast)."""
    if not isinstance(entry, dict):
        raise EngineError(f"casting entry for {speaker!r} must be an object")
    roles = manifest.get("roles") or {}
    wav_path = _resolve_wav(entry, seeds_dir)
    ref_text = entry.get("ref_text") or entry.get("transcript")
    if not isinstance(ref_text, str) or not ref_text.strip():
        raise EngineError(f"speaker {speaker!r} needs a non-empty ref_text")
    if MARKER_RE.search(ref_text):
        raise EngineError(f"speaker {speaker!r} ref_text contains a footnote marker")
    voice_id = str(entry.get("voice_id") or entry.get("id") or entry.get("voice") or speaker)
    voice_name = str(entry.get("voice_name") or entry.get("name") or entry.get("role_name")
                     or _speaker_name(roles, speaker))
    return {
        "speaker_id": speaker,
        "voice_id": voice_id,
        "voice_name": voice_name,
        "role_name": _speaker_name(roles, speaker, str(entry.get("role_name") or voice_name)),
        "gender": str(entry.get("gender") or ""),
        "age_band": str(entry.get("age_band") or ""),
        "energy": str(entry.get("energy") or ""),
        "rationale": str(entry.get("rationale") or ""),
        "wav_path": str(wav_path),
        "ref_text": ref_text.strip(),
        "seed": _resolve_seed(entry, speaker),
        "ref_audio_sha256": sha_file(wav_path),
    }


def normalize_casting(casting: Any, manifest: dict[str, Any], seeds_dir: Path | None = None,
                      overrides: dict[str, dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Normalize casting entries for every speaker the manifest uses."""
    if not isinstance(casting, dict):
        raise EngineError("casting must be an object")
    entries = casting
    for wrapper in ("speakers", "casting", "voices", "voice_config"):
        if isinstance(casting.get(wrapper), dict):
            entries = casting[wrapper]
            break
    used = sorted({unit["speaker"] for chapter in manifest["chapters"] for unit in chapter["units"]})
    normalized: dict[str, dict[str, Any]] = {}
    for speaker in used:
        entry = entries.get(speaker)
        if not isinstance(entry, dict) and speaker == "narrator" and len(entries) == 1:
            entry = next(iter(entries.values()))
        if not isinstance(entry, dict):
            raise EngineError(f"no casting entry for speaker {speaker!r}")
        merged = dict(entry)
        if overrides and speaker in overrides:
            merged.update(overrides[speaker])
        normalized[speaker] = normalize_voice_entry(speaker, merged, manifest, seeds_dir)
    return normalized


def build_plan(manifest: dict[str, Any], casting: dict[str, dict[str, Any]], *, batch_size: int = 3,
               unit_voice: dict[str, dict[str, Any]] | None = None,
               cover_path: str | None = None) -> dict[str, Any]:
    """Build the immutable render plan (text/voice hashes, seeds, outputs)."""
    if not 1 <= int(batch_size) <= 8:
        raise EngineError("batch_size must be in 1..8")
    unit_voice = unit_voice or {}
    chapters: list[dict[str, Any]] = []
    for chapter in manifest["chapters"]:
        units: list[dict[str, Any]] = []
        for unit in chapter["units"]:
            entry = casting[unit["speaker"]]
            override = unit_voice.get(f"{chapter['id']}/{unit['key']}")
            if override:
                seed = _resolve_seed(override, unit["speaker"])
                voice_key = sha_json({
                    "model": MODEL_ID, "language": LANGUAGE, "speaker": unit["speaker"],
                    "voice": override.get("voice_id") or override.get("id") or unit["speaker"],
                    "seed": seed, "ref_audio_sha256": override.get("ref_audio_sha256"),
                    "ref_text_sha256": sha_bytes(str(override.get("ref_text") or "").encode()),
                })
                voice_id = str(override.get("voice_id") or override.get("id") or entry["voice_id"])
            else:
                seed = entry["seed"]
                voice_key = sha_json({
                    "model": MODEL_ID, "language": LANGUAGE, "speaker": unit["speaker"],
                    "voice": entry["voice_id"], "seed": seed,
                    "ref_audio_sha256": entry["ref_audio_sha256"],
                    "ref_text_sha256": sha_bytes(entry["ref_text"].encode()),
                })
                voice_id = entry["voice_id"]
            units.append({
                **unit,
                "seed": seed,
                "voice_id": voice_id,
                "voice_key": voice_key,
                "text_sha256": sha_bytes(unit["text"].encode()),
                "spoken_sha256": sha_bytes((unit["spoken_text"] or unit["text"]).encode()),
                "output": f"audio/units/{chapter['id']}/{unit['key']}.wav",
            })
        chapters.append({**chapter, "units": units})
    return {
        "schema": "studio-plan/1",
        "model": MODEL_ID,
        "language": LANGUAGE,
        "batch_size": int(batch_size),
        "book": manifest["book"],
        "mode": manifest["mode"],
        "roles": manifest["roles"],
        "cover_path": cover_path,
        "casting": {speaker: dict(entry) for speaker, entry in casting.items()},
        "chapters": chapters,
    }


def _entry(checkpoint: dict[str, Any], chapter_id: str, unit_key: str) -> dict[str, Any]:
    entry = checkpoint.get("units", {}).get(f"{chapter_id}/{unit_key}")
    if not isinstance(entry, dict):
        raise EngineError(f"checkpoint has no entry for {chapter_id}/{unit_key}")
    return entry


def _iter_units(plan: dict[str, Any]):
    for chapter in plan["chapters"]:
        for unit in chapter["units"]:
            yield chapter, unit


def load_checkpoint(out_dir: Path, plan: dict[str, Any]) -> tuple[dict[str, Any], Path]:
    path = out_dir / "checkpoint.json"
    checkpoint: dict[str, Any] = {"schema": CHECKPOINT_SCHEMA, "units": {}}
    if path.is_file():
        raw = load_json(path)
        if not isinstance(raw, dict) or raw.get("schema") != CHECKPOINT_SCHEMA:
            raise EngineError(f"{path}: unsupported or corrupt checkpoint")
        checkpoint = raw
        checkpoint.setdefault("units", {})
    changed = False
    for chapter, unit in _iter_units(plan):
        key = f"{chapter['id']}/{unit['key']}"
        entry = checkpoint["units"].get(key)
        if not isinstance(entry, dict):
            checkpoint["units"][key] = {
                "status": "pending", "attempts": 0, "error": None, "audio": None,
                "audio_sha256": None, "samples": 0, "duration_ms": 0,
                "speaker": unit["speaker"], "seed": unit["seed"],
                "render_seed": None, "voice_key": unit["voice_key"],
                "text_sha256": unit["text_sha256"],
            }
            changed = True
    if changed or not path.is_file():
        atomic_json(path, checkpoint)
    return checkpoint, path


def verify_checkpoint(out_dir: Path, checkpoint: dict[str, Any], path: Path, plan: dict[str, Any]) -> None:
    """Demote ok entries whose audio, text or voice identity no longer matches."""
    changed = False
    for chapter, unit in _iter_units(plan):
        entry = _entry(checkpoint, chapter["id"], unit["key"])
        if entry.get("status") != "ok":
            continue
        samples = digest = None
        try:
            samples, _, digest = parse_wav(out_dir / str(entry.get("audio")))
        except (EngineError, TypeError):
            samples, digest = None, None
        if (samples != entry.get("samples") or digest != entry.get("audio_sha256")
                or entry.get("voice_key") != unit["voice_key"]
                or entry.get("text_sha256") != unit["text_sha256"]):
            entry.update({"status": "pending", "audio": None, "audio_sha256": None,
                          "samples": 0, "duration_ms": 0, "error": None})
            changed = True
    if changed:
        atomic_json(path, checkpoint)


def pending_units(plan: dict[str, Any], checkpoint: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [(chapter, unit) for chapter, unit in _iter_units(plan)
            if _entry(checkpoint, chapter["id"], unit["key"]).get("status") != "ok"]


# ---------------------------------------------------------------------------
# Container synthesis
# ---------------------------------------------------------------------------


def docker_tts_available(container: str | None = None, timeout: float = 8.0) -> bool:
    try:
        return ContainerSynthesizer(container=container, timeout=timeout).available()
    except Exception:  # noqa: BLE001 - health probes never raise
        return False


class ContainerSynthesizer:
    """Upload a clone job, run ``clone_bridge.py`` and copy the WAVs back."""

    def __init__(self, *, container: str | None = None, distro: str | None = None,
                 bridge_path: Path | None = None, timeout: float | None = None) -> None:
        self.container = container or os.environ.get("AUDIOBOOK_TTS_CONTAINER", DEFAULT_CONTAINER)
        self.distro = distro or os.environ.get("AUDIOBOOK_WSL_DISTRO", DEFAULT_WSL_DISTRO)
        self.bridge_path = (bridge_path or Path(__file__).resolve().with_name("clone_bridge.py")).resolve()
        self.timeout = timeout

    @property
    def native(self) -> bool:
        return os.name != "nt"

    def _base(self) -> list[str]:
        if self.native:
            return ["docker"]
        return ["wsl", "-d", self.distro, "--", "docker"]

    def _host_path(self, path: Path) -> str:
        resolved = path.resolve()
        if self.native:
            return str(resolved)
        match = re.match(r"^([A-Za-z]):[\\/](.*)$", str(resolved))
        if not match:
            raise EngineError(f"cannot expose Windows path to WSL: {resolved}")
        return "/mnt/" + match.group(1).lower() + "/" + match.group(2).replace("\\", "/")

    def _run(self, args: list[str], timeout: float, what: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run([*self._base(), *args], capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EngineError(f"{what}: {exc}") from exc

    def available(self) -> bool:
        if not self.bridge_path.is_file():
            return False
        result = self._run(["inspect", "--format", "{{.State.Running}}", self.container],
                           self.timeout or 8.0, "docker inspect")
        return result.returncode == 0 and result.stdout.strip().lower() == "true"

    def synthesize(self, job_dir: Path, on_progress: ProgressFn | None = None,
                   cancel: threading.Event | None = None) -> dict[str, dict[str, Any]]:
        job = load_json(job_dir / "job.json")
        units = job.get("units") or []
        remote = f"/tmp/audiobook-studio/{job_dir.name}"
        (job_dir / "out").mkdir(parents=True, exist_ok=True)
        for source, target, what, limit in (
            (f"{self._host_path(job_dir)}/.", f"{self.container}:{remote}", "docker cp job", 600.0),
            (self._host_path(self.bridge_path), f"{self.container}:{remote}/bridge.py", "docker cp bridge", 300.0),
        ):
            self._run(["exec", self.container, "mkdir", "-p", remote], 60.0, "mkdir remote")
            copied = self._run(["cp", source, target], limit, what)
            if copied.returncode != 0:
                raise EngineError(f"{what} failed: {(copied.stderr or copied.stdout or '').strip()[-500:]}")

        log_queue: queue.Queue[str | None] = queue.Queue()
        command = [*self._base(), "exec", self.container, "python", f"{remote}/bridge.py", f"{remote}/job.json"]
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                       encoding="utf-8", errors="replace", bufsize=1)
        except OSError as exc:
            self._run(["exec", self.container, "rm", "-rf", remote], 60.0, "rm remote")
            raise EngineError(f"cannot start the clone bridge: {exc}") from exc

        def reader() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                log_queue.put(line)
            log_queue.put(None)

        thread = threading.Thread(target=reader, name="clone-bridge-log", daemon=True)
        thread.start()
        done = 0
        total = max(1, len(units))
        deadline = time.monotonic() + (self.timeout or max(1800.0, len(units) * 120.0 + 900.0))
        cancelled = False
        try:
            while True:
                if cancel is not None and cancel.is_set():
                    cancelled = True
                    process.terminate()
                    break
                if time.monotonic() > deadline:
                    process.terminate()
                    raise EngineError("clone bridge timed out")
                try:
                    line = log_queue.get(timeout=0.2)
                except queue.Empty:
                    if process.poll() is not None and not thread.is_alive():
                        break
                    continue
                if line is None:
                    break
                match = BRIDGE_OK_RE.match(line.strip())
                if match:
                    done += 1
                    emit(on_progress, "synthesize", f"容器合成中 {done}/{total} 句...", done / total,
                         {"bridge_key": match.group(1), "duration_s": float(match.group(2)),
                          "seed": int(match.group(3)), "done": done, "total": total})
            try:
                process.wait(timeout=60.0)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                raise EngineError("clone bridge did not exit after finishing") from exc
        finally:
            if process.poll() is None:
                process.kill()
            thread.join(timeout=5.0)
            if cancelled:
                self._run(["exec", self.container, "pkill", "-f", f"{remote}/bridge.py"], 15.0, "pkill bridge")
            try:
                self._run(["exec", self.container, "mkdir", "-p", f"{remote}/out"], 30.0, "mkdir out")
                self._run(["cp", f"{self.container}:{remote}/out/.", self._host_path(job_dir / "out")],
                          900.0, "docker cp out")
                self._run(["cp", f"{self.container}:{remote}/results.jsonl", self._host_path(job_dir)],
                          120.0, "docker cp results")
            except EngineError:
                pass
            finally:
                self._run(["exec", self.container, "rm", "-rf", remote], 60.0, "rm remote")
        if cancelled:
            raise CancelledError("render cancelled")
        results: dict[str, dict[str, Any]] = {}
        results_path = job_dir / "results.jsonl"
        if results_path.is_file():
            for line in results_path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and isinstance(item.get("key"), str):
                    results[item["key"]] = item
        if process.returncode not in (0, 2) and not results:
            raise EngineError(f"clone bridge exited {process.returncode} without results")
        return results


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class AudioEngine:
    """Render, re-roll and recast with a pluggable synthesizer."""

    def __init__(self, *, synthesizer: Any | None = None, ffmpeg: str = "ffmpeg",
                 ffprobe: str = "ffprobe", container: str | None = None,
                 batch_size: int = 3) -> None:
        self.synthesizer = synthesizer if synthesizer is not None else ContainerSynthesizer(container=container)
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.batch_size = int(batch_size)

    # -- command helpers ---------------------------------------------------

    def _ff(self, args: list[str], what: str, timeout: float = FFMPEG_TIMEOUT) -> None:
        try:
            result = subprocess.run([self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EngineError(f"{what}: {exc}") from exc
        if result.returncode != 0:
            raise EngineError(f"{what}: ffmpeg exited {result.returncode}: {(result.stderr or '').strip()[-700:]}")

    def _probe(self, path: Path) -> dict[str, Any]:
        try:
            result = subprocess.run(
                [self.ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                 "-show_chapters", str(path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120.0, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EngineError(f"ffprobe {path.name}: {exc}") from exc
        if result.returncode != 0:
            raise EngineError(f"ffprobe failed for {path}: {(result.stderr or '').strip()[-600:]}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise EngineError(f"ffprobe returned invalid JSON for {path}") from exc

    def _silence(self, path: Path, ms: int) -> tuple[int, int, str]:
        self._ff(["-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=mono", "-t", f"{ms / 1000:.3f}",
                  "-c:a", "pcm_s16le", str(path)], f"silence {ms}ms")
        info = parse_wav(path)
        if info[0] != int(round(ms * SR / 1000.0)):
            raise EngineError(f"{path}: silence sample count {info[0]} is wrong")
        return info

    def _concat(self, path: Path, files: list[Path], what: str) -> tuple[int, int, str]:
        listing = path.with_suffix(".ffconcat")
        lines = ["ffconcat version 1.0"]
        for item in files:
            lines.append("file '" + item.resolve().as_posix().replace("'", "'\\''") + "'")
        listing.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        self._ff(["-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(path)], what)
        return parse_wav(path)

    def _chapter_mp3(self, wav: Path, mp3: Path, *, title: str, album: str, track: str,
                     cover: Path | None) -> None:
        args = ["-i", str(wav)]
        if cover is not None:
            args += ["-i", str(cover)]
        args += ["-map", "0:a"]
        if cover is not None:
            args += ["-map", "1:v", "-c:v", "mjpeg", "-id3v2_version", "3",
                     "-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]
        # MPEG-2 caps 24 kHz Layer III at 160 kbps; resample so 192 kbps is real.
        args += ["-c:a", "libmp3lame", "-ar", "48000", "-b:a", MP3_BITRATE,
                 "-metadata", f"title={title}", "-metadata", f"album={album}",
                 "-metadata", "artist=audiobook-studio", "-metadata", "album_artist=Qwen3-TTS Base voice clone",
                 "-metadata", "genre=Audiobook", "-metadata", f"track={track}", str(mp3)]
        mp3.parent.mkdir(parents=True, exist_ok=True)
        self._ff(args, f"encode MP3 {mp3.name}")

    def _write_ffmetadata(self, path: Path, title: str, chapters: list[dict[str, Any]]) -> None:
        def escape(value: str) -> str:
            for token in ("\\", "=", ";", "#"):
                value = value.replace(token, "\\" + token)
            return value.replace("\r", " ").replace("\n", " ")

        lines = [";FFMETADATA1", f"title={escape(title)}", "artist=audiobook-studio",
                 "album_artist=Qwen3-TTS Base voice clone", "genre=Audiobook", ""]
        for chapter in chapters:
            lines.extend(["[CHAPTER]", "TIMEBASE=1/1000", f"START={chapter['start_ms']}",
                          f"END={chapter['end_ms']}", f"title={escape(chapter['title'])}", ""])
        path.write_text("\n".join(lines), encoding="utf-8", newline="\n")

    def _encode_m4b(self, full_wav: Path, chapters: list[dict[str, Any]], title: str,
                    cover: Path | None) -> dict[str, Any]:
        metadata = full_wav.with_name("book.ffmeta")
        self._write_ffmetadata(metadata, title, chapters)
        m4b = full_wav.parent.parent.parent / "book.m4b"
        args = ["-i", str(full_wav)]
        metadata_index = 1
        if cover is not None:
            args += ["-i", str(cover)]
            metadata_index = 2
        args += ["-i", str(metadata), "-map", "0:a"]
        if cover is not None:
            args += ["-map", "1:v", "-c:v", "mjpeg", "-disposition:v", "attached_pic"]
        args += ["-map_metadata", str(metadata_index), "-map_chapters", str(metadata_index),
                 "-metadata:s:a:0", "language=zho",
                 "-c:a", "aac", "-b:a", M4B_BITRATE, "-movflags", "+faststart", "-f", "mp4", str(m4b)]
        self._ff(args, "encode M4B")
        probe = self._probe(m4b)
        streams = [stream for stream in probe.get("streams") or [] if stream.get("codec_type") == "audio"]
        if len(streams) != 1 or streams[0].get("codec_name") != "aac":
            raise EngineError(f"{m4b}: expected one AAC audio stream")
        if int(streams[0].get("sample_rate", 0)) != SR or int(streams[0].get("channels", 0)) != 1:
            raise EngineError(f"{m4b}: unexpected audio stream format")
        probed = probe.get("chapters") or []
        if len(probed) != len(chapters):
            raise EngineError(f"{m4b}: expected {len(chapters)} chapters, found {len(probed)}")
        titles = [chapter.get("tags", {}).get("title") for chapter in probed]
        if titles != [chapter["title"] for chapter in chapters]:
            raise EngineError(f"{m4b}: chapter titles/order mismatch")
        starts = [float(chapter.get("start_time", 0)) for chapter in probed]
        for actual, expected in zip(starts, chapters):
            if abs(actual * 1000.0 - expected["start_ms"]) > 80.0:
                raise EngineError(f"{m4b}: chapter {expected['title']!r} starts at {actual * 1000:.0f}ms")
        probe["_path"] = str(m4b)
        probe["_sha256"] = sha_file(m4b)
        return probe

    # -- workspace / plan --------------------------------------------------

    def _load_context(self, out_dir: Path) -> dict[str, Any]:
        path = out_dir / "context.json"
        if not path.is_file():
            raise EngineError(f"no render context in {out_dir}; run render first")
        context = load_json(path)
        if not isinstance(context, dict) or context.get("schema") != CONTEXT_SCHEMA:
            raise EngineError(f"{path}: unsupported render context")
        return context

    def _plan(self, context: dict[str, Any]) -> dict[str, Any]:
        options = context.get("options") or {}
        return build_plan(context["manifest"], context["casting"],
                          batch_size=options.get("batch_size", self.batch_size),
                          unit_voice=context.get("unit_voice") or {},
                          cover_path=options.get("cover_path"))

    def _prepare_synth_job(self, out_dir: Path, plan: dict[str, Any],
                           pending: list[tuple[dict[str, Any], dict[str, Any]]],
                           seed_overrides: dict[str, int] | None = None,
                           voice_overrides: dict[str, dict[str, Any]] | None = None) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        job_dir = out_dir / "work" / "clone" / f"{stamp}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        (job_dir / "seeds").mkdir(parents=True)
        (job_dir / "out").mkdir(parents=True)
        seed_overrides = seed_overrides or {}
        voice_overrides = voice_overrides or {}
        voice_config: dict[str, dict[str, Any]] = {}
        mapping: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        units: list[dict[str, Any]] = []
        for index, speaker in enumerate(sorted({unit["speaker"] for _, unit in pending})):
            entry = plan["casting"][speaker]
            override = voice_overrides.get(speaker) or {}
            source = Path(override.get("wav_path") or entry["wav_path"])
            name = f"{index:02d}-{safe_filename(source.stem, 'seed')}{source.suffix.lower() or '.wav'}"
            shutil.copy2(source, job_dir / "seeds" / name)
            base_seed = int(seed_overrides.get(speaker, override.get("seed", entry["seed"])))
            voice_config[speaker] = {
                "type": "clone",
                "ref_audio": name,
                "ref_text": str(override.get("ref_text") or entry["ref_text"]),
                "seed": base_seed,
            }
        for chapter, unit in pending:
            key = f"{chapter['id']}--{unit['key']}"
            mapping[key] = (chapter, unit)
            text = unit["spoken_text"] or unit["text"]
            if MARKER_RE.search(text):
                raise EngineError(f"{chapter['id']}/{unit['key']}: still speaks a footnote marker")
            units.append({"key": key, "speaker": unit["speaker"], "text": text, "output": f"out/{key}.wav"})
        job = {
            "protocol": BRIDGE_PROTOCOL,
            "model": MODEL_ID,
            "language": LANGUAGE,
            "batch_size": int(plan.get("batch_size") or self.batch_size),
            "voice_config": voice_config,
            "units": units,
        }
        atomic_json(job_dir / "job.json", job)
        return job_dir, mapping, job

    def _record(self, out_dir: Path, checkpoint: dict[str, Any], checkpoint_path: Path, job_dir: Path,
                chapter: dict[str, Any], unit: dict[str, Any], result: dict[str, Any],
                *, persist: bool = True) -> bool:
        entry = _entry(checkpoint, chapter["id"], unit["key"])
        entry["attempts"] = int(entry.get("attempts") or 0) + int(result.get("attempts") or 1)
        if result.get("ok") is True and isinstance(result.get("path"), str):
            source = (job_dir / result["path"]).resolve()
            try:
                source.relative_to(job_dir.resolve())
            except ValueError as exc:
                raise EngineError(f"bridge returned a path outside its job: {result['path']}") from exc
            destination = out_dir / unit["output"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            samples, duration, digest = parse_wav(destination)
            entry.update({
                "status": "ok", "error": None, "audio": unit["output"], "audio_sha256": digest,
                "samples": samples, "duration_ms": duration,
                "render_seed": int(result.get("seed", entry.get("seed") or unit["seed"])),
                "speaker": unit["speaker"], "voice_key": unit["voice_key"],
                "text_sha256": unit["text_sha256"],
            })
            if persist:
                atomic_json(checkpoint_path, checkpoint)
            return True
        entry.update({"status": "failed", "error": str(result.get("error") or "unit was not rendered")[:800]})
        if persist:
            atomic_json(checkpoint_path, checkpoint)
        return False

    def _render_pending(self, out_dir: Path, plan: dict[str, Any], checkpoint: dict[str, Any],
                        checkpoint_path: Path, pending: list[tuple[dict[str, Any], dict[str, Any]]],
                        *, progress: ProgressFn | None, cancel: threading.Event | None,
                        base_fraction: float = 0.02, span: float = 0.83,
                        seed_overrides: dict[str, int] | None = None,
                        voice_overrides: dict[str, dict[str, Any]] | None = None) -> int:
        if not pending:
            return 0
        job_dir, mapping, _ = self._prepare_synth_job(out_dir, plan, pending,
                                                      seed_overrides=seed_overrides,
                                                      voice_overrides=voice_overrides)
        total = len(pending)
        chapter_done: dict[str, int] = {}
        chapter_total: dict[str, int] = {}
        for chapter in plan["chapters"]:
            chapter_total[chapter["id"]] = len(chapter["units"])
            chapter_done[chapter["id"]] = sum(
                1 for unit in chapter["units"]
                if _entry(checkpoint, chapter["id"], unit["key"]).get("status") == "ok")

        def synth_progress(stage: str, label: str, fraction: float, detail: dict[str, Any]) -> None:
            bridge_key = detail.get("bridge_key")
            chapter, unit = mapping.get(str(bridge_key), (None, None)) if bridge_key else (None, None)
            info = dict(detail)
            if unit is not None:
                info.update({"chapter_id": chapter["id"], "unit_key": unit["key"],
                             "speaker": unit["speaker"], "status": "rendering"})
            emit(progress, "render", label, base_fraction + span * fraction, info)

        try:
            results = self.synthesizer.synthesize(job_dir, on_progress=synth_progress, cancel=cancel)
            _check_cancel(cancel)
            rendered = 0
            done = 0
            dirty = False
            try:
                for bridge_key, (chapter, unit) in mapping.items():
                    _check_cancel(cancel)
                    result = results.get(bridge_key) or {"ok": False, "error": "clone bridge returned no result"}
                    ok = self._record(out_dir, checkpoint, checkpoint_path, job_dir, chapter, unit, result,
                                      persist=False)
                    dirty = True
                    done += 1
                    rendered += 1 if ok else 0
                    if done % 25 == 0 or done == total:
                        atomic_json(checkpoint_path, checkpoint)
                        dirty = False
                    if ok:
                        chapter_done[chapter["id"]] = chapter_done.get(chapter["id"], 0) + 1
                    entry = _entry(checkpoint, chapter["id"], unit["key"])
                    emit(progress, "render", f"已完成 {done}/{total} 句", base_fraction + span * (done / total), {
                        "chapter_id": chapter["id"], "unit_key": unit["key"], "speaker": unit["speaker"],
                        "status": entry.get("status"), "duration_s": round(entry.get("duration_ms", 0) / 1000.0, 3),
                        "audio": entry.get("audio") if entry.get("status") == "ok" else None,
                        "units_done": done, "units_total": total,
                        "chapter_units_done": chapter_done.get(chapter["id"], 0),
                        "chapter_units_total": chapter_total.get(chapter["id"], 0),
                    })
            finally:
                if dirty:
                    atomic_json(checkpoint_path, checkpoint)
        finally:
            if not os.environ.get("AUDIOBOOK_KEEP_CLONE_WORK"):
                shutil.rmtree(job_dir, ignore_errors=True)
        return rendered

    # -- packaging ---------------------------------------------------------

    def _timeline(self, plan: dict[str, Any], checkpoint: dict[str, Any]):
        unit_gap = int(round(UNIT_PAUSE_MS * SR / 1000.0))
        chapter_gap = int(round(CHAPTER_PAUSE_MS * SR / 1000.0))
        cursor = 0
        cues: list[dict[str, Any]] = []
        for chapter in plan["chapters"]:
            for index, unit in enumerate(chapter["units"]):
                entry = _entry(checkpoint, chapter["id"], unit["key"])
                samples = int(entry.get("samples") or 0)
                if entry.get("status") != "ok" or samples <= 0:
                    raise EngineError(f"cannot assemble: {chapter['id']}/{unit['key']} is not rendered")
                cues.append({"chapter": chapter, "unit": unit, "start": cursor, "end": cursor + samples})
                cursor += samples
                if index + 1 < len(chapter["units"]):
                    cursor += unit_gap
            if chapter["id"] != plan["chapters"][-1]["id"]:
                cursor += chapter_gap
        return cues, cursor

    @staticmethod
    def _timestamp(samples: int) -> str:
        hours, rest = divmod(int(round(samples * 1000.0 / SR)), 3_600_000)
        minutes, rest = divmod(rest, 60_000)
        seconds, millis = divmod(rest, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"

    @staticmethod
    def _escape_vtt(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def _write_vtt(self, path: Path, cues: list[dict[str, Any]]) -> None:
        lines = ["WEBVTT", ""]
        current = None
        for cue in cues:
            chapter, unit = cue["chapter"], cue["unit"]
            if chapter["id"] != current:
                if current is not None:
                    lines.append("")
                lines.extend([f"NOTE chapter {chapter['index']}: {chapter['title']}", ""])
                current = chapter["id"]
            lines.extend([f"{chapter['id']}-{unit['key']}", f"{self._timestamp(cue['start'])} --> {self._timestamp(cue['end'])}",
                          self._escape_vtt(unit["spoken_text"] or unit["text"]), ""])
        path.write_text("\n".join(lines), encoding="utf-8", newline="\n")

    def _verify_vtt(self, path: Path, cues: list[dict[str, Any]]) -> int:
        lines = path.read_text(encoding="utf-8").splitlines()
        if not lines or lines[0].strip() != "WEBVTT":
            raise EngineError(f"{path}: missing WEBVTT header")
        timings = [line for line in lines if " --> " in line]
        if len(timings) != len(cues):
            raise EngineError(f"{path}: {len(timings)} cues, expected {len(cues)}")
        if cues and not timings[0].startswith("00:00:00.000"):
            raise EngineError(f"{path}: first cue must start at zero")
        return len(timings)

    def _ensure_chapter_audio(self, out_dir: Path, plan: dict[str, Any], checkpoint: dict[str, Any],
                              chapter: dict[str, Any], position: int, work: Path, album: str,
                              cover: Path | None) -> dict[str, Any]:
        units = chapter["units"]
        for unit in units:
            entry = _entry(checkpoint, chapter["id"], unit["key"])
            if entry.get("status") != "ok":
                raise EngineError(f"{chapter['id']}/{unit['key']} is not rendered")
        mp3_name = f"{position:02d}_{safe_filename(chapter['title'])}.mp3"
        mp3_path = out_dir / "chapters" / mp3_name
        chapter_wav = work / f"chapter-{position:02d}.wav"
        meta_path = work / f"chapter-{position:02d}.meta.json"
        digest = hashlib.sha256(json.dumps({
            "chapter_id": chapter["id"],
            "title": chapter["title"],
            "album": album,
            "track": f"{position}/{len(plan['chapters'])}",
            "cover_sha": sha_file(cover) if cover and cover.is_file() else "",
            "units": [(u["key"], _entry(checkpoint, chapter["id"], u["key"]).get("audio_sha256")) for u in units],
        }, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        if meta_path.is_file() and chapter_wav.is_file() and mp3_path.is_file():
            try:
                cached = load_json(meta_path)
                if (isinstance(cached, dict) and cached.get("digest") == digest
                        and cached.get("mp3") == f"chapters/{mp3_name}"
                        and parse_wav(chapter_wav)[0] == int(cached.get("samples") or 0)):
                    return {"wav": chapter_wav, "mp3": f"chapters/{mp3_name}",
                            "samples": int(cached["samples"]),
                            "duration_ms": int(cached["duration_ms"])}
            except EngineError:
                pass
        inputs: list[Path] = []
        expected = 0
        for index, unit in enumerate(units):
            entry = _entry(checkpoint, chapter["id"], unit["key"])
            source = out_dir / str(entry["audio"])
            samples, _, unit_digest = parse_wav(source)
            if samples != entry.get("samples") or unit_digest != entry.get("audio_sha256"):
                raise EngineError(f"{chapter['id']}/{unit['key']}: audio changed since checkpoint")
            normalized = work / "norm" / chapter["id"] / f"{unit['key']}.wav"
            level_wav(source, normalized)
            inputs.append(normalized)
            expected += samples
            if index + 1 < len(units):
                inputs.append(work / "silence-unit.wav")
                expected += int(round(UNIT_PAUSE_MS * SR / 1000.0))
        info = self._concat(chapter_wav, inputs, f"concat chapter {position}")
        if info[0] != expected:
            raise EngineError(f"{chapter_wav}: sample count {info[0]} != planned {expected}")
        self._chapter_mp3(chapter_wav, mp3_path, title=chapter["title"], album=album,
                          track=f"{position}/{len(plan['chapters'])}", cover=cover)
        duration_ms = int(round(info[0] * 1000.0 / SR))
        atomic_json(meta_path, {
            "digest": digest,
            "mp3": f"chapters/{mp3_name}",
            "samples": info[0],
            "duration_ms": duration_ms,
        })
        return {"wav": chapter_wav, "mp3": f"chapters/{mp3_name}", "samples": info[0],
                "duration_ms": duration_ms}

    def _export_library(self, out_dir: Path, library_dir: Path, title: str, cover: Path | None,
                        m4b: Path | None, mp3s: list[Path], vtt: Path | None) -> str:
        target = library_dir / safe_filename(title, "audiobook")
        target.mkdir(parents=True, exist_ok=True)
        if m4b is not None and m4b.is_file():
            shutil.copy2(m4b, target / "book.m4b")
        else:
            chapter_dir = target / "chapters"
            chapter_dir.mkdir(exist_ok=True)
            for mp3 in mp3s:
                shutil.copy2(mp3, chapter_dir / mp3.name)
        if vtt is not None and vtt.is_file():
            shutil.copy2(vtt, target / "book.vtt")
        if cover is not None and cover.is_file():
            shutil.copy2(cover, target / f"cover{cover.suffix.lower() or '.jpg'}")
        return target.as_posix()

    def _package(self, out_dir: Path, context: dict[str, Any], plan: dict[str, Any],
                 checkpoint: dict[str, Any], *, progress: ProgressFn | None, cancel: threading.Event | None) -> dict[str, Any]:
        work = out_dir / "work" / "assembly"
        work.mkdir(parents=True, exist_ok=True)
        self._silence(work / "silence-unit.wav", UNIT_PAUSE_MS)
        self._silence(work / "silence-chapter.wav", CHAPTER_PAUSE_MS)
        options = context.get("options") or {}
        cover_raw = options.get("cover_path")
        cover = Path(cover_raw).resolve() if cover_raw and Path(cover_raw).is_file() else None
        album = str((plan.get("book") or {}).get("title") or "Audiobook")
        chapters: list[dict[str, Any]] = []
        chapter_records: list[dict[str, Any]] = []
        chapter_mp3s: list[Path] = []
        total = len(plan["chapters"])
        cursor = 0
        all_ok = True
        for position, chapter in enumerate(plan["chapters"], 1):
            _check_cancel(cancel)
            unit_entries = [_entry(checkpoint, chapter["id"], unit["key"]) for unit in chapter["units"]]
            units_done = sum(1 for entry in unit_entries if entry.get("status") == "ok")
            record: dict[str, Any] = {
                "id": chapter["id"], "index": chapter["index"], "title": chapter["title"],
                "part": chapter["part"], "status": "pending", "units_done": units_done,
                "units_total": len(chapter["units"]), "duration_s": 0.0, "mp3": None,
                "units": [
                    {"key": unit["key"], "kind": unit["kind"], "speaker": unit["speaker"],
                     "role_name": unit["role_name"], "text": unit["text"],
                     "status": entry.get("status") or "pending",
                     "duration_s": round((entry.get("duration_ms") or 0) / 1000.0, 3),
                     "audio": entry.get("audio") if entry.get("status") == "ok" else None}
                    for unit, entry in zip(chapter["units"], unit_entries)
                ],
            }
            if units_done == len(chapter["units"]):
                info = self._ensure_chapter_audio(out_dir, plan, checkpoint, chapter, position, work,
                                                  album, cover)
                record.update({"status": "done", "duration_s": round(info["duration_ms"] / 1000.0, 3),
                               "mp3": info["mp3"]})
                chapter_mp3s.append(out_dir / info["mp3"])
                chapter_records.append({
                    "id": chapter["id"], "index": chapter["index"], "title": chapter["title"],
                    "part": chapter["part"],
                    "start_ms": int(round(cursor * 1000.0 / SR)),
                    "end_ms": int(round((cursor + info["samples"]) * 1000.0 / SR)),
                })
                cursor += info["samples"]
                if chapter["id"] != plan["chapters"][-1]["id"]:
                    cursor += int(round(CHAPTER_PAUSE_MS * SR / 1000.0))
            else:
                all_ok = False
                record["status"] = "failed"
            chapters.append(record)
            emit(progress, "chapter", f"第 {position}/{total} 章已打包", 0.84 + 0.1 * (position / max(1, total)),
                 {"chapter_id": chapter["id"], "status": record["status"],
                  "duration_s": record["duration_s"], "mp3": record["mp3"],
                  "units_done": units_done, "units_total": len(chapter["units"])})

        summary: dict[str, Any] = {
            "ok": False, "chapters": chapters, "duration_s": round(cursor / SR, 3),
            "unit_total": len(list(_iter_units(plan))),
            "unit_ok": sum(1 for chapter, unit in _iter_units(plan)
                           if _entry(checkpoint, chapter["id"], unit["key"]).get("status") == "ok"),
            "outputs": {"m4b": None, "zip": None, "vtt": None, "audit": None, "cover": None},
            "audiobookshelf_exported": False, "audiobookshelf_path": None, "failed": [],
        }
        summary["failed"] = [f"{chapter['id']}/{unit['key']}" for chapter, unit in _iter_units(plan)
                             if _entry(checkpoint, chapter["id"], unit["key"]).get("status") != "ok"]
        if not all_ok:
            return summary
        _check_cancel(cancel)
        emit(progress, "package", "正在合并整本书...", 0.94, {})

        full = work / "full.wav"
        inputs: list[Path] = []
        expected = 0
        for position, chapter in enumerate(plan["chapters"]):
            inputs.append(work / f"chapter-{position + 1:02d}.wav")
            expected += parse_wav(work / f"chapter-{position + 1:02d}.wav")[0]
            if position + 1 < len(plan["chapters"]):
                inputs.append(work / "silence-chapter.wav")
                expected += int(round(CHAPTER_PAUSE_MS * SR / 1000.0))
        full_info = self._concat(full, inputs, "concat full book")
        if full_info[0] != expected:
            raise EngineError(f"full audio has {full_info[0]} samples, planned {expected}")
        if full_info[0] != cursor:
            raise EngineError(f"chapter timeline {cursor} != full timeline {full_info[0]}")
        emit(progress, "package", "正在编码 M4B（AAC 128k + 章节标记）...", 0.955, {})
        probe = self._encode_m4b(full, chapter_records, album, cover)
        m4b = Path(str(probe["_path"]))
        emit(progress, "package", "正在写入字幕与清单...", 0.975, {})
        cues, total_samples = self._timeline(plan, checkpoint)
        if total_samples != full_info[0]:
            raise EngineError(f"VTT timeline {total_samples} != full timeline {full_info[0]}")
        vtt = out_dir / "book.vtt"
        self._write_vtt(vtt, cues)
        cue_count = self._verify_vtt(vtt, cues)
        zip_path = out_dir / "chapters.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for mp3 in chapter_mp3s:
                bundle.write(mp3, arcname=mp3.name)
        keys = [f"{chapter['id']}/{unit['key']}" for chapter, unit in _iter_units(plan)]
        hashes = [_entry(checkpoint, chapter["id"], unit["key"])["audio_sha256"]
                  for chapter, unit in _iter_units(plan)]
        starts = [record["start_ms"] for record in chapter_records]
        collisions = {
            "duplicate_unit_keys": len(keys) - len(set(keys)),
            "duplicate_chapter_starts": len(starts) - len(set(starts)),
            "overlapping_vtt_cues": sum(1 for previous, current in zip(cues, cues[1:])
                                        if current["start"] < previous["end"]),
            "duplicate_audio_hashes": len(hashes) - len(set(hashes)),
        }
        if collisions["duplicate_unit_keys"] or collisions["duplicate_chapter_starts"] or collisions["overlapping_vtt_cues"]:
            raise EngineError(f"collision check failed: {collisions}")
        audit_casting = {
            speaker: {key: value for key, value in entry.items() if key != "wav_path"}
            for speaker, entry in (plan.get("casting") or {}).items()
        }
        audit_chapters: list[dict[str, Any]] = []
        for chapter_plan, record in zip(plan["chapters"], chapter_records):
            audit_units = []
            for unit in chapter_plan["units"]:
                entry = _entry(checkpoint, chapter_plan["id"], unit["key"])
                audit_units.append({
                    "key": unit["key"], "speaker": unit["speaker"], "role_name": unit["role_name"],
                    "kind": unit["kind"], "seed": unit["seed"], "voice_id": unit["voice_id"],
                    "render_seed": entry.get("render_seed"), "voice_key": unit["voice_key"],
                    "text_sha256": unit["text_sha256"], "spoken_sha256": unit["spoken_sha256"],
                    "audio": unit["output"], "audio_sha256": entry["audio_sha256"],
                    "samples": entry["samples"], "duration_ms": entry["duration_ms"],
                    "attempts": entry["attempts"],
                })
            audit_chapters.append({**record, "units": audit_units})
        audit = {
            "schema": AUDIT_SCHEMA,
            "engine": "studio-engine/1",
            "model": MODEL_ID,
            "language": LANGUAGE,
            "book": plan.get("book"),
            "mode": plan.get("mode"),
            "casting": audit_casting,
            "chapters": audit_chapters,
            "outputs": {
                "m4b": {"path": "book.m4b", "sha256": probe["_sha256"],
                        "duration_ms": int(round(float((probe.get("format") or {}).get("duration", 0)) * 1000))},
                "vtt": {"path": "book.vtt", "sha256": sha_file(vtt), "cues": cue_count},
                "zip": {"path": "chapters.zip", "sha256": sha_file(zip_path)},
                "chapter_mp3s": [record["mp3"] for record in chapters],
                "loudness": {"target_active_dbfs": TARGET_ACTIVE_DBFS,
                             "peak_ceiling_dbfs": PEAK_CEILING_DBFS},
            },
            "checks": {"all_units_ok": True, "zero_collisions": True},
            "collisions": collisions,
        }
        audit_path = out_dir / "audit.json"
        atomic_json(audit_path, audit)
        summary.update({
            "ok": True,
            "duration_s": round(float((probe.get("format") or {}).get("duration", 0)), 3),
            "outputs": {"m4b": "book.m4b", "zip": "chapters.zip", "vtt": "book.vtt",
                        "audit": "audit.json", "cover": cover.name if cover else None},
        })
        if options.get("export_audiobookshelf"):
            library_raw = options.get("library_dir")
            if library_raw:
                _check_cancel(cancel)
                exported = self._export_library(out_dir, Path(library_raw), album, cover, m4b,
                                                chapter_mp3s, vtt)
                summary["audiobookshelf_exported"] = True
                summary["audiobookshelf_path"] = exported
        emit(progress, "done", "全部完成", 1.0, {"duration_s": summary["duration_s"],
                                                 "audiobookshelf_exported": summary["audiobookshelf_exported"]})
        return summary

    # -- public operations -------------------------------------------------

    def render(self, manifest: dict[str, Any], casting: Any, out_dir: Path, *,
               batch_size: int | None = None, cover_path: str | None = None,
               export_audiobookshelf: bool = False, library_dir: str | Path | None = None,
               seeds_dir: str | Path | None = None, on_progress: ProgressFn | None = None,
               cancel: threading.Event | None = None,
               chapter_by_chapter: bool = False) -> dict[str, Any]:
        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        normalized_manifest = normalize_manifest(manifest)
        normalized_casting = normalize_casting(casting, normalized_manifest,
                                               Path(seeds_dir).resolve() if seeds_dir else None)
        options = {
            "batch_size": int(batch_size or self.batch_size),
            "cover_path": str(Path(cover_path).resolve()) if cover_path else None,
            "export_audiobookshelf": bool(export_audiobookshelf),
            "library_dir": str(Path(library_dir).resolve()) if library_dir else None,
            "seeds_dir": str(Path(seeds_dir).resolve()) if seeds_dir else None,
        }
        context = {
            "schema": CONTEXT_SCHEMA,
            "manifest": normalized_manifest,
            "casting": normalized_casting,
            "unit_voice": {},
            "options": options,
        }
        atomic_json(out_dir / "context.json", context)
        plan = build_plan(normalized_manifest, normalized_casting, batch_size=options["batch_size"],
                          cover_path=options["cover_path"])
        checkpoint, checkpoint_path = load_checkpoint(out_dir, plan)
        verify_checkpoint(out_dir, checkpoint, checkpoint_path, plan)
        pending = pending_units(plan, checkpoint)
        emit(on_progress, "render", "准备合成...", 0.01, {"units_total": len(pending)})
        if chapter_by_chapter and len(plan["chapters"]) > 0:
            self._render_by_chapter(out_dir, context, plan, checkpoint, checkpoint_path,
                                    progress=on_progress, cancel=cancel)
        else:
            self._render_pending(out_dir, plan, checkpoint, checkpoint_path, pending,
                                 progress=on_progress, cancel=cancel)
        summary = self._package(out_dir, context, plan, checkpoint, progress=on_progress, cancel=cancel)
        summary.update({"plan": plan, "checkpoint": checkpoint, "out_dir": str(out_dir)})
        return summary

    def _render_by_chapter(self, out_dir: Path, context: dict[str, Any], plan: dict[str, Any],
                           checkpoint: dict[str, Any], checkpoint_path: Path, *,
                           progress: ProgressFn | None, cancel: threading.Event | None) -> None:
        work = out_dir / "work" / "assembly"
        work.mkdir(parents=True, exist_ok=True)
        self._silence(work / "silence-unit.wav", UNIT_PAUSE_MS)
        self._silence(work / "silence-chapter.wav", CHAPTER_PAUSE_MS)
        options = context.get("options") or {}
        cover_raw = options.get("cover_path")
        cover = Path(cover_raw).resolve() if cover_raw and Path(cover_raw).is_file() else None
        album = str((plan.get("book") or {}).get("title") or "Audiobook")
        chapters = plan["chapters"]
        total_chapters = len(chapters)
        total_units = max(1, sum(len(chapter["units"]) for chapter in chapters))
        completed_units = 0
        for position, chapter in enumerate(chapters, 1):
            _check_cancel(cancel)
            units = chapter["units"]
            chapter_pending = [
                (chapter, unit) for unit in units
                if _entry(checkpoint, chapter["id"], unit["key"]).get("status") != "ok"
            ]
            base_fraction = 0.02 + 0.82 * (completed_units / total_units)
            span = 0.82 * (len(units) / total_units)
            if chapter_pending:
                emit(progress, "render",
                     f"正在合成第 {position}/{total_chapters} 章（{chapter['title']}）...",
                     base_fraction,
                     {"chapter_id": chapter["id"], "status": "rendering",
                      "chapter_units_done": len(units) - len(chapter_pending),
                      "chapter_units_total": len(units)})
                self._render_pending(out_dir, plan, checkpoint, checkpoint_path, chapter_pending,
                                     progress=progress, cancel=cancel,
                                     base_fraction=base_fraction, span=span)
            completed_units += len(units)
            done_in_chapter = sum(
                1 for unit in units
                if _entry(checkpoint, chapter["id"], unit["key"]).get("status") == "ok"
            )
            if done_in_chapter == len(units):
                info = self._ensure_chapter_audio(out_dir, plan, checkpoint, chapter, position, work,
                                                  album, cover)
                emit(progress, "chapter", f"第 {position}/{total_chapters} 章已完成，可立即试听",
                     0.02 + 0.82 * (completed_units / total_units),
                     {"chapter_id": chapter["id"], "status": "done",
                      "duration_s": round(info["duration_ms"] / 1000.0, 3),
                      "mp3": info["mp3"],
                      "chapter_units_done": done_in_chapter,
                      "chapter_units_total": len(units)})

    def reroll_unit(self, job_dir: Path, chapter_id: str, unit_key: str, new_seed_offset: int = 1000,
                    voice: dict[str, Any] | None = None, on_progress: ProgressFn | None = None,
                    cancel: threading.Event | None = None) -> dict[str, Any]:
        out_dir = Path(job_dir).resolve()
        context = self._load_context(out_dir)
        seeds_raw = (context.get("options") or {}).get("seeds_dir")
        seeds_dir = Path(seeds_raw).resolve() if seeds_raw else None
        voice_entry: dict[str, Any] | None = None
        if voice is not None:
            manifest = context["manifest"]
            speaker = next((unit["speaker"] for chapter in manifest["chapters"] for unit in chapter["units"]
                            if chapter["id"] == chapter_id and unit["key"] == unit_key), None)
            if speaker is None:
                raise EngineError(f"{chapter_id}/{unit_key} is not in this job")
            voice_entry = normalize_voice_entry(speaker, voice, manifest, seeds_dir)
            unit_voice = context.setdefault("unit_voice", {})
            unit_voice[f"{chapter_id}/{unit_key}"] = {
                "voice_id": voice_entry["voice_id"],
                "ref_text": voice_entry["ref_text"],
                "seed": voice_entry["seed"],
                "ref_audio_sha256": voice_entry["ref_audio_sha256"],
            }
            atomic_json(out_dir / "context.json", context)
        plan = self._plan(context)
        checkpoint, checkpoint_path = load_checkpoint(out_dir, plan)
        verify_checkpoint(out_dir, checkpoint, checkpoint_path, plan)
        targets = [(chapter, unit) for chapter, unit in _iter_units(plan)
                   if chapter["id"] == chapter_id and unit["key"] == unit_key]
        if not targets:
            raise EngineError(f"{chapter_id}/{unit_key} is not in this job")
        entry = _entry(checkpoint, chapter_id, unit_key)
        entry.update({"status": "pending", "error": None})
        atomic_json(checkpoint_path, checkpoint)
        base_seed = int(voice_entry["seed"]) if voice_entry is not None else int(entry.get("seed") or 0)
        seed = base_seed + int(new_seed_offset)
        speaker = targets[0][1]["speaker"]
        options: dict[str, Any] = {"seed_overrides": {speaker: seed}}
        if voice_entry is not None:
            options["voice_overrides"] = {speaker: voice_entry}
        self._render_pending(out_dir, plan, checkpoint, checkpoint_path, targets, progress=on_progress,
                             cancel=cancel, **options)
        summary = self._package(out_dir, context, plan, checkpoint, progress=on_progress, cancel=cancel)
        summary.update({"plan": plan, "checkpoint": checkpoint, "out_dir": str(out_dir)})
        return summary

    def recast_speaker(self, job_dir: Path, speaker_id: str, voice: dict[str, Any],
                       on_progress: ProgressFn | None = None,
                       cancel: threading.Event | None = None) -> dict[str, Any]:
        out_dir = Path(job_dir).resolve()
        context = self._load_context(out_dir)
        if speaker_id not in context["casting"]:
            raise EngineError(f"speaker {speaker_id!r} is not cast in this job")
        seeds_raw = (context.get("options") or {}).get("seeds_dir")
        seeds_dir = Path(seeds_raw).resolve() if seeds_raw else None
        context["casting"][speaker_id] = normalize_voice_entry(speaker_id, voice, context["manifest"], seeds_dir)
        unit_voice = context.setdefault("unit_voice", {})
        for chapter in context["manifest"]["chapters"]:
            for unit in chapter["units"]:
                if unit["speaker"] == speaker_id:
                    unit_voice.pop(f"{chapter['id']}/{unit['key']}", None)
        atomic_json(out_dir / "context.json", context)
        plan = self._plan(context)
        checkpoint, checkpoint_path = load_checkpoint(out_dir, plan)
        verify_checkpoint(out_dir, checkpoint, checkpoint_path, plan)
        pending = pending_units(plan, checkpoint)
        if not pending:
            raise EngineError(f"no pending units for speaker {speaker_id!r}")
        self._render_pending(out_dir, plan, checkpoint, checkpoint_path, pending,
                             progress=on_progress, cancel=cancel)
        summary = self._package(out_dir, context, plan, checkpoint, progress=on_progress, cancel=cancel)
        summary.update({"plan": plan, "checkpoint": checkpoint, "out_dir": str(out_dir)})
        return summary


# ---------------------------------------------------------------------------
# Module level convenience wrappers
# ---------------------------------------------------------------------------


def reroll_unit(job_dir: Path, chapter_id: str, unit_key: str, new_seed_offset: int = 1000,
                voice: dict[str, Any] | None = None, **engine_options: Any) -> dict[str, Any]:
    engine = AudioEngine(**engine_options)
    return engine.reroll_unit(job_dir, chapter_id, unit_key, new_seed_offset=new_seed_offset, voice=voice)


def recast_speaker(job_dir: Path, speaker_id: str, voice: dict[str, Any],
                   **engine_options: Any) -> dict[str, Any]:
    engine = AudioEngine(**engine_options)
    return engine.recast_speaker(job_dir, speaker_id, voice)
