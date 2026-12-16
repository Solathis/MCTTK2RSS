"""mcttk/core/config.py — 项目默认配置、深度合并与加载。"""

import json
import os
from copy import deepcopy

from mcttk.core.log_setup import log_debug, log_error, log_info, log_warning
from mcttk.core.utils import CONFIG_DIR

DEFAULT_CONFIG = {
    "openai_compat": {
        "host": "api.example.com",
        "endpoint": "/v1/chat/completions",
        "api_key_env": "OPENAI_API_KEY",
        "api_key": "",
        "model": "gpt-4o",
        "json_schema": True,
        "max_tokens": 10000,
        "timeout": 120
    },
    "prompts": {
        "translate_text_default": (
            "你是专业的 Minecraft 游戏翻译。请将下面文本翻译成简体中文。\n"
            "翻译规则（非常重要）：\n"
            "1. 使用 Minecraft 官方中文译名（Java版）。\n"
            "2. 不要直译游戏术语。\n"
            "要求：\n"
            "- 保留版本号/编号（如 MC-12345）、URL、代码片段、反引号内容不被改写\n"
            "- 如包含 Markdown 链接 [text](url)，请只翻译 visible text\n"
            "- 仅输出译文，不要解释"
        ),
        "translate_blocks_system": (
            "你是 Minecraft 官方更新日志翻译专家，请把用户提供的 JSON 数组逐条翻译成简体中文。"
            "保持游戏特有的语气，专业且简洁。\n"
            "翻译规则（非常重要）：\n"
            "1. 使用 Minecraft 官方中文译名（Java版）。\n"
            "2. 不要直译游戏术语。\n"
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
            "请将 Minecraft 新闻标题翻译成简体中文。"
            "要求：保留版本号/编号/专有名词的拼写，不要添加额外解释，只输出译文标题。"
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
        "pageSize": 5,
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
    "news_types": {
        "java_release": True,
        "java_snapshot": True,
        "java_prerelease": True,
        "java_rc": True,
        "bedrock_release": True,
        "bedrock_beta": True,
    },
    "feedback_site": {
        "enabled": True,
        "base_url": "https://feedback.minecraft.net",
        "knowledge_base_url": (
            "https://feedback.minecraft.net/hc/en-us/categories/"
            "115000410252-Knowledge-Base"
        ),
        "use_api": True,
        "api_locale": "en-us",
        "timeout": 30,
        "sections": [
            {
                "name": "Release Changelogs",
                "name_cn": "基岩正式版更新日志",
                "url": (
                    "https://feedback.minecraft.net/hc/en-us/sections/"
                    "360001186971-Release-Changelogs"
                ),
                "section_id": "360001186971",
                "enabled": True,
                "articles_count": 3,
            },
            {
                "name": "Beta and Preview Information and Changelogs",
                "name_cn": "基岩测试版更新日志",
                "url": (
                    "https://feedback.minecraft.net/hc/en-us/sections/"
                    "360001185332-Beta-and-Preview-Information-and-Changelogs"
                ),
                "section_id": "360001185332",
                "enabled": True,
                "articles_count": 3,
            },
            {
                "name": "Snapshot Information and Changelogs",
                "name_cn": "java快照版更新日志",
                "url": (
                    "https://feedback.minecraft.net/hc/en-us/sections/"
                    "360002267532-Snapshot-Information-and-Changelogs"
                ),
                "section_id": "360002267532",
                "enabled": False,
                "articles_count": 3,
            },
            {
                "name": "Minecraft Education Changelogs",
                "name_cn": "教育版更新日志",
                "url": (
                    "https://feedback.minecraft.net/hc/en-us/sections/"
                    "360001293291-Minecraft-Education-Changelogs"
                ),
                "section_id": "360001293291",
                "enabled": False,
                "articles_count": 3,
            },
        ],
    },
    "mcbbs": {
        "enabled": False,
        "base_url": "https://www.mcbbs.co",
        "forum_fid": 45,
        "username": "",
        "password": "",
        "captcha_answer": "",
        "sortid_map": {
            "java_snapshot": 4,
            "java_prerelease": 4,
            "java_rc": 4,
            "java_release": 4,
            "bedrock_beta": 20,
            "bedrock_release": 20,
            "commentary": 16,
            "normal": 16,
        },
        "attach_json": True,
        "highlight": {
            "enabled": True,
            "colors": {
                "java_release": "#EE1B2E",
                "java_snapshot": "#3C9D40",
                "java_prerelease": "#3C9D40",
                "java_rc": "#3C9D40",
                "bedrock_release": "#EE1B2E",
                "bedrock_beta": "#3C9D40",
                "normal": "#EC1282",
            },
            "bold_types": [
                "java_release", "java_snapshot", "java_prerelease",
                "java_rc", "bedrock_release", "bedrock_beta",
            ],
            "exclude_forums": ["块讯回收区"],
            "max_attempts": 6,
            "max_age_hours": 168,
            "max_age_days": 30,
        },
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
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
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
        "max_article_attempts": 3,
        # B站运行期投稿失败的总尝试次数（含首次）；超过后不再自动补投
        "bili_publish_max_attempts": 3,
    },
    "concurrency": {
        "translation_workers": 1,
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
    """深度合并字典 b 到 a；结果与默认值/调用方输入完全隔离。"""
    if not b:
        return deepcopy(a)
    result = deepcopy(a)
    for key, value in b.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def load_config(config_path: str = None) -> dict:
    """加载统一配置文件"""
    if config_path is None:
        config_path = os.path.join(CONFIG_DIR, "config.json")

    config = deepcopy(DEFAULT_CONFIG)
    if os.path.exists(config_path):
        try:
            # utf-8-sig：Windows 编辑器（记事本另存的「UTF-8」、老版 Visual Studio）会在
            # 文件头写 BOM，用 utf-8 读会让 json.load 直接抛错、整份配置回落默认值，
            # 用户只看到一句「未配置翻译 API」，完全看不出是 BOM 的锅
            with open(config_path, encoding="utf-8-sig") as f:
                user_config = json.load(f)
            if isinstance(user_config, dict):
                config = _deep_merge(config, user_config)
            else:
                log_error("[配置] 顶层必须是对象，已忽略文件内容: %s", config_path)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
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


def _get_cfg() -> dict:
    global _CFG
    if _CFG is None:
        _CFG = load_config()
    return _CFG


def _load_modules_config() -> dict | None:
    """读取 config/modules_config.json；缺失时返回 None，转换器会退回内置默认模块。"""
    modules_cfg_path = os.path.join(CONFIG_DIR, "modules_config.json")
    if os.path.isfile(modules_cfg_path):
        # utf-8-sig：这份配置也是手工编辑的，带 BOM 时 json.load 会直接抛错
        try:
            with open(modules_cfg_path, encoding="utf-8-sig") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
            log_error("[主] 读取模块配置失败，将使用内置默认模块: %s（%s）",
                      modules_cfg_path, e)
            return None
        if not isinstance(data, dict):
            log_error("[主] 模块配置顶层必须是对象，将使用内置默认模块: %s", modules_cfg_path)
            return None
        log_debug("[主] 已加载模块配置: %s", modules_cfg_path)
        return data
    log_debug("[主] 未找到模块配置，将使用内置默认模块: %s", modules_cfg_path)
    return None


def config_int(value, default: int, *, name: str, minimum: int | None = None,
               maximum: int | None = None) -> int:
    """读配置里的整数；写错时告警并回退默认/上下界，避免一处笔误废掉整轮。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        log_warning("[配置] %s 不是整数（%r），按默认值 %d 处理", name, value, default)
        return default
    if minimum is not None and number < minimum:
        log_warning("[配置] %s 小于下限（%r < %d），按下限处理", name, value, minimum)
        return minimum
    if maximum is not None and number > maximum:
        log_warning("[配置] %s 超过上限（%r > %d），按上限处理", name, value, maximum)
        return maximum
    return number
