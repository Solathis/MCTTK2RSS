"""notify.py — 把 B站专栏投稿成功的文章在审核通过后写成 pushrelay 的群推送文本。"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import time

import requests

from bili.poster import BiliError, build_summary, load_cookies
from log_setup import log_info, log_warning
from utils import save_json_atomic

MESSAGE_HEADER = "【B站专栏更新】"
PENDING_NAME = ".notify_pending.json"
DEFAULT_SUMMARY_MAX_CHARS = 200
_URL_PREFIX_RE = re.compile(r"^https?://(?:www\.)?", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_OPUS_PATH_RE = re.compile(r"/opus/(\d+)(?=[/?#]|$)")
_CV_PATH_RE = re.compile(r"/read/cv(\d+)(?=[/?#]|$)")
_DYN_ID_RE = re.compile(r"[?&]dyn_id=(\d+)")


def _cfg(config: dict | None) -> dict:
    return (config or {}).get("notify") or {}


def is_enabled(config: dict | None) -> bool:
    """是否开启群推送文本写入。"""
    return bool(_cfg(config).get("enabled", False))


def _save_dir(config: dict) -> str:
    return str((config.get("output") or {}).get("save_dir") or "output")


def inbox_dir(config: dict) -> str:
    """pushrelay 的 inbox 目录；相对路径按 output.save_dir 解析。"""
    raw = str(_cfg(config).get("inbox_dir") or "notify/inbox")
    if os.path.isabs(raw):
        return raw
    return os.path.join(_save_dir(config), raw)


def pending_path(save_dir: str) -> str:
    """待审核通知队列文件的路径（与 .posted_bili.json 同级）。"""
    return os.path.join(save_dir, PENDING_NAME)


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


def build_message(title: str, summary: str, url: str | None = None) -> str:
    """拼群推送纯文本，格式与实测送达的样例一致。"""
    title = _inline_text(title)
    summary = _inline_text(summary)
    link = short_url(url or "")
    body = "\n".join(part for part in (MESSAGE_HEADER, title) if part)
    if summary:
        body += "\n\n" + summary
    if link:
        body += "\n\n" + link
    return body


def load_pending(save_dir: str) -> dict | None:
    """读取待审核通知队列；文件不存在返回空字典，读取或格式异常返回 None 并告警。"""
    path = pending_path(save_dir)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        log_warning("[通知] 待审核队列读取失败，本次不更新队列: %s（%s）", path, exc)
        return None
    if not isinstance(data, dict):
        log_warning("[通知] 待审核队列格式异常（顶层必须是对象），本次不更新队列: %s", path)
        return None
    return data


def save_pending(save_dir: str, pending: dict) -> None:
    """原子写回待审核通知队列。"""
    os.makedirs(save_dir, exist_ok=True)
    save_json_atomic(pending_path(save_dir), pending, ".notify-")


def has_pending(save_dir: str) -> bool:
    """是否有等待审核确认的通知。"""
    return bool(load_pending(save_dir))


def _summary_limit(config: dict | None) -> int:
    try:
        limit = int(_cfg(config).get("summary_max_chars") or DEFAULT_SUMMARY_MAX_CHARS)
    except (TypeError, ValueError):
        return DEFAULT_SUMMARY_MAX_CHARS
    return limit if limit > 0 else DEFAULT_SUMMARY_MAX_CHARS


def enqueue_bili_notification(config: dict, stem: str, json_path: str, outcome: dict, *,
                              now: int | None = None) -> bool:
    """投稿成功后登记待审核通知；下一轮 recheck 确认通过后才写入 inbox。"""
    if not is_enabled(config):
        return False
    if not outcome.get("ok"):
        return False
    if str(outcome.get("submit_mode") or "") == "draft":
        return False
    if outcome.get("identity_confirmed") is not True:
        log_warning("[通知] 投稿结果未确认稿件身份（可能来自回查推断或响应缺编号），未登记推送: %s", stem)
        return False
    cv_id = outcome.get("cv_id")
    url = str(outcome.get("url") or "")
    if not cv_id and not url:
        log_warning("[通知] 投稿结果缺少稿件编号与链接，无法确认身份，未登记推送: %s", stem)
        return False

    title = str(outcome.get("title") or "").strip()
    snapshot = outcome.get("summary_source")
    if title and isinstance(snapshot, dict):
        # 用投稿器读到的那份 JSON 快照生成摘要，避免投稿后编辑 JSON 造成新旧内容混用
        summary = build_summary(snapshot, _summary_limit(config))
    else:
        try:
            with open(json_path, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            log_warning("[通知] 读取文章 JSON 失败，未登记推送: %s（%s）", json_path, exc)
            return False
        if not isinstance(meta, dict):
            log_warning("[通知] 文章 JSON 不是对象，未登记推送: %s", json_path)
            return False
        title = title or str(meta.get("translated_title") or meta.get("title") or "").strip()
        if not title:
            log_warning("[通知] 文章缺少标题，未登记推送: %s", stem)
            return False
        summary = build_summary(meta, _summary_limit(config))
    save_dir = _save_dir(config)
    pending = load_pending(save_dir)
    if pending is None:
        log_warning("[通知] 待审核队列无法读取，拒绝覆盖，未登记推送: %s", stem)
        return False
    pending[stem] = {
        "title": title,
        "summary": summary,
        "cv_id": cv_id,
        "url": url,
        "submitted_at": int(time.time() if now is None else now),
    }
    try:
        save_pending(save_dir, pending)
    except OSError as exc:
        log_warning("[通知] 登记待审核推送失败: %s（%s）", stem, exc)
        return False
    log_info("[通知] 已登记待审核推送: %s（下一轮确认审核通过后写入 inbox）", stem)
    return True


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


def _still_current(save_dir: str, stem: str, entry: dict) -> bool:
    """交付或丢弃前确认队列里仍是同一条记录，避免把已被替换的稿件实例交出去。"""
    current = load_pending(save_dir)
    return current is not None and current.get(stem) == entry


def _match_article(entry: dict, articles: list) -> dict | None:
    """只在稿件列表里精确匹配队列条目记录的 cv_id 或 URL；认不出就保留待审核。

    不能用标题+时间窗回退认领：同标题文章的审核状态和链接无法证明属于同一篇稿件，
    认错会把别的稿件状态或链接推出去；缺少身份的条目一律不推送。
    """
    cv_id = entry.get("cv_id")
    if cv_id:
        for article in articles:
            if str(article.get("id")) == str(cv_id):
                return article

    stored_url = str(entry.get("url") or "")
    if stored_url:
        for article in articles:
            if _url_matches(stored_url, article):
                return article
    return None


def recheck_pending(config: dict, *, poster=None) -> dict:
    """回查待审核队列：只有确认稿件已发布（state 0/1）才写入 inbox。"""
    result = {"checked": 0, "queued": 0, "pending": 0, "dropped": 0}
    if not is_enabled(config):
        return result
    save_dir = _save_dir(config)
    pending = load_pending(save_dir)
    if not pending:
        return result  # 空队列或读取失败（已告警）：都不更新队列文件
    result["checked"] = len(pending)

    if poster is None:
        bili_cfg = config.get("bilibili") or {}
        cookies = load_cookies(bili_cfg)
        if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
            log_warning("[通知] 缺 B站 cookie，跳过待审核回查（保留 %d 条待审核）", len(pending))
            result["pending"] = len(pending)
            return result
        from bili.poster import BilibiliPoster

        poster = BilibiliPoster(bili_cfg, config.get("http") or {})

    try:
        articles = poster.list_articles()
    except (BiliError, requests.RequestException) as exc:
        log_warning("[通知] 读取 B站稿件列表失败，待审核 %d 条保留到下轮: %s", len(pending), exc)
        result["pending"] = len(pending)
        return result

    # 列表请求可能耗时数秒，期间其它进程可能登记或替换同 stem 的条目；
    # 处理前重新读取队列，避免用旧快照交付已被替换的稿件或覆盖新登记。
    pending = load_pending(save_dir)
    if not pending:
        return result  # 空队列或读取失败（已告警）：都不更新队列文件
    result["checked"] = len(pending)

    inbox = inbox_dir(config)
    resolved: set[str] = set()
    for stem, entry in pending.items():
        if not isinstance(entry, dict):
            if not _still_current(save_dir, stem, entry):
                log_warning("[通知] 待审核条目已被更新，跳过本次处理: %s", stem)
                continue
            log_warning("[通知] 待审核队列条目格式异常，丢弃: %s", stem)
            resolved.add(stem)
            result["dropped"] += 1
            continue

        article = _match_article(entry, articles)
        if article is None:
            continue

        state = article.get("state")
        if state in (0, 1):
            url = article.get("url") or entry.get("url") or ""
            if not url:
                log_warning("[通知] 稿件已发布但拿不到链接，保留到下轮: %s", stem)
                continue
            if not _still_current(save_dir, stem, entry):
                log_warning("[通知] 待审核条目已被更新，跳过本次交付: %s", stem)
                continue
            text = build_message(entry.get("title"), entry.get("summary"), url)
            if write_inbox(inbox, stem, text):
                resolved.add(stem)
                result["queued"] += 1
            continue

        if state in (-1, -4):
            if not _still_current(save_dir, stem, entry):
                log_warning("[通知] 待审核条目已被更新，跳过本次丢弃: %s", stem)
                continue
            log_warning("[通知] 稿件未通过或已删除（state=%s %s），不推送: %s",
                        state, article.get("state_desc"), stem)
            resolved.add(stem)
            result["dropped"] += 1

    if resolved:
        current = load_pending(save_dir)
        if current is None:
            log_warning("[通知] 写回待审核队列失败（读取失败）: %s", save_dir)
            result["pending"] = len(pending)
            return result
        removed = 0
        for stem in resolved:
            if current.get(stem) == pending.get(stem):
                current.pop(stem, None)
                removed += 1
        if removed:
            try:
                save_pending(save_dir, current)
            except OSError as exc:
                log_warning("[通知] 写回待审核队列失败: %s（%s）", save_dir, exc)
                result["pending"] = len(pending)
                return result
        result["pending"] = len(current)
    else:
        result["pending"] = len(pending)
    log_info("[通知] 审核回查: 检查 %d 条，写入 inbox %d 条，仍在等待 %d 条，丢弃 %d 条",
             result["checked"], result["queued"], result["pending"], result["dropped"])
    return result
