"""mcttk/publish/mcbbs/identity.py — 发帖成功后登记的通知专用帖子身份。

高亮记录（`.mcbbs_threads.json`）只负责「帖子怎么上色」，会按高亮开关/颜色配置
决定写不写；通知需要的是「这次发的是哪篇帖子、在哪个站点、有没有拿到 tid」，
必须独立持久化，否则高亮关闭时通知会永远补不出链接。
"""

import json
import os
import time

from mcttk.core.log_setup import log_warning
from mcttk.core.utils import save_json_atomic

POST_IDENTITY_NAME = ".mcbbs_posts.json"
TID_SOURCE_RESPONSE = "发帖响应"
TID_SOURCE_LOOKUP = "我的帖子回查"
POST_STATE_POSTED = "posted"
POST_STATE_UNKNOWN = "unknown"


def post_identity_path(save_dir: str) -> str:
    """通知专用 MCBBS 帖子身份文件路径（与高亮记录分开）。"""
    return os.path.join(save_dir, POST_IDENTITY_NAME)


def load_post_identities(path: str) -> dict:
    """读取帖子身份记录；文件缺失或损坏返回空 dict（通知按「没有可信身份」处理）。"""
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_post_identities(path: str, records: dict) -> None:
    """按 stem 排序后原子写入，diff 才稳定。"""
    ordered = {stem: records[stem] for stem in sorted(records)}
    save_json_atomic(path, ordered, ".mcbbsidentity-")


def record_post_identity(save_dir: str, stem: str, *, title: str, base_url: str,
                         result, now: float | None = None,
                         state: str = POST_STATE_POSTED,
                         tid_source: str = TID_SOURCE_RESPONSE) -> bool:
    """发帖成功后登记这次帖子的身份；写盘失败只告警，不影响已经成功的发帖。"""
    record = {
        "title": str(title or "").strip(),
        "base_url": str(base_url or "").strip().rstrip("/"),
        "tid": result.tid,
        "url": result.url if str(result.url or "").startswith("http") else "",
        "needs_audit": bool(result.needs_audit),
        # tid 只有来自发帖响应才算确认；响应没给 tid 时留给通知回查按标题精确补查
        "identity_confirmed": bool(result.tid) and tid_source == TID_SOURCE_RESPONSE,
        "tid_source": tid_source if result.tid else "",
        "posted_at": int(time.time() if now is None else now),
        "state": state,
        "last_error": "",
    }
    path = post_identity_path(save_dir)
    records = load_post_identities(path)
    records[stem] = record
    try:
        save_post_identities(path, records)
    except OSError:
        log_warning("[MCBBS] 通知帖子身份写入失败: %s", path, exc_info=True)
        return False
    return True


def record_unknown_post_identity(save_dir: str, stem: str, *, title: str, base_url: str,
                                 error: str, now: float | None = None,
                                 existing_tids: set[int] | None = None) -> bool:
    """记录一次「发帖请求可能已成功但结果不明」。

    这不是失败记录，而是阻止下一轮自动重发的待核对记录；后续按「我的帖子」
    精确标题回查确认后再升级成 posted。
    """
    record = {
        "title": str(title or "").strip(),
        "base_url": str(base_url or "").strip().rstrip("/"),
        "tid": None,
        "url": "",
        "needs_audit": False,
        "identity_confirmed": False,
        "tid_source": "",
        "posted_at": int(time.time() if now is None else now),
        "state": POST_STATE_UNKNOWN,
        "last_error": str(error or "")[:500],
        # 提交前已有的同标题 tid 快照；下一轮只认快照之外的新帖，缺失（旧记录）就不认领
        "existing_tids": sorted(existing_tids) if existing_tids is not None else None,
    }
    path = post_identity_path(save_dir)
    records = load_post_identities(path)
    records[stem] = record
    try:
        save_post_identities(path, records)
    except OSError:
        log_warning("[MCBBS] 未知发帖结果写入失败: %s", path, exc_info=True)
        return False
    return True


def load_unknown_post_identities(path: str) -> dict:
    """读取仍待回查的未知结果记录。"""
    records = load_post_identities(path)
    return {
        stem: record for stem, record in records.items()
        if isinstance(record, dict) and record.get("state") == POST_STATE_UNKNOWN
    }
