"""mcttk/notify.py — 把 MCBBS / B站发布成功的文章在任一平台可访问后写成 pushrelay 的群推送文本。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse

import requests

from mcttk.core.log_setup import log_info, log_warning
from mcttk.core.utils import load_posted, save_json_atomic
from mcttk.publish.bili.identity import load_post_identities as load_bili_identities
from mcttk.publish.bili.identity import post_identity_path as bili_identity_path
from mcttk.publish.bili.poster import BiliError, build_summary, load_cookies
from mcttk.publish.mcbbs import MCBBSPoster, build_thread_title, probe_thread
from mcttk.publish.mcbbs.config import build_poster_config
from mcttk.publish.mcbbs.forum import _normalize_title, find_thread_tid_by_title
from mcttk.publish.mcbbs.identity import load_post_identities as load_mcbbs_identities
from mcttk.publish.mcbbs.identity import post_identity_path as mcbbs_identity_path

MESSAGE_HEADER = "【幻翼块讯 更新】"
PENDING_NAME = ".notify_pending.json"
LEDGER_NAME = ".notify_ledger.json"
DEFAULT_SUMMARY_MAX_CHARS = 200
DEFAULT_PENDING_MAX_AGE_HOURS = 168
ENTRY_VERSION = 2
LEDGER_VERSION = 2
PLATFORMS = ("bili", "mcbbs")
_URL_PREFIX_RE = re.compile(r"^https?://(?:www\.)?", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_OPUS_PATH_RE = re.compile(r"/opus/(\d+)(?=[/?#]|$)")
_CV_PATH_RE = re.compile(r"/read/cv(\d+)(?=[/?#]|$)")
_DYN_ID_RE = re.compile(r"[?&]dyn_id=(\d+)")
_MCBB_THREAD_RE = re.compile(r"/thread-(\d+)(?:[-/?#]|$)")
# 队列与账本是多个进程共享的文件（手动发布与定时任务可能重叠）：读-合并-写必须互斥。
_LOCK_NAME = ".notify_pending.lock"
_LOCK_WAIT_SECONDS = 10.0
_LOCK_STALE_SECONDS = 300.0
_LOCK_POLL_SECONDS = 0.05
# 单轮回查给 MCBBS 匿名探测的总预算：防止大量待审条目的串行请求吃满调度周期。
_MCBBS_PROBE_BUDGET_SECONDS = 60.0
# 发帖成功后马上登记通知；超过这个时间差的身份记录多半属于同 stem 的上一帖，不能沿用。
_IDENTITY_FRESH_SECONDS = 300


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


def ledger_path(save_dir: str) -> str:
    """通知交付账本：记录已交付的 stem 与各平台上次处理到的位置。"""
    return os.path.join(save_dir, LEDGER_NAME)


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
    match = _MCBB_THREAD_RE.search(str(url or ""))
    return int(match.group(1)) if match else None


def _int_value(value) -> int | None:
    """只接受真正的整数，布尔值与字符串不算（旧配置/手写 JSON 常混进来）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _mcbbs_base_url(config: dict, url: str = "", stored: str = "") -> str:
    """MCBBS 站点根地址：优先取实际帖子链接的站点，其次发帖时的有效地址，最后配置文件。"""
    parsed = urllib.parse.urlsplit(str(url or ""))
    if parsed.scheme and parsed.netloc:
        # 兼容部署在子路径下的站点（如 https://forum.example/bbs/thread-...）：
        # 去掉 /thread-<tid>... 之后保留前面的部署路径，否则探测会打到根路径。
        prefix = ""
        match = _MCBB_THREAD_RE.search(parsed.path)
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


# ── 配置读取 ─────────────────────────────────────────


def summary_limit(config: dict | None) -> int:
    try:
        limit = int(_cfg(config).get("summary_max_chars") or DEFAULT_SUMMARY_MAX_CHARS)
    except (TypeError, ValueError):
        return DEFAULT_SUMMARY_MAX_CHARS
    return limit if limit > 0 else DEFAULT_SUMMARY_MAX_CHARS


_summary_limit = summary_limit


def pending_max_age_hours(config: dict | None) -> int:
    try:
        hours = int(_cfg(config).get("pending_max_age_hours") or DEFAULT_PENDING_MAX_AGE_HOURS)
    except (TypeError, ValueError):
        return DEFAULT_PENDING_MAX_AGE_HOURS
    return hours if hours > 0 else DEFAULT_PENDING_MAX_AGE_HOURS


# ── 文件访问 ─────────────────────────────────────────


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


def _load_ledger_file(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        log_warning("[通知] 通知账本读取失败，本轮不处理通知: %s（%s）", path, exc)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("stems"), dict):
        log_warning("[通知] 通知账本格式异常，本轮不处理通知: %s", path)
        return None
    version = data.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version > LEDGER_VERSION:
        log_warning("[通知] 通知账本版本过新（%s），本轮不处理通知: %s", version, path)
        return None
    data["version"] = LEDGER_VERSION
    return data


def load_ledger(save_dir: str) -> dict | None:
    """读取通知账本；文件缺失返回空账本（不写盘），读取/格式异常返回 None。"""
    path = ledger_path(save_dir)
    if not os.path.isfile(path):
        return {"version": LEDGER_VERSION, "stems": {}}
    return _load_ledger_file(path)


def _save_ledger(save_dir: str, ledger: dict) -> None:
    os.makedirs(save_dir, exist_ok=True)
    save_json_atomic(ledger_path(save_dir), ledger, ".notify-ledger-")


def _posted_stems(save_dir: str, name: str) -> set | None:
    """读取某个平台的已发布记录；文件存在但读坏时返回 None（拿不到基线就别猜）。"""
    path = os.path.join(save_dir, name)
    if not os.path.isfile(path):
        return set()
    try:
        return load_posted(path)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as exc:
        log_warning("[通知] 读取已发布记录失败，无法建立通知基线: %s（%s）", path, exc)
        return None


def _seed_ledger(save_dir: str) -> dict | None:
    """首次引入账本：把历史已发布记录登记为 legacy，避免升级后整批补推旧文章。"""
    mcbbs_posted = _posted_stems(save_dir, ".posted.json")
    bili_posted = _posted_stems(save_dir, ".posted_bili.json")
    if mcbbs_posted is None or bili_posted is None:
        return None
    now = int(time.time())
    stems = {}
    for stem in sorted(mcbbs_posted | bili_posted):
        platforms = {}
        if stem in mcbbs_posted:
            platforms["mcbbs"] = {"at": now, "reason": "legacy"}
        if stem in bili_posted:
            platforms["bili"] = {"at": now, "reason": "legacy"}
        stems[stem] = {"platforms": platforms, "delivery": None}
    return {"version": LEDGER_VERSION, "stems": stems}


def _ensure_ledger_locked(save_dir: str) -> dict | None:
    """在持有队列锁时取得账本；文件缺失则先按历史发布记录建基线。"""
    path = ledger_path(save_dir)
    if os.path.isfile(path):
        return _load_ledger_file(path)
    seeded = _seed_ledger(save_dir)
    if seeded is None:
        return None
    try:
        _save_ledger(save_dir, seeded)
    except OSError as exc:
        log_warning("[通知] 初始化通知账本失败: %s（%s）", path, exc)
        return None
    return seeded


def ensure_baseline(config: dict) -> bool:
    """确保通知账本已建立（首次运行以当前已发布记录为基线）；失败返回 False。"""
    save_dir = _save_dir(config)
    try:
        with _queue_lock(save_dir):
            return _ensure_ledger_locked(save_dir) is not None
    except OSError as exc:
        log_warning("[通知] 初始化通知账本失败: %s（%s）", save_dir, exc)
        return False


@contextlib.contextmanager
def _queue_lock(save_dir: str):
    """队列/账本读改写用的进程间互斥锁；用目录创建做原子占位，超时释放陈旧锁。"""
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


# ── 账本更新 ─────────────────────────────────────────


def _mutate_ledger(config: dict, mutate) -> bool:
    """在队列锁内读-改-写账本；mutate 返回 False 表示无需写盘。"""
    save_dir = _save_dir(config)
    try:
        with _queue_lock(save_dir):
            ledger = _ensure_ledger_locked(save_dir)
            if ledger is None:
                return False
            if not mutate(ledger):
                return False
            _save_ledger(save_dir, ledger)
            return True
    except OSError as exc:
        log_warning("[通知] 更新通知账本失败: %s（%s）", save_dir, exc)
        return False


def _record_ledger_platforms(config: dict, stem: str, platforms: list[str], reason: str,
                             *, now: float | None = None) -> None:
    timestamp = int(time.time() if now is None else now)

    def mutate(ledger: dict) -> bool:
        record = ledger["stems"].get(stem)
        if not isinstance(record, dict):
            record = {"platforms": {}, "delivery": None}
        if record.get("delivery"):
            return False  # 已推送过的 stem 按「每个 stem 只通知一次」不再登记
        entries = record.get("platforms")
        if not isinstance(entries, dict):
            entries = {}
        for platform in platforms:
            entries[platform] = {"at": timestamp, "reason": reason}
        record["platforms"] = entries
        record.setdefault("delivery", None)
        ledger["stems"][stem] = record
        return True

    _mutate_ledger(config, mutate)


def _ledger_delivered(ledger: dict | None, stem: str) -> bool:
    if not isinstance(ledger, dict):
        return False
    record = ledger.get("stems", {}).get(stem)
    return isinstance(record, dict) and bool(record.get("delivery"))


def _ledger_platform_at(ledger: dict | None, stem: str, platform: str) -> float | None:
    if not isinstance(ledger, dict):
        return None
    record = ledger.get("stems", {}).get(stem)
    if not isinstance(record, dict):
        return None
    entries = record.get("platforms")
    if not isinstance(entries, dict):
        return None
    entry = entries.get(platform)
    return _number(entry.get("at")) if isinstance(entry, dict) else None


# ── 队列条目结构 ─────────────────────────────────────


def _content_version(title: str, summary: str) -> str:
    payload = json.dumps([str(title or ""), str(summary or "")], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _new_instance(now: float) -> str:
    return f"{int(now)}-{secrets.token_hex(4)}"


def _platform_data(title: str, summary: str, submitted_at: float, **fields) -> dict:
    data = {
        "title": str(title or ""),
        "summary": str(summary or ""),
        "submitted_at": int(submitted_at),
        "content_version": _content_version(title, summary),
    }
    data.update(fields)
    return data


def _entry_created_at(entry: dict) -> float | None:
    created = _number(entry.get("created_at"))
    if created is not None:
        return created
    values = [
        _number(data.get("submitted_at"))
        for data in (entry.get("platforms") or {}).values()
        if isinstance(data, dict)
    ]
    values = [value for value in values if value is not None]
    return min(values) if values else None


def _migrate_v1_entry(entry: dict, config: dict | None) -> dict | None:
    """把旧版（顶层 cv_id/url/mcbbs_* 字段）条目升级成 v2；升级只发生在内存里。"""
    title = str(entry.get("title") or "")
    summary = str(entry.get("summary") or "")
    submitted = _number(entry.get("submitted_at"))
    submitted_at = submitted if submitted is not None else time.time()
    platforms = {}
    cv_id = entry.get("cv_id")
    url = str(entry.get("url") or "").strip()
    if cv_id or url:
        platforms["bili"] = _platform_data(
            title, summary, submitted_at, cv_id=cv_id, url=url,
            identity_confirmed=bool(cv_id or url),
        )
    mcbbs_url = str(entry.get("mcbbs_url") or "").strip()
    if mcbbs_url or entry.get("mcbbs_posted"):
        base_url = _mcbbs_base_url(
            config or {}, mcbbs_url, stored=str(entry.get("mcbbs_base_url") or ""),
        )
        tid = _thread_tid(mcbbs_url)
        if tid and not mcbbs_url:
            mcbbs_url = f"{base_url}/thread-{tid}-1-1.html" if base_url else ""
        platforms["mcbbs"] = _platform_data(
            title, summary, submitted_at, url=mcbbs_url, tid=tid,
            base_url=base_url, identity_confirmed=bool(tid),
        )
    if not platforms:
        return None
    created = min(_entry_created_at({"platforms": platforms}) or submitted_at, submitted_at)
    return {
        "version": ENTRY_VERSION,
        "instance": str(entry.get("instance") or _new_instance(created)),
        "created_at": int(created),
        "platforms": platforms,
    }


def _normalize_entry(entry, config: dict | None = None) -> dict | None:
    """返回可处理的 v2 条目；无法识别或版本过新返回 None（调用方决定保留还是丢弃）。"""
    if not isinstance(entry, dict):
        return None
    version = entry.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int):
        return None
    if version > ENTRY_VERSION:
        return None
    if version == ENTRY_VERSION:
        platforms = entry.get("platforms")
        if not isinstance(platforms, dict):
            return None
        normalized = dict(entry)
        normalized["platforms"] = {
            name: dict(data) for name, data in platforms.items()
            if name in PLATFORMS and isinstance(data, dict)
        }
        if not normalized["platforms"]:
            return None
        created = _entry_created_at(normalized)
        if created is not None:
            normalized.setdefault("created_at", int(created))
        normalized.setdefault("instance", "")
        return normalized
    return _migrate_v1_entry(entry, config)


def _entry_version_too_new(entry) -> bool:
    if not isinstance(entry, dict):
        return False
    version = entry.get("version", 1)
    return isinstance(version, int) and not isinstance(version, bool) and version > ENTRY_VERSION


def _raw_has_platform(entry, platform: str) -> bool:
    """不升级条目也能判断旧/新条目是否已经包含某个平台（恢复扫描用）。"""
    if not isinstance(entry, dict):
        return False
    version = entry.get("version", 1)
    if version == ENTRY_VERSION and isinstance(entry.get("platforms"), dict):
        return isinstance(entry["platforms"].get(platform), dict)
    if version == 1:
        if platform == "bili":
            return bool(entry.get("cv_id") or str(entry.get("url") or "").strip())
        return bool(entry.get("mcbbs_url") or entry.get("mcbbs_posted"))
    return False


def _platform_present(entry: dict, platform: str) -> bool:
    return isinstance((entry.get("platforms") or {}).get(platform), dict)


def _mcbbs_platform_url(platform: dict) -> str:
    """从 MCBBS 平台快照里拼出可探测的帖子地址。"""
    url = str(platform.get("url") or "").strip()
    if _thread_tid(url):
        return url
    tid = _int_value(platform.get("tid"))
    base_url = str(platform.get("base_url") or "").strip().rstrip("/")
    if tid and tid > 0 and base_url:
        return f"{base_url}/thread-{tid}-1-1.html"
    return ""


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


def _same_identity_title(identity, title: str) -> bool:
    return isinstance(identity, dict) and (
        _normalize_title(str(identity.get("title") or "")) == _normalize_title(title)
    )


def _read_meta(json_path: str) -> dict | None:
    try:
        with open(json_path, encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        log_warning("[通知] 读取文章 JSON 失败，未登记推送: %s（%s）", json_path, exc)
        return None
    if not isinstance(meta, dict):
        log_warning("[通知] 文章 JSON 不是对象，未登记推送: %s", json_path)
        return None
    return meta


# ── 登记 ─────────────────────────────────────────────


def _register_platform(config: dict, stem: str, platform: str, data: dict, *,
                       now: float | None = None) -> bool:
    """把某平台的发布快照合并进待审核队列；已交付的 stem 直接拒绝（每 stem 一次）。"""
    save_dir = _save_dir(config)
    try:
        with _queue_lock(save_dir):
            pending = load_pending(save_dir)
            if pending is None:
                log_warning("[通知] 待审核队列无法读取，拒绝覆盖，未登记推送: %s", stem)
                return False
            ledger = load_ledger(save_dir)
            if ledger is None:
                log_warning("[通知] 通知账本无法读取，拒绝登记推送: %s", stem)
                return False
            if _ledger_delivered(ledger, stem):
                log_warning("[通知] 该 stem 已推送过，按「每个 stem 只通知一次」跳过: %s", stem)
                return False
            raw = pending.get(stem)
            entry = None
            if raw is not None:
                entry = _normalize_entry(raw, config)
                if entry is None:
                    log_warning("[通知] 待审核队列里的 %s 条目无法识别，拒绝覆盖", stem)
                    return False
            if entry is None:
                created = int(time.time() if now is None else now)
                entry = {
                    "version": ENTRY_VERSION,
                    "instance": _new_instance(created),
                    "created_at": created,
                    "platforms": {},
                }
            entry["platforms"][platform] = data
            pending[stem] = entry
            save_pending(save_dir, pending)
    except OSError as exc:
        log_warning("[通知] 登记 %s 推送失败: %s（%s）", platform, stem, exc)
        return False
    return True


def enqueue_mcbbs_notification(config: dict, stem: str, json_path: str, url: str, *,
                               base_url: str = "", now: int | None = None) -> bool:
    """MCBBS 发帖成功后登记到待推送队列；与同 stem 的 B站条目合并。"""
    timestamp = int(time.time() if now is None else now)
    if not is_enabled(config):
        _record_ledger_platforms(config, stem, ["mcbbs"], "notify_disabled", now=timestamp)
        return False
    meta = _read_meta(json_path)
    if meta is None:
        return False
    title = build_thread_title(meta)
    if not title:
        log_warning("[通知] 文章缺少标题，未登记推送: %s", stem)
        return False
    summary = build_summary(meta, summary_limit(config))
    save_dir = _save_dir(config)
    identity = load_mcbbs_identities(mcbbs_identity_path(save_dir)).get(stem)
    if not _same_identity_title(identity, title):
        identity = None
    if identity is not None:
        posted_at = _number(identity.get("posted_at"))
        # 同 stem 上一次发帖留下的身份不能拿来给这次缺 tid 的帖子补链接
        if posted_at is None or abs(timestamp - posted_at) > _IDENTITY_FRESH_SECONDS:
            identity = None
    raw_url = str(url or "").strip()
    identity_url = str((identity or {}).get("url") or "").strip()
    resolved_url = raw_url if _thread_tid(raw_url) else (
        identity_url if _thread_tid(identity_url) else ""
    )
    tid = _thread_tid(resolved_url)
    if tid is None and identity is not None:
        tid = _int_value(identity.get("tid"))
    base_hint = _mcbbs_base_url(
        config, resolved_url or raw_url,
        stored=base_url or str((identity or {}).get("base_url") or ""),
    )
    if tid and not resolved_url and base_hint:
        resolved_url = f"{base_hint}/thread-{tid}-1-1.html"
    identity_confirmed = bool(tid) and (
        _thread_tid(raw_url) is not None or (identity or {}).get("identity_confirmed") is True
    )
    data = _platform_data(
        title, summary, timestamp, url=resolved_url, tid=tid, base_url=base_hint,
        identity_confirmed=identity_confirmed,
    )
    if _register_platform(config, stem, "mcbbs", data, now=timestamp):
        log_info("[通知] 已登记 MCBBS 待审核推送: %s（下一轮探测过审后写入 inbox）", stem)
        return True
    return False


def enqueue_bili_notification(config: dict, stem: str, json_path: str, outcome: dict, *,
                              now: int | None = None) -> bool:
    """投稿成功后登记待审核通知；下一轮 recheck 确认通过后才写入 inbox。"""
    timestamp = int(time.time() if now is None else now)
    if not is_enabled(config):
        if outcome.get("ok"):
            _record_ledger_platforms(config, stem, ["bili"], "notify_disabled", now=timestamp)
        return False
    if not outcome.get("ok"):
        return False
    if str(outcome.get("submit_mode") or "") == "draft":
        _record_ledger_platforms(config, stem, ["bili"], "draft", now=timestamp)
        return False
    if outcome.get("identity_confirmed") is not True:
        log_warning("[通知] 投稿结果未确认稿件身份（可能来自回查推断或响应缺编号），未登记推送: %s", stem)
        _record_ledger_platforms(config, stem, ["bili"], "identity_unconfirmed", now=timestamp)
        return False
    cv_id = outcome.get("cv_id")
    url = str(outcome.get("url") or "")
    if not cv_id and not url:
        log_warning("[通知] 投稿结果缺少稿件编号与链接，无法确认身份，未登记推送: %s", stem)
        _record_ledger_platforms(config, stem, ["bili"], "no_identity", now=timestamp)
        return False

    title = str(outcome.get("title") or "").strip()
    snapshot = outcome.get("summary_source")
    if title and isinstance(snapshot, dict):
        # 用投稿器读到的那份 JSON 快照生成摘要，避免投稿后编辑 JSON 造成新旧内容混用
        summary = build_summary(snapshot, summary_limit(config))
    else:
        meta = _read_meta(json_path)
        if meta is None:
            return False
        title = title or str(meta.get("translated_title") or meta.get("title") or "").strip()
        if not title:
            log_warning("[通知] 文章缺少标题，未登记推送: %s", stem)
            return False
        summary = build_summary(meta, summary_limit(config))
    data = _platform_data(
        title, summary, timestamp, cv_id=cv_id, url=url, identity_confirmed=True,
    )
    if _register_platform(config, stem, "bili", data, now=timestamp):
        log_info("[通知] 已登记待审核推送: %s（下一轮确认审核通过后写入 inbox）", stem)
        return True
    return False


# ── 漏登记恢复 ───────────────────────────────────────


def _recover_platform_data(config: dict, stem: str, platform: str, identity,
                           identity_time: float) -> dict | None:
    save_dir = _save_dir(config)
    if platform == "mcbbs":
        if not isinstance(identity, dict):
            return None
        title = str(identity.get("title") or "").strip()
        if not title:
            return None
        meta = _read_meta(os.path.join(save_dir, f"{stem}.json"))
        summary = build_summary(meta, summary_limit(config)) if meta else ""
        url = str(identity.get("url") or "").strip()
        tid = _int_value(identity.get("tid")) or _thread_tid(url)
        base_url = _mcbbs_base_url(config, url, stored=str(identity.get("base_url") or ""))
        if tid and not url and base_url:
            url = f"{base_url}/thread-{tid}-1-1.html"
        return _platform_data(
            title, summary, identity_time, url=url, tid=tid, base_url=base_url,
            identity_confirmed=identity.get("identity_confirmed") is True,
        )

    if not isinstance(identity, dict):
        return None
    if str(identity.get("submit_mode") or "") != "publish":
        return None
    if identity.get("identity_confirmed") is not True:
        return None
    cv_id = identity.get("cv_id")
    url = str(identity.get("url") or "").strip()
    if not cv_id and not url:
        return None
    title = str(identity.get("title") or "").strip()
    summary = str(identity.get("summary") or "")
    if not title:
        meta = _read_meta(os.path.join(save_dir, f"{stem}.json"))
        if meta is None:
            return None
        title = str(meta.get("translated_title") or meta.get("title") or "").strip()
        if not title:
            return None
        if not summary:
            summary = build_summary(meta, summary_limit(config))
    return _platform_data(
        title, summary, identity_time, cv_id=cv_id, url=url, identity_confirmed=True,
    )


def recover_missing_notifications(config: dict) -> int:
    """扫描「已发布但没有进入待推送队列」的 stem，补登记曾因队列写盘失败漏掉的通知。"""
    save_dir = _save_dir(config)
    if not is_enabled(config):
        return 0
    if not ensure_baseline(config):
        return 0
    pending = load_pending(save_dir)
    ledger = load_ledger(save_dir)
    if pending is None or ledger is None:
        return 0
    recovered = 0
    loads = {
        "mcbbs": (".posted.json", load_mcbbs_identities, mcbbs_identity_path),
        "bili": (".posted_bili.json", load_bili_identities, bili_identity_path),
    }
    for platform, (posted_name, loader, path_builder) in loads.items():
        posted = _posted_stems(save_dir, posted_name)
        if not posted:
            continue
        identities = loader(path_builder(save_dir))
        for stem in sorted(posted):
            if _raw_has_platform(pending.get(stem), platform):
                continue
            record = ledger.get("stems", {}).get(stem)
            if isinstance(record, dict) and record.get("delivery"):
                continue
            identity = identities.get(stem)
            posted_at = _number(identity.get("posted_at")) if isinstance(identity, dict) else None
            if posted_at is None:
                continue
            last = _ledger_platform_at(ledger, stem, platform)
            if last is not None and posted_at <= last:
                continue
            data = _recover_platform_data(config, stem, platform, identity, posted_at)
            if data is None:
                continue
            if _register_platform(config, stem, platform, data, now=posted_at):
                recovered += 1
    if recovered:
        log_info("[通知] 已补登记 %d 条曾漏登记的通知", recovered)
    return recovered


# ── 推送文本与 inbox ─────────────────────────────────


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


# ── 回查 ─────────────────────────────────────────────


def _make_mcbbs_resolver(config: dict, injected):
    """构造按标题补查 tid 的函数；没有账号配置时返回 None（不发起请求）。"""
    if injected is not None:
        return lambda _base_url, title: find_thread_tid_by_title(injected, title)

    state: dict = {"posters": {}, "warned": False}

    def resolve(base_url: str, title: str) -> int | None:
        if not base_url or not title:
            return None
        poster_obj = state["posters"].get(base_url)
        if poster_obj is None:
            poster_cfg = build_poster_config(config)
            if not poster_cfg.get("username") or not poster_cfg.get("password"):
                if not state["warned"]:
                    log_warning("[通知] 缺 MCBBS 账号密码，无法按标题补查待审核帖子的 ID")
                    state["warned"] = True
                return None
            poster_cfg["base_url"] = base_url
            try:
                poster_obj = MCBBSPoster(poster_cfg)
                poster_obj.login()
            except Exception as exc:  # noqa: BLE001 - 补查失败只影响缺 tid 的条目
                log_warning("[通知] MCBBS 登录失败，跳过按标题补查帖子 ID: %s", exc)
                state["posters"][base_url] = False
                return None
            state["posters"][base_url] = poster_obj
        if poster_obj is False:
            return None
        return find_thread_tid_by_title(poster_obj, title)

    return resolve


def _resolve_mcbbs_platform(save_dir: str, stem: str, platform: dict, config: dict,
                            identities: dict, resolver, now: float, max_age_hours: int,
                            created_at: float | None) -> bool:
    """补齐 MCBBS 平台快照的 tid/url：先身份记录，再按标题精确匹配「我的帖子」。"""
    changed = False
    url = str(platform.get("url") or "").strip()
    tid = _int_value(platform.get("tid"))
    if tid is None:
        tid = _thread_tid(url)
    base_url = str(platform.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        base_url = _mcbbs_base_url(config, url, stored="")
    title = str(platform.get("title") or "").strip()
    identity = identities.get(stem)
    if tid is None and _same_identity_title(identity, title):
        id_url = str(identity.get("url") or "").strip()
        tid = _int_value(identity.get("tid")) or _thread_tid(id_url)
        if not base_url:
            base_url = _mcbbs_base_url(config, id_url, stored=str(identity.get("base_url") or ""))
        if not url and _thread_tid(id_url):
            url = id_url
    expired = (
        max_age_hours > 0 and created_at is not None
        and now - created_at > max_age_hours * 3600
    )
    if tid is None and not expired and title and base_url and resolver is not None:
        found = resolver(base_url, title)
        if found:
            tid = found
    if tid and not url and base_url:
        url = f"{base_url}/thread-{tid}-1-1.html"
    if tid is not None and platform.get("tid") != tid:
        platform["tid"] = tid
        changed = True
    if url and platform.get("url") != url:
        platform["url"] = url
        changed = True
    if base_url and platform.get("base_url") != base_url:
        platform["base_url"] = base_url
        changed = True
    return changed


def recheck_pending(config: dict, *, poster=None, mcbbs_poster=None) -> dict:
    """回查待审核队列：任一平台确认可见（B站 state 0/1 或 MCBBS 匿名可见）就写 inbox。"""
    result = {"checked": 0, "queued": 0, "pending": 0, "dropped": 0}
    if not is_enabled(config):
        return result
    save_dir = _save_dir(config)
    if not ensure_baseline(config):
        log_warning("[通知] 通知账本不可用，本轮跳过回查")
        return result
    recover_missing_notifications(config)
    pending = load_pending(save_dir)
    if not pending:
        return result  # 空队列或读取失败（已告警）：都不更新队列文件
    result["checked"] = len(pending)

    ledger = load_ledger(save_dir)
    if ledger is None:
        log_warning("[通知] 通知账本无法读取，本轮跳过回查")
        return result
    max_age_hours = pending_max_age_hours(config)
    now = time.time()
    inbox = inbox_dir(config)

    articles = None
    need_bili = any(
        isinstance(entry, dict) and _raw_has_platform(entry, "bili")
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
                    from mcttk.publish.bili.poster import BilibiliPoster

                    poster = BilibiliPoster(bili_cfg, config.get("http") or {})
                except Exception as e:  # noqa: BLE001 - 初始化失败同样只影响 B站回查
                    log_warning("[通知] B站投稿器初始化失败，跳过 B站 回查: %s", e)
        if poster is not None:
            try:
                articles = poster.list_articles()
            except (BiliError, requests.RequestException) as exc:
                log_warning("[通知] 读取 B站稿件列表失败，B站 状态本轮不更新（保留待审核条目）: %s", exc)

    # 列表/网络请求可能耗时数秒，期间其它进程可能登记或替换同 stem 的条目；
    # 处理前重新读取队列，避免用旧快照交付已被替换的稿件或覆盖新登记。
    pending = load_pending(save_dir)
    if not pending:
        return result  # 空队列或读取失败（已告警）：都不更新队列文件
    result["checked"] = len(pending)
    ledger = load_ledger(save_dir)
    if ledger is None:
        log_warning("[通知] 通知账本无法读取，本轮跳过回查")
        return result

    identities = load_mcbbs_identities(mcbbs_identity_path(save_dir))
    resolver = _make_mcbbs_resolver(config, mcbbs_poster)
    resolved: set[str] = set()
    updated: dict[str, dict] = {}
    probe_deadline = time.monotonic() + _MCBBS_PROBE_BUDGET_SECONDS
    probe_skipped_stems: list[str] = []
    probe_attempted_stems: list[str] = []

    for stem, original in pending.items():
        if not isinstance(original, dict):
            if not _still_current(save_dir, stem, original):
                log_warning("[通知] 待审核条目已被更新，跳过本次处理: %s", stem)
                continue
            log_warning("[通知] 待审核队列条目格式异常，丢弃: %s", stem)
            resolved.add(stem)
            result["dropped"] += 1
            continue
        if _entry_version_too_new(original):
            log_warning("[通知] 待审核条目版本过新，保留不处理: %s", stem)
            continue
        entry = _normalize_entry(original, config)
        if entry is None:
            if not _still_current(save_dir, stem, original):
                log_warning("[通知] 待审核条目已被更新，跳过本次处理: %s", stem)
                continue
            log_warning("[通知] 待审核队列条目格式异常，丢弃: %s", stem)
            resolved.add(stem)
            result["dropped"] += 1
            continue
        if _ledger_delivered(ledger, stem):
            # 上次已写好 inbox 但还没来得及清队列：只清队列，不能再写一遍
            if _still_current(save_dir, stem, original):
                resolved.add(stem)
            continue

        # 旧版条目只在有实际变化（补链接/清理被拒平台等）时写回 v2，避免无谓改写
        changed = False
        created_at = _entry_created_at(entry)

        if _platform_present(entry, "mcbbs"):
            mcbbs_platform = entry["platforms"]["mcbbs"]
            if _resolve_mcbbs_platform(
                save_dir, stem, mcbbs_platform, config, identities, resolver,
                now, max_age_hours, created_at,
            ):
                changed = True

        bili_platform = entry["platforms"].get("bili") if _platform_present(entry, "bili") else None
        mcbbs_platform = entry["platforms"].get("mcbbs") if _platform_present(entry, "mcbbs") else None
        mcbbs_url = _mcbbs_platform_url(mcbbs_platform) if mcbbs_platform else ""

        bili_status = "none"
        bili_url = ""
        if bili_platform is not None:
            bili_url = str(bili_platform.get("url") or "").strip()
            if articles is None:
                bili_status = "unknown"
            else:
                article = _match_article(bili_platform, articles)
                if article is None:
                    bili_status = "unknown"
                else:
                    state = article.get("state")
                    if state in (0, 1):
                        bili_status = "approved"
                        bili_url = str(article.get("url") or bili_url).strip()
                    elif state in (-1, -4):
                        bili_status = "rejected"
                    else:
                        bili_status = "unknown"

        mcbbs_status = "none"
        if mcbbs_platform is not None:
            if bili_status == "approved" or not mcbbs_url:
                mcbbs_status = "unknown"
            elif time.monotonic() >= probe_deadline:
                mcbbs_status = "unknown"
                probe_skipped_stems.append(stem)
            else:
                probe_attempted_stems.append(stem)
                visible = _mcbbs_visible(
                    config, mcbbs_url, str(mcbbs_platform.get("base_url") or ""),
                )
                if visible is True:
                    mcbbs_status = "approved"
                elif visible is False:
                    mcbbs_status = "pending"
                else:
                    mcbbs_status = "unknown"

        if bili_status == "rejected":
            if mcbbs_platform is not None:
                log_warning("[通知] B站稿件未通过或已删除，继续等待 MCBBS 结果: %s", stem)
                # 去掉被拒平台的快照和链接：不能拿未过审版本的文案放行 MCBBS
                entry = dict(entry)
                platforms = dict(entry.get("platforms") or {})
                platforms.pop("bili", None)
                entry["platforms"] = platforms
                changed = True
                _record_ledger_platforms(config, stem, ["bili"], "rejected", now=now)
                bili_platform = None
                bili_url = ""
            else:
                _record_ledger_platforms(config, stem, ["bili"], "rejected", now=now)
                if _still_current(save_dir, stem, original):
                    resolved.add(stem)
                    result["dropped"] += 1
                continue

        approved = bili_status == "approved" or mcbbs_status == "approved"
        expired = (
            max_age_hours > 0 and created_at is not None
            and now - created_at > max_age_hours * 3600
        )
        if expired and not approved:
            platforms = sorted(entry.get("platforms") or {})
            log_warning("[通知] 待推送条目超过 %d 小时仍未确认，移出队列: %s",
                        max_age_hours, stem)
            _record_ledger_platforms(config, stem, platforms, "expired", now=now)
            if _still_current(save_dir, stem, original):
                resolved.add(stem)
                result["dropped"] += 1
            continue

        urls = []
        if bili_platform is not None and bili_url:
            urls.append(bili_url)
        if mcbbs_platform is not None and mcbbs_url:
            urls.append(mcbbs_url)

        if approved:
            if not urls:
                log_warning("[通知] 已确认发布但拿不到链接，保留到下轮: %s", stem)
                if changed and _still_current(save_dir, stem, original):
                    updated[stem] = entry
                continue
            title, summary = _delivery_snapshot(
                entry,
                bili_approved=bili_status == "approved",
                mcbbs_approved=mcbbs_status == "approved",
            )
            text = build_message(title, summary, urls=urls)
            try:
                with _queue_lock(save_dir):
                    if not _still_current(save_dir, stem, original):
                        log_warning("[通知] 待审核条目已被更新，跳过本次交付: %s", stem)
                        continue
                    current_ledger = _ensure_ledger_locked(save_dir)
                    if current_ledger is None:
                        log_warning("[通知] 通知账本不可用，跳过本次交付: %s", stem)
                        continue
                    if _ledger_delivered(current_ledger, stem):
                        resolved.add(stem)
                        continue
                    if write_inbox(inbox, stem, text):
                        record = current_ledger["stems"].get(stem)
                        if not isinstance(record, dict):
                            record = {"platforms": {}, "delivery": None}
                        entries = record.get("platforms")
                        if not isinstance(entries, dict):
                            entries = {}
                        for name in entry.get("platforms") or {}:
                            entries[name] = {"at": int(now), "reason": "delivered"}
                        record["platforms"] = entries
                        record["delivery"] = {
                            "at": int(now),
                            "instance": entry.get("instance") or "",
                            "platforms": sorted(entry.get("platforms") or {}),
                            "inbox": f"{stem}.txt",
                        }
                        current_ledger["stems"][stem] = record
                        try:
                            _save_ledger(save_dir, current_ledger)
                        except OSError as exc:
                            log_warning("[通知] 写入通知账本失败: %s（%s）", stem, exc)
                            if changed and _still_current(save_dir, stem, original):
                                updated[stem] = entry
                            continue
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
