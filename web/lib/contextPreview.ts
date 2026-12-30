const contextLabels: Record<string, string> = {
  system: '系统提示',
  rules: '规则',
  lore: '世界书（按设定位置）',
  lore_constant: '顶部常驻世界书',
  lore_depth: '世界书（历史深度插入）',
  lore_conversation: '中途注入世界书',
  character: '角色',
  card_system_prompt: '角色卡系统提示',
  card_personality: '角色卡性格',
  card_scenario: '角色卡场景',
  system_prompt: '角色卡系统提示',
  description: '角色卡描述',
  personality: '角色卡性格',
  scenario: '角色卡场景',
  persona: '用户',
  examples: '示例',
  memory: '记忆',
  handoff: '交接笔记',
  handoff_chapters: '交接章节',
  roleplay_draft: '本轮正文草稿',
  ending: '尾声专用协议补丁',
  kemini_filler: 'Kemini 填充文本',
  kemini_clear: 'Kemini 清理提示',
  kemini_identity: 'Kemini 身份提示',
  kemini_info: 'Kemini 背景说明',
  kemini_roleplay: 'Kemini 角色扮演要求',
  kemini_acknowledgement: 'Kemini 确认回复',
  kemini_control: 'Kemini 输出要求',
  note_list: '长期笔记目录',
  agent_tools: '当前窗口工具记录',
  turn_commit: '回合完成标记',
  context_status: '窗口与记忆状态',
  context_policy: '上下文窗口机制',
  cloud_compaction: '云端压缩状态',
  context_budget: '窗口预算提示',
  mvu_rules: 'MVU 变量规则',
  turn_variable_instruction: '本轮变量授权',
  tool_definitions: '工具定义',
  history: '历史',
  tool_protocol: '工具协议',
  plot: '剧情规划',
  author_note: '作者注释',
  state: '状态',
  input: '本轮输入',
  post: '后置指令',
  inject: '脚本注入',
  turn_instruction: '补充要求',
  regenerate_instruction: '重生成要求',
  regenerate_reference: '待重写回复参考',
  reply_correction: '回复纠正要求',
  'provider-fallback': '兼容提示',
  session_preference: '本轮偏好',
  chat_framing: '请求封装',
};
export function contextLabel(source: string) {
  const kind = contextKind(source);
  return contextLabels[source] || contextLabels[kind] || source || '其他';
}

export function contextKind(source: string): string {
  const value = source || 'other';
  if (value === 'agent_tools') return 'history';
  return /^lore(?:_|:|$)/.test(value) ? 'lore' : value.replace(/_.*/, '') || 'other';
}

// A portable replay of the same named tool uses JSON again. Only a native
// call within this assistant message proves that the input is plain text.
function nativeTextInput(item: any, callId: string): string | undefined {
  return item._native_response?.items?.find(
    (entry: any) => entry.type === 'custom_tool_call' && entry.call_id === callId,
  )?.input;
}

export function contextMessageContent(item: any): string {
  const parts = [];
  if (item.content)
    parts.push(typeof item.content === 'string' ? item.content : JSON.stringify(item.content, null, 2));
  for (const call of item.tool_calls || []) {
    const fn = call.function || {};
    const input = nativeTextInput(item, call.id);
    if (input !== undefined) {
      parts.push(`原生文本工具 · ${fn.name} · ${call.id}\n${input}`);
      continue;
    }
    let args = fn.arguments ?? '';
    try {
      args = JSON.stringify(typeof args === 'string' ? JSON.parse(args) : args, null, 2);
    } catch {
      // Preserve malformed arguments exactly so the preview can explain tool errors.
    }
    parts.push(`工具调用：${fn.name || call.name || '未知工具'}${call.id ? ` · ${call.id}` : ''}\n${args}`);
  }
  if (item.role === 'tool' && item.tool_call_id) parts.unshift(`工具返回 · ${item.tool_call_id}`);
  return parts.join('\n\n') || '（无文本内容）';
}

/** Category shares of the preview-only local tokenizer reference. */
export function summarizeBudgetSources(
  sources: Record<string, number> | null | undefined,
  total: number,
  labelFor: (source: string) => string,
) {
  const totals = new Map<string, { kind: string; tokens: number }>();
  for (const [source, tokens] of Object.entries(sources || {})) {
    const label = labelFor(source);
    const entry = totals.get(label) || { kind: contextKind(source), tokens: 0 };
    entry.tokens += Number(tokens);
    totals.set(label, entry);
  }
  return Array.from(totals, ([label, { kind, tokens }]) => ({
    label,
    kind,
    tokens,
    percent: Math.round((tokens / Math.max(1, total)) * 10000) / 100,
  }));
}

/**
 * One-line row preview: the leading wrapper tag (`<lorebook>`,
 * `<story_history ref='H3' role='user'>`) is shown apart from the text.
 */
export function contextExcerpt(item: any): { tag: string; attrs: Record<string, string>; text: string } {
  let text =
    typeof item.content === 'string' ? item.content : item.content ? JSON.stringify(item.content) : '';
  if (!text && item.tool_calls?.length)
    text = item.tool_calls
      .map((call: any) => {
        const args = nativeTextInput(item, call.id) ?? call.function?.arguments ?? '';
        return `${call.function?.name || call.name || '工具'}(${args})`;
      })
      .join(' ');
  const tag = /^\s*<([A-Za-z][\w-]*)((?:\s+[\w-]+='[^']*')*)\s*>/.exec(text);
  const attrs: Record<string, string> = {};
  if (tag) {
    for (const [, key, value] of tag[2].matchAll(/([\w-]+)='([^']*)'/g)) attrs[key] = value;
    text = text.slice(tag[0].length).replace(new RegExp(`</${tag[1]}>\\s*$`), '');
  }
  return { tag: tag?.[1] || '', attrs, text: text.replace(/\s+/g, ' ').trim().slice(0, 240) };
}

export function groupContext(items: any[], labelFor: (source: string) => string) {
  const groups: Array<{
    id: string;
    source: string;
    kind: string;
    label: string;
    anchor: string;
    items: any[];
    /** Sum of the preview-only local reference; 0 when it was not requested. */
    tokens: number;
    count: number;
  }> = [];
  for (const item of items) {
    const source = String(item.source || 'other'),
      kind = item.lore_ids?.length ? 'lore' : contextKind(source);
    const anchor = String(item.anchor_id || '');
    const key =
      kind === 'lore'
        ? item.lore_region === 'constant'
          ? 'lore_constant'
          : anchor
            ? 'lore_conversation'
            : item.insertion_depth != null
              ? 'lore_depth'
              : 'lore'
        : source === 'agent_tools'
          ? 'history'
          : source;
    let group = groups.at(-1);
    // Group only adjacent blocks. Combining a category across the request would
    // move rolling lore above examples and collapse separated history segments.
    if (!group || group.source !== key || group.anchor !== anchor) {
      group = {
        id: `${key}:${groups.length}`,
        source: key,
        kind,
        label: labelFor(key),
        anchor,
        items: [],
        tokens: 0,
        count: 0,
      };
      groups.push(group);
    }
    group.items.push(item);
    group.tokens += Number(item.local_tokens || 0);
  }
  for (const group of groups) {
    group.count =
      group.kind === 'lore'
        ? new Set(group.items.flatMap((item) => (item.lore_ids?.length ? item.lore_ids : [item.source]))).size
        : group.items.length;
  }
  return groups;
}
