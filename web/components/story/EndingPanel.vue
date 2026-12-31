<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { saveDownload } from '../../lib/download';
import { notify } from '../../lib/notifications';
import type { StoryEnding } from '../../lib/types';
import Icon from '../common/Icon.vue';

const props = defineProps<{
  ending?: StoryEnding;
  title: string;
  rounds: number;
  started: number;
  sealed?: number | null;
  disabled: boolean;
  limits: { max_steps: number; max_duration_seconds: number };
}>();
const emit = defineEmits<{
  change: [action: string, wishes: string, extended: boolean];
  write: [message: string];
  close: [];
}>();
const wishes = ref(props.ending?.active ? props.ending.wishes : '');
const extended = ref(!!props.ending?.extended);
const draft = computed(() => props.ending?.draft);
const dirty = computed(
  () => wishes.value.trim() !== (props.ending?.wishes || '') || extended.value !== !!props.ending?.extended,
);
const note = ref('');
const confirm = ref('');
// A same-node refresh can change the agreement or manuscript. Keep unsent
// edits, but never carry a confirmation over to the refreshed manuscript.
watch(
  () => props.ending,
  (current, previous) => {
    confirm.value = '';
    if (wishes.value.trim() === previous?.wishes || wishes.value.trim() === current?.wishes)
      wishes.value = current?.active ? current.wishes : '';
    if (extended.value === !!previous?.extended) extended.value = !!current?.extended;
  },
);
const includeHistory = ref(true);
const includeFarewell = ref(true);
const includeDates = ref(true);
const saving = ref(false);
const date = (time: number) => new Date(time * 1000).toLocaleDateString('zh-CN');
const details = computed(
  () =>
    [date(props.started), props.sealed ? date(props.sealed) : '至今'].join(' — ') +
    '　·　' +
    props.rounds +
    ' 轮',
);
const actions: Record<string, string> = {
  leave: '退出尾声会放弃筹备笔记和草稿。已发生的剧情和场外交流仍会保留。',
  return: '放弃当前草稿与待答问题，回到尾声继续游玩？',
  seal: '将永久封存你刚刚读到的这一稿。此对话不能再发言、修改或重新生成。以后仍可从游玩节点创建分支。',
};
const buttons: Record<string, string> = { leave: '继续旅程', return: '返回故事', seal: '让故事落幕' };
function change(action: string) {
  emit('change', action, wishes.value, extended.value);
}
function limit(factor: number) {
  return (
    Math.min(100, Math.floor(props.limits.max_steps * factor)) +
    ' 次调用、' +
    Math.min(7200, Math.floor(props.limits.max_duration_seconds * factor)) +
    ' 秒'
  );
}
async function download() {
  if (!draft.value || !props.sealed || saving.value) return;
  saving.value = true;
  try {
    const page = document.implementation.createHTMLDocument(props.title);
    page.documentElement.lang = 'zh-CN';
    const meta = page.createElement('meta');
    meta.setAttribute('charset', 'utf-8');
    const style = page.createElement('style');
    style.textContent =
      'body{margin:8vh auto;padding:0 6vw;max-width:38em;font:18px/2 Georgia,"Songti SC",serif;color:#332d26;background:#faf7f0;overflow-wrap:anywhere}p{white-space:pre-wrap;margin:2em 0}h2{border-top:1px solid #c6bdac;padding-top:1.4em}small{color:#766959}';
    page.head.prepend(meta, style);
    function add(tag: string, text: string) {
      const el = page.createElement(tag);
      el.textContent = text;
      page.body.append(el);
    }
    add('h1', props.title);
    if (includeDates.value) add('small', details.value);
    if (includeHistory.value) {
      add('h2', '故事历程');
      add('p', draft.value.history);
    }
    draft.value.chapters.forEach((c) => add('p', c));
    if (includeFarewell.value && draft.value.farewell) {
      add('h2', '写在最后');
      add('p', draft.value.farewell);
    }
    const file = new Blob(['<!doctype html>', page.documentElement.outerHTML], { type: 'text/html' });
    await saveDownload(file, props.title.replace(/[\\/:*?"<>|]/g, '_') + '-结局.html');
  } catch (e) {
    notify(e instanceof Error ? e.message : '导出失败');
  } finally {
    saving.value = false;
  }
}
</script>
<template>
  <section class="ending" :class="{ manuscript: !!draft, 'ending-locked': !ending?.active && rounds < 10 }">
    <header>
      <div class="kicker">
        <Icon :name="sealed ? 'book' : 'feather'" :size="16" />
        {{
          sealed
            ? '已完结'
            : ending?.question
              ? '等待商议'
              : draft
                ? '结局草稿'
                : ending?.active
                  ? '尾声'
                  : '走向结局'
        }}
      </div>
      <h2>{{ title }}</h2>
      <p class="dates">{{ details }}</p>
    </header>

    <template v-if="!ending?.active">
      <p v-if="rounds < 10" class="intro">
        再玩 {{ 10 - rounds }} 轮，就满 10 轮了。到时可以和剧情模型一起准备结局。
      </p>
      <p v-else class="intro">
        进入尾声不会立即调用模型。你可以去见想见的人，慢慢决定故事停在哪里。没有倒计时，随时可以继续旅程。
      </p>
    </template>
    <p v-else-if="!sealed && !draft && !ending.question" class="intro">
      可以继续游玩，也可以只发场外消息，与剧情模型商量结局。准备好后，随时从这里开始撰写。
    </p>

    <template v-if="draft">
      <details v-if="draft.history" class="history">
        <summary>
          <Icon name="notebook" :size="16" />故事历程<Icon class="chevron" name="chevron-down" :size="15" />
        </summary>
        <p class="prose">{{ draft.history }}</p>
      </details>
      <article v-for="(part, i) in draft.chapters" :key="i" class="prose">{{ part }}</article>
      <details v-if="draft.farewell" class="farewell">
        <summary>
          <Icon name="quill" :size="16" />写在最后<Icon class="chevron" name="chevron-down" :size="15" />
        </summary>
        <p class="prose">{{ draft.farewell }}</p>
      </details>
    </template>

    <footer v-if="sealed" class="collection">
      <h3>收藏这份结局</h3>
      <div class="choices">
        <label><input v-model="includeDates" type="checkbox" /> 日期与轮数</label>
        <label><input v-model="includeHistory" type="checkbox" /> 故事历程</label>
        <label v-if="draft?.farewell"><input v-model="includeFarewell" type="checkbox" /> 写在最后</label>
      </div>
      <p class="hint">只导出作品和勾选的内容。分享前请检查文中是否包含私人信息。</p>
      <button class="primary" :disabled="saving" @click="download">
        <Icon name="download" :size="16" />导出离线 HTML
      </button>
    </footer>
    <template v-else-if="rounds >= 10">
      <details class="expectations" :open="!draft && !ending?.question">
        <summary>
          <Icon name="pencil" :size="15" />结局期待
          <small>{{
            !ending?.active ? '选填' : ending.source === 'discussion' ? '来自场外协商' : '玩家填写'
          }}</small>
          <Icon class="chevron" name="chevron-down" :size="15" />
        </summary>
        <button v-if="!ending?.active && ending?.wishes" class="quiet" @click="wishes = ending.wishes">
          沿用上次期待
        </button>
        <textarea
          v-model="wishes"
          :rows="ending?.active ? 3 : 4"
          maxlength="16000"
          aria-label="结局期待"
          placeholder="还想见谁？哪些事想留白？是否允许代写你的未来？"
        />
        <div class="budget">
          <label><input type="checkbox" v-model="extended" />仅在这次尾声中提高工作额度</label>
          <button v-if="ending?.active" :disabled="disabled || !dirty" @click="change('wishes')">
            保存期待和额度
          </button>
          <div class="limits">
            <span
              >游玩与讨论 <strong>{{ limit(extended ? 1.5 : 1) }}</strong></span
            >
            <span
              >撰写与修订 <strong>{{ limit(extended ? 3 : 1) }}</strong></span
            >
          </div>
          <p class="hint">以上为每次发送或继续的上限。提高额度可能增加等待时间和费用。</p>
        </div>
      </details>
      <div v-if="!ending?.active" class="ending-actions">
        <button class="quiet" @click="emit('close')">再想想</button>
        <button class="primary" :disabled="disabled" @click="change('enter')">走向结局</button>
      </div>
      <template v-else>
        <p v-if="dirty" class="unsaved" role="status">期待或额度尚未保存，请先保存再撰写或封笔。</p>
        <div v-if="ending.question || draft" class="discussion">
          <div v-if="ending.exchanges.at(-1)?.reply" class="aside">
            <span>剧情模型 · 场外</span>
            <p>{{ ending.exchanges.at(-1)?.reply }}</p>
          </div>
          <textarea
            v-model="note"
            rows="3"
            aria-label="商议修改"
            :placeholder="
              ending.question
                ? '回答剧情模型，或说「剩下的交给你」'
                : '可以只修改一处，例如「保留来信，只改最后一篇」'
            "
          />
        </div>
        <p v-if="!confirm" class="hint cost">
          撰写结局可能多次调用当前剧情模型并产生费用。你可以先审阅，再决定是否封笔。
        </p>
        <div v-if="!confirm" class="ending-actions">
          <button class="quiet leave" :disabled="disabled" @click="confirm = 'leave'">继续旅程</button>
          <button
            v-if="draft || ending.question"
            class="quiet"
            :disabled="disabled"
            @click="confirm = 'return'"
          >
            返回故事
          </button>
          <button
            :class="{ primary: !draft || ending.question || !!note.trim() }"
            :disabled="disabled || dirty || ((!!draft || ending.question) && !note.trim())"
            @click="emit('write', note.trim())"
          >
            {{ ending.question ? '答复并继续' : draft ? '商议修改' : '撰写结局' }}
          </button>
          <button
            v-if="draft && !ending.question"
            :class="{ primary: !note.trim() }"
            :disabled="disabled || dirty || !!note.trim()"
            @click="confirm = 'seal'"
          >
            让故事落幕
          </button>
        </div>
        <div v-else class="confirm" role="alert">
          <p><Icon :name="confirm === 'seal' ? 'lock' : 'info'" :size="17" />{{ actions[confirm] }}</p>
          <div class="ending-actions">
            <button class="quiet" @click="confirm = ''">取消</button>
            <button
              class="primary"
              :disabled="disabled || (confirm === 'seal' && (dirty || !!note.trim()))"
              @click="change(confirm)"
            >
              确认{{ buttons[confirm] }}
            </button>
          </div>
        </div>
      </template>
    </template>
  </section>
</template>
<style scoped>
.ending {
  min-height: 100%;
  display: flex;
  flex-direction: column;
  overflow-wrap: anywhere;
  line-height: 1.7;
  color: var(--text-story);
}
.ending > * {
  flex: none;
}
.ending p {
  margin: 0;
}
header {
  text-align: center;
  padding: 4px 24px 24px;
}
.kicker {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  font-size: var(--fs-sm);
  letter-spacing: 0.14em;
  color: var(--text-dialogue);
}
.kicker::before,
.kicker::after {
  content: '';
  width: 38px;
  height: 1px;
  background: linear-gradient(90deg, transparent, rgb(var(--accent-rgb) / 0.42));
}
.kicker::after {
  transform: rotate(180deg);
}
.ending h2 {
  padding: 0;
  margin: 10px 0 7px;
  font:
    600 var(--fs-2xl) / 1.4 Georgia,
    'Songti SC',
    'SimSun',
    var(--font-display);
  letter-spacing: 0.08em;
  text-wrap: balance;
}
.ending .dates,
.ending .hint,
.aside span {
  font-size: var(--fs-sm);
  color: var(--text-secondary);
  line-height: 1.65;
}
.ending .dates {
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.035em;
}
.ending .intro {
  font-size: var(--fs-base);
  margin-bottom: 18px;
  text-wrap: pretty;
}
.ending-locked {
  justify-content: center;
}
.ending-locked .intro {
  text-align: center;
}
details {
  padding: 0;
  border: 0;
  border-top: 1px solid var(--border-control);
}
summary {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 0;
  font-size: var(--fs-base);
  color: var(--text-story);
  list-style: none;
}
summary::-webkit-details-marker {
  display: none;
}
summary:hover,
details[open] summary {
  color: var(--ivory);
}
summary .icon {
  color: var(--accent-hover);
}
summary small {
  font-size: var(--fs-sm);
  color: var(--text-secondary);
}
summary .chevron {
  margin-left: auto;
  color: var(--text-secondary);
}
details[open] .chevron {
  transform: rotate(180deg);
}
.history,
.farewell {
  border-bottom: 1px solid var(--border-subtle);
}
.farewell + details {
  border-top: 0;
}
.ending .prose {
  white-space: pre-wrap;
  font-size: var(--story-font-size);
  line-height: var(--story-line-height);
  letter-spacing: 0.015em;
}
.ending article {
  padding: 24px 0 28px;
}
.ending:has(.collection) article:only-of-type {
  margin-block: auto;
}
article + article::before {
  display: block;
  content: '';
  width: 36px;
  margin: -24px auto 24px;
  border-top: 1px solid var(--glass-edge-strong);
}
.ending details .prose {
  padding-bottom: 20px;
  font-size: max(var(--fs-base), calc(var(--story-font-size) - 2px));
}
textarea {
  display: block;
  padding: 12px 14px;
  resize: vertical;
  line-height: 1.7;
}
textarea::placeholder {
  color: var(--text-muted);
}
label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin: 0;
  cursor: pointer;
}
input[type='checkbox'] {
  margin: 0;
}
.budget {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 18px 0 10px;
}
.budget label {
  color: var(--text-story);
}
.limits,
.choices {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 20px;
}
.choices {
  margin: 10px 0;
}
.limits {
  width: 100%;
  color: var(--text-secondary);
  font-size: var(--fs-sm);
  font-variant-numeric: tabular-nums;
}
.limits strong {
  color: var(--text-story);
  font-weight: 500;
  margin-left: 4px;
}
.expectations button {
  font-size: var(--fs-sm);
  padding: 5px 10px;
}
.ending .unsaved {
  color: var(--warning);
  margin-top: 8px;
}
.aside {
  margin: 8px 0 18px;
  padding: 4px 16px;
  border-left: 2px solid rgb(var(--accent-rgb) / 0.4);
}
.aside span {
  color: var(--accent-hover);
}
.aside p {
  white-space: pre-wrap;
  font-size: var(--fs-ui);
}
.discussion {
  margin-top: 6px;
}
.ending .cost {
  margin: 12px 0;
}
.ending-actions {
  margin-top: auto;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding-top: 16px;
}
.leave {
  margin-right: auto;
}
.confirm {
  margin-top: 16px;
  border-top: 1px solid var(--border-control);
  padding-top: 14px;
}
.confirm p {
  display: flex;
  align-items: baseline;
  gap: 8px;
  color: var(--warning);
}
.confirm .icon {
  flex: none;
  align-self: flex-start;
  margin-top: 4px;
}
.collection {
  display: grid;
  grid-template-columns: 1fr auto;
  align-items: center;
  column-gap: 20px;
  margin-top: auto;
  padding-top: 24px;
}
.collection h3 {
  margin: 0;
  font-size: var(--fs-ui);
}
.collection .choices,
.collection .hint {
  grid-column: 1;
}
.collection button {
  grid-area: 1/2/4/3;
}
@media (max-width: 760px) {
  .kicker {
    position: absolute;
    inset: 0 48px auto;
    height: 54px;
  }
  header {
    padding: 0 14px 20px;
  }
  .collection {
    display: block;
  }
  .collection button {
    margin-top: 14px;
  }
  .ending h2 {
    margin-top: 0;
    font-size: var(--fs-title);
  }
  .ending-actions {
    gap: 6px;
  }
  .ending-actions button {
    padding-inline: 9px;
  }
}
@media (max-width: 500px) {
  .limits {
    display: grid;
    gap: 3px;
  }
  .limits span {
    display: flex;
    justify-content: space-between;
  }
  .budget button {
    order: 1;
    margin-left: auto;
  }
  .ending-actions:has(.leave + .quiet) {
    display: grid;
    grid-template-columns: 1fr 1fr;
  }
  .ending-actions button:nth-child(3):last-child {
    grid-column: 1 / -1;
  }
  .leave {
    margin: 0;
  }
}
</style>
