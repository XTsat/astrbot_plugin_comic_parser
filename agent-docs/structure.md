# 目录结构与架构

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：核心文件清单、标准目录树、两种架构风格与各层职责。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 核心文件清单

| 文件 | 必选 | 职责 |
|------|------|------|
| `main.py` | ✅ | 插件主体，全部后端逻辑 |
| `metadata.yaml` | ✅ | 插件元数据（字段规则见 [`metadata.md`](metadata.md)） |
| `_conf_schema.json` | ✅ | WebUI 配置 Schema（见 [`config.md`](config.md)） |
| `README.md` | ✅ | 中文文档 |
| `CHANGELOG.md` | ✅ | 变更日志 |
| `logo.png` | ✅ | 插件图标（1:1，推荐 256×256） |
| `LICENSE` | 可选 | 仅在用户明确指定许可证时创建 |
| `requirements.txt` | 可选 | 运行时依赖 |
| `.gitignore` | 可选 | Git 忽略规则 |
| `.astrbot-plugin/` | 可选 | i18n 目录（`i18n/<locale>.json`） |
| `views/` | 可选 | WebUI 视图（原生 JS + bridge，见 [`views.md`](views.md)） |
| `agent-docs/` | ✅ | **模板细则页**（随模板复制而来，不是项目文档）；项目自己的额外文档另放 `docs/` |

> **许可证按需，且不进 README**：用户没明确说要「用哪个许可证」时，**不创建 `LICENSE` 文件、不在 metadata 或代码里标注许可证**，禁止默认套用 AGPL-3.0、MIT、Apache-2.0 等常见许可证；只有用户明确指定某个许可证时才新建 `LICENSE`。**README 一律不放许可证章节**——即使项目已有 `LICENSE` 文件，也不在 README 里写许可证小节。

## 项目结构

插件以目录形式存放于 AstrBot 的 `data/plugins/` 目录下，目录名即插件名（AstrBot 4.x；`addons/` 是 3.x 旧路径，已废弃）。

```
astrbot_plugin_comic_parser/
├── main.py                      # Star 子类：命令、准入、进度转发、结果发送
├── metadata.yaml                # 插件元数据
├── _conf_schema.json            # 配置 Schema（含 channels 的 template_list 模板）
├── requirements.txt             # jmcomic / pyzipper / pymupdf / Pillow
├── CHANGELOG.md / README.md / README_en.md / logo.png
├── .astrbot-plugin/i18n/        # zh-CN.json / en-US.json
├── views/panel/                 # 面板视图（五个标签，见 views.md）
├── scripts/                     # 渠道探测小脚本（开发期手工跑）
├── models/                      # NSFW 权重缓存（运行时下载，不入库）
├── domain/                      # 数据定义层（无内部依赖）
│   ├── constants.py             # 常量与默认值
│   ├── config.py                # 配置 → 强类型 PluginSettings（脏值兜底）
│   ├── models.py                # ComicMeta / DownloadedComic / PackResult / SearchItem / SearchPage
│   ├── chapters.py              # 章节范围解析（`1-20` / `最新5`）与章节清单数据
│   └── errors.py                # PluginError 族（消息面向用户）
├── utils/                       # 通用工具层
│   ├── filename.py              # 文件名清洗与打包基名
│   ├── files.py                 # 落盘小工具：认出「已下好的图」，避免把写了一半的当成品
│   ├── font.py                  # 图片渲染的字体出口（中日韩字形 + 拉丁/数字两套）
│   ├── format.py                # 体积格式化的通用单位（进度、摘要、失败说明共用；超长按整条截断）
│   ├── link.py                  # 作品链接拆主机名/路径、域名归属判断
│   ├── pack_format.py           # 命令末尾的格式词（`/jm 123456 pdf` 只改这一次）
│   └── title.py                 # 标题里的小标记（「AI 生成」这类括注）识别
└── core/                        # 业务层
    ├── channel.py               # BaseChannel 抽象（渠道做取元信息 + 下载；搜索是可选方法）
    ├── agent_tools.py           # AI 工具：待确认下载队列、确认令牌与有效期
    ├── failure.py               # 下载失败归类：底层异常 + 状态码 → 用户能照做的中文提示
    ├── registry.py              # 渠道注册表（新增渠道的六处接线见下节）
    ├── search.py                # 搜索编排：单渠道超时、聚合、缓存、翻页与结果渲染
    ├── result_line.py           # 列表条目排版：标题一行、ID 一行，搜索/搜图/榜单共用
    ├── estimate.py              # 下载前体积估算：真实值优先，否则按页数 × 单张体积（可抽样实测）
    ├── search_query.py          # 搜索条件解析：`tag:x -tag:y` → 结构化条件，各站各自翻译
    ├── ranking.py               # 排行榜：单渠道超时、全渠道聚合、缓存、翻页、序号与文字渲染
    ├── ranking_card.py          # 榜单卡片：把一页榜单画成一张可发送的图（Pillow）
    ├── probe.py                 # 渠道探测：聊天 `/comic 测试` 与面板「渠道测试」共用一份
    ├── health.py                # 环境自检：只读本地状态，查依赖缺失与配置冲突
    ├── stats.py                 # 下载统计：累计计数落盘 + 本次运行增量
    ├── janitor.py               # 手动清理：立刻清掉按现有配置本就该过期的临时产物
    ├── cover.py                 # 封面交付：挑封面 → 打分/打码 → 落成可发送的临时文件
    ├── progress.py              # 跨渠道进度上报：统一状态快照 + 独立心跳
    ├── domain_race.py           # 下载前域名测速择优：同时打一批候选，最快的排最前
    ├── panel.py                 # 插件面板业务逻辑：暂存上传图、按页面参数评分与打码
    ├── selftest.py              # 维护类能力的离线自测（自检/统计/清理/探测/接线）
    ├── id_blacklist.py          # 作品 ID 黑名单与作用范围
    ├── nsfw/                    # NSFW 检测与打码：权重管理、YOLO 检测器、封面马赛克
    ├── image_search/            # 搜图（以图搜图）：图片 → 作品 ID，命中后仍交给渠道下载
    │   ├── __init__.py          #   只导出对外 API（客户端、归一化、优选、渲染）
    │   ├── client.py            #   上游接口客户端：缩图、严格度系数、错误翻译
    │   ├── candidates.py        #   聊天图片引用收集与解析（URL / 本地路径 / base64）
    │   ├── service.py           #   归一化 → 同书聚合 → 多语言优选 → 渲染下载指令
    │   └── constants.py         #   入口词、端点、系数、语言与来源映射
    ├── channels/                # 每个渠道一个文件夹，渠道私有代码全在自己文件夹里
    │   ├── jmcomic/             # 禁漫天堂（JM）渠道
    │   │   ├── __init__.py      #   只导出 JMComicChannel（上层只认这个类）
    │   │   ├── channel.py       #   BaseChannel 实现：解析 ID → 元信息 → 下载
    │   │   ├── option.py        #   jmcomic 惰性 import + option 构建
    │   │   ├── progress.py      #   下载会话状态、进度上报、重载中断
    │   │   └── constants.py     #   渠道私有常量（域名清单、请求超时/重试默认值）
    │   ├── nhentai/             # nhentai 渠道
    │   │   ├── __init__.py      #   只导出 NhentaiChannel
    │   │   ├── channel.py       #   BaseChannel 实现：解析 ID → 元信息 → 下载
    │   │   ├── api.py           #   官方 API v2 客户端（元信息主路径，纯 JSON）
    │   │   ├── site.py          #   作品页解析、页面抓取兜底、图床地址拼接
    │   │   ├── downloader.py    #   图片并发下载、重试、图床风控兜底
    │   │   ├── progress.py      #   下载会话状态、进度日志、重载中断
    │   │   ├── constants.py     #   渠道私有常量（域名、超时/重试/并发默认值）
    │   │   └── schema.json      #   本渠道配置模板副本（以 _conf_schema.json 为准）
    │   ├── picacg/              # 哔咔漫画渠道（需要账号登录，图址走签名接口）
    │   ├── ehentai/             # E-Hentai 渠道（唯一自带整本体积的渠道）
    │   ├── hanime1/             # Hanime1 渠道（漫画区，供源与 nhentai 同源）
    │   └── wnacg/               # 紳士漫畫渠道（图址带签名，合辑分章）
    ├── packer.py                # **统一打包与加密**：zip / pdf / long_img / none
    ├── task.py                  # 单次任务编排：元信息 → 下载 → 打包
    ├── group_file.py            # 群文件交付：找群文件夹 → 传文件 → 成败与落点
    └── guard.py                 # 白/黑名单 + 防抖
```

## 架构倾向

AstrBot 插件有两种主流架构风格，**新建项目时二选一，全程保持一致**：

| 风格 | 适用场景 |
|---|---|
| **单文件** | 逻辑简单（< 1500 行） |
| **分层多文件** | 逻辑复杂，需模块化 |

**本项目采用：分层多文件**（落点与渠道约定见本文末的「本项目」节）。

**单文件风格**：

- 所有逻辑在 `main.py` 一个文件中，通过注释分隔条组织：`# 内部工具方法 → # Web API → # 数据持久化 → # 执行与调度 → # 聊天命令 → # 生命周期`
- 新增方法按职责放入对应分区

**分层多文件风格**：

- 依赖方向严格单向：`main.py → core → utils / domain`；`utils → domain`；`domain` 不依赖任何人
- `domain/`：数据定义层（constants、config、schemas），最底层，无内部依赖
- `utils/`：通用工具层（font、image、hash 等），禁止 import core/ 或 main
- `core/`：核心业务层（analyzer、renderer、worker），纯 Python 逻辑
- 新增常量 → 放 `domain/constants.py`，禁止散落硬编码
- 新增配置项 → 改 `domain/config.py` 的 dataclass 字段 + 兜底逻辑 + `_conf_schema.json`

## 本项目：分层落点与渠道约定

**落点固定如下**，新增代码按此归位，不要另开平行目录：

| 层 | 目录 | 本项目实际内容 |
|---|---|---|
| 命令层 | `main.py` | Star 子类、命令注册、准入、进度节流、发送与清理 |
| 业务层 | `core/` | `channel.py`（渠道抽象）、`agent_tools.py`（AI 工具待确认队列）、`failure.py`（下载失败归类）、`registry.py`（注册表）、`channels/<渠道名>/`（每个渠道一个文件夹）、`packer.py`（统一打包加密）、`task.py`（单任务编排）、`group_file.py`（群文件交付）、`guard.py`（白黑名单 + 防抖）、`search.py` / `search_query.py`（搜索编排与条件解析）、`result_line.py`（列表条目统一排版）、`estimate.py`（下载前体积估算）、`ranking.py` / `ranking_card.py`（榜单聚合与卡片）、`probe.py` / `health.py` / `stats.py` / `janitor.py`（测试、自检、统计、清理四条维护链路）、`cover.py`（封面挑选与打码交付）、`progress.py`（跨渠道进度）、`domain_race.py`（域名测速择优）、`panel.py`（面板业务）、`nsfw/`（检测与打码）、`image_search/`（搜图：图片 → 作品 ID + 可发送的下载指令） |
| 工具层 | `utils/` | `filename.py`（文件名清洗）、`files.py`（落盘与断点识别）、`font.py`（渲染字体）、`format.py`（体积单位）、`link.py`（链接拆主机名/路径、域名归属）、`pack_format.py`（末尾格式词）、`title.py`（标题小标记） |
| 定义层 | `domain/` | `constants.py`、`config.py`、`models.py`、`errors.py` |

**渠道与上层的分工是硬约束**：渠道（`core/channels/<渠道名>/`）只允许「解析 ID → 取元信息 → 下载图片到目录」，**禁止**在渠道里做打包、加密、发送、清理；这些属于 `core/packer.py` / `core/task.py` / `main.py`。**搜索是可选能力**：渠道覆盖 `BaseChannel.search()` 即自动 `supports_search`，不实现也能正常下载；搜索结果由 `core/search.py` 统一做超时、聚合、翻页与渲染。

新增渠道的固定动作是 **六处**（漏一处渠道就跑不起来）：

1. `core/channels/<渠道名>/` 新建渠道文件夹：在 `channel.py` 里写 `BaseChannel` 子类（只实现 `normalize_id` / `match_link` / `fetch_meta` / `download`），渠道私有模块都留在该文件夹内，由 `__init__.py` 导出渠道类
2. 加进 `core/registry.py` 的 `CHANNEL_CLASSES`
3. `main.py` 里加同名的 `cmd_<命令>` 薄方法（命令装饰器无法按渠道列表动态生成）
4. `_conf_schema.json` 的 `channels.templates` 加同名模板（渠道私有配置项放这里，读配置一律走 `BaseChannel.opt_*` 系列方法，自动兜底脏值）
5. 需要新依赖时补 `requirements.txt`，并同步 `metadata.yaml` 的 `desc`/`short_desc`/`tags`、README（中英）与 CHANGELOG 文案
6. 实现 `default_options()`（至少含 `enable: True`）——`build_channels()` 用它兜底，内置渠道因此默认启用，老配置无需手动添加

**渠道文件夹约定（每个渠道一个文件夹，互不干扰）**：`core/channels/` 下**只放渠道文件夹，不再放单文件渠道**。以 `jmcomic/` 为模板：

| 文件 | 职责 |
|---|---|
| `__init__.py` | 只导出渠道类（`__all__ = ["JMComicChannel"]`），上层与 `core/channels/__init__.py` 只认这个类 |
| `channel.py` | `BaseChannel` 子类本体：ID 解析、取元信息、下载编排 |
| `option.py` | 第三方库的接入细节（惰性 import、配置 → 库 option 的翻译） |
| `progress.py` | 下载会话状态、进度上报、插件重载时的取消 |
| `constants.py` | 渠道私有常量：域名清单、该站点的请求超时与重试默认值等 |

- 渠道私有模块之间用包内相对 import（`from .option import ...`），跨层引用按深度写足点数（本层到 `core/` 是 `...`，到插件根 `domain/` 是 `....`）
- **渠道之间禁止互相 import**：共用逻辑要往上提（放 `core/` 或 `utils/`），不要从 A 渠道 import B 渠道的东西
- **常量跟着归属走**：只服务一个渠道的常量（域名清单、该站点的默认超时/重试、接口路径）写进该渠道的 `constants.py`；跨渠道共用的常量（`IMAGE_SUFFIXES`、打包格式、文件名模板等）留在 `domain/constants.py`
- 渠道文件夹里**不要回写 `_conf_schema.json`**：私有配置项统一定义在 `channels.templates` 的同名模板里

**运行时数据目录**（`StarTools.get_data_dir()` 下）：`temp/` 放下载与待发送产物（发送后清空），`downloads/` 仅在「仅本地保存」模式下承载用户资产。`models/` 放 NSFW 权重（自动下载或手工放入，权重文件不入库）。
