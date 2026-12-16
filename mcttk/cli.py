"""mcttk/cli.py — 命令行入口、运行日志与配置摘要。"""

import argparse
import contextlib
import glob
import hashlib
import io
import json
import os
import sys
import time

import mcttk.notify as notify
from mcttk.core.config import load_config
from mcttk.core.glossary import load_glossary
from mcttk.core.log_setup import (
    current_log_path,
    elapsed_since,
    log_error,
    log_info,
    log_section,
    log_warning,
    setup_logging,
)
from mcttk.core.utils import CONFIG_DIR, PROJECT_ROOT, load_dotenv
from mcttk.pipeline.bili import (
    _bili_config_summary,
    _has_pending_bili_retries,
    run_post_bili,
    run_post_only_bili,
)
from mcttk.pipeline.mcbbs import (
    _has_pending_mcbbs_highlights,
    _has_unposted_mcbbs,
    run_post,
    run_post_only,
)
from mcttk.pipeline.scrape import run_scrape

PROJECT_DIR = PROJECT_ROOT

def load_main_config() -> dict:
    """加载统一配置"""
    config_path = os.path.join(CONFIG_DIR, "config.json")
    return load_config(config_path)

def _should_run_notify_recheck(args) -> bool:
    """通知回查不该被 --publish mcbbs 跳过；只排除不产生推送的模式。"""
    return not args.dry_run and not args.scrape_only and args.publish != "none"

def _run_notify_recheck(config: dict) -> None:
    """回查待审核的 MCBBS / B站文章；任一平台确认可见后写入 pushrelay 的 inbox。"""
    if not notify.is_enabled(config):
        return
    try:
        notify.recheck_pending(config)
    except Exception as e:  # noqa: BLE001 - 通知回查失败不该拖累主流程
        log_warning("[通知] 待审核回查异常（不影响本轮其余流程）: %s", e, exc_info=True)

def _log_config_summary(config: dict, mode: str, save_dir: str, state_file: str):
    """把本次运行的关键配置写进日志（不打印任何密钥）。"""
    openai_cfg = config.get("openai_compat", {}) or {}
    news_types = config.get("news_types", {}) or {}
    enabled_types = [k for k, v in news_types.items() if v]
    feedback_cfg = config.get("feedback_site", {}) or {}
    feedback_sections = [
        s.get("name_cn") or s.get("name")
        for s in feedback_cfg.get("sections", [])
        if s.get("enabled", True) and (s.get("name_cn") or s.get("name"))
    ]

    log_info("[配置] 模式: %s | 输出目录: %s | 状态文件: %s", mode, save_dir, state_file)
    log_info("[配置] 翻译模型: %s @ %s（超时 %ss，max_tokens %s）",
             openai_cfg.get("model", "-"), openai_cfg.get("host", "-"),
             openai_cfg.get("timeout", "-"), openai_cfg.get("max_tokens", "-"))
    log_info("[配置] 启用类型: %s", ", ".join(enabled_types) if enabled_types else "全部")
    log_info("[配置] Java 版本清单补齐: %s",
             "启用" if (config.get("version_manifest", {}) or {}).get("enabled", True) else "禁用")
    log_info("[配置] Feedback 来源: %s",
             f"启用（{len(feedback_sections)} 个栏目: {', '.join(feedback_sections)}）"
             if feedback_cfg.get("enabled") else "禁用")
    log_info("[配置] MCBBS 发布: %s",
             "启用" if (config.get("mcbbs", {}) or {}).get("enabled", False) else "禁用")
    log_info("[配置] B站专栏: %s", _bili_config_summary(config))
    log_info("[配置] pushrelay 群推送通知: %s",
             "启用" if notify.is_enabled(config) else "禁用")
    log_info("[配置] 日志文件: %s", current_log_path() or "-")

def _sha256_short(path: str, length: int = 8) -> str | None:
    """文件 sha256 十六进制前 length 位；文件不存在或读不到时返回 None。

    自检只是写日志，文件在 isfile 之后消失、或没有读权限，都不能让启动中断，
    所以打开/读取阶段的 OSError 一律吞掉、跳过该文件的哈希。
    """
    if not os.path.isfile(path):
        return None
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()[:length]

def _log_runtime_selfcheck():
    """启动自检：把「当前加载的词表规模与内容哈希 + 各运行模块 sha256 简写」写进日志。

    目标是让「容器里实际跑的是哪份代码/词表」一眼可见：部署落后时，词表条数、
    词表内容哈希和模块哈希都会和最新提交对不上，翻日志即可定位，不用再逐文件比对。
    词表内容哈希补齐了「只比条数」的盲区——译名改了但条数不变时，条数对不上是看不出来的。
    """
    try:
        glossary = load_glossary()
    except Exception as e:  # noqa: BLE001 - 自检只写日志，词表坏了不能挡住整轮启动
        log_warning("[自检] 词表加载失败: %s", e)
    else:
        hard = len(glossary.get("terms") or {})
        soft = len(glossary.get("soft") or {})
        strict = len(glossary.get("soft_strict") or {})
        log_info("[自检] 词表: 共 %d 条（强制 %d / 提示 %d / 严格 %d）",
                 hard + soft + strict, hard, soft, strict)
        # 词表内容哈希：按排序键序列化后再取简写，保证同一份词表永远同一结果
        glossary_hash = hashlib.sha256(
            json.dumps(glossary, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:8]
        log_info("[自检] 词表 sha256: %s", glossary_hash)

    hashes = []
    for pattern in (os.path.join(PROJECT_DIR, "main.py"),
                    os.path.join(PROJECT_DIR, "mcttk", "**", "*.py")):
        for path in sorted(glob.glob(pattern, recursive=True)):
            rel = os.path.relpath(path, PROJECT_DIR)
            hashes.append(f"{rel}={_sha256_short(path) or '缺失'}")
    log_info("[自检] 代码: %s", " ".join(hashes))


def main():
    parser = argparse.ArgumentParser(
        description="MCTTK — Minecraft 新闻自动爬取+翻译+发布",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python main.py                    # 全流程自动运行\n"
            "  python main.py --dry-run          # 仅检测新新闻\n"
            "  python main.py --scrape-only      # 只爬取翻译，不发布\n"
            "  python main.py --post-only        # 只发布已翻译的文件\n"
        )
    )
    # 三个运行模式互斥：尤其是 --dry-run 不能被 --post-only 的分支抢先执行，
    # 否则用户以为在预演，实际会登录并发帖/投稿。组合错误时直接在解析阶段退出。
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="仅检测新新闻，不实际处理")
    mode_group.add_argument("--scrape-only", action="store_true", help="只爬取+翻译+转换，不发布")
    mode_group.add_argument("--post-only", action="store_true", help="只发布 output 目录中未发布的文件")
    parser.add_argument("--no-image", action="store_true", help="发布时跳过图片上传（MCBBS）")
    parser.add_argument("--no-json", action="store_true", help="发布时跳过 JSON 附件上传（MCBBS）")
    parser.add_argument(
        "--publish", choices=("all", "mcbbs", "bilibili", "none"), default="all",
        help="发布目标：all=按各平台 enabled 开关发布（默认）；mcbbs/bilibili=只投其中一个；none=只生成不发布",
    )
    parser.add_argument(
        "--bili-backfill", action="store_true",
        help="配合 --post-only：跳过 B站专栏的首次基线，直接补投 output 里的历史文章",
    )
    parser.add_argument("--config", help="指定配置文件路径")
    args = parser.parse_args()

    # 环境变量在真正运行时才加载：import cli 不应该污染测试进程的环境。
    load_dotenv(PROJECT_DIR)

    # 设置输出编码；无 buffer 的宿主（测试替换的 sys.stdout 等）降级为 reconfigure。
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)
    else:
        reconfigure = getattr(sys.stdout, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding='utf-8', line_buffering=True)

    # 初始化日志系统（级别/目录/保留天数可用环境变量覆盖，见 mcttk/core/log_setup.py）
    setup_logging()

    if args.post_only:
        mode = "post-only"
    elif args.dry_run:
        mode = "dry-run"
    elif args.scrape_only:
        mode = "scrape-only"
    else:
        mode = "full"

    if args.bili_backfill and not args.post_only:
        log_warning("[主] --bili-backfill 只对 --post-only 生效，本次忽略")

    run_started = time.monotonic()
    log_section("MCTTK 运行开始")
    log_info("程序启动（模式: %s）", mode)

    # 加载配置
    config = load_config(args.config) if args.config else load_main_config()

    save_dir = config["output"]["save_dir"]
    state_file = os.path.join(save_dir, ".state.json")
    _log_config_summary(config, mode, save_dir, state_file)
    _log_runtime_selfcheck()

    # 检查必要的 API 配置（非 post-only 模式需要）
    if not args.post_only:
        api_key = config.get("openai_compat", {}).get("api_key", "")
        host = config.get("openai_compat", {}).get("host", "")
        if not api_key or "example" in host:
            log_error("[配置] 未配置翻译 API（openai_compat.api_key / host），无法运行")
            log_error("[配置] 请先在 config.json 中配置 openai_compat 部分，至少需要 host / api_key / model")
            sys.exit(1)

    # 通知回查放在本轮投稿之前：本轮新发布只登记待审核，下一轮这里确认任一平台可见后才推送
    if _should_run_notify_recheck(args):
        _run_notify_recheck(config)

    stats = {"found": 0, "new": 0, "processed": 0, "posted": 0, "post_failed": 0,
             "bili_posted": 0, "bili_failed": 0, "bili_review": 0}
    exit_code = 0

    try:
        if args.post_only:
            if args.publish in ("all", "mcbbs"):
                result = run_post_only(
                    config, config_path=args.config,
                    no_image=args.no_image, no_json=args.no_json,
                )
                stats["posted"] = result["success"]
                stats["post_failed"] = result["failed"]
            if args.publish in ("all", "bilibili"):
                bili_result = run_post_only_bili(config, backfill=args.bili_backfill)
                stats["bili_posted"] = bili_result["success"]
                stats["bili_failed"] = bili_result["failed"]
                stats["bili_review"] = bili_result["pending_review"]
            if args.publish == "none":
                log_info("[主] --publish none：不做任何发布")
        elif args.dry_run:
            log_info("[模式] Dry Run — 仅检测新新闻，不翻译、不保存、不发布")
            run_scrape(config, state_file, dry_run=True, stats=stats)
        else:
            # 全流程 或 scrape-only
            processed = run_scrape(config, state_file, stats=stats)
            stats["processed"] = len(processed)
            publish_target = "none" if args.scrape_only else args.publish
            # 没抓到新文章时也要跑发布：登录失败留下的文章、以及审核过后才能补的
            # 帖子高亮都在等下一轮，不靠新文章触发
            has_mcbbs_work = (_has_unposted_mcbbs(config)
                              or _has_pending_mcbbs_highlights(config))
            has_bili_work = _has_pending_bili_retries(config)
            can_backfill = (
                (publish_target in ("all", "mcbbs") and has_mcbbs_work)
                or (publish_target in ("all", "bilibili") and has_bili_work)
            )

            if publish_target == "none":
                if processed:
                    log_info("[主] 跳过发布（%d 篇已生成产物）", len(processed))
                else:
                    log_info("[主] 没有新内容需要处理")
            elif not processed and not can_backfill:
                log_info("[主] 没有新内容需要处理")
            else:
                if not processed:
                    log_info("[主] 没有新内容，检查是否有未发布的文章或待补高亮需要处理")
                _publish_all(processed, config, args, publish_target, stats)

    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 - 兜底，任何异常都要留在日志里
        log_error("[主] 运行中断: %s", e, exc_info=True)
        exit_code = 1
    finally:
        log_info(
            "[汇总] 模式=%s | 来源 %d 条 | 新增 %d 条 | 翻译完成 %d 篇 | "
            "MCBBS 成功 %d/失败 %d | 专栏 成功 %d（待审核 %d）/失败 %d | 总用时 %s",
            mode, stats["found"], stats["new"], stats["processed"],
            stats["posted"], stats["post_failed"],
            stats["bili_posted"], stats["bili_review"], stats["bili_failed"],
            elapsed_since(run_started),
        )
        log_section("MCTTK 运行结束")

    if exit_code:
        sys.exit(exit_code)


def _publish_all(processed: list, config: dict, args, publish_target: str, stats: dict) -> None:
    """按 --publish 与各平台 enabled 开关依次发布，结果写回 stats。"""
    mcbbs_enabled = (config.get("mcbbs") or {}).get("enabled", False)
    bili_enabled = (config.get("bilibili") or {}).get("enabled", False)

    if publish_target in ("all", "mcbbs"):
        if mcbbs_enabled:
            log_section("开始发布到 MCBBS")
            result = run_post(processed, config, no_image=args.no_image, no_json=args.no_json,
                              config_path=args.config)
            stats["posted"] = result["success"]
            stats["post_failed"] = result["failed"]
        else:
            log_warning("[主] 目标是 MCBBS，但 mcbbs.enabled = false，跳过"
                        "（在 config.json 里把 mcbbs.enabled 设为 true）")

    if publish_target in ("all", "bilibili"):
        if bili_enabled:
            log_section("开始发布到 B站专栏")
            bili_result = run_post_bili(processed, config)
            stats["bili_posted"] = bili_result["success"]
            stats["bili_failed"] = bili_result["failed"]
            stats["bili_review"] = bili_result["pending_review"]
        else:
            log_warning("[主] 目标是专栏，但 bilibili.enabled = false，跳过"
                        "（在 config.json 里把 bilibili.enabled 设为 true）")


if __name__ == "__main__":
    main()
