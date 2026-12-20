# 项目目录与开发入口

后端位于 `src/tavern/`，前端位于 `web/`。游玩与辅助对话共享存储、传输与兼容模块，可按所属功能定位入口。

## 后端

命令行入口为 [`__main__.py`](../../src/tavern/__main__.py)。下表路径相对 `src/tavern/`。

| 目录 | 职责与主要入口 |
|---|---|
| `application/` | [api.py](../../src/tavern/application/api.py) 注册通用 API，[service.py](../../src/tavern/application/service.py) 管理游玩服务和共享资源 |
| `core/` | 数据模型、设置、提示词、模型视图、token 和缓存策略 |
| `character/` | 角色卡格式与资源、制卡 agent 及其工作区和 API |
| `conversation/` | 世界书注入、[对话设定编辑与同步](../../src/tavern/conversation/card_edits.py)、云端 compact、重生成、回合审核和缓存断点 |
| `story/` | 剧情模型循环、窗口、笔记、工具、检索仲裁与失败恢复 |
| `novel/` | 参考文件导入与索引、资料调查者、联网调查、消息送达与任务生命周期 |
| `advisor/` | 参谋 agent 聊天、独立上下文、只读工具、联网与偏好提交 |
| `chatgpt/` | SIWC 账号授权、凭据存储、模型目录与 OpenAI 官方 Responses 传输 |
| `web/` | 参谋 agent、制卡 agent 与资料调查者共用的联网服务、分页和来源记录 |
| `media/` | 配音、插图、角色声线与参考图，包含生成任务、存储和导入导出 |
| `search/` | 召回、准入、文本解析、本地模型进程和索引 |
| `storage/` | [schema.py](../../src/tavern/storage/schema.py) 负责 SQLite 建表和升级顺序，[store.py](../../src/tavern/storage/store.py) 负责事务与提交，[branch_history.py](../../src/tavern/storage/branch_history.py) 按用途读取分支历史。同目录另有备份与存储清理 |
| `scripting/` | 共享模型传输、原生回复、隔离脚本、依赖和 MVU 处理 |
| `android/` | Android 专属的本地模型、文档解析与启动；桌面只导入其中的平台判断 `platform.py`，分叉点见 [Android 开发](android.md#与桌面的边界) |

`skills/`、`tokenizer_data/` 是随包资源，`static/` 保存生成的界面与脚本。参谋 agent 按需读取[游玩体验分析](../design/advisor.md#游玩体验分析)指引。制卡 agent 的内置指引分为[制卡](../../src/tavern/skills/card-authoring/card-guide.md)与[适配](../../src/tavern/skills/adapt-card-to-tavern/SKILL.md)两组，读取链路见[制卡 agent 设计](../design/card-author.md#内置指引)。

## 前端与生成资源

[main.ts](../../web/main.ts) 启动应用，[App.vue](../../web/App.vue) 组装页面、侧栏和弹窗。故事 API 的响应类型见 [types.ts](../../web/lib/types.ts)。

| 要查的行为 | 入口 |
|---|---|
| 会话切换、未发送输入与异步响应归属 | [sessionController.ts](../../web/lib/sessionController.ts)、[App.vue](../../web/App.vue) |
| 回合提交、流式回复、续接与审核 | [useStoryTurns.ts](../../web/composables/useStoryTurns.ts)、[turnStream.ts](../../web/lib/turnStream.ts)、[turnRetry.ts](../../web/lib/turnRetry.ts) |
| 编辑开场白或用户输入、切换回复版本 | [useMessageEditing.ts](../../web/composables/useMessageEditing.ts) |
| 上下文计量、预览与缓存断点 | [useStoryContext.ts](../../web/composables/useStoryContext.ts)、[ContextPreview.vue](../../web/components/story/ContextPreview.vue)、[useCacheBreakpoints.ts](../../web/composables/useCacheBreakpoints.ts) |
| 侧栏开合、阅读位置与弹窗焦点 | [useSidebars.ts](../../web/composables/useSidebars.ts)、[useStoryReader.ts](../../web/composables/useStoryReader.ts)、[modal.ts](../../web/lib/modal.ts) |
| 首页与侧栏列表 | [HomeView.vue](../../web/components/story/HomeView.vue)、[SessionList.vue](../../web/components/story/SessionList.vue)、[CardList.vue](../../web/components/character/CardList.vue)、[WorldbookList.vue](../../web/components/character/WorldbookList.vue) |
| 全局设置、页面保存与撤销 | [SettingsPanel.vue](../../web/components/settings/SettingsPanel.vue)、[useSettingsEditor.ts](../../web/composables/useSettingsEditor.ts) |
| 模型参数、连接检查与提供商切换 | [ModelProfileEditor.vue](../../web/components/settings/ModelProfileEditor.vue)、[modelConnections.ts](../../web/lib/modelConnections.ts) |
| 会话设置、媒体与变量 | [SessionOptions.vue](../../web/components/story/SessionOptions.vue)、[MediaSettings.vue](../../web/components/story/MediaSettings.vue)、[MvuInspector.vue](../../web/components/story/MvuInspector.vue) |
| 参谋 agent、资料调查与工具开关 | [AdvisorPanel.vue](../../web/components/story/AdvisorPanel.vue)、[NovelPanel.vue](../../web/components/story/NovelPanel.vue)、[StoryTools.vue](../../web/components/story/StoryTools.vue) |
| 制卡 agent、角色卡与编辑草稿恢复 | [CardWorkspace.vue](../../web/components/character/CardWorkspace.vue)、[CharacterEditor.vue](../../web/components/character/CharacterEditor.vue)、[formDraft.ts](../../web/lib/formDraft.ts) |

模型设置页按角色和渠道选取配置，`modelProfileTarget` 对应连接检查、错误字段路径和消息适配。[制卡 agent 设置](../../web/components/settings/CardAuthorSettings.vue)在同一份配置内切换渠道。[资料调查设置](../../web/components/settings/NovelSettings.vue)单独选择调查模型，汇报消息适配沿用同渠道的剧情模型配置。

世界书条目的列表、筛选、导入与条目弹窗集中在 [LoreBookEditor.vue](../../web/components/character/LoreBookEditor.vue)，角色卡编辑页与世界书库编辑页（[WorldbookEditor.vue](../../web/components/character/WorldbookEditor.vue)）共用。

[StoryDialogue.vue](../../web/components/story/StoryDialogue.vue) 管理游玩对话流及工具活动，[DialogueMessage.vue](../../web/components/story/DialogueMessage.vue) 渲染正文、编辑、分支和版本操作。

[StoryHistory.vue](../../web/components/story/StoryHistory.vue) 与 [storyHistory.ts](../../web/lib/storyHistory.ts) 管理动态高度虚拟列表，[ConversationRail.vue](../../web/components/story/ConversationRail.vue) 管理历史刻度导航。滚动不改变模型窗口。脚本面板通常保留实例，主动声明支持挂起的面板可在离屏后交还状态，回到视口时由 [StoryFrame.vue](../../web/components/story/StoryFrame.vue) 恢复。

引号字体源产物为 [quote-marks.ttf](../../web/assets/quote-marks.ttf)，只覆盖中文单引号 U+2018/U+2019 和双引号 U+201C/U+201D，以一枚或两枚弯曲引号区分，不覆盖角括号。使用 [build-quote-font.py](../../tools/build-quote-font.py) 与 fonttools 4.61.1 重新生成；fonttools 不属于应用运行依赖。用户可见行为见[历史阅读](../guides/story-history.md#世界书与文字显示)。

`compat/` 是兼容桥，`vendor/` 保存固定第三方源码。前端构建经 [build-mvu.mjs](../../tools/build-mvu.mjs) 和 [package-web.mjs](../../tools/package-web.mjs) 生成后端静态资源；修改源文件后重新构建，避免直接维护生成文件。

## 常见改动路径

| 改动 | 先读 | 同时检查 |
|---|---|---|
| 剧情工具或换窗 | [架构](../design/story.md)、[工具协议](../reference/story-tools.md) | 强制换窗、进度恢复和工具权限 |
| 模型协议或缓存 | [接入参考](../reference/model-api.md)、[缓存设计](../design/cache-control.md) | 最终 HTTP 序列化、原生回复和 usage |
| 设置字段 | [设置 API](../reference/settings-api.md) | 默认值、迁移、范围修订和前端保存合并 |
| 卡片编辑 | [工作区设计](../design/card-author.md) | 草稿版本、资源引用和模型视图恢复 |
| 检索或上下文 | [检索](../guides/retrieval.md)、[工作窗口](../design/story.md#工作窗口与追加记录) | 准入、窗口计数和预览一致性 |
| 平台相关行为 | [Android 与桌面的边界](android.md#与桌面的边界) | 桌面输出不变、Android 裁剪依赖未被引用 |

测试集中在 `tests/`，命令及选择方式见[验证与发行](validation.md)。

## 文档维护

文档按读者任务分层：`guides/` 说明配置、操作和排查；`design/` 说明职责、约束与取舍；`reference/` 保存工具和 API 契约；`development/` 说明开发和发行；`images/` 保存公开展示图片。

默认值和协议定义集中在对应参考页或设置表，其他页面通过链接引用。模式专属内容在开头注明，迁移列出源／目标格式，历史调查标明日期与配置。代码入口使用仓库内完整路径，新页面加入[主导航](../README.md)。常驻文档描述当前行为，交付经过保存在提交记录中。

## Git 与发行边界

`data/`、备份、恢复目录、`.cache/`、日志、数据库、依赖环境及构建产物不提交。锁文件、合成夹具、示例卡、tokenizer 词表和第三方许可属于必要源文件。

环境变量文件和密钥被忽略，仅保留无真实值的 `.env.example`／`.env.template`。自定义数据或模型目录优先放在仓库外；位于仓库内时先添加忽略规则。提交前检查 `git status --short`、暂存差异和文件内容，避免用强制添加绕过保护。

`.gitignore` 不会清除已跟踪文件，也不能识别任意私人正文。已泄露密钥需要撤销，并处理历史记录。发行包附带的许可范围与检查项见[许可与发行](licensing.md)。
