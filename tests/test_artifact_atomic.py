"""test_artifact_atomic.py — 文章 JSON/头图的落盘与重试身份。"""

import json
from pathlib import Path

import mcttk.news.scraper as scraper


def _article(url="https://example.com/a", text="Hello"):
    return {
        "title": "Title",
        "release_date": "2026-01-01T00:00:00Z",
        "url": url,
        "blocks": [{
            "id": "b0001", "type": "p", "source_text": text,
            "translated_text": "", "meta": {},
        }],
    }


class TestSaveArticleJson:
    def test_same_article_reuses_stem_on_retry(self, tmp_path):
        first = scraper.save_article_json(_article(text="first"), save_dir=str(tmp_path))
        second = scraper.save_article_json(_article(text="second"), save_dir=str(tmp_path))

        assert first == second
        assert len(list(tmp_path.glob("news_*.json"))) == 1
        assert scraper._same_article_url(second, "https://example.com/a")
        saved = json.loads(Path(second).read_text(encoding="utf-8"))
        assert saved["blocks"][0]["source_text"] == "second"

    def test_different_article_gets_suffix(self, tmp_path):
        first = scraper.save_article_json(_article(url="https://example.com/a"),
                                          save_dir=str(tmp_path))
        second = scraper.save_article_json(_article(url="https://example.com/b"),
                                           save_dir=str(tmp_path))

        assert first != second
        assert second.endswith("_2.json")


class TestHeaderImageAtomic:
    def test_interrupted_download_leaves_no_partial_file(self, tmp_path, monkeypatch):
        class PartialResponse:
            def __init__(self):
                self.closed = False

            def raise_for_status(self):
                return None

            def iter_content(self, chunk_size=8192):
                yield b"partial"
                raise OSError("connection reset")

            def close(self):
                self.closed = True

        response = PartialResponse()
        monkeypatch.setattr(scraper.requests, "get", lambda *a, **k: response)
        config = {
            "http": {
                "timeout": 5,
                "verify_ssl": True,
                "user_agent": "test-agent",
                "accept": "image/*",
                "proxies": {},
            },
            "retry": {"download": {"max_retries": 0}},
        }
        save_path = tmp_path / "news_x.jpg"

        assert scraper.download_header_image("https://example.com/a.jpg", str(save_path),
                                             config=config) is False

        assert not save_path.exists()
        assert not list(tmp_path.glob(".header-*.tmp"))
        assert response.closed is True
