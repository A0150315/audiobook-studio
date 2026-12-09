"""Clean Chinese books into a structured, TTS-friendly chapter manifest.

Supported sources are ``.epub``, ``.md``/``.markdown`` and ``.txt``. Reading
order and the ``part``/``chapter`` hierarchy survive cleaning; print-only
furniture (footnotes, page headers, aside notes, copyright boilerplate, bare
URLs and soft source line wraps) is dropped.  Front- and back-matter entries are
kept in the manifest but flagged ``is_front_matter`` and deselected by default.

The public entry point is :func:`parse_book`, which returns the dictionary
described by the shared ``studio-book/1`` contract.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from urllib.parse import unquote

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from ebooklib import epub

SUPPORTED_SUFFIXES = {".epub", ".md", ".markdown", ".txt"}

CHROME_TAGS = {
    "script", "style", "link", "meta", "noscript", "template",
    "iframe", "object", "embed", "svg", "img", "picture",
    "audio", "video", "source", "track", "form", "input", "button",
    "select", "textarea", "nav", "header", "footer", "title",
}

BLOCK_TAGS = (
    "h1", "h2", "h3", "h4", "h5", "h6",
    "p", "li", "blockquote", "dd", "dt", "pre", "figcaption",
    "div", "section", "article",
)
HEADING_LEVEL = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
HEADING_KINDS = {"h1", "h2", "h3"}

NOTE_EPUB_TYPES = {
    "footnote", "endnote", "rearnote", "doc-footnote", "doc-endnote",
    "doc-rearnote", "noteref", "doc-noteref", "pagebreak", "page-break",
}
NOTE_ROLES = {"doc-footnote", "doc-endnote", "doc-noteref"}
CHROME_EPUB_TYPES = {"pageheader", "pagefooter", "doc-pageheader", "doc-pagefooter"}

NOTE_NAME_RE = re.compile(
    r"(?:^|[\s_-])(?:footnotes?|endnotes?|rearnotes?|notes?|note-?refs?|noterefs?|"
    r"notemark|fnrefs?|fnotes?|pagebreak|page-break)\d*(?:$|[\s_-])",
    re.IGNORECASE,
)
CHROME_NAME_RE = re.compile(
    r"(?:^|[\s_-])(?:headers?|footers?|page-header|page-footer|running-head|"
    r"running-foot)(?:$|[\s_-])",
    re.IGNORECASE,
)
NOTE_ID_RE = re.compile(r"^(?:fn|fnote|note|endnote|rearnote|footnote|n)\d+$", re.IGNORECASE)
NOTE_HREF_RE = re.compile(
    r"^#(?:_?(?:ftn|edn|fn|fnote|note|endnote|rearnote|footnote|noteref|n))[-_.:]?\d*$",
    re.IGNORECASE,
)
NOTE_ANCHOR_TEXT_RE = re.compile(
    r"^(?:[〔［]\s*\d+\s*[〕］]|\[\s*(?:\d+|注\s*\d*|註\s*\d*)\s*\]|[①-⑳])$"
)
TRAILING_NOTE_HEADINGS = {"注释", "註釋", "注釋", "脚注", "腳註", "译注", "譯註"}

FULLWIDTH_MARKER_RE = re.compile(r"[〔［]\s*\d+\s*[〕］]")
BRACKET_MARKER_RE = re.compile(r"\[\s*(?:[?？]\s*\d+|\d+|注\s*\d*|註\s*\d*)\s*\]")
CIRCLED_MARKER_RE = re.compile(r"[\u2460-\u2473]")
URL_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:https?|ftp)://|www\.)"
    r"[^\s\u3000\u4e00-\u9fff，。；：！？、（）【】《》「」『』“”‘’…—<>\"']+",
    re.IGNORECASE,
)
DECIMAL_RE = re.compile(r"(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})*|\d+)\.(\d+)(?![A-Za-z0-9_.])")
VERSION_PREFIX_RE = re.compile(r"(?:版本(?:号|为|是)?|version|ver\.?|ip地址)\s*[：:]?\s*$", re.IGNORECASE)
VERSION_SUFFIX_RE = re.compile(r"\s*版(?:本(?:号)?)?(?=$|[\s，。；：、）])", re.IGNORECASE)

MARKDOWN_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
PART_TITLE_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千零〇两0-9]+[部卷篇]|part\s*[0-9ivxlc]+)",
    re.IGNORECASE,
)
TXT_PART_RE = re.compile(
    r"^(第[一二三四五六七八九十百千零〇两0-9]+[部卷篇])(?=\s|$|[：:、.．])"
)
TXT_CHAPTER_RE = re.compile(
    r"^(第[一二三四五六七八九十百千零〇两0-9]+[章节回]|"
    r"序章|楔子|引子|尾声|后记|前言|序言|引言|目录|作者简介|作品年表|致.{0,4}读者)"
    r"(?=\s|$|[：:、.．])"
)

FRONT_MATTER_RE = re.compile(
    r"作者简介|作者簡介|作品年表|出版前言|前言|序言|引言|版权|版權|版权信息|版權信息|"
    r"目录|目錄|致.{0,4}读者|致.{0,4}讀者|后记|後記|译后记|譯後記|"
    r"内容简介|內容簡介|出版说明|出版說明|献词|獻詞|题记|題記|书名页|書名頁|"
    r"扉页|扉頁|作者的话|作者的話|译者序|譯者序|致谢|致謝|鸣谢|鳴謝|"
    r"附录|附錄|索引|参考文献|參考文獻|导读|導讀|推荐序|推薦序|译序|譯序|"
    r"编者按|編者按|凡例|人物表|人物介绍|人物介紹|主要人物"
)
AUTHOR_BIO_RE = re.compile(r"^(?P<name>[^，。:：]{2,40}?)\s*作者简介")
QUOTE_CHARS_RE = re.compile(r"[“”「」『』\"]")
SENTENCE_PUNCT_RE = re.compile(r"[。！？!?…]")
PLACEHOLDER_TITLE_RE = re.compile(r"第\d+[章节]")

SENTENCE_END = "。！？!?…"
CLOSERS = "）)]】》」』”’\"'"

FRONT_MATTER_MAX_CHARS = 160


def parse_book(source_path: Path | str, work_dir: Path | str | None = None) -> dict[str, Any]:
    """Parse a book into the shared ``studio-book/1`` manifest dictionary."""
    source = Path(source_path)
    if not source.is_file():
        raise FileNotFoundError(f"book source not found: {source}")
    suffix = source.suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise ValueError(f"unsupported book format: {suffix or '(none)'}")

    raw = source.read_bytes()
    book_id = "book-" + hashlib.sha256(raw).hexdigest()[:12]
    work = Path(work_dir) if work_dir is not None else None

    cover_path: str | None = None
    if suffix == ".epub":
        title, author, blocks, cover = _read_epub(source)
        if work is not None and cover is not None:
            cover_path = _write_cover(work, cover)
    else:
        text = _decode_text(raw)
        title = _clean_title(source.stem) or "未命名"
        author = ""
        if suffix in {".md", ".markdown"}:
            blocks = _markdown_blocks(text)
        else:
            blocks = _text_blocks(text)

    chapters = _blocks_to_chapters(blocks, title)
    author = _author_from_chapters(chapters) or author
    if not title:
        title = _clean_title(source.stem) or "未命名"

    total_chars = sum(chapter["char_count"] for chapter in chapters)
    return {
        "book_id": book_id,
        "title": title,
        "author": author,
        "cover_path": cover_path,
        "chapters": chapters,
        "total_chars": total_chars,
    }


def _decode_text(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _strip_trailing_notes(blocks: list[tuple[str, str]]) -> list[tuple[str, str]]:
    for index in range(len(blocks) - 2, 0, -1):
        kind, text = blocks[index]
        if kind == "p" and _normalize_space(text).rstrip("：:") in TRAILING_NOTE_HEADINGS:
            return blocks[:index]
    return blocks


def _read_epub(
    source: Path,
) -> tuple[str, str, list[tuple[str, str]], tuple[bytes, str] | None]:
    try:
        book = epub.read_epub(str(source))
    except Exception as exc:
        raise ValueError(f"cannot read EPUB: {source.name}") from exc

    toc_titles: dict[str, str] = {}
    _flatten_toc(book.toc, toc_titles)

    blocks: list[tuple[str, str]] = []
    for position, item in enumerate(_spine_html(book), start=1):
        item_name = item.get_name()
        item_title = (
            toc_titles.get(item_name)
            or toc_titles.get(PurePosixPath(item_name).name)
            or _clean_title(getattr(item, "title", "") or "")
        )
        html_text = _item_html(item)
        soup = BeautifulSoup(html_text, "html.parser")
        body = soup.body or soup
        _clean_dom(body)

        doc_blocks: list[tuple[str, str]] = []
        for block in _content_blocks(body):
            if isinstance(block, str):
                doc_blocks.extend(("p", paragraph) for paragraph in _paragraphs_from_lines(block.split("\n")))
                continue
            if block.name in HEADING_LEVEL:
                text = _clean_inline(block.get_text("", strip=True))
                if text:
                    doc_blocks.append((f"h{HEADING_LEVEL[block.name]}", text))
                continue
            doc_blocks.extend(("p", paragraph) for paragraph in _paragraphs_from_lines(block.get_text("").split("\n")))

        if not doc_blocks:
            continue
        doc_blocks = _strip_trailing_notes(doc_blocks)
        if not doc_blocks:
            continue
        if doc_blocks[0][0] not in HEADING_KINDS:
            fallback = _clean_title(item_title) or _clean_title(_soup_title(soup)) or f"第{position}节"
            doc_blocks.insert(0, ("h1", fallback))
        blocks.extend(doc_blocks)

    meta_title = _clean_title(_first_metadata(book, "title"))
    meta_author = _clean_author(_first_metadata(book, "creator"))
    if not blocks:
        raise ValueError(f"EPUB contains no readable text: {source.name}")
    return (
        meta_title or _clean_title(source.stem) or "未命名",
        meta_author,
        blocks,
        _cover_bytes(book),
    )


def _item_html(item: epub.EpubHtml) -> str:
    raw = item.get_content()
    if isinstance(raw, bytes):
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return raw.decode("gb18030", errors="replace")
    return raw or ""


def _soup_title(soup: BeautifulSoup) -> str:
    return soup.title.get_text(strip=True) if soup.title else ""


def _first_metadata(book: epub.EpubBook, name: str) -> str:
    values = book.get_metadata("DC", name)
    for value, _attributes in values:
        cleaned = _clean_title(str(value or ""))
        if cleaned:
            return cleaned
    return ""


def _flatten_toc(nodes: Any, titles: dict[str, str]) -> None:
    for node in nodes or ():
        if isinstance(node, (tuple, list)):
            _flatten_toc(node, titles)
            continue
        href = getattr(node, "href", "") or ""
        title = _clean_title(getattr(node, "title", "") or "")
        if href and title:
            base = unquote(href.split("#", 1)[0]).lstrip("./")
            titles.setdefault(base, title)
            titles.setdefault(PurePosixPath(base).name, title)
        children = getattr(node, "children", None)
        if children:
            _flatten_toc(children, titles)


def _spine_html(book: epub.EpubBook) -> Iterable[epub.EpubHtml]:
    by_id = {item.get_id(): item for item in book.get_items()}
    by_name = {item.get_name(): item for item in book.get_items()}
    for entry in book.spine:
        if isinstance(entry, tuple):
            idref = entry[0]
            linear = entry[1] if len(entry) > 1 else "yes"
        else:
            idref = entry
            linear = "yes"
        item = by_id.get(idref) or by_name.get(idref) or book.get_item_with_id(idref)
        if item is None:
            continue
        if isinstance(item, (epub.EpubNav, epub.EpubCover)):
            continue
        if not isinstance(item, epub.EpubHtml):
            continue
        if linear == "no":
            continue
        yield item


def _cover_bytes(book: epub.EpubBook) -> tuple[bytes, str] | None:
    candidates = []
    for item in book.get_items():
        if not isinstance(item, epub.EpubImage):
            continue
        if "cover" in f"{item.get_id()} {item.get_name()}".lower():
            candidates.append(item)
    if not candidates:
        return None
    cover = candidates[0]
    data = cover.get_content()
    if not isinstance(data, bytes) or not data:
        return None
    suffix = Path(cover.get_name()).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        suffix = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
            "image/gif": ".gif",
        }.get(getattr(cover, "media_type", ""), ".jpg")
    return data, suffix


def _write_cover(work_dir: Path, cover: tuple[bytes, str]) -> str:
    data, suffix = cover
    target = Path(work_dir) / f"cover{suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return str(target.resolve())


def _leading_footnote_anchor(tag: Tag) -> bool:
    for child in tag.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            if str(child).strip():
                return False
            continue
        if child.name != "a":
            return False
        return bool(NOTE_ANCHOR_TEXT_RE.match(_normalize_space(child.get_text("", strip=True))))
    return False


def _drop_tag(tag: Tag) -> bool:
    name = tag.name.lower()
    if name in CHROME_TAGS:
        return True
    if name == "aside":
        return True
    if name == "p" and _leading_footnote_anchor(tag):
        return True
    if name in {"sup", "sub"}:
        classes = " ".join(tag.get("class") or []).lower()
        text = tag.get_text("", strip=True)
        if "footnote" in classes or "noteref" in classes:
            return True
        if re.fullmatch(r"[\[(（]?\d{1,3}[\])）]?", text):
            previous = tag.previous_sibling
            previous_text = previous.get_text("") if isinstance(previous, Tag) else str(previous or "")
            if not (previous_text and previous_text[-1:].isascii() and previous_text[-1:].isalnum()):
                return True

    epub_type = str(tag.get("epub:type") or tag.get("type") or "").lower()
    if set(epub_type.split()) & NOTE_EPUB_TYPES:
        return True
    if set(epub_type.split()) & CHROME_EPUB_TYPES:
        return True
    if set(str(tag.get("role") or "").lower().split()) & NOTE_ROLES:
        return True

    names = " ".join(tag.get("class") or [])
    tag_id = tag.get("id") or ""
    if NOTE_NAME_RE.search(names) or NOTE_NAME_RE.search(tag_id) or NOTE_ID_RE.match(tag_id):
        return True
    if CHROME_NAME_RE.search(names) or CHROME_NAME_RE.search(tag_id):
        return True
    if name == "a":
        href = str(tag.get("href") or "")
        if href.startswith("#") and NOTE_HREF_RE.match(href):
            return True
    return False


def _clean_dom(root: Tag) -> None:
    def walk(node: Tag) -> None:
        for child in list(node.children):
            if not isinstance(child, Tag):
                continue
            if _drop_tag(child):
                child.decompose()
            else:
                walk(child)

    walk(root)
    for br in root.find_all("br"):
        br.replace_with("\n")


def _content_blocks(body: Tag) -> list[Tag | str]:
    blocks: list[Tag | str] = []
    buffer: list[str] = []

    def flush_buffer() -> None:
        if buffer:
            text = "".join(buffer)
            if _normalize_space(text):
                blocks.append(text)
            buffer.clear()

    def walk(node: Tag) -> None:
        for child in node.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                buffer.append(str(child))
            elif isinstance(child, Tag):
                if child.name in BLOCK_TAGS:
                    flush_buffer()
                    if child.find(BLOCK_TAGS):
                        walk(child)
                    else:
                        blocks.append(child)
                elif child.find(BLOCK_TAGS):
                    flush_buffer()
                    walk(child)
                else:
                    buffer.append(child.get_text(""))

    walk(body)
    flush_buffer()
    return blocks


def _markdown_blocks(text: str) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = []
    paragraph_lines: list[str] = []
    in_code = False

    def flush() -> None:
        if paragraph_lines:
            blocks.extend(("p", paragraph) for paragraph in _paragraphs_from_lines(paragraph_lines))
            paragraph_lines.clear()

    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            flush()
            continue
        if in_code:
            continue
        heading = MARKDOWN_HEADING_RE.match(raw)
        if heading:
            flush()
            title = _clean_inline(heading.group(2))
            if title:
                blocks.append((f"h{min(len(heading.group(1)), 3)}", title))
            continue
        if not stripped:
            flush()
            continue
        paragraph_lines.append(raw)
    flush()
    return blocks


def _text_blocks(text: str) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = []
    paragraph_lines: list[str] = []

    def flush() -> None:
        if paragraph_lines:
            blocks.extend(("p", paragraph) for paragraph in _paragraphs_from_lines(paragraph_lines))
            paragraph_lines.clear()

    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            flush()
            continue
        heading = _txt_heading(stripped)
        if heading:
            flush()
            blocks.append(heading)
            continue
        paragraph_lines.append(raw)
    flush()
    return blocks


def _txt_heading(line: str) -> tuple[str, str] | None:
    markdown = MARKDOWN_HEADING_RE.match(line)
    if markdown:
        title = _clean_inline(markdown.group(2))
        return (f"h{min(len(markdown.group(1)), 3)}", title) if title else None
    if len(line) > 40:
        return None
    title = _clean_inline(line.rstrip("：:、"))
    if not title:
        return None
    if TXT_PART_RE.match(title):
        return ("h1", title)
    if TXT_CHAPTER_RE.match(title):
        return ("h2", title)
    return None


def _blocks_to_chapters(
    blocks: list[tuple[str, str]], fallback_title: str
) -> list[dict[str, Any]]:
    chapters: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    current_part = ""
    skipped_first_title = False

    def start(title: str, part: str) -> dict[str, Any]:
        chapter = {"part": part, "title": title, "paragraphs": []}
        chapters.append(chapter)
        return chapter

    index = 0
    while index < len(blocks):
        kind, raw_text = blocks[index]
        text = _normalize_space(raw_text)
        if not text:
            index += 1
            continue

        if kind == "h1":
            is_part = _is_part_title(text) or _next_is_h2(blocks, index)
            if (
                not skipped_first_title
                and not chapters
                and _same_title(text, fallback_title)
                and not is_part
            ):
                skipped_first_title = True
                index += 1
                continue
            if is_part:
                current_part = text
                current = None
            else:
                part = "" if FRONT_MATTER_RE.search(text) else current_part
                current = start(text, part)
        elif kind == "h2":
            current = start(text, current_part)
        elif kind == "h3":
            if current is None:
                current = start(current_part or fallback_title, current_part)
            current["paragraphs"].append(text)
        else:
            if current is None:
                current = start(current_part or fallback_title, current_part)
            current["paragraphs"].append(text)
        index += 1

    cleaned: list[dict[str, Any]] = []
    for chapter in chapters:
        title = _normalize_title(chapter["title"])
        paragraphs = _dedupe_leading_title(chapter["paragraphs"], title)
        if not paragraphs:
            continue
        cleaned.append(
            {
                "part": chapter["part"],
                "title": title,
                "paragraphs": paragraphs,
            }
        )

    output: list[dict[str, Any]] = []
    for position, chapter in enumerate(cleaned, start=1):
        char_count = sum(len(paragraph) for paragraph in chapter["paragraphs"])
        title = chapter["title"] or f"第{position}章"
        is_front = _is_front_matter(title, chapter["paragraphs"])
        if is_front and PLACEHOLDER_TITLE_RE.fullmatch(title):
            # Heading-less spine pages get a positional fallback title; the
            # content still tells us what the page is.
            if "".join(chapter["paragraphs"]).startswith("献给"):
                title = "献词"
        output.append(
            {
                "id": f"ch-{position:03d}",
                "index": position,
                "part": chapter["part"],
                "title": title,
                "char_count": char_count,
                "is_front_matter": is_front,
                "selected_default": not is_front,
                "paragraphs": chapter["paragraphs"],
            }
        )
    return output


def _next_is_h2(blocks: list[tuple[str, str]], index: int) -> bool:
    return index + 1 < len(blocks) and blocks[index + 1][0] == "h2"


def _is_part_title(text: str) -> bool:
    return bool(PART_TITLE_RE.match(_normalize_space(text)))


def _dedupe_leading_title(paragraphs: list[str], title: str) -> list[str]:
    if paragraphs and _same_title(paragraphs[0], title):
        return paragraphs[1:]
    return paragraphs


def _is_front_matter(title: str, paragraphs: list[str]) -> bool:
    if FRONT_MATTER_RE.search(title):
        return True
    text = "".join(paragraphs)
    content = text.lstrip()
    if content.startswith(("献给", "谨献", "谨以", "题献")):
        return True
    return (
        len(text) < FRONT_MATTER_MAX_CHARS
        and not QUOTE_CHARS_RE.search(text)
        and not SENTENCE_PUNCT_RE.search(text)
    )


def _author_from_chapters(chapters: list[dict[str, Any]]) -> str:
    for chapter in chapters[:6]:
        match = AUTHOR_BIO_RE.search(chapter["title"])
        if match:
            author = _clean_author(match.group("name"))
            if author:
                return author
    return ""


def _clean_author(value: str) -> str:
    text = _normalize_space(value)
    text = re.sub(r"^[（(][^）)]{1,12}[）)]\s*", "", text)
    text = text.split(";", 1)[0].split("；", 1)[0]
    text = re.sub(r"\s*(?:等著|编著|主编|编|著|译|校)$", "", text)
    return _normalize_space(text)


def _clean_title(value: str) -> str:
    return _normalize_title(_clean_inline(str(value or "")))


def _normalize_title(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _same_title(left: str, right: str) -> bool:
    return _normalize_title(left) == _normalize_title(right)


def _normalize_space(text: str) -> str:
    return re.sub(r"[\s\u3000\u00a0]+", " ", text).strip()


def _clean_inline(text: str) -> str:
    text = (
        text.replace("\u00a0", " ")
        .replace("\u3000", " ")
        .replace("\ufeff", "")
        .replace("\u200b", "")
    )

    def replace_url(match: re.Match[str]) -> str:
        url = match.group(0)
        core = url.rstrip(".,;:!?")
        pairs = {")": "(", "]": "[", "}": "{"}
        while core and core[-1] in pairs and core.count(core[-1]) > core.count(pairs[core[-1]]):
            core = core[:-1]
        return url[len(core):] if core else url

    text = URL_RE.sub(replace_url, text)

    def replace_decimal(match: re.Match[str]) -> str:
        prefix = match.string[: match.start()]
        suffix = match.string[match.end():]
        if VERSION_PREFIX_RE.search(prefix) or VERSION_SUFFIX_RE.match(suffix):
            return match.group(0)
        return f"{match.group(1)}点{match.group(2)}"

    text = DECIMAL_RE.sub(replace_decimal, text)
    text = FULLWIDTH_MARKER_RE.sub("", text)
    text = BRACKET_MARKER_RE.sub("", text)
    text = CIRCLED_MARKER_RE.sub("", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s+([，。、；：！？）》」』】”’])", r"\1", text)
    text = re.sub(r"([（《「『【“‘])\s+", r"\1", text)
    return text.strip()


def _ends_sentence(text: str) -> bool:
    stripped = text.rstrip()
    while stripped and stripped[-1] in CLOSERS:
        stripped = stripped[:-1].rstrip()
    if not stripped:
        return False
    if stripped[-1] in SENTENCE_END:
        return True
    return bool(re.search(r"(?<!\d)\.$", stripped))


def _join_wrapped(left: str, right: str) -> str:
    if (
        left.endswith("-")
        and len(left) >= 2
        and left[-2].isascii()
        and left[-2].isalnum()
        and right[:1].isascii()
        and right[:1].isalnum()
    ):
        return left[:-1] + right
    if left[-1:].isascii() and right[:1].isascii():
        if left[-1:].isalnum() and right[:1].isalnum():
            return f"{left} {right}"
        if left[-1] in ",;:!?." and right[:1] not in ",.;:!?":
            return f"{left} {right}"
    return left + right


def _paragraphs_from_lines(lines: Iterable[str]) -> list[str]:
    paragraphs: list[str] = []
    buffer = ""
    for raw_line in lines:
        line = _clean_inline(raw_line)
        if not line:
            if buffer:
                paragraphs.append(buffer)
                buffer = ""
            continue
        if buffer and not _ends_sentence(buffer):
            buffer = _join_wrapped(buffer, line)
        else:
            if buffer:
                paragraphs.append(buffer)
            buffer = line
    if buffer:
        paragraphs.append(buffer)
    return paragraphs
