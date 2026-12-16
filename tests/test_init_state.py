"""test_init_state.py — 初始化工具不应在 import 阶段联网/交互，写状态走原子入口。"""

import builtins
import json

import mcttk.tools.init_state as init_state


class TestChooseIndex:
    def test_empty_choice_defaults_to_first(self):
        assert init_state._choose_index("", 3) == 0

    def test_valid_choice(self):
        assert init_state._choose_index("2", 3) == 1

    def test_invalid_or_out_of_range_defaults_to_first(self):
        assert init_state._choose_index("abc", 3) == 0
        assert init_state._choose_index("9", 3) == 0


class TestMain:
    def test_writes_state_and_empty_posted_atomically(self, tmp_path, monkeypatch):
        news = [
            {"url": "https://example.com/a", "title": "A", "_source": "minecraft_api"},
            {"url": "https://example.com/b", "title": "B", "_source": "feedback"},
        ]
        config = {"output": {"save_dir": str(tmp_path)}}
        monkeypatch.setattr(init_state, "load_config", lambda *a, **k: config)
        monkeypatch.setattr(init_state, "load_dotenv", lambda *a, **k: None)
        monkeypatch.setattr(init_state, "setup_logging", lambda *a, **k: None)
        monkeypatch.setattr(init_state, "_fetch_all_news", lambda cfg: news)
        monkeypatch.setattr(builtins, "input", lambda *a: "1")

        assert init_state.main() == 0

        state = json.loads((tmp_path / ".state.json").read_text(encoding="utf-8"))
        assert state["posted_urls"] == ["https://example.com/b"]
        assert (tmp_path / ".posted.json").read_text(encoding="utf-8") == "[]"
        assert not list(tmp_path.glob("*.tmp"))

    def test_import_does_not_expose_module_level_config(self):
        assert not hasattr(init_state, "config")
        assert not hasattr(init_state, "all_news")
