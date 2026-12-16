"""test_bili_links.py — 专栏的超链接策略（只留署名，其余降级成纯文本）

策略本身是几行判断，但它决定成稿长什么样：外链在 B站 里点开是拦截页，所以必须降级；
地址又不能整段丢掉（下载地址、漏洞追踪器这类信息丢了比不可点更糟）。双语正文里同一个
地址会在译文、原文各出现一次，所以降级时按语种各留一半，地址只占一遍字数。
"""
from mcttk.publish.bili import (
    LINK_KEEP_BOTH,
    LINK_KEEP_LABEL,
    LINK_KEEP_URL,
    MAX_BODY_CHARS,
    SIGNATURE_HOST,
    SIGNATURE_PATH,
    degrade_link,
    is_signature_link,
)

REPO = "https://github.com/jiubook/MCTTK"


class TestIsSignatureLink:
    def test_repo_link_kept(self):
        assert is_signature_link(REPO)
        assert is_signature_link(REPO + "/tree/main")

    def test_case_insensitive(self):
        assert is_signature_link("HTTPS://GitHub.com/JiuBook/MCTTK")

    def test_other_links_dropped(self):
        assert not is_signature_link("https://www.minecraft.net/zh-hans")
        assert not is_signature_link("https://github.com/other/repo")
        assert not is_signature_link("")
        # 只在子域名或 query 里出现仓库名，不算署名地址
        assert not is_signature_link("https://github.com.evil.example/jiubook/MCTTK")
        assert not is_signature_link("https://evil.example/?u=github.com/jiubook/MCTTK")

    def test_requires_http_scheme_and_path_boundary(self):
        assert not is_signature_link("javascript://github.com/jiubook/MCTTK")
        assert not is_signature_link("https://github.com/jiubook/MCTTK-evil")
        assert is_signature_link("https://github.com/jiubook/MCTTK/")

    def test_policy_names_host_and_path(self):
        assert SIGNATURE_HOST == "github.com"
        assert SIGNATURE_PATH in REPO.lower()


class TestDegradeLink:
    def test_label_and_url(self):
        assert degrade_link("服务器 jar", "https://x.com/a") == "服务器 jar（https://x.com/a）"

    def test_url_label_not_duplicated(self):
        """元信息的「原文：URL」文字本身就是地址，不要写成 URL（URL）。"""
        assert degrade_link(REPO, REPO) == REPO
        assert degrade_link(REPO, REPO, keep=LINK_KEEP_URL) == REPO
        assert degrade_link(REPO, REPO, keep=LINK_KEEP_LABEL) == REPO

    def test_empty_label_falls_back_to_url(self):
        for keep in (LINK_KEEP_BOTH, LINK_KEEP_LABEL, LINK_KEEP_URL):
            assert degrade_link("", "https://x.com/a", keep=keep) == "https://x.com/a"

    def test_surrounding_whitespace_trimmed(self):
        assert degrade_link(" 文字 ", " https://x.com/a ") == "文字（https://x.com/a）"

    def test_nothing_left(self):
        assert degrade_link("", "") == ""


class TestKeepModes:
    """双语正文按语种各留一半：同一个地址不再占两遍字数。"""

    def test_label_keeps_display_text(self):
        assert degrade_link("讨论帖", "https://x.com/a", keep=LINK_KEEP_LABEL) == "讨论帖"

    def test_url_keeps_address(self):
        assert degrade_link("讨论帖", "https://x.com/a", keep=LINK_KEEP_URL) == "https://x.com/a"

    def test_both_is_default(self):
        assert degrade_link("讨论帖", "https://x.com/a", keep=LINK_KEEP_BOTH) == degrade_link(
            "讨论帖", "https://x.com/a"
        )


class TestBodyLimitConstant:
    def test_platform_limit(self):
        """B站 专栏正文硬上限：100000 字，超了整篇发不出去。"""
        assert MAX_BODY_CHARS == 100_000
