# 使用手册

> README 只留最短上手路径。这里是完整用法：安装、全部配置项、CLI 参数、日志、
> 新闻来源、词汇表与注意事项。贡献与提交流程见 [CONTRIBUTING.md](../CONTRIBUTING.md)。

**目录**：[快速开始](#快速开始) · [日志](#日志) · [新闻来源](#新闻来源) ·
[新闻类型过滤](#新闻类型过滤) · [模块系统](#模块系统) · [智能词汇表](#智能词汇表) ·
[智能去重机制](#智能去重机制) · [用 GitHub Actions 定时跑](#用-github-actions-定时跑可选需要自己接) ·
[配置参考](#配置参考) · [注意事项](#注意事项)

## 快速开始

### 1. 安装依赖

推荐使用 [uv](https://docs.astral.sh/uv/)：

```bash
uv sync
```

可选依赖按需安装：

```bash
uv sync --extra captcha   # ddddocr + Pillow，用于 MCBBS 验证码自动识别
uv sync --extra feedback  # curl_cffi，用于爬取 Feedback 网站
uv sync --extra login     # qrcode，用于 B站扫码登录工具
```

也可使用 pip：

```bash
pip install -r requirements.txt
```

或手动安装：

```bash
pip install requests beautifulsoup4 urllib3
# 可选：
pip install ddddocr Pillow   # 验证码识别
pip install curl_cffi        # Feedback 爬虫
pip install qrcode           # B站扫码登录
```

### 2. 配置

先复制配置模板（`config/config.json` 已被 `.gitignore` 忽略，不会提交到仓库）：

```bash
cp config/config.sample.json config/config.json   # Windows PowerShell: Copy-Item config/config.sample.json config/config.json
```

然后编辑 `config/config.json`，至少配置 AI 翻译接口：

```json
{
  "openai_compat": {
    "host": "api.your-provider.com",
    "endpoint": "/v1/chat/completions",
    "api_key": "sk-xxx",
    "model": "gpt-4o",
    "max_tokens": 10000,
    "timeout": 120
  }
}
```

如果需要自动发布到 MCBBS：

```json
{
  "mcbbs": {
    "enabled": true,
    "base_url": "https://www.mcbbs.co",
    "username": "你的用户名",
    "password": "你的密码",
    "forum_fid": 45,
    "attach_json": true,
    "sortid_map": {
      "java_snapshot": 4,
      "java_prerelease": 4,
      "java_rc": 4,
      "java_release": 4,
      "bedrock_beta": 20,
      "bedrock_release": 20
    }
  }
}
```

帖子高亮默认开启（`mcbbs.highlight`）。站点对新主题一律进审核，审核中的帖子在
Discuz 里设置不了高亮，所以发帖时只登记一条待补记录：每轮运行先匿名探测帖子页
（404 = 还没过审），确认过审后再登录设置高亮/加粗。色值按版规「二、高亮设定」，
不在 Discuz 色板内的色值会被跳过（记录里会写原因）。`commentary`（时评）按版规
一般不高亮，默认不配颜色即可：

```json
{
  "mcbbs": {
    "highlight": {
      "enabled": true,
      "colors": { "java_release": "#EE1B2E", "java_snapshot": "#3C9D40" },
      "bold_types": [
        "java_release", "java_snapshot", "java_prerelease",
        "java_rc", "bedrock_release", "bedrock_beta"
      ],
      "exclude_forums": ["块讯回收区"],
      "max_attempts": 6,
      "max_age_hours": 168,
      "max_age_days": 30
    }
  }
}
```

`colors` 按新闻类型给色值，缺省（或没有这个类型）就不高亮；`bold_types` 列出的类型
会加粗，默认是全部「版本资讯」（Java 版资讯 / 基岩版资讯两个分类），块讯不加粗；
`exclude_forums` 是永不回填高亮的版块，写名字（按"包含"匹配）或 `fid`（按精确匹配）；
`max_attempts` / `max_age_hours` 是补高亮的放弃条件（**等审核**超时就放弃，不再每轮探测，
计时从登记/提升那一刻算，不是发帖时间）；`max_age_days` 是「多久以前的帖子根本不用管」，
见下面的记录生命周期。`0` 在三个上限里都表示「不限」。

**记录生命周期（`max_age_days`，默认 30 天）**：新闻有时效，一个月前的帖子再补高亮也没有
意义，所以程序不会为它们做任何事：

- 过期判断以**帖子自己的发帖日期**为准（版块列表每行都带），取不到才退回产物的
  `release_date` —— 旧文章被重新发一遍时帖子是新的，照样要上色；
- `--index-history` 跳过过期帖子，不建记录；已经登记过、后来老掉的记录一并清掉
  （标题带删除线的帖子连记录一起作废）；
- 补高亮遇到过期的 `pending` 直接判 `gave_up`，**连探测都不发**；等审核超过
  `max_age_hours` 的同样先判放弃，不再每轮为一个死帖花一次请求；
- 每次落盘前清理：窗口外的 `legacy` / `done` / `gave_up` / `dropped` 删掉。
  **`pending`、加粗中的、以及站点上仍显示为加粗的记录永不删除** —— 待办不能丢，
  加粗的要留着才能随时取消加粗；
- 记录里没有时间戳的老记录会补一次 `registered_at`，从补上那一刻开始算年龄；
- 这一轮什么都没改就不重写文件（每小时一轮，避免无意义的写盘）。

所以 `output/.mcbbs_threads.json` 只留「待办 + 最近一个月 + 所有加粗帖」，不会无限增长。
实测把装了 14 个月的历史账本从 208 条 / 106 KB 收到 44 条 / 25 KB。

**加粗按「分类 + 版本线」收敛，一共 4 个「最新」**：版规是「最新版本加粗」，而 Discuz
的高亮没有「只对最新版生效」的机制。而且「最新」不是一个：Java 版资讯和基岩版资讯各算各的，
每个分类里正式版和测试版也各算各的，所以同时有 4 篇加粗帖才是对的（两红两绿）：

| 分组 | 加粗的那篇 | 颜色 | 现在的例子 |
| --- | --- | --- | --- |
| Java版资讯／正式版 | 最新的正式版 | `#EE1B2E` | `Minecraft Java版 26.3` |
| Java版资讯／测试版 | 最新的快照/预发布/RC | `#3C9D40` | `Minecraft 26.4 快照 9` |
| 基岩版资讯／正式版 | 最新的更新日志/热修复 | `#EE1B2E` | `Minecraft: 基岩版 26.62 热修复更新日志` |
| 基岩版资讯／测试版 | 最新的预览版/测试版 | `#3C9D40` | `Minecraft 预览版 26.70.26 更新日志` |

所以每给一篇新版本帖加粗后，程序会读版块列表（那是唯一能看到高亮样式的地方）把**同一分组里
其它仍然加粗的帖子**改回不加粗 —— 判断依据是站点上真实的 `font-weight: bold`，不是本地记录，
这样历史帖、手工加过粗的帖子也能一起收敛；跨分组的不动（给 Java 测试版加粗不会碰 Java 正式版）。

收敛是**整张列表一次算完再动手**（不是逐篇「谁刚加粗谁就是赢家」）：否则同一批里后处理的
旧版会把先处理的新版取消掉，最后留下的反而是旧版。补加粗失败时整组保持原样，不会把一条版本线
弄成「一篇都不加粗」；认不出颜色的帖子只保留原状，不会用兜底色顶替。

「这篇属于正式版还是测试版」优先看记录的 `news_type`，站点列表里没有记录的帖子按标题认
（快照/预览/测试/候选/预发布/prerelease/preview/beta/snapshot 算测试版，Java版/基岩版 xx
更新日志、热修复算正式版）。

历史遗留或人工改过的加粗用 `--reconcile-bold` 整体对一次账（可以反复跑）：

```bash
python -m mcttk.publish.mcbbs --reconcile-bold --dry-run   # 只列出 4 组各自的最新和要做的动作
python -m mcttk.publish.mcbbs --reconcile-bold             # 真的改论坛
```

历史登记（`--index-history`）会直接跳过两类帖子：

- **标题带删除线**：站点对回收站帖子用 `class="recy"` 加删除线，说明它已删除、
  是测试稿、或者人工翻译后撤掉了 AI 翻译版；
- **落在 `exclude_forums` 里的版块**：例如块讯回收区。

补高亮阶段还会用帖子页面的面包屑复核一次版块（帖子过审后被移动/删除的情况），
命中排除名单的直接标记为 `dropped`，不会再去提交高亮。

**怎么验证高亮是否真的生效**：高亮样式只渲染在版块列表里，所以直接对照列表看：

```bash
# 记录 vs 站点，逐条打「一致/不一致」（只读，不登录；读不到版块列表时退出码非 0）
python -m mcttk.publish.mcbbs --highlight-status

# 单篇试色 + 试加粗：先 --dry-run 看色号，再真跑，然后重新跑一次 --highlight-status
# 只处理指定的这一篇，不会顺手提交队列里别的 pending
python -m mcttk.publish.mcbbs --highlight-stem news_xxx --bold --dry-run
python -m mcttk.publish.mcbbs --highlight-stem news_xxx --bold
python -m mcttk.publish.mcbbs --highlight-status
```

输出形如 `一致 | tid=6808 | 记录 #3C9D40 加粗 | 站点 #3C9D40 加粗 | 标题`；
不一致就是没生效或被人改过。也可以直接打开版块列表看标题链接的
`style="font-weight: bold;color: #3C9D40;"`。

默认色值对应幻翼块讯版规「二、高亮设定」：

| 新闻类型 | 版规分类 | 色值 |
| --- | --- | --- |
| `java_release` / `bedrock_release` | 版本资讯（正式版） | `#EE1B2E` |
| `java_snapshot` / `java_prerelease` / `java_rc` / `bedrock_beta` | 版本资讯（快照/测试版） | `#3C9D40` |
| `normal`（兜底，块讯） | 块讯 / 基岩块讯 | `#EC1282` |
| `commentary` | 时评（一般不高亮） | 不配颜色 |

加粗只发生在版本资讯（`bold_types` 默认全量），且每个分组里只保留最新一篇加粗
（见上面的 4 个「最新」）。

高亮状态记在 `output/.mcbbs_threads.json`（`state` 取 `pending` / `done` / `gave_up` /
`dropped` / `legacy`），与「发没发」的 `output/.posted.json` 分开：

- 发帖成功只写一条 `pending`，帖子 ID 拿不到时靠「我的帖子」按标题补齐
- 每轮运行先游客探测帖子页：仍在审核不算重试，超过 `max_attempts`/`max_age_hours` 才放弃；
  超过 `max_age_days` 的连探测都不发，直接判放弃
- 只有确实过审了才会登录，避免多跑验证码
- 历史帖用 `python -m mcttk.publish.mcbbs --index-history` 只登记成 `legacy`（不动论坛），
  颜色与是否加粗取自版块列表的现状，再用 `--highlight-legacy N` 限量挑最近的几篇真正上色
- 窗口外的旧记录在落盘前自动清理，`pending` 与加粗中的记录永久保留

如果需要发布到 B站专栏，先用扫码工具拿登录 cookie（不用手动开 F12 复制）：

```bash
uv sync --extra login            # 首次：装二维码渲染依赖（qrcode）
uv run python -m mcttk.tools.bili_login
```

终端会打印二维码，用 B站 App 扫码确认后，`SESSDATA` / `bili_jct` 会写进
`config/bili_cookies.json`（已 gitignore，不入库；也可改用环境变量）。重复运行会覆盖旧值，
cookie 过期（投稿报 `-101` / `-111`）时重跑一次即可。然后在 `config.json` 里打开：

```json
{
  "bilibili": {
    "enabled": true,
    "renderer": "opus",
    "submit": "draft",
    "publish_types": ["java_snapshot", "java_release", "bedrock_release"],
    "exclude_sources": ["feedback"]
  }
}
```

`renderer` 选正文模型：`"html"`（默认，老接口收 HTML 字符串，只存草稿/提交审核两态）或
`"opus"`（新版编辑器的段模型，能写封面、摘要与「AI 辅助创作」声明）。`submit: "draft"`
只存草稿，需要你到创作中心手动发布；确认排版与标题没问题后再改成 `"publish"` 自动发布
（opus 模式下会先存草稿再按草稿号发布，发布失败草稿仍在）。

**凭据来源**（按优先级）：环境变量 `BILI_SESSDATA` / `BILI_JCT` → `bilibili.cookie_file`
（默认 `config/bili_cookies.json`）。环境变量是空串时按「没设置」处理、回落到 cookie 文件，
所以 Docker Compose 里留空 `BILI_SESSDATA=` 不会把文件里的值覆盖掉。两处都没有 cookie 时
专栏整段跳过（日志一条 WARNING，不计入失败），其余流程照常跑。

**首次启用会先做基线**：`output/.posted_bili.json` 不存在时，第一次运行把
`output` 里已有的 `news_*.json` 全部记为「已投稿」并写出该文件（即使内容是 `[]`），
**一篇都不投**，之后只投新翻译的文章。升级到带专栏的版本时不用手动清理历史。
要补投历史：删掉 `output/.posted_bili.json`，再用 `--post-only --publish bilibili --bili-backfill` 跑
（`--bili-backfill` 就是「这次明确要补投，别做基线」的开关，同样受 `max_per_run` 限制，
一次投不完就多跑几次）。

**运行期失败才会自动补投**：运行期实际投稿失败的文章记在 `output/.bili_failures.json`，
下一轮全流程（即使没有新文章也会检查这个队列）最多再尝试
`retry.bili_publish_max_attempts`（默认 3，含首次）次；超过后保留
`gave_up` 记录、不再自动补投，可用 `--post-only` 人工重试。投稿结果不明（接口报错但稿件
可能已生成且回查未确认）记为 `unknown`，**不会**自动重投，需先到创作中心核对。
历史未投稿文章不会因为全流程自动补投进入队列，仍只通过 `--post-only` 补投。

**投放范围**（`publish_types` / `exclude_sources`）在投稿前按文章元数据过滤：

- `publish_types`：允许投专栏的文章类型，取值同抓取阶段的分类
  （`java_snapshot` / `java_prerelease` / `java_rc` / `java_release` / `bedrock_beta` / `bedrock_release`）。
  模板默认是**版本发布类全放**，于是官方 API 的「快讯」（类型落到 `other`）和时评不会进专栏。
- `exclude_sources`：不投专栏的来源，默认排除 `feedback`（论坛式的更新日志搬运）。
  目前能区分 `minecraft_api`、`version_manifest`（Piston 版本清单补齐）与 `feedback`；
  旧版生成的产物里可能仍记为 `minecraft_api`，按来源排除时以产物里实际保存的 `source` 为准。
- 两项**留空或删掉即不过滤**（老配置行为不变）；被跳过的文章会在日志里逐条写明原因。

`bilibili.max_per_run`（默认 3）对全流程和 `--post-only` 都生效：单次运行最多投这么多篇，
剩下的不会自动进入全流程队列，补投用 `--post-only`；运行期失败记录按上面的重试规则处理。

**审核通过后的群推送（pushrelay）**：`notify.enabled` 打开后，MCBBS 发帖成功与 B站专栏投稿成功
（`submit: "publish"`，草稿不算）都不会立刻推送，而是先按文章 stem 登记到
`output/.notify_pending.json`；每个平台保存自己的标题/摘要快照（`platforms.mcbbs` /
`platforms.bili`），同一篇文章在两个平台的条目会合并到同一个 stem。通知账本
`output/.notify_ledger.json` 记录已交付的 stem 和各平台上次处理到的位置；首次启用会把当时
已发布记录里的历史文章登记为基线，不会把旧文章整批补推。发帖后通知登记失败（例如队列写盘失败）
不影响已成功的发帖；下一轮会扫描 `.posted.json` / `.posted_bili.json` 里缺失通知状态的 stem，
并结合发帖时写入的 `output/.mcbbs_posts.json` / `output/.bili_posts.json` 补登记。下一轮运行
（全流程或 `--post-only`，默认每小时一次）会分别确认：

- MCBBS：匿名探测帖子页，确认帖子已过审可见；
- B站：回查创作中心稿件列表，确认 `state` 为已发布（`0`/`1`）。

**任一平台确认可见/发布就写** `output/notify/inbox/<stem>.txt`，把「标题 + 摘要 + 短链接」发出去；
文案取「已确认可见平台」自己的标题与摘要快照，不会拿未过审版本的文案放行另一个平台；如果同一篇文章
在另一个平台也登记过但仍在审核，它的短链接会一并附上，至少有一条能正常打开。**同一个 stem 只通知
一次** 是正常路径：首次通知后另一个平台才过审不会补发，也不会改写已经写入的 inbox 消息。两个平台都还在审核时
留在队列；B站未通过/已删除（`-1`/`-4`）时若还有 MCBBS 条目就继续等 MCBBS 过审（同时去掉被拒平台
的文案与链接），否则丢弃并记日志。待推送条目超过 `notify.pending_max_age_hours`（默认 168 小时）
仍未确认就移出队列并记日志；已经确认可见的不受影响。回查放在本轮发布之前，所以当轮刚发的文章
一定等到下一轮确认；`--dry-run` / `--scrape-only` 不回查。缺 B站 cookie 时 B站状态本轮不更新，
但 MCBBS 条目仍按匿名探测处理。B站被拒时若拒绝状态写入账本失败，不会阻塞同一篇
MCBBS 的交付：先剥离 B站快照继续处理 MCBBS；只有没有其它可交付平台时才保留条目下轮重试。

**交付语义是至少一次，而不是恰好一次**：正常路径下同一 stem 只生成一份通知意图，但故障窗口会重复：

1. MCTTK 已经写入 inbox、还没来得及写账本（写盘失败或进程被杀），如果 pushrelay 已经取走并删除 inbox
   文件，下一轮回查会再写一次同名的 `<stem>.txt`；
2. pushrelay 发送成功后移入 `sent/` 失败，或发送请求已被 QQ 受理但响应丢失，pushrelay 按网络错误重试。

账本里的 `delivery` 只表示「已写入 inbox」，不是「群消息已收到」。如果要求同一 stem 绝不重复，需要
pushrelay 按 `<stem>` 做持久去重；只改 MCTTK 无法承诺恰好一次。

推送文本样例：

```text
【幻翼块讯 更新】
Minecraft 26.4.1 候选版本 3 [AI翻译]

Minecraft 26.4.1 候选版本 3 已发布，包含多项崩溃与性能修复。

bilibili.com/opus/1282099432102297605
mcbbs.co/thread-6969-1-1.html
```

只有一个平台发布成功（或被过滤掉另一个平台）时，链接区只有那一行；两个平台都有链接时按
「B站在前、MCBBS 在后」各占一行。抬头统一为 `【幻翼块讯 更新】`。

注意：

- 同一篇文章的链接只在**第一次**写入 inbox 时合并，且不会改写已经写入的消息；首次通知后另一个平台
  才发布/过审，不会补发。先检查 inbox / sent，再决定是否需要人工补发。
- 独立运行 `python -m mcttk.publish.mcbbs` 发帖成功也会登记通知；其 `--dir` 必须与 `output.save_dir` 一致，否则通知
  条目写在 `--dir` 下，例行回查不会读取。目录不一致时，把该目录下的 `.notify_pending.json`、
  `.notify_ledger.json`、`.mcbbs_posts.json`、`.mcbbs_threads.json`、`notify/` 移到
  `output.save_dir` 对应位置（或调整配置）后再跑回查。
- 手动运行与定时任务可能重叠；队列读改写和交付前校验由进程间锁串行化。
- 回滚到旧版本前，先让当前版本把待处理通知跑完，或备份/清理 `.notify_pending.json`；队列里的 v2 条目
  （带 `version`/`platforms`、没有旧顶层字段）会被旧版本忽略，不会误发，但旧版本也不会继续处理它们。
  `.notify_ledger.json`、`.mcbbs_posts.json`、`.bili_posts.json` 是通知专用状态，旧版本不读取。
- MCBBS 响应为 `(需审核)` 且没有 tid 时，通知身份来自发帖时写入的 `.mcbbs_posts.json`（与高亮开关
  无关）；仍然拿不到 tid 时，回查会登录「我的帖子」按**精确标题**找唯一帖子，找不到、同标题多个候选
  或来自列表兜底的 tid 都不会用于推送。`.mcbbs_threads.json` 只负责高亮，不再作为通知身份来源。
  单轮 MCBBS 探测有总时限，超时的条目留到下轮，并会被轮转到未超时条目之后。

链接去掉协议头与 `www.`（实测 QQ 主动消息带 `http://` / `https://` 可能被拒）。MCTTK 只负责写
`output/notify/inbox/`，目标群、凭据、发送节奏都由 pushrelay 侧配置：pushrelay 容器需要把
`MCTTK/output/notify` 挂到 `/notify`，并在自己的 `jobs.json` 加一条 `"type": "inbox"` 任务。
`--bili-backfill` 补投的历史文章同样会经过这一审核确认队列。`--publish` 只限制本轮投稿目标，不限制
通知回查：只要 `notify.enabled` 为 true 且队列里还有待审核条目，`--publish mcbbs` 也会回查并写入
对应平台的群推送文本（`bilibili.enabled: false` 同样不阻止回查已有的 B站条目）。只想暂停后续通知、
保留发帖时，把 `notify.enabled` 设为 false；该开关只停止后续登记与回查，不会清除或阻止发送已写入
`output/notify/inbox/` 的文件，要立即停发还需暂停 pushrelay 的 inbox 扫描任务（并自行决定是否清理未发送文件）。
关闭期间新发布的文章不会在重新打开后补推（账本会记下各平台最后处理到的位置）。

也可以通过 `.env` 文件或环境变量传入敏感信息（优先级高于 config.json）：

```
OPENAI_API_KEY=sk-xxx
MCBBS_USERNAME=your_username
MCBBS_PASSWORD=your_password
MCBBS_CAPTCHA_ANSWER=备用验证码   # 注意：该项请勿在.env中配置，当前版本未启用
```

MCBBS_CAPTCHA_ANSWER 仅作占位，未来添加安全回答验证时使用

当前版本下配置后，会导致验证码输出错误


### 3. 运行

```bash
# 全流程：爬取 → 翻译 → 转换 → 发布（各平台是否发布由 enabled 决定）
python main.py

# 仅检测新新闻（不实际处理）
python main.py --dry-run

# 只爬取翻译，不发布
python main.py --scrape-only

# 只发布 output 目录中已翻译但未发布的文件
python main.py --post-only
# （全流程默认也会补发，见 retry.backfill_unposted；这个开关关掉后才需要手动跑）

# 只投 B站专栏，不碰 MCBBS
python main.py --publish bilibili

# 把 B站专栏里积压的历史文章补投出去（跳过首次基线，配合 --post-only）
python main.py --post-only --publish bilibili --bili-backfill

# 只投 MCBBS（启用 notify 时仍会回查待审核推送；notify.enabled=false 只停后续通知，已写入 inbox 的文件仍需暂停 pushrelay 的 inbox 任务才会停发）
python main.py --publish mcbbs

# 完全不发布
python main.py --publish none

# 发布时跳过图片上传 / JSON 附件（只对 MCBBS 生效）
python main.py --no-image
python main.py --no-json

# 只补帖子高亮（审核已通过的帖子），不发帖
python -m mcttk.publish.mcbbs --highlight-only

# 把「我的帖子」里对得上 output 产物的历史帖登记为 legacy（只写本地记录，不动论坛）
# 删除线帖子、落在 exclude_forums 里的版块会被跳过；加 --dry-run 只打印不写文件
python -m mcttk.publish.mcbbs --index-history --dry-run
python -m mcttk.publish.mcbbs --index-history

# 把最近 3 条历史登记提升为待高亮并执行（会真的改论坛，先用 --dry-run 看清单）
python -m mcttk.publish.mcbbs --highlight-legacy 3 --dry-run
python -m mcttk.publish.mcbbs --highlight-legacy 3

# 对照站点现有颜色/加粗检查本地记录（只读，不改论坛）
python -m mcttk.publish.mcbbs --highlight-status

# 加粗整体对账：4 个分组（Java/基岩 × 正式版/测试版）各只留最新一篇加粗
python -m mcttk.publish.mcbbs --reconcile-bold --dry-run
python -m mcttk.publish.mcbbs --reconcile-bold

# 单篇验证：只补这一篇，可强制样式；先 --dry-run 看要提交的色号与加粗位
python -m mcttk.publish.mcbbs --highlight-stem news_xxx --bold --dry-run
python -m mcttk.publish.mcbbs --highlight-stem news_xxx --bold
python -m mcttk.publish.mcbbs --highlight-stem news_xxx --no-bold

# 不依赖 output 产物，直接指定一篇帖子（色值必须给，取 Discuz 色板）
# 不加 --bold/--no-bold 时沿用站上现状，不会把人工加粗的帖子取消加粗
python -m mcttk.publish.mcbbs --highlight-tid 6816 --color "#EC1282" --dry-run
python -m mcttk.publish.mcbbs --highlight-tid 6816 --color "#EC1282"
python -m mcttk.publish.mcbbs --highlight-tid 6772 --color "#2B65B7" --bold
```

## 日志

日志按天写入 `logs/mcttk_YYYY-MM-DD.log`，同时打印到控制台（容器里就是 `docker logs`）。
除 `logging` 记录的消息外，`print()` 与标准错误也会同步进同一份文件（标记为
`[STDOUT]` / `[STDERR]`），所以容器 stdout 里出现过的内容不会只留在 `docker logs` 里。

每次运行都会记录下面这些内容：

| 阶段 | 记录内容 |
|---|---|
| 运行 | 模式、输出目录、状态文件、翻译模型、启用类型、Feedback 栏目、MCBBS 开关、B站专栏开关（含 cookie 是否就位）、日志文件路径 |
| 采集 | 每个来源（官方 API / Java 版本清单 / Feedback）拿到多少条、去重与类型过滤结果、耗时 |
| 状态 | 候选 / 已处理 / 本次待处理条数，首次运行的标记情况 |
| 解析 | 文章标题、内容块数量与类型分布、发布日期、耗时 |
| 翻译 | 标题原文与译文、正文可译块数、成功/失败块数、原文字符 → 译文字符、批次数、每次 API 调用的耗时与 token 用量 |
| 保存 | JSON / 头图 / BBCode / Markdown 的完整路径与文件大小 |
| 发布 | 登录结果、每篇发帖结果、**帖子地址**、耗时；失败时附异常堆栈 |
| 发布排查 | 登录页/验证码页解析失败时记 `[登录排查]`，并把响应写进日志目录 `mcbbs_login_*.html`（`auth` 令牌与密码框已打码） |
| 汇总 | 每轮结束一行：来源条数 / 新增条数 / 翻译篇数 / 发帖成功失败 / 总用时 |

日志示例（节选）：

```text
2026-11-14 20:01:09 [INFO] ================== MCTTK 运行开始 ==================
2026-11-14 20:01:09 [INFO] [配置] 模式: full | 输出目录: output | 状态文件: output/.state.json
2026-11-14 20:01:10 [INFO] [主] 来源 minecraft_api: 新并入 3 条（原始 5 条，用时 1.2s）
2026-11-14 20:01:10 [INFO] [主] 来源 version_manifest: 新并入 1 条（原始 1 条，用时 0.6s）
2026-11-14 20:01:12 [INFO] [主] 来源 feedback: 6 条（基岩正式版更新日志 3 条，基岩测试版更新日志 3 条，用时 1.8s）
2026-11-14 20:01:12 [INFO] [主] 状态检查: 候选 10 条，已处理 9 条，本次待处理 1 条
2026-11-14 20:01:12 [INFO] ================== [1/1] Minecraft Beta & Preview - 26.70.24 ==================
2026-11-14 20:01:12 [INFO] [主] 来源: feedback | 类型: feedback | 链接: https://feedback.minecraft.net/...
2026-11-14 20:01:15 [INFO] [翻译] 标题: 原文「Minecraft Beta & Preview - 26.70.24」→ 译文「Minecraft 基岩版 测试版 - 26.70.24」
2026-11-14 20:02:31 [INFO] [翻译] 正文完成: 58/61 块成功，3 块保留原文（原文 18342 字符 → 译文 16210 字符，6 批次，用时 76.4s）
2026-11-14 20:02:31 [INFO] [主] 翻译覆盖: 58/61 块（95%），原文 18342 字符 → 译文 16210 字符
2026-11-14 20:02:31 [INFO] [保存] JSON 已写入: output/news_xxx.json（60.8 KB，61 块）
2026-11-14 20:02:33 [INFO] [主] 头图已保存: output/news_xxx.jpg（127.3 KB，用时 1.9s）
2026-11-14 20:02:33 [INFO] [主] 已生成 BBCode: output/news_xxx.txt（28.4 KB）
2026-11-14 20:02:33 [INFO] [主] 已生成 Markdown: output/news_xxx.md（26.4 KB）
2026-11-14 20:02:41 [INFO] [发布] ✓ 发帖成功: https://www.mcbbs.co/thread-123456-1-1.html（用时 7.8s）
2026-11-14 20:02:44 [INFO] [汇总] 模式=full | 来源 10 条 | 新增 1 条 | 翻译完成 1 篇 | 发帖成功 1 | 发帖失败 0 | 总用时 95.3s
```

### 调整日志行为

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `MCTTK_LOG_LEVEL` | `INFO` | 日志级别；排查问题时设 `DEBUG`（多出请求头、逐条新闻、分批明细） |
| `MCTTK_LOG_DIR` | `logs` | 日志目录 |
| `MCTTK_LOG_KEEP_DAYS` | `90` | 保留天数，启动时清理超期文件；`0` 表示永久保留 |
| `MCTTK_LOG_CONSOLE` | `1` | 是否同时输出到控制台 |
| `MCTTK_LOG_CAPTURE` | `1` | 是否把 `print()` / stderr 一并写进日志文件 |

Docker 默认入口 `python -m mcttk.scheduler` 另有：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `MCTTK_INTERVAL` | `3600` | 调度间隔秒数（1 小时），同时作为对齐网格（见下） |
| `MCTTK_RUN_TIMEOUT` | `3600` | 单轮 `main.py` 超时秒数（1 小时），超时会记录错误并进入下一轮 |
| `TZ` | 镜像默认 `UTC` | 容器时区，决定"整点"按哪个时区算；北京时间用 `Asia/Shanghai` |

调度按**本地时间对齐**：以当天 00:00 为网格起点，每轮跑完后等到下一个
`MCTTK_INTERVAL` 的整数倍时刻再跑（`3600` → 整点，`600` → 每 10 分钟），
不会因为单轮耗时而逐轮漂移；容器启动后的第一轮仍然是立即执行。
`UTC` 与北京时间相差整小时，所以两种时区下"整点"是同一批时刻。

排查历史问题直接看 `logs/` 目录即可；常见过滤：

```bash
grep -E "\[汇总\]|发帖成功|发帖失败|ERROR" logs/mcttk_*.log
grep "来源 minecraft_api" logs/mcttk_*.log    # 确认官方 API 是否有返回
```


## 新闻来源

### Mojang Piston 版本清单（补充 Java 版本日志）

官方搜索 API 的 `sortType=Recent` 按**索引时间**而非发布日期排序，版本更新日志可能不在返回窗口内。因此程序额外读取 Mojang 版本清单来补齐 Java 版本日志：

```json
{
  "version_manifest": {
    "enabled": true,
    "manifest_url": "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
    "max_versions": 5,
    "url_templates": {
      "java_snapshot": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
      "java_prerelease": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
      "java_rc": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
      "java_release": "https://www.minecraft.net/zh-hans/article/minecraft-java-edition-{version_id}"
    }
  }
}
```

- 两个来源的结果会**按 URL 合并去重**；API 已返回同一篇文章时保留 API 版本（元数据更全）
- 官网对四类版本使用**不同 slug**：快照 `minecraft-26-4-snapshot-9`、预发布
  `minecraft-26-4-pre-release-2`、RC `minecraft-26-3-release-candidate-3`、正式版
  `minecraft-java-edition-26-3`。Piston 的版本 ID 是 `26.4-pre-2` / `26.3-rc-3`，
  程序会把 `-pre` / `-rc` 展开成官网写法；`url_templates` 中未列出的类型会被跳过
- 候选生成后先做一次 HEAD 探测：只有明确的 404/410 才跳过。版本清单常早于官网
  文章页更新（例如 26.4-pre-2 清单 10:00Z、文章 11:30Z），盲拼 URL 在这段时间会
  404；网络异常或其它状态码按「可能存在」放行，避免探测本身吞掉候选
- `max_versions` 是**探测次数上限**（最多 HEAD N 个候选），不是产出条数：模板配错
  或官网暂时缺页时不会一路扫到清单尾部；窗口内未上线的候选下一轮会重新探测，
  超出窗口的候选不再回看（搜索 API 仍是兜底来源）
- 实测：API 返回窗口内只有 `26.4 Snapshot 1`，而版本清单补齐了 `26.3-snapshot-8/9/10`

### Minecraft 官方 API

从 `https://net-secondary.web.minecraft-services.net/api/v1.0/zh-cn/search` 获取最新新闻，支持按类型过滤。

> 注意：`sortType` 必须为 `Recent`（首字母大写）。写成 `recent` 或省略该参数会返回 2018 年的旧文章。

### Feedback 网站

从 `https://feedback.minecraft.net` 爬取更新日志，在 `config/config.json` 的 `feedback_site` 中配置：

> **默认走 Zendesk Help Center 公开 API**（`use_api`，默认 `true`）。页面和 RSS 会触发 Cloudflare
> 挑战（`403` + `cf-mitigated: challenge`），而官方 JSON API 可稳定访问，且列表接口已包含正文，
> 因此优先用 API 抓取；API 不可用时才回退到页面解析。每个栏目需要配置 `section_id`。

```json
{
  "feedback_site": {
    "enabled": true,
    "base_url": "https://feedback.minecraft.net",
    "use_api": true,
    "api_locale": "en-us",
    "sections": [
      {
        "name": "Release Changelogs",
        "name_cn": "基岩正式版更新日志",
        "section_id": "360001186971",
        "enabled": true,
        "articles_count": 3
      },
      {
        "name": "Beta and Preview Information and Changelogs",
        "name_cn": "基岩测试版更新日志",
        "section_id": "360001185332",
        "enabled": true,
        "articles_count": 3
      }
    ]
  }
}
```

Feedback 文章不受 `news_types` 过滤控制，由各 section 的 `enabled` 字段单独控制。

## 新闻类型过滤

在 `config/config.json` 的 `news_types` 中控制只处理哪些类型的官方 API 新闻：

```json
{
  "news_types": {
    "java_release":   true,
    "java_snapshot":  true,
    "java_prerelease": false,
    "java_rc":        false,
    "bedrock_release": true,
    "bedrock_beta":   true
  }
}
```

类型根据文章标题关键词自动判断：

| 关键词 | 类型 |
|---|---|
| `Snapshot` | `java_snapshot` |
| `Pre-Release` / `Prerelease` | `java_prerelease` |
| `Release Candidate` | `java_rc` |
| `Java Edition` / 版本号如 `1.21` | `java_release` |
| `Bedrock` | `bedrock_release` |
| `Beta` / `Preview` | `bedrock_beta` |

## 模块系统

`config/modules_config.json` 定义帖子的头部/尾部模板，按新闻类型自动匹配插入。

- `default_modules`：内置模板（Java 快照、预发布、RC、正式版；基岩测试版、正式版；时评；普通资讯）
- `custom_modules`：自定义模板，始终插入（位于内容与尾部之间）
- `position`：`"start"` 插入头部，`"end"` 插入尾部
- `enabled`：`true` 表示对所有类型生效，`false` 表示仅对匹配类型生效
- `order`：排序权重，数字越小越靠前
- `platform`：模块适用的发布平台，`"all"`（两边共用）/ `"mcbbs"` / `"bilibili"`。**缺省按 `"mcbbs"` 处理**，避免 MCBBS 版面的表格模板漏到专栏

每个模块支持 `content`（BBCode）、`bbcode_content`、`markdown_content` 字段，转换时自动选择对应格式。

### 平台差异

- 当前共用（`"platform": "all"`）：各类型开头说明、结尾开源协议。
- MCBBS 独占：结尾的「实用链接 / 如何游玩 / 想了解更多资讯」等模块，里面全是 MCBBS 站内链接。
- 专栏独占：`module_bili_footer`（外部来源与更新条目追踪），B站 读者不关心 MCBBS 版块，所以单独写了一份官方站点链接。
  该模块**已默认开启**：超链接降级成 `文字（URL）` 之后，这组来源在正文里既看得到名字也看得到地址
  （原先因为 B站 剥链接、只剩名字而暂时关掉，见 [`archive/2026-11-15-bilibili-column.md`](archive/2026-11-15-bilibili-column.md) §9.2、§9.7）。
  内容里因此不再写 `[url]`，直接用「名称：地址」的纯文本，两种正文模型渲染出来一致。
- 开头署名拆成两份：`module_sign`（`mcbbs`）与 `module_sign_bili`（`bilibili`），平台互斥。
  专栏那份**只把项目地址挂成链接**，deepseek / MiMo 只写名字：这两个工具主页在专栏里会被降级成
  「deepseek（https://www.deepseek.com/）」，实测把「动态-专栏」约 90 字的预览窗口整段吃掉，
  读者只看到千篇一律的 AI 提示
  （见 [`archive/2026-11-19-bilibili专栏-开头摘要实测.txt`](archive/2026-11-19-bilibili专栏-开头摘要实测.txt)）；
  论坛那份保持三个 `[url]` 可点链接不变。`platform` 若写成 `all`，两份会同时在专栏生效、署名打印两遍。

渲染专栏正文时，模块里的 BBCode 会被降级：粗体、列表保留（`[b]`→`<strong>`、`[list]`→`<ul>`），
链接只有项目署名还保留成 `<a>` / link 节点，其余一律降级成 `文字（URL）`；
表格/彩色/浮动/图标和 `[size=0px]` 隐藏文本会被丢弃——专栏没有这些等价物，留着只会显示成脏标签或
把「本帖来自www.mcbbs.co」这类隐藏文字曝光出来。

**双语正文的链接只留一半**（模块模板不变）：译文里只留显示文字、原文里只留地址。
`[MCPE-244145](https://bugs.mojang.com/browse/MCPE-244145)` 因此渲染成
「冻尸的近战伤害现在与僵尸相同（MCPE-244145）」+「Frostbite now has the same melee damage as
Zombie ( https://bugs.mojang.com/browse/MCPE-244145 )」——同一个地址只占一遍字数。
模块模板里一个地址只出现一次（署名、下载地址），所以那边仍是 `文字（URL）`，两边都不丢。

### 专栏正文字数上限

B站 专栏正文有 **100000 字**硬上限（编辑器直接拒绝超长正文），而双语对照的 Java 正式版更新日志
轻松超过去（26.4 实测 150713 字）。转换阶段按固定顺序压缩，**译文一个字都不删**：

1. 同一个地址在译文、原文各只留一半（见上一节），重复的 URL 不再占两遍；
2. 仍然超限就从**文末**开始**整块**丢英文原文，只保留译文：读到最后几段时只剩中文，开头几段
   仍是完整双语（「动态-专栏」预览与开头正文最有用）。丢的是整段 / 整个列表项，不会在一段
   中间截断，丢到刚好压回上限以内为止；
3. 只剩译文仍然超限时按「能丢的都丢」产出并告警——该做的是精简文章，程序不会连中文一起砍。

- `bilibili.max_body_chars` 是这条上限（默认 `100000`，`0` = 不限）。字数按正文可见文字估算，
  段间换行也算 1 个字，宁可多算：多算只会多丢一段英文，少算则整篇被拒。
- `bilibili.keep_bilingual_headings`（默认见配置样例）是**免裁小节**：标题的原文或译文包含
  其中任一项（不区分大小写）时，这一小节（到下一个同级或更高级标题为止）的英文原文不参与裁剪。
  官方更新日志的落款小节就是靠它保住的——`Get the Release` 里放着启动器、跨平台服务器 jar、
  漏洞追踪器、反馈网站的地址，而这些地址只写在英文原文副本上（译文按语种只留链接文字），
  从文末丢原文时正好先丢这一节，读者就下不到 jar、也打不开漏洞追踪器。配成 `[]` = 全部可裁。
- 被裁掉的块只剩译文，那一段里的链接地址会跟着英文原文一起消失（译文按语种只留显示文字）。
  要保住某个小节的地址，把它的标题关键词加进 `bilibili.keep_bilingual_headings`。
- 老产物（旧版本或旧配置生成的 `.opus.json` / `.html`）超过上限时，投稿前会按当前规则自动
  重新生成（`main._ensure_bili_content`），不必手动删产物；但**调高**上限或**改动**免裁名单
  不会触发重建（产物已经合规），想让英文原文回来就删掉产物再投。
- 裁剪只作用于专栏产物：`.txt`（BBCode）与 `.md` 仍是完整双语，论坛那边不受影响。

### 开头摘要

B站「动态-专栏」只预览正文开头约 90 字（实测 93 字，见
[`archive/2026-11-19-bilibili专栏-开头摘要实测.txt`](archive/2026-11-19-bilibili专栏-开头摘要实测.txt)），
署名模块排在最前面时，读者每次看到的都是同一句「本文 AI 翻译……」提示，正文一个字都露不出来。
所以 MCBBS 与 B站专栏正文最前面都会加一行 `摘要：…`（粗体标签 + 一句中文摘要）：
`convert_to_bbcode` 输出 `[b]摘要：[/b]…`，`convert_to_markdown` 输出 `**摘要：**…`，
`convert_to_bili_html` / `convert_to_bili_opus` 输出粗体标签。

- **怎么生成**：翻译全部完成后，把标题 + 译文（跳过图片/代码块，最多 `summary.input_max_chars` 字）
  发给同一个翻译 API 总结一句，写进 JSON 的 `translated_summary` 字段。摘要只在 Python 侧联网时
  才可能生成，转换器不联网，所以不能等排版时再算。`bilibili.enabled` 与 `mcbbs.enabled` 都为
  `false` 时**完全不生成**——摘要没有使用者，不为每篇文章白花一次调用。
- **兜底**：摘要请求失败（含 `translate_text` 兜不住的请求异常）、返回为空，或 `summary.enabled`
  为 `false` 时，退回本地截取：优先正文前几段 `p` 块，整篇只有列表/标题时退而取这些块——
  摘要粗糙可以接受，开头空着不行，**任何情况下都不能因此跳过整篇文章**。这条兜底路径才按字数截
  （它本身就是一段截取）。
- **顺序**：摘要 → 开头模块（署名等）→ 标题 → 元信息 → 正文。摘要必须第一个，「动态-专栏」才会显示它，
  MCBBS 版则排在「【本文Ai翻译及Ai排版借助了：…】」署名模块前面。
- **渲染**：摘要按纯文本处理（`**摘要：**` + 内容直接交给 Markdown 渲染器），**不走模块那套
  BBCode→Markdown 解析**，否则模型输出里的 `[url=…]`、`[b]` 会被当成排版指令；MCBBS BBCode 版
  额外把摘要里的 `[` / `]` 转成全角，避免被论坛解析成 BBCode。
- **老产物**：已有的 JSON 没有 `translated_summary`，重跑转换照旧开头，不会报错也不会补造；
  想让旧稿也有摘要，得重跑一次翻译（或在 JSON 里手写该字段后重跑转换）。
- 同一个字段也会作为 B站 草稿的 `summary`（`bilibili.summary_max_chars` 截断，B站 字段本身的长度限制），
  专栏列表与搜索里显示的就是它，而不是正文开头。
- 字数配置写错（如 `"max_chars": "80字"`）时按默认值处理并告警，不会把文章的翻译成果一起丢掉。

```json
"summary": {
  "enabled": true,
  "min_chars": 40,
  "max_chars": 80,
  "input_max_chars": 6000
}
```

`min_chars` / `max_chars` 只是**写进提示词的提醒**（`输出长度参考：40～80 个字符…不是硬限制`），
程序不按字数硬切：**只给上限时模型容易拿「26.4 快照 9 发布。」这类一句话应付**，字数合规但等于没说，
所以下限用来逼它把版本号与主要改动写进去；而更新日志重构后常常一篇文章塞进一堆改动，
长一点的摘要也比被切成半句有用（「动态-专栏」预览本来只显示开头约 90 字，长出来的部分读者在动态里看不到）。
超过 `max_chars` 时按原样使用并在日志里记一行；短于 `min_chars` 时照用，只留 debug 日志。
提示词本身只写内容与风格要求（`prompts.summarize_system`），字数由这两个配置项注入，改配置即生效。

## 智能词汇表

词汇表分两层，**同名条目以手写层为准**：

| 文件 | 来源 | 说明 |
|---|---|---|
| `glossary/glossary.json` | 人工维护（入库） | 覆盖层，可写"条件说明"，优先级最高 |
| `glossary/glossary.auto.json` | `mcttk/tools/sync_glossary.py` 生成（不入库） | 自动层词条，来自 [CFPAOrg 官方术语表](https://github.com/CFPAOrg/Glossary) |
| `glossary/glossary.auto.index.json` | 同上（不入库） | 溯源索引：术语 → TSV 原始键。**运行时不会加载，也不进提示词**，只用于人工复核/调试 |

手写层示例：

```json
{
  "placeholders": { "(*)": "[自动替换为英文原词]" },
  "terms": {
    "Snapshot": "快照",
    "Bedrock": "独立出现译为'基岩'，'Minecraft 26.10 Bedrock'此类译为'Minecraft: 基岩版 26.10'"
  }
}
```

翻译时自动扫描文本，只把**本批次命中的术语**加到提示词里，批量翻译时按批次检测。

手写层除了 `terms`（命中即注入），也可以直接声明 `soft` / `soft_strict`，用来把"多半是普通英文词"
的条目降级成条件注入（`pale` 在散文里不该译成"苍白"）：

```json
{
  "terms": { "Snapshot": "快照" },
  "soft": { "Pale": "苍白" }
}
```

- `terms`（强制）：命中即注入
- `soft`：原文大小写与词条完全一致，或该词整段独立出现时才注入
- `soft_strict`：仅在该词整段独立出现时注入

合并时按优先级依次收取，同名（大小写不敏感）只留最先出现的那条：

1. 手写 `terms`
2. `release_names`
3. 自动层 `terms`
4. 手写 `soft` / `soft_strict`
5. 自动层 `soft` / `soft_strict`

所以**手写词表只写自动层覆盖不到的、需要人工判断的条目**，官方已有的译名不要抄第二遍；
手写层的软条目也能压过自动层的软条目（注入强度以手写层为准）。

反方向也能调：自动层把某些"单词世界名词"分到了 `soft`（只在原样大小写或整段独立出现时注入），
但新闻里必须强制使用译名时，用 `promote` 点名即可 —— **只写英文名，译名仍然只有自动层那一份**：

```json
"promote": ["Allay", "Ghast", "Smite", "Sulfur"]
```

被 promote 的词按 `terms` 的规则命中即注入，也参与译名一致性校验；名单里写错词不会影响其它条目，
只在 debug 日志里提示一次。**没有 `glossary.auto.json` 时 promote 无处取译名**（译名只存在自动层），
这时会额外打一条 warning 说明本次少了多少个词。

### 大版本名（release_names）

历届更新名（`Adventure Update`、`Update Aquatic`、`Trails & Tales`…）与 26.x 的 game drop 名
（`Chase the Skies`、`Tiny Takeover`、`Chaos Cubed`…）单独放在 `release_names` 段：

```json
"release_names": {
  "Update Aquatic": "水域更新",
  "Chase the Skies": "追逐天空"
}
```

它和 `terms` 一样进强制层（加载时并入，同名时以 `terms` 为准），单独成段只是为了让维护时
一眼找到、不跟方块/生物词条混在一起。官方语言文件里没有任何更新名，所以这一段只能手写。
需要在中译后面补英文原词时可以在值里加 `(*)`（如 `"追逐天空(*)"`），不写就是纯中文。

### 同步官方术语表

```bash
python -m mcttk.tools.sync_glossary                          # 默认：mcmeta 最新快照
python -m mcttk.tools.sync_glossary --source cfpa            # 用 CFPAOrg 稳定版 TSV
python -m mcttk.tools.sync_glossary --source both            # 两者合并，快照优先
python -m mcttk.tools.sync_glossary --stats                  # 只看统计，不写文件
python -m mcttk.tools.sync_glossary --lang en.json zh.json   # 离线：用本地语言文件
python -m mcttk.tools.sync_glossary --tsv data/raw/latest.tsv   # 离线：用本地 CFPA TSV
python -m mcttk.tools.sync_glossary --no-index               # 不写 glossary/glossary.auto.index.json
```

生成的两个公开词表文件会补齐 group/other 读权限（至少 `0644`），方便容器内非属主 UID
读取；其它状态文件的权限不变。

**数据源怎么选**：

| 源 | 取自 | 新鲜度 | 适用 |
|---|---|---|---|
| `mcmeta`（默认） | [misode/mcmeta](https://github.com/misode/mcmeta) 的 `assets` 分支，即每次快照的游戏资源 | 快照当天更新 | 跟进新内容 |
| `cfpa` | [CFPAOrg/Glossary](https://github.com/CFPAOrg/Glossary) 的 `Vanilla/latest.tsv` | 以正式版为基准 | 追求稳定 |

实测差异：`mcmeta` 当时是 `26.4-snapshot-8`，CFPA 的 `latest.tsv` 只到 `26.3`，
于是 `Frostbite`（新生物，官译**冻尸**）整个缺失 —— 新内容术语只有前者能覆盖。
两条源都跑过：mcmeta 8760 行 → 2199 强制 + 318 提示 + 47 严格提示，比 CFPA 多 23 个强制词条
（`冰球` `冰晶` `脆冰` `方解石柱` `冰冻之箭`…）。

快照译名可能随后续快照调整，追求稳定时可以 `--source cfpa`，或用 `--source both` 兼顾。

脚本不做"把语言文件拍平"这种傻事，而是：

1. **过滤**：丢掉整句游戏内提示语（含 `%s` / `§` / 句号）、未汉化条目（`Fern → Fern`），
   以及 `subtitles` / `options` / `gui` / `commands` 等命名空间（那些是 UI 文案和整句）
2. **分层**：同一个英文词在句中和独立出现时译法不同，用注入条件区分

   | 层 | 规模 | 注入条件 | 例 |
   |---|---|---|---|
   | `terms`（强制） | ~2200 | 命中即注入 | `Sulfur Cube → 硫方怪` |
   | `soft` | ~300 | 整段独立出现，或原文大小写与词条完全一致 | `Frostbite → 冻尸` |
   | `soft_strict` | ~45 | 仅整段独立出现 | `Speed → 迅捷`（句中 `speed` 是"速度"） |

3. **记录歧义**：同一英文有多个官方译名时写入 `ambiguous`，提示词会附带"另有官方译名：…，按语境选择"
4. **独立溯源索引**：`glossary/glossary.auto.index.json` 记下每个术语来自哪个语言文件键
   （如 `Speed ← effect.minecraft.speed`），用来解释"为什么它被分到这一层"、
   排查误注入。它**只给人看**：运行时 `_read_glossary_file` 不读它，更不进提示词，所以是零 token 成本。
   文件头还记了 `source` 与 `source_version`，一眼能看出词表对应哪个游戏版本。

### 成本

按命中注入，**词表多大都不影响 token**。250 批真实文章实测：每批平均注入 1.3 条、约 48 字符（≈32 token），
匹配耗时 0.2 ms/批。反例是把全表塞进 prompt：2590 条约 31000 token/次，250 批就是 780 万 token。

### 译名一致性校验（默认开启）

翻译完成后做一次本地校验：**强制层**译名是否真的出现在译文里，漏用的条目单独补译一轮。

- 只校验"译名是纯中文短词"的条目。`Minecraft: 基岩版`、`混沌立方(*)`、
  `只有是状态效果时译为…` 这些值没法做包含判断，直接跳过；提示层看语境，也不校验
- **不会死循环**：判定是纯本地的子串包含（同一输入永远同一结论，不存在 A/B 振荡），
  轮数固定为 `verify_max_rounds`（默认 1），且"只重译仍未通过的条目、新译文通过校验才替换旧译文"，
  修复数为 0 时立即停止 —— 允许 5 轮时实测也只调用 2 次

配置：

```json
"glossary": {
  "verify": true,
  "verify_max_rounds": 1,
  "verify_max_items": 20
}
```

代价：最坏情况每批多 1 次请求，且只含漏用译名的条目。按历史译文估算，未注入词表时约 24% 的批次会触发补译，
注入后应显著低于此值。

> 注：**不做**"占位符锁词"（把术语替换成 `⟦T1⟧` 让模型保留）。实测代价大于收益：
> 中文语序/量词会跟着占位符走样、模型偶尔会翻译或改写占位符、和 Markdown 链接/反引号冲突，
> 而一致性收益用上面的注入 + 校验已经拿到绝大部分。

## 智能去重机制

为避免网页结构问题导致的内容重复，系统采用三层去重：

1. **连续去重**：去除相邻的重复 block
2. **大段重复检测**：检测连续 5 个以上 block 的重复序列，移除整段重复内容
3. **长文本去重**：对超过 80 字符的长文本进行跟踪，15 个 block 内再次出现则认为是异常重复（列表项除外）

## 用 GitHub Actions 定时跑（可选，需要自己接）

**官方推荐的定时方式是容器 + `output` 卷**（`python -m mcttk.scheduler`，见
[docs/DOCKER.md](DOCKER.md)），因为 Actions 的 runner 是临时的：每次运行都从仓库全新
checkout 一份，而 `output/`（产物 + 四份状态文件）都**不入库**（见上面「注意事项」里的
状态文件说明）。

这带来一个很隐蔽的坑：

- Runner 上不存在 `output/.state.json`，`main.py` 会按**首次运行**处理 —— 把本次抓到的
  所有新闻标记为已处理，然后直接结束；
- 于是工作流是绿的、日志里「首次运行，已标记 N 条」，但**一篇都不会翻译、也不会发布**；
  下一次运行又从头来一遍，永远发不出东西。

所以用 Actions 定时跑，必须自己解决持久化。**要跨 run 保留的是整个 `output/`**，不是
「状态文件那几份 json」——产物和状态是一体的，少哪一半都会出事：

| 只保留 | 结果 |
| --- | --- |
| 只留状态文件（产物丢了） | 某一轮生成了文章但没发出去（登录失败、站点拒绝），下一轮已经没有那篇产物可补发，而它的 URL 早记进 `.state.json` —— **这篇永远发不出去** |
| 只留产物（状态丢了） | 每一轮都被当成「首次运行」：把当前抓到的新闻记为已处理、把现有产物记为已发布，然后结束；日志是绿的，一篇都不会发 |
| 缺 `.posted.json`（`.state.json` 还在） | 等于「一篇都没发过」，默认开启的 `retry.backfill_unposted` 会把目录里留着的文章重新发一遍 |
| 缺 `.posted_bili.json` | 启用专栏后首次运行会先把现有文章整批记为「已投稿」做基线，一篇都不投 |
| 缺 `.mcbbs_threads.json` | 发帖后还没补上高亮的帖子找不回来（已发出去的帖子本身不受影响） |

可选做法：

| 做法 | 说明 |
| --- | --- |
| 把 `output/` 提交回仓库 | 老办法：跑完把状态与产物一起提交回一个分支（仓库里那份历史状态就是这么来的，后来随着 workflow 停用而停在旧值）。`output/` 整体被 `.gitignore` 忽略，`git add` 必须带 `-f` |
| artifact / cache | `actions/upload-artifact` + `download-artifact`（跨 run 取回要显式给 `run-id`），或 `actions/cache`（key 不可覆盖，见下）保存整个 `output/` |
| 独立状态分支 / 外部存储 | 把状态目录指到另一个分支或对象存储，工作流只读写状态，不碰主仓库历史 |

选「提交回仓库」时，收尾那一步要容忍「目录不存在」和「没有变化」，否则 `&&` 链会断在
中间、状态根本没提交；Actions 的干净 runner 也没有配 git 提交身份，`git commit` 会直接
失败：

```bash
git add -f output 2>/dev/null || true
git diff --cached --quiet || {
  git -c user.name="mcttk-bot" -c user.email="mcttk-bot@users.noreply.github.com" \
      commit -m "chore: update state [skip ci]"
  git push
}
```

另外两条容易踩的：

- `actions/cache` 的 key **不可覆盖**：用固定 key 会一直命中第一份旧状态，后面更新的状态
  永远存不进去。要用每次运行唯一的 key + `restore-keys` 取最近一份，例如
  `key: mcttk-state-${{ github.run_id }}`、`restore-keys: mcttk-state-`；
- 两个 run 撞在一起（手动触发撞上定时任务）会拿着同一份状态各发一遍，站点上就是重复帖。
  用 `concurrency: {group: mcttk, cancel-in-progress: false}` 让同一时间只有一个 run。

状态文件本身是原子写（先写同目录临时文件再 `os.replace`），被 kill 不会留下半截 JSON；
但工作流仍应只在**任务成功**时上传/提交状态，失败的 run 别覆盖上一份完整快照 ——
干净 runner 上读到缺失或坏掉的 `.state.json` 会按首次运行处理，那一轮抓到的新闻就被
当成历史跳过了。

`CONTRIBUTING.md` 的「持续集成与发版」写了仓库自带的两个工作流只做 CI 与发布，定时抓取
不在其中；早期那套 Actions 定时抓取备份已移除。

## 配置参考

完整的 `config/config.json` 结构：

```json
{
  "openai_compat": {
    "host": "api.example.com",
    "endpoint": "/v1/chat/completions",
    "api_key_env": "OPENAI_API_KEY",
    "api_key": "",
    "model": "gpt-4o",
    "json_schema": true,
    "max_tokens": 10000,
    "timeout": 120
  },
  "prompts": {
    "translate_text_default": "…",
    "translate_blocks_system": "…",
    "translate_title_system": "…",
    "summarize_system": "…"
  },
  "minecraft_api": {
    "search_url": "https://net-secondary.web.minecraft-services.net/api/v1.0/zh-cn/search",
    "pageSize": 5,
    "sortType": "Recent",
    "category": "News",
    "site_base": "https://www.minecraft.net"
  },
  "version_manifest": {
    "enabled": true,
    "manifest_url": "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
    "max_versions": 5,
    "url_templates": {
      "java_snapshot": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
      "java_prerelease": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
      "java_rc": "https://www.minecraft.net/zh-hans/article/minecraft-{version_id}",
      "java_release": "https://www.minecraft.net/zh-hans/article/minecraft-java-edition-{version_id}"
    }
  },
  "feedback_site": {
    "enabled": true,
    "base_url": "https://feedback.minecraft.net",
    "knowledge_base_url": "https://feedback.minecraft.net/hc/en-us/categories/115000410252-Knowledge-Base",
    "timeout": 30,
    "sections": []
  },
  "http": {
    "verify_ssl": true,
    "ca_bundle": "",
    "user_agent": "Mozilla/5.0 ...",
    "proxies": { "http": "", "https": "" },
    "timeout": 120
  },
  "news_types": {
    "java_release": true,
    "java_snapshot": true,
    "java_prerelease": true,
    "java_rc": true,
    "bedrock_release": true,
    "bedrock_beta": true
  },
  "mcbbs": {
    "enabled": false,
    "base_url": "https://www.mcbbs.co",
    "forum_fid": 45,
    "username": "",
    "password": "",
    "captcha_answer": "",
    "attach_json": true,
    "sortid_map": {},
    "highlight": {
      "enabled": true,
      "colors": { "java_release": "#EE1B2E", "normal": "#EC1282" },
      "bold_types": ["java_release", "bedrock_release"],
      "exclude_forums": ["块讯回收区"],
      "max_attempts": 6,
      "max_age_hours": 168,
      "max_age_days": 30
    }
  },
  "bilibili": {
    "enabled": false,
    "cookie_file": "config/bili_cookies.json",
    "category_id": 26,
    "candidate_categories": [26, 4, 15, 6],
    "tags": ["Minecraft", "我的世界", "更新日志"],
    "original": false,
    "reprint": true,
    "renderer": "html",
    "template_id": 1,
    "ai_declare": true,
    "publish_types": [
      "java_snapshot",
      "java_prerelease",
      "java_rc",
      "java_release",
      "bedrock_beta",
      "bedrock_release"
    ],
    "exclude_sources": ["feedback"],
    "submit": "draft",
    "title_suffix": " [AI翻译]",
    "max_title_chars": 80,
    "summary_max_chars": 100,
    "max_body_chars": 100000,
    "keep_bilingual_headings": [
      "Get the Release",
      "Get the Snapshot",
      "Get the Pre-Release",
      "Get the Release Candidate",
      "Get the beta/preview"
    ],
    "attach_cover": true,
    "rehost_images": true,
    "max_inline_images": 20,
    "ai_notice": "",
    "interval_seconds": 20,
    "max_per_run": 3
  },
  "notify": {
    "enabled": false,
    "inbox_dir": "notify/inbox",
    "summary_max_chars": 200,
    "pending_max_age_hours": 168
  },
  "output": {
    "save_dir": "output"
  },
  "retry": {
    "translation": { "max_retries": 3 },
    "download": { "max_retries": 3 },
    "login": { "max_attempts": 3, "wait_seconds": 10 },
    "backfill_unposted": true,
    "max_article_attempts": 3,
    "bili_publish_max_attempts": 3
  },
  "concurrency": {
    "translation_workers": 1,
    "batch_max_chars": 1000,
    "batch_max_items": 10
  },
  "summary": {
    "enabled": true,
    "min_chars": 40,
    "max_chars": 80,
    "input_max_chars": 6000
  }
}
```

## 注意事项

- **首次运行**：程序会自动将当前所有新闻标记为已处理，下次运行才开始处理真正的新新闻，避免刷屏
- **API Key**：支持通过环境变量 `OPENAI_API_KEY` 传入，优先级高于 config.json
- **MCBBS 账号**：支持通过环境变量 `MCBBS_USERNAME` / `MCBBS_PASSWORD` 传入
- **B站专栏**：`bilibili.enabled` 默认关闭。凭据是浏览器登录后的 cookie（`SESSDATA` + `bili_jct`），
  放 `.env` 或 `config/bili_cookies.json`（两者都不入库），日志里不会打印。`submit: "draft"` 只存草稿、
  需人工在编辑器发布，改成 `"publish"` 才会自动提交审核（提交后进入审核队列，通过前链接打不开）。
  正文图片会先重托管到 B站 CDN——残留外链会被整篇拒绝，所以上传失败的图会被直接丢弃
- **专栏正文模型**：`bilibili.renderer` 决定用哪套正文。`"html"`（默认）是老接口的 HTML 正文
  + cv 专栏草稿；`"opus"` 是新版编辑器的段模型，能写封面、摘要与「AI 辅助创作」声明
  （`bilibili.ai_declare`），发布走 `POST /x/dynamic/feed/create/opus`。两种模型的接口都已在
  真机验证过，字段与踩过的坑见
  [`archive/2026-11-15-bilibili-column.md`](archive/2026-11-15-bilibili-column.md) §9.5、§9.6、§10。
  想先看排版再决定：`uv run python -m mcttk.tools.preview_bili_html --renderer opus`。
  注意 opus 模型没有标签字段（`bilibili.tags` 只在 html 模型下生效），分区与封面在发布时会
  被编辑器界面上的值覆盖——自动投稿不打开编辑器就不会有这个问题
- **专栏投放范围**：`bilibili.publish_types`（默认版本发布类）与 `bilibili.exclude_sources`
  （默认排除 `feedback`）在投稿前过滤，官方 API 的快讯、时评与论坛式更新日志不会进专栏。
  两项留空即不过滤，被跳过的文章会在日志里逐条说明原因
- **开头摘要**：MCBBS 与 B站专栏正文最前面会有一行 `摘要：…`，由翻译完成后的一次 API 总结生成
  （`summary` 段与 `prompts.summarize_system`，见[开头摘要](#开头摘要)）。
  关掉 `summary.enabled` 或 API 总结失败时退回正文前几段截取。
  已有的旧 JSON 没有 `translated_summary`，补摘要需要重跑翻译
- **专栏超链接**：只保留项目署名 `github.com/jiubook/MCTTK`，其余外链降级为纯文本
  （B站 点外链会先进「离开 B站」拦截页，实测比不给链接更糟）。降级后留什么按语种：
  模块模板一个地址只出现一次，留「文字（URL）」；双语正文里同一个地址出现两次，译文留文字、
  原文留地址，只占一遍字数。改策略见 `mcttk/publish/bili/__init__.py` 的 `SIGNATURE_HOST` /
  `SIGNATURE_PATH` 与 `degrade_link()`
- **专栏发布状态核对**：发布接口是「先建稿件、再回结果」，实测 2026-12-09 `create/opus` 返回
  `code=-504`（服务端处理超时）时稿件其实已经生成并进入待审核（创作中心里 cv 号都在）。
  所以发布报错后会按标题 + 最近 15 分钟回查创作中心稿件列表（只读 GET）：确认生成了就按成功
  记账并打印地址/状态，查不到才判失败。**客户端读超时（`requests` 抛出的传输异常）也算这一类**，
  一样会回查；列表比发布接口慢一拍，所以查不到会等几秒再查，最多 3 次。
  同名稿件必须带可用的创建时间（`publish_time`，待审核稿件回落 `ctime`）、在本次提交开始后创建，
  且是时间窗内唯一的同名稿件才认；没有时间戳、提交前已存在或多候选一律跳过，避免把旧稿认成本次成功。
  没能确认成功的那一次**不要直接重跑 `--post-only`**——草稿可能已经被发布消耗，重跑会再发一篇
  重复的；先到创作中心看清楚再决定。已知错误码会翻成人话：`37124` 专栏内容超 10 万字、
  `-504` 服务端超时（稿件可能已生成）
- **专栏字数上限**：见[专栏正文字数上限](#专栏正文字数上限)。超限时从文末整块丢英文原文，
  译文不截断；`bilibili.max_body_chars` 可改（`0` = 不限），落款小节（下载 / 漏洞追踪器 /
  反馈地址）由 `bilibili.keep_bilingual_headings` 保底不裁
- **验证码**：登录时若遇到验证码，优先从这次失败的登录响应里取验证码表单（站点要求验证码时，
  那张页面本身就是带验证码的登录页），取不到再重取登录页；识别仍用 `ddddocr`，单次流程最多试 5 次，
  识别失败时用 `captcha_answer` 备用答案。验证码页解析不出来时会把响应写进日志目录
  （`mcbbs_login_*.html`，`auth` / `formhash` 等令牌与密码框已打码）并在日志里记 `[登录排查]`，
  便于对照站点改版
- **登录重试**：整段登录失败（验证码页结构不符、风控页、网络抖动）时换一个新会话重试，
  默认 3 次、间隔 10 秒，由 `retry.login.max_attempts` / `retry.login.wait_seconds` 控制。
  凭证被站点明确拒绝（密码错误、安全问题）不重试，避免把失败计数刷上去又触发验证码
- **MCBBS 发帖结果不明**：POST 超时、连接中断、服务端返回 5xx（含 408）或响应里既没有帖子 ID 也没有明确错误时，不按普通
  失败直接重发，而是先用「我的帖子」回查。提交前会记下同标题旧帖的 tid 快照，回查只认快照之外、
  标题精确匹配的唯一新帖（本轮与后续轮次同一规则）；只有旧帖、多候选或缺少快照时都写入
  `.mcbbs_posts.json` 的 `unknown` 状态，后续轮次继续回查、补发队列跳过它。确认确实没发出后，
  可手工删除该 stem 的 unknown 记录再做补发。「我的帖子」的每一页都会校验，任一页无法确认为
  列表（登录页、风控页或改版）时整体按无效快照处理，不当作「没有帖子」、也不使用部分结果
  认领旧帖。POST 前会先落一份
  `unknown` 意图记录，写盘失败则不提交；站点明确拒绝且确认没有建帖时才清除这份预置记录。
  跨轮回查只认同一站点、同一账号、同一版块的记录，换配置后保留待人工核对。
  跨轮确认成功后同样会按本地产物恢复分类并登记待补高亮。
  独立入口 `python -m mcttk.publish.mcbbs` 也会跳过 `unknown` 记录，不能用普通续跑或显式选篇绕过。
- **输出文件**：文件名自动处理非法字符，同名文件自动加序号避免冲突
- **失败重试**：处理失败的文章**不会**被标记为已处理，下次运行会自动重试；
  连续失败达到 `retry.max_article_attempts`（默认 3）次后才放弃，避免个别坏链接被反复重试
- **失败补发**：登录失败会让整轮 MCBBS 发布跳过，文章留在 `output/` 里但没进
  `.posted.json`。`retry.backfill_unposted`（默认 `true`）让**下一次运行**把这些「已生成但
  未发布」的文章一起发掉，每篇在日志里单独打一条 `[发布] 补发: <文件名>`；没有待补发文章时
  不会多跑一轮登录。想只让全流程发新文章就设为 `false`，改完用 `--post-only` 手动补。
  `.posted.json` 不存在时会在首次发帖前先建立，创建失败就本轮不发布，避免「帖子已发但
  下一轮当成一篇都没发过」再次重发
- **B站失败补投**：运行期投稿失败才写 `output/.bili_failures.json`，自动补投最多
  `retry.bili_publish_max_attempts` 次（含首次，默认 3）；`unknown` 结果不自动重投。
  保存草稿的读超时、连接重置、5xx、`code=-504`、HTTP 200 但响应不是 JSON 或
  「成功但没返回 aid/article_id」或成功响应里的 ID 无法解析也按 `unknown` 处理，避免下一轮
  重复建草稿；投稿过程中抛出的其他未确认异常同样保留 `unknown`，不会降级成自动补投。
  `.bili_failures.json` 存在但损坏、不可读或不是 JSON 对象时，本轮 B站发布直接中止并保留
  原文件，不会当成空记录继续投稿。
  每次提交前会先把该 stem 记为 `unknown`，成功或明确失败后再更新/清除；若进程在请求前后
  被中断，记录会保持 `unknown`，需要人工核对后再决定是否删除。
  历史未投稿文章不会被基线或全流程自动纳入，仍由 `--post-only` 负责
- **翻译丢译文**：批量翻译开启了结构化输出（`openai_compat.json_schema`），
  解析同时兼容 `{"translations": [...]}` / 裸数组、`translated_text` / `text` 两种字段名。
  若某批返回完全无法解析，日志会输出 `[翻译] 警告: ...` 而不是静默丢弃
- **400 错误 / 结构化输出降级**：结构化输出按能力降级——
  `response_format={"type": "json_schema"}` → `{"type": "json_object"}` → 不传该字段（纯提示词约束）。
  DeepSeek 等接口只支持 `json_object`，收到 `json_schema` 会返回 400
  （`This response_format type is unavailable now`），此时程序会自动降级并记住该模型不支持，
  后续批次不再重复撞 400。HTTP 错误会连同响应体一起打印，便于定位原因
- **Feedback 抓取 TLS 报错**：`curl_cffi` 自带 certifi 信任库、不走系统证书存储，
  代理 / VPN / 杀毒软件做 TLS 中间人解密时会报
  `curl: (60) unable to get local issuer certificate`。正确做法是用 `http.ca_bundle`
  指向中间人软件的 CA 证书（`.pem`），校验照旧保留——这份 CA 对翻译请求、新闻抓取、
  头图下载、论坛发帖、专栏投稿全都生效；`http.verify_ssl: false` 只是最后手段，
  它会关掉翻译、抓取、Feedback、B站等客户端的证书校验，但**不会**关掉 MCBBS 论坛
  登录与发帖的校验（凭证客户端始终验证证书，TLS 解密环境请用 `ca_bundle`）——而翻译
  请求带着 bearer API key，关掉校验等于把密钥和文章正文交给中间人。日志会给出这两种处理建议
- **配置模板里的占位符**：`openai_compat.host` 默认是 `api.example.com`、`model` 是
  `gpt-4o`，`main.py` 见到 `example` 会当成「翻译 API 未配置」直接退出（`--post-only`
  除外）。复制模板后必须把 host / model 换成自己的服务商
- **Feedback 被 Cloudflare 拦截**：页面与 RSS 会返回挑战页（`403` + `cf-mitigated: challenge`），
  这是站点的机器人防护，硬碰没有意义。抓取默认走 Zendesk Help Center 公开 API
  （见上文 [Feedback 网站](#feedback-网站)）：列表接口一次带回标题、链接与正文，
  失败时才回退页面解析。若机房 IP 连 API 都被挑战，请降低频率或改用代理，而不是加大重试
- **配置文件不入库**：仓库只保留 `config/config.sample.json` 模板，`config/config.json` 已被 `.gitignore` 忽略；
  首次使用请复制模板。API Key、MCBBS 密码等敏感信息建议放在 `.env`（同样被忽略）
- **磁盘管理**：`output/` 目录下的文件不会被自动清理，需手动管理
- **日志**：每轮运行的来源条数、翻译量、保存的文件、发帖地址都会写进 `logs/mcttk_YYYY-MM-DD.log`
  （`print()` 与 stderr 也一并落盘）。容器重建后 `docker logs` 会清空，排查历史问题请以该目录为准
- **状态重置**：删除 `output/.state.json` 后会重新处理所有新闻；删除 `output/.posted.json`
  后会重新发布所有已翻译文件（`retry.backfill_unposted` 开着时下一次全流程就会补发）；删除
  `output/.posted_bili.json` 后会先把现有文章重新记为「已投稿」做基线（一篇都不投），
  要真补投就用 `--post-only --bili-backfill`。删除 `output/.mcbbs_threads.json` 只是丢掉
  高亮的追踪记录（已发出去的帖子不受影响），但发帖后还没补上高亮的帖子就找不回来了
- `output/.bili_failures.json` 记录运行期投稿失败/未知状态，`output/.mcbbs_posts.json` 里的
  `unknown` 记录用于阻止结果不明时自动重发；手工删除它们前先到平台核对稿件是否已经生成。
  两个文件存在但损坏、不可读或格式不对时，相应平台本轮发布直接中止并保留原文件，
  不会按空记录继续。
- **状态文件不入库**：`.state.json` / `.posted.json` / `.posted_bili.json` /
  `.bili_failures.json` /
  `.mcbbs_threads.json` / `.mcbbs_posts.json` / `.bili_posts.json` /
  `.notify_pending.json` / `.notify_ledger.json` 与 `output/notify/` 共享目录都写在输出目录里、被 `.gitignore` 显式忽略 —— 它们属于具体部署的
  `output` 卷，不是源码。换机器、重建卷、重装容器之前把整个 `output/` 备份出来：只丢
  `.posted.json` 而 `.state.json` 还在，等于「一篇都没发过」，默认开启的
  `retry.backfill_unposted` 会把还留着的文章重新发一遍；两份一起丢反倒是「首次运行」——
  现有产物被记成已发布（不重发），但这一次抓到的新闻会被当成历史跳过。
  跨 run 怎么留存见 [用 GitHub Actions 定时跑](#用-github-actions-定时跑可选需要自己接)
- **忽略规则只覆盖默认目录**：`.gitignore` 里写的是 `output/` 下的文件。把
  `output.save_dir`（或 `--dir`）指到仓库内的其它目录时，自己补一条忽略规则，否则
  `git add -A` 会把运行期状态和产物一起提交进去
- **从旧版本升级（v0.4.0 及更早）**：那些版本的 `output/.posted.json` 是**入库**文件，
  发帖会改它；直接 `git pull` 会撞上 modify/delete 冲突或「local changes would be
  overwritten」。先备份本机那份、让开仓库里的副本，拉完再放回去：

  ```bash
  cp output/.posted.json /tmp/mcttk-posted.json   # 备份运行期账本
  git checkout -- output/.posted.json             # 丢弃本地改动，pull 才能过
  git pull
  cp /tmp/mcttk-posted.json output/.posted.json   # 放回运行期账本
  ```

  别顺手把这份账本删了：`.posted.json` 没了而 `.state.json` 还在，下一轮会把输出目录里
  的文章重新发一遍
