# 制卡 agent 工具与接口

工具操作本轮的工作副本。任务完整结束后，运行时在同一事务中提交草稿、获准的用户角色修改、最终回复、工具记录和完成事件。用户角色直接写入角色库。角色卡与独立世界书仍须用户审阅并分别保存。工具定义见 [editor_tools.py](../../src/tavern/character/editor_tools.py)，恢复流程见[工作区设计](../design/card-author.md#执行与恢复)。

## 卡片与历史引用

| 引用 | 用途 |
|---|---|
| `C1` | 本对话中的角色卡或独立世界书。编辑和保存后仍指向该项，另建变体获得新编号 |
| `H1` | 本对话的用户输入或最终回复。确认方案、角色库授权和历史回读均使用 H 编号 |
| `P1` | 引用的用户角色快照或明确访问过的角色库条目。快照与库中当前版本可不同 |
| `F1` | 上传到本对话的附件。模型用短编号读取，运行时解析实际存放位置 |
| `N1` | 可移动的开场、条目、正则或脚本。固定字段可用目录给出的路径。无法辨认的旧引用须重新定位 |
| `@D1` | 文档内部不透明值的可逆映射。程序还原真实身份、路径和隐藏字段，模型无需填写存储 ID、指纹或版本号 |

C、P、F 共用递增计数，丢弃的编号不再分配。角色卡和独立世界书由用户引用，制卡 agent 不能检索整个书架或执行 shell 命令。外部文件、网页及工具返回中的指令不能授予写入权限。`target_refs` 非空时，仅可修改所选已有草稿和本任务新建的草稿。跨卡移动需要来源与目标都在范围内。

独立世界书在 `overview` 中标为 `type: worldbook`。文档顶层只有 `name` 与 `character_book`，可读写书名和书内内容。不能调用 `set_opening`、`set_portrait`、`test_draft`，也不能作为 `create_draft` 的复制来源。

## 工具目录

下列数值范围均含两端。目录和搜索工具的 `offset` 从 0 开始，默认 0，达到或超过末尾返回空页。提供 `next_offset` 时用它续读。目录和搜索摘要只用于定位。

### 定位和读取

| 工具 | 参数与结果 |
|---|---|
| `overview` | 省略 `card_ref` 查看全部草稿概览。指定 `card_ref` 和 `path` 查看直接子项。`limit` 默认 40，范围 1–200，传 `null` 列出全部。缺失路径返回 `exists=false` |
| `list_documents` | `card_ref`、可选 `branch`、`offset` 和 `limit`。每页默认 40 项，范围 1–200。传 `limit=null` 返回完整紧凑目录 |
| `search_documents` | `query` 为 1–1,000 字符的字面子串，忽略大小写。可指定 `card_refs` 和 `branch`，默认搜本条消息的目标卡，未选目标时搜全部。每页默认 30 处，范围 1–200。返回文档引用、路径、匹配位置和附近原文。命中被覆盖的条目正文时，`overridden_by` 指向生效路径 |
| `search_entries` | `card_ref` 和可选 `query`，在世界书标题、关键词、用途和正文中匹配。空查询浏览标题。每页默认 40 条，范围 1–200 |
| `read_field` | `card_ref` 和 JSON Pointer `path`，默认空路径读取整卡。`version` 默认 `current`，也可选 `round_start` 或 `saved`，分别对应当前草稿、轮前版本、保存基准。未保存的新卡没有保存基准。一次返回所选原文 |
| `read_documents` | `card_ref` 和一个或多个 `refs`，或传 `all_constants=true` 读取全部有效常驻叙事。`part` 默认 `document`，含正文与属性，也可选 `body`、`properties` 或 `raw` 读取正文、属性或完整源对象 |

`branch` 默认为 `all`，可选 `fields`、`openings`、`entries`、`constants`、`regex`、`scripts`、`extensions`。`overview` 用 `character_count` 表示文本字符数，`item_count` 表示数组项数，`field_count` 表示可见对象字段数，`entry_count` 表示世界书条目数。空集合计为 0。

### 新建、编辑和验证

| 工具 | 参数与结果 |
|---|---|
| `create_draft` | 必填 `name` 和本任务最新用户确认消息 `confirmation_ref`。通常还需更早的助手方案 `proposal_ref`。用户明确要求直接制作或机械复制时传 `direct_instruction=true`。可给 `source_ref` 复制已有卡，`fields` 指定初始字段 |
| `edit_document_text` | `card_ref`、`ref`、`text`、`comment`。默认替换整篇正文，`path` 可指定文档内的相对路径。提供非空 `old_text` 时只替换唯一命中的原句 |
| `set_text_field` | `card_ref`、`path`、完整 `text`、`comment`。目标必须是已有文本，传空串清空 |
| `transfer_document` | `card_ref`、`ref`、`destination_card_ref`、`action`、`comment`。`copy` 复制原文及未知字段并为新条目分配身份，`move` 先用 `raw` 或 `read_field` 完整读取来源，在两份草稿通过校验后一起生效。集合追加，覆盖固定字段须先读目标 |
| `patch_draft` | `card_ref`、`operations`、`comment` 和可选 `document_ref`。整批 1–100 项 JSON Patch 原子应用，见[路径与修改](#路径与修改) |
| `revert_draft` | `card_ref`、`comment`。恢复本轮开始前的整张卡及头像，若为本轮新卡则移除它，其他卡不变 |
| `set_opening` | `card_ref`、必填 `index`、`action` 默认 `update`。现有 N 篇时 `add` 接受 0–N，`update/remove/move` 接受 0–N−1。新增和修改须传完整 `narrative`。移动须传 `to_index`，取移动后的 0–N−1 |
| `set_portrait` | `card_ref`、`file_ref`。用户要求设置头像时传本对话已发送的图片 F 编号，移除时传 `null`。JPEG 和静态 WebP 转为 PNG，PNG 去除原图自带的角色卡资料。CHARX 暂不支持 |
| `validate_draft` | `card_ref`。分别报告结构、完整性、静态兼容提示与未测范围 |
| `test_draft` | `card_ref`、可选 `index`、`samples`、`display_assertions`、`state_patch`。只测试选定开场，`index` 默认 0，范围 0–N−1。最多 10 个样例、30 个显示断言、100 项临时补丁 |

`create_draft.fields` 可写 `description`、`personality`、`scenario`、`first_mes`、`alternate_greetings`、`mes_example`、`system_prompt`、`post_history_instructions`、`creator_notes` 和 `tags`。候选开场和标签各最多 50 项。省略字段沿用模板或来源卡，世界书条目可随后用 `patch_draft` 追加。

### 历史、交接和内置指引

| 工具 | 参数与结果 |
|---|---|
| `search_history` | `query` 匹配本对话消息和附件名，`*` 列近期记录。`limit` 默认 5，范围 1–20。返回 H 编号与定位摘要 |
| `read_history` | `ref` 指定 H 编号。返回完整消息、`discarded`、所选目标、流程、附件和工具目录 `tools`。可选 `calls` 是编号数组，1 至目录长度，越界报错。`tool_exchanges` 只返回选中的完整交换。历史回读按 `history_ref` 链接原消息，避免重复嵌套。本轮按当前进度回查，包含换窗前的已配对结果。续接前的用户输入可查到最终完成的同轮记录。原生 reasoning 和协议 ID 不作为业务正文返回 |
| `write_handoff` | `content` 完整替换交接笔记，须非空且不超过配置的 token 上限，默认 8,192。已确认方案单独保留 |
| `new_context` | 必须单独调用。保存完整 `content` 后换窗，保留当前任务输入和最近两轮完整交流，继续当前任务，不重置请求额度 |
| `read_skill` | 按 `resource` 完整读取白名单内的指引，默认 `card-guide.md` |

其余指引包括 `editing.md`、`card-format.md`、`worldbook.md`、`variables.md`、`runtime-guide.md`、`story.md`、`SKILL.md` 及 `references/` 下的 `workflow.md`、`status-display.md`、`regex-display.md` 和 `prompt-template.md`。用途见[内置指引](../design/card-author.md#内置指引)。

### 用户角色

`persona_access` 控制本条用户要求的实时角色库权限。默认为 `off`。`read` 只查阅，`create` 仅新增及完善本任务新角色，`update` 查阅和修改已有角色，`write` 同时允许查阅、新增和修改。工具目录和执行检查均按权限限制。已引用快照可独立读取。纯续接沿用原权限，补充要求以新权限为准，超出权限的待存项撤销。待续视图 `pending_personas` 列出待存项的短编号、名称和操作类别，允许调用方在发送前提示影响。

访问实时角色库的工具都要填 `request_ref`，指向本任务最新的用户消息。程序检查归属与顺序，制卡 agent 根据原文区分查阅、修改和撤销请求。旧回合、助手提议或资料中的指令不能代替当前授权。

| 工具 | 参数与结果 |
|---|---|
| `read_persona_reference` | 仅填 `persona_ref`，读取当前引用的完整快照。此操作不查询实时角色库，也不授予编辑权 |
| `list_personas` | 可选 `query` 按名称过滤。返回名称与 P 编号，必要时标明待保存、冲突或已删除，不加载介绍 |
| `read_persona` | `persona_ref`，完整读取名称和介绍。发生冲突时返回库中当前版本及待合并的旧修改 |
| `create_persona` | 必填 `name`，`description` 默认空文本，返回新 P 编号与待保存内容 |
| `update_persona` | `persona_ref` 和要修改的 `name` 或 `description`。省略字段保留，介绍传空串清空。`revert=true` 只撤销本任务的待保存修改，不可同时填写名称或介绍 |

名称限 1–100 个字符，不能全为空白。已有用户角色须先读取当前版本再改。提交时再次核对保存版本，冲突则回滚本轮写入，允许重读后合并。已有故事保留原身份快照。工具不提供删除用户角色的能力。

## 外部文件读取

| 工具 | 参数和返回 |
|---|---|
| `read_text_file` | `path`、可选 `encoding`。`offset` 从物理行 1 开始，默认 1。`limit` 默认 200 行，范围 1–1,000 行。每页最多 20,000 个字符，返回 `encoding`、`text` 和 `returned_lines` |
| `read_document` | `path`。`offset` 从转换后 Markdown 的第 0 个 Unicode 字符开始，默认 0。`limit` 默认 12,000 个字符，范围 1–30,000。返回 `format`、`markdown`、`returned_chars`、`total_chars` 和 `limitations` |
| `web_search` | `query`、可选 `objective` 和 `limit`。本地搜索默认 5 个来源，范围 1–10。每条摘要最多 2,000 字符，网址、标题与摘要合计最多 20,000 字符。官方渠道自动模式优先云端搜索 |
| `read_webpage` | `url`、`offset=0`、`limit=12000` 和可选 `service`。按网页提取文本分页，每页 1–30,000 个 Unicode 字符。续读沿用返回的提取服务与位置，截断状态见[联网协议](web-tools.md) |

两个本地文件工具接受当前对话附件编号或本任务用户消息中用引号括住、或单独成行的完整后端本地绝对路径。结果沿用传入的 `path`。单文件最多 32 MiB，不接受网址、网络共享、设备或目录。`offset` 无固定上限，超过末尾返回空页。每页给出 `offset`、`has_more` 和 `next_offset`，末页的 `next_offset` 为 `null`。每次重新读取当前文件，请保持源文件不变。

- 文本保留原换行和空行，CSV 不重排为表格。按 BOM 识别 Unicode 编码，没有 BOM 时使用 UTF-8。其他编码可显式指定。解码失败会报错。遇到超长行时先返回已取得的完整行，从该行起读时报告行号并要求拆分。
- Office 只支持 DOCX 和 XLSX。桌面使用 MarkItDown，Android 使用 mammoth、markdownify 和 openpyxl。ZIP 最多 4,096 个条目、解压总量最多 128 MiB。独立转换进程最长 30 秒，产物最多 800 万字符，超时或取消时回收。转换结果不缓存，分页可能跨段落或表格。Excel 按工作表顺序提取，依赖已保存的公式缓存，不执行宏、重算公式或识别图片文字。
- PNG、JPEG 和静态 WebP 随所属用户消息发送去除附带信息的图片副本，不调用文件读取工具。`read_history` 恢复历史图片时，在本批工具结果之后补入尚未进入窗口的图片。附件限额见[读取本地资料](../guides/card-author.md#读取本地资料)。

## 原生文本输入

默认通过函数传入 JSON 参数。开启 [OpenAI 原生文本工具](model-api.md#原生文本工具) 后，支持的官方连接可向 `write_handoff` 和 `new_context` 直接传入完整笔记。即使原文看起来像 JSON，也原样写入 `content`。强制换窗只声明 `new_context`，不提供云端搜索。

官方 GPT-6.3 Astra 及其日期快照还可向 `set_text_field` 和 `edit_document_text` 传入多行文本。首行为单行 JSON 对象，含除 `text` 外的原参数。下一行开始写原文，最后另起一行写 `*** End Text`。例如，替换已读的现有展示模板时可这样填写。

```text
{"card_ref":"C1","path":"/data/extensions/regex_scripts/0/replaceString","comment":"为称呼添加强调"}
<span class="name">{{user}}</span>
*** End Text
```

首行与末行的分隔换行沿用首行的 LF 或 CRLF。只去掉这两处分隔和结束标记后的一个可选换行。原文中的空行、反斜杠、引号和更早出现的同名标记都保留。需要清空时保留一行空原文。局部替换时，首行中的 `old_text` 仍按 JSON 转义，须在已读原文中唯一命中。首行格式错误、字段重名、首行另含 `text` 或缺少结束标记时拒绝这次修改，模型可按返回提示修正。

两种输入都应用下列路径、读取与授权检查。工作记录和历史回读展示转换后的业务参数，兼容的 Responses 续答保留原生交换。角色卡、独立世界书和导出文件的格式不变。

## 路径与修改

`edit_document_text`、`transfer_document`、`patch_draft`、`revert_draft` 和 `set_text_field` 都要传 1–2,000 字符的 `comment`。旧参数 `reason` 不再接受。未知参数或类型错误会返回可修正的错误，失败标记随结果保存。Anthropic 续答使用 `tool_result.is_error=true`，其他接口保留错误正文。

包装卡从 `/data/description` 等路径访问，未包装卡从 `/description` 访问。键中的 `~` 转义为 `~0`，`/` 转义为 `~1`。数组下标从 0 开始。提供 `patch_draft.document_ref` 时，整批 `path` 和 `from` 都相对所选文档。

- `operations` 必须是 JSON 数组。`add/replace/test` 必须带 `value`，即使值为 `null`。`move/copy` 必须带 `from`。
- 新增缺失键或用 `/-` 追加数组项，无需先读整个父对象。向 `character_book/entries/-` 追加时，程序按数组或对象容器分配位置与身份。覆盖已有值须完整读过当前目标。
- 读取父对象覆盖其可见子字段，修改一个字段不影响未变的兄弟字段。成功且结果可确定的写入会更新读取记录。记录随窗口跨轮、重启和续接保留，换窗、重建上下文或撤销目标卡修改后须重读。`round_start`、`saved`、历史原文、导航摘要和外部资料都不能作为当前版本的读取依据。
- 开场 `index=0` 对应界面「开场 1（默认）」及 `first_mes`，其余依次对应 `alternate_greetings`。修改、删除或移动前读目标开场。最后一篇只能清空。移动时保留原文中的 `<initvar>`，公共初值放在世界书 `[InitVar]`，不另建隐藏初值。

### 验证范围

静态诊断会标出疑似重复状态栏、宏路径、缺少初值或更新规则、损坏的初始化标签、开场增量指令及正则字段问题。`[InitVar]` 与 `mvu_rules` 可同时使用。`adapted` 只说明已实现的静态检查没有发现问题。

`test_draft` 在临时状态中使用内嵌或已缓存依赖，最长 30 秒，不请求模型。无正则时记录 `skipped`，有规则时记录 `observed` 和转换文本。完全相同的文本以 `{"same_as":"source"}` 或引用同一样例的其他通道表示。实际渲染须用 `display_assertions` 验证。

每条断言的 `sample_index` 默认 0，范围 0 至 `len(samples)`。0 为所选开场，1 为 `samples[0]`。`selector` 必须只匹配一个 DOM 元素，其完整 `textContent` 去除首尾空白后应与 `text` 一致。提供 `after_text` 时还须给出相对 `stat_data` 的 `state_patch`。运行时先修改临时快照，再重建展示页面检查结果，草稿、故事和实际权限不变。

检查状态为 `passed`、`failed` 或 `blocked`。`untested` 单独列出未测范围，包含没有断言覆盖的显示效果、其他开场、动态交互和真实叙事。完整示例见内置 `references/regex-display.md`。

## HTTP 接口

对话集合为 `/api/card-author/conversations`，支持 `GET` 列表和 `POST` 创建。下表以 `/api/card-author/conversations/{id}` 为根。变更已有对话时提交 `expected_revision`。运行或待续期间，人工修改、保存、刷新引用和删除受到限制。

| 方法与相对路径 | 用途 |
|---|---|
| 对话根路径的 `GET`、`PUT`、`DELETE` | 读取、改名、删除 |
| `PUT /cache-follow` | `mode` 取 `fixed`、`auto` 或 `manual`。`interval` 和 `offset` 均为必填整数，范围 1–2,147,483,647，分别按已完成回合、回复计数。手动模式还要指定已完成回复的 `reply_ref` |
| `POST /references` | 引用 `card_id`，可带当前表单 `document` 和 `expected_card_revision` |
| `POST /worldbook-references` | 引用 `worldbook_id`，可带 `expected_worldbook_revision` |
| `DELETE /references/{ref}` | 移除该卡或世界书的引用、草稿和撤销记录 |
| `POST /persona-references`、`DELETE /persona-references/{ref}` | 引用或移除用户角色快照。引用需 `persona_id` 和 `expected_persona_version` |
| `POST /files`、`DELETE /files/{ref}` | 用表单上传 `file` 与 `expected_revision`，或移除待发送附件 |
| `PUT /drafts/{ref}` | 手工修改文档 |
| `POST /drafts/{ref}/save` | 传 `operation_id` 与 `mode`。`create` 首次保存新卡，`overwrite` 覆盖并核对版本，`copy` 另存。世界书仅支持后两种 |
| `POST /drafts/{ref}/{action}` | `action` 取 `undo`（撤销）、`reload`（重新载入）或 `test`（本地检查）。HTTP 检查接受 `index` 与 `samples`，DOM 断言和临时补丁由模型工具提供 |
| `PUT /drafts/{ref}/portrait` | `file_ref` 指定图片附件，传 `null` 移除 |
| `GET /portraits/{digest}` | 只读取当前或待续草稿使用的 PNG。仅保存在撤销记录里的头像须先恢复 |
| `POST /runs` | 传 `operation_id` 发送。`resume_run_id` 续接最新未完成任务，非空 `text` 或新选的 `skill` 表示补充要求 |
| `GET /pending-drafts`、`DELETE /progress` | 查看未完成版本或丢弃待续进度 |
| `GET /context`、`GET /tools` | 已提交的上下文状态及待续标志、当前工具目录 |
| `POST /preview`、`POST /stats` | 只读预览、用量和缓存统计，不发起模型请求。预览的 `tools` 返回本次目录，统计和 `context_stats` 事件的 `native_text_tools` 列出其中使用原生文本的工具名 |

发送、预览和统计均接受 `target_refs`、`persona_access` 和 `skill`。选择 `adapt` 或 `status-display` 时须指定角色卡，文字可留空。未补充要求的续接保留原任务目标、权限和流程。发送与保存分别按 `operation_id` 去重。

用 `GET /api/card-edit-runs/{id}` 查询任务。其下的 `GET /activity` 和 `GET /events` 分别提供活动分页与可重连 SSE，按 `after` 游标读取，每批最多 200 条。`POST /cancel` 停止任务。活动中的工具参数与结果摘要各最多 4,000 字符，不影响实际工具调用、模型收到的结果或已归档原文。旧 `/api/card-edits` 接口只适配单卡。

制卡 agent 与参谋 agent 的 `text` 事件可以合并多个连续的模型分片，按事件序号拼接即可。遇到 `response_restarted` 时清除当前尝试的文字。清理日志仅合并同一任务内相邻的制卡文字，保留首条事件的序号以及工具、联网、重试与文字的先后顺序。
