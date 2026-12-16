"""test_main_bili.py — main.py 的 B站专栏发布编排

全部用假发帖器：不联网、不真投稿；断言编排行为（挑哪些篇、记什么账、什么时候停）。
"""
import json
import os
import sys

import pytest

import mcttk.cli as cli
import mcttk.pipeline.bili as main
from mcttk.publish.bili import poster as bili_poster

DRAFT = {
    "ok": True, "state_desc": "已保存草稿", "pending_review": False,
    "url": None, "edit_url": "https://member.bilibili.com/article-text/home?aid=1",
}
LIVE = {
    "ok": True, "state_desc": "已发布", "pending_review": False,
    "url": "https://www.bilibili.com/read/cv123", "edit_url": "",
}
REVIEW = {
    "ok": True, "state_desc": "待审核", "pending_review": True,
    "url": None, "edit_url": "https://member.bilibili.com/article-text/home?aid=2",
}
FAILED = {
    "ok": False, "state_desc": "", "pending_review": False,
    "url": None, "edit_url": "", "error": "code=-400 参数错误",
}


class FakeBiliPoster:
    """记录调用；outcomes 按顺序返回（不够时重复最后一个）。"""

    instances = []
    default_outcomes = [LIVE]
    login_error = None
    post_error = None

    def __init__(self, bili_config, http_config=None, session=None):
        self.cfg = bili_config
        self.http_cfg = http_config
        self.outcomes = list(FakeBiliPoster.default_outcomes)
        self.login_error = FakeBiliPoster.login_error
        self.post_error = FakeBiliPoster.post_error
        self.posted_stems = []
        self.html_paths = []
        self.cover_paths = []
        FakeBiliPoster.instances.append(self)

    def check_login(self):
        if self.login_error:
            raise RuntimeError(self.login_error)
        return {"isLogin": True, "mid": 1, "uname": "tester"}

    def post_news_file(self, stem, json_path, html_path, cover_path=None):
        self.posted_stems.append(stem)
        self.html_paths.append(html_path)
        self.cover_paths.append(cover_path)
        if self.post_error:
            raise self.post_error
        index = min(len(self.posted_stems) - 1, len(self.outcomes) - 1)
        return self.outcomes[index]


@pytest.fixture(autouse=True)
def fake_poster(monkeypatch):
    FakeBiliPoster.instances = []
    FakeBiliPoster.default_outcomes = [LIVE]
    FakeBiliPoster.login_error = None
    FakeBiliPoster.post_error = None
    monkeypatch.setattr(bili_poster, "BilibiliPoster", FakeBiliPoster)
    monkeypatch.setattr(main.time, "sleep", lambda *_: None)


@pytest.fixture(autouse=True)
def bili_credentials(monkeypatch):
    """默认给一套能用的 cookie：没凭据时 run_*_bili 会整段跳过，用例就没得测了。"""
    monkeypatch.setenv("BILI_SESSDATA", "sess-data")
    monkeypatch.setenv("BILI_JCT", "csrf-token")


@pytest.fixture
def save_dir(tmp_path, monkeypatch):
    directory = tmp_path / "output"
    directory.mkdir()
    monkeypatch.setattr(main, "_load_modules_config", lambda: None)
    return directory


def _make_config(save_dir, *, enabled=True, **bili_overrides):
    bili = {
        "enabled": enabled,
        "cookie_file": "",
        "submit": "draft",
        "category_id": 26,
        "max_per_run": 0,
        "interval_seconds": 0,
        "title_suffix": " [AI翻译]",
        "max_title_chars": 80,
    }
    bili.update(bili_overrides)
    return {
        "output": {"save_dir": str(save_dir)},
        "http": {},
        "mcbbs": {"enabled": False},
        "bilibili": bili,
    }


def _write_article(save_dir, stem, *, with_html=True, with_opus=False,
                   title="Title", source=None):
    json_path = save_dir / f"{stem}.json"
    meta = {
        "title": title,
        "translated_title": "标题",
        "blocks": [{"type": "p", "source_text": "Hello", "translated_text": "你好", "meta": {}}],
    }
    if source:
        meta["source"] = source
    json_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    (save_dir / f"{stem}.txt").write_text("bbcode", encoding="utf-8")
    if with_html:
        (save_dir / f"{stem}.html").write_text("<p>你好</p>", encoding="utf-8")
    if with_opus:
        (save_dir / f"{stem}.opus.json").write_text(
            json.dumps({"paragraphs": [{"para_type": 1, "format": {"indent": {}}, "text": {"nodes": []}}]},
                       ensure_ascii=False),
            encoding="utf-8",
        )
    return (stem, str(save_dir / f"{stem}.txt"), str(json_path))


def _state(save_dir):
    path = save_dir / ".posted_bili.json"
    if not path.is_file():
        return set()
    return set(json.loads(path.read_text(encoding="utf-8")))


def _failures(save_dir):
    path = save_dir / ".bili_failures.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


# ── run_post_bili ────────────────────────────────────

class TestRunPostBili:
    def test_disabled_skips_before_login(self, save_dir):
        item = _write_article(save_dir, "news_a")

        result = main.run_post_bili([item], _make_config(save_dir, enabled=False))

        assert result == {"success": 0, "failed": 0, "pending_review": 0, "urls": [], "drafts": []}
        assert FakeBiliPoster.instances == []

    def test_draft_recorded_with_edit_url(self, save_dir):
        FakeBiliPoster.default_outcomes = [DRAFT]
        item = _write_article(save_dir, "news_a")

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["success"] == 1
        assert result["drafts"] == [DRAFT["edit_url"]]
        assert result["urls"] == []
        assert _state(save_dir) == {"news_a"}

    def test_live_url_and_pending_review_counted(self, save_dir):
        FakeBiliPoster.default_outcomes = [LIVE, REVIEW]
        items = [_write_article(save_dir, "news_a"), _write_article(save_dir, "news_b")]

        result = main.run_post_bili(items, _make_config(save_dir))

        assert result["success"] == 2
        assert result["urls"] == [LIVE["url"]]
        assert result["pending_review"] == 1

    def test_already_posted_is_skipped(self, save_dir):
        item = _write_article(save_dir, "news_a")
        (save_dir / ".posted_bili.json").write_text('["news_a"]', encoding="utf-8")

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["success"] == 0
        assert FakeBiliPoster.instances == []

    def test_first_enable_seeds_existing_articles(self, save_dir):
        _write_article(save_dir, "news_old")
        item = _write_article(save_dir, "news_new")

        main.run_post_bili([item], _make_config(save_dir))

        # 历史文章被标记为已投稿，本次新文章正常投出去
        assert _state(save_dir) == {"news_old", "news_new"}
        assert FakeBiliPoster.instances[0].posted_stems == ["news_new"]

    def test_baseline_written_even_without_new_articles(self, save_dir):
        """升级后第一次运行可能没抓到新文章，基线也要落盘，别等到下次才记账。"""
        _write_article(save_dir, "news_old")

        result = main.run_post_bili([], _make_config(save_dir))

        assert result["success"] == 0
        assert FakeBiliPoster.instances == []
        assert _state(save_dir) == {"news_old"}

    def test_login_failure_marks_whole_batch_failed(self, save_dir):
        FakeBiliPoster.login_error = "cookie 已失效"
        items = [_write_article(save_dir, "news_a"), _write_article(save_dir, "news_b")]

        result = main.run_post_bili(items, _make_config(save_dir))

        assert result["failed"] == 2
        assert result["success"] == 0
        assert _state(save_dir) == set()
        assert FakeBiliPoster.instances[0].posted_stems == []

    def test_max_per_run_caps_queue(self, save_dir):
        items = [_write_article(save_dir, f"news_{i}") for i in range(3)]

        result = main.run_post_bili(items, _make_config(save_dir, max_per_run=1))

        assert result["success"] == 1
        assert FakeBiliPoster.instances[0].posted_stems == ["news_0"]
        assert _state(save_dir) == {"news_0"}

    def test_failed_outcome_not_recorded(self, save_dir):
        FakeBiliPoster.default_outcomes = [FAILED]
        item = _write_article(save_dir, "news_a")

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["failed"] == 1
        assert _state(save_dir) == set()

    def test_failed_runtime_article_is_retried_next_run(self, save_dir):
        FakeBiliPoster.default_outcomes = [FAILED, LIVE, LIVE]
        item = _write_article(save_dir, "news_a")

        main.run_post_bili([item], _make_config(save_dir))

        assert _failures(save_dir)["news_a"]["state"] == "retry"
        assert _failures(save_dir)["news_a"]["attempts"] == 1

        # 下一轮只抓到新文章 B，A 仍应作为运行期失败记录自动补投
        FakeBiliPoster.default_outcomes = [LIVE, LIVE]
        item_b = _write_article(save_dir, "news_b")
        result = main.run_post_bili([item_b], _make_config(save_dir))

        assert result["success"] == 2
        assert FakeBiliPoster.instances[-1].posted_stems == ["news_b", "news_a"]
        assert _state(save_dir) == {"news_a", "news_b"}
        assert "news_a" not in _failures(save_dir)

    def test_failed_article_retry_stops_after_max_attempts(self, save_dir):
        FakeBiliPoster.default_outcomes = [FAILED]
        item = _write_article(save_dir, "news_a")

        main.run_post_bili([item], _make_config(save_dir))
        config = _make_config(save_dir)
        config["retry"] = {"bili_publish_max_attempts": 2}
        main.run_post_bili([], config)
        main.run_post_bili([], config)

        failure = _failures(save_dir)["news_a"]
        assert failure["attempts"] == 2
        assert failure["state"] == "gave_up"
        assert len(FakeBiliPoster.instances) == 2

    def test_unknown_outcome_is_not_auto_retried(self, save_dir):
        FakeBiliPoster.default_outcomes = [{**FAILED, "unknown": True}]
        item = _write_article(save_dir, "news_a")

        main.run_post_bili([item], _make_config(save_dir))
        main.run_post_bili([], _make_config(save_dir))

        assert _failures(save_dir)["news_a"]["state"] == "unknown"
        assert len(FakeBiliPoster.instances) == 1

    def test_unconfirmed_exception_keeps_unknown_and_blocks_retry(self, save_dir):
        FakeBiliPoster.post_error = ValueError("aid 无法解析")
        item = _write_article(save_dir, "news_a")

        result = main.run_post_bili([item], _make_config(save_dir))
        main.run_post_bili([], _make_config(save_dir))

        assert result["failed"] == 1
        assert _failures(save_dir)["news_a"]["state"] == "unknown"
        assert _state(save_dir) == set()
        assert len(FakeBiliPoster.instances) == 1

    def test_full_flow_skips_processed_article_with_unknown_state(self, save_dir):
        """采集状态被重置后同一 stem 再进入 processed，也不能绕过 unknown 禁重投。"""
        item = _write_article(save_dir, "news_a")
        (save_dir / ".posted_bili.json").write_text("[]", encoding="utf-8")
        (save_dir / ".bili_failures.json").write_text(json.dumps({
            "news_a": {"attempts": 1, "state": "unknown", "last_error": "结果不明"},
        }), encoding="utf-8")

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["success"] == 0
        assert all(inst.posted_stems == [] for inst in FakeBiliPoster.instances)
        assert _state(save_dir) == set()

    def test_attempt_marker_is_persisted_before_submit(self, save_dir, monkeypatch):
        item = _write_article(save_dir, "news_a")
        seen = []
        real_save = main._save_bili_failures

        def spy(directory, failures):
            seen.append({stem: dict(record) for stem, record in failures.items()})
            return real_save(directory, failures)

        monkeypatch.setattr(main, "_save_bili_failures", spy)

        main.run_post_bili([item], _make_config(save_dir))

        assert seen, "提交前必须先写失败账本"
        assert seen[0]["news_a"]["state"] == "unknown"
        assert _state(save_dir) == {"news_a"}

    def test_marker_write_failure_blocks_submission(self, save_dir, monkeypatch):
        item = _write_article(save_dir, "news_a")

        def boom(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(main, "_save_bili_failures", boom)

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["failed"] == 1
        assert all(inst.posted_stems == [] for inst in FakeBiliPoster.instances)
        assert _state(save_dir) == set()

    def test_failed_first_run_is_not_seeded_as_history(self, save_dir):
        FakeBiliPoster.default_outcomes = [FAILED, LIVE, LIVE]
        item = _write_article(save_dir, "news_a")

        main.run_post_bili([item], _make_config(save_dir))

        # 基线文件已经存在（内容 []），下一轮抓到的 B 不能把失败的 A 种子成历史
        FakeBiliPoster.default_outcomes = [LIVE, LIVE]
        item_b = _write_article(save_dir, "news_b")
        main.run_post_bili([item_b], _make_config(save_dir))

        assert FakeBiliPoster.instances[-1].posted_stems == ["news_b", "news_a"]
        assert _state(save_dir) == {"news_a", "news_b"}

    def test_missing_html_is_generated_on_demand(self, save_dir, monkeypatch):
        item = _write_article(save_dir, "news_a", with_html=False)
        created = []

        def fake_convert(json_path, output_prefix=None, modules_config=None, max_body_chars=None,
                         keep_bilingual_headings=None):
            path = output_prefix + ".html"
            with open(path, "w", encoding="utf-8") as f:
                f.write("<p>现场生成</p>")
            created.append(path)
            return path

        monkeypatch.setattr(main, "convert_bili_html_file", fake_convert)

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["success"] == 1
        assert created == [str(save_dir / "news_a.html")]
        assert FakeBiliPoster.instances[0].html_paths[0].endswith("news_a.html")

    def test_stale_html_is_regenerated(self, save_dir, monkeypatch):
        """JSON 比产物新（重译 / 改标题）时必须重渲，否则投出去的是旧正文。"""
        item = _write_article(save_dir, "news_a")
        created = []

        def fake_convert(json_path, output_prefix=None, modules_config=None, max_body_chars=None,
                         keep_bilingual_headings=None):
            path = output_prefix + ".html"
            with open(path, "w", encoding="utf-8") as f:
                f.write("<p>新正文</p>")
            created.append(path)
            return path

        monkeypatch.setattr(main, "convert_bili_html_file", fake_convert)
        html_path = save_dir / "news_a.html"
        old = html_path.stat().st_mtime - 60
        os.utime(html_path, (old, old))

        result = main.run_post_bili([item], _make_config(save_dir))

        assert created == [str(save_dir / "news_a.html")]
        assert result["success"] == 1

    def test_fresh_html_is_reused(self, save_dir, monkeypatch):
        item = _write_article(save_dir, "news_a")
        called = []
        monkeypatch.setattr(main, "convert_bili_html_file", lambda *a, **k: called.append(1))

        result = main.run_post_bili([item], _make_config(save_dir))

        assert called == []
        assert result["success"] == 1

    def test_html_generation_failure_marks_failure(self, save_dir, monkeypatch):
        item = _write_article(save_dir, "news_bad", with_html=False)

        def boom(*_args, **_kwargs):
            raise RuntimeError("转换炸了")

        monkeypatch.setattr(main, "convert_bili_html_file", boom)

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["failed"] == 1
        assert FakeBiliPoster.instances[0].posted_stems == []

    def test_interval_sleeps_between_posts_only(self, save_dir, monkeypatch):
        items = [_write_article(save_dir, "news_a"), _write_article(save_dir, "news_b")]
        slept = []
        monkeypatch.setattr(main.time, "sleep", slept.append)

        main.run_post_bili(items, _make_config(save_dir, interval_seconds=7))

        assert slept == [7]  # 两篇之间睡一次，最后一篇之后不睡

    def test_opus_renderer_posts_opus_artifact(self, save_dir):
        item = _write_article(save_dir, "news_a", with_html=False, with_opus=True)

        result = main.run_post_bili([item], _make_config(save_dir, renderer="opus"))

        assert result["success"] == 1
        assert FakeBiliPoster.instances[0].html_paths[0].endswith("news_a.opus.json")

    def test_opus_artifact_generated_on_demand(self, save_dir, monkeypatch):
        item = _write_article(save_dir, "news_a", with_html=False, with_opus=False)
        created = []

        def fake_convert(json_path, output_prefix=None, modules_config=None, max_body_chars=None,
                         keep_bilingual_headings=None):
            path = output_prefix + ".opus.json"
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"paragraphs": []}, f)
            created.append(path)
            return path

        monkeypatch.setattr(main, "convert_bili_opus_file", fake_convert)

        result = main.run_post_bili([item], _make_config(save_dir, renderer="opus"))

        assert result["success"] == 1
        assert created == [str(save_dir / "news_a.opus.json")]
        assert FakeBiliPoster.instances[0].html_paths[0].endswith("news_a.opus.json")

    def test_oversized_artifact_is_regenerated(self, save_dir, monkeypatch):
        """老产物字数超过上限（旧版本 / 旧规则生成）要重渲，否则投出去会被 B站 拒稿。"""
        item = _write_article(save_dir, "news_a", with_opus=True)
        oversized = {"paragraphs": [{
            "para_type": 1, "format": {"indent": {}},
            "text": {"nodes": [{"node_type": 1, "word": {"words": "长" * 200}}]},
        }]}
        (save_dir / "news_a.opus.json").write_text(
            json.dumps(oversized, ensure_ascii=False), encoding="utf-8")
        # 产物比 JSON 新：只有「超限」这一条能触发重渲
        old = (save_dir / "news_a.json").stat().st_mtime - 60
        os.utime(save_dir / "news_a.json", (old, old))
        created = []

        def fake_convert(json_path, output_prefix=None, modules_config=None, max_body_chars=None,
                         keep_bilingual_headings=None):
            # 真的写一份合规产物：只断言「调用过」的话，产物没被替换测试也会绿
            path = output_prefix + ".opus.json"
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"paragraphs": [{
                    "para_type": 1, "format": {"indent": {}},
                    "text": {"nodes": [{"node_type": 1, "word": {"words": "短"}}]},
                }]}, f, ensure_ascii=False)
            created.append(max_body_chars)
            return path

        monkeypatch.setattr(main, "convert_bili_opus_file", fake_convert)

        result = main.run_post_bili(
            [item], _make_config(save_dir, renderer="opus", max_body_chars=50)
        )

        assert result["success"] == 1
        assert created == [50]
        posted = FakeBiliPoster.instances[0].html_paths[0]
        assert not main._bili_content_oversize(posted, "opus", 50), "投出去的产物必须已在上限内"

    def test_keep_headings_passed_to_convert(self, save_dir, monkeypatch):
        """配置里的免裁小节要一路传到转换入口，否则改配置不生效。"""
        item = _write_article(save_dir, "news_a", with_html=False)
        seen = []

        def fake_convert(json_path, output_prefix=None, modules_config=None, max_body_chars=None,
                         keep_bilingual_headings=None):
            seen.append(keep_bilingual_headings)
            path = output_prefix + ".html"
            with open(path, "w", encoding="utf-8") as f:
                f.write("<p>现场生成</p>")
            return path

        monkeypatch.setattr(main, "convert_bili_html_file", fake_convert)

        result = main.run_post_bili(
            [item], _make_config(save_dir, keep_bilingual_headings=["Get the Release"])
        )

        assert result["success"] == 1
        assert seen == [["Get the Release"]]

    def test_keep_headings_falls_back_to_empty_on_bad_config(self):
        assert main._bili_keep_headings({"bilibili": {"keep_bilingual_headings": "Get the Release"}}) == []
        assert main._bili_keep_headings({"bilibili": {"keep_bilingual_headings": None}}) == []
        assert main._bili_keep_headings(
            {"bilibili": {"keep_bilingual_headings": [" A ", ""]}}
        ) == ["A"]

    def test_oversized_artifact_reused_when_limit_disabled(self, save_dir, monkeypatch):
        """max_body_chars = 0 表示不限，老产物照样直接用（不白跑一次转换）。"""
        item = _write_article(save_dir, "news_a", with_opus=True)
        (save_dir / "news_a.opus.json").write_text(json.dumps({"paragraphs": [{
            "para_type": 1, "format": {"indent": {}},
            "text": {"nodes": [{"node_type": 1, "word": {"words": "长" * 200}}]},
        }]}, ensure_ascii=False), encoding="utf-8")
        old = (save_dir / "news_a.json").stat().st_mtime - 60
        os.utime(save_dir / "news_a.json", (old, old))
        called = []
        monkeypatch.setattr(main, "convert_bili_opus_file", lambda *a, **k: called.append(1))

        result = main.run_post_bili(
            [item], _make_config(save_dir, renderer="opus", max_body_chars=0)
        )

        assert result["success"] == 1
        assert called == []

    def test_none_limit_still_detects_oversize(self, save_dir, monkeypatch):
        """上限配成 null 时，检查要与转换器同一口径（默认 100000），不能当「不限」。"""
        monkeypatch.setattr(main, "MAX_BODY_CHARS", 50)
        path = save_dir / "news_a.opus.json"
        path.write_text(json.dumps({"paragraphs": [{
            "para_type": 1, "format": {"indent": {}},
            "text": {"nodes": [{"node_type": 1, "word": {"words": "长" * 200}}]},
        }]}, ensure_ascii=False), encoding="utf-8")

        assert main._bili_content_oversize(str(path), "opus", None) is True

    def test_negative_limit_falls_back_to_default(self):
        """负数不是「不限」（只有 0 是），按配错处理交给默认上限。"""
        assert main._bili_body_limit({"bilibili": {"max_body_chars": -1}}) is None
        assert main._bili_body_limit({"bilibili": {"max_body_chars": 0}}) == 0

    def test_malformed_artifact_does_not_stop_queue(self, save_dir):
        """产物能解析但不是段落结构时只跳过检查，不能把后面排队的一起带下去。"""
        first = _write_article(save_dir, "news_a", with_opus=True)
        second = _write_article(save_dir, "news_b", with_opus=True)
        (save_dir / "news_a.opus.json").write_text(
            json.dumps({"paragraphs": ["不是段落", 42]}, ensure_ascii=False), encoding="utf-8")

        result = main.run_post_bili([first, second], _make_config(save_dir, renderer="opus"))

        assert result["failed"] == 0
        assert FakeBiliPoster.instances[0].posted_stems == ["news_a", "news_b"]

    def test_renderer_defaults_to_html(self):
        assert main._bili_renderer({"bilibili": {"renderer": "weird"}}) == "html"
        assert main._bili_renderer({"bilibili": {}}) == "html"
        assert main._bili_renderer({"bilibili": {"renderer": "OPUS"}}) == "opus"
        assert main._bili_content_suffix("opus") == ".opus.json"
        assert main._bili_content_suffix("html") == ".html"

    def test_cover_image_passed_when_present(self, save_dir):
        item = _write_article(save_dir, "news_a")
        (save_dir / "news_a.jpg").write_bytes(b"\xff\xd8\xff")

        main.run_post_bili([item], _make_config(save_dir))

        assert FakeBiliPoster.instances[0].cover_paths[0].endswith("news_a.jpg")

    def test_bad_max_per_run_and_interval_do_not_crash(self, save_dir):
        item = _write_article(save_dir, "news_a")

        result = main.run_post_bili(
            [item], _make_config(save_dir, max_per_run="oops", interval_seconds="oops")
        )

        assert result["success"] == 1


class TestPendingBiliRetries:
    def test_only_retry_state_is_auto_resumed(self, save_dir):
        _write_article(save_dir, "news_a")
        config = _make_config(save_dir)
        (save_dir / ".bili_failures.json").write_text(
            json.dumps({"news_a": {"attempts": 1, "state": "retry"}}), encoding="utf-8",
        )
        assert main._has_pending_bili_retries(config) is True

        for state in ("unknown", "gave_up"):
            (save_dir / ".bili_failures.json").write_text(
                json.dumps({"news_a": {"attempts": 1, "state": state}}), encoding="utf-8",
            )
            assert main._has_pending_bili_retries(config) is False

        (save_dir / ".bili_failures.json").write_text(
            json.dumps({"news_a": {"attempts": 1, "state": "retry"}}), encoding="utf-8",
        )
        assert main._has_pending_bili_retries(_make_config(save_dir, enabled=False)) is False


class TestCorruptFailureLedger:
    def test_full_flow_stops_without_posting(self, save_dir):
        item = _write_article(save_dir, "news_a")
        ledger = save_dir / ".bili_failures.json"
        ledger.write_text("{broken", encoding="utf-8")

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["success"] == 0
        assert FakeBiliPoster.instances == []
        assert ledger.read_text(encoding="utf-8") == "{broken", "坏账本必须原样保留，不能被空记录覆盖"

    def test_post_only_stops_without_posting(self, save_dir):
        _write_article(save_dir, "news_a")
        (save_dir / ".posted_bili.json").write_text("[]", encoding="utf-8")
        ledger = save_dir / ".bili_failures.json"
        ledger.write_text("[]", encoding="utf-8")

        result = main.run_post_only_bili(_make_config(save_dir))

        assert result["success"] == 0
        assert FakeBiliPoster.instances == []
        assert ledger.read_text(encoding="utf-8") == "[]"

    def test_pending_retries_check_fails_closed(self, save_dir):
        (save_dir / ".bili_failures.json").write_text("{broken", encoding="utf-8")

        assert main._has_pending_bili_retries(_make_config(save_dir)) is True


class TestCliBiliDispatch:
    def _run_cli(self, monkeypatch, config, argv):
        monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
        monkeypatch.setattr(cli, "load_main_config", lambda: config)
        monkeypatch.setattr(cli, "_log_config_summary", lambda *a, **k: None)
        monkeypatch.setattr(cli, "_log_runtime_selfcheck", lambda *a, **k: None)
        monkeypatch.setattr(cli, "_should_run_notify_recheck", lambda args: False)
        monkeypatch.setattr(cli, "log_section", lambda *a, **k: None)
        monkeypatch.setattr(cli, "log_info", lambda *a, **k: None)
        monkeypatch.setattr(cli, "log_warning", lambda *a, **k: None)
        monkeypatch.setattr(cli, "log_error", lambda *a, **k: None)
        monkeypatch.setattr(cli, "elapsed_since", lambda *a, **k: "0s")
        monkeypatch.setattr(cli, "load_dotenv", lambda *a, **k: None)
        monkeypatch.setattr(cli.io, "TextIOWrapper", lambda *a, **k: sys.stdout)
        monkeypatch.setattr(cli, "run_scrape", lambda *a, **k: [])
        monkeypatch.setattr(sys, "argv", ["mcttk", *argv])
        return cli.main()

    def test_retry_queue_triggers_publish_without_new_articles(self, save_dir, monkeypatch):
        """没有新文章、MCBBS 也没有待办时，B站 retry 队列仍要能通过 CLI 自动补投。"""
        _write_article(save_dir, "news_a")
        (save_dir / ".posted_bili.json").write_text("[]", encoding="utf-8")
        (save_dir / ".bili_failures.json").write_text(json.dumps({
            "news_a": {"attempts": 1, "state": "retry", "last_error": "code=-400", "updated_at": 1},
        }), encoding="utf-8")
        config = _make_config(save_dir)
        config["openai_compat"] = {"api_key": "test", "host": "api.test"}
        FakeBiliPoster.default_outcomes = [LIVE]

        self._run_cli(monkeypatch, config, ["--publish", "bilibili"])

        assert FakeBiliPoster.instances
        assert FakeBiliPoster.instances[0].posted_stems == ["news_a"]
        assert _state(save_dir) == {"news_a"}


# ── run_post_only_bili ───────────────────────────────

class TestPublishFilters:
    """专栏投放过滤：只投版本发布类，不搬 feedback 与快讯。"""

    FILTERS = {
        "publish_types": ["java_snapshot", "java_release", "bedrock_release"],
        "exclude_sources": ["feedback"],
    }

    def test_feedback_source_skipped(self, save_dir):
        item = _write_article(save_dir, "news_fb", title="Minecraft 1.21.5", source="feedback")

        result = main.run_post_bili([item], _make_config(save_dir, **self.FILTERS))

        assert result["success"] == 0
        # 全被过滤时连登录都不该尝试
        assert FakeBiliPoster.instances == []

    def test_non_version_type_skipped(self, save_dir):
        """官方 API 的快讯（类型落到 other）不投专栏。"""
        item = _write_article(
            save_dir, "news_spotlight",
            title="Marketplace Spotlight: The Sound Effects Edition",
            source="minecraft_api",
        )

        result = main.run_post_bili([item], _make_config(save_dir, **self.FILTERS))

        assert result["success"] == 0
        assert FakeBiliPoster.instances == []

    def test_version_article_posted(self, save_dir):
        item = _write_article(
            save_dir, "news_snap", title="Minecraft 26.4 Snapshot 8", source="version_manifest",
        )

        result = main.run_post_bili([item], _make_config(save_dir, **self.FILTERS))

        assert result["success"] == 1
        assert FakeBiliPoster.instances[0].posted_stems == ["news_snap"]

    def test_empty_filters_post_everything(self, save_dir):
        item = _write_article(save_dir, "news_fb", title="Shop Update", source="feedback")

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["success"] == 1

    def test_skip_reason_helpers(self, save_dir):
        feedback = _write_article(save_dir, "news_fb", title="Minecraft 1.21.5", source="feedback")
        snapshot = _write_article(save_dir, "news_snap", title="Minecraft 26.4 Snapshot 8",
                                  source="version_manifest")

        assert "feedback" in main._bili_skip_reason(feedback[2], self.FILTERS)
        assert main._bili_skip_reason(snapshot[2], self.FILTERS) is None
        assert main._bili_skip_reason(snapshot[2], {"publish_types": ["other"]})

    def test_filter_queue_keeps_order_and_logs(self, save_dir):
        ok = _write_article(save_dir, "news_snap", title="Minecraft 26.4 Snapshot 8",
                            source="version_manifest")
        bad = _write_article(save_dir, "news_fb", title="Minecraft 1.21.5", source="feedback")

        kept = main._filter_bili_queue([bad, ok], self.FILTERS)

        assert [item[0] for item in kept] == ["news_snap"]

    def test_unreadable_json_is_kept(self, save_dir):
        """元数据读不出来时不替用户做决定：照旧投，失败由投稿阶段报。"""
        item = ("news_broken", str(save_dir / "news_broken.txt"), str(save_dir / "news_broken.json"))

        assert main._filter_bili_queue([item], self.FILTERS) == [item]

    def test_non_utf8_json_does_not_abort_filter(self, save_dir):
        broken = save_dir / "news_bad.json"
        broken.write_bytes(b"\xff")
        item = ("news_bad", str(save_dir / "news_bad.txt"), str(broken))

        assert main._filter_bili_queue([item], self.FILTERS) == [item]

    def test_non_object_json_is_skipped(self, save_dir):
        """能解析但不是对象的是产物，不是文章：跳过这一篇，不能让整批崩。"""
        bad = save_dir / "news_arr.json"
        bad.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        item = ("news_arr", str(save_dir / "news_arr.txt"), str(bad))

        assert main._filter_bili_queue([item], self.FILTERS) == []


class TestRunPostOnlyBili:
    def test_posts_unposted_articles(self, save_dir):
        _write_article(save_dir, "news_a")
        _write_article(save_dir, "news_b")
        (save_dir / ".posted_bili.json").write_text('["news_b"]', encoding="utf-8")
        (save_dir / ".state.json").write_text("{}", encoding="utf-8")

        result = main.run_post_only_bili(_make_config(save_dir))

        assert result["success"] == 1
        assert FakeBiliPoster.instances[0].posted_stems == ["news_a"]
        assert _state(save_dir) == {"news_a", "news_b"}

    def test_disabled(self, save_dir):
        result = main.run_post_only_bili(_make_config(save_dir, enabled=False))
        assert result["success"] == 0
        assert FakeBiliPoster.instances == []

    def test_empty_output(self, save_dir):
        result = main.run_post_only_bili(_make_config(save_dir))
        assert result["success"] == 0
        assert FakeBiliPoster.instances == []


class TestRunPostOnlyBiliBaseline:
    """升级到带专栏的版本后：第一次运行只记账不投，别把积压的历史整批刷出去。"""

    def test_first_run_marks_archive_without_posting(self, save_dir):
        _write_article(save_dir, "news_old_a")
        _write_article(save_dir, "news_old_b", with_opus=True)  # 产物不算文章

        result = main.run_post_only_bili(_make_config(save_dir))

        assert result["success"] == 0
        assert FakeBiliPoster.instances == []
        assert _state(save_dir) == {"news_old_a", "news_old_b"}

    def test_empty_state_file_is_initialized_not_reseeded(self, save_dir):
        """[] 只表示「基线已建、当时没有历史」，不能把后来所有文章重新种子成历史。"""
        _write_article(save_dir, "news_a")
        (save_dir / ".posted_bili.json").write_text("[]", encoding="utf-8")

        result = main.run_post_only_bili(_make_config(save_dir))

        assert result["success"] == 1
        assert FakeBiliPoster.instances[0].posted_stems == ["news_a"]
        assert _state(save_dir) == {"news_a"}

    def test_next_run_posts_only_new_articles(self, save_dir):
        _write_article(save_dir, "news_old")
        main.run_post_only_bili(_make_config(save_dir))
        _write_article(save_dir, "news_new")

        result = main.run_post_only_bili(_make_config(save_dir))

        assert result["success"] == 1
        assert FakeBiliPoster.instances[-1].posted_stems == ["news_new"]
        assert _state(save_dir) == {"news_old", "news_new"}

    def test_respects_max_per_run(self, save_dir):
        (save_dir / ".posted_bili.json").write_text('["news_done"]', encoding="utf-8")
        for index in range(3):
            _write_article(save_dir, f"news_{index}")

        result = main.run_post_only_bili(_make_config(save_dir, max_per_run=1))

        assert result["success"] == 1
        assert FakeBiliPoster.instances[0].posted_stems == ["news_0"]
        assert _state(save_dir) == {"news_done", "news_0"}

    def test_opus_artifact_not_queued(self, save_dir):
        """news_xxx.opus.json 也是 news_*.json，但它是产物，不能当文章排进队列。"""
        _write_article(save_dir, "news_a", with_opus=True)
        (save_dir / ".posted_bili.json").write_text('["news_done"]', encoding="utf-8")

        result = main.run_post_only_bili(_make_config(save_dir))

        assert result["success"] == 1
        assert result["failed"] == 0
        assert _state(save_dir) == {"news_done", "news_a"}

    def test_backfill_skips_baseline(self, save_dir):
        """--bili-backfill：明确要补投历史时，不做基线，直接按已投稿记录补。"""
        _write_article(save_dir, "news_old_a")
        _write_article(save_dir, "news_old_b")

        result = main.run_post_only_bili(_make_config(save_dir), backfill=True)

        assert result["success"] == 2
        assert FakeBiliPoster.instances[0].posted_stems == ["news_old_a", "news_old_b"]
        assert _state(save_dir) == {"news_old_a", "news_old_b"}


class TestBiliCredentials:
    """没配 cookie 时整段跳过专栏：这不是失败，别每次都刷一屏错误。"""

    @pytest.fixture(autouse=True)
    def no_env_cookies(self, monkeypatch):
        monkeypatch.delenv("BILI_SESSDATA", raising=False)
        monkeypatch.delenv("BILI_JCT", raising=False)

    def test_post_only_skips_without_cookies(self, save_dir):
        _write_article(save_dir, "news_a")

        result = main.run_post_only_bili(_make_config(save_dir))

        assert result == {"success": 0, "failed": 0, "pending_review": 0, "urls": [], "drafts": []}
        assert FakeBiliPoster.instances == []
        assert _state(save_dir) == set()  # 没凭据就不写基线

    def test_full_run_skips_without_cookies(self, save_dir):
        item = _write_article(save_dir, "news_a")

        result = main.run_post_bili([item], _make_config(save_dir))

        assert result["failed"] == 0
        assert FakeBiliPoster.instances == []

    def test_cookie_file_used_when_env_is_empty(self, save_dir, monkeypatch):
        """Docker Compose 会把未设置的变量传成空串，空串要回落到 cookie 文件。"""
        monkeypatch.setenv("BILI_SESSDATA", "")
        monkeypatch.setenv("BILI_JCT", "")
        cookie_file = save_dir / "bili_cookies.json"
        cookie_file.write_text(json.dumps({"SESSDATA": "s", "bili_jct": "c"}), encoding="utf-8")
        item = _write_article(save_dir, "news_a")

        result = main.run_post_bili([item], _make_config(save_dir, cookie_file=str(cookie_file)))

        assert result["success"] == 1


# ── 群推送待审核队列 ──────────────────────────────────

class TestNotifyQueue:
    def _config(self, save_dir):
        config = _make_config(save_dir)
        config["notify"] = {"enabled": True, "inbox_dir": "notify/inbox", "summary_max_chars": 200}
        return config

    def test_published_outcome_queues_pending_notify(self, save_dir):
        item = _write_article(save_dir, "news_a")
        FakeBiliPoster.default_outcomes = [
            {**LIVE, "submit_mode": "publish", "identity_confirmed": True}
        ]

        result = main.run_post_bili([item], self._config(save_dir))

        assert result["success"] == 1
        pending = json.loads((save_dir / ".notify_pending.json").read_text(encoding="utf-8"))
        assert "news_a" in pending
        assert not (save_dir / "notify").exists()

    def test_draft_outcome_not_queued(self, save_dir):
        item = _write_article(save_dir, "news_a")
        FakeBiliPoster.default_outcomes = [{**DRAFT, "submit_mode": "draft"}]

        main.run_post_bili([item], self._config(save_dir))

        assert not (save_dir / ".notify_pending.json").exists()

    def test_review_outcome_queued_for_next_round(self, save_dir):
        item = _write_article(save_dir, "news_a")
        FakeBiliPoster.default_outcomes = [
            {**REVIEW, "submit_mode": "publish", "cv_id": 5, "identity_confirmed": True}
        ]

        main.run_post_bili([item], self._config(save_dir))

        pending = json.loads((save_dir / ".notify_pending.json").read_text(encoding="utf-8"))
        assert pending["news_a"]["platforms"]["bili"]["cv_id"] == 5
        assert not (save_dir / "notify").exists()

    def test_unconfirmed_identity_outcome_not_queued(self, save_dir):
        item = _write_article(save_dir, "news_a")
        FakeBiliPoster.default_outcomes = [
            {**REVIEW, "submit_mode": "publish", "cv_id": 5, "identity_confirmed": False}
        ]

        main.run_post_bili([item], self._config(save_dir))

        assert not (save_dir / ".notify_pending.json").exists()

    def test_published_outcome_writes_notify_identity_snapshot(self, save_dir):
        item = _write_article(save_dir, "news_a")
        FakeBiliPoster.default_outcomes = [{
            **LIVE,
            "submit_mode": "publish",
            "title": "B站标题",
            "cv_id": 5,
            "identity_confirmed": True,
            "summary_source": {"translated_summary": "B站摘要", "blocks": []},
        }]

        main.run_post_bili([item], self._config(save_dir))

        identity = json.loads(
            (save_dir / ".bili_posts.json").read_text(encoding="utf-8")
        )["news_a"]
        assert identity["cv_id"] == 5
        assert identity["title"] == "B站标题"
        assert identity["summary"] == "B站摘要"
        assert identity["identity_confirmed"] is True

    def test_notify_exception_does_not_fail_posting(self, save_dir, monkeypatch):
        item = _write_article(save_dir, "news_a")
        FakeBiliPoster.default_outcomes = [
            {**LIVE, "submit_mode": "publish", "cv_id": 5, "identity_confirmed": True}
        ]

        def boom(*_args, **_kwargs):
            raise RuntimeError("通知异常")

        monkeypatch.setattr(main.notify, "enqueue_bili_notification", boom)

        result = main.run_post_bili([item], self._config(save_dir))

        assert result["success"] == 1


# ── 配置摘要 ─────────────────────────────────────────

class TestBiliConfigSummary:
    def test_disabled(self):
        assert main._bili_config_summary({"bilibili": {"enabled": False}}) == "禁用"

    def test_enabled_without_cookie(self, monkeypatch):
        monkeypatch.delenv("BILI_SESSDATA", raising=False)
        monkeypatch.delenv("BILI_JCT", raising=False)
        summary = main._bili_config_summary({"bilibili": {
            "enabled": True, "cookie_file": "config/does-not-exist.json",
            "category_id": 26, "submit": "draft", "max_per_run": 3,
        }})
        assert "mcttk.tools.bili_login" in summary
        assert "分区 26" in summary
