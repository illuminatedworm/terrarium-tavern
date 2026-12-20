import type { Channel } from './channels';
import type { ConversationModelSelection } from './settingsDocument';

export interface AdvisorRun {
  id: string;
  story_revision?: number | null;
  status: string;
  response?: string;
  error: string | null;
  resumable: boolean;
  request: {
    text: string;
    compact: boolean;
    recipient?: ConversationModelSelection & {
      provider_name: string;
      model_source: 'story' | 'independent';
    };
    legacy_recent_exchanges?: number | null;
  };
}
export interface AdvisorPreference {
  id: string;
  revision: number;
  turn_preference: string;
}
export type AdvisorTrace = Array<{
  role: string;
  content: string;
  web_sources?: Array<{ url: string; title: string }>;
  web_activity?: Array<Record<string, any>>;
  tool_call_id?: string;
  tool_calls?: Array<{ id?: string; function: { name: string; arguments: string } }>;
}>;
export interface AdvisorExchange {
  seq: number;
  user_text: string;
  response: string;
  stale: boolean;
  story_position: number;
  tool_count: number;
  offer_trace: AdvisorTrace;
  web: Array<{
    web_sources?: Array<{ url: string; title: string }>;
    web_activity?: Array<Record<string, any>>;
  }>;
}
export interface AdvisorState {
  revision: number;
  options: {
    model_source?: 'story' | 'independent' | null;
    model_selection?: ConversationModelSelection | null;
    context_strategy?: string | null;
  };
  effective: {
    model_source: 'story' | 'independent';
    model_selection: ConversationModelSelection | null;
    channel: Channel;
    context_strategy: string;
  };
  exchanges: AdvisorExchange[];
  run: AdvisorRun | null;
  context: { summary?: string; through?: number; strategy?: string };
}
export interface AdvisorEvent {
  seq: number;
  kind: string;
  payload: Record<string, any>;
}
export const toolLabels: Record<string, string> = {
  search_history: '查找剧情',
  read_history: '读取剧情',
  recall_lore: '召回世界书',
  find_lore_for_edit: '查找世界书',
  read_lore_entry: '读取世界书',
  read_lore_full: '读取冻结世界书全文',
  read_character: '读取人物资料',
  read_state: '读取当前状态',
  search_notes: '查找笔记',
  read_note: '读取笔记',
  search_memory: '查找记忆',
  read_skill: '读取游玩体验分析指引',
  read_story_context: '读取故事背景',
  search_consultation: '查找旧咨询',
  read_consultation: '读取旧咨询',
  novel_outline: '查看参考文件目录',
  search_novel: '搜索参考文件',
  read_novel: '读取参考文件',
  web_search: '搜索网页',
  read_webpage: '读取网页',
  offer_inputs: '游玩输入选项',
  offer_titles: '提供候选标题',
  update_turn_preference: '准备修改本轮偏好',
};

/** 游玩输入选项。主内容和场外发言分别追加到对应草稿。 */
export interface StoryInputOption {
  text: string;
  ooc: string;
}

function storyInputOption(option: string | Partial<StoryInputOption>): StoryInputOption {
  // 旧咨询的游玩输入选项是纯字符串，只包含主内容。
  if (typeof option === 'string') return { text: option.trim(), ooc: '' };
  return { text: option.text?.trim() ?? '', ooc: option.ooc?.trim() ?? '' };
}

/** 游玩输入选项和候选标题取自执行成功的工具调用参数。 */
export function advisorOffers(trace: AdvisorTrace) {
  const failed = new Set(
    trace.filter((m) => m.role === 'tool' && JSON.parse(m.content).error).map((m) => m.tool_call_id),
  );
  const offers = { inputs: [] as StoryInputOption[], titles: [] as string[] };
  for (const call of trace.flatMap((m) => m.tool_calls || [])) {
    if (failed.has(call.id)) continue;
    if (call.function.name === 'offer_inputs')
      offers.inputs.push(...JSON.parse(call.function.arguments).options.map(storyInputOption));
    if (call.function.name === 'offer_titles')
      offers.titles.push(...JSON.parse(call.function.arguments).titles.map((t: string) => t.trim()));
  }
  return offers;
}
export function advisorRunning(run?: AdvisorRun | null) {
  return !!run && ['queued', 'running'].includes(run.status);
}

/** Reconnected SSE may repeat events; old observations never mutate a new run. */
export function eventCursor() {
  let cursor = 0;
  return {
    accept(event: AdvisorEvent) {
      if (event.seq <= cursor) return false;
      cursor = event.seq;
      return true;
    },
  };
}
