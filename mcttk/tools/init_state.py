#!/usr/bin/env python3
"""
mcttk/tools/init_state.py — 初始化 output/.state.json 和 output/.posted.json

用途：测试前把当前所有来源的新闻标记为"已处理"，只保留选中的一条，避免全量翻译。
属于手动执行的一次性工具，所以和 sync_glossary.py / bili_login.py 一起放在 mcttk/tools/。

采集直接复用 pipeline.scrape._fetch_all_news()，与主流程保持同一口径（官方 API / Java 版本
清单 / Feedback 三个来源，按 URL 去重）——否则工具看不到 manifest 候选，标记
出来的状态会和线上实际会处理的内容不一致。

用法：
  uv run python -m mcttk.tools.init_state
"""

import os
import sys
import time
from collections import Counter
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_DIR))

from mcttk.core.config import load_config  # noqa: E402
from mcttk.core.log_setup import setup_logging  # noqa: E402
from mcttk.core.utils import CONFIG_DIR, load_dotenv, save_posted  # noqa: E402
from mcttk.pipeline.scrape import (  # noqa: E402
    _fetch_all_news,
    _news_type_of,
    save_state,
)

CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")


def _choose_index(choice: str, count: int) -> int:
    """把交互输入转成保留文章的下标；非法输入回退第 1 条。"""
    choice = (choice or "").strip()
    if not choice:
        return 0
    try:
        index = int(choice) - 1
    except ValueError:
        print("输入无效，默认保留第 1 条")
        return 0
    if not (0 <= index < count):
        print("编号超出范围，默认保留第 1 条")
        return 0
    return index


def main() -> int:
    load_dotenv(str(PROJECT_DIR))
    config = load_config(CONFIG_PATH)
    save_dir = config["output"]["save_dir"]
    os.makedirs(save_dir, exist_ok=True)

    # 采集过程的日志只写文件，不打断下面的交互式列表
    setup_logging(console_output=False, capture_streams=False)

    print("正在采集新闻（官方 API / Java 版本清单 / Feedback）...")
    all_news = _fetch_all_news(config)
    if not all_news:
        print("未获取到任何新闻，退出")
        return 1

    source_counts = Counter(news.get("_source", "?") for news in all_news)
    detail = "，".join(f"{source} {count} 条" for source, count in source_counts.items())
    print(f"共 {len(all_news)} 条（{detail}）\n")

    for i, news in enumerate(all_news):
        print(f"  {i+1:2d}. [{news.get('_source', '?')}][{_news_type_of(news)}] {news['title']}")
        print(f"       {news['url']}")

    print()
    choice = input("请输入要保留（不标记为已处理）的新闻编号（1 开始），直接回车默认保留第 1 条: ")
    keep_idx = _choose_index(choice, len(all_news))
    kept = all_news[keep_idx]
    to_mark = [n for i, n in enumerate(all_news) if i != keep_idx]

    print(f"\n保留：{kept['title']}")
    print(f"标记为已处理：{len(to_mark)} 条")

    state_file = os.path.join(save_dir, ".state.json")
    state = {
        "posted_urls": [n["url"] for n in to_mark],
        "last_run": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    save_state(state_file, state)
    print(f"\n已写入 {state_file}（{len(to_mark)} 条 URL）")

    posted_file = os.path.join(save_dir, ".posted.json")
    if not os.path.exists(posted_file):
        save_posted(posted_file, set())
        print(f"已创建 {posted_file}（空列表）")
    else:
        print(f"{posted_file} 已存在，未修改")

    print("\n完成。现在运行 python main.py 将只处理保留的那条新闻。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
