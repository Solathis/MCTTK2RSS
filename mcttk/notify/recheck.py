"""mcttk/notify/recheck.py — 发帖登记、漏登记恢复与审核回查。"""

from __future__ import annotations

import json
import os
import time

import requests

from mcttk.core.log_setup import log_info, log_warning
from mcttk.notify.config import (
    _save_dir,
    inbox_dir,
    is_enabled,
    pending_max_age_hours,
    summary_limit,
)
from mcttk.notify.delivery import (
    _delivery_snapshot,
    _match_article,
    build_message,
    write_inbox,
)
from mcttk.notify.store import (
    _ensure_ledger_locked,
    _entry_created_at,
    _entry_version_too_new,
    _int_value,
    _ledger_delivered,
    _ledger_platform_at,
    _mcbbs_base_url,
    _normalize_entry,
    _number,
    _platform_data,
    _platform_present,
    _posted_stems,
    _queue_lock,
    _raw_has_platform,
    _record_ledger_platforms,
    _register_platform,
    _save_ledger,
    _still_current,
    _thread_tid,
    ensure_baseline,
    load_ledger,
    load_pending,
    save_pending,
)
from mcttk.publish.bili.identity import (
    load_post_identities as load_bili_identities,
)
from mcttk.publish.bili.identity import post_identity_path as bili_identity_path
from mcttk.publish.bili.poster import BiliError, build_summary, load_cookies
from mcttk.publish.mcbbs import MCBBSPoster, build_thread_title, probe_thread
from mcttk.publish.mcbbs.config import build_poster_config
from mcttk.publish.mcbbs.forum import _normalize_title, find_thread_tid_by_title
from mcttk.publish.mcbbs.identity import (
    load_post_identities as load_mcbbs_identities,
)
from mcttk.publish.mcbbs.identity import post_identity_path as mcbbs_identity_path

_MCBBS_PROBE_BUDGET_SECONDS = 60.0
# 发帖成功后马上登记通知；超过这个时间差的身份记录多半属于同 stem 的上一帖，不能沿用。
_IDENTITY_FRESH_SECONDS = 300

def _mcbbs_visible(config: dict, url: str, stored: str = "") -> bool | None:
    """匿名探测 MCBBS 帖子是否已过审可见；拿不到 tid 或站点地址时返回 None。"""
    tid = _thread_tid(url)
    base_url = _mcbbs_base_url(config, url, stored)
    if not tid or not base_url:
        return None
    return probe_thread(base_url, tid).visible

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


def enqueue_mcbbs_notification(config: dict, stem: str, json_path: str, url: str, *,
                               base_url: str = "", now: int | None = None) -> bool:
    """MCBBS 发帖成功后登记到待推送队列；与同 stem 的 B站条目合并。"""
    timestamp = int(time.time() if now is None else now)
    if not is_enabled(config):
        if not _record_ledger_platforms(
            config, stem, ["mcbbs"], "notify_disabled", now=timestamp,
        ):
            log_warning("[通知] 无法写入关闭期抑制记录，后续回查可能重新登记: %s", stem)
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
            recorded = _record_ledger_platforms(
                config, stem, ["bili"], "notify_disabled", now=timestamp,
            )
            if not recorded:
                log_warning("[通知] 无法写入关闭期抑制记录，后续回查可能重新登记: %s", stem)
        return False
    if not outcome.get("ok"):
        return False
    if str(outcome.get("submit_mode") or "") == "draft":
        if not _record_ledger_platforms(config, stem, ["bili"], "draft", now=timestamp):
            log_warning("[通知] 无法写入草稿抑制记录: %s", stem)
        return False
    if outcome.get("identity_confirmed") is not True:
        log_warning("[通知] 投稿结果未确认稿件身份（可能来自回查推断或响应缺编号），未登记推送: %s", stem)
        if not _record_ledger_platforms(
            config, stem, ["bili"], "identity_unconfirmed", now=timestamp,
        ):
            log_warning("[通知] 无法写入未确认身份抑制记录: %s", stem)
        return False
    cv_id = outcome.get("cv_id")
    url = str(outcome.get("url") or "")
    if not cv_id and not url:
        log_warning("[通知] 投稿结果缺少稿件编号与链接，无法确认身份，未登记推送: %s", stem)
        if not _record_ledger_platforms(
            config, stem, ["bili"], "no_identity", now=timestamp,
        ):
            log_warning("[通知] 无法写入无身份抑制记录: %s", stem)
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
            recorded = _record_ledger_platforms(config, stem, ["bili"], "rejected", now=now)
            if not recorded:
                log_warning("[通知] B站拒绝状态写入账本失败: %s", stem)
            if mcbbs_platform is not None:
                if recorded:
                    log_warning("[通知] B站稿件未通过或已删除，继续等待 MCBBS 结果: %s", stem)
                else:
                    # 另一个平台已确认可见时不能被这条拒绝记录卡住；先交付 MCBBS，
                    # 交付成功后账本会记为已推送，后续不会再把 B站平台补回来
                    log_warning("[通知] B站拒绝状态暂未入账，先继续处理 MCBBS: %s", stem)
                # 去掉被拒平台的快照和链接：不能拿未过审版本的文案放行 MCBBS
                entry = dict(entry)
                platforms = dict(entry.get("platforms") or {})
                platforms.pop("bili", None)
                entry["platforms"] = platforms
                changed = True
                bili_platform = None
                bili_url = ""
            elif recorded:
                if _still_current(save_dir, stem, original):
                    resolved.add(stem)
                    result["dropped"] += 1
                continue
            else:
                log_warning("[通知] B站拒绝状态写入账本失败，保留条目下一轮重试: %s", stem)
                if changed and _still_current(save_dir, stem, original):
                    updated[stem] = entry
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
            if not _record_ledger_platforms(config, stem, platforms, "expired", now=now):
                log_warning("[通知] 过期状态写入账本失败，保留条目下一轮重试: %s", stem)
                if changed and _still_current(save_dir, stem, original):
                    updated[stem] = entry
                continue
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
