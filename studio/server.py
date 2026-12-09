"""FastAPI server for the audiobook studio Web UI.

Run with ``python -m studio.server --host 127.0.0.1 --port 8080``. The app
serves ``studio/web/`` statically, exposes the REST contract from
``api_contract.md`` and streams MP3/WAV/M4B/ZIP/VTT files through Starlette's
``FileResponse`` (which supports HTTP range requests), so inline playback and
seeking work in the browser.

Everything is local-first: paths come from the project root or environment
variables (``AUDIOBOOK_STUDIO_DATA``, ``AUDIOBOOK_SEEDS_DIR``,
``AUDIOBOOK_LIBRARY_DIR``, ``AUDIOBOOKSHELF_URL``) and there are no personal
paths or external service URLs baked into the code.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from . import audio_engine
from .jobs import BookStore, JobManager, PipelineError, StudioPipeline

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = Path(__file__).resolve().parent / "web"
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_SEEDS_DIR = PROJECT_ROOT / "voice_seeds"
DEFAULT_LIBRARY_DIR = PROJECT_ROOT / "library" / "audiobooks"
DEFAULT_AUDIOBOOKSHELF = "http://localhost:13378"
MAX_VOICE_BYTES = 50 * 1024 * 1024

HTML_FALLBACK = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>audiobook-studio</title></head>
<body style="font-family: system-ui; margin: 3rem">
<h1>audiobook-studio API is running</h1>
<p>The Web UI files are not installed yet; the REST API is available under <code>/api</code>.</p>
</body></html>"""


class JobRequest(BaseModel):
    book_id: str
    chapter_ids: list[str] = Field(default_factory=list)
    mode: str = "single_narrator"
    narrator_voice_id: str | None = None
    voice_overrides: dict[str, str] | None = None
    export_abs: bool = True


class RerollRequest(BaseModel):
    chapter_id: str
    unit_key: str
    voice_id: str | None = None


class RecastRequest(BaseModel):
    speaker_id: str
    voice_id: str


def _safe_settings(settings: Any) -> dict[str, Any]:
    if not isinstance(settings, dict):
        return {}
    clean = {key: value for key, value in settings.items() if key != "api_key"}
    if "api_key" in settings:
        clean["has_api_key"] = bool(settings.get("api_key"))
    return clean


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    """Drop internal artifact paths before serializing a job for the UI."""
    copy = json.loads(json.dumps(job))
    copy.pop("render_dir", None)
    for chapter in copy.get("chapters") or []:
        chapter.pop("_mp3_path", None)
        for unit in chapter.get("units") or []:
            unit.pop("_audio_path", None)
    return copy


def _http_up(url: str, timeout: float = 0.6) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # noqa: S310 - local health probe
            return 200 <= int(response.status) < 500
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _voice_audio_file(voice: dict[str, Any]) -> Path | None:
    raw = voice.get("wav_path") or voice.get("ref_audio") or voice.get("path")
    if not isinstance(raw, str) or not raw:
        return None
    candidate = Path(raw).resolve()
    if candidate.suffix.lower() != ".wav" or not candidate.is_file():
        return None
    return candidate


def create_app(*, data_dir: Path | str | None = None, seeds_dir: Path | str | None = None,
               library_dir: Path | str | None = None, pipeline: Any | None = None,
               engine_factory: Any | None = None, docker_probe: Any | None = None,
               audiobookshelf_url: str | None = None) -> FastAPI:
    data_root = Path(data_dir or os.environ.get("AUDIOBOOK_STUDIO_DATA", DEFAULT_DATA_DIR)).resolve()
    seeds_root = Path(seeds_dir or os.environ.get("AUDIOBOOK_SEEDS_DIR", DEFAULT_SEEDS_DIR)).resolve()
    library_root = Path(library_dir or os.environ.get("AUDIOBOOK_LIBRARY_DIR", DEFAULT_LIBRARY_DIR)).resolve()
    data_root.mkdir(parents=True, exist_ok=True)
    library_root.mkdir(parents=True, exist_ok=True)
    abs_url = audiobookshelf_url or os.environ.get("AUDIOBOOKSHELF_URL", DEFAULT_AUDIOBOOKSHELF)

    studio_pipeline = pipeline if pipeline is not None else StudioPipeline(data_root, seeds_root)
    book_store = BookStore(data_root, studio_pipeline)
    manager = JobManager(data_dir=data_root, pipeline=studio_pipeline, book_store=book_store,
                         seeds_dir=seeds_root, library_dir=library_root,
                         engine_factory=engine_factory)

    docker_cache: dict[str, Any] = {"at": 0.0, "value": False}

    def probe_docker() -> bool:
        if docker_probe is not None:
            return bool(docker_probe())
        now = time.monotonic()
        if now - docker_cache["at"] > 15.0:
            docker_cache["value"] = audio_engine.docker_tts_available()
            docker_cache["at"] = now
        return bool(docker_cache["value"])

    app = FastAPI(title="audiobook-studio", version="1.0.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Length", "Content-Range", "Accept-Ranges"],
    )
    app.state.service = {
        "data_dir": data_root, "seeds_dir": seeds_root, "library_dir": library_root,
        "pipeline": studio_pipeline, "book_store": book_store, "jobs": manager,
        "docker_probe": probe_docker, "audiobookshelf_url": abs_url,
    }

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "docker_tts": probe_docker(),
            "audiobookshelf_url": abs_url,
            "audiobookshelf_up": _http_up(abs_url),
        }

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        try:
            settings = studio_pipeline.load_settings()
            discovered = studio_pipeline.discover_pi_config()
        except PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"settings": _safe_settings(settings), "pi_discovered": discovered}

    @app.post("/api/settings")
    async def post_settings(request: Request) -> dict[str, Any]:
        try:
            patch = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail="settings body must be JSON") from exc
        if not isinstance(patch, dict):
            raise HTTPException(status_code=400, detail="settings body must be an object")
        try:
            saved = studio_pipeline.save_settings(patch)
        except PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"settings": _safe_settings(saved)}

    @app.get("/api/voices")
    def list_voices() -> dict[str, Any]:
        try:
            voices = studio_pipeline.list_voices()
        except PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        result = []
        for voice in voices:
            item = dict(voice)
            item.setdefault("audio_url", f"/api/voices/{item.get('id')}/audio")
            result.append(item)
        return {"voices": result}

    @app.get("/api/voices/{voice_id}/audio")
    def voice_audio(voice_id: str) -> FileResponse:
        try:
            voices = studio_pipeline.list_voices()
        except PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        voice = next((item for item in voices if str(item.get("id")) == voice_id), None)
        if voice is None:
            raise HTTPException(status_code=404, detail="voice not found")
        path = _voice_audio_file(voice)
        if path is None:
            raise HTTPException(status_code=404, detail="voice audio is unavailable")
        return FileResponse(path, media_type="audio/wav", filename=f"{voice_id}.wav")

    @app.post("/api/voices/upload")
    def upload_voice(file: UploadFile = File(...), name: str = Form(...), ref_text: str = Form(...),
                     gender: str = Form(""), age_band: str = Form(""), energy: str = Form("")) -> dict[str, Any]:
        filename = file.filename or ""
        if Path(filename).suffix.lower() != ".wav":
            raise HTTPException(status_code=400, detail="voice upload must be a .wav file")
        payload = file.file.read(MAX_VOICE_BYTES + 1)
        if len(payload) > MAX_VOICE_BYTES:
            raise HTTPException(status_code=413, detail="voice sample is larger than 50 MB")
        if len(payload) < 44 or payload[:4] != b"RIFF" or payload[8:12] != b"WAVE":
            raise HTTPException(status_code=400, detail="voice upload is not a RIFF/WAVE file")
        if not name.strip() or not ref_text.strip():
            raise HTTPException(status_code=400, detail="name and ref_text are required")
        try:
            voice = studio_pipeline.add_custom_voice(name.strip(), payload, ref_text.strip(),
                                                     gender.strip(), age_band.strip(), energy.strip())
        except PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        item = dict(voice) if isinstance(voice, dict) else {}
        item.setdefault("audio_url", f"/api/voices/{item.get('id')}/audio")
        return {"voice": item}

    @app.post("/api/books/upload")
    def upload_book(file: UploadFile = File(...)) -> dict[str, Any]:
        filename = file.filename or ""
        suffix = Path(filename).suffix.lower()
        if suffix not in (".epub", ".md", ".txt"):
            raise HTTPException(status_code=400, detail="only .epub, .md and .txt books are supported")
        data = file.file.read(200 * 1024 * 1024 + 1)
        if len(data) > 200 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="book is larger than 200 MB")
        try:
            book = book_store.save_upload(filename, data)
        except PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"book": book}

    @app.get("/api/books")
    def list_books() -> dict[str, Any]:
        counts = manager.book_job_counts()
        books = book_store.list_books()
        for book in books:
            book["job_count"] = counts.get(book["book_id"], 0)
        return {"books": books}

    @app.get("/api/books/{book_id}/cover")
    def book_cover(book_id: str) -> FileResponse:
        path = book_store.cover_path(book_id)
        if path is None:
            raise HTTPException(status_code=404, detail="cover not found")
        media = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        return FileResponse(path, media_type=media)

    @app.post("/api/jobs")
    def create_job(payload: JobRequest) -> dict[str, Any]:
        if payload.mode not in ("multi_role", "single_narrator"):
            raise HTTPException(status_code=400, detail="mode must be multi_role or single_narrator")
        try:
            job = manager.start(payload.model_dump())
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="book not found") from exc
        except (ValueError, PipelineError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"job": _public_job(job)}

    @app.get("/api/jobs")
    def list_jobs() -> dict[str, Any]:
        return {"jobs": manager.list_jobs()}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        job = manager.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return _public_job(job)

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict[str, Any]:
        try:
            job = manager.cancel(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        return {"job": _public_job(job)}

    @app.post("/api/jobs/{job_id}/resume")
    def resume_job(job_id: str) -> dict[str, Any]:
        try:
            job = manager.resume(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"job": _public_job(job)}

    @app.post("/api/jobs/{job_id}/reroll")
    def reroll(job_id: str, payload: RerollRequest) -> dict[str, Any]:
        try:
            job = manager.reroll(job_id, payload.chapter_id, payload.unit_key, payload.voice_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"job": _public_job(job)}

    @app.post("/api/jobs/{job_id}/recast")
    def recast(job_id: str, payload: RecastRequest) -> dict[str, Any]:
        try:
            job = manager.recast(job_id, payload.speaker_id, payload.voice_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except PipelineError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"job": _public_job(job)}

    def _job_or_404(job_id: str) -> dict[str, Any]:
        job = manager.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="job not found")
        return job

    @app.get("/api/jobs/{job_id}/chapters/{chapter_id}/mp3")
    def chapter_mp3(job_id: str, chapter_id: str) -> FileResponse:
        job = _job_or_404(job_id)
        chapter = next((item for item in job.get("chapters") or [] if item.get("id") == chapter_id), None)
        if chapter is None:
            raise HTTPException(status_code=404, detail="chapter not found")
        path = manager.artifact_path(job_id, chapter.get("_mp3_path"))
        if path is None:
            raise HTTPException(status_code=404, detail="chapter MP3 is not ready")
        return FileResponse(path, media_type="audio/mpeg", filename=path.name)

    @app.get("/api/jobs/{job_id}/units/{chapter_id}/{unit_key}/wav")
    def unit_wav(job_id: str, chapter_id: str, unit_key: str) -> FileResponse:
        job = _job_or_404(job_id)
        chapter = next((item for item in job.get("chapters") or [] if item.get("id") == chapter_id), None)
        if chapter is None:
            raise HTTPException(status_code=404, detail="chapter not found")
        unit = next((item for item in chapter.get("units") or [] if item.get("key") == unit_key), None)
        if unit is None:
            raise HTTPException(status_code=404, detail="unit not found")
        path = manager.artifact_path(job_id, unit.get("_audio_path"))
        if path is None:
            raise HTTPException(status_code=404, detail="unit audio is not ready")
        return FileResponse(path, media_type="audio/wav", filename=path.name)

    def _download(job_id: str, relative: str, media_type: str, suffix: str) -> FileResponse:
        job = _job_or_404(job_id)
        path = manager.artifact_path(job_id, relative)
        if path is None:
            raise HTTPException(status_code=404, detail="file is not ready")
        title = audio_engine.safe_filename(str(job.get("title") or "audiobook"), "audiobook")
        return FileResponse(path, media_type=media_type, filename=f"{title}{suffix}")

    @app.get("/api/jobs/{job_id}/download/m4b")
    def download_m4b(job_id: str) -> FileResponse:
        return _download(job_id, "book.m4b", "audio/mp4", ".m4b")

    @app.get("/api/jobs/{job_id}/download/chapters.zip")
    def download_zip(job_id: str) -> FileResponse:
        return _download(job_id, "chapters.zip", "application/zip", "_chapters.zip")

    @app.get("/api/jobs/{job_id}/download/vtt")
    def download_vtt(job_id: str) -> FileResponse:
        return _download(job_id, "book.vtt", "text/vtt", ".vtt")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        page = WEB_DIR / "index.html"
        if page.is_file():
            return HTMLResponse(page.read_text(encoding="utf-8"))
        return HTMLResponse(HTML_FALLBACK)

    @app.get("/{path:path}", include_in_schema=False)
    def web_file(path: str):  # noqa: ANN201 - returns FileResponse or HTMLResponse
        relative = path[7:] if path.startswith("static/") else path
        candidate = (WEB_DIR / relative).resolve()
        try:
            candidate.relative_to(WEB_DIR.resolve())
        except ValueError as exc:
            raise HTTPException(status_code=404, detail="not found") from exc
        if candidate.is_file():
            return FileResponse(candidate)
        if relative in ("", "index.html"):
            return HTMLResponse(HTML_FALLBACK)
        raise HTTPException(status_code=404, detail="not found")

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="studio.server", description="audiobook-studio FastAPI server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--seeds-dir", type=Path)
    parser.add_argument("--library-dir", type=Path)
    args = parser.parse_args(argv)
    app = create_app(data_dir=args.data_dir, seeds_dir=args.seeds_dir, library_dir=args.library_dir)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
