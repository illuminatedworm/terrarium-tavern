# 前缀缓存诊断

[probe_prefix_cache.py](probe_prefix_cache.py) 用合成文本对比同一接入、同一模型在不同请求下的缓存用量。脚本不读取故事数据库、应用凭据或应用代理，也不调用工具。要检查真实回合的工具、断点和请求前缀，见[缓存链路评估](../docs/development/validation.md#缓存链路评估)。

## 先检查请求

默认只把请求写到本地。将示例网址和 `--model` 换成待测接入和模型。默认模型名为 `claude-opus-4-6`，默认协议为 `chat_completions`。

```powershell
.venv/Scripts/python.exe tools/probe_prefix_cache.py --base-url https://example.com
```

**加上 `--run` 会实际发送请求，可能产生费用。** 一次最多顺序发送六个请求，每次输出上限 64 tokens。请求失败即停止并返回非零退出码，无自动重试。按隐藏提示输入测试密钥，或用进程环境变量 `TAVERN_PROBE_API_KEY` 提供。不要将密钥写在命令参数或跟踪文件里。默认直连，使用代理时明确传入 `--proxy <代理地址>`。

```powershell
.venv/Scripts/python.exe tools/probe_prefix_cache.py --base-url https://example.com --mode native --run
.venv/Scripts/python.exe tools/probe_prefix_cache.py --base-url https://example.com --api responses --mode default --rule-count 400 --run
.venv/Scripts/python.exe tools/probe_prefix_cache.py --base-url https://example.com --api messages --mode native --rule-count 400 --run
```

## 请求之间改了什么

| 用例 | 相对上一条的变化 |
|---|---|
| `baseline` | 初始请求包含固定规则、历史、用户问题 A 和末尾状态 01 |
| `exact_repeat` | 完全重复 |
| `user_tail_changed` | 问题 A 改为 B |
| `system_tail_changed` | 末尾状态 01 改为 02 |
| `changed_exact_repeat` | 完全重复 |
| `append_exchange` | 在末尾追加助手回复 OK 和新的用户输入 |

`--select baseline,exact_repeat` 只运行选定用例，顺序仍按表格。`--status-role user` 把末尾状态改为用户消息，用例名保持不变。`--rule-role developer` 可检查接入如何处理开头的 developer 消息。

用 `--verify-tail` 把固定回复任务换成英译法颜色词，第 1–6 条预期依次为 `rouge`、`rouge`、`bleu`、`BLEU`、`BLEU`、`VERT`。脚本记录实际回答和精确匹配结果。若不匹配，先对比冷启动与无标记请求，单靠回答无法区分模型未遵从、字段丢失与缓存复用错误。

## 协议与标记

| `--mode` | 请求内容 |
|---|---|
| `explicit`（默认） | `prompt_cache_options.mode=explicit`，不放断点 |
| `instructions` | 同样的选项，在开头规则块增加 `prompt_cache_breakpoint` |
| `native` | 开头规则块带 `cache_control.type=ephemeral`，不传上述选项 |
| `default` | 不传显式选项或标记 |

- `--api responses` 使用 `input`、`store=false` 和 `max_output_tokens`，列表中的文本块改为 `input_text`。`--cache-key` 用于传递固定路由键，与断点分开。
- `--api messages` 使用 `x-api-key` 和 `anthropic-version`。系统消息按顺序移到顶层 `system` 数组，固定规则和动态状态分块。只支持 `default` 或 `native` 模式，要求规则角色为 `system`，不接受 `--cache-key`。分析原生 Messages 用量时，分别查看普通输入、缓存读取和缓存写入。

## 解读结果

- 默认在 `.cache/prefix-cache-probes/` 下新建目录，已有同名目录时拒绝覆盖。`requests.json` 保存合成请求。实际发送后，`results.jsonl` 记录请求哈希、时间、HTTP 状态、原始用量、归一化缓存数据和错误。授权头不写入记录，只有 `--verify-tail` 会额外保存回答文本。
- 独立实验用不同的 `--tag`，标签也出现在规则正文。重复使用标签可能复用另一组实验的缓存。缺失计数保持未知，同义写入字段不相加，冲突会单独标记。
- `--rule-count` 可取 110–400，默认 240。按本地参考分词器，110、240、400 条对应的稳定前缀约为 2,700、5,800、9,600 tokens。实际计数看接口返回。短前缀未命中、HTTP 200 或一次重复命中，都不足以证明标记是否生效。
- 中转服务可能重排系统消息或丢弃标记。脚本看不到上游转发内容、账号路由和账单。结论只适用于所测接入与模型。
