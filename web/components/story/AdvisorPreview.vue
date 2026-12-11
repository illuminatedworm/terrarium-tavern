<script setup lang="ts">
import { computed, onMounted, ref } from 'vue';
import { rawApi } from '../../lib/api';
import { contextExcerpt, contextMessageContent } from '../../lib/contextPreview';
import {
  contextTokens,
  contextUsageDetails,
  contextUsageLabel,
  contextUsageRows,
} from '../../lib/contextUsage';
import { localEstimateLabel, localEstimateNote, localTokensLabel } from '../../lib/localEstimate';
import AdvisorIcon from './AdvisorIcon.vue';
import ContextMeter from './ContextMeter.vue';
import ContextRows, { type ContextRow, type ContextRowGroup } from './ContextRows.vue';
const props = defineProps<{
  sessionId: string;
  imageAuthorization: string | null;
  /** Round of each story message in order; `H<n>` refs index into it. */
  storyRounds?: number[];
}>();
const emit = defineEmits<{ close: [] }>();
const dialog = ref<HTMLDialogElement>(),
  preview = ref<any>(null),
  error = ref('');
onMounted(async () => {
  dialog.value?.showModal();
  try {
    const query = props.imageAuthorization ? '&image_authorization=' + props.imageAuthorization : '';
    preview.value = await rawApi(`/sessions/${props.sessionId}/advisor/preview?reader=true${query}`);
  } catch (e) {
    error.value = String(e);
  }
});

function classify(message: any, meta: any, tag: string) {
  if (meta?.story_label) {
    const position = meta.story_ref;
    const round = position ? props.storyRounds?.[Number(position.slice(1)) - 1] : undefined;
    return {
      key: 'history',
      kind: 'history',
      label: '已提交剧情窗口',
      title: [position, meta.story_label].filter(Boolean).join(' · '),
      round: round == null ? undefined : round ? `第 ${round} 轮` : '开场',
    };
  }
  if (message._native_response?.items?.some((item: any) => item.type === 'compaction'))
    return { key: 'cloud', kind: 'cloud', label: '云端压缩状态' };
  if (meta?.message_type === 'root_system') return { key: 'rules', kind: 'rules', label: '参谋规则' };
  if (meta?.message_type === 'advisor_summary' || tag === 'consultation_summary')
    return { key: 'summary', kind: 'memory', label: '旧咨询摘要' };
  if (message.role === 'tool')
    return { key: 'consult', kind: 'session', label: '咨询记录', title: '工具返回' };
  if (message.role === 'assistant')
    return {
      key: 'consult',
      kind: 'session',
      label: '咨询记录',
      title: message.tool_calls?.length ? '工具调用' : '参谋 agent',
    };
  if (message.role === 'user')
    return { key: 'consult', kind: 'session', label: '咨询记录', title: '用户提问' };
  return { key: 'other', kind: 'other', label: '其他' };
}
// Each wire message has a corresponding row of display metadata.
const categorized = computed(() =>
  ((preview.value?.messages || []) as any[]).map((message: any, index: number) => {
    const excerpt = contextExcerpt(message);
    return {
      message,
      index,
      excerpt,
      local: preview.value.rows[index],
      category: classify(message, preview.value.rows[index], excerpt.tag),
    };
  }),
);
const groups = computed<ContextRowGroup[]>(() => {
  const result: ContextRowGroup[] = [];
  const sums = new Map<ContextRowGroup, number>();
  categorized.value.forEach(({ message, index, excerpt, local, category }) => {
    const row: ContextRow = {
      key: index,
      title: category.title,
      round: category.round,
      tag: excerpt.tag,
      excerpt: category.key === 'cloud' ? '加密内容由服务端解释' : excerpt.text,
      role: message.role,
      position: index,
      tokens: localTokensLabel(local),
      content:
        category.key === 'cloud' ? '云端压缩状态（加密内容由服务端解释）' : contextMessageContent(message),
    };
    let group = result.at(-1);
    if (group?.id.startsWith(`${category.key}:`)) group.rows.push(row);
    else {
      group = {
        id: `${category.key}:${result.length}`,
        kind: category.kind,
        label: category.label,
        rows: [row],
      };
      result.push(group);
    }
    sums.set(group, (sums.get(group) ?? 0) + Number(local?.local_tokens || 0));
  });
  for (const group of result) {
    if (group.rows.length > 1) group.meta = `${group.rows.length} 块`;
    if (preview.value?.local_estimate) group.tokens = `≈ ${sums.get(group)!.toLocaleString()} tokens`;
  }
  return result;
});
const sources = computed(() => {
  const estimate = preview.value?.local_estimate;
  if (!estimate) return [];
  const totals = new Map<string, { kind: string; tokens: number }>();
  const add = (label: string, kind: string, tokens: number) => {
    const entry = totals.get(label) || { kind, tokens: 0 };
    entry.tokens += tokens;
    totals.set(label, entry);
  };
  for (const { local, category } of categorized.value)
    if (local?.local_tokens != null) add(category.label, category.kind, local.local_tokens);
  if (estimate.tool_definitions) add('工具定义', 'tool', estimate.tool_definitions);
  return Array.from(totals, ([label, { kind, tokens }]) => ({
    label,
    kind,
    tokens,
    percent: Math.round((tokens / Math.max(1, estimate.tokens)) * 10000) / 100,
  }));
});
const footnote = computed(() => {
  const p = preview.value;
  return [
    '下次咨询的背景预览，不含尚未发送的问题；运行中的咨询使用开始时冻结的剧情。',
    p.inheritance.after_question
      ? '此接入在首个咨询问题之后设置参谋指令。'
      : p.inheritance.mid_system
        ? '参谋指令在剧情窗口之后生效。'
        : '本次使用起始参谋系统指令，剧情中的指令和咨询摘要作为历史资料。',
    p.inheritance.inline_tools
      ? '沿用剧情顶层函数表，在咨询中追加工具。'
      : '此接入使用独立的顶层参谋工具表，剧情缓存复用受限。',
    p.inheritance.hosted_search && p.inheritance.inline_tools
      ? '已授权的托管搜索另列在顶层工具中，也会影响前缀。'
      : '',
    p.inheritance.adjusted
      ? `接入的位置规则要求将 ${p.inheritance.adjusted} 条历史系统消息作为剧情资料发送。`
      : '',
    p.inheritance.cloud_originals ? '剧情云端压缩对应的已提交交流以原文带入。' : '',
    p.inheritance.story_connection_missing
      ? '此设备缺少原剧情提供商，本次回放已提交的本地记录。'
      : p.inheritance.same_origin
        ? ''
        : '本次使用独立缓存来源。',
    contextUsageDetails(p, { rows: false }),
    localEstimateNote(p.local_estimate),
    p.opaque ? '包含参谋 agent 独立的云端压缩状态；压缩后的占用等待新实测。' : '',
    p.has_summary ? '已包含旧咨询摘要。摘要不属于故事记忆。' : '',
  ].join('');
});
</script>
<template>
  <Teleport to="body">
    <dialog
      ref="dialog"
      class="advisor-preview"
      aria-label="参谋 agent 上下文"
      @cancel.prevent="emit('close')"
      @click="$event.target === dialog && emit('close')"
    >
      <header>
        <h2><AdvisorIcon name="compass" />参谋 agent 上下文</h2>
        <button aria-label="关闭参谋 agent 上下文" title="关闭" @click="emit('close')">
          <AdvisorIcon name="close" />
        </button>
      </header>
      <div class="advisor-preview-body">
        <p v-if="error" role="alert">{{ error }}</p>
        <p v-else-if="!preview" role="status">正在编译预览…</p>
        <template v-else>
          <ContextMeter
            :scale="preview.context_limit"
            :tokens="contextTokens(preview)"
            :scale-label="`参谋 agent 上下文窗口 ${preview.context_limit.toLocaleString()} tokens`"
            aside="只读预览"
            :caption="`${contextUsageLabel(preview)}${contextTokens(preview) == null ? '' : ` ${contextTokens(preview)!.toLocaleString()} tokens`}`"
            :sources="sources"
            :sources-label="localEstimateLabel(preview.local_estimate)"
            :stats="[
              { label: '剧情原文', value: `${preview.story_message_count} 条` },
              { label: '内容块', value: String(preview.messages.length) },
              { label: '可用工具', value: String(preview.tools.length) },
              ...contextUsageRows(preview),
            ]"
            :footnote="footnote"
          />
          <ContextRows :groups="groups" />
          <details v-if="preview.tool_placement" class="context-diagnostics">
            <summary>工具声明位置</summary>
            <p>顶层 · {{ preview.tool_placement.top_level.join('、') }}</p>
            <p v-if="preview.tool_placement.added.length">
              咨询中增补 · {{ preview.tool_placement.added.join('、') }}
            </p>
            <p v-if="preview.tool_placement.removed.length">
              咨询中撤下 · {{ preview.tool_placement.removed.join('、') }}
            </p>
          </details>
          <details class="context-diagnostics">
            <summary>
              可用工具 <small>{{ preview.tools.length }} 个</small>
            </summary>
            <pre>{{ JSON.stringify(preview.tools, null, 2) }}</pre>
          </details>
        </template>
      </div>
    </dialog>
  </Teleport>
</template>
<style scoped>
/* Native modal dialog (focus and background isolation) dressed as the app's float layer. */
.advisor-preview {
  width: min(1000px, calc(100vw - 32px));
  height: min(820px, calc(100dvh - 32px));
  max-width: none;
  max-height: none;
  padding: 0;
  border: 0;
  border-radius: var(--radius-xl);
  background: var(--glass-sheen), var(--glass-float);
  -webkit-backdrop-filter: var(--glass-blur-strong);
  backdrop-filter: var(--glass-blur-strong);
  box-shadow:
    var(--glass-highlight),
    inset 0 0 0 1px var(--glass-edge-strong),
    var(--shadow-float);
  color: var(--text-primary);
  overflow: hidden;
}
.advisor-preview::backdrop {
  background: rgb(var(--canvas-rgb) / 0.6);
  -webkit-backdrop-filter: blur(5px) saturate(120%);
  backdrop-filter: blur(5px) saturate(120%);
}
header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 70px;
  padding: 0 20px 0 32px;
  box-sizing: border-box;
}
h2 {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 0;
  font-size: var(--fs-title);
}
h2 :deep(.icon) {
  color: var(--text-secondary);
}
header button {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  padding: 0;
  border: 1px solid var(--glass-edge);
  border-radius: 50%;
  background: rgb(255 255 255 / 0.05);
  color: var(--text-secondary);
}
header button:hover {
  background: rgb(255 255 255 / 0.12);
  color: var(--text-primary);
}
.advisor-preview-body {
  height: calc(100% - 70px);
  overflow: auto;
  padding: 4px 32px 32px;
  box-sizing: border-box;
  overscroll-behavior: contain;
  scrollbar-gutter: stable;
}
@media (max-width: 760px) {
  header {
    padding-left: 16px;
  }
  .advisor-preview-body {
    padding-inline: 16px;
  }
}
</style>
