"""test_article_quality.py — 空正文与全文翻译失败不再当成成功文章。"""

from bs4 import BeautifulSoup

import mcttk.news.feedback as feedback
import mcttk.news.scraper as scraper
from mcttk.news.parser import extract_blocks_in_order
from mcttk.news.translator import all_translatable_blocks_failed


class _Response:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


def _config():
    return {
        "http": {
            "timeout": 5,
            "verify_ssl": True,
            "user_agent": "test-agent",
            "accept": "text/html",
            "proxies": {},
        },
        "prompts": {
            "translate_title_system": "translate title",
            "summarize_system": "summary",
        },
        "summary": {"enabled": False},
    }


class TestParseArticlePage:
    def test_page_without_body_blocks_is_failure(self, monkeypatch):
        monkeypatch.setattr(
            scraper.requests, "get",
            lambda *a, **k: _Response("<html><body><h1>改版页</h1></body></html>"),
        )

        assert scraper.parse_article_page("https://example.com/a", config=_config()) is None

    def test_page_without_title_is_failure(self, monkeypatch):
        monkeypatch.setattr(
            scraper.requests, "get",
            lambda *a, **k: _Response('<div class="article-text"><p>正文</p></div>'),
        )

        assert scraper.parse_article_page("https://example.com/a", config=_config()) is None

    def test_page_with_title_and_body_parses(self, monkeypatch):
        monkeypatch.setattr(
            scraper.requests, "get",
            lambda *a, **k: _Response(
                '<h1>标题</h1><div class="article-text"><p>正文</p></div>'
            ),
        )

        result = scraper.parse_article_page("https://example.com/a", config=_config())

        assert result is not None
        assert result["title"] == "标题"
        assert result["blocks"]


class TestUnsafeLinks:
    def test_javascript_link_degrades_to_text(self):
        soup = BeautifulSoup(
            '<p><a href="javascript://github.com/jiubook/MCTTK">点我</a></p>',
            "html.parser",
        )
        blocks = []
        extract_blocks_in_order(soup, blocks)

        assert blocks[0]["source_text"] == "点我"
        assert "javascript" not in blocks[0]["source_text"]

    def test_http_link_is_kept(self):
        soup = BeautifulSoup('<p><a href="https://example.com/a">链接</a></p>', "html.parser")
        blocks = []
        extract_blocks_in_order(soup, blocks)

        assert blocks[0]["source_text"] == "[链接](https://example.com/a)"

    def test_standalone_img_falls_back_to_data_src(self):
        soup = BeautifulSoup('<img data-src="https://img.example/a.png" alt="x">', "html.parser")
        blocks = []
        extract_blocks_in_order(soup, blocks)

        assert blocks[0]["meta"]["src"] == "https://img.example/a.png"


class TestContainerDedup:
    def test_same_text_with_different_links_is_not_deduplicated(self, monkeypatch):
        html = (
            '<h1>标题</h1>'
            '<div class="article-section"><p><a href="/first">Download</a></p></div>'
            '<div class="article-section"><p><a href="/second">Download</a></p></div>'
        )
        monkeypatch.setattr(scraper.requests, "get", lambda *a, **k: _Response(html))

        result = scraper.parse_article_page("https://example.com/a", config=_config())

        assert result is not None
        texts = "\n".join(block["source_text"] for block in result["blocks"])
        assert "/first" in texts and "/second" in texts


class TestFullTranslationFailure:
    def test_helper_detects_all_blocks_failed(self):
        blocks = [
            {"type": "p", "source_text": "Hello", "translated_text": ""},
            {"type": "p", "source_text": "World", "translated_text": "  "},
        ]
        assert all_translatable_blocks_failed(blocks) is True

    def test_helper_accepts_partial_translation(self):
        blocks = [
            {"type": "p", "source_text": "Hello", "translated_text": ""},
            {"type": "p", "source_text": "World", "translated_text": "世界"},
        ]
        assert all_translatable_blocks_failed(blocks) is False

    def test_helper_ignores_non_text_article(self):
        blocks = [{"type": "img", "source_text": "", "translated_text": "", "meta": {}}]
        assert all_translatable_blocks_failed(blocks) is False

    def test_process_article_returns_none_when_all_blocks_untranslated(self, monkeypatch):
        article = {
            "title": "Hello",
            "release_date": "",
            "header_image_url": "",
            "blocks": [{"type": "p", "source_text": "Hello", "translated_text": "", "meta": {}}],
        }
        monkeypatch.setattr(scraper, "parse_article_page", lambda *a, **k: article)
        monkeypatch.setattr(scraper, "translate_text", lambda *a, **k: "标题")
        monkeypatch.setattr(scraper, "translate_blocks", lambda *a, **k: None)

        assert scraper.process_article(
            {"url": "https://example.com/a", "title": "Hello"}, config=_config()
        ) is None

    def test_process_feedback_news_rejects_empty_content(self, monkeypatch):
        class FakeScraper:
            def __init__(self, config):
                self.config = config

            def fetch_article_content(self, url):
                return {"title": "", "content": "", "posted_date": ""}

        monkeypatch.setattr(feedback, "FeedbackScraper", FakeScraper)
        config = _config()
        config["feedback_site"] = {"base_url": "https://feedback.example"}

        assert feedback.process_feedback_news(
            {"url": "https://feedback.example/a", "title": "feedback"}, config
        ) is None

    def test_process_feedback_news_rejects_full_translation_failure(self, monkeypatch):
        class FakeScraper:
            def __init__(self, config):
                self.config = config

            def fetch_article_content(self, url):
                return {"title": "Hello", "content": "<p>Hello</p>", "posted_date": ""}

        monkeypatch.setattr(feedback, "FeedbackScraper", FakeScraper)
        monkeypatch.setattr(feedback, "translate_text", lambda *a, **k: "标题")
        monkeypatch.setattr(
            feedback, "convert_feedback_html_to_blocks",
            lambda *a, **k: [{"type": "p", "source_text": "Hello", "translated_text": "", "meta": {}}],
        )
        monkeypatch.setattr(feedback, "translate_blocks", lambda *a, **k: None)
        config = _config()
        config["feedback_site"] = {"base_url": "https://feedback.example"}

        assert feedback.process_feedback_news(
            {"url": "https://feedback.example/a", "title": "feedback"}, config
        ) is None

    def test_process_article_preserves_manifest_source(self, monkeypatch):
        article = {
            "title": "Snapshot",
            "release_date": "",
            "header_image_url": "",
            "blocks": [{"type": "p", "source_text": "Hi", "translated_text": "", "meta": {}}],
        }
        monkeypatch.setattr(scraper, "parse_article_page", lambda *a, **k: article)
        monkeypatch.setattr(scraper, "translate_text", lambda *a, **k: "标题")

        def fake_translate_blocks(blocks, **kwargs):
            for block in blocks:
                block["translated_text"] = "你好"

        monkeypatch.setattr(scraper, "translate_blocks", fake_translate_blocks)
        monkeypatch.setattr(scraper, "summarize_translated", lambda *a, **k: "摘要")

        data = scraper.process_article(
            {"url": "https://example.com/a", "title": "Snapshot", "_source": "version_manifest"},
            config=_config(),
        )

        assert data["source"] == "version_manifest"
