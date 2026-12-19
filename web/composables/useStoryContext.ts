import { computed, ref, watch, onBeforeUnmount, onMounted, type Ref } from 'vue';
import { api } from '../lib/api';
import { saveDownload } from '../lib/download';
import { notify } from '../lib/notifications';
import type { createSessionController, createTurnControls } from '../lib/sessionController';
import type { ModelProfile } from '../lib/settingsDocument';
import type { Session, StoryContextPreview, StoryContextStats } from '../lib/types';
import { turnContextInput, type TurnContextInput, type TurnEvent } from '../lib/turnStream';
import { conversationCacheRate, type ConversationCacheUsage } from '../lib/editorContextStats';
import { contextTokens, contextUsageDetails, contextUsageLabel } from '../lib/contextUsage';

interface StoryContextOptions {
  session: Readonly<Ref<Session | null>>;
  viewScope: ReturnType<typeof createSessionController>;
  busy: Readonly<Ref<boolean>>;
  contextBusy: Readonly<Ref<boolean>>;
  activeModel: Readonly<Ref<ModelProfile>>;
  storyConnectionMissing: Readonly<Ref<boolean>>;
  input: Readonly<Ref<string>>;
  ooc: Readonly<Ref<string>>;
  requestOptions: ReturnType<typeof createTurnControls>['requestOptions'];
}

/** Keep measured usage, preview-only estimates and the cache timer in the active story view. */
export function useStoryContext({
  session,
  viewScope,
  busy,
  contextBusy,
  activeModel,
  storyConnectionMissing,
  input,
  ooc,
  requestOptions,
}: StoryContextOptions) {
  function storyPreviewInput() {
    return { text: input.value, ooc: ooc.value, ...requestOptions.value };
  }
  const preview = ref<StoryContextPreview | null>(null);
  const previewMessagesBusy = ref(false);
  const contextStats = ref<StoryContextStats | null>(null);
  const storyRequestInput = ref<TurnContextInput>(null);
  const cacheUsage = ref<ConversationCacheUsage | null>(null);
  const cacheUsageExpiresAt = ref<number | null>(null);
  let cacheUsageTimer: ReturnType<typeof setTimeout> | undefined;

  function scheduleCacheUsageExpiry() {
    clearTimeout(cacheUsageTimer);
    if (busy.value || contextBusy.value) {
      cacheUsageExpiresAt.value = null;
      return;
    }
    if (cacheUsageExpiresAt.value == null) return;
    const remaining = cacheUsageExpiresAt.value * 1000 - Date.now();
    if (remaining <= 0) cacheUsage.value = null;
    else cacheUsageTimer = setTimeout(scheduleCacheUsageExpiry, remaining);
  }

  function setCacheUsage(stats: StoryContextStats | null) {
    cacheUsage.value = stats?.cache_usage ?? null;
    cacheUsageExpiresAt.value = stats?.cache_usage_expires_at ?? null;
    scheduleCacheUsageExpiry();
  }

  function applyPreviewCacheUsage(stats: StoryContextStats, startedWhileBusy: boolean) {
    const working = busy.value || contextBusy.value;
    // A reopened running story can load the server's frozen total. Ignore previews
    // crossing a local task boundary or already showing the terminal statistics.
    if (startedWhileBusy === working && (!working || stats.cache_usage_expires_at == null))
      setCacheUsage(stats);
  }

  watch([busy, contextBusy], scheduleCacheUsageExpiry);
  watch(contextBusy, (working) => {
    if (!working && !busy.value) void refreshContextStats();
  });
  const contextEstimateError = ref('');
  let contextStatsRequest = 0;
  let contextRefreshTimer: ReturnType<typeof setTimeout> | undefined;
  watch([input, ooc, () => session.value?.id], ([, , id], [, , previous]) => {
    clearTimeout(contextRefreshTimer);
    // Opening a story already requests statistics with its restored draft.
    if (!id || id !== previous || busy.value) return;
    contextRefreshTimer = setTimeout(() => {
      if (!busy.value) void refreshContextStats();
    }, 350);
  });
  const cacheRateLabel = computed(() => conversationCacheRate(cacheUsage.value));
  const composerContextLabel = computed(() => {
    const measured = storyRequestInput.value;
    const limit = contextStats.value?.context_limit ?? activeModel.value.context_tokens;
    if (measured === 'new_window') return `— / ${limit.toLocaleString()} tokens · 等待新窗口实测`;
    if (measured) {
      const { tokens, context_limit, request_number, input_scope, delta } = measured;
      const sample =
        tokens == null ? '暂无实测' : input_scope === 'last_iteration' ? '主模型采样实测输入' : '实测输入';
      const change =
        delta == null
          ? ''
          : delta === 0
            ? ' · 与上次相同'
            : ` · 较上次 ${delta > 0 ? '+' : ''}${delta.toLocaleString()}`;
      return `${tokens?.toLocaleString() ?? '—'} / ${context_limit.toLocaleString()} tokens · 本轮第 ${request_number} 次${sample}${change}`;
    }
    const current = contextEstimateError.value
      ? '—'
      : (contextTokens(contextStats.value)?.toLocaleString() ?? '—');
    const running = busy.value ? (current === '—' ? ' · 等待本轮实测' : ' · 进行中，显示此前快照') : '';
    return `${current} / ${limit.toLocaleString()} tokens · ${contextUsageLabel(contextStats.value)}${running}`;
  });
  const composerContextTitle = computed(() => {
    if (storyRequestInput.value === 'new_window') return '窗口已切换，等待新窗口的首次剧情请求返回输入用量。';
    if (storyRequestInput.value)
      return `${composerContextLabel.value}。接口在响应结束后报告该次输入用量，随后执行的工具结果随下一次请求计量。`;
    return (
      contextEstimateError.value ||
      `上次实测输入 / 上下文窗口上限；${contextUsageDetails(contextStats.value)}`
    );
  });
  // Requests already compiling on the server can outlive a browser abort. Keep at most
  // one in flight and compile the newest draft once when that request finishes.
  let pendingStats: number | undefined;
  let statsTask: Promise<void> | undefined;
  let statsController: AbortController | undefined;
  function refreshContextStats() {
    clearTimeout(contextRefreshTimer);
    pendingStats = ++contextStatsRequest;
    return (statsTask ??= Promise.resolve().then(drainStats));
  }
  async function drainStats() {
    try {
      while (pendingStats !== undefined) {
        const request = pendingStats;
        pendingStats = undefined;
        statsController = new AbortController();
        await readStats(request, statsController.signal);
      }
    } finally {
      statsController = undefined;
      statsTask = undefined;
    }
  }
  async function readStats(request: number, signal: AbortSignal) {
    if (!session.value) return;
    if (storyConnectionMissing.value) {
      contextStats.value = null;
      contextEstimateError.value = '请先为当前故事选择可用的提供商。';
      return;
    }
    const sid = session.value.id,
      token = viewScope.current();
    const running = busy.value || contextBusy.value;
    try {
      const stats: StoryContextStats = await api(
        `/sessions/${sid}/preview?stats_only=true`,
        storyPreviewInput(),
        'POST',
        signal,
      );
      if (!viewScope.owns(token) || request !== contextStatsRequest) return;
      if (!running && !busy.value) storyRequestInput.value = null;
      contextStats.value = stats;
      applyPreviewCacheUsage(stats, running);
      contextEstimateError.value = '';
    } catch (cause) {
      if (viewScope.owns(token) && request === contextStatsRequest) {
        if (!running && !busy.value) storyRequestInput.value = null;
        contextEstimateError.value = String(cause);
      }
    }
  }

  function beginTurn() {
    ++contextStatsRequest;
    pendingStats = undefined;
    statsController?.abort();
    clearTimeout(contextRefreshTimer);
    storyRequestInput.value = null;
  }
  function observeUsage(event: TurnEvent) {
    storyRequestInput.value = turnContextInput(storyRequestInput.value, event);
  }
  function reset() {
    beginTurn();
    preview.value = null;
    contextStats.value = null;
    setCacheUsage(null);
    contextEstimateError.value = '';
  }

  async function inspect() {
    if (!session.value) return;
    const running = busy.value || contextBusy.value;
    const result: StoryContextPreview = await viewScope.request(`/sessions/${session.value.id}/preview`, {
      ...storyPreviewInput(),
      local_estimate: true,
    });
    preview.value = result;
    contextStats.value = result;
    applyPreviewCacheUsage(result, running);
    contextEstimateError.value = '';
  }
  async function exportNextMessages() {
    if (!session.value || busy.value || previewMessagesBusy.value) return;
    previewMessagesBusy.value = true;
    try {
      const sid = session.value.id;
      const messages = await viewScope.request(`/sessions/${sid}/messages-preview`, storyPreviewInput());
      const saved = await saveDownload(
        new Blob([JSON.stringify(messages, null, 2)], { type: 'application/json;charset=utf-8' }),
        `messages-preview-${sid}.json`,
      );
      if (!saved) return;
      notify('已导出完整 messages 数组。只读预览未运行神经召回，实际发送时的世界书命中可能不同。');
    } finally {
      previewMessagesBusy.value = false;
    }
  }

  onMounted(() => {
    document.addEventListener('visibilitychange', scheduleCacheUsageExpiry);
  });
  onBeforeUnmount(() => {
    beginTurn();
    clearTimeout(cacheUsageTimer);
    document.removeEventListener('visibilitychange', scheduleCacheUsageExpiry);
  });
  return {
    refreshContextStats,
    contextStats,
    storyRequestInput,
    cacheUsage,
    contextEstimateError,
    composerContextLabel,
    composerContextTitle,
    cacheRateLabel,
    preview,
    previewMessagesBusy,
    exportNextMessages,
    beginTurn,
    observeUsage,
    reset,
    inspect,
  };
}
