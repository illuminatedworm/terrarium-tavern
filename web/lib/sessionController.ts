import { computed, reactive, ref, toRefs, watch, type InjectionKey, type Ref } from 'vue';
import type { StoryInputOption } from './advisor';
import { api } from './api';
import { requestScope } from './turnStream';
import type { Session } from './types';

export class StaleView extends Error {}

/** The open story and its request lifetime stay in App when individual panels unmount. */
export interface StoryView {
  session: Ref<Session | null>;
  openStory: () => Session;
  viewScope: ReturnType<typeof createSessionController>;
  busy: Ref<boolean>;
  error: Ref<string>;
  guarded: (action: () => Promise<unknown>) => Promise<unknown>;
  refreshContextStats: () => Promise<void>;
}

/** The preview and submission read the same live choices. These are not stored input drafts. */
export function createTurnControls() {
  const quickEffort = ref('inherit');
  const updateVariables = ref(false);
  const allowEdit = ref(false);
  const requestOptions = computed(() => ({
    allow_content_edit: allowEdit.value,
    update_variables: updateVariables.value,
    reasoning_effort: quickEffort.value === 'inherit' ? null : quickEffort.value,
  }));
  return { quickEffort, updateVariables, allowEdit, requestOptions };
}

type SessionOptions = Pick<Session, 'persona' | 'persona_data' | 'policy' | 'turn_preference'>;
export type SessionOptionsDraft = Partial<SessionOptions>;

/** Only the four editable values belong to the form. Keep the rest of persona_data live. */
export function useSessionOptions(session: () => SessionOptions) {
  const saved = computed(() => {
    const { persona, persona_data, policy, turn_preference } = session();
    return { persona, description: String(persona_data.description ?? ''), policy, turn_preference };
  });
  const draft = ref({ ...saved.value });
  const preferenceChanged = ref(false);
  watch(saved, (next, previous) => {
    // An advisor write or an acknowledgement can arrive during another edit.
    for (const key of ['persona', 'description', 'policy', 'turn_preference'] as const) {
      if (draft.value[key] === previous[key]) Object.assign(draft.value, { [key]: next[key] });
    }
    if (next.turn_preference !== previous.turn_preference)
      preferenceChanged.value = draft.value.turn_preference !== next.turn_preference;
  });
  const changes = computed(() => {
    const result: SessionOptionsDraft = {};
    const value = draft.value;
    if (value.persona !== saved.value.persona) result.persona = value.persona;
    if (value.policy !== saved.value.policy) result.policy = value.policy;
    if (value.turn_preference !== saved.value.turn_preference) result.turn_preference = value.turn_preference;
    if (value.description !== saved.value.description)
      result.persona_data = { ...session().persona_data, description: value.description };
    return result;
  });
  function discard() {
    draft.value = { ...saved.value };
    preferenceChanged.value = false;
  }
  return { draft, changes, discard, preferenceChanged };
}

type StoryEdit =
  | {
      kind: 'tools';
      disabled_tools: string[];
      tool_result_options?: Session['tool_result_options'];
      unicode_story?: boolean;
    }
  | { kind: 'plot'; enabled?: boolean; content?: string }
  | { kind: 'new-context'; keep_recent: number };

type SessionChange = Pick<Session, 'id' | 'revision'> &
  Partial<Session> & {
    plot?: Session['snapshot']['plot'];
    window?: Session['snapshot']['window'];
  };

/** Another tab can advance the story between saving and reading settings.
 * Only patch a known revision. Otherwise reload the matching branch too. */
export async function savedSession(current: Session, saved: SessionChange, advance = 1): Promise<Session> {
  if (current.id !== saved.id) throw new StaleView('已切换对话，操作结果保留在原对话。');
  if (saved.messages) return saved as Session;
  if (current.revision + advance !== saved.revision) return api(`/sessions/${current.id}?reader=true`);
  const { plot, window, ...fields } = saved;
  const result = { ...current, ...fields };
  if (plot || window) {
    const story = { ...current.snapshot.story };
    if (plot) story.plot = plot;
    if (window) story.window = window;
    result.snapshot = { ...current.snapshot, story };
  }
  return result;
}

/** The story owns the write, even if its inspector or dialog closes before the response. */
export function useStoryEdits(
  session: () => Session | null,
  view: ReturnType<typeof createSessionController>,
  apply: (value: Session) => void,
  report: (message: string) => void,
) {
  const saving = ref(false);
  watch(
    () => session()?.id,
    () => {
      saving.value = false;
    },
    { flush: 'sync' },
  );
  async function save(sid: string, revision: number, { kind, ...change }: StoryEdit): Promise<Session> {
    if (session()?.id !== sid) throw new StaleView('已切换对话。');
    if (saving.value) throw new Error('请等待当前修改保存完成。');
    const token = view.current();
    saving.value = true;
    try {
      const saved = await view.request(
        `/sessions/${sid}/story/${kind}?changes_only=true`,
        { expected_revision: revision, ...change },
        kind === 'new-context' ? 'POST' : 'PUT',
      );
      const current = session();
      if (!current || !view.owns(token)) throw new StaleView('已切换对话。');
      const updated = await savedSession(current, saved);
      if (view.owns(token)) apply(updated);
      return updated;
    } catch (error) {
      // A closed panel can no longer show the inline error.
      if (view.owns(token)) report(error instanceof Error ? error.message : String(error));
      throw error;
    } finally {
      if (view.owns(token)) saving.value = false;
    }
  }
  return { saving, save, apply };
}
export const storyEditsKey: InjectionKey<ReturnType<typeof useStoryEdits>> = Symbol('story-edits');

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
