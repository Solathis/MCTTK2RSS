"""mcttk/pipeline/scrape.py — 抓取、翻译、转换与保存的编排。"""

import glob
import json
import os
import time
from collections import Counter

from mcttk.core.config import _load_modules_config
from mcttk.core.log_setup import (
    elapsed_since,
    human_size,
    log_debug,
    log_error,
    log_info,
    log_section,
    log_warning,
)
from mcttk.core.utils import load_posted, save_json_atomic, save_posted
from mcttk.news.converter import convert_json_file
from mcttk.news.feedback import FeedbackScraper, process_feedback_news
from mcttk.news.scraper import (
    classify_news_type,
    download_header_image,
    get_java_news_from_manifest,
    get_latest_news_list,
    process_article,
    save_article_json,
)
from mcttk.pipeline.bili import (
    _bili_body_limit,
    _bili_keep_headings,
    _bili_renderer,
    _convert_bili_content,
)


def filter_news_by_types(news_list: list, config: dict) -> list:
    """按配置的 news_types 过滤新闻"""
    news_types = config.get("news_types", {})
    # 如果没有配置 news_types 或全部为 true，不过滤
    if not news_types or all(news_types.values()):
        log_debug("[过滤] 未限制新闻类型，%d 条全部保留", len(news_list))
        return news_list

    filtered = []
    skipped = Counter()
    for news in news_list:
        # manifest 来源在发现阶段已完成版本分类，标题中未必含可识别关键词
        ntype = news.get("_version_type") or classify_news_type(news['title'])
        # "other" 类型不受过滤控制（始终保留或跳过取决于配置）
        if ntype == "other":
            if news_types.get("other", True):
                filtered.append(news)
            else:
                skipped[ntype] += 1
            continue
        if news_types.get(ntype, True):
            filtered.append(news)
        else:
            skipped[ntype] += 1

    detail = "，".join(f"{k} {v} 条" for k, v in skipped.items()) or "无"
    log_info("[过滤] 类型过滤: %d/%d 条保留（被过滤: %s）", len(filtered), len(news_list), detail)
    return filtered

class StateLoadError(RuntimeError):
    """状态文件损坏/结构错误；不能自动回退成「首次运行」。"""


def load_state(state_file: str) -> dict:
    """加载处理状态。

    只有文件不存在才表示真正的首次运行。文件存在但解析失败、编码异常或形状不对时
    抛错并保留原文件：把它当首次运行会把当前全部候选标成已处理，造成整批静默漏发。
    """
    if not os.path.exists(state_file):
        return {"posted_urls": [], "last_run": None, "_first_run": True}
    if not os.path.isfile(state_file):
        raise StateLoadError(f"状态文件不是普通文件: {state_file}")
    try:
        with open(state_file, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise StateLoadError(f"读取状态文件失败: {state_file}（{exc}）") from exc
    if not isinstance(state, dict):
        raise StateLoadError(f"状态文件顶层必须是对象: {state_file}")
    posted_urls = state.get("posted_urls", [])
    if not isinstance(posted_urls, list) or not all(isinstance(url, str) for url in posted_urls):
        raise StateLoadError(f"状态文件 posted_urls 必须是字符串数组: {state_file}")
    failed_attempts = state.get("failed_attempts", {})
    if not isinstance(failed_attempts, dict):
        raise StateLoadError(f"状态文件 failed_attempts 必须是对象: {state_file}")
    return state

def save_state(state_file: str, state: dict):
    """保存处理状态"""
    state["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    # 确保目录存在
    os.makedirs(os.path.dirname(state_file) or ".", exist_ok=True)
    # 原子写：写盘期间被 kill 不会留下半截 JSON，否则下次运行按「首次运行」处理，
    # 把当前新闻全部记成已处理（一篇都没发布，见 docs/USAGE.md 的 Actions 一节）
    save_json_atomic(state_file, state, ".state-")
    log_debug("[状态] 已写入 %s（已处理 %d 条）", state_file, len(state.get("posted_urls", [])))

def _fetch_all_news(config: dict) -> list:
    """获取所有来源的新闻（搜索 API + Java 版本清单 + Feedback），合并去重返回"""
    all_news = []
    seen_urls = set()

    def _add(items, source):
        """按 URL 去重后并入结果，返回实际新增条数"""
        added = 0
        for news in items:
            url = news.get('url', '')
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            news['_source'] = source
            all_news.append(news)
            added += 1
        return added

    page_size = config.get("minecraft_api", {}).get("pageSize", 10)
    api_started = time.monotonic()
    api_news = get_latest_news_list(page_size=page_size, config=config)
    api_added = _add(api_news, 'minecraft_api')
    log_info("[主] 来源 minecraft_api: 新并入 %d 条（原始 %d 条，用时 %s）",
             api_added, len(api_news), elapsed_since(api_started))

    # Java 版本清单：搜索 API 的 sortType 按索引时间排序，可能漏掉新版本日志，
    # 这里用 Mojang 版本清单补齐（API 已返回同一篇文章时保留 API 版本，元数据更全）
    if config.get("version_manifest", {}).get("enabled", True):
        manifest_started = time.monotonic()
        manifest_news = get_java_news_from_manifest(config=config)
        manifest_added = _add(manifest_news, 'version_manifest')
        log_info("[主] 来源 version_manifest: 新并入 %d 条（原始 %d 条，用时 %s）",
                 manifest_added, len(manifest_news), elapsed_since(manifest_started))
    else:
        log_debug("[主] version_manifest 未启用，跳过")

    feedback_config = config.get('feedback_site', {})
    if feedback_config.get('enabled', False):
        feedback_started = time.monotonic()
        scraper = None
        try:
            scraper = FeedbackScraper(config)
            feedback_sections = scraper.get_latest_articles()
            feedback_total = 0
            detail = []
            for section_name, section_data in feedback_sections.items():
                for article in section_data['articles']:
                    article['_source'] = 'feedback'
                    article['section'] = section_name
                    article['section_cn'] = section_data['name_cn']
                    if article['url'].startswith('/'):
                        base = feedback_config.get('base_url', 'https://feedback.minecraft.net')
                        article['url'] = base + article['url']
                    if not article.get('release_date'):
                        article['release_date'] = ''
                    if not article.get('url') or article['url'] in seen_urls:
                        continue
                    seen_urls.add(article['url'])
                    all_news.append(article)
                    feedback_total += 1
                detail.append(
                    f"{section_data.get('name_cn') or section_name} {len(section_data['articles'])} 条"
                )
            log_info("[主] 来源 feedback: %d 条（%s，用时 %s）",
                     feedback_total, "，".join(detail) or "无栏目", elapsed_since(feedback_started))
        except ImportError as e:
            log_warning("[主] Feedback 不可用（curl_cffi 未安装？）: %s", e)
        except Exception as e:
            log_error("[主] Feedback 获取失败: %s", e, exc_info=True)
        finally:
            if scraper is not None:
                close = getattr(scraper, "close", None)
                if callable(close):
                    close()
    else:
        log_debug("[主] feedback_site 未启用，跳过")

    log_info("[主] 多来源合并去重后共 %d 条候选", len(all_news))
    return all_news

def _filter_and_check_state(all_news: list, config: dict, state_file: str,
                            dry_run: bool = False):
    """
    类型过滤 + 加载状态 + 首次运行检测 + 过滤已处理。

    `dry_run=True` 时只报告「真跑会怎么处理」，绝不写状态：首次运行的基线（把现有新闻
    标记为已处理、把 output 里已有的产物标记为已发布）一旦在 dry-run 里落盘，用户按
    README 的顺序「先 --dry-run 再真跑」时，真跑就什么都做不了了。

    Returns:
        (new_news, state, posted_urls) 或 None（首次运行/无新内容时）
    """
    api_items = [n for n in all_news if n.get('_source') == 'minecraft_api']
    manifest_items = [n for n in all_news if n.get('_source') == 'version_manifest']
    feedback_items = [n for n in all_news if n.get('_source') == 'feedback']
    # 版本清单候选和 API 候选一起过类型过滤：manifest 来源在发现阶段已带
    # _version_type，不走标题关键词猜测。漏掉这一类会让「版本清单补齐 Java
    # 版本日志」整条链路空转（候选只出现在来源统计里，永远进不了待处理列表）。
    filtered_api = filter_news_by_types(api_items + manifest_items, config)
    filtered = filtered_api + feedback_items
    log_debug("[主] 参与状态比对的候选: %d 条（API+Manifest %d + feedback %d）",
              len(filtered), len(filtered_api), len(feedback_items))

    state = load_state(state_file)
    posted_urls = set(state.get("posted_urls", []))

    if state.get("_first_run", False):
        if dry_run:
            log_info("[主] 检测到首次运行：真跑会把当前 %d 条新闻标记为已处理（不发布历史内容）；"
                     "本次 --dry-run 不写状态", len(filtered))
            return None
        log_info("[主] 检测到首次运行，将当前 %d 条新闻标记为已处理（不发布历史内容）", len(filtered))

        # 先把 output 里已有的产物基线算出来并写入 .posted.json，再推进 .state.json。
        # 顺序反过来时，`.posted.json` 损坏会让状态已经前进、发布基线却没写，
        # 人工重建基线又可能把历史产物全部补发。任何一步失败都保持「仍是首次运行」。
        save_dir = config["output"]["save_dir"]
        poster_state_file = os.path.join(save_dir, ".posted.json")
        existing_posted = load_posted(poster_state_file) if os.path.exists(save_dir) else set()
        existing_stems = {
            os.path.splitext(os.path.basename(p))[0]
            for p in glob.glob(os.path.join(save_dir, "*.txt"))
        }
        if existing_stems:
            existing_posted.update(existing_stems)
            save_posted(poster_state_file, existing_posted)
            log_info("[主] 已将 output 目录中 %d 个文件标记为已发布", len(existing_stems))

        posted_urls.update(n['url'] for n in filtered)
        state["posted_urls"] = list(posted_urls)
        state.pop("_first_run", None)
        save_state(state_file, state)

        return None

    new_news = [n for n in filtered if n['url'] not in posted_urls]
    skipped = len(filtered) - len(new_news)
    log_info("[主] 状态检查: 候选 %d 条，已处理 %d 条，本次待处理 %d 条",
             len(filtered), skipped, len(new_news))
    return new_news, state, posted_urls

def _news_type_of(news: dict) -> str:
    """给出新闻的类型标签（仅用于日志展示）"""
    source = news.get('_source', 'minecraft_api')
    if source == 'minecraft_api':
        return classify_news_type(news.get('title', ''))
    if source == 'version_manifest':
        return news.get('_version_type', 'java_snapshot')
    return 'feedback'

def _summarize_blocks(blocks: list) -> dict:
    """统计内容块与译文覆盖情况，用于日志。"""
    type_counter = Counter()
    text_blocks = 0
    translated_blocks = 0
    source_chars = 0
    translated_chars = 0

    for block in blocks or []:
        type_counter[block.get("type") or "?"] += 1
        if block.get("type") in ("img", "pre"):
            continue
        source_text = (block.get("source_text") or "").strip()
        if not source_text:
            continue
        text_blocks += 1
        source_chars += len(source_text)
        translated_text = (block.get("translated_text") or "").strip()
        if translated_text:
            translated_blocks += 1
            translated_chars += len(translated_text)

    return {
        "total": len(blocks or []),
        "types": type_counter,
        "text_blocks": text_blocks,
        "translated_blocks": translated_blocks,
        "source_chars": source_chars,
        "translated_chars": translated_chars,
    }

def _process_single_article(news: dict, config: dict, save_dir: str, modules_cfg) -> tuple | None:
    """
    处理单篇文章：解析 → 翻译 → 保存 JSON → 下载头图 → 转换。

    Returns:
        (stem, bbcode_path, json_path) 或 None
    """
    article_started = time.monotonic()
    source = news.get('_source', 'minecraft_api')

    full_data = process_feedback_news(news, config) if source == 'feedback' else process_article(news, config=config)
    if not full_data:
        log_error("[主] 文章解析/翻译失败，跳过: %s", news.get('url', ''))
        return None

    log_info("[主] 标题: 原文「%s」", full_data.get("title", ""))
    log_info("[主] 标题: 译文「%s」", full_data.get("translated_title") or "（未翻译，将按原文发布）")
    if full_data.get("section_cn"):
        log_info("[主] 栏目: %s", full_data["section_cn"])

    stats = _summarize_blocks(full_data.get("blocks"))
    type_detail = "，".join(f"{k} {v}" for k, v in stats["types"].most_common())
    log_info("[主] 内容块: 共 %d 个（%s）", stats["total"], type_detail or "空")
    if stats["text_blocks"]:
        coverage = stats["translated_blocks"] / stats["text_blocks"] * 100
        log_info("[主] 翻译覆盖: %d/%d 块（%.0f%%），原文 %d 字符 → 译文 %d 字符",
                 stats["translated_blocks"], stats["text_blocks"], coverage,
                 stats["source_chars"], stats["translated_chars"])
        if stats["translated_blocks"] < stats["text_blocks"]:
            log_warning("[主] 有 %d 个文本块未取到译文，将保留原文",
                        stats["text_blocks"] - stats["translated_blocks"])

    json_started = time.monotonic()
    json_path = save_article_json(full_data, save_dir=save_dir, config=config)
    if not json_path:
        log_error("[主] JSON 保存失败，跳过: %s", news.get('url', ''))
        return None
    log_debug("[主] JSON 保存用时 %s", elapsed_since(json_started))

    # 下载头图（与 JSON 同名）
    header_image_url = full_data.get("header_image_url", "")
    if header_image_url:
        image_ext = ".jpg"
        try:
            url_path = header_image_url.split("?")[0]
            if "." in url_path:
                ext = url_path.rsplit(".", 1)[-1].lower()
                if ext in ["jpg", "jpeg", "png", "gif", "webp"]:
                    image_ext = f".{ext}"
        except Exception:  # noqa: BLE001
            log_debug("图片扩展名解析失败，使用默认 .jpg", exc_info=True)
        base_path = json_path.rsplit(".", 1)[0]
        image_path = base_path + image_ext
        image_started = time.monotonic()
        if download_header_image(header_image_url, image_path, config=config):
            log_info("[主] 头图已保存: %s（%s，用时 %s）",
                     image_path, human_size(_safe_size(image_path)), elapsed_since(image_started))
        else:
            log_warning("[主] 头图下载失败，将无图发布: %s", header_image_url)
    else:
        log_debug("[主] 文章无头图，跳过图片下载")

    base_path = json_path.rsplit(".", 1)[0]
    convert_started = time.monotonic()
    try:
        bbcode_path, md_path = convert_json_file(
            json_path, output_prefix=base_path, modules_config=modules_cfg
        )
    except Exception as e:
        log_error("[主] 转换 BBCode/Markdown 失败: %s", e, exc_info=True)
        return None
    log_info("[主] 已生成 BBCode: %s（%s）", bbcode_path, human_size(_safe_size(bbcode_path)))
    if md_path:
        log_info("[主] 已生成 Markdown: %s（%s）", md_path, human_size(_safe_size(md_path)))

    # 专栏正文只在启用专栏发布时生成：没启用就没必要在 output 里多留一份产物。
    # 产物按 bilibili.renderer 二选一：html（老接口）/ opus（新版编辑器段模型）。
    if (config.get("bilibili") or {}).get("enabled", False):
        renderer = _bili_renderer(config)
        try:
            content_path = _convert_bili_content(
                json_path, base_path, modules_cfg, renderer, _bili_body_limit(config),
                _bili_keep_headings(config),
            )
            log_info("[主] 已生成专栏正文（%s）: %s（%s）",
                     renderer, content_path, human_size(_safe_size(content_path)))
        except Exception:  # noqa: BLE001 - 少了正文只是不能投专栏，不该中断整篇处理
            log_error("[主] 生成专栏正文失败，本次不投专栏: %s", json_path, exc_info=True)
    log_debug("[主] 转换用时 %s", elapsed_since(convert_started))

    stem = os.path.basename(base_path)
    log_info("[主] 单篇处理完成: %s（总用时 %s）", stem, elapsed_since(article_started))
    return stem, bbcode_path, json_path

def _safe_size(path: str) -> int | None:
    """取文件大小，失败返回 None（日志用，不应抛异常）。"""
    try:
        return os.path.getsize(path)
    except OSError:
        return None

def run_scrape(config: dict, state_file: str, dry_run: bool = False, stats: dict = None) -> list:
    """
    执行爬取流程：获取新闻 → 过滤类型 → 检查状态 → 翻译 → 保存

    Args:
        stats: 可选，运行统计字典（写入 found/new/processed 供上层汇总）

    Returns:
        已处理的文章 (stem, txt_path, json_path) 列表
    """
    started = time.monotonic()
    save_dir = config["output"]["save_dir"]
    if not dry_run:
        # dry-run 是只读探测（README / CONTRIBUTING 都这么承诺），连目录都不该建：
        # 在还没跑过的新部署上，凭空出现一个空 output/ 会让「到底跑没跑过」失真
        os.makedirs(save_dir, exist_ok=True)

    all_news = _fetch_all_news(config)
    if stats is not None:
        stats["found"] = len(all_news)
    if not all_news:
        log_warning("[主] 所有来源都没有取到新闻，本次结束")
        return []

    result = _filter_and_check_state(all_news, config, state_file, dry_run=dry_run)
    if result is None:
        return []
    new_news, state, posted_urls = result
    if stats is not None:
        stats["new"] = len(new_news)

    if not new_news:
        log_info("[主] 没有新新闻（候选 %d 条均已处理过），用时 %s",
                 len(all_news), elapsed_since(started))
        return []

    log_info("[主] 发现 %d 条新新闻待处理", len(new_news))

    if dry_run:
        log_info("[Dry Run] 新新闻列表（不会翻译/保存/发布）：")
        for i, news in enumerate(new_news, 1):
            log_info("[Dry Run] %d. [%s][%s] %s", i, news.get('_source', 'minecraft_api'),
                     _news_type_of(news), news.get('title', ''))
            log_info("[Dry Run]     %s", news.get('url', ''))
        return []

    modules_cfg = _load_modules_config()

    # 处理失败的 URL 累计失败次数，超过上限才放弃，避免"失败即永久跳过"
    failed_attempts = dict(state.get("failed_attempts", {}))
    max_attempts = max(int(config.get("retry", {}).get("max_article_attempts", 3)), 1)

    processed = []
    failed = 0
    for i, news in enumerate(new_news, 1):
        source = news.get('_source', 'minecraft_api')
        url = news['url']
        article_started = time.monotonic()

        log_section(f"[{i}/{len(new_news)}] {news.get('title', '')}")
        log_info("[主] 来源: %s | 类型: %s | 链接: %s", source, _news_type_of(news), url)

        try:
            item = _process_single_article(news, config, save_dir, modules_cfg)
        except Exception as e:
            log_error("[主] 处理异常: %s", e, exc_info=True)
            item = None

        if item:
            posted_urls.add(url)
            failed_attempts.pop(url, None)
            log_info("[主] ✓ 处理成功: %s（用时 %s）", item[0], elapsed_since(article_started))
        else:
            failed += 1
            attempts = failed_attempts.get(url, 0) + 1
            if attempts >= max_attempts:
                log_error("[主] 已连续失败 %d 次，放弃该文章: %s", attempts, url)
                posted_urls.add(url)
                failed_attempts.pop(url, None)
            else:
                failed_attempts[url] = attempts
                log_warning("[主] 处理失败（第 %d/%d 次），下次运行将重试: %s",
                            attempts, max_attempts, url)

        state["posted_urls"] = list(posted_urls)
        state["failed_attempts"] = failed_attempts
        save_state(state_file, state)
        if item:
            processed.append(item)

    if stats is not None:
        stats["processed"] = len(processed)
    log_info("[主] 爬取阶段完成: 待处理 %d 条，成功 %d 条，失败 %d 条，用时 %s",
             len(new_news), len(processed), failed, elapsed_since(started))
    return processed
