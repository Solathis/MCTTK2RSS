"""mcttk/news/converter/renderers.py — BBCode 与 Markdown 渲染器。"""

from mcttk.core.utils import is_safe_link_url
from mcttk.news.converter.markup import (
    _md_links_to_bbcode,
    escape_bbcode_text,
    escape_bbcode_url,
)


class BBCodeRenderer:
    def render(self, blocks: list[dict]) -> str:
        out = []
        i = 0
        while i < len(blocks):
            block = blocks[i]
            btype = block.get('type', 'p').lower()
            if btype == 'li':
                chunk, i = self._collect_li_chunk(blocks, i)
                out.append(self._render_li_chunk(chunk))
            elif btype in ('pre', 'code'):
                src = block.get('source_text', '') or block.get('translated_text', '')
                out.append(f'[code]{src}[/code]')
                i += 1
            elif btype == 'img':
                out.append(self._render_img_bbcode(block))
                i += 1
            elif btype in ('h1', 'h2', 'h3', 'h4'):
                out.append(self._render_heading_bbcode(block))
                i += 1
            elif btype in ('blockquote', 'quote'):
                out.append(self._render_quote_bbcode(block))
                i += 1
            else:
                rendered = self._render_para_bbcode(block)
                if rendered:
                    out.append(rendered)
                i += 1
        return '\n\n'.join(out)

    def _collect_li_chunk(self, blocks, start):
        chunk = []
        i = start
        while i < len(blocks) and blocks[i].get('type', '').lower() == 'li':
            chunk.append(blocks[i])
            i += 1
        return chunk, i

    def _render_li_chunk(self, items):
        if not items:
            return ''
        lines = []
        indent_stack = []
        for item in items:
            level = item.get('meta', {}).get('indent_level', 0)
            src = _md_links_to_bbcode(item.get('source_text', '').strip())
            tr = _md_links_to_bbcode(item.get('translated_text', '').strip())
            closing_tags = ''
            while indent_stack and indent_stack[-1] > level:
                closing_tags += '[/list]'
                indent_stack.pop()
            if closing_tags:
                lines.append(closing_tags)
            if not indent_stack or indent_stack[-1] < level:
                lines.append('[list]')
                indent_stack.append(level)
            if tr and tr == src:
                lines.append(f'[*]{tr}')
            elif tr and src:
                lines.append(f'[*]{tr}\n[color=#bcbcbc]{src}[/color]')
            else:
                lines.append(f'[*]{tr or src}')
        closing = '[/list]' * len(indent_stack)
        indent_stack.clear()
        if closing:
            lines.append(closing)
        return '\n'.join(lines)

    def _render_heading_bbcode(self, block):
        btype = block.get('type', '').lower()
        src = _md_links_to_bbcode(block.get('source_text', '').strip())
        tr = _md_links_to_bbcode(block.get('translated_text', '').strip())
        def duo(main, sub):
            if main and sub and main == sub:
                return main
            if main and sub:
                return f'{main}\n[color=#bcbcbc]{sub}[/color]'
            return main or sub or ''
        content = duo(tr, src)
        if btype in ('h1', 'h2'):
            return f'[hr]\n[size=6][b]{content}[/b][/size]'
        if btype == 'h3':
            return f'[size=5][b]{content}[/b][/size]'
        if btype == 'h4':
            return f'[size=4][b]{content}[/b][/size]'
        return content

    def _render_quote_bbcode(self, block):
        src = _md_links_to_bbcode(block.get('source_text', '').strip())
        tr = _md_links_to_bbcode(block.get('translated_text', '').strip())
        if tr and tr == src:
            return f'[quote]{tr}[/quote]'
        if tr and src:
            return f'[quote]{tr}\n[color=#bcbcbc]{src}[/color][/quote]'
        return f'[quote]{tr or src}[/quote]'

    def _render_img_bbcode(self, block):
        meta = block.get('meta', {})
        src = meta.get('src', '').strip()
        alt = escape_bbcode_text(meta.get('alt', '').strip())
        if not src:
            return f'[i]{alt}[/i]' if alt else ''
        if not is_safe_link_url(src) or not src.lower().startswith(('http://', 'https://')):
            return f'[i]{alt}[/i]' if alt else ''
        return f'[align=center][img]{escape_bbcode_url(src)}[/img][/align]'

    def _render_para_bbcode(self, block):
        src = _md_links_to_bbcode(block.get('source_text', '').strip())
        tr = _md_links_to_bbcode(block.get('translated_text', '').strip())
        if tr and tr == src:
            return tr
        if tr and src:
            return f'{tr}\n[color=#bcbcbc]{src}[/color]'
        return tr or src or ''


# ── Markdown 渲染器 ─────────────────────────────────

class MarkdownRenderer:
    def render(self, blocks: list[dict]) -> str:
        out = []
        i = 0
        while i < len(blocks):
            block = blocks[i]
            btype = block.get('type', 'p').lower()
            if btype == 'li':
                chunk, i = self._collect_li_chunk(blocks, i)
                out.append(self._render_li_chunk(chunk))
            elif btype in ('pre', 'code'):
                src = block.get('source_text', '') or block.get('translated_text', '')
                out.append(f'```\n{src}\n```')
                i += 1
            elif btype == 'img':
                out.append(self._render_img_md(block))
                i += 1
            elif btype in ('h1', 'h2', 'h3', 'h4'):
                out.append(self._render_heading_md(block))
                i += 1
            elif btype in ('blockquote', 'quote'):
                out.append(self._render_quote_md(block))
                i += 1
            else:
                rendered = self._render_para_md(block)
                if rendered:
                    out.append(rendered)
                i += 1
        return '\n\n'.join(out)

    def _collect_li_chunk(self, blocks, start):
        chunk = []
        i = start
        while i < len(blocks) and blocks[i].get('type', '').lower() == 'li':
            chunk.append(blocks[i])
            i += 1
        return chunk, i

    def _render_li_chunk(self, items):
        if not items:
            return ''
        lines = []
        for item in items:
            level = item.get('meta', {}).get('indent_level', 0)
            src = item.get('source_text', '').strip()
            tr = item.get('translated_text', '').strip()
            indent = '    ' * level
            prefix = f'{indent}- '
            if tr and tr == src:
                lines.append(f'{prefix}{tr}')
            elif tr and src:
                lines.append(f'{prefix}{tr}')
                lines.append(f'{prefix}{src}')
            else:
                lines.append(f'{prefix}{tr or src}')
        return '\n'.join(lines)

    def _render_heading_md(self, block):
        btype = block.get('type', '').lower()
        src = block.get('source_text', '').strip()
        tr = block.get('translated_text', '').strip()
        level_map = {'h1': '#', 'h2': '##', 'h3': '###', 'h4': '####'}
        prefix = level_map.get(btype, '#')
        hr = '---\n' if btype in ('h1', 'h2') else ''
        text = tr or src
        suffix = f'\n> {src}' if src and tr and src != tr else ''
        return f'{hr}{prefix} {text}{suffix}'

    def _render_quote_md(self, block):
        src = block.get('source_text', '').strip()
        tr = block.get('translated_text', '').strip()
        a = tr.replace('\n', '\n> ') if tr else ''
        b = src.replace('\n', '\n> ') if src else ''
        if a and b and a == b:
            return f'> {a}'
        if a and b:
            return f'> {a}\n>\n> {b}'
        return f'> {a or b}' if (a or b) else ''

    def _render_img_md(self, block):
        meta = block.get('meta', {})
        src = meta.get('src', '').strip()
        alt = meta.get('alt', '').strip()
        if not src:
            return f'*{alt}*' if alt else ''
        return f'![{alt}]({src})'

    def _render_para_md(self, block):
        src = block.get('source_text', '').strip()
        tr = block.get('translated_text', '').strip()
        if tr and tr == src:
            return tr
        if tr and src:
            return f'{tr}\n\n> {src}'
        return tr or (f'> {src}' if src else '') or ''


# ── 文章类型检测 ─────────────────────────────────────
