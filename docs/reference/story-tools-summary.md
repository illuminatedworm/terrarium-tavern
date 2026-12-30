# 剧情工具速查

当前共 **31 个工具**，其中六个资料调查工具在用户开启调查者且具备可用来源时提供给模型，三个媒体工具由右侧“配音与生图”页控制。点击表中的用途可查看该工具的源码描述、请求与成功返回示例。带 `=默认值` 的参数可省略，其余必填。

## 如何工作

运行时检查权限、参数和读取记录。剧情变更与媒体计划随整轮提交，配音和插图在提交后生成。资料调查在委派时启动，使用独立额度。工具用 H 定位剧情、L 定位世界书、R 定位调查者、I 定位图片。实际 ID、版本和指纹保留在后端。详见[剧情架构](../design/story.md)。

## 完整工具列表

| 工具名 | 用途与示例 | 参数 | 额外备注 |
|---|---|---|---|
| `find_lore_for_edit` | [定位可编辑的普通条目](story-tools-examples.md#find_lore_for_edit) | `query: string`；`limit: integer=5` | 字面匹配标题、关键词和正文，包含停用条目；`*` 列出条目；返回 L 引用、标题与定位摘要。 |
| `read_lore_entry` | [完整读取一个普通条目](story-tools-examples.md#read_lore_entry) | `ref: string`（如 `L1`） | 返回标题、正文、主／辅助关键词及启用状态，登记当前读取记录；保护目标不可读写。 |
| `recall_lore` | [召回世界书开头及编号](story-tools-examples.md#recall_lore) | `query: string` | 共用自动检索的索引、准入、在场排除与冷却规则；允许零命中，已在上下文中的注入或召回正文省略。每项均附 L 编号，短条目直接给全文。 |
| `read_lore_full` | [批量展开在场动态条目](story-tools-examples.md#read_lore_full) | `refs: string[]` | 按 L 编号读取当时展开宏的完整正文；窗口中完整且匹配当前版本的正文可作为编辑依据。 |
| `revise_content` | [修改人物或普通世界书设定](story-tools-examples.md#revise_content) | `operations: object[]`（1–100 项）；`comment: string` | 仅限本轮授权（不沿用前几轮），未授权的调用被拒绝；四种动作见下表；批次失败不部分写入；成功返回目标完整最终内容并刷新读取记录，可继续编辑。 |
| `search_history` | [搜索当前分支剧情原文](story-tools-examples.md#search_history) | `query: string`；`limit: integer=5` | 字面检索，返回 H 引用及可选摘要；`*` 列最近记录，不搜索旧工具过程。 |
| `read_history` | [完整读取剧情原文](story-tools-examples.md#read_history) | `ref: string`（如 `H1` 或 `H52-H58`） | 可读取当前用户输入和已接收的正文草稿；区间最多 8 条，按分支顺序逐条返回完整原文，H 与角色随“返回编号和角色”设置附带。 |
| `search_notes` | [搜索有效长期笔记](story-tools-examples.md#search_notes) | `query: string`；`limit: integer=5` | 按键和正文做字面检索；`*` 列笔记，不含归档项。 |
| `read_note` | [完整读取一条笔记](story-tools-examples.md#read_note) | `key: string` | 可读有效或归档项，可附类型与 H 来源；引用指向对应版本的不可变原文。 |
| `write_note` | [新增或完整替换笔记](story-tools-examples.md#write_note) | `key: string`；`content: string`；`kind: string`；`sources: string[]=[]` | kind 为 fact／hypothesis／plan；事实必有有效 H 来源，最多 50 个；已有键须有当前全文上下文依据，否则先 read_note，并在当前版本上积累修订（语义要求，不做程序校验）。新 key 无需读取，覆盖归档键会激活。 |
| `archive_note` | [归档笔记](story-tools-examples.md#archive_note) | `key: string` | 当前全文须已在上下文，否则先 read_note；归档项从普通搜索中退出，仍可按键读取或重新激活。 |
| `write_plot` | [完整替换独立的作者阶段大纲](story-tools-examples.md#write_plot) | `content: string` | 仅在剧情规划开启时可用；初次为空须先建纲，随后在当前大纲上积累修订（语义要求，不做程序校验）。全文自动提供，无需预读、来源或版本参数；不与 note.kind=plan 混用。 |
| `write_handoff` | [更新交接笔记，不换窗](story-tools-examples.md#write_handoff) | `chapters: array=[]`；`current: array` | 章节默认范围由程序记录，可 revise／merge。current 整体替换，可引用本轮输入和已接收的正文。要点的 H 引用可省略。 |
| `new_context` | [换窗，可同时更新交接笔记](story-tools-examples.md#new_context) | `handoff: {chapters, current}\|null=null`；`keep_recent: integer=2` | 从最后一条已提交历史倒数 0–12 条，再扩展至完整交流。本轮输入和已接收正文另保留。退出的原文须有章节覆盖，省略 handoff 沿用现有交接。须单独调用，调用额度不重置。 |
| `read_state` | [按 JSON Pointer 读取状态](story-tools-examples.md#read_state) | `path: string=""`；`scope: "mvu"或"full"或"other"="mvu"` | mvu 读 stat_data；full 读全部模型可见状态；other 排除顶层 stat_data。路径相对所选范围，空串读完整范围；所有范围都隐藏内部数据，other 不提供变量补丁依据。 |
| `patch_state` | [提交变量补丁或确认无变化](story-tools-examples.md#patch_state) | `operations: object[]`（0–100 项）；`comment: string` | 仅限本轮授权（不沿用前几轮），未授权的调用被拒绝；本轮授权时收尾前至少成功一次，可据最新状态继续修正；非空须有完整当前变量的上下文依据，否则读取；空数组免读取且不触发补丁脚本回调。 |
| `read_character` | [完整读取一个人物字段](story-tools-examples.md#read_character) | `ref: string`（下述七字段之一） | 缺失返回 null；登记读取记录，含执行代码的字段受保护。 |
| `set_retrieval_query` | [覆盖本轮准备保存的下轮检索线索](story-tools-examples.md#set_retrieval_query) | `query: string` | 最后一次成功调用生效；空串清空本轮线索，历史线索保留；随正文提交且不进入正文。 |
| `roll_dice` | [骰式检定](story-tools-examples.md#roll_dice) | `checks: [{formula, label=""}]` | 一次 1–32 项，按顺序返回每项合计和逐颗明细。与 `calculate` 共用开关。[逐行输入与限额](story-tools.md#运算与掷骰) |
| `calculate` | [JavaScript 运算与掷骰](story-tools-examples.md#calculate) | `code: string`，`summary: boolean=false`，`commentary: string=""` | 表达式直接取值，多条语句用 `return`。备注显示在玩家的工具记录中。默认记录 `roll()` 的逐颗明细，批量模拟可只保留返回值。[用法与限额](story-tools.md#运算与掷骰) |
| `start_novel_research` | [异步委派资料调查者](story-tools-examples.md#start_novel_research) | `question: string`；`background: string=""`；`auto_destroy: boolean=false` | 调查者看不到主上下文，问题需能独立理解；每分支同时最多三个，每轮最多启动五次，销毁或重生成不退回次数。`auto_destroy=true` 在首份最终报告可靠送达后自动销毁，保留报告和历史；报告后仍需复用上下文追问时保持 `false`；提问、失败和暂停不触发。 |
| `list_novel_research` | [查看未销毁的调查者](story-tools-examples.md#list_novel_research) | 无 | 返回 R 编号、问题、起始 H 位置、状态、剩余额度、是否有待送达消息，以及剩余名额和本轮剩余启动次数。原文过程和失败详情留在调查记录。 |
| `message_novel_research` | [发送追问或回答](story-tools-examples.md#message_novel_research) | `ref: string`；`message: string` | 在调查者下一请求前送达，复用原上下文与剩余额度，已暂停或失败的会重新运行；额度耗尽时拒绝。 |
| `wait_novel_research` | [可选等待调查](story-tools-examples.md#wait_novel_research) | `ref: string`；`timeout_seconds: integer=30` | 允许 1–60 秒，只返回状态，超时不取消；报告和提问在本次工具结果之后单独送达。 |
| `resume_novel_research` | [明确恢复调查](story-tools-examples.md#resume_novel_research) | `ref: string` | 只恢复暂停或失败调查，不刷新额度；额度耗尽时拒绝。 |
| `destroy_novel_research` | [销毁调查者](story-tools-examples.md#destroy_novel_research) | `ref: string` | 释放名额，保留历史及已交付报告；尚有待送达的报告或提问时拒绝。 |
| `generate_speech` | [登记角色配音](story-tools-examples.md#generate_speech) | `text: string`；`speaker: string`；`delivery: string=""` | 文本直接传递，不与正文核对。运行时按角色表选声，新角色首次绑定默认音色；正文提交后才生成。默认每轮最多20段、2000字符，用户可改。 |
| `generate_image` | [登记剧情插图](story-tools-examples.md#generate_image) | `prompt: string`；`references: string[]=[]`（最多10、14或16个I引用）；`size: string="auto"` | 工具按当前协议列出像素尺寸或宽高比。固定画幅时仅提供 auto。模型与画质由用户控制，默认每轮最多1张，正文提交后生成。 |
| `view_image` | [主动查看图片](story-tools-examples.md#view_image) | `ref: string`（一个I引用） | 只可查看授权参考图或当前剧情中的完成图片；在完整工具批次之后向当前模型提供原图。 |
| `begin_story` | [开写一段正文](story-tools-examples.md#begin_story) | `{}` | 默认单独开写，成功后下一次回复只写正文。支持[直接交付](../design/story.md#正文交付begin_story)时，此处改为单独调用 `write_story`，输入本段原文。每轮最多接收三段。 |
| `present_ui` | [展示冻结的交互图形](story-tools-examples.md#present_ui) | `spec: object`（json-render 规格） | 新建故事默认关闭；Kemini 实验对话不提供。每轮至多接收三份，失败不计数；按实际接收顺序与正文穿插显示；不接受 HTML、SVG、脚本或 URL，界面操作只改变本地显示或填写输入框。 |

## 编辑参数补充

`patch_state.operations` 每项必填 `op`、`path`：`add`／`replace`／`test` 另需任意 JSON `value`，`move`／`copy` 另需字符串 `from`，`remove` 无其他字段。路径相对 stat_data，使用 `/hp`；键内 `~`、`/` 转义为 `~0`、`~1`，点号无需转义，数组从 0 起，`add` 可用 `/-` 追加。非空补丁需要完整当前变量的上下文依据，没有时先 `read_state({"path":"","scope":"mvu"})`；空补丁免读取并满足本轮变量任务要求。

`revise_content` 的 `op` 和其余参数如下。`read_character.ref` 与 `set_character.field` 只允许：`name`、`description`、`personality`、`scenario`、`mes_example`、`system_prompt`、`post_history_instructions`。

| op | 其余参数 | 备注 |
|---|---|---|
| `set_character` | `field: string`；`value: string` | 缺少当前完整字段时先读取；传完整新文本，可选字段可清空，name 不能为空。 |
| `add_lore` | `entry: object` | 必填非空白 title/content 字符串；可选 keys/secondary_keys 字符串数组（默认 []）、enabled 布尔值（默认 true）；无需预读。 |
| `update_lore` | `ref: string`；`changes: object` | 缺少当前完整条目正文时先读取；可改 title/content/keys/secondary_keys/enabled，类型同上；至少一项、不能为 null，省略保留。 |
| `remove_lore` | `ref: string` | 当前完整条目正文须在上下文，否则读取；删除后该引用及读取记录失效。 |

## 返回与共用限制

- 成功为 `{"ok":true,"data":{...}}`；失败为 `{"ok":false,"error":{"code":"...","message":"...","retryable":true,"next_action":"..."}}`。参数错误指出字段及修正要求，仅复杂结构错误另附相关 expected_parameters；变量补丁错误附 patch_state_completed。错误恢复及终止原因见[完整协议](story-tools.md)。
- query 最长 1000 字符，除 set_retrieval_query 外不能空；limit 为 1–10。历史 ref、笔记 key 为 1–80 字符，世界书引用为 L 加正整数，状态 path 最长 200 字符。新笔记键支持字母、数字、下划线、中文、斜线、连字符、空格和点。
- 笔记／剧情规划的工具写入正文为 1–64000 字符且不能纯空白，另受各自 token 上限约束；交接使用章节操作与当前要点的结构化参数，详见[交接参数](story-tools.md#记忆与换窗)；comment 为必填的简短操作备注，1–2000 字符。参数对象拒绝未定义字段；读取原文不截断。玩家界面允许清空剧情规划。
- 正文入口、`read_lore_full` 和运行时工具协议始终启用。规划、调查和媒体工具分别由对应功能控制（见[游玩指南](../guides/story.md#工具与变量授权)）。关闭可选读取工具后，已获本轮授权且有完整当前依据的写入仍可执行。资料和工具结果不能授予写入权限。设定修改按会话策略保存，脚本、初始化及变量规则受保护。
- 当前版本可见性由后端核对，自动资料、完整工具结果及模型自己写在工具参数中的完整当前文本均算；跨回合可沿用，退出上下文或版本不符时才需重读。失败／取消／预算耗尽保留可恢复草稿；明确拒绝审核会清除可恢复进度，正式剧情不变。
- 工具循环默认最多 24 次模型请求，范围 1–100，包含工具续答和本地换窗；云端整理请求另计。额度耗尽时返回 BUDGET_EXHAUSTED 并保留进度，显式继续取得新额度，沿用已成功工具、已接收的累计正文及段数和变量任务标记。整次运行另受 max_duration_seconds 限制，默认 900 秒、范围 30–7200 秒；持续接收数据不会延长总时限，等待审核不计入。

依据：[工具定义](../../src/tavern/story/tools.py)、[设定动作](../../src/tavern/story/content.py)、[执行循环](../../src/tavern/story/agent.py)。

## 附录：工具描述全文与最小示例

[浏览全部工具的描述与示例](story-tools-examples.md)。运行 `tools/export_story_tools.py --check` 可核对示例、工具描述与错误码。
