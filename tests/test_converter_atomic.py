"""test_converter_atomic.py — 转换产物原子落盘（避免半截 .txt 被补发）"""
import os

import pytest

import mcttk.news.converter as converter
from mcttk.news.converter.files import _save


class TestWriteAtomic:
    def test_overwrites_content(self, tmp_path):
        path = tmp_path / "news_x.txt"
        path.write_text("旧内容", encoding="utf-8")

        converter._write_atomic(str(path), "新内容")

        assert path.read_text(encoding="utf-8") == "新内容"
        assert not list(tmp_path.glob(".*.tmp"))

    def test_failed_replace_keeps_old_content(self, tmp_path, monkeypatch):
        path = tmp_path / "news_x.txt"
        path.write_text("旧内容", encoding="utf-8")

        def boom(src, dst):
            raise OSError("replace failed")

        monkeypatch.setattr("mcttk.news.converter.files.os.replace", boom)

        with pytest.raises(OSError):
            converter._write_atomic(str(path), "新内容")

        assert path.read_text(encoding="utf-8") == "旧内容", "写入失败不能留下半截正文"
        assert not list(tmp_path.glob(".*.tmp")), "失败后不能留下临时文件"

    def test_cli_save_uses_atomic_write(self, tmp_path, monkeypatch):
        path = tmp_path / "out.txt"
        path.write_text("旧内容", encoding="utf-8")

        def boom(src, dst):
            raise OSError("replace failed")

        monkeypatch.setattr("mcttk.news.converter.files.os.replace", boom)
        with pytest.raises(OSError):
            _save("新内容", str(path))

        assert path.read_text(encoding="utf-8") == "旧内容"

    @pytest.mark.skipif(os.name != "posix", reason="NAME_MAX 是 POSIX 文件系统的限制")
    def test_long_output_basename_is_supported(self, tmp_path):
        path = tmp_path / ("n" * 246 + ".txt")  # 250 字节，已是合法文件名

        _save("内容", str(path))

        assert path.read_text(encoding="utf-8") == "内容"


class TestMarkdownFailure:
    def test_markdown_failure_keeps_complete_bbcode(self, tmp_path, monkeypatch):
        json_path = tmp_path / "news_x.json"
        json_path.write_text(
            '{"title":"Hello","translated_title":"你好","blocks":'
            '[{"type":"p","source_text":"Hello","translated_text":"你好"}]}',
            encoding="utf-8",
        )

        def boom(self, data):
            raise RuntimeError("markdown render failed")

        monkeypatch.setattr(
            "mcttk.news.converter.core.J2MMConverter.convert_to_markdown", boom
        )

        bbcode_path, md_path = converter.convert_json_file(
            str(json_path), output_prefix=str(tmp_path / "news_x")
        )

        assert bbcode_path.endswith(".txt")
        assert (tmp_path / "news_x.txt").is_file()
        assert md_path is None
        assert not (tmp_path / "news_x.md").exists()
