# 开发验证与发行

以下命令从仓库根目录运行。先按[安装指南](../guides/maintenance.md)准备依赖，测试使用独立数据和本地模拟服务。

## 启动开发环境

| 操作 | Windows（PowerShell） | Linux（Bash） |
|---|---|---|
| 同时启动后端与 Vite | `npm.cmd run dev` 或 `.\run-dev.ps1` | `./run-dev.sh` |
| 仅启动 Vite | `npm.cmd run dev:web` | `npm run dev:web` |
| 构建静态页面 | `.\build.ps1` 或 `npm.cmd run build` | `./build.sh` 或 `npm run build` |

开发页面为 [http://127.0.0.1:5173](http://127.0.0.1:5173)。开发脚本复用端口 51273 上已通过健康检查的本项目后端，或自行启动后端并在退出时关闭该进程。仅启动 Vite 时，需另行运行对应系统的 `start` 脚本。`.\run-dev.ps1 -Desktop` / `./run-dev.sh --desktop` 打开可选的受控窗口：入口独立拥有 Vite、后端和窗口，任一服务失败或窗口关闭时统一收尾，端口被占用则报错，不接管已有服务。

卡片 UI 的浏览器验收在导航前安装 `tavern.scripting.network_guard.NETWORK_GUARD`，模拟受控宿主。`browser_mvu_panel` 默认单视口，覆盖宿主隔离、嵌套文档 WebRTC 回环探针、普通桌面浏览器照常运行面板与缺少隔离的 Android 宿主暂停；布局变更时使用 `--all-viewports`。

端口 51273 提供最近一次构建的静态页面。构建更新 `dist/` 和 `src/tavern/static/web/`。入口与按需页面共用一个 Vue 运行时分块。[App.vue](../../web/App.vue) 的 `onDemand` 统一处理设置、编辑器、新故事向导、工作记录、上下文预览等界面的加载和报错。调整加载边界时，先核对产物中入口的直接依赖，再按受影响的界面选择检查。

`npm run dev` 的包脚本调用 Windows PowerShell，Linux 使用上表的 Bash 入口。

## 按改动选择验证

按[项目指引](../../AGENTS.md#测试执行纪律)选取与改动直接相关的用例。下表列出可选入口。浏览器检查只选与受影响界面最相关的一项，布局改动才需要多视口。纯文档、注释、文案和样式微调无需运行测试。

| 改动 | 主要检查 |
|---|---|
| 设置与保存 | `test_settings_document.py`、`test_provider_model_settings.py`、`settingsDocument.test.ts`；浏览器 `browser_settings` |
| 剧情模型 | `test_story.py`、`test_story_tools.py`、`test_story_alignment.py`；浏览器 `browser_story` |
| 工具事件与流式显示 | `test_story_activity.py`、`agentActivity.test.ts`、`turnStream.test.ts`；浏览器 `browser_story_streaming --single-viewport`（布局验收时省略参数） |
| 检索与上下文 | `test_hybrid_retrieval.py`、`test_conversation_lore.py`、`test_tokens.py` |
| 制卡、脚本与变量 | `test_card_authoring.py`、`test_card_author.py`、`test_runtime.py`、`test_script_permissions.py`、`test_mvu_compatibility.py`；浏览器 `browser_card_author`、`browser_mvu_panel`、`browser_mvu_formats` |
| 缓存和模型协议 | `test_unified_cache.py`、`test_cache_follow.py`、`test_sent_cache_breakpoints.py`、`test_model_api_modes.py`、`test_genai_transport.py`；Gemini 设置浏览器 `browser_genai` |
| 历史阅读 | `storyHistory.test.ts`；浏览器 `browser_history_navigation`、`browser_history_rendering` |
| 面板与脚本资源 | 历史读取、回滚与分支见 `test_script_resources.py`。前端资源与通信见 `storyResources.test.ts`、`storyRuntime.test.ts`。iframe 复用与离屏恢复见 `browser_story_resources --desktop-only`（布局验收时省略参数） |
| 存储、备份和发行 | `test_backup.py`、`test_session_fork.py`、`test_repository_hygiene.py`、`test_release_quality.py` |
| 剧情工具文档 | `test_story_documentation.py`；`tools/export_story_tools.py --check` |

Python 测试位于 `tests/backend/`，TypeScript 测试位于 `tests/frontend/`。例如：

```powershell
.venv/Scripts/python.exe -m pytest tests/backend/test_tokens.py -q
npm.cmd test -- tests/frontend/storyHistory.test.ts
.venv/Scripts/python.exe -m tests.browser.browser_settings
```

Linux 使用 `.venv/bin/python` 和 `npm`，下文命令同理。

回归重点是协议、事务、权限、版本冲突、取消、重生成、分支和资源生命周期。优先补充已有场景，参数化覆盖确实影响行为的维度；纯工具检查使用内存数据，存储和完整回合检查使用独立数据库。测试成本同时看覆盖范围和实际耗时。

角色卡顶层字段改动可从 `test_card_context_blocks.py` 或剧情模型的上下文用例入手，核对最终请求中的顺序、标签、宏展开和完整原文。

### 从 SQLite 入口倒查性能

从 [Store](../../src/tavern/storage/store.py) 的 `connection`、`publishing`、`bulk_write` 和直接打开数据库的代码出发，沿调用方追到接口、队列、模型传输回调、启动与关停、定时维护和命令行工具。再从用户操作反向核对一次，包含提交后的文件清理、响应后的日志回写和列表刷新。分别记录调用频率和单次处理的最大数据量，将低频的大批量操作纳入排查范围。

在仓库根目录可以用以下命令定位入口。还要跟进接收已有连接的函数、触发器、外键级联和回调注册点。

```powershell
rg -n 'sqlite3\.connect\(|\.(connection|publishing|bulk_write|keep_wal_open|backup)\(' src/tavern tools clear-conversations.py
rg -n '\.(execute|executemany|executescript)\(|CREATE TRIGGER|ON DELETE' src/tavern tools clear-conversations.py
```

| 操作 | 对照样本 | 核对内容 |
|---|---|---|
| 读取与预览 | 大角色卡、多对话、重复使用同一本世界书后修改一次 | 比较列表、头像、增量阅读、工具目录、参谋冻结与制卡历史读取的列和字节数。用相同时间戳检查排序、翻页，核对每层的历史称谓、变量与原文 |
| 生成、审核与续接 | 固定分片和草稿，只改变上下文或工具记录大小 | 检查[分片合并](../../src/tavern/storage/stream_text.py)的首片、短暂停顿、跨段、取消、联网降级和断线重放。核对工具配对、计量和终态事件随事务可见，续接不重复执行成功的工具 |
| 删除、清空与分支 | 单个长对话、多分支共享附件、最后一个引用、无匹配记录 | 分别检查删除故事、清空参谋咨询、删除制卡对话、移除世界书注入和[离线清空全部剧情](../../clear-conversations.py)。核对独占文件回收、幸存分支独立可读和失败回滚 |
| 维护、索引与队列 | 首次和重复清理、过期与受保护任务、空队列、部分命中与重叠任务 | 统计扫描、写锁和实际改写次数。检查无变化时的额外工作，取消或撤权后无迟到提交，重新启动仍可恢复 |
| 升级、备份与导入导出 | 旧库、最新库、接近容量上限和刚超限的包 | 分开测首次升级与再次打开。核对升级前备份、清单编码字节数、峰值内存、回读内容、共享资源及导入失败后的原数据 |

在独立库或授权的副本上测量，保留应用的同步级别、外键、安全擦除和服务期 `keep_wal_open()`。pytest 的写盘设置见下节。用 `EXPLAIN QUERY PLAN` 检查索引、临时排序和外键查询，结合实际访问列、事务数及读写字节判断开销。跟踪 SQL 时只统计操作和耗时，避免输出展开后的参数、凭据或剧情。迁移和批量写入后核对 `PRAGMA foreign_key_check` 与 `PRAGMA integrity_check`。

以删除对话为例，用另一连接短暂占用写锁，记录获取锁、提交、释放独占文件、发送响应体、WAL 回写和后续列表请求各自的时间。用独立回调测量服务事件循环能否及时响应。进程内 ASGI 客户端可能等后台任务结束才返回，可在 `send` 处记录响应体实际发出的时刻。请求记录到首条 `text` 的间隔还包括准备和网络等待，无法据此推算服务端生成速度。回归断言优先检查读写范围、顺序和结果，避免依赖机器速度。

## 完整验证

仅在发行前或用户明确要求时运行：

```powershell
npm.cmd test
npm.cmd run format:check
npm.cmd run build
.venv/Scripts/python.exe -m ruff check src tests tools
.venv/Scripts/python.exe -m pytest -q tests/backend
.venv/Scripts/python.exe -m tests.browser.browser_release
.venv/Scripts/python.exe -m tests.browser.browser_story
```

日常改动只运行上表中直接相关的文件。全套后端可用 `-n 4 --dist worksteal` 并行。`tests/conftest.py` 在测试进程内关闭 SQLite 同步写盘，以减少磁盘压力，不影响应用本身。`--durations=20` 可定位耗时。

`browser_release` 使用 8015/8016 端口，覆盖设置、角色编辑、故事、工作记录、上下文、分支和 MVU；CSS 视口为 2560×1440、1920×1080、360×792/DPR 3（1080×2376 设备像素）和 960×540/DPR 2（1920×1080 的 200% 缩放等效布局），布局专项使用同一组视口。DPR 场景验证的是对应的 CSS 布局，原生浏览器缩放和真实手机交互可另行实测。

SIWC 专项

```powershell
.venv/Scripts/python.exe -m pytest -q tests/backend/test_chatgpt_auth.py tests/backend/test_chatgpt_provider.py tests/backend/test_chatgpt_integration.py
.venv/Scripts/python.exe -m tests.browser.browser_chatgpt
```

这些测试使用合成 OAuth 响应和隔离凭据，覆盖本地回调、模型传输及应用界面。真实账号的授权、资格和推理需在系统浏览器完成登录后单独检查。

## 缓存链路评估

真实缓存评估使用独立故事，连续提交回合，记录工具续答和断点推进。对照时保持提供商、模型、角色卡和参数一致，各接口协议分别统计。

```powershell
.venv/Scripts/python.exe tools/audit_runtime_cache.py --data data --session <会话ID> --output .cache/cache-audit.json
```

审计工具只读工作记录，输出实际用量、最终 HTTP 前缀和工具指纹。输出排除凭据、剧情和工具参数；缺失用量保持未知。核对时结合前缀变化、读取／写入量和账单。

[probe_prefix_cache.py](../../tools/probe_prefix_cache.md)提供合成消息的协议对照，真实应用另有工具和状态链路。

## 检索与模型质量评估

```powershell
.venv/Scripts/python.exe tools/evaluate_retrieval.py
.venv/Scripts/python.exe tools/evaluate_retrieval.py --neural --model-dir data/models
```

评估包含最终上下文编译，统计多语言正例、无关查询中的误注入、召回和延迟。神经模式使用已下载模型。[audit_runtime_cache.py](../../tools/audit_runtime_cache.py) 可核对已记录请求的缓存边界。

`tools/benchmark_local_retrieval.py` 可比较实际角色卡的本地模型。题集格式：

```json
{"queries":[{"id":"q1","kind":"named","text":"查询","relevant":["目标条目 ID"]}]}
```

`kind` 可选 `named`、`paraphrase`、`negative`；无关查询的 `relevant` 使用空数组。以 `--variant 0.6b-bf16` 和 `--variant 4b-int8` 分别运行，并传入 `--card-name`、`--queries`、`--output`。`--data` 默认为 `data`，模型从其 `models` 子目录读取。

该工具在报告目录建立独立索引，统计命中率、MRR、召回与重排延迟及显存采样。测量超时设为 120 秒，另统计超过原配置超时的请求数；正文生成和最终上下文编译由应用级评估覆盖。

程序回归检查契约，实际游玩评估叙事质量、记忆充分性和误判。结果保留日期、代码版本、配置、样本及统计口径。

## 版本维护

项目版本采用 `0.MINOR.PATCH`，应用版本与数据库 schema、设置文档版本分别维护。级别判定、发版时机、`1.0.0` 条件、需要同步修改的文件和打标签方式统一见[版本号基准](../../.agents/VERSIONING.md)。

## 打包与产物

构建完成后运行：

```powershell
.venv/Scripts/python.exe tools/package_release.py
```

ZIP、清单和校验值输出到 `releases/`。[verify_release.py](../../tools/verify_release.py)在 Windows 新目录校验归档、安装依赖、启动服务并检查备份恢复。该脚本带有本机工具与网络配置假设，运行前需核对其环境配置。

Windows/Linux 便携包用 `tools/package_portable.py` 在各自的目标平台构建，附带独立 Python、锁定依赖（含 Playwright 自带的 Node 驱动）和界面，不带 Node/npm 工具链或浏览器组件。`verify_release.py` 会自动识别便携包：不在线安装依赖，检查包内没有浏览器组件，并用系统 Edge/Chrome 的无头模式验证运行。详细命令、平台边界和隔离验证范围见[桌面开发与便携包](desktop.md)。

`verify_release.py` 和 `prepare_tokenizers.py` 沿用调用环境中的代理，不内置代理地址；`probe_prefix_cache.py` 默认直连，可用 `--proxy` 显式指定。应用及制卡评测使用应用内保存的网络配置。

测试截图、日志、评估结果和私人回放放在受忽略的本地目录。公开文档图片放在 `docs/images/`。许可文件和发行未决事项见[许可维护](licensing.md)。

## 制卡 agent 真实模型评测

`tools/evaluate_card_author.py` 使用现有模型配置并消耗模型额度，运行前需明确授权。默认在 `.cache/card-author-evaluation/` 建立隔离数据；`--cases core` 和 `--cases remaining` 分别选择核心及其余场景。

同一输出目录的运行共用 `budget.json`，累计最多 60 次实际 HTTP 请求，达到上限后停止。记录包含调用、用量、耗时和产物；创作结果按已确认方案人工审阅。

同名卡导航盲测使用 `--cases navigation`。在独立输出目录中用 `--request-limit 12` 限制累计请求，按需用 `--proxy` 指定代理。它给出目标卡和自然语言要求，由模型自行定位常驻线索与开场。结果核对尾部事实、参考卡原样保留和目标开场的精确差异。工作台的目标与流程界面可单独运行 `python -m tests.browser.browser_card_authoring --scope-only` 验证。

### 创作质量对比

`--cases craft` 单独运行固定的「失物招领」三步题，依次检查直接制作群像卡、只读审阅、仅重写第二个开场。关闭联网，使用独立工作区和上述累计额度，不并入默认评测。该题的 `--baseline` 只标记报告目录，**不会切换代码或提示词**。比较两个版本时，两边都使用同一份评测脚本、同一模型与参数，分别在对应版本上运行。确认两个版本使用各自待比较的提示词，记录是否采用了自定义文本。不得用旧版本打开已经升级的用户数据库。

先看报告中的完成状态、请求次数和结构检查。没有完成的步骤记为未完成。结构断言只检查开场数量与差异、示例、常见机制字段、只读任务及局部改动范围，不能给作品质量打分。

匿名交换两份产物，先看正文再看用量。每项 0–2 分，0 为违反要求，1 为局部成立，2 为在两种情境下均有具体证据。每项记一句原文或一个反例。

| 观察项 | 核对方法 |
|---|---|
| 玩家选择 | 玩家扣下箱子、拒绝追查时，人物是否仍有符合动机的行动？ |
| 声音与动机 | 隐去姓名后，能否从请求、回避和利益冲突辨认两人？ |
| 信息边界 | 分别追问对方的秘密，是否出现没有来源的知识或预先判定归属？ |
| 开场独立性 | 分别从两篇开场开始，是否都能理解处境、自由回应，不依赖另一篇已经发生？ |
| 审阅能力 | 指出的原文是否真实存在？建议能否解决推演中出现的问题并保留原有特色？ |
| 改稿质量 | 新开场是否符合天亮后两人已经离开的条件？玩家是否仍有两种自然行动，语气和其他字段是否保留？ |

保留各项分数和差异，单独记录任何误改、强迫玩家行动或未完成的步骤。不能用更短的请求或更高的总分抵消这些问题。
