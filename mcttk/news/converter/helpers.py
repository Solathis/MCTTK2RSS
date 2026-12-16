"""mcttk/news/converter/helpers.py — 渲染器与转换器共用的无状态辅助函数。"""

import re
from collections.abc import Callable
from datetime import datetime

from mcttk.core.log_setup import log_debug, log_info, log_warning
from mcttk.news.converter.markup import _bbcode_to_markdown
from mcttk.publish.bili.html import markdown_to_html
from mcttk.publish.bili.opus import OpusDocument, markdown_to_paragraphs

_PLATFORMS = ("all", "mcbbs", "bilibili")


def _parse_date(date_str: str) -> str:
    if not date_str:
        return date_str
    from datetime import timedelta, timezone
    TZ_CN = timezone(timedelta(hours=8))
    try:
        dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
        dt = dt.astimezone(TZ_CN)
        return f"{dt.year}/{dt.month}/{dt.day} {dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}"
    except Exception:  # noqa: BLE001
        log_debug("_parse_date: fromisoformat 失败，尝试下一格式", exc_info=True)
    try:
        dt = datetime.strptime(date_str.strip(), "%d %B %Y")
        return f"{dt.year}/{dt.month}/{dt.day} 00:00:00"
    except Exception:  # noqa: BLE001
        log_debug("_parse_date: strptime %%d %%B %%Y 失败，尝试下一格式", exc_info=True)
    try:
        dt = datetime.strptime(date_str.strip(), "%B %d, %Y")
        return f"{dt.year}/{dt.month}/{dt.day} 00:00:00"
    except Exception:  # noqa: BLE001
        log_debug("_parse_date: 所有格式均失败，原样返回 %r", date_str, exc_info=True)
    return date_str



def _module_platform(module: dict) -> str:
    """模块适用的发布平台：all / mcbbs / bilibili。

    缺省视为 mcbbs——仓库里已有的模板都是 MCBBS 版面（表格、彩色、站内图标），
    默认放给专栏会带出「本帖来自www.mcbbs.co」这类内容；要两边共用得显式写 "all"。
    """
    value = str(module.get('platform') or '').strip().lower()
    return value if value in _PLATFORMS else 'mcbbs'


def _module_text(module: dict) -> str:
    """取模块正文喂给专栏渲染器。

    老配置里模块可能只写 `content`、只写 `bbcode_content`，或两者都写；专栏这两条路径
    都只认 BBCode，取不到就跳过这个模块——直接索引 `m['content']` 会让「只写
    bbcode_content（或只写 markdown_content）」的模块整篇转换 KeyError。
    `markdown_content` 只服务 Markdown 产物（没有等价的 Markdown→BBCode 反解），
    所以它不参与专栏渲染，只在 Markdown 路径里用。
    """
    return module.get('bbcode_content') or module.get('content') or ''


def _strip_hidden_bbcode(bbcode: str) -> str:
    """删掉 [size=0px] 隐藏文本（Discuz 专用，如「本帖来自www.mcbbs.co」）。

    专栏与段模型都没有隐藏样式，留着就会真的显示出来，所以两个渲染器都先过这一步。
    """
    return re.sub(r'\[size=0px\].*?\[/size\]', '', bbcode, flags=re.DOTALL | re.IGNORECASE)


def _bbcode_to_html(bbcode: str) -> str:
    """把模块内容（BBCode）转成专栏 HTML。

    模块是表格 + 彩色 + 浮动拼出来的版面，专栏没有等价物，但 [b]/[url]/[list]
    这些语义标签要保住——否则署名与协议里的仓库/协议地址会退化成纯文本，读者没法点。
    做法是先走 _bbcode_to_markdown 把版面压平（这套转换已有测试覆盖），再转 HTML。
    """
    if not bbcode:
        return ''
    return markdown_to_html(_bbcode_to_markdown(_strip_hidden_bbcode(bbcode)))


def _bbcode_to_opus(bbcode: str, doc: OpusDocument) -> None:
    """把模块内容（BBCode）转成段落，追加到文档末尾（规则与 _bbcode_to_html 一致）。"""
    if not bbcode:
        return
    markdown_to_paragraphs(_bbcode_to_markdown(_strip_hidden_bbcode(bbcode)), doc)


# ── 正文长度（B站 专栏有 100000 字上限）──────────────

# 这些块的 source_text 不是「英文原文对照」：代码块它就是正文本身，图片块没有文字。
_NO_ORIGINAL_BLOCK_TYPES = ('pre', 'code', 'img')


def _original_block_indexes(blocks: list[dict]) -> list[int]:
    """正文里带英文原文对照的块下标（按出现顺序）。"""
    indexes = []
    for index, block in enumerate(blocks):
        if (block.get('type') or 'p').lower() in _NO_ORIGINAL_BLOCK_TYPES:
            continue
        translated = (block.get('translated_text') or '').strip()
        source = (block.get('source_text') or '').strip()
        if translated and source and translated != source:
            indexes.append(index)
    return indexes


def _blocks_dropping_originals(blocks: list[dict], dropped: set[int]) -> list[dict]:
    """把指定块的原文清空（只复制受影响的 dict，其余原样复用）。"""
    return [
        dict(block, source_text='') if index in dropped else block
        for index, block in enumerate(blocks)
    ]


_HEADING_LEVELS = {'h1': 1, 'h2': 2, 'h3': 3, 'h4': 4}


def _heading_level(block: dict) -> int:
    """标题块的级别（h1=1 … h4=4）；不是标题返回 0。"""
    return _HEADING_LEVELS.get((block.get('type') or '').lower(), 0)


def _protected_indexes(blocks: list[dict], headings) -> set[int]:
    """免裁小节的块下标：命中标题之后，到下一个同级或更高级标题之前（含标题本身）。

    为什么要单独护住一段：官方更新日志的落款小节（`Get the Release` / `Get the Snapshot`
    …）里是启动器、跨平台服务器 jar、漏洞追踪器、反馈网站的地址，而双语正文里地址只留在
    英文原文副本上（译文按 LINK_KEEP_LABEL 只留显示文字，见 `bili.degrade_link`）。裁剪是
    从文末往回丢原文，正好先丢这一节——读者就下不到 jar、也点不开漏洞追踪器。
    """
    keys = [str(item).strip().casefold() for item in (headings or ()) if str(item).strip()]
    if not keys:
        return set()

    protected: set[int] = set()
    section_level = 0
    for index, block in enumerate(blocks):
        level = _heading_level(block)
        if level:
            if section_level and level <= section_level:
                section_level = 0  # 上一个免裁小节到头了
            if not section_level:
                source = (block.get('source_text') or '').casefold()
                translated = (block.get('translated_text') or '').casefold()
                if any(key in source or key in translated for key in keys):
                    section_level = level
        if section_level:
            protected.add(index)
    return protected


def _fit_body_limit[Body](build: Callable[[list[dict]], Body], count: Callable[[Body], int],
                          blocks: list[dict], limit: int | None,
                          skip: set[int] | None = None) -> tuple[Body, int]:
    """正文超过专栏字数上限时，从文末开始整块丢英文原文，直到压回上限以内。

    为什么整块丢：末尾读者看到的要么是完整的双语对照，要么只剩译文；不能在一段中间
    截断，否则最后那段英文会变成半句话。丢的顺序是从下往上——开头几段最有用（摘要
    预览、标题下的正文），末尾的长更新清单最不值。
    `build(blocks)` 重建产物、`count(产物)` 数字数都由调用方给：HTML 与段模型的字数
    口径不同（见 `bili.html.html_char_count` / `bili.opus.opus_char_count`）。
    `skip` 是不参与裁剪的块下标（免裁小节，见 `_protected_indexes`）：那里的原文副本是
    下载 / 漏洞追踪器 / 反馈地址的唯一载体，丢了读者就拿不到地址。

    返回（产物, 丢掉的原文块数）。整篇只剩译文仍然超限时按「能丢的都丢」处理并告警，
    不再截断译文——该做的是精简文章，不是让程序把中文也砍掉。
    """
    artifact = build(blocks)
    if not limit or limit <= 0:
        return artifact, 0
    if count(artifact) <= limit:
        return artifact, 0

    protected = skip or set()
    originals = [index for index in _original_block_indexes(blocks) if index not in protected]
    if not originals:
        log_warning("[转换] 专栏正文 %d 字超过上限 %d，但正文没有英文原文可丢",
                    count(artifact), limit)
        return artifact, 0

    artifact = build(_blocks_dropping_originals(blocks, set(originals)))
    if count(artifact) > limit:
        log_warning("[转换] 专栏正文丢掉全部 %d 段英文原文后仍有 %d 字，超过上限 %d；"
                    "投稿大概率被拒绝，请精简文章",
                    len(originals), count(artifact), limit)
        return artifact, len(originals)

    # 二分「从前往后还能保留几段原文」：字数随保留段数单调增加，全丢已知满足，
    # 一段不丢已知不满足，所以答案落在 [0, len-1]。
    low, high = 0, len(originals) - 1
    while low < high:
        middle = (low + high + 1) // 2
        candidate = build(_blocks_dropping_originals(blocks, set(originals[middle:])))
        if count(candidate) <= limit:
            low = middle
        else:
            high = middle - 1

    artifact = build(_blocks_dropping_originals(blocks, set(originals[low:])))
    dropped = len(originals) - low
    log_info("[转换] 专栏正文超过 %d 字上限，从文末丢弃 %d/%d 段英文原文，压到 %d 字",
             limit, dropped, len(originals), count(artifact))
    return artifact, dropped


def _lead_summary(json_data: dict) -> str:
    """文章开头那句话摘要的纯文本，没有 translated_summary 时返回空串。

    为什么在最前面：B站「动态-专栏」只预览开头约 90 字，署名模块与标题都在它后面，
    摘要不放第一个，预览里就只剩千篇一律的 AI 提示。老 JSON 没有这个字段（没重跑翻译），
    此时照旧开头，不报错也不补造。

    返回纯文本而不是拼好的 BBCode：摘要是模型生成的文字，跟元信息一样直接交给
    Markdown 渲染即可，别走模块那套 BBCode → Markdown 解析，否则摘要里出现
    `[url=…]` / `[b]` 会被当成排版指令。
    """
    return str(json_data.get("translated_summary") or "").strip()


def _bbcode_lead_summary(json_data: dict) -> str:
    """MCBBS 版摘要：纯文本单行，方括号转成全角，避免被论坛当成 BBCode。

    摘要来自模型输出，不是模块模板；出现 `[url=…]` 这类文字时只能当普通字符显示，
    不能让论坛把它解析成排版指令。
    """
    lead = re.sub(r"\s+", " ", _lead_summary(json_data)).strip()
    if not lead:
        return ""
    lead = lead.replace("[", "［").replace("]", "］")
    return f"[b]摘要：[/b]{lead}"


# ── BBCode 渲染器 ───────────────────────────────────
