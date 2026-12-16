"""test_notify_ledger.py — 通知账本：基线、恢复、每 stem 一次、平台快照与超时。"""

import json
import time
from types import SimpleNamespace

import pytest

import mcttk.notify as notify
import mcttk.notify.recheck as recheck
import mcttk.notify.store as notify_store

MCBBS_URL = "https://www.mcbbs.co/thread-6969-1-1.html"


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """测试里绝不触发真实 MCBBS 登录或 B站请求。"""
    monkeypatch.delenv("MCBBS_USERNAME", raising=False)
    monkeypatch.delenv("MCBBS_PASSWORD", raising=False)
    monkeypatch.delenv("BILI_SESSDATA", raising=False)
    monkeypatch.delenv("BILI_JCT", raising=False)


def _now():
    return int(time.time())


def _config(tmp_path, **notify_overrides):
    notify_cfg = {"enabled": True, "inbox_dir": "notify/inbox", "summary_max_chars": 200}
    notify_cfg.update(notify_overrides)
    return {
        "output": {"save_dir": str(tmp_path)},
        "notify": notify_cfg,
        "bilibili": {"cookie_file": ""},
        "mcbbs": {"enabled": True, "base_url": "https://www.mcbbs.co"},
        "http": {},
    }


def _write_article(tmp_path, stem="news_a", *, title="MCBBS标题", summary="MCBBS摘要"):
    meta = {"title": title, "translated_title": title, "translated_summary": summary}
    path = tmp_path / f"{stem}.json"
    path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _outcome(**overrides):
    data = {
        "ok": True,
        "submit_mode": "publish",
        "title": "B站标题",
        "cv_id": 123,
        "url": "https://www.bilibili.com/opus/999",
        "pending_review": False,
        "identity_confirmed": True,
        "summary_source": {"translated_summary": "B站摘要", "blocks": []},
    }
    data.update(overrides)
    return data


def _article(**overrides):
    data = {
        "id": 123,
        "title": "B站标题",
        "state": 0,
        "state_desc": "已发布",
        "url": "https://www.bilibili.com/opus/777",
        "created": 1000,
        "edit_url": "",
        "view_url": "",
    }
    data.update(overrides)
    return data


class FakePoster:
    def __init__(self, articles=None):
        self.articles = articles or []

    def list_articles(self, **_kwargs):
        return self.articles


def _pending(tmp_path):
    path = tmp_path / ".notify_pending.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _ledger(tmp_path):
    path = tmp_path / ".notify_ledger.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _visible(monkeypatch, visible=True):
    calls = []

    def probe(base_url, tid, *args, **kwargs):
        calls.append((base_url, tid))
        return SimpleNamespace(visible=visible, forum_fid=None, crumb="")

    monkeypatch.setattr(recheck, "probe_thread", probe)
    return calls


def _write_mcbbs_identity(tmp_path, stem, *, title="MCBBS标题 [AI翻译]", posted_at=None,
                          tid=6969, url=MCBBS_URL, confirmed=True):
    path = tmp_path / ".mcbbs_posts.json"
    records = {}
    if path.is_file():
        records = json.loads(path.read_text(encoding="utf-8"))
    records[stem] = {
        "title": title,
        "base_url": "https://www.mcbbs.co",
        "tid": tid,
        "url": url,
        "needs_audit": tid is None,
        "identity_confirmed": confirmed,
        "tid_source": "发帖响应" if confirmed else "",
        "posted_at": _now() if posted_at is None else posted_at,
    }
    path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")


class TestBaseline:
    def test_baseline_does_not_notify_historical_posts(self, tmp_path):
        config = _config(tmp_path)
        (tmp_path / ".posted.json").write_text(json.dumps(["news_old"]), encoding="utf-8")
        _write_article(tmp_path, "news_old")
        _write_mcbbs_identity(tmp_path, "news_old", posted_at=1)
        result = notify.recheck_pending(config)

        assert result == {"checked": 0, "queued": 0, "pending": 0, "dropped": 0}
        assert _pending(tmp_path) == {}
        assert not (tmp_path / "notify").exists()
        assert _ledger(tmp_path)["stems"]["news_old"]["platforms"]["mcbbs"]["reason"] == "legacy"

    def test_recover_missing_mcbbs_notification(self, tmp_path, monkeypatch):
        config = _config(tmp_path)
        assert notify.ensure_baseline(config)
        (tmp_path / ".posted.json").write_text(json.dumps(["news_new"]), encoding="utf-8")
        _write_article(tmp_path, "news_new")
        _write_mcbbs_identity(tmp_path, "news_new")
        _visible(monkeypatch)

        recovered = notify.recover_missing_notifications(config)

        assert recovered == 1
        entry = _pending(tmp_path)["news_new"]
        mcbbs = entry["platforms"]["mcbbs"]
        assert mcbbs["title"] == "MCBBS标题 [AI翻译]"
        assert mcbbs["tid"] == 6969
        assert mcbbs["url"] == MCBBS_URL
        assert mcbbs["summary"] == "MCBBS摘要"

    def test_recover_missing_bili_notification(self, tmp_path):
        config = _config(tmp_path)
        assert notify.ensure_baseline(config)
        (tmp_path / ".posted_bili.json").write_text(json.dumps(["news_b"]), encoding="utf-8")
        _write_article(tmp_path, "news_b")
        (tmp_path / ".bili_posts.json").write_text(json.dumps({
            "news_b": {
                "title": "B站标题",
                "summary": "B站摘要",
                "cv_id": 123,
                "url": "https://www.bilibili.com/opus/999",
                "identity_confirmed": True,
                "pending_review": True,
                "submit_mode": "publish",
                "posted_at": _now(),
            },
        }, ensure_ascii=False), encoding="utf-8")

        recovered = notify.recover_missing_notifications(config)

        assert recovered == 1
        bili = _pending(tmp_path)["news_b"]["platforms"]["bili"]
        assert bili["cv_id"] == 123
        assert bili["title"] == "B站标题"
        assert bili["summary"] == "B站摘要"

    def test_queue_write_failure_can_be_recovered(self, tmp_path, monkeypatch):
        config = _config(tmp_path)
        assert notify.ensure_baseline(config)
        json_path = _write_article(tmp_path, "news_new")
        (tmp_path / ".posted.json").write_text(json.dumps(["news_new"]), encoding="utf-8")
        _write_mcbbs_identity(tmp_path, "news_new")

        def boom(*_args, **_kwargs):
            raise OSError("磁盘满")

        with monkeypatch.context() as scoped:
            scoped.setattr(notify_store, "save_pending", boom)
            assert notify.enqueue_mcbbs_notification(
                config, "news_new", json_path, MCBBS_URL, now=_now(),
            ) is False
        assert _pending(tmp_path) == {}

        assert notify.recover_missing_notifications(config) == 1
        assert set(_pending(tmp_path)) == {"news_new"}
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == ["news_new"]


class TestDeliveryLedger:
    def test_second_platform_after_delivery_is_not_queued(self, tmp_path, monkeypatch):
        config = _config(tmp_path)
        json_path = _write_article(tmp_path)
        notify.enqueue_bili_notification(config, "news_a", json_path, _outcome(), now=_now())
        result = notify.recheck_pending(config, poster=FakePoster([_article()]))
        assert result["queued"] == 1
        inbox = tmp_path / "notify" / "inbox" / "news_a.txt"
        assert inbox.is_file()
        inbox.unlink()  # 模拟 pushrelay 已经把文件取走

        assert notify.enqueue_mcbbs_notification(
            config, "news_a", json_path, MCBBS_URL, now=_now(),
        ) is False
        assert _pending(tmp_path) == {}
        assert _ledger(tmp_path)["stems"]["news_a"]["delivery"]["instance"]
        assert not inbox.exists()

    def test_new_queue_entry_has_version_and_platforms_only(self, tmp_path):
        config = _config(tmp_path)
        json_path = _write_article(tmp_path)
        assert notify.enqueue_bili_notification(
            config, "news_a", json_path, _outcome(), now=_now(),
        )
        entry = _pending(tmp_path)["news_a"]
        assert entry["version"] == 2
        assert set(entry["platforms"]) == {"bili"}
        for old_key in ("title", "summary", "cv_id", "url", "mcbbs_url"):
            assert old_key not in entry

    def test_unknown_entry_version_is_preserved(self, tmp_path):
        config = _config(tmp_path)
        raw = {"news_x": {"version": 99, "platforms": {"bili": {"cv_id": 1, "url": "u"}}}}
        (tmp_path / ".notify_pending.json").write_text(
            json.dumps(raw, ensure_ascii=False), encoding="utf-8",
        )

        result = notify.recheck_pending(config, poster=FakePoster([_article()]))

        assert result["pending"] == 1
        assert _pending(tmp_path) == raw

    def test_legacy_v1_entry_is_still_consumed(self, tmp_path):
        config = _config(tmp_path)
        entry = {
            "title": "旧标题",
            "summary": "旧摘要",
            "cv_id": 123,
            "url": "https://www.bilibili.com/opus/999",
            "submitted_at": _now(),
        }
        (tmp_path / ".notify_pending.json").write_text(
            json.dumps({"news_a": entry}, ensure_ascii=False), encoding="utf-8",
        )

        result = notify.recheck_pending(config, poster=FakePoster([_article()]))

        assert result["queued"] == 1
        text = (tmp_path / "notify" / "inbox" / "news_a.txt").read_text(encoding="utf-8")
        assert "旧标题" in text and "旧摘要" in text
        assert _pending(tmp_path) == {}
        assert _ledger(tmp_path)["stems"]["news_a"]["delivery"]


class TestPerPlatformSnapshot:
    def test_bili_approved_uses_bili_snapshot(self, tmp_path, monkeypatch):
        config = _config(tmp_path)
        json_path = _write_article(tmp_path, title="MCBBS标题", summary="MCBBS摘要")
        notify.enqueue_mcbbs_notification(config, "news_a", json_path, MCBBS_URL, now=_now())
        notify.enqueue_bili_notification(config, "news_a", json_path, _outcome(), now=_now())

        result = notify.recheck_pending(config, poster=FakePoster([_article()]))

        assert result["queued"] == 1
        text = (tmp_path / "notify" / "inbox" / "news_a.txt").read_text(encoding="utf-8")
        assert text.startswith("【幻翼块讯 更新】\nB站标题\n\nB站摘要")

    def test_rejected_bili_text_does_not_leak_into_mcbbs_notification(self, tmp_path, monkeypatch):
        config = _config(tmp_path)
        json_path = _write_article(tmp_path, title="MCBBS标题", summary="MCBBS摘要")
        notify.enqueue_mcbbs_notification(config, "news_a", json_path, MCBBS_URL, now=_now())
        notify.enqueue_bili_notification(config, "news_a", json_path, _outcome(), now=_now())
        _visible(monkeypatch, False)

        first = notify.recheck_pending(
            config, poster=FakePoster([_article(state=-1, state_desc="未通过")]),
        )
        assert first == {"checked": 1, "queued": 0, "pending": 1, "dropped": 0}
        entry = _pending(tmp_path)["news_a"]
        assert "bili" not in entry["platforms"]

        _visible(monkeypatch, True)
        second = notify.recheck_pending(config, poster=FakePoster([]))

        assert second["queued"] == 1
        text = (tmp_path / "notify" / "inbox" / "news_a.txt").read_text(encoding="utf-8")
        assert "MCBBS标题 [AI翻译]" in text
        assert "MCBBS摘要" in text
        assert "B站标题" not in text
        assert "B站摘要" not in text
        assert "bilibili.com" not in text


class TestExpiry:
    def test_expired_pending_entry_is_dropped(self, tmp_path, monkeypatch):
        config = _config(tmp_path, pending_max_age_hours=1)
        json_path = _write_article(tmp_path)
        notify.enqueue_mcbbs_notification(
            config, "news_a", json_path, MCBBS_URL, now=_now() - 2 * 3600,
        )
        _visible(monkeypatch, False)

        result = notify.recheck_pending(config)

        assert result == {"checked": 1, "queued": 0, "pending": 0, "dropped": 1}
        assert _pending(tmp_path) == {}
        assert _ledger(tmp_path)["stems"]["news_a"]["platforms"]["mcbbs"]["reason"] == "expired"
        assert not (tmp_path / "notify").exists()

    def test_expired_but_approved_entry_still_delivers(self, tmp_path, monkeypatch):
        config = _config(tmp_path, pending_max_age_hours=1)
        json_path = _write_article(tmp_path)
        notify.enqueue_mcbbs_notification(
            config, "news_a", json_path, MCBBS_URL, now=_now() - 2 * 3600,
        )
        _visible(monkeypatch, True)

        result = notify.recheck_pending(config)

        assert result["queued"] == 1
        assert (tmp_path / "notify" / "inbox" / "news_a.txt").is_file()


class TestLedgerWriteFailure:
    def test_expired_entry_is_kept_when_ledger_write_fails(self, tmp_path, monkeypatch):
        config = _config(tmp_path, pending_max_age_hours=1)
        json_path = _write_article(tmp_path)
        notify.enqueue_mcbbs_notification(
            config, "news_a", json_path, MCBBS_URL, now=_now() - 2 * 3600,
        )
        assert notify.ensure_baseline(config)
        _visible(monkeypatch, False)
        real_save = notify_store._save_ledger

        def fail(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(notify_store, "_save_ledger", fail)

        result = notify.recheck_pending(config)

        assert result == {"checked": 1, "queued": 0, "pending": 1, "dropped": 0}
        assert "news_a" in _pending(tmp_path)
        assert "news_a" not in _ledger(tmp_path).get("stems", {})

        monkeypatch.setattr(notify_store, "_save_ledger", real_save)
        result = notify.recheck_pending(config)

        assert result["dropped"] == 1
        assert _pending(tmp_path) == {}
        reason = _ledger(tmp_path)["stems"]["news_a"]["platforms"]["mcbbs"]["reason"]
        assert reason == "expired"
