"""mcttk/publish/bili/identity.py — 投稿成功后登记的通知专用稿件身份快照。

通知登记与 `.posted_bili.json` 是两次写盘；多留一份投稿结果快照，通知登记失败时
下一次运行还能凭它补登记，而不用靠标题去猜稿件身份。
"""

import json
import os
import time

from mcttk.core.log_setup import log_warning
from mcttk.core.utils import save_json_atomic
from mcttk.publish.bili.poster import build_summary

POST_IDENTITY_NAME = ".bili_posts.json"


def post_identity_path(save_dir: str) -> str:
    """通知专用 B站投稿身份文件路径。"""
    return os.path.join(save_dir, POST_IDENTITY_NAME)


def load_post_identities(path: str) -> dict:
    """读取投稿身份快照；文件缺失或损坏返回空 dict。"""
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_post_identities(path: str, records: dict) -> None:
    """按 stem 排序后原子写入。"""
    ordered = {stem: records[stem] for stem in sorted(records)}
    save_json_atomic(path, ordered, ".biliidentity-")


def record_post_identity(save_dir: str, stem: str, outcome: dict, *, summary_limit: int,
                         now: float | None = None) -> bool:
    """投稿成功后登记稿件身份与摘要快照；写盘失败只告警，不影响投稿结果。"""
    snapshot = outcome.get("summary_source")
    summary = build_summary(snapshot, summary_limit) if isinstance(snapshot, dict) else ""
    record = {
        "title": str(outcome.get("title") or "").strip(),
        "summary": summary,
        "cv_id": outcome.get("cv_id"),
        "url": str(outcome.get("url") or "").strip(),
        "identity_confirmed": outcome.get("identity_confirmed") is True,
        "pending_review": bool(outcome.get("pending_review")),
        "submit_mode": str(outcome.get("submit_mode") or ""),
        "posted_at": int(time.time() if now is None else now),
    }
    path = post_identity_path(save_dir)
    records = load_post_identities(path)
    records[stem] = record
    try:
        save_post_identities(path, records)
    except OSError:
        log_warning("[B站] 通知稿件身份写入失败: %s", path, exc_info=True)
        return False
    return True
