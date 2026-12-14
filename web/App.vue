<script setup lang="ts">
import { notification, notify } from './lib/notifications';
import { observeNovels, novelActivity } from './lib/novel';
import { useTimedError } from './composables/useTimedError';
import {
  computed,
  defineAsyncComponent,
  h,
  nextTick,
  onMounted,
  onBeforeUnmount,
  provide,
  ref,
  type AsyncComponentLoader,
  type Component,
  watch,
} from 'vue';
import { useContextOperations } from './composables/useContextOperations';
import { useModelWarmup, type LocalModelStatus, type StartupModels } from './composables/useModelWarmup';
import { japaneseDictionaryKey, useJapaneseDictionary } from './composables/useJapaneseDictionary';
import JapaneseDictionaryNotice from './components/common/JapaneseDictionaryNotice.vue';
import { channelLabels, channelProviders, storyProfileKey, type Channel } from './lib/channels';
import { api } from './lib/api';
import type { AdvisorPreference, StoryInputOption } from './lib/advisor';
import { appendVisualInput, hasVisuals } from './lib/visuals';
import { saveDownload } from './lib/download';
import { androidHost } from './lib/hostCapabilities';
import {
  latestSettings,
  type ConversationModelSelection,
  type SettingsDocument,
  type SettingsObject,
} from './lib/settingsDocument';
import { refreshSettings, saveSettings } from './lib/settingsApi';
import { conversationModelProfile } from './lib/modelConnections';
import { usesChatGPT } from './lib/chatgptAccounts';
import { canRetryTurn, createTurnContinuation, resumeBlocker } from './lib/turnRetry';
import { effortOptions } from './lib/reasoningEffort';
import ChatGPTUsage from './components/common/ChatGPTUsage.vue';
import CacheRateStat from './components/common/CacheRateStat.vue';
import { conversationCacheRate, type ConversationCacheUsage } from './lib/editorContextStats';
import { contextTokens, contextUsageDetails, contextUsageLabel } from './lib/contextUsage';
import { cacheRetention } from './lib/cachePolicy';
import { historyMessageIntervals } from './lib/storyHistory';
import LoreInjectionRecords from './components/records/LoreInjectionRecords.vue';
import { dialogueLoreRecords, type LoreRecord } from './lib/loreRecords';
import StoryDialogue from './components/story/StoryDialogue.vue';
import DialogueMessage from './components/story/DialogueMessage.vue';
import { useStoryMedia } from './composables/useStoryMedia';
import { storyMediaKey } from './lib/media';
import InlineMessageEditor from './components/story/InlineMessageEditor.vue';
import MessageOoc from './components/story/MessageOoc.vue';
import ConversationRail from './components/story/ConversationRail.vue';
import DialogueTools from './components/story/DialogueTools.vue';
import ExpandableTextarea from './components/common/ExpandableTextarea.vue';
import PromptField from './components/common/PromptField.vue';
import StoryProse from './components/story/StoryProse.vue';
import StoryDraft from './components/story/StoryDraft.vue';
import { splitStorySegments } from './lib/storySegments';
import ExperimentalRecords from './components/story/ExperimentalRecords.vue';
import { latestAuxiliary } from './lib/kemini';
import { clampRightWidth, defaultReadingLayout, type ReadingLayout } from './lib/dataTransfer';
import ReadingLayoutPanel from './components/settings/ReadingLayoutPanel.vue';
import ConversationModelControls from './components/settings/ConversationModelControls.vue';
import TurnReview from './components/story/TurnReview.vue';
import CharacterPortrait from './components/character/CharacterPortrait.vue';
import Icon from './components/common/Icon.vue';
import { sessionPortraitUrl } from './lib/portraits';
import MvuInspector from './components/story/MvuInspector.vue';
import SceneInspector from './components/story/SceneInspector.vue';
import SessionOptions from './components/story/SessionOptions.vue';
import StoryStatePanel, { type StateTab } from './components/story/StoryStatePanel.vue';
import StoryWindowPanel from './components/story/StoryWindowPanel.vue';
import ForkSelectPanel from './components/story/ForkSelectPanel.vue';
import ForkConfirmPanel from './components/story/ForkConfirmPanel.vue';
import DeleteCardConfirm from './components/character/DeleteCardConfirm.vue';
import AboutPanel from './components/common/AboutPanel.vue';
import HomeView from './components/story/HomeView.vue';
import SessionList from './components/story/SessionList.vue';
import CardList from './components/character/CardList.vue';
import CardConversationList from './components/character/CardConversationList.vue';
import WorldbookList from './components/character/WorldbookList.vue';
import StoryLoading from './components/story/StoryLoading.vue';
import AppModal from './components/common/AppModal.vue';
import StartupWarmup from './components/story/StartupWarmup.vue';
import {
  observeTurn,
  requestScope,
  turnContextInput,
  turnDraft,
  type TraceEvent,
  type TurnContextInput,
} from './lib/turnStream';
import {
  createSessionController,
  createStoryComposer,
  StaleView,
  storyEditsKey,
  useStoryEdits,
  type SessionOptionsDraft,
} from './lib/sessionController';
import { contextKind, groupContext, summarizeBudgetSources } from './lib/contextPreview';
import { localEstimateSources } from './lib/localEstimate';
import type {
  BranchMessage,
  CardConversationSummary,
  JsonObject,
  CardRecord,
  CardSummary,
  OrphanDraft,
  PendingInput,
  Session,
  SessionSummary,
  StoryContextPreview,
  StoryContextStats,
  StoryMessageRecord,
  TurnRecord,
  TurnRequest,
  Worldbook,
  WorldbookSummary,
} from './lib/types';

// A saved story can open without loading the creation wizard and the independent
// editing, inspection and record views. Keep component props and emits inferred.
function onDemand<T extends Component>(label: string, loader: AsyncComponentLoader<T>) {
  return defineAsyncComponent<T>({
    loader,
    delay: 0,
    loadingComponent: { render: () => h('p', { role: 'status' }, `正在加载${label}…`) },
    errorComponent: { render: () => h('p', { role: 'alert' }, `${label}加载失败，请刷新页面后重试。`) },
  });
}
const SettingsPanel = onDemand('设置', () => import('./components/settings/SettingsPanel.vue'));
const StoryWizard = onDemand('新故事向导', () => import('./components/story/StoryWizard.vue'));
const PersonaEditor = onDemand('用户角色', () => import('./components/settings/PersonaEditor.vue'));
const WorkRecords = onDemand('工作记录', () => import('./components/records/WorkRecords.vue'));
const ContextPreview = onDemand('上下文预览', () => import('./components/story/ContextPreview.vue'));
const ConversationMessageAdapter = onDemand(
  '消息适配',
  () => import('./components/settings/ConversationMessageAdapter.vue'),
);
const AdvisorPanel = onDemand('参谋 agent', () => import('./components/story/AdvisorPanel.vue'));
const NovelPanel = onDemand('资料调查', () => import('./components/story/NovelPanel.vue'));
const StoryTools = onDemand('剧情工具', () => import('./components/story/StoryTools.vue'));
const MediaSettings = onDemand('配音与生图', () => import('./components/story/MediaSettings.vue'));
const CacheBreakpointPanel = onDemand(
  '缓存断点',
  () => import('./components/story/CacheBreakpointPanel.vue'),
);
const ShareDialog = onDemand('分享对话', () => import('./components/story/ShareDialog.vue'));
const CharacterEditor = onDemand('角色卡编辑器', () => import('./components/character/CharacterEditor.vue'));
const WorldbookEditor = onDemand('世界书编辑器', () => import('./components/character/WorldbookEditor.vue'));
const CardWorkspace = onDemand('制卡 agent', () => import('./components/character/CardWorkspace.vue'));
let stopNovelObservation: (() => void) | undefined;

const orphanDrafts = ref<OrphanDraft[]>([]);
const worldbooks = ref<WorldbookSummary[]>([]),
  selectedWorldbook = ref<Worldbook | null>(null);
const cardConversations = ref<CardConversationSummary[]>([]);
const editorConversationId = ref('');
const deletingCardConversationId = ref('');
const cards = ref<CardSummary[]>([]),
  sessions = ref<SessionSummary[]>([]),
  session = ref<Session | null>(null);
let cardLibraryRead = 0,
  sessionListRead = 0;
const sessionCard = computed(() => session.value?.card_data ?? null);
const sessionPortraits = computed(() =>
  Object.fromEntries(sessions.value.map((s) => [s.id, sessionPortraitUrl(s)])),
);
const storyPortrait = computed(() => sessionPortraitUrl(session.value));
const savingSessionTitle = ref(false);
/** Turn actions are reachable only while a turn is shown. */
function currentTurn(): TurnRecord {
  if (!activeTurn.value) throw new Error('没有进行中的回合');
  return activeTurn.value;
}
/** Story actions are reachable only from the open story view. */
function openStory(): Session {
  if (!session.value) throw new Error('没有打开的故事');
  return session.value;
}
const advisorSeen = ref('');
function applyFullSession(updated: Session) {
  if (session.value?.id === updated.id && updated.revision >= openStory().revision) {
    session.value = updated;
    // Context maintenance refreshes once its updated session is installed and unlocked.
    if (!contextBusy.value) void refreshContextStats();
  }
}
function advisorPreferenceSaved(sid: string, before?: number | null, update?: AdvisorPreference) {
  const story = session.value;
  if (!story || story.id !== sid) return;
  if (update?.id === sid) {
    if (story.revision >= update.revision) return;
    // A replay can arrive after unrelated story edits from another window.
    // Only the exact revision step is known to contain just this preference.
    if (story.revision === before && update.revision === before + 1) {
      story.turn_preference = update.turn_preference;
      story.revision = update.revision;
      story.opening_editable = false;
      if (!contextBusy.value) void refreshContextStats();
      return;
    }
  }
  void guarded(async () => applyFullSession(await api(`/sessions/${sid}?reader=true`)));
}
const contextOps = useContextOperations(() => session.value, applyFullSession);
const contextBusy = contextOps.busy;
watch(
  () => contextOps.operation.value?.id,
  (id) => {
    if (id && session.value) session.value.opening_editable = false;
  },
);
provide('context-operations', contextOps);
provide(
  storyMediaKey,
  useStoryMedia(() => session.value?.id),
);
const settingsChannel = ref<Channel>();
async function classifyChannel(channel: Channel) {
  const sid = session.value?.id;
  try {
    const updated = await api(
      `/sessions/${sid}/channel-origin`,
      { channel_origin: channel, expected_revision: openStory().revision },
      'PUT',
    );
    applyFullSession(updated);
    await refreshSessions();
  } catch (e: any) {
    notify(e.message);
  }
}
const dialogue = ref<{
  jumpTo: (id: string, offset?: number) => Promise<void> | undefined;
  jumpBoundary: (edge: 'start' | 'end') => Promise<void> | undefined;
  releaseAnchor: () => void;
}>();
const readingMessageId = ref('');
const messageIntervals = computed(() => historyMessageIntervals(session.value?.messages || []));
const eligibleCacheReplies = computed(() => {
  const messages = session.value?.messages || [];
  const roles = new Map(messages.map((message) => [message.id, message.role]));
  return new Set(
    messages
      .filter(
        (message) => message.role === 'assistant' && !!message.parent && roles.get(message.parent) === 'user',
      )
      .map((message) => message.id),
  );
});
const storyComposer = createStoryComposer();
const { input, ooc, oocOpen, regenerateNote } = storyComposer;
const error = ref(''),
  busy = ref(false),
  activeTurn = ref<TurnRecord | null>(null),
  draft = ref('');
const draftBreaks = ref<number[]>([]);
const draftSegments = computed(() => splitStorySegments(draft.value, draftBreaks.value));
const panel = ref(''),
  settings = ref<SettingsDocument | null>(null),
  selected = ref<CardRecord | null>(null);
const shelfCardLoad = ref<{ id?: string; error?: string } | null>(null);
const preview = ref<StoryContextPreview | null>(null),
  trace = ref<TraceEvent[]>([]);
const previewMessagesBusy = ref(false);
const settingsPanel = ref<InstanceType<typeof SettingsPanel>>();
const settingsInitialPage = ref('');
watch(panel, (value) => {
  if (value !== 'settings') {
    settingsInitialPage.value = '';
    settingsChannel.value = undefined;
  }
});
function managePreferencePresets() {
  settingsInitialPage.value = 'shared.preference_presets';
  panel.value = 'settings';
}
/** Views that read settings open only after `load()`. */
function loadedSettings(): SettingsDocument {
  if (!settings.value) throw new Error('设置尚未载入');
  return settings.value;
}
function acceptSettings(incoming: SettingsDocument, refreshContext = false) {
  const next = latestSettings(settings.value, incoming);
  if (next === settings.value) return;
  settings.value = next;
  if (refreshContext) void refreshContextStats();
}
async function syncTurnSettings() {
  const token = viewScope.current();
  try {
    acceptSettings(await refreshSettings(loadedSettings()));
  } catch (cause) {
    if (viewScope.owns(token)) notify(`全局设置同步失败。${cause}`);
  }
}
const activeSettings = computed<SettingsObject>(() => settings.value?.story ?? {});
const configuredModel = computed(
  () => activeSettings.value[session.value?.channel_origin === 'chatgpt' ? 'official_model' : 'model'] || {},
);
const activeModel = computed(() =>
  conversationModelProfile(
    configuredModel.value,
    session.value?.model_selection,
    settings.value?.shared.providers,
  ),
);
const modelSaving = ref(false);
async function selectStoryModel(selection: ConversationModelSelection) {
  if (!session.value || modelSaving.value) return;
  const sid = openStory().id;
  const token = viewScope.current();
  modelSaving.value = true;
  try {
    const result = await viewApi(
      `/sessions/${sid}/model`,
      { expected_revision: openStory().revision, selection },
      'PUT',
    );
    if (viewScope.owns(token) && session.value?.id === sid) {
      session.value = result;
      await refreshContextStats();
    }
  } catch (e: any) {
    if (viewScope.owns(token)) error.value = e.message;
  } finally {
    modelSaving.value = false;
  }
}
const activeSubscription = computed(() => usesChatGPT(activeModel.value, settings.value?.shared.providers));
const storyConnectionMissing = computed(() => {
  const story = session.value;
  return (
    !!story?.channel_origin &&
    !!story.model_selection.provider_id &&
    !channelProviders(loadedSettings().shared.providers, story.channel_origin).some(
      (provider) => provider.id === story.model_selection.provider_id,
    )
  );
});
const channelModelsReady = computed(() => !!activeModel.value.model && !storyConnectionMissing.value);
function closePanel() {
  if (panel.value === 'settings' && settingsPanel.value) void settingsPanel.value.requestClose();
  else panel.value = '';
}
const startupModels = ref<StartupModels | null>(null);
const modelWarmup = useModelWarmup(() => panel.value === 'warmup');
const japaneseDictionary = useJapaneseDictionary();
provide(japaneseDictionaryKey, japaneseDictionary);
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
const rewriteExpanded = ref(false);
const rewriteToggle = ref<HTMLButtonElement>();
const retryNote = ref(''),
  retryIncludeReply = ref(false);
const turnContinuation = createTurnContinuation();
const pendingContinuation = turnContinuation.pending;
const sendAfterReview = ref(false);
watch(
  () => session.value?.id,
  (id) => {
    turnContinuation.cancel();
    storyComposer.select(id);
  },
  { flush: 'sync' },
);
const storyLoad = ref<{ id: string; creating: boolean; name: string; error: string } | null>(null);
watch(
  () => [session.value?.id ?? storyLoad.value?.id, activeTurn.value?.id, activeTurn.value?.status],
  () => {
    retryNote.value = activeTurn.value?.request?.regenerate_note || '';
    retryIncludeReply.value = !!activeTurn.value?.request?.regenerate_include_reply;
    const request = activeTurn.value?.status !== 'committed' ? activeTurn.value?.request : null;
    allowEdit.value = !!request?.allow_content_edit;
  },
);
const viewScope = createSessionController();
const viewApi = viewScope.request;
const storyEdits = useStoryEdits(() => session.value, viewScope, applyFullSession, notify);
provide(storyEditsKey, storyEdits);
const optionsSaving = ref(false);
const savingStorySettings = computed(() => storyEdits.saving.value || optionsSaving.value);
const librarySelection = requestScope();
/** Detach only the UI. The server owns the turn and may still be generating. */
function leaveStory() {
  const token = viewScope.enter();
  optionsSaving.value = false;
  sendAfterReview.value = false;
  librarySelection.enter();
  events?.close();
  events = undefined;
  clearTimeout(contextRefreshTimer);
  storyLoad.value = null;
  session.value = null;
  activeTurn.value = null;
  busy.value = false;
  trace.value = [];
  draft.value = '';
  draftBreaks.value = [];
  contextStats.value = null;
  storyRequestInput.value = null;
  setCacheUsage(null);
  contextEstimateError.value = '';
  cancelMessageEdit();
  return token;
}
function abandonStoryLoad() {
  if (storyLoad.value) leaveStory();
}
function retryStoryLoad() {
  const pending = storyLoad.value;
  if (pending) void openSession(pending.id, pending.creating);
}
const pendingInput = ref<PendingInput | null>(null);
// Finished turns are reopened without replaying SSE, so recover their input
// from the persisted request, including replacements awaiting an atomic commit.
const visiblePendingInput = computed((): PendingInput | null => {
  if (pendingInput.value) return pendingInput.value;
  const request = activeTurn.value?.request;
  if (!request) return null;
  const text = request.mode === 'regenerate' ? request.replacement_text : request.text;
  return text || request.ooc ? { raw: text || '', ooc: request.ooc } : null;
});
const pendingLore = ref<LoreRecord[]>([]);
const pendingVisible = computed(
  () =>
    activeTurn.value &&
    (['queued', 'running', 'awaiting_review'].includes(currentTurn().status) ||
      canRetryTurn(activeTurn.value, session.value)),
);
watch(
  () => session.value?.id,
  () => {
    pendingInput.value = null;
    pendingLore.value = [];
  },
  { flush: 'sync' },
);
const updateVariables = ref(false);
const variablePreferenceSaving = ref(false);
const allowEdit = ref(false);
watch([updateVariables, () => allowEdit.value], () => {
  if (!busy.value) void refreshContextStats();
});
watch(
  () => [
    session.value?.id,
    session.value?.update_variables,
    session.value?.disabled_tools,
    activeTurn.value?.id,
    activeTurn.value?.status,
  ],
  () => {
    // Running/reviewed turns show their captured permission; future turns use
    // the conversation preference, including after navigation or a reload.
    const turn = activeTurn.value;
    const request =
      turn && ['queued', 'running', 'awaiting_review'].includes(turn.status) ? turn.request : null;
    updateVariables.value =
      !!(request?.update_variables ?? session.value?.update_variables) &&
      !session.value?.disabled_tools?.includes('patch_state');
  },
);
async function saveUpdateVariables() {
  const sid = openStory().id,
    token = viewScope.current();
  variablePreferenceSaving.value = true;
  try {
    const updated = await viewApi(
      `/sessions/${sid}/options?changes_only=true`,
      { expected_revision: openStory().revision, update_variables: updateVariables.value },
      'PUT',
    );
    // Patch in place; the conversation settings page keeps its own unsaved draft.
    openStory().update_variables = updated.update_variables;
    openStory().revision = updated.revision;
  } catch (e: any) {
    if (viewScope.owns(token)) {
      updateVariables.value = !!openStory().update_variables;
      error.value = e.message;
    }
  } finally {
    variablePreferenceSaving.value = false;
  }
}
const chat = ref<HTMLElement>(),
  draftArticle = ref<HTMLElement>();
// The glass composer floats over the message list so prose scrolls beneath it;
// its measured height reserves matching space at the end of the list and lifts
// the regeneration panel above it.
const composer = ref<HTMLElement>();
const composerHeight = ref(0);
let composerObserver: ResizeObserver | undefined;
watch(composer, (element, previous) => {
  if (previous) composerObserver?.unobserve(previous);
  if (!element) return;
  composerObserver ??= new ResizeObserver(() => {
    if (composer.value) composerHeight.value = composer.value.offsetHeight;
  });
  composerObserver.observe(element);
});
const followLatest = ref(true);
const readingPinned = ref(false);
/**
 * A sent turn follows the latest content only until its reply's start reaches the
 * top: readers start at the beginning and are slower than the model, so the page
 * then stops and the rest grows below. Whatever ends following (this stop, the
 * reader, a jump) also ends the reveal, so returning to the end later is plain
 * following. Sync, so no later follow can still see a stale reveal.
 */
let revealReply = false;
watch(
  followLatest,
  (following) => {
    if (!following) revealReply = false;
  },
  { flush: 'sync' },
);
// Android gives the composer's strip back to the prose while the reader is away from
// the latest message; it returns at the end, with the rewrite panel, or while focused
// (story.css). The jump-to-latest arrow stays, so reaching the input is one tap.
const composerTucked = computed(() => androidHost && !followLatest.value && !rewriteExpanded.value);
const pageMode = ref(''),
  regenerateIncludeReply = ref(false),
  quickEffort = ref('inherit');
const editingMessageId = ref(''),
  editingMessageText = ref(''),
  editingMessageOoc = ref('');
const savingMessageEdit = ref(false);
let editingWasFollowing = false;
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
    channel:
      (session.value?.channel_origin && channelLabels[session.value.channel_origin as Channel]) ||
      '渠道待确认',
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
const storyView = ref<'dialogue' | 'work'>('dialogue');
// Phones fold the header tools into a menu so the header stays one row (story.css).
const storyToolsOpen = ref(false);
function closeStoryToolsOnOutside(event: PointerEvent) {
  if (storyToolsOpen.value && !(event.target as Element).closest('.story-tools-menu'))
    storyToolsOpen.value = false;
}
// The phone menu replaces the floating search button, which would cover the prose.
async function openDialogueFind() {
  storyView.value = 'dialogue';
  await nextTick();
  window.dispatchEvent(new Event('tavern-dialogue-find'));
}

const sidebarSection = ref(
  ['cards', 'worldbooks', 'editor'].includes(localStorage.getItem('tavern-sidebar-section') || '')
    ? localStorage.getItem('tavern-sidebar-section')!
    : 'sessions',
);
type DeleteTarget =
  | { kind: 'session'; item: SessionSummary }
  | { kind: 'editor'; item: CardConversationSummary }
  | { kind: 'worldbook'; item: WorldbookSummary };
const deleteBubble = ref<
  (DeleteTarget & { title: string; above: boolean; left: number; arrowLeft: number; top: number }) | null
>(null);
const inspectorTab = ref('mvu'),
  optionsNotice = ref('');
const inspectorPages = computed(() => [
  { id: 'advisor', label: '参谋', icon: 'compass' },
  { id: 'cache', label: '缓存', icon: 'bolt' },
  { id: 'tools', label: '工具', icon: 'wrench' },
  { id: 'novel', label: '调查', icon: 'book' },
  { id: 'mvu', label: 'MVU 变量', icon: 'braces' },
  { id: 'scene', label: '场景', icon: 'map' },
  { id: 'media', label: '配音与生图', icon: 'media' },
  { id: 'options', label: '会话设置', icon: 'sliders' },
]);
// Mirrors the left rail: clicking the open page collapses, any other page opens there.
function openInspector(id: string) {
  if (inspectorTab.value === id && !layout.value.rightCollapsed) return void toggleRightSidebar();
  showInspector(id);
}
function showInspector(id: string) {
  inspectorTab.value = id;
  if (layout.value.rightCollapsed) void toggleRightSidebar();
}
async function followToolSource(id: string) {
  showInspector(id);
  await nextTick();
  document.getElementById(`inspector-tab-${id}`)?.focus();
}
// Once opened, the advisor chat stays mounted for this story so a running reply
// survives switching to another inspector page.
watch([inspectorTab, () => session.value?.id], ([tab, id]) => {
  if (tab === 'advisor' && id) advisorSeen.value = id;
});
let optionsNoticeTimer: ReturnType<typeof setTimeout> | undefined;
function clearOptionsNotice() {
  clearTimeout(optionsNoticeTimer);
  optionsNoticeTimer = undefined;
  optionsNotice.value = '';
}
function showOptionsNotice(message: string) {
  clearOptionsNotice();
  optionsNotice.value = message;
  optionsNoticeTimer = setTimeout(clearOptionsNotice, 2000);
}
const deletingCard = ref<CardSummary | null>(null),
  deletingCardBusy = ref(false);
const forkMessage = ref<BranchMessage | null>(null),
  creatingFork = ref(false);
const activeNovelCount = computed(() =>
  Math.max(
    session.value?.novel_active || 0,
    novelActivity.value.filter((job) => job.session === session.value?.id).length,
  ),
);
const forkPoints = ref<BranchMessage[]>([]),
  forkFromPicker = ref(false);
const regeneratingId = computed(() =>
  busy.value && activeTurn.value?.request?.mode === 'regenerate' ? currentTurn().request.message_id : null,
);
let deleteTrigger: HTMLElement | null = null;
watch(sidebarSection, (value) => localStorage.setItem('tavern-sidebar-section', value));
// A delayed library read may not reopen an editor over a newer navigation or modal.
watch([sidebarSection, pageMode, panel, editorConversationId], () => librarySelection.enter(), {
  flush: 'sync',
});
const layout = ref<ReadingLayout>({
  ...defaultReadingLayout(window.innerWidth),
  ...JSON.parse(localStorage.getItem('tavern-layout') || '{}'),
});
watch(layout, (value) => localStorage.setItem('tavern-layout', JSON.stringify(value)), { deep: true });
// On <html> so teleported dialogs and popovers follow the same material choice.
watch(
  () => layout.value.glass !== false,
  (glass) => document.documentElement.classList.toggle('no-glass', !glass),
  { immediate: true },
);
const mobileSidebarQuery = window.matchMedia('(max-width: 620px)');
const mobileSidebar = ref(mobileSidebarQuery.matches);
const rightOverlayQuery = window.matchMedia('(max-width: 1200px)');
const rightOverlay = ref(rightOverlayQuery.matches);
// Drawers are transient on narrow screens: a stored "expanded" state (often saved
// while a desktop window was being narrowed) must not reopen one over the story.
if (rightOverlay.value) layout.value.rightCollapsed = true;
if (mobileSidebar.value) layout.value.leftCollapsed = true;
const rightDrawerOpen = computed(
  () => rightOverlay.value && !!session.value && !pageMode.value && !layout.value.rightCollapsed,
);
watch(
  rightDrawerOpen,
  (open) => {
    if (open) layout.value.leftCollapsed = true;
  },
  { immediate: true },
);
// The inspector pages mount when first shown for a story and then stay mounted, so
// collapsing the inspector or visiting the advisor keeps the card status panel alive
// instead of rebuilding its frame on every reopen. The media page keeps its own draft and scroll.
const inspectorSeen = ref('');
const mediaSeen = ref('');
watch(
  [() => layout.value.rightCollapsed, inspectorTab, () => session.value?.id],
  ([collapsed, tab, id]) => {
    if (collapsed || !id) return;
    if (tab === 'media') mediaSeen.value = id;
    else if (tab !== 'advisor') inspectorSeen.value = id;
  },
  { immediate: true },
);
const leftSidebarClose = ref<HTMLButtonElement | null>(null);
const mobileSidebarButton = ref<HTMLButtonElement | null>(null);
const rightSidebarToggle = ref<HTMLButtonElement | null>(null);
const rightSidebarOpen = ref<HTMLButtonElement | null>(null);
function syncMobileSidebar(event: MediaQueryListEvent) {
  mobileSidebar.value = event.matches;
}
function syncRightOverlay(event: MediaQueryListEvent) {
  rightOverlay.value = event.matches;
  // Zooming or narrowing a desktop window must not pop the inspector open over the story.
  if (event.matches) layout.value.rightCollapsed = true;
}
async function toggleLeftSidebar() {
  if (layout.value.leftCollapsed && mobileSidebar.value) layout.value.rightCollapsed = true;
  layout.value.leftCollapsed = !layout.value.leftCollapsed;
  if (!mobileSidebar.value) return;
  await nextTick();
  (layout.value.leftCollapsed ? mobileSidebarButton.value : leftSidebarClose.value)?.focus();
}
async function toggleRightSidebar() {
  if (layout.value.rightCollapsed && rightOverlay.value) layout.value.leftCollapsed = true;
  layout.value.rightCollapsed = !layout.value.rightCollapsed;
  if (!rightOverlay.value) return;
  await nextTick();
  (layout.value.rightCollapsed ? rightSidebarOpen.value : rightSidebarToggle.value)?.focus();
}
function closeRightSidebar() {
  if (!layout.value.rightCollapsed) void toggleRightSidebar();
}
const readingStyle = computed(() => ({
  '--story-font-size': layout.value.fontSize + 'px',
  '--story-line-height': layout.value.lineHeight,
  '--reading-width': layout.value.readingWidth + 'px',
  '--story-font-family':
    layout.value.fontFamily === 'serif'
      ? '"Noto Serif SC", "SimSun", Georgia, serif'
      : '"Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", sans-serif',
}));
let stopRightResize: undefined | (() => void);
function resizeRightBy(delta: number) {
  layout.value.rightWidth = clampRightWidth(layout.value.rightWidth + delta);
}
function startRightResize(event: PointerEvent) {
  if (layout.value.rightCollapsed || rightOverlay.value) return;
  event.preventDefault();
  stopRightResize?.();
  const startX = event.clientX,
    startWidth = layout.value.rightWidth;
  const move = (e: PointerEvent) => {
    layout.value.rightWidth = clampRightWidth(startWidth + startX - e.clientX);
  };
  const stop = () => {
    window.removeEventListener('pointermove', move);
    window.removeEventListener('pointerup', stop);
    document.body.classList.remove('resizing-sidebar');
    stopRightResize = undefined;
  };
  stopRightResize = stop;
  document.body.classList.add('resizing-sidebar');
  window.addEventListener('pointermove', move);
  window.addEventListener('pointerup', stop);
}
// Story-changing controls wait for the running turn, an open message edit and any review.
const storyLocked = computed(
  () =>
    busy.value ||
    savingStorySettings.value ||
    !!editingMessageId.value ||
    activeTurn.value?.status === 'awaiting_review',
);
const notesLocked = computed(() => storyLocked.value || contextBusy.value || switchingVersion.value);
const retryableTurn = computed(() =>
  canRetryTurn(activeTurn.value, session.value) ? activeTurn.value : null,
);
// Continuing and starting over are separate, explicit choices; continuing
// replays the saved context and can keep failing the same way.
const canOfferResume = computed(() => !!retryableTurn.value?.resumable);
const resumeBlocked = computed(() =>
  retryableTurn.value
    ? resumeBlocker(retryableTurn.value, openStory(), {
        allow_content_edit: allowEdit.value,
        update_variables: updateVariables.value,
        regenerate_include_reply: retryIncludeReply.value,
      })
    : null,
);
const suggestRestart = computed(() => (retryableTurn.value?.resume_failures ?? 0) >= 2);
// Sending a new message while a story turn is unfinished waits for the
// user's choice; the chosen retry then sends it once the turn is saved.
const sendAfterRetry = ref(false);
// The automatic send reads the live draft. Keep advisor options out of it
// from the initial retry choice through commit, including the review step.
const inputOptionBlocker = computed(() => {
  if (sendAfterRetry.value || pendingContinuation.value || sendAfterReview.value)
    return '已安排自动接发，暂不可填入';
  return busy.value ? '正文生成中，暂不可填入' : '';
});
watch(
  () => retryableTurn.value?.id,
  () => (sendAfterRetry.value = false),
);
const retryStatus = computed(() => {
  const turn = retryableTurn.value;
  if (!turn) return '';
  const parts = [
    turn.request.expected_revision !== openStory().revision
      ? '会话设置已变更，需按当前设置重新开始本轮。'
      : turn.status === 'cancelled'
        ? '本次生成已停止，草稿未提交。'
        : '本次生成失败，正文与状态未提交。',
  ];
  if (canOfferResume.value && suggestRestart.value)
    parts.push(`已连续 ${turn.resume_failures} 次继续仍未完成，建议重新开始本轮。`);
  if (sendAfterRetry.value) parts.push('请先选择如何完成上一轮，保存成功后会自动发送输入框中的新发言。');
  return parts.join('');
});
watch(
  () => activeTurn.value?.status,
  (status) => {
    const request = retryableTurn.value?.request;
    // Failed input stays directly editable; an automatic floating panel would
    // cover its retry controls. Plain regeneration keeps its rewrite options.
    rewriteExpanded.value =
      status === 'error' && request?.mode === 'regenerate' && request.replacement_text == null;
  },
);
function turnError(value: string) {
  return value?.includes('runtime.variableUpdate') || value?.includes('MVU_UPDATE_INVALID')
    ? '模型的变量更新无效，本次正文与状态未提交。草稿已保留，可以点击“重新生成”。'
    : value;
}
const latestReply = computed(() =>
  session.value?.messages.at(-1)?.role === 'assistant' && session.value?.messages.at(-1)?.parent
    ? openStory().messages.at(-1)
    : null,
);
const editableMessageIds = computed(() => {
  if (session.value?.opening_editable && !contextBusy.value) return new Set([session.value.messages[0].id]);
  const request = retryableTurn.value?.request;
  // A failed send/replacement owns the latest input; edit its persisted request
  // as a fresh attempt instead of offering another edit on the committed pair.
  if (request && (request.mode === 'send' || request.replacement_text != null)) return new Set<string>();
  const user = session.value?.messages.at(-2);
  return new Set(user?.role === 'user' && user.id === latestReply.value?.parent ? [user.id] : []);
});
const mvuPanel = computed(() => {
  const messages = session.value?.messages || [];
  for (let i = messages.length - 1; i >= 0; i--) {
    const message = messages[i];
    if (message.presentation?.panel.length)
      return {
        ...message,
        id: openStory().head,
        snapshot: openStory().snapshot,
      };
  }
  return null;
});
const scriptPermissionBusy = ref(false);
const scriptPermissionDisabled = computed(
  () =>
    busy.value ||
    scriptPermissionBusy.value ||
    contextBusy.value ||
    activeTurn.value?.status === 'awaiting_review',
);
async function setSessionScriptPermission(enabled: boolean) {
  const token = viewScope.current();
  const sid = session.value?.id;
  if (!sid || busy.value || scriptPermissionBusy.value) return;
  scriptPermissionBusy.value = true;
  try {
    const result = await viewApi(
      `/sessions/${sid}/script-permission?changes_only=true`,
      { enabled, expected_revision: openStory().revision },
      'PUT',
    );
    if (!viewScope.owns(token)) return;
    const story = openStory();
    if (story.card_data) story.card_data.permission = result.permission;
    story.revision = result.revision;
    // Reload resolved display assets without reinitializing variables.
    if (enabled) {
      const updated = await viewApi(`/sessions/${sid}?reader=true`);
      if (!viewScope.owns(token)) return;
      openStory().card_data = updated.card_data;
      openStory().messages = updated.messages;
      openStory().snapshot = updated.snapshot;
      openStory().revision = updated.revision;
    }
  } catch (e: any) {
    if (viewScope.owns(token)) notify(e.message);
  } finally {
    scriptPermissionBusy.value = false;
  }
}
let events: EventSource | undefined;
const currentCard = computed(
  () =>
    cards.value.find((c) => c.id === session.value?.card) ||
    (sessionCard.value?.id === session.value?.card ? sessionCard.value : null),
);
const name = computed(() => currentCard.value?.name || '新的故事，正等着你');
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
function contextLabel(source: string) {
  const kind = contextKind(source);
  return contextLabels[source] || contextLabels[kind] || source || '其他';
}
const loreRecords = computed(() => {
  const messages = session.value?.messages || [];
  return dialogueLoreRecords(
    messages,
    pendingVisible.value && activeTurn.value
      ? {
          turnId: activeTurn.value.id,
          inputId: pendingInput.value?.id,
          records: pendingLore.value,
          regenerating: activeTurn.value.request?.mode === 'regenerate',
        }
      : undefined,
  );
});
const pendingInputInHistory = computed(() => {
  const id = visiblePendingInput.value?.id;
  return !!id && session.value?.messages.some((message) => message.id === id);
});
const pendingInputLore = computed(() => {
  const inputId = pendingInput.value?.id;
  // Regeneration reuses an input whose lore is already shown at its history anchor.
  if (pendingInputInHistory.value) return [];
  return (inputId && loreRecords.value.get(inputId)) || [];
});
const removingLore = ref(false);
async function removeLore(record: LoreRecord) {
  if (removingLore.value || busy.value || activeTurn.value?.status === 'awaiting_review') return;
  removingLore.value = true;
  try {
    await guarded(async () => {
      session.value = await viewApi(
        `/sessions/${openStory().id}/lore-injections/${encodeURIComponent(record.anchor_id)}/${encodeURIComponent(record.id)}?reader=true`,
        { expected_revision: openStory().revision },
        'DELETE',
      );
      pendingLore.value = pendingLore.value.filter(
        (item) => item.id !== record.id || item.anchor_id !== record.anchor_id,
      );
      await refreshContextStats();
    });
  } finally {
    removingLore.value = false;
  }
}
const contextGroups = computed(() => groupContext(preview.value?.trace || [], contextLabel));
const budgetSourceSummary = computed(() =>
  summarizeBudgetSources(
    localEstimateSources(preview.value?.trace || [], preview.value?.local_estimate, (row) =>
      String(row.source || 'other'),
    ),
    Number(preview.value?.local_estimate?.tokens || 0),
    contextLabel,
  ),
);
const stateTab = ref<StateTab>('memory');
// Rounds count user turns; replies belong to the round of the input they answer.
const messageRounds = computed(() => {
  const rounds = new Map<string, number>();
  let round = 0;
  for (const message of session.value?.messages || []) {
    if (message.role === 'user') round += 1;
    rounds.set(message.id, round);
  }
  return rounds;
});
const storyRounds = computed(() =>
  (session.value?.messages || []).map((message) => messageRounds.value.get(message.id)!),
);
const previewToolNames = computed(() => {
  const names = new Map<string, string>();
  for (const item of preview.value?.trace || [])
    for (const call of item.tool_calls || [])
      if (!names.has(call.id)) names.set(call.id, call.function?.name || call.name);
  return names;
});
function contextItemTitle(item: JsonObject) {
  if (item.title) return item.title;
  const source = String(item.source || '');
  if (source === 'persona') return `用户 · ${session.value?.persona || ''}`;
  if (source === 'agent_tools') {
    if (item.role === 'tool') {
      return `工具返回 · ${previewToolNames.value.get(item.tool_call_id) || item.tool_call_id || '工具'}`;
    }
    const names = (item.tool_calls || []).map((call: JsonObject) => call.function?.name || '工具').join('、');
    return names ? `工具调用 · ${names}` : `${name.value} · 中间消息`;
  }
  if (source === 'history') return `${item.role === 'user' ? session.value?.persona : name.value} · 历史消息`;
  return contextLabel(source);
}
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
    contextEstimateError.value || `上次实测输入 / 上下文窗口上限；${contextUsageDetails(contextStats.value)}`
  );
});
async function guarded(fn: () => Promise<any>) {
  error.value = '';
  try {
    return await fn();
  } catch (e: any) {
    if (!(e instanceof StaleView)) error.value = e.message;
  }
}
async function readCardLibrary() {
  const ticket = ++cardLibraryRead;
  const [items, drafts]: [CardSummary[], OrphanDraft[]] = await Promise.all([
    api('/cards?summary=true'),
    api('/card-edits'),
  ]);
  return { ticket, items, drafts };
}
function applyCardLibrary(library: Awaited<ReturnType<typeof readCardLibrary>>) {
  if (library.ticket === cardLibraryRead) {
    cards.value = library.items;
    orphanDrafts.value = library.drafts;
  }
}
async function refreshSessions() {
  const ticket = ++sessionListRead;
  const stories = await api('/sessions?summary=true');
  if (ticket === sessionListRead) sessions.value = stories;
}
async function load() {
  const ticket = ++sessionListRead;
  const [library, stories, received, conversations, books] = await Promise.all([
    readCardLibrary(),
    api('/sessions?summary=true'),
    refreshSettings(settings.value),
    api('/card-author/conversations'),
    api('/worldbooks'),
  ]);
  applyCardLibrary(library);
  if (ticket === sessionListRead) sessions.value = stories;
  settings.value = latestSettings(settings.value, received);
  cardConversations.value = conversations;
  worldbooks.value = books;
}
async function afterDataImport(result: {
  settings_restored: boolean;
  browser_preferences: { layout?: Record<string, unknown> };
}) {
  if (result.settings_restored && result.browser_preferences.layout)
    Object.assign(layout.value, result.browser_preferences.layout);
  await guarded(load);
}
async function refreshContextStats() {
  if (!session.value) return;
  const request = ++contextStatsRequest;
  if (storyConnectionMissing.value) {
    contextStats.value = null;
    contextEstimateError.value = '请先为当前故事选择可用的提供商。';
    return;
  }
  const sid = openStory().id,
    token = viewScope.current();
  const running = busy.value || contextBusy.value;
  try {
    const stats: StoryContextStats = await api(
      `/sessions/${sid}/preview?stats_only=true`,
      storyPreviewInput(),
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
function lastAssistant(messages: StoryMessageRecord[]) {
  for (let i = messages.length - 1; i >= 0; i--) if (messages[i].role === 'assistant') return messages[i];
}
async function openSession(id: string, creating = false, createdSession?: Session) {
  regenerateIncludeReply.value = false;
  rewriteExpanded.value = false;
  const token = leaveStory();
  storyLoad.value = {
    id,
    creating,
    name: sessions.value.find((item) => item.id === id)?.title || '',
    error: '',
  };
  busy.value = true;
  error.value = '';
  sidebarSection.value = 'sessions';
  pageMode.value = '';
  inspectorTab.value = 'mvu';
  clearOptionsNotice();
  quickEffort.value = localStorage.getItem(`tavern-effort-${id}`) || 'inherit';
  if (window.innerWidth < 760) layout.value.leftCollapsed = true;
  try {
    const opened: Session = createdSession || (await api(`/sessions/${id}?reader=true`));
    if (!viewScope.owns(token)) return;
    const active = opened.turns.find((turn) =>
      ['running', 'queued', 'awaiting_review'].includes(turn.status),
    );
    const last = active || opened.turns[0];
    // An active turn is always reloaded below, so only full turns are restored.
    let restored: TurnRecord | null = null;
    let restoredDraft = '';
    if (
      last &&
      ['running', 'queued', 'awaiting_review', 'error', 'cancelled', 'interrupted'].includes(last.status)
    ) {
      const turn: TurnRecord = await api(`/turns/${last.id}?include_input=true&reader=true`);
      if (!viewScope.owns(token)) return;
      if (active || canRetryTurn(turn, opened)) {
        restored = turn;
        restoredDraft = turn.draft;
      }
    }
    session.value = opened;
    activeTurn.value = restored;
    pendingInput.value = restored?.input_ready?.message ?? null;
    pendingLore.value = restored?.input_ready?.lore_admissions ?? [];
    draft.value = restoredDraft;
    draftBreaks.value = restored?.draft_breaks || [];
    // A review may have completed in another view between the session and turn reads.
    busy.value = !!active && restored?.status !== 'awaiting_review';
    if (window.innerWidth < 760) layout.value.leftCollapsed = true;
    localStorage.setItem('tavern-session', id);
    // Publish the complete reading state before dismissing the loading screen.
    storyLoad.value = null;
    if (busy.value && restored) observe(restored.id);
    const latest = lastAssistant(opened.messages);
    if (!restored && latest) await navigateMessage(latest.id);
    else await scroll(restored ? 'reply' : 'latest');
    if (viewScope.owns(token)) void refreshContextStats();
  } catch (e: any) {
    if (!viewScope.owns(token)) return;
    session.value = null;
    activeTurn.value = null;
    busy.value = false;
    if (storyLoad.value) storyLoad.value.error = e.message || String(e);
  }
}

function askDeleteConversation(target: DeleteTarget, event: MouseEvent) {
  deleteTrigger = event.currentTarget as HTMLElement;
  const rect = deleteTrigger.getBoundingClientRect(),
    width = 270,
    height = 190,
    below = rect.bottom + height + 8 < window.innerHeight,
    left = Math.max(10, Math.min(window.innerWidth - width - 10, rect.right - width));
  deleteBubble.value = {
    ...target,
    title:
      target.kind === 'worldbook'
        ? target.item.name
        : target.item.title || (target.kind === 'session' ? target.item.name : ''),
    above: !below,
    left,
    arrowLeft: Math.max(12, Math.min(width - 12, rect.left + rect.width / 2 - left)),
    top: below ? rect.bottom + 6 : Math.max(10, rect.top - height - 6),
  };
  nextTick(() => document.querySelector<HTMLElement>('.delete-confirm-popover button')?.focus());
}
function closeDeleteBubble(restoreFocus = true) {
  deleteBubble.value = null;
  if (restoreFocus && deleteTrigger?.isConnected) deleteTrigger.focus();
  deleteTrigger = null;
}
function closeDeleteOnOutside(event: PointerEvent) {
  const target = event.target as Element;
  if (deleteBubble.value && !target.closest('.delete-confirm-popover,.session-delete'))
    closeDeleteBubble(false);
}
function closeDeleteOnViewportChange(event?: Event) {
  if (event?.target instanceof Element && event.target.closest('.delete-confirm-popover')) return;
  if (deleteBubble.value) closeDeleteBubble(false);
}
async function deleteCard() {
  if (!deletingCard.value || deletingCardBusy.value) return;
  deletingCardBusy.value = true;
  try {
    await guarded(async () => {
      const id = deletingCard.value!.id;
      await api(`/cards/${id}`, {}, 'DELETE');
      if (selected.value?.id === id || shelfCardLoad.value?.id === id) {
        selected.value = null;
        shelfCardLoad.value = null;
        if (pageMode.value === 'card') pageMode.value = '';
      }
      await load();
      deletingCard.value = null;
      panel.value = '';
    });
  } finally {
    deletingCardBusy.value = false;
  }
}
async function deleteSession(item: SessionSummary) {
  closeDeleteBubble(false);
  await guarded(async () => {
    await api(`/sessions/${item.id}`, {}, 'DELETE');
    localStorage.removeItem(`tavern-effort-${item.id}`);
    if (localStorage.getItem('tavern-session') === item.id) localStorage.removeItem('tavern-session');
    // A failed deletion must keep the running observer. A successful one can
    // finish after either switching away from or opening the deleted story.
    if (session.value?.id === item.id || storyLoad.value?.id === item.id) leaveStory();
    storyComposer.remove(item.id);
    await load();
  });
}
async function renameFromList(item: SessionSummary, title: string) {
  savingSessionTitle.value = true;
  try {
    return (
      (await guarded(async () => {
        await renameSession(item, title);
        return true;
      })) === true
    );
  } finally {
    savingSessionTitle.value = false;
  }
}
async function renameSession(item: SessionSummary | Session, title: string) {
  const updated = await api(
    `/sessions/${item.id}/title?changes_only=true`,
    {
      title,
      expected_revision: session.value?.id === item.id ? openStory().revision : item.revision,
    },
    'PUT',
  );
  item.title = updated.title;
  item.revision = updated.revision;
  if (session.value?.id === item.id) {
    openStory().title = updated.title;
    openStory().revision = updated.revision;
  }
}
/** A title the user clicked among the advisor's candidates. */
async function applyAdvisorTitle(title: string) {
  const current = session.value;
  if (!current || savingSessionTitle.value) return;
  savingSessionTitle.value = true;
  try {
    await guarded(() => renameSession(sessions.value.find((s) => s.id === current.id) || current, title));
  } finally {
    savingSessionTitle.value = false;
  }
}
const oocField = ref<HTMLElement>();
function toggleOoc() {
  oocOpen.value = !oocOpen.value;
  if (oocOpen.value) void nextTick(() => oocField.value?.querySelector('textarea')?.focus());
}
function useStoryInputOption(option: StoryInputOption) {
  if (inputOptionBlocker.value) return;
  storyComposer.appendInputOption(option);
  storyView.value = 'dialogue';
  if (rightOverlay.value) layout.value.rightCollapsed = true;
  const field = option.text ? composer : oocField;
  nextTick(() => field.value?.querySelector('textarea')?.focus());
}
function atLatest() {
  const el = chat.value;
  return !!el && el.scrollHeight - el.scrollTop - el.clientHeight <= 48;
}
function trackScroll() {
  if (chat.value && !readingPinned.value) followLatest.value = atLatest();
}
function pauseFollow(event: WheelEvent) {
  readingPinned.value = false;
  if (event.deltaY < 0 && chat.value && chat.value.scrollHeight > chat.value.clientHeight)
    followLatest.value = false;
}
/** Dragging the scrollbar is reading control too; clicks inside the story are not. */
function grabScrollbar(event: PointerEvent) {
  if (event.target === event.currentTarget) readingPinned.value = false;
}
async function navigateMessage(id: string) {
  storyView.value = 'dialogue';
  readingPinned.value = true;
  followLatest.value = false;
  await nextTick();
  await dialogue.value?.jumpTo(id);
}
async function locateCacheBreakpoint() {
  if (cacheBreakpointId.value) await navigateMessage(cacheBreakpointId.value);
  else {
    storyView.value = 'dialogue';
    dialogue.value?.releaseAnchor();
    readingPinned.value = true;
    followLatest.value = false;
    await nextTick();
    chat.value?.scrollTo({ top: 0, behavior: 'instant' });
  }
}
async function jumpBoundary(edge: 'start' | 'end') {
  readingPinned.value = true;
  followLatest.value = false;
  await nextTick();
  await dialogue.value?.jumpBoundary(edge);
  // Reaching the end of the newest message is reading the latest: resume following
  // so the floating jump button does not linger over a fully read story.
  if (edge === 'end' && atLatest()) await scroll('latest');
}
/**
 * Where the streaming reply sits while not following and its start is on screen
 * or above it. Tool and story activity is listed above the draft and the committed
 * reply replaces it, so these changes must not move the text being read.
 */
function draftReadingOffset() {
  const scroller = chat.value,
    node = draftArticle.value;
  if (followLatest.value || storyView.value !== 'dialogue' || !scroller || !node) return undefined;
  const top = node.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
  return top < scroller.clientHeight ? top : undefined;
}
async function holdDraft(offset: number) {
  await nextTick();
  const scroller = chat.value,
    node = draftArticle.value;
  if (scroller && node)
    scroller.scrollTop += node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - offset;
}
/** `start` takes over scrolling: follow the latest content, or reveal a sent turn's reply. */
async function scroll(start?: 'latest' | 'reply') {
  if (start) {
    readingPinned.value = false;
    dialogue.value?.releaseAnchor();
    followLatest.value = true;
    revealReply = start === 'reply';
  }
  await nextTick();
  const scroller = chat.value;
  if (!scroller || !followLatest.value) return;
  let top = scroller.scrollHeight;
  const node = revealReply ? draftArticle.value : undefined;
  if (node) {
    // Same 16px reading gap as a message jump. Stop before following would pass the
    // start; the pin keeps the end tolerance from resuming following until the reader acts.
    const replyTop =
      scroller.scrollTop + node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 16;
    if (replyTop < scroller.scrollHeight - scroller.clientHeight) {
      top = replyTop;
      readingPinned.value = true;
      followLatest.value = false;
    }
  }
  scroller.scrollTo({ top, behavior: 'instant' });
}
const regenerationNote = computed({
  get: () => (retryableTurn.value ? retryNote.value : regenerateNote.value),
  set: (value: string) => {
    if (retryableTurn.value) retryNote.value = value;
    else regenerateNote.value = value;
  },
});
const regenerationIncludeReply = computed({
  get: () => (retryableTurn.value ? retryIncludeReply.value : regenerateIncludeReply.value),
  set: (value: boolean) => {
    if (retryableTurn.value) retryIncludeReply.value = value;
    else regenerateIncludeReply.value = value;
  },
});
const canReferenceReply = computed(() =>
  retryableTurn.value ? retryableTurn.value.request.mode === 'regenerate' : !!latestReply.value,
);
async function closeRewriteOptions() {
  rewriteExpanded.value = false;
  await nextTick();
  rewriteToggle.value?.focus({ preventScroll: true });
}
async function regenerateReply() {
  if (
    busy.value ||
    variablePreferenceSaving.value ||
    editingMessageId.value ||
    activeTurn.value?.status === 'awaiting_review'
  )
    return;
  if (retryableTurn.value) await retryTurn(false);
  else if (latestReply.value) await send('regenerate', latestReply.value, '', regenerateNote.value);
}
/** Resume keeps the saved progress; otherwise the same input starts over from the pre-turn state. */
async function retryTurn(resume: boolean) {
  if (!retryableTurn.value || busy.value || variablePreferenceSaving.value || editingMessageId.value) return;
  if (resume && resumeBlocked.value) return;
  const turn = retryableTurn.value;
  const sendNext = sendAfterRetry.value && !!(input.value.trim() || ooc.value.trim());
  await submitStoryTurn(
    {
      ...turn.request,
      ...storyTurnOptions(),
      // The rewrite note belongs to starting over; a continuation keeps its own.
      regenerate_note: resume ? turn.request.regenerate_note : retryNote.value.trim(),
      regenerate_include_reply: retryIncludeReply.value,
      resume_turn_id: resume ? turn.id : null,
    },
    sendNext,
  );
}
async function selectShelfCard(request: () => Promise<CardRecord>, readId?: string) {
  const token = leaveStory();
  const ownsSelection = () => viewScope.owns(token) && pageMode.value === 'card';
  selected.value = null;
  shelfCardLoad.value = { id: readId };
  sidebarSection.value = 'cards';
  pageMode.value = 'card';
  panel.value = '';
  if (window.innerWidth < 760) layout.value.leftCollapsed = true;
  try {
    const card = await request();
    if (ownsSelection()) {
      selected.value = { ...card, _editorKey: crypto.randomUUID() };
      shelfCardLoad.value = null;
    }
    // A create, import or copy still changes the shelf when its editor is no longer selected.
    if (readId === undefined) await refreshAuthorLibrary('card');
  } catch (cause) {
    if (!ownsSelection()) return;
    const message = cause instanceof Error ? cause.message : String(cause);
    if (shelfCardLoad.value) shelfCardLoad.value = { id: readId, error: message };
    else notify(`书架刷新失败。${message}`);
  }
}
function openShelfCard(id: string) {
  return selectShelfCard(() => api(`/cards/${id}`), id);
}
function importCard(file: File) {
  const form = new FormData();
  form.append('file', file);
  return selectShelfCard(() => api('/cards/import', form));
}
function createCard() {
  return selectShelfCard(() => api('/cards', {}));
}
async function refreshCardConversations() {
  cardConversations.value = await api('/card-author/conversations');
}
async function refreshAuthorLibrary(kind: 'card' | 'worldbook') {
  if (kind === 'worldbook') await refreshWorldbooks();
  else applyCardLibrary(await readCardLibrary());
}
function openCardAgent(id: string, listLoaded = false) {
  abandonStoryLoad();
  editorConversationId.value = id;
  sidebarSection.value = 'editor';
  pageMode.value = 'editor';
  panel.value = '';
  localStorage.setItem('tavern-active-card-conversation', id);
  if (window.innerWidth < 760) layout.value.leftCollapsed = true;
  if (!listLoaded) void refreshCardConversations();
}
async function newCardConversation() {
  const ticket = librarySelection.enter();
  await guarded(async () => {
    const value = await api('/card-author/conversations', {});
    if (librarySelection.owns(ticket)) openCardAgent(value.id);
    else await refreshCardConversations();
  });
}
async function manageCardAgent() {
  const ticket = librarySelection.enter();
  await guarded(async () => {
    await refreshCardConversations();
    if (!librarySelection.owns(ticket)) return;
    const remembered = localStorage.getItem('tavern-active-card-conversation');
    const chosen = cardConversations.value.find((c) => c.id === remembered) || cardConversations.value[0];
    if (chosen) openCardAgent(chosen.id, true);
    else {
      abandonStoryLoad();
      editorConversationId.value = '';
      sidebarSection.value = 'editor';
      pageMode.value = 'editor';
      panel.value = '';
      if (window.innerWidth < 760) layout.value.leftCollapsed = true;
    }
  });
}
async function cardConversationDeleted(id: string) {
  sessionStorage.removeItem(`tavern-editor-input-${id}`);
  sessionStorage.removeItem(`tavern-editor-scope-${id}`);
  localStorage.removeItem(`tavern-editor-model-${id}`);
  localStorage.removeItem(`tavern-editor-effort-${id}`);
  if (localStorage.getItem('tavern-active-card-conversation') === id)
    localStorage.removeItem('tavern-active-card-conversation');
  const wasCurrent = editorConversationId.value === id;
  if (wasCurrent) editorConversationId.value = '';
  await refreshCardConversations();
  // A completed deletion must not navigate away from a view opened meanwhile.
  if (wasCurrent && !editorConversationId.value && pageMode.value === 'editor') {
    if (cardConversations.value.length) openCardAgent(cardConversations.value[0].id, true);
    else {
      sidebarSection.value = 'editor';
    }
  }
}
async function deleteCardConversation(item: CardConversationSummary) {
  if (deletingCardConversationId.value) return;
  closeDeleteBubble(false);
  deletingCardConversationId.value = item.id;
  try {
    await guarded(async () => {
      await api(`/card-author/conversations/${item.id}`, { expected_revision: item.revision }, 'DELETE');
      await cardConversationDeleted(item.id);
    });
  } finally {
    deletingCardConversationId.value = '';
  }
}
function copyLibraryCard(card: CardSummary) {
  return selectShelfCard(() => api(`/cards/${card.id}/copy`, {}));
}
async function cardSaved(card: CardRecord) {
  // Keep the open tab, greeting selection and notice on a shelf save.
  const current = selected.value;
  if (current?.id === card.id) selected.value = { ...card, _editorKey: current._editorKey };
  await load();
}
function editSessionLore() {
  const card = sessionCard.value;
  if (!card) throw new Error('对话角色卡尚未载入');
  selected.value = { ...card, document: openStory().snapshot.content?.document || card.document };
  pageMode.value = 'session-lore';
}
function sessionLoreSaved(value: Session) {
  if (session.value?.id !== value.id || session.value.revision > value.revision) return;
  if (value.turns.some((turn) => ['queued', 'running', 'awaiting_review'].includes(turn.status))) {
    // A summary cannot drive review. Use the same full turn and stale-view checks as a reopen.
    void openSession(value.id, false, value);
    return;
  }
  activeTurn.value = null;
  pendingInput.value = null;
  pendingLore.value = [];
  draft.value = '';
  draftBreaks.value = [];
  pageMode.value = '';
  applyFullSession(value);
}
watch(pageMode, (value) => {
  if (value) abandonStoryLoad();
  if (value !== 'card') shelfCardLoad.value = null;
});
function startNewStory() {
  if (busy.value) return;
  sidebarSection.value = 'sessions';
  pageMode.value = 'start';
  panel.value = '';
  if (window.innerWidth < 760) layout.value.leftCollapsed = true;
}
// Repeated selection toggles the list without reopening the current workspace.
function openSidebarSection(section: 'sessions' | 'cards' | 'worldbooks' | 'editor', toggle = false) {
  librarySelection.enter();
  if (toggle && sidebarSection.value === section) {
    void toggleLeftSidebar();
    return;
  }
  if (layout.value.leftCollapsed) void toggleLeftSidebar();
  if (section === 'sessions') sidebarSection.value = 'sessions';
  else if (section === 'cards') manageCards();
  else if (section === 'worldbooks') sidebarSection.value = 'worldbooks';
  else void manageCardAgent();
}
function openWorldbook(book: Worldbook, ticket: number) {
  if (!librarySelection.owns(ticket)) return;
  selectedWorldbook.value = book;
  sidebarSection.value = 'worldbooks';
  pageMode.value = 'worldbook';
  panel.value = '';
  if (window.innerWidth < 760) layout.value.leftCollapsed = true;
}
function showWorldbook(item: WorldbookSummary) {
  const ticket = librarySelection.enter();
  return guarded(async () => openWorldbook(await api(`/worldbooks/${item.id}`), ticket));
}
async function refreshWorldbooks() {
  worldbooks.value = await api('/worldbooks');
}
async function createWorldbook(name: string, book: JsonObject, ticket = librarySelection.enter()) {
  await guarded(async () => {
    // Creation already returns the complete, normalized worldbook.
    const created: Worldbook = await api('/worldbooks', { name, book });
    openWorldbook(created, ticket);
    await refreshWorldbooks();
  });
}
function newWorldbook() {
  const names = new Set(worldbooks.value.map((book) => book.name));
  let name = '新世界书',
    index = 2;
  while (names.has(name)) name = `新世界书 ${index++}`;
  void createWorldbook(name, { entries: [] });
}
async function importWorldbook(file: File) {
  const ticket = librarySelection.enter();
  await guarded(async () => {
    let book: JsonObject;
    try {
      book = JSON.parse(await file.text());
    } catch {
      throw new Error(`${file.name} 不是有效的 JSON 文件`);
    }
    // ST World Info files carry no name; V2 books may name themselves.
    const named = typeof book?.name === 'string' && book.name.trim() ? book.name.trim() : '';
    await createWorldbook(named || file.name.replace(/\.json$/i, '') || '导入的世界书', book, ticket);
  });
}
async function worldbookSaved(book: Worldbook) {
  selectedWorldbook.value = book;
  await guarded(refreshWorldbooks);
}
async function deleteWorldbook(item: WorldbookSummary) {
  closeDeleteBubble(false);
  await guarded(async () => {
    await api(`/worldbooks/${item.id}`, {}, 'DELETE');
    if (selectedWorldbook.value?.id === item.id) {
      selectedWorldbook.value = null;
      if (pageMode.value === 'worldbook') pageMode.value = '';
    }
    await refreshWorldbooks();
  });
}
function manageCards() {
  leaveStory();
  sidebarSection.value = 'cards';
  pageMode.value = '';
}
async function cardStarted(s: any) {
  sidebarSection.value = 'sessions';
  const opening = openSession(s.id, true, s);
  const token = viewScope.current();
  if (storyLoad.value) storyLoad.value.name = s.title || s.name || '';
  try {
    await refreshSessions();
  } catch (e: any) {
    if (viewScope.owns(token)) error.value = e.message;
  }
  await opening;
}
function setEffort(value: string) {
  quickEffort.value = value;
  if (session.value) {
    localStorage.setItem(`tavern-effort-${openStory().id}`, value);
    void refreshContextStats();
  }
}
function storyRequestOptions() {
  return {
    allow_content_edit: allowEdit.value,
    update_variables: updateVariables.value,
    reasoning_effort: quickEffort.value === 'inherit' ? null : quickEffort.value,
  };
}
function storyPreviewInput() {
  return { text: input.value, ooc: ooc.value, ...storyRequestOptions() };
}
function storyTurnOptions() {
  return {
    operation_id: crypto.randomUUID(),
    expected_revision: openStory().revision,
    ...storyRequestOptions(),
  };
}
async function send(
  mode: 'send' | 'regenerate' = 'send',
  message?: StoryMessageRecord,
  text?: string,
  note = '',
) {
  if (!session.value || busy.value || activeTurn.value?.status === 'awaiting_review') return;
  const sid = session.value.id;
  const value = text ?? input.value;
  // Only the composer carries ooc text; plain regeneration reuses the stored message's.
  const oocValue = mode === 'send' && text === undefined ? ooc.value.trim() : '';
  if (mode === 'send' && !value.trim() && !oocValue) return;
  if (mode === 'send' && retryableTurn.value) {
    input.value = value;
    sendAfterRetry.value = true;
    return;
  }
  const submitted = await submitStoryTurn({
    ...storyTurnOptions(),
    text: value,
    ooc: oocValue,
    mode,
    message_id: message?.id,
    regenerate_note: note,
    regenerate_include_reply: mode === 'regenerate' && regenerateIncludeReply.value,
  });
  if (submitted && mode === 'send') storyComposer.sent(sid, value, oocValue);
}
async function submitStoryTurn(request: TurnRequest, continueWithInput = false): Promise<TurnRecord | false> {
  if (!session.value || busy.value || variablePreferenceSaving.value) return false;
  if (savingStorySettings.value) {
    notify('请等待当前修改保存完成。');
    return false;
  }
  if (modelSaving.value || contextBusy.value || !session.value.channel_origin || !channelModelsReady.value) {
    notify(
      contextBusy.value
        ? '请先完成或取消上下文整理。'
        : !session.value.channel_origin
          ? '请先确认此对话的渠道归属。'
          : '请先配置此渠道的模型连接。',
    );
    return false;
  }
  const sid = openStory().id,
    token = viewScope.current();
  ++contextStatsRequest;
  clearTimeout(contextRefreshTimer);
  storyRequestInput.value = null;
  busy.value = true;
  error.value = '';
  pendingInput.value = null;
  pendingLore.value = [];
  try {
    const turn: TurnRecord = await api(`/sessions/${sid}/turns`, request);
    if (!viewScope.owns(token)) return turn;
    const story = openStory();
    story.opening_editable = false;
    activeTurn.value = turn;
    const pendingText = request.mode === 'regenerate' ? request.replacement_text : request.text;
    if (pendingText || request.ooc) pendingInput.value = { raw: pendingText || '', ooc: request.ooc };
    regenerateNote.value = '';
    regenerateIncludeReply.value = false;
    rewriteExpanded.value = false;
    if (!story.turns.some((record) => record.id === turn.id)) story.work_count += 1;
    if (continueWithInput) turnContinuation.start(turn.id, token);
    void scroll('reply');
    observe(turn.id);
    return turn;
  } catch (e: any) {
    if (viewScope.owns(token)) {
      error.value = e.message;
      busy.value = false;
      void refreshContextStats();
    }
    return false;
  }
}

function observe(id: string) {
  events?.close();
  const sid = openStory().id,
    token = viewScope.current();
  // Rebuild from sequence zero on reopen instead of appending replay to a draft snapshot.
  const ownsTurn = () => viewScope.owns(token) && activeTurn.value?.id === id;
  draft.value = '';
  draftBreaks.value = [];
  trace.value = [];
  events = observeTurn(
    id,
    ownsTurn,
    (event) => {
      // A reader who just reached the end resumes following before this event's
      // content lands; its scroll event may only arrive after the growth.
      if (!followLatest.value) trackScroll();
      if (event.kind === 'text' || event.kind === 'text_reset') {
        draft.value = turnDraft(draft.value, event);
        if (event.payload.breaks) draftBreaks.value = event.payload.breaks;
        else if (event.kind === 'text_reset') draftBreaks.value = [];
        void scroll();
      } else {
        const reading = draftReadingOffset();
        trace.value.push(event);
        storyRequestInput.value = turnContextInput(storyRequestInput.value, event);
        if (event.kind === 'story_prefix_debug') notify(event.payload.message);
        if (event.kind === 'input_ready') {
          pendingInput.value = event.payload.message;
          pendingLore.value =
            event.payload.lore_admissions ??
            (event.payload.lore_injections || []).filter(
              (r: { source_ids?: string[] }) => r.source_ids?.at(-1) === event.payload.message.id,
            );
        }
        if (reading !== undefined) void holdDraft(reading);
        else void scroll();
        if (event.kind === 'error') error.value = turnError(event.payload.message);
      }
    },
    async () => {
      try {
        const settingsSync = syncTurnSettings();
        const [turn, updated]: [TurnRecord, Session] = await Promise.all([
          api(`/turns/${id}?reader=true`),
          api(`/sessions/${sid}?reader=true`),
        ]);
        if (!ownsTurn()) return;
        const following = followLatest.value,
          top = chat.value?.scrollTop || 0,
          reading = draftReadingOffset();
        const completedReply = turn.status === 'committed' ? lastAssistant(updated.messages) : null;
        // Completion never moves the reader: following stays at the end, and a reply
        // short enough to never reach the reveal stop simply ends there.
        revealReply = false;
        activeTurn.value = turn;
        draft.value = turn.draft;
        draftBreaks.value = turn.draft_breaks || [];
        busy.value = false;
        session.value = updated;
        await nextTick();
        if (!ownsTurn()) return;
        if (following) await scroll();
        else if (completedReply && reading !== undefined) {
          // Keep the reply where its draft was read; the pin also absorbs its
          // activity records, which load after the commit and sit above it.
          readingPinned.value = true;
          await dialogue.value?.jumpTo(completedReply.id, reading);
        } else {
          chat.value?.scrollTo({ top, behavior: 'instant' });
          followLatest.value = false;
        }
        if (!ownsTurn()) return;
        const summary = sessions.value.find((item) => item.id === sid);
        if (summary)
          Object.assign(summary, {
            revision: updated.revision,
            title: updated.title,
            persona: updated.persona,
          });
        await settingsSync;
        if (!ownsTurn()) return;
        // Install the committed session/revision before treating the composer
        // as the next turn. Failed continuations never consume its input.
        if (turnContinuation.finish(turn, token)) await send();
        else await refreshContextStats();
      } catch (e: any) {
        if (ownsTurn()) {
          turnContinuation.cancel();
          error.value = e.message;
          busy.value = false;
        }
      }
    },
  );
}

async function stop() {
  turnContinuation.cancel();
  if (activeTurn.value) await guarded(() => viewApi(`/turns/${currentTurn().id}/cancel?reader=true`, {}));
}
async function review(accept: boolean) {
  const sid = openStory().id,
    token = viewScope.current();
  await guarded(async () => {
    const turn: TurnRecord = await viewApi(`/turns/${currentTurn().id}/review?reader=true`, { accept });
    if (!viewScope.owns(token)) return;
    const sendNext = turnContinuation.finish(turn, token);
    const opening = openSession(sid),
      openingToken = viewScope.current();
    // openSession resets the old view's continuation. Its draft will be sent
    // only after both the reviewed story and its settings have been restored.
    sendAfterReview.value = sendNext;
    await Promise.all([opening, syncTurnSettings()]);
    if (!viewScope.owns(openingToken)) return;
    sendAfterReview.value = false;
    if (sendNext && session.value?.id === sid) await send();
  });
}
function beginPendingEdit() {
  if (!retryableTurn.value || busy.value || editingMessageId.value || !visiblePendingInput.value) return;
  pauseForMessageEdit();
  editingMessageId.value = '__pending__';
  editingMessageText.value = visiblePendingInput.value.raw;
  editingMessageOoc.value = visiblePendingInput.value.ooc || '';
}
async function savePendingEdit() {
  if (!retryableTurn.value) return;
  const previous = retryableTurn.value.request;
  await submitInputEdit({
    ...previous,
    ...(previous.mode === 'regenerate'
      ? { replacement_text: editingMessageText.value }
      : { text: editingMessageText.value }),
    ooc: editingMessageOoc.value.trim(),
  });
}
function pauseForMessageEdit() {
  rewriteExpanded.value = false;
  const top = chat.value?.scrollTop || 0;
  const token = viewScope.current();
  editingWasFollowing = followLatest.value;
  followLatest.value = false;
  dialogue.value?.releaseAnchor();
  void nextTick(() =>
    requestAnimationFrame(() => {
      if (viewScope.owns(token) && editingMessageId.value && chat.value) chat.value.scrollTop = top;
    }),
  );
}
let editingMessageRevision = 0;
function beginMessageEdit(message: StoryMessageRecord) {
  if (
    !editableMessageIds.value.has(message.id) ||
    busy.value ||
    switchingVersion.value ||
    editingMessageId.value ||
    activeTurn.value?.status === 'awaiting_review'
  )
    return;
  pauseForMessageEdit();
  editingMessageId.value = message.id;
  editingMessageText.value = message.raw;
  editingMessageOoc.value = message.ooc || '';
  editingMessageRevision = openStory().revision;
}
function cancelMessageEdit() {
  const previous = editingMessageId.value;
  editingMessageId.value = '';
  editingMessageText.value = '';
  editingMessageOoc.value = '';
  savingMessageEdit.value = false;
  if (previous)
    void nextTick(() => {
      if (editingMessageId.value) return;
      if (chat.value)
        followLatest.value =
          editingWasFollowing &&
          chat.value.scrollHeight - chat.value.scrollTop - chat.value.clientHeight <= 48;
      document
        .querySelector<HTMLButtonElement>(`[data-message-id="${previous}"] button[aria-label="编辑"]`)
        ?.focus({ preventScroll: true });
    });
}
const switchingVersion = ref(false);
async function switchReplyVersion(message: StoryMessageRecord, offset: number) {
  if (
    busy.value ||
    switchingVersion.value ||
    editingMessageId.value ||
    activeTurn.value?.status === 'awaiting_review'
  )
    return;
  const target = message.versions?.[(message.version_index ?? 0) + offset];
  if (!target || message.id !== session.value?.head) return;
  switchingVersion.value = true;
  try {
    await guarded(async () => {
      session.value = await viewApi(
        `/sessions/${openStory().id}/messages/${message.id}/version?reader=true`,
        { head: target, expected_revision: openStory().revision },
        'PUT',
      );
      activeTurn.value = null;
      pendingInput.value = null;
      pendingLore.value = [];
      draft.value = '';
      error.value = '';
      await refreshContextStats();
    });
  } finally {
    switchingVersion.value = false;
  }
}
async function saveMessageEdit(message: StoryMessageRecord) {
  if (message.role === 'assistant' && !message.parent) {
    if (savingMessageEdit.value || busy.value || contextBusy.value) return;
    const token = viewScope.current();
    savingMessageEdit.value = true;
    try {
      await guarded(async () => {
        session.value = await viewApi(
          `/sessions/${openStory().id}/opening`,
          { text: editingMessageText.value, expected_revision: editingMessageRevision },
          'PUT',
        );
        cancelMessageEdit();
        await refreshContextStats();
      });
    } finally {
      if (viewScope.owns(token)) savingMessageEdit.value = false;
    }
    return;
  }
  if (!editableMessageIds.value.has(message.id) || !latestReply.value) return;
  await submitInputEdit({
    ...storyTurnOptions(),
    mode: 'regenerate',
    message_id: latestReply.value.id,
    replacement_text: editingMessageText.value,
    ooc: editingMessageOoc.value.trim(),
  });
}
async function submitInputEdit(request: TurnRequest) {
  if (
    (!editingMessageText.value.trim() && !editingMessageOoc.value.trim()) ||
    busy.value ||
    switchingVersion.value ||
    savingMessageEdit.value ||
    activeTurn.value?.status === 'awaiting_review'
  )
    return;
  const token = viewScope.current();
  savingMessageEdit.value = true;
  try {
    const submitted = await submitStoryTurn({
      ...request,
      ...storyTurnOptions(),
      resume_turn_id: null,
      regenerate_note: '',
      regenerate_include_reply: false,
    });
    if (submitted && viewScope.owns(token)) cancelMessageEdit();
  } finally {
    if (viewScope.owns(token)) savingMessageEdit.value = false;
  }
}
async function inspectContext() {
  await guarded(async () => {
    const running = busy.value || contextBusy.value;
    preview.value = await viewApi(`/sessions/${openStory().id}/preview`, {
      ...storyPreviewInput(),
      local_estimate: true,
    });
    contextStats.value = preview.value;
    applyPreviewCacheUsage(preview.value!, running);
    contextEstimateError.value = '';
    panel.value = 'context';
  });
}
async function exportNextMessages() {
  if (!session.value || busy.value || previewMessagesBusy.value) return;
  previewMessagesBusy.value = true;
  try {
    await guarded(async () => {
      const sid = openStory().id;
      const messages = await viewApi(`/sessions/${sid}/messages-preview`, storyPreviewInput());
      const saved = await saveDownload(
        new Blob([JSON.stringify(messages, null, 2)], { type: 'application/json;charset=utf-8' }),
        `messages-preview-${sid}.json`,
      );
      if (!saved) return;
      notify('已导出完整 messages 数组。只读预览未运行神经召回，实际发送时的世界书命中可能不同。');
    });
  } finally {
    previewMessagesBusy.value = false;
  }
}
async function showForkPoints() {
  if (
    !session.value ||
    busy.value ||
    editingMessageId.value ||
    activeTurn.value?.status === 'awaiting_review'
  )
    return;
  await guarded(async () => {
    const messages: BranchMessage[] = await viewApi(`/sessions/${openStory().id}/branches`);
    forkPoints.value = messages.filter((message) => message.role === 'assistant');
    panel.value = 'fork-select';
  });
}
function askFork(message: BranchMessage | StoryMessageRecord | null, fromPicker = false) {
  if (!message || busy.value || editingMessageId.value || activeTurn.value?.status === 'awaiting_review')
    return;
  forkMessage.value = message;
  forkFromPicker.value = fromPicker;
  panel.value = 'fork';
}
async function createFork() {
  const fork = forkMessage.value;
  if (!session.value || !fork || creatingFork.value) return;
  creatingFork.value = true;
  try {
    await guarded(async () => {
      const token = viewScope.current(),
        originalId = openStory().id,
        effort = quickEffort.value;
      const created = await api(`/sessions/${originalId}/fork?changes_only=true`, {
        message_id: fork.id,
        expected_revision: openStory().revision,
        confirm_novel: activeNovelCount.value > 0,
      });
      localStorage.setItem(`tavern-effort-${created.id}`, effort);
      // The new branch still belongs in the list if the dialog was closed while saving.
      if (viewScope.owns(token) && panel.value === 'fork' && forkMessage.value === fork) {
        panel.value = '';
        forkMessage.value = null;
        await Promise.all([openSession(created.id), refreshSessions()]);
      } else await refreshSessions();
    });
  } finally {
    creatingFork.value = false;
  }
}
async function saveCacheBreakpoint(
  automatic: boolean,
  messageId: string | null = null,
  interval?: number,
  offset?: number,
) {
  if (
    !session.value ||
    busy.value ||
    cacheBreakpointBusy.value ||
    editingMessageId.value ||
    activeTurn.value?.status === 'awaiting_review' ||
    switchingVersion.value
  )
    return;
  cacheBreakpointBusy.value = true;
  try {
    await guarded(async () => {
      const sid = openStory().id;
      const updated = await viewApi(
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
  const channel = openStory().channel_origin;
  if (!channel) {
    notify('请先确认此旧对话的渠道归属，再修改缓存时效。');
    return;
  }
  const scope = 'story';
  const path = storyProfileKey(channel) + '.cache.retention';
  cacheBreakpointBusy.value = true;
  try {
    await guarded(async () => {
      acceptSettings(await saveSettings(loadedSettings(), scope, { [path]: value }));
      notify('缓存时效已保存，从下一次请求生效。');
    });
  } finally {
    cacheBreakpointBusy.value = false;
  }
}
async function saveOptions(draft: SessionOptionsDraft) {
  if (savingStorySettings.value) return;
  const token = viewScope.current();
  optionsSaving.value = true;
  try {
    await guarded(async () => {
      const saved = await viewApi(
        `/sessions/${openStory().id}/options?changes_only=true`,
        { ...draft, expected_revision: openStory().revision },
        'PUT',
      );
      if (!viewScope.owns(token) || saved.revision < openStory().revision) return;
      Object.assign(openStory(), saved);
      const summary = sessions.value.find((item) => item.id === openStory().id);
      if (summary) Object.assign(summary, { revision: saved.revision, persona: openStory().persona });
      showOptionsNotice('已保存');
    });
  } finally {
    if (viewScope.owns(token)) optionsSaving.value = false;
  }
}
async function frameAction(method: string, args: any, resolve: (v: any) => void, reject: (e: any) => void) {
  const token = viewScope.current();
  try {
    if (method === 'visual-input') {
      input.value = appendVisualInput(input.value, args.text);
      resolve(null);
      return;
    }
    if (method === 'input') {
      input.value = String(args.text || '');
      resolve(null);
      return;
    }
    if (method === 'log') {
      trace.value.push({ kind: 'script_log', payload: args });
      resolve(null);
      return;
    }
    throw Error('角色脚本的生成或直接写入请求不受支持。');
  } catch (e: any) {
    if (viewScope.owns(token) && !(e instanceof StaleView)) error.value = e.message;
    reject(e.message);
  }
}
onMounted(() => {
  stopNovelObservation = observeNovels((after) => {
    const stream = new EventSource(`/api/activity/events?after=${after}`);
    japaneseDictionary.observe(stream);
    return stream;
  });
  mobileSidebarQuery.addEventListener('change', syncMobileSidebar);
  rightOverlayQuery.addEventListener('change', syncRightOverlay);
  document.addEventListener('pointerdown', closeDeleteOnOutside);
  document.addEventListener('pointerdown', closeStoryToolsOnOutside);
  document.addEventListener('scroll', closeDeleteOnViewportChange, true);
  document.addEventListener('visibilitychange', scheduleCacheUsageExpiry);
  window.addEventListener('resize', closeDeleteOnViewportChange);
  guarded(async () => {
    await load();
    const last = localStorage.getItem('tavern-session');
    if (sidebarSection.value === 'editor') await manageCardAgent();
    else if (sessions.value.some((s) => s.id === last)) await openSession(last!);
    const status: LocalModelStatus = await api('/local-models');
    const enabled = [
      ...(activeSettings.value.retrieval?.channels?.includes('embedding') ? ['embedding' as const] : []),
      ...(activeSettings.value.local_runtime?.reranker_enabled ? ['reranker' as const] : []),
    ].filter(
      (purpose) =>
        !status.models[purpose].ready &&
        !status.jobs.some(
          (job) => job.kind === `warmup:${purpose}` && ['queued', 'running'].includes(job.status),
        ),
    );
    if (enabled.length && localStorage.getItem('tavern-warmup-startup') !== status.startup_id) {
      startupModels.value = { ...status, enabled };
      panel.value = 'warmup';
    }
  });
});
onBeforeUnmount(() => {
  stopNovelObservation?.();
  mobileSidebarQuery.removeEventListener('change', syncMobileSidebar);
  rightOverlayQuery.removeEventListener('change', syncRightOverlay);
  clearOptionsNotice();
  clearTimeout(contextRefreshTimer);
  clearTimeout(cacheUsageTimer);
  document.removeEventListener('pointerdown', closeDeleteOnOutside);
  document.removeEventListener('pointerdown', closeStoryToolsOnOutside);
  document.removeEventListener('scroll', closeDeleteOnViewportChange, true);
  document.removeEventListener('visibilitychange', scheduleCacheUsageExpiry);
  window.removeEventListener('resize', closeDeleteOnViewportChange);
  events?.close();
  stopRightResize?.();
  composerObserver?.disconnect();
});
useTimedError(error);
</script>

<template>
  <Teleport to="body"
    ><div v-if="notification" class="app-notification" role="alert">{{ notification }}</div></Teleport
  >
  <div class="shell" :style="readingStyle">
    <aside
      id="primary-sidebar"
      class="sidebar"
      :class="{ collapsed: layout.leftCollapsed }"
      :inert="rightDrawerOpen"
      @keydown.esc="mobileSidebar && !layout.leftCollapsed && toggleLeftSidebar()"
    >
      <nav class="rail" aria-label="主导航">
        <a
          class="brand"
          href="#"
          title="Terrarium Tavern"
          aria-label="Terrarium Tavern"
          @click.prevent="startNewStory"
          ><Icon name="brand" :size="24" :stroke="1.5"
        /></a>
        <div class="rail-sections" role="tablist" aria-label="酒馆管理">
          <button
            role="tab"
            class="rail-tab"
            :aria-selected="sidebarSection === 'sessions'"
            :aria-expanded="sidebarSection === 'sessions' && !layout.leftCollapsed"
            aria-controls="primary-sidebar-panel"
            :class="{ active: sidebarSection === 'sessions' }"
            @click="openSidebarSection('sessions', true)"
          >
            <Icon name="chat" :size="20" /><span>会话</span>
          </button>
          <button
            role="tab"
            class="rail-tab"
            :aria-selected="sidebarSection === 'cards'"
            :aria-expanded="sidebarSection === 'cards' && !layout.leftCollapsed"
            aria-controls="primary-sidebar-panel"
            :class="{ active: sidebarSection === 'cards' }"
            @click="openSidebarSection('cards', true)"
          >
            <Icon name="cards" :size="20" /><span>角色卡</span>
          </button>
          <button
            role="tab"
            class="rail-tab"
            :aria-selected="sidebarSection === 'worldbooks'"
            :aria-expanded="sidebarSection === 'worldbooks' && !layout.leftCollapsed"
            aria-controls="primary-sidebar-panel"
            :class="{ active: sidebarSection === 'worldbooks' }"
            @click="openSidebarSection('worldbooks', true)"
          >
            <Icon name="book" :size="20" /><span>世界书</span>
          </button>
          <button
            role="tab"
            class="rail-tab"
            :aria-selected="sidebarSection === 'editor'"
            :aria-expanded="sidebarSection === 'editor' && !layout.leftCollapsed"
            aria-controls="primary-sidebar-panel"
            :class="{ active: sidebarSection === 'editor' }"
            @click="openSidebarSection('editor', true)"
          >
            <Icon name="quill" :size="20" /><span>制卡</span>
          </button>
        </div>
        <div class="rail-bottom sidebar-bottom">
          <button class="rail-button" title="用户角色" aria-label="用户角色" @click="pageMode = 'personas'">
            <Icon name="user" :size="19" /></button
          ><button class="rail-button" title="阅读排版" aria-label="阅读排版" @click="panel = 'layout'">
            <Icon name="type" :size="19" /></button
          ><button class="rail-button" title="设置" aria-label="设置" @click="panel = 'settings'">
            <Icon name="cog" :size="19" /></button
          ><button
            class="rail-button"
            title="关于 Terrarium Tavern"
            aria-label="关于 Terrarium Tavern"
            @click="panel = 'about'"
          >
            <Icon name="info" :size="19" /></button
          ><button
            ref="leftSidebarClose"
            class="rail-button sidebar-collapse"
            :title="layout.leftCollapsed ? '展开左侧栏' : '折叠左侧栏'"
            @click="toggleLeftSidebar"
            :aria-label="layout.leftCollapsed ? '展开左侧栏' : '折叠左侧栏'"
            :aria-expanded="!layout.leftCollapsed"
            aria-controls="primary-sidebar"
          >
            <Icon name="sidebar" :size="19" />
          </button>
        </div>
      </nav>
      <div id="primary-sidebar-panel" class="sidebar-panel">
        <div class="panel-brand">Terrarium Tavern</div>
        <SessionList
          v-if="sidebarSection === 'sessions'"
          :sessions="sessions"
          :active-id="session?.id"
          :portraits="sessionPortraits"
          :busy="busy"
          :saving="savingSessionTitle"
          :rename="renameFromList"
          @new-story="startNewStory"
          @open="(id) => guarded(() => openSession(id))"
          @delete="(item, event) => askDeleteConversation({ kind: 'session', item }, event)"
          @invalid="(message) => (error = message)"
        />
        <CardList
          v-else-if="sidebarSection === 'cards'"
          :cards="cards"
          :orphan-drafts="orphanDrafts"
          :active-id="pageMode === 'card' ? selected?.id : undefined"
          @create="createCard"
          @import="importCard"
          @show="openShelfCard($event.id)"
          @copy="copyLibraryCard"
          @delete="
            (card) => {
              deletingCard = card;
              panel = 'delete-card';
            }
          "
          @open-draft="openCardAgent"
        />
        <WorldbookList
          v-else-if="sidebarSection === 'worldbooks'"
          :worldbooks="worldbooks"
          :active-id="pageMode === 'worldbook' ? selectedWorldbook?.id : undefined"
          @create="newWorldbook"
          @import="importWorldbook"
          @show="showWorldbook"
          @delete="(item, event) => askDeleteConversation({ kind: 'worldbook', item }, event)"
        />
        <CardConversationList
          v-else-if="sidebarSection === 'editor'"
          :conversations="cardConversations"
          :active-id="editorConversationId"
          :deleting="!!deletingCardConversationId"
          @create="newCardConversation"
          @open="openCardAgent"
          @delete="(item, event) => askDeleteConversation({ kind: 'editor', item }, event)"
        />
      </div>
    </aside>

    <button
      v-if="mobileSidebar && !layout.leftCollapsed"
      class="sidebar-scrim"
      type="button"
      aria-label="关闭左侧栏"
      @click="toggleLeftSidebar"
    />

    <main :inert="(mobileSidebar && !layout.leftCollapsed) || rightDrawerOpen">
      <button
        ref="mobileSidebarButton"
        v-show="layout.leftCollapsed"
        class="mobile-nav quiet shell-navigation"
        @click="toggleLeftSidebar"
        aria-label="切换左侧栏"
        :aria-expanded="!layout.leftCollapsed"
        aria-controls="primary-sidebar"
      >
        <Icon name="menu" :size="19" />
      </button>
      <AppNotification :message="error" />
      <JapaneseDictionaryNotice
        @settings="
          settingsInitialPage = 'shared.local';
          panel = 'settings';
        "
      />

      <CardWorkspace
        v-if="pageMode === 'editor' && editorConversationId"
        :key="editorConversationId"
        :conversation-id="editorConversationId"
        :library="cards"
        :worldbooks="worldbooks"
        :model-profile="loadedSettings().shared.card_author"
        :providers="loadedSettings().shared.providers"
        :send-shortcut="loadedSettings().shared.send_shortcut"
        @changed="refreshCardConversations"
        @saved="refreshAuthorLibrary"
        @deleted="cardConversationDeleted"
      />
      <section v-else-if="pageMode === 'editor'" class="library home solo" aria-label="制卡对话入口">
        <div class="home-hero">
          <div class="home-emblem" aria-hidden="true"><Icon name="quill" :size="30" :stroke="1.4" /></div>
          <div class="eyebrow">Card Author</div>
          <h1>开始制卡</h1>
          <p class="intro">
            与制卡 agent 一起整理设定、世界书与开场。它只修改独立草稿，保存前由你审阅。{{
              cardConversations.length ? '从左侧继续已有对话，或新建一个。' : ''
            }}
          </p>
          <div class="home-actions">
            <button class="primary" :disabled="busy" @click="newCardConversation">
              <Icon name="plus" :size="17" />新建制卡对话
            </button>
          </div>
        </div>
      </section>
      <CharacterEditor
        v-else-if="pageMode === 'card' && selected"
        :key="selected._editorKey || selected.id"
        :card="selected"
        @saved="cardSaved"
        @open-agent="openCardAgent"
        @back="pageMode = ''"
      />
      <div v-else-if="pageMode === 'card' && shelfCardLoad" class="editor-page">
        <template v-if="shelfCardLoad.error !== undefined">
          <p class="error" role="alert">无法打开角色卡。{{ shelfCardLoad.error }}</p>
          <button v-if="shelfCardLoad.id" @click="openShelfCard(shelfCardLoad.id)">重试读取</button>
          <button @click="manageCards">返回书架</button>
        </template>
        <p v-else role="status">正在读取角色卡…</p>
      </div>
      <CharacterEditor
        v-else-if="pageMode === 'session-lore' && selected && session"
        :key="`lore-${session.id}`"
        :card="selected"
        :session="session"
        @session-saved="sessionLoreSaved"
        @back="pageMode = ''"
      />
      <WorldbookEditor
        v-else-if="pageMode === 'worldbook' && selectedWorldbook"
        :key="selectedWorldbook.id"
        :worldbook="selectedWorldbook"
        @saved="worldbookSaved"
        @back="pageMode = ''"
      />
      <StoryWizard
        v-else-if="pageMode === 'start'"
        :cards="cards"
        :settings="settings"
        @started="cardStarted"
        @settings-updated="acceptSettings"
        @card-changed="
          (card) => {
            const item = cards.find((item) => item.id === card.id);
            if (item) item.revision = card.revision;
          }
        "
        @settings="
          (channel) => {
            settingsChannel = channel;
            settingsInitialPage = 'story.model';
            panel = 'settings';
          }
        "
        @back="pageMode = ''"
      /><PersonaEditor v-else-if="pageMode === 'personas'" @back="pageMode = ''" />
      <StoryLoading
        v-else-if="storyLoad"
        :creating="storyLoad.creating"
        :name="storyLoad.name"
        :error="storyLoad.error"
        @retry="retryStoryLoad"
        @back="abandonStoryLoad"
      />
      <HomeView
        v-else-if="!session"
        :sessions="sessions"
        :portraits="sessionPortraits"
        :card-count="cards.length"
        :busy="busy"
        @new-story="startNewStory"
        @browse-cards="openSidebarSection('cards')"
        @open="(id) => guarded(() => openSession(id))"
      />

      <section v-else class="story">
        <header class="story-heading" :class="{ kemini: session.kemini }">
          <div class="story-title">
            <CharacterPortrait :src="storyPortrait" :name="name" />
            <div>
              <h1>{{ session.title || name }}</h1>
              <div class="story-meta" aria-label="角色与渠道">
                <template v-if="session.title && session.title !== name"
                  ><span>{{ name }}</span
                  ><span class="story-meta-separator" aria-hidden="true">·</span></template
                >
                <span class="story-channel-label">{{
                  channelLabels[session.channel_origin as Channel] || '渠道待确认'
                }}</span>
              </div>
            </div>
          </div>
          <nav class="story-view-tabs" aria-label="游玩界面">
            <button
              :class="{ active: storyView === 'dialogue' }"
              :aria-current="storyView === 'dialogue' ? 'page' : undefined"
              @click="storyView = 'dialogue'"
            >
              对话</button
            ><button
              :class="{ active: storyView === 'work' }"
              :aria-current="storyView === 'work' ? 'page' : undefined"
              :title="session.work_count ? `${session.work_count} 条工作记录` : undefined"
              @click="storyView = 'work'"
            >
              <span class="tab-label-full">Agent 工作记录</span><span class="tab-label-short">记录</span>
              <span v-if="busy" class="work-live-dot" aria-label="任务运行中"></span
              ><span v-else-if="session.work_count" class="tab-count" aria-hidden="true">{{
                session.work_count
              }}</span>
            </button>
          </nav>
          <div class="story-tools-menu" @keydown.esc="storyToolsOpen = false">
            <button
              class="story-tools-toggle"
              aria-label="更多工具"
              title="更多工具"
              aria-controls="story-tools"
              :aria-expanded="storyToolsOpen"
              @click="storyToolsOpen = !storyToolsOpen"
            >
              <Icon name="more" />
            </button>
            <div
              id="story-tools"
              class="story-tools"
              :class="{ open: storyToolsOpen }"
              @click="storyToolsOpen = false"
            >
              <button
                class="story-tool-find"
                aria-label="搜索对话"
                title="搜索全部对话"
                @click="openDialogueFind"
              >
                <Icon name="search" /><span class="tool-label">搜索对话</span>
              </button>
              <button aria-label="窗口与笔记" title="窗口与笔记" @click="panel = 'context-management'">
                <Icon name="notebook" /><span class="tool-label">窗口与笔记</span>
              </button>
              <button aria-label="变量与记忆" title="变量与记忆" @click="panel = 'state'">
                <Icon name="braces" /><span class="tool-label">变量与记忆</span></button
              ><button aria-label="上下文" title="上下文预览" @click="inspectContext">
                <Icon name="layers" /><span class="tool-label">上下文</span></button
              ><button
                aria-label="剧情分支"
                title="剧情分支：继承某条回复的进度另开对话"
                :disabled="storyLocked"
                @click="showForkPoints"
              >
                <Icon name="branch" /><span class="tool-label">剧情分支</span></button
              ><button
                aria-label="分享对话"
                title="分享对话：生成给他人阅读的正文副本（HTML 或长图）"
                @click="panel = 'share'"
              >
                <Icon name="eye" /><span class="tool-label">分享对话</span>
              </button>
            </div>
          </div>
        </header>
        <div v-if="!session.channel_origin" class="channel-notice" role="status">
          <span>此旧对话需要确认渠道归属，确认后不可跨渠道更改。</span>
          <button @click="classifyChannel('standard')">归入普通 API</button>
          <button @click="classifyChannel('chatgpt')">归入 {{ channelLabels.chatgpt }}</button>
        </div>
        <div v-if="contextOps.active.value" class="channel-notice" role="status">
          <span
            >正在整理上下文 · 已处理 {{ contextOps.operation.value?.progress?.processed || 0 }} 条记录</span
          >
          <button @click="contextOps.control('cancel')">取消整理</button>
        </div>
        <div v-if="storyConnectionMissing" class="channel-notice" role="status">
          <span>原剧情提供商不可用。可继续阅读，或在输入区重新选择同渠道的提供商和模型。</span>
          <button @click="showInspector('advisor')">打开参谋 agent</button>
        </div>
        <div v-else-if="session.channel_origin && !channelModelsReady" class="channel-notice" role="status">
          <span>此渠道的模型尚未配置。</span
          ><button
            @click="
              settingsChannel = session.channel_origin;
              settingsInitialPage = 'story.model';
              panel = 'settings';
            "
          >
            配置{{ channelLabels[session.channel_origin as Channel] }}模型
          </button>
        </div>
        <WorkRecords
          v-if="storyView === 'work'"
          :key="session.id"
          :session-id="session.id"
          :turn-id="activeTurn?.id"
          :events="trace"
        />
        <div
          v-show="storyView === 'dialogue'"
          class="dialogue-viewport"
          :style="{ '--composer-height': composerHeight + 'px' }"
        >
          <div
            ref="chat"
            class="messages"
            tabindex="-1"
            @scroll="trackScroll"
            @wheel.passive="pauseFollow"
            @touchstart.passive="readingPinned = false"
            @pointerdown="grabScrollbar"
            @keydown="readingPinned = false"
          >
            <div v-if="runtimeCacheBreakpoints && !cacheBreakpointId" class="cache-breakpoint-fallback">
              <button
                class="cache-breakpoint-dot"
                :class="{ manual: !session.cache_breakpoint_auto }"
                :disabled="storyLocked || cacheBreakpointBusy || switchingVersion"
                :title="
                  session.cache_breakpoint_auto
                    ? '缓存断点自动跟进中；点击固定当前位置'
                    : '缓存断点已手动固定；点击恢复自动跟进'
                "
                :aria-label="session.cache_breakpoint_auto ? '关闭缓存断点自动跟进' : '开启缓存断点自动跟进'"
                @click="toggleCacheBreakpointFollow"
              />
              <span
                >计划断点：常驻世界书／角色设定／固定前缀 ·
                {{ session.cache_breakpoint_auto ? '自动跟进' : '已固定' }}</span
              >
            </div>
            <StoryDialogue
              ref="dialogue"
              :key="session.id"
              :messages="session.messages"
              :scroller="chat"
              :following="followLatest"
              :editing-id="editingMessageId"
              :retain-interactive="!!sessionCard?.permission"
              @reading="readingMessageId = $event"
              :session-id="session.id"
              :turn="activeTurn"
              :events="trace"
              :pending="!!pendingVisible"
              :kemini="!!session.kemini"
              @content-change="scroll()"
            >
              <template #before-message="{ message }">
                <LoreInjectionRecords
                  v-if="loreRecords.has(message.id)"
                  :records="loreRecords.get(message.id)!"
                  :session-id="session.id"
                  :preview-chars="activeSettings.lore_preview_chars"
                  :show-title="activeSettings.lore_injection_title !== false"
                  :removable="!pendingVisible"
                  :disabled="storyLocked || removingLore"
                  @remove="removeLore"
                />
              </template>
              <template #message="{ message, hasVisuals }">
                <DialogueMessage
                  :message="message"
                  :has-visuals="hasVisuals"
                  :interval="messageIntervals.get(message.id)"
                  :session="session"
                  :name="name"
                  :portrait-src="storyPortrait"
                  :runtime-cache-breakpoints="runtimeCacheBreakpoints"
                  :cache-eligible="eligibleCacheReplies.has(message.id)"
                  :cache-breakpoint-id="cacheBreakpointId"
                  :cache-breakpoint-busy="cacheBreakpointBusy"
                  :panel-hidden="inspectorTab !== 'mvu' || layout.rightCollapsed"
                  @show-panel="showInspector('mvu')"
                  @toggle-cache-breakpoint="toggleCacheBreakpointFollow"
                  @set-cache-breakpoint="saveCacheBreakpoint(false, $event)"
                  :regenerating-id="regeneratingId"
                  :busy="busy"
                  :switching-version="switchingVersion"
                  :editable="editableMessageIds.has(message.id)"
                  :editing-message-id="editingMessageId"
                  :saving-edit="savingMessageEdit"
                  v-model:editing-message-text="editingMessageText"
                  v-model:editing-message-ooc="editingMessageOoc"
                  :reviewing="activeTurn?.status === 'awaiting_review'"
                  :enabled="!!sessionCard?.permission"
                  @cancel-edit="cancelMessageEdit"
                  @save-edit="saveMessageEdit"
                  @edit="beginMessageEdit"
                  @fork="askFork"
                  @switch-version="switchReplyVersion"
                  @action="frameAction"
                />
              </template>
              <template #pending>
                <template v-if="pendingVisible">
                  <LoreInjectionRecords
                    v-if="pendingInputLore.length"
                    :records="pendingInputLore"
                    :session-id="session.id"
                    :preview-chars="activeSettings.lore_preview_chars"
                    :show-title="activeSettings.lore_injection_title !== false"
                  />
                  <article
                    v-if="visiblePendingInput && !pendingInputInHistory"
                    class="message user"
                    data-message-id="__pending__"
                  >
                    <header class="message-meta">
                      <span class="avatar">你</span><strong>{{ session.persona }}</strong>
                      <small class="message-ref">待提交输入</small>
                    </header>
                    <div class="message-body">
                      <InlineMessageEditor
                        v-if="editingMessageId === '__pending__'"
                        v-model="editingMessageText"
                        v-model:ooc="editingMessageOoc"
                        :original="visiblePendingInput.raw"
                        :original-ooc="visiblePendingInput.ooc || ''"
                        :busy="savingMessageEdit"
                        @cancel="cancelMessageEdit"
                        @save="savePendingEdit"
                      />
                      <template v-else>
                        <StoryProse
                          v-if="visiblePendingInput.raw.trim()"
                          :text="visiblePendingInput.display || visiblePendingInput.raw"
                          :breaks="true"
                        />
                        <MessageOoc v-if="visiblePendingInput.ooc" :text="visiblePendingInput.ooc" />
                        <footer v-if="retryableTurn" class="message-foot">
                          <div class="message-actions">
                            <button
                              class="icon-action"
                              :disabled="busy || !!editingMessageId"
                              aria-label="编辑"
                              title="修改待提交输入并重试"
                              @click="beginPendingEdit"
                            >
                              <Icon name="pencil" :size="16" />
                            </button>
                          </div>
                        </footer>
                      </template>
                    </div>
                  </article>
                </template>
              </template>
              <template #draft="{ activities }">
                <article
                  v-if="pendingVisible && (draft || hasVisuals(activities))"
                  ref="draftArticle"
                  class="message assistant"
                >
                  <header class="message-meta">
                    <CharacterPortrait class="avatar" :src="storyPortrait" :name="name" size="message" />
                    <strong>{{ name }}</strong
                    ><span class="badge">{{ busy ? '本轮预览 · 未提交' : '未提交草稿' }}</span>
                  </header>
                  <div class="message-body">
                    <div class="draft">
                      <StoryDraft
                        :key="activeTurn?.id"
                        :segments="draft ? draftSegments : []"
                        :activities="activities"
                        @compose="input = appendVisualInput(input, $event)"
                      />
                      <span v-if="busy" class="cursor">▍</span>
                      <ExperimentalRecords :parts="latestAuxiliary(trace)" />
                    </div>
                  </div>
                </article>
              </template>
              <template #waiting>
                <div v-if="busy && !draft" class="thinking" role="status">正在处理当前回合…</div>
              </template>
            </StoryDialogue>
            <TurnReview
              v-if="activeTurn?.status === 'awaiting_review'"
              :changes="activeTurn.pending?.review_changes"
              @decide="review"
            />
          </div>
          <DialogueTools
            :key="session.id"
            :session="session"
            :scroller="chat"
            :active="storyView === 'dialogue' && !pageMode"
            :navigate="navigateMessage"
            :release-anchor="() => dialogue?.releaseAnchor()"
            @boundary="jumpBoundary"
          />
          <ConversationRail
            :key="session.id"
            :messages="session.messages"
            :reading-id="readingMessageId"
            :breakpoint-id="runtimeCacheBreakpoints ? cacheBreakpointId : null"
            @navigate="navigateMessage"
          />
          <section
            v-if="!busy && (latestReply || retryableTurn) && rewriteExpanded"
            class="regeneration-panel"
            aria-label="重新生成选项"
            @keydown.esc.prevent.stop="closeRewriteOptions"
          >
            <div class="retry-toolbar regenerate-bar">
              <PromptField :prefix="activeSettings.regenerate_prompt || ''" label="重新生成补充要求">
                <input
                  v-model="regenerationNote"
                  aria-label="重新生成补充要求"
                  :placeholder="
                    retryableTurn
                      ? '补充本次要求，例如：严格遵守变量输出格式'
                      : '补充要求；将重写上一条已提交回复'
                  "
                  :disabled="busy || !!editingMessageId"
                  @keydown.enter.prevent="regenerateReply"
                />
              </PromptField>
              <button :disabled="storyLocked" @click="regenerateReply">
                <Icon name="refresh" :size="16" />重新生成
              </button>
            </div>
            <label
              v-if="canReferenceReply"
              class="regenerate-options"
              title="将原回复全文提供给模型作为修改参考，仍从本轮生成前的状态和笔记开始。"
            >
              <input v-model="regenerationIncludeReply" type="checkbox" :disabled="storyLocked" />
              带上原 AI 回复作为重写参考
            </label>
          </section>
          <div
            ref="composer"
            v-show="storyView === 'dialogue'"
            class="composer"
            :class="{ tucked: composerTucked }"
          >
            <div class="composer-inner">
              <button
                v-if="!followLatest && !rewriteExpanded"
                class="jump-latest"
                aria-label="跳到最新"
                title="跳到最新"
                @click="scroll('latest')"
              >
                <Icon name="arrow-down" :size="18" />
              </button>
              <p v-if="pendingContinuation" class="composer-notice" role="status">
                {{
                  activeTurn?.status === 'awaiting_review'
                    ? '上一轮等待审核，接受并保存后会自动发送输入框中的新发言。'
                    : '正在继续上一轮，成功保存后会自动发送输入框中的新发言。'
                }}
              </p>
              <div v-else-if="retryableTurn" class="composer-notice retry-choice" role="status">
                <span>{{ retryStatus }}</span>
                <span class="retry-choice-actions">
                  <button
                    v-if="canOfferResume"
                    :class="{ quiet: suggestRestart }"
                    :disabled="storyLocked || variablePreferenceSaving || !!resumeBlocked"
                    :title="resumeBlocked || '保留已接收的正文和成功的工具结果，从中断处继续请求模型'"
                    @click="retryTurn(true)"
                  >
                    继续本轮
                  </button>
                  <button
                    :class="{ quiet: canOfferResume && !suggestRestart && !resumeBlocked }"
                    :disabled="storyLocked || variablePreferenceSaving"
                    title="放弃本次进度，用同一输入从本轮开始前的状态重新生成"
                    @click="retryTurn(false)"
                  >
                    重新开始本轮
                  </button>
                </span>
              </div>
              <div class="compose-box conversation-compose-frame">
                <ExpandableTextarea
                  v-model="input"
                  label="用户输入"
                  placeholder="说些什么，或描述你的行动…"
                  compact
                  expand-on-focus
                  :rows="2"
                  submit-on-enter
                  :send-shortcut="loadedSettings().shared.send_shortcut"
                  @submit="send()"
                  :disabled="busy"
                />
                <div v-if="oocOpen" ref="oocField" class="compose-ooc">
                  <ExpandableTextarea
                    v-model="ooc"
                    label="场外发言"
                    placeholder="以作者身份给出指令或提醒，例如调整走向、修正设定；不属于故事内容"
                    compact
                    :rows="1"
                    submit-on-enter
                    :send-shortcut="loadedSettings().shared.send_shortcut"
                    @submit="send()"
                    :disabled="busy"
                  />
                </div>
                <div class="compose-bottom">
                  <div class="compose-actions">
                    <button
                      ref="rewriteToggle"
                      v-if="latestReply || retryableTurn"
                      class="quiet regenerate-toggle"
                      :aria-expanded="rewriteExpanded"
                      :aria-label="rewriteExpanded ? '收起重新生成选项' : '重新生成'"
                      title="重新生成"
                      :disabled="!rewriteExpanded && (storyLocked || variablePreferenceSaving)"
                      @click="rewriteExpanded = !rewriteExpanded"
                    >
                      <Icon name="refresh" :size="16" /><span class="regenerate-label">重新生成</span></button
                    ><button
                      class="quiet ooc-toggle"
                      :class="{ pending: !oocOpen && !!ooc.trim() }"
                      :aria-pressed="oocOpen"
                      aria-label="场外发言"
                      :title="
                        !oocOpen && ooc.trim()
                          ? '场外发言已填写，发送时一并提交'
                          : '场外发言：以作者身份给出指令或提醒'
                      "
                      @click="toggleOoc"
                    >
                      <Icon name="feather" :size="16" /><span class="ooc-label">场外</span></button
                    ><ConversationModelControls
                      v-if="session?.channel_origin"
                      :profile="activeModel"
                      :providers="loadedSettings().shared.providers"
                      :channel="session.channel_origin"
                      :effort="quickEffort"
                      :disabled="
                        busy ||
                        modelSaving ||
                        variablePreferenceSaving ||
                        savingStorySettings ||
                        contextBusy ||
                        activeTurn?.status === 'awaiting_review'
                      "
                      @select="selectStoryModel"
                      @update:effort="setEffort"
                    />
                  </div>
                  <span class="turn-options"
                    ><label
                      :title="
                        session?.disabled_tools?.includes('patch_state')
                          ? '变量更新工具已停用，当前不会更新变量；重新启用工具后恢复此对话保存的选择。'
                          : '让模型按本轮剧情更新变量；无变化时不修改。勾选状态自动保存到当前对话，后续回合沿用；保存方式在对话设置中选择。'
                      "
                      ><input
                        v-model="updateVariables"
                        @change="saveUpdateVariables"
                        type="checkbox"
                        aria-label="本轮更新变量"
                        :disabled="
                          busy ||
                          modelSaving ||
                          variablePreferenceSaving ||
                          savingStorySettings ||
                          contextBusy ||
                          activeTurn?.status === 'awaiting_review' ||
                          session?.disabled_tools?.includes('patch_state')
                        "
                      />
                      更新变量<span v-if="variablePreferenceSaving" class="muted" role="status">
                        · 保存中…</span
                      ></label
                    ><label title="本轮允许修改设定：仅授权本轮修改对话内的角色设定与世界书；不会修改书架原卡"
                      ><input
                        v-model="allowEdit"
                        type="checkbox"
                        aria-label="本轮允许修改设定"
                        :disabled="busy || activeTurn?.status === 'awaiting_review'"
                      />
                      允许改设定</label
                    ></span
                  ><button
                    v-if="busy"
                    class="send stop"
                    @click="stop"
                    :title="
                      session.novel_enabled ? '停止剧情生成。资料调查可在「调查」页单独停止' : '停止生成'
                    "
                  >
                    <Icon name="stop" :size="15" />{{ session.novel_enabled ? '停止主生成' : '停止' }}</button
                  ><button
                    v-else
                    class="send conversation-compose-send"
                    :disabled="
                      modelSaving ||
                      variablePreferenceSaving ||
                      savingStorySettings ||
                      contextBusy ||
                      !channelModelsReady ||
                      !session?.channel_origin ||
                      (!input.trim() && !ooc.trim()) ||
                      activeTurn?.status === 'awaiting_review'
                    "
                    @click="send()"
                  >
                    <Icon name="arrow-up" :size="16" :stroke="1.9" />发送
                  </button>
                </div>
              </div>
              <p class="composer-meta" aria-label="游玩上下文用量">
                <ChatGPTUsage
                  :active="activeSubscription"
                  label="使用 SIWC"
                  :error="error || activeTurn?.error || undefined"
                />
                <span
                  :title="composerContextTitle"
                  :class="{ 'composer-stats-error': contextEstimateError && !storyRequestInput }"
                  >{{ composerContextLabel }}</span
                >
                <CacheRateStat :usage="cacheUsage" segmented />
              </p>
            </div>
          </div>
        </div>
        <div v-if="storyView === 'work'" class="work-view-footer">
          <span>{{
            busy
              ? '任务正在运行，工作记录会自动更新。'
              : activeTurn?.status === 'awaiting_review'
                ? '本轮更新等待审核。'
                : '工作记录已保存在当前对话中。'
          }}</span
          ><button v-if="busy" @click="stop">停止任务</button
          ><template v-if="activeTurn?.status === 'awaiting_review'"
            ><button @click="review(false)">拒绝更新</button
            ><button class="primary" @click="review(true)">接受更新</button></template
          ><button @click="storyView = 'dialogue'">返回对话</button>
        </div>
      </section>
    </main>
    <button
      v-if="rightDrawerOpen"
      class="right-sidebar-scrim"
      type="button"
      aria-label="关闭右侧栏"
      @click="closeRightSidebar"
    />
    <aside
      v-if="session && !pageMode"
      class="right-sidebar"
      :class="{
        collapsed: layout.rightCollapsed,
        'scene-active': inspectorTab === 'scene',
        'advisor-active': inspectorTab === 'advisor',
      }"
      :style="{ '--right-sidebar-width': layout.rightWidth + 'px' }"
      :inert="mobileSidebar && !layout.leftCollapsed"
      @keydown.esc="rightDrawerOpen && closeRightSidebar()"
    >
      <div
        v-if="!layout.rightCollapsed"
        class="right-sidebar-resizer"
        role="separator"
        aria-label="调整右侧栏宽度"
        aria-orientation="vertical"
        tabindex="0"
        @pointerdown="startRightResize"
        @keydown.left.prevent="resizeRightBy(20)"
        @keydown.right.prevent="resizeRightBy(-20)"
      ></div>
      <button
        v-if="rightOverlay && layout.rightCollapsed"
        ref="rightSidebarOpen"
        class="right-sidebar-open"
        title="展开右侧栏"
        aria-label="展开右侧栏"
        aria-expanded="false"
        aria-controls="inspector-panel"
        @click="toggleRightSidebar"
      >
        <Icon name="sidebar-right" :size="19" />
      </button>
      <nav v-else class="rail inspector-rail" aria-label="右侧栏">
        <div class="rail-sections" role="tablist" aria-label="当前对话">
          <button
            v-for="page in inspectorPages"
            :key="page.id"
            :id="`inspector-tab-${page.id}`"
            role="tab"
            class="rail-tab"
            :aria-selected="inspectorTab === page.id"
            :aria-expanded="inspectorTab === page.id && !layout.rightCollapsed"
            aria-controls="inspector-panel"
            :class="{ active: inspectorTab === page.id }"
            @click="openInspector(page.id)"
          >
            <Icon :name="page.icon" :size="20" /><span>{{ page.label }}</span>
          </button>
        </div>
        <div class="rail-bottom">
          <button
            ref="rightSidebarToggle"
            class="rail-button sidebar-collapse"
            :title="layout.rightCollapsed ? '展开右侧栏' : '折叠右侧栏'"
            :aria-label="layout.rightCollapsed ? '展开右侧栏' : '折叠右侧栏'"
            :aria-expanded="!layout.rightCollapsed"
            aria-controls="inspector-panel"
            @click="toggleRightSidebar"
          >
            <Icon name="sidebar-right" :size="19" />
          </button>
        </div>
      </nav>
      <div v-show="!layout.rightCollapsed" id="inspector-panel" class="inspector-panel">
        <AdvisorPanel
          v-if="advisorSeen === session.id || inspectorTab === 'advisor'"
          v-show="inspectorTab === 'advisor'"
          :key="session.id"
          :session-id="session.id"
          :story-revision="session.revision"
          :story-model="activeModel"
          :settings="loadedSettings()"
          :story-rounds="storyRounds"
          :input-option-blocker="inputOptionBlocker"
          @settings="
            settingsInitialPage = 'shared.advisor';
            settingsChannel = session.channel_origin ?? undefined;
            panel = 'settings';
          "
          :story-title="session.title"
          @preference-saved="advisorPreferenceSaved"
          @started="session.opening_editable = false"
          @use-input-option="useStoryInputOption"
          @title="applyAdvisorTitle"
        />
        <div v-if="mediaSeen === session.id" v-show="inspectorTab === 'media'" class="inspector-content">
          <MediaSettings
            :key="session.id"
            :session="session"
            :disabled="storyLocked || previewMessagesBusy"
            :active="inspectorTab === 'media' && !panel"
            @saved="applyFullSession"
            @settings="
              settingsInitialPage = 'story.media';
              panel = 'settings';
            "
          />
        </div>
        <div
          v-if="inspectorSeen === session.id"
          v-show="inspectorTab !== 'advisor' && inspectorTab !== 'media'"
          class="inspector-content"
        >
          <CacheBreakpointPanel
            v-if="inspectorTab === 'cache'"
            :session="session"
            :breakpoint-id="cacheBreakpointId"
            :request-state="cacheRequestState"
            :sent-label="sentCacheLabel"
            :retention="storyCacheRetention"
            :runtime="runtimeCacheBreakpoints"
            :disabled="storyLocked || cacheBreakpointBusy || switchingVersion"
            @save="saveCacheBreakpoint"
            @save-retention="saveCacheRetention"
            @locate="locateCacheBreakpoint"
            @settings="
              settingsChannel = session.channel_origin ?? undefined;
              settingsInitialPage = 'story.model';
              panel = 'settings';
            "
          />
          <NovelPanel
            v-if="inspectorTab === 'novel'"
            :key="session.id"
            :session-id="session.id"
            :providers="loadedSettings().shared.providers"
            :locked="storyLocked"
            @advisor="showInspector('advisor')"
            @changed="
              session.novel_enabled = $event.enabled;
              session.novel_active = $event.active;
            "
            @settings="
              settingsInitialPage = 'story.novel';
              settingsChannel = session.channel_origin ?? undefined;
              panel = 'settings';
            "
            @services="
              settingsInitialPage = 'shared.web';
              panel = 'settings';
            "
            @stopped="
              guarded(async () =>
                applyFullSession(await viewApi('/sessions/' + openStory().id + '?reader=true')),
              )
            "
          />
          <StoryTools
            v-if="inspectorTab === 'tools'"
            :key="session.id"
            :session="session"
            :disabled="storyLocked"
            :update-variables="updateVariables"
            :allow-content-edit="allowEdit"
            :unicode-story-enabled="settings?.shared.unicode_story_enabled ?? false"
            @navigate="followToolSource"
            @settings="
              settingsInitialPage = 'shared.misc';
              panel = 'settings';
            "
          />
          <MvuInspector
            v-show="inspectorTab === 'mvu'"
            :session="session"
            :panel="mvuPanel"
            :scripts-enabled="!!sessionCard?.permission"
            :permission-disabled="scriptPermissionDisabled"
            @action="frameAction"
            @enable-scripts="setSessionScriptPermission(true)"
          />
          <SceneInspector
            v-show="inspectorTab === 'scene'"
            :session="session"
            :locked="notesLocked"
            :lore-disabled="busy || activeTurn?.status === 'awaiting_review'"
            @edit-lore="editSessionLore"
          />
          <SessionOptions
            v-show="inspectorTab === 'options'"
            :key="session.id"
            :saving="savingStorySettings"
            :session="session"
            :notice="optionsNotice"
            :scripts-enabled="!!sessionCard?.permission"
            :permission-disabled="scriptPermissionDisabled"
            :preference-prompt="activeSettings.preference_prompt || ''"
            :inherited-policy="activeSettings.policy"
            :settings="loadedSettings()"
            @message-adapter="panel = 'message-adapter'"
            :export-disabled="storyLocked || previewMessagesBusy"
            :exporting="previewMessagesBusy"
            @export-request="exportNextMessages"
            @save="saveOptions"
            @script-permission="setSessionScriptPermission"
            @presets-saved="acceptSettings"
            @manage-presets="managePreferencePresets"
          />
        </div>
      </div>
    </aside>

    <Teleport to="body"
      ><section
        v-if="deleteBubble"
        class="delete-confirm-popover"
        :class="{ above: deleteBubble.above }"
        role="alertdialog"
        aria-labelledby="delete-confirm-title"
        :style="{
          left: deleteBubble.left + 'px',
          top: deleteBubble.top + 'px',
          '--arrow-left': deleteBubble.arrowLeft + 'px',
        }"
        @keydown.esc.prevent="closeDeleteBubble()"
      >
        <div class="popover-arrow"></div>
        <h3 id="delete-confirm-title">删除“{{ deleteBubble.title }}”？</h3>
        <p>
          {{
            deleteBubble.kind === 'editor'
              ? '聊天、草稿和撤销记录将删除。已保存的角色卡、用户角色和故事保留。'
              : deleteBubble.kind === 'worldbook'
                ? '书库中的这本世界书将删除，角色卡的默认项随之解除；已挂载它的对话保留各自的副本。'
                : '本对话的剧情、记忆、记录和独占的参考文件副本将永久删除。其他分支和原文件保留。'
          }}
        </p>
        <div>
          <button @click="closeDeleteBubble()">取消</button
          ><button
            class="danger"
            @click="
              deleteBubble.kind === 'editor'
                ? deleteCardConversation(deleteBubble.item)
                : deleteBubble.kind === 'worldbook'
                  ? deleteWorldbook(deleteBubble.item)
                  : deleteSession(deleteBubble.item)
            "
          >
            彻底删除
          </button>
        </div>
      </section></Teleport
    >
    <Teleport to="body">
      <div v-if="panel" class="modal-backdrop" :class="{ 'settings-backdrop': panel === 'settings' }">
        <AppModal
          :label="panel === 'settings' ? '设置' : '酒馆面板'"
          :class="{
            'context-management-modal': panel === 'context-management',
            'state-modal': panel === 'state',
            'share-modal': panel === 'share',
            // Sized by panel, not by loaded content, so the frame keeps its height
            // while the settings chunk is still loading.
            'settings-modal': panel === 'settings',
          }"
          :size="
            ['settings', 'context', 'state', 'message-adapter', 'share'].includes(panel)
              ? 'large'
              : ['delete-card', 'fork', 'warmup'].includes(panel)
                ? 'small'
                : 'medium'
          "
          @close="closePanel"
          ><AppNotification :message="error" />
          <StartupWarmup
            v-if="panel === 'warmup' && startupModels"
            :status="startupModels"
            :warmup="modelWarmup"
            @close="panel = ''"
            @settings="
              settingsInitialPage = 'shared.local';
              panel = 'settings';
            "
          />
          <SettingsPanel
            v-if="panel === 'settings'"
            ref="settingsPanel"
            :settings="settings"
            :initial-channel="settingsChannel || session?.channel_origin || undefined"
            :initial-page="settingsInitialPage"
            :warmup="modelWarmup"
            :effort-options="effortOptions"
            @updated="acceptSettings($event, true)"
            @imported="afterDataImport"
            @open-session="
              panel = '';
              openSession($event);
            "
            @close="panel = ''"
          />
          <DeleteCardConfirm
            v-else-if="panel === 'delete-card'"
            :name="deletingCard?.name"
            :busy="deletingCardBusy"
            @cancel="panel = ''"
            @confirm="deleteCard"
          />
          <ConversationMessageAdapter
            v-else-if="panel === 'message-adapter' && session"
            :key="session.id"
            :endpoint="`/sessions/${session.id}/message-adapter`"
            :kemini-enabled="session.kemini"
          />
          <ReadingLayoutPanel v-else-if="panel === 'layout'" v-model:layout="layout" />
          <StoryWindowPanel
            v-else-if="panel === 'context-management' && session"
            :session="session"
            :channel="(session.channel_origin && channelLabels[session.channel_origin]) || '渠道待确认'"
            :model="activeModel.model || '模型待配置'"
            :disabled="notesLocked"
          />
          <StoryStatePanel
            v-else-if="panel === 'state' && session"
            v-model:tab="stateTab"
            :session="session"
            :disabled="notesLocked"
          />
          <ForkSelectPanel
            v-else-if="panel === 'fork-select' && session"
            :points="forkPoints"
            :head="session.head"
            :name="name"
            @pick="askFork($event, true)"
            @cancel="panel = ''"
          />
          <ForkConfirmPanel
            v-else-if="panel === 'fork'"
            :name="name"
            :message="forkMessage"
            :from-picker="forkFromPicker"
            :creating="creatingFork"
            :active-investigators="activeNovelCount"
            @back="panel = 'fork-select'"
            @cancel="panel = ''"
            @confirm="createFork"
          />
          <ContextPreview
            v-else-if="panel === 'context'"
            :preview="preview"
            :groups="contextGroups"
            :budget-sources="budgetSourceSummary"
            :context-tokens="Number(activeModel?.context_tokens || 0)"
            :cache-rate="cacheRateLabel"
            :item-title="contextItemTitle"
            :rounds="messageRounds"
          />
          <ShareDialog
            v-else-if="panel === 'share' && session"
            :session="session"
            :name="name"
            :portrait-src="storyPortrait"
            :reading="readingStyle"
          />
          <AboutPanel v-else-if="panel === 'about'" />
        </AppModal>
      </div>
    </Teleport>
  </div>
</template>
