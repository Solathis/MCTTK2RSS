"""mcttk/publish/mcbbs/records.py — MCBBS 帖子记录的时间戳、产物反查与清理判据。"""

import contextlib
import glob
import json
import os
import re
import time

from mcttk.publish.mcbbs.forum import _normalize_title
from mcttk.publish.mcbbs.posting import THREAD_TITLE_SUFFIX, _resolve_news_type

# 记录里的时间戳格式（ISO 风格、秒级、本地时间），发帖时间/登记时间/更新时间共用
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S"


def _timestamp() -> str:
    """记录用的本地时间戳（秒级，ISO 风格，便于人眼与排序）。"""
    return time.strftime(TIMESTAMP_FORMAT)


def _parse_timestamp(text: str) -> float | None:
    """解析记录里的时间戳，解析不了返回 None。"""
    try:
        return time.mktime(time.strptime(text or "", TIMESTAMP_FORMAT))
    except (TypeError, ValueError):
        return None


def _record_time(record: dict) -> float | None:
    """记录的「起点」时间：优先发帖时间，其次登记时间。

    刻意不看 `updated_at` —— 它每轮都被刷新，拿它算年龄等于永不过期（这正是审核中的
    帖子被无限重试的原因）。两个字段都没有的老记录由 `_prune_records` 补一次
    `registered_at`，从那一次开始算年龄。
    """
    return (_parse_timestamp(record.get("posted_at") or "")
            or _parse_timestamp(record.get("registered_at") or ""))


def _records_digest(records: dict) -> str:
    """记录内容的指纹：这一轮没改动就不重写文件（每小时一轮，别每次都动磁盘）。"""
    return json.dumps(records, ensure_ascii=False, sort_keys=True)


def _bold_applied(record: dict) -> bool:
    """记录里的 `bold` 是不是「站点上真的加粗着」，而不是登记时的意图。

    `_register_highlight` 按 news_type 直接把 `bold` 写成 True，所以一条从没提交成功、
    后来被判成 gave_up / stale 的待办记录也会带着 `bold=True`。拿它当「加粗中」的凭据，
    这类记录就永远不会被清理。真上过色的记录有两个来源：`_submit_highlight` 成功时写的
    `highlighted_at`，或者 `--index-history` 从版块列表抄下来的 legacy 登记。
    """
    if not record.get("bold"):
        return False
    return bool(record.get("highlighted_at")) or record.get("state") == "legacy"


def _waiting_since(record: dict) -> float | None:
    """「等审核」的起算点：登记（或被重新提升）的时间，不是发帖时间。

    这两个时间必须分开：历史帖的发帖时间可能是几个月前，`max_age_days` 用它判断
    「值不值得管」，而 `max_age_hours` 判断的是「这次等待已经持续多久」，只能从登记算，
    否则把一篇老帖提升上来就等于立刻超时。
    """
    return (_parse_timestamp(record.get("registered_at") or "")
            or _parse_timestamp(record.get("posted_at") or ""))


def _scan_output_titles(save_dir: str) -> dict[str, str]:
    """扫 output 里的新闻 JSON，返回 {归一后标题: stem}。

    帖子标题是「译文标题 + [AI翻译]」，早期帖子可能没有后缀，所以两种写法都收。
    专栏正文产物（*.opus.json）不是新闻元数据，跳过。
    """
    titles: dict[str, str] = {}
    for json_path in sorted(glob.glob(os.path.join(save_dir, "*.json"))):
        stem = os.path.splitext(os.path.basename(json_path))[0]
        if stem.startswith(".") or stem.endswith(".opus"):
            continue
        try:
            with open(json_path, encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        for key in ("translated_title", "title"):
            value = (meta.get(key) or "").strip()
            if not value:
                continue
            for candidate in (f"{value}{THREAD_TITLE_SUFFIX}", value):
                titles.setdefault(_normalize_title(candidate), stem)
    return titles


def _local_news_type(save_dir: str, stem: str) -> str:
    """按产物反推一篇新闻的分类（BBCode 在就用标签，否则只看标题）。"""
    json_path = os.path.join(save_dir, stem + ".json")
    try:
        with open(json_path, encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, json.JSONDecodeError):
        return "normal"
    txt_path = os.path.join(save_dir, stem + ".txt")
    message = ""
    if os.path.isfile(txt_path):
        with open(txt_path, encoding="utf-8") as f:
            message = f.read()
    return _resolve_news_type(
        message,
        (meta.get("title") or "").strip(),
        (meta.get("translated_title") or "").strip(),
    )


_ISO_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_STEM_MONTH_RE = re.compile(
    r"(\d{1,2})_(January|February|March|April|May|June|July|August|September|"
    r"October|November|December)_(\d{4})")
_MONTHS = ("January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December")


def _artifact_release_time(save_dir: str, stem: str) -> float | None:
    """产物的发布时间：先读 JSON 的 release_date，其次从文件名里的日期推。

    只给「多久以前的事就不用管了」这条判断用，时区差几个小时无所谓。两者都没有就
    返回 None（例如早期产物），调用方按「无法判断」处理，不因为算不出年龄就误杀。
    """
    json_path = os.path.join(save_dir, stem + ".json")
    try:
        with open(json_path, encoding="utf-8") as f:
            release = (json.load(f).get("release_date") or "").strip()
    except (OSError, json.JSONDecodeError):
        release = ""
    iso = _ISO_DATE_RE.search(release) or _ISO_DATE_RE.search(stem)
    if iso:
        year, month, day = (int(part) for part in iso.groups())
        with contextlib.suppress(ValueError, OverflowError):
            return time.mktime((year, month, day, 0, 0, 0, 0, 0, -1))
    named = _STEM_MONTH_RE.search(stem)
    if named:
        day, month_name, year = int(named.group(1)), named.group(2), int(named.group(3))
        with contextlib.suppress(ValueError, OverflowError):
            return time.mktime((year, _MONTHS.index(month_name) + 1, day, 0, 0, 0, 0, 0, -1))
    return None
