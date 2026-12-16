"""translate_text 请求构造与结构化输出降级测试。

背景：DeepSeek 等 OpenAI 兼容网关不支持 ``response_format={"type": "json_schema"}``，
会直接返回 400（"This response_format type is unavailable now"），
旧实现只打印 ``400 Client Error`` 并重试，导致整批译文全部丢失。
"""

import json

import pytest
import requests

import mcttk.news.translator as translator


def _cfg(**overrides):
    cfg = {
        "openai_compat": {
            "host": "api.fake-host.test",
            "endpoint": "/v1/chat/completions",
            "api_key": "sk-test",
            "model": "test-model",
            "json_schema": True,
            "max_tokens": 100,
            "timeout": 10,
        },
        "http": {"verify_ssl": False, "proxies": {}, "user_agent": "ua", "accept": "*/*"},
        "retry": {"translation": {"max_retries": 2}},
        "prompts": {"translate_text_default": "把输入翻译成简体中文"},
    }
    for key, value in overrides.items():
        cfg[key] = {**cfg.get(key, {}), **value}
    return cfg


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload, ensure_ascii=False)
        self.headers = {"content-type": "application/json"}
        self.url = "https://api.fake-host.test/v1/chat/completions"

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error", response=self)


def _ok(content):
    return FakeResponse(200, {"choices": [{"message": {"content": content}}]})


def _bad_request(message):
    return FakeResponse(400, {"error": {"message": message, "type": "invalid_request_error"}})


JSON_SCHEMA_400 = "This response_format type is unavailable now (request_id: 123)"
JSON_OBJECT_400 = (
    "Prompt must contain the word 'json' in some form to use "
    "'response_format' of type 'json_object'."
)

SCHEMA = {
    "type": "object",
    "properties": {"translations": {"type": "array"}},
    "required": ["translations"],
}


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    monkeypatch.setattr(translator, "_REJECTED_RESPONSE_FORMATS", set())
    monkeypatch.setattr(translator.time, "sleep", lambda *_: None)


def _install_responses(monkeypatch, responses):
    """按顺序返回预设响应，并记录每次请求的 payload。"""
    payloads = []

    def fake_post(url, json=None, headers=None, **kwargs):
        payloads.append(json)
        return responses.pop(0)

    monkeypatch.setattr(translator.requests, "post", fake_post)
    return payloads


class TestResponseFormatFallback:
    def test_request_exception_subclass_is_retried(self, monkeypatch):
        calls = []

        def fake_post(*args, **kwargs):
            calls.append(1)
            raise requests.exceptions.ChunkedEncodingError("connection broke")

        monkeypatch.setattr(translator.requests, "post", fake_post)

        result = translator.translate_text(
            "hello", config=_cfg(), glossary={}, use_glossary=False,
        )

        assert result is None
        assert len(calls) == 3

    def test_falls_back_to_json_object(self, monkeypatch):
        payloads = _install_responses(
            monkeypatch, [_bad_request(JSON_SCHEMA_400), _ok('{"translations": []}')]
        )

        result = translator.translate_text(
            "hello", config=_cfg(), glossary={}, use_glossary=False,
            response_schema=SCHEMA,
        )

        assert result == '{"translations": []}'
        assert payloads[0]["response_format"]["type"] == "json_schema"
        assert payloads[1]["response_format"] == {"type": "json_object"}

    def test_json_object_prompt_mentions_json(self, monkeypatch):
        payloads = _install_responses(
            monkeypatch, [_bad_request(JSON_SCHEMA_400), _ok("{}")]
        )

        translator.translate_text(
            "hello", config=_cfg(), glossary={}, use_glossary=False,
            response_schema=SCHEMA,
        )

        # DeepSeek 要求 json_object 模式下提示词出现 json 字样
        assert "JSON" in payloads[1]["messages"][0]["content"]

    def test_falls_back_to_plain_prompt_when_all_formats_rejected(self, monkeypatch):
        payloads = _install_responses(
            monkeypatch,
            [_bad_request(JSON_SCHEMA_400), _bad_request(JSON_OBJECT_400), _ok("{}")],
        )

        result = translator.translate_text(
            "hello", config=_cfg(), glossary={}, use_glossary=False,
            response_schema=SCHEMA,
        )

        assert result == "{}"
        assert "response_format" not in payloads[2]

    def test_rejection_is_remembered_for_next_call(self, monkeypatch):
        _install_responses(monkeypatch, [_bad_request(JSON_SCHEMA_400), _ok("{}")])
        cfg = _cfg()
        translator.translate_text(
            "hello", config=cfg, glossary={}, use_glossary=False, response_schema=SCHEMA,
        )

        payloads = _install_responses(monkeypatch, [_ok("{}")])
        translator.translate_text(
            "hello", config=cfg, glossary={}, use_glossary=False, response_schema=SCHEMA,
        )

        # 第二次调用不再白白撞一次 json_schema 的 400
        assert payloads[0]["response_format"] == {"type": "json_object"}

    def test_other_400_is_not_treated_as_format_rejection(self, monkeypatch, capsys):
        error = "Authentication Fails, Your api key is invalid"
        payloads = _install_responses(
            monkeypatch, [_bad_request(error) for _ in range(10)]
        )

        result = translator.translate_text(
            "hello", config=_cfg(), glossary={}, use_glossary=False,
            response_schema=SCHEMA,
        )

        assert result is None
        # 3 次尝试（max_retries=2），全程保持 json_schema，不降级
        assert len(payloads) == 3
        assert all(p["response_format"]["type"] == "json_schema" for p in payloads)
        out = capsys.readouterr().out
        assert "HTTP 错误" in out
        # 错误原因必须被打印出来，否则只剩一个 400 无从排查
        assert "api key is invalid" in out

    def test_no_schema_means_no_response_format(self, monkeypatch):
        payloads = _install_responses(monkeypatch, [_ok("你好")])

        result = translator.translate_text(
            "hello", config=_cfg(), glossary={}, use_glossary=False,
        )

        assert result == "你好"
        assert "response_format" not in payloads[0]

    def test_json_schema_disabled_in_config(self, monkeypatch):
        payloads = _install_responses(monkeypatch, [_ok("{}")])
        cfg = _cfg()
        cfg["openai_compat"]["json_schema"] = False

        translator.translate_text(
            "hello", config=cfg, glossary={}, use_glossary=False, response_schema=SCHEMA,
        )

        assert "response_format" not in payloads[0]

    def test_requests_gzip_so_error_body_is_readable(self, monkeypatch):
        captured = {}

        def fake_post(url, json=None, headers=None, **kwargs):
            captured["headers"] = headers
            return _ok("{}")

        monkeypatch.setattr(translator.requests, "post", fake_post)
        translator.translate_text(
            "hello", config=_cfg(), glossary={}, use_glossary=False,
        )

        # 显式只要 gzip：避免网关返回 zstd 时 requests 解不开错误体
        assert captured["headers"]["Accept-Encoding"] == "gzip"


class TestTlsVerify:
    """翻译请求带着 bearer API key，verify 必须跟着 http.ca_bundle 走。"""

    def _captured_verify(self, monkeypatch, http_cfg):
        captured = {}

        def fake_post(url, json=None, headers=None, **kwargs):
            captured.update(kwargs)
            return _ok("{}")

        monkeypatch.setattr(translator.requests, "post", fake_post)
        translator.translate_text("hello", config=_cfg(http=http_cfg), glossary={}, use_glossary=False)
        return captured.get("verify")

    def test_ca_bundle_is_passed_as_verify(self, monkeypatch):
        """TLS 解密环境只配 ca_bundle 时，翻译请求不能还拿 verify_ssl=True 去撞证书。"""
        verify = self._captured_verify(monkeypatch, {
            "verify_ssl": True, "ca_bundle": "C:/certs/corp-ca.pem",
        })

        assert verify == "C:/certs/corp-ca.pem"

    def test_verify_ssl_false_still_opts_out(self, monkeypatch):
        assert self._captured_verify(monkeypatch, {"verify_ssl": False}) is False
