"""mcttk/publish/mcbbs/identity.py — 发帖成功后登记的通知专用帖子身份。

高亮记录（`.mcbbs_threads.json`）只负责「帖子怎么上色」，会按高亮开关/颜色配置
决定写不写；通知需要的是「这次发的是哪篇帖子、在哪个站点、有没有拿到 tid」，
必须独立持久化，否则高亮关闭时通知会永远补不出链接。
"""

import contextlib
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


class PostIdentityLoadError(ValueError):
    """帖子身份记录读取/格式错误；发布决策必须中止，不能当成空记录。"""


def post_identity_path(save_dir: str) -> str:
    """通知专用 MCBBS 帖子身份文件路径（与高亮记录分开）。"""
    return os.path.join(save_dir, POST_IDENTITY_NAME)


def load_post_identities(path: str, *, strict: bool = False) -> dict:
    """读取帖子身份记录。

    默认对损坏文件返回空 dict（通知按「没有可信身份」处理）；发布决策使用
    `strict=True`：只有文件不存在才返回空，存在但读不了/格式错时抛错，避免把
    unknown 记录当成不存在而重新发帖。
    """
    if not os.path.exists(path):
        return {}
    if not os.path.isfile(path):
        if strict:
            raise PostIdentityLoadError(f"帖子身份记录不是普通文件: {path}")
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        if strict:
            raise PostIdentityLoadError(f"读取帖子身份记录失败: {path}（{e}）") from e
        return {}
    if not isinstance(data, dict):
        if strict:
            raise PostIdentityLoadError(f"帖子身份记录格式错误（应为对象）: {path}")
        return {}
    return data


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
    try:
        records = load_post_identities(path, strict=True)
    except PostIdentityLoadError:
        log_warning("[MCBBS] 帖子身份记录读取失败，无法登记已发布身份: %s", path, exc_info=True)
        return False
    records[stem] = record
    try:
        save_post_identities(path, records)
    except OSError:
        log_warning("[MCBBS] 通知帖子身份写入失败: %s", path, exc_info=True)
        return False
    return True


def record_unknown_post_identity(save_dir: str, stem: str, *, title: str, base_url: str,
                                 error: str, now: float | None = None,
                                 existing_tids: set[int] | None = None,
                                 username: str = "",
                                 forum_fid: int | None = None) -> bool:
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
        # 记录发帖时的账号/版块，后续回查只认属于同账号、同版块的证据
        "username": str(username or "").strip(),
        "forum_fid": forum_fid,
    }
    path = post_identity_path(save_dir)
    try:
        records = load_post_identities(path, strict=True)
    except PostIdentityLoadError:
        log_warning("[MCBBS] 帖子身份记录读取失败，无法登记未知结果: %s", path, exc_info=True)
        return False
    records[stem] = record
    try:
        save_post_identities(path, records)
    except OSError:
        log_warning("[MCBBS] 未知发帖结果写入失败: %s", path, exc_info=True)
        return False
    return True


def clear_unknown_post_identity(save_dir: str, stem: str) -> bool:
    """明确失败（确定没有建帖）后清除本次预置的 unknown 记录。

    读取或写盘失败时保留原记录：宁可多拦一轮，也不能在状态不明时放行重发。
    """
    path = post_identity_path(save_dir)
    try:
        records = load_post_identities(path, strict=True)
    except PostIdentityLoadError:
        log_warning("[MCBBS] 帖子身份记录读取失败，保留预置结果: %s", path, exc_info=True)
        return False
    record = records.get(stem)
    if not isinstance(record, dict) or record.get("state") != POST_STATE_UNKNOWN:
        return True
    records.pop(stem)
    try:
        if records:
            save_post_identities(path, records)
        else:
            with contextlib.suppress(FileNotFoundError):
                os.remove(path)
    except OSError:
        log_warning("[MCBBS] 清除预置 unknown 记录失败，保留该记录: %s", path, exc_info=True)
        return False
    return True


def load_unknown_post_identities(path: str, *, strict: bool = False) -> dict:
    """读取仍待回查的未知结果记录。"""
    records = load_post_identities(path, strict=strict)
    return {
        stem: record for stem, record in records.items()
        if isinstance(record, dict) and record.get("state") == POST_STATE_UNKNOWN
    }
