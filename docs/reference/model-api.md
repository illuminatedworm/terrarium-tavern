# 模型接入与参数映射

模型请求由应用按提供商、协议和模型配置编译。下表列出本项目的参数预设，接入服务的实际能力需通过连接与请求结果确认。配置步骤见[设置指南](../guides/settings.md)。

## 连接与协议

提供商保存认证方式、主域名、密钥或本地 ChatGPT 账号引用，以及是否使用 API 代理；模型分别保存提供商引用、模型名、接口协议与 API 路径。以下普通 API 规则适用于 `auth_mode=api_key`；SIWC 见下一节。

| `api_mode` | 默认 API 路径 | 生成端点 |
|---|---|---|
| `chat_completions` | `v1` | `/chat/completions` |
| `responses` | `v1` | `/responses` |
| `anthropic` | `v1` | `/messages` |
| `gemini` | `v1beta` | `/models/{model}:generateContent`；流式使用 `:streamGenerateContent` |

填写 API 路径时只写相对路径，如 `gateway/v1`。保存时去掉首尾空白和斜杠，拒绝域名、查询参数及 `.`、`..` 路径段。主域名填在提供商设置里。

模型列表从本地持久缓存读取，只有点击“更新模型列表”或模型选单内的“获取模型列表”才请求提供商。同一提供商的所有 agent 共用一份列表缓存，不因协议或 API 路径不同而拆分；提供商身份、主域名或密钥不同则分开。刷新使用发起处的协议和路径，成功后替换共享列表，失败时保留原列表。共享的只是候选目录，各 agent 的模型选择、连接参数和生成设置各自独立。旧版按连接保存的缓存，会以其中最近一次成功更新的列表初始化共享缓存，不修改连接设置。

`gemini` 在界面显示为“Google GenAI · Gemini”，通过官方 Python `google-genai` SDK 调用 GenerateContent、流式生成、模型列表及显式缓存对象 API；配置键仍为 `gemini`，现有配置无需改名。使用 Gemini Developer API 的 API Key 方式，可保留自定义服务地址和路径，不自动切换到 Vertex AI／Enterprise 服务。SDK 自动工具执行、自动续写和自动重试均关闭，工具权限与续答仍由对应的运行时调度；只有明确拒绝缓存对象时允许一次完整上下文重发。请求日志记录 SDK 最终序列化的 HTTP 正文，而非调用前的估算结构。

配音与生图的 Gemini 适配器直接调用原生 `generateContent`，可使用留空密钥的本机回环连接。此类连接刷新模型列表时使用免密 REST 分页，结果进入同一提供商目录。

流式解析兼容中转在完整 JSON 数据与下一个命名事件之间遗漏分隔空行的响应，保留正常多行 JSON。Gemini 流中的错误事件统一作为请求失败处理，原始响应可通过可选的失败请求 Debug 记录查看；即使 HTTP 为 200 或已收到部分正文，后续错误仍使整轮失败，不提交未完成内容。

Chat Completions 的原生结束原因不封闭流式内容接收：在 HTTP 响应体读取结束前，后续正文、思考、推理详情和工具 ID／函数名／参数仍合并到同一响应，用量帧也继续计入；空尾帧与角色等元数据不生成正文。重复结束状态按优先级处理：`tool_calls` 优先于普通 `stop`，截断、过滤或未知原因优先于成功状态，不能被后续正常尾帧掩盖。HTTP 读取结束后统一校验完整响应；流中错误仍立即使本轮失败。

普通 API 的 HTTP 失败（包括 HTTP 200 流中的错误）会在回合错误与后台工作记录中保留状态码、服务端错误码及说明，无需开启失败请求 Debug。JSON 响应读取 `error` 对象／字符串或顶层的错误说明，非 JSON 响应显示文本。说明先脱敏当前请求的密钥和 Bearer 凭据，最多显示 4000 字符，超出时标明为片段；后台错误行的悬停提示保留该说明。完整的 HTTP 原始证据按失败请求 Debug 设置保存。

普通 API 用于文本生成和连接检查时优先使用提供商保存的密钥，未保存时读取后端环境变量 `TAVERN_API_KEY`。提供商页会标明环境变量是否生效。模型列表、配音和生图不使用这项回退。本地免密的文本生成端点仍需填写非空占位值，如 `local`。请求使用应用内的 API 代理配置，不继承终端的代理变量。

Chat Completions 的非流式响应同样必须提供有效的 `finish_reason`；HTTP 200 但结束原因缺失、为空或不受支持时整轮失败，不把部分正文或工具调用当作完整回复提交。

## Sign In With ChatGPT（SIWC）

`auth_mode=chatgpt_subscription` 通过独立账号服务取得访问令牌，固定使用 `https://api.openai.com/v1/responses`。不使用 `TAVERN_API_KEY`、自定义域名或 Codex backend-api。OAuth discovery、令牌交换、刷新和撤销均限制在已验证的 OpenAI 身份端点；HTTP 客户端不跟随携带凭据的重定向。

- 所有推理请求采用 `store:false`、`stream:true`。完整结果接口在内部消费 SSE，仅在收到 `response.completed` 后返回成功；中断、失败、额度错误和不完整响应均不提交本轮剧情。
- 按 `output_index` 汇集 `response.output_item.done` 的完整输出，与最终响应合并去重；完成事件中的空 `output` 不清除已接收的正文、工具调用和加密推理。仅收到未完成项时拒绝提交。
- system 消息原位转为 developer，保留完整原文和顺序；输入包含全部需要的历史，不发送 `previous_response_id`。
- 函数和[原生文本工具](#原生文本工具)放入 `tavern` 命名空间。函数调用及结果保留命名空间，原生文本调用的结果只按 `call_id` 配对。仅接收本轮允许的工具。指定单个工具时只暴露它，并使用 `tool_choice=required`。
- SIWC 按允许字段构建请求体，不发送普通采样、最大输出 token、显式缓存及其他通道自定义参数。缓存由服务端管理，仅使用稳定的 `prompt_cache_key`；不发送 `session-id`、`thread-id` 或 `x-codex-turn-state`。
- 官方渠道的剧情云端 compact（触发条件与重建规则见 [剧情架构](../design/story.md#官方云端-compact)）：独立整理请求发送 `context_management` 与 `compact_threshold`，正文与工具续答不携带自动压缩配置；支持完整加密项续接，不使用独立的 `/responses/compact`。切回本地且需要换窗时，使用专用的 `prepare_handoff` 结构化调用，验证后再更新本地状态，不执行剧情工具。
- 原生回复按账号、授权代次和模型隔离。正常刷新保留代次，退出或重新授权会使旧代次失效。接收首个事件和确认完成时会核对账号，流中发现本地凭据文件被替换时也会重新核对。运行中的请求不会改用新登录。
- 模型目录使用相同账号的 OAuth 凭据请求 `/v1/models`，读取 `models` 中 `visibility=list` 的 `slug/display_name`，保留服务端顺序。缓存按账号和授权代次隔离。
- 目录附带 `supported_reasoning_levels`、`default_reasoning_level` 和接口不支持的 `unavailable_reasoning_levels`。SIWC 的档位按模型能力过滤，`xhigh` 与 `max` 各自原样发送；当前直连接口不接受的 `ultra` 标为不可用。已载入目录时，“模型默认”发送目录声明的默认档位；未知能力时省略字段，由接口决定。

实现位于 `chatgpt/`，通过 `core/provider.py` 返回兼容 Terrarium 的 `ModelTransport` 子类。剧情模型、参谋 agent、制卡 agent、资料调查者和探测共用同一入口。SIWC 的协议与缓存行为遵循 [SIWC 订阅共享限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)。

## OpenAI 官方 API 模式

`auth_mode=openai_api_key` 与 SIWC 同属 OpenAI 官方渠道。已有 `api_key` 连接仍属普通渠道。官方 API 可自定义主机（默认 `https://api.openai.com`），固定使用 Responses 和 `/v1`。保存或导入与固定协议冲突的连接会报错。当前格式见[设置 API](settings-api.md#当前格式与旧剧情)。

- 使用填写的 API Key，不回退到 `TAVERN_API_KEY`。共享官方流式完成校验、完整原生回放和授权校验。API 使用扁平工具列表，SIWC 保留 `tavern` 命名空间。发送 `store:false`，不依赖服务端保存的 response ID，不发送兼容路线的会话路由头。
- 保留实际 `max_output_tokens`、可选采样及思考参数，始终请求加密推理项。模型目录显式刷新 `/v1/models`，解析 `data[].id`；目录没有声明的能力不推断为已支持。
- 默认使用隐式缓存，不指定时效。匹配新协议的 Responses 模型可选 `30m` 或 `12h` 最低保留时长。切模型后保留已保存值，不支持时会在请求前提示重选。设置页和缓存侧栏读写同一角色、同一渠道的 `cache.retention`。计费以所选服务为准。
- 附加缓存 JSON 仅在本地控制模式生效：支持 `prompt_cache_key` 和 `prompt_cache_options.mode`（`implicit` / `explicit`）；请求时效只由 `cache.retention` 控制，JSON 中重复的 `ttl` / `prompt_cache_retention` 明确报错并保留原值供修正。自定义断点固定使用 `prompt_cache_breakpoint`，值为 `mode:explicit`；时效统一由选择器控制，不支持在断点 JSON 中另设 TTL，以免恢复旧断点时重新带回旧时效。生成请求不接受 `prewarm` 或缓存诊断参数。云端默认不读取此前保存的附加 JSON（包括缓存 key）。
- 强制指定工具时保留完整函数定义、顺序和 schema，通过 `allowed_tools` / `required` 限制可调用集合；Runtime 再次拒绝集合外的调用。未声明 `strict` 的函数显式发送 `strict:false`，保留“省略参数使用本地默认值”的语义；显式声明的 strict schema 保持其选择，不把可选字段偷偷改为必填或 null。
- 思考档位使用官方文档中的已知模型规则，匹配准确模型名及其日期快照；未知别名明确提示能力未知并交由服务端判断。已知不支持的档位在请求前报错，不换档。设置页和输入区共用此规则，普通渠道与 SIWC 目录的处理保持独立。
- `incomplete` / `failed` 响应中的实际 usage 单独记录为失败请求用量，并计入所属任务的累计消耗；没有 usage 时不补零或复用旧值。正文、工具和原生状态不提交，也不调用窗口计量的成功完成路径。`max_output_tokens` 包含内部思考，上限耗尽时提示检查输出预算和思考档位。
- 复用独立维护请求上的 `context_management` 压缩机制，正常正文和工具续答不携带该字段。密文、计量和缓存断点按连接类型、端点、密钥、模型与工具传输格式隔离，切换后从本地完整历史按既有规则重建。
- 参谋 agent、制卡 agent 的托管联网共用既有开关、授权及本地搜索回退，事件标明 `api_key` 计费来源；不扩展其他角色的联网权限。

协议依据：[官方压缩文档](https://developers.openai.com/api/docs/guides/compaction)、[官方缓存文档](https://developers.openai.com/api/docs/guides/prompt-caching)。

## 请求身份

会话身份独立于缓存开关。Anthropic 使用 `X-Claude-Code-Session-Id` 与 `metadata.user_id` 中的设备／会话信息；普通渠道 Responses 使用 `session-id`、`thread-id` 和默认 `prompt_cache_key`；官方渠道只发送 `prompt_cache_key`。官方 API 的 GPT-5.6 及更新模型在制卡 agent 使用云端默认缓存时，缓存键按应用数据目录与制卡用途分组，以复用固定提示和工具定义；参谋 agent 与剧情的来源和模型一致时可使用当前分支的缓存键，咨询的续答路由和计量独立。其他官方请求使用各自的默认会话键。设备 ID 是数据库中随机生成的应用标识，account UUID 留空。

续接剧情回合时保持同一会话身份，分支使用新身份；制卡 agent 每个编辑对话有独立稳定身份。

Responses 的 `x-codex-turn-state` 只在同一逻辑操作内回传；新操作、重生成、模型、提供商或认证变化后清除。日志只记录其存在与摘要，不记录认证头。各运行时负责保存原生回复并判断其是否还能回放。请求头处理见 [request_context.py](../../src/tavern/scripting/request_context.py)。

## 思考强度

普通 API 选择「默认」时省略思考控制字段。SIWC 已取得模型目录时使用目录声明的默认档位。其余选项由 [reasoning.py](../../src/tavern/scripting/reasoning.py) 和各渠道的请求编译器处理。

普通 API 的设置页与输入框从同一套后端规则读取可选档位，切换接口或模型后立即重新匹配。已选但不适用的档位保留显示并禁用，提示重选，不自动改写设置。规则只在本机读取，不向服务商请求能力目录。

| 接口 | 可选档位（均另含模型默认） | 发送方式 |
|---|---|---|
| Chat Completions | none、minimal、low、medium、high、xhigh、max；Gemini 名称按 Gemini 兼容规则收窄 | `reasoning_effort` 或 `reasoning.effort`，由模型高级设置选择 |
| Responses | none、minimal、low、medium、high、xhigh、max | `reasoning.effort` |
| Anthropic Messages | low、medium、high；匹配 adaptive 的型号另有 max，支持时另有 xhigh；可关闭的型号另有 none | 匹配 adaptive 的模型使用 `thinking.type=adaptive` 和 `output_config.effort` |
| Gemini 3／4 | 按型号提供 minimal、low、medium、high 的子集；3.8/3.7 Flash 和 4 仅 low、medium、high | `generationConfig.thinkingConfig.thinkingLevel` |
| Gemini 2.5 原生 | minimal=128、low=1024、medium=4096、high=8192、xhigh=16384 思考 tokens；支持关闭时另有 none=0；Flash-Lite 不提供 minimal | `generationConfig.thinkingConfig.thinkingBudget`，界面显示对应预算 |
| Gemini 2.5 Chat 兼容 | low、medium、high；支持关闭时另有 none | 使用 Chat 的思考字段，由服务商将文字档位转换为预算 |

普通渠道的 OpenAI 两种协议提供协议支持的完整集合，具体模型与中转支持范围仍由服务商决定；不会仅凭非 OpenAI 名称将 Responses 切为其他协议。已知旧 Claude 不提供文字档位，仍可选择默认或其支持的关闭思考。未知 Anthropic 中转别名提供 low、medium、high 与关闭思考，由服务商校验。

应用将 Opus 4.6/4.7/4.8/5/5.5、Sonnet 4.6/5/5.5 及已登记的 Fable/Mythos 名称归入 adaptive 路线。Opus 4.5 仅单独发送 effort；已知旧模型不能接受文字档位时，在请求前提示。未知中转别名采用标准字段，由服务商校验。

旧配置中的兼容映射保留：Claude 的 `minimal` 映射为 `low`；不支持 `xhigh` 而支持 `max` 的匹配型号映射为 `max`，Opus 4.5 映射为 `high`。Gemini 3 的 `xhigh` 映射为 `HIGH`，Pro 的 `minimal` 映射为 `LOW`。新配置使用表中的规范档位，旧值在请求时转换。被标记为不能关闭思考的型号选择 `none` 时会报错；Gemini 原生不支持的档位会在请求前提示重选。

协议依据见 [OpenAI reasoning](https://developers.openai.com/api/docs/guides/reasoning)、[Claude effort](https://platform.claude.com/docs/en/build-with-claude/effort)、[Gemini GenerateContent thinking](https://ai.google.dev/gemini-api/docs/generate-content/thinking) 与 [Gemini OpenAI compatibility](https://ai.google.dev/gemini-api/docs/openai.md)。预算数值为本项目预设。

模型映射还控制采样参数和强制工具选择。不能强制指定工具时，传输层使用 `auto` 并仅暴露目标工具；剧情换窗要求仍由运行时校验。维护模型匹配规则时，应同时核对参数编译与运行时权限，不只修改界面选项。

Gemini 3.6 Flash、3.5 Flash-Lite 及后续型号已废弃 `temperature`、`top_p`、`top_k`：原生和 Chat 兼容配置隐藏这些控件，请求层也不发送已保存值或单次调用覆盖值，并在界面说明由服务端控制采样。较早型号保留可用控件；未知中转别名不凭猜测关闭参数。SDK 对部分嵌套消息字段使用等价的 protobuf snake_case 名称，实际发送形式以请求日志为准。依据：[Google 参数迁移说明](https://ai.google.dev/gemini-api/docs/whats-new-gemini-3.6)。

## 缓存时效

时效字段为每个模型的 `cache.retention`。普通 API 有可用档位时，`default` 或不适用的已保存值按最低档解析。OpenAI 官方 API 选择 `default` 时省略时效字段，由服务端决定；已保存的档位与当前模型不匹配时，请求前报错并提示重选。下表是应用提供的选项及发送字段，单价不由应用定义。

| 匹配路径 | 可选档位 | 发送字段 |
|---|---|---|
| Claude Messages／Chat 兼容 | `5m`、`1h` | 内容块 `cache_control`；5m 省略 `ttl`，1h 显式设置 |
| GPT-5.6 及以后 Responses | `30m`、`12h` | `prompt_cache_options.ttl`（最低保留时长） |
| GPT-5.6 及以后 Chat | `30m` | `prompt_cache_options.ttl` |
| GPT-5.5 Chat／Responses | `24h` | `prompt_cache_retention` |
| GPT-5、5.1、5.2、5.4、4.1 Chat／Responses | `in_memory`、`24h` | `prompt_cache_retention` |
| 其他匹配 GPT 及 o1/o3/o4 的路线 | `in_memory` | `prompt_cache_retention` |
| 支持显式缓存的 Gemini 2.5／3 原生或 Google Chat 兼容 | `5m`、`15m`、`1h`、`24h` | 创建 `cachedContents` 时换算成秒字符串 `ttl` |
| Gemini 4 及后续 | 无本地时效档位 | 仅服务端隐式缓存，不创建或引用显式对象 |

协议优先参与匹配。Claude 经 Responses 接入不会获得 Anthropic 内容块标记；Gemini 模型经 Anthropic Messages 接入时使用 Anthropic 档位。未知协议组合或不支持的自定义内容块格式不提供时效选项。

云端模式下，普通 API 的 OpenAI 路线仍发送适用的独立时效字段，OpenAI 官方 API 仅在显式选择支持的时效时发送。Claude 原生仅在用户明确保存时效后发送顶层自动 `cache_control`。Claude Chat 兼容和 Gemini 隐式云端模式不发送时效。旧自定义 JSON 中的时效可以迁移到此选项，显式选择优先。

Google GenAI 原生模式不显示自定义断点字段、JSON 值与附加缓存 JSON，也不发送这些已保存值。Gemini 4 及后续还隐藏本地缓存控制、断点和时效入口；完整上下文仍按稳定前缀顺序发送。原配置保留以便切换回支持的协议或型号，界面明确标明哪些值不适用，不重写用户数据。依据：[Google 缓存说明](https://ai.google.dev/gemini-api/docs/caching)。

本地控制的协议标记、Gemini 对象生命周期及降级行为见[缓存设计](../design/cache-control.md)。跟进间隔属于会话，时效属于当前模式的正文模型；两者的保存范围不同。

## 剧情工具的参数约束

[正文交付](story-tools.md#正文与收尾)默认采用无参数工具 `begin_story`，再用一次响应直接输出正文。支持[直接交付](#原生文本工具)时只声明 `write_story`。两种方式都禁止交付正文时夹带其他工具，接收后均回到工具阶段。

- **OpenAI 官方渠道。** 官方 API Key 和 SIWC 对 `begin_story` 显式声明 [`strict:true`](https://developers.openai.com/api/docs/guides/function-calling#strict-mode)，其他函数保留可省略参数和默认值。工具目录变化后按[工具变更规则](../design/story.md#官方云端-compact)重新校验检查点。
- **写作时的工具选择。** 仅直连 `https://api.openai.com/v1` 的官方 API Key、Responses、`gpt-6.3-astra`、云端提示缓存（`cache.mode=cloud`）同时满足时，写作请求设 `tool_choice=none`。保留全部工具定义，收尾恢复 `auto`。这与是否启用云端上下文整理无关。该组合的合成请求在切换前后仍复用了长前缀，符合 [OpenAI 提示缓存建议](https://developers.openai.com/api/docs/guides/prompt-caching)。订阅、本地断点、自定义地址和其他组合保持原选择方式。强制换窗仍优先指定 `new_context`。
- **Google GenAI · Gemini 原生协议。** 含 `begin_story` 且允许自主选择工具的剧情请求使用 [`VALIDATED`](https://aistudio.google.com/docs/function-calling?generate-content=true#function_calling_modes)。约束适用于整次请求的函数声明，模型仍可用普通消息自然结束。显式缓存对象使用相同的选择模式。指定单个工具仍用 `ANY` 加允许名单，禁用工具仍用 `NONE`。不含正文工具的自动选择保持 `AUTO`。
- 普通渠道的 Chat Completions、Responses 和 Anthropic Messages 保持原有声明。使用中转时需确认所选协议的支持范围。服务端拒绝参数会报告错误，不会自动降低约束重发。

Chat Completions 回放纯文字回复时省略空的 `tool_calls` 数组，避免接入要求该字段至少有一项时拒绝收尾请求。实际调用与配对结果完整保留。Anthropic Messages 的正文回执、完成标记和纠正提示遵循[剧情消息适配默认值](../guides/message-adapter.md#角色和标签)。

### 原生文本工具

[实验开关](../guides/settings.md#openai-原生文本工具)默认关闭。开启后，使用 SIWC 或官方 API Key 直连 `https://api.openai.com/v1` 时，按[模型清单](../../src/tavern/chatgpt/models.py)匹配准确名称及日期快照。普通 API 即使指向同一主机也沿用原声明。未匹配的接入使用函数，已发送的请求若遭拒绝，不自动更换格式重发。

GPT-6.2 Sol（`gpt-6.2-sol`）在两种官方接入上均可用原生文本填写剧情规划和制卡交接笔记。剧情正文仍分步交付，骰式和制卡文本编辑仍使用 JSON 参数。

- **声明与接收。** `write_plot` 可用 [Responses Custom Tool](https://developers.openai.com/api/docs/guides/function-calling#custom-tools)，声明 `type: "custom"` 和 `format: {"type":"text"}`，省去 `parameters` 和 `strict`。SIWC 遵循[订阅工具限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)。运行时按本次允许的名称、调用类型和命名空间复核，强制换窗、禁用工具和参谋 agent 的只读权限仍有效。
- **直接交付。** `gpt-6.3-astra` 及其日期快照还可用 `write_story`。只有成功接收的整段正文才会和原生回执一起进入下次请求。兼容来源看到配对的原生交换，通用历史在同一位置保留普通正文。已接收的正文不会作为待执行工具再次运行。
- **逐行骰式。** 同一型号可用 `roll_dice` 的 `grammar` 格式。正则只限定行结构、可选名称和骰子标记，允许末尾一个换行。实测禁止这个换行可能导致模型继续生成额外检定。程序将输入转成 [`checks` 列表](story-tools.md#运算与掷骰)，所有渠道共用参数校验、骰式解析、额度和结果记录。参谋 agent 复用剧情目录时逐项核对支持范围。
- **制卡 agent。** 支持原生文本的官方模型可直接输入 `write_handoff` 和 `new_context` 的笔记。GPT-6.3 Astra 及其日期快照还可直接输入 `set_text_field` 和 `edit_document_text` 的[替换原文](card-author-tools.md#原生文本输入)。其他结构化编辑工具保留函数格式。
- **并行调用。** 保留剧情的 `parallel_tool_calls` 选择。实测同一请求中声明原生文本工具后，两个普通函数仍可并行返回。原生工具可能分次调用，不能据此假设模型会合并请求。多项独立检定可合用一次 `roll_dice`。制卡 agent 继续关闭并行调用。
- **流式输入。** 按 `output_index` 和输出项身份归集 [`response.custom_tool_call_input` 事件](https://developers.openai.com/api/reference/resources/responses/streaming-events)。只有 `write_story` 的明文分片可预览。收齐并核对整个响应后，正文和大纲原样作为 `content` 字符串交给原有校验。即使文字看起来像 JSON 也不再次解码。
- **续答与恢复。** 同一兼容来源按原顺序回放加密推理和 `custom_tool_call`，用对应 `call_id` 发送 `custom_tool_call_output`。结果类型跟随该批实际调用，普通函数仍配对 `function_call_output`。云端压缩不能跨过未配对调用。模型、凭据或实际工具格式变化时，按通用记录回放完整函数参数和配对结果，重新核对压缩检查点。已执行的规划不会因回放再次写入。

## 原生回复与用量

传输层保留 Anthropic `content` 和 Responses `output` 的块顺序、工具 ID、思考签名及加密推理，用于兼容来源的续答。编辑、脚本改写或切换模型来源后是否回放，由对应上下文记录层判定；通用剧情历史始终保留。

剧情模型与制卡 agent 在生成工具结果时记录执行失败状态，Anthropic 续答将其映射为 `tool_result.is_error=true`；保留的工具记录经过上下文投影与回放时不丢失此状态。参数错误、权限拒绝、补查额度耗尽，以及制卡中因用户补充要求而取消的未执行调用均属于失败；正常搜索零命中、重复查询提示，以及读取到含 `error` 或 `ok:false` 字段的业务数据不据此判为失败。Chat Completions、Responses 和 Gemini 保留错误正文，不发送 Anthropic 专属字段。

应用保存原始 `usage`，并提供统一显示字段。缓存读取或写入字段缺失表示未知，不能显示为零命中。

| 接口 | 输入和输出口径 |
|---|---|
| Anthropic | 输入合计包含未缓存输入、缓存读取与创建 |
| Gemini | 输出合计包含候选文本和思考量；缓存读取取 `cachedContentTokenCount` |
| Chat／Responses | 读取原生输入输出字段，兼容已支持的缓存读取／创建别名 |

上下文快照另行保留服务商原始计数，不使用计费归一化中的补零或合计值：Gemini 分开候选输出和思考，并保留总用量与模态明细；Responses 保留返回的 `reasoning.context`；Anthropic 若返回 `usage.iterations`，窗口观测取最后一个 `message` 采样的三个输入桶，排除累计量、压缩和参谋子调用，输出仍表示整个响应。`context_management.applied_edits` 与 `input_transformations` 只保存已报告的清除计数和类型摘要。所有可选字段缺失保持未知，不自动启用 beta 或改变请求行为。

实际费用需要结合服务商账单；上下文只展示上次有效接口实测输入、输出、思考与原始总用量；不推算响应后的本地长度，见[Token 计数](../guides/token-counting.md)。

## 实现入口

- [core/cache_policy.py](../../src/tavern/core/cache_policy.py)：端点拼接、缓存预设、时效及用量归一化。
- [core/provider.py](../../src/tavern/core/provider.py)：密钥、代理和 HTTP 客户端。
- [scripting/model_transport.py](../../src/tavern/scripting/model_transport.py)、[model_stream.py](../../src/tavern/scripting/model_stream.py)：最终请求、流式解析与降级。
- [scripting/genai_transport.py](../../src/tavern/scripting/genai_transport.py)：Google 官方 SDK、操作级 HTTP 记录与取消时资源回收。
- [test_model_api_modes.py](../../tests/backend/test_model_api_modes.py)、[test_unified_cache.py](../../tests/backend/test_unified_cache.py)：协议序列化和缓存行为。
