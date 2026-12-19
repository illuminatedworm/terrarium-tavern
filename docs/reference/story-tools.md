# 剧情工具协议

正文、笔记、变量、设定和媒体计划先写入当前分支的回合草稿。正文处理、脚本回调和必要审核通过后统一提交，之后才生成配音和插图。资料调查在委派时启动，有独立的任务记录和额度，单独停止剧情不会停止调查。运行时检查权限和版本，工具结果、角色卡、世界书和历史资料都不能授予操作权限。

各工具的用途、参数和示例入口见[工具速查](story-tools-summary.md)，其中六个[资料调查工具](../design/novel-research.md)由「调查」页的总开关和可用来源控制，三个[媒体工具](../guides/story.md#角色配音与剧情插图)由会话媒体设置控制。使用方式见[指南](../guides/story.md)，上下文与恢复设计见[架构](../design/story.md)。工具调用使用当前工具目录和 JSON Pointer 路径；存档迁移由存储层处理。

## 工具目录顺序

[工具栏](../../web/components/story/StoryTools.vue)、[速查表](story-tools-summary.md#完整工具列表)、上下文预览和实际请求都按后端 [SPECS](../../src/tavern/story/tools.py) 排列。筛选和协议适配保留其余工具的相对顺序。新增工具或调整分组时同步更新上述入口。

## 运算与掷骰

`calculate(code, summary=false, commentary="")` 在独立的 JavaScript 环境中运行。表达式直接取值，多条语句用 `return` 返回 JSON 值。模型把需要的数据写在代码里，可以用数组、函数、循环和 `Math.random()`。读取剧情变量、修改变量仍分别通过已有工具完成。新旧故事默认开启，玩家可在当前会话的「工具 → 运算」里关闭。

模型可以在 `commentary` 中填写给玩家的备注，最多 2000 个字符。玩家在运算记录上看到备注预览，展开「调用参数」可读全文。备注只用于展示，工具返回仍由程序值和适用的骰点明细组成。

| 用途 | 代码 |
| --- | --- |
| 分段扣除护甲再求和 | `[2, 5, 8].reduce((sum, hit) => sum + Math.max(0, hit - 3), 0)` |
| 优势检定加修正 | `roll("2d20kh1").total + 3` |
| 统计一千次投掷中有几次达到 15（调用时选 `summary=true`） | `let hits = 0; for (let i = 0; i < 1000; i++) if (roll("4d6kh3").total >= 15) hits++; return hits;` |

骰式支持普通骰、百分骰（`d%`）、Fate 骰（`4dF`）、带正负小数的算术、括号、分组、取舍（`kh/kl/dh/dl`）、爆骰（`!`）、合计爆骰（`!!`）、穿透爆骰（`!p`）、重掷和成功数。角色卡可在规则文本中约定骰式和使用条件。[Roll20 骰式参考](https://help.roll20.net/hc/en-us/articles/360037773133-Dice-Reference)

- 骰数允许为零，`0d6+4` 返回 4。表达式算出的骰数取最近整数，小数部分为 0.5 时向上取整，`(3/2)d6` 掷两颗骰。
- `1d6r1r2` 遇到 1 或 2 都会继续重掷。每颗骰最多因 `ro` 重掷一次。穿透爆骰的每颗额外骰按实际骰面判断重掷，最终保留的骰面减一计分。
- `8d10>8` 统计达到或超过 8 的颗数。

`roll()` 返回原骰式、`total` 和各骰池的明细。工具的 `data.value` 保留程序返回的 JSON 结构和自定义字段名，内部标识用短编号表示。默认模式会把中间调用的真实骰点及取舍保存在 `data.rolls`。直接返回唯一一次掷骰时，完整明细已经在 `value` 中。显式选择汇总后，程序仍可查看每次掷骰，自行决定最终返回的统计值。工具记录保留调用参数和实际返回。已成功的运算随本轮续接原样复用，重新生成从轮前快照另行计算。

每次必填代码为 1–8192 个 Unicode 码点，每条骰式为 1–256 个 UTF-16 代码单元。每颗数值骰有 1–1000000 面，明细模式累计最多掷 256 颗，汇总模式最多 20000 颗，重掷和爆骰计入同一额度。上述边界均包含端点。JS 执行预算为 1200 毫秒，独立堆上限为 16 MiB，完整结果上限为 32 KiB UTF-8 JSON、64 层结构。宿主启动与执行合计最长 15 秒。超限返回错误，模型可调整代码或显式选择汇总后再调用。

## 媒体工具

`generate_speech(text, speaker, delivery="")` 与 `generate_image(prompt, references=[], size="auto")` 只登记本轮媒体计划，不在工具调用时生成。计划及新声线绑定随正文原子提交；拒绝审核或未提交的草稿不会产生外部媒体请求。媒体生成失败不影响正文，取消和失败不自动重试。任务保留实际参数，按原参数重试与按当前设置重新生成是两个独立操作。

配音文本没有正文编号，不做匹配、来源或逐字校验，也不自动改写。角色名最多120字符。运行时按故事、剧情模型和配音模型查角色表，新角色首次绑定当前默认音色。用户可编辑绑定。生图的模型、连接、画质和分辨率档位均取用户设置。模型选择提示词、当前授权的 I 引用和工具列出的图幅。OpenAI Images 提供像素尺寸，Chat Completions 仅提供 `auto`，由服务决定尺寸，Gemini 提供宽高比，Seedream 可在当前档位内选择方形、横向或竖向。默认 `auto` 使用该故事的设置；用户固定尺寸或宽高比后，工具只提供 `auto`。参考图上限随协议及模型显示，OpenAI Images 最多16张，Chat Completions 和 Gemini 最多14张，Seedream 最多10或14张。每轮额度取右侧“配音与生图”显示的生效来源，可以跟随全局或使用本故事自定义值。超限时返回错误。

`view_image(ref)` 是只读工具，返回文字确认，并在本批原生工具结果完整配对后追加原图。图片能力使用当前游玩模型，不能静默换用其他视觉模型。图片只按稳定短引用记录，实际请求前加载完整原图；恢复、换窗和 compact 保留引用及工具配对。`read_history` 可返回所读回复的图片引用。本轮登记的新图在正文提交后生成，不能在尚未生成时查看，也不自动触发额外剧情回合。

## 正文与收尾

- 默认分步交付。先单独调用 `begin_story({})`，[成功结果](story-tools-examples.md#begin_story)给出即将交付的段号。同批提出其他调用或多次开写时整批拒绝，返回 `MIXED_STORY_CALLS`。下一次普通剧情响应只输出新增正文，不套 JSON，不加交付标记，也不调用任何工具。
- [原生直接交付](model-api.md#原生文本工具)时，同一位置只提供 `write_story`，输入本段完整原文。一次响应只允许一个交付调用，夹带其他调用时拒收整批并停止等待续接。两种方式都要求非空白、结构完整，交付以外的文字仅作备注。收齐后程序给出已接收段数和 H 编号。
- 每轮接收 1–3 段，各段以空行合并，分享同一个 H。写完后等待回执，再按需查证、更新笔记和变量、继续开写或结束。第四次开写返回 `STORY_LIMIT_REACHED`，已收正文仍有效。
- 收到空白、截断、混有工具或格式错误的写作响应时，拒绝本段及其中的工具，停止等待用户续接。成功次数不变。换窗不消耗待写机会。
- 局部 Unicode 码点传输只在 `⟦…⟧` 内使用单个 ASCII 空格分隔的大写十六进制 Unicode 标量值。例如 `雨夜⟦6708 5149⟧。` 解码为「雨夜月光。」。每个码点至少四位，超出四位时使用实际位数，最大 `10FFFF`，代理区不可用。字面的 `⟦` 和 `⟧` 写成 `⟦27E6⟧` 和 `⟦27E7⟧`。[范围与设置](../guides/settings.md#unicode-码点传输)
- Kemini 从每次交付中分离显式自检与已启用的免责声明。启用码点模式时先解码。详见[正文交付](../design/story.md#正文交付begin_story)。

模型按原生协议自然结束。收尾检查（`TURN_NOT_READY`）、正文回调与 `STORY_FINALIZATION_FAILED` 的处理见[架构：收尾](../design/story.md#收尾)。

## 参数与数据边界

**剧情规划** `plot` 独立于 note。默认通过 `write_plot({"content":"完整阶段大纲"})` 写入。使用[原生文本工具](model-api.md#原生文本工具)时，模型直接传入大纲原文，程序将其映射到同一个 `content` 字段。会话的 `plot_enabled` 单独决定是否提供工具，默认关闭。两种输入格式都要求 1–64000 个 Unicode 码点（含端点），不能纯空白，另受 `plot_tokens` 限制（默认 8192 tokens）。当前完整版本通过 `<tavern_plot>` 提供，无需预读或来源引用。成功只返回 `saved_to_draft:true`。开启且大纲为空时，运行时拒绝收尾，要求先成功建纲。之后不要求每轮写入。

玩家接口 `PUT /api/sessions/{sid}/story/plot` 接收 `expected_revision` 和可选的 `enabled`／`content`（至少一项），空字符串清空大纲。空白故事只能改开关，改大纲须已有剧情节点。关闭时保留内容、暂停使用；修改与运行、待审核和上下文整理互斥。手动编辑后的大纲仍可由模型调整。

**参数定义**：由 [tools.py](../../src/tavern/story/tools.py) 和 [content.py](../../src/tavern/story/content.py) 的类型生成，预览和实际请求共用生成器。顶层和嵌套动作都拒绝未定义字段，JSON 类型严格校验。

**引用**：历史引用是当前分支有效的 H 编号——H52 是当前分支第 52 条消息，开场白为 H1，当前用户输入按将要占据的位置编号，与参谋 agent 和剧情界面使用同一定义。世界书引用为 L 加正整数。两者都只是导航句柄，不写入剧情。read_note、write_note、archive_note 统一使用完整笔记 key。版本、指纹、真实 ID 和短编号映射由 Runtime 保存，模型不生成也不回传。

**取值范围**

- query 为 1–1000 字符，只有 set_retrieval_query 允许空串；limit 为 1–10，默认 5。
- 历史 ref 与笔记 key 为 1–80 字符。read_history 的 ref 可为单条 H 或闭区间 `H52-H58`，区间最多 8 条，两端都须在当前分支。read_state.path 最长 200 字符。
- 笔记正文为 1–64000 字符，不能为空白，另受 note_tokens 约束；handoff 的限额见下文。
- comment 为必填的简短操作备注，1–2000 字符。patch_state 和 revise_content 的旧参数 reason 已改为 comment：新调用传 reason 会报错，提示补 comment 并删除 reason；旧调用记录保留原样。
- 新笔记键允许字母、数字、下划线、中文、斜线、连字符、空格和点。

## 叙事检索与编辑定位

`recall_lore` 与自动检索共用索引、准入、在场排除和冷却规则，允许零命中。已在窗口中的条目不重复发送，工具交流退出窗口的当轮也不再召回。每项都有 L 编号和正文开头，短条目直接给全文。标题与已在场目录可分别开关。

`read_lore_full(refs)` 始终可用，按请求顺序返回在场动态条目入窗时的全文。重复编号只返回一次，任一编号无效则整批拒绝。**只有与当前版本一致的完整正文才能作为编辑依据。** 开头预览或修改前的旧全文均不够，必要时用 `read_lore_entry` 读取当前条目。修改还需要本轮授权。

find_lore_for_edit 按标题、关键词和正文做字面定位，包括停用的普通条目；query=* 列出最多 limit 项。read_lore_entry 一次返回完整的 title/content/keys/secondary_keys/enabled，并登记该条目的读取记录。历史与笔记搜索也支持 *，但不搜索旧工具过程。

set_retrieval_query 覆盖本轮准备保存的下一轮自动检索线索：最后一次成功调用生效，query="" 清空本轮线索。线索随最终正文提交，不清除旧回合的线索，也不进入正文。成功结果只返回 saved_to_draft，不回显 query。

## 变量路径与授权更新

read_state 的范围：

- `scope="mvu"`（默认）：根对象为投影后的 stat_data；没有 stat_data 时返回 `{}`。
- `scope="full"`：全部模型可见运行时状态，包含 stat_data。
- `scope="other"`：同一状态中除顶层 stat_data 以外的字段。

path 相对所选范围，使用 JSON Pointer，空串读取整个范围，缺失路径返回 `text:"null"`。所有范围都过滤内部账本和 MVU 元数据。只有完整的 mvu 读取或 full 读取中完整的 stat_data 能作为非空变量补丁的依据；other 只用于读取其他运行时字段。

旧工具调用中的 variables／story 分别按 mvu／full 解析和回放，新工具目录只提供 mvu／full／other。替换父对象时保留隐藏字段；数组下标按模型可见项定位，由程序映射到实际存储位置。

| 目标 | 默认变量作用域的 path |
|---|---|
| 所有变量 | `""` |
| hp | `/hp` |
| items 数组首项的 name | `/items/0/name` |
| 名为 a.b 的键 | `/a.b` |
| 名为 a/b~c 的键 | `/a~1b~0c` |

patch_state.operations 为 0–100 项带类型的 JSON Patch：每项 op/path 必填，add/replace/test 需要 value（可为 null），move/copy 需要 from，remove 无其他字段。path/from 相对 stat_data；数组从 0 起，add 可用末尾 `/-`，空指针指根。既有目标、父节点和根值的限制由补丁与 MVU 校验共同检查。

- 授权回合在收尾前须至少成功一次，之后可基于最新状态继续修正草稿。
- 非空补丁需要上下文中的完整当前变量。以下都有效：完整的 mvu 读取或含 stat_data 的 full 读取、工具参数中的完整根值、能由完整读取加成功补丁准确还原的当前值。局部变量、过期值和无法还原的脚本变化不算。缺少当前版本时先 `read_state(path="",scope="mvu")`。
- `operations=[]` 直接确认无变化，不调用补丁阶段的脚本，同样满足本轮变量任务。
- 补丁失败时恢复脚本镜像并允许修正重试；恢复失败则终止回合。
- 路径错误时给出纠正建议，不自动改写路径；stat_data 中真实存在的同名嵌套键仍合法。

变量规则以本轮固定的完整 mvu_rules 快照提供，规则本身不扩大权限。patch_state 的定义不随本轮授权变化，以保持请求前缀稳定；关闭 patch_state 后不能更新变量。关闭 read_state 不影响 patch_state：已有完整当前版本或提交空补丁时仍可执行。

## 设定编辑与读取记录

read_character.ref 和 set_character.field 的白名单为 name、description、personality、scenario、mes_example、system_prompt、post_history_instructions；每次读取一个完整字段，缺失返回 null。世界书可独立定位和单条读取；不提供整卡、整本、开场白或扩展的读取。

revise_content 接受 1–100 项受限动作和 comment：

| op | 参数 | 规则 |
|---|---|---|
| set_character | field、完整文本 value | 上下文没有该字段的完整最新内容时先读取；可清空可选字段，name 必须有效。 |
| add_lore | entry | 必填非空白 title/content，可选 keys=[]、secondary_keys=[]、enabled=true；不需预读。 |
| update_lore | ref、非空 changes | 上下文没有该条目的完整最新正文时先读取；可改 title/content/keys/secondary_keys/enabled，不能传 null，省略的保持不变。 |
| remove_lore | ref | 上下文须有该普通条目的完整最新正文，否则先读取。 |

- 整批在副本上校验并应用，失败不改变内容或读取记录。成功时在 characters、entries 中返回每个新增／修改目标的完整最终视图（同一目标只返回一次），删除项列入 removed_refs，新增引用列入 added_refs。
- 修改依据：自动注入、完整工具结果、模型自己在工具参数中写出的完整当前文本都算，同窗口内跨回合可沿用。带标题的自动注入按当前配置展开后的完整块核对，不能靠删去任意首行来认定正文完整。目标改变、删除或原文退出上下文后重新核对，没有当前版本时才须读取。读取工具关闭不妨碍依据充分的修改。
- 只开放普通叙事条目（含停用条目）。脚本、HTML 执行入口、mvu_rules、传统 InitVar 和执行配置受保护，也不能借新文本引入执行内容。无关字段、开场白和扩展保持原样。身份、别名、数组位置和原配置由程序维护，工具不接受整卡替换或任意 JSON Patch。

本轮 `allow_content_edit` 授予设定写入权限，`automatic`／`review` 决定实际修改的保存方式；角色系统及后置字段沿用同一权限。读取与写入工具分别启停：已有目标的完整当前内容仍在上下文中就可以修改，缺少依据时须先启用相应读取工具并补读。新增普通条目直接按参数和权限校验。

## 记忆与换窗

write_note.kind 为 fact、hypothesis 或 plan。事实须给出当前分支有效的 H 来源（包括当前输入和已交付的正文草稿），最多 50 个，无需预先搜索或读取。程序只校验来源属于当前分支，语义是否支持结论由模型判断。其他类型可省略来源，提供时同样校验。来源存储不可变的消息身份；修改输入后的整轮重试与版本切换各用自己的笔记快照。

write_note 完整替换内容。覆盖已有键或用 archive_note 归档前，其完整当前正文须已在上下文中，否则先 read_note；工具参数中自己写出的完整正文也算，写入成功后不必再读。新 key 无需读取，写入归档键会重新激活。目录和搜索摘要不算完整正文。archive_note 只把笔记从普通搜索中隐藏，不删除笔记、历史或旧分支，read_note 仍能读取。模型结果不携带笔记 revision。

**旧版撤回正文的兼容**：恢复旧版已撤回正文的进度时，search_notes 和 read_note 仍能查到引用该正文的笔记，保留其 H 引用，并返回“正文已撤回、需重新核对”的 notice；read_note 关闭 include_metadata 时也保留此提示。重新交付前，该 H 位置不能用 read_history 读取，也不能作为 write_note 的新来源；重新交付沿用同一 H 位置和身份。

handoff 以最新运行时记忆和最近成功写入中较新的一份为准，失败提案不算当前记忆。它由章节和当前交接组成，结构见[handoff 章节](../design/story.md#handoff-章节)。new_context 的 `handoff` 可省略或为 `null`（默认），表示沿用当前交接，内容、版本和来源指纹都不变；需要更新时才传入，结构与 write_handoff 的参数相同：

- `chapters`：0–10 个按顺序执行的操作，C 编号指本次调用前的编号。
  - `add` 通常只给标题和要点，起点自动接在上一章之后。省略 `through` 时，new_context 覆盖到最后一条退出消息，write_handoff 覆盖到最后一条已提交消息；只有主动按语义分章时才用已知 H 填写 `through`。一次调用中省略终点的 add 应放在其他 add 之后。
  - `revise` 改写一章的标题和要点，范围不变；`merge` 把 2–10 个相邻章节合并为一章，范围取并集。
  - title 为 1–80 字符，每章 1–20 条要点。
- `current`：1–30 条要点，整体替换当前交接。
- 每个要点的 `text` 为 1–2000 字符，`kind` 为 fact（默认）或 inference。`refs` 可省略（默认 `[]`），需要精确回查时最多可填 50 个 H 引用或闭区间。章节要点的引用须落在本章已提交的原文范围内。`current` 可引用 `read_history` 当前能读取的消息，包括本轮用户输入和已接收的 AI 正文。正文首段接收后即可使用回执中的 H，追加各段共用该 H。文风、角色资料或指令可直接写进交接。
- 限额：当前交接 handoff_tokens（默认 8192），单章 chapter_tokens（默认 2048），全部章节 chapters_total_tokens（默认 16384），均按渲染后的文本计数。章节总量超限返回 CONTENT_LIMIT，提示合并最旧的相邻章节。
- `keep_recent` 的范围是 0–12 条，默认 2。从窗口状态中“原始历史”的最后一条已提交消息向前数，再向前扩展到完整交流。本轮用户输入与已接收正文单独保留，两者都不占这个数。只要求章节覆盖实际退出的原文，全部历史保留时可沿用空交接。覆盖不足时返回 HANDOFF_COVERAGE，此时可补齐章节或增大 `keep_recent`。

成功结果返回 `chapters`：当前每章的 C 编号、标题和范围，供同一窗口内后续 revise／merge 使用。旧工具交换整体退出，必要结论应写入记忆。

例：H1 为开场，H2–H7 为三组用户／AI 交流。选择 `keep_recent: 1` 时，最后一条 AI 回复会连同前一条用户消息一起保留，即 H6–H7，章节只需覆盖 H1–H5。现有章节已覆盖时直接调用 `{"keep_recent":1}`，无需重写 handoff。

用户界面只读展示 handoff；手动换窗接口见[架构：handoff 章节](../design/story.md#handoff-章节)。

**批次规则**：new_context 必须单独调用，任何包含它的多工具批次都在执行前整体拒绝（普通状态也是如此）；强制换窗时其他工具和正文也被拒绝。普通工具批次按顺序逐项执行，单项失败不回滚此前成功的项；revise_content 内部的动作批次仍是原子的。

全局设置 `story.tools.parallel_tool_calls` 默认 true，单次响应最多 32 个工具调用；超过时整次响应按 TOOL_PROTOCOL_INVALID 停止，其中工具都不执行，运行时限与请求额度照常生效。续接时移除失败的调用及结果，保留同响应的正文和成功调用，成功工具不重跑。设置关闭时，多业务工具批次中未执行的工具全部返回 PARALLEL_TOOL_CALLS_DISABLED，不产生新的草稿写入，模型应逐次调用。这一限制由运行时统一校验，不依赖服务商是否支持或遵守原生参数；它也不限制 patch_state、revise_content 内合法的多项 operations。

## 返回格式与错误恢复

成功结果统一为：

```json
{"ok":true,"data":{"saved_to_draft":true}}
```

失败结果统一为：

```json
{"ok":false,"error":{"code":"READ_REQUIRED","message":"非空补丁前须完整读取最新变量","retryable":true,"next_action":"调用 read_state，使用默认作用域及空 path。","patch_state_completed":false}}
```

- 参数错误直接指出实际字段位置和修正要求；集合超限时同时报告实际项数。
- 只有需要了解对象或操作结构才能修正时，才在顶层返回 expected_parameters：以出错字段路径为键，附该结构的自包含 schema，不附无关字段或整个工具定义。
- 业务校验直接说明规则，不回显输入或校验器内部信息。
- patch_state 的错误在 error 内另带 patch_state_completed，表明失败是否发生在本轮已有一次成功提交之后。
- 错误与结果都先做模型数据投影，不暴露真实身份和指纹；错误分类来自显式异常，不解析报错文案。

以下情况终止回合，记为诊断事件，不作为可重试的工具结果返回：非法 JSON、非法工具序列或单次超过 32 个调用（TOOL_PROTOCOL_INVALID），正文回调或最终校验失败（STORY_FINALIZATION_FAILED），调用额度耗尽（BUDGET_EXHAUSTED），总时限耗尽（TIME_BUDGET_EXHAUSTED），提供商异常（PROVIDER_ERROR），不完整回复（PROVIDER_INCOMPLETE），脚本恢复失败（SCRIPT_RESTORE_FAILED）。其他运行异常记为 RUNTIME_FAILURE。

## 请求预算与草稿生命周期

- `max_steps` 默认 24，范围 1–100（含两端），按工具循环的模型请求计数，包括工具续答、本地换窗和正文交付后的续答。云端整理另记用量。分步交付的开写、正文、收尾分别计一次。直接交付的正文和收尾分别计一次。
- `max_duration_seconds` 默认 900 秒，范围 30–7200 秒（含两端），覆盖整次运行。
- 额度或时限耗尽时返回 `BUDGET_EXHAUSTED`／`TIME_BUDGET_EXHAUSTED` 并保留进度；用户明确继续时取得新额度和时限，保留成功工具、正文和变量任务状态。换窗不重置额度。
- 正文与模型结束状态分开保存；已满足业务要求的自然结束可直接在本地重试收尾。

| 情况 | 正式剧情 | 草稿与恢复 |
|---|---|---|
| 正文、脚本处理及审核完成 | 原子提交 | 正文、笔记、变量、设定一起生效。 |
| 生成失败、预算耗尽、取消或中断 | 不变 | 保留进度；只能续接本会话最新且输入／授权一致的可恢复回合，成功工具不重跑。 |
| 等待审核 | 不变 | 整轮保持待提交。 |
| 明确拒绝审核，包括取消待审核回合 | 不变 | 清除 pending、draft、preview 和可续接进度，保留过程记录；续接接口拒绝恢复。 |
| 输入或授权改变 | 不变 | 以新请求重新开始，不复用旧草稿。 |

回合接口返回 resumable 和 resume_failures。resumable 表示当前回合有可恢复进度，实际提交时仍检查它是否为最新回合、版本是否匹配；resume_failures 是连续续接失败的次数。前端只在用户点击“继续本轮”时续接，且要求变量／设定授权一致；“重新开始本轮”和“重新生成”都发起不带 resume_turn_id 的新请求。

`tools/export_story_tools.py` 从运行时定义读取工具描述和错误码表。示例请求与预期返回保存在脚本的 `EXAMPLES` 中，运行脚本即可更新[工具描述与调用示例](story-tools-examples.md)。

## 交互图形 `present_ui`

普通对话可在工具页显式启用，默认关闭；Kemini 实验对话始终不提供。参数为 `{"spec": {...}}`，采用 json-render 标准的 `root/elements/state` 结构；`Stack`、`Text`、`Button`、`Scene` 是本项目注册的受控组件，不是上游通用的内置组件集。完整参数和数字单位由工具描述公开，后端以 `story/visuals.py` 的类型校验为准。

**规格限制**

- 每轮最多成功接收 3 份完整 Spec，失败不占次数。
- 每份最多 40 个元素、1–3 个 Scene，每个 Scene 1–100 个图元。元素必须组成单根树，不接受孤立、重复或循环引用。
- 画布固定 768 CSS 像素宽，高度必填，为 240–600 CSS 像素；坐标是含边界 0–100 的画布百分比。宽高比由高度决定，宽屏和放大窗口中居中显示、不拉伸。
- 图元包括矩形、椭圆、线段、2–30 点的折线/多边形和文字；设置 `showFor` 的图元只在对应的本地选择状态下显示。
- 绘图数据不携带剧情数据库身份。

**交互**：界面状态只有 `selection` 和 `detail`。按钮顶层的 `on.press` 使用 1–3 个受限动作：`setState` 只能写这两个本地路径，`composeDraft` 只向主输入框追加文字并保留已有草稿。图形不能写世界状态、加载 URL、执行脚本或调用模型；推测的关系须以虚线和文字明确区分。用自然语言要求改图会产生新回复，不更新历史原件。

**显示顺序**按成功接收正文和 `present_ui` 的先后确定。可在段间插入图形。开写动作本身不占正文位置。

**存储与读取**

- 成功调用的工具参数是唯一的持久来源，结果只确认草稿已接收，不回显 Spec。完整工具交换随回合审核、提交、失败恢复、版本和分支处理。
- 图形通过校验后立即作为未提交预览渲染，刷新和续接时从成功工具记录恢复；本轮提交前，图形不会单独成为已保存产物。历史窗口内保留完整参数，不为节省 tokens 截断图形。
- 界面依据成功工具记录，只为确有图形的可见回复按帧合并请求 `POST /api/sessions/{sid}/story/visuals`。请求为 `message_ids`（1–100 条），只返回当前可见版本中结果明确成功的调用。
- 响应的 `messages[mid]` 含 `specs` 和 `order`：`specs` 是按成功调用顺序排列的完整 Spec；`order` 是 `story` / `visual` 标记序列，两种标记分别依次消费正文段与 Spec。失败调用不占位置，调用身份复用仍按各自的配对结果判断。
- 界面使用消息的最终显示正文，不重读或重放原始交付内容。成功正文段数与现存分段不一致时，保留完整显示正文，在末尾展示图形，并明确提示无法恢复原来的穿插位置。

## 错误码（由源码生成）

`retryable=true` 表示处理 `next_action` 指出的原因后可再次调用。

| code | 可修正重试 | 默认 next_action |
|---|---|---|
| `STORY_LIMIT_REACHED` | 否 | 完成必要收尾后结束。 |
| `STORY_ALREADY_RECEIVED` | 否 | 保留已接收的正文，继续必要工具或正常结束回复；不要再次提交正文。 |
| `UNKNOWN_TOOL` | 是 | 使用本轮工具目录中的名称。 |
| `PERMISSION_DENIED` | 否 | 遵守本轮授权；需要时由用户调整工具开关或授权。 |
| `INVALID_ARGUMENTS` | 是 | 按参数定义修正后重试。 |
| `INVALID_REFERENCE` | 是 | 重新搜索或读取当前分支中的有效引用。 |
| `READ_REQUIRED` | 是 | 在当前窗口完整读取最新目标后重试。 |
| `INVALID_PATH` | 是 | 使用 JSON Pointer；变量路径相对于 stat_data，如 /hp，不是 stat_data.hp 或 /stat_data/hp。不要自动删除真实同名键。 |
| `PATCH_VALIDATION_FAILED` | 是 | 核对最新变量与 MVU 规则，修正补丁后重试。 |
| `CONTENT_LIMIT` | 是 | 精简本次写入内容后重试；不能截断读取的原文。 |
| `PROTECTED_TARGET` | 否 | 仅修改工具公开的业务字段；程序内部字段与执行配置不可修改。 |
| `MIXED_STORY_CALLS` | 是 | 本批次未执行任何工具。请先完成其他操作，再单独调用 begin_story。 |
| `MIXED_CONTEXT_CALLS` | 是 | 本批次未执行任何工具；单独调用 new_context。 |
| `PARALLEL_TOOL_CALLS_DISABLED` | 是 | 每次回复只提出一个工具调用，等待结果后再继续。 |
| `CONTEXT_ROLLOVER_REQUIRED` | 是 | 单独调用 new_context 后继续本轮。 |
| `HANDOFF_COVERAGE` | 是 | 补齐实际退出范围的章节，或增大 keep_recent 保留未归档的完整交流，再单独调用 new_context。 |
