"""mcttk/publish/mcbbs/cli.py — MCBBS 独立命令行入口（发帖 / 补高亮 / 历史登记）。"""

import argparse
import glob
import json
import os
import sys
import time

import requests

from mcttk.core.log_setup import log_error, log_info, log_warning, setup_logging
from mcttk.core.utils import (
    find_image,
    load_dotenv,
    load_posted,
    load_thread_records,
    save_posted,
    thread_records_path,
)
from mcttk.publish.mcbbs.config import highlight_color_index, load_poster_config
from mcttk.publish.mcbbs.identity import (
    PostIdentityLoadError,
    load_unknown_post_identities,
    post_identity_path,
)
from mcttk.publish.mcbbs.login import _login_config_hint
from mcttk.publish.mcbbs.poster import MCBBSPoster
from mcttk.publish.mcbbs.posting import _CATEGORY_GROUP, detect_module_type
from mcttk.publish.mcbbs.records import _timestamp


def _enqueue_notify_after_post(config: dict, stem: str, json_path: str, url: str,
                               news_dir: str) -> None:
    """独立 MCBBS CLI 发帖成功后补登群推送；失败只告警，不影响已成功的发帖。"""
    try:
        from mcttk.notify import enqueue_mcbbs_notification

        enqueue_config = {
            "notify": config.get("notify") or {},
            "output": {**(config.get("output") or {}), "save_dir": news_dir},
            "mcbbs": {"base_url": config.get("base_url") or ""},
        }
        enqueue_mcbbs_notification(
            enqueue_config, stem, json_path, url, base_url=config.get("base_url") or "",
        )
    except Exception as e:  # noqa: BLE001 - 通知只是附加动作，不能把发帖记成失败
        log_warning("[通知] 登记 MCBBS 推送失败（不影响发帖）: %s（%s）", stem, e)


# ── CLI 入口 ─────────────────────────────────────────

def _preview_records(records_path: str, state: str, limit: int | None = None) -> int:
    """打印指定状态的帖子记录（--dry-run 用），返回条数。"""
    records = [rec for rec in load_thread_records(records_path).values()
               if rec.get("state") == state]
    records.sort(key=lambda rec: int(rec.get("tid") or 0), reverse=True)
    if limit is not None:
        records = records[:max(limit, 0)]
    for rec in records:
        color = rec.get("color") or ""
        index = highlight_color_index(color)
        color_hint = f"{color}（色号 {index}）" if index else (color or "无颜色")
        log_info("  tid=%s | %s | %s | %s | %s", rec.get("tid"), color_hint,
                 "加粗" if rec.get("bold") else "不加粗", state, rec.get("title", ""))
    log_info("[Dry Run] state=%s 共 %d 条", state, len(records))
    return len(records)


def _targeted_exit_code(stats: dict) -> int:
    """单篇高亮命令的退出码：只有「真的设上了」才算成功。

    `failed` 只统计站点拒绝/请求出错那两类；记录过期（stale）、等审核超时（gave_up）、
    落在排除版块（dropped）都不加 `failed`，只判它会让没生效的单篇验证也以 0 退出，
    在脚本里等于谎报成功。
    """
    applied = int(stats.get("highlighted") or 0)
    return 0 if applied and not stats.get("failed") else 1


def _run_highlight_cli(args, config: dict, news_dir: str, records_path: str) -> int:
    """--highlight-only / --index-history / --highlight-legacy 的入口，都不发帖。"""
    if not os.path.isdir(news_dir):
        log_error(f"[!] 新闻目录不存在: {news_dir}")
        return 1

    if args.index_history and (not config.get("username") or not config.get("password")):
        log_error("[!] 未配置 MCBBS 账号密码！%s", _login_config_hint(config))
        return 1

    poster = MCBBSPoster(config)

    if args.highlight_status:
        stats = poster.highlight_status(records_path)
        # 读不到版块列表时 highlight_status 什么都没查（checked=0），别报成功
        return 0 if stats.get("checked") else 1

    if args.reconcile_bold:
        try:
            stats = poster.reconcile_bold(records_path, dry_run=args.dry_run)
        except Exception as e:
            log_error(f"[!] 加粗收敛失败: {e}")
            return 1
        return 0 if stats.get("ok") else 1

    if args.highlight_stem:
        records = load_thread_records(records_path)
        record = records.get(args.highlight_stem)
        if record is None:
            log_error("[!] 记录里没有这篇：%s", args.highlight_stem)
            return 1
        if args.bold:
            record["bold"] = True
        elif args.no_bold:
            record["bold"] = False
        if args.dry_run:
            color = record.get("color") or ""
            log_info("[Dry Run] 将提交: tid=%s | %s（色号 %s）| %s | %s",
                     record.get("tid"), color, highlight_color_index(color),
                     "加粗" if record.get("bold") else "不加粗", record.get("title", ""))
            return 0
        record["state"] = "pending"
        record["attempts"] = 0
        record["last_error"] = ""
        record["registered_at"] = _timestamp()
        record["updated_at"] = _timestamp()
        poster._save_records(records_path, records)
        log_info("[高亮] 已把 %s 标记为待补高亮（tid=%s）",
                 args.highlight_stem, record.get("tid"))
        # 只处理这一条：别的 pending 是别的运行该管的，别被单篇验证顺手带上
        try:
            stats = poster.process_pending_highlights(records_path, only=args.highlight_stem)
        except Exception as e:
            log_error(f"[!] 补高亮失败: {e}")
            return 1
        return _targeted_exit_code(stats)

    if args.highlight_tid:
        if not highlight_color_index(args.color or ""):
            log_error("[!] --highlight-tid 需要用 --color 指定 Discuz 色板内的色值"
                      "（顶栏色板：#EE1B2E / #EE5023 / #996600 / #3C9D40 / #2897C5 / "
                      "#2B65B7 / #8F2A90 / #EC1282），收到: %s", args.color or "未指定")
            return 1
        records = load_thread_records(records_path)
        # 站点上有同 tid 的记录就复用它，别再另建一条 tid_<n>：同一篇帖子出现两条记录
        # 会让 --highlight-status 报两遍、_record_for_tid 也可能读到过期的那条
        key = next((stem for stem, rec in records.items()
                    if rec.get("tid") == args.highlight_tid), f"tid_{args.highlight_tid}")
        record = dict(records.get(key) or {})
        try:
            row = next((item for item in poster.fetch_forum_threads(pages=3)
                        if item.tid == args.highlight_tid), None)
        except requests.RequestException as e:
            log_error("[!] 读版块列表失败，无法确认这篇帖子的现状: %s", e)
            return 1
        if row is None:
            log_warning("    ⚠ 版块列表前 3 页里没有 tid=%s，不参与「同组只留最新一篇加粗」",
                        args.highlight_tid)
        if args.bold:
            bold = True
        elif args.no_bold:
            bold = False
        else:
            # 没显式指定就沿用站上现状：默认 False 会把人家人工加粗的帖子取消加粗
            bold = bool(row.bold) if row is not None else bool(record.get("bold"))
        record.update({
            "tid": args.highlight_tid,
            "fid": poster.forum_fid,
            # 查不到这一行就别留着旧分类：过期的 typeid 会让收敛去动别的帖子
            "typeid": row.typeid if row else None,
            "url": f"{poster.base_url}/thread-{args.highlight_tid}-1-1.html",
            "title": row.title if row else record.get("title", ""),
            "news_type": record.get("news_type", "manual"),
            "color": args.color,
            "bold": bold,
            "state": "pending",
            # 发帖日期用版块列表上的真实值，否则 _too_old 会把一篇老帖当成今天发的
            "posted_at": (f"{row.posted}T00:00:00"
                          if row and row.posted else (record.get("posted_at") or _timestamp())),
            "registered_at": _timestamp(),
            "updated_at": _timestamp(),
            "attempts": 0,
            "last_error": "",
            "tid_source": "手工指定",
        })
        if args.dry_run:
            log_info("[Dry Run] 将提交: tid=%s | %s（色号 %s）| %s | %s",
                     args.highlight_tid, args.color, highlight_color_index(args.color),
                     "加粗" if record["bold"] else "不加粗", record["title"] or "标题未知")
            return 0
        records[key] = record
        poster._save_records(records_path, records)
        log_info("[高亮] 已登记手工指定的帖子: tid=%s（%s %s）",
                 args.highlight_tid, args.color,
                 "加粗" if record["bold"] else "不加粗")
        try:
            stats = poster.process_pending_highlights(records_path, only=key)
        except Exception as e:
            log_error(f"[!] 补高亮失败: {e}")
            return 1
        return _targeted_exit_code(stats)

    if args.index_history:
        try:
            poster.login()
        except Exception as e:
            log_error(f"[!] 登录失败: {e}")
            return 1
        poster.index_history(news_dir, dry_run=args.dry_run)
        if args.dry_run:
            log_info("[Dry Run] 以上是历史登记结果，未写入任何记录")
        return 0

    if args.highlight_legacy is not None:
        if args.dry_run:
            _preview_records(records_path, "legacy", args.highlight_legacy)
            return 0
        promoted = poster.promote_legacy(records_path, args.highlight_legacy)
        log_info("[高亮] 已提升 %d 条历史登记为待补高亮", promoted)

    if args.dry_run:
        _preview_records(records_path, "pending")
        log_info("[Dry Run] 以上是待补高亮队列，未做任何论坛操作")
        return 0

    try:
        poster.process_pending_highlights(records_path)
    except Exception as e:
        log_error(f"[!] 补高亮失败: {e}")
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description="MCBBS 新闻自动发帖（含图片上传）")
    parser.add_argument("files", nargs="*", help="指定要发布的文件（stem）")
    parser.add_argument("--dry-run", action="store_true", help="预览模式")
    parser.add_argument("--dir", default="./output", help="新闻目录")
    parser.add_argument("--no-image", action="store_true", help="跳过图片上传")
    parser.add_argument("--no-json", action="store_true", help="跳过 JSON 附件上传")
    parser.add_argument("--fid", type=int, help="覆盖版块 ID")
    parser.add_argument("--highlight-only", action="store_true",
                        help="只处理待补高亮（审核已通过的帖子），不发帖")
    parser.add_argument("--index-history", action="store_true",
                        help="把「我的帖子」里对得上 output 产物的历史帖登记为 legacy（只写本地记录）")
    parser.add_argument("--highlight-legacy", type=int, metavar="N",
                        help="把最近 N 条历史登记提升为待高亮并执行（会真的改论坛，先用 --dry-run 看）")
    parser.add_argument("--highlight-status", action="store_true",
                        help="对照站点现有颜色/加粗检查本地记录（只读，不改论坛）")
    parser.add_argument("--reconcile-bold", action="store_true",
                        help="按分类+版本线（正式版/测试版）各自只留最新一篇加粗（会真的改论坛，"
                             "先配 --dry-run 看）")
    parser.add_argument("--highlight-stem", metavar="STEM",
                        help="只补这一篇的高亮（单篇验证用，配合 --bold/--no-bold 可强制样式）")
    parser.add_argument("--highlight-tid", type=int, metavar="TID",
                        help="不依赖 output 产物，直接对指定帖子设置高亮（需配 --color；"
                             "不加 --bold/--no-bold 时沿用站上现状）")
    parser.add_argument("--color", metavar="HEX",
                        help="配合 --highlight-tid：Discuz 色板内的色值，如 #EC1282")
    parser.add_argument("--bold", action="store_true",
                        help="配合 --highlight-stem / --highlight-tid：这次强制加粗")
    parser.add_argument("--no-bold", action="store_true",
                        help="配合 --highlight-stem / --highlight-tid：这次强制不加粗")
    args = parser.parse_args()

    config = load_poster_config()
    if args.fid is not None:
        config["forum_fid"] = args.fid

    news_dir = args.dir
    state_file = os.path.join(news_dir, ".posted.json")

    if (args.highlight_only or args.index_history or args.highlight_status
            or args.reconcile_bold
            or args.highlight_stem or args.highlight_tid
            or args.highlight_legacy is not None):
        sys.exit(_run_highlight_cli(args, config, news_dir, thread_records_path(news_dir)))

    if not config["username"] or not config["password"]:
        log_error("[!] 未配置 MCBBS 账号密码！%s", _login_config_hint(config))
        sys.exit(1)

    # 扫描新闻文件
    if not os.path.isdir(news_dir):
        log_error(f"[!] 新闻目录不存在: {news_dir}")
        sys.exit(1)

    all_news = []
    for txt_path in sorted(glob.glob(os.path.join(news_dir, "*.txt"))):
        stem = os.path.splitext(os.path.basename(txt_path))[0]
        json_path = os.path.join(news_dir, stem + ".json")
        if os.path.exists(json_path):
            all_news.append((stem, txt_path, json_path))
        else:
            log_warning(f"    ⚠ 跳过 {stem}: 找不到 .json")

    if not all_news:
        log_info("[!] 没有找到新闻文件")
        sys.exit(0)

    posted = load_posted(state_file)
    try:
        unknown_stems = set(
            load_unknown_post_identities(post_identity_path(news_dir), strict=True)
        )
    except PostIdentityLoadError as e:
        log_error(f"[!] 读取帖子身份记录失败，本轮不发布: {e}")
        sys.exit(1)
    if unknown_stems:
        log_warning("[!] %d 篇发帖结果未知，等待人工核对，不自动重投: %s",
                    len(unknown_stems), "、".join(sorted(unknown_stems)))
    if args.files:
        pending = [
            (s, t, j) for s, t, j in all_news
            if s in set(args.files) and s not in unknown_stems
        ]
    else:
        pending = [
            (s, t, j) for s, t, j in all_news
            if s not in posted and s not in unknown_stems
        ]

    if not pending:
        log_info("[!] 没有需要发布的新闻")
        sys.exit(0)

    log_info(f"[*] 待发布: {len(pending)} 个")

    if args.dry_run:
        for stem, txt_path, json_path in pending:
            with open(json_path, encoding="utf-8") as f:
                meta = json.load(f)
            title = meta.get("title") or meta.get("translated_title", "")
            with open(txt_path, encoding="utf-8") as f:
                message = f.read().strip()
            img_path = find_image(news_dir, stem)
            module_type = detect_module_type(message, title)
            cat = _CATEGORY_GROUP.get(module_type, "未分类") if module_type else "未分类"
            log_info(f"\n  文件: {stem}")
            log_info(f"  标题: {title}")
            log_info(f"  分类: {cat}")
            log_info(f"  图片: {'✓ ' + os.path.basename(img_path) if img_path else '✗ 无'}")
        log_info(f"\n[Dry Run] 共 {len(pending)} 个待发布")
        sys.exit(0)

    poster = MCBBSPoster(config)
    try:
        poster.login()
    except Exception as e:
        log_error(f"[!] 登录失败: {e}")
        sys.exit(1)

    # 通知账本的基线必须在发帖之前建立，否则新发的文章会被当成历史文章忽略
    if (config.get("notify") or {}).get("enabled"):
        from mcttk.notify import ensure_baseline

        ensure_baseline({
            "notify": config.get("notify") or {},
            "output": {**(config.get("output") or {}), "save_dir": news_dir},
            "mcbbs": {"base_url": config.get("base_url") or ""},
        })

    success = 0
    failed = 0
    for stem, txt_path, json_path in pending:
        try:
            log_info(f"\n[*] 发布: {stem}")
            url = poster.post_news_file(stem, txt_path, json_path, news_dir,
                                        no_image=args.no_image, attach_json=not args.no_json)
            posted.add(stem)
            save_posted(state_file, posted)
            _enqueue_notify_after_post(config, stem, json_path, url, news_dir)
            success += 1
            time.sleep(2)
        except Exception as e:
            log_error(f"    ✗ 发布失败: {e}")
            failed += 1

    log_info(f"\n{'=' * 50}")
    log_info(f"  完成！成功: {success}, 失败: {failed}")
    log_info(f"{'=' * 50}")
    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    # .env 里的 MCBBS_USERNAME / MCBBS_PASSWORD 只有显式加载一次才会进环境变量；
    # main.py 在 import 时就做了，这条独立入口（--highlight-only 等）以前漏了
    load_dotenv()
    setup_logging()
    main()
