"""test_poster_highlight_sweep.py — 补高亮：列表补 tid、游客探测、放弃条件与取消加粗"""
import json
import time

import pytest
import requests

import mcttk.pipeline.mcbbs as main
import mcttk.publish.mcbbs as mcbbs
import mcttk.publish.mcbbs.config as mcbbs_config
import mcttk.publish.mcbbs.forum as mcbbs_forum
import mcttk.publish.mcbbs.highlight as mcbbs_highlight
import mcttk.publish.mcbbs.models as mcbbs_models
from mcttk.publish.mcbbs.poster import MCBBSPoster

BASE = "https://www.mcbbs.co"
FORMHASH = "abc12345"
OK_RESPONSE = "<script>succeedhandle_mods('u',{},{});</script>"
FAIL_RESPONSE = "<script>errorhandle_mods('抱歉，您没有权限执行此操作', {});</script>"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """翻页/重试的 sleep 在测试里没有意义，直接跳过。"""
    monkeypatch.setattr(time, "sleep", lambda *_: None)


@pytest.fixture(autouse=True)
def _no_forum_scan(monkeypatch):
    """取消旧版加粗要读版块列表；测试里默认给空列表，避免真联网。"""
    monkeypatch.setattr(MCBBSPoster, "fetch_forum_threads", lambda self, pages=3: [])


class FakeResponse:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code
        self.headers = {}
        self.content = b""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class SweepSession:
    """列表页 + 高亮提交的假会话：按方法区分，高亮响应按顺序取。"""

    def __init__(self, list_html="", highlight_responses=None):
        self.list_html = list_html
        self.highlight_responses = list(highlight_responses or [])
        self.headers = {}
        self.gets = []
        self.posts = []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def get(self, url, **kwargs):
        self.gets.append((url, kwargs))
        return FakeResponse(self.list_html)

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if self.highlight_responses:
            return self.highlight_responses.pop(0)
        return FakeResponse(OK_RESPONSE)


def _record(**overrides):
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    record = {
        "tid": 6808,
        "fid": 45,
        "url": f"{BASE}/thread-6808-1-1.html",
        "title": "Minecraft 26.4 快照 9 [AI翻译]",
        "news_type": "java_snapshot",
        "color": "#3C9D40",
        "bold": False,
        "state": "pending",
        "posted_at": now,
        "updated_at": now,
        "attempts": 0,
        "last_error": "",
    }
    record.update(overrides)
    return record


def _write_records(tmp_path, records) -> str:
    path = tmp_path / ".mcbbs_threads.json"
    path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _make_poster(session=None) -> MCBBSPoster:
    poster_obj = MCBBSPoster({
        "base_url": BASE, "forum_fid": 45, "username": "newspaper", "password": "secret",
        "sortid_map": {"java_snapshot": 4, "java_release": 4,
                       "bedrock_beta": 20, "bedrock_release": 20},
    })
    poster_obj.session = session
    poster_obj.formhash = FORMHASH
    return poster_obj


def _probe(visible, forum=None, fid=None):
    """构造探测结果；forum 是面包屑文本，用来验证版块排除。"""
    return mcbbs_models.ThreadProbe(visible, forum_fid=fid, crumb=forum or "")


def _visible(*_args, **_kwargs):
    return _probe(True)


def _invisible(*_args, **_kwargs):
    return _probe(False)


def _unknown(*_args, **_kwargs):
    return _probe(None)


def _read_records(path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _list_html(*rows) -> str:
    """拼一段「我的帖子」列表：rows 是 (tid, 标题[, 样式[, 版块名[, 删除线]]])。"""
    parts = []
    for row in rows:
        tid, title = row[0], row[1]
        style = row[2] if len(row) > 2 else "query"
        forum = row[3] if len(row) > 3 else ""
        struck = row[4] if len(row) > 4 else False
        href = (f"thread-{tid}-1-1.html" if style == "static"
                else f"forum.php?mod=viewthread&amp;tid={tid}")
        title_class = ' class="s xst recy"' if struck else ' class="s xst"'
        forum_cell = (f'<td><a href="forum.php?mod=forumdisplay&amp;fid=45" class="xg1">'
                      f"{forum}</a></td>" if forum else "")
        parts.append(f"<tbody><tr><th><a href=\"{href}\"{title_class}>{title}</a></th>"
                     f'<td class="num"><a href="{href}">3</a></td>{forum_cell}</tr></tbody>')
    return (
        '<div class="tbmu"><a href="home.php?mod=space&amp;do=thread&amp;view=me">'
        f'我的帖子</a></div><div id="ct">{"".join(parts)}</div>'
    )


class TestMyThreadsParser:
    def test_parses_both_link_styles_and_dedupes(self):
        html = _list_html((6816, "TwitchCon 揭晓 2027 年首个游戏更新"), (6815, "The Humblers 觉醒"))
        threads = mcbbs_forum._parse_my_threads(html)
        assert [(item.tid, item.title) for item in threads] == [
            (6816, "TwitchCon 揭晓 2027 年首个游戏更新"),
            (6815, "The Humblers 觉醒"),
        ]
        assert all(not item.recy for item in threads)

    def test_static_links_and_entities(self):
        html = ('<a href="thread-6808-1-1.html" class="s xst">'
                "Minecraft 26.4 &amp; 快照 9 [AI翻译]</a>")
        threads = mcbbs_forum._parse_my_threads(html)
        assert [(item.tid, item.title) for item in threads] == [
            (6808, "Minecraft 26.4 & 快照 9 [AI翻译]")
        ]

    def test_recy_class_marks_deleted(self):
        """站点的删除线就是 class="recy"（style_3_home_space.css 里定义了 line-through）。"""
        html = _list_html((6710, "Minecraft 电影建造挑战投票活动 [AI翻译]", "query", "", True))
        assert mcbbs_forum._parse_my_threads(html)[0].recy is True

    def test_inline_line_through_also_marks_deleted(self):
        html = ('<a href="thread-6711-1-1.html" class="s xst" '
                'style="text-decoration: line-through">旧帖</a>')
        assert mcbbs_forum._parse_my_threads(html)[0].recy is True

    def test_del_wrapper_marks_deleted(self):
        html = '<a href="thread-6712-1-1.html" class="s xst"><del>旧帖</del></a>'
        assert mcbbs_forum._parse_my_threads(html)[0].recy is True

    def test_forum_name_and_fid_taken_from_row(self):
        html = _list_html((6713, "帖子标题", "query", "块讯回收区"))
        item = mcbbs_forum._parse_my_threads(html)[0]
        assert item.forum_name == "块讯回收区"
        assert item.forum_fid == 45
        assert item.recy is False

    def test_ignores_links_without_title_text(self):
        html = ('<a href="forum.php?mod=viewthread&tid=6816&highlight=x"></a>'
                '<a href="forum.php?mod=redirect&tid=6816&goto=lastpost">12</a>')
        assert mcbbs_forum._parse_my_threads(html) == []

    def test_unknown_markup_returns_empty(self):
        assert mcbbs_forum._parse_my_threads("<html><body>登录后查看</body></html>") == []


class TestMyThreadsPageValidation:
    @pytest.fixture(autouse=True)
    def _tmp_debug_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_forum, "_login_debug_dir", lambda: str(tmp_path))

    def test_valid_empty_page_is_empty_list(self):
        session = SweepSession(list_html=_list_html())

        assert _make_poster(session).fetch_my_threads() == []

    def test_login_or_risk_page_returns_none(self):
        for html in (
            "<html><body>登录后查看</body></html>",
            '<div id="ct"><div id="messagetext">请先登录</div></div>',
        ):
            session = SweepSession(list_html=html)
            assert _make_poster(session).fetch_my_threads() is None

    def test_generic_skeleton_without_list_markers_returns_none(self):
        for html in (
            '<div id="pt"></div><div id="ct"></div>',
            '<div id="ct"></div>'
            '<a href="home.php?mod=space&amp;do=thread&amp;view=me">我的帖子</a>',
        ):
            session = SweepSession(list_html=html)
            assert _make_poster(session).fetch_my_threads() is None

    def test_later_page_unconfirmed_discards_partial_snapshot(self):
        class PagedSession:
            headers = {}

            def get(self, url, **kwargs):
                if "page=2" in url:
                    return FakeResponse('<div id="ct">风控页</div>')
                return FakeResponse(_list_html((6900, "旧帖子")))

        assert _make_poster(PagedSession()).fetch_my_threads(pages=2) is None

    def test_later_page_confirmed_empty_keeps_earlier_threads(self):
        class PagedSession:
            headers = {}

            def get(self, url, **kwargs):
                if "page=2" in url:
                    return FakeResponse(_list_html())
                return FakeResponse(_list_html((6900, "旧帖子")))

        threads = _make_poster(PagedSession()).fetch_my_threads(pages=2)

        assert [item.tid for item in threads] == [6900]

    def test_invalid_page_is_not_treated_as_empty_snapshot(self):
        class FakePoster:
            def fetch_my_threads(self, pages=2):
                return None

        assert mcbbs_forum.find_thread_tids_by_title(FakePoster(), "标题") is None


class TestThreadProbe:
    def test_visible_page(self, monkeypatch):
        monkeypatch.setattr(requests, "Session", lambda: SweepSession(
            '<div id="pt"><a href="forum-news-1.html">幻翼块讯</a> '
            '<a href="forum.php?mod=forumdisplay&amp;fid=45&amp;filter=typeid">[块讯]</a></div>'
            '<span id="thread_subject">标题</span>'))
        probe = mcbbs_forum.probe_thread(BASE, 6808)
        assert probe.visible is True
        assert probe.forum_fid == 45
        assert "幻翼块讯" in probe.crumb

    def test_nested_breadcrumb_uses_deepest_forum(self, monkeypatch):
        """面包屑有多级版块时取最后一级，否则排除子版块的规则永远匹配不上。"""
        monkeypatch.setattr(requests, "Session", lambda: SweepSession(
            '<div id="pt"><a href="forum.php?mod=forumdisplay&amp;fid=44">幻翼块讯</a> '
            '<a href="forum.php?mod=forumdisplay&amp;fid=46">块讯回收区</a></div>'
            '<span id="thread_subject">标题</span>'))
        probe = mcbbs_forum.probe_thread(BASE, 6808)
        assert probe.forum_fid == 46
        assert mcbbs_forum._forum_excluded(probe.crumb, probe.forum_fid, ["块讯回收区"])

    def test_404_means_not_visible(self, monkeypatch):
        class NotFoundSession(SweepSession):
            def get(self, url, **kwargs):
                return FakeResponse("<title>提示信息</title>", status_code=404)

        monkeypatch.setattr(requests, "Session", lambda: NotFoundSession())
        assert mcbbs_forum.probe_thread(BASE, 999999).visible is False

    def test_page_without_thread_subject_means_not_visible(self, monkeypatch):
        monkeypatch.setattr(requests, "Session", lambda: SweepSession(
            "<h1>提示信息</h1><p>请先登录</p>"))
        assert mcbbs_forum.probe_thread(BASE, 6808).visible is False

    def test_network_error_is_unknown(self, monkeypatch):
        class BoomSession(SweepSession):
            def get(self, url, **kwargs):
                raise requests.ConnectionError("boom")

        monkeypatch.setattr(requests, "Session", lambda: BoomSession())
        assert mcbbs_forum.probe_thread(BASE, 6808).visible is None


class TestSweep:
    def test_still_in_audit_does_not_login(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _invisible)
        monkeypatch.setattr(MCBBSPoster, "login", lambda self: (_ for _ in ()).throw(
            AssertionError("还没过审就登录了")))
        path = _write_records(tmp_path, {"news_x": _record()})

        stats = _make_poster().process_pending_highlights(path)

        assert stats["pending"] == 1
        assert stats["highlighted"] == 0
        record = _read_records(path)["news_x"]
        assert record["state"] == "pending"
        assert record["attempts"] == 0
        assert "审核" in record["last_error"]

    def test_highlights_once_approved(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        session = SweepSession()
        path = _write_records(tmp_path, {"news_x": _record()})

        stats = _make_poster(session).process_pending_highlights(path)

        assert stats["highlighted"] == 1
        assert len(session.posts) == 1
        assert session.posts[0][1]["data"]["moderate[]"] == "6808"
        record = _read_records(path)["news_x"]
        assert record["state"] == "done"
        assert record["highlighted_at"]
        assert record["last_error"] == ""

    def test_drops_threads_moved_to_excluded_forum(self, tmp_path, monkeypatch):
        """帖子被移到「块讯回收区」后仍然对外可见，但绝不该上高亮。"""
        monkeypatch.setattr(mcbbs_highlight, "probe_thread",
                            lambda base, tid, **kwargs: _probe(True, forum="块讯回收区"))
        session = SweepSession()
        path = _write_records(tmp_path, {"news_x": _record()})

        stats = _make_poster(session).process_pending_highlights(path)

        assert stats["dropped"] == 1
        assert stats["highlighted"] == 0
        assert session.posts == []
        record = _read_records(path)["news_x"]
        assert record["state"] == "dropped"
        assert "块讯回收区" in record["last_error"]

    def test_threads_in_normal_forum_are_highlighted(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread",
                            lambda base, tid, **kwargs: _probe(True, forum="幻翼块讯"))
        session = SweepSession()
        path = _write_records(tmp_path, {"news_x": _record()})

        stats = _make_poster(session).process_pending_highlights(path)

        assert stats["highlighted"] == 1
        assert stats["dropped"] == 0

    def test_probe_error_keeps_attempt_count(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _unknown)
        path = _write_records(tmp_path, {"news_x": _record()})

        _make_poster(SweepSession()).process_pending_highlights(path)

        record = _read_records(path)["news_x"]
        assert record["attempts"] == 0
        assert record["state"] == "pending"
        assert "网络" in record["last_error"]

    def test_failure_counts_attempt_and_keeps_pending(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        session = SweepSession(highlight_responses=[FakeResponse(FAIL_RESPONSE)])
        path = _write_records(tmp_path, {"news_x": _record()})

        stats = _make_poster(session).process_pending_highlights(path)

        assert stats["failed"] == 1
        record = _read_records(path)["news_x"]
        assert record["state"] == "pending"
        assert record["attempts"] == 1
        assert "没有权限" in record["last_error"]

    def test_gives_up_after_max_attempts(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        limit = mcbbs_config.DEFAULT_HIGHLIGHT["max_attempts"]
        session = SweepSession(highlight_responses=[FakeResponse(FAIL_RESPONSE)])
        path = _write_records(tmp_path, {"news_x": _record(attempts=limit - 1)})

        stats = _make_poster(session).process_pending_highlights(path)

        assert stats["gave_up"] == 1
        record = _read_records(path)["news_x"]
        assert record["state"] == "gave_up"

    def test_gives_up_when_waiting_too_long(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _invisible)
        old = time.strftime(
            "%Y-%m-%dT%H:%M:%S",
            time.localtime(time.time() - (mcbbs_config.DEFAULT_HIGHLIGHT["max_age_hours"] + 1) * 3600),
        )
        path = _write_records(tmp_path, {"news_x": _record(posted_at=old)})

        stats = _make_poster(SweepSession()).process_pending_highlights(path)

        assert stats["gave_up"] == 1
        assert _read_records(path)["news_x"]["state"] == "gave_up"

    def test_logs_in_only_when_something_is_ready(self, tmp_path, monkeypatch):
        logged_in = []

        def fake_login(self):
            logged_in.append(1)
            self.session = SweepSession()
            return True

        monkeypatch.setattr(MCBBSPoster, "login", fake_login)
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _invisible)
        waiting = _write_records(tmp_path, {"news_x": _record()})
        _make_poster(None).process_pending_highlights(waiting)
        assert logged_in == []

        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        ready = _write_records(tmp_path, {"news_x": _record()})
        _make_poster(None).process_pending_highlights(ready)
        assert logged_in == [1]

    def test_empty_records_touches_no_network(self, tmp_path):
        poster_obj = _make_poster(None)
        stats = poster_obj.process_pending_highlights(str(tmp_path / ".mcbbs_threads.json"))
        assert stats == {"pending": 0, "highlighted": 0, "unbolded": 0,
                         "gave_up": 0, "failed": 0, "dropped": 0, "stale": 0}
        assert poster_obj.session is None

    def test_network_error_while_highlighting_counts_failure(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)

        def boom(self, tid, color, bold=False, fid=None):
            raise requests.ConnectionError("boom")

        monkeypatch.setattr(MCBBSPoster, "highlight_thread", boom)
        path = _write_records(tmp_path, {"news_x": _record()})

        stats = _make_poster(SweepSession()).process_pending_highlights(path)

        assert stats["failed"] == 1
        record = _read_records(path)["news_x"]
        assert record["state"] == "pending"
        assert record["attempts"] == 1
        assert "高亮请求失败" in record["last_error"]

    def test_probe_results_saved_when_login_fails(self, tmp_path, monkeypatch):
        def deny_login(self):
            raise RuntimeError("验证码识别率过低")

        monkeypatch.setattr(MCBBSPoster, "login", deny_login)
        monkeypatch.setattr(mcbbs_highlight, "probe_thread",
                            lambda base, tid, **kwargs: _probe(tid == 7001))
        path = _write_records(tmp_path, {
            "waiting": _record(tid=7000),
            "ready": _record(tid=7001),
        })

        with pytest.raises(RuntimeError, match="验证码"):
            _make_poster(None).process_pending_highlights(path)

        records = _read_records(path)
        assert "仍在审核中" in records["waiting"]["last_error"]
        assert records["ready"]["state"] == "pending"


class TestTidResolution:
    def test_matches_title_from_my_threads(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        html = _list_html((6900, "Minecraft 26.4 快照 9 [AI翻译]"), (6899, "别的帖子"))
        session = SweepSession(list_html=html)
        path = _write_records(tmp_path, {
            "news_x": _record(tid=None, url="", title="Minecraft 26.4 快照 9 [AI翻译]"),
        })

        stats = _make_poster(session).process_pending_highlights(path)

        assert stats["highlighted"] == 1
        record = _read_records(path)["news_x"]
        assert record["tid"] == 6900
        assert record["tid_source"] == "标题匹配"
        assert session.posts[0][1]["data"]["moderate[]"] == "6900"

    def test_does_not_guess_newest_tid_when_title_changed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        html = _list_html((6901, "标题被版主改过"), (6700, "旧帖子"))
        session = SweepSession(list_html=html)
        path = _write_records(tmp_path, {
            "news_x": _record(tid=None, url="", title="原始标题 [AI翻译]"),
            "news_old": _record(tid=6700, state="done"),
        })

        _make_poster(session).process_pending_highlights(path)

        record = _read_records(path)["news_x"]
        assert record["tid"] is None
        assert record["attempts"] == 1

    def test_duplicate_titles_are_not_claimed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        html = _list_html((6901, "原始标题"), (6900, "原始标题"))
        session = SweepSession(list_html=html)
        path = _write_records(tmp_path, {
            "news_x": _record(tid=None, url="", title="原始标题"),
        })

        _make_poster(session).process_pending_highlights(path)

        record = _read_records(path)["news_x"]
        assert record["tid"] is None
        assert record["attempts"] == 1

    def test_missing_tid_counts_attempt_and_waits(self, tmp_path, monkeypatch):
        html = _list_html((6700, "旧帖子"))
        session = SweepSession(list_html=html)
        path = _write_records(tmp_path, {
            "news_x": _record(tid=None, url="", title="原始标题 [AI翻译]"),
            "news_old": _record(tid=6700, state="done"),
        })

        _make_poster(session).process_pending_highlights(path)

        record = _read_records(path)["news_x"]
        assert record["tid"] is None
        assert record["attempts"] == 1
        assert record["state"] == "pending"
        assert session.posts == []

    def test_unparseable_list_dumps_page_and_keeps_pending(self, tmp_path, monkeypatch):
        log_dir = tmp_path / "logs"
        monkeypatch.setattr(mcbbs_forum, "_login_debug_dir", lambda: str(log_dir))
        session = SweepSession(list_html="<html>登录后查看</html>")
        path = _write_records(tmp_path, {"news_x": _record(tid=None, title="标题")})

        _make_poster(session).process_pending_highlights(path)

        assert _read_records(path)["news_x"]["state"] == "pending"
        assert list(log_dir.glob("mcbbs_my-threads_*.html")), "解析失败时应把列表页落盘"


class TestConvergeBold:
    """同一分类的同一条版本线只保留最新一篇加粗，依据是版块列表里的真实状态。"""

    def _rows(self, *rows):
        return [mcbbs_models.ForumThread(tid=tid, title=f"t{tid}", typeid=typeid,
                                   color=color, bold=bold)
                for tid, typeid, color, bold in rows]

    def _poster_with_rows(self, rows):
        poster_obj = _make_poster(SweepSession())
        poster_obj.fetch_forum_threads = lambda pages=3: rows
        return poster_obj

    def test_unbolds_other_bold_threads_on_same_version_line(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        path = _write_records(tmp_path, {
            "news_new": _record(tid=7000, news_type="java_snapshot",
                                color="#3C9D40", bold=True, typeid=4),
            "news_old": _record(tid=6900, news_type="java_snapshot",
                                color="#3C9D40", bold=True, state="done", typeid=4),
        })
        poster_obj = self._poster_with_rows(self._rows(
            (7000, 4, "#3C9D40", True),
            (6900, 4, "#3C9D40", True),
            (6700, 20, "#EE1B2E", True),   # 另一个分类，不动
            (6600, 4, "", False),          # 本来就不加粗
        ))

        stats = poster_obj.process_pending_highlights(path)

        assert stats["highlighted"] == 1
        assert stats["unbolded"] == 1
        session = poster_obj.session
        assert len(session.posts) == 2
        unbold_data = session.posts[1][1]["data"]
        assert unbold_data["moderate[]"] == "6900"
        assert unbold_data["highlight_color"] == "4"
        assert unbold_data["highlight_style[1]"] == "0"
        assert _read_records(path)["news_old"]["bold"] is False

    def test_release_and_snapshot_bold_coexist(self, tmp_path, monkeypatch):
        """正式版和测试版是两条版本线：各自都能有加粗帖，别互相取消。"""
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        path = _write_records(tmp_path, {
            "news_snapshot": _record(tid=7000, news_type="java_snapshot",
                                     color="#3C9D40", bold=True, typeid=4),
        })
        poster_obj = self._poster_with_rows([
            mcbbs_models.ForumThread(tid=7000, title="Minecraft 26.4 快照 9 [AI翻译]",
                               typeid=4, color="#3C9D40", bold=True),
            mcbbs_models.ForumThread(tid=6336, title="Minecraft Java版 26.3 [AI翻译]",
                               typeid=4, color="#EE1B2E", bold=True),
        ])

        stats = poster_obj.process_pending_highlights(path)

        assert stats["unbolded"] == 0
        assert len(poster_obj.session.posts) == 1

    def test_recordless_bold_thread_still_unbolded(self, tmp_path, monkeypatch):
        """站点上手工加粗、本地没有记录的历史帖同样要取消加粗。"""
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        path = _write_records(tmp_path, {
            "news_new": _record(tid=7000, news_type="java_snapshot",
                                color="#3C9D40", bold=True, typeid=4),
        })
        poster_obj = self._poster_with_rows([
            mcbbs_models.ForumThread(tid=7000, title="Minecraft 26.4 快照 9 [AI翻译]",
                               typeid=4, color="#3C9D40", bold=True),
            mcbbs_models.ForumThread(tid=6500, title="Minecraft 26.4 快照 3 [AI翻译]",
                               typeid=4, color="#3C9D40", bold=True),
        ])

        stats = poster_obj.process_pending_highlights(path)

        assert stats["unbolded"] == 1
        assert poster_obj.session.posts[1][1]["data"]["moderate[]"] == "6500"

    def test_no_typeid_skips_scan(self, tmp_path, monkeypatch):
        """没有分类信息时没法判断「同一分类」，宁可不取消。"""
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        path = _write_records(tmp_path, {"news_new": _record(tid=7000, bold=True)})
        poster_obj = self._poster_with_rows(self._rows((6900, 4, "#3C9D40", True)))

        stats = poster_obj.process_pending_highlights(path)

        assert stats["unbolded"] == 0
        assert len(poster_obj.session.posts) == 1

    def test_non_bold_category_skips_scan(self, tmp_path, monkeypatch):
        """块讯（typeid 16）不在 bold_types 覆盖的分类里，别去动别人的加粗。"""
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        path = _write_records(tmp_path, {
            "news_new": _record(tid=7000, news_type="normal", color="#EC1282",
                                bold=True, typeid=16),
        })
        poster_obj = self._poster_with_rows(self._rows((6900, 16, "#2B65B7", True)))

        stats = poster_obj.process_pending_highlights(path)

        assert stats["unbolded"] == 0
        assert len(poster_obj.session.posts) == 1

    def test_current_not_bold_skips_scan(self, tmp_path, monkeypatch):
        """自己都没加粗，就没必要去收敛同分类的加粗。"""
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        path = _write_records(tmp_path, {"news_new": _record(tid=7000, bold=False, typeid=4)})
        poster_obj = self._poster_with_rows(self._rows((6900, 4, "#3C9D40", True)))

        stats = poster_obj.process_pending_highlights(path)

        assert stats["unbolded"] == 0
        assert len(poster_obj.session.posts) == 1

    def test_forum_list_failure_is_not_fatal(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        path = _write_records(tmp_path, {
            "news_new": _record(tid=7000, news_type="java_release",
                                color="#EE1B2E", bold=True, typeid=4),
        })
        poster_obj = _make_poster(SweepSession())

        def boom(pages=3):
            raise requests.ConnectionError("boom")

        poster_obj.fetch_forum_threads = boom

        stats = poster_obj.process_pending_highlights(path)

        assert stats["highlighted"] == 1
        assert stats["unbolded"] == 0


class TestBoldFamily:
    """「最新版本加粗」是按正式版/测试版两条线分开算的，先得把帖子归到哪条线上。"""

    @pytest.mark.parametrize(("title", "news_type", "expected"), [
        ("Minecraft 26.4 快照 9 [AI翻译]", "", "preview"),
        ("Minecraft 26.3 候选版本 3 [AI翻译]", "", "preview"),
        ("Minecraft 26.3 预发布版 [AI翻译]", "", "preview"),
        ("Minecraft 26.3 Release Candidate 2 [AI翻译]", "", "preview"),
        ("Minecraft 预览版 26.70.26 更新日志 [AI翻译]", "", "preview"),
        ("Minecraft Preview 26.70.23 更新日志 [AI翻译]", "", "preview"),
        ("Minecraft 基岩版 测试版 - 26.70.24 [AI翻译]", "", "preview"),
        ("Minecraft Java版 26.3 [AI翻译]", "", "release"),
        ("Minecraft: 基岩版 26.62 热修复更新日志 [AI翻译]", "", "release"),
        ("Minecraft: 基岩版 26.20 更新日志 [AI翻译]", "", "release"),
        ("Minecraft 26.3 [AI翻译]", "java_release", "release"),
        ("Minecraft 26.3 [AI翻译]", "java_snapshot", "preview"),
        ("块讯：某个活动 [AI翻译]", "", ""),
    ])
    def test_classifies_release_and_preview(self, title, news_type, expected):
        assert mcbbs_forum._bold_family(title, news_type) == expected


class TestReconcileBold:
    """历史遗留的加粗：按版本线整体对一次账，每线只留最新一篇。"""

    def _rows(self):
        return [
            mcbbs_models.ForumThread(tid=6816, title="TwitchCon 揭晓 2027 年首个游戏更新 [AI翻译]",
                               typeid=16, color="#EC1282", bold=False),
            mcbbs_models.ForumThread(tid=6812, title="Minecraft 预览版 26.70.26 更新日志 [AI翻译]",
                               typeid=20, color="", bold=False),
            mcbbs_models.ForumThread(tid=6808, title="Minecraft 26.4 快照 9 [AI翻译]",
                               typeid=4, color="", bold=False),
            mcbbs_models.ForumThread(tid=6773, title="Minecraft 26.4 快照 8 [AI翻译]",
                               typeid=4, color="#3C9D40", bold=True),
            mcbbs_models.ForumThread(tid=6772, title="新的观看时长挑战 [AI翻译]",
                               typeid=16, color="#2B65B7", bold=True),
            mcbbs_models.ForumThread(tid=6737, title="Minecraft: 基岩版 26.62 热修复更新日志 [AI翻译]",
                               typeid=20, color="#EE1B2E", bold=True),
            mcbbs_models.ForumThread(tid=6336, title="Minecraft Java版 26.3 [AI翻译]",
                               typeid=4, color="#EE1B2E", bold=True),
        ]

    def _poster(self, rows):
        poster_obj = _make_poster(SweepSession())
        poster_obj.fetch_forum_threads = lambda pages=3: rows
        return poster_obj

    def test_bolds_newest_per_version_line_and_unbolds_older(self, tmp_path):
        path = _write_records(tmp_path, {
            "news_snapshot_9": _record(tid=6808, news_type="java_snapshot",
                                       color="#3C9D40", bold=False, state="legacy", typeid=4),
            "news_snapshot_8": _record(tid=6773, news_type="java_snapshot",
                                       color="#3C9D40", bold=True, state="legacy", typeid=4),
            "news_preview": _record(tid=6812, news_type="bedrock_beta",
                                    color="#3C9D40", bold=False, state="legacy", typeid=20),
        })
        poster_obj = self._poster(self._rows())

        stats = poster_obj.reconcile_bold(path)

        assert (stats["bolded"], stats["unbolded"], stats["failed"]) == (2, 1, 0)
        posted = [(call[1]["data"]["moderate[]"], call[1]["data"]["highlight_color"],
                   call[1]["data"]["highlight_style[1]"]) for call in poster_obj.session.posts]
        assert posted == [("6808", "4", "1"), ("6773", "4", "0"), ("6812", "4", "1")]
        records = _read_records(path)
        assert records["news_snapshot_9"]["bold"] is True
        assert records["news_snapshot_8"]["bold"] is False
        # 上过色就不再是 legacy，否则 --highlight-legacy 会再刷一遍
        assert records["news_snapshot_9"]["state"] == "done"

    def test_release_and_preview_keep_one_bold_each(self, tmp_path):
        """同分类里正式版（6336/6737）与测试版（6808/6812）各留一篇，别互相顶掉。"""
        path = _write_records(tmp_path, {
            "news_snapshot_9": _record(tid=6808, news_type="java_snapshot",
                                       color="#3C9D40", bold=False, typeid=4),
            "news_preview": _record(tid=6812, news_type="bedrock_beta",
                                    color="#3C9D40", bold=False, typeid=20),
        })
        poster_obj = self._poster(self._rows())

        poster_obj.reconcile_bold(path)

        unbolded = [call[1]["data"]["moderate[]"] for call in poster_obj.session.posts
                    if call[1]["data"]["highlight_style[1]"] == "0"]
        assert unbolded == ["6773"]
        assert "6336" not in unbolded and "6737" not in unbolded and "6772" not in unbolded

    def test_four_version_lines_bold_independently(self, tmp_path):
        """Java 正式版/测试版、基岩版正式版/测试版 = 4 个「最新」，可以同时加粗。"""
        path = _write_records(tmp_path, {})
        rows = [
            # Java 版资讯（typeid 4）
            mcbbs_models.ForumThread(tid=6808, title="Minecraft 26.4 快照 9 [AI翻译]",
                               typeid=4, color="#3C9D40", bold=True),
            mcbbs_models.ForumThread(tid=6336, title="Minecraft Java版 26.3 [AI翻译]",
                               typeid=4, color="#EE1B2E", bold=True),
            # 基岩版资讯（typeid 20）
            mcbbs_models.ForumThread(tid=6812, title="Minecraft 预览版 26.70.26 更新日志 [AI翻译]",
                               typeid=20, color="#3C9D40", bold=True),
            mcbbs_models.ForumThread(tid=6737, title="Minecraft: 基岩版 26.62 热修复更新日志 [AI翻译]",
                               typeid=20, color="#EE1B2E", bold=True),
        ]
        poster_obj = self._poster(rows)

        stats = poster_obj.reconcile_bold(path)

        assert stats["groups"] == 4
        assert poster_obj.session.posts == []

    def test_falls_back_to_sibling_colour(self, tmp_path):
        """最新那篇还没上过色、本地也没记录时，用同组其它帖的颜色。"""
        path = _write_records(tmp_path, {})
        poster_obj = self._poster(self._rows())

        poster_obj.reconcile_bold(path)

        first = poster_obj.session.posts[0][1]["data"]
        assert (first["moderate[]"], first["highlight_color"]) == ("6808", "4")

    def test_dry_run_only_lists_actions(self, tmp_path, monkeypatch):
        logged = []
        monkeypatch.setattr(
            mcbbs_highlight, "log_info",
            lambda message, *args, **kwargs: logged.append(message % args if args else message),
        )
        path = _write_records(tmp_path, {})
        poster_obj = self._poster(self._rows())

        stats = poster_obj.reconcile_bold(path, dry_run=True)

        assert poster_obj.session.posts == []
        assert stats["bolded"] == 0
        assert stats["unbolded"] == 0
        assert _read_records(path) == {}
        # 只看「没发请求」不够：预演要真的把动作列出来，「先 --dry-run 看清单」才不是空话
        actions = [line for line in logged if "[Dry Run]" in line and " | " in line]
        assert any("加粗 | tid=6808" in line for line in actions), actions
        assert any("取消加粗 | tid=6773" in line for line in actions), actions

    def test_unknown_version_line_is_skipped(self, tmp_path):
        path = _write_records(tmp_path, {})
        poster_obj = self._poster([
            mcbbs_models.ForumThread(tid=6900, title="随便一个帖子", typeid=4, bold=True),
        ])

        stats = poster_obj.reconcile_bold(path)

        assert stats["groups"] == 0
        assert poster_obj.session.posts == []

    def test_unconfigured_version_line_is_ignored(self, tmp_path):
        """bold_types 收窄到只要正式版时，测试版那条线不该被加粗或取消加粗。"""
        path = _write_records(tmp_path, {})
        poster_obj = self._poster(self._rows())
        poster_obj.highlight["bold_types"] = ["java_release", "bedrock_release"]

        stats = poster_obj.reconcile_bold(path)

        assert stats["groups"] == 2
        assert stats["bolded"] == 0, "快照/预览这两篇不在 bold_types 里，不该被补加粗"
        assert stats["unbolded"] == 0, "测试版线的旧帖也不该被我们的收敛顺手动到"
        assert poster_obj.session.posts == []


class TestConvergeBoldCore:
    """`_converge_bold`：一次算完再动手，最新那篇失败别连累整组。"""

    def _poster(self):
        poster_obj = _make_poster(SweepSession())
        poster_obj.sortid_map = {"java_snapshot": 4, "java_release": 4,
                                 "bedrock_beta": 20, "bedrock_release": 20,
                                 "normal": 16}
        return poster_obj

    def _rows(self, *rows):
        return [mcbbs_models.ForumThread(tid=tid, title=title, typeid=typeid, color=color, bold=bold)
                for tid, title, typeid, color, bold in rows]

    def test_older_version_never_wins(self, tmp_path):
        """较旧的那篇后处理时不能把自己当赢家：只按 tid 最大的那篇算。"""
        poster_obj = self._poster()
        rows = self._rows(
            (6900, "Minecraft 26.4 快照 8 [AI翻译]", 4, "#3C9D40", True),
            (7000, "Minecraft 26.4 快照 9 [AI翻译]", 4, "#3C9D40", False),
        )

        stats = poster_obj._converge_bold({}, rows)

        assert (stats["bolded"], stats["unbolded"]) == (1, 1)
        posted = [(call[1]["data"]["moderate[]"], call[1]["data"]["highlight_style[1]"])
                  for call in poster_obj.session.posts]
        assert posted == [("7000", "1"), ("6900", "0")]

    def test_older_bold_kept_when_newest_not_bold_and_allow_bold_false(self, tmp_path):
        """allow_bold=False（补高亮流程用）：最新那篇没加粗就什么都不动。"""
        poster_obj = self._poster()
        rows = self._rows(
            (6900, "Minecraft 26.4 快照 8 [AI翻译]", 4, "#3C9D40", True),
            (7000, "Minecraft 26.4 快照 9 [AI翻译]", 4, "#3C9D40", False),
        )

        stats = poster_obj._converge_bold({}, rows, allow_bold=False)

        assert (stats["bolded"], stats["unbolded"]) == (0, 0)
        assert poster_obj.session.posts == []

    def test_bold_failure_leaves_older_alone(self, tmp_path):
        """最新那篇加粗失败时不要取消旧帖，否则整条版本线一个都不加粗。"""
        poster_obj = self._poster()
        poster_obj.session = SweepSession(highlight_responses=[
            FakeResponse(FAIL_RESPONSE), FakeResponse(OK_RESPONSE)])
        rows = self._rows(
            (6900, "Minecraft 26.4 快照 8 [AI翻译]", 4, "#3C9D40", True),
            (7000, "Minecraft 26.4 快照 9 [AI翻译]", 4, "#3C9D40", False),
        )

        stats = poster_obj._converge_bold({}, rows)

        assert stats["failed"] == 1
        assert stats["unbolded"] == 0
        assert len(poster_obj.session.posts) == 1

    def test_unbold_without_known_colour_is_skipped(self, tmp_path):
        """认不出颜色就别动它：换成配置里的兜底色等于顺手改了人家的颜色。"""
        poster_obj = self._poster()
        rows = self._rows(
            (6900, "Minecraft 26.4 快照 8 [AI翻译]", 4, "", True),
            (7000, "Minecraft 26.4 快照 9 [AI翻译]", 4, "#3C9D40", True),
        )

        stats = poster_obj._converge_bold({}, rows)

        assert stats["unbolded"] == 0
        assert stats["skipped"] == 1
        assert poster_obj.session.posts == []

    def test_failed_action_does_not_rewrite_record_colour(self, tmp_path):
        """操作失败时记录里的颜色保持原样，别让人以为站上已经改了。"""
        poster_obj = self._poster()
        poster_obj.session = SweepSession(highlight_responses=[FakeResponse(FAIL_RESPONSE)])
        records = {"news_old": _record(tid=6900, color="#3C9D40", bold=True, typeid=4)}
        rows = self._rows(
            (6900, "Minecraft 26.4 快照 8 [AI翻译]", 4, "#3C9D40", True),
            (7000, "Minecraft 26.4 快照 9 [AI翻译]", 4, "#3C9D40", True),
        )

        poster_obj._converge_bold(records, rows)

        assert records["news_old"]["color"] == "#3C9D40"
        assert records["news_old"]["bold"] is True

    def test_prerelease_title_counts_as_preview(self, tmp_path):
        poster_obj = self._poster()
        rows = self._rows(
            (6900, "Minecraft 26.3 prerelease [AI翻译]", 4, "#3C9D40", True),
            (7000, "Minecraft Java版 26.3 [AI翻译]", 4, "#EE1B2E", True),
        )

        stats = poster_obj._converge_bold({}, rows, dry_run=True)

        # 两条不同的版本线，各自一篇加粗，不该有任何动作
        assert stats["groups"] == 2
        assert stats["bolded"] == 0 and stats["unbolded"] == 0


class TestSweepGuards:
    def test_disabled_highlight_does_nothing(self, tmp_path, monkeypatch):
        """mcbbs.highlight.enabled=false 时不该再登录动论坛。"""
        def no_probe(*_args, **_kwargs):
            raise AssertionError("关掉高亮就不该探测")

        monkeypatch.setattr(mcbbs_highlight, "probe_thread", no_probe)
        path = _write_records(tmp_path, {"news_x": _record(tid=6816)})
        poster_obj = _make_poster(SweepSession())
        poster_obj.highlight["enabled"] = False

        stats = poster_obj.process_pending_highlights(path)

        assert stats["pending"] == 0
        assert poster_obj.session.posts == []

    def test_invalid_colour_retires_without_submitting(self, tmp_path, monkeypatch):
        """色值不在色板里：登录提交也一定被拒，直接判放弃，别消耗重试次数。"""
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        path = _write_records(tmp_path, {
            "news_x": _record(tid=6816, color="#123456"),
        })
        poster_obj = _make_poster(SweepSession())

        stats = poster_obj.process_pending_highlights(path)

        assert stats["gave_up"] == 1
        assert poster_obj.session.posts == []
        assert "色板" in _read_records(path)["news_x"]["last_error"]

    def test_only_processes_the_given_stem(self, tmp_path, monkeypatch):
        """单篇验证不能把别的 pending 一起提交。"""
        monkeypatch.setattr(mcbbs_highlight, "probe_thread", _visible)
        path = _write_records(tmp_path, {
            "news_a": _record(tid=7000, url=f"{BASE}/thread-7000-1-1.html"),
            "news_b": _record(tid=7001, url=f"{BASE}/thread-7001-1-1.html"),
        })
        poster_obj = _make_poster(SweepSession())

        stats = poster_obj.process_pending_highlights(path, only="news_a")

        assert stats["pending"] == 1
        assert [call[1]["data"]["moderate[]"] for call in poster_obj.session.posts] == ["7000"]
        records = _read_records(path)
        assert records["news_a"]["state"] == "done"
        assert records["news_b"]["state"] == "pending"
    """版块列表是唯一能看到高亮样式的地方：标题链接上的内联 style。"""

    def _row(self, tid, title, typeid=4, type_name="Java版资讯", style=""):
        style_attr = f' style="{style}"' if style else ""
        return (
            f'<tbody id="normalthread_{tid}"><tr><th class="new">'
            f'<em>[<a href="forum.php?mod=forumdisplay&amp;fid=45&amp;filter=typeid'
            f'&amp;typeid={typeid}">{type_name}</a>]</em> '
            f'<a href="thread-{tid}-1-1.html"{style_attr} class="s xst">{title}</a>'
            f"</th><td class=\"num\"><a href=\"thread-{tid}-1-1.html\">3</a></td></tr></tbody>"
        )

    def test_reads_colour_and_bold_from_inline_style(self):
        html = self._row(6773, "Minecraft 26.4 快照 8 [AI翻译]",
                         style="font-weight: bold;color: #3C9D40;")
        row = mcbbs_forum._parse_forum_threads(html)[0]
        assert (row.tid, row.typeid, row.color, row.bold) == (6773, 4, "#3C9D40", True)
        assert row.type_name == "Java版资讯"
        assert row.title == "Minecraft 26.4 快照 8 [AI翻译]"

    def test_plain_thread_has_no_highlight(self):
        row = mcbbs_forum._parse_forum_threads(self._row(6800, "普通帖子"))[0]
        assert (row.color, row.bold) == ("", False)

    def test_coloured_but_not_bold(self):
        html = self._row(6801, "只有颜色", style="color: #EC1282;")
        row = mcbbs_forum._parse_forum_threads(html)[0]
        assert row.color == "#EC1282"
        assert row.bold is False

    def test_other_category_typeid(self):
        html = self._row(6737, "Minecraft: 基岩版 26.62 热修复更新日志 [AI翻译]",
                         typeid=20, type_name="基岩版资讯",
                         style="font-weight: bold;color: #EE1B2E;")
        row = mcbbs_forum._parse_forum_threads(html)[0]
        assert (row.typeid, row.color, row.bold) == (20, "#EE1B2E", True)

    def test_reads_rows_from_later_pages(self):
        """翻到第 2 页时标题链接变成 thread-6720-1-2.html，只认 -1-1 会把整页读空。"""
        html = (
            '<tbody id="normalthread_6720"><tr><th class="new">'
            '<em>[<a href="forum.php?mod=forumdisplay&amp;fid=45&amp;filter=typeid'
            '&amp;typeid=16">块讯</a>]</em> '
            '<a href="thread-6720-1-2.html" style="color: #EC1282;" class="s xst">旧帖</a>'
            "</th></tr></tbody>"
        )
        row = mcbbs_forum._parse_forum_threads(html)[0]
        assert (row.tid, row.typeid, row.color, row.bold) == (6720, 16, "#EC1282", False)

    def test_reads_posted_date_from_first_by_cell(self):
        """发帖日期在第一列；近期写成 title 属性，早一些的直接是文本。"""
        html = (
            '<tbody id="normalthread_6816"><tr><th class="new">'
            '<em>[<a href="forum.php?mod=forumdisplay&amp;fid=45&amp;filter=typeid'
            '&amp;typeid=16">块讯</a>]</em> '
            '<a href="thread-6816-1-1.html" class="s xst">新帖</a></th>'
            '<td class="by"><cite><a href="space-uid-182761.html">newspaper</a></cite>'
            '<em><span><span title="2026-11-18">昨天 19:09</span></span></em></td>'
            '<td class="by"><cite><a href="space-username-x.html">某人</a></cite>'
            '<em><span>2026-11-19</span></em></td></tr></tbody>'
        )
        assert mcbbs_forum._parse_forum_threads(html)[0].posted == "2026-11-18"

    def test_posted_date_without_padding(self):
        html = (
            '<tbody id="normalthread_6720"><tr><th class="new">'
            '<a href="thread-6720-1-2.html" class="s xst">旧帖</a></th>'
            '<td class="by"><em><span>2026-11-4</span></em></td></tr></tbody>'
        )
        assert mcbbs_forum._parse_forum_threads(html)[0].posted == "2026-11-04"

    def test_date_not_taken_from_reply_cell(self):
        """第一个 by 单元格没有日期时，不能跨到第二个（最后回复）单元格去拿。"""
        html = (
            '<tbody id="normalthread_6720"><tr><th class="new">'
            '<a href="thread-6720-1-2.html" class="s xst">被顶起来的老帖</a></th>'
            '<td class="by"><cite><a href="space-uid-1.html">newspaper</a></cite></td>'
            '<td class="by"><em><span>2026-11-19</span></em></td></tr></tbody>'
        )
        assert mcbbs_forum._parse_forum_threads(html)[0].posted == ""

    def test_unknown_markup_returns_empty(self):
        assert mcbbs_forum._parse_forum_threads("<html>no rows</html>") == []


class TestMainWiring:
    def _config(self, tmp_path, enabled=True):
        return {
            "output": {"save_dir": str(tmp_path)},
            "mcbbs": {"enabled": enabled},
            "retry": {"backfill_unposted": True},
        }

    def test_pending_highlights_detected(self, tmp_path):
        config = self._config(tmp_path)
        assert main._has_pending_mcbbs_highlights(config) is False

        _write_records(tmp_path, {"news_x": _record()})
        assert main._has_pending_mcbbs_highlights(config) is True

        _write_records(tmp_path, {"news_x": _record(state="done")})
        assert main._has_pending_mcbbs_highlights(config) is False

    def test_disabled_mcbbs_skips_highlights(self, tmp_path):
        _write_records(tmp_path, {"news_x": _record()})
        assert main._has_pending_mcbbs_highlights(self._config(tmp_path, enabled=False)) is False

    def test_post_only_sweeps_without_posting(self, tmp_path, monkeypatch):
        class RecordingPoster:
            instances = []

            def __init__(self, config):
                self.swept = []
                self.logged_in = 0
                self.posted = []
                RecordingPoster.instances.append(self)

            def process_pending_highlights(self, records_path):
                self.swept.append(records_path)
                return {"pending": 1, "highlighted": 1}

            def login(self):
                self.logged_in += 1
                return True

            def post_news_file(self, stem, *args, **kwargs):
                self.posted.append(stem)
                return "https://example.invalid/x"

        monkeypatch.setattr(mcbbs, "MCBBSPoster", RecordingPoster)
        monkeypatch.setattr(mcbbs, "load_poster_config",
                            lambda path=None: {"base_url": BASE, "forum_fid": 45})
        _write_records(tmp_path, {"news_x": _record()})

        result = main.run_post_only(self._config(tmp_path))

        assert result == {"success": 0, "failed": 0, "urls": []}
        assert RecordingPoster.instances[-1].swept == [
            main.thread_records_path(str(tmp_path))
        ]
        assert RecordingPoster.instances[-1].posted == []
        assert RecordingPoster.instances[-1].logged_in == 0

    def test_run_post_sweeps_even_without_new_articles(self, tmp_path, monkeypatch):
        class RecordingPoster:
            instances = []

            def __init__(self, config):
                self.swept = []
                self.posted = []
                RecordingPoster.instances.append(self)

            def process_pending_highlights(self, records_path):
                self.swept.append(records_path)
                return {"pending": 1, "highlighted": 1}

            def login(self):
                return True

            def post_news_file(self, stem, *args, **kwargs):
                self.posted.append(stem)
                return "https://example.invalid/x"

        monkeypatch.setattr(mcbbs, "MCBBSPoster", RecordingPoster)
        monkeypatch.setattr(mcbbs, "load_poster_config",
                            lambda path=None: {"base_url": BASE, "forum_fid": 45})
        _write_records(tmp_path, {"news_x": _record()})

        result = main.run_post([], self._config(tmp_path))

        assert result == {"success": 0, "failed": 0, "urls": []}
        assert RecordingPoster.instances[-1].swept
        assert RecordingPoster.instances[-1].posted == []
