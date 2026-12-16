"""test_notify.py — B站专栏审核通过后的 pushrelay 群推送文本与待审核队列。

全程不联网：稿件列表用假发帖器，文件系统用 tmp_path。
"""
import json
from types import SimpleNamespace

import pytest

import notify
from bili import poster as bili_poster


def _config(tmp_path, **overrides):
    notify_cfg = {"enabled": True, "inbox_dir": "notify/inbox", "summary_max_chars": 200}
    notify_cfg.update(overrides)
    return {
        "output": {"save_dir": str(tmp_path)},
        "notify": notify_cfg,
        "bilibili": {"cookie_file": ""},
        "http": {},
    }


def _write_article(tmp_path, stem="news_a", *, title="标题", summary="摘要", blocks=None):
    meta = {"title": "Source title", "translated_title": title}
    if summary is not None:
        meta["translated_summary"] = summary
    if blocks is not None:
        meta["blocks"] = blocks
    path = tmp_path / f"{stem}.json"
    path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _outcome(**overrides):
    data = {
        "ok": True,
        "submit_mode": "publish",
        "title": "发布标题",
        "cv_id": 123,
        "url": "https://www.bilibili.com/opus/999",
        "pending_review": False,
        "identity_confirmed": True,
    }
    data.update(overrides)
    return data


def _pending(tmp_path):
    path = tmp_path / ".notify_pending.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


class FakePoster:
    def __init__(self, articles=None, error=None, on_list=None):
        self.articles = articles or []
        self.error = error
        self.on_list = on_list

    def list_articles(self, **_kwargs):
        if self.on_list:
            self.on_list()
        if self.error:
            raise self.error
        return self.articles


def _article(**overrides):
    data = {
        "id": 123,
        "title": "发布标题",
        "state": 0,
        "state_desc": "已发布",
        "url": "https://www.bilibili.com/opus/999",
        "created": 1000,
        "edit_url": "",
        "view_url": "",
    }
    data.update(overrides)
    return data


class TestMessageFormat:
    def test_build_message_matches_tested_sample(self):
        text = notify.build_message(
            "Minecraft: 基岩版 26.70 更新日志",
            "基岩版 26.70《至深寒意》上线：新增冰封洞穴生物群系。",
            "https://www.bilibili.com/opus/1279693816615403525",
        )
        assert text == (
            "【B站专栏更新】\n"
            "Minecraft: 基岩版 26.70 更新日志\n\n"
            "基岩版 26.70《至深寒意》上线：新增冰封洞穴生物群系。\n\n"
            "bilibili.com/opus/1279693816615403525"
        )

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("https://www.bilibili.com/opus/123", "bilibili.com/opus/123"),
            ("http://bilibili.com/read/cv456", "bilibili.com/read/cv456"),
            ("https://www.bilibili.com/opus/123?spm=1#anchor", "bilibili.com/opus/123"),
            ("", ""),
        ],
    )
    def test_short_url_strips_scheme_and_query(self, raw, expected):
        assert notify.short_url(raw) == expected

    def test_build_message_without_link_or_summary(self):
        assert notify.build_message("标题", "", "") == "【B站专栏更新】\n标题"

    def test_build_message_normalizes_title_and_summary_control_chars(self):
        text = notify.build_message(
            "标题\n伪造行\t附链接\x00",
            "摘要\r\n第二行",
            "https://www.bilibili.com/opus/123",
        )
        assert text == (
            "【B站专栏更新】\n"
            "标题 伪造行 附链接\n\n"
            "摘要 第二行\n\n"
            "bilibili.com/opus/123"
        )


class TestEnqueue:
    def test_disabled_does_nothing(self, tmp_path):
        config = _config(tmp_path, enabled=False)
        json_path = _write_article(tmp_path)
        assert notify.enqueue_bili_notification(config, "news_a", json_path, _outcome()) is False
        assert _pending(tmp_path) == {}

    def test_draft_is_not_queued(self, tmp_path):
        config = _config(tmp_path)
        json_path = _write_article(tmp_path)
        outcome = _outcome(submit_mode="draft", url=None)
        assert notify.enqueue_bili_notification(config, "news_a", json_path, outcome) is False
        assert _pending(tmp_path) == {}

    def test_failed_publish_is_not_queued(self, tmp_path):
        config = _config(tmp_path)
        json_path = _write_article(tmp_path)
        assert notify.enqueue_bili_notification(
            config, "news_a", json_path, _outcome(ok=False)
        ) is False
        assert _pending(tmp_path) == {}

    def test_success_registers_pending_without_writing_inbox(self, tmp_path):
        config = _config(tmp_path)
        json_path = _write_article(tmp_path)
        assert notify.enqueue_bili_notification(
            config, "news_a", json_path, _outcome(), now=5000
        ) is True

        pending = _pending(tmp_path)
        assert set(pending) == {"news_a"}
        entry = pending["news_a"]
        assert entry["title"] == "发布标题"
        assert entry["summary"] == "摘要"
        assert entry["cv_id"] == 123
        assert entry["url"] == "https://www.bilibili.com/opus/999"
        assert entry["submitted_at"] == 5000
        assert not (tmp_path / "notify").exists()

    def test_summary_snapshot_used_after_json_changed(self, tmp_path):
        """投稿后 JSON 摘要被改过，通知仍用投稿时读到的快照，不混用新旧版本。"""
        config = _config(tmp_path)
        json_path = _write_article(tmp_path, summary="旧摘要")
        outcome = _outcome(summary_source={"translated_summary": "旧摘要", "blocks": []})
        meta = json.loads((tmp_path / "news_a.json").read_text(encoding="utf-8"))
        meta["translated_summary"] = "新摘要"
        (tmp_path / "news_a.json").write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )
        assert notify.enqueue_bili_notification(
            config, "news_a", json_path, outcome, now=5000
        ) is True
        assert _pending(tmp_path)["news_a"]["summary"] == "旧摘要"

    def test_summary_snapshot_respects_notify_limit(self, tmp_path):
        config = _config(tmp_path, summary_max_chars=3)
        json_path = _write_article(tmp_path, summary="旧摘要")
        outcome = _outcome(summary_source={"translated_summary": "旧摘要内容", "blocks": []})
        assert notify.enqueue_bili_notification(
            config, "news_a", json_path, outcome, now=5000
        ) is True
        assert _pending(tmp_path)["news_a"]["summary"] == "旧摘要"

    def test_summary_falls_back_to_body_when_translated_summary_missing(self, tmp_path):
        config = _config(tmp_path)
        json_path = _write_article(
            tmp_path, summary=None,
            blocks=[{"type": "p", "source_text": "Hello", "translated_text": "你好", "meta": {}}],
        )
        assert notify.enqueue_bili_notification(
            config, "news_a", json_path, _outcome(title=""), now=1
        ) is True
        entry = _pending(tmp_path)["news_a"]
        assert entry["title"] == "标题"
        assert entry["summary"] == "你好"

    def test_missing_json_is_not_queued(self, tmp_path):
        config = _config(tmp_path)
        missing = str(tmp_path / "missing.json")
        assert notify.enqueue_bili_notification(
            config, "news_a", missing, _outcome()
        ) is False
        assert _pending(tmp_path) == {}

    def test_unconfirmed_identity_is_not_queued(self, tmp_path):
        """回查推断出来的身份不能作为群推送依据。"""
        config = _config(tmp_path)
        json_path = _write_article(tmp_path)
        assert notify.enqueue_bili_notification(
            config, "news_a", json_path, _outcome(identity_confirmed=False)
        ) is False
        assert _pending(tmp_path) == {}

    def test_missing_identity_is_not_queued(self, tmp_path):
        config = _config(tmp_path)
        json_path = _write_article(tmp_path)
        assert notify.enqueue_bili_notification(
            config, "news_a", json_path, _outcome(cv_id=None, url="")
        ) is False
        assert _pending(tmp_path) == {}

    @pytest.mark.parametrize("raw", ["{not json", "[]"])
    def test_unreadable_queue_is_not_overwritten(self, tmp_path, raw):
        """队列损坏或读取失败时拒绝覆盖，不能把旧条目抹掉只留新条目。"""
        config = _config(tmp_path)
        queue = tmp_path / ".notify_pending.json"
        queue.write_text(raw, encoding="utf-8")
        json_path = _write_article(tmp_path)
        assert notify.enqueue_bili_notification(
            config, "news_b", json_path, _outcome()
        ) is False
        assert queue.read_text(encoding="utf-8") == raw

    def test_queue_read_oserror_is_not_overwritten(self, tmp_path, monkeypatch):
        config = _config(tmp_path)
        queue = tmp_path / ".notify_pending.json"
        queue.write_text('{"news_a": {"title": "旧"}}', encoding="utf-8")
        json_path = _write_article(tmp_path)
        real_open = open

        def fake_open(path, *args, **kwargs):
            if str(path) == str(queue):
                raise PermissionError("denied")
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", fake_open)
        assert notify.enqueue_bili_notification(
            config, "news_b", json_path, _outcome()
        ) is False
        assert queue.read_text(encoding="utf-8") == '{"news_a": {"title": "旧"}}'

    def test_non_utf8_queue_is_not_overwritten(self, tmp_path):
        """队列含非法 UTF-8 字节时按读取失败处理，不覆盖原文件。"""
        config = _config(tmp_path)
        queue = tmp_path / ".notify_pending.json"
        queue.write_bytes(b"\xff")
        json_path = _write_article(tmp_path)
        assert notify.enqueue_bili_notification(
            config, "news_b", json_path, _outcome()
        ) is False
        assert queue.read_bytes() == b"\xff"

    def test_non_utf8_article_json_is_not_queued(self, tmp_path):
        config = _config(tmp_path)
        path = tmp_path / "news_bad.json"
        path.write_bytes(b"\xff")
        assert notify.enqueue_bili_notification(
            config, "news_bad", str(path), _outcome()
        ) is False
        assert _pending(tmp_path) == {}


class TestRecheck:
    def _queue(self, tmp_path, **entry_overrides):
        config = _config(tmp_path)
        json_path = _write_article(tmp_path)
        notify.enqueue_bili_notification(config, "news_a", json_path, _outcome(), now=5000)
        pending = _pending(tmp_path)
        pending["news_a"].update(entry_overrides)
        (tmp_path / ".notify_pending.json").write_text(
            json.dumps(pending, ensure_ascii=False), encoding="utf-8"
        )
        return config

    def test_approved_writes_inbox_and_clears_pending(self, tmp_path):
        config = self._queue(tmp_path)
        poster = FakePoster([_article(state=0, url="https://www.bilibili.com/opus/777")])
        result = notify.recheck_pending(config, poster=poster)

        assert result == {"checked": 1, "queued": 1, "pending": 0, "dropped": 0}
        inbox_file = tmp_path / "notify" / "inbox" / "news_a.txt"
        assert inbox_file.read_text(encoding="utf-8") == (
            "【B站专栏更新】\n发布标题\n\n摘要\n\nbilibili.com/opus/777"
        )
        assert _pending(tmp_path) == {}

    def test_state_1_also_counts_as_published(self, tmp_path):
        config = self._queue(tmp_path)
        poster = FakePoster([_article(state=1)])
        result = notify.recheck_pending(config, poster=poster)
        assert result["queued"] == 1
        assert (tmp_path / "notify" / "inbox" / "news_a.txt").is_file()

    def test_pending_review_keeps_entry_without_inbox(self, tmp_path):
        config = self._queue(tmp_path)
        poster = FakePoster([_article(state=-2, state_desc="待审核")])
        result = notify.recheck_pending(config, poster=poster)
        assert result == {"checked": 1, "queued": 0, "pending": 1, "dropped": 0}
        assert set(_pending(tmp_path)) == {"news_a"}
        assert not (tmp_path / "notify").exists()

    def test_rejected_and_deleted_are_dropped_without_inbox(self, tmp_path):
        for state in (-1, -4):
            config = self._queue(tmp_path)
            poster = FakePoster([_article(state=state, state_desc="未通过")])
            result = notify.recheck_pending(config, poster=poster)
            assert result["dropped"] == 1
            assert result["pending"] == 0
            assert _pending(tmp_path) == {}
            assert not (tmp_path / "notify").exists()

    def test_not_found_keeps_entry(self, tmp_path):
        config = self._queue(tmp_path)
        poster = FakePoster([_article(id=999, title="别的文章", state=1,
                                      url="https://www.bilibili.com/opus/111")])
        result = notify.recheck_pending(config, poster=poster)
        assert result["pending"] == 1
        assert set(_pending(tmp_path)) == {"news_a"}

    def test_list_error_keeps_entry(self, tmp_path):
        config = self._queue(tmp_path)
        poster = FakePoster(error=bili_poster.BiliError("列表接口失败"))
        result = notify.recheck_pending(config, poster=poster)
        assert result["pending"] == 1
        assert set(_pending(tmp_path)) == {"news_a"}

    def test_entry_replaced_during_list_query_is_not_delivered(self, tmp_path):
        """回查等待列表期间同 stem 已被新投稿替换：不能交付旧稿，也不能覆盖新条目。"""
        config = self._queue(tmp_path)
        new_entry = {
            "title": "新标题", "summary": "新摘要", "cv_id": 456,
            "url": "https://www.bilibili.com/opus/456", "submitted_at": 6000,
        }

        def replace_entry():
            (tmp_path / ".notify_pending.json").write_text(
                json.dumps({"news_a": new_entry}, ensure_ascii=False), encoding="utf-8"
            )

        poster = FakePoster([_article(state=0)], on_list=replace_entry)
        result = notify.recheck_pending(config, poster=poster)

        assert result["queued"] == 0
        assert result["pending"] == 1
        assert _pending(tmp_path) == {"news_a": new_entry}
        assert not (tmp_path / "notify" / "inbox" / "news_a.txt").exists()

    def test_concurrent_enqueue_is_preserved_on_save(self, tmp_path, monkeypatch):
        """回查处理期间其它进程新增的条目，在写回队列时不能被旧快照覆盖。"""
        config = self._queue(tmp_path)
        real_write = notify.write_inbox

        def write_and_enqueue(inbox_path, stem, text):
            ok = real_write(inbox_path, stem, text)
            queue = json.loads((tmp_path / ".notify_pending.json").read_text(encoding="utf-8"))
            queue["news_b"] = {
                "title": "新标题", "summary": "", "cv_id": 2,
                "url": "https://www.bilibili.com/opus/2", "submitted_at": 6000,
            }
            (tmp_path / ".notify_pending.json").write_text(
                json.dumps(queue, ensure_ascii=False), encoding="utf-8"
            )
            return ok

        monkeypatch.setattr(notify, "write_inbox", write_and_enqueue)
        result = notify.recheck_pending(config, poster=FakePoster([_article(state=0)]))

        assert result["queued"] == 1
        assert result["pending"] == 1
        assert set(_pending(tmp_path)) == {"news_b"}

    def test_unreadable_queue_is_left_untouched_on_recheck(self, tmp_path):
        config = _config(tmp_path)
        queue = tmp_path / ".notify_pending.json"
        queue.write_text("{not json", encoding="utf-8")
        result = notify.recheck_pending(config, poster=FakePoster([_article(state=0)]))
        assert result == {"checked": 0, "queued": 0, "pending": 0, "dropped": 0}
        assert queue.read_text(encoding="utf-8") == "{not json"

    def test_non_utf8_queue_does_not_break_has_pending_or_recheck(self, tmp_path):
        config = _config(tmp_path)
        queue = tmp_path / ".notify_pending.json"
        queue.write_bytes(b"\xff")
        assert notify.has_pending(str(tmp_path)) is False
        result = notify.recheck_pending(config, poster=FakePoster([_article(state=0)]))
        assert result == {"checked": 0, "queued": 0, "pending": 0, "dropped": 0}
        assert queue.read_bytes() == b"\xff"

    @pytest.mark.parametrize(
        ("cv_id", "url"),
        [
            (123, "https://www.bilibili.com/opus/999"),
            (None, "https://www.bilibili.com/opus/999"),
        ],
    )
    def test_known_identity_not_found_does_not_fall_back_to_title(self, tmp_path, cv_id, url):
        """已有 cv_id 或 URL 却查不到时保留队列，不能拿同标题的另一篇认领。"""
        config = self._queue(tmp_path, cv_id=cv_id, url=url)
        poster = FakePoster([_article(
            id=124, title="发布标题", state=0, created=5100,
            url="https://www.bilibili.com/opus/777",
        )])
        result = notify.recheck_pending(config, poster=poster)
        assert result["queued"] == 0
        assert result["pending"] == 1
        assert set(_pending(tmp_path)) == {"news_a"}
        assert not (tmp_path / "notify").exists()

    def test_entry_without_identity_is_not_claimed_by_title(self, tmp_path):
        """没有稿件编号/链接的队列条目不能靠标题+时间窗认领导致误推。"""
        config = self._queue(tmp_path, cv_id=None, url="")
        poster = FakePoster([_article(id=900, title="发布标题", state=0, created=5100)])
        result = notify.recheck_pending(config, poster=poster)
        assert result["queued"] == 0
        assert result["pending"] == 1
        assert set(_pending(tmp_path)) == {"news_a"}
        assert not (tmp_path / "notify").exists()

    def test_ambiguous_same_title_candidates_stay_pending(self, tmp_path):
        """同标题有多个候选时不能猜，错认会把另一篇的状态或链接推出去。"""
        config = self._queue(tmp_path, cv_id=None, url="")
        poster = FakePoster([
            _article(id=901, title="发布标题", state=0, created=5100),
            _article(id=902, title="发布标题", state=0, created=5200),
        ])
        result = notify.recheck_pending(config, poster=poster)
        assert result["queued"] == 0
        assert result["pending"] == 1
        assert set(_pending(tmp_path)) == {"news_a"}
        assert not (tmp_path / "notify").exists()

    def test_matches_opus_url_by_dyn_id_in_edit_url(self, tmp_path):
        config = self._queue(tmp_path, cv_id=None, url="https://www.bilibili.com/opus/999")
        poster = FakePoster([_article(
            id=1, title="别的标题", state=0, url="https://www.bilibili.com/opus/888",
            edit_url="https://member.bilibili.com/article?dyn_id=999", view_url="",
        )])
        result = notify.recheck_pending(config, poster=poster)
        assert result["queued"] == 1

    def test_does_not_match_url_by_substring(self, tmp_path):
        """999 不能命中 9999：否则会认领到另一篇文章并写错推送。"""
        config = self._queue(tmp_path, cv_id=None, url="https://www.bilibili.com/opus/999")
        poster = FakePoster([_article(
            id=1, title="别的标题", state=0,
            url="https://www.bilibili.com/opus/9999",
            edit_url="https://member.bilibili.com/article?dyn_id=9999", view_url="",
        )])
        result = notify.recheck_pending(config, poster=poster)
        assert result["pending"] == 1
        assert set(_pending(tmp_path)) == {"news_a"}
        assert not (tmp_path / "notify").exists()

    def test_existing_inbox_file_is_not_overwritten(self, tmp_path):
        config = self._queue(tmp_path)
        inbox = tmp_path / "notify" / "inbox"
        inbox.mkdir(parents=True)
        target = inbox / "news_a.txt"
        target.write_text("旧内容", encoding="utf-8")
        result = notify.recheck_pending(config, poster=FakePoster([_article(state=0)]))
        assert result["queued"] == 1
        assert target.read_text(encoding="utf-8") == "旧内容"
        assert _pending(tmp_path) == {}

    def test_inbox_write_failure_keeps_pending(self, tmp_path, monkeypatch):
        config = self._queue(tmp_path)

        def boom(*_args):
            raise OSError("磁盘满")

        monkeypatch.setattr(notify.os, "replace", boom)
        result = notify.recheck_pending(config, poster=FakePoster([_article(state=0)]))
        assert result["pending"] == 1
        assert set(_pending(tmp_path)) == {"news_a"}
        inbox = tmp_path / "notify" / "inbox"
        assert not any(path.name.endswith(".tmp") for path in inbox.iterdir())

    def test_symlink_target_is_rejected(self, tmp_path, monkeypatch):
        inbox = tmp_path / "notify" / "inbox"
        inbox.mkdir(parents=True)
        target = inbox / "news_a.txt"
        target.write_text("旧内容", encoding="utf-8")
        monkeypatch.setattr(notify.os.path, "islink", lambda path: str(path) == str(target))
        assert notify.write_inbox(str(inbox), "news_a", "新内容") is False
        assert target.read_text(encoding="utf-8") == "旧内容"

    def test_missing_cookie_skips_list_query(self, tmp_path, monkeypatch):
        config = self._queue(tmp_path)
        monkeypatch.delenv("BILI_SESSDATA", raising=False)
        monkeypatch.delenv("BILI_JCT", raising=False)
        result = notify.recheck_pending(config)
        assert result == {"checked": 1, "queued": 0, "pending": 1, "dropped": 0}
        assert set(_pending(tmp_path)) == {"news_a"}


class TestMainRecheckHook:
    def test_recheck_skipped_without_pending(self, tmp_path, monkeypatch):
        import main

        calls = []
        monkeypatch.setattr(notify, "recheck_pending", lambda config: calls.append(config))
        main._run_notify_recheck(_config(tmp_path))
        assert calls == []

    def test_recheck_called_with_pending(self, tmp_path, monkeypatch):
        import main

        config = _config(tmp_path)
        (tmp_path / ".notify_pending.json").write_text('{"news_a": {"title": "t"}}', encoding="utf-8")
        calls = []
        monkeypatch.setattr(notify, "recheck_pending", lambda cfg: calls.append(cfg) or {})
        main._run_notify_recheck(config)
        assert calls == [config]

    @pytest.mark.parametrize(
        ("publish", "dry_run", "scrape_only", "expected"),
        [
            ("all", False, False, True),
            ("bilibili", False, False, True),
            ("mcbbs", False, False, True),
            ("none", False, False, False),
            ("all", True, False, False),
            ("all", False, True, False),
        ],
    )
    def test_should_run_notify_recheck(self, publish, dry_run, scrape_only, expected):
        import main

        args = SimpleNamespace(publish=publish, dry_run=dry_run, scrape_only=scrape_only)
        assert main._should_run_notify_recheck(args) is expected
