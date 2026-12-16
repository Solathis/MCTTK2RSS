"""mcttk/publish/mcbbs/forum.py — MCBBS 帖子/版块列表解析与游客可见性探测。"""

import os
import re
import time
from html import unescape

import requests

from mcttk.core.log_setup import log_debug, log_warning
from mcttk.core.utils import classify_article_type
from mcttk.publish.mcbbs.config import LOGIN_TIMEOUT, UA
from mcttk.publish.mcbbs.login import _login_debug_dir, _scrub_login_html
from mcttk.publish.mcbbs.models import ForumThread, MyThread, ThreadProbe

_MY_THREAD_ANCHOR_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S | re.I)
_TID_IN_ANCHOR_RE = re.compile(
    # 标题链接的页码部分会跟着列表页走（第 2 页是 thread-6720-1-2.html），
    # 早期只认 -1-1 时整页都当"没有标题"，版块列表只能读到第 1 页。
    r'href="(?:forum\.php\?mod=viewthread&(?:amp;)?tid=(\d+)|thread-(\d+)-\d+-\d+\.html)'
)
# 「我的帖子」页面有效性：必须看到列表专属的标签栏（tbmu）和「我的帖子」链接，
# 且不能是登录/风控/错误提示页。Discuz 通用的页面骨架（id=ct/pt）不能证明是列表页。
_MY_THREADS_PAGE_RE = re.compile(
    r'class\s*=\s*["\'][^"\']*\btbmu\b', re.I
)
_MY_THREADS_LINK_RE = re.compile(
    r'home\.php\?[^"\']*\bdo=thread\b', re.I
)
_MY_THREADS_INVALID_RE = re.compile(
    r'id\s*=\s*["\']messagetext["\']|您需要登录|请先登录|登录后查看|seccode|验证码|没有权限',
    re.I,
)
_FORUM_LINK_RE = re.compile(
    r'forum\.php\?mod=forumdisplay&(?:amp;)?fid=(\d+)[^"]*"[^>]*>([^<]{1,40})</a>', re.I
)
_STRUCK_INLINE_RE = re.compile(r"line-through", re.I)
_STRUCK_TAG_RE = re.compile(r"^\s*<(del|s|strike)\b", re.I)

_FORUM_ROW_RE = re.compile(r'<tbody id="normalthread_(\d+)"', re.I)
_FORUM_TYPE_RE = re.compile(r"typeid=(\d+)[^>]*>([^<]{1,20})</a>")
# 发帖日期在**第一个** class="by" 单元格里；紧跟的第二个 by 单元格是「最后回复」，
# 跨过去就会把被顶起来的老帖当成新帖。近期写成 title="2026-11-18"，早一些的直接是
# <span>2026-11-4</span>（月和日不补零）。
_POSTED_CELL_RE = re.compile(r'<td class="by">(?:(?!</td>).)*', re.S | re.I)
_POSTED_DATE_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_STYLE_ATTR_RE = re.compile(r'style="([^"]*)"', re.I)
_COLOR_HEX_RE = re.compile(r"color:\s*(#[0-9A-Fa-f]{6})")
_BOLD_CSS_RE = re.compile(r"font-weight:\s*bold", re.I)

_PROBE_CRUMB_RE = re.compile(r'<div id="pt"[^>]*>(.*?)</div>', re.S)
_PROBE_FID_RE = re.compile(r"forum\.php\?mod=forumdisplay&(?:amp;)?fid=(\d+)")

_PREVIEW_MARKERS = ("快照", "测试", "预览", "候选", "预发布",
                    # "prerelease" 要单独列：它含 "release"，漏了就落进正式版那一组
                    "snapshot", "preview", "beta", "candidate", "prerelease",
                    "pre-release", "pre release")
# 正式版的标题里没有统一词：Java 用「Java版 xx」，基岩版用「基岩版 xx 更新日志/热修复」。
_RELEASE_MARKERS = ("java版", "正式版", "热修复", "更新日志", "release")

# 版规「最新版本加粗」是按版本线分开算的，而且 Java 版和基岩版各算各的：
# 一共 4 个「最新」——Java 正式版（红）、Java 测试版（绿）、基岩版正式版（红）、
# 基岩版测试版（绿）。分类（typeid 4/20）本来就分开，所以收敛的分组键是
# (typeid, 正式版/测试版)。站点列表里的行没有 news_type，按标题认（见 _bold_family）。
_BOLD_RELEASE_TYPES = {"java_release", "bedrock_release"}
_BOLD_PREVIEW_TYPES = {"java_snapshot", "java_prerelease", "java_rc", "bedrock_beta"}
_FAMILY_NAMES = {"release": "正式版", "preview": "测试版"}

_MODERATION_ERROR_RE = re.compile(r"errorhandle_\w+\(\s*'((?:[^'\\]|\\.)*)'")


def _normalize_title(text: str) -> str:
    """标题归一：去标签、反转义实体、压空白，用于和记录里的标题比对。"""
    plain = re.sub(r"<[^>]+>", "", text or "")
    return re.sub(r"\s+", " ", unescape(plain)).strip()


def _posted_cell(block: str) -> str:
    """取版块列表一行里第一个 class="by" 单元格的内容（发帖时间那一格）。

    第二个 by 单元格是「最后回复」，被顶起来的老帖在那里是最新日期；只截到 `</td>`
    才不会把回复时间当成发帖时间。
    """
    match = _POSTED_CELL_RE.search(block or "")
    return match.group(0) if match else ""


def _parse_forum_threads(html: str) -> list[ForumThread]:
    """解析版块列表：按 normalthread_<tid> 分块，取标题、分类与内联高亮样式。

    一个块里有好几个指向同一帖子的链接（文件夹图标、标题、回复数），图标那个没有
    文字也没有样式，所以这里挑第一个「有实际标题文字」的锚点，高亮样式只认它。
    """
    page = html or ""
    rows = list(_FORUM_ROW_RE.finditer(page))
    threads: list[ForumThread] = []
    for index, row in enumerate(rows):
        end = rows[index + 1].start() if index + 1 < len(rows) else len(page)
        block = page[row.end():end]

        title = ""
        style = ""
        for anchor in _MY_THREAD_ANCHOR_RE.finditer(block):
            attrs, inner = anchor.group(1), anchor.group(2)
            if not _TID_IN_ANCHOR_RE.search(attrs):
                continue
            text = _normalize_title(inner)
            if not text or text.isdigit():
                continue
            title = text
            style_match = _STYLE_ATTR_RE.search(attrs)
            style = style_match.group(1) if style_match else ""
            break
        if not title:
            continue

        color_match = _COLOR_HEX_RE.search(style)
        type_match = _FORUM_TYPE_RE.search(block)
        posted_match = _POSTED_DATE_RE.search(_posted_cell(block))
        threads.append(ForumThread(
            tid=int(row.group(1)),
            title=title,
            typeid=int(type_match.group(1)) if type_match else None,
            type_name=_normalize_title(type_match.group(2)) if type_match else "",
            color=color_match.group(1).upper() if color_match else "",
            bold=bool(_BOLD_CSS_RE.search(style)),
            posted=(f"{int(posted_match.group(1)):04d}-{int(posted_match.group(2)):02d}-"
                    f"{int(posted_match.group(3)):02d}") if posted_match else "",
        ))
    return threads


def _is_struck(attrs: str, inner: str) -> bool:
    """标题是否带删除线：Discuz 用 class="recy"，个别模板写成内联样式或 <del>。"""
    if _STRUCK_INLINE_RE.search(attrs or ""):
        return True
    lowered = (attrs or "").lower()
    if re.search(r'class="[^"]*\brecy\b', lowered):
        return True
    return bool(_STRUCK_TAG_RE.match(inner or ""))


def _parse_my_threads(html: str) -> list[MyThread]:
    """从「我的帖子」列表里取每行帖子的 tid、标题、删除线和版块。

    列表页每行都有多个指向同一帖子的链接（标题、回复数、最后回复），所以按 tid
    去重、只留第一次出现的那个。版块名取该行标题之后那一格里的版块链接（Discuz
    默认模板版块列在标题右侧）；取不到就留空，补高亮阶段还会按帖子页面包屑复核。
    """
    page = html or ""
    anchors: list[tuple[int, int, int, str, str]] = []
    seen: set[int] = set()
    for match in _MY_THREAD_ANCHOR_RE.finditer(page):
        attrs, inner = match.group(1), match.group(2)
        tid_match = _TID_IN_ANCHOR_RE.search(attrs)
        tid = int(tid_match.group(1) or tid_match.group(2)) if tid_match else None
        title = _normalize_title(inner)
        if not tid or not title or title.isdigit() or tid in seen:
            continue
        seen.add(tid)
        anchors.append((match.start(), match.end(), tid, attrs, inner))

    threads: list[MyThread] = []
    for index, (_start, end, tid, attrs, inner) in enumerate(anchors):
        next_start = anchors[index + 1][0] if index + 1 < len(anchors) else len(page)
        forum_match = _FORUM_LINK_RE.search(page[end:next_start])
        threads.append(MyThread(
            tid=tid,
            title=_normalize_title(inner),
            recy=_is_struck(attrs, inner),
            forum_fid=int(forum_match.group(1)) if forum_match else None,
            forum_name=_normalize_title(forum_match.group(2)) if forum_match else "",
        ))
    return threads


def _is_my_threads_list_page(html: str) -> bool:
    """页面是否可确认为「我的帖子」列表（允许确实为空），而不是风控/登录页。"""
    page = html or ""
    if not page or _MY_THREADS_INVALID_RE.search(page):
        return False
    return bool(_MY_THREADS_PAGE_RE.search(page) and _MY_THREADS_LINK_RE.search(page))


def find_thread_tids_by_title(poster, title: str, *, pages: int = 2,
                              forum_fid: int | None = None) -> set[int] | None:
    """从「我的帖子」里按精确标题收集候选 tid。

    读取失败返回 None，与「没有同标题帖子」（空集合）区分：前者不能据此认领任何 tid。
    """
    target = _normalize_title(title)
    if not target:
        return set()
    try:
        threads = poster.fetch_my_threads(pages=pages)
    except (requests.RequestException, RuntimeError) as exc:
        log_warning("[MCBBS] 读取「我的帖子」失败，无法按标题补帖子 ID: %s", exc)
        return None
    if threads is None:
        log_warning("[MCBBS] 「我的帖子」页面无法确认是列表，不据此认领帖子 ID: %s", title)
        return None
    return {
        item.tid for item in threads
        if not item.recy and _normalize_title(item.title) == target
        and (forum_fid is None or item.forum_fid is None or item.forum_fid == forum_fid)
    }


def find_thread_tid_by_title(poster, title: str, *, pages: int = 2) -> int | None:
    """从「我的帖子」里按精确标题找唯一 tid；找不到、多个候选或读取失败都返回 None。

    只接受标题完全一致且未被标删除线的帖子，拒绝「列表新增兜底」那种猜法：
    猜错 tid 会把另一篇帖子的状态/链接当成这篇的。
    """
    tids = find_thread_tids_by_title(poster, title, pages=pages)
    if not tids:
        return None
    if len(tids) > 1:
        log_warning("[MCBBS] 「我的帖子」里同标题有 %d 个候选，不猜帖子 ID: %s", len(tids), title)
        return None
    return next(iter(tids))


def find_new_thread_tid_by_title(
    poster, title: str, existing_tids: set[int] | None, *, pages: int = 2,
    forum_fid: int | None = None,
) -> int | None:
    """只认提交前快照之外、精确同标题的唯一新帖。

    提交前已有的同名帖（哪怕只有一个）不能当成这次请求的结果；快照缺失（读取失败/
    旧版记录）时宁可保持 unknown，也不猜。
    """
    if existing_tids is None:
        log_warning("[MCBBS] 缺少提交前的同标题帖子快照，不认领发帖结果: %s", title)
        return None
    current = find_thread_tids_by_title(poster, title, pages=pages, forum_fid=forum_fid)
    if current is None:
        return None
    candidates = current - set(existing_tids)
    if len(candidates) > 1:
        log_warning("[MCBBS] 「我的帖子」里出现 %d 个新的同标题候选，不猜帖子 ID: %s",
                    len(candidates), title)
        return None
    return next(iter(candidates)) if candidates else None


def _forum_excluded(forum_name: str, forum_fid: int | None, exclude) -> str:
    """命中版块排除名单时返回原因，否则空串。

    名单里字符串按"版块名包含"匹配（站点的回收区名字未必只有一种写法），
    整数按 fid 精确匹配。
    """
    for item in exclude or []:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            if forum_fid is not None and forum_fid == item:
                return f"版块 fid={item} 已排除"
            continue
        name = str(item).strip()
        if name and name in (forum_name or ""):
            return f"版块「{name}」已排除"
    return ""


def _bold_family(title: str, news_type: str = "") -> str:
    """版本帖属于「正式版」还是「测试版」，认不出返回空串。

    加粗是按这两条版本线分开收敛的（见 _unbold_older_versions / reconcile_bold），
    所以标题和 news_type 两种来源都要能判。站点列表里的行没有 news_type，只能看标题：
    先认测试版关键词（"Release Candidate" 里也有 release，必须先判它），再认正式版，
    最后交给 classify_article_type 兜底（它认得只有版本号的那种老标题）。
    """
    if news_type in _BOLD_RELEASE_TYPES:
        return "release"
    if news_type in _BOLD_PREVIEW_TYPES:
        return "preview"
    text = (title or "").lower()
    if any(marker in text for marker in _PREVIEW_MARKERS):
        return "preview"
    if any(marker in text for marker in _RELEASE_MARKERS):
        return "release"
    kind = classify_article_type(text, chinese=True, fallback="")
    if kind in _BOLD_RELEASE_TYPES:
        return "release"
    if kind in _BOLD_PREVIEW_TYPES:
        return "preview"
    return ""


def probe_thread(base_url: str, tid: int, timeout: int = LOGIN_TIMEOUT) -> ThreadProbe:
    """以游客身份探测帖子：能不能被看到，以及它落在哪个版块。

    必须用不带 cookie 的会话：作者本人和版主都能看到审核中的帖子，拿登录态探测
    会把「审核中」误判成「已过审」。Discuz 对审核中或已删除的帖子回 404 提示页。
    """
    url = f"{base_url}/thread-{tid}-1-1.html"
    try:
        with requests.Session() as session:
            session.headers.update({"User-Agent": UA})
            response = session.get(url, timeout=timeout)
    except requests.RequestException:
        log_debug("    帖子探测失败: %s", url, exc_info=True)
        return ThreadProbe(None)
    if response.status_code == 404:
        return ThreadProbe(False)
    if response.status_code >= 400:
        return ThreadProbe(None)

    html = response.text or ""
    if 'id="thread_subject"' not in html:
        return ThreadProbe(False)
    block = _PROBE_CRUMB_RE.search(html)
    crumb_html = block.group(1) if block else ""
    # 面包屑可能有多级版块（父版块在前）：排除规则针对帖子真正所在的那一级，
    # 所以取最后一个 forumdisplay 链接，而不是第一个
    fids = _PROBE_FID_RE.findall(crumb_html)
    return ThreadProbe(
        True,
        forum_fid=int(fids[-1]) if fids else None,
        crumb=_normalize_title(crumb_html),
    )


def _dump_threads_html(html: str) -> str:
    """把「我的帖子」页面落到日志目录，解析失败时用来对站点的自定义模板。"""
    path = os.path.join(
        _login_debug_dir(), f"mcbbs_my-threads_{time.strftime('%Y%m%d-%H%M%S')}.html"
    )
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(_scrub_login_html(html or ""))
    except OSError:
        log_debug("    「我的帖子」页面落盘失败", exc_info=True)
        return ""
    return path


def _parse_moderation_result(html: str) -> tuple[bool, str]:
    """解析 forum.php?mod=topicadmin 的 ajax 返回，给出 (是否成功, 失败原因)。

    Discuz 只在 inajax=1 且请求带 redirect 时才把成功写成 succeedhandle_mods(...)，
    失败一律走 errorhandle_mods(站点提示语)。两者都不出现，说明站点改版或会话失效；
    旧实现只认 succeedhandle，所以即使高亮成功也会被判成失败。
    """
    text = html or ""
    if "succeedhandle" in text:
        return True, ""
    match = _MODERATION_ERROR_RE.search(text)
    if match:
        return False, match.group(1).replace("\\'", "'")[:200]
    message = re.search(r'id="messagetext"[^>]*>(.*?)</div>', text, re.S)
    if message:
        return False, re.sub(r"<[^>]+>", "", message.group(1)).strip()[:200]
    return False, f"未识别的管理操作响应（{len(text)} 字节）"
