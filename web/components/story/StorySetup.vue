<script setup lang="ts">
import Icon from '../common/Icon.vue';
import { useTimedError } from '../../composables/useTimedError';
import { computed, onMounted, ref, watch } from 'vue';
import { api, rawApi } from '../../lib/api';
import { previewCardData } from '../../lib/cardPreview';
import { settingsQuery } from '../../lib/settingsApi';
import { applySettingsUpdate, latestSettings, type SettingsDocument } from '../../lib/settingsDocument';
import StoryProse from './StoryProse.vue';
import StoryLoading from './StoryLoading.vue';
import { openingProse } from '../../lib/storyText';
import CharacterPortrait from '../character/CharacterPortrait.vue';
import { cardPortraitUrl } from '../../lib/portraits';
import ChannelSwitch from '../common/ChannelSwitch.vue';
import { channelLabels, type Channel } from '../../lib/channels';
import type { CardDefaults, CardRecord, WorldbookSummary } from '../../lib/types';

const props = defineProps<{ card: CardRecord; settings?: SettingsDocument | null }>();
const emit = defineEmits<{
  started: [session: any];
  back: [];
  settings: [channel: Channel];
  cardChanged: [card: CardRecord];
  settingsUpdated: [settings: SettingsDocument];
}>();
const channel = ref<Channel>('standard');
const standaloneSettings = ref<SettingsDocument | null>(null);
const settings = computed(() => props.settings ?? standaloneSettings.value);
const personas = ref<any[]>([]),
  personaId = ref(''),
  personaName = ref('用户');
const greeting = ref(0),
  busy = ref(false),
  error = ref('');
// Step 2 sets the user and opening; step 3 picks library worldbooks to mount.
const step = ref<2 | 3>(2);
const worldbooks = ref<WorldbookSummary[]>([]),
  chosen = ref(new Set<string>()),
  defaults = ref<CardDefaults | null>(null);
// Kemini conversations are fixed at creation and exist only on the standard channel.
const kemini = ref(false);
const keminiAvailable = computed(() => !!settings.value?.shared?.kemini?.enabled);
watch([channel, keminiAvailable], ([value, available]) => {
  if (value !== 'standard' || !available) kemini.value = false;
});
const modelLabel = computed(() => {
  const scope = settings.value?.story;
  return scope?.[channel.value === 'chatgpt' ? 'official_model' : 'model']?.model || '待配置';
});
const data = computed(() => previewCardData(props.card.document));
// Session creation runs the card scripts and refuses without the shelf card's permission,
// so ask here instead of failing at the last step.
const scriptsBlocked = computed(
  () => props.card.report.interaction === 'needs_runtime_test' && !props.card.permission,
);
const permissionBusy = ref(false);
async function enableScripts() {
  permissionBusy.value = true;
  try {
    emit(
      'cardChanged',
      await api(
        `/cards/${props.card.id}/permission`,
        {
          enabled: true,
          expected_revision: props.card.revision,
        },
        'PUT',
      ),
    );
  } catch (e: any) {
    error.value = e.message;
  } finally {
    permissionBusy.value = false;
  }
}
const greetings = computed(() => [data.value.first_mes || '', ...(data.value.alternate_greetings || [])]);
const opening = computed(() =>
  greetings.value[greeting.value]
    .replace(
      /\{\{user\}\}/g,
      () => personas.value.find((p) => p.id === personaId.value)?.name || personaName.value,
    )
    .replace(/\{\{char\}\}/g, () => data.value.name),
);
function toggleWorldbook(id: string, on: boolean) {
  const next = new Set(chosen.value);
  if (on) next.add(id);
  else next.delete(id);
  chosen.value = next;
}
function moveGreeting(event: KeyboardEvent, index: number) {
  const next = (index + greetings.value.length) % greetings.value.length;
  greeting.value = next;
  (event.currentTarget as HTMLElement).parentElement
    ?.querySelectorAll<HTMLButtonElement>('button')
    [next]?.focus();
}
async function start() {
  if (busy.value) return;
  error.value = '';
  busy.value = true;
  try {
    const session = await api('/sessions', {
      card_id: props.card.id,
      greeting: greeting.value,
      persona: personaName.value,
      persona_id: personaId.value || null,
      channel_origin: channel.value,
      kemini: kemini.value,
      // Mount order follows the library list, as shown in step 3.
      worldbook_ids: worldbooks.value.filter((book) => chosen.value.has(book.id)).map((book) => book.id),
    });
    emit('started', session);
  } catch (e: any) {
    error.value = e.message;
    busy.value = false;
  }
}
const loading = ref(true);
async function loadDefaults() {
  loading.value = true;
  error.value = '';
  try {
    const base = props.settings;
    const query = base ? '&' + settingsQuery(base) : '';
    const [people, books, { settings: result, ...cardDefaults }] = await Promise.all([
      api('/personas'),
      api('/worldbooks'),
      rawApi(`/cards/${props.card.id}/defaults?setup=true${query}`),
    ]);
    personas.value = people;
    worldbooks.value = books;
    defaults.value = cardDefaults as CardDefaults;
    const current = latestSettings(props.settings, base ? applySettingsUpdate(base, result) : result);
    if (!props.settings) standaloneSettings.value = current;
    if (current !== props.settings) emit('settingsUpdated', current);
    channel.value = current.story.default_channel;
    // Card defaults only preselect; deleted targets were already dropped with them.
    personaId.value = defaults.value?.persona_id || '';
    chosen.value = new Set(defaults.value?.worldbook_ids);
  } catch (e: any) {
    error.value = e.message;
  } finally {
    loading.value = false;
  }
}
onMounted(loadDefaults);
useTimedError(error);
</script>

<template>
  <StoryLoading v-if="busy" creating :name="data.name" />
  <section v-else class="editor-page story-setup story-setup-config" :class="{ kemini }">
    <button class="quiet editor-back" @click="emit('back')">
      <Icon name="arrow-left" :size="16" />重新选择角色卡
    </button>
    <div class="story-setup-header">
      <div class="character-heading">
        <CharacterPortrait :src="cardPortraitUrl(card)" :name="data.name" size="detail" fit="contain" />
        <div>
          <h1>进入 {{ data.name }}</h1>
          <p class="muted">每次进入都会创建独立会话</p>
        </div>
      </div>
      <div class="story-steps">
        <button @click="emit('back')">1 · 选择角色卡</button
        ><button v-if="step === 3" @click="step = 2">2 · 用户与开场</button
        ><span v-else class="active">2 · 用户与开场</span
        ><span :class="{ active: step === 3 }">3 · 挂载世界书</span>
      </div>
    </div>
    <div v-if="scriptsBlocked" class="edit-notice">
      <span
        >此卡含角色脚本，启用脚本权限后才能进入故事。脚本在隔离环境中运行，权限保存在书架角色卡上，新建对话沿用。</span
      >
      <button :disabled="permissionBusy" @click="enableScripts">启用脚本权限</button>
    </div>
    <AppNotification :message="error" />
    <p v-if="loading" role="status">正在读取开局设置…</p>
    <button v-else-if="!defaults" @click="loadDefaults">重新读取开局设置</button>
    <div v-else class="story-setup-grid">
      <!-- Options scroll inside the pane; the footer keeps the step action in one place. -->
      <div class="story-setup-options">
        <div v-if="step === 3" class="story-setup-body">
          <section class="story-setup-section">
            <h3>挂载世界书</h3>
            <p class="muted">
              所选世界书的条目复制进本对话的角色卡世界书，与角色卡自带条目一起参与检索。之后修改书库不会影响这个对话；可在“场景
              → 编辑对话世界书 → 挂载世界书”中重新载入或卸载。
            </p>
            <p v-if="defaults?.worldbook_ids.length" class="muted">已按角色卡默认项预选。</p>
            <p v-if="!worldbooks.length" class="empty-small">
              世界书库为空，可直接进入故事，之后也能在对话中挂载。
            </p>
            <div v-else class="worldbook-choice-list">
              <label v-for="book in worldbooks" :key="book.id" class="check worldbook-choice">
                <input
                  type="checkbox"
                  :checked="chosen.has(book.id)"
                  :aria-label="`挂载世界书 ${book.name}`"
                  @change="toggleWorldbook(book.id, ($event.target as HTMLInputElement).checked)"
                /><span>{{ book.name }}</span
                ><small>{{ book.entries }} 条</small>
              </label>
            </div>
          </section>
        </div>
        <div v-else class="story-setup-body">
          <section class="story-setup-section">
            <h3>对话渠道</h3>
            <ChannelSwitch v-model="channel" label="对话渠道" />
            <p class="muted">创建后渠道固定，可在同一渠道内更换支持工具调用的模型。</p>
            <template v-if="keminiAvailable">
              <label class="check"
                ><input v-model="kemini" type="checkbox" :disabled="channel !== 'standard'" />Kemini
                实验对话</label
              >
              <p class="muted">
                仅此类对话应用 Kemini 式实验规则，头像以梅紫色描边区分。对话类型在创建时固定，且仅限普通 API
                渠道。
              </p>
            </template>
            <div class="story-channel-model">
              <span>当前模型</span><strong>{{ modelLabel }}</strong>
              <button class="quiet" @click="emit('settings', channel)">
                配置{{ channelLabels[channel] }}模型
              </button>
            </div>
          </section>
          <section class="story-setup-section story-persona">
            <label
              >用户角色<small
                v-if="defaults?.persona_id && personaId === defaults.persona_id"
                class="story-default-hint"
                >已按角色卡默认项预选</small
              ><select v-model="personaId">
                <option value="">临时身份</option>
                <option v-for="p in personas" :key="p.id" :value="p.id">{{ p.name }}</option>
              </select></label
            >
            <label v-if="!personaId">临时用户名称<input v-model="personaName" /></label>
            <p v-else class="persona-preview">{{ personas.find((p) => p.id === personaId)?.description }}</p>
          </section>
        </div>
        <div class="story-setup-footer">
          <template v-if="step === 3">
            <button class="quiet" @click="step = 2"><Icon name="arrow-left" :size="16" />上一步</button>
            <button
              class="primary"
              :disabled="busy || scriptsBlocked || (!personaId && !personaName.trim())"
              @click="start"
            >
              {{ busy ? '正在准备…' : '进入故事'
              }}<Icon v-if="!busy" name="arrow-right" :size="16" class="enter-icon" />
            </button>
          </template>
          <button v-else class="primary" :disabled="!personaId && !personaName.trim()" @click="step = 3">
            下一步：挂载世界书<Icon name="arrow-right" :size="16" class="enter-icon" />
          </button>
        </div>
      </div>
      <div class="story-opening">
        <div class="story-opening-head">
          <h3>开场预览</h3>
          <div class="greeting-tabs" role="tablist" aria-label="开场白">
            <button
              v-for="(_, i) in greetings"
              :key="i"
              role="tab"
              :aria-selected="greeting === i"
              :tabindex="greeting === i ? 0 : -1"
              :class="{ active: greeting === i }"
              @click="greeting = i"
              @keydown.right.prevent="moveGreeting($event, i + 1)"
              @keydown.left.prevent="moveGreeting($event, i - 1)"
            >
              开场 {{ i + 1 }}
            </button>
          </div>
        </div>
        <div class="story-opening-text" role="tabpanel" :aria-label="`开场 ${greeting + 1} 预览`">
          <StoryProse :text="openingProse(opening)" />
        </div>
      </div>
    </div>
  </section>
</template>
