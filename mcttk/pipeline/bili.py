"""mcttk/pipeline/bili.py — B站专栏正文生成、投稿与补发流程编排。"""

import glob
import json
import os
import time

import mcttk.notify as notify
from mcttk.core.config import _load_modules_config, config_int
from mcttk.core.log_setup import elapsed_since, log_debug, log_error, log_info, log_warning
from mcttk.core.utils import (
    classify_article_type,
    find_image,
    load_posted,
    save_json_atomic,
    save_posted,
)
from mcttk.news.converter import convert_bili_html_file, convert_bili_opus_file
from mcttk.publish.bili import MAX_BODY_CHARS, normalize_renderer
from mcttk.publish.bili.html import html_char_count
from mcttk.publish.bili.opus import opus_char_count

# ── B站专栏发布 ──────────────────────────────────────

def _bili_state_file(save_dir: str) -> str:
    """专栏的已投稿记录。与 MCBBS 的 .posted.json 分开，语义互不干扰。"""
    return os.path.join(save_dir, ".posted_bili.json")


# 段模型产物的后缀：news_xxx.opus.json 也是 news_*.json 的形状，扫文章时必须跳过。
# 不跳的话它会被当成一篇「标题叫 xxx.opus」的文章排进队列：先白转换一轮，再以
# 「找不到标题」失败，还会往已投稿记录里塞一条假记录。
_BILI_OPUS_SUFFIX = ".opus.json"

_BILI_FAILURES_NAME = ".bili_failures.json"


class BiliFailureLedgerError(ValueError):
    """投稿失败记录读取/格式错误；发布决策必须中止，不能当成空记录。"""

# 投稿必需的两块 cookie：SESSDATA=登录态，bili_jct=csrf。都缺就别开跑。
_BILI_REQUIRED_COOKIES = ("SESSDATA", "bili_jct")


def _bili_news_items(save_dir: str) -> list:
    """output 里可投稿的文章：[(stem, txt 路径, json 路径)]。"""
    items = []
    for json_path in sorted(glob.glob(os.path.join(save_dir, "news_*.json"))):
        name = os.path.basename(json_path)
        if name.endswith(_BILI_OPUS_SUFFIX):
            continue
        stem = os.path.splitext(name)[0]
        items.append((stem, os.path.join(save_dir, stem + ".txt"), json_path))
    return items


def _seed_bili_posted(save_dir: str, state_file: str, processed: list) -> set:
    """首次启用专栏时，把 output 里已有的文章记成「已投稿」当作基线。

    没有这一步，开关一开就会把积压的历史整批投出去（尤其是 --post-only：它没有
    「本次新处理」的概念，pending 就是全部历史）。做基线时排除本次新处理的篇目，
    否则自己刚生成的内容会被自己跳过。

    基线是否已建立只看文件是否存在（即使内容是 `[]`）：这样首轮失败/被 max_per_run
    截断的文章不会在下一轮被误当成历史种子，仍可由 --post-only 补投。要重做基线
    必须显式删除 state 文件。
    """
    if os.path.exists(state_file):
        return load_posted(state_file)

    current = {stem for stem, *_ in processed}
    # 运行期失败记录不算历史：哪怕基线文件恰好缺失，也不能把失败文章种子成已投稿。
    runtime_failures = set(_load_bili_failures(save_dir))
    existing = {item[0] for item in _bili_news_items(save_dir)} - current - runtime_failures
    posted = set(existing)
    save_posted(state_file, posted)
    log_info("[专栏] 首次启用：把 output 里已有的 %d 篇文章标记为已投稿（不补发历史）；"
             "要补投历史请先删掉 %s，再用 --post-only --bili-backfill 跑一次",
             len(existing), os.path.basename(state_file))
    return posted


# ── 运行期投稿失败记录 ───────────────────────────────

def _bili_failures_path(save_dir: str) -> str:
    return os.path.join(save_dir, _BILI_FAILURES_NAME)


def _load_bili_failures(save_dir: str) -> dict:
    """读取运行期失败记录。

    只有文件不存在才返回空记录。文件存在但读不了、不是对象或 JSON 损坏时抛错：
    里面的 unknown 是阻止自动重投的依据，当成空集合会重新提交结果不明的文章，
    后续记账还会用空集合覆盖原文件。
    """
    path = _bili_failures_path(save_dir)
    if not os.path.exists(path):
        return {}
    if not os.path.isfile(path):
        raise BiliFailureLedgerError(f"投稿失败记录不是普通文件: {path}")
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise BiliFailureLedgerError(f"读取投稿失败记录失败: {path}（{e}）") from e
    if not isinstance(data, dict):
        raise BiliFailureLedgerError(f"投稿失败记录格式错误（应为对象）: {path}")
    return {str(stem): record for stem, record in data.items() if isinstance(record, dict)}


def _save_bili_failures(save_dir: str, failures: dict) -> None:
    ordered = {stem: failures[stem] for stem in sorted(failures)}
    save_json_atomic(_bili_failures_path(save_dir), ordered, ".bili-failures-")


def _bili_publish_max_attempts(config: dict) -> int:
    """自动补投的最大总尝试次数（含首次）；非法值回退默认 3。"""
    value = ((config.get("retry") or {}).get("bili_publish_max_attempts", 3))
    try:
        attempts = int(value)
    except (TypeError, ValueError):
        log_warning("[专栏] retry.bili_publish_max_attempts 不是整数（%r），按 3 次处理", value)
        return 3
    if attempts < 1:
        log_warning("[专栏] retry.bili_publish_max_attempts 必须是正数（%r），按 3 次处理", value)
        return 3
    return attempts


def _record_bili_failure(save_dir: str, stem: str, config: dict, *, error: str,
                         unknown: bool = False) -> None:
    """记录运行期失败；unknown 不进入自动补投队列。"""
    failures = _load_bili_failures(save_dir)
    previous = failures.get(stem) or {}
    attempts = previous.get("attempts")
    attempts = attempts if isinstance(attempts, int) and not isinstance(attempts, bool) else 0
    attempts += 1
    if unknown:
        state = "unknown"
    elif attempts >= _bili_publish_max_attempts(config):
        state = "gave_up"
    else:
        state = "retry"
    failures[stem] = {
        "attempts": attempts,
        "state": state,
        "last_error": str(error or "")[:500],
        "updated_at": int(time.time()),
    }
    try:
        _save_bili_failures(save_dir, failures)
    except OSError as e:
        log_warning("[专栏] 写入投稿失败记录失败: %s（%s）", stem, e)


def _mark_bili_attempt_pending(save_dir: str, stem: str) -> None:
    """发请求前先把该 stem 落成 unknown；写盘失败必须阻止发送。

    否则请求已发出但结果不明、而后续写入 unknown 失败时，磁盘上的旧 retry
    记录会继续授权下一轮自动补投，可能产生重复稿件。
    """
    failures = _load_bili_failures(save_dir)
    previous = failures.get(stem) or {}
    attempts = previous.get("attempts")
    attempts = attempts if isinstance(attempts, int) and not isinstance(attempts, bool) else 0
    failures[stem] = {
        "attempts": attempts,
        "state": "unknown",
        "last_error": "投稿请求已发出，结果尚未确认",
        "updated_at": int(time.time()),
    }
    _save_bili_failures(save_dir, failures)


def _clear_bili_failure(save_dir: str, stem: str) -> None:
    try:
        failures = _load_bili_failures(save_dir)
    except BiliFailureLedgerError as e:
        # 清理旧失败记录失败不影响已经成功的投稿；posted 已记账，不会再自动补投
        log_warning("[专栏] 清理投稿失败记录失败: %s（%s）", stem, e)
        return
    if stem not in failures:
        return
    failures.pop(stem, None)
    try:
        _save_bili_failures(save_dir, failures)
    except OSError as e:
        log_warning("[专栏] 清理投稿失败记录失败: %s（%s）", stem, e)


def _bili_failure_items(save_dir: str, state: str) -> list:
    """从运行期失败记录里取指定状态、且文章产物仍在队列里的篇目。"""
    failures = _load_bili_failures(save_dir)
    by_stem = {item[0]: item for item in _bili_news_items(save_dir)}
    items = []
    for stem, record in sorted(failures.items()):
        if record.get("state") != state:
            continue
        item = by_stem.get(stem)
        if item is not None:
            items.append(item)
    return items


def _bili_unknown_stems(save_dir: str) -> set:
    return {
        stem for stem, record in _load_bili_failures(save_dir).items()
        if record.get("state") == "unknown"
    }


def _has_pending_bili_retries(config: dict) -> bool:
    """没有新文章时是否还有可自动补投的 B站运行期失败记录。

    只认 retry：unknown 需要人工核对，gave_up 已超过尝试上限，都不能被 CLI 自动捡起。
    """
    if not (config.get("bilibili") or {}).get("enabled", False):
        return False
    try:
        return bool(_bili_failure_items(config["output"]["save_dir"], "retry"))
    except BiliFailureLedgerError as e:
        # 让本轮进入发布入口由它记录错误并中止 B站发布；不能静默当成没有待办
        log_error("[专栏] %s", e)
        return True


def _bili_renderer(config: dict) -> str:
    """专栏正文模型：html（老接口）| opus（新版编辑器段模型）。取值非法时按 html 处理。"""
    return normalize_renderer((config.get("bilibili") or {}).get("renderer"))


def _bili_content_suffix(renderer: str) -> str:
    """两种正文模型的产物后缀：HTML 是 .html，段模型是 .opus.json。"""
    return _BILI_OPUS_SUFFIX if renderer == "opus" else ".html"


def _bili_body_limit(config: dict) -> int | None:
    """专栏正文字数上限（bilibili.max_body_chars）。配错时返回 None，由转换器用默认值。"""
    value = (config.get("bilibili") or {}).get("max_body_chars")
    if value is None:
        return None
    try:
        limit = int(value)
    except (TypeError, ValueError):
        log_warning("[专栏] bilibili.max_body_chars 不是整数（%r），按默认上限处理", value)
        return None
    if limit < 0:
        # 只有 0 表示不限；负数按配错处理，免得写错一个负号就把上限整个关掉
        log_warning("[专栏] bilibili.max_body_chars 是负数（%r），按默认上限处理", value)
        return None
    return limit


def _bili_interval_seconds(config: dict) -> float:
    value = (config.get("bilibili") or {}).get("interval_seconds")
    if value in (None, ""):
        return 0.0
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        log_warning("[专栏] bilibili.interval_seconds 不是数字（%r），按 0 处理", value)
        return 0.0
    if seconds < 0:
        log_warning("[专栏] bilibili.interval_seconds 是负数（%r），按 0 处理", value)
        return 0.0
    return seconds


def _bili_keep_headings(config: dict) -> list[str]:
    """免裁小节的标题关键词（bilibili.keep_bilingual_headings）。配错时返回空列表 = 不保护。"""
    value = (config.get("bilibili") or {}).get("keep_bilingual_headings")
    if value is None:
        return []
    if not isinstance(value, list):
        log_warning("[专栏] bilibili.keep_bilingual_headings 不是列表（%r），按不保护处理", value)
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _convert_bili_content(json_path: str, output_prefix: str, modules_cfg, renderer: str,
                          max_body_chars: int | None = None,
                          keep_headings: list[str] | None = None) -> str:
    """按正文模型生成专栏产物（HTML 或段模型 JSON）。"""
    if renderer == "opus":
        return convert_bili_opus_file(
            json_path, output_prefix=output_prefix, modules_config=modules_cfg,
            max_body_chars=max_body_chars, keep_bilingual_headings=keep_headings,
        )
    return convert_bili_html_file(
        json_path, output_prefix=output_prefix, modules_config=modules_cfg,
        max_body_chars=max_body_chars, keep_bilingual_headings=keep_headings,
    )


def _bili_artifact_stale(content_path: str, json_path: str) -> bool:
    """产物是否比文章 JSON 旧。取不到时间戳时按「不旧」处理（保持旧行为）。"""
    try:
        return os.path.getmtime(content_path) < os.path.getmtime(json_path)
    except OSError:
        return False


def _bili_content_oversize(content_path: str, renderer: str, max_body_chars: int | None) -> bool:
    """产物字数是否超过上限：老版本生成的产物直接投会被 B站 拒绝，得按新规则重渲。

    `max_body_chars` 为 None 时用转换器同一个默认上限（`bili.MAX_BODY_CHARS`）：这里当
    「不限」的话，配置里写成 null 就会把超限产物直接投出去，而转换器其实会按 100000 裁。
    0 才是不限。

    读不出来（文件坏、结构不对）时按「没超」处理：真有问题交给投稿接口自己报错，
    不在这里凭空拦住，更不能让一篇坏产物把整批投稿带下去。
    """
    if max_body_chars is None:
        max_body_chars = MAX_BODY_CHARS
    if max_body_chars <= 0:
        return False
    try:
        if renderer == "opus":
            with open(content_path, encoding="utf-8") as f:
                artifact = json.load(f)
            paragraphs = artifact.get("paragraphs") if isinstance(artifact, dict) else artifact
            chars = opus_char_count(paragraphs or [])
        else:
            with open(content_path, encoding="utf-8") as f:
                chars = html_char_count(f.read())
    except (AttributeError, OSError, ValueError, TypeError):
        log_debug("[专栏] 读不出产物字数，跳过超限检查: %s", content_path, exc_info=True)
        return False
    if chars > max_body_chars:
        log_info("[专栏] 产物 %d 字 > 上限 %d", chars, max_body_chars)
        return True
    return False


def _ensure_bili_content(json_path: str, content_path: str, modules_cfg, renderer: str,
                         max_body_chars: int | None = None,
                         keep_headings: list[str] | None = None) -> str | None:
    """专栏正文产物缺失、比 JSON 旧、或字数超过上限时，按 JSON 现场生成。

    历史产物（专栏功能上线前抓的文章）没有这份文件，而 --scrape-only 只处理「新新闻」，
    让用户为了补一份产物去重跑抓取是死路，所以这里按需补生成。

    「比 JSON 旧」也重建：重译过、改过标题的文章，产物不会自己更新，不重渲就会把旧正文
    投出去。改 modules_config.json 不触发重建（模板是全局配置，给每篇产物存指纹不值得），
    想强制重渲删掉产物即可。

    「超过字数上限」也重建：正文字数上限与链接降级口径是转换器的规则，规则变了老产物
    不会自己变，不重渲就会继续投一篇 B站 收不下的正文。
    """
    if os.path.isfile(content_path):
        if _bili_artifact_stale(content_path, json_path):
            log_info("[专栏] 专栏正文比文章 JSON 旧，重新生成: %s", os.path.basename(content_path))
        elif _bili_content_oversize(content_path, renderer, max_body_chars):
            log_info("[专栏] 专栏正文超过字数上限，按新规则重新生成: %s",
                     os.path.basename(content_path))
        else:
            return content_path
    else:
        log_info("[专栏] 缺少专栏正文（%s），按 JSON 现场生成: %s",
                 renderer, os.path.basename(content_path))
    stem = content_path[: -len(_bili_content_suffix(renderer))]
    try:
        return _convert_bili_content(json_path, stem, modules_cfg, renderer, max_body_chars,
                                     keep_headings)
    except Exception:  # noqa: BLE001 - 单篇转换失败按单篇失败处理，不中断整批
        log_error("[专栏] 生成专栏正文失败: %s", json_path, exc_info=True)
        return None


def _publish_bili_queue(poster, queue: list, config: dict, posted: set) -> dict:
    """逐篇投稿（两个入口共用的循环）：调用方负责账号校验与队列筛选。"""
    result = {"success": 0, "failed": 0, "pending_review": 0, "urls": [], "drafts": []}
    save_dir = config["output"]["save_dir"]
    state_file = _bili_state_file(save_dir)
    interval = _bili_interval_seconds(config)
    modules_cfg = _load_modules_config()
    renderer = _bili_renderer(config)
    suffix = _bili_content_suffix(renderer)
    max_body_chars = _bili_body_limit(config)
    keep_headings = _bili_keep_headings(config)

    for index, (stem, _txt_path, json_path) in enumerate(queue, 1):
        item_started = time.monotonic()
        log_info("[专栏] %d/%d 开始投稿: %s（%s）", index, len(queue), stem, renderer)

        content_path = _ensure_bili_content(
            json_path, os.path.join(save_dir, stem + suffix), modules_cfg, renderer,
            max_body_chars, keep_headings,
        )
        if not content_path:
            result["failed"] += 1
            _record_bili_failure(save_dir, stem, config, error="生成专栏正文失败")
            continue

        try:
            _mark_bili_attempt_pending(save_dir, stem)
        except (OSError, BiliFailureLedgerError) as e:
            result["failed"] += len(queue) - index + 1
            log_error("[专栏] 无法持久化投稿意图，停止本轮投稿: %s（%s）", stem, e)
            break

        try:
            outcome = poster.post_news_file(
                stem, json_path, content_path, cover_path=find_image(save_dir, stem)
            )
        except Exception as e:  # noqa: BLE001 - 单篇异常不该打断整批投稿
            result["failed"] += 1
            log_error("[专栏] ✗ 投稿异常: %s | %s（用时 %s）",
                      stem, e, elapsed_since(item_started), exc_info=True)
            # 异常原因不明时请求可能已产生稿件，保留提交前写入的 unknown，不能降级成自动重投
            _record_bili_failure(save_dir, stem, config, error=str(e), unknown=True)
            continue

        if not outcome.get("ok"):
            result["failed"] += 1
            log_error("[专栏] ✗ 投稿失败: %s | %s", stem, outcome.get("error") or "未知错误")
            _record_bili_failure(
                save_dir, stem, config, error=outcome.get("error") or "未知错误",
                unknown=bool(outcome.get("unknown")),
            )
            continue

        result["success"] += 1
        _clear_bili_failure(save_dir, stem)
        if outcome.get("pending_review"):
            result["pending_review"] += 1
        if outcome.get("url"):
            result["urls"].append(outcome["url"])
        elif outcome.get("edit_url"):
            result["drafts"].append(outcome["edit_url"])
        # 通知登记与已投稿是两次写盘；先把稿件身份和摘要快照落盘，登记失败时还能恢复
        try:
            from mcttk.publish.bili.identity import record_post_identity

            record_post_identity(
                save_dir, stem, outcome, summary_limit=notify.summary_limit(config),
            )
        except Exception as e:  # noqa: BLE001 - 身份快照写不了也不能把投稿记成失败
            log_warning("[通知] 写入 B站 投稿身份失败（不影响投稿）: %s（%s）", stem, e)
        posted.add(stem)
        save_posted(state_file, posted)
        _enqueue_bili_notification(config, stem, json_path, outcome)
        log_info("[专栏] ✓ 完成: %s（%s，用时 %s）", stem,
                 outcome.get("state_desc") or "已保存草稿", elapsed_since(item_started))

        if index < len(queue) and interval > 0:
            log_debug("[专栏] 间隔 %.0f 秒后投下一篇", interval)
            time.sleep(interval)

    return result


def _enqueue_bili_notification(config: dict, stem: str, json_path: str, outcome: dict) -> None:
    """B站投稿成功后登记推送；通知登记失败不影响已成功的投稿结果。"""
    try:
        notify.enqueue_bili_notification(config, stem, json_path, outcome)
    except Exception as e:  # noqa: BLE001 - 通知只是附加动作，不能把投稿记成失败
        log_warning("[通知] 登记 B站 推送失败（不影响投稿）: %s（%s）", stem, e)


def _check_bili_login(poster) -> bool:
    """校验专栏登录态。凭据失效/风控/网络问题都在这里收口，由调用方记账。"""
    try:
        poster.check_login()
        return True
    except Exception as e:  # noqa: BLE001 - 没有 cookie、风控、网络三种都算「这批投不了」
        log_error("[专栏] 登录校验失败，本次不投稿: %s", e, exc_info=True)
        return False


def _bili_cookie_missing(bili_cfg: dict) -> list:
    """缺哪些登录 cookie（空列表表示可以投稿）。

    取值口径与 bili.poster.load_cookies 一致：环境变量优先，环境变量为空则回落到
    cookie 文件；两者都没有就是没配置。没配置时直接跳过专栏——把它当失败来记，
    每次运行都会刷一屏错误，而用户其实只是还没填 cookie。
    """
    from mcttk.publish.bili.poster import load_cookies

    cookies = load_cookies(bili_cfg)
    return [name for name in _BILI_REQUIRED_COOKIES if not cookies.get(name)]


def _log_missing_bili_cookies(missing: list) -> None:
    """凭据没配就整段跳过专栏：这不是失败，只是还没配。"""
    log_warning("[专栏] 没有 B站 登录 cookie（缺 %s），本次跳过专栏："
                "把 SESSDATA / bili_jct 写进 config/bili_cookies.json，"
                "或设环境变量 BILI_SESSDATA / BILI_JCT，或用 python -m mcttk.tools.bili_login 扫码生成",
                "、".join(missing))


def _bili_skip_reason(json_path: str, bili_cfg: dict) -> str | None:
    """专栏投放前的来源 / 类型过滤，返回跳过原因（None 表示可以投）。

    判断依据是存下来的 JSON：`source` 是抓取来源（minecraft_api / version_manifest /
    feedback），类型从原文标题推（与抓取阶段 classify_news_type 同一口径）。
    两个名单都为空的配置项表示「不过滤」——老配置没写这两项时行为与以前一致。
    """
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        # 能解析但不是对象：多半是 .opus.json 这类产物，不是文章元数据。
        # 不判形状的话 data.get 会抛 AttributeError，把整批投稿带崩。
        return "元数据不是 JSON 对象（可能是专栏产物）"

    source = str(data.get("source") or "").strip()
    excluded = {str(item).strip().lower() for item in (bili_cfg.get("exclude_sources") or []) if str(item).strip()}
    if source and source.lower() in excluded:
        return f"来源 {source} 在 exclude_sources 里"

    allowed = {str(item).strip().lower() for item in (bili_cfg.get("publish_types") or []) if str(item).strip()}
    if allowed:
        news_type = (classify_article_type(data.get("title") or "", fallback="other") or "other").lower()
        if news_type not in allowed:
            return f"类型 {news_type} 不在 publish_types 里"
    return None


def _filter_bili_queue(pending: list, bili_cfg: dict) -> list:
    """按配置筛掉不投专栏的文章（快讯、feedback 等），并打日志说明为什么跳过。"""
    if not (bili_cfg.get("publish_types") or bili_cfg.get("exclude_sources")):
        return pending

    kept = []
    skipped = 0
    for item in pending:
        try:
            reason = _bili_skip_reason(item[2], bili_cfg)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
            # 读不出元数据就不替用户做决定：照旧投，失败会由投稿阶段报错
            log_debug("[专栏] 读取元数据失败，按可投处理: %s（%s）", item[2], e)
            kept.append(item)
            continue
        if reason is None:
            kept.append(item)
        else:
            skipped += 1
            log_info("[专栏] 跳过 %s：%s", item[0], reason)
    if skipped:
        log_info("[专栏] 按配置跳过 %d 篇（publish_types %s / exclude_sources %s）",
                 skipped, bili_cfg.get("publish_types"), bili_cfg.get("exclude_sources"))
    return kept


def _bili_cap_queue(pending: list, bili_cfg: dict) -> list:
    """按 bilibili.max_per_run 截断本次要投的篇目（两个入口同一口径）。

    全流程模式只把「当批新文章」排进队列，被截掉的篇目下轮不会自动补上，
    要用 --post-only 补投——日志里说清楚，别让人以为下次运行会接着投。
    """
    max_per_run = config_int(
        bili_cfg.get("max_per_run") or 0, 0,
        name="bilibili.max_per_run", minimum=0,
    )
    if max_per_run <= 0 or len(pending) <= max_per_run:
        return pending
    log_info("[专栏] 本次限投 %d 篇，其余 %d 篇本次不投（bilibili.max_per_run；"
             "全流程模式只投当批新文章，可再用 --post-only 补投）",
             max_per_run, len(pending) - max_per_run)
    return pending[:max_per_run]


def run_post_bili(processed: list, config: dict) -> dict:
    """把本次处理好的文章投稿到 B站专栏。

    Returns:
        {"success","failed","pending_review","urls","drafts"}
    """
    from mcttk.publish.bili.poster import BilibiliPoster

    result = {"success": 0, "failed": 0, "pending_review": 0, "urls": [], "drafts": []}
    bili_cfg = config.get("bilibili") or {}

    if not bili_cfg.get("enabled", False):
        log_warning("[专栏] 未启用（config.json 里 bilibili.enabled = false），跳过")
        return result

    started = time.monotonic()
    save_dir = config["output"]["save_dir"]
    try:
        _load_bili_failures(save_dir)
    except BiliFailureLedgerError as e:
        log_error("[专栏] %s，本轮不投稿", e)
        return result

    missing = _bili_cookie_missing(bili_cfg)
    if missing:
        _log_missing_bili_cookies(missing)
        return result

    # 基线先记账：即使这一轮没抓到新文章也要把积压的历史标成已投稿，
    # 否则「升级后第一次运行」什么都没发生，下次真抓到新文章时才有基线
    posted = _seed_bili_posted(save_dir, _bili_state_file(save_dir), processed)

    retry_items = _bili_failure_items(save_dir, "retry")
    candidates = list(processed)
    seen = {stem for stem, *_ in candidates}
    candidates.extend(item for item in retry_items if item[0] not in seen)
    unknown_stems = _bili_unknown_stems(save_dir)
    if unknown_stems:
        log_warning("[专栏] %d 篇投稿结果未知，等待人工核对，不自动重投: %s",
                    len(unknown_stems), "、".join(sorted(unknown_stems)))

    if not candidates:
        log_info("[专栏] 没有需要投稿的文章")
        return result

    pending = [item for item in candidates
               if item[0] not in posted and item[0] not in unknown_stems]
    if not pending:
        log_info("[专栏] %d 篇都已投稿过，无需处理", len(processed))
        return result

    pending = _filter_bili_queue(pending, bili_cfg)
    if not pending:
        log_info("[专栏] 本次没有符合投放条件的文章（按 publish_types / exclude_sources 过滤后为空）")
        return result

    queue = _bili_cap_queue(pending, bili_cfg)

    log_info("[专栏] 分区 %s | 提交方式 %s | 待投 %d 篇（间隔 %s 秒）",
             bili_cfg.get("category_id"), bili_cfg.get("submit"),
             len(queue), bili_cfg.get("interval_seconds"))

    poster = BilibiliPoster(bili_cfg, config.get("http") or {})
    if not _check_bili_login(poster):
        result["failed"] = len(queue)
        for stem, _txt, _json in queue:
            _record_bili_failure(save_dir, stem, config, error="B站登录校验失败")
        return result

    result = _publish_bili_queue(poster, queue, config, posted)
    log_info("[专栏] 发布完成: 成功 %d（其中待审核 %d），失败 %d，用时 %s",
             result["success"], result["pending_review"], result["failed"],
             elapsed_since(started))
    for url in result["urls"]:
        log_info("[专栏] 文章地址: %s", url)
    for edit_url in result["drafts"]:
        log_info("[专栏] 草稿待发布: %s", edit_url)
    return result


def run_post_only_bili(config: dict, backfill: bool = False) -> dict:
    """只投稿 output 目录里还没投稿过的文章（按 stem 记账）。

    首次运行没有已投稿记录时只做基线：把现有文章全部记为已投稿、一篇都不投（升级到带专栏
    的版本时不会把积压的历史整批刷出去）。要真补投历史：删掉 output/.posted_bili.json，
    再加 --bili-backfill 跑一次（backfill=True 跳过基线）。
    """
    from mcttk.publish.bili.poster import BilibiliPoster

    result = {"success": 0, "failed": 0, "pending_review": 0, "urls": [], "drafts": []}
    bili_cfg = config.get("bilibili") or {}

    if not bili_cfg.get("enabled", False):
        log_warning("[专栏] 未启用（config.json 里 bilibili.enabled = false）")
        return result

    save_dir = config["output"]["save_dir"]
    try:
        _load_bili_failures(save_dir)
    except BiliFailureLedgerError as e:
        log_error("[专栏] %s，本轮不投稿", e)
        return result
    items = _bili_news_items(save_dir)
    if not items:
        log_warning("[专栏] output 目录没有可投稿的文章（需要 news_*.json）: %s", save_dir)
        return result

    missing = _bili_cookie_missing(bili_cfg)
    if missing:
        _log_missing_bili_cookies(missing)
        return result

    # --post-only 没有「本批新文章」的概念，所以这里做基线时把现有文章全部算作历史：
    # 首次运行（没有已投稿记录）只记账、一篇都不投，避免把积压的历史整批刷出去。
    if backfill:
        posted = load_posted(_bili_state_file(save_dir))
        log_info("[专栏] --bili-backfill：跳过首次基线，按已投稿记录补投剩余文章")
    else:
        posted = _seed_bili_posted(save_dir, _bili_state_file(save_dir), [])
    unknown_stems = _bili_unknown_stems(save_dir)
    pending = [item for item in items
               if item[0] not in posted and item[0] not in unknown_stems]
    if unknown_stems:
        log_warning("[专栏] %d 篇投稿结果未知，等待人工核对，不自动重投: %s",
                    len(unknown_stems), "、".join(sorted(unknown_stems)))
    if not pending:
        log_info("[专栏] 所有 %d 篇文章都投稿过，无需处理", len(items))
        return result

    pending = _filter_bili_queue(pending, bili_cfg)
    if not pending:
        log_info("[专栏] 本次没有符合投放条件的文章（按 publish_types / exclude_sources 过滤后为空）")
        return result

    started = time.monotonic()
    log_info("[专栏] 待投稿 %d 篇（共 %d 篇，已投稿 %d 篇）",
             len(pending), len(items), len(items) - len(pending))

    queue = _bili_cap_queue(pending, bili_cfg)

    poster = BilibiliPoster(bili_cfg, config.get("http") or {})
    if not _check_bili_login(poster):
        result["failed"] = len(queue)
        for stem, _txt, _json in queue:
            _record_bili_failure(save_dir, stem, config, error="B站登录校验失败")
        return result

    result = _publish_bili_queue(poster, queue, config, posted)
    log_info("[专栏] 发布完成: 成功 %d（其中待审核 %d），失败 %d，用时 %s",
             result["success"], result["pending_review"], result["failed"],
             elapsed_since(started))
    for url in result["urls"]:
        log_info("[专栏] 文章地址: %s", url)
    for edit_url in result["drafts"]:
        log_info("[专栏] 草稿待发布: %s", edit_url)
    return result

def _bili_config_summary(config: dict) -> str:
    """专栏配置的一句话摘要（只说 cookie 有没有，绝不打印值）。"""
    bili_cfg = config.get("bilibili") or {}
    if not bili_cfg.get("enabled", False):
        return "禁用"
    from mcttk.publish.bili.poster import load_cookies

    cookie_state = "已配置" if load_cookies(bili_cfg).get("SESSDATA") else (
        "缺失（先跑 python -m mcttk.tools.bili_login）"
    )
    return (f"启用（分区 {bili_cfg.get('category_id')}，提交方式 {bili_cfg.get('submit')}，"
            f"单次上限 {bili_cfg.get('max_per_run')}，cookie {cookie_state}）")
