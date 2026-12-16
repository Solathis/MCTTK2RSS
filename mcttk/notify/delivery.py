"""mcttk/notify/delivery.py — 推送文本、inbox 写入与平台链接/文案选择。"""

import contextlib
import os
import re
import secrets

from mcttk.core.log_setup import log_info, log_warning
from mcttk.notify.store import PLATFORMS

MESSAGE_HEADER = "【幻翼块讯 更新】"
_URL_PREFIX_RE = re.compile(r"^https?://(?:www\.)?", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_OPUS_PATH_RE = re.compile(r"/opus/(\d+)(?=[/?#]|$)")
_CV_PATH_RE = re.compile(r"/read/cv(\d+)(?=[/?#]|$)")
_DYN_ID_RE = re.compile(r"[?&]dyn_id=(\d+)")

def short_url(url: str) -> str:
    """去掉协议头、www.、查询串与锚点：实测 QQ 群消息不接受带协议头的链接。"""
    text = str(url or "").strip()
    if not text:
        return ""
    text = text.split("#", 1)[0].split("?", 1)[0]
    return _URL_PREFIX_RE.sub("", text)


def _inline_text(text: str) -> str:
    """折叠换行和控制字符：上游标题不能靠换行在推送消息里伪造额外内容。"""
    text = _CONTROL_CHARS_RE.sub(" ", str(text or ""))
    return re.sub(r"\s+", " ", text).strip()

def build_message(title: str, summary: str, url: str | None = None, *,
                  urls: list[str] | None = None) -> str:
    """拼群推送纯文本；双平台同一篇文章时多个链接各占一行。"""
    title = _inline_text(title)
    summary = _inline_text(summary)
    raw_links = list(urls) if urls is not None else ([url] if url else [])
    links = []
    for raw in raw_links:
        link = short_url(raw or "")
        if link and link not in links:
            links.append(link)
    body = "\n".join(part for part in (MESSAGE_HEADER, title) if part)
    if summary:
        body += "\n\n" + summary
    if links:
        body += "\n\n" + "\n".join(links)
    return body

def _delivery_snapshot(entry: dict, *, bili_approved: bool, mcbbs_approved: bool) -> tuple[str, str]:
    """按「已确认可见的平台」选文案，避免用一个未过审版本的标题/摘要放行另一个版本。"""
    platforms = entry.get("platforms") or {}
    order = []
    if bili_approved:
        order.append("bili")
    if mcbbs_approved:
        order.append("mcbbs")
    order += [name for name in PLATFORMS if name not in order]
    for name in order:
        data = platforms.get(name)
        if not isinstance(data, dict):
            continue
        title = str(data.get("title") or "")
        summary = str(data.get("summary") or "")
        if title or summary:
            return title, summary
    return "", ""

def write_inbox(inbox_path: str, stem: str, text: str) -> bool:
    """把推送文本原子写入 inbox；已存在视为成功（幂等），失败返回 False。"""
    target = os.path.join(inbox_path, f"{stem}.txt")
    tmp = ""
    try:
        os.makedirs(inbox_path, exist_ok=True)
        if os.path.islink(target):
            log_warning("[通知] inbox 目标是符号链接，拒绝写入: %s", target)
            return False
        if os.path.isfile(target):
            log_info("[通知] inbox 文件已存在，跳过写入: %s", target)
            return True
        # 随机临时名 + O_EXCL：共享 inbox 里预先放同名符号链接不能让我们跟着写
        tmp = os.path.join(inbox_path, f".{stem}.{secrets.token_hex(8)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, target)
        tmp = ""
    except OSError as exc:
        log_warning("[通知] 写入 inbox 失败: %s（%s）", target, exc)
        return False
    finally:
        if tmp:
            with contextlib.suppress(OSError):
                os.remove(tmp)
    log_info("[通知] ✓ 已写入待推送文本: %s", target)
    return True


def _url_ids(url: str) -> set[tuple[str, str]]:
    """从稿件地址里抽出可精确比较的编号，避免用子串把 999 认成 9999。"""
    text = str(url or "")
    ids: set[tuple[str, str]] = set()
    match = _OPUS_PATH_RE.search(text)
    if match:
        ids.add(("opus", match.group(1)))
    match = _CV_PATH_RE.search(text)
    if match:
        ids.add(("cv", match.group(1)))
    match = _DYN_ID_RE.search(text)
    if match:
        ids.add(("opus", match.group(1)))
    return ids


def _url_matches(stored_url: str, article: dict) -> bool:
    stored = short_url(stored_url)
    if not stored:
        return False
    for field in ("url", "view_url", "edit_url"):
        if short_url(article.get(field) or "") == stored:
            return True
    stored_ids = _url_ids(stored_url)
    if not stored_ids:
        return False
    return any(
        stored_ids & _url_ids(str(article.get(field) or ""))
        for field in ("url", "view_url", "edit_url")
    )

def _match_article(platform: dict, articles: list) -> dict | None:
    """只在稿件列表里精确匹配队列条目记录的 cv_id 或 URL；认不出就保留待审核。

    不能用标题+时间窗回退认领：同标题文章的审核状态和链接无法证明属于同一篇稿件，
    认错会把别的稿件状态或链接推出去；缺少身份的条目一律不推送。
    """
    cv_id = platform.get("cv_id")
    if cv_id:
        for article in articles:
            if str(article.get("id")) == str(cv_id):
                return article

    stored_url = str(platform.get("url") or "")
    if stored_url:
        for article in articles:
            if _url_matches(stored_url, article):
                return article
    return None
