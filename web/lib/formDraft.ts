import { ref } from 'vue';

/** A tab draft belongs to the revision it was edited against, even after a reload.
 * Older drafts had no revision. Keep them readable without granting permission
 * to overwrite the latest server document. */
export function createFormDraft(
  key: string,
  initialRevision: number,
  restore: (value: Record<string, any>) => void,
) {
  const revision = ref<number | null>(initialRevision);
  const conflict = ref(false);
  const storageError = ref('');
  try {
    const saved = sessionStorage.getItem(key);
    if (saved) {
      const value = JSON.parse(saved);
      restore(value);
      revision.value = value.revision ?? null;
      conflict.value = revision.value !== initialRevision;
    }
  } catch (error) {
    if (!(error instanceof SyntaxError || error instanceof DOMException || error instanceof TypeError))
      throw error;
    storageError.value = '无法读取本标签页的草稿，当前显示已保存内容。';
  }
  function write(value: Record<string, unknown> | null) {
    try {
      if (value) sessionStorage.setItem(key, JSON.stringify({ ...value, revision: revision.value }));
      else sessionStorage.removeItem(key);
      storageError.value = '';
    } catch (error) {
      // A large card can exceed the browser's storage quota even when the server accepts it.
      if (!(error instanceof DOMException)) throw error;
      storageError.value = '无法更新本标签页的草稿，离开前请保存或复制修改。';
    }
  }
  function reset(savedRevision: number) {
    conflict.value = false;
    revision.value = savedRevision;
    write(null);
  }
  return { revision, conflict, storageError, write, reset };
}
