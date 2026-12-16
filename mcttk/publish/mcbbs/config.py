"""mcttk/publish/mcbbs/config.py — MCBBS 发帖模块的配置默认值、色板与配置加载。"""

import contextlib
import json
import os
from copy import deepcopy

from mcttk.core.log_setup import log_warning
from mcttk.core.utils import CONFIG_DIR

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# 登录重试默认值，config.json 的 retry.login 可以覆盖（见 load_poster_config）
DEFAULT_LOGIN_RETRY = {"max_attempts": 3, "wait_seconds": 10}

# 登录链路的请求必须有超时：站点或网络挂住时，超时才能把它变成可重试的失败。
# 这里是交互式登录，不用抓取链路的 http.timeout（那是有意给长下载留的余量）。
# 列表页、高亮、过审探测这几条短请求也共用这个超时。
LOGIN_TIMEOUT = 30

# Discuz 的标题高亮色板（forum_colorarray）。下标就是要提交的 highlight_color，
# 色值与版规「二、高亮设定」里写的完全一致，所以配置用色值、代码翻译成色号。
_HIGHLIGHT_COLORS = {
    "#EE1B2E": 1,
    "#EE5023": 2,
    "#996600": 3,
    "#3C9D40": 4,
    "#2897C5": 5,
    "#2B65B7": 6,
    "#8F2A90": 7,
    "#EC1282": 8,
}

# 高亮默认值：色号取自幻翼块讯版规「二、高亮设定」，commentary（时评）按版规一般不高亮。
DEFAULT_HIGHLIGHT = {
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
        "java_release",
        "java_snapshot",
        "java_prerelease",
        "java_rc",
        "bedrock_release",
        "bedrock_beta",
    ],
    "exclude_forums": ["块讯回收区"],
    "max_attempts": 6,
    "max_age_hours": 168,
    "max_age_days": 30,
}


def highlight_color_index(color: str) -> int | None:
    """把配置里的色值翻成 Discuz 的高亮色号；不在色板内返回 None。"""
    return _HIGHLIGHT_COLORS.get((color or "").strip().upper())


def _merge_highlight(raw) -> dict:
    """合并 mcbbs.highlight：colors 逐项覆盖，其余键只认合法类型，非法值保持默认。"""
    merged = deepcopy(DEFAULT_HIGHLIGHT)
    if not isinstance(raw, dict):
        return merged
    if isinstance(raw.get("enabled"), bool):
        merged["enabled"] = raw["enabled"]
    colors = raw.get("colors")
    if isinstance(colors, dict):
        merged["colors"].update({str(k): v for k, v in colors.items() if isinstance(v, str)})
    bold_types = raw.get("bold_types")
    if isinstance(bold_types, list):
        merged["bold_types"] = [str(item) for item in bold_types]
    exclude_forums = raw.get("exclude_forums")
    if isinstance(exclude_forums, list):
        merged["exclude_forums"] = [
            item for item in exclude_forums
            if not isinstance(item, bool) and isinstance(item, (int, str))
        ]
    for key in ("max_attempts", "max_age_hours", "max_age_days"):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            merged[key] = value
    return merged


def build_poster_config(full_config: dict | None) -> dict:
    """从统一配置字典提取 mcbbs 配置；环境变量覆盖与 load_poster_config 同一口径。"""
    cfg = {
        "base_url": "https://www.mcbbs.co",
        "forum_fid": 2,
        "username": "",
        "password": "",
        "captcha_answer": "",
        "sortid_map": {},
        "login_retry": dict(DEFAULT_LOGIN_RETRY),
        "highlight": deepcopy(DEFAULT_HIGHLIGHT),
        "attach_json": True,
    }
    if isinstance(full_config, dict):
        mcbbs = full_config.get("mcbbs") or {}
        if isinstance(mcbbs, dict):
            for key in cfg:
                if key not in mcbbs:
                    continue
                value = mcbbs[key]
                if value is None:
                    continue
                if key == "base_url" and not (isinstance(value, str) and value.strip()):
                    continue
                if key == "forum_fid" and (
                    isinstance(value, bool) or not isinstance(value, int)
                ):
                    continue
                cfg[key] = value
            # highlight 是带默认值的嵌套段，整体覆盖会把默认色板冲掉，单独合并
            cfg["highlight"] = _merge_highlight(mcbbs.get("highlight"))
        cfg["notify"] = full_config.get("notify") or {}
        cfg["output"] = full_config.get("output") or {}
        http_cfg = full_config.get("http")
        cfg["http"] = http_cfg if isinstance(http_cfg, dict) else {}
        # 登录重试参数在顶层 retry 段（与 retry.translation / retry.download 并列）
        login_retry = (full_config.get("retry") or {}).get("login") or {}
        for key in DEFAULT_LOGIN_RETRY:
            value = login_retry.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                cfg["login_retry"][key] = value

    # 环境变量覆盖
    env_map = {
        "MCBBS_BASE_URL": "base_url",
        "MCBBS_FORUM_FID": "forum_fid",
        "MCBBS_USERNAME": "username",
        "MCBBS_PASSWORD": "password",
        "MCBBS_CAPTCHA_ANSWER": "captcha_answer",
    }
    for env_name, cfg_key in env_map.items():
        val = os.environ.get(env_name)
        if val:
            if cfg_key == "forum_fid":
                with contextlib.suppress(ValueError):
                    val = int(val)
            cfg[cfg_key] = val

    return cfg


def load_poster_config(config_path: str = None) -> dict:
    """从统一 config.json 中提取 mcbbs 相关配置"""
    if config_path is None:
        config_path = os.path.join(CONFIG_DIR, "config.json")

    full_config = None
    if os.path.exists(config_path):
        try:
            # utf-8-sig：与 scraper.load_config 同口径。带 BOM 的配置在这里读失败
            # 会静默回落默认值（账号、版块、色板全丢），发帖阶段才发现就太晚了
            with open(config_path, encoding="utf-8-sig") as f:
                full_config = json.load(f)
        except Exception as e:
            log_warning(f"[配置] 读取 mcbbs 配置失败: {e}")
    return build_poster_config(full_config)
