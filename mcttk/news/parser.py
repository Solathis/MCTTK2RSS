"""mcttk/news/parser.py — HTML 内容到结构化文本块的解析辅助。"""

import re
from urllib.parse import urljoin

from bs4 import NavigableString, Tag

from mcttk.core.utils import is_safe_link_url


def _normalize_whitespace(s: str) -> str:
    if not s:
        return ""
    s = s.replace("\u00A0", "<<<NBSP>>>")
    s = re.sub(r"\s+", " ", s).strip()
    s = s.replace("<<<NBSP>>>", " ")
    return s


def _extract_text_preserve_links(tag: Tag, base_url: str = "", stop_at_lists: bool = False) -> str:
    parts = []

    def walk(node):
        if isinstance(node, NavigableString):
            text = str(node)
            if text:
                parts.append(text)
            return
        if not isinstance(node, Tag):
            return
        tag_name = (node.name or "").lower()
        if stop_at_lists and tag_name in ("ul", "ol"):
            return
        if tag_name == "br":
            parts.append("\n")
            return
        if tag_name == "a":
            href = node.get("href", "").strip()
            href = urljoin(base_url, href) if base_url else href
            visible_text = _normalize_whitespace(node.get_text(" ", strip=True))
            if href and visible_text and is_safe_link_url(href):
                parts.append(f"[{visible_text}]({href})")
            elif href and not visible_text and is_safe_link_url(href):
                parts.append(f"<{href}>")
            elif visible_text:
                parts.append(visible_text)
            return
        if tag_name in ("code", "kbd", "samp"):
            code_text = _normalize_whitespace(node.get_text(" ", strip=True))
            if code_text:
                parts.append(f"\u00A0`{code_text}`\u00A0")
            return
        if tag_name == "img":
            # 段落/列表项内嵌的图片；单独成块的图片由 walk() 里的 img 分支处理
            src = (node.get("src") or node.get("data-src") or "").strip()
            if src:
                src = urljoin(base_url, src) if base_url else src
                alt = _normalize_whitespace(node.get("alt", ""))
                parts.append(f"![{alt}]({src})")
            return
        for child in node.children:
            walk(child)
        if tag_name in ("p", "li", "blockquote"):
            parts.append("\n")

    walk(tag)
    lines = [_normalize_whitespace(line) for line in "".join(parts).split("\n")]
    result = "\n".join(lines)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


def extract_blocks_in_order(container: Tag, blocks: list, base_url: str = ""):
    """从 HTML 容器中按顺序提取结构化内容块"""
    if not container:
        return

    def add_text_block(block_type: str, source_text: str, meta=None):
        source_text = (source_text or "").strip()
        if not source_text:
            return
        lines = [line.strip() for line in source_text.split("\n") if line.strip()]
        for line in lines:
            if not line:
                continue
            blocks.append({
                "id": f"b{len(blocks)+1:04d}",
                "type": block_type,
                "source_text": line,
                "translated_text": "",
                "meta": meta or {}
            })

    def add_code_block(source_text: str, meta=None):
        source_text = (source_text or "").strip()
        if not source_text:
            return
        blocks.append({
            "id": f"b{len(blocks)+1:04d}",
            "type": "pre",
            "source_text": source_text,
            "translated_text": "",
            "meta": meta or {}
        })

    def add_img_block(src: str, alt: str = "", meta=None):
        src = (src or "").strip()
        if not src:
            return
        src = urljoin(base_url, src) if base_url else src
        img_meta = {"src": src, "alt": alt or ""}
        if meta:
            img_meta.update(meta)
        blocks.append({
            "id": f"b{len(blocks)+1:04d}",
            "type": "img",
            "source_text": "",
            "translated_text": "",
            "meta": img_meta
        })

    def walk(node):
        if isinstance(node, NavigableString):
            text = _normalize_whitespace(str(node))
            if text:
                add_text_block("text", text)
            return
        if not isinstance(node, Tag):
            return
        tag_name = (node.name or "").lower()
        if tag_name == "pre":
            code_text = node.get_text("\n", strip=True).strip()
            if code_text:
                add_code_block(code_text.replace('\t', '  '))
            return
        if tag_name == "img":
            add_img_block(node.get("src") or node.get("data-src"), node.get("alt", ""))
            return
        if tag_name in ("ul", "ol"):
            def process_list(list_node, indent_level=0):
                for li in list_node.find_all("li", recursive=False):
                    li_text_parts = []
                    for child in li.children:
                        if isinstance(child, NavigableString):
                            text = _normalize_whitespace(str(child))
                            if text:
                                li_text_parts.append(text)
                        elif isinstance(child, Tag):
                            if (child.name or "").lower() not in ("ul", "ol"):
                                text = _extract_text_preserve_links(child, base_url=base_url, stop_at_lists=True)
                                if text:
                                    li_text_parts.append(text)
                    li_text = " ".join(li_text_parts).strip()
                    if li_text:
                        add_text_block("li", li_text, meta={"indent_level": indent_level})
                    for nested_list in li.find_all(["ul", "ol"], recursive=False):
                        process_list(nested_list, indent_level + 1)
            process_list(node, indent_level=0)
            return
        if tag_name in ("h1", "h2", "h3", "h4"):
            heading_text = _extract_text_preserve_links(node, base_url=base_url)
            heading_text = re.sub(r'<https?://[^>]+>$', '', heading_text).strip()
            add_text_block(tag_name, heading_text)
            return
        if tag_name == "p":
            para_text = _extract_text_preserve_links(node, base_url=base_url)
            add_text_block(tag_name, para_text)
            return
        if tag_name == "blockquote":
            para_text = _extract_text_preserve_links(node, base_url=base_url)
            add_text_block(tag_name, para_text)
            return
        for child in node.children:
            walk(child)

    for child in container.children:
        walk(child)
