#!/usr/bin/env python3
"""poster.py — MCBBS 发帖的兼容入口（实现已拆到 mcbbs 包）。

保留这个文件是为了让文档里的 `python poster.py ...` 和旧的
`from poster import MCBBSPoster` 继续可用；新代码请直接从 mcbbs 导入。
"""

from log_setup import setup_logging
from mcbbs.cli import main
from mcbbs.config import (
    DEFAULT_HIGHLIGHT,
    DEFAULT_LOGIN_RETRY,
    LOGIN_TIMEOUT,
    highlight_color_index,
    load_poster_config,
)
from mcbbs.forum import probe_thread
from mcbbs.login import LoginRejected, LoginRetryable
from mcbbs.models import ForumThread, MyThread, PostResult, ThreadProbe
from mcbbs.poster import MCBBSPoster, build_thread_title
from mcbbs.posting import insert_image_bbcode
from utils import load_dotenv

__all__ = [
    "DEFAULT_HIGHLIGHT",
    "DEFAULT_LOGIN_RETRY",
    "LOGIN_TIMEOUT",
    "ForumThread",
    "LoginRejected",
    "LoginRetryable",
    "MCBBSPoster",
    "MyThread",
    "PostResult",
    "ThreadProbe",
    "build_thread_title",
    "highlight_color_index",
    "insert_image_bbcode",
    "load_poster_config",
    "main",
    "probe_thread",
]


if __name__ == "__main__":
    # .env 里的 MCBBS_USERNAME / MCBBS_PASSWORD 只有显式加载一次才会进环境变量；
    # main.py 在 import 时就做了，这条独立入口（--highlight-only 等）以前漏了
    load_dotenv()
    setup_logging()
    main()
