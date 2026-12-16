"""test_cli_modes.py — CLI 运行模式互斥，避免 dry-run 被发布模式绕过。"""

import sys

import pytest

import mcttk.cli as cli


class TestRunModeExclusion:
    @pytest.mark.parametrize(
        "argv",
        [
            ["--dry-run", "--post-only"],
            ["--dry-run", "--scrape-only"],
            ["--scrape-only", "--post-only"],
            ["--dry-run", "--scrape-only", "--post-only"],
        ],
    )
    def test_conflicting_modes_exit_before_any_work(self, argv, monkeypatch):
        called = []

        def fail(*args, **kwargs):
            called.append((args, kwargs))
            raise AssertionError("冲突模式下不应调用任何运行入口")

        for name in (
            "run_post_only",
            "run_post_only_bili",
            "run_post",
            "run_post_bili",
            "run_scrape",
            "_run_notify_recheck",
        ):
            monkeypatch.setattr(cli, name, fail)

        monkeypatch.setattr(sys, "argv", ["mcttk", *argv])

        with pytest.raises(SystemExit) as excinfo:
            cli.main()

        assert excinfo.value.code == 2
        assert called == []

    def test_dry_run_never_enters_post_only_branch(self, monkeypatch):
        calls = []
        monkeypatch.setattr(cli, "setup_logging", lambda *a, **k: None)
        monkeypatch.setattr(cli, "load_main_config", lambda: {
            "output": {"save_dir": "output"},
            "openai_compat": {"api_key": "test", "host": "api.test"},
            "http": {},
        })
        monkeypatch.setattr(cli, "_log_config_summary", lambda *a, **k: None)
        monkeypatch.setattr(cli, "_log_runtime_selfcheck", lambda *a, **k: None)
        monkeypatch.setattr(cli, "_should_run_notify_recheck", lambda args: False)
        monkeypatch.setattr(cli, "log_section", lambda *a, **k: None)
        monkeypatch.setattr(cli, "log_info", lambda *a, **k: None)
        monkeypatch.setattr(cli, "log_warning", lambda *a, **k: None)
        monkeypatch.setattr(cli, "log_error", lambda *a, **k: None)
        monkeypatch.setattr(cli, "elapsed_since", lambda *a, **k: "0s")
        monkeypatch.setattr(cli, "run_post_only", lambda *a, **k: calls.append("post_only"))
        monkeypatch.setattr(cli, "run_post_only_bili", lambda *a, **k: calls.append("post_bili"))
        load_dotenv_calls = []
        monkeypatch.setattr(cli, "load_dotenv", lambda *a, **k: load_dotenv_calls.append(a))

        def fake_scrape(config, state_file, dry_run=False, stats=None):
            calls.append(("scrape", dry_run))
            return []

        monkeypatch.setattr(cli, "run_scrape", fake_scrape)
        monkeypatch.setattr(cli.io, "TextIOWrapper", lambda *a, **k: sys.stdout)
        monkeypatch.setattr(sys, "argv", ["mcttk", "--dry-run"])

        cli.main()

        assert calls == [("scrape", True)]
        assert load_dotenv_calls
