import { computed, ref, type Ref } from 'vue';
import { channelLabels, storyProfileKey } from '../lib/channels';
import { cacheRetention } from '../lib/cachePolicy';
import { contextLabel } from '../lib/contextPreview';
import { notify } from '../lib/notifications';
import type { ModelProfile, SettingsDocument } from '../lib/settingsDocument';
import type { TraceEvent } from '../lib/turnStream';
import type { SessionSummary, StoryContextStats } from '../lib/types';
import type { StoryView } from '../lib/sessionController';

interface CacheOptions {
  sessions: Readonly<Ref<SessionSummary[]>>;
  activeModel: Readonly<Ref<ModelProfile>>;
  activeSubscription: Readonly<Ref<boolean>>;
  settings: Readonly<Ref<SettingsDocument | null>>;
  trace: Readonly<Ref<TraceEvent[]>>;
  contextStats: Readonly<Ref<StoryContextStats | null>>;
  locked: () => boolean;
  saveRetention: (path: string, value: string) => Promise<void>;
}

/** A planned breakpoint is branch-local. Retention is shared by the channel. */
export function useCacheBreakpoints(
  { session, openStory, viewScope, busy, guarded, refreshContextStats }: StoryView,
  {
    sessions,
    activeModel,
    activeSubscription,
    settings,
    trace,
    contextStats,
    locked,
    saveRetention,
  }: CacheOptions,
) {
  const eligibleCacheReplies = computed(() => {
    const messages = session.value?.messages || [];
    const roles = new Map(messages.map((message) => [message.id, message.role]));
    return new Set(
      messages
        .filter(
          (message) =>
            message.role === 'assistant' && !!message.parent && roles.get(message.parent) === 'user',
        )
        .map((message) => message.id),
    );
  });
  const cacheBreakpointBusy = ref(false);
  const runtimeCacheBreakpoints = computed(() => {
    const profile = activeModel.value;
    return !!session.value && profile?.cache?.mode === 'runtime' && storyCacheRetention.value.explicit;
  });
  const storyCacheRetention = computed(() => {
    const profile = activeModel.value;
    const cache = profile?.cache || {
      mode: 'cloud',
      preset: 'auto',
      field: 'cache_control',
      value: {},
      request: {},
    };
    const officialApi =
      settings.value?.shared.providers.find((p) => p.id === profile?.provider_id)?.auth_mode ===
      'openai_api_key';
    const retention = cacheRetention(
      profile?.model || '',
      profile?.api_mode || 'chat_completions',
      cache,
      officialApi,
    );
    // Who controls the cache, as the 缓存 page shows it: the subscription and
    // implicit-only Gemini leave it to the server; otherwise the saved cache mode.
    const page = {
      channel: (session.value?.channel_origin && channelLabels[session.value.channel_origin]) || '渠道待确认',
      role: '正文模型',
      preset: cache.preset,
      control: activeSubscription.value
        ? ('subscription' as const)
        : retention.implicit
          ? ('implicit' as const)
          : cache.mode,
    };
    return activeSubscription.value
      ? {
          ...retention,
          ...page,
          apiLabel: 'Responses',
          explicit: false,
          enabled: false,
          options: [],
          protocolNote: '',
          note: '缓存由服务端管理，此通道不支持显式缓存控制。',
        }
      : { ...retention, ...page };
  });
  const cacheRequestState = computed(() => {
    for (let i = trace.value.length - 1; i >= 0; i--) {
      const event = trace.value[i];
      if (
        event.kind === 'provider_request' &&
        event.payload?.cache &&
        ['story', 'narrative'].includes(event.payload.purpose)
      )
        return event.payload.cache;
    }
  });
  const cacheBreakpointId = computed(() => {
    const planned = contextStats.value?.cache;
    return planned && planned.scope === session.value?.id && planned.revision === session.value?.revision
      ? planned.message_id || null
      : session.value?.cache_breakpoint_effective_id || null;
  });
  const sentCacheLabel = computed(() => {
    const cache = cacheRequestState.value;
    const at = session.value?.messages.findIndex((m) => m.id === cache?.message_id) ?? -1;
    return at >= 0 ? `H${at + 1}` : contextLabel(cache?.source || '固定前缀');
  });

  async function saveCacheBreakpoint(
    automatic: boolean,
    messageId: string | null = null,
    interval?: number,
    offset?: number,
  ) {
    if (!session.value || busy.value || cacheBreakpointBusy.value || locked()) return;
    cacheBreakpointBusy.value = true;
    try {
      await guarded(async () => {
        const sid = openStory().id;
        const updated = await viewScope.request(
          `/sessions/${sid}/cache-breakpoint?changes_only=true`,
          {
            automatic,
            message_id: automatic ? null : messageId,
            expected_revision: openStory().revision,
            follow_interval: interval,
            reply_offset: offset,
          },
          'PUT',
        );
        const story = openStory();
        for (const field of [
          'revision',
          'cache_breakpoint_auto',
          'cache_breakpoint_message',
          'cache_breakpoint_effective_id',
          'cache_breakpoint_follow',
          'cache_breakpoint_reason',
        ] as const)
          Object.assign(story, { [field]: updated[field] });
        const listed = sessions.value.find((item) => item.id === sid);
        if (listed) listed.revision = updated.revision;
        await refreshContextStats();
      });
    } finally {
      cacheBreakpointBusy.value = false;
    }
  }
  function toggleCacheBreakpointFollow() {
    const automatic = !session.value?.cache_breakpoint_auto;
    void saveCacheBreakpoint(automatic, automatic ? null : cacheBreakpointId.value);
  }
  async function saveCacheRetention(value: string) {
    if (busy.value || cacheBreakpointBusy.value || !storyCacheRetention.value.enabled) return;
    const channel = session.value?.channel_origin;
    if (!channel) {
      notify('请先确认此旧对话的渠道归属，再修改缓存时效。');
      return;
    }
    cacheBreakpointBusy.value = true;
    try {
      await guarded(async () => {
        await saveRetention(storyProfileKey(channel) + '.cache.retention', value);
        notify('缓存时效已保存，从下一次请求生效。');
      });
    } finally {
      cacheBreakpointBusy.value = false;
    }
  }

  return {
    eligibleCacheReplies,
    cacheBreakpointBusy,
    runtimeCacheBreakpoints,
    storyCacheRetention,
    cacheRequestState,
    cacheBreakpointId,
    sentCacheLabel,
    saveCacheBreakpoint,
    toggleCacheBreakpointFollow,
    saveCacheRetention,
  };
}
