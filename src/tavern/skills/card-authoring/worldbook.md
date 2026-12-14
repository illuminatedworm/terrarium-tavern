# 编写与修订世界书

每条讲清一件事。标题和正文首行写明主体及常用称呼。动态条目可能零命中，开局必需的前提写在稳定可见的字段。跨场景始终需要的少数规则可设常驻。多张卡共用的设定适合独立书，告知用户如何挂载，不要在两处复制。

## 写入位置

独立书只有 `name` 和 `character_book`。根据概览的 `root` 选路径。下例适用于包装卡，独立书和未包装卡去掉 `/data`。用 `patch_draft` 追加条目，父对象必须存在。`entries/-` 适用于数组和对象，省略新条目身份。

```json
[{"op":"add","path":"/data/character_book/entries/-","value":{
  "comment":"人物·莉娅",
  "keys":["莉娅","红发剑士"],
  "content":"莉娅（红发剑士）曾和林默一起守城，现奉命追捕他。她希望在巡队赶到前听他的解释。",
  "enabled":true,"constant":false,"insertion_order":100
}}]
```

## 决定条目怎样生效

| 字段 | 写法与影响 |
|---|---|
| `comment`、`name` | 标题优先取 comment，空时取 name。标题是否参与检索取决于用户设置。 |
| `content` | 正文。动态长条目先给编号和开头，开头写清适用情境。 |
| `extensions.terrarium.purpose` | 默认 `narrative` 为叙事资料，`mvu_rules` 为变量规则。初始化和规则另见 `variables.md`。 |
| `enabled`、`constant` | 默认启用、非常驻。关闭后退出普通叙事。标题含 `[InitVar]` 的条目无论启停都参与初始化，不进普通叙事；兼标 `mvu_rules` 时也提供给授权的变量任务。 |
| `keys` | 主关键词数组，任一命中可提供候选。用会自然出现的全名、别称和专有词，避开单字和“城市”一类泛词。 |
| `secondary_keys`、`selectiveLogic` | 次级词数组非空时追加条件。0（默认）任一命中，1 并非全部命中，2 全部未命中，3 全部命中。不能只依赖 `selective`。 |
| `position`、`depth`、`role` | 不能指定剧情楼层。常驻按条目顺序，动态贴近触发处。role 可影响消息角色。 |
| `scan_depth`、`insertion_order` | 默认扫描最近 4 条消息加当前输入，同级排序默认 100，小值优先。 |
| `probability`、`useProbability` | 注入概率默认 100%，默认开启概率判断。 |
| `caseSensitive`、`matchWholeWords` | 默认关闭。中文词两侧常有其他文字，开启整词匹配前应核对。正则关键词支持 `use_regex` 或 `/pattern/flags`。 |
| `excludeRecursion`、`preventRecursion` | 默认关闭。前者阻止被递归激活，后者阻止正文递归触发其他条目。 |

例如只在提到码头且同时提到夜间和涨潮时适用，就写 `"keys":["码头"],"secondary_keys":["夜间","涨潮"],"selectiveLogic":3`。必要的剧情条件还应写在正文中。关键词、文本相关性和可选的向量检索都能提供候选，仍须通过准入。避免依赖固定的召回数量或多层递归。

## 查“改了却没用”

先读 `raw`，对照实际生效的正文与属性。非 null 的 `extensions.content` 即便为空字符串也会覆盖顶层正文。同名字段通常以扩展中的非 null 值为先。上述四个大小写、整词和递归开关同时接受蛇形写法，优先驼峰，同一拼写以扩展为先；明确的 false 或 null 不回退到别名。保留已有位置和拼写，同义字段并存时同步修改。核对启停、用途、条件和实际挂载的版本。
