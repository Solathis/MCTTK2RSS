"""mcbbs — MCBBS 发帖、登录、高亮与帖子记录的包。

实现按职责拆在子模块里；常用入口在这里统一导出。
"""

from mcttk.publish.mcbbs.config import (
    DEFAULT_HIGHLIGHT,
    DEFAULT_LOGIN_RETRY,
    LOGIN_TIMEOUT,
    highlight_color_index,
    load_poster_config,
)
from mcttk.publish.mcbbs.forum import probe_thread
from mcttk.publish.mcbbs.login import LoginRejected, LoginRetryable
from mcttk.publish.mcbbs.models import ForumThread, MyThread, PostResult, ThreadProbe
from mcttk.publish.mcbbs.poster import MCBBSPoster, build_thread_title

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
    "load_poster_config",
    "probe_thread",
]
