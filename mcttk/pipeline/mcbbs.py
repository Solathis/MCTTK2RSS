"""mcttk/pipeline/mcbbs.py — MCBBS 发帖流程编排。"""

import glob
import json
import os
import time

import mcttk.notify as notify
from mcttk.core.log_setup import elapsed_since, log_error, log_info, log_warning
from mcttk.core.utils import load_posted, load_thread_records, save_posted, thread_records_path
from mcttk.publish.mcbbs.forum import find_new_thread_tid_by_title
from mcttk.publish.mcbbs.identity import (
    TID_SOURCE_LOOKUP,
    PostIdentityLoadError,
    load_post_identities,
    load_unknown_post_identities,
    post_identity_path,
    record_post_identity,
)
from mcttk.publish.mcbbs.models import PostResult
from mcttk.publish.mcbbs.posting import _resolve_news_type


def _backfill_enabled(config: dict) -> bool:
    """是否补发 output 里已生成但没发出去的文章（retry.backfill_unposted）。"""
    return bool((config.get("retry") or {}).get("backfill_unposted", True))


def _collect_unposted(save_dir: str, posted: set, exclude: set | None = None) -> list:
    """收集 output 里「.txt + 同名 .json」且没发布过的文章，按文件名排序（旧→新）。

    post_news_file 要求 BBCode 与元数据成对存在，缺一个就发不了，所以这里一并过滤。
    """
    skip = exclude or set()
    items = []
    for txt_path in sorted(glob.glob(os.path.join(save_dir, "*.txt"))):
        stem = os.path.splitext(os.path.basename(txt_path))[0]
        if stem in posted or stem in skip:
            continue
        json_path = os.path.join(save_dir, stem + ".json")
        if os.path.isfile(json_path):
            items.append((stem, txt_path, json_path))
    return items


def _has_unposted_mcbbs(config: dict) -> bool:
    """没有新文章时是否还有该补发的 MCBBS 文章；main 据此决定要不要跑发布。"""
    if not (config.get("mcbbs") or {}).get("enabled", False):
        return False
    save_dir = config["output"]["save_dir"]
    try:
        unknowns = _pending_mcbbs_unknowns(save_dir)
    except PostIdentityLoadError as e:
        # 进入发布入口时再明确中止；这里不能当成「没有待办」直接跳过
        log_error("[发布] %s", e)
        return True
    if unknowns:
        return True
    if not _backfill_enabled(config):
        return False
    posted = load_posted(os.path.join(save_dir, ".posted.json"))
    return bool(_collect_unposted(save_dir, posted, set(unknowns)))


def _pending_mcbbs_unknowns(save_dir: str) -> dict:
    """发帖结果不明、等待「我的帖子」精确回查的 stem。"""
    return load_unknown_post_identities(post_identity_path(save_dir), strict=True)


def _normalize_base_url(url) -> str:
    return str(url or "").strip().rstrip("/").lower()


def _local_mcbbs_news_type(save_dir: str, stem: str, title: str) -> str | None:
    """从本地产物恢复发帖分类；读不到或正文为空时返回 None，不猜。"""
    json_path = os.path.join(save_dir, stem + ".json")
    txt_path = os.path.join(save_dir, stem + ".txt")
    try:
        with open(json_path, encoding="utf-8") as f:
            meta = json.load(f)
        with open(txt_path, encoding="utf-8") as f:
            message = f.read().strip()
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        log_warning("[发布] 读取本地产物失败，无法确定分类，跳过补高亮登记: %s", stem, exc_info=True)
        return None
    if not message or not isinstance(meta, dict):
        return None
    original_title = str(meta.get("title") or "").strip()
    return _resolve_news_type(message, original_title, title)


def _register_resolved_highlight(poster, save_dir: str, stem: str, result: PostResult,
                                 title: str) -> None:
    """跨轮确认发帖成功后补登记高亮意图；失败不影响已确认的发帖与通知。"""
    news_type = _local_mcbbs_news_type(save_dir, stem, title)
    if news_type is None:
        log_warning("[发布] 无法确认文章分类，跳过补高亮登记: %s", stem)
        return
    try:
        poster._register_highlight(stem, save_dir, result, news_type, title)
    except Exception as e:  # noqa: BLE001 - 高亮登记失败不该回滚已确认的发帖
        log_warning("[发布] 补登记高亮失败（不影响已确认发帖）: %s（%s）", stem, e, exc_info=True)


def _resolve_mcbbs_unknowns(poster, save_dir: str, config: dict, posted: set,
                            poster_state_file: str) -> int:
    """用「我的帖子」精确标题回查结果不明的发帖，确认前绝不让补发队列重发。"""
    resolved = 0
    for stem, record in sorted(_pending_mcbbs_unknowns(save_dir).items()):
        title = str(record.get("title") or "").strip()
        if not title:
            log_warning("[发布] 未知发帖结果缺少标题，无法回查: %s", stem)
            continue
        base_url = str(record.get("base_url") or "").strip().rstrip("/")
        record_base = _normalize_base_url(base_url)
        poster_base = _normalize_base_url(getattr(poster, "base_url", ""))
        if not record_base or not poster_base or record_base != poster_base:
            log_warning("[发布] 发帖记录的站点与当前配置不一致，保留待核对: %s", stem)
            continue
        record_user = str(record.get("username") or "").strip()
        poster_user = str(getattr(poster, "username", "") or "").strip()
        if not record_user or not poster_user or record_user != poster_user:
            log_warning("[发布] 发帖记录的账号与当前配置不一致，保留待核对: %s", stem)
            continue
        record_fid = record.get("forum_fid")
        poster_fid = getattr(poster, "forum_fid", None)
        if (
            not isinstance(record_fid, int) or isinstance(record_fid, bool)
            or not isinstance(poster_fid, int) or isinstance(poster_fid, bool)
            or record_fid != poster_fid
        ):
            log_warning("[发布] 发帖记录的版块与当前配置不一致，保留待核对: %s", stem)
            continue
        snapshot = record.get("existing_tids")
        existing_tids = (
            {tid for tid in snapshot if isinstance(tid, int) and not isinstance(tid, bool)}
            if isinstance(snapshot, list) else None
        )
        tid = find_new_thread_tid_by_title(poster, title, existing_tids, forum_fid=record_fid)
        if not tid:
            log_warning("[发布] 发帖结果仍未确认，保留待核对（不自动重发）: %s | %s", stem, title)
            continue
        url = f"{base_url}/thread-{tid}-1-1.html" if base_url else f"/thread-{tid}-1-1.html"
        result = PostResult(url, tid, False, TID_SOURCE_LOOKUP)
        record_post_identity(
            save_dir, stem, title=title, base_url=base_url, result=result,
            tid_source=TID_SOURCE_LOOKUP,
        )
        _register_resolved_highlight(poster, save_dir, stem, result, title)
        posted.add(stem)
        save_posted(poster_state_file, posted)
        _enqueue_mcbbs_notification(
            config, stem, os.path.join(save_dir, stem + ".json"), url, base_url=base_url,
        )
        resolved += 1
        log_info("[发布] ✓ 发帖结果已回查确认: %s → %s", stem, url)
    return resolved


def _recover_unrecorded_posts(save_dir: str, state_file: str, posted: set) -> int:
    """发帖成功但写 .posted.json 失败：用身份记录的新鲜度补记，避免下一轮重发。

    只在 .posted.json 已存在且身份时间晚于它时补记；用户删掉/清空 .posted.json
    想重新补投时文件不存在或 mtime 更新，不会误拦。
    """
    if not os.path.isfile(state_file):
        return 0
    try:
        mtime = os.path.getmtime(state_file)
    except OSError:
        return 0
    identities = load_post_identities(post_identity_path(save_dir))
    recovered = []
    for stem, record in identities.items():
        if stem in posted or not isinstance(record, dict):
            continue
        if record.get("state", "posted") != "posted":
            continue
        posted_at = record.get("posted_at")
        if isinstance(posted_at, (int, float)) and posted_at >= int(mtime):
            recovered.append(stem)
    if not recovered:
        return 0
    posted.update(recovered)
    save_posted(state_file, posted)
    log_warning("[发布] 发现 %d 篇已发帖但 .posted.json 未记账的文章，已补记: %s",
                len(recovered), "、".join(sorted(recovered)))
    return len(recovered)


def _ensure_posted_file(state_file: str, posted: set) -> bool:
    """首次发帖前先建立 .posted.json；创建失败就不能进入发帖循环。

    身份记录只有在 .posted.json 存在时才能按 mtime 补记；如果首次创建发生在发帖
    之后且失败，下一轮会把缺失的文件当成「一篇都没发过」，把同一篇再发一次。
    """
    if os.path.isfile(state_file):
        return True
    try:
        save_posted(state_file, posted)
    except OSError as e:
        log_error("[发布] 无法创建已发布记录 %s，本轮不发布: %s", state_file, e)
        return False
    log_info("[发布] 已建立已发布记录文件: %s", state_file)
    return True


def _pending_highlights(save_dir: str) -> dict:
    """待补高亮的记录：发帖登记过、但还没设上色的帖子（含还在审核的）。"""
    records = load_thread_records(thread_records_path(save_dir))
    return {stem: rec for stem, rec in records.items() if rec.get("state") == "pending"}


def _has_pending_mcbbs_highlights(config: dict) -> bool:
    """没有新文章时，是否还有待补高亮的帖子要处理。"""
    if not (config.get("mcbbs") or {}).get("enabled", False):
        return False
    return bool(_pending_highlights(config["output"]["save_dir"]))


def _sweep_highlights(poster, save_dir: str) -> dict:
    """处理待补高亮的帖子。补高亮失败只记日志：它不该拖累本轮发帖。"""
    try:
        return poster.process_pending_highlights(thread_records_path(save_dir))
    except Exception as e:  # noqa: BLE001 - 兜底，任何异常都要留在日志里
        log_warning("[发布] 补高亮流程出错（不影响发帖）: %s", e, exc_info=True)
        return {}


def _build_publish_queue(processed: list, save_dir: str, posted: set, config: dict,
                         exclude: set | None = None) -> list:
    """本轮要发布的文章 = 本轮新处理的 + 历史未发布的（受 retry.backfill_unposted 控制）。"""
    queue = list(processed)
    skip = {stem for stem, _, _ in queue} | (exclude or set())
    unposted = _collect_unposted(save_dir, posted, skip)
    if not unposted:
        return queue
    if not _backfill_enabled(config):
        log_warning("[发布] 有 %d 篇已生成但未发布的文章，补发未开启"
                    "（config.json 的 retry.backfill_unposted = false）", len(unposted))
        return queue
    log_info("[发布] 补发 %d 篇已生成但未发布的文章", len(unposted))
    for stem, _txt_path, _json_path in unposted:
        log_info("[发布] 补发: %s", stem)
    queue.extend(unposted)
    return queue


def run_post(processed: list, config: dict, no_image: bool = False, no_json: bool = False,
             config_path: str | None = None) -> dict:
    """执行发布流程

    Returns:
        {"success": int, "failed": int, "urls": [发帖地址...]}
    """
    from mcttk.publish.mcbbs import MCBBSPoster, load_poster_config

    result = {"success": 0, "failed": 0, "urls": []}
    started = time.monotonic()

    if not config.get("mcbbs", {}).get("enabled", False):
        log_warning("[发布] MCBBS 发布未启用（config.json 中 mcbbs.enabled = false），跳过发帖")
        return result

    mcbbs_config = load_poster_config(config_path)
    save_dir = config["output"]["save_dir"]
    poster_state_file = os.path.join(save_dir, ".posted.json")
    posted = load_posted(poster_state_file)
    _recover_unrecorded_posts(save_dir, poster_state_file, posted)
    try:
        unknown_stems = set(_pending_mcbbs_unknowns(save_dir))
    except PostIdentityLoadError as e:
        log_error("[发布] %s，本轮不发布", e)
        return result

    queue = _build_publish_queue(processed, save_dir, posted, config, exclude=unknown_stems)
    pending_highlights = _pending_highlights(save_dir)
    if not queue and not pending_highlights and not unknown_stems:
        log_info("[发布] 没有需要发布的文章")
        return result

    poster = MCBBSPoster(mcbbs_config)
    # 补高亮放在发帖之前：它只在确认过审后才登录，登录失败也不该拖累本轮发帖
    _sweep_highlights(poster, save_dir)
    if not queue and not unknown_stems:
        log_info("[发布] 本轮没有新帖，只处理了待补高亮")
        return result

    log_info("[发布] 目标站点: %s | 版块 fid=%s | 待发布 %d 篇",
             mcbbs_config.get("base_url"), mcbbs_config.get("forum_fid"), len(queue))

    login_started = time.monotonic()
    try:
        poster.login()
    except Exception as e:
        log_error("[发布] MCBBS 登录失败，本次不发布: %s", e, exc_info=True)
        result["failed"] = len(queue)
        return result
    log_info("[发布] 登录成功，用时 %s", elapsed_since(login_started))

    if unknown_stems:
        _resolve_mcbbs_unknowns(poster, save_dir, config, posted, poster_state_file)
    if not queue:
        log_info("[发布] 本轮没有新帖，只处理了待回查/待补高亮")
        return result
    if not _ensure_posted_file(poster_state_file, posted):
        result["failed"] = len(queue)
        return result

    for index, (stem, txt_path, json_path) in enumerate(queue, 1):
        post_started = time.monotonic()
        log_info("[发布] %d/%d 开始发帖: %s", index, len(queue), stem)
        try:
            url = poster.post_news_file(stem, txt_path, json_path, save_dir,
                                        no_image=no_image, attach_json=not no_json)
            posted.add(stem)
            save_posted(poster_state_file, posted)
            result["success"] += 1
            result["urls"].append(url)
            _enqueue_mcbbs_notification(
                config, stem, json_path, url, base_url=str(mcbbs_config.get("base_url") or ""),
            )
            log_info("[发布] ✓ 发帖成功: %s（用时 %s）", url, elapsed_since(post_started))
            time.sleep(3)  # 发帖间隔，避免被封
        except Exception as e:
            result["failed"] += 1
            log_error("[发布] ✗ 发帖失败: %s | %s（用时 %s）",
                      stem, e, elapsed_since(post_started), exc_info=True)

    log_info("[发布] 发布完成: 成功 %d，失败 %d，用时 %s",
             result["success"], result["failed"], elapsed_since(started))
    for url in result["urls"]:
        log_info("[发布] 帖子地址: %s", url)
    return result


def run_post_only(config: dict, config_path: str | None = None, no_image: bool = False,
                  no_json: bool = False) -> dict:
    """仅发布 output 目录中未发布的文件"""
    from mcttk.publish.mcbbs import MCBBSPoster, load_poster_config

    result = {"success": 0, "failed": 0, "urls": []}
    started = time.monotonic()

    mcbbs_config = load_poster_config(config_path)
    if not config.get("mcbbs", {}).get("enabled", False):
        log_warning("[发布] MCBBS 发布未启用（config.json 中 mcbbs.enabled = false）")
        return result

    save_dir = config["output"]["save_dir"]

    try:
        unknown_stems = set(_pending_mcbbs_unknowns(save_dir))
    except PostIdentityLoadError as e:
        log_error("[发布] %s，本轮不发布", e)
        return result
    all_news = _collect_unposted(save_dir, set(), unknown_stems)
    pending_highlights = _pending_highlights(save_dir)

    # 没有新帖但有待补高亮时也要往下走：高亮补做只需要登录，不发帖
    if not all_news and not pending_highlights and not unknown_stems:
        log_warning("[发布] output 目录没有可发布的新闻文件（需要 .txt + 同名 .json）: %s", save_dir)
        return result

    # 使用 poster 的状态文件
    poster_state_file = os.path.join(save_dir, ".posted.json")
    posted = load_posted(poster_state_file)
    _recover_unrecorded_posts(save_dir, poster_state_file, posted)
    pending = [(s, t, j) for s, t, j in all_news if s not in posted]

    if not pending and not pending_highlights and not unknown_stems:
        log_info("[发布] 所有 %d 个文件已发布过，无需处理", len(all_news))
        return result

    poster = MCBBSPoster(mcbbs_config)
    _sweep_highlights(poster, save_dir)
    if not pending and not unknown_stems:
        log_info("[发布] 本轮没有待发布的文件，只处理了待补高亮")
        return result

    log_info("[发布] 待发布: %d 个（共 %d 个文件，已发布 %d 个）",
             len(pending), len(all_news), len(all_news) - len(pending))

    login_started = time.monotonic()
    try:
        poster.login()
    except Exception as e:
        log_error("[发布] MCBBS 登录失败，本次不发布: %s", e, exc_info=True)
        result["failed"] = len(pending)
        return result
    log_info("[发布] 登录成功，用时 %s", elapsed_since(login_started))

    if unknown_stems:
        _resolve_mcbbs_unknowns(poster, save_dir, config, posted, poster_state_file)
    if not pending:
        log_info("[发布] 本轮没有待发布的文件，只处理了待回查/待补高亮")
        return result
    if not _ensure_posted_file(poster_state_file, posted):
        result["failed"] = len(pending)
        return result

    for index, (stem, txt_path, json_path) in enumerate(pending, 1):
        post_started = time.monotonic()
        log_info("[发布] %d/%d 开始发帖: %s", index, len(pending), stem)
        try:
            url = poster.post_news_file(
                stem, txt_path, json_path, save_dir,
                no_image=no_image, attach_json=not no_json,
            )
            posted.add(stem)
            save_posted(poster_state_file, posted)
            result["success"] += 1
            result["urls"].append(url)
            _enqueue_mcbbs_notification(
                config, stem, json_path, url, base_url=str(mcbbs_config.get("base_url") or ""),
            )
            log_info("[发布] ✓ 发帖成功: %s（用时 %s）", url, elapsed_since(post_started))
            time.sleep(3)
        except Exception as e:
            result["failed"] += 1
            log_error("[发布] ✗ 发帖失败: %s | %s（用时 %s）",
                      stem, e, elapsed_since(post_started), exc_info=True)

    log_info("[发布] 发布完成: 成功 %d，失败 %d，用时 %s",
             result["success"], result["failed"], elapsed_since(started))
    for url in result["urls"]:
        log_info("[发布] 帖子地址: %s", url)
    return result


def _enqueue_mcbbs_notification(config: dict, stem: str, json_path: str, url: str, *,
                                base_url: str = "") -> None:
    """MCBBS 发帖成功后登记推送；通知登记失败不影响已成功的发帖结果。"""
    try:
        notify.enqueue_mcbbs_notification(config, stem, json_path, url, base_url=base_url)
    except Exception as e:  # noqa: BLE001 - 通知只是附加动作，不能把发帖记成失败
        log_warning("[通知] 登记 MCBBS 推送失败（不影响发帖）: %s（%s）", stem, e)
