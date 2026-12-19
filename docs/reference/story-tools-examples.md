# 剧情工具描述与调用示例

按名称在[工具速查](story-tools-summary.md#完整工具列表)选择工具，可直接跳到本页的源码描述、请求与成功返回。参数约束与错误恢复见[完整协议](story-tools.md)。

各示例独立使用同一虚构场景和默认返回选项。`H1` 是向导的开场白，`H2` 是用户的首条输入“我明天去港口。”，本轮接收的各段正文共用 `H3`。

示例所用工具及剧情规划已开启，本轮已授权更新变量和修改设定，设定和笔记的当前全文已在上下文中。资料调查示例已配置可用来源，媒体示例已选好连接和人物参考图 I1。异步状态以实际任务为准。

## `find_lore_for_edit`

```text
Find worldbook entries to edit. For background while writing, use recall_lore instead.
Matches literal text in titles, keywords and content, including disabled entries; query=* lists entries. Returns L handles with short previews for locating targets; use read_lore_entry to see an entry in full. Script and variable-rule entries are not listed.
```

请求：

```json
{"query":"港口"}
```

成功返回：

```json
{"ok":true,"data":{"matches":[{"ref":"L1","title":"港口","preview":"港口 港口 港口有一座灯塔。"}],"notice":"preview 仅用于定位；需要了解或核对目标完整内容时，使用 read_lore_entry。"}}
```

## `read_lore_entry`

```text
Read one worldbook entry in full by L handle: title, content, keys, secondary_keys and enabled. Script, variable-rule and initialization entries are protected and cannot be read.
```

请求：

```json
{"ref":"L1"}
```

成功返回：

```json
{"ok":true,"data":{"ref":"L1","title":"港口","content":"港口有一座灯塔。","keys":["港口"],"secondary_keys":[],"enabled":true}}
```

## `recall_lore`

```text
Look up worldbook background for the story. To find entries to edit, use find_lore_for_edit.
Write a short, self-contained query in the worldbook's language. Each match has an L handle and either a preview of its opening or its complete text. Use read_lore_full for details beyond a preview. Entries already in this context are left out, and entry conditions, cooldowns or relevance limits may leave no matches. Only complete current text counts as evidence for editing.
```

请求：

```json
{"query":"港口"}
```

成功返回：

```json
{"ok":true,"data":{"matches":[{"ref":"L1","title":"港口","text":"<lorebook>\n港口有一座灯塔。\n</lorebook>"}]}}
```

## `read_lore_full`

```text
Read the complete frozen story text of one or more admitted worldbook entries by L handle. Use only when details beyond a preview are needed. Returns entries in requested order.
```

请求：

```json
{"refs":["L1"]}
```

成功返回：

```json
{"ok":true,"data":{"entries":[{"ref":"L1","text":"港口有一座灯塔。"}]}}
```

## `revise_content`

```text
Edit character settings and worldbook entries with semantic actions: set_character, add_lore, update_lore and remove_lore. Use these actions, not JSON Patch or storage IDs.
Only for turns whose instructions authorize content edits; authorization from earlier turns does not carry over, and calls without it are REJECTED.
Omitted properties stay unchanged, and a failed batch changes nothing. Success returns the final contents of each changed target, which count as current for later edits. Script-bearing targets and execution settings are protected.
```

请求：

```json
{"operations":[{"op":"set_character","field":"description","value":"新的角色描述。"}],"comment":"用户要求调整描述"}
```

成功返回：

```json
{"ok":true,"data":{"saved_to_draft":true,"added_refs":[],"characters":[{"ref":"description","text":"新的角色描述。"}],"entries":[],"removed_refs":[]}}
```

## `search_history`

```text
Search this branch's dialogue by literal text. Use short fragments; query=* lists recent messages. Returns H references with optional previews; use read_history for the full text. Earlier tool calls are not searchable.
```

请求：

```json
{"query":"港口"}
```

成功返回：

```json
{"ok":true,"data":{"matches":[{"ref":"H2","role":"user","preview":"我明天去港口。"}],"notice":"使用 read 工具读取完整原文。"}}
```

## `read_history`

```text
Read original dialogue in full by H reference (H12) or closed span (H12-H18), including the current user input. A span returns every message in order.
```

请求：

```json
{"ref":"H2"}
```

成功返回：

```json
{"ok":true,"data":{"ref":"H2","role":"user","text":"我明天去港口。"}}
```

## `search_notes`

```text
Search active notes by literal text in keys or content; query=* lists notes. Returns keys with optional previews. Note contents are not automatically injected; use read_note for the full text.
```

请求：

```json
{"query":"港口"}
```

成功返回：

```json
{"ok":true,"data":{"matches":[{"key":"计划/港口","kind":"plan","status":"active","sources":[],"preview":"明天去港口。"}],"notice":"使用 read 工具读取完整原文。"}}
```

## `read_note`

```text
Read a note in full by key, including archived notes. Metadata may include kind and H sources.
```

请求：

```json
{"key":"计划/港口"}
```

成功返回：

```json
{"ok":true,"data":{"key":"计划/港口","kind":"plan","status":"active","sources":[],"text":"明天去港口。"}}
```

## `write_note`

```text
Create a note or fully replace one by key. Updates are cumulative: start from the note's current text, keep information that is still valid, and record how things happened and changed, not just the current state. Attribute claims to whoever made them, keep uncertainty visible, and treat retracted information as no longer valid.
kind: fact needs H sources from this branch; hypothesis marks uncertainty; plan records a character's own intentions inside the story. Author-level outlines belong in write_plot.
Writing to an archived key reactivates it.
```

请求：

```json
{"key":"计划/港口","content":"用户表示明天去港口。","kind":"fact","sources":["H2"]}
```

成功返回：

```json
{"ok":true,"data":{"key":"计划/港口","saved_to_draft":true}}
```

## `archive_note`

```text
Archive a note that is no longer relevant. It drops out of normal searches but stays readable by key; nothing is deleted. Writing to the same key reactivates it.
```

请求：

```json
{"key":"计划/港口"}
```

成功返回：

```json
{"ok":true,"data":{"key":"计划/港口","archived":true}}
```

## `write_plot`

```text
Create or fully replace this branch's author-level outline. Build on <tavern_plot> or your later successful write, preserving its structure and all still-valid material. Keep each anchor (锚点) and its severity (冷酷度) unchanged until fulfilled or the user asks out of character to change it.
Other plans are revisable possibilities. Keep the outline separate from established events, character knowledge and decisions reserved for the user.
```

请求：

```json
{"content":"## 核心\n- 守塔人为何藏起旧信？\n## 锚点\n- 【严酷】旧信出自守塔人已故的兄长；七日后补给船靠港，守塔人随船离岛。\n## 各方动向\n- 守塔人：想让旧信永远沉默；若用户追问，会提前出海。\n## 当前阶段\n- 若用户前往港口，守塔人的隐瞒引出冲突。\n## 伏笔\n- 旧信的火漆：远期视选择揭开来历，尚未回收。"}
```

成功返回：

```json
{"ok":true,"data":{"saved_to_draft":true}}
```

## `write_handoff`

```text
Update the handoff in this window. Use the latest <tavern_memory> or your later successful write. Recheck points flagged for changed sources.
- Append chapters for lasting events, relationship changes, promises, debts, secrets and who knows them, and recurring people, items or places. One-off details remain available via read_history.
- For add, give a title and points. Omit through to cover unarchived history through the last committed message. Set through only to split chapters deliberately. Use revise for corrections and merge the oldest adjacent chapters near the total limit.
- Replace current in full with the scene, relationships, constraints, unresolved issues and tone. Keep events in chapters and detailed notes and the plot outline in their own records.
- Refs are optional for precise lookup. Chapter refs stay within their chapter. Current may cite any H readable with read_history, including this turn's input and accepted story.
```

请求：

```json
{"current":[{"text":"明天去港口，相关笔记：计划/港口。"}]}
```

成功返回：

```json
{"ok":true,"data":{"saved_to_draft":true,"window":1,"chapters":[],"notice":"正文完成后与本回合统一提交。"}}
```

## `new_context`

```text
Call alone to switch windows. A mixed batch is rejected in full. Earlier tool calls leave the window, and the turn continues with its remaining call budget.
- Switch only on a runtime context notice. On a budget reminder, plan to switch at a natural break. On a forced-rollover notice, switch now.
- Count keep_recent backward from the LAST committed H in the original history range (原始历史), rounding up to whole exchanges. This turn's user input and accepted story stay separately and use none of that count. With history H1-H9, input H10 and accepted story H11, keep_recent=2 keeps H8-H9 plus H10-H11. The last departing message is H7.
- If chapters cover everything leaving, use just keep_recent. Otherwise add a chapter for the uncovered lasting events and changes. Give its title and points and omit through so the runtime sets the endpoint. Chapter refs must stay inside that chapter.
- When supplying handoff, include current in full, covering the scene, relationships, constraints, open issues and tone. Refs are optional. Current may cite any H readable with read_history, including this turn's accepted story. Keep full notes and the plot outline separate.
```

请求：

```json
{}
```

成功返回：

```json
{"ok":true,"data":{"saved_to_draft":true,"window":2,"chapters":[],"notice":"正文完成后与本回合统一提交。"}}
```

## `read_state`

```text
Read runtime variables by JSON Pointer.
- scope=mvu (default): the MVU variables (stat_data), with the same paths as patch_state, e.g. /hp.
- scope=full: all visible runtime state, including stat_data.
- scope=other: everything except stat_data.
An empty path reads the whole scope. To refresh all MVU variables before patching, use path="" and scope="mvu".
```

请求：

```json
{}
```

成功返回：

```json
{"ok":true,"data":{"path":"","scope":"mvu","text":"{\"hp\":8}"}}
```

## `patch_state`

```text
Apply MVU JSON Patch only with this turn's authorization. When variable updates are authorized, submit at least one successful patch this turn (validation failures may be corrected and retried and do not count as success). If nothing changed, submit operations=[]. An empty patch needs no prior read.
Paths are relative to stat_data (e.g. /hp). Follow the latest <mvu_rules>, match values to the final story and cite story evidence in comment. Keep MVU blocks out of the prose.
```

请求：

```json
{"operations":[],"comment":"本轮变量无变化"}
```

成功返回：

```json
{"ok":true,"data":{"saved_to_draft":true,"patch_state_completed":true,"notice":"已确认本轮变量无变化；未执行变量补丁或脚本回调。"}}
```

## `read_character`

```text
Read one character setting in full: name, description, personality, scenario, mes_example, system_prompt or post_history_instructions. Missing fields return null; script-bearing fields are protected.
```

请求：

```json
{"ref":"description"}
```

成功返回：

```json
{"ok":true,"data":{"ref":"description","exists":true,"text":"角色描述。"}}
```

## `set_retrieval_query`

```text
Set clues for next turn's automatic worldbook lookup: the scenes, people, places or unresolved issues likely to matter, with anticipated events marked as anticipated. The last successful call this turn wins; query="" clears this turn's clues without touching earlier turns. Clues never appear in the story.
```

请求：

```json
{"query":""}
```

成功返回：

```json
{"ok":true,"data":{"saved_to_draft":true}}
```

## `roll_dice`

```text
Roll one or more checks in order. Follow the applicable game rules. Returns totals, actual faces and kept/dropped dice. Use Roll20 notation: arithmetic, kh/kl/dh/dl, r/ro, !/!!/!p, success counts (8d10>8 counts 8 or higher). Use calculate for programs and bulk simulations. Limits: 1–32 checks, 40 characters per label, 256 ASCII characters per formula, 1–1000000 sides per numbered die, 256 individual dice including rerolls across the call, 32 KiB result.
```

请求：

```json
{"checks":[{"label":"固定修正","formula":"1d1+2"}]}
```

成功返回：

```json
{"ok":true,"data":{"rolls":[{"label":"固定修正","formula":"1d1+2","total":3,"pools":[{"sides":1,"dice":[{"value":1}],"total":1}]}]}}
```

## `calculate`

```text
Compute a JSON value in fresh, isolated JavaScript with Math.random() and roll(formula). Prefer roll_dice for ordinary checks. Supply all program inputs in code. For roll('4d6kh3').total + 3, the runtime records actual dice and kept/dropped results. Roll20 syntax supports arithmetic, kh/kl/dh/dl, r/ro, !/!!/!p and success counts (8d10>8 counts 8 or higher). Follow any applicable rules when choosing rolls. Summary mode is for bulk statistics. Limits per call: 1200 ms in JavaScript, 16 MiB guest heap, 32 KiB JSON result, 256 individual dice in detail or 20000 in summary, 1–1000000 sides per numbered die, 1–256 UTF-16 code units per formula (inclusive).
```

请求：

```json
{"code":"[2, 5, 8].reduce((sum, hit) => sum + Math.max(0, hit - 3), 0)","commentary":"三段伤害分别扣除护甲，再合计。"}
```

成功返回：

```json
{"ok":true,"data":{"value":7}}
```

## `start_novel_research`

```text
Delegate a question about reference material to a new read-only investigator. Returns an R reference immediately; the investigator runs in the background and can continue across turns. It cannot see your context, so write a self-contained question and pass only the background it needs. Limits: 3 investigators per branch until destroyed, 5 starts per story turn; destroying or regenerating does not return a start.
```

请求：

```json
{"question":"查证人物早年经历","background":"本局尚未遇见此人"}
```

成功返回：

```json
{"ok":true,"data":{"ref":"R1","status":"running","created":true,"notice":"调查已在后台开始。本轮正文需要结论时，用 wait_novel_research 等待。"}}
```

## `list_novel_research`

```text
List investigators that are not destroyed: status, remaining requests and seconds, whether a report or question is waiting to be delivered, and any failure reason. Also returns free slots and starts left this turn.
```

请求：

```json
{}
```

成功返回：

```json
{"ok":true,"data":{"investigators":[],"slots_remaining":3,"starts_remaining_this_turn":5}}
```

## `message_novel_research`

```text
Send a follow-up question, or an answer to an investigator's question. It continues in its existing context with its remaining quota, restarting if paused or failed; quota is never refilled, and an investigator with no quota left cannot take messages.
```

请求：

```json
{"ref":"R1","message":"请注明资料适用的年代"}
```

成功返回：

```json
{"ok":true,"data":{"ref":"R1","status":"running","notice":"报告、提问和失败通知会在本次工具结果之后作为单独消息出现；已发出的正文不会被改写。"}}
```

## `wait_novel_research`

```text
Wait until an investigator reports, asks a question or stops running. Returns its status only; a report or question appears as a separate message right after this result. Timing out does not cancel the investigator: wait again, or continue without it.
```

请求：

```json
{"ref":"R1","timeout_seconds":30}
```

成功返回：

```json
{"ok":true,"data":{"ref":"R1","status":"completed","notice":"报告、提问和失败通知会在本次工具结果之后作为单独消息出现；已发出的正文不会被改写。"}}
```

## `resume_novel_research`

```text
Restart a paused or failed investigator in its existing context with its remaining quota. Quota is never refilled; an investigator with no quota left cannot be resumed.
```

请求：

```json
{"ref":"R1"}
```

成功返回：

```json
{"ok":true,"data":{"ref":"R1","status":"running","notice":"报告、提问和失败通知会在本次工具结果之后作为单独消息出现；已发出的正文不会被改写。"}}
```

## `destroy_novel_research`

```text
Cancel an investigator and free its slot; delivered reports and history are kept. Use once its report and any needed follow-ups are done; keep it only for a concrete follow-up. Refused while a report or question from it is still waiting to be delivered.
```

请求：

```json
{"ref":"R1"}
```

成功返回：

```json
{"ok":true,"data":{"ref":"R1","status":"destroyed"}}
```

## `generate_speech`

```text
Arrange a character voice clip. Generation starts only after this story turn is committed. Text is used exactly as supplied, without comparison to the story.
```

请求：

```json
{"text":"明天在灯塔见。","speaker":"向导","delivery":"轻声"}
```

成功返回：

```json
{"ok":true,"data":{"saved_to_draft":true,"message":"已登记；正文接受并提交后开始生成，可在回复下查看进度"}}
```

## `generate_image`

```text
Arrange one story illustration. Generation starts only after this story turn is committed. Quality and model are controlled by the user.
```

请求：

```json
{"prompt":"雨中的港口灯塔","references":["I1"],"size":"1536x1024"}
```

成功返回：

```json
{"ok":true,"data":{"saved_to_draft":true,"message":"已登记；正文接受并提交后开始生成，可在回复下查看进度"}}
```

## `view_image`

```text
View an authorized reference or a completed story image with your current model. Does not generate an image.
```

请求：

```json
{"ref":"I1"}
```

成功返回：

```json
{"ok":true,"data":{"ref":"I1","name":"人物参考","message":"原图将在本批工具结果后提供"}}
```

## `begin_story`

```text
Start one new story segment. Call alone with {}. After success, write only the new story text in the next response, with no tool calls. Wait for the receipt before using more tools. Usually write the whole reply in one segment. At most 3 accepted segments per turn. Never repeat or change accepted prose. Other tools may run before, between or after segments.
```

请求：

```json
{}
```

成功返回：

```json
{"ok":true,"data":{"segment":1,"message":"已开写第 1 段。下一次回复只写本段新增正文，不调用工具。接收后可继续使用工具。"}}
```

## `present_ui`

```text
Show an interactive map or diagram when useful. Place graphics before, between or after story segments in reading order. Always call begin_story separately. Up to 3 successful specs per turn. Graphics are frozen. To revise one, send a complete spec in a later turn. Exclude HTML, SVG, scripts and URLs.
{"root":"map","elements":{"map":{"type":"Scene","props":{"title":"Map","height":300,"selection":{"$state":"/selection"},"items":[{"kind":"label","x":50,"y":50,"text":"Gate","anchor":"middle"}]},"children":[]}},"state":{"selection":"","detail":""}}
Build one tree of 1-40 elements with 1-3 Scenes. Keys match [A-Za-z][A-Za-z0-9_-]{0,30}. All elements need type, props and children. Only Stack may list child keys. state has exactly selection (max 40 chars) and detail (max 4000).
Stack takes direction vertical|horizontal. Text takes text (string or {$state:'/detail'}). Button takes label (1-60 chars).
Use the Scene selection binding shown above. Scene title is 1-120 chars, height 240-600 px, items 1-100 in draw order (labels last). Coordinates are 0-100% of width (768 px) for x/width/rx and of scene height for y/height/ry.
Item fields by kind. Omit showFor to always show the item, or list 1-12 selection values.
rect x,y,width,height,fill,stroke
ellipse x,y,rx,ry,fill,stroke
line x1,y1,x2,y2,stroke,dashed?
path points (2-30 [x,y] pairs joined by straight segments),closed,fill,stroke,dashed?
label x,y,text (1-200 chars),anchor start|middle|end
Paint is none|surface|muted|ink|accent|secondary. Dash and label unconfirmed relations. Keep labels apart.
Button.on.press sits beside props and takes one {action,params} or a list of 1-3. setState params are {statePath:'/selection'|'/detail',value}. composeDraft params are {text:string or {$state:'/detail'}}. It only appends to the user's input for editing and sending. Keep the spec out of story prose.
```

请求：

```json
{"spec":{"root":"map","elements":{"map":{"type":"Scene","props":{"title":"港口","height":240,"selection":{"$state":"/selection"},"items":[{"kind":"label","x":50,"y":50,"text":"灯塔","anchor":"middle"}]},"children":[]}},"state":{"selection":"overview","detail":""}}}
```

成功返回：

```json
{"ok":true,"data":{"saved_to_draft":true,"message":"图形已接收，随本轮正文统一提交；界面操作仅改变本地显示或填写输入框。"}}
```

## 运行时追加的描述

以下文本以一个空格追加在工具描述末尾；占位符发送前替换为配置值。

| 工具 | 追加文本全文 | 条件 |
|---|---|---|
| `write_handoff` | `Limits: current {handoff_tokens} tokens, each chapter {chapter_tokens}, all chapters {chapters_total_tokens}.` | 当前交接、单章与章节总量上限。 |
| `new_context` | `Limits: current {handoff_tokens} tokens, each chapter {chapter_tokens}, all chapters {chapters_total_tokens}.` | 同上，适用于换窗时提交的交接。 |
| `write_note` | `Content limit: {note_tokens} tokens.` | 当前单条笔记上限。 |
| `write_plot` | `Content limit: {plot_tokens} tokens.` | 当前剧情规划上限。 |
| `recall_lore` | `Uses {channel_names} recall.` | 提供检索设置时追加；通道依次去重，映射为 keyword、BM25、semantic；多项使用逗号及最后的 ` and ` 连接。 |
| `recall_lore` | `Reranking orders and filters candidates by relevance.` | 开启 reranker 时追加在上一句之后。 |
