# 角色卡数据格式

新草稿使用 Character Card V2，`spec` 为 `chara_card_v2`，正文字段在 `data` 下。导入的 V3 卡也可使用 `data` 包装。未包装的卡从根对象读取，不能仅凭存在 `data` 字段判断。编辑路径以 `overview` 返回的根路径为准。

## 路径与编辑

- 包装卡路径为 `/data/<字段>`，未包装旧卡为 `/<字段>`。JSON Pointer 中 `~` 写作 `~0`，`/` 写作 `~1`；数组下标从 0 开始，`/-` 表示追加。读取结果中的 `@D` 短编号直接用在路径里，由程序恢复为原键。
- `add` 要求父节点存在，可在同一批补丁先创建父对象。新增缺失键和用 `/-` 追加数组项可以直接操作。修改已有字段时，完整读取目标后使用 `replace`。
- 世界书 `entries` 可能是数组，也可能是以键索引的对象。制卡工具在 `entries/-` 追加时保留原容器形态，为对象分配独立新键。新条目省略 `id`。原样搬运用 `transfer_document`，正文微调用 `edit_document_text`。

## 顶层字段

| 字段 | 类型 | 游玩时的去向 |
|---|---|---|
| `name` | 文本 | 角色名称；未提供非空 `nickname` 时作为 `{{char}}` 的展开值 |
| `nickname` | 可选文本 | 非空时优先作为 `{{char}}` 的展开值 |
| `system_prompt` | 文本 | `<card_system_prompt>`，固定资料区第一块 |
| `description` | 文本 | `<card_description>`，紧随其后 |
| `personality` | 文本 | `<card_personality>`，描述之后 |
| `scenario` | 文本 | `<card_scenario>`，性格之后 |
| `mes_example` | 文本 | `<card_mes_example>`，用户角色资料之后、剧情之前 |
| `post_history_instructions` | 文本 | `<card_post_history_instructions>`，历史和当前输入之后 |
| `first_mes` | 文本 | 界面和文档目录中的开场 1（默认），`set_opening.index=0` |
| `alternate_greetings` | 文本数组 | 界面的开场 2 对应数组下标 0、`set_opening.index=1`，其后依次递增。用户只选一个开场作为第一条 assistant 剧情 |
| `character_book` | 对象 | 世界书，条目按下文规则准入 |
| `extensions` | 对象 | 只解释已支持的扩展：`regex_scripts`、Tavern Helper 脚本、世界书条目的 `terrarium.purpose` 等 |
| `creator_notes`、`creator`、`tags`、`character_version` | 文本／数组 | 卡片信息，不进入游玩请求 |

非空字段才注入，宏展开后完整发送。标签只标识字段来源，运行时不附加用途说明，字段里写什么由作者决定。上表是游玩请求的字段顺序。固定资料区内容变化会让请求前缀失效，详见 `story.md`。

## 宏

`{{char}}` 在发送时优先展开为非空 `nickname`，否则使用 `name`；`{{user}}` 展开为用户角色名。写卡时保留宏的字面形式。变量宏见 `runtime-guide.md`。未知宏原样保留。

## 世界书条目

用户世界书库中的独立世界书是卡片的子集：文档只有 `name` 和 `character_book` 两个顶层字段，没有 `data` 包装，条目字段、用途和召回规则与卡内世界书相同。它的路径从文档根开始，如 `/character_book/entries/-`，以 `overview` 返回的 `root` 为准。

一个条目的完整示例及追加操作：

```json
[{"op": "add", "path": "/data/character_book/entries/-", "value": {
  "comment": "人物·莉娅",
  "keys": ["莉娅", "红发剑士"],
  "content": "莉娅（红发剑士）：林默的旧日战友，现为追杀令的执行者。……",
  "enabled": true,
  "constant": false,
  "insertion_order": 100
}}]
```

运行时读取的字段：

| 字段 | 默认 | 作用 |
|---|---|---|
| `keys` | — | 主关键词，任一命中即成为候选 |
| `secondary_keys`、`selectiveLogic` | 空、0 | 次级关键词非空时追加条件：0 任一命中，1 并非全部命中，2 全部未命中，3 全部命中。V2 的 `selective` 只为其他前端保留，本项目以 `secondary_keys` 是否为空为准 |
| `content` | — | 常驻叙事条目发送全文。动态命中先给 L 编号和正文开头，短条目直接给全文 |
| `comment` | 空 | 优先采用的条目标题，用于界面、诊断和默认开启的标题检索／注入；含 `[InitVar]` 的条目参与初始化、不进入普通叙事检索，标记 `mvu_rules` 后也向授权变量任务提供（见 `runtime-guide.md`） |
| `name` | 空 | `comment` 为空时使用的标题；是否参与检索由“条目标题参与检索”控制 |
| `enabled` | true | 关闭后不注入 |
| `constant` | false | 常驻条目，每轮注入，不经检索，不占新增名额 |
| `insertion_order` | 100 | 同级排序，数值小的在前 |
| `probability`、`useProbability` | 100、true | 命中后的注入概率（百分比） |
| `scan_depth` | 4 | 关键词扫描最近几条消息，另加当前输入 |
| `caseSensitive` | false | 区分大小写 |
| `matchWholeWords` | false | 按整词匹配。中文关键词前后通常是文字，开启后几乎无法命中 |
| `use_regex`，或写成 `/pattern/flags` 的关键词 | — | 正则关键词，使用简单模式 |
| `excludeRecursion`、`preventRecursion` | false | 不被递归激活；正文不激活其他条目 |
| `position`、`depth`、`role` | — | 注入位置，生效方式见 `story.md` |
| `extensions.terrarium.purpose` | `narrative` | 本项目的条目用途，`narrative` 为叙事设定，`mvu_rules` 为 MVU 变量规则 |

其他前端导出的这些字段常放在条目的 `extensions` 中，运行时合并读取，原样保留即可。`matchWholeWords`、`excludeRecursion`、`preventRecursion`、`caseSensitive` 也接受 SillyTavern 的 `match_whole_words`、`exclude_recursion`、`prevent_recursion`、`case_sensitive` 写法，顶层和 `extensions` 均可读取。已有 camelCase 优先，同一拼写以 `extensions` 为先，`false` 和 `null` 不回退到别名（`null` 按默认关闭处理）。修改时保留已有字段位置与拼写，不添加相互矛盾的同义字段；有多个同义字段时应同步修改。

导出角色卡时，Runtime 按上述优先级保留这四个开关的生效值，只输出 `extensions` 下的 snake_case 字段，清除顶层和扩展中的重复别名；未配置的字段不补默认值。本地保存的原稿不受导出转换影响。

## 召回规则对写法的影响

1. 关键词扫描最近消息与当前输入；BM25 和可选的向量通道也提供候选，最终都须通过准入。
2. 关键词准入：显式正则命中可作为依据；普通关键词须至少两个字符，并且命中条目主体或不是高频通用词。主体取参与检索的条目标题（`comment` 优先、`name` 兜底）与正文第一行；同一关键词出现在至少三个条目且占条目总数超过 10% 时视为高频通用词。因此，不在标题或首行的罕见两字词也可通过这一关。通过关键词准入仍须满足后续规则；BM25 和向量通道也可独立提供候选。正文第一行宜写明主体及常用称呼，例如“莉娅（红发剑士）：……”。
3. 单个英文字母的关键词需要开启 `matchWholeWords`；1–2 位英文或数字按整词匹配。
4. 每轮默认最多新增 5 条，常驻条目不计入。长条目把主体和适用情境写在开头，方便剧情模型判断是否用 `read_lore_full` 按编号展开全文。
5. 递归默认一层：已准入条目正文里的关键词可以再激活条目，仍须与当前情境相关。
6. 已注入的条目随所在对话保留，这段对话退出窗口后才进入冷却。
