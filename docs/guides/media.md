# 配音与生图设置

## 选择渠道与生效范围

1. 在「设置 → 游玩 → 配音与生图」选择「角色配音」或「剧情插图」。普通 API 与 OpenAI 官方各有一套配置，连接和密钥在「管理提供商」维护。
2. 选择提供商和模型，也可以手动填写模型名。普通 API 默认使用兼容 HTTP 接口，在「高级设置」可改协议、API 路径、生成参数和每轮额度。切回同一提供商时会恢复上次配置。
3. 切换标签可编辑或试用渠道，点击「使用此渠道」才切换生效渠道。「试听」和「试生成图片」允许修改样例。点「生成试听」或「生成测试图」会使用面板所示提供商和模型的额度，结果只在面板临时展示。**豆包尚未转正的后付费复刻音色 `custom_speaker_id` 首次合成即转正并收取音色槽位费，试听也算首次合成。** [火山引擎声音复刻 API](https://docs.volcengine.com/docs/doubao-voice/sound-replica-api-v3?lang=zh)

新故事的配音和插图分别跟随全局，旧故事保留原配置。在故事右栏「配音与生图」可为任一项选择「跟随全局设置」，或选「本故事自定义」从当前生效参数开始编辑，点击「保存媒体设置」生效。分支继承所选来源；只导入故事时，跟随全局的项目使用目标设备的设置。跟随全局时，修改在故事下一轮或「按当前设置重新生成」时生效。已登记任务保留原参数。

## 协议与接入示例

| 用途与协议 | 连接与 API 路径 | 可调参数 |
|---|---|---|
| 配音 · Speech HTTP | 普通兼容服务或 OpenAI API Key，通常为 `v1`，调用 `/audio/speech` | 默认音色和自定义音色 ID、显示名称、语速、可选演绎指令，返回 PCM WAV |
| 配音 · OpenAI Realtime | OpenAI API Key 或兼容服务，通常为 `v1` | 预设音色、云端音色 ID、语音基础指令 |
| 配音 · Gemini TTS | Google AI Studio 或本地反代，通常为 `v1beta` | 3.8 支持预设音色、同项目保存的云端音色和独立演绎样式。2.5 / 3.1 使用预设音色和提示词。可指定语言、温度和演绎指令格式 |
| 配音 · 豆包语音 2.0 | `https://openspeech.bytedance.com`。Agent Plan 专属密钥使用 `api/v3/plan`，按量语音服务密钥使用 `api/v3` | 角色声线、语音指令、语速、音量、采样率 |
| 插图 · OpenAI Images | OpenAI API Key 或兼容服务，通常为 `v1` | 画质、固定尺寸或剧情选图幅、PNG/JPEG/WebP |
| 插图 · Chat Completions | 普通 API，通常为 `v1`，调用 `/chat/completions` | 支持文生图和参考图。可在提示词中描述画幅，输出尺寸和格式由模型决定 |
| 插图 · Gemini | Google AI Studio 或本地反代，通常为 `v1beta` | 分辨率、宽高比，可固定画幅或交给剧情模型 |
| 插图 · Seedream | `https://ark.cn-beijing.volces.com`，路径 `api/v3` | 分辨率档位或固定宽高、输出格式、AI 生成水印 |

- **本地 AI Studio** 可填反代地址（如 `http://127.0.0.1:2048`），按需留空密钥并关闭该连接的接口代理。[Gemini 配音](https://ai.google.dev/gemini-api/docs/speech-generation) · [Gemini 生图](https://ai.google.dev/gemini-api/docs/image-generation)
- **火山方舟**的 Seedream 生图需推理密钥，套餐配音需另建语音连接。使用接入点 ID 或自定义模型别名时，每张插图最多用 10 张参考图；已识别的 4.0、4.5 和 5.0 lite 型号最多 14 张。支持的分辨率和格式以服务为准，任务详情会显示接口错误。[Seedream 参数](https://docs.volcengine.com/docs/ark/image-generation-api?lang=zh) · [方舟套餐语音](https://docs.volcengine.com/docs/ark/agent-plan-personal-voice-model?lang=zh)
- **Vercel AI Gateway** 在「管理提供商」填写 `https://ai-gateway.vercel.sh` 和网关密钥，在「剧情插图 → 普通 API → 高级设置」选择 Chat Completions，路径填 `v1`。使用完整模型名，如 Nano Banana 2 的 `google/gemini-3.1-flash-image`。可用「请生成一张黄昏灯塔的插图」试生成。网关从 `choices[0].message.images` 返回图片，仅返回文字时任务会提示失败。[Vercel 聊天生图文档](https://vercel.com/docs/ai-gateway/sdks-and-apis/openai-chat-completions/image-generation)

兼容 Images 服务返回下载地址时，应用只向生成服务的同源地址发送该服务的凭据。

## 云端音色与角色绑定

在提供商处制作并保存音色，复制返回的 ID。在「默认音色」「试听音色」或「角色音色表」的搜索框粘贴 ID，选择「使用此音色 ID」。角色表保存原始 ID，由当前配音连接调用。

- **Google AI Studio** 的 Gemini 3.8 Flash TTS 和 Flash-Lite TTS 可以调用同项目保存的 `voice_…`，包括设计音色和复刻音色。本地反代需要将请求转给有权使用该音色的 Google 项目。使用 2.5 或 3.1 的模型别名时，在「演绎指令格式」选择「台词前的提示词」，音色菜单会使用旧版预设。3.8 的别名选「独立样式」即可使用项目音色。[Google 云端音色](https://aistudio.google.com/docs/voice-design)
- **OpenAI 官方**的 Speech 和 Realtime 可使用有权限的项目中由录音创建的 `voice_…`。通过「普通 API」直连 `api.openai.com` 时也使用官方音色格式。第三方普通兼容接口按字符串接收提供商自己的音色 ID。文字设计的音色适用于 GPT-Live。[OpenAI 自定义音色](https://developers.openai.com/api/docs/guides/custom-voices)
- **豆包声音复刻 2.0** 使用已开通复刻的语音服务连接，API 路径填 `api/v3`，语音资源选 `seed-icl-2.0`。切换资源后，请将默认音色和该资源下仍使用普通音色的角色绑定改为复刻音色 ID。此资源默认使用复刻标准版，服务会忽略演绎指令。方舟 Agent Plan 文档列出的合成资源为 `seed-tts-2.0`。[豆包 HTTP 合成协议](https://docs.volcengine.com/docs/doubao-voice/http-chunked-sse-unidirectional-streaming-v3?lang=zh) · [方舟套餐接入](https://docs.volcengine.com/docs/ark/agent-plan-personal-voice-model?lang=zh)

角色音色表按故事、剧情模型和配音模型分别保存，每个模型以提供商和模型名区分。新角色在配音计划首次提交时绑定当时的默认音色。可预设或编辑绑定，切回原模型组合会恢复该表。分支继承后独立保存。剧情模型选择台词、角色与演绎要求，任务详情可查看实际文本、声线和完整语音指令。台词直接交给配音服务，不按正文编号或逐字核对。

## 参考图与重新生成

- **准备参考图**。在故事图库选择当前角色卡的图片、上传 PNG/JPEG/静态 WebP（单张最多 32 MiB），或把已有插图设为常驻参考。标题显示总数和常驻数。改名或改用途后点「保存名称与说明」，常驻状态单独保存。
- **让剧情模型看图**。开启看图或生图后，剧情模型先收到图片目录，列出 I 编号、名称和用途。新生成的插图也先以目录项出现。开启「允许剧情模型查看授权图片」后，支持视觉的剧情模型可调用 `view_image` 选图。运行时会在本批工具调用结束后将所选原图发给剧情模型。取消常驻后，先前已发送的画面仍保留在相应的对话记录中。
- **向独立参谋模型展示原图**。参谋 agent 的接收模型、端点或凭据与剧情不同时，本次咨询默认只带入图号。发送前可在参谋栏核对接收方和图片数量并勾选原图。[参谋 agent 的资料范围](advisor.md#自动带入与按需查阅)
- **用参考图生图**。剧情模型通过 `generate_image` 选择提示词、参考图编号和允许的尺寸。正文提交后，生图服务收到所选参考图的完整画面。看图和生图都会在发送前移除 PNG 内嵌的角色卡资料。画质由用户设定。超出配音或生图额度时，运行时拒绝整项登记。
- **按当前设置重做**。配音使用原片段所属剧情模型与当前配音模型的角色表；旧片段未记录剧情模型时，使用故事当前模型。插图优先采用当前固定画幅；允许剧情选图幅时，沿用原宽高比和当前分辨率档位，原请求仅指定分辨率时仍由服务决定画幅。

配音保存为 WAV，图片保留服务返回的 PNG、JPEG 或静态 WebP。产物随回复版本保存，清理普通缓存会保留。个人数据包可携带这些文件，压缩后上限 256 MiB，展开后上限 512 MiB。播放、查看与重试操作见[游玩指南](story.md#角色配音与剧情插图)。
