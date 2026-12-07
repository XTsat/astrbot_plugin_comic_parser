# 代码规范

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：技术栈与依赖、插件骨架、命名、类型、注释、日志、错误处理、并发、回复与权限，以及指令注册与配置读取的写法。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 技术栈与依赖

- **Python 3.12+**（AstrBot ≥ v4.14.7 的运行要求；更早的 4.x 曾是 3.10，现版本已不支持）
- **AstrBot API**：`astrbot.api.star`（Context, Star, register, StarTools）、`astrbot.api.event`（filter, AstrMessageEvent）、`astrbot.api`（logger, AstrBotConfig）
- **依赖管理**：`requirements.txt` 中声明，复杂依赖优先 **惰性 import**（在方法内 import，避免启动时强制加载）
- **禁止引入**：不引入与原功能无关的依赖；非必要不新增 `requirements.txt` 声明
- **日志库**：唯一来源是 `from astrbot.api import logger`（AstrBot 官方插件文档要求「使用 `astrbot.api` 的 logger，而不是 `logging` 模块」）。**禁止** `import logging` / `logging.getLogger(...)` / `logging.basicConfig(...)`，也禁止 `loguru` 等第三方日志库、禁止把日志库写进 `requirements.txt`。理由与分层项目的写法见下文「日志」
- AstrBot 运行时已自带的依赖（如 `aiohttp`、`certifi`）可在惰性 import 中引用，import 失败时优雅降级

## 插件骨架

最小骨架见 `scaffold/main.py.template`（复制即用）。要点：

- 入口是 `Star` 子类，用 `@register(PLUGIN_NAME, 作者, 描述, 版本)` 注册；`__init__` 收 `Context` 与 `AstrBotConfig`。
- 命令用 `@filter.command_group` / `@xxx_group.command` 注册；管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`。
- `@register` 的版本参数**不是版本源**——插件版本以 `metadata.yaml` 的 `version` 为准（见 [`changelog.md`](changelog.md)）。

## 命名约定

| 元素 | 约定 |
|------|------|
| 模块级常量 | `UPPER_SNAKE`（`DEFAULT_TIMEOUT`、`MAX_CONCURRENCY`） |
| 私有方法 | `_` 前缀 + `snake_case`（`_rebuild_media_component`） |
| Web API 方法 | `api_` 前缀 |
| 命令方法 | `cmd_` 前缀 |
| 类名 | `PascalCase`（`MsgForward`、`ModelStatusPlugin`） |
| 文件名 | `snake_case`（`main.py`、`_conf_schema.json`） |

## 类型与语法

- Python 3.12+ 现代联合类型写法（`dict \| None`、`list[dict]`、`tuple[str, str]`）
- 函数签名**必须完整类型注解**（参数 + 返回类型）；用 `yield` 返回结果的命令/事件处理方法标注为 `AsyncGenerator[MessageEventResult, None]`
- 禁止 `Any` 作为类型注解（除非调用方签名强制要求）
- 禁止 `# type: ignore`（无理由的类型作弊）

## 注释规范

- **注释只写 non-obvious reason**：解释「为什么这么做」，而不是「做了什么」（代码本身应自文档化）
  - 坏：`# 设置超时时间为30秒`（代码已写 `timeout = 30`）
  - 好：`# 30秒超时，因为上游API的SLA承诺P99为25秒`
- **禁止残留 intermediate attempts**：不保留被注释掉的旧代码、TODO 但未完成的方案、调试输出
- 方法级 docstring 用中文说明用途/参数/返回（仅对 `_` 开头私有方法可省略，如果用途足够明显）
- 代码分区用 `# ---- 分区名 ----` 分隔条

## 日志

- **日志来源唯一**：`from astrbot.api import logger`。**禁止** `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库」这类降级分支），**禁止** `loguru` 等第三方库——它按调用位置路由到 `astrbot.plugin.<插件名>`，自建 logger 会让插件详情页的独立日志等级与筛选失效。
- **存量同样受检**：老代码、fork 带进来的代码没有豁免。`tools/sync-check.sh <项目路径>` 会扫全仓 `.py`（跳过 `.git`、`__pycache__`、`venv`/`.venv`、`node_modules`、`site-packages`、`build`/`dist`），要求至少一处 `from astrbot.api import logger`，且全仓没有 `import logging` / `logging.getLogger(` / `loguru`；输出「代码」栏为 `❗日志存量` 即不合格，与版本落后无关。改到哪一段就迁哪一段，直到该栏变 ✅。
- **要脱离 AstrBot 单测的层**：留一个可注入出口（如 `core/logger.py` 的 `get_logger()`/`set_logger()`），由 `main.py` 在 `initialize()` 注入，未注入时写 stderr 兜底。这条规则靠 `tools/sync-check.sh` 的「代码」栏巡检守住，**不写测试**去锁。
- 统一 `logger.info/warning/error`，**必须带 `[{PLUGIN_NAME}]` 前缀**
- 错误信息带 emoji 前缀（`❌`、`⚠️`）
- 精确捕获异常类型（`asyncio.TimeoutError`），禁止空 `except: pass`（除非注释说明理由）
- 异常分类记录：ValueError = 非法参数，OSError = 文件/IO 错误；单规则失败不影响其它规则

## 错误处理与防御性编程

- 面对不规范的输入必须优雅 fallback（参考 `_get_safe_plugin_info` 风格）
- 外部 IO 必须 try/except 并记录日志，**不允许静默吞异常**
- 配置值防御式校验：`max(1, int(...))`、`(TypeError, ValueError)` → 默认值
- 降级链路清晰：首选方案 → 兜底方案 → 占位文本

## 并发

- 异步方法使用 `async/await`，**禁止阻塞事件循环**
- 并发限制用 `asyncio.Semaphore(MAX_CONCURRENCY)` + `asyncio.as_completed`，`finally` 中取消未完成任务
- 渲染/计算重活必须走 `asyncio.to_thread` 或子进程
- `ProcessPoolExecutor` 即用即销（`with ProcessPoolExecutor(...)`），子进程结束强制释放内存

## 回复消息

- 统一 `yield event.plain_result(...)`
- 用户可读输出用中文 + emoji 图标风格

## 权限控制

- 管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`

## 指令注册

```python
@filter.command_group("pfx")           # 指令前缀 /pfx
def pfx_group(self) -> None:
    pass

@pfx_group.command("sub")              # 子命令 /pfx sub
@filter.permission_type(filter.PermissionType.ADMIN)
async def cmd_sub(
    self, event: AstrMessageEvent
) -> AsyncGenerator[MessageEventResult, None]:
    yield event.plain_result("结果")
```

## 事件监听

```python
@filter.event_message_type(filter.EventMessageType.ALL)
async def on_message(
    self, event: AstrMessageEvent
) -> AsyncGenerator[MessageEventResult, None]:
    # 处理全部消息（若不 yield，则标注 -> None）
    pass
```

## 命令表格式（README 中呈现）

| 命令 | 权限 | 说明 |
|------|------|------|
| `/pfx help` | 全部 | 显示帮助 |
| `/pfx sub` | 管理员 | 子功能说明 |
| `/pfx sub <参数>` | 管理员 | 带参说明 |

## 配置读取模式

```python
DEFAULT_SETTINGS = {
    "timeout": 30,
    "max_retries": 3,
}

# 合并：只保留已知字段，丢弃未知字段
settings = {k: self.config.get(k, v) for k, v in DEFAULT_SETTINGS.items()}
```

## 本项目命令清单（README 命令表与帮助文案的事实源）

| 命令 | 权限 | 说明 |
|------|------|------|
| `/comic <作品链接>` | 全部（受白名单/黑名单约束） | 按链接自动识别站点并下载整本 |
| `/comic sou <关键词>` | 全部（受白名单/黑名单约束） | 并发搜索所有支持搜索的渠道；每渠道单独超时，慢渠道跳过 |
| `/jm sou <关键词>`（渠道命令同理） | 全部（受白名单/黑名单约束） | 只搜该渠道；`sou` 也认 `search`、`搜索`、`搜` |
| `/jm <ID 或链接>` | 全部（受白名单/黑名单约束） | 下载整本禁漫天堂作品 |
| `/<渠道命令> <ID 或链接> 章节`（也认 `章`、`chapter`、`ch`） | 全部（受白名单/黑名单约束） | 列出章节目录（序号 + 标题 + 页数）；不分章节的渠道直接说明 |
| `/<渠道命令> <ID 或链接> 章节 <范围>` | 全部（受白名单/黑名单约束） | 只下指定章节：`3`、`1-20`、`-20`、`100-`、`最新5`、`1-5,9` |
| `/nh <ID 或链接>` | 全部（受白名单/黑名单约束） | 下载整本 nhentai 作品；其余渠道同理（`/pica`、`/hm`、`/ssmh`、`/eh`） |
| `/eh <gid:token 或链接>` | 全部（受白名单/黑名单约束） | E-Hentai 的 ID 是 gid 加 token 两段，只给数字会提示补全 |
| `/comic 搜图 [严格]`（也认 `图搜`、`img`、`以图搜`；只发图不带参数也认） | 全部（受白名单/黑名单约束） | 截图找作品，每条结果附一条可直接发送的下载命令；结果同时记进列表可回序号下载 |
| `/comic 排行 [日榜\|周榜\|月榜\|总榜]`（也认 `rank`、`榜`） | 全部（受白名单/黑名单约束） | 一次取所有支持排行榜的渠道；缺档时自动改看最近一档并注明 |
| `<渠道命令> 排行 [时间窗]` | 全部（受白名单/黑名单约束） | 只看一个渠道的榜单 |
| `/<渠道命令> <ID 或链接> 封面`（也认 `cover`） | 全部（受白名单/黑名单约束） | 只发封面图，不下载整本 |
| `/<渠道命令> <ID 或链接> 简介`（也认 `信息`、`详情`、`info`） | 全部（受白名单/黑名单约束） | 只回标题、作者、页数、体积、章节数与标签，不下载整本。E-Hentai 报真实大小，其余渠道按「页数 × 单张体积」估算并标「约」（见 `core/estimate.py`） |
| `/comic <序号>`（渠道命令同理） | 全部（受白名单/黑名单约束） | 下载最近一次搜索结果或榜单里对应编号的那一本 |
| 引用结果消息 + 只回一个数字（免命令） | 全部（受白名单/黑名单约束） | 与 `/comic <序号>` 等价：结果常被平台转成图片、命令复制不出来，所以认「引用机器人自己刚发的消息 + 纯数字」。只认引用关系、数字不超过 3 位、列表仍在有效期内；带命令前缀的那条剥掉唤醒前缀后不是纯数字，自然交给命令层（别用 `event.is_at_or_wake_command` 判「是不是命令」——引用机器人也会置真）（`main.py` 的 `on_index_reply`，开关是 `search.reply_index`） |
| `/comic 下一页`（也认 `next`；上一页用 `上一页` 或 `prev`） | 全部（受白名单/黑名单约束） | 翻最近一次列表的下一页；搜索编号跨页连续，榜单每页重新从 1 开始 |
| `<下载命令> <格式词>` | 全部（受白名单/黑名单约束） | 单次指定打包格式（`zip`/`pdf`/`long_img`/`none`），不改全局配置 |
| `/comic stop`（渠道命令同理，也认 `取消`、`停止`） | 全部（受白名单/黑名单约束） | 停掉本会话的下载；带 `全部` 清整个队列 |
| `/comic status`（也认 `状态`、`队列`） | 全部（受白名单/黑名单约束） | 看排队与进行中的任务 |
| `/comic retry`（也认 `重试`、`继续`） | 全部（受白名单/黑名单约束） | 从断点续跑；带 `全部` 接上所有被打断的，带格式词可换格式 |
| `/comic help`（也认 `/漫画帮助`、`/comichelp`） | 全部 | 查看可用渠道、打包格式、密码与进度提示设置 |
| `/comic site`（也认 `/comic sites`、`/漫画网站`、`/comicsites`） | 全部 | 列出各渠道官网与作品页链接示意（`<ID>` 占位），方便到站内找作品 ID |
| `/comic 测试 [渠道] [ID 或链接]`（也认 `test`、`check`、`自检`、`体检`、`健康`） | 管理员 | 不带参数：实际访问每个已启用渠道（各走自己的域名与代理），报可用性/耗时/线路/失败原因，并查依赖与配置冲突。带渠道 + ID/链接：只试该渠道，与面板「渠道测试」共用 `core/probe.py` |
| `/comic 统计`（也认 `stats`、`stat`、`数据`） | 管理员 | 下载计数：累计落盘（`stats.json`，带版本号）＋本次运行增量，按渠道分列 |
| `/comic 清理`（也认 `clean`、`cleanup`、`清缓存`） | 管理员 | 立刻清掉按现有配置已过期的临时产物；跳过在用目录、未过期断点、面板暂存与仅本地保存目录 |

新增渠道时：命令名由渠道类的 `command` 类属性决定，并在 `main.py` 里加一个同名的 `cmd_<命令>` 薄方法（AstrBot 的命令装饰器只能静态注册，不能按渠道列表动态生成）。渠道未在 WebUI 配置里添加时，对应命令提示「渠道未启用」。

命令命名约定：`command` 填站点全称（如 `jmcomic`、`nhentai`、`picacg`、`hanime1`），缩写填 `command_aliases`（如 `jm`、`nh`、`pica`、`hm`）；**第一个别名是展示名**，帮助文案、用法提示与 README 里一律用缩写，全称只在括号里备注。`main.py` 里用 `@filter.command(全称, alias={全部缩写})`，`cmd_<全称>` 方法按全称查渠道；命令层与渠道内部报错取用户可见命令时用 `channel.display_command`，别直接用 `command`。

命令名只是入口别名：下载入口会先用 `resolve_link()` 把作品链接归到它自己的渠道，裸 ID 才落到命令对应的渠道。因此**渠道命令后面贴别的站点的链接按链接走**（`/jm` + nhentai 链接下的是 nhentai 那本），既不能回退成「用命令的渠道硬解析链接里的数字」，也不要在命令层另写一套域名判断——那种情况下从链接里抠出的数字会指向另一本站的另一本。

AI 工具（`comic_search` / `comic_download` / `comic_download_index` / `comic_confirm`）不是聊天命令：它们用 `@filter.llm_tool` 注册在 `main.py` 的 `llm_*` 方法里，只做参数解析与权限/黑名单校验，真正的下载复用命令层同一条 `_run_download`。工具规则见 [`llm-tools.md`](llm-tools.md)。
