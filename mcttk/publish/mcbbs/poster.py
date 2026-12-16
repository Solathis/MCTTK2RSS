"""mcttk/publish/mcbbs/poster.py — MCBBSPoster 会话、上传与发帖方法。"""

import json
import os
import re
import time
from collections.abc import Callable

import requests

from mcttk.core.log_setup import log_info, log_warning
from mcttk.core.utils import find_image
from mcttk.publish.mcbbs.config import LOGIN_TIMEOUT, _merge_highlight, load_poster_config
from mcttk.publish.mcbbs.forum import find_new_thread_tid_by_title, find_thread_tids_by_title
from mcttk.publish.mcbbs.highlight import HighlightMixin
from mcttk.publish.mcbbs.identity import (
    TID_SOURCE_LOOKUP,
    clear_unknown_post_identity,
    record_post_identity,
    record_unknown_post_identity,
)
from mcttk.publish.mcbbs.login import LoginMixin, extract_formhash
from mcttk.publish.mcbbs.models import PostResult, PostResultUnknown
from mcttk.publish.mcbbs.posting import (
    _CATEGORY_GROUP,
    _extract_tid,
    _find_redirect,
    _resolve_news_type,
    build_thread_title,
    insert_image_bbcode,
)


class MCBBSPoster(LoginMixin, HighlightMixin):
    """MCBBS 发帖器，支持批量发帖时复用登录会话"""

    def __init__(self, config: dict = None):
        if config is None:
            config = load_poster_config()
        self.base_url = config["base_url"]
        self.forum_fid = config["forum_fid"]
        self.username = config["username"]
        self.password = config["password"]
        self.captcha_answer = config.get("captcha_answer", "")
        self.sortid_map = config.get("sortid_map", {})
        self.login_retry = dict(config.get("login_retry") or {})
        self.highlight = _merge_highlight(config.get("highlight"))
        self.http_config = config.get("http") or {}
        self.attach_json = bool(config.get("attach_json", True))
        self.session = None
        self.formhash = None


    def _upload(self, file_path: str, upload_filename: str, mime_type: str,
                extra_data: dict = None) -> str:
        """内部上传方法，封装重试逻辑。extra_data 用于图片上传的 type:image 参数。"""
        upload_url = (
            f"{self.base_url}/misc.php?mod=swfupload&action=swfupload"
            f"&operation=upload&fid={self.forum_fid}"
        )
        referer = f"{self.base_url}/forum.php?mod=post&action=newthread&fid={self.forum_fid}"
        aid = ""
        for attempt in range(1, 4):
            r = self.session.get(referer, timeout=LOGIN_TIMEOUT)
            r.raise_for_status()
            hash_m = re.search(r'"hash"\s*:\s*"([a-f0-9]+)"', r.text)
            uid_m = re.search(r'"uid"\s*:\s*"(\d+)"', r.text)
            if not hash_m or not uid_m:
                raise RuntimeError("无法提取上传参数")

            self.session.headers.update({"Referer": referer})
            data = {"uid": uid_m.group(1), "hash": hash_m.group(1)}
            if extra_data:
                data.update(extra_data)
            with open(file_path, "rb") as f:
                r_up = self.session.post(
                    upload_url,
                    files={"Filedata": (upload_filename, f, mime_type)},
                    data=data,
                    timeout=30,
                )
            self.session.headers.pop("Referer", None)

            aid = r_up.text.strip()
            if aid.isdigit():
                return aid

            if attempt < 3:
                log_warning(f"    ⚠ 第{attempt}次上传失败，2秒后重试...")
                time.sleep(2)

        raise RuntimeError(f"上传失败: {aid[:200]}")

    def upload_file(self, file_path: str, mime_type: str = None) -> str:
        """上传普通文件（非图片附件），返回附件 ID。"""
        if not self.session:
            raise RuntimeError("未登录，请先调用 login()")

        filename = os.path.basename(file_path)
        ext = os.path.splitext(file_path)[1].lower()
        if mime_type is None:
            mime_map = {
                ".json": "text/plain",   # Discuz swfupload 拒绝 application/json
                ".txt": "text/plain",
                ".md": "text/plain",     # Discuz 不接受 text/markdown
                ".pdf": "application/pdf",
                ".zip": "application/zip",
            }
            mime_type = mime_map.get(ext, "application/octet-stream")

        log_info(f"    上传文件: {filename}")

        # Discuz swfupload 服务端校验文件扩展名
        # 上传时改扩展名为 .txt 绕过限制（内容不变，用户下载后改名即可）
        allowed_exts = {".chm", ".pdf", ".zip", ".7z", ".7zip", ".rar", ".tar",
                        ".gz", ".bzip2", ".gif", ".jpg", ".jpeg", ".png", ".jar",
                        ".txt", ".webp", ".log", ".conf", ".mcworld", ".mcpack",
                        ".lang", ".bmp"}
        upload_filename = filename
        if ext not in allowed_exts:
            upload_filename = os.path.splitext(filename)[0] + ".txt"
            mime_type = "text/plain"
            log_info(f"    (扩展名 {ext} 不被允许，上传时改用 {upload_filename})")

        aid = self._upload(file_path, upload_filename, mime_type)
        log_info(f"    ✓ 文件上传成功！aid={aid}")
        return aid

    def upload_image(self, image_path: str) -> str:
        """上传图片，返回附件 ID"""
        if not self.session:
            raise RuntimeError("未登录，请先调用 login()")

        log_info(f"    上传图片: {os.path.basename(image_path)}")
        ext = os.path.splitext(image_path)[1].lower()
        mime_map = {
            ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp"
        }
        mime = mime_map.get(ext, "image/jpeg")
        filename = os.path.basename(image_path)
        aid = self._upload(image_path, filename, mime, extra_data={"type": "image"})
        log_info(f"    ✓ 上传成功！aid={aid}")
        return aid

    def post_thread(self, title: str, message: str,
                    attachment_ids: list = None, sortid: int = None,
                    before_submit: Callable[[set[int] | None], None] | None = None) -> PostResult:
        """发帖，返回 PostResult（帖子地址、帖子 ID、是否需审核）"""
        if not self.session:
            raise RuntimeError("未登录，请先调用 login()")

        log_info(f"    标题: {title}")
        log_info(f"    正文长度: {len(message)} 字符")

        newthread_url = (
            f"{self.base_url}/forum.php?mod=post&action=newthread&fid={self.forum_fid}"
        )
        r = self.session.get(newthread_url, timeout=LOGIN_TIMEOUT)
        r.raise_for_status()

        if "绑定手机号" in r.text:
            raise RuntimeError("MCBBS 要求绑定手机号，请先在网页端完成绑定")

        uid = re.search(r"discuz_uid\s*=\s*'(\d+)'", r.text)
        if not uid or uid.group(1) == "0":
            raise RuntimeError("发帖前验证失败：未登录")

        post_formhash = extract_formhash(r.text)
        post_url = (
            f"{self.base_url}/forum.php?mod=post&action=newthread"
            f"&fid={self.forum_fid}&extra=&topicsubmit=yes"
        )
        data = {
            "formhash": post_formhash,
            "posttime": str(int(time.time())),
            "wysiwyg": "1",
            "subject": title,
            "message": message,
            "usesig": "1",
            "allownoticeauthor": "1",
        }
        if sortid is not None:
            data["typeid"] = str(sortid)
        if attachment_ids:
            for aid in attachment_ids:
                data[f"attachnew[{aid}][description]"] = ""

        # 提交前先记下同标题旧帖：结果不明时只能认快照之外的新帖，不能把旧帖当成本次结果
        existing_tids = find_thread_tids_by_title(self, title, forum_fid=self.forum_fid)
        if existing_tids is None:
            log_warning("    ⚠ 无法读取「我的帖子」快照，发帖结果不明时不会自动认领")
        # 调用方在真正 POST 前落盘「可能已发出」的意图；保存失败必须阻止提交
        if before_submit is not None:
            before_submit(existing_tids)
        self.session.headers.update({"Referer": newthread_url})
        try:
            r = self.session.post(
                post_url, data=data, allow_redirects=False, timeout=LOGIN_TIMEOUT,
            )
        except requests.RequestException as e:
            # 读超时/连接重置时帖子可能已经创建，先按标题回查，查不到也不能自动重发。
            resolved = self._lookup_post_after_unknown(title, existing_tids)
            if resolved:
                return resolved
            raise PostResultUnknown(f"发帖结果不明: {e}", existing_tids=existing_tids) from e
        finally:
            self.session.headers.pop("Referer", None)
        if r.status_code >= 500 or r.status_code == 408:
            # 服务端可能已插入帖子后才返回异常；与传输异常一样按结果不明处理。
            resolved = self._lookup_post_after_unknown(title, existing_tids)
            if resolved:
                return resolved
            raise PostResultUnknown(
                f"发帖结果不明: HTTP {r.status_code}", existing_tids=existing_tids,
            )
        r.raise_for_status()

        try:
            return self._parse_post_response(r)
        except PostResultUnknown as e:
            resolved = self._lookup_post_after_unknown(title, existing_tids)
            if resolved:
                return resolved
            raise PostResultUnknown(
                f"发帖结果不明: {getattr(r, 'url', '')}", existing_tids=existing_tids,
            ) from e

    def _lookup_post_after_unknown(
        self, title: str, existing_tids: set[int] | None,
    ) -> PostResult | None:
        """结果不明时只认提交前快照之外、精确同标题的唯一新帖，拒绝列表兜底猜测。"""
        tid = find_new_thread_tid_by_title(self, title, existing_tids, forum_fid=self.forum_fid)
        if not tid:
            return None
        url = f"{self.base_url}/thread-{tid}-1-1.html"
        log_info("    ✓ 发帖结果不明，已在「我的帖子」中按标题确认: %s", url)
        return PostResult(url, tid, False, TID_SOURCE_LOOKUP)

    def _parse_post_response(self, response) -> PostResult:
        """解析发帖响应：帖子 URL、帖子 ID，以及是否进了审核。"""
        html = getattr(response, "text", "") or ""
        headers = getattr(response, "headers", None) or {}
        needs_audit = "需要审核" in html or "通过审核后才能显示" in html

        sources = [_find_redirect(html), headers.get("Location", ""), getattr(response, "url", "")]
        for source in sources:
            tid = _extract_tid(source)
            if tid:
                url = f"{self.base_url}/thread-{tid}-1-1.html"
                log_info(f"    ✓ 发帖成功{'（需审核）' if needs_audit else ''}: {url}")
                return PostResult(url, tid, needs_audit)

        if needs_audit:
            # 审核中的帖子通常没有可用的跳转地址，帖子 ID 只能过后从「我的帖子」里补
            log_info("    ✓ 发帖成功（需审核，响应里没有帖子 ID，稍后按列表补齐）")
            return PostResult("(需审核)", None, True)

        err = re.search(r'id="messagetext"[^>]*>(.*?)</div>', html, re.S)
        if err:
            raise RuntimeError(f"发帖失败: {re.sub(r'<[^>]+>', '', err.group(1)).strip()[:200]}")

        raise PostResultUnknown(f"发帖结果不明: {getattr(response, 'url', '')}")

    def _ensure_formhash(self) -> str:
        """取一个可用的 formhash：登录后首页会下发，换会话或久未动手时得重取。"""
        if self.formhash:
            return self.formhash
        r = self.session.get(f"{self.base_url}/forum.php", timeout=LOGIN_TIMEOUT)
        r.raise_for_status()
        self.formhash = extract_formhash(r.text)
        return self.formhash

    def post_news_file(self, stem: str, txt_path: str, json_path: str,
                       news_dir: str, no_image: bool = False,
                       attach_json: bool = True) -> str:
        """
        发布单个新闻文件（txt + json + 可选图片 + 可选 JSON 附件）

        Args:
            attach_json: 是否将 JSON 文件作为附件上传并插入下载链接

        Returns:
            帖子 URL
        """
        # 加载元数据
        with open(json_path, encoding="utf-8") as f:
            meta = json.load(f)
        title = build_thread_title(meta)
        if not title:
            raise ValueError(f"{json_path} 中找不到 title 字段")

        with open(txt_path, encoding="utf-8") as f:
            message = f.read().strip()
        if not message:
            raise ValueError(f"{txt_path} 内容为空")

        # 上传图片
        attachment_ids = []
        if not no_image:
            img_path = find_image(news_dir, stem)
            if img_path:
                try:
                    aid = self.upload_image(img_path)
                    message = insert_image_bbcode(message, aid)
                    attachment_ids.append(aid)
                except Exception as e:
                    log_warning(f"    ⚠ 图片上传失败，继续无图发帖: {e}")

        # 上传 JSON 附件并追加到正文末尾
        if attach_json and self.attach_json and os.path.exists(json_path):
            try:
                json_aid = self.upload_file(json_path, mime_type="text/plain")  # Discuz 不接受 application/json
                message += f"\n\n[attach]{json_aid}[/attach]"
                attachment_ids.append(json_aid)
            except Exception as e:
                log_warning(f"    ⚠ JSON 附件上传失败，跳过: {e}")

        # 检测分类（同时检测英文和中文标题，避免关键词丢失）
        original_title = meta.get("title", "").strip()
        module_type = _resolve_news_type(message, original_title, title)
        sortid = self.sortid_map.get(module_type)
        if sortid:
            cat_name = _CATEGORY_GROUP.get(module_type, "未知")
            log_info(f"    分类: {cat_name} (sortid={sortid})")
        else:
            log_warning(f"    ⚠ 警告: 未找到分类 {module_type} 的 sortid 配置")

        try:
            intent_saved = False

            def _persist_intent(existing_tids: set[int] | None) -> None:
                nonlocal intent_saved
                if not record_unknown_post_identity(
                    news_dir, stem, title=title, base_url=self.base_url,
                    error="发帖请求已发出，结果尚未确认", existing_tids=existing_tids,
                    username=self.username, forum_fid=self.forum_fid,
                ):
                    raise RuntimeError("无法持久化发帖意图，已取消提交")
                intent_saved = True

            result = self.post_thread(title, message,
                                      attachment_ids=attachment_ids, sortid=sortid,
                                      before_submit=_persist_intent)
        except PostResultUnknown as e:
            # 预置记录已在 POST 前落盘；这里补上错误详情，写失败也仍有预置记录拦截重发
            record_unknown_post_identity(
                news_dir, stem, title=title, base_url=self.base_url, error=str(e),
                existing_tids=getattr(e, "existing_tids", None),
                username=self.username, forum_fid=self.forum_fid,
            )
            raise
        except (requests.HTTPError, RuntimeError):
            # 明确拒绝（4xx / 站点错误页）确定没有建帖：清掉本次预置记录，允许后续正常重试
            if intent_saved:
                clear_unknown_post_identity(news_dir, stem)
            raise
        # 通知所需的帖子身份与高亮开关无关，必须在补高亮登记之前独立落盘
        record_post_identity(
            news_dir, stem, title=title, base_url=self.base_url, result=result,
            tid_source=result.tid_source,
        )
        self._register_highlight(stem, news_dir, result, module_type, title)
        return result.url
