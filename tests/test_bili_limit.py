"""test_bili_limit.py — 专栏正文字数上限与「从文末整块丢英文原文」

背景：B站 专栏正文有 100000 字硬上限。一篇 Minecraft Java 正式版更新日志做双语对照后
是 150713 字，整篇发不出去。压缩顺序是固定的：
  1. 同一个地址在译文、原文各只出现一次（见 test_bili_opus.TestBilingualLinkPolicy）；
  2. 仍然超限就从**文末**开始**整块**丢英文原文，只保留译文。
这里钉住第 2 条：丢的是整块（不会从一段中间开始没有英文）、从下往上（开头留双语更能
看懂）、只丢到刚好够为止（能留一段就留一段），并且永远不截断译文本身。
"""
import json
import unittest.mock

from bili import MAX_BODY_CHARS
from bili.html import html_char_count
from bili.opus import opus_char_count
from converter import (
    J2MMConverter,
    _original_block_indexes,
    convert_bili_opus_file,
)


def _block(btype, src, tr, meta=None):
    return {"type": btype, "source_text": src, "translated_text": tr, "meta": meta or {}}


def _data(blocks):
    """只有标题 + 正文的最小文章：没有模块与元信息，字数只由下面几段决定。"""
    return {"title": "Release 26.4", "translated_title": "26.4 正式版", "blocks": blocks}


def _bilingual_pairs(count):
    """count 段双语块：原文 `EN 0i`、译文 `中 0i`，两半长度不同但都可预测。"""
    return [
        _block("p", f"EN {index:02d}", f"中 {index:02d}")
        for index in range(count)
    ]


def _words(paragraph):
    out = []
    for node in paragraph["text"]["nodes"]:
        out.append(node["link"]["show_text"] if node["node_type"] == 4 else node["word"]["words"])
    return "".join(out)


def _english(paragraphs):
    return [text for text in map(_words, paragraphs) if text.startswith("EN ")]


def _chinese(paragraphs):
    return [text for text in map(_words, paragraphs) if text.startswith("中 ")]


class TestOriginalBlockIndexes:
    def test_code_and_image_blocks_are_not_originals(self):
        """代码块的 source_text 就是正文本身，图片没有文字：都不该被当原文丢掉。"""
        blocks = [
            _block("pre", "load()", ""),
            _block("img", "", "", {"src": "https://x.com/a.png"}),
            _block("p", "Hello", "你好"),
        ]
        assert _original_block_indexes(blocks) == [2]

    def test_identical_text_is_not_an_original(self):
        assert _original_block_indexes([_block("p", "Same", "Same")]) == []

    def test_missing_translation_is_not_an_original(self):
        assert _original_block_indexes([_block("p", "Only source", "")]) == []


class TestFitBodyLimit:
    def _convert(self, blocks, limit):
        return J2MMConverter(bili_max_body_chars=limit).convert_to_bili_opus(_data(blocks))

    def test_default_limit_is_platform_cap(self):
        assert J2MMConverter().bili_max_body_chars == MAX_BODY_CHARS

    def test_zero_means_unlimited(self):
        blocks = _bilingual_pairs(6)
        assert self._convert(blocks, 0) == self._convert(blocks, 10**9)

    def test_within_limit_keeps_everything(self):
        blocks = _bilingual_pairs(4)
        full = self._convert(blocks, 0)
        # 正好等于上限不算超
        assert self._convert(blocks, opus_char_count(full)) == full

    def test_drops_english_from_the_tail(self):
        blocks = _bilingual_pairs(6)
        full = self._convert(blocks, 0)
        english_full = _english(full)
        # 丢一段原文能省的字数（正文一行 + 段间换行）；要求多省一个字，就必须丢两段
        one_source = len(english_full[-1]) + 1
        limit = opus_char_count(full) - one_source - 1

        trimmed = self._convert(blocks, limit)

        english = _english(trimmed)
        assert opus_char_count(trimmed) <= limit
        assert english == english_full[: len(english)], "留下的必须是前面几段（从文末丢）"
        assert len(english) == len(english_full) - 2, "只丢到刚好够为止"

    def test_chinese_never_dropped(self):
        blocks = _bilingual_pairs(6)
        full = self._convert(blocks, 0)
        trimmed = self._convert(blocks, opus_char_count(full) - 7)
        assert _chinese(trimmed) == _chinese(full)

    def test_dropped_paragraphs_are_whole(self):
        """不能在段中间开始没有英文：末段是完整译文，不留半句英文。"""
        blocks = _bilingual_pairs(6)
        full = self._convert(blocks, 0)
        trimmed = self._convert(blocks, opus_char_count(full) - 7)
        assert _words(trimmed[-1]) == _chinese(full)[-1]
        assert "EN" not in _words(trimmed[-1])

    def test_everything_dropped_when_still_over(self):
        """只剩译文也超限时把能丢的都丢完，不截断译文（该精简文章的是作者）。"""
        blocks = _bilingual_pairs(4)
        with unittest.mock.patch("converter.log_warning") as warning:
            trimmed = self._convert(blocks, 10)
        assert _english(trimmed) == []
        assert len(_chinese(trimmed)) == 4
        assert warning.called

    def test_no_original_keeps_article(self):
        """不是双语的文章超限时原样返回，不截断译文。"""
        blocks = [_block("p", "", f"中 {index:02d}") for index in range(4)]
        with unittest.mock.patch("converter.log_warning") as warning:
            paragraphs = self._convert(blocks, 10)
        assert len(_chinese(paragraphs)) == 4
        assert warning.called

    def test_html_artifact_also_trimmed(self):
        """两套产物同一口径：老接口的 HTML 正文也不能超限。"""
        blocks = _bilingual_pairs(6)
        full = J2MMConverter(bili_max_body_chars=0).convert_to_bili_html(_data(blocks))
        trimmed = J2MMConverter(
            bili_max_body_chars=html_char_count(full) - 40
        ).convert_to_bili_html(_data(blocks))
        assert html_char_count(trimmed) <= html_char_count(full) - 40
        assert trimmed.count("EN ") < full.count("EN "), "英文原文要丢"
        assert trimmed.count("中 ") == full.count("中 "), "译文一段都不能少"


class TestLimitsThroughFileEntry:
    def test_written_artifact_already_trimmed(self, tmp_path):
        """裁剪发生在转换阶段：产物落盘时就已经在下限以内，发帖阶段不再二次处理。"""
        json_path = tmp_path / "news_x.json"
        json_path.write_text(json.dumps(_data(_bilingual_pairs(6)), ensure_ascii=False),
                             encoding="utf-8")
        with unittest.mock.patch("converter.log_debug"):
            convert_bili_opus_file(
                str(json_path), output_prefix=str(tmp_path / "news_x"), max_body_chars=60,
            )
        artifact = json.loads((tmp_path / "news_x.opus.json").read_text(encoding="utf-8"))
        paragraphs = artifact["paragraphs"]
        assert opus_char_count(paragraphs) <= 60
        assert _chinese(paragraphs), "译文不能一起丢掉"
