# 兼容矩阵

一张卡能导入，只说明格式可解析。排查时分开检查卡片原文、模型实际收到的内容、界面显示和脚本回调。脚本与变量的提交规则见[剧情执行约定](../design/story.md#权限与执行边界)。

| 能力 | 支持范围与限制 |
|---|---|
| V1／V2／V3 JSON | 保留原对象与未知字段。名称须为非空文本，候选开场须为文本数组 |
| PNG | 校验 CRC。读取 `tEXt` 中的 `chara` 或 `ccv3`，两者同时存在时优先 `ccv3`。导出写入本卡文档与 `chara-ext-asset_:` 资源，保留无关 PNG 数据块 |
| CHARX | 读取根目录的 `card.json` 与内嵌资源。检查文件路径、重复路径、条目数与解压大小 |
| 世界书 | 支持卡内世界书与[独立 JSON 世界书](worldbooks.md)。常驻叙事条目完整注入，动态条目先给带编号的开头，按需读取冻结全文。支持关键词、次级条件、概率、递归与冷却，旧持续字段保留但不执行 |
| 正则 | 使用 JavaScript `RegExp`。按顺序处理，支持 `placement`、`minDepth`、`maxDepth` 和显示／模型通道 |
| 角色提示词 | 角色资料、角色系统提示、历史后提示和示例按剧情上下文规则处理。开场是首条剧情消息 |
| 宏 | 支持 `{{char}}`、`{{user}}`、`getvar`、`getglobalvar`，以及 Helper 的 `get`、`format`、`format_quoted` 变量宏。未知宏保留 |
| Markdown | 剧情阅读与「分享对话」使用 GFM 和东亚文字强调扩展。角色卡编辑预览使用标准 GFM，故事导出保留原文 |
| HTML | 原始 HTML 和代码块共用结构解析。多个界面及前后、夹在中间的正文分别保留，完整 head／body 按 HTML 文档处理。每个界面使用独立沙箱 iframe |
| 角色脚本与消息回调 | 后台按回合重建脚本和需要回调的消息页面，按顺序等待回调完成。脚本不能取得宿主密钥，`generate` 和 `generateRaw` 会报错 |
| MVU | 使用固定版本的变量更新与 Schema 核心。支持 `stat_data`、初始化、变量事件与旧事件名别名，以及 `set/add/insert/delete/move` 和 JSON Patch。上游更新错误会阻止提交 |
| 外部模块 | 下载后按哈希缓存，使用 esbuild 离线打包能静态解析的浏览器模块。CSS 的 `url()`、`@import` 和字体可递归缓存 |
| 中途系统指令 | 普通请求保留适配后的角色。Google GenAI 只接受开头连续的 `system`，不支持的中途角色在发送前报错。Kemini 实验剧情另按保序规则处理，见[消息适配](message-adapter.md) |

## 导入与导出

单个角色卡文件上限为 32 MiB。CHARX 解压后总大小也不得超过 32 MiB，最多 2,048 个条目。编辑后的文档还要通过 JSON 大小和结构校验。

- 世界书 `entries` 可用数组或对象。每条须为对象，若有 `extensions` 也须为对象。生效的 `keys`、`secondary_keys`（兼容 `key`、`keysecondary`）须为数组，`content` 须为文本。单个关键词也要写成 `["雾港"]`。这三项中的 `null` 视为未填，所有来源都未填时取空数组或空文本。详见[条目字段的兼容读取](retrieval.md#条目字段的兼容读取)。
- `extensions.tavern_helper` 接受对象或键值对列表。`scripts`、分组内的 `scripts` 和旧版 `TavernHelper_scripts` 使用数组。有新旧两套字段时，优先采用 `tavern_helper.scripts`。
- 导出会把 `matchWholeWords`、`excludeRecursion`、`preventRecursion`、`caseSensitive` 统一写为 `extensions` 下的 `match_whole_words`、`exclude_recursion`、`prevent_recursion`、`case_sensitive`。读取时优先驼峰拼写，同一拼写优先取扩展字段。导出保留生效的 `false` 或 `null`，去掉重复同义字段，缺失项不补默认值。本地原稿不变。
- 在制卡对话更换 PNG 头像时，新图附带的角色卡资料不会带入草稿。导出的 PNG 使用正在编辑的卡片及其资源。移除头像则改用 JSON，CHARX 卡的头像仍由内嵌资源声明。

## 东亚文字强调

剧情 Markdown 参考 [CommonMark 提案](https://github.com/commonmark/commonmark-spec/pull/839)。星号紧邻符合条件的东亚字符时，可跨标点开启或闭合斜体、粗体和粗斜体，如 `他说**找到了！**随后起身`、`語**(ABC)**語`、`**(Markdown)**을`。星号内侧仍须紧贴内容，下划线沿用 GFM。

## 脚本权限

书架卡的脚本权限用于新建对话。含角色脚本的卡未授权时，开局页会提示启用。已有对话单独保存权限，可在右侧 MVU 页启用，或在会话设置中开启、关闭。修改立即保存，不重演初始化，也不改写剧情与变量。分支继承后各自调整。制卡 agent 另存副本时，若原卡仍在书架，沿用原卡当前的脚本权限。

关闭权限后，带脚本的界面显示「面板已暂停」。纯 HTML／CSS、文字和 Markdown 状态栏仍可展示。需要执行角色脚本的操作可能提示先启用权限。

**展示页面和后台回调使用不同的执行环境。** 同一段 HTML 的展示脚本与后台消息脚本各自运行，不能依赖两边共享变量或 DOM。

| 接口 | 前端展示 iframe | 后台回合脚本 |
|---|---|---|
| `getVariables`、`getAllVariables`、`Mvu.getMvuData` | 读取展示快照与楼层变量 | 读取本次操作的变量镜像 |
| `getChatMessages` | 可同步读取该页面持有的历史 | 历史页面按需读取楼层。本轮收尾时新建的消息页面还可读取待提交的最新楼层 |
| `getWorldbook`、`getLorebookEntries` | 不下发完整世界书，读取结果为空数组。拿到书名不代表能读取条目 | 读取本次操作的世界书镜像 |
| 变量、消息和世界书写入 | `replaceVariables`、`Mvu.replaceMvuData`、`setChatMessages`、`replaceWorldbook`、`setLorebookEntries` 等会在改动本地镜像前拒绝 | 在回合镜像中处理。消息接口不直接改写已提交正文。世界书改动受本轮设定授权与提交校验约束 |

变量 API 同时提供全局函数和 `TavernHelper` 命名空间。`chat`、`message`、`character`、`script`、`global`、`preset`、`extension` 等作用域都隔离在当前会话分支。`getAllVariables` 按顶层键覆盖，后来的同名对象或数组整体替换旧值。

楼层从 0 开始。`getChatMessages` 支持数字、负索引、`latest` 和简单范围，返回角色、原文、变量和标识。旧示例中的 `data` 仍可读取消息变量。省略 `message_id` 时默认取最后一层，读取当前界面所属楼层请显式传 `getCurrentMessageId()`。

### WebRTC 与来源隔离

- 受控桌面窗口及支持文档起始注入的 Android WebView 在文档和子文档执行脚本前禁用 WebRTC，覆盖嵌套的 `srcdoc` 和 Blob／Data 文档。普通桌面浏览器没有这层起始注入。
- 卡片面板使用不透明来源沙箱。Android 后台页面也通过响应 CSP 的 `sandbox allow-scripts` 使用不透明来源，限制跨来源访问。
- **Android System WebView 缺少 `DOCUMENT_START_SCRIPT` 时，请先更新 WebView。** 前端会暂停脚本面板，后台也不能创建需要这一能力的隔离页面。后台还要求 `WEB_MESSAGE_LISTENER`。已保存的脚本开关不会被改写。静态展示仍可用，涉及脚本、正则或 MVU 的操作若需要打开后台页面，可能在执行时报错。

## MVU 数据与显示的分工

MVU 管理 `stat_data`。展示可用普通文字、Markdown 或 HTML。若 `hp` 为 `[45, "生命说明"]`，可写 `生命：{{format_message_variable::stat_data.hp.0}}`，JSON Patch 用 `/hp/0` 改数值。若 `hp` 直接存数字，路径改为 `stat_data.hp` 和 `/hp`。读取数组整体会得到完整数组，程序不猜测它是说明对还是物品列表。

`get_*_variable` 保留字符串原文，其他值输出 JSON。`format_*_variable` 保留字符串原文，其他值输出 YAML，并沿用行首缩进。支持 `message`、`chat`、`character`、`preset`、`global` 作用域及带引号的方括号路径。缺失值为 `null`，`0`、`false` 和空数组仍是有效值。宏递归隐藏 `$` 前缀字段，模型侧还过滤初始化记录、Schema 和内部缓存。

消息中的宏读取该消息快照，独立侧栏面板读取最新快照。含已识别 MVU 读取脚本的界面移到右栏，其他文字、Markdown 和 HTML 留在原位。若整条消息都移入右栏且 MVU 页未打开，原位会显示入口。实际页面、消息回调和制卡 agent 的 `test_draft` 共用内容拆分规则。

剧情模型通过变量工具提交补丁，每次单独调用 `begin_story` 后再输出一段正文，每轮可交付 1–3 段，合成一条回复。非空变量补丁触发 MVU 事件。`MESSAGE_RECEIVED` 只在正文和变量草稿就绪、开始收尾时触发一次。正文交付、过程说明、网络结束和预览重放不触发该事件。异步回调完成后才提交。依赖旧触发时机的卡片，请把变量专用逻辑改挂 MVU 事件，按消息计次的逻辑继续使用 `MESSAGE_RECEIVED`。详见[正文交付](../design/story.md#正文交付begin_story)。

接口参考有 [MVU 教程](https://github.com/MagicalAstrogy/MagVarUpdate/blob/master/doc/tutorial.md)、[酒馆助手变量 API](https://github.com/N0VI028/JS-Slash-Runner/blob/c0196caee03955aa39e00db1a2623b2591bd3c6f/src/function/variables.ts)和[变量宏](https://github.com/N0VI028/JS-Slash-Runner/blob/c0196caee03955aa39e00db1a2623b2591bd3c6f/src/function/macro_like.ts)。本项目独立适配这些接口，依赖父页 DOM、ST 内部模块、STscript、完整 `getContext()` 或未编译框架源码的卡片需另行改写。

## 运行环境限制

### 面板资源与生命周期

纯 HTML／CSS 面板禁用脚本，不加载 SDK 或 MVU 核心。脚本面板先加载兼容 SDK，调用异步 `Mvu.parseMessage` 时才加载固定核心。请通过公开 `Mvu` API 调用。前端共享不可变历史并按需解析。前端展示解析和后台 HTML 拆分各缓存最多 128 项、16 MiB，前者按字符串估算，后者按 UTF-8 大小计。权威状态保存在快照中。

复杂面板可以用以下项目扩展逐项声明能力。

```html
<meta name="tavern-capabilities" content="display-only live-state suspend shared-assets">
```

| 声明 | 适用条件 |
|---|---|
| `display-only` | 页面只负责显示与交互，后台跳过该页面。需要初始化、变量回调或其他后台副作用的页面不可声明 |
| `live-state` | 模板不变时复用 iframe。收到 `eventOn('tavern_state_updated', (state, previous) => ...)` 后重新读取变量并更新界面。宏展开结果改变、切换会话或处理失败时仍会重建 |
| `suspend` | 离开阅读区域后允许暂停。须提供 `window.TavernPanel.save()` 和 `restore(saved)`，可返回 Promise。保存可 JSON 序列化的临时界面状态，停止后台活动，避免新宿主请求。恢复发生在同步脚本与 jQuery-ready 初始化后。聚焦、有未完成宿主请求或超过全局 4 MiB 暂存预算时保留实例。临时状态只在当前页面有效 |
| `shared-assets` | 允许把匿名样式和较大的内联图片、字体变为共享 Blob。各沙箱独立创建 URL。不要依赖原始 `src`、匿名 `style` 元素或其 CSSOM 身份。带属性的样式元素保留 |

未声明这些能力的旧卡保留原回调方式。后台按回合重建，前端保留已访问的交互面板及其闭包、定时器和未提交输入。

HTML 中的 ES module 请移至角色脚本，或预先打包为可执行的浏览器脚本。静态依赖按卡缓存。特殊 CDN 加载器、ST 相对导入及额外 MVU／Zod 扩展需逐项确认。模型接入和缓存设置见[接入参考](../reference/model-api.md)。

### 动态图片

正则先展开 `$1` 和 `$<name>` 等捕获组，阅读器再按消息快照展开变量宏。含捕获组、JavaScript 模板或 `{{...}}` 的地址不直接作为下载地址。支持 Markdown 插图、`img`、`srcset`、SVG 图片引用、视频封面和内联背景图。脚本通过 `new Image()`、属性、`setAttribute` 或动态 HTML 添加的图片由宿主图片桥加载。

- 只接受当前分支消息所用卡片中声明的 HTTPS 图片、模板或目录内地址。目录按路径边界匹配，逐跳校验重定向和公共网络地址。直连只连接本次校验通过的地址，保留原域名的 Host 和 TLS 校验。启用资源代理时由代理解析目标，应用先做本地 DNS 检查。
- 正文先显示文字与占位，图片按阅读顺序逐张返回。HTML 面板在挂载前准备所需图片。单张最多 8 MiB，每个内容块最多 128 张、合计 32 MiB。返回前校验图片内容。
- 动态图片使用进程内共享缓存，最多 128 项、32 MiB，同时最多下载 4 张。缓存淘汰或重启后按需重新下载，不写入静态依赖清单。
- 加载失败时可重试图片或重新加载面板，正文仍可读。离开或重建面板会撤销旧请求。图片加载不影响剧情提交，也不改写原卡、剧情或模板。

## 可复现样本

- `samples/雾港来信.json` 覆盖中文世界书、角色提示词和未知扩展。
- `samples/星航状态卡.json` 演示 InitVar、能量变量和修正回调。
- 测试动态构造 PNG 和 CHARX 验证导入导出。浏览器用例使用 Chromium，差分用例比较固定 MVU 核心与适配结果。排查其他社区卡时，建议附上出错的接口、错误记录和可复现片段。

## ST-Prompt-Template（EJS）

[ST-Prompt-Template](https://github.com/zonde306/ST-Prompt-Template) 在 SillyTavern 中执行 `<% … %>` 并处理特殊标题和装饰器。本项目不执行这些语法，未改写的内容可能作为普通文本进入模型请求或界面。

`validate_draft` 会按字段、世界书序号和正则序号定位相关语法，包括 `[GENERATE:…]`、`[RENDER:…]`、`@INJECT`、`[InitialVariables]`、`[Preprocessing]` 和条目开头的 `@@` 装饰器。关闭的条目也检查，因为原插件可能只在条目关闭时处理它们。制卡 agent 可按[内置适配指引](../../src/tavern/skills/adapt-card-to-tavern/references/prompt-template.md)改写，保存前请审阅差异。

| 可靠性 | 如何判断 |
|---|---|
| 等价 | 只读变量插值、标准初值和简单字符串替换可分别改为变量宏、`[InitVar]` 和展示正则。核对变量路径是否需要补 `stat_data.` |
| 近似 | 渲染面板、关键词正则、位置注入或模型输出变量命令可改用展示正则、世界书或 `mvu_rules`。须说明时机、位置和授权差异 |
| 降级 | 将 `@@if`、多分支条件、`getwi` 等改为模型自行判断时，原本不发送的文字也可能进入请求，增加用量并有误用风险 |
| 未转换 | 无可靠对应机制时保留原文并标明影响，按部分适配处理 |

无法等价复现的行为包括按变量确定性拦截文本、生成时执行循环或随机计算、预加载和跨条目共享函数、渲染时写入变量、STscript、读取预设或快速回复、函数式正则替换模型文本、永久改写消息原文、按位置插入独立角色消息以及插件的 token 计数变量。

仅影响显示的计算可移到面板脚本。影响剧情的条件或数据可另行设计为由剧情模型维护的变量，改动前应与用户确认。逐轮输出状态栏的要求按[状态栏迁移](card-author.md#世界书用途与初始化)处理。

## MVU 与 Schema 适配

支持 StageDog `registerMvuSchema` 依赖链、`getAllVariables`、`klona`、`errorCatched` 和带 transform 的界面 Schema 导出。导入 MVU artifact 时复用宿主固定核心。远程辅助模块仍按卡缓存并记录哈希，其他扩展按实际调用确认。

1. **先读开场原文。** 若含 `<initvar>`，其中的完整对象替换本卡世界书初值，遗漏的字段不会从世界书补齐。再次打开运行时不重演已处理的开场。
2. **没有开场初值时读世界书。** 标题含 `[InitVar]` 的条目参与初始化，大小写不敏感，优先取 `comment`，空时用 `name`。即使条目关闭也会读取。内容须为 YAML 对象，可用 `<initvar>` 或代码块包裹。
3. **合并同一来源的多个片段。** 按顺序合并，后写数组整体替换前面的数组。世界书初值与已有状态合并时只处理根字段，保留已有根对象和数组，不递归补缺。
4. **再执行开场正则。** `promptOnly` 影响模型通道，`markdownOnly` 影响显示通道。两项都勾选或都不勾选时，规则作用于两个通道。原始开场保留。开场中的 `UpdateVariable` 或 JSON Patch 增量不会自动执行，需要由卡片脚本处理并验证。

`[InitVar]` 决定初始化，条目用途决定提供给哪类任务。普通叙事不会注入初值条目。授权变量更新时读取全部启用的 `mvu_rules`，以及已关闭但标题含 `[InitVar]` 的 `mvu_rules`。单独标记 `mvu_rules` 不会把普通规则变成初值。

首次模型任务被接受前，[编辑开场白](story-history.md)会重新初始化变量与脚本状态。所有步骤成功后，正文、模型文本、展示文本和快照一起保存。此后修改书架或初值不会自动重置既有故事。

## 剧情修改与世界书行为

常驻条目集中在固定前缀。动态命中须通过准入过滤，递归不能绕过已拒绝的结论。已注入的资料随剧情锚定并计入窗口。详见[候选如何进入上下文](retrieval.md#候选如何进入上下文)。

世界书的主、次关键词正则由 Python 检索端匹配，支持变长后顾。例如 `/(?<!旧|废弃的)灯塔/u` 能匹配「灯塔」，同时排除「旧灯塔」和「废弃的灯塔」。这类表达式单次匹配限时 100 毫秒，超时会提示简化表达式。其他 JavaScript 特有语法仍可能需要适配。

修改最新用户输入会从本轮处理前的快照重试，成功后保存整轮新版本。AI 回复与更早输入不可编辑，见[历史操作](story-history.md)。

旧 `extensions.terrarium.workflow` 会导致导入或保存失败。请先核对有效初值，移到世界书 `[InitVar]` 或对应开场的 `<initvar>` 后再移除旧扩展。初始化只读取可见的世界书与开场原文。
