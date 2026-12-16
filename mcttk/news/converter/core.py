"""mcttk/news/converter/core.py — J2MMConverter 主转换器。"""


from mcttk.core.utils import MODULE_TYPE_MAP, classify_article_type, is_safe_link_url
from mcttk.news.converter.helpers import (
    _bbcode_lead_summary,
    _bbcode_to_html,
    _bbcode_to_opus,
    _fit_body_limit,
    _lead_summary,
    _module_platform,
    _module_text,
    _parse_date,
    _protected_indexes,
)
from mcttk.news.converter.markup import (
    _bbcode_to_markdown,
    escape_bbcode_text,
    escape_bbcode_url,
    escape_markdown_text,
    escape_markdown_url,
)
from mcttk.news.converter.renderers import BBCodeRenderer, MarkdownRenderer
from mcttk.publish.bili import KEEP_BILINGUAL_HEADINGS, MAX_BODY_CHARS, is_signature_link
from mcttk.publish.bili.html import (
    BiliHTMLRenderer,
    escape_html,
    html_char_count,
    markdown_to_html,
)
from mcttk.publish.bili.opus import BiliOpusRenderer, OpusDocument, opus_char_count


def _detect_article_type(title: str) -> str:
    return classify_article_type(title, commentary=True, fallback='normal')


# ── 主转换器 ─────────────────────────────────────────

class J2MMConverter:
    def __init__(self, modules_config: dict | None = None, bili_max_body_chars: int | None = None,
                 keep_bilingual_headings=None):
        self.modules_config = modules_config or {'default_modules': [], 'custom_modules': []}
        # 专栏正文字数上限（0 或负数 = 不限）。两套专栏产物都按它裁剪，默认取 B站 的硬上限。
        self.bili_max_body_chars = (
            MAX_BODY_CHARS if bili_max_body_chars is None else int(bili_max_body_chars)
        )
        # 免裁小节的标题关键词（`bilibili.keep_bilingual_headings`）：这些小节里的英文原文
        # 不参与裁剪，否则落款小节的下载 / 漏洞追踪器 / 反馈地址会跟着丢掉。空 = 不保护。
        headings = KEEP_BILINGUAL_HEADINGS if keep_bilingual_headings is None else keep_bilingual_headings
        if isinstance(headings, str):
            headings = [headings]
        self.bili_keep_headings = tuple(str(item).strip() for item in headings if str(item).strip())
        self._bb = BBCodeRenderer()
        self._md = MarkdownRenderer()
        self._bili = BiliHTMLRenderer()
        self._opu = BiliOpusRenderer()

    def convert_to_bbcode(self, json_data: dict) -> str:
        blocks = json_data.get('blocks', [])
        parts = []
        article_type = _detect_article_type(json_data.get('title', ''))

        lead = _bbcode_lead_summary(json_data)
        if lead:
            parts.append(lead)

        for m in self._get_modules('start', article_type):
            parts.append(m.get('bbcode_content') or m['content'])

        parts.append('[hr]')
        parts.append('[align=center][size=5][b]NEWS[/b][/size][/align]')

        title_cn = escape_bbcode_text(json_data.get('translated_title', ''))
        title_en = escape_bbcode_text(json_data.get('title', ''))
        if title_cn:
            parts.append(f'[align=center][size=6][b]{title_cn}[/b][/size][/align]')
        if title_en and title_en != title_cn:
            parts.append(f'[align=center][size=4]{title_en}[/size][/align]')

        meta_lines = []
        if json_data.get('release_date'):
            date_text = escape_bbcode_text(_parse_date(json_data['release_date']))
            meta_lines.append(f"[b]时间：[/b] {date_text}")
        if json_data.get('author'):
            meta_lines.append(f"[b]作者：[/b] {escape_bbcode_text(json_data['author'])}")
        if json_data.get('url'):
            u = json_data['url']
            if is_safe_link_url(u):
                meta_lines.append(
                    f'[b]原文：[/b] [url={escape_bbcode_url(u)}]{escape_bbcode_text(u)}[/url]'
                )
            else:
                meta_lines.append(f'[b]原文：[/b] {escape_bbcode_text(u)}')
        if json_data.get('description'):
            meta_lines.append(
                f"[b]简介：[/b][i]{escape_bbcode_text(json_data['description'])}[/i]"
            )
        if meta_lines:
            parts.append('[quote]' + '\n'.join(meta_lines) + '[/quote]')

        if blocks:
            parts.append(self._bb.render(blocks))

        parts.append('[hr]')

        for m in self._get_modules('custom', article_type):
            parts.append(m.get('bbcode_content') or m['content'])
        for m in self._get_modules('end', article_type):
            parts.append(m.get('bbcode_content') or m['content'])

        return '\n\n'.join(p for p in parts if p)

    def convert_to_markdown(self, json_data: dict) -> str:
        blocks = json_data.get('blocks', [])
        parts = []
        article_type = _detect_article_type(json_data.get('title', ''))

        lead = _lead_summary(json_data)
        if lead:
            parts.append(f"**摘要：**{escape_markdown_text(lead)}")

        for m in self._get_modules('start', article_type):
            md_content = m.get('markdown_content')
            fallback = _bbcode_to_markdown(m.get('bbcode_content') or m['content'])
            parts.append(md_content if md_content is not None else fallback)

        parts.append('---')
        parts.append('**NEWS**')

        title_cn = escape_markdown_text(json_data.get('translated_title', ''))
        title_en = escape_markdown_text(json_data.get('title', ''))
        if title_cn:
            parts.append(f'# {title_cn}')
        if title_en and title_en != title_cn:
            parts.append(f'_{title_en}_')

        meta_lines = []
        if json_data.get('release_date'):
            meta_lines.append(f"- 时间：{escape_markdown_text(_parse_date(json_data['release_date']))}")
        if json_data.get('author'):
            meta_lines.append(f"- 作者：{escape_markdown_text(json_data['author'])}")
        if json_data.get('url'):
            meta_lines.append(f"- 原文：{escape_markdown_url(json_data['url'])}")
        if json_data.get('description'):
            meta_lines.append(f"- 简介：{escape_markdown_text(json_data['description'])}")
        if meta_lines:
            parts.append('\n'.join(meta_lines))

        if blocks:
            parts.append(self._md.render(blocks))

        parts.append('---')

        for m in self._get_modules('custom', article_type):
            md_content = m.get('markdown_content')
            fallback = _bbcode_to_markdown(m.get('bbcode_content') or m['content'])
            parts.append(md_content if md_content is not None else fallback)
        for m in self._get_modules('end', article_type):
            md_content = m.get('markdown_content')
            fallback = _bbcode_to_markdown(m.get('bbcode_content') or m['content'])
            parts.append(md_content if md_content is not None else fallback)

        return '\n\n'.join(p for p in parts if p)

    def convert_to_bili_html(self, json_data: dict) -> str:
        """转为 B站专栏富文本 HTML。

        结构与 BBCode/Markdown 对齐：模块 → 标题 → 元信息引用块 → 正文 → 模块。
        模块按 platform 过滤：只取 shared（all）与 bilibili 专用的，MCBBS 版面的
        表格/彩色模板不会漏到专栏里。正文超过字数上限时从文末整块丢英文原文
        （见 `_fit_body_limit`）。
        """
        blocks = json_data.get('blocks', [])
        article_type = _detect_article_type(json_data.get('title', ''))
        content, _ = _fit_body_limit(
            lambda render_blocks: self._build_bili_html(json_data, article_type, render_blocks),
            html_char_count, blocks, self.bili_max_body_chars,
            skip=_protected_indexes(blocks, self.bili_keep_headings),
        )
        return content

    def _build_bili_html(self, json_data: dict, article_type: str, blocks: list[dict]) -> str:
        """按给定 blocks 拼一整篇专栏 HTML（裁剪时会被反复调用，必须无副作用）。"""
        parts = []

        lead = _lead_summary(json_data)
        if lead:
            parts.append(markdown_to_html(f"**摘要：**{lead}"))

        for m in self._get_modules('start', article_type, platform='bilibili'):
            parts.append(_bbcode_to_html(_module_text(m)))

        title_cn = json_data.get('translated_title', '')
        title_en = json_data.get('title', '')
        if title_cn or title_en:
            parts.append(f'<h1>{escape_html(title_cn or title_en)}</h1>')
        if title_cn and title_en and title_en != title_cn:
            parts.append(f'<p><em>{escape_html(title_en)}</em></p>')

        meta_lines = []
        if json_data.get('release_date'):
            meta_lines.append(f'时间：{escape_html(_parse_date(json_data["release_date"]))}')
        if json_data.get('author'):
            meta_lines.append(f'作者：{escape_html(json_data["author"])}')
        if json_data.get('url'):
            url = escape_html(json_data['url'])
            # 与段模型同一条策略：只有署名地址保留超链接，其余外链降级成纯文本
            if is_signature_link(json_data['url']):
                meta_lines.append(f'原文：<a href="{url}">{url}</a>')
            else:
                meta_lines.append(f'原文：{url}')
        if json_data.get('description'):
            meta_lines.append(f'简介：{escape_html(json_data["description"])}')
        if meta_lines:
            parts.append('<blockquote>' + ''.join(f'<p>{line}</p>' for line in meta_lines) + '</blockquote>')

        if blocks:
            parts.append(self._bili.render(blocks))

        for position in ('custom', 'end'):
            for m in self._get_modules(position, article_type, platform='bilibili'):
                parts.append(_bbcode_to_html(_module_text(m)))

        return '\n'.join(p for p in parts if p)

    def convert_to_bili_opus(self, json_data: dict) -> list[dict]:
        """转为 B站专栏 eva3 段落数组（新版编辑器 draft/add 的正文）。

        结构与 convert_to_bili_html 逐段对齐：模块 → 标题 → 元信息引用框 → 正文 → 模块，
        模块同样按 platform 过滤。两套渲染器只有段落边界必须一致，元素怎么写成标签 /
        怎么写成段落各管各的。正文超过字数上限时从文末整块丢英文原文（见 `_fit_body_limit`）。
        """
        blocks = json_data.get('blocks', [])
        article_type = _detect_article_type(json_data.get('title', ''))
        paragraphs, _ = _fit_body_limit(
            lambda render_blocks: self._build_bili_opus(json_data, article_type, render_blocks),
            opus_char_count, blocks, self.bili_max_body_chars,
            skip=_protected_indexes(blocks, self.bili_keep_headings),
        )
        return paragraphs

    def _build_bili_opus(self, json_data: dict, article_type: str, blocks: list[dict]) -> list[dict]:
        """按给定 blocks 拼一整篇专栏段落（裁剪时会被反复调用，必须无副作用）。"""
        doc = OpusDocument()

        lead = _lead_summary(json_data)
        if lead:
            doc.text(f"**摘要：**{lead}", markdown=True)

        for m in self._get_modules('start', article_type, platform='bilibili'):
            _bbcode_to_opus(_module_text(m), doc)

        title_cn = json_data.get('translated_title', '')
        title_en = json_data.get('title', '')
        if title_cn or title_en:
            doc.heading(title_cn or title_en)
        if title_cn and title_en and title_en != title_cn:
            # HTML 版这里是 <p><em>英文标题</em>；段模型没有斜体，改用灰色弱化
            doc.text(title_en, muted=True)

        meta_lines = []
        if json_data.get('release_date'):
            meta_lines.append(f'时间：{_parse_date(json_data["release_date"])}')
        if json_data.get('author'):
            meta_lines.append(f'作者：{json_data["author"]}')
        if json_data.get('url'):
            # 与 HTML 版一致：原文地址自己也是可点的链接（inline_nodes 认 Markdown 链接）
            meta_lines.append(f'原文：[{json_data["url"]}]({json_data["url"]})')
        if json_data.get('description'):
            meta_lines.append(f'简介：{json_data["description"]}')
        doc.quote_block(meta_lines)

        if blocks:
            self._opu.render(blocks, doc)

        for position in ('custom', 'end'):
            for m in self._get_modules(position, article_type, platform='bilibili'):
                _bbcode_to_opus(_module_text(m), doc)

        return doc.paragraphs

    def _get_modules(self, position: str, article_type: str = 'normal', platform: str = 'mcbbs') -> list[dict]:
        """按位置 / 文章类型 / 平台筛选模块。

        platform 缺省的模块按 mcbbs 处理：老配置里的模板都是 MCBBS 版面，
        不能让它们自动漏到专栏；想要两边共用就显式写 "platform": "all"。
        """
        cfg = self.modules_config
        if position == 'custom':
            return [
                m for m in cfg.get('custom_modules', [])
                if m.get('enabled') and _module_platform(m) in ('all', platform)
            ]
        modules = []
        for m in cfg.get('default_modules', []):
            if m.get('position') != position:
                continue
            matched = m.get('enabled') or MODULE_TYPE_MAP.get(m.get('id', '')) == article_type
            if matched and _module_platform(m) in ('all', platform):
                modules.append(m)
        return sorted(modules, key=lambda m: m.get('order', 9999))


# ── 文件转换辅助 ─────────────────────────────────────
