<script setup lang="ts">
import { computed, ref, toRaw, watch } from 'vue';
import { createFormDraft } from '../../lib/formDraft';
import { emptyLoreFilter } from '../../lib/loreFilter';
import LoreBookEditor from './LoreBookEditor.vue';

/** Form for a Card Author worldbook draft: the document is only `{ name, character_book }`. */
const props = defineProps<{
  document: { name?: string; character_book?: any };
  draftKey: string;
  revision: number;
}>();
const emit = defineEmits<{
  draftSaved: [document: { name: string; character_book: any }, revision: number];
  back: [];
}>();
const original = JSON.stringify(toRaw(props.document.character_book || { entries: [] }));
const name = ref(props.document.name || ''),
  book = ref<any>(JSON.parse(original));
const loreFilter = ref(emptyLoreFilter());
const notice = ref(''),
  error = ref('');
const formDraft = createFormDraft(props.draftKey, props.revision, (restored) => {
  if (
    typeof restored.name !== 'string' ||
    !restored.character_book ||
    typeof restored.character_book !== 'object' ||
    Array.isArray(restored.character_book)
  )
    throw new TypeError('无效世界书草稿');
  name.value = restored.name;
  book.value = restored.character_book;
  notice.value = '已恢复这个标签页中的未保存草稿。';
});
const { revision, conflict, storageError } = formDraft;
const confirmingRestore = ref(false);
const bookJson = computed(() => JSON.stringify(book.value));
watch([name, bookJson], () => {
  const dirty = name.value !== (props.document.name || '') || bookJson.value !== original;
  formDraft.write(dirty ? { name: name.value, character_book: toRaw(book.value) } : null);
});
function restore() {
  name.value = props.document.name || '';
  book.value = JSON.parse(original);
  formDraft.reset(props.revision);
  confirmingRestore.value = false;
}
</script>

<template>
  <section class="worldbook-draft-form" aria-label="世界书草稿表单">
    <h2>编辑世界书草稿</h2>
    <p class="muted">修改只进入制卡草稿；在“修改”页审阅后保存回世界书库。</p>
    <AppNotification :message="error" />
    <AppNotification :message="notice" />
    <div v-if="conflict" class="edit-notice" role="alert">
      草稿版本与当前内容不符或缺少版本记录。请先复制需要保留的修改，再点“恢复原稿状态”并重新应用。
      <template v-if="confirmingRestore">
        <button class="danger" @click="restore">确认放弃修改</button>
        <button @click="confirmingRestore = false">取消</button>
      </template>
      <button v-else @click="confirmingRestore = true">恢复原稿状态</button>
    </div>
    <p v-if="storageError" class="error" role="alert">{{ storageError }}</p>
    <label>世界书名称<input v-model="name" maxlength="200" /></label>
    <LoreBookEditor
      v-model:book="book"
      :book-name="name"
      :filter="loreFilter"
      library
      save-hint="保存草稿后进入制卡草稿"
      @notice="notice = $event"
      @error="error = $event"
    />
    <div class="toolbar">
      <button @click="emit('back')">返回</button>
      <button
        class="primary"
        :disabled="conflict || !name.trim()"
        @click="emit('draftSaved', { name: name.trim(), character_book: book }, revision!)"
      >
        保存草稿
      </button>
    </div>
  </section>
</template>
