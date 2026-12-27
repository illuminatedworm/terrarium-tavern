<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue';
import { useAdvisor } from '../../composables/useAdvisor';
import {
  advisorOffers,
  advisorRunning,
  toolLabels,
  type AdvisorPreference,
  type StoryInputOption,
} from '../../lib/advisor';
import { channelProviders } from '../../lib/channels';
import type { ModelProfile, SettingsDocument } from '../../lib/settingsDocument';
import { useModelCatalog } from '../../lib/modelCatalog';
import {
  conversationModelProfile,
  modelConnectionSummary,
  selectProfileProvider,
} from '../../lib/modelConnections';
import { positionPopover } from '../../lib/anchoredPopover';
import ModelSelect from '../settings/ModelSelect.vue';
import StoryProse from './AdvisorProse.vue';
import AdvisorIcon from './AdvisorIcon.vue';
import AdvisorPreview from './AdvisorPreview.vue';
import AdvisorQuestions from './AdvisorQuestions.vue';
import AdvisorToolRecord from './AdvisorToolRecord.vue';
import WebSources from '../common/WebSources.vue';
import { webActivityLabel, webSources } from '../../lib/webSearch';
import { handleComposerKeydown, sendShortcutHint } from '../../lib/composerShortcut';
import {
  contextTokens,
  contextUsageDetails,
  contextUsageLabel,
  failedUsageText,
} from '../../lib/contextUsage';

const props = defineProps<{
  sessionId: string;
  storyRevision: number;
  inputOptionBlocker: string;
  storyModel: Pick<ModelProfile, 'provider_id' | 'model'>;
  settings: SettingsDocument;
  /** Round of each story message, for the context preview. */
  storyRounds?: number[];
  storyTitle?: string;
}>();
const emit = defineEmits<{
  settings: [];
  preferenceSaved: [sid: string, before?: number | null, update?: AdvisorPreference];
  started: [];
  useInputOption: [option: StoryInputOption];
  title: [text: string];
}>();
const {
  state,
  error,
  loading,
  running,
  pending,
  streaming,
  events,
  notice,
  stats,
  statsError,
  imageOffer,
  imageAuthorization,
  shareImages,
  initialize,
  load,
  send,
  options,
  cancel,
  discard,
  clear,
  clearing,
} = useAdvisor(
  props.sessionId,
  (before, update) => emit('preferenceSaved', props.sessionId, before, update),
  () => emit('started'),
);
const draft = ref(''),
  showModel = ref(false),
  showContextOptions = ref(false),
  showPreview = ref(false),
  confirmClear = ref(false);
const clearTrigger = ref<HTMLButtonElement>(),
  clearPopover = ref<HTMLElement>(),
  clearCancel = ref<HTMLButtonElement>();
const clearPopoverId = useId();
const messages = ref<HTMLElement>(),
  input = ref<HTMLTextAreaElement>();
const previewTrigger = ref<HTMLButtonElement>();
async function closePreview() {
  showPreview.value = false;
  await nextTick();
  previewTrigger.value?.focus();
}
const providerId = ref(''),
  model = ref('');
const channel = computed(() => state.value?.effective.channel || 'standard');
const providers = computed(() => channelProviders(props.settings.shared.providers, channel.value));
const base = computed(() =>
  channel.value === 'chatgpt'
    ? props.settings.shared.advisor.official_model
    : props.settings.shared.advisor.model,
);
const activeRequest = computed(() => {
  const run = state.value?.run;
  return run && (advisorRunning(run) || run.resumable) ? run.request : null;
});
const activeSelection = computed(
  () =>
    activeRequest.value?.recipient ??
    (state.value?.effective.model_source === 'story'
      ? props.storyModel
      : state.value?.effective.model_selection),
);
const scopeLabel = computed(() => {
  const request = activeRequest.value;
  if (!request)
    return state.value?.options.model_source || state.value?.options.model_selection
      ? '本故事设置'
      : '全局默认';
  if (!request.recipient) return '旧咨询';
  return request.recipient.model_source === 'story' ? '提问时跟随剧情' : '提问时使用独立模型';
});
const activeModelLabel = computed(() => {
  const effective = state.value?.effective;
  if (!effective) return '正在读取模型…';
  const recipient = activeRequest.value?.recipient;
  if (activeRequest.value && !recipient) return '旧任务 · 续接时校验原模型';
  const selection = activeSelection.value;
  const providerName =
    recipient?.provider_name || providers.value.find((item) => item.id === selection?.provider_id)?.name;
  return [
    recipient
      ? pending.value
        ? '续接模型'
        : '本次模型'
      : effective.model_source === 'story'
        ? '跟随剧情'
        : '独立模型',
    providerName || (selection?.provider_id ? '原提供商不可用' : ''),
    selection?.model || '未配置',
  ]
    .filter(Boolean)
    .join(' · ');
});
const savedProfile = computed(() =>
  conversationModelProfile(
    base.value || props.settings.shared.advisor.model,
    state.value?.options.model_selection ||
      (base.value?.model ? null : state.value?.effective.model_selection),
    props.settings.shared.providers,
  ),
);
const profile = computed(() => ({
  ...selectProfileProvider(savedProfile.value, providerId.value, channel.value === 'chatgpt'),
  model: model.value,
}));
function chooseProvider(value: string) {
  const selected = selectProfileProvider(savedProfile.value, value, channel.value === 'chatgpt');
  providerId.value = selected.provider_id;
  model.value = selected.model;
}
const provider = computed(() => providers.value.find((p) => p.id === providerId.value));
const {
  catalog,
  error: catalogError,
  refresh: refreshModels,
} = useModelCatalog(
  () => profile.value,
  () => provider.value,
  undefined,
  () => showModel.value && !!provider.value,
);
const unavailable = computed(
  () =>
    !activeRequest.value &&
    (!activeSelection.value?.model ||
      !providers.value.some((p) => p.id === activeSelection.value?.provider_id)),
);
const tools = computed(() => events.value.filter((e) => ['tool_started', 'tool_finished'].includes(e.kind)));
const webActivities = computed(() => events.value.filter((e) => e.kind === 'web_activity'));
const failedUsage = computed(() =>
  events.value.filter((e) => e.kind === 'usage' && e.payload.status === 'failed'),
);
const liveSources = computed(() =>
  webSources(
    events.value.filter((e) => e.kind === 'web_sources').map((e) => ({ web_sources: e.payload.sources })),
  ),
);
const lastStats = computed(() =>
  running.value
    ? ([...events.value].reverse().find((e) => e.kind === 'context_stats')?.payload ?? stats.value)
    : stats.value,
);
const activeQuestion = computed(() =>
  state.value?.run && (advisorRunning(state.value.run) || pending.value) && !state.value.run.request.compact
    ? state.value.run.request.text
    : '',
);
watch(
  () => state.value?.effective,
  (value) => {
    if (value) {
      providerId.value = savedProfile.value.provider_id;
      model.value = savedProfile.value.model;
    }
  },
);
watch(
  [
    () => props.storyRevision,
    () => props.storyModel.provider_id,
    () => props.storyModel.model,
    () => props.settings.shared.advisor,
    () => props.settings.story.model,
    () => props.settings.story.official_model,
  ],
  () => {
    if (!running.value)
      void load(false).catch((e) => {
        error.value = String(e);
      });
  },
  { deep: true },
);
watch(
  () => [streaming.value, state.value?.exchanges.length],
  async () => {
    const follow =
      !messages.value ||
      messages.value.scrollHeight - messages.value.scrollTop - messages.value.clientHeight < 140;
    await nextTick();
    if (follow && messages.value) messages.value.scrollTop = messages.value.scrollHeight;
  },
);
onMounted(initialize);
const questionsId = useId();
const questionsTrigger = ref<HTMLButtonElement>();
const questionsPopover = ref<HTMLElement>();
const questionsDisabled = computed(() => loading.value || running.value || pending.value);
const webEnabled = computed(() => props.settings.shared.advisor.web.mode !== 'off');
let insertedQuestion = '';
watch(draft, (text) => {
  // Once the player edits the inserted line it belongs to their draft.
  if (insertedQuestion && text !== insertedQuestion && !text.startsWith(insertedQuestion + '\n'))
    insertedQuestion = '';
});
async function fillQuestion(question: string) {
  if (questionsDisabled.value) return;
  questionsPopover.value?.hidePopover();
  const notes = insertedQuestion ? draft.value.slice(insertedQuestion.length) : draft.value;
  const separator = !insertedQuestion && notes ? '\n' : '';
  insertedQuestion = question;
  draft.value = question + separator + notes;
  await nextTick();
  input.value?.focus();
  if (input.value) input.value.scrollTop = 0;
}
function positionQuestions() {
  const popup = questionsPopover.value;
  const trigger = questionsTrigger.value;
  if (!popup?.matches(':popover-open') || !trigger) return;
  const box = trigger.getBoundingClientRect();
  popup.style.maxHeight = `${Math.max(box.top, innerHeight - box.bottom) - 16}px`;
  positionPopover(popup, trigger, 'above');
}
function toggleQuestions() {
  if (!questionsPopover.value?.matches(':popover-open')) return;
  positionQuestions();
  questionsPopover.value.querySelector('button')?.focus({ preventScroll: true });
}
watch(questionsDisabled, (disabled) => {
  if (disabled) questionsPopover.value?.hidePopover();
});
async function submit() {
  if (!draft.value.trim() || pending.value || unavailable.value || loading.value) return;
  const text = draft.value;
  if (await send(text)) draft.value = '';
}
const clearDisabled = computed(() => running.value || loading.value || !state.value);
async function toggleClear() {
  if (confirmClear.value) return closeClear(true);
  if (clearDisabled.value || !clearPopover.value) return;
  clearPopover.value.showPopover();
  confirmClear.value = true;
  await nextTick();
  positionClear();
  clearCancel.value?.focus({ preventScroll: true });
}
function positionClear() {
  if (clearPopover.value?.matches(':popover-open') && clearTrigger.value)
    positionPopover(clearPopover.value, clearTrigger.value);
}
function closeClear(restoreFocus = false) {
  clearPopover.value?.hidePopover();
  confirmClear.value = false;
  if (restoreFocus) clearTrigger.value?.focus({ preventScroll: true });
}
function syncClear() {
  confirmClear.value = clearPopover.value?.matches(':popover-open') || false;
}
watch(clearDisabled, (disabled) => {
  if (disabled && !clearing.value) closeClear();
});
window.addEventListener('resize', positionClear);
window.addEventListener('scroll', positionClear, true);
window.addEventListener('resize', positionQuestions);
async function clearConversation() {
  if (await clear()) {
    draft.value = '';
    closeClear();
    showPreview.value = false;
    await nextTick();
    input.value?.focus();
  }
}
function keydown(event: KeyboardEvent) {
  if (handleComposerKeydown(event, props.settings.shared.send_shortcut)) {
    void submit();
  }
}
async function selectModel() {
  if (!providerId.value || !model.value.trim()) return;
  await options({
    model_source: 'independent',
    model_selection: { provider_id: providerId.value, model: model.value.trim() },
  });
  if (!error.value) showModel.value = false;
}
onBeforeUnmount(() => {
  window.removeEventListener('resize', positionClear);
  window.removeEventListener('scroll', positionClear, true);
  window.removeEventListener('resize', positionQuestions);
});
const offers = computed(
  () => new Map((state.value?.exchanges || []).map((e) => [e.seq, advisorOffers(e.offer_trace)])),
);
</script>

<template>
  <section class="advisor-panel" aria-label="参谋 agent 聊天">
    <header class="advisor-heading">
      <h2>
        <span class="advisor-mark" aria-hidden="true"><AdvisorIcon name="compass" /></span>参谋
      </h2>
      <div class="advisor-heading-actions">
        <button
          ref="clearTrigger"
          :disabled="clearDisabled"
          aria-haspopup="dialog"
          :aria-expanded="confirmClear"
          :aria-controls="clearPopoverId"
          @click="toggleClear"
        >
          清空对话
        </button>
      </div>
    </header>
    <div
      :id="clearPopoverId"
      ref="clearPopover"
      popover="auto"
      class="advisor-clear-confirm"
      role="dialog"
      aria-label="清空参谋 agent 对话"
      @toggle="syncClear"
      @keydown.esc.prevent.stop="closeClear(true)"
      @click.stop
    >
      <strong>清空参谋 agent 对话？</strong>
      <p>清空聊天、摘要和未完成进度，无法撤销。模型设置与已保存的本轮偏好会保留。</p>
      <div class="advisor-clear-actions">
        <button ref="clearCancel" :disabled="clearing" @click="closeClear(true)">取消</button>
        <button class="danger" :disabled="running || clearing" @click="clearConversation">
          {{ clearing ? '正在清空…' : '确认清空' }}
        </button>
      </div>
    </div>
    <div class="advisor-connection">
      <button
        class="advisor-model-trigger"
        :title="activeModelLabel"
        :aria-expanded="showModel"
        :disabled="running || pending"
        @click="
          showModel = !showModel;
          showContextOptions = false;
        "
      >
        <span>{{ activeModelLabel }}</span
        ><AdvisorIcon name="chevron" :class="{ rotated: showModel }" />
      </button>
      <button
        class="advisor-settings-button"
        aria-label="参谋 agent 设置"
        title="参谋 agent 设置"
        @click="emit('settings')"
      >
        <AdvisorIcon name="settings" />
      </button>
    </div>
    <div v-if="showModel" class="advisor-controls">
      <label
        >独立模型提供商<select
          :value="providerId"
          aria-label="参谋 agent 提供商"
          @change="chooseProvider(($event.target as HTMLSelectElement).value)"
        >
          <option value="" disabled>选择提供商</option>
          <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.name }}</option>
        </select></label
      >
      <label
        >模型<ModelSelect
          v-model="model"
          :models="catalog?.models || []"
          :details="catalog?.model_details"
          :error="catalogError.message"
          :refresh="refreshModels"
          :connection="modelConnectionSummary(profile, provider)"
          label="参谋 agent 模型"
          :disabled="!provider"
      /></label>
      <div class="advisor-control-actions">
        <button @click="options({ model_source: 'story' })">跟随剧情</button>
        <button @click="options({ model_source: null, model_selection: null })">用全局默认</button
        ><button class="primary" :disabled="!provider || !model.trim()" @click="selectModel">
          使用此独立模型
        </button>
      </div>
    </div>
    <div class="advisor-context-bar">
      <small class="muted">{{ scopeLabel }}</small>
      <div class="advisor-context-actions">
        <button
          :disabled="running || pending"
          :aria-expanded="showContextOptions"
          @click="
            showContextOptions = !showContextOptions;
            showModel = false;
          "
        >
          整理<AdvisorIcon name="chevron" :class="{ rotated: showContextOptions }" />
        </button>
        <button ref="previewTrigger" @click="showPreview = true">
          查看上下文<AdvisorIcon name="chevron" />
        </button>
      </div>
    </div>
    <div v-if="showContextOptions" class="advisor-controls">
      <label v-if="channel === 'chatgpt'"
        >咨询上下文方式<select
          :value="state?.effective.context_strategy"
          @change="options({ context_strategy: ($event.target as HTMLSelectElement).value })"
        >
          <option value="local">本地咨询摘要</option>
          <option value="openai_compact">云端 compact</option>
        </select></label
      >
      <button
        :disabled="!state?.exchanges.length || running || pending"
        @click="
          send('', false, true);
          showContextOptions = false;
        "
      >
        立即整理旧咨询
      </button>
    </div>
    <div ref="messages" class="advisor-messages" tabindex="0" aria-label="参谋 agent 聊天记录">
      <p v-if="loading" class="advisor-status" role="status">正在读取咨询…</p>
      <div v-else-if="!state?.exchanges.length && !activeQuestion" class="advisor-empty">
        <AdvisorIcon name="compass" />
        <h3>故事之外，也可以聊聊。</h3>
        <p>选个问题填入草稿，或直接说说你的想法。</p>
        <AdvisorQuestions :web-enabled="webEnabled" :disabled="questionsDisabled" @select="fillQuestion" />
      </div>
      <template v-for="exchange in state?.exchanges" :key="exchange.seq">
        <div class="advisor-user-message">{{ exchange.user_text }}</div>
        <article class="advisor-answer">
          <AdvisorIcon name="compass" class="advisor-avatar" />
          <div class="advisor-answer-content">
            <span class="advisor-speaker"
              >参谋 agent ·
              {{ exchange.story_position ? `截至 H${exchange.story_position}` : '剧情开始前' }}</span
            >
            <div class="advisor-answer-bubble"><StoryProse :text="exchange.response" /></div>
            <div
              v-if="offers.get(exchange.seq)?.inputs.length"
              class="advisor-offers"
              role="group"
              :aria-label="toolLabels.offer_inputs"
            >
              <span>{{ toolLabels.offer_inputs }} · {{ inputOptionBlocker || '点击填入' }}</span>
              <button
                v-for="(option, i) in offers.get(exchange.seq)!.inputs"
                :key="i"
                class="advisor-input-option"
                :disabled="!!inputOptionBlocker"
                @click="emit('useInputOption', option)"
              >
                <span v-if="option.text">{{ option.text }}</span>
                <span v-if="option.ooc" class="advisor-option-ooc"><small>场外</small>{{ option.ooc }}</span>
              </button>
            </div>
            <div
              v-if="offers.get(exchange.seq)?.titles.length"
              class="advisor-offers"
              role="group"
              aria-label="候选标题"
            >
              <span>点击设为对话标题</span>
              <button
                v-for="(text, i) in offers.get(exchange.seq)!.titles"
                :key="i"
                :disabled="text === storyTitle"
                @click="emit('title', text)"
              >
                {{ text }}<small v-if="text === storyTitle">当前标题</small>
              </button>
            </div>
            <WebSources :sources="webSources(exchange.web)" />
            <details v-if="exchange.web.some((m) => m.web_activity?.length)" class="advisor-tool-record">
              <summary>联网服务记录</summary>
              <p v-for="(item, i) in exchange.web.flatMap((m) => m.web_activity || [])" :key="i">
                {{ webActivityLabel(item) }}
              </p>
            </details>
            <p v-if="exchange.stale" class="advisor-stale">此讨论依据的剧情已变更</p>
            <AdvisorToolRecord
              v-if="exchange.tool_count"
              :session-id="sessionId"
              :seq="exchange.seq"
              :count="exchange.tool_count"
            />
          </div>
        </article>
      </template>
      <template v-if="activeQuestion"
        ><div class="advisor-user-message">{{ activeQuestion }}</div>
        <article class="advisor-answer">
          <AdvisorIcon name="compass" class="advisor-avatar" />
          <div class="advisor-answer-content">
            <span class="advisor-speaker">参谋 agent</span>
            <div class="advisor-answer-bubble">
              <StoryProse v-if="streaming" :text="streaming" />
              <p v-else class="advisor-thinking" role="status">
                {{ running ? '正在思考…' : '本次咨询尚未完成' }}
              </p>
            </div>
            <WebSources :sources="liveSources" />
          </div></article
      ></template>
      <details v-if="tools.length && (running || pending)" class="advisor-live-tools">
        <summary>
          正在查阅与处理 · {{ tools.filter((e) => e.kind === 'tool_finished').length }} 项完成
        </summary>
        <p v-for="event in tools" :key="event.seq">
          {{ toolLabels[event.payload.tool] || event.payload.tool }} ·
          {{ event.kind === 'tool_started' ? '开始' : event.payload.result?.error ? '失败' : '完成' }}
        </p>
      </details>
      <details v-if="webActivities.length && (running || pending)" class="advisor-live-tools" open>
        <summary>联网服务</summary>
        <p v-for="event in webActivities" :key="event.seq">{{ webActivityLabel(event.payload) }}</p>
      </details>
    </div>
    <div class="advisor-compose-area">
      <p v-if="notice" class="advisor-notice" role="status">{{ notice }}</p>
      <p v-if="activeRequest && 'legacy_recent_exchanges' in activeRequest" class="advisor-notice">
        {{
          activeRequest.legacy_recent_exchanges == null
            ? '旧咨询的原剧情范围无法核实，续接时不自动带入剧情。'
            : activeRequest.legacy_recent_exchanges === 0
              ? '本次沿用旧咨询设置，不自动带入近期剧情。'
              : `本次沿用旧咨询范围，自动带入最近 ${activeRequest.legacy_recent_exchanges} 轮剧情。`
        }}
      </p>
      <p v-for="event in failedUsage" :key="event.seq" class="advisor-notice">
        {{ failedUsageText(event.payload.usage) }}
      </p>
      <div v-if="error || state?.run?.error" class="advisor-error" role="alert">
        {{ error || state?.run?.error }}
        <div v-if="pending">
          <button @click="send('', true)">继续咨询</button><button @click="discard">丢弃未完成进度</button>
        </div>
      </div>
      <p v-if="unavailable" class="advisor-setup">
        请配置当前使用的模型，或在上方选择独立模型。<button @click="emit('settings')">前往设置</button>
      </p>
      <label v-if="imageOffer && !running && !pending" class="advisor-image-share">
        <input
          type="checkbox"
          :checked="!!imageAuthorization"
          @change="shareImages(($event.target as HTMLInputElement).checked)"
        />
        本次将 {{ imageOffer.count }} 张剧情原图发送给 {{ imageOffer.recipient }}
      </label>
      <div class="advisor-compose-tools">
        <span title="只有明确要求保存的本轮偏好会影响正文">讨论不会推进故事</span>
        <button
          ref="questionsTrigger"
          type="button"
          :popovertarget="questionsId"
          aria-haspopup="dialog"
          :disabled="questionsDisabled"
        >
          快捷提问<AdvisorIcon name="chevron" />
        </button>
        <div
          :id="questionsId"
          ref="questionsPopover"
          popover="auto"
          class="advisor-question-popover"
          role="dialog"
          aria-label="快捷提问"
          @toggle="toggleQuestions"
          @keydown.esc.stop
        >
          <AdvisorQuestions :web-enabled="webEnabled" :disabled="questionsDisabled" @select="fillQuestion" />
        </div>
      </div>
      <div class="advisor-composer">
        <textarea
          ref="input"
          v-model="draft"
          rows="2"
          aria-label="咨询参谋 agent"
          placeholder="聊聊剧情、查资料，或讨论下一步…"
          :disabled="running || pending"
          @keydown="keydown"
        /><button
          v-if="running"
          class="advisor-send"
          aria-label="停止参谋 agent"
          title="停止"
          :disabled="clearing"
          @click="cancel().catch((e) => (error = String(e)))"
        >
          <AdvisorIcon name="stop" /></button
        ><button
          v-else
          class="advisor-send"
          aria-label="发送咨询"
          :disabled="!draft.trim() || pending || unavailable || loading"
          @click="submit"
        >
          <AdvisorIcon name="send" />
        </button>
      </div>
      <div class="advisor-compose-hint">
        <span>{{ sendShortcutHint(settings.shared.send_shortcut) }}</span>
        <span class="advisor-token-note" :title="statsError || contextUsageDetails(lastStats)"
          >{{ contextTokens(lastStats)?.toLocaleString() ?? '—' }} tokens · {{ contextUsageLabel(lastStats)
          }}{{ running ? ' · 咨询中，显示此前快照' : '' }}</span
        >
      </div>
    </div>
    <AdvisorPreview
      v-if="showPreview"
      :session-id="sessionId"
      :story-rounds="storyRounds"
      :image-authorization="imageAuthorization"
      @close="closePreview"
    />
  </section>
</template>

<style src="./AdvisorPanel.css"></style>
