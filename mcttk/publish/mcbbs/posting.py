"""mcttk/publish/mcbbs/posting.py — MCBBS 发帖标题、分类与 BBCode 文本辅助。"""

import re

from mcttk.core.utils import MODULE_TYPE_MAP, classify_article_type

_CATEGORY_GROUP = {
    'java_snapshot': 'Java资讯',
    'java_prerelease': 'Java资讯',
    'java_rc': 'Java资讯',
    'java_release': 'Java资讯',
    'bedrock_beta': '基岩版资讯',
    'bedrock_release': '基岩版资讯',
    'commentary': '块讯',
    'normal': '块讯',
}

IMG_INSERT_BEFORE = "[align=center][size=5][b]NEWS[/b]"

# 发帖响应的跳转地址有三种写法：静态化地址 thread-123-1-1.html、查询串
# forum.php?mod=viewthread&tid=123，以及弹窗脚本里被转义的 window.location.href =\'...\'。
# 旧实现只认第一种且要求引号不被转义，于是"进审核"的帖子永远拿不到帖子 ID。
_REDIRECT_JS_RE = re.compile(r"window\.location\.href\s*=\s*\\?'([^']+?)\\?'")
_TID_URL_RE = re.compile(r"thread-(\d+)-1-1")
_TID_QUERY_RE = re.compile(r"[?&](?:amp;)?tid=(\d+)")
# 发帖标题统一带上的 AI 翻译标注：发帖与群推送都要显示同一个名称，抽到这里避免两处漂移。
THREAD_TITLE_SUFFIX = " [AI翻译]"


def _extract_tid(text: str) -> int | None:
    """从地址或页面片段里取帖子 ID。"""
    match = _TID_URL_RE.search(text or "") or _TID_QUERY_RE.search(text or "")
    return int(match.group(1)) if match else None


def build_thread_title(meta: dict) -> str:
    """MCBBS 帖子标题：翻译标题优先，统一追加 AI 翻译标注。"""
    translated = str(meta.get("translated_title") or "").strip()
    original = str(meta.get("title") or "").strip()
    base = translated or original
    return f"{base}{THREAD_TITLE_SUFFIX}" if base else ""


def _find_redirect(html: str) -> str:
    """取发帖响应里脚本跳转的目标地址；优先带帖子 ID 的那一条。"""
    targets = [match.group(1) for match in _REDIRECT_JS_RE.finditer(html or "")]
    for target in targets:
        if _extract_tid(target):
            return target
    return targets[0] if targets else ""


def insert_image_bbcode(message: str, aid: str) -> str:
    img_tag = f"[align=center][attachimg]{aid}[/attachimg][/align]"
    idx = message.find(IMG_INSERT_BEFORE)
    if idx != -1:
        return message[:idx] + img_tag + "\n\n" + message[idx:]
    hr_idx = message.find("[hr]")
    if hr_idx != -1:
        insert_pos = hr_idx + len("[hr]")
        while insert_pos < len(message) and message[insert_pos] in "\n\r ":
            insert_pos += 1
        return message[:hr_idx + len("[hr]")] + "\n\n" + img_tag + "\n\n" + message[insert_pos:]
    return img_tag + "\n\n" + message


def detect_module_type(message: str, title: str) -> str | None:
    for tag, category in MODULE_TYPE_MAP.items():
        if f"[{tag}]" in message:
            return category
    return classify_article_type(title, chinese=True, fallback=None)


def _resolve_news_type(message: str, original_title: str, translated_title: str) -> str:
    """分类优先级：BBCode 里的 [module_*] 标签 → 英文标题关键词 → 中文标题关键词 → normal。

    同时被「发帖」和「历史登记」两条路径使用：同一篇帖子在两处的分类必须一致，
    否则登记的颜色和下次重算的颜色会打架。
    """
    for title in (original_title, translated_title):
        module_type = detect_module_type(message, title) if title else None
        if module_type:
            return module_type
    return "normal"
