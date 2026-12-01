"""test_main_selfcheck.py — 启动自检：词表规模 + 运行模块 sha256 简写

自检的目的是让「容器里跑的是哪份代码/词表」能从日志一眼看出来：
部署落后时词表条数和模块哈希都会对不上。
"""

import hashlib

import main


def _fmt(calls):
    """把 monkeypatch 记录的 log_* 调用展开成完整字符串。"""
    return [msg % args if args else msg for msg, args in calls]


def test_sha256_short_matches_stdlib(tmp_path):
    payload = b"hello world\n"
    f = tmp_path / "x.py"
    f.write_bytes(payload)

    expected = hashlib.sha256(payload).hexdigest()[:8]
    assert main._sha256_short(str(f)) == expected


def test_sha256_short_missing_file_returns_none(tmp_path):
    assert main._sha256_short(str(tmp_path / "missing.py")) is None


def test_runtime_selfcheck_logs_glossary_and_hashes(monkeypatch, tmp_path):
    logs = []
    monkeypatch.setattr(main, "log_info", lambda msg, *a, **k: logs.append((msg, a)))
    monkeypatch.setattr(main, "log_warning", lambda msg, *a, **k: logs.append((msg, a)))
    monkeypatch.setattr(main, "load_glossary", lambda: {
        "terms": {"a": "1", "b": "2", "c": "3"},
        "soft": {"d": "4"},
        "soft_strict": {"e": "5"},
    })
    (tmp_path / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (tmp_path / "bili").mkdir()
    (tmp_path / "bili" / "poster.py").write_text("pass\n", encoding="utf-8")
    monkeypatch.setattr(main, "PROJECT_DIR", str(tmp_path))

    main._log_runtime_selfcheck()

    joined = "\n".join(_fmt(logs))
    assert "共 5 条" in joined
    assert "强制 3" in joined and "提示 1" in joined and "严格 1" in joined
    assert "main.py=" in joined
    assert "poster.py=" in joined


def test_runtime_selfcheck_glossary_failure_only_warns(monkeypatch, tmp_path):
    """词表加载失败不能让整轮启动崩掉，只记一条警告并继续打代码哈希。"""
    logs = []
    monkeypatch.setattr(main, "log_info", lambda msg, *a, **k: logs.append((msg, a)))
    monkeypatch.setattr(main, "log_warning", lambda msg, *a, **k: logs.append((msg, a)))

    def boom():
        raise OSError("glossary.json 打不开")

    monkeypatch.setattr(main, "load_glossary", boom)
    monkeypatch.setattr(main, "PROJECT_DIR", str(tmp_path))

    main._log_runtime_selfcheck()

    joined = "\n".join(_fmt(logs))
    assert "词表加载失败" in joined
    assert "代码" in joined  # 代码哈希照常输出
