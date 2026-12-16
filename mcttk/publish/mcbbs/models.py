"""mcttk/publish/mcbbs/models.py — MCBBS 发帖、帖子探测与论坛列表的数据结构。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class PostResult:
    """一次发帖的结果。

    帖子 ID 与「要不要审核」必须一起带出来：Discuz 对 displayorder < 0（审核中）
    的帖子拒绝设置高亮，而这类响应往往又不带可用的帖子地址。少了这两个值，
    审核中的帖子就再也补不上高亮了。
    """

    url: str
    tid: int | None = None
    needs_audit: bool = False
    # 帖子 ID 的来源：发帖响应最可靠；「我的帖子」精确标题回查只用于结果不明后的补认领。
    tid_source: str = "发帖响应"


class PostResultUnknown(RuntimeError):
    """发帖请求可能已经成功、但响应无法确认结果；不能按普通失败直接重发。

    existing_tids 是提交前「我的帖子」里已有的同标题 tid 快照：本轮与下一轮都只认
    快照之外的新帖；None 表示没有可靠快照，此时不能自动认领。
    """

    def __init__(self, message: str = "", *, existing_tids: set[int] | None = None):
        super().__init__(message)
        self.existing_tids = existing_tids


@dataclass(frozen=True)
class MyThread:
    """「我的帖子」列表里的一行。

    recy 是站点对回收站帖子的标记（标题加删除线，Discuz 模板的 class="recy"）：
    这类帖子要么已删除、要么测试后删除、要么人工翻译后撤掉 AI 翻译版，
    都不该再回填高亮。forum_* 用来按版块排除（例如块讯回收区）。
    """

    tid: int
    title: str
    recy: bool = False
    forum_fid: int | None = None
    forum_name: str = ""


@dataclass(frozen=True)
class ThreadProbe:
    """帖子页探测结果：游客可见性，以及面包屑里透露的版块信息。"""

    visible: bool | None
    forum_fid: int | None = None
    crumb: str = ""


@dataclass(frozen=True)
class ForumThread:
    """版块列表里的一行：tid、标题、分类，以及它当前的高亮状态。

    版块列表是唯一能看到「颜色 + 是否加粗」的地方（标题链接上的内联 style），
    「我的帖子」页只有标题，帖子页本身不渲染高亮样式。posted 是列表上显示的发帖
    日期（YYYY-MM-DD），用来判断帖子本身是否已经过期——注意列表默认按最后回复排序，
    行序不代表发帖时间。
    """

    tid: int
    title: str
    typeid: int | None = None
    type_name: str = ""
    color: str = ""
    bold: bool = False
    posted: str = ""
