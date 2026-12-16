"""test_poster_login.py — MCBBS 登录：验证码页定位、失败重试与排查证据落盘"""
import json
import time

import pytest
import requests

import mcttk.publish.mcbbs.login as mcbbs_login
from mcttk.publish.mcbbs.config import (
    DEFAULT_LOGIN_RETRY,
    LOGIN_TIMEOUT,
    build_poster_config,
    load_poster_config,
)
from mcttk.publish.mcbbs.login import (
    LoginRejected,
    LoginRetryable,
    _login_with_captcha,
    _scrub_login_html,
    _verify_login,
)
from mcttk.publish.mcbbs.poster import MCBBSPoster

BASE = "https://www.mcbbs.co"
FORMHASH = "abc12345"
FORUM_FORMHASH = "f0f0f0f0"
CAPTCHA_FORMHASH = "c0de1234"
CAPTCHA_IDHASH = "deadbeef"
LONG_AUTH = "AbCdEf0123456789XyZw"


class FakeResponse:
    def __init__(self, text="", content=b"", status_code=200):
        self.text = text
        self.content = content
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class ScriptedSession:
    """按 URL 片段匹配预设响应的假会话；每条预设只消费一次，避免拿错页面。"""

    def __init__(self, routes):
        self.routes = list(routes)
        self.headers = {}
        self.requests = []
        self.calls = []

    def _answer(self, method, url, kwargs):
        self.requests.append((method, url))
        self.calls.append((method, url, kwargs))
        for index, (route_method, part, _response) in enumerate(self.routes):
            if route_method == method and part in url:
                return self.routes.pop(index)[2]
        raise AssertionError(f"未预设的请求: {method} {url}")

    def get(self, url, **kwargs):
        return self._answer("GET", url, kwargs)

    def post(self, url, **kwargs):
        return self._answer("POST", url, kwargs)


class FakeOcr:
    def classification(self, image: bytes) -> str:
        return "AB12"


def _login_page(formhash: str = FORMHASH, auth: str = "") -> str:
    html = f'<input type="hidden" name="formhash" value="{formhash}">'
    if auth:
        html += f'<a href="member.php?mod=logging&action=login&auth={auth}&referer=x">重试</a>'
    return html


def _captcha_form(auth: str = LONG_AUTH) -> str:
    return (
        _login_page(CAPTCHA_FORMHASH, auth)
        + "<label>验证码</label>"
        + f"<script type='text/javascript'>updateseccode('{CAPTCHA_IDHASH}', 'member::logging')</script>"
    )


def _forum_page() -> str:
    return (
        "<script>discuz_uid = '42';</script>"
        f'<input type="hidden" name="formhash" value="{FORUM_FORMHASH}">'
    )


def _make_poster(max_attempts: int = 3, wait_seconds: int = 0) -> MCBBSPoster:
    return MCBBSPoster({
        "base_url": BASE,
        "forum_fid": 45,
        "username": "user",
        "password": "secret",
        "login_retry": {"max_attempts": max_attempts, "wait_seconds": wait_seconds},
    })


@pytest.fixture(autouse=True)
def _isolated_login_env(monkeypatch, tmp_path):
    """登录失败的证据会落盘、验证码会写 captcha.png，全部挪到临时目录。"""
    logs = tmp_path / "logs"
    monkeypatch.setattr(mcbbs_login, "_login_debug_dir", lambda: str(logs))
    monkeypatch.setattr(time, "sleep", lambda *_: None)
    monkeypatch.chdir(tmp_path)
    return logs


class TestLoginRetry:
    def test_retries_transient_failure_with_new_session(self, monkeypatch):
        sessions = [
            ScriptedSession([("GET", "action=login", FakeResponse("<html>请稍后访问</html>"))]),
            ScriptedSession([
                ("GET", "action=login", FakeResponse(_login_page())),
                ("POST", "loginsubmit=yes", FakeResponse("欢迎您回来")),
                ("GET", "forum.php", FakeResponse(_forum_page())),
            ]),
        ]
        monkeypatch.setattr(mcbbs_login, "_make_session", lambda *_a, **_k: sessions.pop(0))

        p = _make_poster(max_attempts=2)
        assert p.login() is True
        assert p.formhash == FORUM_FORMHASH

    def test_gives_up_after_max_attempts(self, monkeypatch):
        sessions = [
            ScriptedSession([("GET", "action=login", FakeResponse("<html>请稍后访问</html>"))]),
            ScriptedSession([("GET", "action=login", FakeResponse("<html>请稍后访问</html>"))]),
        ]
        monkeypatch.setattr(mcbbs_login, "_make_session", lambda *_a, **_k: sessions.pop(0))

        p = _make_poster(max_attempts=2)
        with pytest.raises(LoginRetryable, match="formhash"):
            p.login()
        assert sessions == []  # 两次尝试都用了新会话

    def test_does_not_retry_rejected_credentials(self, monkeypatch):
        session = ScriptedSession([
            ("GET", "action=login", FakeResponse(_login_page())),
            ("POST", "loginsubmit=yes", FakeResponse('<div id="messagetext">密码错误</div>')),
        ])
        monkeypatch.setattr(mcbbs_login, "_make_session", lambda *_a, **_k: session)

        p = _make_poster(max_attempts=3)
        with pytest.raises(LoginRejected, match="密码错误"):
            p.login()
        assert [method for method, _ in session.requests] == ["GET", "POST"]

    def test_retries_transient_login_message(self, monkeypatch):
        sessions = [
            ScriptedSession([
                ("GET", "action=login", FakeResponse(_login_page())),
                ("POST", "loginsubmit=yes",
                 FakeResponse('<div id="messagetext">抱歉，您的请求来路不正确或表单验证串不符</div>')),
            ]),
            ScriptedSession([
                ("GET", "action=login", FakeResponse(_login_page())),
                ("POST", "loginsubmit=yes", FakeResponse("欢迎您回来")),
                ("GET", "forum.php", FakeResponse(_forum_page())),
            ]),
        ]
        monkeypatch.setattr(mcbbs_login, "_make_session", lambda *_a, **_k: sessions.pop(0))

        assert _make_poster(max_attempts=2).login() is True
        assert sessions == []

    def test_login_requests_have_timeout(self, monkeypatch):
        session = ScriptedSession([
            ("GET", "action=login", FakeResponse(_login_page())),
            ("POST", "loginsubmit=yes", FakeResponse("欢迎您回来")),
            ("GET", "forum.php", FakeResponse(_forum_page())),
        ])
        monkeypatch.setattr(mcbbs_login, "_make_session", lambda *_a, **_k: session)

        assert _make_poster().login() is True
        assert session.calls
        assert all(kwargs.get("timeout") == LOGIN_TIMEOUT for _, _, kwargs in session.calls)

    def test_verify_login_missing_formhash_is_retryable(self):
        session = ScriptedSession([
            ("GET", "forum.php", FakeResponse(
                "<script>discuz_uid = '42';</script><html>没有 formhash</html>"
            )),
        ])

        with pytest.raises(LoginRetryable, match="formhash"):
            _verify_login(session, BASE)


class TestHttpConfig:
    def test_session_inherits_proxy_verify_and_user_agent(self):
        session = mcbbs_login._make_session({
            "proxies": {"http": "", "https": "http://proxy.example:8080"},
            "ca_bundle": "C:/certs/corp-ca.pem",
            "user_agent": "MCTTK test agent",
        })

        assert session.proxies["https"] == "http://proxy.example:8080"
        assert session.verify == "C:/certs/corp-ca.pem"
        assert session.headers["User-Agent"] == "MCTTK test agent"

    def test_scrape_verify_ssl_false_does_not_disable_forum_verification(self):
        session = mcbbs_login._make_session({"verify_ssl": False})

        assert session.verify is True

    def test_ca_bundle_still_overrides_disabled_scrape_verification(self):
        session = mcbbs_login._make_session({
            "verify_ssl": False, "ca_bundle": "C:/certs/corp-ca.pem",
        })

        assert session.verify == "C:/certs/corp-ca.pem"

    def test_load_poster_config_passes_http_section(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "mcbbs": {"username": "user", "password": "secret"},
            "http": {"proxies": {"https": "http://proxy.example:8080"}, "verify_ssl": False},
        }), encoding="utf-8")

        cfg = load_poster_config(str(path))

        assert cfg["http"]["proxies"]["https"] == "http://proxy.example:8080"
        assert MCBBSPoster(cfg).http_config["verify_ssl"] is False

    def test_attach_json_false_is_preserved(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "mcbbs": {"attach_json": False},
            "retry": {"login": {}},
        }), encoding="utf-8")

        assert load_poster_config(str(path))["attach_json"] is False

    def test_zero_forum_fid_and_false_attach_json_not_dropped(self):
        cfg = build_poster_config({
            "mcbbs": {"forum_fid": 0, "attach_json": False, "base_url": ""},
        })

        assert cfg["forum_fid"] == 0
        assert cfg["attach_json"] is False
        assert cfg["base_url"] == "https://www.mcbbs.co"


class TestCaptchaLogin:
    def test_uses_hash_from_failed_login_response(self, monkeypatch, _isolated_login_env):
        monkeypatch.setattr(mcbbs_login, "_init_ocr", lambda: FakeOcr())
        failed = FakeResponse(_captcha_form())
        session = ScriptedSession([
            ("GET", "mod=seccode", FakeResponse(content=b"\x89PNG" + b"0" * 200)),
            ("POST", "loginsubmit=yes", FakeResponse("欢迎您回来")),
            ("GET", "forum.php", FakeResponse(_forum_page())),
        ])

        formhash = _login_with_captcha(session, BASE, "user", "secret", "", failed)

        assert formhash == FORUM_FORMHASH
        # 验证码 hash 直接取自失败的登录响应，没有再去 GET 登录页
        assert not [url for method, url in session.requests
                    if method == "GET" and "action=login" in url]
        image_urls = [url for method, url, _ in session.calls
                      if method == "GET" and "mod=seccode" in url]
        assert image_urls and f"idhash={CAPTCHA_IDHASH}" in image_urls[0]
        assert all(kwargs.get("timeout") == LOGIN_TIMEOUT for _, _, kwargs in session.calls)
        assert not list(_isolated_login_env.glob("captcha*.png")), "验证码图片用完必须清理"

    def test_ocr_answer_is_not_logged(self, capsys):
        answer = mcbbs_login._ocr_recognize(FakeOcr(), b"\x89PNG" + b"0" * 100)

        assert answer == "AB12"
        assert "AB12" not in capsys.readouterr().out

    def test_captcha_rejection_is_not_retried(self, monkeypatch):
        monkeypatch.setattr(mcbbs_login, "_init_ocr", lambda: FakeOcr())
        session = ScriptedSession([
            ("GET", "action=login", FakeResponse(_login_page())),
            ("POST", "loginsubmit=yes", FakeResponse(_captcha_form())),
            ("GET", "mod=seccode", FakeResponse(content=b"\x89PNG" + b"0" * 200)),
            ("POST", "loginsubmit=yes", FakeResponse('<div id="messagetext">密码错误</div>')),
        ])
        clients = []

        def make_session(*_a, **_k):
            clients.append(session)
            return session

        monkeypatch.setattr(mcbbs_login, "_make_session", make_session)

        with pytest.raises(LoginRejected, match="密码错误"):
            _make_poster(max_attempts=3).login()
        assert len(clients) == 1, "凭证被拒不能换会话重试"

    def test_missing_hash_dumps_evidence_and_is_retryable(self, _isolated_login_env):
        failed = FakeResponse(_login_page(auth=LONG_AUTH))
        session = ScriptedSession([
            ("GET", "action=login", FakeResponse(_login_page(auth=LONG_AUTH))),
            ("GET", "action=login", FakeResponse(_login_page(auth=LONG_AUTH))),
            ("GET", "action=login", FakeResponse(_login_page(auth=LONG_AUTH))),
        ])

        with pytest.raises(LoginRetryable, match="验证码 hash"):
            _login_with_captcha(session, BASE, "user", "secret", "", failed)

        dumps = list(_isolated_login_env.glob("mcbbs_login_*.html"))
        assert dumps, "取不到验证码 hash 时必须把页面落盘，否则没法排查站点改版"
        dumped = dumps[0].read_text(encoding="utf-8")
        assert FORMHASH not in dumped, "formhash 也是登录令牌，落盘前必须抹掉"
        assert "***" in dumped, "落盘前必须抹掉 auth 令牌"
        assert LONG_AUTH not in dumped


class TestEvidenceRedaction:
    def test_scrubs_urlsafe_and_padded_auth_tokens(self):
        html = (
            '<a href="?auth=abc-DEF_123%2B==&x=1">a</a>'
            '<a href="?auth=bbb-ccc_ddd=efg&y=2">b</a>'
        )

        scrubbed = _scrub_login_html(html)

        assert "abc-DEF_123" not in scrubbed
        assert "bbb-ccc_ddd" not in scrubbed
        assert scrubbed.count("auth=***") == 2

    def test_scrubs_formhash_and_loginhash(self):
        html = (
            '<input type="hidden" name="formhash" value="abc12345">'
            '<a href="member.php?mod=logging&action=login&loginhash=deadbeef">x</a>'
        )

        scrubbed = _scrub_login_html(html)

        assert "abc12345" not in scrubbed
        assert "deadbeef" not in scrubbed
        assert scrubbed.count("***") == 2

    def test_scrubs_value_before_name_and_single_quotes(self):
        html = (
            '<input value="SENTINEL_FORM" name="formhash">'
            "<input type='password' value='SENTINEL_PASS' name='password'>"
            '<input name="username" value="user">'
        )

        scrubbed = _scrub_login_html(html)

        assert "SENTINEL_FORM" not in scrubbed
        assert "SENTINEL_PASS" not in scrubbed
        assert scrubbed.count("***") == 2
        assert 'value="user"' in scrubbed

    def test_scrubs_hidden_auth_and_hash_inputs(self):
        html = (
            "<INPUT TYPE='hidden' VALUE='SENTINEL_AUTH' NAME='auth'>"
            '<input value="SENTINEL_SEC" name="seccodehash">'
            '<input name="loginhash" value="SENTINEL_LOGIN">'
        )

        scrubbed = _scrub_login_html(html)

        assert "SENTINEL_AUTH" not in scrubbed
        assert "SENTINEL_SEC" not in scrubbed
        assert "SENTINEL_LOGIN" not in scrubbed
        assert scrubbed.count("***") == 3


class TestLoginRetryConfig:
    def test_reads_login_retry_from_config(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({
            "mcbbs": {"username": "user", "password": "secret"},
            "retry": {"login": {"max_attempts": 5, "wait_seconds": 0}},
        }), encoding="utf-8")

        cfg = load_poster_config(str(path))

        assert cfg["login_retry"] == {"max_attempts": 5, "wait_seconds": 0}
        assert MCBBSPoster(cfg)._login_retry_policy() == (5, 0)

    def test_defaults_when_config_missing(self, tmp_path):
        cfg = load_poster_config(str(tmp_path / "missing.json"))

        assert cfg["login_retry"] == DEFAULT_LOGIN_RETRY
        assert MCBBSPoster(cfg)._login_retry_policy() == (3, 10)

    def test_clamps_invalid_values(self):
        p = _make_poster()
        p.login_retry = {"max_attempts": 0, "wait_seconds": "x"}

        assert p._login_retry_policy() == (1, 10)
