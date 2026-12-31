# 设置持久化与 API

设置按范围保存，用修订号处理并发修改。当前格式与旧格式的读取规则见[数据库与设置迁移](#数据库与设置迁移)。界面操作见[设置指南](../guides/settings.md)，模型传输字段见[模型接入参考](model-api.md)。

## 配置范围与修订号

数据库中的设置文档由两个独立范围组成：

| 范围 | 主要内容 | 模型字段 |
|---|---|---|
| `story` | 模型、工具与记忆、检索、提示词、全局媒体参数及默认修改保存方式 | `model`、`official_model` |
| `shared` | 提供商、参谋 agent、制卡 agent、联网服务、本地模型、偏好及清理参数 | `card_author`、`advisor.model`、`advisor.official_model` |

**提供商连接**

- 每个模型配置的 `provider_id` 指向当前提供商，平铺的 `api_mode`、`api_path`、`model` 是当前生效值。
- `provider_connections` 按提供商 ID 保存其他提供商的这三个字段，不能包含当前提供商，否则报重复连接配置，以免历史值覆盖可见的编辑。
- 切换提供商时，原提供商的当前值移入记录，再取出目标提供商的记录作为当前值；没有记录时使用空模型、空路径和 `chat_completions`（官方渠道固定为 Responses）。
- 该映射整体 PATCH（如 `model.provider_connections`），与当前提供商及三个字段在一次请求中保存，支持页面撤回和设置导入导出。

游玩、制卡 agent 和参谋 agent 的对话级 `model_selection` 保存当前 `provider_id` 和 `model`。可选的 `provider_models` 记录这次对话在其他提供商上用过的模型名。切换提供商时服务器更新这份记录，全局设置不变。协议和路径按本角色、当前提供商的配置读取。游玩和制卡 agent 允许保存 `model: ""`，此时需先选模型才能发送。

`GET /api/sessions/{sid}` 返回的 `story_connection_missing` 表示对话指定的剧情提供商在当前渠道不可用。读取仍保留原选择，用户可以在输入区重新选择连接。剧情生成必须通过连接校验。

`policy` 只控制保存方式：`automatic` 自动保存，`review` 在实际变量、角色设定或世界书有变化时审核整轮；记忆和运行记录不触发审核。旧值 `directed`／`evolving` 读作 `automatic`，`preview` 读作 `review`；会话级 `policy: null` 沿用全局。设定写入只由请求的 `allow_content_edit` 授权，变量任务由 `update_variables` 开启，授权与保存方式分别校验。

每个范围有自己的 `revisions` 值。更新共享提供商可能使其他范围的模型能力检查失效，所以一次响应可能带回多个范围的新修订号。客户端应合并响应中的实际值，而不是只递增所提交范围的本地计数。

`SettingsDocument.runtime(channel)` 为一次操作生成深拷贝配置：执行中的回合继续使用开始时的快照，保存后的配置用于后续操作。

## 读取与写入

`GET /api/settings` 返回 `version`、两个配置范围、`revisions`、设置页面目录 `pages` 和提示词目录 `prompt_definitions`。提供商不返回密钥原文。`has_api_key` 表示已保存专用密钥，`uses_env_api_key` 表示普通 API 的文本生成和连接检查当前使用后端环境变量 `TAVERN_API_KEY`。这两个状态由后端计算。

已持有完整设置的客户端可传 `story_revision` 和 `shared_revision` 两个查询参数。响应包含最新 `revisions` 和按范围分组的 `changes`。两者均已是最新时，`changes` 为 `{}`。读取时只补回修订号不同的范围，页面和提示词目录沿用初次读取的内容。

`GET /api/settings/reasoning?api_mode=...&model=...` 只读取普通 API 的本地思考规则，返回 `id/display_name`、`supported_reasoning_levels: [{effort, description}]` 和说明 `note`。它不联网，不修改设置或模型列表缓存；在 Gemini 原生预算档位中，`description` 包含对应的思考 tokens。设置页和输入框共用此接口，SIWC 使用账号模型目录。

`PATCH /api/settings/{scope}` 接受：

| 字段 | 必填 | 含义 |
|---|---|---|
| `expected_revision` | 是 | 从最新读取结果取得的该范围修订号 |
| `changes` | 是 | 相对于该范围的字段路径到新值的映射 |
| `edit_session` | 否 | 将修改关联到一个可撤回的设置编辑会话 |
| `known_revisions` | 否 | 客户端持有的 `story` 和 `shared` 修订号。提供时返回增量回执，省略时返回完整公开设置 |

增量回执使用写入后实际生效的值。例如单独切换发送快捷键后，`changes` 可为 `{"shared":{"send_shortcut":"enter"}}`。客户端按字段路径合并到发起请求时的已保存设置，并更新两个范围的修订号。服务端会附上连带变化的模型能力等字段。若客户端错过另一范围的修改，将收到该范围的全部公开字段。数组增删或对象形状改变时按整个字段替换。常用偏好列表只在末尾新增一项时，按新项下标返回。密钥只以公开状态表示。写入范围仍单独检查 `expected_revision`。

例如，读取到 `revisions.story` 为 3 后，调整剧情模型输出预算：

```http
PATCH /api/settings/story
Content-Type: application/json

{
  "expected_revision": 3,
  "changes": {"model.reply_tokens": 4096}
}
```

- 下一次修改使用成功响应中的修订号。上例省略了 `known_revisions`，会收到完整的公开设置文档。
- 自定义缓存字段和请求参数保留 JSON 值的类型。将数字 `1` 改成布尔值 `true` 会更新修订号，增量回执返回布尔值。
- 字段路径使用点分形式，如 `model.reply_tokens`。提供商引用、预算关联和字段类型整体校验后写入。
- 整体更新 `shared.providers` 时应带上其余提供商。已有提供商的 `api_key` 留空或省略表示保留密钥。按字段路径更新也遵循相同规则。连接创建后不能更换 `auth_mode`，也不能单独修改 `id`。
- `capability` 与 `capability_key` 由连接检查维护，不能通过 PATCH 写入。更换模型、接入或凭据时清除关联的检查结果。保存检查结果前，服务端核对实际连接，SIWC 还会核对本次授权。

常用偏好保存在 `shared.preference_presets`，默认为空数组。每项包含唯一的 `id`、`name`（最多 80 个字符）和 `content`，三者都不能只含空白，偏好原文保留换行和空格。通过 `PATCH /api/settings/shared` 整体更新列表；设置页标识为 `shared.preference_presets`，支持修订检查和页级撤回。常用偏好只是可复用内容，不会自动关联或更新会话的 `turn_preference`。

会话内“保存为常用偏好”使用 `POST /api/settings/preference-presets`，请求包含单个 `preset` 和可选的 `known_revisions`。服务端在同一事务内比较去除首尾空白的内容，已存在时返回原项，否则按原文追加到最新列表。响应包含 `id`、`name`、`created` 和对应的 `settings` 回执。两个窗口同时保存不同条目时会保留两项，重试相同内容时沿用原项及修订号。

## 单项设置字段

**主提示词选项**。剧情模型的 `system_prompt`、 `shared.advisor.system_prompt` 和 `shared.card_author_config.system_prompt` 使用同一种结构。每项包含 `active`（整数 1～4，初始 1）及四个按编号排列的 `options`。每个选项保存 `text` 和 `name` 字符串，空名称显示编号。可通过相对路径 `system_prompt.options.1.text` 或 `system_prompt.options.1.name` 单独更新第二项，索引从 0 开始。通过 `system_prompt.active` 切换生效项，运行时读取对应的完整文本，包含显式空白。提示词目录中这三项的 `choices` 为 `true`，`default` 给出第一项的内置文本。

**`story.tools.parallel_tool_calls`** 对应「工具与记忆」中的「单次允许多个工具调用」，只控制剧情模型。默认 `true`，仅接受布尔值。关闭时向 `PATCH /api/settings/story` 提交 `"changes":{"tools.parallel_tool_calls":false}` 和当前修订号。

**`shared.model_request_mode`**：`auto`（默认，保持各调用方原有方式）、`stream`（普通 API 统一流式）或 `non_stream`（普通 API 统一非流式）。通过 `PATCH /api/settings/shared` 写入，如 `{"model_request_mode":"stream"}`；属于 `shared.web` 页面（“联网与代理”），支持该页撤回。配置进入每次操作的运行时快照，覆盖各角色的模型生成请求。OpenAI 官方渠道始终流式；独立的 compact、向量、目录和缓存管理端点使用各自的请求方式。

**`shared.debug_failed_requests`**：严格布尔值，默认 `false`，属于 `shared.misc` 页，支持自动保存、页面撤回和个人设置导入导出，从下一次操作生效。开启后保留失败的模型生成请求的原始 HTTP 证据，成功请求不落盘。

- `GET /api/debug/failed-requests?offset=0` 按时间倒序分页返回 HTTP 信息（每页最多 100 条）和记录总数。`offset` 是从 0 开始的记录偏移条数，默认 0，无固定上界，越过末尾返回空列表。
- `GET /api/debug/failed-requests/{UUID}` 下载对应 ZIP，不提供任意路径访问。
- `DELETE /api/debug/failed-requests` 清除允许删除的记录，返回删除数 `removed` 和受保护数 `protected`。列表和清理只处理请求日志目录中按程序编号命名的文件。
- 记录格式、正文限额、脱敏和清理规则见[杂项设置](../guides/settings.md#杂项)。

**`shared.debug_story_prefix`**：严格布尔值，默认 `false`，属于 `shared.misc` 页，支持自动保存、页面撤回和个人设置导入导出，从下一次剧情运行生效。只在运行时内存中保留最近两次 SDK 序列化后的生成请求正文，比较结果通过 `story_prefix_debug` 回合事件返回，不包含参数原文：

- `payload.message` 用于界面通知。消息参数（`messages`／`input`／`contents`）一致或数组正常追加时显示“公共前缀与首个差异未错位”，否则显示“公共前缀或首个差异发生错位”；其他参数只显示“一致”或“不一致”。
- `payload.parameters` 按实际的顶层 JSON 参数分别返回 `parameter`、`previous_bytes`、`current_bytes`、`status`；两侧都存在的参数另返回 `common_prefix_bytes` 和 `first_difference_byte`（从 0 开始，完全相同时为 `null`）。`status` 为 `identical`、`array_extended`、`changed`、`added` 或 `removed`；不存在的一侧字节数为 `null`。
- 首次请求只通知已建立基线，参数结果为空。比较边界与暂存清理见[杂项设置](../guides/settings.md#杂项)。

**`shared.advisor`**：参谋 agent 配置。`model` 与 `official_model` 分别引用同渠道的供应商；`system_prompt` 进入共享提示词目录，支持显式保存。故事级覆盖、默认范围、工具与接口见[参谋 agent 设计](../design/advisor.md)。

**`shared.unicode_story_enabled`** 是「杂项」页的局部 Unicode 码点传输总开关，接受严格布尔值，默认 `false`。`PUT /api/sessions/{sid}/story/tools` 接收可选布尔 `unicode_story`，省略时保留当前对话值，与工具设置共用 `expected_revision` 及会话互斥检查。新回合在两个值均为 `true` 时采用局部码点格式，失败续接沿用原回合的格式。 [设置指南](../guides/settings.md#unicode-码点传输)

**`shared.openai_text_tools`** 位于 `shared.misc` 页面，接受严格布尔值，默认 `false`。使用[原生文本工具](model-api.md#原生文本工具)时，`GET /api/sessions/{sid}/story/tools` 的相应项返回 `type: "custom"` 和 `format`，省去函数的 `parameters`。直接交付使用 `write_story` 替换 `begin_story`，正文入口始终由协议控制。上下文预览的 `tools` 按实际顺序列出声明。

`roll_dice` 的 `controlled_by` 为 `calculate`。保存会话工具设置时，只在 `disabled_tools` 中增删 `calculate`，同时控制程序运算和骰式检定。单独禁用 `roll_dice` 会返回参数错误。

**`shared.kemini`** 位于 `shared.misc` 页面，提供 `enabled` 和 `normal_disclaimer_enabled` 两个开关（默认都关闭）与十项可编辑文本。保存、修订检查和撤回沿用共享设置。

- `enabled` 只允许创建并继续 Kemini 实验对话，本身不改变任何对话。为 `false` 时，`POST /api/sessions` 拒绝 `kemini: true`，已有 Kemini 实验对话的生成回合也被拒绝。
- 免责声明只在 Kemini 实验对话中、且 `normal_disclaimer_enabled` 为 `true` 时生效。主开关关闭时保留其保存值，界面置灰。
- `thinking_prompt` 和 `disclaimer_text` 保存完整提示及其格式要求，Runtime 不另加包装。默认值来自原预设的对应条目，去掉了 SillyTavern 宏；独立边界标签仍用 Markdown 分隔，Interleaving 三段式示例和自检原文完整保留在同一条 `kemini_control` 消息中；CLEAR 和末尾输出提示只引用名称，不放孤立的开标签。
- `roleplay_prompt` 位于助手确认之前，`content_prompt` 位于自检之后，`output_prompt` 位于传输指令之后，均可显式保存。请求只读取已保存的文本。

## 会话字段与事件

`PUT /api/sessions/{sid}/options` 接受 `expected_revision` 及需修改的会话字段，省略的字段保持原值。`update_variables` 是对话级布尔偏好，默认 `false`，在输入框勾选时立即保存，分支和个人数据包保留；回合请求仍显式传入当轮的 `update_variables`。

`POST /api/sessions` 和 `POST /api/sessions/{sid}/turns` 收到未定义的字段时返回 422。常用操作如下。

| 操作 | 请求与返回 |
|---|---|
| `PUT /api/sessions/{sid}/story/ending` | 必填 `expected_revision` 和 `action`。进入 `enter` 和保存期待 `wishes` 时传完整 `wishes`（默认空，最多 16000 字）与 `extended`（提高额度，默认 false）。另有 `dismiss` 暂不落幕、`return` 放弃草稿、`leave` 退出尾声、`seal` 永久封笔。返回新 `revision` |
| `POST /api/sessions/{sid}/turns` | `write_ending` 默认 false。true 时须处于尾声，使用 send、空正文，`ooc` 可传答复或修改意见，不允许授权改变量或设定。沿用回合幂等、取消、事件和续接。只提交尾声资料时 `committed` 带 `ending_only: true`，原消息节点不变 |
| `POST /api/turns/{tid}/review` | `accept` 必须是 JSON 布尔值。`true` 提交整轮，`false` 拒绝并终止该草稿。缺失、数字或字符串返回 422，保留待审核状态 |
| `PUT /api/cards/{cid}/permission` | `enabled` 必须是布尔值。建议带 `expected_revision`，过期返回 409。只修改书架卡，已有故事不受影响 |
| `PUT /api/sessions/{sid}/script-permission` | 必填 `enabled` 和 `expected_revision`，仅修改当前故事。`changes_only=true` 返回新修订号和权限 |
| `DELETE /api/personas/{pid}` | 查询参数 `expected_version` 可选。界面传入确认删除时的版本，版本过期返回 409。保留已有故事的身份快照 |
| `POST /api/sessions/{sid}/fork` | `message_id` 必须指向本故事的 AI 回复。传入 `expected_revision`，存在活跃调查时需 `confirm_novel=true`。`changes_only=true` 仅返回新故事的 `id` |
| `PUT /api/sessions/{sid}/cache-breakpoint` | `changes_only=true` 仅返回 `revision` 和断点的 `auto`、`message`、`follow`、`effective_id`、`reason` 五个 `cache_breakpoint_` 字段 |
| `PUT /api/sessions/{sid}/messages/{mid}/version` | 指定目标 `head` 与 `expected_revision`。仅允许切换最新回复的同轮版本 |
| `DELETE /api/sessions/{sid}/lore-injections/{anchor_id}/{entry_id}` | 请求体传 `expected_revision`。条目编号作为 URL 路径末段编码，可包含斜杠 |

以下会话写入支持可选的 `changes_only=true`。省略时仍返回完整会话。页面按原修订号合并更新，读回结果和当前进度不匹配时重新加载阅读视图。

| 相对 `/api/sessions/{sid}` 的接口 | 精简响应 |
|---|---|
| `PUT /story/tools` | 会话 ID、新修订号、实际禁用项及本次修改的结果字段设置和传输开关 |
| `PUT /story/plot`、`POST /story/new-context` | 会话 ID、新修订号。规划返回开关及本次写入的 `plot`，换窗返回 `window` 和生效的缓存断点及原因。这两个字段在会话中分别归属 `snapshot.story.plot` 和 `snapshot.story.window` |
| `PUT /compact-auto` | 新修订号和 `compact_auto` |
| `PUT /channel-origin`、`PUT /model`、`PUT /media`、媒体参考图的新增与编辑接口 | 会话 ID、修订号、渠道与模型、上下文方式、工具选项、调查开关、媒体序号和生效的媒体配置。选择剧情模型不增加剧情修订号 |

回合结束后，`GET /api/sessions/{sid}?reader=true` 可附带已显示的 `after_message` 和 `base_revision`。修订号和末条消息都不变，或恰好追加了一次完整交流时，响应带 `messages_after`，`messages` 只包含该位置之后的消息，沿用原分支的楼层编号。没有 `messages_after` 时应整体替换列表。脚本已授权、修订号跳变、分支不匹配或重生成时返回完整阅读列表。

切换版本和移除注入时，查询参数 `reader=true` 返回与 `GET /api/sessions/{sid}?reader=true` 相同的[阅读数据](../design/story.md)。顶层 `snapshot` 保留完整当前状态，单条历史消息仅带展示所需字段。省略这些可选查询参数时沿用完整响应。

会话的 `kemini` 是创建时固定的布尔值（`POST /api/sessions` 的可选字段，默认 `false`），只允许 `channel_origin` 为 `standard`。会话更新接口不能修改它；分支与数据包原样继承，导入时按同样约束校验。剧情消息的 `auxiliary` 为 `{kind: thinking|disclaimer|extra, text: string}[]`，旧消息为空列表；`kemini_auxiliary` SSE 事件的 `items` 替换当前响应的辅助记录，沿用事件序号去重。

分步交付时，剧情模型单独调用 `begin_story({})` 成功后，下一次写作响应的明文通过 `text` 事件追加到未提交的预览。Responses 只流式预览已标明 `final_answer` 的消息，整次响应未标明阶段时等收齐后接收。直接交付时，仅 `write_story` 的明文输入分片进入同一预览。过程备注和其他参数均不显示为正文。码点传输须完整解码，Kemini 预览会分离辅助内容。

每段首个非空白片段连同前导空白立即写入。后续分片按约 50 毫秒或累计 256 个分片合并为一个 `text` 事件，正常结束时写完余下内容。事件边界与接口分片可以不同。中断或取消会丢弃尚未发布的尾部。

`text_reset` 以 `payload.text` 替换预览，用于撤回被拒绝的片段、按完整结果校正，或显示脚本处理后的正文。已接收的正文在后续工具请求期间保留。客户端必须按事件序号去重，完整重放时从空文本开始。正文草稿与对应事件原子写入，正式剧情仍经全部校验后提交。

`PUT /api/sessions/{sid}/opening` 接受 `text` 与 `expected_revision`，只允许用于未锁定、且当前只有开场的对话。隔离初始化成功后复核修订号与锁定状态，原子保存原文、model、display 和快照，并增加修订号。`GET /api/sessions/{sid}` 的 `opening_editable` 表示当前是否可编辑。锁定规则见 [schema 14](#数据库-schema-变更)。

## SIWC 账号接口

提供商的 `auth_mode` 可取 `api_key`（默认，普通 API）、`openai_api_key`（官方 API）或 `chatgpt_subscription`（SIWC）。SIWC 通过可空的 `chatgpt_account_id` 引用本机账号。设置迁移可携带引用，不携带账号元数据、Client ID、host ID 或令牌。目标设备没有对应注册记录时需重新连接。

以下接口受本地访问／跨来源边界保护。账号操作立即生效，不属于设置修订或撤回。

| 接口 | 作用 |
|---|---|
| `GET /api/auth/chatgpt/accounts` | 返回账号 `id/label/email/status/plan_enabled/generation`、首次用量提示状态和管理用量链接 |
| `POST /api/auth/chatgpt/login` | 接收 `provider_id`、可空 `account_id` 和 `enable_plan`；后端打开系统浏览器，返回事务摘要 |
| `GET /api/auth/chatgpt/login` | 当前事务摘要，或 `status=idle` |
| `GET /api/auth/chatgpt/login/{id}` | 查询 `pending/exchanging/completed/cancelled/expired/failed`、账号引用及安全错误信息 |
| `DELETE /api/auth/chatgpt/login/{id}` | 取消待完成的登录 |
| `POST /api/auth/chatgpt/accounts/{id}/logout` | 可传 `provider_id` 选择代理选项；停止请求、清除本地令牌，返回 `revocation_confirmed` |
| `DELETE /api/auth/chatgpt/accounts/{id}` | 退出并删除未被提供商引用的注册；被引用时拒绝删除 |
| `POST /api/auth/chatgpt/welcome` | 保存首次 SIWC 用量说明的确认状态 |

API 不返回授权 URL、state、nonce、PKCE verifier 或令牌。OAuth 回调由独立的 `127.0.0.1` 临时监听器处理，路径固定为 `/auth/callback`。`generation` 是授权会话的非秘密版本号，仅用于账号切换后刷新客户端缓存。

模型列表接口保持 `models: string[]`，SIWC 额外返回 `model_details`：每项包含 `id/display_name`，目录提供能力时还包含 `supported_reasoning_levels: [{effort, description}]`、`default_reasoning_level` 和 `unavailable_reasoning_levels: [{effort, reason}]`。支持的档位是账号目录与当前 SIWC 接口契约的交集，保持目录顺序。

可操作的 SIWC 错误响应包含 `detail/code/upstream_status/request_id/usage_url`。程序不会从额度错误推算套餐重置时间，也不会回退到其他计费凭据。

## 世界书库与挂载

世界书库保存独立世界书。`book` 原样保存 ST World Info 或 V2 `character_book` 的 JSON 对象（`entries` 为数组或对象），校验规则与嵌入角色卡时相同。行为说明见[世界书库指南](../guides/worldbooks.md)。

| 接口 | 请求与响应 |
|---|---|
| `GET /api/worldbooks` | 摘要数组：`id`、`name`、`revision`、`created`、`entries`（条目数） |
| `POST /api/worldbooks` | `{name, book}`，新建或导入，返回完整记录 |
| `POST /api/worldbooks/prepare-import` | multipart `file`，返回经校验和用途转换的世界书 JSON，供编辑器加入草稿 |
| `POST /api/cards/{cid}/lorebook` | multipart `file`，把世界书条目追加到书架角色卡。与上一个接口一样，文件上限为 32 MiB，超限拒绝整个文件 |
| `GET /api/worldbooks/{id}` | 完整记录，含 `book` |
| `PUT /api/worldbooks/{id}` | `{name, book, expected_revision}`；修订号不一致返回 409 |
| `DELETE /api/worldbooks/{id}` | 删除书库记录；已挂载的对话保留各自副本 |
| `GET /api/worldbooks/{id}/export` | JSON 附件，条目旗标按角色卡导出的规范名写入 `extensions` |
| `GET /api/cards/{cid}/defaults` | `{persona_id, worldbook_ids, version}`，未设置时 `version` 为 0。新故事向导使用 `setup=true` 同时取得 `settings`，带两个设置修订号时只返回对应设置增量 |
| `PUT /api/cards/{cid}/defaults` | `{persona_id, worldbook_ids, expected_version}`；只影响新建对话的预选项 |
| `PUT /api/sessions/{sid}/worldbooks` | `{worldbook_ids, reload, expected_revision, operation_id}`；按顺序设定挂载，`reload` 只能包含仍挂载的书 |
| `PUT /api/sessions/{sid}/lorebook` | `{document, expected_revision, operation_id}`，只取提交文档的 `character_book` |
| `GET /api/sessions/{sid}/card-sync` | 返回书架卡的名称、ID、修订号和可选差异项 |
| `POST /api/sessions/{sid}/card-sync` | `{keys, card_revision, expected_revision, operation_id}`，按所选差异项同步。书架版本不符返回 409 |

以上三种对话设定写入默认返回完整会话，加 `?reader=true` 时返回阅读视图。编辑只需读取当前回复及其快照。当前进度没有开场白或角色回复时，不能创建设定版本。

`POST /api/sessions` 可选 `worldbook_ids`（按挂载顺序，不可重复）。挂载把书库条目复制进对话级角色卡的 `character_book`，每个副本获得新的条目 ID；`card_data` 保持书架副本。剧情快照的可选字段 `worldbooks` 记录 `[{id, name, revision, entries}]`：书库 ID、挂载时的名称与修订号，以及该书在本对话中的条目 ID；缺少该字段表示没有挂载。这份记录不在卡片文档里，因此不会进入模型输入。

- 调整挂载与手工编辑对话世界书一样，作为一轮设定修改提交：对话须空闲，审核策略下进入审核，生成最新回复的新版本；切换版本时恢复对应的挂载。
- 卸载和重新载入会移除该书在对话中的全部副本，包括对话中对它们做的修改。
- 书架卡同步不比较挂载条目，全量覆盖后保留它们。
- 角色卡默认项保存在 `card_defaults` 与 `card_default_worldbooks` 中，不写入角色卡文件。删除角色卡、用户角色或世界书时由外键一并解除，复制角色卡时一并复制。

## 个人数据包

导入导出位于全局设置页面 `shared.storage`（“数据与存储”），不走普通字段写入；该页的撤回只作用于存储限额字段。

| 接口 | 请求与响应 |
|---|---|
| `GET /api/data-transfer` | 返回可导出的用户角色、世界书、角色卡（含 `defaults`）和对话简表 |
| `POST /api/data-transfer/export` | 布尔字段 `settings`、`include_api_keys`、`include_novel_files` 分别默认 `true`、`false`、`true`。`personas`、`worldbooks`、`cards`、`sessions` 是 ID 数组，`browser_preferences` 是阅读偏好对象。响应为 ZIP 附件 |
| `POST /api/data-transfer/preview` | multipart `file`；返回类别和条目预览、`sha256`、`settings_revisions` |
| `POST /api/data-transfer/import` | multipart `file` 与 JSON 字符串 `options`；包含预览的 `sha256`、`restore_settings`，恢复设置时还需 `settings_revisions` |

导入响应包含新 ID 数组 `personas`、`worldbooks`、`cards`、`sessions`，以及 `settings_restored`、`browser_preferences`。客户端收到后重新读取资源列表；恢复了设置时重新建立设置编辑会话，并应用返回的浏览器偏好。

对话、角色卡和世界书按各自的原列表顺序导出。导入后的新条目保留数据包中的相对顺序，导入响应中的对应 ID 数组也按此顺序返回。

角色卡的 `defaults`（`persona_id`、`worldbook_ids`）只保留同包中的用户角色和世界书，导入时改用新 ID。对话中已经挂载的副本始终保留。原书在包内时挂载记录指向新导入的书，未随包时保留原书名和来源 ID。只有目标书库中存在相同来源 ID，才能重新载入该书。

ZIP 只包含 `dataset.json` 和 `blobs/<sha256>`。清单格式为 `terrarium-tavern-personal-data`。导入支持从版本 1 到[当前导出版本](#当前格式与旧剧情)的所有格式。旧版程序拒绝读取新版包。

| 版本 | 新增 |
|---|---|
| 1–3 | 视为没有世界书库；旧剧情的兼容限制见[数据库与设置迁移](#数据库与设置迁移) |
| 4 | 独立世界书库、角色卡默认项和故事挂载记录 |
| 5 | 普通正文响应及原生结束轨迹 |
| 6 | 开场白的永久锁定状态 |
| 7 | 参考文件与调查记录 |
| 8 | 调查者自动销毁选项 |
| 9 | 正文分段边界 |
| 10 | 校验交互图形 |
| 11 | 用户消息的独立场外发言，导入时核对非空场外发言与模型消息中的原文一致 |
| 12–14 | 主提示词选项、正文码点交付选项及新版剧情记录 |
| 15 | 使用 `story` 保存剧情快照和消息适配，工具轨迹使用 `story_trace` |
| 16 | 角色卡、世界书和剧情快照使用 `extensions.terrarium.purpose` 表示条目用途 |
| 17 | 对话媒体资源、任务和消息引用 |
| 18 | 资料调查者的联网配置和无文件调查记录 |
| 19 | 动态世界书召回时冻结的预览与余文 |
| 20 | 批量展开世界书时每项对应的原注入锚点，导入时随分支消息重映射 |
| 21 | 按配音、生图协议保存媒体设置和任务的原生请求参数 |
| 22 | 会话保存媒体配置来源，全局设置包含 `story.media` |
| 23 | 配音和生图各自保存来源，角色声线按剧情模型与配音模型组合保存 |
| 24 | 已提交的世界书入选记录和原剧情锚点 |
| 25 | Gemini 3.8 和 OpenAI Realtime 的默认音色、角色绑定与配音任务可携带云端音色 ID |
| 26 | Chat Completions 生图配置和任务 |
| 27 | 参谋 agent 按渠道保存默认模型来源，移除近期剧情轮数。旧包导入时同步移除该选项 |
| 28 | 支持开写后的原文交付和段号。旧工具调用、原始正文与结果保留，生成请求时再转换 |
| 29 | 各对话的 `documents` 数组按使用顺序保存冻结角色文档。消息快照的 `content.document` 引用该数组，从 1 开始。导入拒绝无效编号和未使用的版本。旧包仍按内嵌文档读取 |
| 30 | 保存尾声资料、结局草稿和封笔时间。预览和导入时仍按版本 29 的编号规则还原冻结角色文档，包括对话中挂载的世界书副本 |

- 上传最多 256 MiB，解压最多 512 MiB，清单最多 64 MiB、文件最多 20000 个。导出时按 UTF-8 编码后的实际字节数逐项计入清单，超出上限即停止，用户可分批选择。
- 导入时先核对文件与预览的 `sha256`，再校验资源哈希、记录类型和分支图。一次数据库事务创建新身份，只改写运行时持有的引用。即使变量键、正文或工具原文恰好等于旧 ID，原值也保留。导入失败时回滚数据库写入。若磁盘故障已使数据库自动回滚，可能留下未被引用的文件。
- 运行中的所选对话不能导出；恢复设置时还校验全局修订号，并拒绝覆盖运行中的任务。
- 导出 API Key 默认关闭。从不含密钥的包恢复设置时，只有提供商地址、标识和连接方式都相同才沿用本地密钥。Exa 和 Tavily 沿用当前密钥。恢复后清空模型能力检查结果。
- 对话包保留会话自己的角色资源和上下文轨迹。普通和 Kemini 对话均可导入多段回复，分段边界须与原文、显示文本和接收段号一致。整篇改写清空边界时，保留原交付记录。用户输入不能携带分段边界。
- 数据包排除可重建的索引、模型权重、未提交回合以及制卡 agent 对话或草稿。完整目录迁移使用 CLI 完整备份。

## 消息适配

模型配置的 `message_adapter` 字典整体写入，如 `model.message_adapter`。结构为 `{"version":1,"mappings":{"chat_completions":{"handoff":{"role":"user","wrap":false}}}}`，省略的类型使用程序默认值；只能覆盖类型目录中 `configurable=true` 的项。

`GET /api/message-adapter/types?lane=story` 返回该调用链的类型目录、标签和四种协议的默认规则；`lane` 也可为 `card_author` 或 `advisor`。

「资料调查」页只展示 `novel_research`（资料调查消息）和 `novel_status`（运行状态）。它们发给剧情模型，`gemini` 默认用 `user`，其他协议默认用 `system`。这里和「模型与生成」编辑同一份渠道设置。

- 普通 API 对应 `story.model.message_adapter`，官方渠道对应 `story.official_model.message_adapter`。官方剧情模型尚未配置时，新故事使用协议默认映射。
- 「撤回本页修改」同时撤回 `novel_research` 和两个渠道的消息适配。若本次打开设置后才创建官方配置，撤回保留该模型，适配恢复为打开设置时普通渠道的映射副本。

对话配置使用 `GET/PUT /api/sessions/{sid}/message-adapter`，制卡使用 `GET/PUT /api/card-author/conversations/{wid}/message-adapter`。GET 返回 `revision`、按调用链组织的 `config` 和 `lanes` 类型目录。PUT 提交 `{"expected_adapter_revision":0,"config":{...}}`，成功返回完整新值。这个修订号独立于剧情／草稿修订号，运行中也可保存；下一次模型调用读取新值，同一次调用的重试保持原快照。

新建故事按所选渠道复制默认映射，制卡 agent 使用 `shared.card_author.message_adapter`。已有对话保留各自副本，分支复制父对话的当前设置。`lanes[].api_mode` 按该对话选择的提供商返回，官方渠道固定 `responses`。副本保存在 `message_adapter_configs`，随对话删除和备份。

## 页级撤回

1. `POST /api/settings/edit-sessions` 返回 `id` 和当前 `settings`，服务器同时保存基线快照。请求体携带 `known_revisions` 时，`settings` 为相对这两个修订号的回执。
2. 后续 PATCH 携带这个 `edit_session`，服务器记录该编辑会话最近写入的值。
3. `POST /api/settings/edit-sessions/{id}/undo` 接受页面标识和该页面所属范围的修订号，例如：

   ```json
   {"page": "story.model", "expected_revision": 4}
   ```

   撤回也可传入 `known_revisions` 取得增量回执。

4. `DELETE /api/settings/edit-sessions/{id}` 释放快照。

页面标识取自 `pages[].id`。撤回把该页字段恢复为打开编辑会话时的值，包括服务器保存的密钥（密钥不进入响应）。服务器还会比较当前值与本编辑会话最近写入的值，防止撤回覆盖其他窗口的修改。

快照保存在服务端内存中，闲置两小时过期，服务重启后失效。撤回只处理设置值，不回滚已经执行的生成、下载、预热或清理任务。

## 错误处理

| 状态 | 典型原因 | 客户端处理 |
|---|---|---|
| 400 | 未知字段、非法关联、试图写入能力检查字段 | 保留草稿并显示校验信息 |
| 404 | 请求的记录不存在（服务端显式抛出 `NotFound`） | 显示 `detail` 原文并刷新列表 |
| 409 | 修订冲突、编辑会话过期、撤回会覆盖外部修改 | 重新读取设置或重新打开编辑会话 |
| 422 | 请求体或路径参数不符合接口类型 | 修正请求结构 |
| 500 | 程序缺陷，包括未声明的字典缺键 | 报告问题（不会伪装成 404） |

错误信息不回显提交的密钥。冲突后须先取得新版本再重试，不能直接替换 `expected_revision` 覆盖他人的修改。

## 会话媒体接口

`story.media` 保存全局配音、生图参数及每轮额度，通过游玩设置的修订号、局部更新和页面撤销接口编辑。`GET /api/media/protocols` 可在没有故事时读取协议预设与声音目录。全局 `speech` 与 `image` 各含 `active_channel`、`standard`、`chatgpt` 和其他提供商的 `remembered` 配置。每轮额度单独保存在对应用途下。媒体编辑器通过 `POST /api/settings/models?media=true` 更新当前提供商的模型目录，`api_path` 留空时请求 `/models`。`POST /api/media/preview` 接受 `kind`、`channel`、当前编辑的 `profile`，以及配音的 `text` 和 `voice` 或生图的 `prompt`。成功返回媒体字节，预览使用所选渠道的额度，只在当前面板临时展示。下表路径位于 `/api/sessions/{sid}/media`。任务冻结生成参数，凭据仅从已选提供商连接读取。

`gemini_speech.prompt_prefixes` 和 `cloud_voice_prefixes` 分别标识旧版预设型号与已知支持项目音色的型号。对其他模型名，显式选择 `instruction_format: prompt` 时使用旧版预设音色。编辑或启用配音配置时会校验音色，旧设置和历史任务可按原值读取。修正角色绑定或默认音色后，可用「按当前设置重新生成」重做旧片段。

| 方法与后缀 | 用途 |
|---|---|
| `GET /` | 返回生效配置 `config`、原始 `selection`、`selection_token`、当前 `story_model`、来源 `source`（global / story / mixed）、全局参数 `defaults`、修订号、无密钥的连接信息、协议与声音目录及参考图库。完整会话接口的 `media_source` 和 `media_config` 使用同一口径。`?library=false` 仅读取设置。 |
| `PUT /` | `{expected_revision, expected_selection, config}` 保存本故事媒体设置。`expected_selection` 取读取时的 `selection_token`，可检测期间新增的角色绑定。每项服务含授权 `enabled` 及 `custom`，其值为空时跟随全局。`view_images` 和按剧情模型及配音模型区分的 `voice_tables` 属于故事。运行中剧情和上下文整理期间拒绝修改。关闭功能取消待发任务并尝试停止运行请求。 |
| `POST /jobs` | `{message_ids}` 查询最多100条回复的媒体任务及产物元信息，不读取媒体字节。 |
| `POST /jobs/{jid}/retry` | `{operation_id}` 使用原参数重试失败／中断／取消任务；操作编号1–100字符，同一操作重复提交返回同一结果。 |
| `POST /jobs/{jid}/regenerate` | `{operation_id}` 使用当前设置新建重做任务，保留原产物；同样按操作编号去重。 |
| `POST /jobs/{jid}/cancel` | 停止本地任务；不承诺撤销服务端费用。 |
| `GET /events` | SSE 发送带序号的状态更新；重连先刷新数据库权威状态。 |
| `GET /assets/{aid}` | 返回本故事的媒体文件，支持浏览器音频范围请求。 |
| `POST /references` | multipart 的 `file/expected_revision/name/description`，导入最多32 MiB的PNG、JPEG或静态WebP图片并授权为常驻参考。 |
| `POST /card-reference` | `{expected_revision,key,name,description,selected}` 从当前会话卡片选择图片，不接受任意路径或远程URL。 |
| `PUT /references/{aid}` | `{expected_revision,name,description,selected}` 修改图片说明和常驻选择；此前已查看的历史图片仍保留。 |

配音文本不做正文匹配、来源或逐字校验。任务有独立的 `queued/running/completed/failed/interrupted/cancelled` 状态；默认最多两个外部任务并行，单任务超时默认900秒，可设置5–3600秒。未知远端结果不会自动重发。图片目录中已给出的编号和真正看图的引用均随历史保留，分支不会把同一编号重新用于另一张图。操作见[剧情中的播放与重试](../guides/story.md#角色配音与剧情插图)和[配音与生图设置](../guides/media.md)。

## 数据库与设置迁移

### 当前格式与旧剧情

| 格式 | 当前版本 |
|---|---|
| 数据库 schema | **52** |
| 设置文档 | **30** |
| 剧情快照 `story.version` | **5**（可选尾声资料，兼容版本 4） |
| 个人数据包 | **30** |
| 剧情回合续接进度 | **15** |
| 剧情上下文账本 | **13** |

整轮重试从 schema 9 开始。缺少可恢复回合结构的旧数据库会在写入前给出处理说明。对可升级的数据库，程序先备份，再迁移已有的分支、回合及快照。旧数据包预览会列出格式过旧的故事和同包可导入的资料。快照版本 1 的自由文本 handoff 与版本 2 的开发数据需要用对应旧版读取。

### 升级流程

存储层接受 schema 1 至当前版本，先只读核对版本与设置。数据库需要升级、设置需要迁移或会话表缺少新增列时，在任何写入前生成 `before-upgrade-schema<旧版本>-settings<旧版本>-*.sqlite3` 备份。剧情迁移和格式版本写入在同一事务中完成。其他数据库版本在写入前报错。

旧程序不能直接打开已升级的数据库，回退应使用迁移前的备份。重复迁移不覆盖已迁移的配置。设置导入接受旧版本并使用相同的迁移规则。升级操作与恢复步骤见[安装与维护](../guides/maintenance.md#备份升级与回退)。

### 数据库 schema 变更

下文以当前字段名说明各版本的数据变化。

- **4**：初始化参谋 agent 数据表。
- **5**：添加 `sessions.update_variables` 等新增列。该偏好不从历史回合推断。
- **6**：把 `card_editor_conversations/progress/messages/traces` 原地改名为 `card_author_*`，并把消息适配设置与已发送缓存断点中的 `card_editor` 通道改为 `card_author`；对话身份与内容不变。
- **7**（设置 version 4）：引入按提供商保存的连接记录。
- **8**（设置 version 5）：添加消息的独立辅助记录、会话的 `kemini` 标记（已有对话为普通对话）和默认关闭的实验设置。原有提供商连接和故事正文不变。
- **9**：整轮重试格式，见上文。
- **10**：新增 `worldbooks`、`card_defaults`、`card_default_worldbooks` 三张表和剧情快照的可选字段 `worldbooks`（见[世界书库与挂载](#世界书库与挂载)）。schema 9 的剧情对话照常升级；已有快照缺少该字段即视为没有挂载，无需改写。
- **11**：制卡对话的草稿项（`card_author_conversations.payload.cards[]`）新增可选字段 `worldbook`：存在时该项是书库中一本书的草稿，文档为 `{name, character_book}`，`card` 为空，`base_revision` 是库书修订号；缺少该字段的项仍是角色卡草稿，无需改写。引用与保存接口见[制卡 agent 工具与接口](card-author-tools.md#http-接口)。
- **13**：`story_progress.payload` 升为 version 3，保存稳定的 `output_id`、`story`（content 与 auxiliary）、原生 `model_completed` 状态和显式续接原因。version 2 的 `roleplay`／`finish_requested` 和未标版本的旧进度（version 1）读取时适配，保留正文身份、成功工具和脚本副作用；尚未执行的旧交付／收尾只在迁移续接时处理。旧原始轨迹保留供审计，模型回放改为普通正文和业务工具；未知版本拒绝读取。剧情快照仍为 version 4，消息适配的既有键保留。个人数据包同步升为 version 5，以免旧程序误读新轨迹。
- **14**：增加 `sessions.opening_locked`。新对话的首次生成、咨询或上下文整理任务被接收时，在同一事务中永久锁定开场白，失败或取消不回退；手工设定和卡片本地交互不锁定。旧会话默认锁定，分支继承原状态；个人数据包 version 6 保留该字段，旧包导入时锁定。编辑接口见[会话字段与事件](#会话字段与事件)。
- **15、16**：schema 15 引入的 `context_token_samples` 在 16 改为保存最新请求观测：按所属会话／工作区与用途隔离，保存来源、内容指纹、真实输入、输出、思考及接口返回的可选分项，不复制提示词正文。旧校准样本在备份后失效，旧待续任务中按估值强制换窗的标记同步失效，正文草稿和已完成工具保留，等待新请求。剧情和已有的逐次用量不变，不从日志补造关联。详细日志清理保留观测，删除所属会话／工作区时一并删除；取消和审核拒绝不抹去已发生的用量；被改写的请求快照不能驱动当前剧情窗口。字段见 [Token 计数](../guides/token-counting.md#查看实测与完整预览)。
- **17**：新增参考文件绑定、调查者、独立进度、消息队列和详细记录表。全文副本存于数据目录的 `blobs/novels/`。个人数据包 version 7 支持可选携带原著文件和暂停的调查进度。已有对话默认未开启。授权、分支、恢复与接口见[资料调查](../design/novel-research.md)。
- **18**：为每个原著调查者保存 `auto_destroy`，旧记录迁移为 `false`，保持手动生命周期。个人数据包 version 8 携带该配置，旧包缺少时按 `false` 导入。只有最终报告可靠送达后才按选项自动销毁；全局设置格式、工具总说明和剧情模型提示词不变。
- **19**：新增消息的 `story_segments` 与回合的 `draft_breaks`，保存剧情模型多段正文的原文、显示及流式预览边界，正文自身只含连接空行。边界使用 UTF-16 偏移，最多两处；个人数据包 version 9 导入时检查边界与正文一致，旧消息和旧包使用空数组。`story_progress` version 5 在 `story.breaks` 保存已接收段边界，段数由边界推导，v1–4 的旧进度正文视为一段。完整回复仍共用一条消息和同一个 H，剧情快照格式仍为 version 4。
- **20**：引入普通剧情模型的交互图形契约。成功的 `present_ui` 调用参数随原有工具轨迹保存，没有独立的可变副本。已有剧情对话的 `disabled_tools` 显式加入该工具（其他选择保留），新对话也默认关闭。个人数据包 version 10 校验成功图形的组件、动作和引用结构，旧包导入时默认关闭该能力。全局设置不变。
- **21**：消息新增 `ooc` 列，独立保存用户的场外发言。程序在故事模型文本后附加带 `<ooc>` 标签的场外原文，形成 `model`。已有消息和旧数据包的独立场外字段为空，正文中手写的标签按原样保留。个人数据包 version 11 携带该字段。导入时，非空场外发言必须属于用户消息，并与模型消息末尾的场外原文一致。
- **22** 参考文件新增参谋 agent 的独立授权与修订号，已有对话默认关闭。个人数据包仍可携带原著，导入后由用户开启参谋授权。
- **23**：制卡对话新增 `cache_follow` 列，保存本地断点的策略与跟进起点。已有对话默认固定前缀。
- **24** 为剧情对话增加默认关闭的 `unicode_story`，`story_progress` version 6 保存原回合的交付格式。个人数据包 version 13 保存对话开关和对应的工具轨迹，旧包缺省时关闭。
- **25** 将 `story_progress` 升为 version 7，以 `story_format` 记录本轮使用的 `plain`、`unicode_full` 或 `unicode_partial`。旧进度按原版本确定格式，已有正文和工具轨迹保留。
- **26** 移除无法转换到现有格式的旧故事及其附属记录，并保留升级前的备份。
- **27** 将剧情快照、恢复进度、工具轨迹、消息适配和回合事件转为当前字段名。已提交正文、用户变量、待审核草稿和已完成工具结果随迁移保留。
- **28** 将角色卡、世界书及其结构化副本的条目用途迁移至 `extensions.terrarium.purpose`。涵盖分支快照、回合草稿、续接进度与制卡撤销。个人数据包 version 16 使用同一格式。
- **29** 增加 `sessions.media_config/media_sequence`、`media_assets`、`media_jobs` 和手动操作幂等记录 `media_actions`。配音、生图及看图默认关闭，设置均可在会话中查看和修改。`story_progress` version 8 保存生成计划、新声线和待提供图片；兼容旧进度。个人数据包 version 17 携带媒体及引用，导入／分支复制不会自动重发付费任务。全局设置仍为 version 22。
- **30** 将原有文件调查的委派授权用作资料调查者总开关，并为分支和任务保存独立的联网权限与调查指引。允许无文件的联网任务。迁移保留任务、轨迹和消息队列，旧调查的联网权限关闭。个人数据包 version 18 携带这些配置及任务记录，导入后任务保持暂停。
- **31** 保存游玩当前段缓存统计和空闲计时。已有对话从升级后的实际请求起算，历史用量记录保留。整库备份携带当前统计，个人数据包导入的对话独立起算。
- **32** 保存游玩任务开始时的累计用量，供运行期间的预览读取。空白剧情进度保留初始窗口标识，首轮失败后重新打开或续接可继续累计。升级保留已有统计，个人数据包格式仍为 version 18。
- **33** 制卡消息保存发送时的编辑目标和显式流程，末次写入失败可记为待续。编辑上下文版本 5 增加文档定位记录。版本 6 在下次请求时重建旧窗口，停止注入环境快照，区分参考资料、额度和授权，保留旧草稿与未提交进度。旧任务没有 `persona_access` 时按关闭处理，若需继续保存用户角色，请补充要求并明确选择权限。已有消息不推测目标或流程。
- **34** 剧情动态世界书支持按编号展开。新的召回工具交流一次保存预览未展示的原文，按编号补读时还原召回当时的全文，随分支、个人数据包 version 19 及待续进度 version 9 保存。旧工具结果保留当时返回的全文。
- **35** 世界书全文读取记录按条目保存原注入锚点。手动移除后，模型上下文会跳过来自该次注入的全文。旧读取记录使用分支快照与主动召回次序定位来源。个人数据包 version 20 和回合续接进度 version 10 携带锚点信息。
- **36** 会话媒体设置、待提交计划和任务记录支持各渠道的声线与生成参数。旧 OpenAI 任务沿用原协议、声音、尺寸与 PNG 输出。个人数据包 version 21 和回合续接进度 version 11 携带新协议参数。
- **37** 新故事的媒体服务可跟随全局，授权和角色声线保存在故事中。旧故事及旧包继续使用各自的配置，已登记任务保留原参数。
- **38** 配音和生图分别保存来源。已有角色声线归入升级时的故事、剧情模型和配音模型组合，续接进度 version 12 记录配音计划所属剧情模型。
- **39** 修复 schema 38 中导入早期故事包时误写旧列默认值的记录。这些故事恢复为跟随全局，媒体授权保持关闭。续接进度 version 13 记录尚在补执行的旧配音批次，再次中断后可继续使用当时选定的音色。
- **40** 自动世界书的入选记录按回合保存，在提交事务中归属回复版本。升级从尚存的入选事件恢复，旧消息保留快照读取。个人数据包 version 24 携带已提交的入选记录和原剧情锚点。
- **41**（设置 version 28、个人数据包 version 27）移除参谋 agent 的近期剧情轮数，按渠道记录默认模型来源，保留明确选择的独立模型。待续咨询的冻结背景与逐步更新的进度分列保存。旧数据包导入时同步移除轮数。
- **42** 参谋 agent 在待续咨询中保留主动召回的冻结世界书和本次跨来源原图授权。升级时保留旧消息映射用于校验待续任务。已经过 schema 41 迁移的旧任务可从同一任务的升级前备份补回校验依据。
- **43** 参谋 agent 任务记录实际接收模型，保留旧待续任务原有的剧情范围与编号方式。已完成咨询的世界书全文读取记录保存来源锚点，升级时从当时的回复版本补回可定位的注入来源。
- **44** 参谋 agent 的 `offer_inputs` 在咨询记录和待续进度中支持含 `text`、`ooc` 的对象选项。旧字符串选项保留原文，按主内容读取。旧程序无法读取对象选项，由数据库版本检查阻止打开升级后的库。
- **45** 为 `story_trace` 普通正文回执记录 1–3 的段号，防止旧程序把后续段落当作第一段。续接进度 version 14 保存待写状态和待补齐的旧交付，账本 version 13 区分转换前后生成的响应。个人数据包 version 28 携带新轨迹。旧数据按读取时的协议转换，不批量重写已保存的工具或正文。
- **46** 将 `turns.preview` 中的上下文预览原样迁入 `turn_previews`，再移除旧列。流式追加只更新正文草稿、分段边界及事件。完整回合详情仍返回 `preview`，阅读视图省略该字段。日志清理和审核拒绝沿用原有保留规则。设置、剧情快照、续接进度和个人数据包格式不变。
- **47** 将待续咨询的冻结剧情从 `advisor_runs.frozen_story` 移至 `advisor_frozen_stories`，媒体事件序号从 `sessions.media_sequence` 移至 `media_sequences`。两者都随所属记录删除。会话接口和个人数据包仍使用原字段 `media_sequence`，分支和导入的故事继承原序号后各自递增。新索引支持按时间读取最近任务、检查互斥状态、定位回合输入、按回复顺序读取工具记录和按更新时间领取媒体任务。设置、剧情快照、续接进度和个人数据包版本不变。
- **48** 按会话将消息及变更记录中的冻结角色文档归入 `story_documents`。只有完全相同的文档复用版本，保留原字段顺序。快照在库内用会话内编号引用该版本，分支只复制选中进度所用的文档。参谋 agent 的新冻结剧情独立保存所需版本，旧咨询仍可续接。个人数据包升至 version 29。会话接口及模型读取仍还原原文，`story.version`、设置和回合续接进度格式不变。
- **49** 在剧情事件索引中计算可清理的字节数，存储预览和空闲清理可按回合汇总。增加游玩与制卡 agent 用量、回合变更、媒体操作和参考文件引用的索引。事件内容与序号、清理口径、设置和个人数据包格式不变。
- **50** 为制卡对话列表、附件信息、任务续接关系和撤销版本建立索引。读取工作区时按需提取任务信息，草稿、历史、待续进度和个人数据包格式不变。
- **51** 为书架和对话列表建立表达式索引，复用角色简介、变量标记和头像来源。资源表或素材声明超过 4 KiB 时仍读取完整原文。书架改名、对话冻结的头像和原卡删除后的名称沿用原有规则。设置、剧情和个人数据包格式不变。
- **52** 引入 `sessions.sealed_at`（Unix 秒，未封笔为 null）。剧情快照版本 5 可含 `story.ending`，版本 4 读取时按没有尾声处理。续接进度版本 15 保留仅提交尾声的结束标记。个人数据包版本 30 携带作品及封笔状态。旧对话不自动进入尾声。

### 设置格式变更

| 旧版 → 新版 | 迁移内容 |
|---|---|
| 2 → 3 | `shared.card_editor`、`shared.card_editor_config` 原样迁至 `shared.card_author`、`shared.card_author_config`。导入接受旧键，已有制卡对话保留原身份。 |
| 3 → 4 | 连接按提供商保存，保留原生效连接。 |
| 4 → 5 | 新增 `shared.kemini`，实验功能默认关闭。 |
| 5 → 6 | Kemini 增加 `clear_prompt`、`info_prompt`、`transport_prompt`、`tool_description` 和 `content_description`。文本从共享设置读取，可撤回或导入导出，停用只读 `kemini_protocol` 返回项。已有文本与开关保留。 |
| 6 → 7 | 新增 `roleplay_prompt`、`content_prompt`、`output_prompt`。CLEAR、资料起始与自检文本仅在完全匹配旧默认值时替换旧标签、Interleaving 包装和引用。小说填充、自定义文本及开关沿用保存值。 |
| 7 → 8 | 补齐 `story.tools.chapter_tokens` 和 `chapters_total_tokens` 的默认值。 |
| 8 → 9 | 允许显式选择 Android CPU／Q8_0 GGUF，已有 CUDA 配置与其他设置照旧。 |
| 9 → 10 | 新增 `story.tools.max_duration_seconds`，默认 900 秒，可设 30–7200 秒。游玩设置修订号加一。运行中回合沿用启动时的快照，涵盖模型、工具、自动整理和正文回调。等待审核不计时，显式继续时重新计时。[工具与记忆设置](../guides/story.md#工具与记忆设置) |
| 10 → 11 | 补齐 `retrieval.index_timeout`（单条向量索引时限），默认 60 秒，可设 1–3600 秒。保留已调整的值。 |
| 11 → 12 | Android Q8_0 的 `shared.local_models.{embedding,reranker}.device` 可选 `cpu`、`opencl:0`、`hexagon:0`，保留已有设备选择。 |
| 12 → 13 | 将 `shared.kemini` 的 `clear_prompt`、`thinking_prompt`、`output_prompt` 迁至 Interleaving 输出格式。替换可定位的旧示例和引用，否则在同一可编辑字段追加对应原文模块。保留首尾空白、换行和其他自定义内容。实际改动时 `shared` 修订号加一，历史回复保留原文。 |
| 13 → 14 | 当时的分块设置 `chunk_mode=tokens` 改为 `messages`，移除 `chunk_max_tokens` 和 `context_pressure_target`。 |
| 14 → 15 | 新增 `story.novel_research`。两个渠道的调查模型默认 `null`，跟随当前对话模型。[资料调查额度](../design/novel-research.md#模型额度与压缩) |
| 15 → 16 | 官方渠道支持 `openai_api_key`，固定使用 Responses 与 `/v1`。已有连接保留原渠道和角色配置。 |
| 16 → 17 | 缓存时效增加 `12h`。保留已存时效、缓存 JSON 和思考档位，官方 API 遇到不适用或冲突值时提示修正。官方工具传输改为扁平函数列表，协议变化时重建云端状态，保留本地正文和工具记录。 |
| 17 → 18 | 移除 `shared.reply_locate_start`。删除已存值时 `shared` 修订号加一，导入也丢弃旧键。[回复定位行为](../guides/story-history.md#定位历史) |
| 18 → 19 | 主提示词迁至各自的第 1 项并启用，保留显式空值。内置默认文本的更新规则适用于第 1 项。 |
| 19 → 20 | 新增 `shared.unicode_story_enabled`，默认关闭。`shared` 修订号加一。 |
| 20 → 21 | 清理过期的检索与实验字段。 |
| 21 → 22 | 游玩设置及其修订号使用 `story`，请求前缀调试开关使用 `shared.debug_story_prefix`。 |
| 22 → 23 | 新增 `story.lore_preview_chars`，动态条目默认预览 120 个 Unicode 字符，可设 1–2,000,000。常驻条目始终全文注入。 |
| 23 → 24 | `story.media` 保存新故事可跟随的全局媒体参数。 |
| 24 → 25 | 配音和生图分别保存普通 API 与 OpenAI 官方配置，沿用原有连接、协议和额度。 |
| 25 → 26 | Gemini 3.8 和 OpenAI Realtime 的音色字符串字段允许云端音色 ID，保留已有选择。 |
| 26 → 27 | 支持保存 Chat Completions 生图配置，升级保留原媒体协议。 |
| 27 → 28 | 参谋 agent 改用已提交的剧情窗口，移除近期剧情轮数，按渠道记录模型来源。 |
| 28 → 29 | 游玩设置新增布尔字段 `story.retrieval.facet_rerank`，缺省为 `true`。升级时游玩修订号加一，保留已保存的通道、重排开关及阈值。仅开启本地重排后才执行[分项重排](../guides/retrieval.md#分项重排与明确查档)。 |
| 29 → 30 | 新增 `shared.openai_text_tools`，缺省为 `false`。升级时通用设置修订号加一，保留已有连接、剧情规划和工具记录。 |

### 其他配置迁移

- 旧平铺设置按当时的有效连接恢复剧情模型和制卡 agent 的模型，已有提供商、密钥和共享设置继续使用。
- 旧提供商中的协议和路径迁移到引用它的模型，模型独立保存接入方式。
- 缺少缓存模式的配置迁移后，正文使用本地控制，制卡 agent 使用云端策略；已有会话的手动断点及跟进参数保留。
- 剧情模型的 `story.system_prompt.options[0].text` 与已知旧出厂文本完全相同时，更新为当前默认文本，`story` 修订号增加一次。选项名称、其余三项和 `active` 保持不变。
- 参谋 agent 的主提示词第 1 项与已知旧出厂文本完全相同时，更新为当前出厂规则。制卡 agent 的所有选项均执行这项检查，提示词中的独立旧游玩资源名也会转为 `story.md`。有变更时，`shared` 修订号增加一次。

## 实现与验证

| 入口 | 职责 |
|---|---|
| [core/settings.py](../../src/tavern/core/settings.py) | 设置模型、迁移、运行时投影 |
| [application/settings_api.py](../../src/tavern/application/settings_api.py) | 修订校验、保存和页级撤回 |
| [application/settings_view.py](../../src/tavern/application/settings_view.py) | 页面和提示词目录、密钥脱敏与增量回执 |
| [storage/schema.py](../../src/tavern/storage/schema.py) | 数据库版本检查、迁移前备份和升级顺序 |
| [storage/store.py](../../src/tavern/storage/store.py) | 事务、会话与设置持久化 |
| [useSettingsEditor.ts](../../web/composables/useSettingsEditor.ts) | 保存队列、草稿与响应合并 |
| [test_settings_document.py](../../tests/backend/test_settings_document.py) | 设置范围、迁移、密钥保护与并发行为 |
