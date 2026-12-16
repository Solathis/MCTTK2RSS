"""test_main_state.py — `.state.json` 必须是原子写

背景：`save_state()` 原来是 `open(path, "w")` + `json.dump()`，写之前先把文件截断。
容器重启 / CI 超时 / 断电刚好落在这一瞬间，磁盘上就只剩半截 JSON；下一次 `load_state()`
解析失败会回落成「首次运行」，把当前抓到的新闻全部标成已处理 —— 日志是绿的，一篇都没发。
"""

import json

import pytest

import mcttk.pipeline.scrape as main


def _state_file(tmp_path):
    return tmp_path / ".state.json"


class TestSaveStateIsAtomic:
    def test_failed_write_keeps_previous_state(self, tmp_path):
        """写新状态失败时，旧文件必须原样留着，不能变成半截 JSON。"""
        state_file = _state_file(tmp_path)
        main.save_state(str(state_file), {"posted_urls": ["https://example.com/a"], "last_run": None})
        before = state_file.read_text(encoding="utf-8")

        with pytest.raises(TypeError):
            # 集合没法序列化成 JSON：写入会在 dump 阶段失败
            main.save_state(str(state_file), {"posted_urls": {"不是", "能序列化的值"}})

        assert state_file.read_text(encoding="utf-8") == before
        assert json.loads(state_file.read_text(encoding="utf-8"))["posted_urls"] == [
            "https://example.com/a"
        ]

    def test_no_temp_file_left_behind(self, tmp_path):
        main.save_state(str(_state_file(tmp_path)), {"posted_urls": []})

        leftovers = [path.name for path in tmp_path.iterdir() if path.suffix == ".tmp"]
        assert leftovers == [], "原子写的临时文件必须清干净"

    def test_write_creates_missing_directory(self, tmp_path):
        state_file = tmp_path / "nested" / ".state.json"

        main.save_state(str(state_file), {"posted_urls": []})

        assert json.loads(state_file.read_text(encoding="utf-8"))["posted_urls"] == []


class TestLoadState:
    def test_missing_file_is_first_run(self, tmp_path):
        state = main.load_state(str(tmp_path / ".state.json"))
        assert state["posted_urls"] == []
        assert state["_first_run"] is True

    @pytest.mark.parametrize("payload", [b"{", b"\xff", b"[]", b'{"posted_urls": "oops"}'])
    def test_corrupt_or_wrong_shape_raises_and_keeps_file(self, tmp_path, payload):
        state_file = tmp_path / ".state.json"
        state_file.write_bytes(payload)

        with pytest.raises(main.StateLoadError):
            main.load_state(str(state_file))

        assert state_file.read_bytes() == payload

    def test_corrupt_state_does_not_advance_first_run_baseline(self, tmp_path):
        out = tmp_path / "output"
        out.mkdir()
        state_file = out / ".state.json"
        state_file.write_text("{", encoding="utf-8")
        config = {
            "output": {"save_dir": str(out)},
            "retry": {"max_article_attempts": 2},
            "version_manifest": {"enabled": False},
            "news_types": {},
        }
        news = [{"url": "https://example.com/a", "title": "A", "_source": "minecraft_api"}]

        with pytest.raises(main.StateLoadError):
            main._filter_and_check_state(news, config, str(state_file))

        assert state_file.read_text(encoding="utf-8") == "{"
        assert not (out / ".posted.json").exists()

    def test_corrupt_posted_baseline_does_not_advance_state(self, tmp_path):
        out = tmp_path / "output"
        out.mkdir()
        (out / "news_a.txt").write_text("body", encoding="utf-8")
        (out / ".posted.json").write_text("{", encoding="utf-8")
        state_file = out / ".state.json"
        state_file.write_text(
            json.dumps({"posted_urls": [], "last_run": None, "_first_run": True}),
            encoding="utf-8",
        )
        config = {
            "output": {"save_dir": str(out)},
            "retry": {"max_article_attempts": 2},
            "version_manifest": {"enabled": False},
            "news_types": {},
        }
        news = [{"url": "https://example.com/a", "title": "A", "_source": "minecraft_api"}]

        with pytest.raises(ValueError):
            main._filter_and_check_state(news, config, str(state_file))

        assert json.loads(state_file.read_text(encoding="utf-8"))["_first_run"] is True
