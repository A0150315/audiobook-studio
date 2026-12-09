"""Offline unit tests for the studio pipeline.

Run with the project interpreter from the repository root::

    .venv\\Scripts\\python.exe -m unittest tests/test_pipeline.py
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import struct
import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from ebooklib import epub

from studio import auto_caster, epub_cleaner, llm_client, script_director, voice_bank

REPO = Path(__file__).resolve().parents[1]
VOICE_SEEDS = REPO / "voice_seeds"


def _wav_bytes(seconds: float = 1.2, rate: int = 16000, frequency: float = 220.0) -> bytes:
    frames = int(seconds * rate)
    samples = [
        int(0.35 * 32767 * math.sin(2 * math.pi * frequency * index / rate))
        for index in range(frames)
    ]
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    return buffer.getvalue()


def _temp_dir(case: unittest.TestCase) -> Path:
    temporary = tempfile.TemporaryDirectory()
    case.addCleanup(temporary.cleanup)
    return Path(temporary.name)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _book(paragraphs: list[str], title: str = "测试书") -> dict:
    return {
        "book_id": "book-test",
        "title": title,
        "author": "测试作者",
        "cover_path": None,
        "total_chars": sum(len(paragraph) for paragraph in paragraphs),
        "chapters": [
            {
                "id": "ch-001",
                "index": 1,
                "part": "第一部 事实",
                "title": "第一章 测试",
                "is_front_matter": False,
                "selected_default": True,
                "paragraphs": paragraphs,
            }
        ],
    }


def _html_page(title: str, body: str) -> str:
    return f"""<?xml version='1.0' encoding='utf-8'?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="zh">
<head><title>{title}</title></head>
<body>{body}</body>
</html>"""


def _build_epub(path: Path, cover_bytes: bytes) -> None:
    book = epub.EpubBook()
    book.set_identifier("studio-test-epub")
    book.set_title("合成测试书")
    book.set_language("zh")
    book.add_author("测试作者")

    cover = epub.EpubImage(uid="cover-image", file_name="Images/cover.jpg", media_type="image/jpeg")
    cover.content = cover_bytes
    book.add_item(cover)

    bio = epub.EpubHtml(uid="bio", title="作者简介", file_name="text/bio.xhtml")
    bio.content = _html_page("作者简介", "<h1>作者简介</h1><p>测试作者，小说家。</p>")

    part = epub.EpubHtml(uid="part", title="第一部", file_name="text/part.xhtml")
    part.content = _html_page("第一部", "<h1>第一部 事实</h1>")

    first = epub.EpubHtml(uid="ch1", title="第一章 起点", file_name="text/ch1.xhtml")
    first.content = _html_page(
        "第一章 起点",
        """<h2>第一章 起点</h2>
<p>他抬头〔1〕看向山影，<br/>心里安静下来。</p>
<p>脚注标记<sup class="footnote">1</sup>之后。</p>
<aside>脚注甲不应出现</aside>
<p class="footnote">脚注乙不应出现</p>
<p>详见https://example.com/a，然后继续①。</p>""",
    )

    second = epub.EpubHtml(uid="ch2", title="第二章 河岸", file_name="text/ch2.xhtml")
    second.content = _html_page("第二章 河岸", '<h2>第二章 河岸</h2><p>“你好。”他说。</p>')

    for item in (bio, part, first, second):
        book.add_item(item)
    book.add_item(epub.EpubNcx())
    book.spine = [bio, part, first, second]
    epub.write_epub(str(path), book)


class CleaningTests(unittest.TestCase):
    def test_markdown_hierarchy_front_matter_and_cleaning(self) -> None:
        root = _temp_dir(self)
        source = _write(
            root / "测试书.md",
            """# 测试作者 作者简介

测试作者，写小说。

# 第一部 事实

## 第一章 起点

他抬头〔1〕看向山影，
心里安静下来。“走吧。”他说。

## 第二章 河岸

详见https://example.com/a，然后[2]继续①。

# 第7章

献给M.E.L.M
阿尔帕契亚，1933年

# 后记

感谢读者。
""",
        )
        book = epub_cleaner.parse_book(source)

        self.assertRegex(book["book_id"], r"^book-[0-9a-f]{12}$")
        self.assertEqual(book["title"], "测试书")
        self.assertEqual(book["author"], "测试作者")
        self.assertEqual(len(book["chapters"]), 5)
        self.assertEqual(book["total_chars"], sum(chapter["char_count"] for chapter in book["chapters"]))

        selected = [chapter for chapter in book["chapters"] if chapter["selected_default"]]
        self.assertEqual([chapter["title"] for chapter in selected], ["第一章 起点", "第二章 河岸"])
        self.assertEqual({chapter["part"] for chapter in selected}, {"第一部 事实"})

        front = [chapter for chapter in book["chapters"] if chapter["is_front_matter"]]
        self.assertEqual([chapter["title"] for chapter in front], ["测试作者 作者简介", "献词", "后记"])
        self.assertTrue(all(not chapter["selected_default"] for chapter in front))

        text = "".join("".join(chapter["paragraphs"]) for chapter in book["chapters"])
        for removed in ("〔1〕", "[2]", "①", "https://example.com"):
            self.assertNotIn(removed, text)
        self.assertIn("他抬头看向山影，心里安静下来。“走吧。”他说。", text)
        self.assertEqual([chapter["id"] for chapter in book["chapters"]], [f"ch-{index:03d}" for index in range(1, 6)])

    def test_short_narrative_chapter_is_not_front_matter(self) -> None:
        root = _temp_dir(self)
        source = _write(
            root / "短书.md",
            """# 第一部 事实

## 第一章 短章

他来了。
""",
        )
        book = epub_cleaner.parse_book(source)
        self.assertEqual(len(book["chapters"]), 1)
        self.assertFalse(book["chapters"][0]["is_front_matter"])
        self.assertTrue(book["chapters"][0]["selected_default"])

    def test_txt_cleaning(self) -> None:
        root = _temp_dir(self)
        source = _write(
            root / "纯文本.txt",
            """第一部 事实

第一章 起点

他走进房间〔1〕，
看见桌上有一封信。

第二章 河岸

“你好。”他说。

他转身离开。
""",
        )
        book = epub_cleaner.parse_book(source)
        self.assertEqual(book["title"], "纯文本")
        self.assertEqual(len(book["chapters"]), 2)
        self.assertEqual([chapter["part"] for chapter in book["chapters"]], ["第一部 事实", "第一部 事实"])
        self.assertEqual(book["chapters"][0]["paragraphs"], ["他走进房间，看见桌上有一封信。"])
        self.assertIn("“你好。”他说。", book["chapters"][1]["paragraphs"])
        self.assertTrue(all(chapter["selected_default"] for chapter in book["chapters"]))

    def test_epub_roundtrip_with_cover_and_notes(self) -> None:
        root = _temp_dir(self)
        cover_bytes = b"\xff\xd8\xff\xe0FAKE-JPEG-COVER"
        epub_path = root / "合成.epub"
        _build_epub(epub_path, cover_bytes)
        work_dir = root / "work"

        book = epub_cleaner.parse_book(epub_path, work_dir)
        self.assertEqual(book["title"], "合成测试书")
        self.assertEqual(book["author"], "测试作者")
        self.assertEqual(len(book["chapters"]), 3)
        self.assertTrue(book["chapters"][0]["is_front_matter"])

        narrative = [chapter for chapter in book["chapters"] if not chapter["is_front_matter"]]
        self.assertEqual([chapter["title"] for chapter in narrative], ["第一章 起点", "第二章 河岸"])
        self.assertEqual({chapter["part"] for chapter in narrative}, {"第一部 事实"})

        text = "".join("".join(chapter["paragraphs"]) for chapter in book["chapters"])
        for removed in ("脚注甲", "脚注乙", "〔1〕", "①", "https://example.com"):
            self.assertNotIn(removed, text)
        self.assertIn("脚注标记之后。", text)
        self.assertIn("山影，心里安静下来。", text)

        self.assertIsNotNone(book["cover_path"])
        cover_path = Path(book["cover_path"])
        self.assertEqual(cover_path.name, "cover.jpg")
        self.assertEqual(cover_path.parent, work_dir.resolve())
        self.assertEqual(cover_path.read_bytes(), cover_bytes)

    def test_epub_structural_footnote_elements_are_stripped(self) -> None:
        root = _temp_dir(self)
        epub_path = root / "结构脚注.epub"
        book = epub.EpubBook()
        book.set_identifier("studio-structural-notes")
        book.set_title("结构脚注测试")
        book.set_language("zh")
        book.add_author("测试作者")
        chapter = epub.EpubHtml(uid="ch1", title="第一章 结构", file_name="text/ch1.xhtml")
        chapter.content = _html_page(
            "第一章 结构",
            """<h2>第一章 结构</h2>
<p>正文第一段。</p>
<p class="normaltext">正文第二段。</p>
<p class="bodytext">正文第三段。</p>
<p>正文第四段<a id="jzyy_1" href="#jz_1">〔1〕</a>继续。</p>
<p class="note">注释</p>
<p class="note1"><a id="jz_1" href="#jzyy_1">〔1〕</a>脚注内容一。</p>
<p class="note2">脚注内容二。</p>
<p class="FN-NOTE">脚注内容三。</p>
<p><a id="jz_9" href="#jzyy_9">〔9〕</a>纯脚注内容。</p>
<aside epub:type="footnote">旁注内容。</aside>
<div class="duokan-footnote-content">多看脚注内容。</div>
<p>正文第五段。</p>""",
        )
        book.add_item(chapter)
        book.add_item(epub.EpubNcx())
        book.spine = [chapter]
        epub.write_epub(str(epub_path), book)

        parsed = epub_cleaner.parse_book(epub_path)
        text = "".join(paragraph for item in parsed["chapters"] for paragraph in item["paragraphs"])
        for removed in ("注释", "脚注内容一", "脚注内容二", "脚注内容三", "纯脚注内容", "旁注内容", "多看脚注内容"):
            self.assertNotIn(removed, text)
        for kept in ("正文第一段。", "正文第二段。", "正文第三段。", "正文第四段继续。", "正文第五段。"):
            self.assertIn(kept, text)

    def test_epub_trailing_note_heading_section_is_stripped(self) -> None:
        root = _temp_dir(self)
        epub_path = root / "尾注.epub"
        book = epub.EpubBook()
        book.set_identifier("studio-trailing-notes")
        book.set_title("尾注测试")
        book.set_language("zh")
        book.add_author("测试作者")
        chapter = epub.EpubHtml(uid="ch1", title="第一章 尾注", file_name="text/ch1.xhtml")
        chapter.content = _html_page(
            "第一章 尾注",
            """<h2>第一章 尾注</h2>
<p>正文第一段。</p>
<p>正文第二段。</p>
<p>注释</p>
<p>1. 尾注第一条。</p>
<p>2. 尾注第二条。</p>""",
        )
        book.add_item(chapter)
        book.add_item(epub.EpubNcx())
        book.spine = [chapter]
        epub.write_epub(str(epub_path), book)

        parsed = epub_cleaner.parse_book(epub_path)
        text = "".join(paragraph for item in parsed["chapters"] for paragraph in item["paragraphs"])
        self.assertNotIn("注释", text)
        self.assertNotIn("尾注第一条", text)
        self.assertNotIn("尾注第二条", text)
        self.assertIn("正文第一段。", text)
        self.assertIn("正文第二段。", text)

    def test_unsupported_format_raises(self) -> None:
        root = _temp_dir(self)
        source = root / "book.pdf"
        source.write_bytes(b"%PDF")
        with self.assertRaises(ValueError):
            epub_cleaner.parse_book(source)


class PiConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.agent = self.root / "agent"
        self.agent.mkdir()
        self._env = mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(self.agent)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._temp.cleanup)

    def _write_models(self, providers: dict) -> None:
        _write(self.agent / "models.json", json.dumps({"providers": providers}, ensure_ascii=False))

    def test_discovery_returns_masked_providers(self) -> None:
        self._write_models(
            {
                "alpha": {
                    "name": "Alpha",
                    "baseUrl": "https://alpha.example/v1",
                    "apiKey": "alpha-secret-token",
                    "models": [{"id": "alpha-1"}, {"id": "alpha-2"}],
                },
                "beta": {
                    "name": "Beta",
                    "baseUrl": "https://beta.example/v1/",
                    "models": [{"id": "beta-1"}],
                },
            }
        )
        _write(self.agent / "settings.json", json.dumps({"provider": "alpha", "model": "alpha-1"}))
        _write(self.agent / "auth.json", json.dumps({"beta": {"apiKey": "beta-secret-token"}}))

        discovered = llm_client.discover_pi_config()
        payload = json.dumps(discovered, ensure_ascii=False)
        self.assertTrue(discovered["found"])
        self.assertEqual(discovered["default_provider"], "alpha")
        self.assertEqual(discovered["default_model"], "alpha-1")
        self.assertEqual([provider["id"] for provider in discovered["providers"]], ["alpha", "beta"])
        self.assertEqual(discovered["providers"][0]["models"], ["alpha-1", "alpha-2"])
        self.assertTrue(discovered["providers"][0]["has_key"])
        self.assertTrue(discovered["providers"][1]["has_key"])
        self.assertEqual(discovered["providers"][1]["base_url"], "https://beta.example/v1")
        self.assertNotIn("alpha-secret-token", payload)
        self.assertNotIn("beta-secret-token", payload)

    def test_env_expanded_key_and_missing_directory(self) -> None:
        self._write_models(
            {"gamma": {"baseUrl": "https://gamma.example/v1", "apiKey": "$GAMMA_TEST_KEY", "models": [{"id": "g"}]}}
        )
        with mock.patch.dict(os.environ, {"GAMMA_TEST_KEY": "gamma-secret"}, clear=False):
            self.assertTrue(llm_client.discover_pi_config()["providers"][0]["has_key"])
        with mock.patch.dict(os.environ, {"GAMMA_TEST_KEY": ""}, clear=False):
            self.assertFalse(llm_client.discover_pi_config()["providers"][0]["has_key"])

        missing = llm_client.discover_pi_config(self.root / "absent")
        self.assertFalse(missing["found"])
        self.assertEqual(missing["providers"], [])


class SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.root = Path(self._temp.name)
        self.agent = self.root / "agent"
        self.agent.mkdir()
        self.data = self.root / "data"
        self._env = mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(self.agent)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._temp.cleanup)

    def test_settings_roundtrip_never_persists_raw_key(self) -> None:
        secret = "custom-secret-token-123"
        saved = llm_client.save_settings(
            self.data,
            {"mode": "custom_openai", "base_url": "https://llm.example/v1", "model": "m1", "api_key": secret},
        )
        self.assertEqual(saved["mode"], "custom_openai")
        self.assertTrue(saved["has_api_key"])
        self.assertNotIn("api_key", saved)
        self.assertNotIn(secret, json.dumps(saved))
        self.assertNotIn(secret, (self.data / "settings.json").read_text(encoding="utf-8"))
        self.assertNotIn(secret, json.dumps(llm_client.discover_pi_config()))

        loaded = llm_client.load_settings(self.data)
        self.assertTrue(loaded["has_api_key"])
        self.assertNotIn(secret, json.dumps(loaded))

        cleared = llm_client.save_settings(self.data, {"api_key": ""})
        self.assertFalse(cleared["has_api_key"])
        self.assertFalse((self.data / "llm_secret.json").exists())

    def test_settings_env_key_and_validation(self) -> None:
        _write(self.data / "settings.json", json.dumps({"mode": "custom_openai"}))
        with mock.patch.dict(os.environ, {"AUDIOBOOK_LLM_API_KEY": "env-secret"}, clear=False):
            self.assertTrue(llm_client.load_settings(self.data)["has_api_key"])

        with self.assertRaises(ValueError):
            llm_client.save_settings(self.data, {"mode": "invalid"})
        with self.assertRaises(ValueError):
            llm_client.save_settings(self.data, {"review_max_rounds": -1})
        with self.assertRaises(ValueError):
            llm_client.save_settings(self.data, {"tts_batch_size": 0})


class LLMClientTests(unittest.TestCase):
    def _client(self, statuses: list[int], bodies: list[str] | None = None, headers: list | None = None):
        calls = []
        sleeps = []
        bodies = bodies or ['{"choices":[{"message":{"content":"{\\"ok\\":true}"}}]}' for _ in statuses]
        headers = headers or [{} for _ in statuses]

        def request_fn(url, request_headers, body, timeout):
            calls.append({"url": url, "headers": request_headers, "payload": json.loads(body)})
            index = len(calls) - 1
            return statuses[index], headers[index], bodies[index].encode("utf-8")

        client = llm_client.LLMClient(
            {"mode": "custom_openai", "base_url": "https://llm.example/v1", "model": "m1"},
            None,
            request_fn=request_fn,
            sleep=sleeps.append,
            backoff_base=0.01,
            max_attempts=max(1, len(statuses)),
        )
        return client, calls, sleeps

    def test_retry_backoff_on_429_and_5xx(self) -> None:
        client, calls, sleeps = self._client([429, 500, 200], headers=[{"Retry-After": "0.05"}, {}, {}])
        self.assertEqual(client.complete_json("system", "user"), {"ok": True})
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.05, 0.02])
        self.assertEqual(calls[0]["url"], "https://llm.example/v1/chat/completions")
        self.assertEqual(calls[0]["payload"]["model"], "m1")
        self.assertNotIn("Authorization", calls[0]["headers"])

    def test_retry_on_tpm_body(self) -> None:
        body = '{"error":"tpm rate limit exceeded"}'
        client, calls, sleeps = self._client([400, 200], bodies=[body, '{"choices":[{"message":{"content":"{\\"ok\\":true}"}}]}'])
        self.assertEqual(client.complete_json("system", "user"), {"ok": True})
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sleeps), 1)

    def test_non_retryable_error_redacts_key(self) -> None:
        secret = "secret-value-abc123"
        calls = []

        def request_fn(url, request_headers, body, timeout):
            calls.append(request_headers)
            return 401, {}, f'{{"error":"invalid key {secret}"}}'.encode("utf-8")

        client = llm_client.LLMClient(
            {"mode": "custom_openai", "base_url": "https://llm.example/v1", "model": "m1", "api_key": secret},
            None,
            request_fn=request_fn,
        )
        self.assertNotIn(secret, json.dumps(client.config))
        with self.assertRaises(llm_client.LLMError) as caught:
            client.complete_json("system", "user")
        self.assertNotIn(secret, str(caught.exception))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["Authorization"], "Bearer" + " " + secret)

    def test_custom_env_overrides(self) -> None:
        captured = {}

        def request_fn(url, request_headers, body, timeout):
            captured["url"] = url
            captured["auth"] = request_headers.get("Authorization")
            return 200, {}, b'{"choices":[{"message":{"content":"{\\"ok\\":true}"}}]}'

        env = {
            "AUDIOBOOK_LLM_BASE_URL": "https://env.example/v1",
            "AUDIOBOOK_LLM_MODEL": "env-model",
            "AUDIOBOOK_LLM_API_KEY": "env-secret-key",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            client = llm_client.LLMClient({"mode": "custom_openai"}, None, request_fn=request_fn)
            self.assertEqual(client.config["model"], "env-model")
            self.assertEqual(client.config["base_url"], "https://env.example/v1")
            self.assertTrue(client.config["has_api_key"])
            self.assertEqual(client.complete_json("s", "u"), {"ok": True})
        self.assertEqual(captured["url"], "https://env.example/v1/chat/completions")
        self.assertEqual(captured["auth"], "Bearer" + " " + "env-secret-key")

    def test_pi_auto_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            agent = Path(temp) / "agent"
            agent.mkdir()
            secret = "pi-provider-secret"
            _write(
                agent / "models.json",
                json.dumps(
                    {
                        "providers": {
                            "demo": {
                                "name": "Demo",
                                "baseUrl": "https://pi.example/v1",
                                "apiKey": secret,
                                "models": [{"id": "demo-1"}],
                            }
                        }
                    }
                ),
            )
            captured = {}

            def request_fn(url, request_headers, body, timeout):
                captured["auth"] = request_headers.get("Authorization")
                captured["url"] = url
                return 200, {}, b'{"choices":[{"message":{"content":"{\\"ok\\":true}"}}]}'

            with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": str(agent)}):
                client = llm_client.LLMClient(
                    {"mode": "pi_auto", "provider": "demo", "model": "demo-1"},
                    None,
                    request_fn=request_fn,
                )
                self.assertEqual(client.provider, "demo")
                self.assertTrue(client.config["has_api_key"])
                self.assertNotIn(secret, json.dumps(client.config))
                self.assertEqual(client.complete_json("s", "u"), {"ok": True})
            self.assertEqual(captured["auth"], "Bearer" + " " + secret)
            self.assertEqual(captured["url"], "https://pi.example/v1/chat/completions")

    def test_extract_json_variants(self) -> None:
        self.assertEqual(llm_client.extract_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(llm_client.extract_json('思考中…… {"b": {"c": "含 } 的字符串"}} 完毕'), {"b": {"c": "含 } 的字符串"}})
        with self.assertRaises(llm_client.LLMResponseError):
            llm_client.extract_json("没有 JSON")
        with self.assertRaises(llm_client.LLMResponseError):
            llm_client.extract_json("")


class FakeLLM:
    def __init__(self, pass1=None, review=None, settings=None) -> None:
        self.pass1 = pass1
        self.review = review
        self.settings = {"use_goal_review": True, "review_max_rounds": 3}
        if settings:
            self.settings.update(settings)
        self.calls: list[dict] = []

    def complete_json(self, system_prompt: str, user_prompt: str, effort: str = "high") -> dict:
        self.calls.append({"system": system_prompt, "user": user_prompt, "effort": effort})
        if script_director.PASS1_PAYLOAD_MARK in user_prompt:
            payload = json.loads(user_prompt.split(script_director.PASS1_PAYLOAD_MARK, 1)[1])
            if self.pass1 is None:
                return {"segments": _default_pass1(payload)}
            return self.pass1(payload)
        payload = json.loads(user_prompt.split(script_director.REVIEW_PAYLOAD_MARK, 1)[1])
        if self.review is None:
            return _default_review(payload)
        return self.review(payload)


def _default_pass1(payload: dict) -> list[dict]:
    segments = []
    for paragraph in payload["paragraphs"]:
        text = paragraph["text"]
        if text.startswith("这是一段纯叙述"):
            segments.append({"source": paragraph["id"], "kind": "dialogue", "speaker": "布克先生", "text": text})
            continue
        cursor = 0
        for match in re.finditer(r"“[^”]*”", text):
            if match.start() > cursor:
                segments.append({"source": paragraph["id"], "kind": "narration", "text": text[cursor:match.start()]})
            tail = text[match.end():match.end() + 12]
            if "波洛" in tail:
                speaker = "波洛先生"
            elif "布克" in tail:
                speaker = "布克先生"
            else:
                speaker = "未知说话人"
            segments.append(
                {
                    "source": paragraph["id"],
                    "kind": "dialogue",
                    "speaker": speaker,
                    "text": match.group(0),
                    "traits": ["言行稳重"] if speaker != "未知说话人" else [],
                }
            )
            cursor = match.end()
        if cursor < len(text):
            segments.append({"source": paragraph["id"], "kind": "narration", "text": text[cursor:]})
        if not any(segment["source"] == paragraph["id"] for segment in segments):
            segments.append({"source": paragraph["id"], "kind": "narration", "text": text})
    return segments


def _profile(name: str, gender: str = "male", age: str = "older", energy: str = "steady") -> dict:
    return {
        "name": name,
        "aliases": [],
        "gender": gender,
        "age_band": age,
        "energy": energy,
        "pitch_hint": "medium_low",
        "rationale": "测试档案",
    }


def _default_review(payload: dict) -> dict:
    aliases = [{"alias": "波洛先生", "canonical": "赫尔克里·波洛"}]
    resolutions = []
    for blocker in payload["blockers"]:
        if blocker["reason"] == "unknown_speaker":
            resolutions.append({"unit_key": blocker["unit_key"], "kind": "dialogue", "speaker": "布克先生"})
        else:
            resolutions.append({"unit_key": blocker["unit_key"], "kind": "narration"})
    names = {role["name"] for role in payload["roles"]}
    names.update({"赫尔克里·波洛", "布克先生"})
    return {
        "aliases": aliases,
        "unit_resolutions": resolutions,
        "profiles": [_profile(name) for name in sorted(names)],
        "remaining_blockers": [],
    }


class DirectorTests(unittest.TestCase):
    def test_single_narrator_chunking_and_markers(self) -> None:
        book = _book(["他来了。" * 80, "他说：“〔1〕你好。”然后离开。"])
        manifest = script_director.direct_book(book, ["ch-001"], "single_narrator", None)
        units = manifest["chapters"][0]["units"]

        self.assertEqual(manifest["mode"], "single_narrator")
        self.assertEqual(manifest["roles"], {})
        self.assertTrue(units)
        self.assertTrue(all(unit["kind"] == "narration" and unit["speaker"] == "narrator" for unit in units))
        self.assertTrue(all(len(unit["text"]) <= 120 for unit in units))
        self.assertTrue(all(unit["text"].endswith("。") for unit in units))
        self.assertEqual(len({unit["key"] for unit in units}), len(units))
        self.assertEqual(units[0]["key"], "u-0001")

        marked = units[-1]
        self.assertIn("〔1〕", marked["text"])
        self.assertNotIn("〔1〕", marked["spoken_text"])
        self.assertEqual(marked["spoken_text"], "他说：“你好。”然后离开。")
        self.assertEqual(manifest["review_summary"]["llm_calls"], 0)
        self.assertEqual(manifest["review_summary"]["max_unit_chars"], max(len(unit["text"]) for unit in units))

    def test_single_narrator_progress(self) -> None:
        events = []
        book = _book(["第一句话。第二句话。"])
        script_director.direct_book(book, ["ch-001"], "single_narrator", None, on_progress=events.append)
        self.assertTrue(events)
        self.assertEqual(events[0]["stage"], "directing")
        self.assertEqual(events[0]["mode"], "single_narrator")
        self.assertEqual(events[0]["progress"], 1.0)

    def test_pass1_exact_text_repair_whitespace(self) -> None:
        source = "“您好，波洛先生。”布克先生热情地说。"
        book = _book([source])

        def pass1(payload):
            paragraph_id = payload["paragraphs"][0]["id"]
            return {
                "segments": [
                    {"source": paragraph_id, "kind": "dialogue", "speaker": "布克先生", "text": "“您好， 波洛先生。”"},
                    {"source": paragraph_id, "kind": "narration", "text": "布克先生热情地说。"},
                ]
            }

        llm = FakeLLM(pass1=pass1, settings={"use_goal_review": False})
        manifest = script_director.direct_book(book, ["ch-001"], "multi_role", llm)
        units = manifest["chapters"][0]["units"]
        self.assertEqual("".join(unit["text"] for unit in units), source)
        self.assertEqual(manifest["review_summary"]["pass1_fallbacks"], 0)
        self.assertEqual(units[0]["kind"], "dialogue")
        self.assertEqual(units[0]["text"], "“您好，波洛先生。”")

    def test_pass1_fallback_on_dropped_text(self) -> None:
        source = "“您好，波洛先生。”布克先生热情地说。"
        book = _book([source, "第二段没有被模型返回。"])

        def pass1(payload):
            paragraph_id = payload["paragraphs"][0]["id"]
            return {"segments": [{"source": paragraph_id, "kind": "dialogue", "speaker": "布克先生", "text": "“您好，波洛先生。”"}]}

        llm = FakeLLM(pass1=pass1, settings={"use_goal_review": False})
        manifest = script_director.direct_book(book, ["ch-001"], "multi_role", llm)
        units = manifest["chapters"][0]["units"]
        self.assertEqual("".join(unit["text"] for unit in units), "".join([source, "第二段没有被模型返回。"]))
        self.assertGreaterEqual(manifest["review_summary"]["pass1_fallbacks"], 2)
        self.assertEqual(units[0]["kind"], "dialogue")
        self.assertEqual(units[0]["text"], "“您好，波洛先生。”")
        self.assertTrue(any("布克先生热情地说。" in unit["text"] for unit in units))

    def test_multi_role_pass2_alias_unknown_and_mislabel(self) -> None:
        paragraphs = [
            "“我明白了。”波洛先生说。",
            "“你来了。”",
            "这是一段纯叙述，却没有任何引号。",
        ]
        book = _book(paragraphs)
        events = []
        llm = FakeLLM()
        manifest = script_director.direct_book(book, ["ch-001"], "multi_role", llm, on_progress=events.append)
        roles = manifest["roles"]
        by_name = {role["name"]: role for role in roles.values()}
        self.assertEqual(set(by_name), {"赫尔克里·波洛", "布克先生"})
        self.assertEqual(by_name["赫尔克里·波洛"]["aliases"], ["波洛先生"])
        self.assertNotIn("波洛先生", by_name)
        self.assertEqual(by_name["赫尔克里·波洛"]["gender"], "male")
        self.assertEqual(by_name["赫尔克里·波洛"]["age_band"], "older")
        self.assertEqual(by_name["赫尔克里·波洛"]["energy"], "steady")
        self.assertEqual(by_name["赫尔克里·波洛"]["pitch_hint"], "medium_low")
        self.assertTrue(by_name["赫尔克里·波洛"]["rationale"])

        units = manifest["chapters"][0]["units"]
        dialogue_units = [unit for unit in units if unit["kind"] == "dialogue"]
        self.assertEqual(len(dialogue_units), 2)
        self.assertEqual(dialogue_units[0]["speaker"], by_name["赫尔克里·波洛"]["id"])
        self.assertEqual(dialogue_units[1]["speaker"], by_name["布克先生"]["id"])
        self.assertEqual(dialogue_units[1]["text"], "“你来了。”")
        pure_narration = next(unit for unit in units if "纯叙述" in unit["text"])
        self.assertEqual(pure_narration["kind"], "narration")
        self.assertEqual(pure_narration["speaker"], "narrator")
        self.assertEqual("".join(unit["text"] for unit in units), "".join(paragraphs))

        summary = manifest["review_summary"]
        self.assertEqual(summary["blockers_initial"], 2)
        self.assertEqual(summary["blockers_remaining"], 0)
        self.assertEqual(summary["review_rounds"], 1)
        self.assertEqual(summary["aliases_merged"], 1)
        self.assertEqual(summary["units_resolved"], 1)
        self.assertEqual(summary["kinds_fixed"], 1)
        self.assertEqual(summary["profiles"], 2)
        self.assertEqual(manifest["schema"], "studio-manifest/1")
        self.assertEqual([event["stage"] for event in events].count("reviewing"), 1)
        self.assertTrue(all(0.0 <= event["progress"] <= 1.0 for event in events))
        progress = [event["progress"] for event in events]
        self.assertEqual(progress, sorted(progress))

    def test_review_loop_stops_at_max_rounds(self) -> None:
        book = _book(["“你来了。”"])

        def pass1(payload):
            paragraph_id = payload["paragraphs"][0]["id"]
            return {"segments": [{"source": paragraph_id, "kind": "dialogue", "speaker": "未知说话人", "text": "“你来了。”"}]}

        def review(payload):
            return {
                "aliases": [],
                "unit_resolutions": [],
                "profiles": [_profile(role["name"]) for role in payload["roles"]],
                "remaining_blockers": [{"unit_key": blocker["unit_key"], "reason": "无法判断"} for blocker in payload["blockers"]],
            }

        llm = FakeLLM(pass1=pass1, review=review, settings={"review_max_rounds": 2})
        manifest = script_director.direct_book(book, ["ch-001"], "multi_role", llm)
        summary = manifest["review_summary"]
        self.assertEqual(summary["review_calls"], 2)
        self.assertEqual(summary["review_rounds"], 2)
        self.assertGreaterEqual(summary["blockers_remaining"], 1)
        self.assertEqual(summary["unknown_units"], 1)
        unknown = [role for role in manifest["roles"].values() if role["name"] == "未知说话人"]
        self.assertEqual(len(unknown), 1)
        self.assertEqual(unknown[0]["gender"], "unknown")
        self.assertEqual(manifest["chapters"][0]["units"][0]["speaker"], unknown[0]["id"])

    def test_review_disabled_uses_heuristic_profiles(self) -> None:
        book = _book(["“你来了。”"])

        def pass1(payload):
            paragraph_id = payload["paragraphs"][0]["id"]
            return {"segments": [{"source": paragraph_id, "kind": "dialogue", "speaker": "布克先生", "traits": ["中年男士"], "text": "“你来了。”"}]}

        llm = FakeLLM(pass1=pass1, settings={"use_goal_review": False})
        manifest = script_director.direct_book(book, ["ch-001"], "multi_role", llm)
        self.assertEqual(manifest["review_summary"]["review_calls"], 0)
        self.assertEqual(manifest["review_summary"]["review_rounds"], 0)
        self.assertEqual(len(llm.calls), 1)
        role = next(iter(manifest["roles"].values()))
        self.assertEqual(role["name"], "布克先生")
        self.assertIn(role["gender"], {"male", "female", "unknown"})
        self.assertIn(role["energy"], {"steady", "neutral", "lively", "stern"})

    def test_pass1_llm_error_falls_back(self) -> None:
        source = "“你好。”他说。"
        book = _book([source])

        class FailingLLM:
            settings = {"use_goal_review": False, "review_max_rounds": 3}

            def __init__(self) -> None:
                self.calls = 0

            def complete_json(self, system_prompt, user_prompt, effort="high"):
                self.calls += 1
                raise llm_client.LLMError("temporary outage")

        llm = FailingLLM()
        manifest = script_director.direct_book(book, ["ch-001"], "multi_role", llm)
        units = manifest["chapters"][0]["units"]
        self.assertEqual("".join(unit["text"] for unit in units), source)
        self.assertGreaterEqual(manifest["review_summary"]["pass1_fallbacks"], 1)
        self.assertTrue(any(unit["kind"] == "dialogue" for unit in units))

    def test_unclosed_quote_and_lone_parenthesis_handling(self) -> None:
        multi_para = "有几个人扭头看了看，“他的证词说，凶手就在这节车厢里。"
        units, _ = script_director._units_from_paragraph(multi_para, [])
        self.assertEqual("".join(u["text"] for u in units), multi_para)
        self.assertEqual([u["kind"] for u in units], ["narration", "dialogue"])

        paren_source = "（“这个，”他说，“就是答案。”）"
        units2, _ = script_director._units_from_paragraph(paren_source, [])
        self.assertEqual("".join(u["text"] for u in units2), paren_source)
        self.assertTrue(all(any(ch.isalnum() for ch in u["text"]) for u in units2))

    def test_pass1_inherits_speaker_across_unclosed_quote_paragraphs(self) -> None:
        paragraphs = [
            "“他的证词说，凶手就在这节车厢里。",
            "“而且他昨晚根本没有下车。",
            "“所以我们都脱不了干系。”布克先生说。",
        ]
        book = _book(paragraphs)

        def pass1(payload):
            segments = []
            for paragraph in payload["paragraphs"]:
                speaker = "布克先生" if paragraph["id"] == "p-0001" else "未知说话人"
                segments.append(
                    {"source": paragraph["id"], "kind": "dialogue", "speaker": speaker, "text": paragraph["text"]}
                )
            return {"segments": segments}

        llm = FakeLLM(pass1=pass1, settings={"use_goal_review": False})
        manifest = script_director.direct_book(book, ["ch-001"], "multi_role", llm)
        units = manifest["chapters"][0]["units"]
        role = next(iter(manifest["roles"].values()))
        self.assertEqual(role["name"], "布克先生")
        self.assertEqual(len(units), 3)
        self.assertTrue(all(unit["kind"] == "dialogue" for unit in units))
        self.assertEqual({unit["speaker"] for unit in units}, {role["id"]})
        self.assertEqual(manifest["review_summary"]["pass1_fallbacks"], 0)

    def test_pass2_sweeps_blockers_in_batches_beyond_max_blockers(self) -> None:
        paragraphs = [f"“这是第{index}句无法判断说话人的台词。”" for index in range(1, 31)]
        book = _book(paragraphs)
        batches: list[list[str]] = []

        def review(payload):
            batches.append([blocker["unit_key"] for blocker in payload["blockers"]])
            return _default_review(payload)

        llm = FakeLLM(review=review)
        manifest = script_director.direct_book(book, ["ch-001"], "multi_role", llm)
        summary = manifest["review_summary"]
        self.assertEqual(summary["blockers_initial"], 30)
        self.assertEqual(summary["blockers_remaining"], 0)
        self.assertEqual(summary["review_rounds"], 1)
        self.assertEqual(summary["review_calls"], 2)
        self.assertEqual([len(batch) for batch in batches], [25, 5])
        self.assertEqual(len({key for batch in batches for key in batch}), 30)

    def test_validation_and_default_chapter_selection(self) -> None:
        book = _book(["正文。"])
        with self.assertRaises(ValueError):
            script_director.direct_book(book, ["ch-001"], "unknown_mode", None)
        with self.assertRaises(ValueError):
            script_director.direct_book(book, ["ch-001"], "multi_role", None)
        with self.assertRaises(ValueError):
            script_director.direct_book(book, ["ch-999"], "single_narrator", None)

        book["chapters"].append(
            {
                "id": "ch-000",
                "index": 0,
                "part": "",
                "title": "前言",
                "is_front_matter": True,
                "selected_default": False,
                "paragraphs": ["这是前言。"],
            }
        )
        manifest = script_director.direct_book(book, None, "single_narrator", None)
        self.assertEqual([chapter["id"] for chapter in manifest["chapters"]], ["ch-001"])

    def test_pass1_chapter_cache_skips_completed_chapters_on_resume(self) -> None:
        book = {
            "book_id": "book-cache",
            "title": "缓存测试",
            "author": "作者",
            "cover_path": None,
            "total_chars": 40,
            "chapters": [
                {
                    "id": "ch-001",
                    "index": 1,
                    "part": "",
                    "title": "第一章",
                    "is_front_matter": False,
                    "selected_default": True,
                    "paragraphs": ["“第一句。”波洛说。"],
                },
                {
                    "id": "ch-002",
                    "index": 2,
                    "part": "",
                    "title": "第二章",
                    "is_front_matter": False,
                    "selected_default": True,
                    "paragraphs": ["“第二句。”布克说。"],
                },
            ],
        }
        calls: list[str] = []

        class CountingLLM:
            settings = {"use_goal_review": False, "review_max_rounds": 0}

            def complete_json(self, system_prompt, user_prompt, effort="high"):
                payload = json.loads(user_prompt.split(script_director.PASS1_PAYLOAD_MARK, 1)[1])
                title = payload["chapter"]["title"]
                calls.append(title)
                if title == "第一章":
                    return {
                        "segments": [
                            {"source": "p-0001", "kind": "dialogue", "speaker": "波洛", "text": "“第一句。”", "traits": ["年长男性"]},
                            {"source": "p-0001", "kind": "narration", "speaker": "旁白", "text": "波洛说。", "traits": []},
                        ],
                        "character_traits": [{"name": "波洛", "trait": "侦探"}],
                    }
                return {
                    "segments": [
                        {"source": "p-0001", "kind": "dialogue", "speaker": "布克", "text": "“第二句。”", "traits": ["中年男性"]},
                        {"source": "p-0001", "kind": "narration", "speaker": "旁白", "text": "布克说。", "traits": []},
                    ],
                    "character_traits": [{"name": "布克", "trait": "董事"}],
                }

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "cache"
            stop_after_ch1 = {"stopped": False}

            def cancel_on_ch2() -> None:
                if calls and not stop_after_ch1["stopped"]:
                    stop_after_ch1["stopped"] = True
                    raise RuntimeError("interrupted before ch-002")

            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                script_director.direct_book(
                    book, ["ch-001", "ch-002"], "multi_role", CountingLLM(),
                    cache_dir=cache_dir, cancel_check=cancel_on_ch2,
                )
            self.assertEqual(calls, ["第一章"])
            self.assertTrue((cache_dir / "pass1-ch-001.json").is_file())
            self.assertFalse((cache_dir / "pass1-ch-002.json").is_file())

            calls.clear()
            manifest = script_director.direct_book(
                book, ["ch-001", "ch-002"], "multi_role", CountingLLM(),
                cache_dir=cache_dir,
            )
            self.assertEqual(calls, ["第二章"])
            self.assertEqual(manifest["review_summary"]["pass1_calls"], 1)
            self.assertEqual([ch["id"] for ch in manifest["chapters"]], ["ch-001", "ch-002"])
            speakers = {role["name"] for role in manifest["roles"].values()}
            self.assertEqual(speakers, {"波洛", "布克"})


NEW_VOICE_PROFILES = {
    "female-young-lively": ("female", "young", "lively"),
    "female-young-gentle": ("female", "young", "steady"),
    "female-young-sharp": ("female", "young", "stern"),
    "female-adult-warm": ("female", "adult", "steady"),
    "female-adult-lively": ("female", "adult", "lively"),
    "female-adult-stern": ("female", "adult", "stern"),
    "female-middle-warm": ("female", "middle", "steady"),
    "female-middle-lively": ("female", "middle", "lively"),
    "female-middle-stern": ("female", "middle", "stern"),
    "female-older-kind": ("female", "older", "steady"),
    "female-narrator-warm": ("female", "adult", "steady"),
    "male-narrator-deep": ("male", "adult", "steady"),
    "male-young-steady": ("male", "young", "steady"),
    "male-young-bright": ("male", "young", "lively"),
    "male-young-stern": ("male", "young", "stern"),
    "male-older-gentle": ("male", "older", "steady"),
}
NEW_VOICE_F0 = {
    "female-young-lively": (240, 320),
    "female-young-gentle": (215, 275),
    "female-young-sharp": (205, 265),
    "female-adult-warm": (185, 245),
    "female-adult-lively": (205, 270),
    "female-adult-stern": (170, 225),
    "female-middle-warm": (170, 225),
    "female-middle-lively": (190, 260),
    "female-middle-stern": (155, 210),
    "female-older-kind": (160, 220),
    "female-narrator-warm": (180, 230),
    "male-narrator-deep": (95, 145),
    "male-young-steady": (120, 170),
    "male-young-bright": (130, 180),
    "male-young-stern": (110, 155),
    "male-older-gentle": (90, 140),
}
ORIGINAL_VOICE_IDS = {
    "bouc", "attendant", "italian", "goat-faced-lady", "dubosc", "macqueen", "porter",
    "american-passenger", "narrator", "poirot", "ratchett", "mary-debenham", "arbuthnot",
    "mrs-hubbard", "general", "princess-dragomiroff",
}


class VoiceBankTests(unittest.TestCase):
    def test_real_bank_loads_32_seeds(self) -> None:
        bank = voice_bank.VoiceBank(VOICE_SEEDS)
        voices = bank.list_voices()
        self.assertEqual(len(voices), 32)
        ids = [voice["id"] for voice in voices]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertIn("narrator", ids)
        self.assertEqual(sum(1 for voice in voices if voice["gender"] == "male"), 16)
        self.assertEqual(sum(1 for voice in voices if voice["gender"] == "female"), 16)
        for voice in voices:
            self.assertIn(voice["gender"], {"male", "female", "unknown"})
            self.assertIn(voice["age_band"], {"young", "adult", "middle", "older"})
            self.assertIn(voice["energy"], {"steady", "neutral", "lively", "stern"})
            self.assertGreater(voice["median_f0_hz"], 60)
            self.assertEqual(voice["source"], "studio-mandarin")
            self.assertTrue(voice["description"])
            self.assertEqual(voice["audio_url"], f"/api/voices/{voice['id']}/audio")
            self.assertIsNotNone(voice["wav_path"])
            self.assertTrue(Path(voice["wav_path"]).is_file())

        by_id = {voice["id"]: voice for voice in voices}
        self.assertTrue(ORIGINAL_VOICE_IDS <= set(by_id))
        self.assertEqual(NEW_VOICE_PROFILES.keys(), NEW_VOICE_F0.keys())
        self.assertEqual(len(NEW_VOICE_PROFILES), 16)
        for voice_id, profile in NEW_VOICE_PROFILES.items():
            voice = by_id[voice_id]
            self.assertEqual(
                (voice["gender"], voice["age_band"], voice["energy"]), profile, voice_id
            )
            low, high = NEW_VOICE_F0[voice_id]
            self.assertGreaterEqual(voice["median_f0_hz"], low, voice_id)
            self.assertLessEqual(voice["median_f0_hz"], high, voice_id)
            with wave.open(str(voice["wav_path"]), "rb") as reader:
                self.assertEqual(
                    (reader.getnchannels(), reader.getsampwidth(), reader.getframerate()),
                    (1, 2, 24000),
                    voice_id,
                )
                duration = reader.getnframes() / reader.getframerate()
            self.assertGreaterEqual(duration, 4.5, voice_id)
            self.assertLessEqual(duration, 10.5, voice_id)

        narrator = bank.get_voice("narrator")
        self.assertIsNotNone(narrator)
        self.assertEqual(narrator["gender"], "female")
        self.assertEqual(narrator["energy"], "steady")
        self.assertAlmostEqual(narrator["median_f0_hz"], 192.5, places=1)
        self.assertEqual(bank.narrator_voice()["id"], "narrator")

    def test_custom_voice_add_and_reload(self) -> None:
        root = _temp_dir(self)
        bank_dir = root / "studio-mandarin"
        bank_dir.mkdir()
        (bank_dir / "casting.json").write_bytes((VOICE_SEEDS / "studio-mandarin" / "casting.json").read_bytes())
        bank = voice_bank.VoiceBank(root)
        self.assertEqual(len(bank), 32)

        wav_bytes = _wav_bytes(seconds=1.2, frequency=220.0)
        voice = bank.add_custom_voice("测试声线", wav_bytes, "你好世界", "female", "middle", "lively")
        self.assertTrue(voice["id"].startswith("custom-"))
        self.assertEqual(voice["source"], "custom")
        self.assertEqual(voice["gender"], "female")
        self.assertEqual(voice["age_band"], "middle")
        self.assertEqual(voice["energy"], "lively")
        self.assertAlmostEqual(voice["duration_s"], 1.2, places=2)
        self.assertAlmostEqual(voice["median_f0_hz"], 220.0, delta=25.0)
        wav_path = Path(voice["wav_path"])
        self.assertTrue(wav_path.is_file())
        self.assertTrue(wav_path.with_suffix(".json").is_file())
        self.assertEqual(wav_path.parent, (root / "custom").resolve())

        reloaded = voice_bank.VoiceBank(root)
        self.assertEqual(len(reloaded), 33)
        custom = reloaded.get_voice(voice["id"])
        self.assertIsNotNone(custom)
        self.assertEqual(custom["name"], "测试声线")
        self.assertEqual(custom["ref_text"], "你好世界")
        self.assertEqual(custom["energy"], "lively")

    def test_custom_voice_rejects_invalid_wav(self) -> None:
        root = _temp_dir(self)
        bank = voice_bank.VoiceBank(root)
        with self.assertRaises(ValueError):
            bank.add_custom_voice("坏文件", b"not a wav", "", "male", "adult", "neutral")
        with self.assertRaises(ValueError):
            bank.add_custom_voice("", _wav_bytes(), "", "male", "adult", "neutral")

    def test_direct_bank_directory_resolves_custom_sibling(self) -> None:
        root = _temp_dir(self)
        bank_dir = root / "studio-mandarin"
        bank_dir.mkdir()
        (bank_dir / "casting.json").write_bytes((VOICE_SEEDS / "studio-mandarin" / "casting.json").read_bytes())
        bank = voice_bank.VoiceBank(bank_dir)
        voice = bank.add_custom_voice("旁支声线", _wav_bytes(), "文本", "male", "adult", "stern")
        self.assertEqual(Path(voice["wav_path"]).parent, (root / "custom").resolve())
        self.assertEqual(len(voice_bank.VoiceBank(bank_dir)), 33)


class AutoCastTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bank = voice_bank.VoiceBank(VOICE_SEEDS)

    def _pitch_hint(self, f0: float) -> str:
        if f0 < 110:
            return "low"
        if f0 < 150:
            return "medium_low"
        if f0 < 190:
            return "medium"
        if f0 < 240:
            return "medium_high"
        return "high"

    def _manifest(self, roles: dict[str, dict], chapter_roles: list[list[str]]) -> dict:
        chapters = []
        unit_index = 0
        for chapter_index, role_ids in enumerate(chapter_roles, start=1):
            units = []
            for role_id in role_ids:
                unit_index += 1
                units.append(
                    {
                        "key": f"u-{unit_index:04d}",
                        "kind": "dialogue",
                        "speaker": role_id,
                        "role_name": roles[role_id]["name"],
                        "text": "测试对白。",
                        "spoken_text": "测试对白。",
                    }
                )
                unit_index += 1
                units.append(
                    {
                        "key": f"u-{unit_index:04d}",
                        "kind": "narration",
                        "speaker": "narrator",
                        "role_name": "旁白",
                        "text": "测试旁白。",
                        "spoken_text": "测试旁白。",
                    }
                )
            chapters.append({"id": f"ch-{chapter_index:03d}", "index": chapter_index, "part": "", "title": f"第{chapter_index}章", "units": units})
        return {"schema": "studio-manifest/1", "book": {"title": "测试"}, "mode": "multi_role", "roles": roles, "chapters": chapters}

    def _all_role_manifest(self) -> dict:
        seeds = [voice for voice in self.bank.list_voices() if voice["id"] != "narrator"]
        roles = {}
        for index, voice in enumerate(seeds):
            role_id = f"role-{index:03d}"
            roles[role_id] = {
                "id": role_id,
                "name": f"角色{index:02d}",
                "aliases": [],
                "gender": voice["gender"],
                "age_band": voice["age_band"],
                "energy": voice["energy"],
                "pitch_hint": self._pitch_hint(voice["median_f0_hz"]),
                "rationale": "测试",
            }
        role_ids = list(roles)
        return self._manifest(roles, [role_ids[:8], role_ids[0:1] + role_ids[8:], role_ids])

    def test_auto_cast_zero_collisions_and_profile_match(self) -> None:
        manifest = self._all_role_manifest()
        casting = auto_caster.auto_cast(manifest, self.bank)
        roles = manifest["roles"]
        assignments = casting["assignments"]

        self.assertEqual(len(casting["roles"]), 31)
        self.assertEqual(casting["collisions"]["same_chapter"], 0)
        self.assertEqual(casting["collisions"]["adjacent_dialogue"], 0)
        self.assertEqual(assignments["narrator"], "narrator")
        self.assertNotIn("narrator", {assignments[role_id] for role_id in roles})

        for role_id, profile in roles.items():
            voice = casting["voices"][assignments[role_id]]
            self.assertEqual(voice["gender"], profile["gender"])
            self.assertEqual(voice["energy"], profile["energy"])
            self.assertEqual(voice["age_band"], profile["age_band"])

        third_chapter = [unit["speaker"] for unit in manifest["chapters"][2]["units"] if unit["kind"] == "dialogue"]
        self.assertEqual(len({assignments[speaker] for speaker in third_chapter}), 31)
        self.assertGreater(casting["f0_spread"]["co_occurring"]["mean_hz"], 0.0)
        self.assertGreaterEqual(casting["f0_spread"]["co_occurring"]["min_hz"], 0.0)
        counts = [entry["unit_count"] for entry in casting["cast"]]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertEqual(casting["schema"], "studio-casting/1")
        self.assertEqual(casting["warnings"], [])

    def test_auto_cast_multi_gender_bank_zero_collisions(self) -> None:
        seeds = [voice for voice in self.bank.list_voices() if voice["id"] != "narrator"]
        female = [voice for voice in seeds if voice["gender"] == "female"]
        male = [voice for voice in seeds if voice["gender"] == "male"]
        self.assertEqual((len(female), len(male)), (15, 16))

        roles = {}
        for index, voice in enumerate(female + male):
            role_id = f"gender-{index:02d}"
            roles[role_id] = {
                "id": role_id,
                "name": f"角色{index:02d}",
                "aliases": [],
                "gender": voice["gender"],
                "age_band": voice["age_band"],
                "energy": voice["energy"],
                "pitch_hint": self._pitch_hint(voice["median_f0_hz"]),
                "rationale": "测试",
            }
        role_ids = list(roles)
        manifest = self._manifest(roles, [role_ids[:15], role_ids[15:], role_ids])
        casting = auto_caster.auto_cast(manifest, self.bank)
        assignments = casting["assignments"]

        self.assertEqual(casting["collisions"]["same_chapter"], 0)
        self.assertEqual(casting["collisions"]["adjacent_dialogue"], 0)
        self.assertEqual(casting["warnings"], [])
        self.assertEqual(assignments["narrator"], "narrator")
        self.assertNotIn("narrator", {assignments[role_id] for role_id in roles})
        for role_id, profile in roles.items():
            voice = casting["voices"][assignments[role_id]]
            self.assertEqual(voice["gender"], profile["gender"], role_id)
            self.assertEqual(voice["energy"], profile["energy"], role_id)
            self.assertEqual(voice["age_band"], profile["age_band"], role_id)
        third_chapter = [
            unit["speaker"] for unit in manifest["chapters"][2]["units"] if unit["kind"] == "dialogue"
        ]
        self.assertEqual(len({assignments[speaker] for speaker in third_chapter}), 31)

    def test_find_collisions_detects_bad_assignment(self) -> None:
        manifest = self._manifest(
            {"role-a": {"id": "role-a", "name": "甲"}, "role-b": {"id": "role-b", "name": "乙"}},
            [["role-a", "role-b"]],
        )
        adjacent_manifest = {
            "chapters": [
                {
                    "id": "ch-001",
                    "units": [
                        {"key": "u-0001", "kind": "dialogue", "speaker": "role-a"},
                        {"key": "u-0002", "kind": "dialogue", "speaker": "role-b"},
                    ],
                }
            ]
        }
        collisions = auto_caster.find_collisions(adjacent_manifest, {"role-a": "voice-1", "role-b": "voice-1"})
        self.assertEqual(collisions["same_chapter"], 1)
        self.assertEqual(collisions["adjacent_dialogue"], 1)
        clean = auto_caster.find_collisions(manifest, {"role-a": "voice-1", "role-b": "voice-2"})
        self.assertEqual(clean["same_chapter"], 0)
        self.assertEqual(clean["adjacent_dialogue"], 0)

    def test_override_and_narrator_selection(self) -> None:
        manifest = self._all_role_manifest()
        role_ids = list(manifest["roles"])
        casting = auto_caster.auto_cast(manifest, self.bank, overrides={role_ids[0]: "poirot"})
        self.assertEqual(casting["assignments"][role_ids[0]], "poirot")
        self.assertEqual(casting["collisions"]["same_chapter"], 0)
        self.assertEqual(casting["collisions"]["adjacent_dialogue"], 0)

        small = self._manifest(
            {"role-a": {"id": "role-a", "name": "甲"}, "role-b": {"id": "role-b", "name": "乙"}},
            [["role-a", "role-b"]],
        )
        narrator_cast = auto_caster.auto_cast(small, self.bank, narrator_voice_id="bouc")
        self.assertEqual(narrator_cast["narrator"]["voice_id"], "bouc")
        self.assertNotIn("bouc", {narrator_cast["assignments"][role_id] for role_id in ("role-a", "role-b")})
        self.assertEqual(narrator_cast["collisions"]["same_chapter"], 0)

    def test_invalid_overrides_and_empty_bank(self) -> None:
        manifest = self._all_role_manifest()
        role_ids = list(manifest["roles"])
        with self.assertRaises(ValueError):
            auto_caster.auto_cast(manifest, self.bank, overrides={"missing-role": "poirot"})
        with self.assertRaises(ValueError):
            auto_caster.auto_cast(manifest, self.bank, overrides={role_ids[0]: "missing-voice"})
        with self.assertRaises(ValueError):
            auto_caster.auto_cast(manifest, self.bank, overrides={role_ids[0]: "narrator"})
        with self.assertRaises(ValueError):
            auto_caster.auto_cast(manifest, self.bank, narrator_voice_id="missing-voice")
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(ValueError):
                auto_caster.auto_cast(manifest, voice_bank.VoiceBank(Path(empty)))

    def test_single_narrator_manifest_casts_narrator_only(self) -> None:
        book = _book(["他只说了一句话。"])
        manifest = script_director.direct_book(book, ["ch-001"], "single_narrator", None)
        casting = auto_caster.auto_cast(manifest, self.bank)
        self.assertEqual(casting["roles"], {})
        self.assertEqual(casting["narrator"]["voice_id"], "narrator")
        self.assertEqual(casting["collisions"]["same_chapter"], 0)
        self.assertEqual(casting["collisions"]["adjacent_dialogue"], 0)


class SourceHygieneTests(unittest.TestCase):
    def test_studio_sources_have_no_secrets_paths_or_corporate_urls(self) -> None:
        owned = (
            "__init__.py",
            "epub_cleaner.py",
            "llm_client.py",
            "script_director.py",
            "voice_bank.py",
            "auto_caster.py",
        )
        sources = [REPO / "studio" / name for name in owned]
        self.assertTrue(all(path.is_file() for path in sources))
        personal_paths = ["C:" + "\\Users\\", "D:" + "\\Codes\\", "C:" + "/Users/"]
        for path in sources:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("http://", text, path.name)
            self.assertNotIn("https://", text, path.name)
            for marker in personal_paths:
                self.assertNotIn(marker, text, path.name)
            self.assertIsNone(re.search("s" + r"k-[A-Za-z0-9]{8,}", text), path.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
