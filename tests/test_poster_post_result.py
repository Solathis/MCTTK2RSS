"""test_poster_post_result.py — 发帖响应里的帖子 ID 与审核标记"""
import json

import pytest
import requests

import mcttk.publish.mcbbs.poster as mcbbs_poster
from mcttk.publish.mcbbs.config import LOGIN_TIMEOUT
from mcttk.publish.mcbbs.models import MyThread, PostResult, PostResultUnknown
from mcttk.publish.mcbbs.poster import MCBBSPoster
from mcttk.publish.mcbbs.posting import build_thread_title

BASE = "https://www.mcbbs.co"
FORMHASH = "abc12345"


class FakeResponse:
    def __init__(self, text="", status_code=200, url="", headers=None):
        self.text = text
        self.status_code = status_code
        self.url = url
        self.headers = headers or {}
        self.content = b""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class ScriptedSession:
    """按 URL 片段匹配预设响应的假会话；每条预设只消费一次。"""

    def __init__(self, routes):
        self.routes = list(routes)
        self.headers = {}
        self.calls = []

    def _answer(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        for index, (route_method, part, _response) in enumerate(self.routes):
            if route_method == method and part in url:
                return self.routes.pop(index)[2]
        raise AssertionError(f"未预设的请求: {method} {url}")

    def get(self, url, **kwargs):
        return self._answer("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._answer("POST", url, kwargs)


def _newthread_page() -> str:
    return (
        f'<input type="hidden" name="formhash" value="{FORMHASH}">'
        "<script>discuz_uid = '182761';</script>"
    )


def _make_poster(response) -> MCBBSPoster:
    session = ScriptedSession([
        ("GET", "action=newthread", FakeResponse(_newthread_page())),
        ("POST", "topicsubmit=yes", response),
    ])
    poster_obj = MCBBSPoster({
        "base_url": BASE, "forum_fid": 45, "username": "newspaper", "password": "secret",
    })
    poster_obj.session = session
    poster_obj.formhash = FORMHASH
    poster_obj.fetch_my_threads = lambda pages=2: []
    return poster_obj


def _my_threads(*responses):
    """按调用顺序返回「我的帖子」列表；最后一次结果重复用于后续回查。"""
    answers = list(responses)

    def fetch(pages=2):
        if len(answers) > 1:
            return answers.pop(0)
        return answers[0]

    return fetch


def _post(response):
    return _make_poster(response).post_thread("标题", "正文")


class TestTidExtraction:
    def test_static_url_redirect(self):
        response = FakeResponse(
            "<script type=\"text/javascript\">window.location.href='thread-6816-1-1.html';</script>"
        )
        result = _post(response)
        assert result.tid == 6816
        assert result.url == f"{BASE}/thread-6816-1-1.html"
        assert result.needs_audit is False

    def test_escaped_redirect_inside_dialog(self):
        """弹窗脚本里的引号是转义的，旧正则因此永远匹配不到帖子 ID。"""
        html = (
            "<script>showDialog('提示', 'right', null, function () { "
            "window.location.href =\\'thread-7000-1-1.html\\'; });</script>"
        )
        assert _post(FakeResponse(html)).tid == 7000

    def test_query_redirect_with_html_entities(self):
        html = (
            "<script>setTimeout(\"window.location.href ="
            "'forum.php?mod=viewthread&amp;tid=7100&extra=page%3D1';\", 3000);</script>"
        )
        result = _post(FakeResponse(html))
        assert result.tid == 7100
        assert result.url == f"{BASE}/thread-7100-1-1.html"

    def test_location_header_only(self):
        response = FakeResponse("", headers={"Location": "forum.php?mod=viewthread&tid=7200"})
        assert _post(response).tid == 7200

    def test_post_url_alone_is_not_mistaken_for_tid(self):
        """响应里没有任何跳转时不能把发帖地址里的参数当成帖子 ID。"""
        html = "<html><body>发帖成功</body></html>"
        with pytest.raises(PostResultUnknown, match="发帖结果不明"):
            _post(FakeResponse(html, url=f"{BASE}/forum.php?mod=post&action=newthread&fid=45"))


class TestUnknownResultLookup:
    def test_unknown_response_resolves_only_a_new_thread(self):
        poster_obj = _make_poster(FakeResponse("<html><body>发帖成功</body></html>"))
        poster_obj.fetch_my_threads = _my_threads(
            [],
            [MyThread(9000, "标题")],
        )

        result = poster_obj.post_thread("标题", "正文")

        assert result.tid == 9000
        assert result.url == f"{BASE}/thread-9000-1-1.html"
        assert result.tid_source == "我的帖子回查"

    def test_existing_same_title_thread_is_not_claimed(self):
        """提交前就存在的唯一同标题旧帖，不能当成这次发帖的结果。"""
        poster_obj = _make_poster(FakeResponse("<html><body>发帖成功</body></html>"))
        poster_obj.fetch_my_threads = _my_threads(
            [MyThread(100, "标题")],
            [MyThread(100, "标题")],
        )

        with pytest.raises(PostResultUnknown):
            poster_obj.post_thread("标题", "正文")

    def test_existing_thread_does_not_hide_a_genuinely_new_one(self):
        poster_obj = _make_poster(FakeResponse("<html><body>发帖成功</body></html>"))
        poster_obj.fetch_my_threads = _my_threads(
            [MyThread(100, "标题")],
            [MyThread(100, "标题"), MyThread(9000, "标题")],
        )

        result = poster_obj.post_thread("标题", "正文")

        assert result.tid == 9000

    def test_timeout_resolves_only_a_new_thread(self):
        class TimeoutSession(ScriptedSession):
            def post(self, url, **kwargs):
                self.calls.append(("POST", url, kwargs))
                raise requests.Timeout("read timed out")

        session = TimeoutSession([("GET", "action=newthread", FakeResponse(_newthread_page()))])
        poster_obj = MCBBSPoster({
            "base_url": BASE, "forum_fid": 45, "username": "newspaper", "password": "secret",
        })
        poster_obj.session = session
        poster_obj.formhash = FORMHASH
        poster_obj.fetch_my_threads = _my_threads(
            [],
            [MyThread(9001, "标题")],
        )

        result = poster_obj.post_thread("标题", "正文")

        assert result.tid == 9001

    def test_unknown_result_is_persisted_before_reraising(self, tmp_path):
        txt_path = tmp_path / "news_x.txt"
        txt_path.write_text("正文", encoding="utf-8")
        json_path = tmp_path / "news_x.json"
        json_path.write_text(json.dumps({"title": "Minecraft 26.4 快照 9"}), encoding="utf-8")
        poster_obj = _make_poster(FakeResponse("<html><body>发帖成功</body></html>"))

        with pytest.raises(PostResultUnknown):
            poster_obj.post_news_file(
                "news_x", str(txt_path), str(json_path), str(tmp_path),
                no_image=True, attach_json=False,
            )

        record = json.loads((tmp_path / ".mcbbs_posts.json").read_text(encoding="utf-8"))["news_x"]
        assert record["state"] == "unknown"
        assert record["tid"] is None
        assert "发帖结果不明" in record["last_error"]
        assert record["existing_tids"] == []

    def test_old_thread_stays_unknown_and_snapshot_is_kept(self, tmp_path):
        """只有提交前就有的同标题旧帖时，本轮不能认领，快照要落盘供下一轮比对。"""
        txt_path = tmp_path / "news_x.txt"
        txt_path.write_text("正文", encoding="utf-8")
        json_path = tmp_path / "news_x.json"
        json_path.write_text(json.dumps({"title": "Minecraft 26.4 快照 9"}), encoding="utf-8")
        title = build_thread_title(json.loads(json_path.read_text(encoding="utf-8")))
        poster_obj = _make_poster(FakeResponse("<html><body>发帖成功</body></html>"))
        poster_obj.fetch_my_threads = _my_threads(
            [MyThread(100, title)],
            [MyThread(100, title)],
        )

        with pytest.raises(PostResultUnknown):
            poster_obj.post_news_file(
                "news_x", str(txt_path), str(json_path), str(tmp_path),
                no_image=True, attach_json=False,
            )

        record = json.loads((tmp_path / ".mcbbs_posts.json").read_text(encoding="utf-8"))["news_x"]
        assert record["state"] == "unknown"
        assert record["existing_tids"] == [100]


class TestPostRequestTimeouts:
    def test_newthread_get_and_submit_post_have_timeout(self):
        poster_obj = _make_poster(
            FakeResponse("<script>window.location.href ='thread-7400-1-1.html';</script>")
        )

        poster_obj.post_thread("标题", "正文")

        assert len(poster_obj.session.calls) == 2
        assert all(call[2].get("timeout") == LOGIN_TIMEOUT for call in poster_obj.session.calls)

    def test_upload_prepare_get_has_timeout(self, tmp_path):
        image = tmp_path / "a.png"
        image.write_bytes(b"data")
        page = FakeResponse('<script>"hash":"abc123","uid":"1"</script>')
        session = ScriptedSession([
            ("GET", "action=newthread", page),
            ("POST", "swfupload", FakeResponse("123")),
        ])
        poster_obj = MCBBSPoster({
            "base_url": BASE, "forum_fid": 45, "username": "newspaper", "password": "secret",
        })
        poster_obj.session = session

        assert poster_obj.upload_image(str(image)) == "123"
        assert all(call[2].get("timeout") == LOGIN_TIMEOUT for call in session.calls)


class TestAuditDetection:
    def test_audit_without_tid(self):
        html = (
            '<div id="messagetext" class="alert_info">'
            "<p>新主题需要审核，您的帖子通过审核后才能显示</p></div>"
        )
        result = _post(FakeResponse(html))
        assert result.tid is None
        assert result.needs_audit is True
        assert result.url == "(需审核)"

    def test_audit_keeps_tid_when_redirect_present(self):
        html = (
            "<script>window.location.href ='thread-7300-1-1.html';</script>"
            "<p>新主题需要审核，您的帖子通过审核后才能显示</p>"
        )
        result = _post(FakeResponse(html))
        assert result.tid == 7300
        assert result.needs_audit is True


class TestFailurePaths:
    def test_error_page_raises_with_message(self):
        html = (
            '<div id="messagetext" class="alert_error">'
            "<p>抱歉，您两次发表间隔少于 15 秒</p></div>"
        )
        with pytest.raises(RuntimeError, match="两次发表间隔"):
            _post(FakeResponse(html))


class TestPostNewsFile:
    def test_returns_url_string(self, tmp_path):
        """对外契约不变：post_news_file 仍然返回字符串地址。"""
        txt_path = tmp_path / "news_x.txt"
        txt_path.write_text("正文", encoding="utf-8")
        json_path = tmp_path / "news_x.json"
        json_path.write_text(json.dumps({"title": "Minecraft 26.4 快照 9"}), encoding="utf-8")

        poster_obj = _make_poster(
            FakeResponse("<script>window.location.href ='thread-7400-1-1.html';</script>")
        )
        url = poster_obj.post_news_file(
            "news_x", str(txt_path), str(json_path), str(tmp_path),
            no_image=True, attach_json=False,
        )
        assert url == f"{BASE}/thread-7400-1-1.html"
        identity = json.loads((tmp_path / ".mcbbs_posts.json").read_text(encoding="utf-8"))
        assert identity["news_x"]["tid"] == 7400
        assert identity["news_x"]["url"] == url
        assert identity["news_x"]["identity_confirmed"] is True

    def test_attach_json_false_config_skips_attachment(self, tmp_path):
        txt_path = tmp_path / "news_x.txt"
        txt_path.write_text("正文", encoding="utf-8")
        json_path = tmp_path / "news_x.json"
        json_path.write_text(json.dumps({"title": "Minecraft 26.4 快照 9"}), encoding="utf-8")
        poster_obj = MCBBSPoster({
            "base_url": BASE, "forum_fid": 45, "username": "newspaper",
            "password": "secret", "attach_json": False,
        })
        calls = []
        poster_obj.upload_file = lambda *a, **k: calls.append((a, k))
        poster_obj.post_thread = lambda *a, **k: PostResult(
            f"{BASE}/thread-7400-1-1.html", 7400, False,
        )
        poster_obj._register_highlight = lambda *a, **k: None

        poster_obj.post_news_file(
            "news_x", str(txt_path), str(json_path), str(tmp_path),
            no_image=True, attach_json=True,
        )

        assert calls == []

    def test_http_500_after_submit_is_persisted_as_unknown(self, tmp_path):
        """服务器可能已建帖后才返回 5xx：按结果不明记账，不能让下一轮直接重发。"""
        txt_path = tmp_path / "news_x.txt"
        txt_path.write_text("正文", encoding="utf-8")
        json_path = tmp_path / "news_x.json"
        json_path.write_text(json.dumps({"title": "Minecraft 26.4 快照 9"}), encoding="utf-8")
        poster_obj = _make_poster(FakeResponse("server error", status_code=500))

        with pytest.raises(PostResultUnknown):
            poster_obj.post_news_file(
                "news_x", str(txt_path), str(json_path), str(tmp_path),
                no_image=True, attach_json=False,
            )

        record = json.loads((tmp_path / ".mcbbs_posts.json").read_text(encoding="utf-8"))["news_x"]
        assert record["state"] == "unknown"
        assert "HTTP 500" in record["last_error"]
        posts = [call for call in poster_obj.session.calls if call[0] == "POST"]
        assert len(posts) == 1

    def test_http_4xx_is_still_a_plain_failure(self, tmp_path):
        """明确的认证/拒绝响应不能被当成结果不明。"""
        txt_path = tmp_path / "news_x.txt"
        txt_path.write_text("正文", encoding="utf-8")
        json_path = tmp_path / "news_x.json"
        json_path.write_text(json.dumps({"title": "Minecraft 26.4 快照 9"}), encoding="utf-8")
        poster_obj = _make_poster(FakeResponse("forbidden", status_code=403))

        with pytest.raises(requests.HTTPError):
            poster_obj.post_news_file(
                "news_x", str(txt_path), str(json_path), str(tmp_path),
                no_image=True, attach_json=False,
            )

        assert not (tmp_path / ".mcbbs_posts.json").exists()

    def test_intent_is_persisted_before_post(self, tmp_path):
        txt_path = tmp_path / "news_x.txt"
        txt_path.write_text("正文", encoding="utf-8")
        json_path = tmp_path / "news_x.json"
        json_path.write_text(json.dumps({"title": "Minecraft 26.4 快照 9"}), encoding="utf-8")
        poster_obj = _make_poster(
            FakeResponse("<script>window.location.href ='thread-7400-1-1.html';</script>")
        )
        captured = {}
        original_post = poster_obj.session.post

        def checking_post(url, **kwargs):
            if "topicsubmit=yes" in url:
                record = json.loads(
                    (tmp_path / ".mcbbs_posts.json").read_text(encoding="utf-8")
                )["news_x"]
                captured.update(record)
            return original_post(url, **kwargs)

        poster_obj.session.post = checking_post

        poster_obj.post_news_file(
            "news_x", str(txt_path), str(json_path), str(tmp_path),
            no_image=True, attach_json=False,
        )

        assert captured["state"] == "unknown"
        assert captured["username"] == "newspaper"
        assert captured["forum_fid"] == 45

    def test_intent_write_failure_prevents_post(self, tmp_path, monkeypatch):
        txt_path = tmp_path / "news_x.txt"
        txt_path.write_text("正文", encoding="utf-8")
        json_path = tmp_path / "news_x.json"
        json_path.write_text(json.dumps({"title": "Minecraft 26.4 快照 9"}), encoding="utf-8")
        poster_obj = _make_poster(
            FakeResponse("<script>window.location.href ='thread-7400-1-1.html';</script>")
        )
        monkeypatch.setattr(mcbbs_poster, "record_unknown_post_identity", lambda *a, **k: False)

        with pytest.raises(RuntimeError, match="无法持久化发帖意图"):
            poster_obj.post_news_file(
                "news_x", str(txt_path), str(json_path), str(tmp_path),
                no_image=True, attach_json=False,
            )

        assert all(call[0] != "POST" for call in poster_obj.session.calls)
        assert not (tmp_path / ".mcbbs_posts.json").exists()


class TestBuildThreadTitle:
    def test_whitespace_translation_falls_back_to_source_title(self):
        assert build_thread_title({
            "translated_title": "   ", "title": "Source",
        }) == "Source [AI翻译]"

    def test_translation_wins_over_source_title(self):
        assert build_thread_title({
            "translated_title": "译文", "title": "Source",
        }) == "译文 [AI翻译]"

    def test_empty_titles_return_empty(self):
        assert build_thread_title({"translated_title": " ", "title": " "}) == ""
