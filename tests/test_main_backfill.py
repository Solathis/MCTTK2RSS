"""test_main_backfill.py — 登录/发帖失败后补发 output 里已生成但未发布的文章"""
import json
import os
import time

import pytest

import mcttk.pipeline.mcbbs as main
import mcttk.publish.mcbbs as mcbbs
from mcttk.publish.mcbbs.identity import (
    PostIdentityLoadError,
    load_post_identities,
    load_unknown_post_identities,
    post_identity_path,
    record_unknown_post_identity,
)
from mcttk.publish.mcbbs.models import MyThread, PostResult


class FakePoster:
    instances = []
    threads = []

    def __init__(self, config):
        self.config = config
        self.base_url = (config or {}).get("base_url") or ""
        self.username = (config or {}).get("username") or ""
        self.forum_fid = (config or {}).get("forum_fid")
        self.posted = []
        self.records = []
        self.options = []
        self.highlights = []
        FakePoster.instances.append(self)

    def login(self):
        return True

    def post_news_file(self, stem, txt_path, json_path, save_dir,
                       no_image=False, attach_json=True):
        self.posted.append(stem)
        self.records.append((stem, txt_path, json_path))
        self.options.append({"no_image": no_image, "attach_json": attach_json})
        return f"https://example.invalid/{stem}"

    def fetch_my_threads(self, pages=2):
        return list(FakePoster.threads)

    def _register_highlight(self, stem, news_dir, result, news_type, title):
        self.highlights.append((stem, news_type, result.tid, title))


class FailingLoginPoster(FakePoster):
    def login(self):
        raise RuntimeError("无法提取验证码 hash")


class IdentityRecordingPoster(FakePoster):
    """模拟真实发帖器：发帖成功后先写身份记录，再由编排层写 .posted.json。"""

    def post_news_file(self, stem, txt_path, json_path, save_dir,
                       no_image=False, attach_json=True):
        result = PostResult(f"https://example.invalid/{stem}", 1234, False)
        main.record_post_identity(
            save_dir, stem, title="Minecraft 26.4 快照 9",
            base_url="https://www.mcbbs.co", result=result,
            tid_source=result.tid_source,
        )
        return super().post_news_file(
            stem, txt_path, json_path, save_dir, no_image=no_image, attach_json=attach_json,
        )


def _seed(save_dir, stem):
    """写出 .txt + 同名 .json，返回 (txt, json) 路径。"""
    txt_path = save_dir / f"{stem}.txt"
    json_path = save_dir / f"{stem}.json"
    txt_path.write_text("正文", encoding="utf-8")
    json_path.write_text(json.dumps({"title": stem}), encoding="utf-8")
    return str(txt_path), str(json_path)


def _write_posted(save_dir, stems=()):
    (save_dir / ".posted.json").write_text(
        json.dumps(sorted(stems), ensure_ascii=False), encoding="utf-8")


def _assert_paths_match_stems(tmp_path, records):
    """补发队列里的路径必须是真实存在、且与 stem 同名的 .txt/.json。"""
    assert records
    for stem, txt_path, json_path in records:
        assert txt_path == str(tmp_path / f"{stem}.txt")
        assert json_path == str(tmp_path / f"{stem}.json")
        assert os.path.isfile(txt_path) and os.path.isfile(json_path)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(mcbbs, "MCBBSPoster", FakePoster)
    monkeypatch.setattr(mcbbs, "load_poster_config", lambda *a, **k: {
        "base_url": "https://www.mcbbs.co",
        "username": "newspaper",
        "forum_fid": 45,
    })
    monkeypatch.setattr(main.time, "sleep", lambda *_: None)
    FakePoster.instances.clear()
    FakePoster.threads = []
    config = {
        "mcbbs": {"enabled": True},
        "retry": {"backfill_unposted": True},
        "output": {"save_dir": str(tmp_path)},
    }
    return tmp_path, config


class TestBackfillQueue:
    def test_posts_this_run_plus_unposted(self, env):
        tmp_path, config = env
        new_txt, new_json = _seed(tmp_path, "news_new")
        _seed(tmp_path, "news_old")
        _write_posted(tmp_path)

        result = main.run_post([("news_new", new_txt, new_json)], config)

        assert result["success"] == 2
        poster_inst = FakePoster.instances[-1]
        assert poster_inst.posted == ["news_new", "news_old"]
        _assert_paths_match_stems(tmp_path, poster_inst.records)
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == [
            "news_new", "news_old",
        ]

    def test_backfills_even_without_new_items(self, env):
        tmp_path, config = env
        _seed(tmp_path, "news_old")
        _write_posted(tmp_path)

        result = main.run_post([], config)

        assert result["success"] == 1
        assert FakePoster.instances[-1].posted == ["news_old"]

    def test_skips_backfill_when_disabled(self, env):
        tmp_path, config = env
        config["retry"]["backfill_unposted"] = False
        new_txt, new_json = _seed(tmp_path, "news_new")
        _seed(tmp_path, "news_old")
        _write_posted(tmp_path)

        main.run_post([("news_new", new_txt, new_json)], config)

        assert FakePoster.instances[-1].posted == ["news_new"]

    def test_login_failure_marks_whole_queue_failed(self, env, monkeypatch):
        tmp_path, config = env
        monkeypatch.setattr(mcbbs, "MCBBSPoster", FailingLoginPoster)
        new_txt, new_json = _seed(tmp_path, "news_new")
        _seed(tmp_path, "news_old")
        _write_posted(tmp_path)

        result = main.run_post([("news_new", new_txt, new_json)], config)

        assert result == {"success": 0, "failed": 2, "urls": []}
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == []


class TestUnknownPostRecovery:
    def test_unknown_post_is_not_republished_and_resolves_to_a_new_thread(self, env, monkeypatch):
        tmp_path, config = env
        _seed(tmp_path, "news_u")
        title = "Minecraft 26.4 快照 9"
        record_unknown_post_identity(
            str(tmp_path), "news_u", title=title,
            base_url="https://www.mcbbs.co", error="发帖结果不明",
            existing_tids={100}, username="newspaper", forum_fid=45,
        )
        FakePoster.threads = [MyThread(100, title), MyThread(1234, title)]
        _write_posted(tmp_path)
        enqueued = []
        monkeypatch.setattr(main, "_enqueue_mcbbs_notification",
                            lambda *a, **k: enqueued.append((a, k)))

        result = main.run_post([], config)

        assert result["success"] == 0
        assert FakePoster.instances[-1].posted == []
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == ["news_u"]
        record = load_post_identities(post_identity_path(str(tmp_path)))["news_u"]
        assert record["state"] == "posted"
        assert record["tid"] == 1234
        assert record["tid_source"] == "我的帖子回查"
        assert FakePoster.instances[-1].highlights == [
            ("news_u", "java_snapshot", 1234, title),
        ], "跨轮确认成功后也要和即时回查一样登记高亮意图"
        assert enqueued

    def test_unresolved_unknown_stays_blocked(self, env, monkeypatch):
        tmp_path, config = env
        _seed(tmp_path, "news_u")
        title = "Minecraft 26.4 快照 9"
        record_unknown_post_identity(
            str(tmp_path), "news_u", title=title,
            base_url="https://www.mcbbs.co", error="发帖结果不明",
            existing_tids={100}, username="newspaper", forum_fid=45,
        )
        FakePoster.threads = [MyThread(100, title)]
        _write_posted(tmp_path)
        enqueued = []
        monkeypatch.setattr(main, "_enqueue_mcbbs_notification",
                            lambda *a, **k: enqueued.append((a, k)))

        main.run_post([], config)

        assert FakePoster.instances[-1].posted == []
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == []
        record = load_post_identities(post_identity_path(str(tmp_path)))["news_u"]
        assert record["state"] == "unknown"
        assert not enqueued

    def test_legacy_unknown_without_snapshot_is_not_claimed(self, env, monkeypatch):
        """旧记录没有提交前快照：即使列表里只有一个同名 tid，也不能直接认领。"""
        tmp_path, config = env
        _seed(tmp_path, "news_u")
        title = "Minecraft 26.4 快照 9"
        record_unknown_post_identity(
            str(tmp_path), "news_u", title=title,
            base_url="https://www.mcbbs.co", error="发帖结果不明",
            username="newspaper", forum_fid=45,
        )
        FakePoster.threads = [MyThread(1234, title)]
        _write_posted(tmp_path)
        enqueued = []
        monkeypatch.setattr(main, "_enqueue_mcbbs_notification",
                            lambda *a, **k: enqueued.append((a, k)))

        main.run_post([], config)

        assert FakePoster.instances[-1].posted == []
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == []
        record = load_post_identities(post_identity_path(str(tmp_path)))["news_u"]
        assert record["state"] == "unknown"
        assert not enqueued

    @pytest.mark.parametrize(
        "overrides",
        [
            {"base_url": "https://old.example"},
            {"username": "other-account"},
            {"forum_fid": 99},
        ],
    )
    def test_lookup_requires_same_site_account_and_forum(self, env, monkeypatch, overrides):
        tmp_path, config = env
        _seed(tmp_path, "news_u")
        title = "Minecraft 26.4 快照 9"
        record_unknown_post_identity(
            str(tmp_path), "news_u", title=title,
            base_url="https://www.mcbbs.co", error="发帖结果不明",
            existing_tids={100}, username="newspaper", forum_fid=45,
        )
        path = tmp_path / ".mcbbs_posts.json"
        records = load_post_identities(path)
        records["news_u"].update(overrides)
        path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
        FakePoster.threads = [MyThread(100, title, forum_fid=45), MyThread(1234, title, forum_fid=45)]
        _write_posted(tmp_path)
        enqueued = []
        monkeypatch.setattr(main, "_enqueue_mcbbs_notification",
                            lambda *a, **k: enqueued.append((a, k)))

        main.run_post([], config)

        assert FakePoster.instances[-1].posted == []
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == []
        record = load_post_identities(path)["news_u"]
        assert record["state"] == "unknown"
        assert not enqueued

    def test_lookup_ignores_new_same_title_thread_in_another_forum(self, env, monkeypatch):
        tmp_path, config = env
        _seed(tmp_path, "news_u")
        title = "Minecraft 26.4 快照 9"
        record_unknown_post_identity(
            str(tmp_path), "news_u", title=title,
            base_url="https://www.mcbbs.co", error="发帖结果不明",
            existing_tids={100}, username="newspaper", forum_fid=45,
        )
        FakePoster.threads = [MyThread(100, title, forum_fid=45), MyThread(1234, title, forum_fid=99)]
        _write_posted(tmp_path)
        enqueued = []
        monkeypatch.setattr(main, "_enqueue_mcbbs_notification",
                            lambda *a, **k: enqueued.append((a, k)))

        main.run_post([], config)

        assert FakePoster.instances[-1].posted == []
        record = load_post_identities(post_identity_path(str(tmp_path)))["news_u"]
        assert record["state"] == "unknown"
        assert not enqueued

    def test_successful_post_missing_from_posted_is_recovered(self, env):
        tmp_path, config = env
        _seed(tmp_path, "news_x")
        _write_posted(tmp_path)
        old = time.time() - 30
        os.utime(tmp_path / ".posted.json", (old, old))
        (tmp_path / ".mcbbs_posts.json").write_text(json.dumps({
            "news_x": {
                "title": "新闻", "base_url": "https://www.mcbbs.co",
                "tid": 1234, "url": "https://www.mcbbs.co/thread-1234-1-1.html",
                "needs_audit": False, "identity_confirmed": True,
                "tid_source": "发帖响应", "posted_at": int(time.time()),
                "state": "posted", "last_error": "",
            },
        }), encoding="utf-8")

        main.run_post([], config)

        assert FakePoster.instances == []
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == ["news_x"]


class TestIdentityLedgerIntegrity:
    def test_strict_read_rejects_corrupt_file_without_overwriting(self, tmp_path):
        path = tmp_path / ".mcbbs_posts.json"
        path.write_text("{broken", encoding="utf-8")

        assert load_post_identities(str(path)) == {}
        with pytest.raises(PostIdentityLoadError):
            load_post_identities(str(path), strict=True)
        with pytest.raises(PostIdentityLoadError):
            load_unknown_post_identities(str(path), strict=True)
        assert record_unknown_post_identity(
            str(tmp_path), "news_x", title="标题",
            base_url="https://www.mcbbs.co", error="发帖结果不明",
        ) is False
        assert path.read_text(encoding="utf-8") == "{broken"

    def test_run_post_aborts_on_corrupt_identity(self, env):
        tmp_path, config = env
        new_txt, new_json = _seed(tmp_path, "news_x")
        path = tmp_path / ".mcbbs_posts.json"
        path.write_text("{broken", encoding="utf-8")

        result = main.run_post([("news_x", new_txt, new_json)], config)

        assert result["success"] == 0
        assert FakePoster.instances == []
        assert path.read_text(encoding="utf-8") == "{broken"

    def test_run_post_only_aborts_on_corrupt_identity(self, env):
        tmp_path, config = env
        _seed(tmp_path, "news_x")
        path = tmp_path / ".mcbbs_posts.json"
        path.write_text("{broken", encoding="utf-8")

        result = main.run_post_only(config)

        assert result["success"] == 0
        assert FakePoster.instances == []
        assert path.read_text(encoding="utf-8") == "{broken"


class TestPostedStateCreation:
    def test_external_post_requires_posted_file(self, env, monkeypatch):
        """首次创建 .posted.json 失败时不能发帖，否则下一轮无法靠存在性补记。"""
        tmp_path, config = env
        new_txt, new_json = _seed(tmp_path, "news_x")

        def fail(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(main, "save_posted", fail)

        result = main.run_post([("news_x", new_txt, new_json)], config)

        assert result["success"] == 0
        assert result["failed"] == 1
        assert FakePoster.instances[-1].posted == []
        assert not (tmp_path / ".posted.json").exists()

    def test_posted_write_failure_after_post_is_recovered_on_next_run(
        self, env, monkeypatch,
    ):
        tmp_path, config = env
        monkeypatch.setattr(mcbbs, "MCBBSPoster", IdentityRecordingPoster)
        new_txt, new_json = _seed(tmp_path, "news_x")
        real_save = main.save_posted
        calls = []

        def flaky_save(path, posted):
            calls.append(set(posted))
            if len(calls) == 1:
                return real_save(path, posted)
            raise OSError("disk full")

        monkeypatch.setattr(main, "save_posted", flaky_save)

        first = main.run_post([("news_x", new_txt, new_json)], config)

        assert first["success"] == 0
        assert first["failed"] == 1
        assert FakePoster.instances[-1].posted == ["news_x"]
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == []

        # 第二轮恢复正常写盘：从身份记录补记，不再调用发帖器
        monkeypatch.setattr(main, "save_posted", real_save)
        second = main.run_post([], config)

        assert second["success"] == 0
        assert len(FakePoster.instances) == 1
        assert json.loads((tmp_path / ".posted.json").read_text(encoding="utf-8")) == ["news_x"]


class TestUnpostedDiscovery:
    def test_collect_unposted_requires_json_and_skips_posted(self, tmp_path):
        (tmp_path / "a.txt").write_text("x", encoding="utf-8")  # 缺 .json，发不了
        _seed(tmp_path, "b")
        _seed(tmp_path, "c")

        items = main._collect_unposted(str(tmp_path), {"c"})

        assert items == [("b", str(tmp_path / "b.txt"), str(tmp_path / "b.json"))]

    def test_has_unposted_mcbbs_respects_switches(self, env):
        tmp_path, config = env
        _seed(tmp_path, "news_old")
        _write_posted(tmp_path)

        assert main._has_unposted_mcbbs(config) is True
        config["retry"]["backfill_unposted"] = False
        assert main._has_unposted_mcbbs(config) is False
        config["retry"]["backfill_unposted"] = True
        config["mcbbs"]["enabled"] = False
        assert main._has_unposted_mcbbs(config) is False

    def test_post_only_still_uses_same_discovery(self, env):
        tmp_path, config = env
        _seed(tmp_path, "news_a")
        _seed(tmp_path, "news_b")
        _write_posted(tmp_path, {"news_b"})

        main.run_post_only(config)

        poster_inst = FakePoster.instances[-1]
        assert poster_inst.posted == ["news_a"]
        _assert_paths_match_stems(tmp_path, poster_inst.records)

    def test_post_only_forwards_no_image_and_no_json(self, env):
        tmp_path, config = env
        _seed(tmp_path, "news_a")
        _write_posted(tmp_path)

        main.run_post_only(config, no_image=True, no_json=True)

        assert FakePoster.instances[-1].options == [
            {"no_image": True, "attach_json": False},
        ]


class TestConfigPath:
    def test_run_post_uses_selected_config_path(self, env, monkeypatch):
        tmp_path, config = env
        new_txt, new_json = _seed(tmp_path, "news_new")
        captured = {}

        def fake_loader(config_path=None):
            captured["path"] = config_path
            return {"base_url": "https://www.mcbbs.co", "forum_fid": 45}

        monkeypatch.setattr(mcbbs, "load_poster_config", fake_loader)
        main.run_post([("news_new", new_txt, new_json)], config, config_path="custom.json")

        assert captured["path"] == "custom.json"

    def test_run_post_only_uses_selected_config_path(self, env, monkeypatch):
        tmp_path, config = env
        _seed(tmp_path, "news_new")
        _write_posted(tmp_path)
        captured = {}

        def fake_loader(config_path=None):
            captured["path"] = config_path
            return {"base_url": "https://www.mcbbs.co", "forum_fid": 45}

        monkeypatch.setattr(mcbbs, "load_poster_config", fake_loader)
        main.run_post_only(config, config_path="custom.json")

        assert captured["path"] == "custom.json"
