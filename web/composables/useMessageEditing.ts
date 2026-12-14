import { computed, ref, nextTick, type Ref } from 'vue';
import type { PendingInput, StoryMessageRecord, TurnRecord, TurnRequest } from '../lib/types';
import type { StoryView } from '../lib/sessionController';
import type { useStoryReader } from './useStoryReader';

export type EditedInput = Omit<TurnRequest, 'operation_id' | 'expected_revision'>;

interface EditOptions {
  reader: Pick<ReturnType<typeof useStoryReader>, 'chat' | 'dialogue' | 'followLatest'>;
  activeTurn: Readonly<Ref<TurnRecord | null>>;
  retryableTurn: Readonly<Ref<TurnRecord | null>>;
  visiblePendingInput: Readonly<Ref<PendingInput | null>>;
  latestReply: Readonly<Ref<StoryMessageRecord | null | undefined>>;
  rewriteExpanded: Ref<boolean>;
  contextBusy: Readonly<Ref<boolean>>;
  clearTurn: () => void;
  submitEditedInput: (input: EditedInput) => Promise<TurnRecord | false>;
}

/** Edits keep their original revision. A replacement starts a fresh turn, never a resume. */
export function useMessageEditing(
  { session, openStory, viewScope, busy, error, guarded, refreshContextStats }: StoryView,
  {
    reader,
    activeTurn,
    retryableTurn,
    visiblePendingInput,
    latestReply,
    rewriteExpanded,
    contextBusy,
    clearTurn,
    submitEditedInput,
  }: EditOptions,
) {
  const { chat, followLatest, dialogue } = reader;
  const viewApi = viewScope.request;
  const editingMessageId = ref(''),
    editingMessageText = ref(''),
    editingMessageOoc = ref('');
  const savingMessageEdit = ref(false);
  let editingWasFollowing = false;
  const switchingVersion = ref(false);
  const editableMessageIds = computed(() => {
    if (session.value?.opening_editable && !contextBusy.value) return new Set([session.value.messages[0].id]);
    const request = retryableTurn.value?.request;
    // A failed send/replacement owns the latest input; edit its persisted request
    // as a fresh attempt instead of offering another edit on the committed pair.
    if (request && (request.mode === 'send' || request.replacement_text != null)) return new Set<string>();
    const user = session.value?.messages.at(-2);
    return new Set(user?.role === 'user' && user.id === latestReply.value?.parent ? [user.id] : []);
  });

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
        clearTurn();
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
      mode: 'regenerate',
      message_id: latestReply.value.id,
      replacement_text: editingMessageText.value,
      ooc: editingMessageOoc.value.trim(),
    });
  }
  async function submitInputEdit(request: EditedInput) {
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
      const submitted = await submitEditedInput(request);
      if (submitted && viewScope.owns(token)) cancelMessageEdit();
    } finally {
      if (viewScope.owns(token)) savingMessageEdit.value = false;
    }
  }
  return {
    editingMessageId,
    editingMessageText,
    editingMessageOoc,
    savingMessageEdit,
    switchingVersion,
    editableMessageIds,
    beginMessageEdit,
    cancelMessageEdit,
    saveMessageEdit,
    switchReplyVersion,
    beginPendingEdit,
    savePendingEdit,
  };
}
