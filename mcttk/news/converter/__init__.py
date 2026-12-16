"""mcttk/news/converter — 已翻译 JSON 到 BBCode / Markdown / B站专栏产物。"""

from mcttk.news.converter.cli import main
from mcttk.news.converter.core import J2MMConverter, _detect_article_type
from mcttk.news.converter.files import (
    _write_atomic,
    convert_bili_html_file,
    convert_bili_opus_file,
    convert_json_file,
)
from mcttk.news.converter.helpers import (
    _bbcode_lead_summary,
    _bbcode_to_html,
    _bbcode_to_opus,
    _blocks_dropping_originals,
    _fit_body_limit,
    _heading_level,
    _lead_summary,
    _module_platform,
    _module_text,
    _original_block_indexes,
    _parse_date,
    _protected_indexes,
    _strip_hidden_bbcode,
)
from mcttk.news.converter.markup import (
    _bbcode_list_to_markdown,
    _bbcode_to_markdown,
    _convert_lists,
    _convert_quotes,
    _find_tag_block,
    _md_images_to_bbcode,
    _md_links_to_bbcode,
    _quote_to_markdown,
)
from mcttk.news.converter.renderers import BBCodeRenderer, MarkdownRenderer

__all__ = [
    "BBCodeRenderer",
    "J2MMConverter",
    "MarkdownRenderer",
    "_bbcode_lead_summary",
    "_bbcode_list_to_markdown",
    "_bbcode_to_html",
    "_bbcode_to_markdown",
    "_bbcode_to_opus",
    "_blocks_dropping_originals",
    "_convert_lists",
    "_convert_quotes",
    "_detect_article_type",
    "_find_tag_block",
    "_fit_body_limit",
    "_heading_level",
    "_lead_summary",
    "_md_images_to_bbcode",
    "_md_links_to_bbcode",
    "_module_platform",
    "_module_text",
    "_original_block_indexes",
    "_parse_date",
    "_protected_indexes",
    "_quote_to_markdown",
    "_strip_hidden_bbcode",
    "_write_atomic",
    "convert_bili_html_file",
    "convert_bili_opus_file",
    "convert_json_file",
    "main",
]

