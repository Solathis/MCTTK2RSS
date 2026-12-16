"""mcttk/publish/mcbbs/highlight.py — MCBBS 高亮、加粗收敛与帖子记录待办流程。"""

import time

import requests

from mcttk.core.log_setup import log_debug, log_error, log_info, log_warning
from mcttk.core.utils import load_thread_records, save_thread_records, thread_records_path
from mcttk.publish.mcbbs.config import LOGIN_TIMEOUT, UA, highlight_color_index
from mcttk.publish.mcbbs.forum import (
    _FAMILY_NAMES,
    _bold_family,
    _dump_threads_html,
    _forum_excluded,
    _is_my_threads_list_page,
    _normalize_title,
    _parse_forum_threads,
    _parse_moderation_result,
    _parse_my_threads,
    probe_thread,
)
from mcttk.publish.mcbbs.models import ForumThread, MyThread, PostResult
from mcttk.publish.mcbbs.records import (
    _artifact_release_time,
    _bold_applied,
    _local_news_type,
    _parse_timestamp,
    _record_time,
    _records_digest,
    _scan_output_titles,
    _timestamp,
    _waiting_since,
)


class HighlightMixin:
    """高亮/加粗相关方法；由 MCBBSPoster 继承，实例需要 session/base_url/highlight 等属性。"""

    def highlight_thread(self, tid: int, color: str, bold: bool = False,
                         fid: int | None = None) -> tuple[bool, str]:
        """给帖子设置标题高亮，返回 (是否成功, 失败原因)。

        Discuz 只允许版块版主操作，且对审核中（displayorder < 0）的帖子直接跳过；
        两种情况都会落到 errorhandle，这里把站点提示原样带出去，由调用方决定重试
        还是放弃。加粗取消也走同一条路：同色 + 样式位 0 = 保留颜色、去掉加粗。
        """
        if not self.session:
            raise RuntimeError("未登录，请先调用 login()")
        color_index = highlight_color_index(color)
        if not color_index:
            return False, f"色值不在 Discuz 色板内: {color}"

        forum_id = fid or self.forum_fid
        thread_url = f"{self.base_url}/thread-{tid}-1-1.html"
        payload = {
            "formhash": self._ensure_formhash(),
            "fid": str(forum_id),
            # 没有 redirect 时站点不会回 succeedhandle，成功也会被当成失败
            "redirect": thread_url,
            "handlekey": "mods",
            "moderate[]": str(tid),
            "operations[]": "highlight",
            "highlight_color": str(color_index),
            "highlight_style[1]": "1" if bold else "0",
            "highlight_style[2]": "0",
            "highlight_style[3]": "0",
            "highlight_bgcolor": "",
            "expirationhighlight": "",
        }
        action_url = (
            f"{self.base_url}/forum.php?mod=topicadmin&action=moderate"
            f"&optgroup=1&modsubmit=yes&infloat=yes&handlekey=mods&inajax=1"
        )
        # submitcheck 要求表单提交的 Referer 与站点同源（或为空），这里一并对齐
        self.session.headers.update({"Referer": thread_url})
        try:
            response = self.session.post(action_url, data=payload, timeout=LOGIN_TIMEOUT)
        finally:
            self.session.headers.pop("Referer", None)
        response.raise_for_status()

        ok, reason = _parse_moderation_result(response.text)
        if not ok:
            log_warning(f"    ⚠ 高亮未生效（tid={tid}）: {reason}")
        return ok, reason

    def fetch_my_threads(self, pages: int = 2) -> list[MyThread] | None:
        """拉「我的帖子」列表，返回 MyThread 列表；待审核、回收站的帖子也在里面。

        待审核/回收站的帖子按 tid 倒序排在最前，但我们可能又发了几篇，所以留一点
        余量（默认两页）。解析不出内容时把页面落盘，方便对上站点的自定义模板；
        任意一页无法确认为列表（风控/登录/改版）时返回 None，不能当成「账号没有帖子」，
        也不能把前面几页的部分结果当成完整快照。
        """
        if not self.session:
            raise RuntimeError("未登录，请先调用 login()")
        threads: list[MyThread] = []
        seen: set[int] = set()
        for page in range(1, max(pages, 1) + 1):
            url = f"{self.base_url}/home.php?mod=space&do=thread&view=me&type=thread"
            if page > 1:
                url += f"&page={page}"
                time.sleep(1)  # 翻页放慢一点，别把列表页当接口刷
            response = self.session.get(url, timeout=LOGIN_TIMEOUT)
            response.raise_for_status()
            if not _is_my_threads_list_page(response.text):
                path = _dump_threads_html(response.text)
                log_warning("    ⚠ 「我的帖子」第 %d 页无法确认为帖子列表（页面已存: %s）",
                            page, path or "落盘失败")
                return None
            page_threads = _parse_my_threads(response.text)
            if not page_threads:
                if page == 1:
                    path = _dump_threads_html(response.text)
                    log_debug("    · 「我的帖子」列表为空（页面已存: %s）", path or "落盘失败")
                break
            for item in page_threads:
                if item.tid not in seen:
                    seen.add(item.tid)
                    threads.append(item)
        return threads

    def fetch_forum_threads(self, pages: int = 3) -> list[ForumThread]:
        """读版块列表里每篇帖子的当前高亮状态（公开页面，不需要登录态）。

        高亮样式只渲染在版块列表里，所以判断「谁现在是加粗的」只能看这里；
        取前几页就够——版本资讯都在最新发布的那几页。
        """
        threads: list[ForumThread] = []
        seen: set[int] = set()
        with requests.Session() as session:
            session.headers.update({"User-Agent": UA})
            for page in range(1, max(pages, 1) + 1):
                if page > 1:
                    time.sleep(1)  # 翻页放慢一点，别把列表页当接口刷
                url = f"{self.base_url}/forum.php?mod=forumdisplay&fid={self.forum_fid}&page={page}"
                response = session.get(url, timeout=LOGIN_TIMEOUT)
                response.raise_for_status()
                page_threads = _parse_forum_threads(response.text)
                if page == 1 and not page_threads:
                    path = _dump_threads_html(response.text)
                    log_warning("    ⚠ 版块列表没有解析出任何帖子（页面已存: %s）", path or "落盘失败")
                    break
                if not page_threads:
                    break
                for item in page_threads:
                    if item.tid not in seen:
                        seen.add(item.tid)
                        threads.append(item)
        return threads

    def process_pending_highlights(self, records_path: str, only: str | None = None) -> dict:
        """补上待高亮的帖子：先匿名探测过审，需要时才登录动手。

        站点对审核中的帖子拒绝高亮，所以探测这一步必须先做：不登录就能排除掉
        绝大多数「还没过审」的项，省掉一轮验证码。返回统计供日志汇总。
        `only` 限定只处理某一条记录（单篇验证命令用），别顺手改到别的帖子。
        """
        stats = {"pending": 0, "highlighted": 0, "unbolded": 0, "gave_up": 0,
                 "failed": 0, "dropped": 0, "stale": 0}
        records = load_thread_records(records_path)
        before = _records_digest(records)
        now = time.time()
        try:
            if not self.highlight.get("enabled"):
                # 关掉高亮之后不该再登录动论坛；待办原样留着，打开后继续
                log_info("[高亮] 配置里已关闭高亮（mcbbs.highlight.enabled），本轮不处理")
                return stats
            pending = {stem: rec for stem, rec in records.items()
                       if rec.get("state") == "pending" and (only is None or stem == only)}
            stats["pending"] = len(pending)
            if pending:
                self._process_ready(records, pending, stats, now)
        finally:
            # 探测/登记结果无论如何都要落盘：登录失败也不该把上一轮的进展丢掉
            pruned = self._prune_records(records)
            if pruned or _records_digest(records) != before:
                self._save_records(records_path, records)

        log_info("[高亮] 待补 %d 篇 | 已设置 %d | 取消加粗 %d | 放弃 %d | 失败 %d | 跳过 %d",
                 stats["pending"], stats["highlighted"], stats["unbolded"],
                 stats["gave_up"], stats["failed"], stats["dropped"])
        if stats["stale"]:
            log_info("[高亮] 另有 %d 篇超过 %d 天未补上，已放弃",
                     stats["stale"], self._max_age_days())
        return stats

    def _process_ready(self, records: dict, pending: dict, stats: dict, now: float) -> None:
        """把 pending 里已经可以动手的挑出来，登录后提交高亮。"""
        exclude = self.highlight.get("exclude_forums") or []
        missing = {}
        for stem, rec in pending.items():
            if rec.get("tid"):
                continue
            if self._too_old(rec, now):
                # 年龄先判：过期记录不值得再为它跑一次「我的帖子」
                self._retire(rec, stats, stale=True)
                continue
            missing[stem] = rec
        if missing:
            self._resolve_tids(records, missing, now)

        ready: list[str] = []
        for stem, rec in pending.items():
            tid = rec.get("tid")
            if not tid:
                if self._expired(rec, now):
                    self._retire(rec, stats)
                continue
            if self._too_old(rec, now):
                self._retire(rec, stats, stale=True)
                continue
            if self._expired(rec, now):
                # 等审核已经超过 max_age_hours：不再为这个死帖花一次请求
                self._retire(rec, stats)
                continue
            if not highlight_color_index(rec.get("color", "")):
                # 色值不在色板里：登录提交也一定被拒，别拿它消耗重试次数
                self._retire(rec, stats, stale=False,
                             reason=f"色值不在 Discuz 色板内: {rec.get('color') or '未配置'}")
                continue
            probe = probe_thread(self.base_url, int(tid))
            if probe.visible is None:
                rec["last_error"] = "过审探测失败（网络异常，下轮重试）"
                rec["updated_at"] = _timestamp()
                continue
            if not probe.visible:
                # 还在审核里不算一次失败：审核是人工的，多久都有可能
                rec["last_error"] = "仍在审核中"
                continue
            skipped = _forum_excluded(probe.crumb, probe.forum_fid, exclude)
            if skipped:
                # 被移动/删除到回收区、或者落在排除版块里的帖子，永远不该上高亮
                rec["state"] = "dropped"
                rec["last_error"] = skipped
                rec["updated_at"] = _timestamp()
                stats["dropped"] += 1
                log_info("    → 跳过高亮（%s）: %s", skipped, rec.get("title", stem))
                continue
            ready.append(stem)

        if not ready:
            return
        if not self.session:
            self.login()
        for stem in ready:
            rec = records[stem]
            try:
                ok, reason = self.highlight_thread(
                    int(rec["tid"]), rec.get("color", ""),
                    bold=bool(rec.get("bold")), fid=rec.get("fid"),
                )
            except requests.RequestException as e:
                ok, reason = False, f"高亮请求失败: {e}"
            if not ok:
                if self._count_attempt(rec, reason, now):
                    stats["gave_up"] += 1
                else:
                    stats["failed"] += 1
                continue
            rec["state"] = "done"
            rec["highlighted_at"] = _timestamp()
            rec["updated_at"] = _timestamp()
            rec["last_error"] = ""
            stats["highlighted"] += 1
        # 收敛放在最后、整个 sweep 只读一次版块列表：逐篇去读会让请求数乘以篇数，
        # 而且「最后处理的那篇」会变成赢家，而不是真正最新的那篇
        stats["unbolded"] += self._converge_after_sweep(records)

    def _retire(self, rec: dict, stats: dict, *, stale: bool = False,
                reason: str = "") -> None:
        """把一条记录判成放弃，并记到统计里。"""
        rec["state"] = "gave_up"
        if stale:
            rec["last_error"] = f"超过 {self._max_age_days()} 天仍未补上高亮，不再处理"
            stats["stale"] += 1
            log_info("    → 已过期，不再补高亮: %s", rec.get("title") or "")
        else:
            rec["last_error"] = reason or "等待审核超时，已放弃"
            stats["gave_up"] += 1
            log_warning("    ⚠ 放弃补高亮: %s（%s）", rec.get("title") or "", rec["last_error"])
        rec["updated_at"] = _timestamp()

    def _converge_after_sweep(self, records: dict) -> int:
        """补高亮之后收敛一次加粗：只取消「同组里比最新那篇更旧的」加粗帖。"""
        try:
            rows = self.fetch_forum_threads(pages=3)
        except requests.RequestException as e:
            log_warning("    ⚠ 读版块列表失败，本轮不取消旧版加粗: %s", e)
            return 0
        if not rows:
            return 0
        return self._converge_bold(records, rows, allow_bold=False)["unbolded"]

    def _resolve_tids(self, records: dict, missing: dict, now: float) -> None:
        """从「我的帖子」里补上发帖时没拿到的帖子 ID。

        先按标题精确匹配；匹配不上再认领列表里唯一一条「比所有已知记录都新」的帖子
        （标题被版主改过时靠这条兜底）。查询本身失败不算一次重试：网络抖动、没登录
        都不该让记录滑向 gave_up。
        """
        if not self.session:
            # 「我的帖子」要登录态；真要补高亮也得登录，所以这里先登，登不上就当本轮
            # 查不到（不记账），别让验证码问题把记录推向 gave_up
            try:
                self.login()
            except (requests.RequestException, RuntimeError) as e:
                log_warning("    ⚠ 补齐帖子 ID 需要登录，本轮跳过（不算失败）: %s", e)
                return
        try:
            threads = self.fetch_my_threads()
        except (requests.RequestException, RuntimeError) as e:
            log_warning("    ⚠ 拉取「我的帖子」失败（下轮重试，不算失败）: %s", e)
            return
        if threads is None:
            log_warning("    ⚠ 「我的帖子」页面无法确认为列表（下轮重试，不算失败）")
            return
        if not threads:
            log_warning("    ⚠ 「我的帖子」里没有任何可用条目，无法补齐帖子 ID")
            return

        # 删除线（回收站）的行不能拿来认领：要么已删、要么是撤掉 AI 翻译的旧稿；
        # 落在排除版块里的同理，否则补到 tid 之后又会被 dropped 掉
        exclude = self.highlight.get("exclude_forums") or []
        alive = [item for item in threads
                 if not item.recy
                 and not _forum_excluded(item.forum_name, item.forum_fid, exclude)]
        by_title: dict[str, set[int]] = {}
        for item in alive:
            by_title.setdefault(_normalize_title(item.title), set()).add(item.tid)
        resolved = 0
        for stem, rec in missing.items():
            candidates = by_title.get(_normalize_title(rec.get("title", "")), set())
            if len(candidates) > 1:
                log_warning("    ⚠ 「我的帖子」里同标题有 %d 个候选，不猜帖子 ID: %s",
                            len(candidates), rec.get("title") or stem)
                continue
            tid = next(iter(candidates)) if candidates else None
            source = "标题匹配"
            if not tid:
                continue
            rec["tid"] = tid
            rec["url"] = f"{self.base_url}/thread-{tid}-1-1.html"
            rec["tid_source"] = source
            rec["updated_at"] = _timestamp()
            resolved += 1
            log_info("    → 补齐帖子 ID: %s → tid=%s（%s）", stem, tid, source)
        if not resolved:
            # 列表查到了但一条都对不上：这才是真正「找不到这篇帖子」
            for stem, rec in missing.items():
                if self._count_attempt(rec, "「我的帖子」里还没找到这篇帖子", now):
                    log_warning("    ⚠ 放弃补高亮（找不到帖子）: %s", rec.get("title") or stem)

    def _bold_group_keys(self) -> set[tuple[int, str]]:
        """`bold_types` 覆盖到的 (分类, 版本线) 组合，收敛只在这些组里发生。

        只按分类（typeid）过滤不够：`java_release` 和 `java_snapshot` 都落在 typeid 4，
        但正式版和测试版是两条独立的版本线。用户把 `bold_types` 收窄成「只要正式版」
        之后，按分类过滤仍会去加粗测试版的最新帖、取消测试版旧帖的加粗 —— 配置等于
        没生效；块讯之类的分类即使被人手工加粗，也不该因为我们给别的帖上色而被顺手取消。
        """
        keys: set[tuple[int, str]] = set()
        for news_type in self.highlight.get("bold_types") or []:
            typeid = self.sortid_map.get(news_type)
            family = _bold_family("", news_type)
            if isinstance(typeid, int) and family:
                keys.add((typeid, family))
            else:
                log_debug("    · bold_types 里的 %s 没配上 sortid_map 分类，不参与收敛", news_type)
        return keys

    def _converge_bold(self, records: dict, rows: list[ForumThread], *,
                       dry_run: bool = False, allow_bold: bool = True) -> dict:
        """按 (分类, 版本线) 把加粗收敛成每组只有最新一篇，返回统计。

        版规是「最新版本加粗」，而正式版和测试版是两条独立的版本线（正式版红色、
        测试版绿色），Java 版和基岩版又各算各的——一共 4 个「最新」。所以收敛按
        (typeid, 正式版/测试版) 分组，跨组永不互相取消。

        必须以整张列表一次算完再动手：逐篇「谁刚加粗谁就是赢家」的写法下，同一批里
        后处理的旧版会把先处理的新版取消掉。判断依据是列表现状（font-weight）而不是
        本地记录——历史帖可能没进过记录，也可能被人改过。

        `allow_bold=False` 只取消更旧的加粗、不补加粗（补高亮流程用这个模式）：最新
        那篇还没加粗的组整组不动，最新那篇已经加粗的组仍会清掉多出来的旧加粗 ——
        所以一次补高亮也可能顺带收敛别的版本线，这是「一条线只留一篇加粗」的既定
        语义，而不是只动本次碰过的那一组。补加粗失败时整组保持原样，避免把一条版本线
        弄成「一篇都不加粗」。
        """
        stats = {"groups": 0, "bolded": 0, "unbolded": 0, "failed": 0, "skipped": 0}
        group_keys = self._bold_group_keys()
        groups: dict[tuple[int, str], list[ForumThread]] = {}
        for row in rows or []:
            family = _bold_family(row.title, (self._record_for_tid(records, row.tid) or {})
                                  .get("news_type", ""))
            if not family:
                stats["skipped"] += 1
                log_debug("    · 认不出版本线，跳过: %s（tid=%s）", row.title, row.tid)
                continue
            if (row.typeid, family) not in group_keys:
                stats["skipped"] += 1
                log_debug("    · 这条版本线不在 bold_types 里，跳过: %s（tid=%s）",
                          row.title, row.tid)
                continue
            groups.setdefault((row.typeid, family), []).append(row)

        plans: list[tuple[str, ForumThread, str, list[ForumThread]]] = []
        for (typeid, family), group in sorted(groups.items()):
            stats["groups"] += 1
            group.sort(key=lambda item: item.tid)  # tid 递增 ≈ 发帖顺序，最后一篇最新
            newest = group[-1]
            label = f"{newest.type_name or f'typeid={typeid}'}／{_FAMILY_NAMES[family]}"
            if not newest.bold and not allow_bold:
                # 补高亮流程不负责补加粗：最新那篇都没加粗，这组就不该动
                continue
            older = [row for row in group if row.tid != newest.tid and row.bold]
            if not older and newest.bold:
                continue
            color = self._family_color(newest, group, records)
            if not color:
                stats["skipped"] += 1
                log_warning("    ⚠ %s 认不出该用什么颜色，跳过: %s（tid=%s）",
                            label, newest.title, newest.tid)
                continue
            log_info("    · %s: 最新是 tid=%s（%s）", label, newest.tid,
                     "已加粗" if newest.bold else "待加粗")
            plans.append((label, newest, color, older))

        if not plans:
            return stats
        if dry_run:
            for label, newest, color, older in plans:
                if not newest.bold:
                    log_info("  [Dry Run] %s | 加粗 | tid=%s | %s | %s",
                             label, newest.tid, color, newest.title)
                for row in older:
                    log_info("  [Dry Run] %s | 取消加粗 | tid=%s | %s | %s",
                             label, row.tid, row.color or color, row.title)
            return stats

        if not self.session:
            self.login()
        for label, newest, color, older in plans:
            if not newest.bold:
                ok, reason = self._submit_highlight(records, newest, color, bold=True)
                if not ok:
                    # 最新那篇没加粗成功，就别动同组的旧帖，否则整组一个都不加粗
                    stats["failed"] += 1
                    log_warning("    ⚠ %s 加粗失败，本组保持原样: %s（%s）",
                                label, newest.title, reason)
                    continue
                stats["bolded"] += 1
                log_info("    → 已加粗: %s（tid=%s，%s）", newest.title, newest.tid, label)
            for row in older:
                # 颜色只认站点现值或本地记录；认不出就别动它——换成配置里的兜底色
                # 等于顺手改了人家的颜色
                record = self._record_for_tid(records, row.tid) or {}
                row_color = row.color or record.get("color", "")
                if not highlight_color_index(row_color):
                    stats["skipped"] += 1
                    log_warning("    ⚠ 认不出该帖的颜色，保留原样: %s（tid=%s）",
                                row.title, row.tid)
                    continue
                ok, reason = self._submit_highlight(records, row, row_color, bold=False)
                if ok:
                    stats["unbolded"] += 1
                    log_info("    → 已取消旧版加粗: %s（tid=%s）", row.title, row.tid)
                else:
                    stats["failed"] += 1
                    log_warning("    ⚠ 取消旧版加粗失败: %s（%s）", row.title, reason)
        return stats

    def _submit_highlight(self, records: dict, row: ForumThread, color: str,
                          bold: bool) -> tuple[bool, str]:
        """提交一次高亮并把结果同步进本地记录；失败时只记原因，不改记录里的颜色。"""
        try:
            ok, reason = self.highlight_thread(row.tid, color, bold=bold)
        except requests.RequestException as e:
            ok, reason = False, f"请求失败: {e}"
        record = self._record_for_tid(records, row.tid)
        if record is None and bold and ok:
            # 站点上有条目但本地没登记（例如人工发的版本帖），补一条便于后续对账
            record = {"tid": row.tid, "fid": self.forum_fid, "typeid": row.typeid,
                      "url": f"{self.base_url}/thread-{row.tid}-1-1.html",
                      "title": row.title, "forum_name": "", "news_type": "manual",
                      "color": color, "bold": True, "state": "done", "posted_at": "",
                      "registered_at": _timestamp(),
                      "attempts": 0, "last_error": "", "tid_source": "加粗收敛"}
            records[f"tid_{row.tid}"] = record
        if record is not None:
            if ok:
                record["bold"] = bold
                record["color"] = color or record.get("color", "")
                record["last_error"] = ""
                if bold:
                    # 上过色就不再是「历史未处理」：免得 --highlight-legacy 再刷一遍
                    record["state"] = "done"
                    record["highlighted_at"] = _timestamp()
            else:
                record["last_error"] = reason
            record["updated_at"] = _timestamp()
        return ok, reason

    def reconcile_bold(self, records_path: str, pages: int = 5, dry_run: bool = False) -> dict:
        """按「分类 + 版本线」把加粗收敛成每类每线只有最新一篇，一共 4 组。

        自动流程只在补高亮成功后顺带取消同线旧帖的加粗，够不着历史遗留和人工改过的
        状态（例如 Java版资讯 里 26.3 正式版和 26.4 快照 8 同时加粗）。这条命令以版块
        列表为准整体对一次账，可以反复跑。默认读 5 页：只读 3 页时第三页之后的加粗帖
        既扫不到也取消不了，等于「对完账还剩两篇加粗」。

        返回的 `ok` 说明这次对账有没有失败，CLI 据此决定退出码。
        """
        stats = {"ok": False, "groups": 0, "bolded": 0, "unbolded": 0,
                 "failed": 0, "skipped": 0}
        records = load_thread_records(records_path)
        try:
            rows = self.fetch_forum_threads(pages=pages)
        except requests.RequestException as e:
            log_error("[加粗收敛] 读版块列表失败: %s", e)
            return stats
        if not rows:
            log_error("[加粗收敛] 版块列表没有解析出任何帖子")
            return stats

        stats.update(self._converge_bold(records, rows, dry_run=dry_run))
        stats["ok"] = True
        if dry_run:
            log_info("[Dry Run] 加粗收敛共 %d 个动作（%d 组），未改论坛",
                     stats["bolded"] + stats["unbolded"], stats["groups"])
            return stats
        self._save_records(records_path, records)
        if stats["failed"]:
            stats["ok"] = False
        log_info("[加粗收敛] %d 组 | 加粗 %d | 取消加粗 %d | 失败 %d | 跳过 %d",
                 stats["groups"], stats["bolded"], stats["unbolded"],
                 stats["failed"], stats["skipped"])
        return stats

    def _family_color(self, newest: ForumThread, group: list[ForumThread], records: dict) -> str:
        """给一组版本帖定加粗时要用的色值：已经上过色的那份最可信。"""
        record = self._record_for_tid(records, newest.tid) or {}
        candidates = [newest.color, record.get("color", "")]
        candidates += [row.color for row in group if row.tid != newest.tid]
        for color in candidates:
            if highlight_color_index(color):
                return color
        return ""

    @staticmethod
    def _record_for_tid(records: dict, tid: int) -> dict | None:
        """按帖子 ID 找本地记录（历史帖很可能没有记录，返回 None）。"""
        for record in records.values():
            if record.get("tid") == tid:
                return record
        return None

    def _count_attempt(self, rec: dict, reason: str, now: float) -> bool:
        """记一次失败尝试，返回是否该放弃（次数或等待时间超限）。"""
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        rec["last_error"] = reason
        rec["updated_at"] = _timestamp()
        max_attempts = int(self.highlight.get("max_attempts") or 0)
        if (max_attempts and rec["attempts"] >= max_attempts) or self._expired(rec, now):
            rec["state"] = "gave_up"
            return True
        return False

    def _max_age_days(self) -> int:
        """多久以前的帖子就不再管（0 表示不限）。"""
        value = self.highlight.get("max_age_days")
        return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0

    def _stale_artifact(self, released: float | None) -> bool:
        """产物的发布时间是否已经超出处理期限；时间未知时当作没过期。"""
        max_days = self._max_age_days()
        if released is None or not max_days:
            return False
        return (time.time() - released) > max_days * 86400

    def _stale_thread(self, site_row, released: float | None) -> bool:
        """帖子是否过期：优先看版块列表上的发帖日期，取不到才退回产物日期。

        必须以帖子日期为准：旧文章被重新发一遍时产物日期很老，但帖子是今天发的，
        照样该上色。版块列表默认按最后回复排序，所以不能拿行的位置当代替。
        """
        posted = getattr(site_row, "posted", "") or ""
        started = _parse_timestamp(f"{posted}T00:00:00") if posted else released
        if started is None:
            return False
        return self._stale_artifact(started)

    def _drop_stale_legacy(self, records: dict, save_dir: str, site_rows: dict) -> int:
        """删掉已经过期的 legacy 登记，返回条数。

        legacy 记录的本意是「历史帖还没上色，随时可以提升」；老到超出窗口之后
        这条记录就只是一行永远用不上的数据。两种记录不动：待办（pending、legacy 里
        加粗中的），以及**站点上仍然加粗的**——本地 bold 可能是旧的，删掉就再也找不到
        这条加粗帖了。
        """
        dropped = 0
        for stem in list(records):
            record = records[stem]
            if record.get("state") != "legacy" or record.get("bold"):
                continue
            site_row = site_rows.get(record.get("tid"))
            if site_row is not None and site_row.bold:
                continue
            if self._stale_thread(site_row, _artifact_release_time(save_dir, stem)):
                records.pop(stem, None)
                dropped += 1
        return dropped

    def _too_old(self, rec: dict, now: float) -> bool:
        """记录是否已经超出处理期限；算不出年龄的一律当作没过期。"""
        max_days = self._max_age_days()
        started = _record_time(rec)
        if not max_days or started is None:
            return False
        return (now - started) > max_days * 86400

    def _expired(self, rec: dict, now: float) -> bool:
        """记录是否已经超过「等审核」的上限（从登记/提升那一刻算，不是发帖时间）。"""
        max_hours = self.highlight.get("max_age_hours") or 0
        started = _waiting_since(rec)
        if not max_hours or started is None:
            return False
        return (now - started) > max_hours * 3600

    def _prune_records(self, records: dict, now: float | None = None) -> int:
        """删掉过期且不再需要的记录，返回删除条数。

        记录留着只为了「待办」和「以后还能撤销/对照」；一旦帖子老到不再处理，留一条
        记录只会让文件越长越大、让 --highlight-status 充满「没找到」。三条豁免：
        `pending` 是待办；**站点上真加粗过的**帖子要留着才能随时取消加粗（判据见
        `_bold_applied`，登记时写下的 bold 不算）；算不出年龄的老记录不敢删。给缺时间戳
        的记录补一次 registered_at，从这一刻开始算年龄。
        """
        moment = now if now is not None else time.time()
        max_days = self._max_age_days()
        dropped = 0
        for stem in list(records):
            rec = records[stem]
            if not rec.get("registered_at") and not rec.get("posted_at"):
                rec["registered_at"] = rec.get("updated_at") or _timestamp()
            if not max_days or rec.get("state") == "pending" or _bold_applied(rec):
                continue
            if self._too_old(rec, moment):
                records.pop(stem, None)
                dropped += 1
        return dropped

    def _save_records(self, records_path: str, records: dict) -> None:
        self._prune_records(records)
        try:
            save_thread_records(records_path, records)
        except OSError:
            log_warning("    ⚠ 帖子记录写入失败: %s", records_path, exc_info=True)

    def index_history(self, save_dir: str, pages: int = 15, dry_run: bool = False) -> dict:
        """把「我的帖子」里对得上本地产物的历史帖登记成 legacy，不动论坛。

        历史帖从来没有高亮记录。如果直接登记成 pending，下一轮会把整版帖子一次
        刷上颜色（几百条管理记录）；所以这里只登记，想真上色再用 --highlight-legacy
        限量提升。标题带删除线（已删除/测试稿/撤掉 AI 翻译的旧帖）和落在回收区等
        排除版块里的帖子一律不登记。
        """
        stats = {"threads": 0, "matched": 0, "recorded": 0, "skipped": 0, "refreshed": 0,
                 "no_color": 0, "recycled": 0, "excluded": 0, "site_bold": 0, "expired": 0,
                 "pruned": 0}
        threads = self.fetch_my_threads(pages=pages)
        if threads is None:
            log_warning("    ⚠ 「我的帖子」页面无法确认为列表，跳过历史登记")
            return stats
        stats["threads"] = len(threads)
        if not threads:
            return stats

        records_path = thread_records_path(save_dir)
        records = load_thread_records(records_path)
        titles = _scan_output_titles(save_dir)
        colors = self.highlight.get("colors") or {}
        exclude = self.highlight.get("exclude_forums") or []
        # 颜色、加粗、发帖日期只有版块列表看得到：抓一次，登记和过期判断都用它
        site_rows_available = True
        try:
            site_rows = {row.tid: row for row in self.fetch_forum_threads(pages=pages)}
        except requests.RequestException as e:
            log_warning("    ⚠ 读版块列表失败，历史登记的颜色/加粗回退到配置值: %s", e)
            site_rows = {}
            site_rows_available = False

        for item in threads:
            stem = titles.get(_normalize_title(item.title))
            if not stem:
                continue
            stats["matched"] += 1
            site_row = site_rows.get(item.tid)
            if site_rows_available and self._stale_thread(
                site_row, _artifact_release_time(save_dir, stem)
            ):
                stats["expired"] += 1
                log_debug("    → 跳过历史登记（已超过 %d 天）: %s",
                          self._max_age_days(), stem)
                continue
            if item.recy:
                stats["recycled"] += 1
                log_info("    → 跳过历史登记（标题带删除线）: %s", item.title)
                # 已有的记录也要作废：帖子带删除线 = 已删/测试稿/撤掉 AI 翻译，
                # 留着记录的话下一次 --highlight-legacy 还会把它重新刷上高亮
                if stem in records and records[stem].get("state") == "legacy":
                    records.pop(stem, None)
                    stats["pruned"] += 1
                continue
            skipped_reason = _forum_excluded(item.forum_name, item.forum_fid, exclude)
            if skipped_reason:
                stats["excluded"] += 1
                log_info("    → 跳过历史登记（%s）: %s", skipped_reason, item.title)
                continue
            if stem in records:
                # 历史登记是可刷新的：早先版本把 bold 写死成 false，重跑要能纠正
                stats["skipped"] += 1
                existing = records[stem]
                if existing.get("state") == "legacy" and self._refresh_legacy(
                        existing, site_row, colors):
                    stats["refreshed"] += 1
                continue

            news_type = _local_news_type(save_dir, stem)
            site_color = site_row.color if site_row else ""
            color = site_color or colors.get(news_type, "")
            if not color:
                stats["no_color"] += 1
                log_debug("    → 跳过历史登记（类型没有高亮色）: %s（%s）", stem, news_type)
                continue
            records[stem] = {
                "tid": item.tid,
                "fid": item.forum_fid or self.forum_fid,
                "typeid": (site_row.typeid if site_row else None) or self.sortid_map.get(news_type),
                "url": f"{self.base_url}/thread-{item.tid}-1-1.html",
                "title": item.title,
                "forum_name": item.forum_name,
                "news_type": news_type,
                "color": color,
                "bold": bool(site_row.bold) if site_row else False,
                "state": "legacy",
                # 发帖日期取版块列表上的真实值：留空会让 _record_time 退到登记时间，
                # 一篇两个月前的帖子就被当成今天发的，老到该扔还留在窗口里
                "posted_at": (f"{site_row.posted}T00:00:00"
                              if site_row and site_row.posted else ""),
                "registered_at": _timestamp(),
                "updated_at": _timestamp(),
                "attempts": 0,
                "last_error": "",
                "tid_source": "历史登记",
            }
            stats["recorded"] += 1
            if site_row and site_row.bold:
                stats["site_bold"] += 1
            if dry_run:
                log_info("    · 将登记: %s | tid=%s | %s %s%s | %s",
                         stem, item.tid, news_type, color,
                         "（站点已加粗）" if site_row and site_row.bold else "",
                         item.forum_name or "版块未知")

        if not dry_run and site_rows_available:
            stats["pruned"] += self._drop_stale_legacy(records, save_dir, site_rows)
        elif not dry_run and not site_rows_available:
            log_warning("    ⚠ 版块列表不可用，本轮跳过基于站点日期的过期清理")
        if (stats["recorded"] or stats["refreshed"] or stats["pruned"]) and not dry_run:
            self._save_records(records_path, records)
        for name, fid in sorted({(item.forum_name, item.forum_fid)
                                 for item in threads if item.forum_name}):
            log_debug("    · 列表出现的版块: %s（fid=%s）", name, fid)
        log_info("[历史] 列表 %d 条 | 对上产物 %d 条 | 新登记 %d 条（其中站点已加粗 %d 条）| "
                 "已有记录 %d 条（刷新 %d 条）| 删除线跳过 %d 条 | 排除版块跳过 %d 条 | "
                 "无色跳过 %d 条 | 过期跳过 %d 条 | 清理过期登记 %d 条",
                 stats["threads"], stats["matched"], stats["recorded"], stats["site_bold"],
                 stats["skipped"], stats["refreshed"],
                 stats["recycled"], stats["excluded"], stats["no_color"], stats["expired"],
                 stats["pruned"])
        return stats

    def highlight_status(self, records_path: str, pages: int = 3) -> dict:
        """对照站点现状检查每篇记录的颜色与加粗（只读，不改论坛）。

        高亮样式只渲染在版块列表里，所以「到底生效了没有」只能拿列表来比：
        这里逐条打印「记录 vs 站点」，想验证某次操作是否成功直接看这个。
        """
        records = load_thread_records(records_path)
        stats = {"checked": 0, "same": 0, "different": 0, "missing": 0}
        if not records:
            log_info("[状态] 还没有帖子记录（先发一篇或跑 --index-history）")
            return stats

        try:
            site_rows = {row.tid: row for row in self.fetch_forum_threads(pages=pages)}
        except requests.RequestException as e:
            log_error("[状态] 读版块列表失败: %s", e)
            return stats

        for stem, rec in sorted(records.items()):
            tid = rec.get("tid")
            if not tid:
                continue
            stats["checked"] += 1
            row = site_rows.get(int(tid))
            if row is None:
                stats["missing"] += 1
                log_info("  ? %s | tid=%s | 前 %d 页里没有（未过审/已删除/更靠后）",
                         rec.get("title") or stem, tid, pages)
                continue
            site_color = row.color or "无颜色"
            site_bold = "加粗" if row.bold else "不加粗"
            rec_color = rec.get("color") or "无颜色"
            rec_bold = "加粗" if rec.get("bold") else "不加粗"
            same = site_color.upper() == rec_color.upper() and site_bold == rec_bold
            if same:
                stats["same"] += 1
            else:
                stats["different"] += 1
            log_info("  %s | tid=%s | 记录 %s %s | 站点 %s %s | %s",
                     "一致" if same else "不一致", tid, rec_color, rec_bold,
                     site_color, site_bold, rec.get("title") or stem)
        log_info("[状态] 检查 %d 条 | 一致 %d | 不一致 %d | 没找到 %d",
                 stats["checked"], stats["same"], stats["different"], stats["missing"])
        return stats

    def _refresh_legacy(self, record: dict, site_row, colors: dict) -> bool:
        """用版块列表的现状刷新一条 legacy 记录，返回是否有变化。

        历史登记只写本地记录、不上色，站点上的颜色/加粗随时可能被人改过；重跑
        --index-history 时以站点为准纠正，避免记录和站上长期不一致。分类和发帖日期
        一起补：早先版本没写这两个字段，缺了分类就没法参与「同组只留最新一篇加粗」。
        """
        bold = bool(site_row.bold) if site_row else bool(record.get("bold"))
        color = (site_row.color if site_row else "") or record.get("color", "")
        if not color:
            color = colors.get(record.get("news_type", ""), "")
        typeid = record.get("typeid")
        if not typeid:
            typeid = (getattr(site_row, "typeid", None) if site_row else None) or \
                self.sortid_map.get(record.get("news_type", ""))
        posted = record.get("posted_at") or ""
        if site_row is not None and getattr(site_row, "posted", ""):
            posted = f"{site_row.posted}T00:00:00"
        changed = (bold != bool(record.get("bold"))) or (color != record.get("color")) \
            or (typeid != record.get("typeid")) or (posted != (record.get("posted_at") or ""))
        if not changed:
            return False
        record["bold"] = bold
        record["color"] = color
        record["typeid"] = typeid
        if posted:
            record["posted_at"] = posted
        record["updated_at"] = _timestamp()
        return True

    def promote_legacy(self, records_path: str, limit: int) -> int:
        """把最近的 N 条历史登记提升成待补高亮；真正的上色交给补高亮流程。"""
        records = load_thread_records(records_path)
        legacy = [(stem, rec) for stem, rec in records.items() if rec.get("state") == "legacy"]
        legacy.sort(key=lambda item: int(item[1].get("tid") or 0), reverse=True)

        promoted = 0
        for stem, rec in legacy[:max(limit, 0)]:
            if not rec.get("tid") or not rec.get("color"):
                log_warning("    ⚠ 跳过历史登记（缺帖子 ID 或色值）: %s", stem)
                continue
            rec["state"] = "pending"
            rec["attempts"] = 0
            rec["last_error"] = ""
            # 提升等于「从现在开始等审核」：registered_at 不重置的话，一篇老帖的提升
            # 会让 _expired 立刻判超时，等于白提升
            rec["registered_at"] = _timestamp()
            rec["updated_at"] = _timestamp()
            promoted += 1
            log_info("    → 提升为待高亮: %s（tid=%s）", stem, rec.get("tid"))
        self._save_records(records_path, records)
        return promoted

    def _register_highlight(self, stem: str, news_dir: str, result: PostResult,
                            news_type: str, title: str) -> None:
        """登记这篇帖子的高亮意图，发帖时不动手。

        站点对新主题一律走审核，而审核中的帖子在 Discuz 里设置不了高亮，所以统一
        先落一条 pending 记录，交给每轮的补高亮流程（匿名探测过审 → 登录 → 设置）。
        """
        if not self.highlight.get("enabled"):
            return
        color = (self.highlight.get("colors") or {}).get(news_type, "")
        if not color:
            log_debug("    → 类型 %s 没有配置高亮色，跳过登记", news_type)
            return
        if not highlight_color_index(color):
            # 配置写了个不在 Discuz 色板里的色值：登记了也一定会被站点拒绝，
            # 不如当场报出来（别让它变成一轮又一轮的重试）
            log_warning("    ⚠ 类型 %s 的色值 %s 不在 Discuz 色板内，跳过高亮登记",
                        news_type, color)
            return

        path = thread_records_path(news_dir)
        records = load_thread_records(path)
        previous = records.get(stem) or {}
        now = _timestamp()
        # 同一个 stem 又发了一次（重试或重发）：旧记录的 tid 和年龄属于上一篇帖子，
        # 沿用会被当成「还是那一篇」——高亮打到旧帖，或按老年龄直接判过期
        same_thread = bool(result.tid) and result.tid == previous.get("tid")
        posted_at = previous.get("posted_at") if same_thread else ""
        records[stem] = {
            "tid": result.tid,
            "fid": self.forum_fid,
            "typeid": self.sortid_map.get(news_type),
            "url": (result.url if result.url.startswith("http")
                    else (previous.get("url", "") if same_thread else "")),
            "title": title,
            "news_type": news_type,
            "color": color,
            "bold": news_type in (self.highlight.get("bold_types") or []),
            "state": "pending",
            "posted_at": posted_at or now,
            "registered_at": now,
            "updated_at": now,
            "attempts": 0,
            "last_error": "",
        }
        # 走 _save_records 而不是 save_thread_records：它会先按窗口清理过期记录，
        # 否则「只发帖、没别的写盘」的运行永远不清账本
        before = _records_digest(records)
        self._save_records(path, records)
        if _records_digest(records) != before:
            log_debug("    → 高亮登记时顺带清理了过期记录")

        tid_hint = f"tid={result.tid}" if result.tid else "帖子 ID 待从列表补齐"
        bold_hint = "（加粗）" if records[stem]["bold"] else ""
        log_info(f"    → 已登记待补高亮: {news_type} {color}{bold_hint}，{tid_hint}")
