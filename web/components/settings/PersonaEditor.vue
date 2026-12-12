<script setup lang="ts">
import Icon from '../common/Icon.vue';
import { useTimedError } from '../../composables/useTimedError';
import { computed, onMounted, ref } from 'vue';
import { api } from '../../lib/api';
import type { EditorPersona } from '../../lib/cardAuthor';
const emit = defineEmits<{ back: [] }>();
const empty = () => ({ name: '', description: '' });
const items = ref<EditorPersona[]>([]),
  draft = ref<Partial<EditorPersona> & ReturnType<typeof empty>>(empty()),
  busy = ref(false),
  confirming = ref(false),
  error = ref(''),
  notice = ref('');
const savedName = computed(() => items.value.find((item) => item.id === draft.value.id)?.name);
async function update(action: 'load' | 'save' | 'delete') {
  if (busy.value) return;
  busy.value = true;
  confirming.value = false;
  error.value = '';
  try {
    const { id, version, name, description } = draft.value;
    if (action === 'save') {
      draft.value = await api(
        id ? `/personas/${id}` : '/personas',
        { name, description, expected_version: version ?? 0 },
        id ? 'PUT' : 'POST',
      );
      notice.value = '已保存，新故事可以选择这个用户角色。';
    } else if (action === 'delete') {
      await api(`/personas/${id}?expected_version=${version}`, undefined, 'DELETE');
      draft.value = empty();
      notice.value = '已永久删除用户角色，已有故事保留其独立身份快照。';
    }
    items.value = await api('/personas');
  } catch (e: any) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}
onMounted(() => update('load'));
useTimedError(error);
</script>
<template>
  <section class="editor-page" @keydown.esc="confirming = false">
    <div class="editor-header">
      <div>
        <button class="quiet editor-back" @click="emit('back')">
          <Icon name="arrow-left" :size="16" />返回
        </button>
        <h1>用户角色</h1>
        <p class="muted">名字之外，也写下外貌、身份、性格、能力、背景和希望保留的边界。</p>
      </div>
      <div v-if="confirming" class="toolbar">
        <span role="alert">永久删除「{{ savedName }}」？已有故事保留其身份快照。</span>
        <button @click="confirming = false">取消</button>
        <button class="danger" @click="update('delete')">确认删除</button>
      </div>
      <template v-else>
        <button v-if="draft.id" :disabled="busy" @click="confirming = true">永久删除用户角色</button>
        <button class="primary" :disabled="busy" @click="update('save')">保存用户角色</button>
      </template>
    </div>
    <AppNotification :message="error" />
    <AppNotification :message="notice" />
    <div class="editor-layout" :inert="busy || confirming">
      <div class="editor-fields">
        <label>名字<input v-model="draft.name" placeholder="角色的称呼" /></label
        ><label
          >完整描述<textarea
            v-model="draft.description"
            rows="22"
            placeholder="例如：你的身份与背景、外貌、说话习惯、与故事人物的关系、能力及限制…"
          />
        </label>
      </div>
      <aside class="editor-start">
        <button
          @click="
            draft = empty();
            notice = '';
          "
        >
          <Icon name="plus" :size="16" />新用户角色</button
        ><button
          v-for="p in items"
          :key="p.id"
          class="persona-item"
          @click="
            draft = { ...p };
            notice = '';
          "
        >
          {{ p.name }}
        </button>
      </aside>
    </div>
  </section>
</template>
