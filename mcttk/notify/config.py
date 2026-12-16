"""mcttk/notify/config.py — 通知开关、目录与摘要配置。"""

import os

PENDING_NAME = ".notify_pending.json"
LEDGER_NAME = ".notify_ledger.json"
DEFAULT_SUMMARY_MAX_CHARS = 200
DEFAULT_PENDING_MAX_AGE_HOURS = 168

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
