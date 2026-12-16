"""mcttk/news/converter/files.py — JSON 输入与 BBCode/Markdown/专栏产物落盘。"""

import contextlib
import json
import os
import tempfile
from pathlib import Path

from mcttk.core.log_setup import log_debug, log_info, log_warning
from mcttk.news.converter.core import J2MMConverter


def _write_atomic(path: str, content: str) -> None:
    """先写同目录临时文件再 os.replace：写到一半被打断也不留半截产物。

    发布链路把「有 .txt + 同名 .json」当作可发布，直接 open(..., 'w') 截断重写时
    进程被打断会留下半截 .txt，补发时就会把截断的正文发出去。
    """
    directory = os.path.dirname(os.path.abspath(path))
    # 前缀必须是短的固定值：把完整目标文件名塞进临时文件名前缀，会在 NAME_MAX=255
    # 的文件系统上把合法的长输出文件名挤出 ENAMETOOLONG
    fd, tmp_path = tempfile.mkstemp(prefix=".mcttk-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)
        raise


def convert_json_file(json_path: str, output_prefix: str = None, modules_config: dict = None) -> tuple:
    """
    将单个 JSON 文件转换为 BBCode (.txt) 和 Markdown (.md)

    Returns:
        (bbcode_path, markdown_path) 元组
    """
    with open(json_path, encoding='utf-8') as f:
        data = json.load(f)

    conv = J2MMConverter(modules_config)
    stem = output_prefix or Path(json_path).stem
    blocks = data.get("blocks") or []

    bbcode_content = conv.convert_to_bbcode(data)
    # 先把两种格式都生成出来：Markdown 是派生产物，转换失败不该让已完成的
    # BBCode/JSON 变成「半成品」被补发队列在下一轮重复发布。
    try:
        md_content = conv.convert_to_markdown(data)
    except Exception:  # noqa: BLE001 - Markdown 渲染失败只降级，不影响 BBCode 发布
        log_warning("[转换] Markdown 渲染失败，跳过 .md 产物: %s", json_path, exc_info=True)
        md_content = None
    bbcode_path = f'{stem}.txt'
    _write_atomic(bbcode_path, bbcode_content)
    log_debug("[转换] BBCode: %s（%d 块 → %d 字符）", bbcode_path, len(blocks), len(bbcode_content))

    md_path = f'{stem}.md'
    if md_content is not None:
        try:
            _write_atomic(md_path, md_content)
        except OSError:
            log_warning("[转换] Markdown 写入失败，保留 BBCode，跳过 .md: %s",
                        md_path, exc_info=True)
            md_path = None
        else:
            log_debug("[转换] Markdown: %s（%d 字符）", md_path, len(md_content))
    else:
        md_path = None

    return bbcode_path, md_path


def convert_bili_html_file(json_path: str, output_prefix: str = None, modules_config: dict = None,
                           max_body_chars: int | None = None,
                           keep_bilingual_headings=None) -> str:
    """
    将单个 JSON 文件转换为 B站专栏 HTML (.html)

    与 convert_json_file 分开而不是合并成多返回值：后者的 (bbcode_path, md_path)
    会被 main 解包后继续往下传，改签名会波及调用方与测试，收益不足以抵消风险。

    `max_body_chars` 缺省用 B站 的硬上限（`bili.MAX_BODY_CHARS`），超限时丢英文原文；
    `keep_bilingual_headings` 是免裁小节的标题关键词（缺省用 `bili.KEEP_BILINGUAL_HEADINGS`）。

    Returns:
        html_path
    """
    with open(json_path, encoding='utf-8') as f:
        data = json.load(f)

    conv = J2MMConverter(modules_config, max_body_chars, keep_bilingual_headings)
    stem = output_prefix or Path(json_path).stem
    content = conv.convert_to_bili_html(data)
    html_path = f'{stem}.html'
    _write_atomic(html_path, content)
    log_debug("[转换] 专栏 HTML: %s（%d 块 → %d 字符）", html_path, len(data.get("blocks") or []), len(content))

    return html_path


def convert_bili_opus_file(json_path: str, output_prefix: str = None, modules_config: dict = None,
                           max_body_chars: int | None = None,
                           keep_bilingual_headings=None) -> str:
    """
    将单个 JSON 文件转换为 eva3 段落产物 (.opus.json)

    产物是派生物，结构固定为 {"paragraphs": [...]}，发帖阶段直接塞进 opus.content。
    与 .html 分开两个文件而不是二选一覆盖：两种 renderer 切换时不必重跑转换。
    `max_body_chars` 缺省用 B站 的硬上限（`bili.MAX_BODY_CHARS`），超限时丢英文原文；
    `keep_bilingual_headings` 是免裁小节的标题关键词（缺省用 `bili.KEEP_BILINGUAL_HEADINGS`）。

    Returns:
        opus_path
    """
    with open(json_path, encoding='utf-8') as f:
        data = json.load(f)

    conv = J2MMConverter(modules_config, max_body_chars, keep_bilingual_headings)
    stem = output_prefix or Path(json_path).stem
    paragraphs = conv.convert_to_bili_opus(data)
    opus_path = f'{stem}.opus.json'
    _write_atomic(opus_path, json.dumps({"paragraphs": paragraphs}, ensure_ascii=False, indent=1))
    log_debug("[转换] 段模型: %s（%d 块 → %d 段）", opus_path, len(data.get("blocks") or []), len(paragraphs))

    return opus_path


# ── CLI 入口 ─────────────────────────────────────────

def _load_json(path):
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def _load_modules(path):
    if path and Path(path).exists():
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    return None


def _save(content, path):
    _write_atomic(path, content)
    log_info(f'[OK] {path}')
