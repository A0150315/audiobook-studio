"""Turn a cleaned book into a render-ready script manifest.

Two modes are supported:

``single_narrator``
    No LLM calls.  Paragraphs are packed into narration units at Chinese
    sentence boundaries (120 characters max) and printed footnote markers are
    removed from ``spoken_text`` only.

``multi_role``
    Pass 1 annotates each chapter in chunks: dialogue/narration split, speaker
    attribution and short textual evidence snippets, with a strict exact-text
    check and a deterministic quote-based repair when the model drops text.
    Pass 2 is a Goal-style auto-review loop: aliases are merged, unknown
    speakers and quote-less dialogue are resolved from context, mislabelled
    poetry/narration lines are fixed, and every role receives a
    ``CharacterVoiceProfile``.

``on_progress``, when given, receives one dictionary per pipeline event with
``stage``, ``mode``, ``progress`` and chapter/pass details.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable

from .llm_client import LLMConfigError, LLMError
from .voice_bank import infer_energy, infer_gender_from_name

LOGGER = logging.getLogger(__name__)

MANIFEST_SCHEMA = "studio-manifest/1"
MODES = {"single_narrator", "multi_role"}
NARRATOR = "narrator"
UNKNOWN_SPEAKER = "unknown_speaker"
UNKNOWN_DISPLAY_NAME = "未知说话人"

SINGLE_NARRATOR_MAX_CHARS = 120
PASS1_CHUNK_CHARS = 2000
PASS1_CHUNK_PARAGRAPHS = 20
MAX_BLOCKERS = 25
CONTEXT_UNITS = 6
CONTEXT_TEXT_CHARS = 180
MAX_REVIEW_BATCHES_PER_ROUND = 6

SENTENCE_END = "。！？!?…"
CLOSERS = "）)]】》」』”’\"'"
SECONDARY_BREAKS = "，、；：,;:"
OPEN_CHINESE_QUOTES = ("“", "「", "『")
CLOSING_CHINESE_QUOTES = ("”", "」", "』")

SPOKEN_MARKER_RE = re.compile(
    r"〔\s*\d+\s*〕|\[\s*(?:\d+|注\s*\d*|註\s*\d*)\s*\]|[\u2460-\u2473]"
)
QUOTE_RE = re.compile(r"“[^”]*”|「[^」]*」|『[^』]*』|\"[^\"]*\"")
QUOTE_CHARS = ("“", "”", "「", "」", "『", "』", '"')

UNKNOWN_NAMES = {
    "unknown_speaker", "unknown", "none", "null", "narrator", "旁白", "叙述者",
    "未知", "未知角色", "未知说话人", "不详", "待定", "??", "?", "",
}
_UNKNOWN_LOWER = {name.lower() for name in UNKNOWN_NAMES}

PASS1_PAYLOAD_MARK = "\n\nINPUT JSON:\n"
REVIEW_PAYLOAD_MARK = "\n\nREVIEW JSON:\n"

PASS1_SYSTEM = (
    "你是一名严谨的中文有声书导演。你只输出一个 JSON 对象，"
    "不输出 Markdown 代码围栏、解释或任何额外文字。"
)
PASS1_INSTRUCTIONS = """请把下面的段落拆成有声书演播单元，并标注旁白/对白与说话人。

要求：
1. 每个 paragraph 都必须完整覆盖到 segments 中，且保持原段落顺序；同一段若同时包含旁白与对白，按原文顺序拆为多条连续 segment，共享同一个 source（即该段落 id）。
2. 每个 segment 的 text 必须是原段落中的连续原文；同一段所有 segment 的 text 按顺序拼接后必须与原文逐字一致。禁止改写、删减、补字或合并段落。
3. 引号（“”/「」/『』）内是角色对白，引号外是旁白；书名号《》里的书名仍算旁白。纯叙述句不要标成对白。
4. dialogue 的 speaker 用原文中可辨认的人名/称呼；同一人物跨段必须用完全相同的名字；无法判断时写“未知说话人”。
5. 对每个 dialogue 角色给出 traits：1-3 条简短原文证据片段，用来判断性别、年龄段、性格或说话状态；没有证据就给空数组。
6. 输出结构：
{"segments":[{"source":"p-0001","kind":"narration"|"dialogue","speaker":"姓名或未知说话人","text":"原文连续片段","traits":["证据片段"]}],"character_traits":[{"name":"姓名","trait":"证据"}]}
7. 不要输出 text 字段之外的任何原文改写，不要解释，不要代码围栏。"""

REVIEW_SYSTEM = (
    "你是一名资深有声书选角导演和剧本审校。你只输出一个 JSON 对象，"
    "不输出 Markdown 代码围栏、解释或任何额外文字。"
)
REVIEW_INSTRUCTIONS = """请审校这本书的角色表与存疑演播单元，并给每个角色建立音色档案。

要求：
1. aliases：合并同一人物的不同称呼（例如“波洛先生”→ “赫尔克里·波洛”、“列车员”→ “卧铺列车员”）；canonical 使用原文最常见的正式姓名。
2. unit_resolutions：对每个 blocker，根据给出的上下文改标 kind/speaker。若确认是纯旁白被误标为对白，kind 改为 "narration"；能确认说话人时 kind="dialogue" 并填 speaker；仍无法确认则保留 "dialogue" 且 speaker="未知说话人"。只允许修改给定 unit_key，不得改写 text。
3. profiles：为每个角色输出音色档案。gender 只能是 male/female/unknown；age_band 只能是 young/adult/middle/older；energy 只能是 steady/neutral/lively/stern；pitch_hint 只能是 low/medium_low/medium/medium_high/high；rationale 用一句中文说明依据。
4. remaining_blockers：列出本轮仍无法解决的 unit_key；全部解决时给空数组。
5. 若 omitted_blockers 大于 0，请优先解决列出的 blockers，不要臆造未列出的 unit_key。
6. 输出结构：
{"aliases":[{"alias":"别名","canonical":"正式姓名"}],"unit_resolutions":[{"unit_key":"u-0001","kind":"narration"|"dialogue","speaker":"姓名或未知说话人","reason":"依据"}],"profiles":[{"name":"姓名","aliases":["别名"],"gender":"male","age_band":"older","energy":"steady","pitch_hint":"medium_low","rationale":"依据"}],"remaining_blockers":[{"unit_key":"u-0001","reason":"原因"}]}"""


def direct_book(
    book: dict[str, Any],
    chapter_ids: list[str] | None,
    mode: str,
    llm: Any | None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cache_dir: Path | str | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Build the ``studio-manifest/1`` dictionary for the selected chapters."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {sorted(MODES)}")
    chapters = _select_chapters(book, chapter_ids)
    if not chapters:
        raise ValueError("no chapters selected")
    if mode == "multi_role" and llm is None:
        raise ValueError("multi_role mode requires an LLMClient")

    book_summary = {
        "book_id": book.get("book_id"),
        "title": str(book.get("title") or ""),
        "author": str(book.get("author") or ""),
        "cover_path": book.get("cover_path"),
        "total_chars": int(book.get("total_chars") or 0),
    }
    if mode == "single_narrator":
        return _direct_single(book_summary, chapters, on_progress)
    return _direct_multi(
        book_summary,
        chapters,
        llm,
        on_progress,
        cache_dir=Path(cache_dir) if cache_dir is not None else None,
        cancel_check=cancel_check,
    )


def _select_chapters(book: dict[str, Any], chapter_ids: list[str] | None) -> list[dict[str, Any]]:
    chapters = list(book.get("chapters") or [])
    usable = [
        chapter
        for chapter in chapters
        if any(str(paragraph).strip() for paragraph in chapter.get("paragraphs") or [])
    ]
    if not chapter_ids:
        selected = [chapter for chapter in usable if chapter.get("selected_default", True)]
        return selected or usable
    wanted = {str(chapter_id) for chapter_id in chapter_ids}
    known = {str(chapter.get("id")) for chapter in usable}
    missing = sorted(wanted - known)
    if missing:
        raise ValueError(f"unknown chapter ids: {', '.join(missing)}")
    return [chapter for chapter in usable if str(chapter.get("id")) in wanted]


def _direct_single(
    book: dict[str, Any],
    chapters: list[dict[str, Any]],
    on_progress: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    counter = _Counter()
    output_chapters = []
    max_unit = 0
    total_units = 0
    for position, chapter in enumerate(chapters, start=1):
        units = []
        for paragraph in chapter.get("paragraphs") or []:
            for text in split_narration(str(paragraph), SINGLE_NARRATOR_MAX_CHARS):
                max_unit = max(max_unit, len(text))
                total_units += 1
                units.append(
                    {
                        "key": counter.key(),
                        "kind": "narration",
                        "speaker": NARRATOR,
                        "role_name": "旁白",
                        "text": text,
                        "spoken_text": _spoken_text(text),
                    }
                )
        output_chapters.append(_chapter_output(chapter, units))
        _notify(
            on_progress,
            {
                "stage": "directing",
                "mode": "single_narrator",
                "chapter_id": chapter.get("id"),
                "chapter_index": position,
                "chapters_total": len(chapters),
                "progress": round(position / len(chapters), 4),
            },
        )

    manifest = {
        "schema": MANIFEST_SCHEMA,
        "book": book,
        "mode": "single_narrator",
        "roles": {},
        "chapters": output_chapters,
        "review_summary": {
            "mode": "single_narrator",
            "llm_calls": 0,
            "review_rounds": 0,
            "chapters": len(output_chapters),
            "units": total_units,
            "max_unit_chars": max_unit,
            "blockers_initial": 0,
            "blockers_remaining": 0,
            "aliases_merged": 0,
            "units_resolved": 0,
            "kinds_fixed": 0,
            "profiles": 0,
            "pass1_fallbacks": 0,
        },
    }
    return manifest


def _direct_multi(
    book: dict[str, Any],
    chapters: list[dict[str, Any]],
    llm: Any,
    on_progress: Callable[[dict[str, Any]], None] | None,
    cache_dir: Path | None = None,
    cancel_check: Callable[[], None] | None = None,
) -> dict[str, Any]:
    table = _RoleTable()
    counter = _Counter()
    units_by_chapter: list[list[dict[str, Any]]] = []
    pass1_calls = 0
    pass1_fallbacks = 0
    for position, chapter in enumerate(chapters, start=1):
        if cancel_check is not None:
            cancel_check()
        cached = _load_pass1_cache(cache_dir, chapter)
        if cached is not None:
            units = _replay_cached_chapter(cached, table, counter)
            fallbacks = int(cached.get("fallbacks") or 0)
            calls = 0
            _notify(
                on_progress,
                {
                    "stage": "directing",
                    "mode": "multi_role",
                    "pass": 1,
                    "cached": True,
                    "chapter_id": chapter.get("id"),
                    "chapter_index": position,
                    "chapters_total": len(chapters),
                    "progress": round(0.8 * position / max(1, len(chapters)), 4),
                },
            )
        else:
            units, calls, fallbacks, extra_traits = _annotate_chapter(
                chapter,
                llm,
                table,
                counter,
                on_progress,
                position,
                len(chapters),
                str(book.get("title") or ""),
                cancel_check=cancel_check,
            )
            _save_pass1_cache(cache_dir, chapter, units, extra_traits, fallbacks)
        units_by_chapter.append(units)
        pass1_calls += calls
        pass1_fallbacks += fallbacks

    all_units = [unit for chapter_units in units_by_chapter for unit in chapter_units]
    initial_blockers = _collect_blockers(units_by_chapter, table)
    settings = getattr(llm, "settings", {}) or {}
    use_review = bool(settings.get("use_goal_review", True))
    max_rounds = _positive_int(settings.get("review_max_rounds"), 3)
    profiles: dict[str, dict[str, str]] = {}
    review_calls = 0
    rounds = 0
    aliases_merged = 0
    units_resolved = 0
    kinds_fixed = 0
    remaining = initial_blockers
    review_errors = 0

    if use_review and max_rounds > 0:
        for round_index in range(1, max_rounds + 1):
            if cancel_check is not None:
                cancel_check()
            attempted: set[str] = set()
            round_failed = False
            for batch_index in range(MAX_REVIEW_BATCHES_PER_ROUND):
                pending = [
                    blocker
                    for blocker in _collect_blockers(units_by_chapter, table)
                    if blocker["unit_key"] not in attempted
                ]
                if not pending and batch_index > 0:
                    break
                payload = _review_payload(book, table, pending, all_units)
                user_prompt = REVIEW_INSTRUCTIONS + REVIEW_PAYLOAD_MARK + json.dumps(
                    payload, ensure_ascii=False
                )
                try:
                    response = llm.complete_json(REVIEW_SYSTEM, user_prompt, effort="max")
                except LLMError as exc:
                    LOGGER.warning(
                        "Pass 2 review call failed (round %s, batch %s): %s",
                        round_index,
                        batch_index + 1,
                        exc,
                    )
                    if batch_index == 0 and pending and not profiles:
                        # Retry once with roles/aliases/profiles only so alias merging never gets skipped.
                        roles_only = _review_payload(book, table, [], all_units)
                        roles_prompt = REVIEW_INSTRUCTIONS + REVIEW_PAYLOAD_MARK + json.dumps(
                            roles_only, ensure_ascii=False
                        )
                        try:
                            response = llm.complete_json(REVIEW_SYSTEM, roles_prompt, effort="max")
                        except LLMError as retry_exc:
                            review_errors += 1
                            LOGGER.warning("Pass 2 roles-only fallback failed: %s", retry_exc)
                            round_failed = True
                            break
                    else:
                        review_errors += 1
                        round_failed = True
                        break
                review_calls += 1
                rounds = round_index
                attempted.update(blocker["unit_key"] for blocker in pending[:MAX_BLOCKERS])
                stats = _apply_review(response, table, all_units, profiles)
                aliases_merged += stats["aliases_merged"]
                units_resolved += stats["units_resolved"]
                kinds_fixed += stats["kinds_fixed"]
                remaining = _collect_blockers(units_by_chapter, table)
                _notify(
                    on_progress,
                    {
                        "stage": "reviewing",
                        "mode": "multi_role",
                        "round": round_index,
                        "review_max_rounds": max_rounds,
                        "blockers": len(remaining),
                        "progress": round(0.8 + 0.2 * round_index / max_rounds, 4),
                    },
                )
                if not remaining:
                    break
            if round_failed or not remaining:
                break

    profiles = _rekey_profiles(profiles, table)
    roles, role_by_name = _build_roles(table, all_units, profiles)
    output_chapters = []
    for chapter, chapter_units in zip(chapters, units_by_chapter):
        output_units = []
        for unit in chapter_units:
            if unit["kind"] == "narration" or unit["speaker"] == NARRATOR:
                speaker = NARRATOR
                role_name = "旁白"
            else:
                name = table.resolve(unit["speaker"])
                role = role_by_name.get(name) or role_by_name.get(UNKNOWN_SPEAKER)
                speaker = role["id"] if role else ""
                role_name = role["name"] if role else UNKNOWN_DISPLAY_NAME
            output_units.append(
                {
                    "key": unit["key"],
                    "kind": "narration" if speaker == NARRATOR else "dialogue",
                    "speaker": speaker,
                    "role_name": role_name,
                    "text": unit["text"],
                    "spoken_text": _spoken_text(unit["text"]),
                }
            )
        output_chapters.append(_chapter_output(chapter, output_units))

    final_blockers = _collect_blockers(units_by_chapter, table)
    unknown_units = sum(1 for blocker in final_blockers if blocker["reason"] == "unknown_speaker")
    suspect_units = sum(1 for blocker in final_blockers if blocker["reason"] == "dialogue_without_quotes")
    review_summary = {
        "mode": "multi_role",
        "llm_calls": pass1_calls + review_calls,
        "pass1_calls": pass1_calls,
        "review_calls": review_calls,
        "review_rounds": rounds,
        "review_errors": review_errors,
        "use_goal_review": use_review,
        "review_max_rounds": max_rounds,
        "blockers_initial": len(initial_blockers),
        "blockers_remaining": len(final_blockers),
        "unknown_units": unknown_units,
        "suspect_units": suspect_units,
        "aliases_merged": aliases_merged,
        "units_resolved": units_resolved,
        "kinds_fixed": kinds_fixed,
        "profiles": len(roles),
        "roles": len(roles),
        "units": len(all_units),
        "pass1_fallbacks": pass1_fallbacks,
        "remaining_blockers": [
            {"unit_key": blocker["unit_key"], "reason": blocker["reason"]}
            for blocker in final_blockers[:20]
        ],
    }
    return {
        "schema": MANIFEST_SCHEMA,
        "book": book,
        "mode": "multi_role",
        "roles": roles,
        "chapters": output_chapters,
        "review_summary": review_summary,
    }


def _chapter_paragraphs_sha(chapter: dict[str, Any]) -> str:
    raw = json.dumps([str(p) for p in chapter.get("paragraphs") or []], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _pass1_cache_path(cache_dir: Path, chapter: dict[str, Any]) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(chapter.get("id") or "chapter"))
    return cache_dir / f"pass1-{safe_id}.json"


def _load_pass1_cache(cache_dir: Path | None, chapter: dict[str, Any]) -> dict[str, Any] | None:
    if cache_dir is None:
        return None
    path = _pass1_cache_path(cache_dir, chapter)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("paragraphs_sha") != _chapter_paragraphs_sha(chapter):
        return None
    if not isinstance(data.get("units"), list):
        return None
    return data


def _save_pass1_cache(
    cache_dir: Path | None,
    chapter: dict[str, Any],
    units: list[dict[str, Any]],
    extra_traits: list[dict[str, str]],
    fallbacks: int,
) -> None:
    if cache_dir is None:
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _pass1_cache_path(cache_dir, chapter)
    payload = {
        "chapter_id": str(chapter.get("id") or ""),
        "paragraphs_sha": _chapter_paragraphs_sha(chapter),
        "fallbacks": int(fallbacks),
        "character_traits": extra_traits,
        "units": [
            {
                "kind": unit["kind"],
                "speaker": unit["speaker"],
                "text": unit["text"],
                "traits": list(unit.get("traits") or []),
            }
            for unit in units
        ],
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _replay_cached_chapter(
    cached: dict[str, Any], table: "_RoleTable", counter: "_Counter"
) -> list[dict[str, Any]]:
    units: list[dict[str, Any]] = []
    for raw in cached.get("units") or []:
        if not isinstance(raw, dict):
            continue
        kind = "dialogue" if raw.get("kind") == "dialogue" else "narration"
        traits = _extract_traits(raw.get("traits"))
        speaker = _normalize_speaker(raw.get("speaker")) if kind == "dialogue" else NARRATOR
        if kind == "dialogue":
            table.observe(speaker, traits)
        units.append(
            {
                "key": counter.key(),
                "kind": kind,
                "speaker": speaker,
                "text": str(raw.get("text") or ""),
                "traits": traits,
            }
        )
    for item in cached.get("character_traits") or []:
        if isinstance(item, dict):
            name = _normalize_speaker(item.get("name"))
            trait = str(item.get("trait") or "").strip()
            if name != UNKNOWN_SPEAKER and trait:
                table.observe(name, [trait])
    return units


def _annotate_chapter(
    chapter: dict[str, Any],
    llm: Any,
    table: "_RoleTable",
    counter: "_Counter",
    on_progress: Callable[[dict[str, Any]], None] | None,
    chapter_position: int,
    chapters_total: int,
    book_title: str,
    cancel_check: Callable[[], None] | None = None,
) -> tuple[list[dict[str, Any]], int, int, list[dict[str, str]]]:
    paragraphs = [(f"p-{index:04d}", str(text)) for index, text in enumerate(chapter.get("paragraphs") or [], start=1)]
    chunks = _chunk_paragraphs(paragraphs)
    units: list[dict[str, Any]] = []
    calls = 0
    fallbacks = 0
    extra_traits: list[dict[str, str]] = []
    previous_unclosed = False
    previous_speaker = ""

    for chunk_index, chunk in enumerate(chunks, start=1):
        if cancel_check is not None:
            cancel_check()
        payload = {
            "book": book_title,
            "chapter": {"part": chapter.get("part") or "", "title": chapter.get("title") or ""},
            "paragraphs": [{"id": paragraph_id, "text": text} for paragraph_id, text in chunk],
        }
        prompt = PASS1_INSTRUCTIONS + PASS1_PAYLOAD_MARK + json.dumps(payload, ensure_ascii=False)
        try:
            response = llm.complete_json(PASS1_SYSTEM, prompt, effort="high")
            calls += 1
        except LLMConfigError:
            raise
        except LLMError as exc:
            LOGGER.warning("Pass 1 chunk failed for %s: %s", chapter.get("id"), exc)
            calls += 1
            response = {}
            fallbacks += 1
        if not isinstance(response, dict):
            response = {}

        groups = _segment_groups(response)
        for paragraph_id, text in chunk:
            built, used_fallback = _units_from_paragraph(text, groups.get(paragraph_id, []))
            if used_fallback:
                fallbacks += 1
            if previous_unclosed and previous_speaker and _starts_with_open_quote(text):
                first_dialogue = next((unit for unit in built if unit["kind"] == "dialogue"), None)
                if first_dialogue is not None and _normalize_speaker(first_dialogue["speaker"]) == UNKNOWN_SPEAKER:
                    first_dialogue["speaker"] = previous_speaker
            previous_unclosed = _has_unclosed_quote(text)
            last_dialogue = next((unit for unit in reversed(built) if unit["kind"] == "dialogue"), None)
            previous_speaker = _normalize_speaker(last_dialogue["speaker"]) if last_dialogue else ""
            for unit in built:
                if unit["kind"] == "dialogue":
                    speaker = _normalize_speaker(unit["speaker"])
                    table.observe(speaker, unit["traits"])
                else:
                    speaker = NARRATOR
                units.append(
                    {
                        "key": counter.key(),
                        "kind": unit["kind"],
                        "speaker": speaker,
                        "text": unit["text"],
                        "traits": unit["traits"],
                    }
                )
        _observe_character_traits(response, table)
        for item in response.get("character_traits") or []:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                trait = str(item.get("trait") or "").strip()
                if name and trait:
                    extra_traits.append({"name": name, "trait": trait})
        _notify(
            on_progress,
            {
                "stage": "directing",
                "mode": "multi_role",
                "pass": 1,
                "chapter_id": chapter.get("id"),
                "chapter_index": chapter_position,
                "chapters_total": chapters_total,
                "chunk_index": chunk_index,
                "chunks_total": len(chunks),
                "progress": round(
                    0.8 * ((chapter_position - 1) + chunk_index / max(1, len(chunks))) / chapters_total, 4
                ),
            },
        )
    return units, calls, fallbacks, extra_traits


def _chunk_paragraphs(
    paragraphs: list[tuple[str, str]],
) -> list[list[tuple[str, str]]]:
    chunks: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    size = 0
    for paragraph in paragraphs:
        length = len(paragraph[1])
        if current and (size + length > PASS1_CHUNK_CHARS or len(current) >= PASS1_CHUNK_PARAGRAPHS):
            chunks.append(current)
            current = []
            size = 0
        current.append(paragraph)
        size += length
    if current:
        chunks.append(current)
    return chunks


def _segment_groups(response: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    raw_segments: list[Any] = []
    for key in ("segments", "units", "annotations"):
        value = response.get(key)
        if isinstance(value, list):
            raw_segments = value
            break
    if not raw_segments and isinstance(response.get("paragraphs"), list):
        for paragraph in response["paragraphs"]:
            if not isinstance(paragraph, dict):
                continue
            paragraph_id = paragraph.get("id") or paragraph.get("source")
            for segment in paragraph.get("segments") or []:
                if isinstance(segment, dict):
                    raw_segments.append({**segment, "source": segment.get("source") or paragraph_id})

    for raw in raw_segments:
        if not isinstance(raw, dict):
            continue
        paragraph_id = str(
            raw.get("source")
            or raw.get("source_id")
            or raw.get("paragraph_id")
            or raw.get("pid")
            or ""
        )
        if not paragraph_id:
            continue
        text = str(raw.get("text") or raw.get("exact_text") or "")
        if not text:
            continue
        kind = _normalize_kind(raw.get("kind")) or "narration"
        groups[paragraph_id].append(
            {
                "kind": kind,
                "speaker": _normalize_speaker(raw.get("speaker") or raw.get("role")),
                "text": text,
                "traits": _extract_traits(raw.get("traits") or raw.get("trait") or raw.get("evidence")),
            }
        )
    return groups


def _units_from_paragraph(
    source: str, model_segments: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], bool]:
    if not source.strip():
        return [], False
    if model_segments:
        repaired = _repair_segment_text(model_segments, source)
        if repaired is not None:
            return _fold_punctuation_segments(repaired), False
    return _fold_punctuation_segments(_heuristic_segments(source, model_segments)), True


def _fold_punctuation_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach punctuation-only fragments (e.g. lone parentheses) to neighbors."""
    if len(segments) <= 1:
        return segments
    merged: list[dict[str, Any]] = []
    pending_prefix = ""
    for seg in segments:
        text = str(seg.get("text") or "")
        if not any(ch.isalnum() for ch in text):
            if merged and text.strip() in {")", "）", "]", "】", "》", "」", "』", "”", "’", "。", "，", "！", "？", "；", "："}:
                merged[-1] = {**merged[-1], "text": merged[-1]["text"] + text}
            else:
                pending_prefix += text
            continue
        if pending_prefix:
            seg = {**seg, "text": pending_prefix + text}
            pending_prefix = ""
        merged.append(seg)
    if pending_prefix:
        if merged:
            merged[-1] = {**merged[-1], "text": merged[-1]["text"] + pending_prefix}
        else:
            return segments
    return merged


def _repair_segment_text(
    segments: list[dict[str, Any]], source: str
) -> list[dict[str, Any]] | None:
    compact_source = _compact(source)
    if not compact_source or len(segments) == 0:
        return None
    if any(not _compact(segment["text"]) for segment in segments):
        return None
    if _compact("".join(segment["text"] for segment in segments)) != compact_source:
        return None

    positions = [index for index, character in enumerate(source) if not character.isspace()]
    cursor = 0
    repaired: list[dict[str, Any]] = []
    for segment in segments:
        length = len(_compact(segment["text"]))
        if length == 0:
            continue
        start = positions[cursor]
        cursor += length
        end = len(source) if cursor >= len(positions) else positions[cursor]
        repaired.append({**segment, "text": source[start:end]})
    if cursor != len(positions):
        return None
    if "".join(segment["text"] for segment in repaired) != source:
        return None
    return repaired


def _heuristic_segments(source: str, model_segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    model_dialogue = [segment for segment in model_segments if segment["kind"] == "dialogue"]
    speakers = [segment["speaker"] for segment in model_dialogue if segment["speaker"] != UNKNOWN_SPEAKER]
    speaker = Counter(speakers).most_common(1)[0][0] if speakers else UNKNOWN_SPEAKER
    dialogue_traits = _merge_traits(model_dialogue)
    narration_traits = _merge_traits([segment for segment in model_segments if segment["kind"] == "narration"])
    segments: list[dict[str, Any]] = []
    cursor = 0
    for match in QUOTE_RE.finditer(source):
        if match.start() > cursor:
            segments.append(
                {
                    "kind": "narration",
                    "speaker": NARRATOR,
                    "text": source[cursor:match.start()],
                    "traits": narration_traits,
                }
            )
        segments.append(
            {
                "kind": "dialogue",
                "speaker": speaker,
                "text": match.group(0),
                "traits": dialogue_traits,
            }
        )
        cursor = match.end()
    if cursor < len(source):
        tail = source[cursor:]
        open_positions = [tail.find(ch) for ch in ("“", "「", "『") if tail.find(ch) != -1]
        if open_positions:
            split_at = min(open_positions)
            if split_at > 0:
                segments.append(
                    {
                        "kind": "narration",
                        "speaker": NARRATOR,
                        "text": tail[:split_at],
                        "traits": narration_traits,
                    }
                )
            segments.append(
                {
                    "kind": "dialogue",
                    "speaker": speaker,
                    "text": tail[split_at:],
                    "traits": dialogue_traits,
                }
            )
        else:
            segments.append(
                {
                    "kind": "narration",
                    "speaker": NARRATOR,
                    "text": tail,
                    "traits": narration_traits,
                }
            )
    if not segments:
        kind = "dialogue" if model_dialogue else "narration"
        segments = [
            {
                "kind": kind,
                "speaker": speaker if kind == "dialogue" else NARRATOR,
                "text": source,
                "traits": dialogue_traits if kind == "dialogue" else narration_traits,
            }
        ]
    return segments


def _collect_blockers(
    units_by_chapter: list[list[dict[str, Any]]], table: "_RoleTable"
) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    for chapter_units in units_by_chapter:
        for position, unit in enumerate(chapter_units):
            if unit["kind"] != "dialogue":
                continue
            speaker = table.resolve(unit["speaker"])
            if speaker == UNKNOWN_SPEAKER:
                reason = "unknown_speaker"
            elif not _has_quote(unit["text"]):
                reason = "dialogue_without_quotes"
            else:
                continue
            before = [item["text"] for item in chapter_units[max(0, position - CONTEXT_UNITS):position]]
            after = [item["text"] for item in chapter_units[position + 1:position + 1 + CONTEXT_UNITS]]
            blockers.append(
                {
                    "unit_key": unit["key"],
                    "kind": unit["kind"],
                    "speaker": UNKNOWN_DISPLAY_NAME if speaker == UNKNOWN_SPEAKER else speaker,
                    "text": unit["text"],
                    "reason": reason,
                    "context_before": before,
                    "context_after": after,
                }
            )
    return blockers


def _review_payload(
    book: dict[str, Any],
    table: "_RoleTable",
    blockers: list[dict[str, Any]],
    units: list[dict[str, Any]],
) -> dict[str, Any]:
    counts = Counter(table.resolve(unit["speaker"]) for unit in units if unit["kind"] == "dialogue")
    roles = []
    for entry in table.ordered():
        roles.append(
            {
                "name": entry["name"],
                "aliases": sorted(entry["aliases"]),
                "count": counts.get(entry["name"], 0),
                "traits": entry["traits"][:4],
            }
        )
    public_blockers = [
        {
            "unit_key": blocker["unit_key"],
            "kind": blocker["kind"],
            "speaker": blocker["speaker"],
            "reason": blocker["reason"],
            "text": blocker["text"][:CONTEXT_TEXT_CHARS],
            "context_before": [text[:CONTEXT_TEXT_CHARS] for text in blocker["context_before"]],
            "context_after": [text[:CONTEXT_TEXT_CHARS] for text in blocker["context_after"]],
        }
        for blocker in blockers[:MAX_BLOCKERS]
    ]
    return {
        "book": book.get("title") or "",
        "roles": roles,
        "blockers": public_blockers,
        "omitted_blockers": max(0, len(blockers) - MAX_BLOCKERS),
    }


def _apply_review(
    response: dict[str, Any],
    table: "_RoleTable",
    units: list[dict[str, Any]],
    profiles: dict[str, dict[str, str]],
) -> dict[str, int]:
    stats = {"aliases_merged": 0, "units_resolved": 0, "kinds_fixed": 0, "profiles": 0}

    for alias, canonical in _extract_aliases(response):
        if table.merge(alias, canonical):
            stats["aliases_merged"] += 1
    for unit in units:
        if unit["kind"] == "dialogue":
            unit["speaker"] = table.resolve(unit["speaker"])

    for raw_profile in _extract_profiles(response):
        name = table.resolve(raw_profile["name"])
        for alias in raw_profile["aliases"]:
            if table.merge(alias, name):
                stats["aliases_merged"] += 1
        profiles[name] = raw_profile
        table.observe(name, [raw_profile["rationale"]] if raw_profile["rationale"] else [])
        stats["profiles"] += 1

    index = {unit["key"]: unit for unit in units}
    for resolution in _extract_resolutions(response):
        unit = index.get(resolution["unit_key"])
        if unit is None:
            continue
        kind = resolution["kind"]
        if kind and kind != unit["kind"]:
            unit["kind"] = kind
            stats["kinds_fixed"] += 1
        if unit["kind"] == "narration":
            unit["speaker"] = NARRATOR
            continue
        speaker = table.resolve(resolution["speaker"]) if resolution["speaker"] else unit["speaker"]
        if speaker != unit["speaker"]:
            if unit["speaker"] == UNKNOWN_SPEAKER and speaker != UNKNOWN_SPEAKER:
                stats["units_resolved"] += 1
            unit["speaker"] = speaker
        if speaker != UNKNOWN_SPEAKER:
            table.observe(speaker)
    for unit in units:
        if unit["kind"] == "narration":
            unit["speaker"] = NARRATOR
        else:
            unit["speaker"] = table.resolve(unit["speaker"])
    return stats


def _extract_aliases(response: dict[str, Any]) -> list[tuple[str, str]]:
    raw = response.get("aliases")
    if raw is None:
        raw = response.get("alias_merges") or response.get("role_merges")
    pairs: list[tuple[str, str]] = []
    if isinstance(raw, dict):
        for alias, canonical in raw.items():
            pairs.append((str(alias), str(canonical)))
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            alias = item.get("alias") or item.get("from") or item.get("name")
            canonical = item.get("canonical") or item.get("into") or item.get("to")
            if alias and canonical:
                pairs.append((str(alias), str(canonical)))
    return pairs


def _extract_resolutions(response: dict[str, Any]) -> list[dict[str, str]]:
    raw = response.get("unit_resolutions") or response.get("resolutions") or []
    if not isinstance(raw, list):
        return []
    resolutions = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        unit_key = item.get("unit_key") or item.get("key") or item.get("id")
        if not unit_key:
            continue
        resolutions.append(
            {
                "unit_key": str(unit_key),
                "kind": _normalize_kind(item.get("kind")) or "",
                "speaker": _normalize_speaker(item.get("speaker") or item.get("role")),
            }
        )
    return resolutions


def _extract_profiles(response: dict[str, Any]) -> list[dict[str, Any]]:
    raw = response.get("profiles") or response.get("character_profiles") or []
    items: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        for name, profile in raw.items():
            if isinstance(profile, dict):
                items.append({**profile, "name": profile.get("name") or name})
    elif isinstance(raw, list):
        items.extend(item for item in raw if isinstance(item, dict))
    profiles = []
    for item in items:
        name = _normalize_speaker(item.get("name") or item.get("role") or item.get("canonical"))
        if name == UNKNOWN_SPEAKER:
            continue
        profiles.append(
            {
                "name": name,
                "aliases": _extract_traits(item.get("aliases")),
                "gender": _normalize_gender(item.get("gender")),
                "age_band": _normalize_age_band(item.get("age_band")),
                "energy": _normalize_energy(item.get("energy")),
                "pitch_hint": _normalize_pitch_hint(item.get("pitch_hint")),
                "rationale": str(item.get("rationale") or ""),
            }
        )
    return profiles


def _observe_character_traits(response: dict[str, Any], table: "_RoleTable") -> None:
    raw = response.get("character_traits")
    if isinstance(raw, dict):
        for name, traits in raw.items():
            table.observe(str(name), _extract_traits(traits))
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                table.observe(
                    str(item.get("name") or item.get("role") or ""),
                    _extract_traits(item.get("trait") or item.get("traits") or item.get("evidence")),
                )


def _build_roles(
    table: "_RoleTable",
    units: list[dict[str, Any]],
    profiles: dict[str, dict[str, str]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    counts: Counter[str] = Counter()
    for unit in units:
        if unit["kind"] != "dialogue":
            continue
        name = table.resolve(unit["speaker"])
        counts[name] += 1
        if name != UNKNOWN_SPEAKER:
            table.observe(name)

    names = [entry["name"] for entry in table.ordered() if counts.get(entry["name"])]
    if counts.get(UNKNOWN_SPEAKER):
        names.append(UNKNOWN_SPEAKER)

    roles: dict[str, dict[str, Any]] = {}
    role_by_name: dict[str, dict[str, Any]] = {}
    used_ids: set[str] = set()
    for name in names:
        display = UNKNOWN_DISPLAY_NAME if name == UNKNOWN_SPEAKER else name
        role_id = _role_id(display, used_ids)
        if name == UNKNOWN_SPEAKER:
            profile = {
                "gender": "unknown",
                "age_band": "unknown",
                "energy": "neutral",
                "pitch_hint": "medium",
                "rationale": "原文与上下文均未指明说话人",
            }
            aliases: list[str] = []
        else:
            entry = table.entries.get(name, {"traits": [], "aliases": []})
            profile = profiles.get(name) or _heuristic_profile(name, entry.get("traits") or [])
            aliases = sorted(alias for alias in entry.get("aliases") or [] if alias and alias != name)
        role = {
            "id": role_id,
            "name": display,
            "aliases": aliases,
            "gender": profile["gender"],
            "age_band": profile["age_band"],
            "energy": profile["energy"],
            "pitch_hint": profile["pitch_hint"],
            "rationale": profile["rationale"],
        }
        roles[role_id] = role
        role_by_name[name] = role
    return roles, role_by_name


def _role_id(display: str, used_ids: set[str]) -> str:
    digest = hashlib.sha1(display.encode("utf-8")).hexdigest()[:10]
    role_id = f"role-{digest}"
    suffix = 2
    while role_id in used_ids:
        role_id = f"role-{digest}-{suffix}"
        suffix += 1
    used_ids.add(role_id)
    return role_id


def _heuristic_profile(name: str, traits: list[str]) -> dict[str, str]:
    gender = infer_gender_from_name(name)
    energy = infer_energy({"personality": " ".join(traits)})
    if any(hint in name for hint in ("老", "翁", "婆", "奶", "爷")):
        age_band = "older"
    elif any(hint in name for hint in ("小", "少年", "少女", "姑娘", "孩子")):
        age_band = "young"
    else:
        age_band = "unknown"
    pitch_hint = {"male": "medium_low", "female": "medium_high"}.get(gender, "medium")
    return {
        "gender": gender,
        "age_band": age_band,
        "energy": energy,
        "pitch_hint": pitch_hint,
        "rationale": "未获得模型档案，按姓名与文本线索推断",
    }


def _rekey_profiles(
    profiles: dict[str, dict[str, str]], table: "_RoleTable"
) -> dict[str, dict[str, str]]:
    rekeyed: dict[str, dict[str, str]] = {}
    for name, profile in profiles.items():
        canonical = table.resolve(name)
        if canonical in rekeyed:
            merged = dict(rekeyed[canonical])
            merged.update({key: value for key, value in profile.items() if value})
            rekeyed[canonical] = merged
        else:
            rekeyed[canonical] = profile
    return rekeyed


def _chapter_output(chapter: dict[str, Any], units: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": chapter.get("id"),
        "index": chapter.get("index"),
        "part": chapter.get("part") or "",
        "title": chapter.get("title") or "",
        "units": units,
    }


def _notify(
    on_progress: Callable[[dict[str, Any]], None] | None, event: dict[str, Any]
) -> None:
    if on_progress is None:
        return
    try:
        on_progress(event)
    except Exception:  # noqa: BLE001 - progress callbacks must not kill a job
        LOGGER.warning("progress callback failed", exc_info=True)


def split_narration(text: str, max_chars: int = SINGLE_NARRATOR_MAX_CHARS) -> list[str]:
    """Split a paragraph into sentence-boundary chunks of at most ``max_chars``."""
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    text = str(text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    current = ""
    for sentence in _split_sentences(text):
        for piece in _split_long(sentence, max_chars):
            if current and len(current) + len(piece) > max_chars:
                chunks.append(current)
                current = ""
            if len(piece) >= max_chars and not current:
                chunks.append(piece)
            else:
                current += piece
    if current:
        chunks.append(current)
    return chunks


def _split_sentences(text: str) -> list[str]:
    sentences = []
    start = 0
    index = 0
    while index < len(text):
        if text[index] in SENTENCE_END:
            end = index + 1
            while end < len(text) and text[end] in CLOSERS:
                end += 1
            sentences.append(text[start:end])
            start = end
            index = end
            continue
        index += 1
    if start < len(text):
        sentences.append(text[start:])
    return [sentence for sentence in sentences if sentence]


def _split_long(sentence: str, max_chars: int) -> list[str]:
    if len(sentence) <= max_chars:
        return [sentence]
    pieces = []
    buffer = ""
    for character in sentence:
        buffer += character
        if character in SECONDARY_BREAKS:
            pieces.append(buffer)
            buffer = ""
    if buffer:
        pieces.append(buffer)

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if len(piece) > max_chars:
            for start in range(0, len(piece), max_chars):
                part = piece[start:start + max_chars]
                if current:
                    chunks.append(current)
                    current = ""
                chunks.append(part)
            continue
        if current and len(current) + len(piece) > max_chars:
            chunks.append(current)
            current = ""
        current += piece
    if current:
        chunks.append(current)
    return chunks or [sentence]


def _spoken_text(text: str) -> str:
    cleaned = SPOKEN_MARKER_RE.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _has_unclosed_quote(text: str) -> bool:
    opened = sum(text.count(mark) for mark in OPEN_CHINESE_QUOTES)
    closed = sum(text.count(mark) for mark in CLOSING_CHINESE_QUOTES)
    return opened > closed


def _starts_with_open_quote(text: str) -> bool:
    return str(text).lstrip().startswith(OPEN_CHINESE_QUOTES)


def _has_quote(text: str) -> bool:
    return any(character in text for character in QUOTE_CHARS) or bool(QUOTE_RE.search(text))


def _normalize_speaker(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if text.lower() in _UNKNOWN_LOWER:
        return UNKNOWN_SPEAKER
    if text.startswith("未知") or text in {"？", "???"}:
        return UNKNOWN_SPEAKER
    return text


def _normalize_kind(value: Any) -> str | None:
    key = str(value or "").strip().lower()
    if key in {"narration", "narrator", "旁白", "叙述", "旁述"}:
        return "narration"
    if key in {"dialogue", "dialog", "对话", "对白"}:
        return "dialogue"
    return None


def _normalize_gender(value: Any) -> str:
    key = str(value or "").strip().lower()
    if key in {"male", "m", "man", "男", "男性"}:
        return "male"
    if key in {"female", "f", "woman", "女", "女性"}:
        return "female"
    return "unknown"


def _normalize_age_band(value: Any) -> str:
    key = str(value or "").strip().lower()
    return {
        "young": "young",
        "young_adult": "young",
        "青年": "young",
        "少年": "young",
        "adult": "adult",
        "成年": "adult",
        "middle": "middle",
        "middle_aged": "middle",
        "middle-aged": "middle",
        "中年": "middle",
        "older": "older",
        "senior": "older",
        "elderly": "older",
        "老年": "older",
        "年长": "older",
    }.get(key, "unknown")


def _normalize_energy(value: Any) -> str:
    key = str(value or "").strip().lower()
    return {
        "steady": "steady",
        "沉稳": "steady",
        "平稳": "steady",
        "neutral": "neutral",
        "中性": "neutral",
        "lively": "lively",
        "活泼": "lively",
        "开朗": "lively",
        "stern": "stern",
        "严厉": "stern",
        "严肃": "stern",
    }.get(key, "neutral")


def _normalize_pitch_hint(value: Any) -> str:
    key = str(value or "").strip().lower().replace("-", "_")
    return {
        "low": "low",
        "低": "low",
        "medium_low": "medium_low",
        "中低": "medium_low",
        "medium": "medium",
        "中": "medium",
        "medium_high": "medium_high",
        "中高": "medium_high",
        "high": "high",
        "高": "high",
    }.get(key, "medium")


def _extract_traits(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple, set)):
        items = [str(item) for item in value]
    else:
        return []
    traits = []
    for item in items:
        text = re.sub(r"\s+", " ", str(item or "")).strip()[:160]
        if text and text not in traits:
            traits.append(text)
    return traits


def _merge_traits(segments: Iterable[dict[str, Any]]) -> list[str]:
    traits: list[str] = []
    for segment in segments:
        for trait in segment.get("traits") or []:
            if trait not in traits:
                traits.append(trait)
    return traits


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, number)


class _Counter:
    def __init__(self) -> None:
        self.value = 0

    def key(self) -> str:
        self.value += 1
        return f"u-{self.value:04d}"


class _RoleTable:
    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.alias_map: dict[str, str] = {}
        self._order = 0

    def resolve(self, name: str) -> str:
        name = _normalize_speaker(name)
        seen: set[str] = set()
        while name in self.alias_map and name not in seen:
            seen.add(name)
            name = self.alias_map[name]
        return name

    def observe(self, name: str, traits: Iterable[str] = ()) -> None:
        name = self.resolve(name)
        if name == UNKNOWN_SPEAKER:
            return
        entry = self.entries.get(name)
        if entry is None:
            entry = {"name": name, "aliases": [], "traits": [], "order": self._order}
            self._order += 1
            self.entries[name] = entry
        for trait in _extract_traits(traits):
            if trait not in entry["traits"] and len(entry["traits"]) < 8:
                entry["traits"].append(trait)

    def merge(self, alias: str, canonical: str) -> bool:
        alias = self.resolve(alias)
        canonical = self.resolve(canonical)
        if alias in {UNKNOWN_SPEAKER, ""} or canonical in {UNKNOWN_SPEAKER, ""} or alias == canonical:
            return False
        target = self.entries.get(canonical)
        if target is None:
            target = {"name": canonical, "aliases": [], "traits": [], "order": self._order}
            self._order += 1
            self.entries[canonical] = target
        source = self.entries.pop(alias, None)
        if source is not None and source is not target:
            target["order"] = min(target["order"], source["order"])
            for trait in source["traits"]:
                if trait not in target["traits"] and len(target["traits"]) < 8:
                    target["traits"].append(trait)
            for existing in source["aliases"]:
                self._add_alias(target, existing)
        self.alias_map[alias] = canonical
        for key, value in list(self.alias_map.items()):
            if value == alias:
                self.alias_map[key] = canonical
        self._add_alias(target, alias)
        return True

    def ordered(self) -> list[dict[str, Any]]:
        return sorted(self.entries.values(), key=lambda entry: (entry["order"], entry["name"]))

    @staticmethod
    def _add_alias(entry: dict[str, Any], alias: str) -> None:
        if alias and alias != entry["name"] and alias not in entry["aliases"]:
            entry["aliases"].append(alias)
