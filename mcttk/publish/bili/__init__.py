"""bili — B站专栏相关的模块（投稿器 + 两套正文渲染器 + WBI 签名）

专栏有两套互斥的正文形态，各有自己的渲染器，投稿时二选一：
  html.py    老接口 `creative/draft/addupdate` 收的 HTML 正文（已真机验证）
  opus.py    新版编辑器 `dynamic/feed/article/draft/add` 收的 eva3 段落正文

放在一个包里是为了让「专栏」这件事的边界看得见：根目录只留通用模块，
投稿链路的改动范围一眼可数。共用工具在 mcttk/core/utils.py。
"""

from urllib.parse import urlsplit

# 唯一保留超链接的地址：项目署名（主机 + 路径前缀）。
# 实测（2026-11-15 真机发布）B站 图文里点其余外链会跳到「离开 B站」提示页，读者看到的是
# 一个拦截页而不是内容，所以除署名外一律降级成纯文本；两种正文模型共用这一份策略。
#
# 用 host + path 判定而不是子串匹配：正文里的链接来自抓取内容，`?x=github.com/jiubook/MCTTK`
# 这种写法也能命中的话，等于给「看起来像本项目的钓鱼地址」留了一个可点的口子。
SIGNATURE_HOST = "github.com"
SIGNATURE_PATH = "/jiubook/mcttk"

# 非署名外链降级成纯文本时保留哪一半：
#   both    文字（URL）——模块模板里一个地址只出现一次，两边都留才不丢信息
#   label   只留显示文字——译文里读者要的是「这个名字」
#   url     只留地址——原文里读者要的是「这个地址」
# 双语正文里同一个地址会在译文与原文各出现一次，默认各留一半，地址不再占两遍字数：
# B站 专栏正文有 100000 字上限（见 MAX_BODY_CHARS），长更新日志本来就得靠这一点点省。
LINK_KEEP_BOTH = "both"
LINK_KEEP_LABEL = "label"
LINK_KEEP_URL = "url"

# B站 专栏正文的字数上限（编辑器硬限制）。超了整篇发不出去，转换阶段按
# 「从文末整块丢英文原文」压回来（见 converter._fit_body_limit）。
MAX_BODY_CHARS = 100_000

# 免裁小节（`bilibili.keep_bilingual_headings` 的默认值）：这些小节里的英文原文不参与
# 上面的裁剪。官方更新日志的落款小节（`Get the Release` / `Get the Snapshot` …）放的是
# 启动器、跨平台服务器 jar、漏洞追踪器、反馈网站这几条地址，而双语正文里地址只留在原文
# 副本上（译文按 LINK_KEEP_LABEL 只留链接文字）——从文末丢原文时正好先丢这一段，读者就
# 下不到 jar、也点不开漏洞追踪器了。
# 匹配口径：标题的原文或译文**包含**其中任一项（不区分大小写）；小节范围到下一个同级或
# 更高级标题为止。配成空列表 = 全部可裁。
KEEP_BILINGUAL_HEADINGS = (
    "Get the Release",
    "Get the Snapshot",
    "Get the Pre-Release",
    "Get the Release Candidate",
    "Get the beta/preview",
)


def normalize_renderer(value) -> str:
    """正文模型取值归一化：strip/lower 后只认 html/opus，其他回退 html。"""
    text = str(value or "html").strip().lower()
    return text if text in ("html", "opus") else "html"


def is_signature_link(url: str) -> bool:
    """是否是必须保留超链接的署名地址（其余外链统一降级成纯文本）。"""
    parts = urlsplit(url or "")
    if (parts.scheme or "").lower() not in ("http", "https"):
        return False
    if (parts.hostname or "").lower() != SIGNATURE_HOST:
        return False
    path = parts.path.lower()
    prefix = SIGNATURE_PATH.lower()
    return path == prefix or path.startswith(prefix + "/")


def degrade_link(label: str, url: str, *, keep: str = LINK_KEEP_BOTH) -> str:
    """非署名链接的纯文本形态，`keep` 决定留下哪一半（见上面三个常量）。

    地址不能整段丢掉——读者至少看得见、能复制（下载地址、漏洞追踪器这类信息丢了比
    不可点更糟），所以 `both` 是默认值，模块模板那种只出现一次的地址照旧写成
    `文字（URL）`。双语正文则按语种各留一半：中文留文字、英文留地址，同一个地址
    就只占一遍字数，也不会让中文侧跟着一长串英文地址。

    链接文字本身就是地址（元信息里的「原文：URL」）时不重复写成「URL（URL）」，
    此时三种 keep 结果相同。
    """
    label = (label or "").strip()
    url = (url or "").strip()
    if not url or not label or label == url:
        return url or label
    if keep == LINK_KEEP_LABEL:
        return label
    if keep == LINK_KEEP_URL:
        return url
    return f"{label}（{url}）"
