"""test_mcbbs_cli.py — MCBBS 独立 CLI 发布入口的状态保护。"""

import json
import sys

import pytest

import mcttk.publish.mcbbs.cli as cli


def _seed_article(save_dir, stem="news_a"):
    (save_dir / f"{stem}.txt").write_text("正文", encoding="utf-8")
    (save_dir / f"{stem}.json").write_text(
        json.dumps({"title": "Minecraft 26.4 快照 9"}), encoding="utf-8",
    )


def _unknown_record():
    return {
        "title": "Minecraft 26.4 快照 9",
        "base_url": "https://www.mcbbs.co",
        "tid": None,
        "url": "",
        "state": "unknown",
        "username": "newspaper",
        "forum_fid": 45,
        "existing_tids": [],
    }


@pytest.fixture
def save_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_poster_config", lambda *a, **k: {
        "base_url": "https://www.mcbbs.co", "forum_fid": 45,
        "username": "newspaper", "password": "secret",
    })

    class FakePoster:
        def __init__(self, config):
            raise AssertionError("unknown 阻止时应停在排队阶段，不应创建发帖器")

    monkeypatch.setattr(cli, "MCBBSPoster", FakePoster)
    return tmp_path


def _run_cli(monkeypatch, save_dir, *extra_args):
    monkeypatch.setattr(sys, "argv", ["mcbbs", "--dir", str(save_dir), *extra_args])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    return exit_info.value.code


class TestUnknownPostGate:
    def test_normal_continuation_skips_unknown_article(self, save_dir, monkeypatch):
        _seed_article(save_dir)
        (save_dir / ".mcbbs_posts.json").write_text(
            json.dumps({"news_a": _unknown_record()}), encoding="utf-8",
        )

        assert _run_cli(monkeypatch, save_dir) == 0

    def test_explicit_file_selection_also_skips_unknown_article(self, save_dir, monkeypatch):
        _seed_article(save_dir)
        (save_dir / ".mcbbs_posts.json").write_text(
            json.dumps({"news_a": _unknown_record()}), encoding="utf-8",
        )

        assert _run_cli(monkeypatch, save_dir, "news_a") == 0

    def test_corrupt_identity_file_aborts_with_error(self, save_dir, monkeypatch):
        _seed_article(save_dir)
        path = save_dir / ".mcbbs_posts.json"
        path.write_text("{broken", encoding="utf-8")

        assert _run_cli(monkeypatch, save_dir) == 1
        assert path.read_text(encoding="utf-8") == "{broken"
