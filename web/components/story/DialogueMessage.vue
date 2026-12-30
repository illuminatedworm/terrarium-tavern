<script setup lang="ts">
import StoryMessage from './StoryMessage.vue';
import CharacterPortrait from '../character/CharacterPortrait.vue';
import InlineMessageEditor from './InlineMessageEditor.vue';
import MessageOoc from './MessageOoc.vue';
import MediaOutputs from './MediaOutputs.vue';
import Icon from '../common/Icon.vue';
import { computed, onBeforeUnmount, ref } from 'vue';
import { copyableText } from '../../lib/storyPresentation';
import { notify } from '../../lib/notifications';
const props = defineProps<{
  message: any;
  interval?: string;
  session: any;
  name: string;
  portraitSrc?: string;
  regeneratingId?: string | null;
  busy: boolean;
  switchingVersion: boolean;
  editable: boolean;
  editingMessageId: string;
  savingEdit: boolean;
  reviewing: boolean;
  enabled: boolean;
  hasVisuals?: boolean;
  runtimeCacheBreakpoints: boolean;
  cacheEligible: boolean;
  cacheBreakpointId: string | null;
  cacheBreakpointBusy: boolean;
  /** The inspector's MVU page, where split-out status panels render, is not on screen. */
  panelHidden: boolean;
}>();
// The whole message was split into the inspector's status panel; without a pointer
// the bubble would read as empty while the inspector is collapsed (always, on phones).
const panelElsewhere = computed(() => {
  const presentation = props.message.presentation;
  return (
    props.panelHidden &&
    !!presentation?.panel.length &&
    !presentation.body.some((part: any) => part.format === 'html' || part.text.trim())
  );
});
const sentAt = computed(() => {
  const value = props.message.created;
  if (typeof value !== 'number' || !Number.isFinite(value)) return null;
  const date = new Date(value * 1000);
  return Number.isNaN(date.getTime()) ? null : date;
});
const copyText = computed(() => copyableText(props.message, props.session));
const copied = ref(false);
let copiedTimer: ReturnType<typeof setTimeout> | undefined;
async function copyMessage() {
  try {
    await navigator.clipboard.writeText(copyText.value);
  } catch (error) {
    notify('复制失败：' + (error instanceof Error ? error.message : String(error)));
    return;
  }
  copied.value = true;
  clearTimeout(copiedTimer);
  copiedTimer = setTimeout(() => (copied.value = false), 1500);
}
onBeforeUnmount(() => clearTimeout(copiedTimer));
const editingMessageText = defineModel<string>('editingMessageText', { required: true });
const editingMessageOoc = defineModel<string>('editingMessageOoc', { required: true });
const emit = defineEmits<{
  cancelEdit: [];
  toggleCacheBreakpoint: [];
  setCacheBreakpoint: [messageId: string];
  saveEdit: [message: any];
  edit: [message: any];
  fork: [message: any];
  switchVersion: [message: any, direction: number];
  showPanel: [];
  action: [
    method: string,
    args: any,
    resolve: (value: any) => void,
    reject: (error: any) => void,
    onStream: (chunk: string) => void,
  ];
}>();
function forwardAction(
  method: string,
  args: any,
  resolve: (value: any) => void,
  reject: (error: any) => void,
  onStream: (chunk: string) => void,
) {
  emit('action', method, args, resolve, reject, onStream);
}
</script>

<template>
  <article
    :data-message-id="message.id"
    class="message"
    :class="[
      message.role,
      {
        regenerating: message.id === regeneratingId,
      },
    ]"
    :aria-busy="message.id === regeneratingId"
  >
    <button
      v-if="runtimeCacheBreakpoints && cacheEligible"
      class="cache-breakpoint-dot"
      :class="{ manual: !session.cache_breakpoint_auto, planned: cacheBreakpointId === message.id }"
      :disabled="busy || cacheBreakpointBusy || reviewing || switchingVersion || !!editingMessageId"
      title="将缓存断点固定在此回复末尾"
      aria-label="将缓存断点固定在此回复末尾"
      @click="emit('setCacheBreakpoint', message.id)"
    />
    <header class="message-meta">
      <span v-if="message.role === 'user'" class="avatar">你</span>
      <CharacterPortrait v-else class="avatar" :src="portraitSrc" :name="name" size="message" />
      <strong>{{ message.role === 'user' ? session.persona : name }}</strong>
      <small v-if="message.ref" class="message-ref" title="当前分支消息编号">{{ message.ref }}</small>
      <small
        v-if="runtimeCacheBreakpoints && cacheBreakpointId === message.id"
        class="cache-breakpoint-status"
        >{{ session.cache_breakpoint_auto ? '缓存自动跟进' : '缓存位置已固定' }}</small
      >
    </header>
    <div class="message-body">
      <InlineMessageEditor
        v-if="editingMessageId === message.id"
        v-model="editingMessageText"
        :ooc="message.role === 'user' ? editingMessageOoc : undefined"
        :original="message.raw"
        :original-ooc="message.ooc || ''"
        :busy="savingEdit"
        :opening="message.role === 'assistant' && !message.parent"
        @update:ooc="editingMessageOoc = $event ?? ''"
        @cancel="emit('cancelEdit')"
        @save="emit('saveEdit', message)"
      />
      <template v-else>
        <StoryMessage
          v-if="message.role !== 'user' || message.raw.trim()"
          find-in-dialogue
          :message="message"
          :session="session"
          :enabled="enabled"
          :has-visuals="hasVisuals"
          @action="forwardAction"
        />
        <MessageOoc v-if="message.ooc" :text="message.ooc" />
        <MediaOutputs
          v-if="message.role === 'assistant'"
          :key="session.id + ':' + message.id"
          :message-id="message.id"
        />
      </template>
      <button
        v-if="panelElsewhere && editingMessageId !== message.id"
        class="panel-elsewhere"
        @click="emit('showPanel')"
      >
        <Icon name="braces" :size="15" />在右栏查看状态面板
      </button>
      <details v-if="message.retrieval_query" class="retrieval-clue">
        <summary>检索线索</summary>
        <p>{{ message.retrieval_query }}</p>
      </details>
      <footer v-if="editingMessageId !== message.id || sentAt" class="message-foot">
        <div v-if="editingMessageId !== message.id" class="message-actions">
          <template
            v-if="
              message.role === 'assistant' &&
              message.id === session.head &&
              !session.sealed_at &&
              !session.snapshot.story?.ending?.draft &&
              !session.snapshot.story?.ending?.question
            "
          >
            <button
              class="icon-action"
              :disabled="
                busy || switchingVersion || !!editingMessageId || reviewing || !message.version_index
              "
              aria-label="上一个版本"
              title="本轮上一个版本（含用户输入与状态）"
              @click="emit('switchVersion', message, -1)"
            >
              <Icon name="chevron-left" :size="16" />
            </button>
            <span class="version-count" aria-live="polite"
              >{{ (message.version_index ?? 0) + 1 }} / {{ message.versions?.length || 1 }}</span
            >
            <button
              class="icon-action"
              :disabled="
                busy ||
                switchingVersion ||
                !!editingMessageId ||
                reviewing ||
                (message.version_index ?? 0) >= (message.versions?.length || 1) - 1
              "
              aria-label="下一个版本"
              title="本轮下一个版本（含用户输入与状态）"
              @click="emit('switchVersion', message, 1)"
            >
              <Icon name="chevron-right" :size="16" />
            </button>
            <span class="action-divider" aria-hidden="true"></span>
          </template>
          <button
            class="icon-action"
            :disabled="!copyText"
            :aria-label="copied ? '已复制' : '复制正文'"
            :title="copyText ? '复制正文原文（含 Markdown 标记）' : '此消息全部为卡片界面，无可复制的正文'"
            @click="copyMessage"
          >
            <Icon :name="copied ? 'check' : 'copy'" :size="16" />
          </button>
          <button
            v-if="editable"
            class="icon-action"
            :disabled="busy || switchingVersion || !!editingMessageId || reviewing"
            aria-label="编辑"
            :title="message.role === 'assistant' ? '修改开场白' : '修改本轮用户输入并重试'"
            @click="emit('edit', message)"
          >
            <Icon name="pencil" :size="16" />
          </button>
          <button
            v-if="message.role === 'assistant'"
            class="icon-action"
            :disabled="busy || !!editingMessageId || reviewing"
            aria-label="分支"
            title="继承此处进度，新建对话"
            @click="emit('fork', message)"
          >
            <Icon name="branch" :size="16" />
          </button>
          <button
            v-if="cacheEligible && runtimeCacheBreakpoints"
            class="icon-action cache-set-action"
            :class="{ active: !session.cache_breakpoint_auto && cacheBreakpointId === message.id }"
            :disabled="busy || cacheBreakpointBusy || !!editingMessageId || reviewing || switchingVersion"
            :aria-label="
              cacheBreakpointId === message.id && !session.cache_breakpoint_auto
                ? '缓存断点已固定在此回复末尾'
                : '将缓存断点固定在此回复末尾'
            "
            :title="
              cacheBreakpointId === message.id && !session.cache_breakpoint_auto
                ? '缓存断点已固定在此回复末尾'
                : '将缓存断点固定在此回复末尾'
            "
            @click="emit('setCacheBreakpoint', message.id)"
          >
            <Icon name="flag" :size="16" />
          </button>
        </div>
        <div v-if="sentAt" class="message-time">
          <span
            v-if="interval"
            class="message-interval"
            title="距上一条消息"
            :aria-label="`距上一条消息 ${interval}`"
            >{{ interval }}</span
          >
          <time :datetime="sentAt.toISOString()" :title="sentAt.toLocaleString()">{{
            sentAt.toLocaleTimeString('zh-CN', {
              hour12: false,
              hour: '2-digit',
              minute: '2-digit',
              second: '2-digit',
            })
          }}</time>
        </div>
      </footer>
    </div>
  </article>
</template>
