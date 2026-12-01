# 应用架构与职责

游玩、咨询和制卡共用模型传输与存储，各自维护独立上下文。用户开启资料调查后，剧情模型可委派调查者查阅获授权的来源。设计说明见[剧情运行时](story.md)、[参谋 agent](advisor.md)、[制卡 agent](card-author.md)和[资料调查](novel-research.md)。

```mermaid
flowchart TD
    UI[Vue 界面] --> API[FastAPI]
    API --> STORY[剧情运行时]
    API --> EDIT[制卡 agent]
    API --> ADVISOR[参谋 agent]
    STORY -->|按授权委派| RESEARCH[资料调查者]
    RESEARCH -->|报告或提问| STORY
    STORY --> SHARED[共享存储、检索、传输与脚本能力]
    EDIT --> SHARED
    ADVISOR --> SHARED
```

## 正式角色与职责

| 角色 | 职责 | 代码入口与边界 |
|---|---|---|
| 剧情模型 | 通过工具检索、维护笔记并生成正文 | [story/agent.py](../../src/tavern/story/agent.py)；独立模型循环 |
| 制卡 agent | 新建角色卡，编辑或适配角色卡与世界书草稿 | [character/card_author.py](../../src/tavern/character/card_author.py)；用户审阅后保存角色卡与世界书。明确授权的用户角色修改随任务成功提交 |
| 参谋 agent | 查阅故事、咨询与联网；按明确要求更新本轮偏好 | [advisor/runtime.py](../../src/tavern/advisor/runtime.py)；使用独立咨询记录和偏好草稿 |
| 资料调查者 | 按委派查阅参考文件或公共网页，向剧情模型报告或提问 | [novel/worker.py](../../src/tavern/novel/worker.py)。使用独立额度，文件与联网权限随任务固定 |

[application/service.py](../../src/tavern/application/service.py) 管理游玩服务和共享资源。[ScriptRuntime](../../src/tavern/scripting/runtime.py) 执行隔离卡片脚本，[StoryRuntime](../../src/tavern/story/runtime.py) 负责回合调度与提交。

## 数据所有权与事务

SQLite 是剧情和状态的权威来源。消息通过父节点构成历史，快照保存状态、记忆、世界书注入、脚本变量与对话设定草稿。完成正文处理与回调后，消息、快照、会话 head/revision 和提交事件在同一事务中生效。

| 机制 | 约束 |
|---|---|
| `operation_id` | 会话内幂等；相同操作及内容返回原结果，不重复执行 |
| `expected_revision` | 乐观并发检查，拒绝覆盖已变化的会话 |
| 回合互斥 | 一个会话只允许一个运行或待审核回合 |
| SSE | 观察执行，不控制生命周期；断开不取消生成 |
| 前端请求归属 | 按事件序号去重，切换会话后忽略旧请求响应 |

书架角色卡保存使用 revision。创建故事时复制角色资料、脚本权限和依赖清单，书架后续保存或删除不改变旧故事。书库世界书同样按副本挂载：条目复制进对话级角色卡，来源记录保存在快照中，书库后续修改只在用户重新载入时进入对话，见[世界书库与挂载](../guides/worldbooks.md)。编辑草稿和副本共同保护引用资源。

独立分支复制可见消息前缀和快照，重映射记忆来源及世界书锚点；删除源会话不影响分支。编辑或同步对话设定会把最新回复复制为同一轮的新版本，以同一套规则重映射该回复的引用和请求轨迹，见 [message_copy.py](../../src/tavern/storage/message_copy.py)。操作语义见[回合生命周期](story.md#回合生命周期)。

## 设置与恢复

设置文档按 `story` 和 `shared` 持久化，运行时读取当前操作的配置快照。剧情模型、参谋 agent 与制卡 agent 独立配置模型。Agent 工作记录按回合汇集运行时事件。

数据库格式版本、升级前备份与迁移规则见[设置 API](../reference/settings-api.md#数据库与设置迁移)；不支持的版本在写入前报错。

剧情快照持续保留，恢复和回复版本切换使用对应快照。详细诊断可以清理，但剧情、分支及恢复所需记录不作为旧日志删除。存储策略见[安装与维护](../guides/maintenance.md#清理与资源保留)。

## 上下文与模型传输

检索器输出最终候选、准入证据和递归结果。剧情模型的自动注入和主动检索使用同一准入规则。中途世界书随其对话锚点进入窗口。

剧情模型使用独立的工具循环和上下文编译。通用管理工具不进入模型白名单。最终 HTTP 请求统一检查协议并保存接口观测，超量发送遵循[文本完整性](text-integrity.md)。

模型业务输入使用[数据边界](model-data-boundary.md)定义的自然语言投影和短引用。持久身份、指纹、schema 与初始化账本留在运行时；原始快照仍保存完整数据。

各 agent 共用[模型传输](../reference/model-api.md)，按对话管理原生回复和动态上下文记录。固定依赖版本和最终请求序列化测试共同保护升级。

## 脚本与资源隔离

角色 HTML 运行在不含 `allow-same-origin` 的 sandbox iframe 中，桥接检查来源窗口和随机通道。服务端脚本 realm 阻止网络、不接触 API 密钥、每回合重新建立；持久数据必须通过变量 API 保存。

卡片没有角色脚本、消息脚本、InitVar 且 MVU 数据为空时，回合先由 Runtime 按 SDK 语义在内存中维护镜像，遇到启用的正则、变量补丁或消息脚本时才建立 realm 并装入当前镜像。结果与始终建立 realm 一致，但不用 MVU 的对话因此不必启动后台浏览器。

CSP 与请求拦截之外，桌面 realm 在每个文档（含新建子 frame）执行前禁用 WebRTC 连接构造器，防止 ICE 流量绕过资源回调；Android realm 沿用原生宿主的文档起始网络限制。

`ScriptRuntime` 与制卡 agent 的本地验证只通过 [realm.py](../../src/tavern/scripting/realm.py) 定义的后端接口操作隔离页面，接口说明列出各后端必须保持的隔离与加载约定。

- 桌面后端为 [playwright_realm.py](../../src/tavern/scripting/playwright_realm.py)，由 Playwright 驱动系统 Edge/Chrome 稳定版，不随包附带浏览器。
- Android 使用 [android_realm.py](../../src/tavern/scripting/android_realm.py)，通过管道与独立的 WebView 进程通信：故事脚本在 `:realm`，制卡验证与依赖打包在 `:realm_tools`。
- 页面拥有独立来源，网络请求只能由资源回调提供内容，不能访问主界面的 cookie、启动令牌或原生能力。
- Android 脚本取消或超时会重置所在进程，进程内的环境随之失效，之后可重新启动新环境；另一类进程不受影响。

解析卡片外部依赖时，优先复用卡级缓存或旧会话已落盘的内容，缺失项下载后按哈希缓存。解析结果回填卡级清单，每个故事保存自己的依赖清单。隔离页面中的 esbuild-wasm 只读取清单内的 ES 模块，离线打包；缺失模块直接报错。lodash、jquery、zod、yaml 映射到兼容 SDK 的全局对象，详见[兼容矩阵](../guides/compatibility.md)。`npm run build:sdk` 同时打包脚本工具及其许可，用户无需另装 Node.js；桌面使用 Playwright 自带的 Node 驱动。

服务只监听 loopback，并校验 Host/Origin。API 密钥保存在后端配置，设置响应只提供配置状态；完整备份包含这些密钥，需按私有数据保存。ChatGPT 凭据单独绑定当前安装，迁移后重新连接。窗口、日志、索引和模型权重有不同生命周期。

Android 宿主每次启动生成随机令牌，通过 `TAVERN_STARTUP_TOKEN` 传入后端；API 与静态资源都进行常量时间认证。主 WebView 使用 `tavern_session` 的 HttpOnly、SameSite=Strict cookie，原生请求可使用 `X-Tavern-Token` 请求头。令牌模式同时固定实际监听端口的 Host，并拒绝开发服务器的跨来源例外；健康接口只返回平台能力，不回传令牌。桌面未设置该环境变量时保持原本的本地访问边界。
