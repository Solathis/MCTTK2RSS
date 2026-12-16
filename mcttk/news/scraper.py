#!/usr/bin/env python3
"""
mcttk/news/scraper.py — Minecraft 新闻爬取与翻译模块

功能：
  - 从 Minecraft 官方 API 获取最新新闻列表
  - 解析文章页面，提取结构化内容
  - 调用 AI API 翻译为简体中文
  - 保存为 JSON（不自动转换 BBCode/Markdown，由 main.py 调用 converter 处理）

配置：统一由 config/config.json 加载
"""

import contextlib
import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from functools import lru_cache
from urllib.parse import urljoin

import requests
import urllib3
from bs4 import BeautifulSoup, NavigableString, Tag

from mcttk.core.utils import CONFIG_DIR, GLOSSARY_DIR, http_verify

# 导入日志模块
try:
    from mcttk.core.log_setup import get_logger, human_size, log_debug, log_error, log_info, log_warning
    logger = get_logger()
except ImportError:
    # 如果日志模块不可用，使用简单的 print 替代。
    # 签名必须与 log_setup.log_*(message, *args, **kwargs) 一致：模块里大量调用
    # 形如 log_info("... %s", value)，只收一个参数会在日志模块缺失时 TypeError，
    # 把调用方（例如版本清单探测、新闻获取）直接打断。
    import logging
    logger = logging.getLogger("mcttk")

    def _fallback_log(level, message, args):
        print(f"[{level}] {message % args if args else message}")

    def log_info(message, *args, **kwargs):
        _fallback_log("INFO", message, args)

    def log_warning(message, *args, **kwargs):
        _fallback_log("WARNING", message, args)

    def log_debug(message, *args, **kwargs):
        _fallback_log("DEBUG", message, args)

    def log_error(message, *args, **kwargs):
        _fallback_log("ERROR", message, args)

    def human_size(num_bytes):
        return f"{num_bytes} B" if num_bytes is not None else "-"

# 尝试导入 curl_cffi（用于 Feedback 网站爬取，绕过 Cloudflare）
try:
    from curl_cffi import requests as cffi_requests
    CURL_CFFI_AVAILABLE = True
except ImportError:
    CURL_CFFI_AVAILABLE = False
    cffi_requests = None


def _elapsed(start_monotonic: float) -> str:
    """把 time.monotonic() 起点换算成 '1.2s' 文本，用于日志耗时。"""
    return f"{time.monotonic() - start_monotonic:.1f}s"

# 禁用 SSL 警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# ── 配置加载 ─────────────────────────────────────────

DEFAULT_CONFIG = {
    "openai_compat": {
        "host": "www.example.com",
        "endpoint": "/v1/chat/completions",
        "api_key_env": "OPENAI_API_KEY",
        "api_key": "",
        "model": "your-model-name",
        "json_schema": True,
        "max_tokens": 10000,
        "timeout": 120
    },
    "prompts": {
        "translate_text_default": (
            "你是专业的 Minecraft 游戏翻译。请将下面文本翻译成简体中文。\n"
            "翻译规则：\n"
            "1. 使用 Minecraft 官方中文译名（Java版）。\n"
            "2. 不要直译游戏术语。\n"
            "要求：\n"
            "- 保留版本号/编号（如 MC-12345）、URL、代码片段\n"
            "- 如包含 Markdown 链接 [text](url)，请只翻译 visible text\n"
            "- 仅输出译文，不要解释"
        ),
        "translate_blocks_system": (
            "你是 Minecraft 官方更新日志翻译专家，请把用户提供的 JSON 数组逐条翻译成简体中文。\n"
            "输出格式：返回一个 JSON 对象，格式为：\n"
            "{\"translations\": [{\"id\": \"t0000\", \"translated_text\": \"翻译后的中文\"}]}\n"
            "要求：\n"
            "1. translations 数组中每项的 id 必须与输入数组中的 id 一一对应\n"
            "2. 保持与输入相同的条目数量和顺序\n"
            "3. 只翻译文本内容，保留 URL / MC-编号 / 代码块 / 版本号不翻译\n"
            "4. 保留原文的换行\n"
            "5. translated_text 字段为翻译后的简体中文"
        ),
        "translate_title_system": (
            "请将 Minecraft 新闻标题翻译成简体中文。要求：保留版本号/编号/专有名词的拼写，只输出译文标题。"
        ),
        "summarize_system": (
            "你是 Minecraft 新闻编辑。下面是已翻译成简体中文的一篇文章，请写一句话摘要，用于文章开头。\n"
            "要求：\n"
            "1. 只输出摘要本身：不要「摘要：」前缀、不要引号、不要解释\n"
            "2. 直接写内容，不要用「本文」「这篇文章」开头\n"
            "3. 说清这篇更新/活动最重要的内容与版本号，让人看完就知道讲了什么\n"
            "4. 使用 Minecraft 官方中文译名"
        )
    },
    "minecraft_api": {
        "search_url": "https://net-secondary.web.minecraft-services.net/api/v1.0/zh-cn/search",
        "pageSize": 10,
        "sortType": "Recent",
        "category": "News",
        "site_base": "https://www.minecraft.net"
    },
    "version_manifest": {
        "enabled": True,
        "manifest_url": "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
        # max_versions 是探测窗口（最多 HEAD N 个候选），不是产出上限：
        # 按产出计数时，模板配错会一路扫到清单尾部，发出成百上千个请求
        "max_versions": 5,
        # 官网对不同类型用不同 slug（均已实测）：快照 minecraft-26-4-snapshot-9、
        # 预发布 minecraft-26-4-pre-release-2、RC minecraft-26-3-release-candidate-3、
        # 正式版 minecraft-java-edition-26-3。预发布 / RC 的 -pre- / -rc- 由
        # _version_id_to_url() 展开成官网的完整写法；未在此列出的类型会被跳过。
        "url_templates": {
            "java_snapshot": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
            "java_prerelease": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
            "java_rc": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
            "java_release": "https://www.minecraft.net/zh-hans/article/minecraft-java-edition-{version_id}"
        }
    },
    "http": {
        # 默认开着校验：翻译请求带着 bearer API key，关掉等于把密钥和正文交给中间的任何人。
        # 内网 / 杀毒软件做 TLS 解密导致证书报错时，优先用 ca_bundle 指定它们的根证书。
        "verify_ssl": True,
        # 自定义 CA 证书路径（.pem）。设置后优先于 verify_ssl，
        # 用于代理/杀毒软件做 TLS 解密、其根证书不在 certifi 中的场景
        "ca_bundle": "",
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
        ),
        "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "proxies": { "http": "", "https": "" },
        "timeout": 120
    },
    "output": { "save_dir": "output" },
    "retry": {
        "translation": { "max_retries": 3, "parse_retries": 2, "wait_for_input": False },
        "download":    { "max_retries": 3, "wait_for_input": False },
        # 论坛登录会概率性被要求验证码、页面结构还可能变，一次失败就整轮不发布代价太大，
        # 所以登录失败时换新会话重试；凭证被站点明确拒绝不重试（见 poster.login）
        "login":       { "max_attempts": 3, "wait_seconds": 10 },
        # 登录失败/发帖失败会让文章「已生成但没发布」；开启后下一次运行把它补发出去
        "backfill_unposted": True,
        "max_article_attempts": 3
    },
    "concurrency": {
        "translation_workers": 3,
        "batch_max_chars": 1000,
        "batch_max_items": 10
    },
    "glossary": {
        # 译名一致性校验：翻译完成后检查"强制层"译名是否真的出现在译文里，
        # 缺失的条目做定点重译。轮数固定，不会无限重试。
        "verify": True,
        "verify_max_rounds": 1,
        "verify_max_items": 20,
    },
    "summary": {
        # 文章开头的「摘要：…」（写进 JSON 的 translated_summary，MCBBS 与 B站专栏共用）：
        # 「动态-专栏」的预览窗口实测只有约 90 字，署名模块占满之后读者每次看到的都是
        # 同一句 AI 提示；摘要放在最前面，预览里才有内容。
        "enabled": True,
        # 下面两个数字只是**提示**（追加进提示词），程序不按字数硬切：重构时一篇文章
        # 常常塞进一堆改动，长摘要比被切成半句话有用。80 给「摘要：」与预览窗口留了余量。
        # 下限防「一句话应付」：只给上限时模型会给「26.4 快照 9 发布。」这种等于没说的摘要
        "min_chars": 40,
        "max_chars": 80,
        # 送给总结 API 的正文上限：长更新日志的中段对一句话摘要边际收益递减，
        # 输入越长越容易撞超时 / max_tokens 截断
        "input_max_chars": 6000,
    },
    # B站专栏投稿（mcttk/publish/bili/poster.py 读取）。键集合必须与 mcttk.publish.bili.poster.DEFAULT_BILI_CONFIG
    # 一致，tests/test_config_json.py 会比对，避免两处默认值漂移。
    "bilibili": {
        "enabled": False,
        "cookie_file": "config/bili_cookies.json",
        "category_id": 26,
        "candidate_categories": [26, 4, 15, 6],
        "tags": ["Minecraft", "我的世界", "更新日志"],
        "original": False,
        "reprint": True,
        "renderer": "html",
        "template_id": 1,
        "ai_declare": True,
        "publish_types": [
            "java_snapshot", "java_prerelease", "java_rc", "java_release",
            "bedrock_beta", "bedrock_release",
        ],
        "exclude_sources": ["feedback"],
        "submit": "draft",
        "title_suffix": " [AI翻译]",
        "max_title_chars": 80,
        "summary_max_chars": 100,
        # 专栏正文字数上限（0 = 不限）；超限时转换器从文末整块丢英文原文
        "max_body_chars": 100_000,
        # 免裁小节：这些标题（原文或译文包含即命中）之后的英文原文不参与裁剪，
        # 否则落款小节的下载 / 漏洞追踪器 / 反馈地址会跟着丢。空列表 = 全部可裁
        "keep_bilingual_headings": [
            "Get the Release",
            "Get the Snapshot",
            "Get the Pre-Release",
            "Get the Release Candidate",
            "Get the beta/preview",
        ],
        "attach_cover": True,
        "rehost_images": True,
        "max_inline_images": 20,
        "ai_notice": "",
        "interval_seconds": 20,
        "max_per_run": 3,
    },
    # pushrelay 群推送：MCBBS / B站发布成功后先登记，任一平台审核通过后把
    # 「标题 + 摘要 + 短链接」写进共享 inbox 目录（同 stem 的另一个平台链接会一并附上）。
    # 目标群、凭据与发送节奏都在 pushrelay 的 jobs.json / config.json 里，不在这里配置。
    "notify": {
        "enabled": False,
        # 相对 output.save_dir；pushrelay 把同一个目录挂到容器内 /notify
        "inbox_dir": "notify/inbox",
        "summary_max_chars": 200,
        "pending_max_age_hours": 168,
    },
}


def _deep_merge(a: dict, b: dict) -> dict:
    """深度合并字典 b 到 a"""
    if not b:
        return dict(a)
    result = dict(a)
    for key, value in b.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(config_path: str = None) -> dict:
    """加载统一配置文件"""
    if config_path is None:
        config_path = os.path.join(CONFIG_DIR, "config.json")

    config = dict(DEFAULT_CONFIG)
    if os.path.exists(config_path):
        try:
            # utf-8-sig：Windows 编辑器（记事本另存的「UTF-8」、老版 Visual Studio）会在
            # 文件头写 BOM，用 utf-8 读会让 json.load 直接抛错、整份配置回落默认值，
            # 用户只看到一句「未配置翻译 API」，完全看不出是 BOM 的锅
            with open(config_path, encoding="utf-8-sig") as f:
                user_config = json.load(f)
            config = _deep_merge(config, user_config)
        except (OSError, json.JSONDecodeError) as e:
            log_error(f"[配置] 加载失败，使用默认配置: {e}")
    else:
        log_info(f"[配置] 配置文件不存在: {config_path}")

    # 环境变量覆盖 API Key
    env_var = config.get("openai_compat", {}).get("api_key_env", "OPENAI_API_KEY")
    if env_var:
        env_key = os.getenv(env_var)
        if env_key:
            config["openai_compat"]["api_key"] = env_key

    return config


# ── 懒加载全局配置 ────────────────────────────────────

_CFG = None
_GLOSSARY = None


def _get_cfg() -> dict:
    global _CFG
    if _CFG is None:
        _CFG = load_config()
    return _CFG


def _get_glossary() -> dict:
    global _GLOSSARY
    if _GLOSSARY is None:
        _GLOSSARY = load_glossary()
    return _GLOSSARY

# ── 词汇表加载 ─────────────────────────────────────────
GLOSSARY_FILE = "glossary.json"           # 手写覆盖层（人工维护，优先级最高）
GLOSSARY_AUTO_FILE = "glossary.auto.json"  # 自动层（mcttk/tools/sync_glossary.py 生成）


def _read_glossary_file(glossary_path: str) -> dict:
    """读取单个词汇表文件，缺失或损坏时返回 {}

    用 isfile 而不是 exists：docker-compose 挂载一个不存在的文件时，
    会在容器内建出同名目录，这种情况要当成"没有这个词表"，而不是读取失败。
    """
    if not os.path.isfile(glossary_path):
        return {}

    try:
        with open(glossary_path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log_error(f"[词汇表] 加载失败 {os.path.basename(glossary_path)}: {e}")
        return {}
    return {
        "terms": data.get("terms", {}),
        "release_names": data.get("release_names", {}),
        "soft": data.get("soft", {}),
        "soft_strict": data.get("soft_strict", {}),
        "ambiguous": data.get("ambiguous", {}),
        "placeholders": data.get("placeholders", {}),
        "promote": data.get("promote", []),
    }


def _merge_glossaries(manual: dict, auto: dict) -> dict:
    """合并手写层与自动层：同名条目一律以手写层为准

    三层走同一套规则：按优先级依次收进来，同名（大小写不敏感）只留最先出现的那条。
    优先级从高到低：手写 terms → release_names → 自动 terms → 手写 soft / soft_strict
    → 自动 soft / soft_strict。这样

    * 手写层能声明 soft / soft_strict，把"多半是普通英文词"的条目降级成条件注入；
    * 手写层的 soft 也能压过自动层的 soft_strict，注入强度以手写层为准；
    * 同一词条只会落进一层，不会出现两条只差大小写的词条在匹配时互相遮挡
      （`_build_term_index` 遇到同名同长度的候选是取先来的那条）。

    promote 是反方向：手写层只点名英文、不重复译名，把条件层的条目提回强制层，
    注入强度与译名一致性校验都按 hard 走。
    """
    if not manual and not auto:
        return {}

    # 越靠前优先级越高，第二项决定落进哪一层（也就是命中后的注入强度）
    sources = (
        (manual.get("terms"), "terms"),
        (manual.get("release_names"), "terms"),
        (auto.get("terms"), "terms"),
        (manual.get("soft"), "soft"),
        (manual.get("soft_strict"), "soft_strict"),
        (auto.get("soft"), "soft"),
        (auto.get("soft_strict"), "soft_strict"),
    )
    merged = {"terms": {}, "soft": {}, "soft_strict": {}}
    taken = set()   # 小写英文：同一词条只保留优先级最高的那条
    for layer, tier in sources:
        for key, value in (layer or {}).items():
            low = key.lower()
            if low in taken:
                continue
            taken.add(low)
            merged[tier][key] = value

    # promote：只点名英文，译名仍然只来自词条本身
    unpromoted = []
    for name in manual.get("promote") or []:
        wanted = str(name).lower()
        for tier in ("soft", "soft_strict"):
            key = next((k for k in merged[tier] if k.lower() == wanted), None)
            if key is not None:
                merged["terms"][key] = merged[tier].pop(key)
                break
        else:
            unpromoted.append(str(name))
    if unpromoted:
        # 已经在强制层、或者词条压根不存在（例如没挂自动词表）都会落到这里
        log_debug(f"[词汇表] promote 名单未命中条件层词条: {', '.join(unpromoted)}")

    # 手写层已经用条件说明表达过歧义，这里只补自动层的歧义记录。
    # 用 promote 之后的强制层做判断：进了强制层就等于"译名已定"，不再挂着歧义备注。
    hard = {k.lower() for k in merged["terms"]}
    merged_ambiguous = {
        k: v for k, v in (auto.get("ambiguous") or {}).items() if k.lower() not in hard
    }

    return {
        "terms": merged["terms"],
        "soft": merged["soft"],
        "soft_strict": merged["soft_strict"],
        "ambiguous": merged_ambiguous,
        "placeholders": manual.get("placeholders") or auto.get("placeholders") or {},
    }


def load_glossary(glossary_path: str = None) -> dict:
    """加载词汇表

    - 传入路径：只读该文件，但同样走一遍合并归一（release_names 并进强制层、
      promote 生效），否则自定义词表里的这两段会被静默忽略
    - 不传路径：读取 glossary.json（手写）并叠加 glossary.auto.json（自动生成），
      同名条目以手写为准
    """
    if glossary_path is not None:
        return _merge_glossaries(_read_glossary_file(glossary_path), {})

    here = GLOSSARY_DIR
    manual = _read_glossary_file(os.path.join(here, GLOSSARY_FILE))
    auto = _read_glossary_file(os.path.join(here, GLOSSARY_AUTO_FILE))
    if manual.get("terms") and not auto:
        log_info(f"[词汇表] 未找到 {GLOSSARY_AUTO_FILE}，仅使用手写词表"
                 f"（运行 python -m mcttk.tools.sync_glossary 可同步官方术语）")
        if manual.get("promote"):
            # promote 只是点名，译名都来自自动层；没有自动层这些词就真的没有译名可用，
            # 必须显式报出来，否则表现为"安静地少了一批术语"
            log_warning(f"[词汇表] 未加载 {GLOSSARY_AUTO_FILE}，promote 名单里 "
                        f"{len(manual['promote'])} 个词没有译名来源，本次不会注入")
    return _merge_glossaries(manual, auto)


def _make_proxies(cfg: dict):
    """从配置中提取代理设置，全为空时返回 None"""
    p = cfg["http"].get("proxies")
    return p if p and any(p.values()) else None


def _make_headers(cfg: dict) -> dict:
    """从配置中构建 HTTP 请求头"""
    return {"User-Agent": cfg["http"]["user_agent"], "Accept": cfg["http"]["accept"]}


@lru_cache(maxsize=8192)
def _parse_pattern(pattern: str) -> tuple:
    r"""
    解析模式字符串，返回 (基础词, 正则表达式, 是否有可选后缀)

    例如:
    - "undead * (mobs)" -> ("undead", r"undead\s+\w+(?:\s+mobs)?", True)
    - "baby *" -> ("baby", r"baby(?:\s+\w+)?", False)
    """

    # 提取可选后缀 (xxx)
    optional_suffix = ""
    has_optional = False
    if pattern.endswith(")"):
        match = re.search(r'\(([^)]+)\)$', pattern)
        if match:
            optional_suffix = match.group(1)
            pattern = pattern[:match.start()].strip()
            has_optional = True

    # 计算 * 的数量
    star_count = pattern.count("*")
    base_term = pattern.replace("*", "").strip()

    # 构建正则表达式
    if star_count == 0:
        # 无通配符，精确匹配
        regex_pattern = re.escape(pattern)
    else:
        parts = pattern.split("*")
        regex_parts = []
        for i, part in enumerate(parts):
            part = part.strip()
            if part:
                regex_parts.append(re.escape(part))
            if i < len(parts) - 1:  # 不是最后一个
                # * 匹配 0-1 个词
                regex_parts.append(r"(?:\s+\w+)?")
        regex_pattern = "".join(regex_parts)

    # 添加可选后缀
    if has_optional:
        regex_pattern += r"(?:\s+" + re.escape(optional_suffix) + r")?"

    return (base_term, regex_pattern, has_optional)


_OPTIONAL_SUFFIX_RE = re.compile(r"\(([^)]+)\)$")
_TERM_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'&:+-]*")
_TEXT_NOISE_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]")
# 词尾允许的英文变形，避免 Striders / Snapshot(s) 之类漏匹配；
# 同时挡住 Firework 这类"长词里套短词"的误命中
_INFLECTIONS = ("'s", "es", "ed", "ing", "s")
# 桶键取首词前 N 个字符：既能按整词前缀命中，也允许复数等变形
_BUCKET_PREFIX = 3


def _looks_like_pattern(term: str) -> bool:
    return "*" in term or bool(_OPTIONAL_SUFFIX_RE.search(term))


def _bucket_key(word: str) -> str:
    return word[:_BUCKET_PREFIX]


def _build_term_index(glossary: dict) -> dict:
    """把词表编译成索引：字面量按首词前缀建桶，通配符条目单独留作正则

    逐条 `re.finditer` 的写法在 5000 条词表上要 400ms/批，建桶后是 0.1ms/批。
    """
    literal = {}
    patterned = []
    for tier, layer in (
        ("hard", glossary.get("terms")),
        ("soft", glossary.get("soft")),
        ("soft_strict", glossary.get("soft_strict")),
    ):
        for term, zh in (layer or {}).items():
            if not term or not zh:
                continue
            low = term.lower()
            first_word = _TERM_WORD_RE.match(low)
            if _looks_like_pattern(term):
                base, regex, _ = _parse_pattern(term)
                patterned.append((regex, base, zh, tier))
                continue
            if first_word is None or len(first_word.group(0)) < _BUCKET_PREFIX:
                # 以符号开头或首词过短的极少数条目退回正则匹配
                patterned.append((re.escape(low), term, zh, tier))
                continue
            literal.setdefault(_bucket_key(first_word.group(0)), []).append((low, term, zh, tier))
    for bucket in literal.values():
        bucket.sort(key=lambda c: -len(c[0]))   # 同桶内优先匹配更长的词条
    return {"literal": literal, "patterned": patterned}


_TERM_INDEX_CACHE = {}


def _get_term_index(glossary: dict) -> dict:
    """按对象身份缓存索引（生产环境词表是单例，只建一次）"""
    cached = _TERM_INDEX_CACHE.get(id(glossary))
    if cached is not None and cached[0] is glossary:
        return cached[1]
    index = _build_term_index(glossary)
    if len(_TERM_INDEX_CACHE) >= 8:
        _TERM_INDEX_CACHE.clear()
    _TERM_INDEX_CACHE[id(glossary)] = (glossary, index)   # 持引用，避免 id 被复用
    return index


def _is_term_boundary(text_lower: str, end: int) -> bool:
    """命中右侧必须是词边界（允许英文复数/时态后缀）"""
    if end >= len(text_lower):
        return True
    if not (text_lower[end].isalnum() or text_lower[end] == "'"):
        return True
    return text_lower.startswith(_INFLECTIONS, end)


def _iter_term_matches(text: str, index: dict):
    low = text.lower()
    for match in _TERM_WORD_RE.finditer(low):
        for low_term, term, zh, tier in index["literal"].get(_bucket_key(match.group(0)), ()):
            start = match.start()
            end = start + len(low_term)
            if low.startswith(low_term, start) and _is_term_boundary(low, end):
                yield start, end, term, zh, tier
    for regex, base, zh, tier in index["patterned"]:
        for match in re.finditer(regex, text, re.IGNORECASE):
            yield match.start(), match.end(), base, zh, tier


def _collect_matches(text: str, index: dict) -> list:
    """收集全部命中并按"位置优先、同位置取最长"去重叠"""
    if not text:
        return []
    matches = sorted(_iter_term_matches(text, index), key=lambda m: (m[0], -(m[1] - m[0])))
    kept = []
    last_end = -1
    for match in matches:
        if match[0] < last_end:
            continue
        kept.append(match)
        last_end = match[1]
    return kept


def find_relevant_terms(text: str, glossary: dict) -> dict:
    """查找文本中出现的专业术语

    支持模糊匹配: * 表示0-1个词, (xxx) 表示可选后缀；
    词条重叠时优先匹配更长的（如 "Java Edition" 优先于 "Edition"）。

    Args:
        text: 待翻译的文本
        glossary: 词汇表字典 {"terms": {...}, "soft": {...}, "placeholders": {...}}

    Returns:
        相关术语的字典 {基础词: 中文}
    """
    if not text or not glossary:
        return {}
    return {term: zh for _, _, term, zh, _ in _collect_matches(text, _get_term_index(glossary))}


def _is_standalone(text: str, start: int, end: int) -> bool:
    """判断命中是否"整段独立出现"（前后没有字母/数字/汉字）"""
    return not _TEXT_NOISE_RE.search(text[:start]) and not _TEXT_NOISE_RE.search(text[end:])


def select_relevant_terms(text, glossary: dict) -> dict:
    """按分层策略挑选要注入的术语

    - hard：命中即注入（多词专有名词）
    - soft：整段独立出现，或原文大小写与词条完全一致时注入
    - soft_strict：仅在整段独立出现时注入（Speed→迅捷，而句中的 speed 是"速度"）

    Args:
        text: 单个文本，或文本列表（列表中每项单独判定"独立出现"）

    Returns:
        {英文: {"zh": 译名, "tier": 层级, "standalone": 是否独立出现}}
    """
    if not text or not glossary:
        return {}
    items = [text] if isinstance(text, str) else list(text)
    index = _get_term_index(glossary)

    chosen = {}
    for item in items:
        if not item:
            continue
        for start, end, term, zh, tier in _collect_matches(item, index):
            standalone = _is_standalone(item, start, end)
            if tier == "soft_strict" and not standalone:
                continue
            if tier == "soft" and not (standalone or item[start:end] == term):
                continue
            info = chosen.get(term)
            if info is None:
                chosen[term] = {"zh": zh, "tier": tier, "standalone": standalone}
            elif standalone:
                info["standalone"] = True
    return chosen


def build_glossary_prompt(relevant_terms: dict, placeholders: dict = None,
                          soft_terms: dict = None, ambiguous: dict = None) -> str:
    """根据相关术语构建提示词片段，支持占位符替换

    Args:
        relevant_terms: 强制译名 {英文: 中文}
        placeholders: 占位符配置 {占位符: 说明}
        soft_terms: 条件译名 {英文: 中文}，用于"仅当指游戏术语时"的提示
        ambiguous: 同英文多译名记录 {英文: {"primary": ..., "others": [...]}}

    Returns:
        提示词字符串
    """
    relevant_terms = relevant_terms or {}
    soft_terms = soft_terms or {}
    if not relevant_terms and not soft_terms:
        return ""

    placeholders = placeholders or {}
    ambiguous = ambiguous or {}

    def _format(en: str, zh: str) -> str:
        zh_expanded = zh
        # 将占位符替换为对应的说明文字或英文原词
        for placeholder, description in placeholders.items():
            if placeholder in zh_expanded:
                if placeholder == "(*)":
                    zh_expanded = zh_expanded.replace(placeholder, f"({en})")
                else:
                    zh_expanded = zh_expanded.replace(placeholder, f"({description})")
        note = ambiguous.get(en) or {}
        if note.get("others"):
            zh_expanded += f"（另有官方译名：{'／'.join(note['others'])}，按语境选择）"
        return f"  - {en} → {zh_expanded}"

    parts = []
    if relevant_terms:
        parts.append("\n专业术语对照（请严格使用以下译名）：\n"
                     + "\n".join(_format(en, zh) for en, zh in relevant_terms.items()))
    if soft_terms:
        parts.append("\n术语提示（仅当该词在此处指游戏术语时使用译名，否则按普通词翻译）：\n"
                     + "\n".join(_format(en, zh) for en, zh in soft_terms.items()))
    return "".join(parts)


def build_glossary_prompt_for(text, glossary: dict, label: str = "") -> str:
    """挑选术语并生成提示词片段，无命中时返回空串

    Args:
        text: 单个文本或文本列表
        glossary: 词汇表字典
        label: 日志前缀（如 "批次 3"）
    """
    selected = select_relevant_terms(text, glossary)
    if not selected:
        return ""
    hard_terms = {en: i["zh"] for en, i in selected.items() if i["tier"] == "hard"}
    soft_terms = {en: i["zh"] for en, i in selected.items() if i["tier"] != "hard"}
    prompt = build_glossary_prompt(
        hard_terms, glossary.get("placeholders"), soft_terms, glossary.get("ambiguous")
    )
    prefix = f"[词汇表] {label} " if label else "[词汇表] "
    log_debug(f"{prefix}添加 {len(selected)} 个术语（强制 {len(hard_terms)}／提示 {len(soft_terms)}）")
    return prompt


# ── 译名一致性校验（方案 C）──────────────────────────
#
# 只校验"强制层"(hard) 且译名是纯中文短词的条目：
#   * 提示层(soft) 本来就是"看语境"，模型不用它是对的，校验会误判
#   * "Minecraft: 基岩版"、"混沌立方(*)"这类值没法做包含判断
# 收敛性由三点保证，不依赖重试纪律：
#   1. 判定是纯本地子串包含，同一输入永远同一结论，不存在 A/B 振荡
#   2. 轮数固定（默认 1 轮），代码里是 for 不是 while
#   3. 只重译仍未通过的条目，且新译文"通过校验才替换"，结果单调不变差

_VERIFIABLE_ZH_RE = re.compile(r"[\u4e00-\u9fff]{2,12}")
_PLACEHOLDER_MARKS = ("(*)", "(~)", "(-)")


def _verification_core(zh: str) -> str | None:
    """取出可用于包含判断的译名；说明性/带占位符/含 ASCII 的值返回 None"""
    if not zh:
        return None
    core = zh.strip()
    if any(mark in core for mark in _PLACEHOLDER_MARKS):
        return None
    # 纯中文短词才校验：排除 "只有是状态效果时译为…" 这类说明和 "Minecraft: 基岩版"
    return core if _VERIFIABLE_ZH_RE.fullmatch(core) else None


def select_verifiable_terms(text, glossary: dict) -> dict:
    """挑出"承诺必用且校验得动"的译名 {英文: 中文}"""
    if not text or not glossary:
        return {}
    ambiguous = glossary.get("ambiguous") or {}
    verifiable = {}
    for en, info in select_relevant_terms(text, glossary).items():
        if info["tier"] != "hard" or en in ambiguous:
            continue
        core = _verification_core(info["zh"])
        if core:
            verifiable[en] = core
    return verifiable


def find_missing_terms(source: str, translated: str, glossary: dict) -> dict:
    """返回译文中缺失的官方译名 {英文: 译名}"""
    if not source or not translated:
        return {}
    return {
        en: zh
        for en, zh in select_verifiable_terms(source, glossary).items()
        if zh not in translated
    }


def repair_glossary_misses(items, translations: dict, glossary: dict, run_batch,
                           prompts: dict, max_rounds: int = 1, max_items: int = 20) -> dict:
    """校验并对未使用官方译名的条目做定点重译（有界、单调）

    Args:
        items: [{"id": "t0000", "text": ...}, ...]
        translations: {translate_idx: 译文}
        glossary: 词汇表
        run_batch: (batch_items, system_prompt) -> {translate_idx: 译文}
        prompts: 配置里的 prompts 段（取 translate_blocks_system）
        max_rounds: 最多重译轮数（0 表示只校验不重译）
        max_items: 每轮最多重译多少条

    Returns:
        更新后的 translations（原地修改并返回）
    """
    if not items or not glossary or max_rounds <= 0:
        return translations

    total_repaired = 0
    for round_no in range(max_rounds):
        misses = {}
        for idx, item in enumerate(items):
            missing = find_missing_terms(item["text"], translations.get(idx, ""), glossary)
            if missing:
                misses[idx] = missing
        if not misses:
            break

        batch, notes = [], []
        for idx, missing in list(misses.items())[:max_items]:
            item = items[idx]
            batch.append(item)
            notes.append(
                f"  - {item['id']}: " + "；".join(f"{en} 必须译为「{zh}」" for en, zh in missing.items())
            )
        repair_prompt = prompts["translate_blocks_system"] + (
            "\n以下条目漏用了指定译名，请重新翻译。必须让「」里的中文原样出现在译文中：\n"
            + "\n".join(notes)
        )
        fixed = run_batch(batch, repair_prompt) or {}

        applied = 0
        for item in batch:
            idx = int(str(item["id"])[1:])
            new_text = fixed.get(idx)
            if not new_text:
                continue
            if find_missing_terms(item["text"], new_text, glossary):
                continue   # 重译仍不合规 → 丢弃，保留旧译文，绝不来回横跳
            translations[idx] = new_text
            applied += 1

        total_repaired += applied
        log_info(f"[词汇表校验] 第 {round_no + 1} 轮: {len(misses)} 项译名缺失，"
              f"重译 {len(batch)} 项，修复 {applied} 项")
        if applied == 0:
            break   # 模型不配合，再试也是白烧 token

    remaining = sum(
        1 for idx, item in enumerate(items)
        if translations.get(idx) and find_missing_terms(item["text"], translations[idx], glossary)
    )
    if remaining:
        log_info(f"[词汇表校验] 仍有 {remaining} 项未使用官方译名（已重译 {total_repaired} 项），放行并保留原译")
    return translations


# ── 工具函数 ─────────────────────────────────────────

def _normalize_whitespace(s: str) -> str:
    if not s:
        return ""
    s = s.replace("\u00A0", "<<<NBSP>>>")
    s = re.sub(r"\s+", " ", s).strip()
    s = s.replace("<<<NBSP>>>", " ")
    return s


def _extract_text_preserve_links(tag: Tag, base_url: str = "", stop_at_lists: bool = False) -> str:
    parts = []

    def walk(node):
        if isinstance(node, NavigableString):
            text = str(node)
            if text:
                parts.append(text)
            return
        if not isinstance(node, Tag):
            return
        tag_name = (node.name or "").lower()
        if stop_at_lists and tag_name in ("ul", "ol"):
            return
        if tag_name == "br":
            parts.append("\n")
            return
        if tag_name == "a":
            href = node.get("href", "").strip()
            href = urljoin(base_url, href) if base_url else href
            visible_text = _normalize_whitespace(node.get_text(" ", strip=True))
            if href and visible_text:
                parts.append(f"[{visible_text}]({href})")
            elif href:
                parts.append(f"<{href}>")
            elif visible_text:
                parts.append(visible_text)
            return
        if tag_name in ("code", "kbd", "samp"):
            code_text = _normalize_whitespace(node.get_text(" ", strip=True))
            if code_text:
                parts.append(f"\u00A0`{code_text}`\u00A0")
            return
        if tag_name == "img":
            # 段落/列表项内嵌的图片；单独成块的图片由 walk() 里的 img 分支处理
            src = (node.get("src") or node.get("data-src") or "").strip()
            if src:
                src = urljoin(base_url, src) if base_url else src
                alt = _normalize_whitespace(node.get("alt", ""))
                parts.append(f"![{alt}]({src})")
            return
        for child in node.children:
            walk(child)
        if tag_name in ("p", "li", "blockquote"):
            parts.append("\n")

    walk(tag)
    lines = [_normalize_whitespace(line) for line in "".join(parts).split("\n")]
    result = "\n".join(lines)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


def extract_blocks_in_order(container: Tag, blocks: list, base_url: str = ""):
    """从 HTML 容器中按顺序提取结构化内容块"""
    if not container:
        return

    def add_text_block(block_type: str, source_text: str, meta=None):
        source_text = (source_text or "").strip()
        if not source_text:
            return
        lines = [line.strip() for line in source_text.split("\n") if line.strip()]
        for line in lines:
            if not line:
                continue
            blocks.append({
                "id": f"b{len(blocks)+1:04d}",
                "type": block_type,
                "source_text": line,
                "translated_text": "",
                "meta": meta or {}
            })

    def add_code_block(source_text: str, meta=None):
        source_text = (source_text or "").strip()
        if not source_text:
            return
        blocks.append({
            "id": f"b{len(blocks)+1:04d}",
            "type": "pre",
            "source_text": source_text,
            "translated_text": "",
            "meta": meta or {}
        })

    def add_img_block(src: str, alt: str = "", meta=None):
        src = (src or "").strip()
        if not src:
            return
        src = urljoin(base_url, src) if base_url else src
        img_meta = {"src": src, "alt": alt or ""}
        if meta:
            img_meta.update(meta)
        blocks.append({
            "id": f"b{len(blocks)+1:04d}",
            "type": "img",
            "source_text": "",
            "translated_text": "",
            "meta": img_meta
        })

    def walk(node):
        if isinstance(node, NavigableString):
            text = _normalize_whitespace(str(node))
            if text:
                add_text_block("text", text)
            return
        if not isinstance(node, Tag):
            return
        tag_name = (node.name or "").lower()
        if tag_name == "pre":
            code_text = node.get_text("\n", strip=True).strip()
            if code_text:
                add_code_block(code_text.replace('\t', '  '))
            return
        if tag_name == "img":
            add_img_block(node.get("src"), node.get("alt", ""))
            return
        if tag_name in ("ul", "ol"):
            def process_list(list_node, indent_level=0):
                for li in list_node.find_all("li", recursive=False):
                    li_text_parts = []
                    for child in li.children:
                        if isinstance(child, NavigableString):
                            text = _normalize_whitespace(str(child))
                            if text:
                                li_text_parts.append(text)
                        elif isinstance(child, Tag):
                            if (child.name or "").lower() not in ("ul", "ol"):
                                text = _extract_text_preserve_links(child, base_url=base_url, stop_at_lists=True)
                                if text:
                                    li_text_parts.append(text)
                    li_text = " ".join(li_text_parts).strip()
                    if li_text:
                        add_text_block("li", li_text, meta={"indent_level": indent_level})
                    for nested_list in li.find_all(["ul", "ol"], recursive=False):
                        process_list(nested_list, indent_level + 1)
            process_list(node, indent_level=0)
            return
        if tag_name in ("h1", "h2", "h3", "h4"):
            heading_text = _extract_text_preserve_links(node, base_url=base_url)
            heading_text = re.sub(r'<https?://[^>]+>$', '', heading_text).strip()
            add_text_block(tag_name, heading_text)
            return
        if tag_name == "p":
            para_text = _extract_text_preserve_links(node, base_url=base_url)
            add_text_block(tag_name, para_text)
            return
        if tag_name == "blockquote":
            para_text = _extract_text_preserve_links(node, base_url=base_url)
            add_text_block(tag_name, para_text)
            return
        for child in node.children:
            walk(child)

    for child in container.children:
        walk(child)


# ── Feedback 网站爬虫 ───────────────────────────────

_TLS_ERROR_MARKERS = (
    "certificate",
    "cert verify",
    "curl: (51)",
    "curl: (58)",
    "curl: (60)",
    "handshake",
    "ssl connect",
    "sslcertverificationerror",
    "unable to get local issuer",
)


def _looks_like_cert_error(exc) -> bool:
    """判断异常是否属于 TLS/证书校验失败（用于给出可操作的提示）。"""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in _TLS_ERROR_MARKERS)


# 文章正文里的发布日期：Zendesk 的正文把「Posted:」和首段塞在同一个 <p> 里，
# 直接 get_text() 会把整段正文拼进来，所以只取符合日期格式的那一段。
_POSTED_DATE_RE = re.compile(r'(\d{1,2}\s+[A-Za-z]+\s+\d{4})')


def _extract_posted_date(body_div):
    """从 article-body 中提取「25 September 2026」形式的发布日期。"""
    if not body_div:
        return ''
    posted = body_div.find('strong', string='Posted:')
    if not posted or not posted.parent:
        return ''
    raw = posted.parent.get_text(' ', strip=True)
    match = _POSTED_DATE_RE.search(raw)
    return match.group(1) if match else ''


# Feedback 文章正文缓存（URL → {title, content, posted_date, url}）。
# process_feedback_news 每篇文章都会新建 FeedbackScraper 实例，
# 用模块级缓存才能让"列表 API 已带正文"这件事真正省掉文章页请求。
_FEEDBACK_ARTICLE_CACHE = {}
_FEEDBACK_ARTICLE_CACHE_LIMIT = 50


def _cache_feedback_article(url, article):
    """缓存文章正文，容量满时丢弃最早的一条（插入顺序即抓取顺序）。"""
    if not url:
        return
    if url not in _FEEDBACK_ARTICLE_CACHE and len(_FEEDBACK_ARTICLE_CACHE) >= _FEEDBACK_ARTICLE_CACHE_LIMIT:
        _FEEDBACK_ARTICLE_CACHE.pop(next(iter(_FEEDBACK_ARTICLE_CACHE)))
    _FEEDBACK_ARTICLE_CACHE[url] = article


class FeedbackScraper:
    """
    Minecraft Feedback 网站爬虫类
    使用 curl_cffi 模拟真实浏览器，绕过 Cloudflare Bot Management 防护
    """

    def __init__(self, config):
        if not CURL_CFFI_AVAILABLE:
            raise ImportError(
                "curl_cffi 未安装。Feedback 爬虫需要 curl_cffi 来绕过 Cloudflare 防护。\n"
                "请运行: pip install curl_cffi"
            )
        self.config = config
        self.feedback_config = config.get('feedback_site', {})
        self.base_url = self.feedback_config.get('base_url', 'https://feedback.minecraft.net')
        self.timeout = self.feedback_config.get('timeout', 30)
        # 页面层（HTML / RSS）带 Cloudflare Bot Management，会被挑战；
        # 站方提供的 Zendesk Help Center 公开 API 不受影响，因此默认优先走 API。
        self.use_api = self.feedback_config.get('use_api', True)
        self.api_locale = self.feedback_config.get('api_locale', 'en-us')
        self.headers = {
            'Accept': (
                'text/html,application/xhtml+xml,application/xml;q=0.9,'
                'image/avif,image/webp,image/apng,*/*;q=0.8'
            ),
            'Accept-Language': 'zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7',
            'Accept-Encoding': 'gzip, deflate, br',
            'DNT': '1',
            'Upgrade-Insecure-Requests': '1',
            'Sec-Fetch-Site': 'none',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-User': '?1',
            'Sec-Fetch-Dest': 'document',
        }
        self.session = cffi_requests.Session()
        # curl_cffi 自带 certifi 信任库，不走系统证书存储。
        # 代理 / VPN / 杀毒软件做 TLS 解密时，其根证书不在 certifi 里，
        # 就会报 curl: (60) unable to get local issuer certificate。
        # 判定与 requests 那几条路径共用 utils.http_verify：ca_bundle 优先，否则看 verify_ssl。
        http_config = config.get('http', {})
        self.ca_bundle = http_config.get('ca_bundle') or ''
        self.verify_ssl = http_config.get('verify_ssl', True)
        self.verify = http_verify(http_config)

    def fetch_page(self, url, referer=None, max_retries=3):
        full_url = urljoin(self.base_url, url)
        headers = self.headers.copy()
        if referer:
            headers['Referer'] = referer

        log_debug(f"[Feedback] 请求 URL: {full_url}")
        log_debug(f"[Feedback] 请求头: {headers}")

        for attempt in range(max_retries):
            try:
                if attempt > 0:
                    wait = attempt * 5
                    log_warning(f"[Feedback] 第 {attempt} 次重试，等待 {wait} 秒...")
                    time.sleep(wait)

                log_debug(f"[Feedback] 发送请求 (尝试 {attempt + 1}/{max_retries})")
                response = self.session.get(
                    full_url, headers=headers,
                    timeout=self.timeout, impersonate="chrome",
                    verify=self.verify
                )

                # 记录响应详情
                log_debug(f"[Feedback] 响应状态码: {response.status_code}")
                log_debug(f"[Feedback] 响应头: {dict(response.headers)}")

                # 检查是否为 Cloudflare 挑战页面
                if response.status_code == 403:
                    log_error("[Feedback] 403 Forbidden - 可能触发 Cloudflare 防护")
                    log_debug(f"[Feedback] 响应内容前500字符: {response.text[:500]}")
                    # 检查是否是 Cloudflare 挑战
                    if 'cf-mitigated' in response.headers or 'cloudflare' in response.text.lower():
                        log_error("[Feedback] 检测到 Cloudflare 挑战页面")
                    if attempt < max_retries - 1:
                        continue
                    return None

                if response.status_code == 429:
                    log_error("[Feedback] 429 Too Many Requests - 请求过于频繁")
                    if attempt < max_retries - 1:
                        continue
                    return None

                response.raise_for_status()
                response.encoding = 'utf-8'
                log_info(f"[Feedback] 页面获取成功: {full_url}")
                return BeautifulSoup(response.text, 'html.parser')

            except Exception as e:
                if _looks_like_cert_error(e):
                    log_error(f"[Feedback] TLS 证书校验失败 {full_url}: {type(e).__name__}: {e}")
                    if self.verify:
                        log_error(
                            "[Feedback] curl_cffi 使用自带的 certifi 信任库，代理/VPN 或杀毒软件"
                            "做 TLS 解密时其根证书不在库中。请在 config.json 的 http 段设置 "
                            '"verify_ssl": false 跳过校验，或用 "ca_bundle" 指向本单位/杀毒软件的 '
                            "CA 证书（.pem 文件）"
                        )
                    else:
                        log_error(
                            "[Feedback] 已跳过证书校验（http.verify_ssl=false），TLS 仍在握手阶段失败，"
                            "通常是代理未启动/端口不对、网络被拦截或 DNS 被污染，请检查代理与网络设置"
                        )
                else:
                    log_error(f"[Feedback] 获取页面失败 {full_url}: {type(e).__name__}: {e}")
                if hasattr(e, 'response') and e.response is not None:
                    log_debug(f"[Feedback] 错误响应状态码: {e.response.status_code}")
                    log_debug(f"[Feedback] 错误响应头: {dict(e.response.headers)}")
                if attempt < max_retries - 1:
                    continue
        return None

    def parse_knowledge_base(self, soup):
        sections_data = {}
        for section in soup.find_all('section', class_='section category-section'):
            title_link = section.find('h3', class_='section-tree-title')
            if not title_link:
                continue
            section_link = title_link.find('a', class_='section-tree-title-link')
            if not section_link:
                continue
            section_name = section_link.get_text(strip=True).replace(' →', '')
            section_url = section_link.get('href', '')
            articles = []
            article_list = section.find('ul', class_='article-list')
            if article_list:
                for li in article_list.find_all('li', class_='article-list-item'):
                    article_link = li.find('a', class_='article-list-link')
                    if article_link:
                        articles.append({
                            'title': article_link.get_text(strip=True),
                            'url': article_link.get('href', '')
                        })
            sections_data[section_name] = {
                'section_url': section_url,
                'articles': articles
            }
        return sections_data

    def parse_article(self, soup):
        result = {'title': '', 'content': '', 'posted_date': ''}
        title_elem = soup.find('h1', class_='article-title')
        if title_elem:
            result['title'] = title_elem.get_text(strip=True)
        article_body = soup.find('div', class_='article-body')
        if article_body:
            result['posted_date'] = _extract_posted_date(article_body)
            result['content'] = str(article_body)
        return result

    # ── Zendesk Help Center 公开 API ──────────────────
    # feedback.minecraft.net 的页面 / RSS 走 Cloudflare Bot Management（403 + cf-mitigated:
    # challenge），但站方给 Help Center 提供的 JSON API 可以直接访问，而且列表接口
    # 已包含正文 HTML。因此优先走官方 API：请求更少、更稳定，也不需要和反爬对抗。

    @staticmethod
    def _retry_after(response):
        """读取 429 的 Retry-After（秒），限制在 1~60 秒。"""
        with contextlib.suppress(AttributeError, TypeError, ValueError):
            value = response.headers.get('retry-after')
            if value:
                return max(1, min(int(float(value)), 60))
        return None

    @staticmethod
    def _article_id_from_url(url):
        """从 /hc/en-us/articles/49175370527501-xxx 里取出文章 ID。"""
        match = re.search(r'/articles/(\d+)', url or '')
        return match.group(1) if match else None

    def _api_get(self, path, params=None, max_retries=2):
        """请求 Help Center API，返回解析后的 JSON；失败返回 None。"""
        url = f"{self.base_url}/api/v2/help_center/{self.api_locale}/{path.lstrip('/')}"
        headers = {**self.headers, 'Accept': 'application/json'}
        for attempt in range(max_retries + 1):
            try:
                kwargs = {} if params is None else {'params': params}
                response = self.session.get(
                    url, headers=headers, timeout=self.timeout,
                    impersonate="chrome", verify=self.verify, **kwargs
                )
                if response.status_code == 429:
                    wait = self._retry_after(response) or 5 * (attempt + 1)
                    log_warning(f"[Feedback] API 限流（429），{wait} 秒后重试: {url}")
                    time.sleep(wait)
                    continue
                if response.status_code == 403:
                    log_warning(f"[Feedback] API 被 Cloudflare 挑战（403），改用页面解析: {url}")
                    return None
                if response.status_code >= 400:
                    log_warning(f"[Feedback] API 返回 {response.status_code}: {url}")
                    return None
                return response.json()
            except Exception as e:
                log_warning(f"[Feedback] API 请求失败 {url}: {type(e).__name__}: {e}")
                if attempt < max_retries:
                    time.sleep(2 * (attempt + 1))
        return None

    @staticmethod
    def _format_posted_date(value):
        """把 API 的 created_at（ISO8601）转成页面上的「25 September 2026」风格。"""
        months = ('January', 'February', 'March', 'April', 'May', 'June',
                  'July', 'August', 'September', 'October', 'November', 'December')
        try:
            parsed = datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ')
        except (TypeError, ValueError):
            return ''
        return f"{parsed.day} {months[parsed.month - 1]} {parsed.year}"

    def _article_from_api(self, article):
        """把 API 文章对象转成与页面解析一致的 {title, content, posted_date, url}。

        API 的 body 是 article-body 内部的 HTML，这里补一层 div.article-body，
        让 convert_feedback_html_to_blocks 与页面解析逻辑完全复用。
        """
        body = article.get('body') or ''
        soup = BeautifulSoup(f'<div class="article-body">{body}</div>', 'html.parser')
        body_div = soup.find('div', class_='article-body')
        posted_date = _extract_posted_date(body_div)
        return {
            'title': article.get('title') or article.get('name') or '',
            'content': str(body_div) if body_div else body,
            'posted_date': posted_date or self._format_posted_date(article.get('created_at', '')),
            'url': article.get('html_url') or article.get('url') or '',
            'id': article.get('id'),
        }

    def _get_latest_articles_via_api(self, limit_per_section):
        """按 section_id 调 API 取每个栏目的最新文章（正文一并缓存）。"""
        result = {}
        for section_config in self.feedback_config.get('sections', []):
            if not section_config.get('enabled', True):
                continue
            section_name = section_config.get('name')
            section_id = section_config.get('section_id')
            if not section_name or not section_id:
                continue
            articles_count = int(section_config.get('articles_count', limit_per_section))
            data = self._api_get(
                f"sections/{section_id}/articles.json",
                params={
                    'per_page': max(1, min(articles_count, 100)),
                    # 按发布时间倒序：updated_at 会因为旧文章被补改而被顶到前面
                    'sort_by': 'created_at',
                    'sort_order': 'desc',
                },
            )
            if not data:
                continue
            articles = []
            for raw in data.get('articles', []):
                if raw.get('draft'):
                    continue
                parsed = self._article_from_api(raw)
                if not parsed['url'] or not parsed['content']:
                    continue
                _cache_feedback_article(parsed['url'], parsed)
                articles.append({
                    'title': parsed['title'],
                    'url': parsed['url'],
                    'release_date': parsed['posted_date'],
                })
            if not articles:
                continue
            log_info(f"[Feedback] API 获取栏目「{section_name}」{len(articles)} 篇")
            result[section_name] = {
                'name_cn': section_config.get('name_cn', section_name),
                'section_url': section_config.get('url', ''),
                'articles': articles,
            }
        return result

    def get_latest_articles(self, limit_per_section=6):
        """优先走 Help Center API，缺栏目或失败时才回退页面解析。"""
        result = self._get_latest_articles_via_api(limit_per_section) if self.use_api else {}

        missing = [
            section_config.get('name')
            for section_config in self.feedback_config.get('sections', [])
            if section_config.get('enabled', True)
            and section_config.get('name')
            and section_config.get('name') not in result
        ]
        if missing:
            log_warning(f"[Feedback] API 未覆盖 {len(missing)} 个栏目，回退页面解析: {', '.join(missing)}")
            html_result = self._get_latest_articles_via_html(limit_per_section)
            for name in missing:
                if name in html_result:
                    result[name] = html_result[name]

        if not result:
            log_error("[Feedback] 未能获取任何栏目（API 与页面解析均失败）")
        return result

    def _get_latest_articles_via_html(self, limit_per_section=6):
        knowledge_base_url = self.feedback_config.get('knowledge_base_url')
        if not knowledge_base_url:
            log_error("[Feedback] 未配置 knowledge_base_url")
            return {}
        log_info(f"[Feedback] 获取 Knowledge Base: {knowledge_base_url}")
        soup = self.fetch_page(knowledge_base_url)
        if not soup:
            return {}
        sections_data = self.parse_knowledge_base(soup)
        configured_sections = self.feedback_config.get('sections', [])
        result = {}
        for section_config in configured_sections:
            if not section_config.get('enabled', True):
                continue
            section_name = section_config['name']
            section_name_cn = section_config.get('name_cn', section_name)
            articles_count = section_config.get('articles_count', limit_per_section)
            if section_name in sections_data:
                section_info = sections_data[section_name]
                articles = section_info['articles'][:articles_count]
                result[section_name] = {
                    'name_cn': section_name_cn,
                    'section_url': section_info['section_url'],
                    'articles': articles
                }
        return result

    def fetch_article_content(self, article_url):
        # 列表 API 已把正文带回来并缓存，这里直接命中，不再请求文章页
        cached = _FEEDBACK_ARTICLE_CACHE.get(article_url)
        if cached:
            log_debug(f"[Feedback] 命中 API 缓存: {article_url}")
            return cached

        if self.use_api:
            article_id = self._article_id_from_url(article_url)
            if article_id:
                data = self._api_get(f"articles/{article_id}.json")
                raw = (data or {}).get('article')
                if raw:
                    parsed = self._article_from_api(raw)
                    parsed['url'] = parsed['url'] or article_url
                    _cache_feedback_article(article_url, parsed)
                    return parsed

        log_info(f"[Feedback] 获取文章: {article_url}")
        referer = self.feedback_config.get('knowledge_base_url', self.base_url)
        soup = self.fetch_page(article_url, referer=referer)
        if not soup:
            return None
        article_data = self.parse_article(soup)
        article_data['url'] = article_url
        return article_data


def convert_feedback_html_to_blocks(html_content, base_url=""):
    """将 Feedback 文章的 HTML 内容转换为结构化 blocks"""
    soup = BeautifulSoup(html_content, 'html.parser')
    article_body = soup.find('div', class_='article-body')
    if not article_body:
        article_body = soup
    blocks = []
    extract_blocks_in_order(article_body, blocks, base_url=base_url)
    return blocks


def process_feedback_news(news_item: dict, config: dict) -> dict:
    """完整处理单篇 Feedback 文章"""
    article_started = time.monotonic()
    log_info("[Feedback] 开始处理文章: %s", news_item.get('title', ''))
    scraper = FeedbackScraper(config)
    article_content = scraper.fetch_article_content(news_item['url'])
    if not article_content:
        log_error("[Feedback] 无法获取文章内容: %s", news_item.get('url', ''))
        return None

    title_to_translate = article_content['title']
    translated_title = translate_text(
        title_to_translate,
        system_prompt=config["prompts"]["translate_title_system"],
        config=config,
    ) or ""
    if translated_title:
        log_info("[翻译] 标题: 原文「%s」→ 译文「%s」", title_to_translate, translated_title)
    else:
        log_warning("[翻译] 标题翻译失败，将使用原文: %s", title_to_translate)

    feedback_base_url = config.get('feedback_site', {}).get('base_url', 'https://feedback.minecraft.net')
    full_url = urljoin(feedback_base_url, news_item['url'])
    blocks = convert_feedback_html_to_blocks(article_content['content'], base_url=full_url)
    log_info("[Feedback] 正文解析: %d 个内容块（发布日期 %s）",
             len(blocks), article_content.get("posted_date") or "-")
    translate_blocks(blocks, config=config)
    summary = summarize_translated(blocks, title=translated_title, config=config)
    log_info("[Feedback] 单篇处理完成，用时 %s", _elapsed(article_started))

    return {
        "title": title_to_translate,
        "translated_title": translated_title,
        "translated_summary": summary,
        "release_date": article_content.get("posted_date", ""),
        "url": full_url,
        "section": news_item.get('section', ''),
        "section_cn": news_item.get('section_cn', ''),
        "blocks": blocks,
        "content": blocks_to_plaintext(blocks, field="source_text"),
        "translated_content": blocks_to_plaintext(blocks, field="translated_text"),
        "source": "feedback"
    }


# ── 翻译 ─────────────────────────────────────────────

def _clean_translation_value(value) -> str:
    """清理译文中的代码围栏、“译文：”前缀以及意外包裹的 JSON 外壳。

    模型偶尔会把整批结果塞进单个条目，或给译文加上解释性前缀。
    这里统一剥掉这些包装，避免脏数据进入最终输出。
    """
    text = str(value or "").strip()
    text = re.sub(r"^```(?:json|markdown|text|html)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text).strip()
    text = re.sub(r"^(?:以下是翻译后的内容|翻译后的内容|译文)\s*[:：]\s*", "", text).strip()

    # 译文内部若还嵌着 JSON 外壳，尝试取出真正的文本
    for marker in ('[{', '{"translations"', '{"translated_text"'):
        index = text.find(marker)
        if index < 0:
            continue
        try:
            parsed = json.JSONDecoder().raw_decode(text[index:])[0]
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            parsed = parsed.get("translations") or parsed.get("translated_text")
        if isinstance(parsed, list):
            values = []
            for item in parsed:
                if isinstance(item, dict):
                    item_text = item.get("translated_text") or item.get("text")
                    if item_text:
                        values.append(str(item_text).strip())
            if values:
                return "\n".join(values)
        if isinstance(parsed, str):
            return parsed.strip()
    return text


def _parse_json_response(text):
    """尽力把模型返回解析为 JSON，容忍 ```json 围栏；失败返回 None。"""
    if not text:
        return None
    with contextlib.suppress(json.JSONDecodeError):
        return json.loads(text)
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip())
    cleaned = re.sub(r"\s*```$", "", cleaned)
    with contextlib.suppress(json.JSONDecodeError):
        return json.loads(cleaned)
    return None


def _extract_translation_items(parsed_result):
    """从模型返回中取出条目列表，兼容 {"translations": [...]} 与裸数组两种结构。"""
    if isinstance(parsed_result, dict):
        for key in ("translations", "results", "items"):
            value = parsed_result.get(key)
            if isinstance(value, list):
                return value
        # 单条目对象： {"id": ..., "translated_text": ...}
        if "id" in parsed_result:
            return [parsed_result]
        return []
    if isinstance(parsed_result, list):
        return parsed_result
    return []


def _iter_json_objects(raw: str):
    """扫描文本里"括号闭合完整"的 JSON 对象，用于从截断的返回里抢救数据

    用栈记录每个 `{` 的位置，遇到 `}` 就吐出对应的完整片段；被截断的外层对象
    不会闭合，自然就不会被吐出。
    """
    stack = []
    in_string = False
    escaped = False
    for index, char in enumerate(raw):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            stack.append(index)
        elif char == "}" and stack:
            start = stack.pop()
            yield raw[start:index + 1]


def _salvage_translation_items(raw: str) -> list[dict]:
    """从被截断/损坏的返回里抢救出完整条目

    典型场景：模型输出撞上 max_tokens 或连接中断，返回的 JSON 尾部被切掉。
    整体 json.loads 必然失败，但前面若干个 {"id": ..., "translated_text": ...}
    是完整的，捞出来就能少重发半个批次。
    """
    if not raw or "{" not in raw:
        return []
    salvaged = []
    for chunk in _iter_json_objects(raw):
        if '"id"' not in chunk:
            continue
        with contextlib.suppress(json.JSONDecodeError):
            obj = json.loads(chunk)
            if isinstance(obj, dict) and "id" in obj:
                salvaged.append(obj)
    return salvaged


# 记录服务端拒绝过的 response_format（host, model, 类型），
# 避免同一个模型在本次运行里每次调用都白白撞一次 400。
_REJECTED_RESPONSE_FORMATS = set()


def _response_format_candidates(cfg, response_schema):
    """按服务端能力从强到弱排列本次请求可用的 response_format。

    不同 OpenAI 兼容服务端的结构化输出能力不同：有的支持完整的 json_schema，
    DeepSeek 只支持 {"type": "json_object"}，还有的服务端两者都不支持。
    候选末尾的 None 表示完全不传 response_format，退回用提示词约束 JSON。
    """
    oc = cfg.get("openai_compat", {})
    if not response_schema or not oc.get("json_schema", True):
        return [None]

    host = str(oc.get("host", ""))
    model = str(oc.get("model", ""))
    candidates = [
        {
            "type": "json_schema",
            "json_schema": {
                "name": "translation_result",
                "strict": True,
                "schema": response_schema,
            },
        },
        {"type": "json_object"},
        None,
    ]
    return [
        fmt for fmt in candidates
        if fmt is None or (host, model, fmt["type"]) not in _REJECTED_RESPONSE_FORMATS
    ]


def _apply_response_format(payload, fmt):
    """写入 response_format；json_object 模式要求提示词里出现 json 字样。"""
    if not fmt:
        payload.pop("response_format", None)
        return
    payload["response_format"] = fmt
    if fmt["type"] == "json_object":
        system_message = payload["messages"][0]
        if "json" not in str(system_message.get("content", "")).lower():
            # 部分服务端（如 DeepSeek）要求提示词显式提到 JSON 才允许 json_object
            system_message["content"] = (
                f"{system_message.get('content', '')}\n"
                "请只输出 JSON 对象，不要输出其他内容。"
            )


def _read_body(response):
    """尽力读取响应体；zstd 等 requests 不支持的编码会抛错，此时返回 None。"""
    try:
        body = response.text
    except Exception:
        return None
    return body if isinstance(body, str) else None


def _short_error(response, limit=300):
    """截取响应体，便于定位 400/5xx 的具体原因。"""
    if response is None:
        return "<无响应>"
    body = _read_body(response)
    if body is None:
        encoding = ""
        with contextlib.suppress(Exception):
            encoding = response.headers.get("content-encoding", "")
        return f"<无法解码响应体，content-encoding={encoding or '未知'}>"
    body = body.strip().replace("\n", " ")
    return body[:limit] if body else "<空响应体>"


def _is_response_format_rejected(response):
    """判断 400 是否是"服务端不支持该 response_format"引起的。"""
    if response.status_code != 400:
        return False
    body = _read_body(response)
    if body is None:
        # 连响应体都解不出来时无法判断原因，直接降级：
        # 换成更保守的输出格式不影响结果正确性
        return True
    body = body.lower()
    return "response_format" in body or "json_schema" in body or "json schema" in body


def translate_text(text, system_prompt=None, use_glossary=True, config=None, glossary=None,
                   response_schema=None):
    """
    调用 OpenAI 兼容 API 翻译文本（支持自动重试）

    Args:
        text: 待翻译的文本
        system_prompt: 系统提示词（可选）
        use_glossary: 是否使用词汇表动态添加术语对照（默认 True）
        config: 配置字典，None 时使用模块级 CFG
        glossary: 词汇表字典，None 时使用模块级 GLOSSARY
        response_schema: JSON Schema dict，传入且 openai_compat.json_schema 为真时
            启用结构化输出，强制模型返回符合该 schema 的 JSON
    """
    cfg = config or _get_cfg()
    gls = glossary if glossary is not None else _get_glossary()
    system_prompt = system_prompt or cfg["prompts"]["translate_text_default"]

    # 动态添加相关术语到提示词
    if use_glossary and gls:
        system_prompt = system_prompt + build_glossary_prompt_for(text, gls)

    host = cfg["openai_compat"]["host"]
    endpoint = cfg["openai_compat"]["endpoint"]
    api_key = cfg["openai_compat"]["api_key"]
    model = cfg["openai_compat"]["model"]
    max_tokens = int(cfg["openai_compat"].get("max_tokens", 10000))
    timeout = int(cfg["openai_compat"].get("timeout", 120))
    # 翻译请求带着 bearer API key，这里的 verify 必须是 ca_bundle/verify_ssl 的统一判定，
    # 否则配了 ca_bundle 的 TLS 解密环境会在这一步直接证书报错
    verify = http_verify(cfg["http"])
    max_retries = int(cfg.get("retry", {}).get("translation", {}).get("max_retries", 3))
    proxies = _make_proxies(cfg)

    if not api_key or "********" in api_key:
        log_error("[翻译] 错误: 未配置 API Key")
        return None
    if not host or "example" in host:
        log_error("[翻译] 错误: 未配置 API Host")
        return None
    if not model or "your-" in model:
        log_error("[翻译] 错误: 未配置 Model")
        return None

    api_url = f"https://{host}{endpoint}"
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    # 结构化输出：仅在调用方提供 schema 且配置开启时使用。
    # 服务端不支持当前方式时按候选列表降级，见 _response_format_candidates。
    format_candidates = _response_format_candidates(cfg, response_schema)
    format_index = 0

    retry_count = 0
    while format_index < len(format_candidates) and retry_count <= max_retries:
        current_format = format_candidates[format_index]
        # 每轮重建 payload：上一轮的 response_format 与提示词补充不能残留
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": text}
            ],
            "max_tokens": max_tokens
        }
        _apply_response_format(payload, current_format)

        try:
            if retry_count > 0:
                log_warning(f"[翻译] 第 {retry_count} 次重试（共 {max_retries} 次）...")
            log_debug("[翻译] 请求: model=%s host=%s 输入 %d 字符 提示词 %d 字符",
                      model, host, len(text), len(system_prompt))
            call_started = time.monotonic()
            response = requests.post(
                api_url, json=payload, headers=headers,
                timeout=timeout, verify=verify, proxies=proxies
            )
            # 服务端不支持该结构化输出方式时立即降级，不占用重试次数
            if current_format and _is_response_format_rejected(response):
                _REJECTED_RESPONSE_FORMATS.add((host, model, current_format["type"]))
                log_warning("[翻译] 服务端不支持 response_format=%s，降级重试: %s",
                            current_format['type'], _short_error(response))
                format_index += 1
                continue
            response.raise_for_status()
            result = response.json()
            choice = result["choices"][0]
            content = choice["message"]["content"]
            usage = result.get("usage") or {}
            log_info("[翻译] API 调用完成: 输入 %d 字符 → 输出 %d 字符，用时 %s，tokens %s→%s",
                     len(text), len(content or ""), _elapsed(call_started),
                     usage.get("prompt_tokens", "-"), usage.get("completion_tokens", "-"))
            if choice.get("finish_reason") == "length":
                # 输出被 max_tokens 截断：调用方会靠拆分重试补救，这里只做提示
                log_warning(f"[翻译] 警告: 输出被 max_tokens={max_tokens} 截断（finish_reason=length）")
            return content
        except requests.exceptions.Timeout:
            log_warning("[翻译] 请求超时（%s 秒，用时 %s）", timeout, _elapsed(call_started))
        except requests.exceptions.ConnectionError as e:
            log_error("[翻译] 连接失败: %s", e)
        except requests.exceptions.HTTPError as e:
            log_error("[翻译] HTTP 错误: %s | 响应: %s", e, _short_error(getattr(e, 'response', None)))
        except (KeyError, IndexError) as e:
            log_error("[翻译] 响应格式错误: %s", e)
            return None
        except json.JSONDecodeError as e:
            log_error("[翻译] JSON 解析失败: %s", e)
            return None

        retry_count += 1
        if retry_count <= max_retries:
            time.sleep(retry_count * 2)

    if format_index >= len(format_candidates):
        log_error("[翻译] 服务端拒绝了所有结构化输出方式（json_schema/json_object/纯提示词），跳过")
    else:
        log_error("[翻译] 已重试 %d 次仍失败，跳过本次翻译（输入 %d 字符）", max_retries, len(text))
    return None


# ── 新闻获取 ─────────────────────────────────────────

def get_latest_news_list(page_size=None, config=None):
    """通过 Minecraft 官方 API 获取最新新闻列表"""
    cfg = config or _get_cfg()
    api_url = cfg["minecraft_api"]["search_url"]
    params = {
        "pageSize": page_size or cfg["minecraft_api"]["pageSize"],
        "sortType": cfg["minecraft_api"]["sortType"],
        "category": cfg["minecraft_api"]["category"]
    }
    headers = _make_headers(cfg)
    proxies = _make_proxies(cfg)

    try:
        log_debug("[API] 请求新闻列表: %s (pageSize=%s, sortType=%s, category=%s)",
                  api_url, params["pageSize"], params["sortType"], params["category"])
        call_started = time.monotonic()
        response = requests.get(
            api_url, params=params, headers=headers,
            timeout=int(cfg["http"].get("timeout", 120)), verify=http_verify(cfg["http"]), proxies=proxies
        )
        response.raise_for_status()
        result = response.json()
        items = result.get("result", {}).get("results", [])

        if not items:
            log_warning("[API] 新闻列表为空（HTTP %s，用时 %s）",
                        response.status_code, _elapsed(call_started))
            return []

        news_list = []
        seen_urls = set()
        site_base = cfg["minecraft_api"]["site_base"]
        for item in items:
            news_url = item.get("url", "")
            if news_url and news_url.startswith("/"):
                news_url = site_base + news_url
            # API 排序不稳定时同一批结果可能返回重复 URL，按 URL 去重
            if not news_url or news_url in seen_urls:
                continue
            seen_urls.add(news_url)
            news_list.append({
                "title": item.get("title", ""),
                "author": item.get("author", ""),
                "imageAltText": item.get("imageAltText", ""),
                "description": item.get("description", ""),
                "release_date": item.get("publishDate", ""),
                "url": news_url
            })

        log_info("[API] 获取新闻列表成功: %d 条（HTTP %s，原始 %d 条，去重 %d 条，用时 %s）",
                 len(news_list), response.status_code, len(items),
                 len(items) - len(news_list), _elapsed(call_started))
        for news in news_list:
            log_debug("[API]   - %s | %s", news.get("release_date") or "-", news["title"])
        return news_list

    except Exception as e:
        log_error("[API] 获取新闻列表失败: %s（URL: %s）", e, api_url, exc_info=True)
        return []


# ── Java 版本发现（Piston manifest） ─────────────────

def _version_id_to_url(version_id: str, news_type: str, cfg: dict):
    """把版本 ID 拼成官网文章 URL；该类型没有对应文章页时返回 None。

    官网按类型使用不同 slug（均已实测）：
      快照   minecraft-26-4-snapshot-9
      预发布 minecraft-26-4-pre-release-2
      RC     minecraft-26-3-release-candidate-3
      正式版 minecraft-java-edition-26-3
    Piston 的版本 ID 却是 26.4-pre-2 / 26.3-rc-3 / 1.21.5-pre1，
    所以要把 `-pre` / `-rc` 展开成官网的 `-pre-release` / `-release-candidate`。
    """
    templates = cfg.get("version_manifest", {}).get("url_templates", {})
    template = templates.get(news_type)
    if not template:
        return None
    slug = version_id.replace(".", "-")
    # 后面可能直接跟数字（1.21.5-pre1）也可能还有分隔符（26.4-pre-2），
    # 官网统一写成 -pre-release-N / -release-candidate-N
    if news_type == "java_prerelease":
        slug = re.sub(r"-pre-?(\d)", r"-pre-release-\1", slug)
    elif news_type == "java_rc":
        slug = re.sub(r"-rc-?(\d)", r"-release-candidate-\1", slug)
    return template.format(version_id=slug)


def _classify_version_type(version_id: str, version_type: str) -> str:
    """把 Piston manifest 的版本映射为 news_types 中的类型键。"""
    vid = version_id.lower()
    if version_type == "release":
        return "java_release"
    # 版本号形如 1.21.5-rc1 / 1.21.5-pre1，也可能带分隔符（-rc-1）
    if re.search(r"-rc[-.\d]*$", vid):
        return "java_rc"
    if re.search(r"-pre[-.\d]*$", vid):
        return "java_prerelease"
    return "java_snapshot"


def _article_page_exists(url: str, cfg: dict) -> bool:
    """探测官网文章页是否已上线；只有明确的 404/410 才算不存在。

    版本清单经常比官网文章页先更新（26.4-pre-2：清单 10:00Z、文章 11:30Z），
    这时拼出来的 URL 会 404。若把它当普通失败，`max_article_attempts` 会在
    文章上线前就把 URL 记成「已处理」，这篇文章就永久丢了；另外官网偶尔会
    把文章挂到别的 slug（26.4 Snapshot 10 实际在 snapshot-9 下），盲拼出来的
    URL 永远不会成功。所以发现阶段先探测一次，不存在就不入队。

    网络异常、TLS/代理错误、其它状态码（如 403 反爬）一律按「可能存在」放行：
    探测只是过滤明显不存在的候选，不能因为探测本身失败把正常候选吞掉。
    """
    try:
        response = requests.head(
            url, headers=_make_headers(cfg),
            timeout=int(cfg["http"].get("timeout", 120)),
            verify=http_verify(cfg["http"]), proxies=_make_proxies(cfg),
            allow_redirects=True,
        )
    except requests.RequestException as e:
        log_debug("[Manifest] 文章页探测失败，按可能存在处理: %s（%s）", url, e)
        return True
    if response.status_code in (404, 410):
        log_info("[Manifest] 文章页尚未上线，跳过: %s（HTTP %s）", url, response.status_code)
        return False
    return True


def get_java_news_from_manifest(config=None):
    """通过 Mojang Piston 版本清单获取最新 Java 版本更新文章候选。

    搜索 API 的 sortType=Recent 是按索引时间而非发布日期排序的，会漏掉或错排
    新版本日志；版本清单严格按 Mojang 发布顺序返回，因此用它补充 Java 版本的
    更新日志（其余新闻仍由搜索 API 提供）。

    Returns:
        候选文章列表（含 _version_type 字段），失败或未启用时返回空列表
    """
    cfg = config or _get_cfg()
    vm_cfg = cfg.get("version_manifest", {})
    if not vm_cfg.get("enabled", True):
        return []

    manifest_url = vm_cfg.get(
        "manifest_url", "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
    )
    max_versions = max(int(vm_cfg.get("max_versions", 5)), 1)

    try:
        log_debug("[Manifest] 请求版本清单: %s（最多探测 %d 个候选）", manifest_url, max_versions)
        call_started = time.monotonic()
        response = requests.get(
            manifest_url, headers=_make_headers(cfg),
            timeout=int(cfg["http"].get("timeout", 120)),
            verify=http_verify(cfg["http"]), proxies=_make_proxies(cfg)
        )
        response.raise_for_status()
        versions = response.json().get("versions", [])
    except Exception as e:
        log_error("[Manifest] 版本清单获取失败: %s", e, exc_info=True)
        return []

    news_list = []
    probed = 0
    for version in versions:
        # max_versions 是「探测窗口」：最多 HEAD 多少次，而不是最多产出多少条。
        # 按产出计数时，模板配错或官网暂时缺页会让循环一路扫到清单尾部，发出
        # 成百上千个 HEAD；按探测计数后每轮最多 max_versions 次请求，窗口内
        # 未上线的文章页下一轮还会重新探测。
        if probed >= max_versions:
            break
        version_id = version.get("id", "")
        version_type = version.get("type", "")
        # old_beta / old_alpha 没有对应的官网文章页
        if not version_id or version_type not in ("release", "snapshot"):
            continue
        news_type = _classify_version_type(version_id, version_type)
        article_url = _version_id_to_url(version_id, news_type, cfg)
        if not article_url:
            # 未配置该类型的 URL 模板，跳过（不知道 slug 规则就拼不出文章页）
            continue
        probed += 1
        if not _article_page_exists(article_url, cfg):
            continue
        news_list.append({
            "title": f"Minecraft {version_id}",
            "author": "",
            "imageAltText": "",
            "description": "",
            "release_date": "",
            "url": article_url,
            "_version_type": news_type,
        })

    log_info("[Manifest] 版本清单 %d 个版本 → 探测 %d 个候选，得到 %d 条 Java 版本候选（探测上限 %d 个，用时 %s）",
             len(versions), probed, len(news_list), max_versions, _elapsed(call_started))
    for news in news_list:
        log_debug("[Manifest]   - [%s] %s", news.get("_version_type"), news["url"])
    return news_list


def classify_news_type(title: str) -> str:
    """根据标题判断新闻类型"""
    from mcttk.core.utils import classify_article_type
    return classify_article_type(title, fallback="other")


# ── 文章解析 ─────────────────────────────────────────

def parse_article_page(article_url, config=None):
    """解析 Minecraft 新闻文章页面"""
    if not article_url:
        return None
    cfg = config or _get_cfg()
    headers = _make_headers(cfg)
    proxies = _make_proxies(cfg)

    try:
        log_debug("[解析] 请求文章页面: %s", article_url)
        call_started = time.monotonic()
        response = requests.get(
            article_url, headers=headers,
            timeout=int(cfg["http"].get("timeout", 120)), verify=http_verify(cfg["http"]), proxies=proxies
        )
        response.raise_for_status()
        soup = BeautifulSoup(response.text, "html.parser")

        title_tag = soup.find("h1")
        title = title_tag.get_text(strip=True) if title_tag else ""

        date_tag = soup.find("meta", {"property": "article:published_time"})
        release_date = date_tag.get("content", "") if date_tag else ""

        # 提取头图
        header_image_url = ""
        og_image = soup.find("meta", {"property": "og:image"})
        if og_image and og_image.get("content"):
            header_image_url = og_image["content"]
        if not header_image_url:
            article_head = soup.find("div", class_="article-head")
            if article_head:
                img_tag = article_head.find("img")
                if img_tag and img_tag.get("src"):
                    header_image_url = img_tag["src"]
        if header_image_url and header_image_url.startswith("/"):
            header_image_url = urljoin(article_url, header_image_url)

        # 提取内容块
        blocks = []
        seen_containers = set()

        def _container_signature(tag):
            if not tag:
                return None
            text = tag.get_text("\n", strip=True)
            text = re.sub(r"\s+", " ", text or "").strip()
            if not text:
                return None
            return hashlib.sha1(text.encode("utf-8")).hexdigest()  # noqa: S324

        candidates = []
        intro = soup.find("div", class_="article-text")
        if intro:
            candidates.append(intro)
        candidates.extend(soup.find_all("div", class_="article-section"))

        # 只提取 MC_AEM_Wrapper 中的 blockquote
        for wrapper in soup.find_all("div", class_="MC_AEM_Wrapper"):
            blockquotes = wrapper.find_all("blockquote")
            for bq in blockquotes:
                candidates.append(bq)

        for container in candidates:
            signature = _container_signature(container)
            if signature and signature in seen_containers:
                continue
            if signature:
                seen_containers.add(signature)
            extract_blocks_in_order(container, blocks, base_url=article_url)

        # 智能去重：去除连续重复 + 检测大段重复
        # 第一步：去除连续重复
        deduplicated = []
        prev_key = None
        for block in blocks:
            key = (
                block.get("type"),
                (block.get("source_text") or "").strip(),
                json.dumps(block.get("meta") or {}, sort_keys=True, ensure_ascii=False),
            )
            if key == prev_key:
                continue
            prev_key = key
            deduplicated.append(block)

        # 第二步：检测并移除大段重复（连续5个以上block重复）
        def find_duplicate_sequences(blocks, min_length=5):
            """查找重复的连续序列"""
            n = len(blocks)
            duplicates = []

            for i in range(n - min_length + 1):
                # 生成当前位置开始的序列签名
                seq_keys = []
                for j in range(i, min(i + 20, n)):  # 最多检查20个连续block
                    key = (
                        blocks[j].get("type"),
                        (blocks[j].get("source_text") or "").strip(),
                        json.dumps(blocks[j].get("meta") or {}, sort_keys=True, ensure_ascii=False),
                    )
                    seq_keys.append(key)

                # 在后续位置查找相同序列
                for k in range(i + min_length, n - min_length + 1):
                    match_length = 0
                    for offset in range(min(len(seq_keys), n - k)):
                        key_k = (
                            blocks[k + offset].get("type"),
                            (blocks[k + offset].get("source_text") or "").strip(),
                            json.dumps(blocks[k + offset].get("meta") or {}, sort_keys=True, ensure_ascii=False),
                        )
                        if seq_keys[offset] == key_k:
                            match_length += 1
                        else:
                            break

                    if match_length >= min_length:
                        duplicates.append((k, k + match_length))

            return duplicates

        # 查找重复序列
        duplicate_ranges = find_duplicate_sequences(deduplicated, min_length=5)

        # 标记要删除的索引
        indices_to_remove = set()
        for start, end in duplicate_ranges:
            for idx in range(start, end):
                indices_to_remove.add(idx)

        # 移除重复序列
        if indices_to_remove:
            log_info(f"[去重] 检测到大段重复，移除 {len(indices_to_remove)} 个block")
            deduplicated = [block for idx, block in enumerate(deduplicated) if idx not in indices_to_remove]

        # 第三步：去除长文本的非连续重复（可能是容器级重复导致的单个block重复）
        final_blocks = []
        seen_long_texts = {}  # {text_hash: first_index}

        for idx, block in enumerate(deduplicated):
            source_text = (block.get("source_text") or "").strip()
            block_type = block.get("type")

            # 只对长文本（>80字符）且非列表项的block进行去重
            if len(source_text) > 80 and block_type not in ("li",):
                text_key = (
                    block_type,
                    source_text,
                    json.dumps(block.get("meta") or {}, sort_keys=True, ensure_ascii=False),
                )

                if text_key in seen_long_texts:
                    first_idx = seen_long_texts[text_key]
                    # 如果两次出现间隔较近（<15个block），认为是异常重复，跳过
                    if idx - first_idx < 15:
                        log_warning(f"[去重] 跳过长文本重复 (间隔{idx - first_idx}): {source_text[:50]}...")
                        continue
                else:
                    seen_long_texts[text_key] = idx

            final_blocks.append(block)

        deduplicated = final_blocks

        for i, block in enumerate(deduplicated):
            block["id"] = f"b{i+1:04d}"

        type_counts = {}
        for block in deduplicated:
            block_type = block.get("type") or "?"
            type_counts[block_type] = type_counts.get(block_type, 0) + 1
        detail = "，".join(f"{k} {v}" for k, v in sorted(type_counts.items(), key=lambda kv: -kv[1]))
        log_info("[解析] 成功: 「%s」共 %d 个内容块（%s），发布日期 %s，用时 %s",
                 title or "(无标题)", len(deduplicated), detail or "空",
                 release_date or "-", _elapsed(call_started))
        return {
            "title": title,
            "release_date": release_date,
            "header_image_url": header_image_url,
            "blocks": deduplicated
        }

    except Exception as e:
        log_error("[解析] 文章解析失败: %s（URL: %s）", e, article_url, exc_info=True)
        return None


# ── 批量翻译 ─────────────────────────────────────────

def _chunk_items_for_translation(items, max_chars=1000, max_items=10):
    batches = []
    current_batch = []
    current_length = 0
    for item in items:
        item_length = len(json.dumps(item, ensure_ascii=False))
        if current_batch and (len(current_batch) >= max_items or current_length + item_length > max_chars):
            batches.append(current_batch)
            current_batch = []
            current_length = 0
        current_batch.append(item)
        current_length += item_length
    if current_batch:
        batches.append(current_batch)
    return batches


def _parse_batch_translation(translated_result: str, batch: list,
                             allow_line_fallback: bool = True) -> dict:
    """解析一批翻译返回 → {translate_idx: 译文}

    兼容 {"translations": [...]}、裸数组、纯文本按行对齐三种形态。

    Args:
        allow_line_fallback: 是否允许"纯文本按行对齐"回退。拆分重试时必须关掉：
            单条批次里模型的一段解释也会是"1 行 = 1 项"，会被当成译文写进结果。
    """
    batch_translations = {}
    # 兼容 {"translations": [...]} 与裸数组两种返回结构
    items = _extract_translation_items(_parse_json_response(translated_result))
    if not items:
        # 整体解析失败时先尝试从截断的 JSON 里抢救完整条目
        salvaged = _salvage_translation_items(translated_result)
        if salvaged:
            log_warning(f"[翻译] 返回不完整，已从残缺 JSON 抢救出 {len(salvaged)}/{len(batch)} 项")
            items = salvaged
    if items:
        for obj in items:
            if not isinstance(obj, dict) or "id" not in obj:
                continue
            tid = str(obj["id"])
            if not tid.startswith("t"):
                continue
            # 兼容 API 返回 translated_text 或 text 两种字段名
            value = _clean_translation_value(
                obj.get("translated_text") or obj.get("text") or ""
            )
            if not value:
                continue
            with contextlib.suppress(ValueError):
                batch_translations[int(tid[1:])] = value
    else:
        # 回退：模型完全没按 JSON 返回时，按行与输入顺序对齐。
        # 仅在"行数与条目数完全一致"且"返回内容不含 JSON 片段"时采用，
        # 否则模型的解释性文字会被当成译文写进最终结果。
        lines = [
            line.strip() for line in (translated_result or "").splitlines() if line.strip()
        ]
        looks_like_json = "{" in translated_result or "[" in translated_result
        if allow_line_fallback and not looks_like_json and len(lines) == len(batch):
            for item, line in zip(batch, lines, strict=True):
                tid = str(item["id"])
                if tid.startswith("t"):
                    with contextlib.suppress(ValueError):
                        batch_translations[int(tid[1:])] = _clean_translation_value(line)
        else:
            reason = "含 JSON 片段但无法解析" if looks_like_json else \
                f"行数({len(lines)})与条目数({len(batch)})不符"
            log_info(f"[翻译] 返回非标准 JSON（{reason}），已忽略该批返回")

    # 解析不出任何译文时必须显式告警：否则返回格式一变，整批译文会被静默丢弃
    if batch and not batch_translations:
        log_warning(f"[翻译] 警告: 未能解析出任何译文（期望 {len(batch)} 项），"
              f"返回内容前 200 字符: {translated_result[:200]!r}")
    return batch_translations


def _item_translate_idx(item: dict) -> int:
    """从 {"id": "t0007"} 取出 7；取不到返回 -1"""
    tid = str((item or {}).get("id") or "")
    if tid.startswith("t") and tid[1:].isdigit():
        return int(tid[1:])
    return -1


def translate_blocks(blocks: list, config=None, glossary=None) -> list:
    """批量翻译内容块"""
    if not blocks:
        return blocks
    cfg = config or _get_cfg()
    gls = glossary if glossary is not None else _get_glossary()

    for block in blocks:
        if block.get("type") == "pre":
            block["translated_text"] = block.get("source_text", "")

    items_to_translate = []
    block_index_map = {}
    for block_idx, block in enumerate(blocks):
        if block.get("type") in ("img", "pre"):
            continue
        source_text = (block.get("source_text") or "").strip()
        if not source_text:
            continue
        translate_idx = len(items_to_translate)
        items_to_translate.append({"id": f"t{translate_idx:04d}", "text": source_text})
        block_index_map[translate_idx] = block_idx

    if not items_to_translate:
        log_info("[翻译] 无需翻译（%d 个内容块里没有可译文本）", len(blocks))
        return blocks

    translate_started = time.monotonic()
    max_workers = int(cfg.get("concurrency", {}).get("translation_workers", 3))
    batch_max_chars = int(cfg.get("concurrency", {}).get("batch_max_chars", 1000))
    batch_max_items = int(cfg.get("concurrency", {}).get("batch_max_items", 10))
    # 返回被截断时允许拆几层重试（0 = 不重试，退回"整批丢弃"的旧行为）
    parse_retries = int(cfg.get("retry", {}).get("translation", {}).get("parse_retries", 2))
    batches = _chunk_items_for_translation(items_to_translate, max_chars=batch_max_chars, max_items=batch_max_items)
    system_prompt = cfg["prompts"]["translate_blocks_system"]
    translate_idx_to_translation = {}
    log_info("[翻译] 开始翻译 %d 个文本块（%d 批次，并发 %d，每批 ≤%d 字 / ≤%d 项）",
             len(items_to_translate), len(batches), max(1, max_workers),
             batch_max_chars, batch_max_items)

    # blocks 翻译的 JSON Schema（结构固定，可适配任意批次）
    blocks_schema = {
        "type": "object",
        "properties": {
            "translations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "translated_text": {"type": "string"}
                    },
                    "required": ["id", "translated_text"],
                    "additionalProperties": False
                }
            }
        },
        "required": ["translations"],
        "additionalProperties": False
    }

    def run_batch(batch, batch_system_prompt, allow_line_fallback=True):
        """发一批给模型并解析返回，失败返回 {}"""
        translated_result = translate_text(
            json.dumps(batch, ensure_ascii=False, indent=0),
            system_prompt=batch_system_prompt, use_glossary=False, config=cfg,
            response_schema=blocks_schema
        )
        if not translated_result:
            return {}
        return _parse_batch_translation(translated_result, batch, allow_line_fallback)

    def send_with_glossary(batch, label, allow_line_fallback=True):
        """按当前批次内容拼上术语提示后发送"""
        batch_system_prompt = system_prompt
        if gls:
            batch_texts = [item.get("text", "") for item in batch]
            batch_system_prompt = system_prompt + build_glossary_prompt_for(
                batch_texts, gls, label=label
            )
        return run_batch(batch, batch_system_prompt, allow_line_fallback)

    def translate_items(batch, label, depth=0):
        """翻译一批；有条目没解析出来就拆分重试（有界）

        模型返回被截断（撞 max_tokens、连接中断）时，整体 JSON 解析必然失败。
        这里先用 _parse_batch_translation 抢救出完整条目，只把缺的那几条
        对半拆分重试：批次越小越不容易再被截断，也避免整批重发浪费 token。
        递归深度受 retry.translation.parse_retries 限制，最多 1+2+4 次请求。
        拆分出来的重试不接受"按行对齐"回退 —— 单条批次的模型解释性文字
        也会满足"1 行 = 1 项"，那样等于把垃圾写进译文。
        """
        if not batch:
            return {}
        got = send_with_glossary(batch, label, allow_line_fallback=(depth == 0))
        missing = [item for item in batch if _item_translate_idx(item) not in got]
        if not missing:
            return got
        if depth >= parse_retries:
            log_error(f"[翻译] {label} 仍有 {len(missing)}/{len(batch)} 项未取到译文，放弃")
            return got

        if len(missing) > 1:
            mid = len(missing) // 2
            log_warning(f"[翻译] {label} 只解析出 {len(batch) - len(missing)}/{len(batch)} 项，"
                        f"拆分重试（{len(missing[:mid])}+{len(missing[mid:])} 项）")
            got.update(translate_items(missing[:mid], f"{label}.{depth + 1}a", depth + 1))
            got.update(translate_items(missing[mid:], f"{label}.{depth + 1}b", depth + 1))
        else:
            log_warning(f"[翻译] {label} 缺 1 项，单条重试")
            got.update(translate_items(missing, f"{label}.{depth + 1}", depth + 1))
        return got

    def translate_batch(batch_index, batch):
        batch_started = time.monotonic()
        batch_translations = translate_items(batch, f"批次 {batch_index + 1}")
        if batch_translations:
            log_info("[翻译] 批次 %d/%d 完成: %d/%d 项，用时 %s",
                     batch_index + 1, len(batches), len(batch_translations), len(batch),
                     _elapsed(batch_started))
        else:
            log_error("[翻译] 批次 %d/%d 失败，跳过（%d 项）",
                      batch_index + 1, len(batches), len(batch))
        return batch_translations

    if max_workers <= 1:
        for i, batch in enumerate(batches):
            translate_idx_to_translation.update(translate_batch(i, batch))
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(translate_batch, i, b): i for i, b in enumerate(batches)}
            for future in as_completed(futures):
                try:
                    translate_idx_to_translation.update(future.result())
                except Exception as e:
                    log_error(f"[翻译] 批次异常: {e}")

    # 译名一致性校验：主翻译跑完后串行补一轮（轮数固定，见 repair_glossary_misses）
    gls_cfg = cfg.get("glossary") or {}

    def run_repair_batch(batch, batch_system_prompt):
        # 补译只认结构化结果：按行对齐的回退会把解释性文字当成译文
        return run_batch(batch, batch_system_prompt, allow_line_fallback=False)

    if gls and gls_cfg.get("verify", True) and translate_idx_to_translation:
        translate_idx_to_translation = repair_glossary_misses(
            items_to_translate,
            translate_idx_to_translation,
            gls,
            run_repair_batch,
            cfg["prompts"],
            max_rounds=int(gls_cfg.get("verify_max_rounds", 1)),
            max_items=int(gls_cfg.get("verify_max_items", 20)),
        )

    translated_count = 0
    source_chars = 0
    translated_chars = 0
    for translate_idx, block_idx in block_index_map.items():
        source_chars += len(items_to_translate[translate_idx]["text"])
        if translate_idx in translate_idx_to_translation:
            translation = translate_idx_to_translation[translate_idx]
            blocks[block_idx]["translated_text"] = translation
            translated_count += 1
            translated_chars += len(translation or "")

    missing = len(items_to_translate) - translated_count
    if missing:
        log_warning("[翻译] 正文完成: %d/%d 块成功，%d 块保留原文（原文 %d 字符 → 译文 %d 字符，%d 批次，用时 %s）",
                    translated_count, len(items_to_translate), missing,
                    source_chars, translated_chars, len(batches), _elapsed(translate_started))
    else:
        log_info("[翻译] 正文完成: %d/%d 块全部成功（原文 %d 字符 → 译文 %d 字符，%d 批次，用时 %s）",
                 translated_count, len(items_to_translate),
                 source_chars, translated_chars, len(batches), _elapsed(translate_started))
    return blocks


# ── 摘要 ─────────────────────────────────────────────

# 图片/代码块进了摘要输入只会让模型去描述版面，正文段落才有"这篇讲了什么"
_SUMMARY_SKIP_TYPES = ("img", "pre", "code")
_SUMMARY_BREAKS = "。！？；"


def _summary_text(blocks: list, limit: int, types: tuple[str, ...] | None = None) -> str:
    """把译文块拼成一段文本，攒到 limit 字符为止。

    types=None 表示"只跳过图片/代码块"（喂给 API 的输入），给具体类型时只取那几种
    （本地兜底只要 p 块：标题、列表项读起来不像一句话）。
    """
    if limit <= 0:
        return ""
    parts = []
    total = 0
    for block in blocks or []:
        btype = str(block.get("type") or "").lower()
        if types is None:
            if btype in _SUMMARY_SKIP_TYPES:
                continue
        elif btype not in types:
            continue
        text = (block.get("translated_text") or block.get("source_text") or "").strip()
        if not text:
            continue
        parts.append(re.sub(r"\s+", " ", text))
        total += len(text)
        if total >= limit:
            break
    return " ".join(parts)[:limit]


def _clean_summary(text: str) -> str:
    """把模型返回的摘要清成一行纯文本：去代码围栏、去「摘要：」前缀、去包裹引号。

    模型很爱把摘要写回成「摘要：……」或整段带引号的样子，这些都会原样出现在
    预览窗口里，所以在这里统一剥掉。
    """
    text = str(text or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()
    text = re.sub(r"^(?:文章)?摘要\s*[:：]\s*", "", text)
    text = text.strip().strip("\"'“”‘’「」").strip()
    return re.sub(r"\s+", " ", text)


def _clip_summary(text: str, limit: int) -> str:
    """本地兜底的截取：优先在句末 / 逗号处断开，不把半句话塞进预览窗口。

    只给「正文截取」这条兜底路径用；API 生成的摘要不裁（见 summarize_translated）。
    """
    if limit <= 0 or not text:
        return ""
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(ch) for ch in _SUMMARY_BREAKS + "，")
    # 断点太靠前（只剩半句）就不如直接截断，避免摘要短得看不出内容
    if cut + 1 >= max(1, int(limit * 0.6)):
        return head[:cut + 1]
    return head.rstrip()


def _summary_setting(summary_cfg: dict, key: str, default: int) -> int:
    """读摘要的字数配置；写错（`"80字"`、非数字）时退回默认值。

    一篇文章不该因为配置里一个笔误被整篇跳过：摘要只是开头的一句话。
    """
    value = summary_cfg.get(key, default)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        log_warning("[摘要] summary.%s 不是数字（%r），按默认值 %s 处理", key, value, default)
        return default


def _local_summary(blocks: list, limit: int) -> str:
    """不调 API 的兜底摘要：优先正文段落，整篇只有列表/标题时才退而取任意可读块。

    只认 p 块的话，纯更新日志（正文全是 li）会截出空串，专栏开头就退回模板化署名。
    """
    text = _summary_text(blocks, limit, types=("p",)) or _summary_text(blocks, limit)
    return _clip_summary(text, limit)


def summarize_translated(blocks: list, title: str = "", config=None, glossary=None) -> str:
    """把整篇译文压成一句摘要（写进 JSON 的 translated_summary）。

    为什么在翻译阶段做：摘要要出现在正文最前面，而 Python 侧的转换器不联网，
    只能在翻译完成、拿到整篇译文时生成。为什么交给 API 而不是本地截第一段：
    更新日志的第一段经常是「挖矿愉快！」这类寒暄，本地截取拼不出"这篇讲了什么"。
    API 不可用、返回为空或关了 summary.enabled 时退回本地截取——摘要粗糙可以接受，
    开头空着不行。

    正文若漏译了英文术语（如 Deep Freeze），它会原样留在摘要输入里；这里像正文
    一样对摘要输入做术语注入，让摘要也落到官方译名上。
    """
    cfg = config or _get_cfg()
    gls = glossary if glossary is not None else _get_glossary()
    bili_enabled = bool((cfg.get("bilibili") or {}).get("enabled"))
    mcbbs_enabled = bool((cfg.get("mcbbs") or {}).get("enabled"))
    if not (bili_enabled or mcbbs_enabled):
        # 摘要服务的两个平台都没开，就别为每篇文章白花一次 API 调用
        log_debug("[摘要] MCBBS 与 B站专栏都未启用，跳过摘要")
        return ""
    summary_cfg = cfg.get("summary") or {}
    limit = _summary_setting(summary_cfg, "max_chars", 80)
    if limit <= 0 or not blocks:
        return ""

    if not summary_cfg.get("enabled", True):
        summary = _local_summary(blocks, limit)
        log_info("[摘要] 已关闭 API 总结，改用正文截取（%d 字）: %s", len(summary), summary)
        return summary

    excerpt = _summary_text(blocks, _summary_setting(summary_cfg, "input_max_chars", 6000))
    if not excerpt:
        return ""
    # 上下限只是"提醒"，写进提示词让模型自己收敛，程序不按字数硬切：更新日志重构时
    # 常常一篇文章塞进一堆改动，长一点的摘要也比被切成半句话有用（专栏预览本来
    # 也只显示开头约 90 字，长出来的部分在预览里自然看不到）
    floor = min(max(_summary_setting(summary_cfg, "min_chars", 0), 0), limit)
    system_prompt = str((cfg.get("prompts") or {}).get("summarize_system") or "").strip()
    if 0 < floor < limit:
        system_prompt += (
            f"\n输出长度参考：{floor}～{limit} 个字符（中文按字计），不是硬限制："
            f"少于 {floor} 字说明关键内容没写全，要补上版本号与主要改动；"
            f"多于 {limit} 字程序不会截断，但「动态-专栏」只预览开头约 90 字。"
        )
    else:
        system_prompt += f"\n输出长度参考：{limit} 个字符左右（不是硬限制）。"
    user_content = f"标题：{title}\n\n正文：\n{excerpt}" if title else f"正文：\n{excerpt}"
    # 摘要输入取自译文块，正文漏译的英文术语会跟着进来；按输入做术语注入，
    # 只补实际出现的英文，纯中文的 excerpt 不会命中、也就不会多塞对照
    if gls:
        system_prompt = system_prompt + build_glossary_prompt_for(user_content, gls, label="摘要")

    started = time.monotonic()
    try:
        raw = translate_text(user_content, system_prompt=system_prompt, use_glossary=False, config=cfg)
    except requests.RequestException as e:
        # translate_text 只兜了 Timeout / ConnectionError / HTTPError，其余请求异常
        # （TooManyRedirects、ChunkedEncodingError 等）会漏出来。摘要只是锦上添花，
        # 绝不能因此让整篇文章在 process_article 里被跳过
        log_warning("[摘要] 请求失败（%s），改用正文截取", e)
        raw = None
    summary = _clean_summary(raw or "")
    if not summary:
        summary = _local_summary(blocks, limit)
        log_warning("[摘要] API 没给出可用摘要，改用正文截取（%d 字）: %s", len(summary), summary)
        return summary
    if len(summary) > limit:
        # 不裁：超上限的摘要照样整条用，只是预览里会被平台从中间截断
        log_info("[摘要] 比参考上限 %d 字长（实际 %d 字），按原样使用", limit, len(summary))
    elif floor and len(summary) < floor:
        log_debug("[摘要] 比参考下限 %d 字短（实际 %d 字），先照用", floor, len(summary))

    log_info("[摘要] 完成（%d 字，用时 %s）: %s", len(summary), _elapsed(started), summary)
    return summary


# ── 内容提取 ─────────────────────────────────────────

def blocks_to_plaintext(blocks: list, field: str = "source_text") -> str:
    """将 blocks 列表转为纯文本"""
    text_parts = []
    for block in blocks or []:
        if block.get("type") == "img":
            meta = block.get("meta") or {}
            src = meta.get("src", "")
            alt = meta.get("alt", "")
            if src:
                text_parts.append(f"[IMAGE:{alt}]({src})" if alt else f"[IMAGE]({src})")
            continue
        text = (block.get(field) or "").strip()
        if text:
            text_parts.append(text)
    return "\n\n".join(text_parts).strip()


# ── 下载 ─────────────────────────────────────────────

def download_header_image(image_url, save_path, config=None):
    """下载文章头图"""
    if not image_url:
        return False
    cfg = config or _get_cfg()
    headers = _make_headers(cfg)
    proxies = _make_proxies(cfg)
    max_retries = int(cfg.get("retry", {}).get("download", {}).get("max_retries", 3))
    download_started = time.monotonic()
    for attempt in range(max_retries + 1):
        try:
            if attempt > 0:
                log_warning("[下载] 头图第 %d/%d 次重试...", attempt, max_retries)
            log_debug("[下载] 头图请求: %s", image_url)
            response = requests.get(
                image_url, headers=headers,
                timeout=int(cfg["http"].get("timeout", 120)), verify=http_verify(cfg["http"]),
                proxies=proxies, stream=True
            )
            response.raise_for_status()
            with open(save_path, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            log_info("[下载] 头图已保存: %s（%s，用时 %s）",
                     save_path, human_size(os.path.getsize(save_path)), _elapsed(download_started))
            return True
        except Exception as e:
            log_warning("[下载] 头图下载失败（第 %d/%d 次）: %s",
                        attempt + 1, max_retries + 1, e)
            if attempt < max_retries:
                time.sleep(attempt * 2 + 2)
    log_error("[下载] 头图下载放弃（共尝试 %d 次）: %s", max_retries + 1, image_url)
    return False


# ── 保存 ─────────────────────────────────────────────

def reindex_blocks(blocks: list) -> list:
    for i, block in enumerate(blocks):
        block["id"] = f"b{i+1:04d}"
    return blocks


def save_article_json(data: dict, save_dir: str = None, config=None) -> str:
    """
    将文章数据保存为 JSON 文件，返回保存路径。
    文件名使用安全的标题+时间戳，避免冲突。
    """
    if not data:
        return None
    cfg = config or _get_cfg()
    save_dir = save_dir or cfg["output"]["save_dir"]
    os.makedirs(save_dir, exist_ok=True)

    # 重新编号 blocks
    if "blocks" in data and isinstance(data["blocks"], list):
        data["blocks"] = reindex_blocks(data["blocks"])
        for block in data["blocks"]:
            if "translated_text" in block and block["translated_text"]:
                block["translated_text"] = block["translated_text"].replace('\\\\"', '"')

    title = data.get("title", "untitled")
    release_date = data.get("release_date", "")

    # 生成时间戳
    try:
        if 'T' in release_date:
            date_part, time_part = release_date.split('T')
            time_part = time_part.replace(':', '_').replace('Z', '')
            timestamp = f"{date_part}_{time_part}"
        else:
            timestamp = release_date.replace(':', '_').replace(' ', '_')
    except (ValueError, AttributeError):
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    # 清理非法字符
    safe_title = title.replace(' ', '_')
    for char in ['\\', '/', ':', '*', '?', '"', '<', '>', '|']:
        safe_title = safe_title.replace(char, '_')
    safe_title = re.sub(r'_+', '_', safe_title).strip('_')
    timestamp = re.sub(r'_+', '_', timestamp).strip('_')

    file_path = os.path.join(save_dir, f"news_{safe_title}_{timestamp}.json")

    # 避免文件冲突：如果已存在同名文件，加序号
    if os.path.exists(file_path):
        base, ext = os.path.splitext(file_path)
        counter = 2
        while os.path.exists(f"{base}_{counter}{ext}"):
            counter += 1
        file_path = f"{base}_{counter}{ext}"

    try:
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        log_info("[保存] JSON 已写入: %s（%s，%d 块）",
                 file_path, human_size(os.path.getsize(file_path)), len(data.get("blocks") or []))
    except OSError as e:
        log_error("[保存] JSON 写入失败: %s（目标: %s）", e, file_path, exc_info=True)
        return None

    return file_path


# ── 高级处理 ─────────────────────────────────────────

def process_article(news_item: dict, config=None) -> dict:
    """
    完整处理单篇文章：解析 → 翻��� → 组装数据

    Args:
        news_item: 新闻列表项，包含 url, title 等字段
        config: 配置字典，None 时使用模块级 CFG

    Returns:
        完整的文章数据字典，失败返回 None
    """
    cfg = config or _get_cfg()
    article_started = time.monotonic()

    log_info("[处理] 开始处理文章: %s", news_item.get('title', ''))

    # 解析
    article_data = parse_article_page(news_item['url'], config=cfg)
    if not article_data:
        log_error("[处理] 文章页面解析失败，跳过: %s", news_item.get('url', ''))
        return None

    # 翻译标题
    title_to_translate = article_data["title"] or news_item['title']
    translated_title = translate_text(
        title_to_translate,
        system_prompt=cfg["prompts"]["translate_title_system"],
        config=cfg,
    ) or ""

    if translated_title:
        log_info("[翻译] 标题: 原文「%s」→ 译文「%s」", title_to_translate, translated_title)
    else:
        log_warning("[翻译] 标题翻译失败，将使用原文: %s", title_to_translate)

    # 翻译内容
    blocks = article_data.get("blocks", [])
    translate_blocks(blocks, config=cfg)
    summary = summarize_translated(blocks, title=translated_title, config=cfg)

    source_content = blocks_to_plaintext(blocks, field="source_text")
    translated_content = blocks_to_plaintext(blocks, field="translated_text")
    log_info("[处理] 单篇处理完成: 原文 %d 字符 / 译文 %d 字符，用时 %s",
             len(source_content), len(translated_content), _elapsed(article_started))

    return {
        "title": title_to_translate,
        "translated_title": translated_title,
        "translated_summary": summary,
        "release_date": article_data.get("release_date") or news_item.get("release_date", ""),
        "url": news_item.get("url", ""),
        "author": news_item.get("author", ""),
        "imageAltText": news_item.get("imageAltText", ""),
        "description": news_item.get("description", ""),
        "header_image_url": article_data.get("header_image_url", ""),
        "blocks": blocks,
        "content": source_content,
        "translated_content": translated_content,
        "source": "minecraft_api"
    }
