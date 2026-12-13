import { reactive, toRefs } from 'vue';
import type { StoryInputOption } from './advisor';
import { api } from './api';
import { requestScope } from './turnStream';

export class StaleView extends Error {}

function appendLine(draft: string, text: string) {
  const existing = draft.trimEnd();
  return existing ? `${existing}\n${text}` : text;
}

/** Keep unsent text in its own story until this page closes, including hidden OOC instructions. */
export function createStoryComposer() {
  const empty = () => ({ input: '', ooc: '', oocOpen: false, regenerateNote: '' });
  const current = reactive(empty());
  const drafts = new Map<string, ReturnType<typeof empty>>();
  let active: string | undefined;
  return {
    ...toRefs(current),
    select(id?: string) {
      if (active === id) return;
      if (active && (current.input || current.ooc || current.regenerateNote))
        drafts.set(active, { ...current });
      active = id;
      Object.assign(current, (id && drafts.get(id)) || empty());
      if (id) drafts.delete(id);
    },
    appendInputOption({ text, ooc }: StoryInputOption) {
      if (text) current.input = appendLine(current.input, text);
      if (ooc) {
        current.ooc = appendLine(current.ooc, ooc);
        current.oocOpen = true;
      }
    },
    // A POST can finish after navigation. Only clear what the server actually accepted.
    sent(id: string, input: string, ooc: string) {
      const draft = id === active ? current : drafts.get(id);
      if (!draft) return;
      if (draft.input === input) draft.input = '';
      if (ooc && draft.ooc.trim() === ooc) {
        draft.ooc = '';
        draft.oocOpen = false;
      }
      if (!draft.input && !draft.ooc && !draft.regenerateNote) drafts.delete(id);
    },
    remove(id: string) {
      if (active === id) Object.assign(current, empty());
      drafts.delete(id);
    },
  };
}

/** A completed mutation belongs to the view that submitted it, even after navigation. */
export function createSessionController(request: typeof api = api) {
  const scope = requestScope();
  return {
    ...scope,
    async request(...args: Parameters<typeof api>) {
      const token = scope.current();
      function ensureCurrent() {
        if (!scope.owns(token)) throw new StaleView('已切换对话，操作结果保留在原对话。');
      }
      const result = await request(...args).catch((error) => {
        ensureCurrent();
        throw error;
      });
      ensureCurrent();
      return result;
    },
  };
}
