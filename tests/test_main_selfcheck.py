"""test_main_selfcheck.py — 启动自检：词表规模与内容哈希 + 运行模块 sha256 简写

自检的目的是让「容器里跑的是哪份代码/词表」能从日志一眼看出来：
部署落后时词表条数、词表内容哈希和模块哈希都会对不上。
"""

import hashlib
import json

import mcttk.cli as main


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


def test_sha256_short_unreadable_file_returns_none(tmp_path, monkeypatch):
    """文件存在但打开失败（权限/消失）时返回 None，不能让自检崩掉。"""
    f = tmp_path / "x.py"
    f.write_bytes(b"hi")

    def boom(*args, **kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr("builtins.open", boom)
    assert main._sha256_short(str(f)) is None


def test_runtime_selfcheck_logs_glossary_and_hashes(monkeypatch, tmp_path):
    glossary = {
        "terms": {"a": "1", "b": "2", "c": "3"},
        "soft": {"d": "4"},
        "soft_strict": {"e": "5"},
    }
    logs = []
    monkeypatch.setattr(main, "log_info", lambda msg, *a, **k: logs.append((msg, a)))
    monkeypatch.setattr(main, "log_warning", lambda msg, *a, **k: logs.append((msg, a)))
    monkeypatch.setattr(main, "load_glossary", lambda: glossary)
    (tmp_path / "main.py").write_bytes(b"print('hi')\n")
    (tmp_path / "mcttk" / "publish" / "mcbbs").mkdir(parents=True)
    (tmp_path / "mcttk" / "publish" / "mcbbs" / "poster.py").write_bytes(b"pass\n")
    monkeypatch.setattr(main, "PROJECT_DIR", str(tmp_path))

    main._log_runtime_selfcheck()

    joined = "\n".join(_fmt(logs))
    assert "共 5 条" in joined
    assert "强制 3" in joined and "提示 1" in joined and "严格 1" in joined
    # 每条代码哈希都得带上真实算出的 sha256 前缀，而不是"缺失"或空值
    main_digest = hashlib.sha256(b"print('hi')\n").hexdigest()[:8]
    poster_digest = hashlib.sha256(b"pass\n").hexdigest()[:8]
    assert f"main.py={main_digest}" in joined
    assert f"poster.py={poster_digest}" in joined
    # 词表内容哈希：译名变了但条数不变时，靠它才能看出词表版本
    expected_glossary_hash = hashlib.sha256(
        json.dumps(glossary, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:8]
    assert f"词表 sha256: {expected_glossary_hash}" in joined


def test_runtime_selfcheck_counts_follow_glossary(monkeypatch, tmp_path):
    """词表规模变了，自检计数必须跟着变：证明计数是从词表算出来的，不是写死的。"""
    logs = []
    monkeypatch.setattr(main, "log_info", lambda msg, *a, **k: logs.append((msg, a)))
    monkeypatch.setattr(main, "log_warning", lambda msg, *a, **k: logs.append((msg, a)))
    monkeypatch.setattr(main, "PROJECT_DIR", str(tmp_path))

    monkeypatch.setattr(main, "load_glossary", lambda: {
        "terms": {"a": "1"}, "soft": {}, "soft_strict": {},
    })
    main._log_runtime_selfcheck()
    joined = "\n".join(_fmt(logs))
    assert "共 1 条" in joined and "强制 1" in joined

    logs.clear()
    monkeypatch.setattr(main, "load_glossary", lambda: {
        "terms": {"a": "1", "b": "2"},
        "soft": {"c": "3"},
        "soft_strict": {"d": "4", "e": "5"},
    })
    main._log_runtime_selfcheck()
    joined = "\n".join(_fmt(logs))
    assert "共 5 条" in joined
    assert "强制 2" in joined and "提示 1" in joined and "严格 2" in joined


def test_runtime_selfcheck_glossary_failure_only_warns(monkeypatch, tmp_path):
    """词表加载失败不能让整轮启动崩掉，只记一条警告并继续打代码哈希。"""
    logs = []
    monkeypatch.setattr(main, "log_info", lambda msg, *a, **k: logs.append((msg, a)))
    monkeypatch.setattr(main, "log_warning", lambda msg, *a, **k: logs.append((msg, a)))

    def boom():
        raise OSError("glossary.json 打不开")

    monkeypatch.setattr(main, "load_glossary", boom)
    (tmp_path / "main.py").write_bytes(b"print('hi')\n")
    monkeypatch.setattr(main, "PROJECT_DIR", str(tmp_path))

    main._log_runtime_selfcheck()

    joined = "\n".join(_fmt(logs))
    assert "词表加载失败" in joined
    # 词表失败后，代码哈希仍照常输出（含真实前缀，不是"缺失"）
    main_digest = hashlib.sha256(b"print('hi')\n").hexdigest()[:8]
    assert f"main.py={main_digest}" in joined
