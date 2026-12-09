#!/usr/bin/env python3
"""Qwen3-TTS Base voice-clone bridge executed inside the TTS container.

The host copies this file plus a ``job.json`` and a ``seeds/`` directory into
``alexandria-alexandria-1`` (or any container with the cached Base snapshot)
and runs it once per render invocation. Only already-cached weights are used:
``HF_HUB_OFFLINE=1`` is forced and the Hugging Face cache is checked before the
model is imported, so a missing snapshot fails immediately instead of pulling
several gigabytes at render time.

Job protocol ``studio-clone/1``::

    {
      "protocol": "studio-clone/1",
      "model": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
      "language": "Chinese",
      "batch_size": 3,
      "voice_config": {
        "narrator": {"type": "clone", "ref_audio": "00-narrator.wav",
                      "ref_text": "...", "seed": 7}
      },
      "units": [{"key": "ch-1--u-0001", "speaker": "narrator",
                 "text": "...", "output": "out/ch-1--u-0001.wav"}]
    }

One ``voice_clone_prompt`` is built per speaker and reused for the whole run.
Units are grouped by speaker and sorted by text length into small sub-batches
(default 3, max 2.5x length ratio) so batch decoding never holds a very short
and a very long line together. Every call receives a dynamic
``max_new_tokens`` cap sized from the longest text in the call, which rules out
the 30-second babble loops caused by the wrapper's default 2048 tokens on a
short line. Generated audio is duration-checked; outliers are re-rolled with
``seed + 100 * retry`` and the best valid take is kept. A failed or OOM batch
falls back to single-unit calls with ``seed + attempt``.

Exit codes: 0 all units ok, 2 some units failed, 3 fatal setup error.
"""

from __future__ import annotations

import gc
import json
import os
import sys
import uuid
import wave
from array import array
from pathlib import Path
from typing import Any

PROTOCOL = "studio-clone/1"
MODEL_ID = "Qwen/Qwen3-TTS-12Hz-1.7B-Base"
DEFAULT_LANGUAGE = "Chinese"
DEFAULT_BATCH_SIZE = 3
MAX_BATCH_SIZE = 8
MAX_LEN_RATIO = 2.5
MAX_NEW_TOKENS_CAP = 2048
MIN_NEW_TOKENS = 96
MAX_REROLLS = 2
MAX_UNIT_ATTEMPTS = 2
SAMPLE_RATE = 24000
CACHE_FILES = ("config.json", "generation_config.json", "speech_tokenizer/config.json")


class BridgeError(RuntimeError):
    """A fatal or per-unit failure inside the container."""


def load_job(path: Path) -> dict[str, Any]:
    """Read and strictly validate one ``studio-clone/1`` job file."""
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BridgeError(f"cannot read job {path}: {exc}") from exc
    if not isinstance(job, dict):
        raise BridgeError("job must be a JSON object")
    if job.get("protocol") != PROTOCOL:
        raise BridgeError(f"job protocol must be {PROTOCOL!r}")
    if job.get("model") != MODEL_ID:
        raise BridgeError(f"job model must be {MODEL_ID!r}")
    language = job.get("language", DEFAULT_LANGUAGE)
    if not isinstance(language, str) or not language.strip():
        raise BridgeError("language must be a non-empty string")
    voice_config = job.get("voice_config")
    if not isinstance(voice_config, dict) or not voice_config:
        raise BridgeError("voice_config must be a non-empty object")
    for speaker, entry in voice_config.items():
        if not isinstance(entry, dict) or entry.get("type") != "clone":
            raise BridgeError(f"speaker {speaker!r} needs a clone voice_config entry")
        ref_audio = entry.get("ref_audio")
        if not isinstance(ref_audio, str) or not ref_audio or Path(ref_audio).name != ref_audio:
            raise BridgeError(f"speaker {speaker!r} ref_audio must be a bare filename")
        ref_text = entry.get("ref_text")
        if not isinstance(ref_text, str) or not ref_text.strip():
            raise BridgeError(f"speaker {speaker!r} needs ref_text for ICL cloning")
        seed = entry.get("seed")
        if not isinstance(seed, int) or isinstance(seed, bool) or seed < 0:
            raise BridgeError(f"speaker {speaker!r} seed must be an int >= 0")
    units = job.get("units")
    if not isinstance(units, list) or not units:
        raise BridgeError("units must be a non-empty list")
    seen: set[str] = set()
    for unit in units:
        if not isinstance(unit, dict):
            raise BridgeError("unit entries must be objects")
        for key in ("key", "speaker", "text", "output"):
            if not isinstance(unit.get(key), str) or not unit[key].strip():
                raise BridgeError(f"unit {unit.get('key')!r} needs a non-empty {key}")
        if unit["key"] in seen:
            raise BridgeError(f"duplicate unit key {unit['key']!r}")
        seen.add(unit["key"])
        if unit["speaker"] not in voice_config:
            raise BridgeError(f"unit {unit['key']!r} uses unknown speaker {unit['speaker']!r}")
        output = Path(unit["output"])
        if output.is_absolute() or ".." in output.parts or output.suffix.lower() != ".wav":
            raise BridgeError(f"unit {unit['key']!r} has an unsafe output path")
    batch_size = job.get("batch_size", DEFAULT_BATCH_SIZE)
    if not isinstance(batch_size, int) or isinstance(batch_size, bool) or not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise BridgeError(f"batch_size must be an int in 1..{MAX_BATCH_SIZE}")
    return {
        "language": language.strip(),
        "batch_size": batch_size,
        "voice_config": voice_config,
        "units": units,
    }


def ensure_cached() -> str:
    """Return the local snapshot path, refusing to download during a render."""
    from huggingface_hub import snapshot_download, try_to_load_from_cache

    for filename in CACHE_FILES:
        cached = try_to_load_from_cache(MODEL_ID, filename)
        if not isinstance(cached, str):
            raise BridgeError(
                f"{MODEL_ID}/{filename} is missing from the container Hugging Face cache; "
                "refusing to download it during a render"
            )
    return str(snapshot_download(MODEL_ID, local_files_only=True))


def max_new_tokens(chars: int) -> int:
    """Size the generation cap from the longest line so short text cannot babble."""
    return min(MAX_NEW_TOKENS_CAP, max(MIN_NEW_TOKENS, int(chars * 14) + 84))


def duration_bounds(chars: int) -> tuple[float, float]:
    low = max(0.25, chars * 0.06)
    high = max(6.0, chars * 0.85 + 3.0)
    return low, high


def duration_score(duration: float, chars: int) -> tuple[bool, float]:
    low, high = duration_bounds(chars)
    if low <= duration <= high:
        target = min(high, max(low, chars / 4.5))
        return True, abs(duration - target)
    return False, min(abs(duration - low), abs(duration - high))


def plan_batches(units: list[dict[str, Any]], batch_size: int) -> list[tuple[str, list[dict[str, Any]]]]:
    """Group units by speaker and keep each sub-batch inside the length ratio."""
    by_speaker: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for unit in units:
        if unit["speaker"] not in by_speaker:
            by_speaker[unit["speaker"]] = []
            order.append(unit["speaker"])
        by_speaker[unit["speaker"]].append(unit)
    batches: list[tuple[str, list[dict[str, Any]]]] = []
    for speaker in order:
        ordered = sorted(by_speaker[speaker], key=lambda unit: (len(unit["text"]), unit["key"]))
        index = 0
        while index < len(ordered):
            group = [ordered[index]]
            while len(group) < batch_size and index + len(group) < len(ordered):
                probe = ordered[index + len(group)]
                lengths = [len(item["text"]) for item in group] + [len(probe["text"])]
                if max(lengths) / min(lengths) > MAX_LEN_RATIO:
                    break
                group.append(probe)
            batches.append((speaker, group))
            index += len(group)
    return batches


def _pcm16(wav: Any) -> bytes:
    values = wav.tolist() if hasattr(wav, "tolist") else list(wav)
    samples = array("h")
    for value in values:
        level = int(round(float(value) * 32767.0))
        samples.append(-32768 if level < -32768 else (32767 if level > 32767 else level))
    return samples.tobytes()


def write_wav(path: Path, wav: Any, rate: int) -> None:
    """Atomically write a 24 kHz mono PCM16 WAV from a float tensor/list."""
    if rate != SAMPLE_RATE:
        raise BridgeError(f"Qwen3-TTS Base returned {rate} Hz audio, expected {SAMPLE_RATE} Hz")
    payload = _pcm16(wav)
    if not payload:
        raise BridgeError("Qwen3-TTS Base returned an empty waveform")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with wave.open(str(temporary), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(rate)
            handle.writeframes(payload)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def append_result(path: Path, payload: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _clear_cuda() -> None:
    try:
        import torch

        torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001 - cleanup only
        pass


def _seed_rng(value: int) -> None:
    import torch

    torch.manual_seed(int(value))


class Bridge:
    """One model load, one cached voice prompt per speaker, all units rendered."""

    def __init__(self, job: dict[str, Any], job_dir: Path, model: Any | None = None) -> None:
        self.job = job
        self.job_dir = job_dir
        self.model = model
        self.results_path = job_dir / "results.jsonl"
        self.failures = 0

    def load_model(self) -> Any:
        if self.model is not None:
            return self.model
        try:
            import torch
            from qwen_tts import Qwen3TTSModel
        except Exception as exc:  # noqa: BLE001 - fatal setup
            raise BridgeError(f"cannot import qwen_tts/torch: {exc}") from exc
        model_path = ensure_cached()
        print("[bridge] loading Qwen3-TTS Base on cuda (bfloat16)", flush=True)
        self.model = Qwen3TTSModel.from_pretrained(
            model_path, device_map="cuda:0", dtype=torch.bfloat16, local_files_only=True
        )
        return self.model

    def _prompts(self, units: list[dict[str, Any]]) -> dict[str, list[Any]]:
        prompts: dict[str, list[Any]] = {}
        used = {unit["speaker"] for unit in units}
        for speaker, entry in self.job["voice_config"].items():
            if speaker not in used:
                continue
            seed_path = self.job_dir / "seeds" / entry["ref_audio"]
            print(f"[bridge] building voice_clone_prompt for {speaker}", flush=True)
            items = self.model.create_voice_clone_prompt(
                ref_audio=str(seed_path),
                ref_text=entry["ref_text"],
                x_vector_only_mode=False,
            )
            if not isinstance(items, list) or len(items) != 1:
                received = len(items) if isinstance(items, list) else type(items).__name__
                raise BridgeError(f"create_voice_clone_prompt for {speaker!r} returned {received} prompt(s)")
            prompts[speaker] = items
        return prompts

    def _generate(self, prompts: list[Any], texts: list[str], max_tokens: int, seed: int) -> tuple[list[Any], int]:
        _seed_rng(seed)
        wavs, rate = self.model.generate_voice_clone(
            text=texts,
            language=[self.job["language"]] * len(texts),
            voice_clone_prompt=prompts,
            non_streaming_mode=False,
            max_new_tokens=max_tokens,
        )
        if not isinstance(wavs, (list, tuple)) or len(wavs) != len(texts):
            received = len(wavs) if isinstance(wavs, (list, tuple)) else "non-list"
            raise BridgeError(f"generate_voice_clone returned {received} wavs for {len(texts)} texts")
        return list(wavs), int(rate)

    def _ok(self, wavs: list[Any], rate: int) -> bool:
        return bool(wavs) and all(len(wav) > 0 for wav in wavs) and rate == SAMPLE_RATE

    def _finish_unit(self, prompts: list[Any], unit: dict[str, Any], seed: int, first_wav: Any,
                     rate: int, first_max_tokens: int, attempts: int) -> bool:
        chars = len(unit["text"])
        candidates = [(first_wav, rate, seed, first_max_tokens)]
        rerolls = 0
        valid, _ = duration_score(len(first_wav) / rate, chars)
        while not valid and rerolls < MAX_REROLLS:
            rerolls += 1
            retry_seed = seed + 100 * rerolls
            try:
                tokens = max_new_tokens(chars)
                wavs, retry_rate = self._generate(prompts, [unit["text"]], tokens, retry_seed)
                attempts += 1
                if not self._ok(wavs, retry_rate):
                    raise BridgeError(f"reroll returned {retry_rate} Hz or empty audio")
                candidates.append((wavs[0], retry_rate, retry_seed, tokens))
                valid, _ = duration_score(len(wavs[0]) / retry_rate, chars)
            except Exception as exc:  # noqa: BLE001 - keep the valid takes we have
                print(f"[bridge] reroll {unit['key']} failed: {exc}", file=sys.stderr, flush=True)
                _clear_cuda()
        scored = []
        for wav, wav_rate, wav_seed, tokens in candidates:
            duration = len(wav) / wav_rate
            good, score = duration_score(duration, chars)
            if good:
                scored.append((score, duration, wav, wav_rate, wav_seed, tokens))
        if not scored:
            durations = ", ".join(f"{len(wav) / wav_rate:.2f}s" for wav, wav_rate, _, _ in candidates)
            low, high = duration_bounds(chars)
            error = f"duration outlier after {rerolls} reroll(s): {durations} outside [{low:.2f}, {high:.2f}]s"
            print(f"[bridge] FAIL {unit['key']}: {error}", file=sys.stderr, flush=True)
            append_result(self.results_path, {
                "key": unit["key"], "ok": False, "path": None, "error": error,
                "speaker": unit["speaker"], "seed": seed, "chars": chars,
                "attempts": attempts, "rerolls": rerolls,
            })
            return False
        scored.sort(key=lambda item: (item[0], -item[1]))
        _, duration, wav, wav_rate, wav_seed, tokens = scored[0]
        write_wav(self.job_dir / unit["output"], wav, wav_rate)
        print(f"[bridge] ok {unit['key']} ({duration:.2f}s, seed {wav_seed})", flush=True)
        append_result(self.results_path, {
            "key": unit["key"], "ok": True, "path": Path(unit["output"]).as_posix(), "error": None,
            "speaker": unit["speaker"], "seed": wav_seed, "chars": chars,
            "duration_s": round(duration, 3), "max_new_tokens": tokens,
            "attempts": attempts, "rerolls": rerolls,
        })
        return True

    def _single(self, prompts: list[Any], unit: dict[str, Any], seed: int, attempts: int) -> bool:
        error = "generation failed"
        for attempt in range(1, MAX_UNIT_ATTEMPTS + 1):
            attempt_seed = seed + attempt
            tokens = max_new_tokens(len(unit["text"]))
            try:
                wavs, rate = self._generate(prompts, [unit["text"]], tokens, attempt_seed)
                attempts += 1
                if self._ok(wavs, rate):
                    return self._finish_unit(prompts, unit, attempt_seed, wavs[0], rate, tokens, attempts)
                error = "generate_voice_clone returned an empty or non-24kHz waveform"
            except Exception as exc:  # noqa: BLE001 - retry then report
                attempts += 1
                error = f"{type(exc).__name__}: {exc}"
                _clear_cuda()
        append_result(self.results_path, {
            "key": unit["key"], "ok": False, "path": None, "error": error[:800],
            "speaker": unit["speaker"], "seed": seed, "chars": len(unit["text"]),
            "attempts": attempts, "rerolls": 0,
        })
        print(f"[bridge] FAIL {unit['key']}: {error}", file=sys.stderr, flush=True)
        return False

    def _write_silence_unit(self, unit: dict[str, Any]) -> None:
        seed = int(self.job["voice_config"][unit["speaker"]]["seed"])
        duration = 0.18
        write_wav(self.job_dir / unit["output"], [0.0] * int(round(duration * SAMPLE_RATE)), SAMPLE_RATE)
        print(f"[bridge] ok {unit['key']} ({duration:.2f}s, seed {seed})", flush=True)
        append_result(self.results_path, {
            "key": unit["key"], "ok": True, "path": Path(unit["output"]).as_posix(), "error": None,
            "speaker": unit["speaker"], "seed": seed, "chars": len(unit["text"]),
            "duration_s": duration, "max_new_tokens": 0, "attempts": 1, "rerolls": 0,
        })

    def run(self) -> int:
        self.results_path.unlink(missing_ok=True)
        speakable: list[dict[str, Any]] = []
        for unit in self.job["units"]:
            if any(char.isalnum() for char in str(unit.get("text") or "")):
                speakable.append(unit)
            else:
                self._write_silence_unit(unit)
        if not speakable:
            return 0
        self.model = self.load_model()
        prompts = self._prompts(speakable)
        current_speaker = None
        for speaker, group in plan_batches(speakable, self.job["batch_size"]):
            if speaker != current_speaker:
                _clear_cuda()
                current_speaker = speaker
            seed = int(self.job["voice_config"][speaker]["seed"])
            tokens = max_new_tokens(max(len(unit["text"]) for unit in group))
            try:
                wavs, rate = self._generate(prompts[speaker], [unit["text"] for unit in group], tokens, seed)
                if not self._ok(wavs, rate):
                    raise BridgeError("batch returned an empty or non-24kHz waveform")
            except Exception as exc:  # noqa: BLE001 - OOM or any batch failure
                print(f"[bridge] batch {speaker} ({len(group)} units) failed: {exc}; falling back to singles",
                      file=sys.stderr, flush=True)
                _clear_cuda()
                for unit in group:
                    if not self._single(prompts[speaker], unit, seed, 1):
                        self.failures += 1
                continue
            for unit, wav in zip(group, wavs):
                if not self._finish_unit(prompts[speaker], unit, seed, wav, rate, tokens, 1):
                    self.failures += 1
            print(f"[bridge] batch {speaker}: {len(group)} unit(s) done", flush=True)
            _clear_cuda()
        return 0 if self.failures == 0 else 2


def unload_model(model: Any) -> None:
    try:
        del model
    except Exception:  # noqa: BLE001 - best effort
        pass
    gc.collect()
    _clear_cuda()


def run(job_path: Path) -> int:
    job = load_job(job_path)
    job_dir = job_path.parent
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    for speaker, entry in job["voice_config"].items():
        seed_path = job_dir / "seeds" / entry["ref_audio"]
        if not seed_path.is_file():
            raise BridgeError(f"speaker {speaker!r} reference audio is missing: {seed_path}")
    bridge = Bridge(job, job_dir)
    try:
        code = bridge.run()
    finally:
        if bridge.model is not None:
            unload_model(bridge.model)
    total = len(job["units"])
    print(f"[bridge] done: {total - bridge.failures}/{total} ok", flush=True)
    return code


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if len(arguments) != 1:
        print("usage: clone_bridge.py <job.json>", file=sys.stderr)
        return 3
    try:
        return run(Path(arguments[0]))
    except BridgeError as exc:
        print(f"[bridge] fatal: {exc}", file=sys.stderr, flush=True)
        return 3
    except Exception as exc:  # noqa: BLE001 - fatal setup failure
        print(f"[bridge] fatal: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
