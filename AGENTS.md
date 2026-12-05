# AGENTS.md — astrbot_plugin_comic_parser

> 本文件是任何 AI 编码代理（agent）进入本项目的**必读入口**：身份、必须遵守的硬规则、细则索引。规范正文按主题外置在 `agent-docs/`，**动手前按索引读对应页**（不在自动注入范围内，`read` 打开）。
> 适用项目：`astrbot_plugin_comic_parser`（展示名「漫画下载器」，AstrBot 插件，Python）。
>
> **模板版本**：v0.4.2（2026-12-04） —— 本行标记本文件对应的 `astrbot-plugin` 模板版本。回填项目内容时**不要改动本行**；只有从上游合并到新版本时才把它更新为合并到的版本。
> **来源**：本文件是 [agent-templates](https://github.com/XTsat/agent-templates) 的 `templates/astrbot-plugin/AGENTS.md` 副本，已回填本项目的功能清单、架构选型、目录结构、配置项与命令表（项目内容分别落在 `agent-docs/structure.md`、`agent-docs/config.md`、`agent-docs/code.md`、`agent-docs/views.md`、`agent-docs/checklist.md` 的「本项目」节）。最新版见该仓库 `main` 分支。
> 用户说「更新 AGENTS」时：拉取来源模板最新版 → 跑上游 `tools/sync-check.sh <本项目路径>` 拿缺失清单（版本号一致 ≠ 正文齐全，核对同目录 `check-anchors.txt`）→ 与本地逐节比对（**含 `agent-docs/` 各细则页**）→ 合并（保留本项目已回填的插件名、命令前缀、目录结构与项目特有约定）→ 展示 diff 与改动清单，等用户确认后落盘，并把头部「模板版本」改为合并到的版本。**`agent-docs/` 必须整个带走**——缺页 = 那一类规则静默失效。**禁止整文件覆盖**。

---

## 1. 项目概览

AstrBot 插件是 `Star` 子类 + 装饰器（指令组、事件监听、过滤器）；新建项目优先单文件，复杂再分层。文件清单与目录树见 [`agent-docs/structure.md`](agent-docs/structure.md)。

**本项目**：`astrbot_plugin_comic_parser`（展示名「漫画下载器」），多渠道漫画下载与搜索插件。**下载为主、搜索为辅**：按 ID 或作品链接下载整本漫画，也可以在渠道命令后加 `sou` 搜索作品（结果按序号给出，回序号即可下载，结果多时可按页翻）；不被动解析聊天里随机出现的链接，也不会自动下载搜索结果。

核心能力：

- **分章节下载（可选能力）**：多章节作品可以只下其中几章——命令末尾写「章节」先列目录，写「章节 1-20」只下这几章；渠道用类属性 `chapter_unit` 声明自己有章节，再实现 `fetch_chapters()` 与 `download(chapters=...)`，不实现也不影响整本下载
- **按 ID / 链接下载整本**：一个渠道一条命令（`/jm <ID 或链接>`、`/nh <ID 或链接>`…），另有 `/comic <作品链接>` 按链接自动路由到渠道；**命令名只是入口别名**，命令后面贴的作品链接指向别的渠道时按链接走（`/jm` + nhentai 链接下的是 nhentai 那本）；渠道只负责取元信息与下载图片
- **上层统一打包，按需加密**：任何渠道下载完都走同一套产物流程——`zip` / `pdf` / `long_img` / `none`；设置全局密码才加密（ZIP 用 AES、PDF 用 AES-256），设置了密码却缺少加密依赖时**失败关闭**，绝不静默产出未加密文件
- **准入与调度**：会话白/黑名单、同会话防抖、全局并发上限、整本超时与重试
- **产物交付**：压缩包以文件形式发出；仅本地保存模式的目录落进数据目录并长期保留
- **搜图（以图搜图）**：`/comic 搜图 [严格]` 或只附图不带参数，把一张截图变成作品；命中后每条结果附一条可直接发送的渠道下载命令（`/nh <ID>`、`/eh <gid>-<token>`），同一本作品有多语言版本时默认只列中文。搜图只产出「作品 ID + 现成命令」，不碰渠道搜索接口，也不进打包链路
- **搜索（可选能力）**：`/jm sou <关键词>` 只搜一个渠道，`/comic sou <关键词>` 并发搜所有支持搜索的渠道；每个渠道单独超时，慢渠道自动跳过；搜索结果按序号给出、只留 ID，回序号即可下载，结果多时本地翻页（翻完缓冲再取上游下一页），不进入下载/打包链路
- **排行榜（可选能力）**：`/comic 排行` 聚合所有渠道、`/jm 排行` 只看一个；日/周/月/总榜可选，渠道缺档时自动改看最近一档并注明；渠道覆盖 `ranking()` 并声明 `ranking_boards` 即自动 `supports_ranking`，不实现也能正常下载
- **封面交付（可选能力）**：下载成功后可单独发一张封面；打开「给封面打码」用本地 NSFW 模型只糊掉裸露部位，模型缺失时**不发封面**（绝不发未打码的图），被平台拦下会自动整张重糊重发；支持封面自动撤回
- **面板（views/panel）**：插件详情页里的五个标签——打码测试、模型下载、渠道测试、状态、设置；与聊天命令共用同一套业务实现（`core/probe.py`、`core/panel.py`），不各写一份
- **维护命令**：`/comic 测试`（实访各渠道 + 查依赖与配置冲突）、`/comic 统计`（累计落盘 + 本次运行增量）、`/comic 清理`（清掉按现有配置已过期的临时产物），三条都限管理员
- **AI 工具（可选）**：开启后模型可用自然语言调用 `comic_search` / `comic_download` / `comic_download_index` / `comic_confirm` 搜索与下载；目标明确时跳过确认，其余先回确认令牌，真正的下载仍走命令层同一条链路

底板参考（只借形态，不复制代码）：配置底板与「白/黑名单 + 防抖 + 超时重试 + `template_list` 渠道模板」的思路参考同类 AstrBot 解析插件；ZIP/PDF 打包与加密行为参考同类漫画下载插件。下载方向与它们都不同，判断取舍时以「下载为主、搜索为辅」为准。

## 2. 目录结构与架构

两种架构风格的取舍、各层职责、新增常量与配置项的落点见 [`agent-docs/structure.md`](agent-docs/structure.md)。硬约束：依赖方向单向（`main.py → core → utils / domain`），`domain` 不依赖任何人。

**本项目**已选定分层多文件：项目目录树、四层落点、渠道与上层的分工、新增渠道的六处接线、渠道文件夹约定见 [`agent-docs/structure.md`](agent-docs/structure.md) 的「本项目」节；`core/channels/` 下只放渠道文件夹，渠道之间禁止互相 import。

## 3. 技术栈与依赖

Python **3.12+**（AstrBot ≥ v4.14.7 的运行要求）。依赖只进 `requirements.txt`、复杂依赖惰性 import；禁止无关依赖，禁止把日志库写进 `requirements.txt`。细则见 [`agent-docs/code.md`](agent-docs/code.md)。

**本项目**运行时依赖：`jmcomic` / `pyzipper` / `pymupdf` / `Pillow` / `cloudscraper` / `httpx`（`aiohttp`、`certifi` 用 AstrBot 自带的）。

## 4. 核心代码规范

硬规则（不可让步，细则见 [`agent-docs/code.md`](agent-docs/code.md)）：

- **日志唯一来源** `from astrbot.api import logger`：禁止 `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库」这类降级分支），禁止 `loguru` 等第三方日志库；日志必须带 `[{PLUGIN_NAME}]` 前缀。**存量代码同样受检**：不因「历史遗留 / fork 带进来的旧写法」豁免，跑 `tools/sync-check.sh <项目路径>` 的「代码」栏，`❗日志存量` 即不合格。
- **类型**：函数签名全量注解；禁止 `Any`；禁止 `# type: ignore`。
- **并发**：禁止阻塞事件循环；渲染/计算重活走 `asyncio.to_thread` 或子进程。
- **视图**：页面对后端只走 bridge，禁止裸 `fetch` / `new EventSource`（沙箱 iframe 里必然 401）。
- **错误**：外部 IO 必须 try/except 并记录日志；禁止静默吞异常、禁止空 `except: pass`。
- **模型调用**：取 Provider 走「异步优先、同步回退」；`text_chat` 失败（超时 / 取不到模型 / 不支持图像）**禁止静默当作成功或放行**，必须显式报错或按配置降级；独立问答要隔离会话（`contexts=[]`）。细则见 [`agent-docs/llm.md`](agent-docs/llm.md)。

命名、类型细节、注释、错误处理与降级、并发写法、回复消息、权限、指令注册示例、配置读取模式：见 [`agent-docs/code.md`](agent-docs/code.md)；PR 描述另见 [`agent-docs/notes.md`](agent-docs/notes.md)。

**本项目**补充：列表类输出（搜索 / 搜图 / 榜单）统一走 `core/result_line.py`，面板与聊天命令共用 `core/probe.py` / `core/panel.py`，不各写一份。

## 5. 配置与数据文件

- `metadata.yaml` 的字段、`category` 市场分类、改动后的同步动作：见 [`agent-docs/metadata.md`](agent-docs/metadata.md)。
- `_conf_schema.json` 的字段格式、分组与折叠、默认值：见 [`agent-docs/config.md`](agent-docs/config.md)。
- **schema 是扁平字典**：顶层 key 即配置项 key，禁止 `fields`/`schemaVersion` 之类自造外壳——套错外壳 = 一个配置项都不生成，也不报错。
- **用户数据只能落插件数据目录** `astrbot/data/plugin_data/<插件名>/`（`StarTools.get_data_dir()`）；**禁止写进插件自身目录**——更新/重装会覆盖插件目录，数据直接丢。
- 新增或修改配置项必须**三处同步**：`_conf_schema.json` + 代码读取 + README 配置表。
- **本项目**顶层分十组：`channels` / `access` / `download` / `packing` / `cover` / `probe` / `search` / `image_search` / `ranking` / `llm`；逐项清单与各渠道私有字段的归属见 [`agent-docs/config.md`](agent-docs/config.md) 的「本项目配置项」。
- 让用户选模型用 `_special: "select_provider"`，**留空 = 当前会话的对话模型**；解析见 [`agent-docs/llm.md`](agent-docs/llm.md)。
- 依赖新版才有的字段或能力（如 `views` 的 ChatUI target）时，必须在 `metadata.yaml` 的 `astrbot_version` 写下限——旧版对未知字段**静默忽略**，填了不生效且不报错。
- **页面显示名**：独立插件页的侧边栏 / 悬停卡片 / 详情页标题只认 `metadata.yaml` 的 `views[].title`，**不声明就回落成页面目录名**；目录名不像给人看的名词时声明一条最小 `views`（`name` 必须等于目录名）。`views` 自 AstrBot 4.30.0 起才被读取，更早版本静默回落、页面与功能照常，属纯显示降级，不必因此抬高 `astrbot_version`。细则见 [`agent-docs/metadata.md`](agent-docs/metadata.md)。

## 6. 指令注册与命令清单

指令组 / 子命令 / 事件监听的注册示例、README 命令表格式：见 [`agent-docs/code.md`](agent-docs/code.md)。硬约束：**管理类命令必须加** `@filter.permission_type(filter.PermissionType.ADMIN)`。**LLM 工具不继承命令权限**：把功能注册成 `@filter.llm_tool` 时，写操作必须在函数体内自己 `event.is_admin()` 判权，细则见 [`agent-docs/llm-tools.md`](agent-docs/llm-tools.md)。

**本项目**的完整命令清单（README 命令表与帮助文案的事实源）见 [`agent-docs/code.md`](agent-docs/code.md) 的「本项目命令清单」。两条额外硬约束：新增渠道时命令名由渠道类的 `command` 类属性决定，并在 `main.py` 里加同名 `cmd_<命令>` 薄方法（命令装饰器只能静态注册）；**命令名只是入口别名**，入口先用 `resolve_link()` 把作品链接归到它自己的渠道，裸 ID 才落到命令对应的渠道——不要在命令层另写域名判断。

## 7. 文档维护规范（强制）

**未同步 `README.md` 与 `CHANGELOG.md` = 任务未完成。** 细则按主题外置，动手前读对应页：

| 你要做的事 | 先读 |
|---|---|
| 写 / 改 `CHANGELOG.md`（流程、写作硬标准、版本号时机） | [`agent-docs/changelog.md`](agent-docs/changelog.md) |
| CHANGELOG 分组格式、加粗、破坏性标记、老版本折叠 | [`agent-docs/changelog-format.md`](agent-docs/changelog-format.md) |
| 写 / 改 `README.md`（写作视角、表头与四大板块、双语） | [`agent-docs/readme.md`](agent-docs/readme.md) |
| 写 / 改 `metadata.yaml`（`category` 分类等） | [`agent-docs/metadata.md`](agent-docs/metadata.md) |
| 写 / 改 `_conf_schema.json`（字段、分组折叠） | [`agent-docs/config.md`](agent-docs/config.md) |
| 写 / 改 `views/`（bridge、沙箱、配色、i18n） | [`agent-docs/views.md`](agent-docs/views.md) |
| 写代码（命名、日志、并发、指令、配置读取） | [`agent-docs/code.md`](agent-docs/code.md) |
| 调用大模型 / Provider（取模型、text_chat、流式、多模态、失败语义） | [`agent-docs/llm.md`](agent-docs/llm.md) |
| 让模型调用插件功能（`@filter.llm_tool`、工具描述、权限、命名冲突） | [`agent-docs/llm-tools.md`](agent-docs/llm-tools.md) |
| 定目录结构、分层、新文件放哪 | [`agent-docs/structure.md`](agent-docs/structure.md) |
| 写 PR 描述 | [`agent-docs/notes.md`](agent-docs/notes.md) |
| 提交信息（type / scope / subject / 正文 / 粒度）、版本号与验证 | [`agent-docs/commit.md`](agent-docs/commit.md) |
| 收尾自查（每次改动 / 提交前 / 按需） | [`agent-docs/checklist.md`](agent-docs/checklist.md) |

> **CHANGELOG 硬标准（写在这里，不必翻页）**：每条必须能回答「使用者手上的版本到这个版本，他**感知到**什么不同」。出现类名/函数名/模块名、文件路径、源码后缀、缓存与并发策略、日志埋点、重构或依赖升级 = **不合规——格式再对也不合规**。纯内部改动不记入。逐条判据、正反例与 30 秒自检见 [`agent-docs/changelog.md`](agent-docs/changelog.md) 的「写作硬标准」。

**多会话并行**：改 `CHANGELOG.md` / `README.md` 这类共享文件前必须先读取当前内容，只做定位式追加，**严禁整文件覆盖**（会盖掉他人条目）。完整协议见 [`agent-docs/changelog.md`](agent-docs/changelog.md) 的「多会话并行开发」节——**该文件缺失时本句只是残缺提醒，协议本身失效**（上表任一文件缺失同理，`agent-docs/` 须整个带走）。

## 8. 提交与发布流程

- **功能完整做完就主动展示提交方案**：任务目标全部达成、验证命令跑通、README / CHANGELOG 已同步、改动可单独描述与回滚时，**不等用户先开口**：待提交文件清单 + `git diff --stat` + **2–3 个候选提交标题**（注明侧重并标出推荐项）。
- **功能未完整就不提提交**：中间态、验证未过、有未完成子项或待用户拍板取舍时，只汇报进度与下一步，不提示提交、也不问「要不要提交」；禁止用「需要提交的话告诉我，我给候选提交标题」被动等待。判定口径见 [`agent-docs/commit.md`](agent-docs/commit.md)「何时展示提交方案」。
- **用户选定标题（或自拟并确认）后才 commit**；**禁止自动推送**：commit 后停手汇报，不得顺势 push；推送须复述用户本轮原话、展示待推提交（hash + 标题）与目标分支/tag，取得本轮确认后才推；授权一次性，不延续（确认 commit ≠ 授权 push）。
- **版本号只在准备发布时递增**：日常提交不碰 `metadata.yaml` 的 `version`；一次发版汇总多个提交后才确认版本号，并把 README 徽章、i18n 等辅助位置同步到同一新号。
- **测试默认不写**：不主动新建测试文件、不为每次改动补测试、不把测试当提交门槛——只有用户明确要求「写测试 / 加单测」时才写。**禁止为「防止某实现被改回去」写测试**锁死内部细节（函数名、日志字符串、私有结构），那会让正常重构变红；验证靠 `python -c "import main"` 与格式检查跑通，不靠断言实现。
- 提交信息的内容标准（各 type 用法、scope、subject 长度、正文与 footer、提交粒度、正反例）、SemVer 档位与提交前验证命令见 [`agent-docs/commit.md`](agent-docs/commit.md)。

## 9. 最终检查清单

三档清单（每次改动完成时 / 提交前 / 按需）见 [`agent-docs/checklist.md`](agent-docs/checklist.md)。每次收尾至少自查三条：日志来源只有 `astrbot.api`、README 与 CHANGELOG 已同步、`python -c "import main"` 无语法错误。本项目的渠道边界、六处接线、面板复用等特有项见 [`agent-docs/checklist.md`](agent-docs/checklist.md) 的「本项目特有检查」。
