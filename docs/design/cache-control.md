# 本地运行时缓存控制

缓存链路有三个可核对的位置。会话策略决定**计划断点**，传输记录说明**实际发送的标记**，接口用量反映**实际读取和写入量**。操作见[提示缓存指南](../guides/prompt-cache.md)，跟进间隔的取舍见[成本模型](cache-cost.md)。

## 分层与配置

| 层 | 职责 | 入口 |
|---|---|---|
| 上下文记录 | 保持已发送动态消息与原生回复顺序，变化时追加或重建 | [context_ledger.py](../../src/tavern/story/context_ledger.py) |
| 断点计划 | 将会话策略解析为当前窗口中的剧情锚点 | [cache_breakpoint.py](../../src/tavern/conversation/cache_breakpoint.py) |
| 协议编译 | 模型预设、时效和字段映射 | [cache_policy.py](../../src/tavern/core/cache_policy.py)、[protocols.py](../../src/tavern/scripting/protocols.py) |
| 传输与记录 | 最终请求、已发送的断点、缓存对象和降级 | [model_transport.py](../../src/tavern/scripting/model_transport.py)、[sent_breakpoints.py](../../src/tavern/scripting/sent_breakpoints.py)、[cloud_cache.py](../../src/tavern/scripting/cloud_cache.py) |

模型级 `cache.mode` 可选 `cloud` 或 `runtime`。普通 API 剧情模型默认本地控制。制卡 agent 和新建的 OpenAI 官方 API 配置默认云端控制。SIWC 始终使用服务端策略。云端控制不发送本地断点、附加缓存 JSON 或 Gemini 对象引用，独立时效字段仍按[协议映射](../reference/model-api.md#缓存时效)处理。

官方 API 默认不指定缓存时效。时效唯一来源是 `cache.retention`。本地控制下，若附加 JSON 重复指定 `ttl` 或 `prompt_cache_retention`，运行时会报错并保留原值供修改。断点 JSON 不另存时效，重放旧边界时采用当前选择。模型与时效属于设置，跟进参数属于会话，已发送的断点属于传输记录。

## 请求编译

1. 保持固定资料与工具定义稳定，按剧情顺序排列历史、锚定世界书与工具交换。
2. 记忆、状态和授权要求变化时，在原有记录后追加新版本或撤销消息。切换版本、换窗或来源变化时，重新核对基线。
3. 在当前分支和窗口中解析计划位置。传输层据此生成内容块标记或缓存对象引用，并完整发送未覆盖的后缀。
4. OpenAI 标记路线会先恢复仍匹配的历史断点，再记录本次真实发送的边界。接口响应另行提供计量数据。

参谋 agent 继承已提交的剧情窗口。接入相同时，可沿用剧情缓存键和匹配的断点。咨询的断点写入、续答状态和计量独立，详见[系统指令与工具声明](advisor.md#系统指令与工具声明)。制卡 agent 另有自己的上下文与策略。

## 跟进状态与分支一致性

`sessions.cache_breakpoint_follow` 保存每个故事的跟进策略。

| 字段 | 含义 |
|---|---|
| `interval` | 每新增多少个成功正文回合推进一次 |
| `offset` | 推进时选择倒数第几个已完成 AI 正文回复 |
| `anchor` | 当前固定的消息锚点 |
| `progress` | 自上次推进以来的新增正文计数 |

游玩默认 `interval=1`、`offset=2`，已有故事沿用保存的值。保存或恢复自动策略时立即定位并归零。此后只在新增正文的提交事务中推进。工具续答、重生成、维护、失败、取消和重复提交都不增加计数。目标数量不足时使用固定前缀。

**修改接口。** `PUT /api/sessions/{sid}/cache-breakpoint` 必填 `expected_revision` 和 `automatic`。可选的 `follow_interval` 与 `reply_offset` 必须是正整数，省略时保留已有值。手动模式传 `message_id` 可固定当前分支已完成的 AI 正文回复，传 `null` 则固定在资料前缀。开场白和工具交换不能作为目标。

默认返回完整会话。加 `?changes_only=true` 时只返回六个字段。

| 字段 | 含义 |
|---|---|
| `revision` | 成功写入后的会话修订号 |
| `cache_breakpoint_auto` | 是否自动跟进 |
| `cache_breakpoint_message` | 手动选中的消息身份。自动模式或手动固定资料前缀时为 `null` |
| `cache_breakpoint_follow` | 含 `interval`、`offset`、`anchor` 和 `progress` 的策略对象 |
| `cache_breakpoint_effective_id` | 当前分支与窗口内可用的目标回复，使用固定资料前缀时为 `null` |
| `cache_breakpoint_reason` | 当前未使用目标回复的原因，有效时通常为 `null` |

**切换版本与分支。** 在同一故事内，已选的手动回复离开分支或窗口时，原选择保留，暂用可用的固定前缀。新建独立分支只复制到选定的剧情位置。自动策略按继承的回复重新定位并归零。手动目标在复制范围内时映射到新消息，否则新分支的手动目标为空。

**制卡 agent。** 策略保存在 `card_author_conversations.cache_follow`。支持显式断点的 OpenAI 官方 Responses 模型启用本地控制后，可选固定前缀、自动跟进或手动固定。新制卡对话默认自动跟进，`interval=1`、`offset=1`。保存策略时记录已完成的回复数，后续按新增回复数计算锚点。选中位置对应整轮末尾的 `editor_final_ref`，保留完整工具交换和原生回复。当前窗口缺少该边界时使用固定前缀。

## 协议适配

| 接口 | 本地控制的处理 |
|---|---|
| Chat Completions | 按预设或自定义格式添加内容块标记。Google 兼容扩展可通过 `extra_body.google.cached_content` 引用原生缓存对象 |
| Responses | 支持显式标记的路线发送 `prompt_cache_breakpoint` 和 `prompt_cache_options`。部分 GPT／o 型号仅发送保留参数 |
| Anthropic Messages | 使用原生 `cache_control` 内容块标记，跳过不可标记的思考块 |
| Google GenAI · Gemini | 支持显式缓存的型号通过 SDK 创建 `cachedContents`，生成时引用 `cachedContent` 并发送后缀。应用对识别为 Gemini 4 及后续的型号只用隐式缓存 |

预设按接入协议和模型名匹配，不探测中转能力。未知模型没有匹配的自动格式时，会提示配置自定义参数。自定义字段不能覆盖模型、消息、工具、采样等核心字段。OpenAI 官方 API 以扁平工具表声明函数和[原生文本工具](../reference/model-api.md#原生文本工具)，强制调用通过 `allowed_tools` 选择子集，运行时复核执行权限。

原生 Gemini 不接受自定义内容块标记和附加缓存 JSON。对只用隐式缓存的型号，界面隐藏本地控制、时效与断点入口，请求完整发送上下文。已保存的本地设置保留，切回支持的协议或型号后可继续使用。

## OpenAI 已发送端点

使用 `prompt_cache_breakpoint` 时，当前计划只决定本次新增的标记。程序还会恢复该用途下实际发送过且前缀仍匹配的历史标记，不按数量截掉旧记录。没有新位置时也可复用匹配的记录。手动前移计划位置不会撤销较后的有效标记。

- **发送事实。** HTTP 请求体发送完成后才登记。若传输实现未提供发送回调，收到响应也能确认请求已发出。响应超时、取消、解析失败或正文未提交不撤销已发送的记录。仅预览、修改计划或连接建立失败不会新增记录。
- **匹配。** `sent_cache_breakpoints` 按所属会话或工作区、用途和接入来源隔离。按最终协议内容块顺序增量计算前缀指纹，包含工具、选择方式、指令和思考设置，排除缓存标记本身。换窗或切换版本后重新匹配。
- **生命周期。** 跨回合、重启和完整备份恢复保留。新故事分支复制原故事的非咨询断点记录，实际发送时只复用内容匹配的部分。删除所属会话或工作区才删除记录，普通日志清理不影响它们。
- **诊断。** `planned_index` 是计划位置，`cache.sent_breakpoints` 是最终请求体携带的标记。云端控制、无标记的降级请求和使用其他标记协议的请求不恢复这些断点。

## Gemini 对象生命周期

对象覆盖断点及以前的系统规则、消息、工具定义和工具选择配置。每个接入地址、凭据、协议、模型和会话组合在进程内只保留一个活动对象。前缀、窗口或时效改变时重建，不向旧对象追加内容。

默认时效为 300 秒。实际有效期取所选时长与服务商 `expireTime` 中较早者，剩余不超过 10 秒就停止复用。成功替换后尝试删除旧对象，删除失败或进程退出时依靠 TTL 到期回收。对象句柄不写入剧情快照。

应用用本地分词器检查对象大小，避免为过短的前缀发送创建请求。模型名含 `2.5-flash` 时本地门槛为 2,048 tokens，其他型号为 4,096 tokens。这些是对象创建前的本地判断，不用于窗口压力。前缀过短、对象创建失败或接口不可用时，改发完整上下文并记录原因。断点若拆开固定系统指令，也改发完整请求，用户可改选更后的正文。

## 失败与观察

普通兼容渠道只在缓存参数或对象被明确拒绝时，最多重发一次不带该缓存控制的完整请求。Gemini 原生流式请求已有输出时不会重发。超时、断流、普通参数错误或服务端错误不会触发缓存重试。**OpenAI 官方 API Key 接入不会因服务商拒绝缓存参数而自动重发。** SIWC 始终由服务端管理。

确定的不支持结果按配置指纹保存在当前进程中。配置变化、重新检查连接或重启后可再试。单个缓存对象不存在时，清除失效对象即可，不能据此认定整个接入不支持缓存。

工作记录可核对请求地址、最终请求、计划位置、发送状态和工具／前缀摘要。接口未报告的读取或写入计数保持未知。计量口径见[模型接入参考](../reference/model-api.md#原生回复与用量)。

## 验证入口

| 测试 | 保护的行为 |
|---|---|
| [test_cache_follow.py](../../tests/backend/test_cache_follow.py)、[test_session_cache_breakpoint.py](../../tests/backend/test_session_cache_breakpoint.py) | 跟进计数、手动位置、分支和窗口 |
| [test_unified_cache.py](../../tests/backend/test_unified_cache.py) | 四协议请求、Gemini 对象及失败降级 |
| [test_sent_cache_breakpoints.py](../../tests/backend/test_sent_cache_breakpoints.py) | 发送事实、持久化、内容匹配及失败路径 |
| [test_story_alignment.py](../../tests/backend/test_story_alignment.py) | 动态内容追加、原生回复和预览一致性 |

真实请求审计见[缓存链路评估](../development/validation.md#缓存链路评估)，合成协议探测工具见[工具说明](../../tools/probe_prefix_cache.md)。
