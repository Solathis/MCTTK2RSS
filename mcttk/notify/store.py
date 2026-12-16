"""mcttk/notify/store.py — 待推送队列、交付账本与进程间锁。"""

import contextlib
import hashlib
import json
import os
import re
import secrets
import time
import urllib.parse

from mcttk.core.log_setup import log_warning
from mcttk.core.utils import load_posted, save_json_atomic
from mcttk.notify.config import _save_dir, ledger_path, pending_path

ENTRY_VERSION = 2
LEDGER_VERSION = 2
PLATFORMS = ("bili", "mcbbs")
_MCBB_THREAD_RE = re.compile(r"/thread-(\d+)(?:[-/?#]|$)")

# 队列与账本是多个进程共享的文件（手动发布与定时任务可能重叠）：读-合并-写必须互斥。
_LOCK_NAME = ".notify_pending.lock"
_LOCK_WAIT_SECONDS = 10.0
_LOCK_STALE_SECONDS = 300.0
_LOCK_POLL_SECONDS = 0.05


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
    """在队列锁内读-改-写账本；mutate 返回 False 表示无需改动，按成功处理。"""
    save_dir = _save_dir(config)
    try:
        with _queue_lock(save_dir):
            ledger = _ensure_ledger_locked(save_dir)
            if ledger is None:
                return False
            if not mutate(ledger):
                return True
            _save_ledger(save_dir, ledger)
            return True
    except OSError as exc:
        log_warning("[通知] 更新通知账本失败: %s（%s）", save_dir, exc)
        return False


def _record_ledger_platforms(config: dict, stem: str, platforms: list[str], reason: str,
                             *, now: float | None = None) -> bool:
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

    return _mutate_ledger(config, mutate)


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

def _still_current(save_dir: str, stem: str, entry: dict) -> bool:
    """交付或丢弃前确认队列里仍是同一条记录，避免把已被替换的稿件实例交出去。"""
    current = load_pending(save_dir)
    return current is not None and current.get(stem) == entry
