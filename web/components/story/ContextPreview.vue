<script setup lang="ts">
import { computed } from 'vue';
import Icon from '../common/Icon.vue';
import ContextMeter from './ContextMeter.vue';
import ContextRows, { type ContextRowGroup } from './ContextRows.vue';
import type { StoryContextPreview, JsonObject } from '../../lib/types';
import {
  contextExcerpt,
  contextMessageContent,
  contextLabel,
  groupContext,
  summarizeBudgetSources,
} from '../../lib/contextPreview';
import { conversationCacheRateTitle } from '../../lib/editorContextStats';
import {
  contextTokens as currentContextTokens,
  contextUsageDetails,
  contextUsageLabel,
  contextUsageRows,
} from '../../lib/contextUsage';
import {
  localEstimateSources,
  localEstimateLabel,
  localEstimateNote,
  localTokensLabel,
} from '../../lib/localEstimate';

const props = defineProps<{
  preview: StoryContextPreview;
  persona: string;
  character: string;
  contextTokens: number;
  cacheRate: string;
  /** Message id → 1-based round (0 for the opening before the first user turn). */
  rounds: Map<string, number>;
}>();

const contextGroups = computed(() => groupContext(props.preview?.trace || [], contextLabel));
const textTools = computed(() => props.preview?.tools?.filter((tool) => tool.type === 'custom') ?? []);
const budgetSources = computed(() =>
  summarizeBudgetSources(
    localEstimateSources(props.preview?.trace || [], props.preview?.local_estimate, (row) =>
      String(row.source || 'other'),
    ),
    Number(props.preview?.local_estimate?.tokens || 0),
    contextLabel,
  ),
);
const previewToolNames = computed(() => {
  const names = new Map<string, string>();
  for (const item of props.preview?.trace || [])
    for (const call of item.tool_calls || [])
      if (!names.has(call.id)) names.set(call.id, call.function?.name || call.name);
  return names;
});
function contextItemTitle(item: JsonObject) {
  if (item.title) return item.title;
  const source = String(item.source || '');
  if (source === 'persona') return `用户 · ${props.persona || ''}`;
  if (source === 'agent_tools') {
    if (item.role === 'tool') {
      return `工具返回 · ${previewToolNames.value.get(item.tool_call_id) || item.tool_call_id || '工具'}`;
    }
    const names = (item.tool_calls || []).map((call: JsonObject) => call.function?.name || '工具').join('、');
    return names ? `工具调用 · ${names}` : `${props.character} · 中间消息`;
  }
  if (source === 'history') return `${item.role === 'user' ? props.persona : props.character} · 历史消息`;
  return contextLabel(source);
}

const budget = computed(() => Number(props.preview?.daily_context_budget || 0));
function roundLabel(item: any) {
  const round = item.message_id ? props.rounds.get(item.message_id) : undefined;
  return round == null ? '' : round ? `第 ${round} 轮` : '开场';
}
const rows = computed<ContextRowGroup[]>(() =>
  contextGroups.value.map((group) => ({
    id: group.id,
    kind: group.kind,
    label: group.label,
    hint: group.source,
    meta: `${group.count} 条 · ${group.items.length} 块`,
    tokens: props.preview?.local_estimate ? `≈ ${group.tokens.toLocaleString()} tokens` : undefined,
    anchored: group.kind === 'lore' && !!group.anchor,
    rows: group.items.map((item, index) => {
      const excerpt = contextExcerpt(item);
      return {
        key: item.position ?? index,
        round: roundLabel(item),
        title: contextItemTitle(item),
        tag: excerpt.tag,
        excerpt: excerpt.text,
        role: item.role,
        position: item.position,
        tokens: localTokensLabel(item),
        content: contextMessageContent(item),
      };
    }),
  })),
);
</script>

<template>
  <div class="context-preview">
    <h2 class="panel-title"><Icon name="layers" :size="19" />上下文预览</h2>
    <ContextMeter
      :scale="budget"
      :tokens="currentContextTokens(preview)"
      :scale-label="`日常输入预算 ${budget.toLocaleString()} tokens`"
      aside="调试 · 模型实际输入"
      :caption="`${contextUsageLabel(preview)}${currentContextTokens(preview) == null ? '' : ` ${currentContextTokens(preview)!.toLocaleString()} tokens`}`"
      :sources="budgetSources"
      :sources-label="localEstimateLabel(preview?.local_estimate)"
      :stats="[
        { label: '模型上下文窗口', value: `${props.contextTokens.toLocaleString()} tokens` },
        { label: '内容块', value: String(preview?.trace?.length || 0) },
        { label: '会话累计缓存命中率', value: cacheRate },
        ...contextUsageRows(preview),
      ]"
      :footnote="`${contextUsageDetails(preview, { rows: false })}${localEstimateNote(preview?.local_estimate)}${conversationCacheRateTitle}预览不会加载神经模型，下方诊断会注明不完整的召回。`"
    />
    <details v-if="textTools.length" class="context-diagnostics">
      <summary>
        原生文本工具 <small>{{ textTools.map((tool) => tool.name).join('、') }}</small>
      </summary>
      <pre>{{ JSON.stringify(textTools, null, 2) }}</pre>
    </details>
    <ContextRows :groups="rows" />
    <details class="context-diagnostics">
      <summary>
        触发与裁剪
        <small
          >{{ preview?.diagnostics?.length || 0 }} 条诊断 ·
          {{ preview?.lore?.length || 0 }} 条世界书命中</small
        >
      </summary>
      <pre>{{
        JSON.stringify(
          { lore: preview?.lore, diagnostics: preview?.diagnostics, retrieval: preview?.retrieval },
          null,
          2,
        )
      }}</pre>
    </details>
  </div>
</template>
