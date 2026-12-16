"""test_bili_poster.py — B站专栏发帖模块

全部用假会话，不联网、不真投稿；断言行为（请求了什么、返回了什么），
不断言实现细节（不检查内部变量名或日志措辞的精确文本）。
"""
import json
import time

import pytest
import requests

from mcttk.publish.bili import poster as bili_poster
from mcttk.publish.bili.poster import (
    BilibiliPoster,
    BiliError,
    _assert_public_url,
    _sniff_image,
    _truncate_title,
    load_bili_config,
    load_cookies,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 64


@pytest.fixture(autouse=True)
def stub_dns(monkeypatch):
    """域名解析不打真 DNS（CI 无网，真解析必红）。

    默认把一个公网地址还回去；要测内网/解析失败，用例自己再 monkeypatch 一次。
    """
    monkeypatch.setattr(bili_poster, "_resolve_host_ips", lambda host: {"93.184.216.34"})


# ── 测试替身 ─────────────────────────────────────────

class FakeResponse:
    def __init__(self, payload=None, status=200, raw_text=None, content=b""):
        self.status_code = status
        self._payload = payload
        self._raw_text = raw_text
        self.content = content
        self.closed = False

    @property
    def text(self):
        if self._raw_text is not None:
            return self._raw_text
        return json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def iter_content(self, chunk_size=1024, decode_unicode=False):
        """按块吐出 body，模拟 requests 的流式读。"""
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, *responses):
        self.queue = list(responses)
        self.calls = []
        self.headers = {}
        self.cookies = {}
        self.proxies = {}

    def _record(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        if not self.queue:
            raise AssertionError(f"没料到还会请求 {method} {url}")
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item  # 用例可以用它模拟传输异常（超时、连接被重置）
        return item

    def get(self, url, **kwargs):
        return self._record("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._record("POST", url, kwargs)

    def urls(self, method):
        return [call[1] for call in self.calls if call[0] == method]


class TestRendererNormalization:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [("OPUS", "opus"), (" opus ", "opus"), ("html", "html"), ("weird", "html"), (None, "html")],
    )
    def test_poster_uses_shared_renderer_normalization(self, value, expected):
        poster = BilibiliPoster({"renderer": value, "cookie_file": ""}, session=FakeSession())
        assert poster.renderer == expected


@pytest.fixture
def cookies(monkeypatch):
    monkeypatch.setenv("BILI_SESSDATA", "sess-data")
    monkeypatch.setenv("BILI_JCT", "csrf-token")
    return {"SESSDATA": "sess-data", "bili_jct": "csrf-token"}


def make_poster(session, **overrides):
    config = {"cookie_file": "", "submit": "draft"}
    config.update(overrides)
    return BilibiliPoster(config, {"verify_ssl": True, "timeout": 5}, session=session)


def ok(payload=None):
    return FakeResponse({"code": 0, "message": "0", "ttl": 1, "data": payload or {}})


def err(code, message="失败"):
    return FakeResponse({"code": code, "message": message, "ttl": 1})


DRAFT_OK = ok({"aid": 74916})
SUBMIT_OK = ok({"aid": 39633826, "state": 0})


# ── cookie 与配置 ────────────────────────────────────

class TestCookies:
    def test_env_overrides_cookie_file(self, tmp_path, monkeypatch):
        cookie_file = tmp_path / "cookies.json"
        cookie_file.write_text(json.dumps({"SESSDATA": "from-file", "bili_jct": "file-csrf"}), encoding="utf-8")
        monkeypatch.setenv("BILI_SESSDATA", "from-env")

        loaded = load_cookies({"cookie_file": str(cookie_file)})

        assert loaded["SESSDATA"] == "from-env"
        assert loaded["bili_jct"] == "file-csrf"

    def test_missing_file_only_env(self, tmp_path, monkeypatch):
        monkeypatch.delenv("BILI_JCT", raising=False)
        monkeypatch.setenv("BILI_SESSDATA", "from-env")

        loaded = load_cookies({"cookie_file": str(tmp_path / "nope.json")})

        assert loaded == {"SESSDATA": "from-env"}

    def test_broken_file_does_not_raise(self, tmp_path):
        broken = tmp_path / "cookies.json"
        broken.write_text("{not json", encoding="utf-8")
        assert load_cookies({"cookie_file": str(broken)}) == {}

    def test_non_utf8_file_does_not_raise(self, tmp_path):
        broken = tmp_path / "cookies.json"
        broken.write_bytes(b"\xff")
        assert load_cookies({"cookie_file": str(broken)}) == {}

    def test_load_config_uses_defaults_when_missing(self, tmp_path):
        bili_cfg, http_cfg = load_bili_config(str(tmp_path / "config.json"))
        assert bili_cfg["submit"] == "draft"
        assert bili_cfg["enabled"] is False
        assert http_cfg == {}

    def test_load_config_merges_sections(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "bilibili": {"enabled": True, "category_id": 4},
            "http": {"timeout": 30},
        }), encoding="utf-8")

        bili_cfg, http_cfg = load_bili_config(str(path))

        assert bili_cfg["enabled"] is True
        assert bili_cfg["category_id"] == 4
        assert bili_cfg["max_inline_images"] == 20  # 默认值仍在
        assert http_cfg == {"timeout": 30}

    def test_load_config_tolerates_bom(self, tmp_path):
        """带 BOM 的 config.json 不能整段回落默认值（否则 bilibili 开关等于没配）。"""
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "bilibili": {"enabled": True, "category_id": 4},
            "http": {"timeout": 30},
        }), encoding="utf-8-sig")

        bili_cfg, http_cfg = load_bili_config(str(path))

        assert bili_cfg["enabled"] is True
        assert bili_cfg["category_id"] == 4
        assert http_cfg == {"timeout": 30}

    def test_verify_follows_ca_bundle(self):
        """与 scraper.py 同口径：配了 ca_bundle 就用它，别再拿 verify_ssl=True 去撞证书。"""
        poster = BilibiliPoster(
            {"cookie_file": ""},
            {"verify_ssl": True, "ca_bundle": "C:/certs/corp-ca.pem"},
            session=FakeSession(),
        )

        assert poster.verify == "C:/certs/corp-ca.pem"


# ── 登录 ─────────────────────────────────────────────

class TestCheckLogin:
    def test_missing_cookies(self, monkeypatch):
        monkeypatch.delenv("BILI_SESSDATA", raising=False)
        monkeypatch.delenv("BILI_JCT", raising=False)
        poster = make_poster(FakeSession())

        with pytest.raises(BiliError) as excinfo:
            poster.check_login()

        assert "SESSDATA" in str(excinfo.value)
        assert "bili_jct" in str(excinfo.value)

    def test_not_logged_in(self, cookies):
        session = FakeSession(ok({"isLogin": False}))
        with pytest.raises(BiliError):
            make_poster(session).check_login()

    def test_success_records_account(self, cookies):
        session = FakeSession(ok({"isLogin": True, "mid": 10000000, "uname": "tester"}))

        poster = make_poster(session)
        poster.check_login()

        assert poster.mid == 10000000
        assert poster.uname == "tester"
        assert session.urls("GET") == [bili_poster.NAV_URL]
        assert session.calls[0][2]["timeout"] == 5


# ── 草稿 ─────────────────────────────────────────────

class TestSaveDraft:
    def test_payload_fields(self, cookies):
        session = FakeSession(DRAFT_OK)
        poster = make_poster(session, tags=["Minecraft", "我的世界"], reprint=False, original=False)

        draft = poster.save_draft("标题", "<p>正文</p>", summary="摘要")

        assert draft["aid"] == 74916
        payload = session.calls[0][2]["data"]
        assert payload["csrf"] == "csrf-token"
        assert payload["title"] == "标题"
        assert payload["content"] == "<p>正文</p>"
        assert payload["summary"] == "摘要"
        assert payload["tags"] == "Minecraft,我的世界"
        assert payload["reprint"] == "0"
        assert payload["original"] == "0"
        assert payload["list_id"] == "0"
        # 分区只由 category 决定；tid 是卡片模板 id，不能把分区塞进去
        assert payload["category"] == "26"
        assert payload["tid"] == "1"
        assert payload["tid"] != payload["category"]

    def test_payload_uses_configured_template_id(self):
        session = FakeSession(DRAFT_OK)

        make_poster(session, template_id=7).save_draft("标题", "<p>正文</p>")

        assert session.calls[0][2]["data"]["tid"] == "7"

    def test_business_error_raises_with_code(self, cookies):
        session = FakeSession(err(-400, "参数错误"))
        with pytest.raises(BiliError) as excinfo:
            make_poster(session).save_draft("标题", "<p>x</p>")
        assert "-400" in str(excinfo.value)

    def test_missing_aid_raises(self, cookies):
        session = FakeSession(ok({}))
        with pytest.raises(BiliError):
            make_poster(session).save_draft("标题", "<p>x</p>")

    def test_category_fallback_on_no_permission(self, cookies):
        session = FakeSession(err(-17, "没有权限"), ok({"aid": 42}))

        draft = make_poster(session, category_id=99, candidate_categories=[4, 15]).save_draft("标题", "<p>x</p>")

        assert draft["category_id"] == 4
        assert len(session.calls) == 2
        assert session.calls[1][2]["data"]["category"] == "4"

    def test_other_error_does_not_fallback(self, cookies):
        session = FakeSession(err(-400, "参数错误"))
        with pytest.raises(BiliError):
            make_poster(session, category_id=99, candidate_categories=[4, 15]).save_draft("标题", "<p>x</p>")
        assert len(session.calls) == 1


# ── 投稿 ─────────────────────────────────────────────

class TestPublish:
    def test_draft_mode_does_not_submit(self, cookies):
        session = FakeSession(DRAFT_OK)

        result = make_poster(session).publish("标题", "<p>正文</p>")

        assert result["ok"] is True
        assert result["draft_aid"] == 74916
        assert result["url"] is None
        assert "aid=74916" in result["edit_url"]
        assert session.urls("POST") == [bili_poster.DRAFT_URL]

    def test_publish_pending_review(self, cookies):
        session = FakeSession(DRAFT_OK, ok({"aid": 39633826, "state": -2}))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is True
        assert result["pending_review"] is True
        assert result["state_desc"] == "待审核"
        assert result["cv_id"] == 39633826
        assert result["identity_confirmed"] is True
        # 待审核时 URL 打不开，不能当已发布给出
        assert result["url"] is None

    def test_publish_pending_review_without_cv_id_not_confirmed(self, cookies):
        """响应缺稿件编号时仍算投稿成功，但身份没被确认，不能作为群推送依据。"""
        session = FakeSession(DRAFT_OK, ok({"state": -2}))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is True
        assert result["pending_review"] is True
        assert result["cv_id"] is None
        assert result["identity_confirmed"] is False

    def test_publish_live(self, cookies):
        session = FakeSession(DRAFT_OK, SUBMIT_OK)

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is True
        assert result["pending_review"] is False
        assert result["identity_confirmed"] is True
        assert result["url"] == "https://www.bilibili.com/read/cv39633826"
        assert session.calls[1][2]["data"]["aid"] == "74916"

    def test_publish_rejected(self, cookies):
        session = FakeSession(DRAFT_OK, ok({"aid": 39633826, "state": -1}))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert "未通过" in result["error"]

    def test_submit_412_keeps_draft(self, cookies):
        session = FakeSession(
            DRAFT_OK,
            FakeResponse(raw_text="blocked", status=412),
            # 提交失败后会回查稿件列表；这里同样被风控 → 按失败处理
            FakeResponse(raw_text="blocked", status=412),
        )

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert result["draft_aid"] == 74916
        assert "aid=74916" in result["edit_url"]
        assert "412" in result["error"]
        assert len(session.urls("POST")) == 2  # 存草稿 + 一次提交，不重试
        assert session.urls("GET") == [bili_poster.ARTICLE_LIST_URL]  # 只回查一次

    def test_draft_failure_skips_submit(self, cookies):
        session = FakeSession(err(-101, "账号未登录"))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert "cookie" in result["error"]
        assert session.urls("POST") == [bili_poster.DRAFT_URL]

    def test_draft_timeout_is_marked_unknown(self, cookies):
        session = FakeSession(requests.Timeout("read timed out"))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert result["unknown"] is True
        assert result["draft_aid"] is None

    def test_draft_5xx_is_marked_unknown(self, cookies):
        session = FakeSession(FakeResponse(raw_text="server error", status=500))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert result["unknown"] is True

    def test_draft_missing_aid_is_marked_unknown(self, cookies):
        session = FakeSession(ok({}))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert result["unknown"] is True

    def test_draft_business_rejection_is_not_unknown(self, cookies):
        session = FakeSession(err(-400, "参数错误"))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert result["unknown"] is False

    def test_draft_non_json_is_marked_unknown(self, cookies):
        session = FakeSession(FakeResponse(raw_text="<html>oops</html>"))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert result["unknown"] is True

    def test_draft_server_timeout_code_is_marked_unknown(self, cookies):
        session = FakeSession(err(-504, "服务端繁忙"))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert result["unknown"] is True

    def test_draft_unparseable_aid_is_marked_unknown(self, cookies):
        session = FakeSession(ok({"aid": "not-a-number"}))

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert result["unknown"] is True
        assert session.urls("POST") == [bili_poster.DRAFT_URL]

    def test_non_json_response(self, cookies):
        session = FakeSession(FakeResponse(raw_text="<html>oops</html>"))
        with pytest.raises(BiliError):
            make_poster(session).save_draft("标题", "<p>正文</p>")


# ── 图片 ─────────────────────────────────────────────

class TestImages:
    def test_upload_image_uses_sniffed_type(self, cookies):
        session = FakeSession(ok({"url": "https://i0.hdslb.com/a.png"}))

        url = make_poster(session).upload_image(PNG_BYTES, filename="cover")

        assert url == "https://i0.hdslb.com/a.png"
        files = session.calls[0][2]["files"]
        assert files["binary"][0] == "cover.png"
        assert files["binary"][2] == "image/png"
        assert session.calls[0][2]["data"] == {"csrf": "csrf-token"}

    def test_webp_without_pillow_raises(self, cookies, monkeypatch):
        monkeypatch.setattr(bili_poster, "_webp_to_png", lambda data: None)
        session = FakeSession()

        with pytest.raises(BiliError) as excinfo:
            make_poster(session).upload_image(b"RIFF0000WEBPVP8 ", filename="x")

        assert "webp" in str(excinfo.value)
        assert session.calls == []

    def test_too_large_image_rejected(self, cookies, monkeypatch):
        monkeypatch.setattr(bili_poster, "MAX_IMAGE_BYTES", 8)
        with pytest.raises(BiliError):
            make_poster(FakeSession()).upload_image(PNG_BYTES)

    def test_download_rejects_redirect(self, cookies):
        session = FakeSession(FakeResponse(status=302, raw_text=""))
        with pytest.raises(BiliError):
            make_poster(session).download_image("https://example.com/a.png")
        assert session.calls[0][2]["allow_redirects"] is False

    def test_download_streams_without_reading_past_limit(self, cookies, monkeypatch):
        """按块读、超限立刻中止：不能先把整个 body 收进内存再判大小。"""
        monkeypatch.setattr(bili_poster, "MAX_IMAGE_BYTES", 100)
        chunks = [b"x" * 60 for _ in range(5)]  # 300 字节，一超限就该停
        response = FakeResponse(status=200, content=b"".join(chunks))
        pulled = []

        def iter_content(chunk_size=1024, decode_unicode=False):
            for chunk in chunks:
                pulled.append(len(chunk))
                yield chunk

        response.iter_content = iter_content
        session = FakeSession(response)

        with pytest.raises(BiliError) as excinfo:
            make_poster(session).download_image("https://example.com/big.png")

        assert "过大" in str(excinfo.value)
        assert len(pulled) == 2  # 拿到 120 字节就停了，后面三块没读
        assert response.closed is True

    def test_download_reads_chunked_body(self, cookies):
        session = FakeSession(FakeResponse(status=200, content=PNG_BYTES))

        data = make_poster(session).download_image("https://example.com/a.png")

        assert data == PNG_BYTES

    def test_rehost_replaces_external_images(self, cookies):
        session = FakeSession(
            FakeResponse(status=200, content=PNG_BYTES),
            ok({"url": "https://i0.hdslb.com/new.png"}),
        )
        html = '<p>x</p><figure><img src="https://example.com/old.png" alt="a"></figure>'

        new_html, uploaded, dropped = make_poster(session).rehost_images(html)

        assert uploaded == 1
        assert dropped == 0
        assert "https://i0.hdslb.com/new.png" in new_html
        assert "example.com" not in new_html

    def test_rehost_keeps_bilibili_hosts(self, cookies):
        session = FakeSession()
        html = '<img src="https://i0.hdslb.com/a.png">'

        new_html, uploaded, dropped = make_poster(session).rehost_images(html)

        assert (uploaded, dropped) == (0, 0)
        assert html == new_html
        assert session.calls == []

    def test_rehost_drops_image_when_upload_fails(self, cookies):
        session = FakeSession(
            FakeResponse(status=200, content=PNG_BYTES),
            err(-500, "服务器错误"),
        )
        html = '<figure><img src="https://example.com/a.png"></figure>'

        new_html, uploaded, dropped = make_poster(session).rehost_images(html)

        assert (uploaded, dropped) == (0, 1)
        assert "example.com" not in new_html  # 宁可少图也不能留外链
        assert "<img" not in new_html

    def test_rehost_decodes_amp_and_escapes_written_url(self, cookies):
        session = FakeSession(
            FakeResponse(status=200, content=PNG_BYTES),
            ok({"url": "https://i0.hdslb.com/new.png?a=1&b=2"}),
        )
        html = '<img src="https://example.com/a.png?a=1&amp;b=2" alt="a">'

        new_html, uploaded, dropped = make_poster(session).rehost_images(html)

        assert (uploaded, dropped) == (1, 0)
        assert any("?a=1&b=2" in call[1] for call in session.calls if call[0] == "GET")
        assert "new.png?a=1&amp;b=2" in new_html

    def test_rehost_drops_insecure_url(self, cookies):
        session = FakeSession()
        html = '<img src="http://example.com/a.png">'

        new_html, _, dropped = make_poster(session).rehost_images(html)

        assert dropped == 1
        assert "http://example.com" not in new_html
        assert session.calls == []

    def test_rehost_respects_inline_limit(self, cookies):
        session = FakeSession(
            FakeResponse(status=200, content=PNG_BYTES),
            ok({"url": "https://i0.hdslb.com/one.png"}),
        )
        html = '<img src="https://example.com/1.png"><img src="https://example.com/2.png">'

        _, uploaded, dropped = make_poster(session, max_inline_images=1).rehost_images(html)

        assert (uploaded, dropped) == (1, 1)

    def test_rehost_disabled_keeps_html(self, cookies):
        html = '<img src="https://example.com/a.png">'
        new_html, uploaded, dropped = make_poster(FakeSession(), rehost_images=False).rehost_images(html)
        assert (uploaded, dropped) == (0, 0)
        assert new_html == html


class TestPublicUrlGuard:
    def test_rejects_http(self):
        with pytest.raises(ValueError):
            _assert_public_url("http://example.com/a.png")

    def test_rejects_private_ip(self):
        with pytest.raises(ValueError):
            _assert_public_url("https://192.168.1.10/a.png")
        with pytest.raises(ValueError):
            _assert_public_url("https://127.0.0.1/a.png")

    def test_allows_public_https(self):
        _assert_public_url("https://www.minecraft.net/a.png")

    def test_rejects_hostname_resolving_to_private(self, monkeypatch):
        """只挡字面 IP 不够：攻击者可以用解析到内网的域名。"""
        monkeypatch.setattr(bili_poster, "_resolve_host_ips", lambda host: {"127.0.0.1"})
        with pytest.raises(ValueError) as excinfo:
            _assert_public_url("https://innocent-looking.example/a.png")
        assert "内网" in str(excinfo.value)

    def test_rejects_mixed_public_and_private(self, monkeypatch):
        monkeypatch.setattr(
            bili_poster, "_resolve_host_ips", lambda host: {"93.184.216.34", "169.254.169.254"},
        )
        with pytest.raises(ValueError):
            _assert_public_url("https://rebind.example/a.png")

    def test_rejects_unresolvable_host(self, monkeypatch):
        def boom(host):
            raise OSError("no dns")

        monkeypatch.setattr(bili_poster, "_resolve_host_ips", boom)
        with pytest.raises(ValueError) as excinfo:
            _assert_public_url("https://no-such-host.example/a.png")
        assert "解析失败" in str(excinfo.value)


class TestSessionCookies:
    def test_cookies_only_sent_to_bilibili(self):
        """抓外链图片用的是同一个会话，cookie 必须限定在 B站 域内。"""
        session = bili_poster.build_session({}, {"SESSDATA": "s", "bili_jct": "c"})

        external = session.prepare_request(requests.Request("GET", "https://example.com/a.png"))
        internal = session.prepare_request(
            requests.Request("GET", f"{bili_poster.API_BASE}/x/web-interface/nav")
        )

        assert external.headers.get("Cookie") is None
        assert "SESSDATA=s" in internal.headers.get("Cookie", "")


# ── 文件级入口 ───────────────────────────────────────

def _write_article(tmp_path, *, title="Test Title", translated="测试标题"):
    meta = {
        "title": title,
        "translated_title": translated,
        "blocks": [
            {"type": "p", "source_text": "Hello", "translated_text": "你好世界", "meta": {}},
            {"type": "img", "source_text": "", "translated_text": "", "meta": {"src": "https://x/a.png"}},
        ],
    }
    json_path = tmp_path / "news_x.json"
    json_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    html_path = tmp_path / "news_x.html"
    html_path.write_text("<h1>测试标题</h1>\n<p>你好世界</p>", encoding="utf-8")
    return json_path, html_path


class TestPostNewsFile:
    def test_title_suffix_summary_and_notice(self, cookies, tmp_path):
        json_path, html_path = _write_article(tmp_path)
        session = FakeSession(DRAFT_OK)

        result = make_poster(session, ai_notice="本文由 AI 翻译").post_news_file(
            "news_x", str(json_path), str(html_path)
        )

        payload = session.calls[0][2]["data"]
        assert payload["title"] == "测试标题 [AI翻译]"
        assert payload["summary"] == "你好世界"  # 图片块不参与摘要
        assert "本文由 AI 翻译" in payload["content"]
        assert result["stem"] == "news_x"
        assert result["summary_source"] == {
            "translated_summary": "",
            "blocks": [
                {"type": "p", "translated_text": "你好世界", "source_text": "Hello"},
                {"type": "img", "translated_text": "", "source_text": ""},
            ],
        }
        assert result["images"] == {"uploaded": 0, "dropped": 0}

    def test_title_truncated_keeping_suffix(self, cookies, tmp_path):
        json_path, html_path = _write_article(tmp_path, translated="很长的标题" * 20)
        session = FakeSession(DRAFT_OK)

        make_poster(session, max_title_chars=12).post_news_file("news_x", str(json_path), str(html_path))

        title = session.calls[0][2]["data"]["title"]
        assert len(title) == 12
        assert title.endswith("[AI翻译]")

    def test_cover_uploaded_and_attached(self, cookies, tmp_path):
        json_path, html_path = _write_article(tmp_path)
        cover = tmp_path / "news_x.jpg"
        cover.write_bytes(b"\xff\xd8\xff" + b"0" * 32)
        session = FakeSession(
            ok({"url": "https://i0.hdslb.com/cover.jpg"}),
            DRAFT_OK,
        )

        result = make_poster(session).post_news_file("news_x", str(json_path), str(html_path), cover_path=str(cover))

        draft_payload = session.calls[1][2]["data"]
        assert draft_payload["image_urls"] == "https://i0.hdslb.com/cover.jpg"
        assert result["cover_url"] == "https://i0.hdslb.com/cover.jpg"

    def test_cover_failure_still_publishes(self, cookies, tmp_path):
        json_path, html_path = _write_article(tmp_path)
        cover = tmp_path / "news_x.jpg"
        cover.write_bytes(b"\xff\xd8\xff" + b"0" * 32)
        session = FakeSession(err(-500, "服务器错误"), DRAFT_OK)

        result = make_poster(session).post_news_file("news_x", str(json_path), str(html_path), cover_path=str(cover))

        assert result["ok"] is True
        assert result["cover_url"] == ""
        assert "image_urls" not in session.calls[1][2]["data"]

    def test_empty_html_raises(self, cookies, tmp_path):
        json_path, html_path = _write_article(tmp_path)
        html_path.write_text("   ", encoding="utf-8")

        with pytest.raises(BiliError):
            make_poster(FakeSession()).post_news_file("news_x", str(json_path), str(html_path))


# ── 纯函数 ───────────────────────────────────────────

class TestHelpers:
    def test_sniff_image(self):
        assert _sniff_image(PNG_BYTES)[0] == "png"
        assert _sniff_image(b"\xff\xd8\xff")[0] == "jpg"
        assert _sniff_image(b"RIFF0000WEBPVP8 ")[0] == "webp"

    def test_truncate_title_keeps_suffix(self):
        assert _truncate_title("标题", " [AI翻译]", 80) == "标题 [AI翻译]"
        assert len(_truncate_title("标" * 100, " [AI翻译]", 20)) == 20

    def test_summary_skips_images(self):
        data = {"blocks": [
            {"type": "p", "translated_text": "第一段"},
            {"type": "img", "meta": {"src": "x"}},
            {"type": "p", "translated_text": "第二段"},
        ]}
        assert BilibiliPoster._build_summary(data, 100) == "第一段 第二段"
        assert BilibiliPoster._build_summary(data, 0) == ""

    def test_summary_prefers_translated_summary(self):
        """有翻译阶段写好的摘要就用它，别再拿正文开头凑一句。"""
        data = {
            "translated_summary": "26.4 快照 9 加入数据驱动发射器。",
            "blocks": [{"type": "p", "translated_text": "挖矿愉快！"}],
        }
        assert BilibiliPoster._build_summary(data, 100) == "26.4 快照 9 加入数据驱动发射器。"
        assert len(BilibiliPoster._build_summary(data, 10)) == 10


# ── eva3 段落模型（renderer=opus） ──────────────────

TEXT_ONLY_PARAS = [
    {"para_type": 1, "format": {"indent": {}}, "text": {"nodes": [
        {"node_type": 1, "word": {"words": "你好", "font_size": 17, "font_level": "regular"}},
    ]}},
]

EXTERNAL_IMAGE_PARAS = [
    {"para_type": 2, "pic": {"pics": [{"url": "https://x.com/a.png", "comment": "图"}]}},
]


def _opus_poster(session, **overrides):
    """eva3 发帖器：直接把 WBI 键塞好，测试里不去拉 nav。"""
    poster = make_poster(session, renderer="opus", **overrides)
    poster.wbi_keys = ("img-key", "sub-key")
    return poster


def _write_opus_article(tmp_path, *, paragraphs=None, title="Test Title", translated="测试标题"):
    meta = {
        "title": title,
        "translated_title": translated,
        "blocks": [{"type": "p", "source_text": "Hello", "translated_text": "你好世界", "meta": {}}],
    }
    json_path = tmp_path / "news_x.json"
    json_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    opus_path = tmp_path / "news_x.opus.json"
    opus_path.write_text(
        json.dumps({"paragraphs": paragraphs if paragraphs is not None else TEXT_ONLY_PARAS},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    return json_path, opus_path


class TestBuildOpusDraftArg:
    def test_minimal_shape(self):
        arg = bili_poster.build_opus_draft_arg(title="标题", paragraphs=TEXT_ONLY_PARAS,
                                               category_id=26, template_id=1)
        assert arg["title"] == "标题"
        assert (arg["category_id"], arg["template_id"], arg["type"]) == (26, 1, 4)
        assert arg["opus"]["title"] == "标题"
        assert arg["opus"]["content"] == {"paragraphs": TEXT_ONLY_PARAS}
        assert arg["opus"]["attachments"] == {"is_aigc": 1}
        assert "summary" not in arg and "image_urls" not in arg

    def test_summary_and_cover(self):
        arg = bili_poster.build_opus_draft_arg(
            title="标题", paragraphs=[], summary="摘要", cover_url="http://c.jpg",
        )
        assert arg["summary"] == "摘要"
        # 封面必须是列表：字符串会被接口 -400 挡掉
        assert arg["image_urls"] == ["http://c.jpg"]
        assert arg["origin_image_urls"] == ["http://c.jpg"]

    def test_ai_declare_off(self):
        arg = bili_poster.build_opus_draft_arg(title="标题", paragraphs=[], ai_declare=False)
        assert "attachments" not in arg["opus"]


class TestBuildOpusPublishPayload:
    def test_structure(self):
        body = bili_poster.build_opus_publish_payload(
            title="标题", paragraphs=TEXT_ONLY_PARAS, draft_id=374201, category_id=26,
            cover_url="http://c.jpg", originality=False, reproduced=True,
            ai_declare=True, upload_id="1_2_3",
        )
        assert body["raw_content"] == ""
        assert body["draft_id_str"] == "374201"
        req = body["opus_req"]
        assert (req["upload_id"], req["scene"]) == ("1_2_3", 12)
        assert req["meta"]["app_meta"]["mobi_app"] == "web"
        opus = req["opus"]
        assert opus["opus_source"] == 2
        assert opus["content"]["paragraphs"] == TEXT_ONLY_PARAS
        assert opus["article"]["category_id"] == 26
        assert opus["article"]["cover"] == [{"url": "http://c.jpg"}]
        assert (opus["article"]["originality"], opus["article"]["reproduced"]) == (0, 1)
        assert opus["pub_info"]["editor_version"].startswith("eva3")
        assert req["option"] == {"aigc": 1, "close_comment": 0, "up_choose_comment": 0,
                                "private_pub": 2}

    def test_without_cover_or_declaration(self):
        body = bili_poster.build_opus_publish_payload(
            title="标题", paragraphs=[], draft_id=1, ai_declare=False,
        )
        assert "cover" not in body["opus_req"]["opus"]["article"]
        assert body["opus_req"]["option"]["aigc"] == 0


class TestBuildUploadId:
    def test_matches_editor_shape(self):
        mid, stamp, tail = bili_poster.build_upload_id(1501743).split("_")
        assert mid == "1501743"
        assert len(stamp) == 10 and stamp.isdigit()
        assert len(tail) == 4 and tail.isdigit()

    def test_works_without_mid(self):
        assert bili_poster.build_upload_id(None).startswith("0_")


class TestSaveOpusDraft:
    def test_posts_signed_arg_and_reads_article_id(self, cookies):
        session = FakeSession(FakeResponse({"code": 0, "data": {"article_id": 374201}}))

        draft = _opus_poster(session).save_opus_draft(
            "标题", TEXT_ONLY_PARAS, summary="摘要", cover_url="http://c.jpg",
        )

        assert draft == {"aid": 374201, "category_id": 26}
        method, url, kwargs = session.calls[0]
        assert (method, url) == ("POST", bili_poster.DRAFT_OPUS_URL)
        assert kwargs["json"]["arg"]["summary"] == "摘要"
        params = kwargs["params"]
        assert params["csrf"] == "csrf-token"
        assert params["gaia_source"] == "main_web"
        assert params["w_rid"] and params["wts"]

    def test_missing_article_id_raises(self, cookies):
        session = FakeSession(FakeResponse({"code": 0, "data": {}}))
        with pytest.raises(BiliError):
            _opus_poster(session).save_opus_draft("标题", TEXT_ONLY_PARAS)

    def test_category_fallback(self, cookies):
        """分区无权限（-17）时按候选表回退。"""
        session = FakeSession(
            FakeResponse({"code": -17, "message": "无权投稿到该分区"}),
            FakeResponse({"code": 0, "data": {"article_id": 9}}),
        )

        draft = _opus_poster(session, candidate_categories=[4]).save_opus_draft("标题", TEXT_ONLY_PARAS)

        assert draft["category_id"] == 4
        assert len(session.calls) == 2

    def test_other_errors_do_not_retry(self, cookies):
        session = FakeSession(FakeResponse({"code": -400, "message": "请求错误"}))
        with pytest.raises(BiliError):
            _opus_poster(session, candidate_categories=[4]).save_opus_draft("标题", TEXT_ONLY_PARAS)
        assert len(session.calls) == 1


class TestPublishOpus:
    def test_posts_publish_payload(self, cookies):
        session = FakeSession(FakeResponse({"code": 0, "data": {"dyn_id_str": "123456"}}))

        out = _opus_poster(session).publish_opus(
            {"aid": 374201, "category_id": 26}, "标题", TEXT_ONLY_PARAS, cover_url="http://c.jpg",
        )

        assert out["url"] == "https://www.bilibili.com/opus/123456"
        method, url, kwargs = session.calls[0]
        assert (method, url) == ("POST", bili_poster.PUBLISH_OPUS_URL)
        body = kwargs["json"]
        assert body["draft_id_str"] == "374201"
        assert body["opus_req"]["option"]["aigc"] == 1
        assert body["opus_req"]["opus"]["article"]["cover"] == [{"url": "http://c.jpg"}]

    def test_missing_dyn_id_gives_no_url(self, cookies):
        session = FakeSession(FakeResponse({"code": 0, "data": {}}))
        out = _opus_poster(session).publish_opus({"aid": 1, "category_id": 26}, "标题", [])
        assert out["url"] is None


class TestRehostOpusImages:
    def test_bili_host_passthrough(self, cookies):
        paragraphs = [{"para_type": 2, "pic": {"pics": [{"url": "http://i0.hdslb.com/x.png"}]}}]
        session = FakeSession()

        out, uploaded, dropped = _opus_poster(session).rehost_opus_images(paragraphs)

        assert (uploaded, dropped) == (0, 0)
        assert out[0]["pic"]["pics"][0]["url"] == "http://i0.hdslb.com/x.png"
        assert session.calls == []

    def test_external_image_uploaded_with_geometry(self, cookies):
        session = FakeSession(
            FakeResponse(None, 200, None, PNG_BYTES),
            FakeResponse({"code": 0, "data": {
                "image_url": "http://i0.hdslb.com/new.png",
                "image_width": 100, "image_height": 50, "img_size": 12.5,
            }}),
        )

        out, uploaded, dropped = _opus_poster(session).rehost_opus_images(
            [dict(EXTERNAL_IMAGE_PARAS[0])]
        )

        assert (uploaded, dropped) == (1, 0)
        pic = out[0]["pic"]["pics"][0]
        assert pic["url"] == "http://i0.hdslb.com/new.png"
        assert (pic["width"], pic["height"], pic["size"]) == (100, 50, 12.5)
        assert session.urls("GET") == ["https://x.com/a.png"]

    def test_upload_failure_drops_image_and_paragraph(self, cookies):
        session = FakeSession(
            FakeResponse(None, 200, None, PNG_BYTES),
            FakeResponse({"code": -400, "message": "请求错误"}),
        )

        out, uploaded, dropped = _opus_poster(session).rehost_opus_images(
            [dict(EXTERNAL_IMAGE_PARAS[0])]
        )

        assert (uploaded, dropped) == (0, 1)
        assert out == []  # 丢空的图片段整段去掉

    def test_max_inline_images_limits(self, cookies):
        paragraphs = [{"para_type": 2, "pic": {"pics": [
            {"url": "https://x.com/a.png"}, {"url": "https://x.com/b.png"},
        ]}}]
        session = FakeSession(
            FakeResponse(None, 200, None, PNG_BYTES),
            FakeResponse({"code": 0, "data": {"image_url": "http://i0.hdslb.com/a.png"}}),
        )

        out, uploaded, dropped = _opus_poster(session, max_inline_images=1).rehost_opus_images(paragraphs)

        assert (uploaded, dropped) == (1, 1)
        assert len(out[0]["pic"]["pics"]) == 1

    def test_rehost_disabled_keeps_external_urls(self, cookies):
        session = FakeSession()
        out, uploaded, dropped = _opus_poster(session, rehost_images=False).rehost_opus_images(
            [dict(EXTERNAL_IMAGE_PARAS[0])]
        )
        assert (uploaded, dropped) == (0, 0)
        assert out[0]["pic"]["pics"][0]["url"] == "https://x.com/a.png"
        assert session.calls == []


class TestPostNewsFileOpus:
    def test_renderer_defaults_to_html(self, cookies):
        assert make_poster(FakeSession(), renderer="weird").renderer == "html"

    def test_draft_mode_saves_draft_only(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(FakeResponse({"code": 0, "data": {"article_id": 7}}))

        result = _opus_poster(session).post_news_file("news_x", str(json_path), str(opus_path))

        assert result["ok"] is True
        assert result["draft_aid"] == 7
        assert result["submit_mode"] == "draft"
        assert result["stem"] == "news_x"
        assert "aid=7" in result["edit_url"]
        assert result["summary_source"] == {
            "translated_summary": "",
            "blocks": [{"type": "p", "translated_text": "你好世界", "source_text": "Hello"}],
        }
        assert result["images"] == {"uploaded": 0, "dropped": 0}
        assert [call[1] for call in session.calls] == [bili_poster.DRAFT_OPUS_URL]

    def test_publish_mode_publishes_after_draft(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            FakeResponse({"code": 0, "data": {"dyn_id_str": "123"}}),
        )

        result = _opus_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(opus_path)
        )

        assert result["ok"] is True
        assert result["url"] == "https://www.bilibili.com/opus/123"
        assert result["pending_review"] is False
        assert result["identity_confirmed"] is True
        assert [call[1] for call in session.calls] == [
            bili_poster.DRAFT_OPUS_URL, bili_poster.PUBLISH_OPUS_URL,
        ]

    def test_publish_failure_keeps_draft(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            FakeResponse(None, status=412, raw_text=""),
            # 发布失败后回查稿件列表也被风控
            FakeResponse(None, status=412, raw_text=""),
        )

        result = _opus_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(opus_path)
        )

        assert result["ok"] is False
        assert result["draft_aid"] == 7
        assert "412" in result["error"]

    def test_publish_without_dyn_id_needs_manual_check(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            FakeResponse({"code": 0, "data": {}}),
        )

        result = _opus_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(opus_path)
        )

        assert result["ok"] is True
        assert result["pending_review"] is True
        assert result["url"] is None
        assert result["identity_confirmed"] is False

    def test_empty_artifact_raises(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path, paragraphs=[])
        with pytest.raises(BiliError):
            _opus_poster(FakeSession()).post_news_file("news_x", str(json_path), str(opus_path))

    def test_title_suffix_and_summary_applied(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(FakeResponse({"code": 0, "data": {"article_id": 7}}))

        _opus_poster(session).post_news_file("news_x", str(json_path), str(opus_path))

        arg = session.calls[0][2]["json"]["arg"]
        assert arg["title"] == "测试标题 [AI翻译]"
        assert arg["opus"]["title"] == "测试标题 [AI翻译]"
        assert arg["summary"] == "你好世界"

    def test_draft_timeout_is_marked_unknown(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(requests.Timeout("read timed out"))

        result = _opus_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(opus_path)
        )

        assert result["ok"] is False
        assert result["unknown"] is True
        assert result["draft_aid"] is None

    def test_draft_5xx_is_marked_unknown(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(FakeResponse(raw_text="server error", status=500))

        result = _opus_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(opus_path)
        )

        assert result["ok"] is False
        assert result["unknown"] is True

    def test_draft_missing_article_id_is_marked_unknown(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(FakeResponse({"code": 0, "data": {}}))

        result = _opus_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(opus_path)
        )

        assert result["ok"] is False
        assert result["unknown"] is True

    def test_draft_unparseable_article_id_is_marked_unknown(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(FakeResponse({"code": 0, "data": {"article_id": "oops"}}))

        result = _opus_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(opus_path)
        )

        assert result["ok"] is False
        assert result["unknown"] is True

    def test_draft_non_json_is_marked_unknown(self, cookies, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        session = FakeSession(FakeResponse(raw_text="<html>oops</html>"))

        result = _opus_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(opus_path)
        )

        assert result["ok"] is False
        assert result["unknown"] is True


# ── 发布报错后的回查 ─────────────────────────────────

def _article_list(*articles, code=0):
    return FakeResponse({"code": code, "message": "0", "artlist": {"articles": list(articles)}})


def _article(article_id=54296592, title="测试标题 [AI翻译]", state=-2, ctime=None, **extra):
    record = {
        "id": article_id, "title": title, "state": state,
        "ctime": int(time.time()) if ctime is None else ctime,
        "publish_time": 0, "view_url": "", "edit_url": "",
    }
    record.update(extra)
    return record


class TestPublishRecovery:
    """发布接口「先建稿件、再回结果」：返回 -504 时稿件可能已经生成（2026-12-09 真机）。

    只按 code 判失败会让日志误报「投稿失败」，本地也不记账，下次 --post-only 会再发一篇
    重复的。所以发布报错后先回查创作中心稿件列表，确认生成了才算成功。
    """

    @pytest.fixture(autouse=True)
    def _single_lookup(self, monkeypatch):
        """默认只回查一次（大多数用例只关心「查到了什么」），重试用例自己改回多次。"""
        monkeypatch.setattr(bili_poster, "PUBLISH_VERIFY_ATTEMPTS", 1)
        monkeypatch.setattr(bili_poster.time, "sleep", lambda *_args: None)

    def _post_opus_with(self, session, tmp_path):
        json_path, opus_path = _write_opus_article(tmp_path)
        return _opus_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(opus_path)
        )

    def test_pending_article_after_error_counts_as_published(self, cookies, tmp_path):
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(_article(
                edit_url="https://member.bilibili.com/article-text/mobile?aid=54296592&dyn_id=1279693966990639129&type=3",
            )),
        )

        result = self._post_opus_with(session, tmp_path)

        assert result["ok"] is True
        assert result["pending_review"] is True
        assert result["state_desc"] == "待审核"
        assert result["cv_id"] == 54296592
        assert result["identity_confirmed"] is False
        # 待审核时 view_url 是空的，用 edit_url 里的 dyn_id 拼出对外地址
        assert result["url"] == "https://www.bilibili.com/opus/1279693966990639129"

    def test_live_article_uses_view_url(self, cookies, tmp_path):
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(_article(state=0, view_url="https://www.bilibili.com/read/cv54296592")),
        )

        result = self._post_opus_with(session, tmp_path)

        assert result["ok"] is True
        assert result["pending_review"] is False
        assert result["url"] == "https://www.bilibili.com/read/cv54296592"

    def test_old_same_title_article_not_matched(self, cookies, tmp_path):
        """几个月前的同名文章不算「这次发出去的」。"""
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(_article(ctime=int(time.time()) - 30 * 86400)),
        )

        result = self._post_opus_with(session, tmp_path)

        assert result["ok"] is False
        assert "-504" in result["error"]

    def test_same_title_created_before_submit_is_not_claimed(self, cookies, tmp_path):
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(_article(ctime=int(time.time()) - 120)),
        )

        result = self._post_opus_with(session, tmp_path)

        assert result["ok"] is False

    def test_multiple_recent_same_title_articles_are_ambiguous(self, cookies, tmp_path):
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(_article(article_id=11), _article(article_id=12)),
        )

        result = self._post_opus_with(session, tmp_path)

        assert result["ok"] is False

    def test_different_title_not_matched(self, cookies, tmp_path):
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(_article(title="别的文章")),
        )

        assert self._post_opus_with(session, tmp_path)["ok"] is False

    def test_rejected_article_not_counted(self, cookies, tmp_path):
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(_article(state=-1)),
        )

        assert self._post_opus_with(session, tmp_path)["ok"] is False

    def test_lookup_failure_falls_back_to_failure(self, cookies, tmp_path):
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            err(-352, "-352"),
        )

        result = self._post_opus_with(session, tmp_path)

        assert result["ok"] is False
        assert "-504" in result["error"]

    def test_html_submit_error_also_verified(self, cookies, tmp_path):
        """老接口（renderer=html）的 submit 报错走同一套回查。"""
        json_path, html_path = _write_article(tmp_path)
        session = FakeSession(DRAFT_OK, err(-504, "-504"), _article_list(_article()))

        result = make_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(html_path)
        )

        assert result["ok"] is True
        assert result["pending_review"] is True

    def test_publish_timeout_also_recovered(self, cookies, tmp_path):
        """客户端读超时：请求可能已经到达服务端，稿件也许已经生成，必须回查再判失败。"""
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            requests.Timeout("read timeout"),
            _article_list(_article()),
        )

        result = self._post_opus_with(session, tmp_path)

        assert result["ok"] is True
        assert result["pending_review"] is True
        assert session.urls("GET") == [bili_poster.ARTICLE_LIST_URL]

    def test_html_submit_timeout_also_recovered(self, cookies, tmp_path):
        """老接口（renderer=html）的传输异常同样回查。"""
        json_path, html_path = _write_article(tmp_path)
        session = FakeSession(DRAFT_OK, requests.Timeout("read timeout"), _article_list(_article()))

        result = make_poster(session, submit="publish").post_news_file(
            "news_x", str(json_path), str(html_path)
        )

        assert result["ok"] is True

    def test_entry_without_timestamp_not_matched(self, cookies, tmp_path):
        """同名但没有可用的创建时间：分不清是这次发的还是上次的，不能认。"""
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(_article(ctime=0, publish_time=0)),
        )

        assert self._post_opus_with(session, tmp_path)["ok"] is False

    def test_future_timestamp_not_matched(self, cookies, tmp_path):
        """publish_time 在未来的（定时发布）不是这次发出去的。"""
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(_article(publish_time=int(time.time()) + 86400)),
        )

        assert self._post_opus_with(session, tmp_path)["ok"] is False

    def test_lookup_retried_until_list_catches_up(self, cookies, tmp_path, monkeypatch):
        """列表比发布接口慢一拍：第一次查不到要再查，别直接判失败。"""
        monkeypatch.setattr(bili_poster, "PUBLISH_VERIFY_ATTEMPTS", 3)
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(),               # 第一次：列表还没同步
            _article_list(_article()),     # 第二次：查到了
        )

        result = self._post_opus_with(session, tmp_path)

        assert result["ok"] is True
        assert session.urls("GET") == [bili_poster.ARTICLE_LIST_URL] * 2

    def test_lookup_timeout_retried(self, cookies, tmp_path, monkeypatch):
        """回查本身网络抖动也要重试，不然一次超时就白判失败。"""
        monkeypatch.setattr(bili_poster, "PUBLISH_VERIFY_ATTEMPTS", 2)
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            requests.Timeout("list timeout"),
            _article_list(_article()),
        )

        assert self._post_opus_with(session, tmp_path)["ok"] is True

    def test_gives_up_after_all_attempts(self, cookies, tmp_path, monkeypatch):
        """查满次数还是没有：判失败，交给人工核对（不假装成功）。"""
        monkeypatch.setattr(bili_poster, "PUBLISH_VERIFY_ATTEMPTS", 3)
        session = FakeSession(
            FakeResponse({"code": 0, "data": {"article_id": 7}}),
            err(-504, "-504"),
            _article_list(), _article_list(), _article_list(),
        )

        result = self._post_opus_with(session, tmp_path)

        assert result["ok"] is False
        assert session.urls("GET") == [bili_poster.ARTICLE_LIST_URL] * 3

    def test_error_hints_for_known_codes(self, cookies):
        """37124 = 专栏内容超 10 万字：日志里要直接看懂，而不是只有一串数字。"""
        session = FakeSession(DRAFT_OK, err(37124, "专栏内容不可超过10万字"), _article_list())

        result = make_poster(session, submit="publish").publish("标题", "<p>正文</p>")

        assert result["ok"] is False
        assert "10 万字" in result["error"]
