"""Book persistence, background render queue and pipeline adapters.

The server never talks to Worker 1's modules directly: :class:`StudioPipeline`
is the only place that imports ``epub_cleaner``, ``llm_client``,
``script_director``, ``voice_bank`` and ``auto_caster``. Tests can inject a
fake pipeline and a fake synthesizer, which keeps the whole API test suite
offline and independent of parallel work on those modules.

Jobs are persisted under ``data/jobs/<job_id>/job.json`` and rendered audio
lives in ``data/jobs/<job_id>/render/``. Uploaded books live under
``data/books/<book_id>/book.json`` plus their source file and cover, so a
server restart keeps every finished book and job.
"""

from __future__ import annotations

import importlib
import inspect
import json
import queue
import re
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable

from . import audio_engine
from .audio_engine import CancelledError, EngineError, atomic_json, load_json

JOB_SCHEMA = "studio-job/1"
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
ACTIVE_STATUSES = {"queued", "cleaning", "directing", "reviewing", "casting", "rendering", "packaging"}
BOOK_EXTENSIONS = {".epub", ".md", ".txt"}
MAX_UPLOAD_BYTES = 200 * 1024 * 1024


class PipelineError(RuntimeError):
    """A missing or failing upstream pipeline module."""


class StudioPipeline:
    """Lazy adapter over the five Worker 1 modules declared in the contract."""

    def __init__(self, data_dir: Path, seeds_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.seeds_dir = Path(seeds_dir)
        self._modules: dict[str, Any] = {}

    def _module(self, name: str) -> Any:
        module = self._modules.get(name)
        if module is None:
            try:
                module = importlib.import_module(f"studio.{name}")
            except Exception as exc:  # noqa: BLE001 - surfaced as a clean 500
                raise PipelineError(f"studio.{name} is unavailable: {exc}") from exc
            self._modules[name] = module
        return module

    def parse_book(self, source_path: Path, work_dir: Path | None = None) -> dict[str, Any]:
        return self._module("epub_cleaner").parse_book(Path(source_path), work_dir)

    def load_settings(self) -> dict[str, Any]:
        return self._module("llm_client").load_settings(self.data_dir)

    def save_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        return self._module("llm_client").save_settings(self.data_dir, patch)

    def discover_pi_config(self) -> dict[str, Any]:
        return self._module("llm_client").discover_pi_config()

    def make_llm(self, settings: dict[str, Any]) -> Any:
        return self._module("llm_client").LLMClient(settings, self.data_dir)

    def make_bank(self) -> Any:
        return self._module("voice_bank").VoiceBank(self.seeds_dir)

    def list_voices(self) -> list[dict[str, Any]]:
        voices = self.make_bank().list_voices()
        return list(voices) if isinstance(voices, list) else []

    def add_custom_voice(self, name: str, wav_bytes: bytes, ref_text: str, gender: str,
                         age_band: str, energy: str) -> dict[str, Any]:
        return self.make_bank().add_custom_voice(name, wav_bytes, ref_text, gender, age_band, energy)

    def direct_book(self, book: dict[str, Any], chapter_ids: list[str], mode: str, llm: Any,
                    on_progress: Callable[..., Any] | None = None,
                    cache_dir: Path | None = None,
                    cancel_check: Callable[[], None] | None = None) -> dict[str, Any]:
        director = self._module("script_director")
        return director.direct_book(book, chapter_ids, mode, llm, on_progress=on_progress,
                                    cache_dir=cache_dir, cancel_check=cancel_check)

    def auto_cast(self, manifest: dict[str, Any], bank: Any, narrator_voice_id: str | None = None,
                  overrides: dict[str, str] | None = None) -> dict[str, Any]:
        caster = self._module("auto_caster")
        return caster.auto_cast(manifest, bank, narrator_voice_id=narrator_voice_id, overrides=overrides)


def _book_summary(book: dict[str, Any]) -> dict[str, Any]:
    chapters = []
    for position, chapter in enumerate(book.get("chapters") or [], 1):
        chapters.append({
            "id": chapter.get("id") or f"ch-{position:03d}",
            "index": chapter.get("index", position),
            "part": chapter.get("part") or "",
            "title": chapter.get("title") or f"第 {position} 章",
            "char_count": int(chapter.get("char_count") or sum(len(p) for p in chapter.get("paragraphs") or [])),
            "is_front_matter": bool(chapter.get("is_front_matter")),
            "selected_default": chapter.get("selected_default", True),
        })
    return {
        "book_id": str(book.get("book_id") or ""),
        "title": str(book.get("title") or "未命名"),
        "author": str(book.get("author") or ""),
        "has_cover": bool(book.get("cover_path")),
        "total_chars": int(book.get("total_chars") or sum(item["char_count"] for item in chapters)),
        "chapters": chapters,
    }


class BookStore:
    """Persist uploaded books and their parsed text in ``data/books``."""

    def __init__(self, data_dir: Path, pipeline: StudioPipeline) -> None:
        self.data_dir = Path(data_dir)
        self.books_dir = self.data_dir / "books"
        self.books_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir = self.data_dir / "uploads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.pipeline = pipeline

    def _book_dir(self, book_id: str) -> Path:
        if not book_id or not all(char.isalnum() or char in "_-" for char in book_id):
            raise ValueError("invalid book id")
        return self.books_dir / book_id

    def get_book(self, book_id: str) -> dict[str, Any] | None:
        try:
            path = self._book_dir(book_id) / "book.json"
        except ValueError:
            return None
        return load_json(path) if path.is_file() else None

    def cover_path(self, book_id: str) -> Path | None:
        book = self.get_book(book_id)
        if not book or not book.get("cover_path"):
            return None
        candidate = self._book_dir(book_id) / str(book["cover_path"])
        return candidate if candidate.is_file() else None

    def save_upload(self, filename: str, data: bytes) -> dict[str, Any]:
        suffix = Path(filename or "").suffix.lower()
        if suffix not in BOOK_EXTENSIONS:
            raise ValueError("only .epub, .md and .txt books are supported")
        if not data:
            raise ValueError("uploaded file is empty")
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("book is larger than 200 MB")
        temporary = self.uploads_dir / f"{uuid.uuid4().hex}{suffix}"
        temporary.write_bytes(data)
        try:
            parsed = self.pipeline.parse_book(temporary, self.uploads_dir)
            book_id = str(parsed.get("book_id") or "").strip()
            if not book_id:
                raise ValueError("book parser returned no book_id")
            if suffix != ".epub":
                parsed_title = str(parsed.get("title") or "").strip()
                placeholder = (not parsed_title or parsed_title == temporary.stem
                               or re.fullmatch(r"[0-9a-f]{16,}", parsed_title) is not None)
                original_title = Path(filename).stem.strip()
                if placeholder and original_title:
                    parsed["title"] = original_title
            book_dir = self._book_dir(book_id)
            book_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(temporary, book_dir / f"source{suffix}")
            cover_name = None
            cover_raw = parsed.get("cover_path")
            if cover_raw:
                cover_source = Path(str(cover_raw))
                if not cover_source.is_file():
                    cover_source = temporary.parent / cover_source
                if cover_source.is_file():
                    cover_name = f"cover{cover_source.suffix.lower() or '.jpg'}"
                    shutil.copy2(cover_source, book_dir / cover_name)
            parsed["book_id"] = book_id
            parsed["source_path"] = f"source{suffix}"
            parsed["cover_path"] = cover_name
            parsed["uploaded_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            atomic_json(book_dir / "book.json", parsed)
            return _book_summary(parsed)
        finally:
            temporary.unlink(missing_ok=True)

    def list_books(self) -> list[dict[str, Any]]:
        books: list[dict[str, Any]] = []
        for book_dir in sorted(self.books_dir.iterdir(), key=lambda item: item.name):
            if not book_dir.is_dir() or not (book_dir / "book.json").is_file():
                continue
            try:
                summary = _book_summary(load_json(book_dir / "book.json"))
            except EngineError:
                continue
            covers = sorted(book_dir.glob("cover.*"))
            summary["cover_url"] = f"/api/books/{summary['book_id']}/cover" if covers else None
            books.append(summary)
        return books


def _stamp() -> str:
    return time.strftime("%H:%M:%S")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class JobManager:
    """Serialize render jobs through one worker thread so the GPU never races."""

    def __init__(self, *, data_dir: Path, pipeline: StudioPipeline, book_store: BookStore,
                 seeds_dir: Path | None = None, library_dir: Path | None = None,
                 engine_factory: Callable[[], Any] | None = None) -> None:
        self.data_dir = Path(data_dir)
        self.jobs_dir = self.data_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.pipeline = pipeline
        self.book_store = book_store
        self.seeds_dir = Path(seeds_dir) if seeds_dir else None
        self.library_dir = Path(library_dir) if library_dir else None
        self.engine_factory = engine_factory or audio_engine.AudioEngine
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._load_jobs()
        self._thread = threading.Thread(target=self._worker, name="studio-render-worker", daemon=True)
        self._thread.start()

    # -- persistence -------------------------------------------------------

    def _job_dir(self, job_id: str) -> Path:
        if not job_id or not all(char.isalnum() or char in "_-" for char in job_id):
            raise KeyError(job_id)
        return self.jobs_dir / job_id

    def _state_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "job.json"

    def render_dir(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "render"

    def _persist(self, job: dict[str, Any]) -> None:
        job["updated_at"] = _now()
        atomic_json(self._state_path(job["job_id"]), job)

    def _log(self, job: dict[str, Any], message: str) -> None:
        job.setdefault("logs", []).append(f"[{_stamp()}] {message}")
        if len(job["logs"]) > 500:
            del job["logs"][:-500]

    def _load_jobs(self) -> None:
        for directory in self.jobs_dir.iterdir():
            if not directory.is_dir() or not (directory / "job.json").is_file():
                continue
            try:
                job = load_json(directory / "job.json")
            except EngineError:
                continue
            if not isinstance(job, dict) or not job.get("job_id"):
                continue
            job.setdefault("logs", [])
            job.setdefault("cast", [])
            job.setdefault("chapters", [])
            job.setdefault("outputs", self._empty_outputs())
            job.setdefault("render_dir", str(self.render_dir(job["job_id"])))
            if job.get("status") in ACTIVE_STATUSES:
                job["status"] = "failed"
                job["error"] = "服务重启，任务已中断；点击「断点续跑」可从已完成进度继续。"
                job["stage_label"] = "任务已中断"
                self._log(job, "server restart interrupted this job")
                atomic_json(directory / "job.json", job)
            self._jobs[job["job_id"]] = job

    @staticmethod
    def _empty_outputs() -> dict[str, Any]:
        return {"m4b_url": None, "zip_url": None, "vtt_url": None,
                "audiobookshelf_exported": False, "audiobookshelf_path": None}

    # -- public reads ------------------------------------------------------

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return json.loads(json.dumps(job)) if job else None

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda item: item.get("created_at", ""), reverse=True)
            return [{
                "job_id": job["job_id"], "book_id": job.get("book_id"), "title": job.get("title"),
                "mode": job.get("mode"), "status": job.get("status"),
                "stage_label": job.get("stage_label"), "progress": job.get("progress", 0.0),
                "error": job.get("error"), "created_at": job.get("created_at"),
                "updated_at": job.get("updated_at"), "chapter_count": len(job.get("chapters") or []),
                "cast_count": len(job.get("cast") or []), "outputs": job.get("outputs"),
            } for job in jobs]

    def book_job_counts(self) -> dict[str, int]:
        with self._lock:
            counts: dict[str, int] = {}
            for job in self._jobs.values():
                book_id = str(job.get("book_id") or "")
                counts[book_id] = counts.get(book_id, 0) + 1
            return counts

    def artifact_path(self, job_id: str, relative: str | None) -> Path | None:
        if not relative:
            return None
        root = self.render_dir(job_id).resolve()
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    # -- job creation ------------------------------------------------------

    def start(self, payload: dict[str, Any]) -> dict[str, Any]:
        book_id = str(payload.get("book_id") or "")
        book = self.book_store.get_book(book_id)
        if book is None:
            raise KeyError(book_id)
        mode = str(payload.get("mode") or "single_narrator")
        if mode not in ("multi_role", "single_narrator"):
            raise ValueError("mode must be multi_role or single_narrator")
        all_chapters = book.get("chapters") or []
        known = {chapter.get("id") for chapter in all_chapters}
        requested = payload.get("chapter_ids") or [chapter.get("id") for chapter in all_chapters
                                                   if chapter.get("selected_default", True)]
        chapter_ids: list[str] = []
        for item in requested:
            chapter_id = str(item)
            if chapter_id in known and chapter_id not in chapter_ids:
                chapter_ids.append(chapter_id)
        if not chapter_ids:
            raise ValueError("no valid chapter_ids selected")
        job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        selected = {chapter.get("id"): chapter for chapter in all_chapters if chapter.get("id") in chapter_ids}
        chapters = []
        for position, chapter_id in enumerate(chapter_ids, 1):
            chapter = selected.get(chapter_id)
            chapters.append({
                "id": chapter_id,
                "index": int((chapter or {}).get("index") or position),
                "title": str((chapter or {}).get("title") or chapter_id),
                "status": "pending", "units_done": 0, "units_total": 0,
                "duration_s": 0.0, "mp3_url": None, "units": [],
            })
        job = {
            "schema": JOB_SCHEMA,
            "job_id": job_id,
            "book_id": book_id,
            "title": str(book.get("title") or "未命名"),
            "mode": mode,
            "status": "queued",
            "stage_label": "排队等待 GPU...",
            "progress": 0.0,
            "error": None,
            "cast": [],
            "chapters": chapters,
            "outputs": self._empty_outputs(),
            "logs": [],
            "created_at": _now(),
            "updated_at": _now(),
            "request": {
                "chapter_ids": chapter_ids,
                "mode": mode,
                "narrator_voice_id": payload.get("narrator_voice_id"),
                "voice_overrides": payload.get("voice_overrides") or {},
                "export_abs": bool(payload.get("export_abs", True)),
            },
            "render_dir": str(self.render_dir(job_id)),
        }
        self._log(job, f"job created for {job['title']} ({len(chapter_ids)} chapter(s), {mode})")
        with self._lock:
            self._jobs[job_id] = job
            self._cancel[job_id] = threading.Event()
            self._persist(job)
        self._queue.put(("render", job_id))
        return self.get_job(job_id) or job

    # -- cancellation and maintenance -------------------------------------

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            if job.get("status") in TERMINAL_STATUSES:
                return json.loads(json.dumps(job))
            event = self._cancel.setdefault(job_id, threading.Event())
            event.set()
            job["stage_label"] = "正在取消..."
            self._log(job, "cancel requested")
            self._persist(job)
            return json.loads(json.dumps(job))

    def resume(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            if job.get("status") not in ("failed", "cancelled"):
                raise RuntimeError("only failed or cancelled jobs can be resumed")
            job["status"] = "queued"
            job["stage_label"] = "正在从断点继续..."
            job["error"] = None
            self._cancel[job_id] = threading.Event()
            self._log(job, "resume requested from checkpoint")
            self._persist(job)
            self._queue.put(("render", job_id))
            return json.loads(json.dumps(job))

    def _assert_idle(self, job: dict[str, Any]) -> None:
        if job.get("status") not in TERMINAL_STATUSES:
            raise RuntimeError("job is still running")

    def _queue_maintenance(self, job: dict[str, Any], kind: str, args: dict[str, Any],
                           label: str) -> dict[str, Any]:
        with self._lock:
            self._assert_idle(job)
            job["status"] = "rendering"
            job["stage_label"] = label
            job["error"] = None
            self._log(job, label)
            self._cancel[job["job_id"]] = threading.Event()
            self._persist(job)
            self._queue.put(("maintenance", (job["job_id"], kind, args)))
            return json.loads(json.dumps(job))

    def reroll(self, job_id: str, chapter_id: str, unit_key: str, voice_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            target = self._find_unit(job, chapter_id, unit_key)
            if target is None:
                raise ValueError(f"{chapter_id}/{unit_key} is not part of this job")
            voice = self._voice(voice_id) if voice_id else None
            return self._queue_maintenance(job, "reroll",
                                           {"chapter_id": chapter_id, "unit_key": unit_key, "voice": voice},
                                           "正在重新合成单句...")

    def recast(self, job_id: str, speaker_id: str, voice_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            if not any(entry.get("speaker_id") == speaker_id for entry in job.get("cast") or []):
                raise ValueError(f"speaker {speaker_id!r} is not cast in this job")
            voice = self._voice(voice_id)
            return self._queue_maintenance(job, "recast", {"speaker_id": speaker_id, "voice": voice},
                                           "正在更换角色音色...")

    @staticmethod
    def _find_unit(job: dict[str, Any], chapter_id: str, unit_key: str) -> dict[str, Any] | None:
        for chapter in job.get("chapters") or []:
            if chapter.get("id") != chapter_id:
                continue
            for unit in chapter.get("units") or []:
                if unit.get("key") == unit_key:
                    return unit
        return None

    def _voice(self, voice_id: str) -> dict[str, Any]:
        for voice in self.pipeline.list_voices():
            if str(voice.get("id")) == str(voice_id):
                return dict(voice)
        raise ValueError(f"unknown voice {voice_id!r}")

    # -- worker ------------------------------------------------------------

    def _worker(self) -> None:
        while True:
            kind, payload = self._queue.get()
            try:
                if kind == "render":
                    self._run_render(payload)
                elif kind == "maintenance":
                    job_id, operation, args = payload
                    self._run_maintenance(job_id, operation, args)
            except Exception:  # noqa: BLE001 - the worker must never die
                traceback.print_exc()
            finally:
                self._queue.task_done()

    def _update(self, job: dict[str, Any], **fields: Any) -> None:
        with self._lock:
            job.update(fields)
            self._persist(job)

    def _run_render(self, job_id: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            event = self._cancel.get(job_id)
        if job is None:
            return
        if event is not None and event.is_set():
            self._finish_cancelled(job)
            return

        def cancel_check() -> None:
            if event is not None and event.is_set():
                raise CancelledError("render cancelled")

        try:
            book = self.book_store.get_book(job["book_id"])
            if book is None:
                raise PipelineError("uploaded book is missing from data/books")
            request = job.get("request") or {}
            mode = job["mode"]
            render_dir = self.render_dir(job_id)
            render_dir.mkdir(parents=True, exist_ok=True)
            manifest_path = render_dir / "manifest.json"
            casting_path = render_dir / "casting.json"
            settings: dict[str, Any] = {}
            try:
                settings = self.pipeline.load_settings()
            except Exception:  # noqa: BLE001 - settings are optional for single narration
                settings = {}
            batch_size = int(settings.get("tts_batch_size") or 3)

            manifest: dict[str, Any] | None = None
            if manifest_path.is_file():
                try:
                    cached_manifest = load_json(manifest_path)
                    if isinstance(cached_manifest, dict) and cached_manifest.get("chapters"):
                        manifest = audio_engine.normalize_manifest(cached_manifest)
                        self._log(job, "reusing cached script manifest")
                except EngineError:
                    manifest = None

            if manifest is None:
                self._update(job, status="cleaning", stage_label="正在整理书稿...", progress=0.02)
                cancel_check()
                self._update(job, status="directing", stage_label="正在拆解剧本与角色...", progress=0.08)
                llm = None
                if mode == "multi_role":
                    try:
                        llm = self.pipeline.make_llm(settings)
                    except PipelineError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - LLM setup failures are job failures
                        raise PipelineError(f"LLM setup failed: {exc}") from exc
                manifest = self._call_direct_book(
                    book, request["chapter_ids"], mode, llm,
                    on_progress=self._direct_progress(job),
                    cache_dir=render_dir / "cache",
                    cancel_check=cancel_check,
                )
                cancel_check()
                summary = manifest.get("review_summary") if isinstance(manifest, dict) else None
                if isinstance(summary, dict) and mode == "multi_role":
                    self._log(
                        job,
                        f"script review done: roles={summary.get('roles')}, "
                        f"aliases_merged={summary.get('aliases_merged')}, "
                        f"review_rounds={summary.get('review_rounds')}, "
                        f"review_errors={summary.get('review_errors', 0)}, "
                        f"remaining_blockers={summary.get('blockers_remaining')}",
                    )
                    if (
                        settings.get("use_goal_review", True)
                        and int(summary.get("review_errors") or 0) > 0
                        and int(summary.get("review_rounds") or 0) == 0
                    ):
                        raise PipelineError(
                            "跨章角色审校失败，已中止渲染以避免角色错配；请检查模型设置后点击「断点续跑」。"
                        )
                manifest = audio_engine.normalize_manifest(manifest)
                atomic_json(manifest_path, manifest)

            self._apply_manifest(job, manifest)

            casting: dict[str, dict[str, Any]] | None = None
            if casting_path.is_file():
                try:
                    cached_casting = load_json(casting_path)
                    if isinstance(cached_casting, dict) and cached_casting:
                        casting = cached_casting
                        self._log(job, "reusing cached voice casting")
                except EngineError:
                    casting = None

            if casting is None:
                self._update(job, status="casting", stage_label="正在匹配声音...", progress=0.28)
                bank = self.pipeline.make_bank()
                overrides = {str(key): str(value) for key, value in (request.get("voice_overrides") or {}).items()}
                raw_casting = self.pipeline.auto_cast(manifest, bank,
                                                      narrator_voice_id=request.get("narrator_voice_id"),
                                                      overrides=overrides)
                casting = self._enrich_casting(raw_casting, manifest)
                atomic_json(casting_path, casting)

            cast = self._build_cast(manifest, casting)
            self._update(job, cast=cast)
            cancel_check()
            cover = self.book_store.cover_path(job["book_id"])
            self._update(job, status="rendering", stage_label="正在逐章合成音频...", progress=max(0.30, float(job.get("progress") or 0.0)))
            engine = self.engine_factory()
            export_abs = bool(request.get("export_abs")) and self.library_dir is not None
            summary = engine.render(
                manifest, casting, render_dir,
                batch_size=max(1, min(8, batch_size)),
                cover_path=str(cover) if cover else None,
                export_audiobookshelf=export_abs,
                library_dir=self.library_dir,
                seeds_dir=self.seeds_dir,
                on_progress=self._engine_progress(job),
                cancel=event,
                chapter_by_chapter=True,
            )
            cancel_check()
            self._apply_summary(job, summary)
            if summary.get("ok"):
                self._update(job, status="completed", stage_label="全部完成", progress=1.0, error=None)
                self._log(job, f"completed: {summary.get('unit_total')} unit(s), "
                               f"{summary.get('duration_s')}s audio")
            else:
                failed = summary.get("failed") or []
                error = f"{len(failed)} 个片段未能合成"
                if failed:
                    error += "：" + ", ".join(failed[:8])
                self._update(job, status="failed", stage_label="合成失败", error=error,
                             progress=max(0.3, float(job.get("progress") or 0)))
                self._log(job, error)
        except CancelledError:
            self._finish_cancelled(job)
        except (PipelineError, EngineError, ValueError, KeyError) as exc:
            self._update(job, status="failed", stage_label="任务失败", error=str(exc)[:800])
            self._log(job, f"failed: {exc}")
        except Exception as exc:  # noqa: BLE001 - surface unexpected failures in job logs
            self._update(job, status="failed", stage_label="任务失败", error=f"{type(exc).__name__}: {exc}"[:800])
            self._log(job, f"unexpected failure: {type(exc).__name__}: {exc}")
            self._log(job, traceback.format_exc()[-1200:])
        finally:
            with self._lock:
                self._persist(job)

    def _run_maintenance(self, job_id: str, operation: str, args: dict[str, Any]) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            event = self._cancel.get(job_id)
        if job is None:
            return
        try:
            engine = self.engine_factory()
            render_dir = self.render_dir(job_id)
            if operation == "reroll":
                summary = engine.reroll_unit(render_dir, args["chapter_id"], args["unit_key"],
                                             voice=args.get("voice"),
                                             on_progress=self._engine_progress(job), cancel=event)
            elif operation == "recast":
                summary = engine.recast_speaker(render_dir, args["speaker_id"], args["voice"],
                                                on_progress=self._engine_progress(job), cancel=event)
                self._update_cast_voice(job, args["speaker_id"], args["voice"])
            else:
                raise EngineError(f"unknown maintenance operation {operation!r}")
            if event is not None and event.is_set():
                self._finish_cancelled(job)
                return
            self._apply_summary(job, summary)
            if summary.get("ok"):
                self._update(job, status="completed", stage_label="重新合成完成", progress=1.0, error=None)
                self._log(job, f"{operation} finished")
            else:
                self._update(job, status="failed", stage_label="重新合成失败",
                             error=f"{len(summary.get('failed') or [])} 个片段未能合成")
                self._log(job, f"{operation} failed: {summary.get('failed')}")
        except CancelledError:
            self._finish_cancelled(job)
        except (PipelineError, EngineError, ValueError, KeyError) as exc:
            self._update(job, status="failed", stage_label="重新合成失败", error=str(exc)[:800])
            self._log(job, f"{operation} failed: {exc}")
        except Exception as exc:  # noqa: BLE001
            self._update(job, status="failed", stage_label="重新合成失败", error=f"{type(exc).__name__}: {exc}"[:800])
            self._log(job, traceback.format_exc()[-1200:])
        finally:
            with self._lock:
                self._persist(job)

    def _finish_cancelled(self, job: dict[str, Any]) -> None:
        self._update(job, status="cancelled", stage_label="已取消", error=None,
                     progress=min(0.99, float(job.get("progress") or 0)))
        self._log(job, "cancelled")

    # -- manifest, casting and progress -----------------------------------

    def _call_direct_book(self, book: dict[str, Any], chapter_ids: list[str], mode: str, llm: Any, *,
                          on_progress: Callable[..., Any] | None, cache_dir: Path,
                          cancel_check: Callable[[], None]) -> dict[str, Any]:
        fn = self.pipeline.direct_book
        kwargs: dict[str, Any] = {"on_progress": on_progress}
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if "cache_dir" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["cache_dir"] = cache_dir
        if "cancel_check" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["cancel_check"] = cancel_check
        return fn(book, chapter_ids, mode, llm, **kwargs)

    def _direct_progress(self, job: dict[str, Any]) -> Callable[..., Any]:
        def callback(*args: Any, **kwargs: Any) -> None:
            payload = args[0] if args and isinstance(args[0], dict) else kwargs
            stage = str(payload.get("stage") or "")
            chapter_index = payload.get("chapter_index")
            chapters_total = payload.get("chapters_total")
            if stage == "reviewing":
                label = "正在进行跨章审稿..."
            elif chapter_index and chapters_total:
                prefix = "复用缓存" if payload.get("cached") else "正在生成"
                label = f"{prefix}第 {chapter_index}/{chapters_total} 章剧本..."
            else:
                label = "正在生成剧本..."
            if isinstance(payload.get("progress"), (int, float)):
                fraction = float(payload["progress"])
            elif chapter_index and chapters_total:
                fraction = float(chapter_index) / float(chapters_total)
            else:
                fraction = 0.0
            with self._lock:
                if job.get("status") in TERMINAL_STATUSES:
                    return
                if stage == "reviewing":
                    job["status"] = "reviewing"
                elif stage == "directing":
                    job["status"] = "directing"
                job["stage_label"] = label
                job["progress"] = max(float(job.get("progress") or 0.0), 0.08 + 0.18 * max(0.0, min(1.0, fraction)))
                self._persist(job)
        return callback

    def _engine_progress(self, job: dict[str, Any]) -> Callable[[str, str, float, dict[str, Any]], None]:
        def callback(stage: str, label: str, fraction: float, detail: dict[str, Any]) -> None:
            with self._lock:
                if job.get("status") in TERMINAL_STATUSES:
                    return
                if stage == "render":
                    job["status"] = "rendering"
                    job["stage_label"] = label
                    job["progress"] = round(0.30 + 0.62 * max(0.0, min(1.0, fraction)), 4)
                elif stage == "chapter":
                    job["status"] = "rendering"
                    job["stage_label"] = label
                    job["progress"] = round(0.30 + 0.62 * max(0.0, min(1.0, fraction)), 4)
                elif stage == "package":
                    job["status"] = "packaging"
                    job["stage_label"] = label
                    job["progress"] = round(0.92 + 0.07 * max(0.0, min(1.0, fraction)), 4)
                elif stage == "done":
                    job["progress"] = 0.99
                chapter_id = detail.get("chapter_id")
                if chapter_id:
                    chapter = next((item for item in job.get("chapters") or []
                                    if item.get("id") == chapter_id), None)
                    if chapter is not None:
                        if detail.get("unit_key"):
                            unit = next((item for item in chapter.get("units") or []
                                         if item.get("key") == detail["unit_key"]), None)
                            if unit is not None:
                                unit["status"] = detail.get("status") or unit.get("status") or "pending"
                                if detail.get("duration_s") is not None:
                                    unit["duration_s"] = round(float(detail["duration_s"]), 3)
                                if detail.get("audio"):
                                    unit["_audio_path"] = str(detail["audio"])
                                    unit["audio_url"] = (f"/api/jobs/{job['job_id']}/units/"
                                                         f"{chapter_id}/{unit['key']}/wav")
                        if detail.get("chapter_units_done") is not None:
                            chapter["units_done"] = int(detail["chapter_units_done"])
                        if detail.get("chapter_units_total") is not None:
                            chapter["units_total"] = int(detail["chapter_units_total"])
                        if stage == "chapter":
                            chapter["status"] = detail.get("status") or chapter.get("status")
                            chapter["duration_s"] = round(float(detail.get("duration_s") or 0), 3)
                            if detail.get("mp3"):
                                chapter["_mp3_path"] = str(detail["mp3"])
                                chapter["mp3_url"] = f"/api/jobs/{job['job_id']}/chapters/{chapter_id}/mp3"
                        elif stage == "render" and detail.get("status") in ("ok", "failed"):
                            if chapter.get("status") != "done":
                                chapter["status"] = "rendering"
                self._persist(job)
        return callback

    def _apply_manifest(self, job: dict[str, Any], manifest: dict[str, Any]) -> None:
        roles = manifest.get("roles") or {}
        existing_chapters = {
            chapter.get("id"): chapter for chapter in (job.get("chapters") or []) if isinstance(chapter, dict)
        }
        chapters: list[dict[str, Any]] = []
        for chapter in manifest["chapters"]:
            prev_ch = existing_chapters.get(chapter["id"]) or {}
            prev_units = {
                u.get("key"): u for u in (prev_ch.get("units") or []) if isinstance(u, dict)
            }
            units = []
            for unit in chapter["units"]:
                speaker = unit["speaker"]
                role = roles.get(speaker) if isinstance(roles.get(speaker), dict) else {}
                prev_u = prev_units.get(unit["key"]) or {}
                kept_ok = prev_u.get("status") == "ok" and bool(prev_u.get("_audio_path"))
                entry: dict[str, Any] = {
                    "key": unit["key"], "speaker": speaker,
                    "role_name": unit.get("role_name") or role.get("name") or speaker,
                    "text": unit["text"],
                    "status": "ok" if kept_ok else "pending",
                    "duration_s": round(float(prev_u.get("duration_s") or 0.0), 3) if kept_ok else 0.0,
                    "audio_url": prev_u.get("audio_url") if kept_ok else None,
                }
                if kept_ok:
                    entry["_audio_path"] = prev_u["_audio_path"]
                units.append(entry)
            done_count = sum(1 for u in units if u["status"] == "ok")
            ch_done = prev_ch.get("status") == "done" and done_count == len(units) and bool(prev_ch.get("_mp3_path"))
            ch_entry: dict[str, Any] = {
                "id": chapter["id"], "index": chapter["index"], "title": chapter["title"],
                "status": "done" if ch_done else "pending",
                "units_done": done_count, "units_total": len(units),
                "duration_s": round(float(prev_ch.get("duration_s") or 0.0), 3) if ch_done else 0.0,
                "mp3_url": prev_ch.get("mp3_url") if ch_done else None,
                "units": units,
            }
            if ch_done:
                ch_entry["_mp3_path"] = prev_ch["_mp3_path"]
            chapters.append(ch_entry)
        with self._lock:
            job["chapters"] = chapters
            self._persist(job)

    def _enrich_casting(self, casting: Any, manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
        if not isinstance(casting, dict):
            raise PipelineError("auto_cast returned no casting object")
        voices = {str(voice.get("id")): dict(voice) for voice in self.pipeline.list_voices()}
        casting_voices = casting.get("voices") if isinstance(casting.get("voices"), dict) else {}
        for voice_id, voice in casting_voices.items():
            if isinstance(voice, dict):
                voices.setdefault(str(voice_id), dict(voice))
        roles = manifest.get("roles") or {}
        used = sorted({unit["speaker"] for chapter in manifest["chapters"] for unit in chapter["units"]})
        entries: dict[str, Any] = {}
        assignments = casting.get("assignments")
        if isinstance(assignments, dict) and assignments:
            cast_entries = {str(item.get("speaker_id")): item for item in casting.get("cast") or []
                            if isinstance(item, dict) and item.get("speaker_id")}
            narrator_entry = casting.get("narrator") if isinstance(casting.get("narrator"), dict) else {}
            for speaker in used:
                voice_id = assignments.get(speaker)
                entry = dict(cast_entries.get(speaker) or (narrator_entry if speaker == "narrator" else {}))
                if voice_id:
                    entry["voice_id"] = voice_id
                entries[speaker] = entry
        else:
            source = casting.get("speakers") if isinstance(casting.get("speakers"), dict) else casting
            for speaker in used:
                entries[speaker] = source.get(speaker)
        enriched: dict[str, dict[str, Any]] = {}
        for speaker in used:
            raw = entries.get(speaker)
            if isinstance(raw, str):
                raw = {"voice_id": raw}
            if not isinstance(raw, dict):
                raw = {}
            voice_id = raw.get("voice_id") or raw.get("id")
            base = dict(voices.get(str(voice_id))) if voice_id and str(voice_id) in voices else {}
            merged = {**base, **raw}
            if not merged.get("wav_path") and not merged.get("ref_audio"):
                if not voice_id:
                    raise PipelineError(f"auto_cast produced no voice for speaker {speaker!r}")
                raise PipelineError(f"voice bank entry {voice_id!r} has no wav_path")
            merged.setdefault("voice_id", voice_id or speaker)
            role = roles.get(speaker) if isinstance(roles.get(speaker), dict) else {}
            merged.setdefault("voice_name", merged.get("name") or str(merged["voice_id"]))
            merged["role_name"] = role.get("name") or merged.get("role_name") or merged.get("voice_name")
            if "gender" not in merged and role.get("gender"):
                merged["gender"] = role["gender"]
            if "energy" not in merged and role.get("energy"):
                merged["energy"] = role["energy"]
            if "rationale" not in merged and role.get("rationale"):
                merged["rationale"] = role["rationale"]
            if "ref_text" not in merged and merged.get("description"):
                merged["ref_text"] = merged["description"]
            enriched[speaker] = merged
        return enriched

    @staticmethod
    def _build_cast(manifest: dict[str, Any], casting: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for chapter in manifest["chapters"]:
            for unit in chapter["units"]:
                counts[unit["speaker"]] = counts.get(unit["speaker"], 0) + 1
        roles = manifest.get("roles") or {}
        speakers = sorted(counts, key=lambda speaker: (speaker != "narrator", speaker))
        cast = []
        for speaker in speakers:
            voice = casting.get(speaker) or {}
            role = roles.get(speaker) if isinstance(roles.get(speaker), dict) else {}
            cast.append({
                "speaker_id": speaker,
                "role_name": role.get("name") or voice.get("role_name") or speaker,
                "voice_id": voice.get("voice_id") or speaker,
                "voice_name": voice.get("voice_name") or voice.get("name") or speaker,
                "gender": voice.get("gender") or role.get("gender") or "",
                "energy": voice.get("energy") or role.get("energy") or "",
                "unit_count": counts[speaker],
                "rationale": voice.get("rationale") or role.get("rationale") or "",
            })
        return cast

    def _apply_summary(self, job: dict[str, Any], summary: dict[str, Any]) -> None:
        summary_chapters = {chapter["id"]: chapter for chapter in summary.get("chapters") or []}
        with self._lock:
            for chapter in job.get("chapters") or []:
                update = summary_chapters.get(chapter["id"])
                if not update:
                    continue
                chapter["status"] = update.get("status") or chapter.get("status")
                chapter["units_done"] = update.get("units_done", chapter.get("units_done"))
                chapter["units_total"] = update.get("units_total", chapter.get("units_total"))
                chapter["duration_s"] = round(float(update.get("duration_s") or 0), 3)
                if update.get("mp3"):
                    chapter["_mp3_path"] = str(update["mp3"])
                    chapter["mp3_url"] = f"/api/jobs/{job['job_id']}/chapters/{chapter['id']}/mp3"
                units = {unit["key"]: unit for unit in update.get("units") or []}
                for unit in chapter.get("units") or []:
                    fresh = units.get(unit["key"])
                    if not fresh:
                        continue
                    unit["status"] = fresh.get("status") or unit.get("status")
                    unit["duration_s"] = round(float(fresh.get("duration_s") or 0), 3)
                    if fresh.get("audio"):
                        unit["_audio_path"] = str(fresh["audio"])
                        unit["audio_url"] = f"/api/jobs/{job['job_id']}/units/{chapter['id']}/{unit['key']}/wav"
            outputs = job.setdefault("outputs", self._empty_outputs())
            produced = summary.get("outputs") or {}
            job_id = job["job_id"]
            if produced.get("m4b"):
                outputs["m4b_url"] = f"/api/jobs/{job_id}/download/m4b"
            if produced.get("zip"):
                outputs["zip_url"] = f"/api/jobs/{job_id}/download/chapters.zip"
            if produced.get("vtt"):
                outputs["vtt_url"] = f"/api/jobs/{job_id}/download/vtt"
            outputs["audiobookshelf_exported"] = bool(summary.get("audiobookshelf_exported"))
            outputs["audiobookshelf_path"] = summary.get("audiobookshelf_path")
            total = max(1, int(summary.get("unit_total") or 1))
            job["progress"] = round(0.30 + 0.69 * (int(summary.get("unit_ok") or 0) / total), 4)
            self._persist(job)

    @staticmethod
    def _update_cast_voice(job: dict[str, Any], speaker_id: str, voice: dict[str, Any]) -> None:
        for entry in job.get("cast") or []:
            if entry.get("speaker_id") == speaker_id:
                entry["voice_id"] = voice.get("voice_id") or voice.get("id") or speaker_id
                entry["voice_name"] = voice.get("voice_name") or voice.get("name") or entry["voice_id"]
                entry["gender"] = voice.get("gender") or entry.get("gender") or ""
                entry["energy"] = voice.get("energy") or entry.get("energy") or ""
