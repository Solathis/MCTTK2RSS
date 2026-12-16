"""mcttk/news/converter/markup.py — BBCode 与 Markdown 之间的文本/列表/引用转换。"""

import re

from mcttk.core.utils import is_safe_link_url, rewrite_md_links

_MD_IMAGE_RE = re.compile(r'!\[[^\]]*\]\((https?://[^)\s]+)\)')
_PLACEHOLDER = "\x00MCTTK{}\x00"


def escape_bbcode_text(text: str) -> str:
    """纯文本里的方括号转全角，避免被论坛解析成 BBCode 标记。"""
    return str(text or "").replace("[", "［").replace("]", "］")


def escape_bbcode_url(url: str) -> str:
    """URL 放进 [url=...] 属性前编码方括号，防止提前闭合标签。"""
    text = re.sub(r"\s+", "", str(url or ""))
    return text.replace("[", "%5B").replace("]", "%5D")


def escape_markdown_text(text: str) -> str:
    """单行化并转义 Markdown 结构符，用于标题/作者/简介等元信息。"""
    text = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    for char in ("\\", "`", "*", "_", "[", "]"):
        text = text.replace(char, "\\" + char)
    return text


def escape_markdown_url(url: str) -> str:
    """URL 放进 Markdown 元信息时压缩空白并转义方括号。"""
    text = re.sub(r"\s+", "", str(url or ""))
    return text.replace("[", "\\[").replace("]", "\\]")


def _md_links_to_bbcode(text: str) -> str:
    """把 Markdown 链接 [文字](URL) 转成 BBCode [url=URL]文字[/url]。

    图片必须先处理，否则 ![alt](url) 会被当成 [alt](url) 链接；
    生成的标签先存成占位符，最后才转义剩余文本里的裸方括号，
    避免外部正文里的 [b]/[url=...] 被论坛当成排版指令。
    """
    if not text:
        return text
    stored = []

    def store(fragment):
        token = _PLACEHOLDER.format(len(stored))
        stored.append(fragment)
        return token

    text = _MD_IMAGE_RE.sub(
        lambda m: store(f"\n[img]{escape_bbcode_url(m.group(1))}[/img]\n"),
        text,
    )

    def render_link(label, url):
        safe_label = escape_bbcode_text(label)
        if not is_safe_link_url(url):
            return safe_label or escape_bbcode_text(url)
        return store(f"[url={escape_bbcode_url(url)}]{safe_label}[/url]")

    text = rewrite_md_links(text, render_link)
    text = escape_bbcode_text(text)
    # 后生成的片段可能把先生成的占位符包在链接文字里，必须倒序还原：
    # 先展开外层链接，再展开其中嵌套的图片占位符
    for index in range(len(stored) - 1, -1, -1):
        text = text.replace(_PLACEHOLDER.format(index), stored[index])
    text = re.sub(r'[ \t]*\n\[img\]', '\n[img]', text)
    text = re.sub(r'\[/img\]\n[ \t]*', '[/img]\n', text)
    return text.strip()



def _bbcode_list_to_markdown(content: str, depth: int = 0) -> str:
    """把 [list] 内部内容转成 Markdown 列表，支持嵌套列表。

    - 仅在 [list] 块内才把 [*] 当项目符号，避免正文里作为字面量出现的 [*] 被误改；
    - [list]...[/list] 一定开启新的嵌套层级（不依赖 [*] 与 [list] 之间有无换行）。
    """
    lines = []
    item_text = []       # 累积当前 [*] 项的文字
    nested_seen = False  # 当前项是否已经跟了嵌套列表

    def flush_item():
        text = ''.join(item_text).strip()
        if text and not nested_seen:
            lines.append('    ' * depth + '- ' + text)

    i = 0
    n = len(content)
    while i < n:
        if content.startswith('[*]', i):
            flush_item()
            item_text = []
            nested_seen = False
            i += 3
            continue
        if content.startswith('[list', i):
            head = content.find(']', i)
            end = content.find('[/list]', i)
            if head < 0 or end < 0 or head > end:
                item_text.append(content[i:])
                break
            flush_item()
            item_text = []
            nested_seen = True
            lines.append(_bbcode_list_to_markdown(content[head + 1:end], depth + 1))
            i = end + len('[/list]')
            continue
        item_text.append(content[i])
        i += 1
    flush_item()
    return '\n'.join(line for line in lines if line.strip())


def _find_tag_block(text: str, open_pos: int, open_tag: str, close_tag: str) -> int:
    """返回 open_pos 处 open_tag 对应的 close_tag 起始下标；找不到返回 -1（按嵌套配对）。"""
    depth = 0
    pos = open_pos
    n = len(text)
    while pos < n:
        if text.startswith(open_tag, pos):
            depth += 1
            pos += len(open_tag)
            continue
        if text.startswith(close_tag, pos):
            depth -= 1
            if depth == 0:
                return pos
            pos += len(close_tag)
            continue
        pos += 1
    return -1


def _convert_lists(text: str) -> str:
    """把 [list]...[/list] 转成 Markdown 列表，按嵌套配对取最外层列表块。

    非贪婪正则会匹配到内层 [list] 的 [/list]，导致嵌套列表结构错乱，
    因此这里同样按标签配对扫描。
    """
    out = []
    i = 0
    n = len(text)
    while i < n:
        start = text.find('[list', i)
        if start < 0:
            out.append(text[i:])
            break
        head = text.find(']', start)
        if head < 0:
            out.append(text[i:])
            break
        close = _find_tag_block(text, start, '[list', '[/list]')
        if close < 0:
            # 缺少闭合标签，原样保留
            out.append(text[i:])
            break
        out.append(text[i:start])
        out.append(_bbcode_list_to_markdown(text[head + 1:close]))
        i = close + len('[/list]')
    return ''.join(out)


def _convert_quotes(text: str) -> str:
    """把 [quote] 转成 Markdown 引用块，支持嵌套引用。

    按 [quote]/[/quote] 配对扫描（而非非贪婪正则），先取出最外层引用的完整内容，
    递归转换其中的内层引用，再整体加 '>' 前缀。
    """
    out = []
    i = 0
    n = len(text)

    def emit_block(chunk):
        """引用属于块级元素，与前后文字之间要断开成独立行。"""
        if not chunk:
            return
        if out and not ''.join(out).endswith('\n'):
            out.append('\n')
        out.append(chunk)
        out.append('\n')

    while i < n:
        start = text.find('[quote]', i)
        if start < 0:
            out.append(text[i:])
            break
        end = _find_tag_block(text, start, '[quote]', '[/quote]')
        if end < 0:
            # 缺少闭合标签，原样保留
            out.append(text[i:])
            break
        out.append(text[i:start])
        inner = _convert_quotes(text[start + len('[quote]'):end])
        emit_block(_quote_to_markdown(inner))
        i = end + len('[/quote]')
    return ''.join(out).strip('\n')


def _quote_to_markdown(content: str) -> str:
    """给引用内容的每一行加 '>' 前缀；内层引用已由递归处理成 '> ...'。"""
    return '\n'.join('> ' + line for line in content.splitlines())


def _bbcode_to_markdown(bbcode: str) -> str:
    if not bbcode:
        return bbcode
    text = bbcode

    # [code] 内容必须原样保留，否则里面的 [b] 之类会被当成样式标签破坏
    code_blocks = []

    def _stash_code(m):
        code_blocks.append(m.group(2))
        return f'\x00CODE{len(code_blocks) - 1}\x00'

    text = re.sub(r'(\[code(?:=[^\]]*)?\])(.*?)(\[/code\])',
                  lambda m: _stash_code(m), text, flags=re.DOTALL)

    # 最多处理 5 层嵌套 BBCode；超过 5 层的嵌套会保留原始标签
    for _ in range(5):
        text = re.sub(r'\[b\](.*?)\[/b\]', r'**\1**', text, flags=re.DOTALL)
        text = re.sub(r'\[i\](.*?)\[/i\]', r'*\1*', text, flags=re.DOTALL)
        text = re.sub(r'\[url=([^\]]+)\](.*?)\[/url\]', r'[\2](\1)', text, flags=re.DOTALL)
        text = re.sub(r'\[size=[^\]]+\](.*?)\[/size\]', r'\1', text, flags=re.DOTALL)
        text = re.sub(r'\[color=[^\]]+\](.*?)\[/color\]', r'\1', text, flags=re.DOTALL)
        text = re.sub(r'\[align=[^\]]+\](.*?)\[/align\]', r'\1', text, flags=re.DOTALL)
        text = re.sub(r'\[font=[^\]]+\](.*?)\[/font\]', r'\1', text, flags=re.DOTALL)
        text = re.sub(r'\[table=[^\]]+\](.*?)\[/table\]', r'\1', text, flags=re.DOTALL)
        text = re.sub(r'\[tr=[^\]]+\](.*?)\[/tr\]', r'\1\n', text, flags=re.DOTALL)
        text = re.sub(r'\[td\](.*?)\[/td\]', r'\1', text, flags=re.DOTALL)
        text = re.sub(r'\[float=[^\]]+\](.*?)\[/float\]', r'\1', text, flags=re.DOTALL)
        text = re.sub(r'\[img=[^\]]+\](.*?)\[/img\]', r'![](\1)', text, flags=re.DOTALL)
        text = re.sub(r'\[img\](.*?)\[/img\]', r'![](\1)', text, flags=re.DOTALL)
        # 先取最外层列表块整体转换（内部嵌套由 _bbcode_list_to_markdown 递归处理）
        text = _convert_lists(text)
        # 嵌套引用：先取最外层引用的完整内容（含内层），内层递归转换后整体加引用前缀
        text = _convert_quotes(text)

    for idx, code in enumerate(code_blocks):
        text = text.replace(f'\x00CODE{idx}\x00', code)

    # 引用块紧邻列表时补一个空行，否则列表会被 Markdown 当成引用内容
    text = re.sub(r'((?:^[ \t]*>.*(?:\n|$))+)(?=[ \t]*(?:[-*+] |\d+\. ))', r'\1\n', text, flags=re.MULTILINE)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()
