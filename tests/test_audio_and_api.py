"""Offline tests for the audio engine, checkpoint resume and REST API.

Nothing here touches Docker, a GPU or the Qwen model: ``FakeSynthesizer``
writes synthetic 24 kHz WAVs exactly where the real clone bridge would, and
``FakePipeline`` stands in for Worker 1's book cleaner, director, voice bank
and caster. Host FFmpeg/FFprobe are used to prove the real MP3/M4B/ZIP/VTT
assembly.

Run with::

    .venv\\Scripts\\python.exe -m unittest tests.test_audio_and_api -v
"""

from __future__ import annotations

import array
import hashlib
import io
import json
import math
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
import wave
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from studio import audio_engine, clone_bridge  # noqa: E402
from studio.audio_engine import AudioEngine  # noqa: E402
from studio.server import create_app  # noqa: E402

SR = 24000
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def write_wav(path: Path, seconds: float, frequency: float = 220.0, amplitude: float = 3000.0) -> None:
    frames = max(1, int(round(seconds * SR)))
    samples = array.array("h", (int(amplitude * math.sin(2 * math.pi * frequency * index / SR))
                                for index in range(frames)))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        handle.writeframes(samples.tobytes())


def read_samples(path: Path) -> array.array:
    with wave.open(str(path), "rb") as handle:
        payload = handle.readframes(handle.getnframes())
    samples = array.array("h")
    samples.frombytes(payload)
    return samples


def wav_bytes(seconds: float = 0.5) -> bytes:
    buffer = io.BytesIO()
    frames = int(seconds * SR)
    values = array.array("h", (int(2000 * math.sin(2 * math.pi * 180 * i / SR)) for i in range(frames)))
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SR)
        handle.writeframes(values.tobytes())
    return buffer.getvalue()


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def probe(path: Path) -> dict[str, Any]:
    result = subprocess.run(
        [FFPROBE or "ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", "-show_chapters", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if result.returncode != 0:
        raise AssertionError(f"ffprobe failed: {result.stderr}")
    return json.loads(result.stdout)


# ---------------------------------------------------------------------------
# Leveling math
# ---------------------------------------------------------------------------


class LevelingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_active_leveling_hits_minus_18_dbfs_and_preserves_samples(self) -> None:
        source = self.root / "normal.wav"
        target = self.root / "normal-leveled.wav"
        write_wav(source, 1.0, 220, 4000)
        info = audio_engine.level_wav(source, target)
        original = read_samples(source)
        leveled = read_samples(target)
        self.assertEqual(len(original), len(leveled))
        self.assertEqual(info["samples"], len(original))
        self.assertAlmostEqual(audio_engine.active_rms_dbfs(leveled), -18.0, delta=0.3)
        self.assertLessEqual(audio_engine.peak_dbfs(leveled), audio_engine.PEAK_CEILING_DBFS + 0.05)

    def test_peak_ceiling_limits_high_crest_audio(self) -> None:
        source = self.root / "impulses.wav"
        target = self.root / "impulses-leveled.wav"
        samples = array.array("h", [0] * (SR // 2))
        for index in range(0, len(samples), 240):
            samples[index] = 32000
        with wave.open(str(source), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(SR)
            handle.writeframes(samples.tobytes())
        audio_engine.level_wav(source, target)
        leveled = read_samples(target)
        self.assertEqual(len(leveled), len(samples))
        self.assertLessEqual(audio_engine.peak_dbfs(leveled), audio_engine.PEAK_CEILING_DBFS + 0.1)
        self.assertGreater(audio_engine.peak_dbfs(leveled), audio_engine.PEAK_CEILING_DBFS - 0.2)
        self.assertLess(audio_engine.active_rms_dbfs(leveled), -18.0)

    def test_quiet_audio_is_capped_at_max_gain(self) -> None:
        source = self.root / "quiet.wav"
        target = self.root / "quiet-leveled.wav"
        write_wav(source, 0.5, 220, 40)
        info = audio_engine.level_wav(source, target)
        self.assertAlmostEqual(info["gain_db"], audio_engine.MAX_GAIN_DB, delta=0.02)
        self.assertAlmostEqual(info["rms_dbfs_after"], info["rms_dbfs_before"] + audio_engine.MAX_GAIN_DB,
                               delta=0.2)
        self.assertEqual(len(read_samples(target)), len(read_samples(source)))

    def test_silence_and_active_gate(self) -> None:
        silent = self.root / "silent.wav"
        leveled = self.root / "silent-leveled.wav"
        write_wav(silent, 0.25, 220, 0.0)
        info = audio_engine.level_wav(silent, leveled)
        self.assertEqual(info["gain_db"], 0.0)
        self.assertTrue(all(value == 0 for value in read_samples(leveled)))
        mixed = self.root / "mixed.wav"
        samples = array.array("h", (int(1200 * math.sin(2 * math.pi * 220 * i / SR)) for i in range(SR)))
        samples.extend(array.array("h", [0] * SR))
        with wave.open(str(mixed), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(SR)
            handle.writeframes(samples.tobytes())
        gated = audio_engine.active_rms_dbfs(samples)
        tone_only = audio_engine.active_rms_dbfs(samples[:SR])
        self.assertAlmostEqual(gated, tone_only, delta=0.1)


# ---------------------------------------------------------------------------
# Container-side clone bridge (fake qwen_tts/torch/huggingface_hub)
# ---------------------------------------------------------------------------


class FakeModel:
    last: "FakeModel | None" = None

    def __init__(self) -> None:
        self.prompts: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []

    @classmethod
    def from_pretrained(cls, *args: Any, **kwargs: Any) -> "FakeModel":
        cls.last = cls()
        return cls.last

    def create_voice_clone_prompt(self, ref_audio: str, ref_text: str, x_vector_only_mode: bool) -> list[Any]:
        self.prompts.append({"ref_audio": ref_audio, "ref_text": ref_text, "xvec": x_vector_only_mode})
        return [{"name": Path(ref_audio).stem}]

    def generate_voice_clone(self, text: list[str], language: list[str], voice_clone_prompt: list[Any],
                             non_streaming_mode: bool, max_new_tokens: int) -> tuple[list[list[float]], int]:
        self.calls.append({"text": list(text), "language": list(language), "max_new_tokens": max_new_tokens,
                           "non_streaming": non_streaming_mode, "prompt": voice_clone_prompt})
        return [[0.0] * int(round(max(0.5, len(item) * 0.2) * SR)) for item in text], SR


def fake_bridge_modules(cached: bool = True) -> dict[str, Any]:
    torch = types.ModuleType("torch")
    torch.bfloat16 = object()
    torch.manual_seed = lambda value: None
    torch.cuda = types.SimpleNamespace(empty_cache=lambda: None)
    hub = types.ModuleType("huggingface_hub")
    hub.try_to_load_from_cache = lambda repo, name: f"/cache/{name}" if cached else None
    hub.snapshot_download = lambda repo, **kwargs: "/cache/snapshot"
    qwen = types.ModuleType("qwen_tts")
    qwen.Qwen3TTSModel = FakeModel
    return {"torch": torch, "huggingface_hub": hub, "qwen_tts": qwen}


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.job_dir = self.root / "clone-job"
        (self.job_dir / "seeds").mkdir(parents=True)
        (self.job_dir / "seeds" / "narrator.wav").write_bytes(b"RIFF----WAVEfmt ")
        (self.job_dir / "seeds" / "poirot.wav").write_bytes(b"RIFF----WAVEfmt ")
        self.job = {
            "protocol": clone_bridge.PROTOCOL,
            "model": clone_bridge.MODEL_ID,
            "language": "Chinese",
            "batch_size": 2,
            "voice_config": {
                "narrator": {"type": "clone", "ref_audio": "narrator.wav", "ref_text": "旁白参考。", "seed": 7},
                "role-a": {"type": "clone", "ref_audio": "poirot.wav", "ref_text": "波罗参考。", "seed": 11},
            },
            "units": [
                {"key": "ch-0001--u-0001", "speaker": "narrator", "text": "夜色落在车窗上。", "output": "out/u-0001.wav"},
                {"key": "ch-0001--u-0002", "speaker": "narrator", "text": "他提起箱子走出车厢。", "output": "out/u-0002.wav"},
                {"key": "ch-0002--u-0001", "speaker": "role-a", "text": "“我们该下车了。”", "output": "out/u-0003.wav"},
            ],
        }
        (self.job_dir / "job.json").write_text(json.dumps(self.job, ensure_ascii=False), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_max_new_tokens_and_batching(self) -> None:
        self.assertEqual(clone_bridge.max_new_tokens(0), clone_bridge.MIN_NEW_TOKENS)
        self.assertEqual(clone_bridge.max_new_tokens(10), 224)
        self.assertEqual(clone_bridge.max_new_tokens(500), clone_bridge.MAX_NEW_TOKENS_CAP)
        units = self.job["units"] + [
            {"key": "ch-0002--u-0002", "speaker": "role-a", "text": "x" * 400, "output": "out/u-0004.wav"}]
        batches = clone_bridge.plan_batches(units, 2)
        self.assertEqual([speaker for speaker, _ in batches], ["narrator", "role-a", "role-a"])
        self.assertEqual([len(group) for _, group in batches], [2, 1, 1])

    def test_bridge_runs_with_cached_prompts_and_chinese_language(self) -> None:
        with mock.patch.dict(sys.modules, fake_bridge_modules()):
            code = clone_bridge.run(self.job_dir / "job.json")
        self.assertEqual(code, 0)
        model = FakeModel.last
        self.assertIsNotNone(model)
        self.assertEqual([Path(prompt["ref_audio"]).name for prompt in model.prompts],
                         ["narrator.wav", "poirot.wav"])
        for call in model.calls:
            self.assertEqual(call["language"], ["Chinese"] * len(call["text"]))
            self.assertFalse(call["non_streaming"])
            self.assertEqual(call["max_new_tokens"],
                             clone_bridge.max_new_tokens(max(len(text) for text in call["text"])))
        results = [json.loads(line) for line in (self.job_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(results), 3)
        self.assertTrue(all(item["ok"] for item in results))
        for item in results:
            self.assertTrue((self.job_dir / item["path"]).is_file())
            self.assertEqual(audio_engine.parse_wav(self.job_dir / item["path"])[0] > 0, True)

    def test_bridge_refuses_to_download_a_missing_snapshot(self) -> None:
        FakeModel.last = None
        with mock.patch.dict(sys.modules, fake_bridge_modules(cached=False)):
            with self.assertRaises(clone_bridge.BridgeError):
                clone_bridge.run(self.job_dir / "job.json")
        self.assertIsNone(FakeModel.last)


# ---------------------------------------------------------------------------
# Manifest fixtures and fake container synthesizer
# ---------------------------------------------------------------------------


ROLES = {"role-a": {"id": "role-a", "name": "波罗", "gender": "male", "energy": "steady"}}

MANIFEST = {
    "schema": "studio-manifest/1",
    "book": {"book_id": "book-test", "title": "离线测试书", "author": "测试"},
    "mode": "multi_role",
    "roles": ROLES,
    "chapters": [
        {
            "id": "ch-0001", "index": 1, "part": "第一部", "title": "第一章 起点",
            "units": [
                {"key": "u-0001", "kind": "narration", "speaker": "narrator",
                 "role_name": "旁白", "text": "夜色落在车窗上。", "spoken_text": "夜色落在车窗上。"},
                {"key": "u-0002", "kind": "dialogue", "speaker": "role-a",
                 "role_name": "波罗", "text": "“我们该下车了。”", "spoken_text": "我们该下车了。"},
                {"key": "u-0003", "kind": "narration", "speaker": "narrator",
                 "role_name": "旁白", "text": "他提起箱子走出车厢。", "spoken_text": "他提起箱子走出车厢。"},
            ],
        },
        {
            "id": "ch-0002", "index": 2, "part": "第一部", "title": "第二章 终点",
            "units": [
                {"key": "u-0001", "kind": "narration", "speaker": "narrator",
                 "role_name": "旁白", "text": "清晨的站台很安静。", "spoken_text": "清晨的站台很安静。"},
                {"key": "u-0002", "kind": "dialogue", "speaker": "role-a",
                 "role_name": "波罗", "text": "“这里就是终点。”", "spoken_text": "这里就是终点。"},
            ],
        },
    ],
}

SINGLE_MANIFEST = {
    "schema": "studio-manifest/1",
    "book": {"book_id": "book-single", "title": "单人测试书"},
    "mode": "single_narrator",
    "roles": {},
    "chapters": [
        {"id": "ch-0001", "index": 1, "part": "", "title": "第一章",
         "units": [{"key": "u-0001", "kind": "narration", "speaker": "narrator",
                    "role_name": "旁白", "text": "列车缓缓进站。", "spoken_text": "列车缓缓进站。"}]},
        {"id": "ch-0002", "index": 2, "part": "", "title": "第二章",
         "units": [{"key": "u-0001", "kind": "narration", "speaker": "narrator",
                    "role_name": "旁白", "text": "夜色落在车窗上。", "spoken_text": "夜色落在车窗上。"}]},
    ],
}


class FakeSynth:
    """Write WAVs where clone_bridge would and report bridge-style results."""

    def __init__(self, fail_keys: set[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_keys = set(fail_keys or ())

    def synthesize(self, job_dir: Path, on_progress=None, cancel=None) -> dict[str, dict[str, Any]]:
        job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        self.calls.append(job)
        results: dict[str, dict[str, Any]] = {}
        total = max(1, len(job["units"]))
        for index, unit in enumerate(job["units"], 1):
            if unit["key"] in self.fail_keys:
                results[unit["key"]] = {"key": unit["key"], "ok": False, "error": "fake failure"}
                continue
            voice = job["voice_config"][unit["speaker"]]
            seed = int(voice["seed"])
            key_tag = int(hashlib.sha256(unit["key"].encode()).hexdigest()[:4], 16) % 50
            frequency = 140.0 + (seed % 350) + key_tag
            seconds = 0.4 + ((len(unit["text"]) + seed + key_tag) % 5) * 0.03
            write_wav(job_dir / unit["output"], seconds, frequency, 2600)
            results[unit["key"]] = {"key": unit["key"], "ok": True, "path": unit["output"],
                                    "seed": seed, "attempts": 1}
            if on_progress is not None:
                on_progress("synthesize", f"fake {index}/{total}", index / total,
                            {"bridge_key": unit["key"], "duration_s": seconds, "seed": seed,
                             "done": index, "total": total})
        return results


class BlockingSynth:
    """Sleeps until the job's cancellation event is set."""

    def synthesize(self, job_dir: Path, on_progress=None, cancel=None) -> dict[str, dict[str, Any]]:
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise audio_engine.CancelledError("cancelled by test")
            time.sleep(0.02)
        return {}


def make_engine_fixture(root: Path) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
    seeds = root / "seeds"
    write_wav(seeds / "narrator.wav", 1.0, 210, 3000)
    write_wav(seeds / "poirot.wav", 1.0, 300, 2600)
    write_wav(seeds / "alt.wav", 1.0, 420, 2400)
    casting = {
        "narrator": {"voice_id": "narrator", "voice_name": "旁白", "role_name": "旁白",
                     "gender": "female", "energy": "steady", "wav_path": str(seeds / "narrator.wav"),
                     "ref_text": "旁白参考文本。", "seed": 2001},
        "role-a": {"voice_id": "poirot", "voice_name": "波罗", "role_name": "波罗",
                   "gender": "male", "energy": "steady", "wav_path": str(seeds / "poirot.wav"),
                   "ref_text": "波罗参考文本。", "seed": 2002},
    }
    return MANIFEST, casting, seeds, seeds / "alt.wav"


def make_cover(path: Path) -> bool:
    if not FFMPEG:
        return False
    result = subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                             "-i", "color=c=steelblue:s=64x64:d=1", "-frames:v", "1", str(path)],
                            capture_output=True, check=False)
    return result.returncode == 0 and path.is_file()


# ---------------------------------------------------------------------------
# Real FFmpeg packaging
# ---------------------------------------------------------------------------


@unittest.skipUnless(FFMPEG, "host FFmpeg is required for packaging tests")
class PackagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not FFPROBE:
            raise unittest.SkipTest("host FFprobe is required for packaging tests")

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.manifest, self.casting, self.seeds, self.alt = make_engine_fixture(self.root)
        self.out = self.root / "render"
        self.synth = FakeSynth()
        self.engine = AudioEngine(synthesizer=self.synth)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _render(self, **kwargs: Any) -> dict[str, Any]:
        options = {"seeds_dir": self.seeds, "on_progress": kwargs.pop("on_progress", None)}
        options.update(kwargs)
        return self.engine.render(self.manifest, self.casting, self.out, **options)

    def test_full_render_mp3_m4b_vtt_zip_audit_and_library(self) -> None:
        cover = self.root / "cover.jpg"
        has_cover = make_cover(cover)
        library = self.root / "library" / "audiobooks"
        events: list[tuple[str, str, float, dict[str, Any]]] = []
        summary = self._render(cover_path=str(cover) if has_cover else None,
                               export_audiobookshelf=True, library_dir=library,
                               on_progress=lambda *args: events.append(args))
        self.assertTrue(summary["ok"], summary.get("failed"))
        self.assertEqual(summary["unit_total"], 5)
        self.assertEqual(summary["unit_ok"], 5)
        self.assertGreater(summary["duration_s"], 0)

        checkpoint = json.loads((self.out / "checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(len(checkpoint["units"]), 5)
        for entry in checkpoint["units"].values():
            self.assertEqual(entry["status"], "ok")
            self.assertGreater(entry["samples"], 0)
            self.assertTrue((self.out / entry["audio"]).is_file())

        mp3s = sorted((self.out / "chapters").glob("*.mp3"))
        self.assertEqual(len(mp3s), 2)
        self.assertTrue(mp3s[0].name.startswith("01_"))
        self.assertTrue(mp3s[1].name.startswith("02_"))
        self.assertGreater(mp3s[0].stat().st_size, 1000)

        m4b = self.out / "book.m4b"
        self.assertTrue(m4b.is_file())
        info = probe(m4b)
        audio = [stream for stream in info["streams"] if stream["codec_type"] == "audio"]
        self.assertEqual(len(audio), 1)
        self.assertEqual(audio[0]["codec_name"], "aac")
        self.assertEqual(len(info["chapters"]), 2)
        self.assertEqual([chapter["tags"]["title"] for chapter in info["chapters"]],
                         ["第一章 起点", "第二章 终点"])
        if has_cover:
            self.assertTrue(any(stream["codec_type"] == "video" for stream in info["streams"]))
            mp3_info = probe(mp3s[0])
            self.assertTrue(any(stream["codec_type"] == "video" for stream in mp3_info["streams"]))

        vtt = (self.out / "book.vtt").read_text(encoding="utf-8")
        self.assertTrue(vtt.startswith("WEBVTT"))
        self.assertEqual(vtt.count(" --> "), 5)
        self.assertEqual(vtt.count("NOTE chapter"), 2)
        self.assertNotIn("“", vtt)

        with zipfile.ZipFile(self.out / "chapters.zip") as bundle:
            names = sorted(bundle.namelist())
        self.assertEqual(names, [mp3.name for mp3 in mp3s])

        audit = json.loads((self.out / "audit.json").read_text(encoding="utf-8"))
        self.assertEqual(audit["schema"], "studio-audit/1")
        self.assertEqual(len(audit["chapters"]), 2)
        self.assertTrue(all(value == 0 for value in audit["collisions"].values()))
        self.assertNotIn("wav_path", json.dumps(audit["casting"]))

        normalized = self.out / "work" / "assembly" / "norm" / "ch-0001" / "u-0001.wav"
        samples = read_samples(normalized)
        self.assertEqual(len(samples), checkpoint["units"]["ch-0001/u-0001"]["samples"])
        self.assertAlmostEqual(audio_engine.active_rms_dbfs(samples), -18.0, delta=0.35)
        self.assertLessEqual(audio_engine.peak_dbfs(samples), -1.45)

        self.assertTrue(summary["audiobookshelf_exported"])
        exported = Path(summary["audiobookshelf_path"])
        self.assertTrue((exported / "book.m4b").is_file())
        self.assertTrue((exported / "book.vtt").is_file())

        stages = [event[0] for event in events]
        self.assertIn("render", stages)
        self.assertIn("chapter", stages)
        self.assertIn("package", stages)
        self.assertIn("done", stages)
        for _, _, fraction, detail in events:
            self.assertGreaterEqual(fraction, 0.0)
            self.assertLessEqual(fraction, 1.0)
            self.assertIsInstance(detail, dict)

    def test_checkpoint_resume_skips_ok_units_and_repairs_corruption(self) -> None:
        first = self._render()
        self.assertTrue(first["ok"])
        self.assertEqual(len(self.synth.calls), 1)
        second = self._render()
        self.assertTrue(second["ok"])
        self.assertEqual(len(self.synth.calls), 1, "a completed checkpoint must not re-render")

        corrupted = self.out / "audio" / "units" / "ch-0002" / "u-0001.wav"
        corrupted.write_bytes(b"not a wav")
        third = self._render()
        self.assertTrue(third["ok"])
        self.assertEqual(len(self.synth.calls), 2)
        self.assertEqual(len(self.synth.calls[1]["units"]), 1)
        self.assertEqual(self.synth.calls[1]["units"][0]["key"], "ch-0002--u-0001")
        audio_engine.parse_wav(corrupted)

    def test_reroll_single_unit_preserves_every_other_unit(self) -> None:
        first = self._render()
        self.assertTrue(first["ok"])
        checkpoint_path = self.out / "checkpoint.json"
        before = json.loads(checkpoint_path.read_text(encoding="utf-8"))["units"]
        untouched_hash = before["ch-0001/u-0001"]["audio_sha256"]
        old_hash = before["ch-0001/u-0002"]["audio_sha256"]
        old_m4b = sha(self.out / "book.m4b")

        summary = self.engine.reroll_unit(self.out, "ch-0001", "u-0002", new_seed_offset=77)
        self.assertTrue(summary["ok"], summary.get("failed"))
        self.assertEqual(len(self.synth.calls), 2)
        self.assertEqual(len(self.synth.calls[1]["units"]), 1)
        self.assertEqual(self.synth.calls[1]["units"][0]["key"], "ch-0001--u-0002")
        after = json.loads(checkpoint_path.read_text(encoding="utf-8"))["units"]
        self.assertEqual(after["ch-0001/u-0001"]["audio_sha256"], untouched_hash)
        self.assertNotEqual(after["ch-0001/u-0002"]["audio_sha256"], old_hash)
        self.assertEqual(after["ch-0001/u-0002"]["render_seed"], 2002 + 77)
        self.assertNotEqual(sha(self.out / "book.m4b"), old_m4b)
        self.assertEqual(len(list((self.out / "chapters").glob("*.mp3"))), 2)

    def test_recast_speaker_rerenders_only_that_voice(self) -> None:
        first = self._render()
        self.assertTrue(first["ok"])
        before = json.loads((self.out / "checkpoint.json").read_text(encoding="utf-8"))["units"]
        narrator_hash = before["ch-0001/u-0001"]["audio_sha256"]
        alt = {"voice_id": "alt", "voice_name": "备用", "wav_path": str(self.alt),
               "ref_text": "备用参考文本。", "seed": 3003, "gender": "male", "energy": "lively"}
        summary = self.engine.recast_speaker(self.out, "role-a", alt)
        self.assertTrue(summary["ok"], summary.get("failed"))
        self.assertEqual(len(self.synth.calls), 2)
        rendered = {unit["key"] for unit in self.synth.calls[1]["units"]}
        self.assertEqual(rendered, {"ch-0001--u-0002", "ch-0002--u-0002"})
        after = json.loads((self.out / "checkpoint.json").read_text(encoding="utf-8"))["units"]
        self.assertEqual(after["ch-0001/u-0001"]["audio_sha256"], narrator_hash)
        self.assertEqual(after["ch-0001/u-0002"]["render_seed"], 3003)
        vtt = (self.out / "book.vtt").read_text(encoding="utf-8")
        self.assertEqual(vtt.count(" --> "), 5)

    def test_single_narrator_manifest_renders(self) -> None:
        casting = {"narrator": self.casting["narrator"]}
        summary = self.engine.render(SINGLE_MANIFEST, casting, self.root / "single", seeds_dir=self.seeds)
        self.assertTrue(summary["ok"], summary.get("failed"))
        self.assertEqual(summary["unit_total"], 2)
        self.assertTrue((self.root / "single" / "book.m4b").is_file())
        self.assertEqual(len(list((self.root / "single" / "chapters").glob("*.mp3"))), 2)

    def test_failed_unit_keeps_finished_chapter_mp3_but_blocks_m4b(self) -> None:
        engine = AudioEngine(synthesizer=FakeSynth(fail_keys={"ch-0002--u-0002"}))
        summary = engine.render(self.manifest, self.casting, self.root / "partial", seeds_dir=self.seeds)
        self.assertFalse(summary["ok"])
        self.assertIn("ch-0002/u-0002", summary["failed"])
        self.assertTrue((self.root / "partial" / "chapters" / "01_第一章 起点.mp3").is_file())
        self.assertFalse((self.root / "partial" / "book.m4b").exists())


# ---------------------------------------------------------------------------
# Fake upstream pipeline (Worker 1 stand-in)
# ---------------------------------------------------------------------------


class FakePipeline:
    """Implements the exact contract signatures without touching the network."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.voices_dir = root / "voice_seeds"
        write_wav(self.voices_dir / "narrator.wav", 0.6, 210, 3000)
        write_wav(self.voices_dir / "voice-two.wav", 0.6, 300, 2600)
        write_wav(self.voices_dir / "voice-three.wav", 0.6, 420, 2400)
        self.settings: dict[str, Any] = {
            "mode": "single_narrator", "provider": "fake", "model": "fake-model", "base_url": "",
            "has_api_key": False, "use_goal_review": True, "review_max_rounds": 3,
            "tts_batch_size": 3, "export_to_audiobookshelf": True,
        }
        self._secret = ""
        self._voices = [
            {"id": "narrator", "name": "旁白", "gender": "female", "age_band": "adult",
             "energy": "steady", "median_f0_hz": 190.0, "duration_s": 0.6, "source": "test",
             "wav_path": str(self.voices_dir / "narrator.wav"), "ref_text": "旁白参考文本。",
             "seed": 2001, "description": "test narrator"},
            {"id": "voice-two", "name": "男声二号", "gender": "male", "age_band": "middle",
             "energy": "steady", "median_f0_hz": 120.0, "duration_s": 0.6, "source": "test",
             "wav_path": str(self.voices_dir / "voice-two.wav"), "ref_text": "男声参考文本。",
             "seed": 2002, "description": "test voice two"},
            {"id": "voice-three", "name": "年轻三号", "gender": "male", "age_band": "young",
             "energy": "lively", "median_f0_hz": 250.0, "duration_s": 0.6, "source": "test",
             "wav_path": str(self.voices_dir / "voice-three.wav"), "ref_text": "年轻参考文本。",
             "seed": 2003, "description": "test voice three"},
        ]

    def load_settings(self) -> dict[str, Any]:
        return dict(self.settings)

    def save_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        patch = dict(patch)
        key = patch.pop("api_key", None)
        if key is not None:
            self._secret = str(key)
            self.settings["has_api_key"] = bool(self._secret)
        for name in ("mode", "provider", "model", "base_url"):
            if name in patch:
                self.settings[name] = str(patch[name])
        for name in ("use_goal_review", "export_to_audiobookshelf"):
            if name in patch:
                self.settings[name] = bool(patch[name])
        for name in ("review_max_rounds", "tts_batch_size"):
            if name in patch:
                self.settings[name] = int(patch[name])
        return dict(self.settings)

    def discover_pi_config(self) -> dict[str, Any]:
        return {"found": False, "default_provider": None, "default_model": None, "providers": []}

    def make_llm(self, settings: dict[str, Any]) -> Any:
        return {"settings": dict(settings)}

    def make_bank(self) -> "FakePipeline":
        return self

    def list_voices(self) -> list[dict[str, Any]]:
        return [dict(voice) for voice in self._voices]

    def add_custom_voice(self, name: str, wav_bytes: bytes, ref_text: str, gender: str,
                         age_band: str, energy: str) -> dict[str, Any]:
        voice_id = f"custom-{len(self._voices)}"
        path = self.voices_dir / f"{voice_id}.wav"
        path.write_bytes(wav_bytes)
        voice = {"id": voice_id, "name": name, "gender": gender or "unknown", "age_band": age_band or "adult",
                 "energy": energy or "neutral", "median_f0_hz": 180.0, "duration_s": 0.5,
                 "source": "custom", "wav_path": str(path), "ref_text": ref_text, "seed": None,
                 "description": "uploaded"}
        self._voices.append(voice)
        return dict(voice)

    def parse_book(self, source_path: Path, work_dir: Path | None = None) -> dict[str, Any]:
        text = Path(source_path).read_text(encoding="utf-8-sig")
        chapters: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#"):
                title = line.lstrip("#").strip() or f"第 {len(chapters) + 1} 章"
                current = {"id": f"ch-{len(chapters) + 1:03d}", "index": len(chapters) + 1, "part": "",
                           "title": title, "char_count": 0, "is_front_matter": False,
                           "selected_default": True, "paragraphs": []}
                chapters.append(current)
            elif current is not None:
                current["paragraphs"].append(line)
                current["char_count"] += len(line)
        total = sum(chapter["char_count"] for chapter in chapters)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        return {"book_id": f"book-{digest}", "title": "星夜列车", "author": "测试作者",
                "cover_path": None, "chapters": chapters, "total_chars": total}

    def direct_book(self, book: dict[str, Any], chapter_ids: list[str], mode: str, llm: Any,
                    on_progress=None) -> dict[str, Any]:
        selected = [chapter for chapter in book["chapters"] if chapter["id"] in set(chapter_ids)]
        roles: dict[str, Any] = {}
        chapters = []
        for position, chapter in enumerate(selected, 1):
            units = []
            for paragraph in chapter["paragraphs"]:
                if mode == "multi_role" and "“" in paragraph:
                    roles.setdefault("role-a", {"id": "role-a", "name": "波罗", "gender": "male",
                                                "age_band": "middle", "energy": "steady"})
                    units.append({"key": f"u-{len(units) + 1:04d}", "kind": "dialogue", "speaker": "role-a",
                                  "role_name": "波罗", "text": paragraph, "spoken_text": paragraph.strip("“”")})
                else:
                    units.append({"key": f"u-{len(units) + 1:04d}", "kind": "narration", "speaker": "narrator",
                                  "role_name": "旁白", "text": paragraph, "spoken_text": paragraph})
            chapters.append({"id": chapter["id"], "index": chapter["index"], "part": chapter.get("part", ""),
                             "title": chapter["title"], "units": units})
            if on_progress is not None:
                on_progress({"stage": "directing", "chapter_id": chapter["id"], "chapter_index": position,
                             "chapters_total": len(selected), "progress": position / len(selected)})
        return {"schema": "studio-manifest/1",
                "book": {"book_id": book["book_id"], "title": book["title"], "author": book["author"]},
                "mode": mode, "roles": roles, "chapters": chapters,
                "review_summary": {"mode": mode, "units": sum(len(chapter["units"]) for chapter in chapters)}}

    def auto_cast(self, manifest: dict[str, Any], bank: Any, narrator_voice_id: str | None = None,
                  overrides: dict[str, str] | None = None) -> dict[str, Any]:
        voices = {voice["id"]: voice for voice in self.list_voices()}
        narrator_id = narrator_voice_id or "narrator"
        assignments = {"narrator": narrator_id}
        role_pool = [voice_id for voice_id in voices if voice_id != narrator_id]
        for index, role_id in enumerate(sorted((manifest.get("roles") or {}))):
            assignments[role_id] = role_pool[index % len(role_pool)]
        for role_id, voice_id in (overrides or {}).items():
            assignments[role_id] = voice_id
        cast = []
        counts: dict[str, int] = {}
        for chapter in manifest["chapters"]:
            for unit in chapter["units"]:
                counts[unit["speaker"]] = counts.get(unit["speaker"], 0) + 1
        for speaker, voice_id in assignments.items():
            voice = voices[voice_id]
            cast.append({"speaker_id": speaker, "role_name": "旁白" if speaker == "narrator" else speaker,
                         "voice_id": voice_id, "voice_name": voice["name"], "gender": voice["gender"],
                         "age_band": voice["age_band"], "energy": voice["energy"],
                         "unit_count": counts.get(speaker, 0), "rationale": "测试选角"})
        narrator = voices[narrator_id]
        return {
            "schema": "studio-casting/1",
            "narrator": {"speaker_id": "narrator", "role_name": "旁白", "voice_id": narrator_id,
                         "voice_name": narrator["name"], "gender": narrator["gender"],
                         "age_band": narrator["age_band"], "energy": narrator["energy"],
                         "unit_count": counts.get("narrator", 0), "rationale": "旁白固定"},
            "roles": {item["speaker_id"]: item for item in cast if item["speaker_id"] != "narrator"},
            "cast": [item for item in cast if item["speaker_id"] != "narrator"],
            "assignments": assignments,
            "voices": {voice_id: voices[voice_id] for voice_id in sorted(set(assignments.values()))},
            "collisions": {"same_chapter": 0, "adjacent_dialogue": 0},
            "warnings": [],
        }


class ReviewFailurePipeline(FakePipeline):
    """Director stand-in whose Pass 2 fails before any review round succeeds."""

    def direct_book(self, book: dict[str, Any], chapter_ids: list[str], mode: str, llm: Any,
                    on_progress=None, cache_dir: Path | None = None,
                    cancel_check=None) -> dict[str, Any]:
        manifest = super().direct_book(book, chapter_ids, mode, llm, on_progress=on_progress)
        manifest["review_summary"] = {
            "mode": mode,
            "review_errors": 1,
            "review_rounds": 0,
            "blockers_remaining": 1,
        }
        return manifest


BOOK_TEXT = """# 第一章 起点

夜色落在车窗上。
他提起箱子走出车厢。
“我们该下车了。”他说。

# 第二章 终点

清晨的站台很安静。
“这里就是终点。”波罗说。
"""


def wait_for(client: TestClient, job_id: str, statuses: set[str], timeout: float = 60.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    payload: dict[str, Any] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/api/jobs/{job_id}")
        if response.status_code == 200:
            payload = response.json()
            if payload.get("status") in statuses:
                return payload
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not reach {statuses}; last={payload}")


# ---------------------------------------------------------------------------
# FastAPI contract
# ---------------------------------------------------------------------------


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.root = Path(cls._tmp.name)
        cls.pipeline = FakePipeline(cls.root)
        cls.synth = FakeSynth()
        cls.app = create_app(
            data_dir=cls.root / "data",
            seeds_dir=cls.pipeline.voices_dir,
            library_dir=cls.root / "library",
            pipeline=cls.pipeline,
            engine_factory=lambda: AudioEngine(synthesizer=cls.synth),
            docker_probe=lambda: False,
            audiobookshelf_url="http://127.0.0.1:9",
        )
        cls.client = TestClient(cls.app)

        upload = cls.client.post("/api/books/upload",
                                 files={"file": ("night-train.txt", BOOK_TEXT.encode("utf-8"), "text/plain")})
        assert upload.status_code == 200, upload.text
        cls.book = upload.json()["book"]
        create = cls.client.post("/api/jobs", json={
            "book_id": cls.book["book_id"],
            "chapter_ids": [chapter["id"] for chapter in cls.book["chapters"]],
            "mode": "single_narrator",
            "narrator_voice_id": "narrator",
            "export_abs": True,
        })
        assert create.status_code == 200, create.text
        cls.job_id = create.json()["job"]["job_id"]
        cls.job = wait_for(cls.client, cls.job_id, {"completed", "failed", "cancelled"})
        assert cls.job["status"] == "completed", cls.job

        multi = cls.client.post("/api/jobs", json={
            "book_id": cls.book["book_id"],
            "chapter_ids": [chapter["id"] for chapter in cls.book["chapters"]],
            "mode": "multi_role",
            "narrator_voice_id": "narrator",
            "export_abs": False,
        })
        assert multi.status_code == 200, multi.text
        cls.multi_id = multi.json()["job"]["job_id"]
        cls.multi_job = wait_for(cls.client, cls.multi_id, {"completed", "failed", "cancelled"})
        assert cls.multi_job["status"] == "completed", cls.multi_job

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_health(self) -> None:
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertIs(payload["docker_tts"], False)
        self.assertEqual(payload["audiobookshelf_url"], "http://127.0.0.1:9")
        self.assertIs(payload["audiobookshelf_up"], False)
        cors = self.client.get("/api/health", headers={"Origin": "http://localhost:5173"})
        self.assertEqual(cors.headers.get("access-control-allow-origin"), "http://localhost:5173")

    def test_index_and_static_web_files(self) -> None:
        index = self.client.get("/")
        self.assertEqual(index.status_code, 200)
        self.assertIn("text/html", index.headers["content-type"])
        web_dir = ROOT / "studio" / "web"
        if (web_dir / "app.js").is_file():
            script = self.client.get("/static/app.js")
            self.assertEqual(script.status_code, 200)
            self.assertGreater(len(script.content), 0)

    def test_settings_roundtrip_and_api_key_never_echoed(self) -> None:
        response = self.client.get("/api/settings")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["settings"]["mode"], "single_narrator")
        self.assertIn("pi_discovered", response.json())

        update = self.client.post("/api/settings", json={
            "mode": "custom_openai", "model": "studio-model", "tts_batch_size": 4,
            "api_key": "test-only-api-key-value",
        })
        self.assertEqual(update.status_code, 200)
        settings = update.json()["settings"]
        self.assertEqual(settings["model"], "studio-model")
        self.assertEqual(settings["tts_batch_size"], 4)
        self.assertTrue(settings["has_api_key"])
        self.assertNotIn("api_key", settings)
        self.assertNotIn("test-only-api-key-value", update.text)
        again = self.client.get("/api/settings")
        self.assertNotIn("api_key", again.json()["settings"])
        self.assertNotIn("test-only-api-key-value", again.text)
        self.client.post("/api/settings", json={"mode": "single_narrator"})

    def test_voices_list_audio_range_and_upload(self) -> None:
        voices = self.client.get("/api/voices").json()["voices"]
        self.assertGreaterEqual(len(voices), 3)
        voice = voices[0]
        self.assertIn("audio_url", voice)
        audio = self.client.get("/api/voices/narrator/audio")
        self.assertEqual(audio.status_code, 200)
        self.assertTrue(audio.headers["content-type"].startswith("audio/wav"))
        ranged = self.client.get("/api/voices/narrator/audio", headers={"Range": "bytes=0-99"})
        self.assertEqual(ranged.status_code, 206)
        self.assertEqual(len(ranged.content), 100)

        upload = self.client.post(
            "/api/voices/upload",
            files={"file": ("sample.wav", wav_bytes(), "audio/wav")},
            data={"name": "新声音", "ref_text": "参考文本。", "gender": "male",
                  "age_band": "adult", "energy": "steady"},
        )
        self.assertEqual(upload.status_code, 200, upload.text)
        created = upload.json()["voice"]
        self.assertTrue(created["id"])
        self.assertEqual(created["ref_text"], "参考文本。")
        self.assertEqual(self.client.get(f"/api/voices/{created['id']}/audio").status_code, 200)

        rejected = self.client.post(
            "/api/voices/upload",
            files={"file": ("sample.txt", b"not a wav", "text/plain")},
            data={"name": "bad", "ref_text": "x"},
        )
        self.assertEqual(rejected.status_code, 400)

    def test_books_upload_and_list(self) -> None:
        self.assertTrue(self.book["book_id"])
        self.assertEqual(len(self.book["chapters"]), 2)
        self.assertEqual(self.book["title"], "星夜列车")
        listing = self.client.get("/api/books").json()["books"]
        entry = next(book for book in listing if book["book_id"] == self.book["book_id"])
        self.assertEqual(len(entry["chapters"]), 2)
        self.assertGreaterEqual(entry["job_count"], 2)
        self.assertTrue((self.root / "data" / "books" / self.book["book_id"] / "book.json").is_file())
        self.assertEqual(self.client.get("/api/books/missing-book/cover").status_code, 404)

    def test_job_status_contract_fields(self) -> None:
        job = self.client.get(f"/api/jobs/{self.job_id}").json()
        for key in ("job_id", "book_id", "title", "mode", "status", "stage_label", "progress",
                    "error", "cast", "chapters", "outputs", "logs"):
            self.assertIn(key, job)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["progress"], 1.0)
        self.assertTrue(job["cast"])
        self.assertEqual(job["cast"][0]["speaker_id"], "narrator")
        self.assertTrue(all(chapter["status"] == "done" for chapter in job["chapters"]))
        self.assertTrue(all(chapter["units_done"] == chapter["units_total"] for chapter in job["chapters"]))
        self.assertTrue(all(unit["status"] == "ok" and unit["audio_url"]
                            for chapter in job["chapters"] for unit in chapter["units"]))
        self.assertTrue(job["outputs"]["m4b_url"])
        self.assertTrue(job["outputs"]["zip_url"])
        self.assertTrue(job["outputs"]["vtt_url"])
        self.assertTrue(job["outputs"]["audiobookshelf_exported"])
        self.assertTrue(Path(job["outputs"]["audiobookshelf_path"]).is_dir())
        self.assertTrue(any("completed" in line for line in job["logs"]))

        multi = self.client.get(f"/api/jobs/{self.multi_id}").json()
        self.assertEqual(multi["mode"], "multi_role")
        self.assertGreaterEqual(len(multi["cast"]), 2)
        self.assertIn("role-a", {entry["speaker_id"] for entry in multi["cast"]})

    def test_chapter_and_unit_streaming_and_downloads(self) -> None:
        job = self.client.get(f"/api/jobs/{self.job_id}").json()
        chapter = job["chapters"][0]
        unit = chapter["units"][0]
        mp3 = self.client.get(chapter["mp3_url"])
        self.assertEqual(mp3.status_code, 200)
        self.assertTrue(mp3.headers["content-type"].startswith("audio/mpeg"))
        self.assertGreater(len(mp3.content), 1000)
        ranged = self.client.get(chapter["mp3_url"], headers={"Range": "bytes=0-99"})
        self.assertEqual(ranged.status_code, 206)
        self.assertEqual(len(ranged.content), 100)
        self.assertIn("content-range", ranged.headers)

        wav = self.client.get(unit["audio_url"])
        self.assertEqual(wav.status_code, 200)
        self.assertTrue(wav.headers["content-type"].startswith("audio/wav"))

        m4b = self.client.get(job["outputs"]["m4b_url"])
        self.assertEqual(m4b.status_code, 200)
        self.assertTrue(m4b.headers["content-type"].startswith("audio/mp4"))
        with tempfile.NamedTemporaryFile(suffix=".m4b", delete=False) as handle:
            handle.write(m4b.content)
            m4b_path = Path(handle.name)
        try:
            if FFPROBE:
                info = probe(m4b_path)
                self.assertEqual(len(info["chapters"]), 2)
        finally:
            m4b_path.unlink(missing_ok=True)

        bundle = self.client.get(job["outputs"]["zip_url"])
        self.assertEqual(bundle.status_code, 200)
        self.assertEqual(bundle.headers["content-type"], "application/zip")
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as handle:
            handle.write(bundle.content)
            zip_path = Path(handle.name)
        try:
            with zipfile.ZipFile(zip_path) as archive:
                names = archive.namelist()
        finally:
            zip_path.unlink(missing_ok=True)
        self.assertEqual(len(names), 2)
        self.assertTrue(all(name.endswith(".mp3") for name in names))

        vtt = self.client.get(job["outputs"]["vtt_url"])
        self.assertEqual(vtt.status_code, 200)
        self.assertTrue(vtt.headers["content-type"].startswith("text/vtt"))
        self.assertTrue(vtt.text.startswith("WEBVTT"))
        self.assertEqual(vtt.text.count(" --> "), 5)

    def test_reroll_endpoint(self) -> None:
        job = self.client.get(f"/api/jobs/{self.job_id}").json()
        chapter = job["chapters"][0]
        unit = chapter["units"][0]
        calls_before = len(self.synth.calls)
        response = self.client.post(f"/api/jobs/{self.job_id}/reroll",
                                    json={"chapter_id": chapter["id"], "unit_key": unit["key"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(response.json()["job"]["status"], {"rendering", "completed"})
        done = wait_for(self.client, self.job_id, {"completed", "failed", "cancelled"})
        self.assertEqual(done["status"], "completed", done.get("error"))
        self.assertGreater(len(self.synth.calls), calls_before)
        self.assertEqual(len(self.synth.calls[-1]["units"]), 1)
        self.assertTrue(self.client.get(done["chapters"][0]["mp3_url"]).status_code == 200)

    def test_recast_endpoint(self) -> None:
        response = self.client.post(f"/api/jobs/{self.job_id}/recast",
                                    json={"speaker_id": "narrator", "voice_id": "voice-two"})
        self.assertEqual(response.status_code, 200, response.text)
        done = wait_for(self.client, self.job_id, {"completed", "failed", "cancelled"})
        self.assertEqual(done["status"], "completed", done.get("error"))
        narrator = next(entry for entry in done["cast"] if entry["speaker_id"] == "narrator")
        self.assertEqual(narrator["voice_id"], "voice-two")
        self.assertEqual(narrator["voice_name"], "男声二号")

    def test_restart_preserves_books_and_jobs(self) -> None:
        app = create_app(
            data_dir=self.root / "data",
            seeds_dir=self.pipeline.voices_dir,
            library_dir=self.root / "library",
            pipeline=self.pipeline,
            engine_factory=lambda: AudioEngine(synthesizer=FakeSynth()),
            docker_probe=lambda: False,
            audiobookshelf_url="http://127.0.0.1:9",
        )
        client = TestClient(app)
        job = client.get(f"/api/jobs/{self.job_id}")
        self.assertEqual(job.status_code, 200)
        self.assertEqual(job.json()["status"], "completed")
        self.assertTrue(any(book["book_id"] == self.book["book_id"]
                            for book in client.get("/api/books").json()["books"]))
        self.assertEqual(client.get(job.json()["outputs"]["m4b_url"]).status_code, 200)

    def test_validation_and_not_found(self) -> None:
        self.assertEqual(self.client.get("/api/jobs/does-not-exist").status_code, 404)
        self.assertEqual(self.client.post("/api/jobs/does-not-exist/cancel").status_code, 404)
        self.assertEqual(self.client.post("/api/jobs", json={"book_id": "missing"}).status_code, 404)
        bad_mode = self.client.post("/api/jobs", json={
            "book_id": self.book["book_id"], "mode": "wrong_mode"})
        self.assertEqual(bad_mode.status_code, 400)
        self.assertEqual(self.client.get(f"/api/jobs/{self.job_id}/chapters/none/mp3").status_code, 404)
        self.assertEqual(self.client.get(f"/api/jobs/{self.job_id}/units/none/u-0001/wav").status_code, 404)
        self.assertEqual(self.client.get("/api/settings").status_code, 200)


class CancellationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cancel_stops_a_running_job(self) -> None:
        pipeline = FakePipeline(self.root)
        app = create_app(data_dir=self.root / "data", seeds_dir=pipeline.voices_dir,
                         library_dir=self.root / "library", pipeline=pipeline,
                         engine_factory=lambda: AudioEngine(synthesizer=BlockingSynth()),
                         docker_probe=lambda: False, audiobookshelf_url="http://127.0.0.1:9")
        client = TestClient(app)
        upload = client.post("/api/books/upload",
                             files={"file": ("night-train.txt", BOOK_TEXT.encode("utf-8"), "text/plain")})
        book = upload.json()["book"]
        create = client.post("/api/jobs", json={
            "book_id": book["book_id"],
            "chapter_ids": [chapter["id"] for chapter in book["chapters"]],
            "mode": "single_narrator",
            "narrator_voice_id": "narrator",
        })
        job_id = create.json()["job"]["job_id"]
        wait_for(client, job_id, {"rendering"})
        cancel = client.post(f"/api/jobs/{job_id}/cancel")
        self.assertEqual(cancel.status_code, 200)
        done = wait_for(client, job_id, {"cancelled"})
        self.assertEqual(done["status"], "cancelled")
        self.assertIsNone(done["error"])
        self.assertEqual(done["outputs"]["m4b_url"], None)

    def test_chapter_by_chapter_checkpoint_and_api_resume(self) -> None:
        pipeline = FakePipeline(self.root)
        direct_calls = {"count": 0}
        original_direct = pipeline.direct_book

        def counting_direct(book, chapter_ids, mode, llm, on_progress=None):
            direct_calls["count"] += 1
            return original_direct(book, chapter_ids, mode, llm, on_progress=on_progress)

        pipeline.direct_book = counting_direct
        fail_state = {"fail_ch2": True}
        synth = FakeSynth()
        original_synth = synth.synthesize

        def flaky_synth(job_dir: Path, on_progress=None, cancel=None):
            synth.fail_keys = {"ch-002--u-0002"} if fail_state["fail_ch2"] else set()
            return original_synth(job_dir, on_progress=on_progress, cancel=cancel)

        synth.synthesize = flaky_synth
        app = create_app(data_dir=self.root / "data", seeds_dir=pipeline.voices_dir,
                         library_dir=self.root / "library", pipeline=pipeline,
                         engine_factory=lambda: AudioEngine(synthesizer=synth),
                         docker_probe=lambda: False, audiobookshelf_url="http://127.0.0.1:9")
        client = TestClient(app)
        upload = client.post("/api/books/upload",
                             files={"file": ("night-train.txt", BOOK_TEXT.encode("utf-8"), "text/plain")})
        book = upload.json()["book"]
        create = client.post("/api/jobs", json={
            "book_id": book["book_id"],
            "chapter_ids": [chapter["id"] for chapter in book["chapters"]],
            "mode": "multi_role",
            "narrator_voice_id": "narrator",
        })
        job_id = create.json()["job"]["job_id"]
        failed = wait_for(client, job_id, {"failed"})
        self.assertEqual(direct_calls["count"], 1)
        ch1 = next(ch for ch in failed["chapters"] if ch["id"] == "ch-001")
        ch2 = next(ch for ch in failed["chapters"] if ch["id"] == "ch-002")
        self.assertEqual(ch1["status"], "done")
        self.assertIsNotNone(ch1["mp3_url"])
        self.assertEqual(client.get(ch1["mp3_url"]).status_code, 200)
        self.assertEqual(ch2["status"], "failed")

        calls_before_resume = len(synth.calls)
        fail_state["fail_ch2"] = False
        resumed = client.post(f"/api/jobs/{job_id}/resume")
        self.assertEqual(resumed.status_code, 200)
        completed = wait_for(client, job_id, {"completed"})
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(direct_calls["count"], 1, "resume must reuse cached manifest without re-directing")
        resume_calls = synth.calls[calls_before_resume:]
        self.assertEqual(len(resume_calls), 1)
        self.assertEqual([u["key"] for u in resume_calls[0]["units"]], ["ch-002--u-0002"])
        self.assertEqual(client.get(completed["outputs"]["m4b_url"]).status_code, 200)
        self.assertEqual(client.get(completed["outputs"]["zip_url"]).status_code, 200)
        self.assertEqual(client.post(f"/api/jobs/{job_id}/resume").status_code, 409)
        self.assertEqual(client.post("/api/jobs/does-not-exist/resume").status_code, 404)


class ReviewQualityGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multi_role_review_failure_aborts_before_manifest_and_synthesis(self) -> None:
        pipeline = ReviewFailurePipeline(self.root)
        synth = FakeSynth()
        engine_calls = {"count": 0}

        def engine_factory() -> AudioEngine:
            engine_calls["count"] += 1
            return AudioEngine(synthesizer=synth)

        app = create_app(data_dir=self.root / "data", seeds_dir=pipeline.voices_dir,
                         library_dir=self.root / "library", pipeline=pipeline,
                         engine_factory=engine_factory,
                         docker_probe=lambda: False, audiobookshelf_url="http://127.0.0.1:9")
        client = TestClient(app)
        upload = client.post("/api/books/upload",
                             files={"file": ("night-train.txt", BOOK_TEXT.encode("utf-8"), "text/plain")})
        book = upload.json()["book"]
        create = client.post("/api/jobs", json={
            "book_id": book["book_id"],
            "chapter_ids": [chapter["id"] for chapter in book["chapters"]],
            "mode": "multi_role",
            "narrator_voice_id": "narrator",
        })
        job_id = create.json()["job"]["job_id"]
        job = wait_for(client, job_id, {"failed"})
        self.assertEqual(job["status"], "failed")
        self.assertIn("跨章角色审校失败", job["error"])
        self.assertIn("断点续跑", job["error"])
        manifest_path = self.root / "data" / "jobs" / job_id / "render" / "manifest.json"
        self.assertFalse(manifest_path.exists())
        self.assertEqual(engine_calls["count"], 0)
        self.assertEqual(synth.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
