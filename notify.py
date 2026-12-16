"""notify.py — 把 MCBBS / B站发布成功的文章在任一平台可访问后写成 pushrelay 的群推送文本。"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import time
import urllib.parse

import requests

from bili.poster import BiliError, build_summary, load_cookies
from log_setup import log_info, log_warning
from poster import build_thread_title, probe_thread
from utils import load_thread_records, save_json_atomic, thread_records_path

MESSAGE_HEADER = "【幻翼块讯 更新】"
PENDING_NAME = ".notify_pending.json"
DEFAULT_SUMMARY_MAX_CHARS = 200
_URL_PREFIX_RE = re.compile(r"^https?://(?:www\.)?", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_OPUS_PATH_RE = re.compile(r"/opus/(\d+)(?=[/?#]|$)")
_CV_PATH_RE = re.compile(r"/read/cv(\d+)(?=[/?#]|$)")
_DYN_ID_RE = re.compile(r"[?&]dyn_id=(\d+)")
_MCBBS_THREAD_RE = re.compile(r"/thread-(\d+)(?:[-/?#]|$)")
# 队列是多个进程共享的文件（手动发布与定时任务可能重叠）：读-合并-写必须互斥。
_LOCK_NAME = ".notify_pending.lock"
_LOCK_WAIT_SECONDS = 10.0
_LOCK_STALE_SECONDS = 300.0
_LOCK_POLL_SECONDS = 0.05
# 单轮回查给 MCBBS 匿名探测的总预算：防止大量待审条目的串行请求吃满调度周期。
_MCBBS_PROBE_BUDGET_SECONDS = 60.0
# _resolve_tids 的「列表新增兜底」是猜的 tid，不能当作群推送的可信链接。
_INFERRED_TID_SOURCE = "列表新增兜底"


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


def _thread_tid(url: str) -> int | None:
    """从 MCBBS 帖子地址里取 tid；非帖子链接返回 None。"""
    match = _MCBBS_THREAD_RE.search(str(url or ""))
    return int(match.group(1)) if match else None


def _mcbbs_base_url(config: dict, url: str = "", stored: str = "") -> str:
    """MCBBS 站点根地址：优先取实际帖子链接的站点，其次发帖时的有效地址，最后配置文件。"""
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme and parsed.netloc:
        # 兼容部署在子路径下的站点（如 https://forum.example/bbs/thread-...）：
        # 去掉 /thread-<tid>... 之后保留前面的部署路径，否则探测会打到根路径。
        prefix = ""
        match = _MCBBS_THREAD_RE.search(parsed.path)
        if match:
            prefix = parsed.path[:match.start()].rstrip("/")
        return f"{parsed.scheme}://{parsed.netloc}{prefix}"
    hint = str(stored or "").strip().rstrip("/")
    if hint:
        return hint
    configured = str(((config or {}).get("mcbbs") or {}).get("base_url") or "").strip().rstrip("/")
    if configured:
        return configured
    return ""


def _mcbbs_visible(config: dict, url: str, stored: str = "") -> bool | None:
    """匿名探测 MCBBS 帖子是否已过审可见；拿不到 tid 或站点地址时返回 None。"""
    tid = _thread_tid(url)
    base_url = _mcbbs_base_url(config, url, stored)
    if not tid or not base_url:
        return None
    return probe_thread(base_url, tid).visible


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


@contextlib.contextmanager
def _queue_lock(save_dir: str):
    """队列读改写用的进程间互斥锁；用目录创建做原子占位，超时释放陈旧锁。"""
    os.makedirs(save_dir, exist_ok=True)
    path = os.path.join(save_dir, _LOCK_NAME)
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    while True:
        try:
            os.mkdir(path)
            break
        except FileExistsError:
            with contextlib.suppress(OSError):
                if time.time() - os.path.getmtime(path) > _LOCK_STALE_SECONDS:
                    os.rmdir(path)
                    continue
            if time.monotonic() >= deadline:
                raise OSError(f"通知队列锁等待超时: {path}") from None
            time.sleep(_LOCK_POLL_SECONDS)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.rmdir(path)


def has_pending(save_dir: str) -> bool:
    """是否有等待审核确认的通知。"""
    return bool(load_pending(save_dir))


def _summary_limit(config: dict | None) -> int:
    try:
        limit = int(_cfg(config).get("summary_max_chars") or DEFAULT_SUMMARY_MAX_CHARS)
    except (TypeError, ValueError):
        return DEFAULT_SUMMARY_MAX_CHARS
    return limit if limit > 0 else DEFAULT_SUMMARY_MAX_CHARS


def enqueue_mcbbs_notification(config: dict, stem: str, json_path: str, url: str, *,
                               base_url: str = "", now: int | None = None) -> bool:
    """MCBBS 发帖成功后登记到待推送队列；与同 stem 的 B站条目合并。"""
    if not is_enabled(config):
        return False
    save_dir = _save_dir(config)
    try:
        with _queue_lock(save_dir):
            pending = load_pending(save_dir)
            if pending is None:
                log_warning("[通知] 待审核队列无法读取，拒绝覆盖，未登记推送: %s", stem)
                return False
            existing = pending.get(stem)
            entry = dict(existing) if isinstance(existing, dict) else {}
            if not entry.get("title"):
                try:
                    with open(json_path, encoding="utf-8") as f:
                        meta = json.load(f)
                except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                    log_warning("[通知] 读取文章 JSON 失败，未登记推送: %s（%s）", json_path, exc)
                    return False
                if not isinstance(meta, dict):
                    log_warning("[通知] 文章 JSON 不是对象，未登记推送: %s", json_path)
                    return False
                title = build_thread_title(meta)
                if not title:
                    log_warning("[通知] 文章缺少标题，未登记推送: %s", stem)
                    return False
                entry["title"] = title
                entry["summary"] = build_summary(meta, _summary_limit(config))

            raw_url = str(url or "").strip()
            entry["mcbbs_posted"] = True
            if _thread_tid(raw_url):
                entry["mcbbs_url"] = raw_url
            else:
                entry["mcbbs_url"] = ""
                log_warning("[通知] MCBBS 发帖结果没有可用的帖子链接，先登记待补: %s", stem)
            hint = str(base_url or "").strip().rstrip("/")
            if not hint:
                hint = _mcbbs_base_url(config, raw_url)
            if hint:
                entry["mcbbs_base_url"] = hint
            if "submitted_at" not in entry:
                entry["submitted_at"] = int(time.time() if now is None else now)

            pending[stem] = entry
            save_pending(save_dir, pending)
    except OSError as exc:
        log_warning("[通知] 登记 MCBBS 待审核推送失败: %s（%s）", stem, exc)
        return False
    log_info("[通知] 已登记 MCBBS 待审核推送: %s（下一轮探测过审后写入 inbox）", stem)
    return True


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
    try:
        with _queue_lock(save_dir):
            pending = load_pending(save_dir)
            if pending is None:
                log_warning("[通知] 待审核队列无法读取，拒绝覆盖，未登记推送: %s", stem)
                return False
            entry = {
                "title": title,
                "summary": summary,
                "cv_id": cv_id,
                "url": url,
                "submitted_at": int(time.time() if now is None else now),
            }
            existing = pending.get(stem)
            if isinstance(existing, dict):
                for key in ("mcbbs_url", "mcbbs_posted", "mcbbs_base_url"):
                    if key in existing:
                        entry[key] = existing[key]
            pending[stem] = entry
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


def _bili_entry_present(entry: dict) -> bool:
    """条目里是否有 B站投稿结果（编号或链接）。"""
    return bool(entry.get("cv_id") or str(entry.get("url") or "").strip())


def _mcbbs_entry_present(entry: dict) -> bool:
    """条目里是否有 MCBBS 发帖结果（链接或已登记待补链接的标记）。"""
    return bool(entry.get("mcbbs_url") or entry.get("mcbbs_posted"))


def _resolve_mcbbs_url(save_dir: str, stem: str, entry: dict, config: dict) -> str:
    """补齐发帖时响应里没带 tid 的 MCBBS 链接：优先队列、其次帖子记录。"""
    stored = str(entry.get("mcbbs_url") or "").strip()
    if _thread_tid(stored):
        return stored
    if not entry.get("mcbbs_posted"):
        return ""
    record = load_thread_records(thread_records_path(save_dir)).get(stem)
    if not isinstance(record, dict):
        return ""
    if record.get("tid_source") == _INFERRED_TID_SOURCE:
        log_warning("[通知] 帖子记录里的链接来自列表兜底推断，不用于群通知: %s", stem)
        return ""
    recorded = str(record.get("url") or "").strip()
    if _thread_tid(recorded):
        return recorded
    tid = record.get("tid")
    try:
        tid_int = int(tid)
    except (TypeError, ValueError):
        return ""
    base_hint = str(entry.get("mcbbs_base_url") or "")
    base_url = _mcbbs_base_url(config, recorded, base_hint)
    if not base_url or tid_int <= 0:
        return ""
    return f"{base_url}/thread-{tid_int}-1-1.html"


def recheck_pending(config: dict, *, poster=None) -> dict:
    """回查待审核队列：任一平台确认可见（B站 state 0/1 或 MCBBS 匿名可见）就写 inbox。"""
    result = {"checked": 0, "queued": 0, "pending": 0, "dropped": 0}
    if not is_enabled(config):
        return result
    save_dir = _save_dir(config)
    pending = load_pending(save_dir)
    if not pending:
        return result  # 空队列或读取失败（已告警）：都不更新队列文件
    result["checked"] = len(pending)

    articles = None
    need_bili = any(
        isinstance(entry, dict) and _bili_entry_present(entry)
        for entry in pending.values()
    )
    if need_bili:
        if poster is None:
            bili_cfg = config.get("bilibili") or {}
            try:
                cookies = load_cookies(bili_cfg)
            except Exception as e:  # noqa: BLE001 - cookie 坏了只影响 B站回查
                log_warning("[通知] B站 cookie 读取失败，跳过 B站 回查: %s", e)
                cookies = {}
            if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
                log_warning("[通知] 缺 B站 cookie，跳过 B站 回查（MCBBS 条目仍按匿名探测处理）")
            else:
                try:
                    from bili.poster import BilibiliPoster

                    poster = BilibiliPoster(bili_cfg, config.get("http") or {})
                except Exception as e:  # noqa: BLE001 - 初始化失败同样只影响 B站回查
                    log_warning("[通知] B站投稿器初始化失败，跳过 B站 回查: %s", e)
        if poster is not None:
            try:
                articles = poster.list_articles()
            except (BiliError, requests.RequestException) as exc:
                log_warning("[通知] 读取 B站稿件列表失败，B站 状态本轮不更新（保留待审核条目）: %s", exc)

    # 列表请求可能耗时数秒，期间其它进程可能登记或替换同 stem 的条目；
    # 处理前重新读取队列，避免用旧快照交付已被替换的稿件或覆盖新登记。
    pending = load_pending(save_dir)
    if not pending:
        return result  # 空队列或读取失败（已告警）：都不更新队列文件
    result["checked"] = len(pending)

    inbox = inbox_dir(config)
    resolved: set[str] = set()
    updated: dict[str, dict] = {}
    probe_deadline = time.monotonic() + _MCBBS_PROBE_BUDGET_SECONDS
    probe_skipped_stems: list[str] = []
    probe_attempted_stems: list[str] = []
    for stem, entry in pending.items():
        if not isinstance(entry, dict):
            if not _still_current(save_dir, stem, entry):
                log_warning("[通知] 待审核条目已被更新，跳过本次处理: %s", stem)
                continue
            log_warning("[通知] 待审核队列条目格式异常，丢弃: %s", stem)
            resolved.add(stem)
            result["dropped"] += 1
            continue

        original = entry
        changed = False
        mcbbs_present = _mcbbs_entry_present(entry)
        mcbbs_url = _resolve_mcbbs_url(save_dir, stem, entry, config) if mcbbs_present else ""
        if mcbbs_present and mcbbs_url != str(entry.get("mcbbs_url") or "").strip():
            entry = dict(entry)
            entry["mcbbs_url"] = mcbbs_url
            changed = True

        bili_present = _bili_entry_present(entry)
        bili_url = str(entry.get("url") or "").strip()
        bili_status = "none"
        if bili_present:
            if articles is None:
                bili_status = "unknown"
            else:
                article = _match_article(entry, articles)
                if article is None:
                    bili_status = "unknown"
                else:
                    state = article.get("state")
                    if state in (0, 1):
                        bili_status = "approved"
                        bili_url = str(article.get("url") or entry.get("url") or "").strip()
                    elif state in (-1, -4):
                        bili_status = "rejected"
                    else:
                        bili_status = "unknown"

        mcbbs_status = "none"
        if mcbbs_present:
            if bili_status == "approved" or not mcbbs_url:
                mcbbs_status = "unknown"
            elif time.monotonic() >= probe_deadline:
                mcbbs_status = "unknown"
                probe_skipped_stems.append(stem)
            else:
                probe_attempted_stems.append(stem)
                visible = _mcbbs_visible(
                    config, mcbbs_url, str(entry.get("mcbbs_base_url") or ""),
                )
                if visible is True:
                    mcbbs_status = "approved"
                elif visible is False:
                    mcbbs_status = "pending"
                else:
                    mcbbs_status = "unknown"

        if bili_status == "rejected":
            if not _still_current(save_dir, stem, original):
                log_warning("[通知] 待审核条目已被更新，跳过本次处理: %s", stem)
                continue
            if mcbbs_present:
                log_warning("[通知] B站稿件未通过或已删除，继续等待 MCBBS 结果: %s", stem)
                entry = dict(entry)
                entry["cv_id"] = None
                entry["url"] = ""
                changed = True
                bili_present = False
                bili_url = ""
            else:
                log_warning("[通知] 稿件未通过或已删除，不推送: %s", stem)
                resolved.add(stem)
                result["dropped"] += 1
                continue

        approved = bili_status == "approved" or mcbbs_status == "approved"
        urls = []
        if bili_present and bili_url:
            urls.append(bili_url)
        if mcbbs_present and mcbbs_url:
            urls.append(mcbbs_url)

        if approved:
            if not urls:
                log_warning("[通知] 已确认发布但拿不到链接，保留到下轮: %s", stem)
                if changed and _still_current(save_dir, stem, original):
                    updated[stem] = entry
                continue
            text = build_message(entry.get("title"), entry.get("summary"), urls=urls)
            try:
                with _queue_lock(save_dir):
                    if not _still_current(save_dir, stem, original):
                        log_warning("[通知] 待审核条目已被更新，跳过本次交付: %s", stem)
                        continue
                    if write_inbox(inbox, stem, text):
                        resolved.add(stem)
                        result["queued"] += 1
                    elif changed and _still_current(save_dir, stem, original):
                        updated[stem] = entry
            except OSError as exc:
                log_warning("[通知] 交付前获取队列锁失败: %s（%s）", stem, exc)
                if changed and _still_current(save_dir, stem, original):
                    updated[stem] = entry
            continue

        if changed and _still_current(save_dir, stem, original):
            updated[stem] = entry

    if probe_skipped_stems:
        log_warning("[通知] MCBBS 可见性探测超过本轮预算，剩余条目留到下轮")
    rotate_probes = bool(probe_skipped_stems and probe_attempted_stems)
    if resolved or updated or rotate_probes:
        try:
            with _queue_lock(save_dir):
                current = load_pending(save_dir)
                if current is None:
                    log_warning("[通知] 写回待审核队列失败（读取失败）: %s", save_dir)
                    result["pending"] = len(pending)
                    return result
                changed_count = 0
                for stem in resolved:
                    if current.get(stem) == pending.get(stem):
                        current.pop(stem, None)
                        changed_count += 1
                for stem, new_entry in updated.items():
                    if current.get(stem) == pending.get(stem):
                        current[stem] = new_entry
                        changed_count += 1
                if rotate_probes:
                    moved = {}
                    for stem in probe_attempted_stems:
                        if stem in current:
                            moved[stem] = current.pop(stem)
                    if moved:
                        current.update(moved)
                        changed_count += 1
                if changed_count:
                    save_pending(save_dir, current)
                result["pending"] = len(current)
        except OSError as exc:
            log_warning("[通知] 写回待审核队列失败: %s（%s）", save_dir, exc)
            result["pending"] = len(pending)
            return result
    else:
        result["pending"] = len(pending)
    log_info("[通知] 审核回查: 检查 %d 条，写入 inbox %d 条，仍在等待 %d 条，丢弃 %d 条",
             result["checked"], result["queued"], result["pending"], result["dropped"])
    return result
