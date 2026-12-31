import { computed, ref, watch, nextTick, onScopeDispose, type Ref } from 'vue';
import { api } from '../lib/api';
import { notify } from '../lib/notifications';
import { observeTurn, turnDraft, type TraceEvent } from '../lib/turnStream';
import { canRetryTurn, createTurnContinuation, resumeBlocker } from '../lib/turnRetry';
import { splitStorySegments } from '../lib/storySegments';
import type { LoreRecord } from '../lib/loreRecords';
import type {
  PendingInput,
  Session,
  SessionSummary,
  StoryMessageRecord,
  TurnRequest,
  TurnRecord,
} from '../lib/types';
import type { StoryView, createStoryComposer, createTurnControls } from '../lib/sessionController';
import type { useStoryContext } from './useStoryContext';
import type { useStoryReader } from './useStoryReader';
import { useMessageEditing, type EditedInput } from './useMessageEditing';

interface TurnOptions {
  storyComposer: ReturnType<typeof createStoryComposer>;
  turnControls: ReturnType<typeof createTurnControls>;
  reader: ReturnType<typeof useStoryReader>;
  context: Pick<ReturnType<typeof useStoryContext>, 'beginTurn' | 'observeUsage'>;
  sessions: Readonly<Ref<SessionSummary[]>>;
  loadingId: () => string | undefined;
  contextBusy: Readonly<Ref<boolean>>;
  savingStorySettings: Readonly<Ref<boolean>>;
  modelSaving: Readonly<Ref<boolean>>;
  channelModelsReady: Readonly<Ref<boolean>>;
  syncTurnSettings: () => Promise<void>;
  openSession: (id: string) => Promise<void>;
}

export function lastAssistant(messages: StoryMessageRecord[]) {
  for (let i = messages.length - 1; i >= 0; i--) if (messages[i].role === 'assistant') return messages[i];
}

function turnError(value: string) {
  return value?.includes('runtime.variableUpdate') || value?.includes('MVU_UPDATE_INVALID')
    ? '模型的变量更新无效，本次正文与状态未提交。草稿已保留，可以点击“重新生成”。'
    : value;
}

/** A single controller lives for the app. Every stream is scoped to one view and one turn. */
export function useStoryTurns(
  page: StoryView,
  {
    storyComposer,
    turnControls,
    reader,
    context,
    sessions,
    loadingId,
    contextBusy,
    savingStorySettings,
    modelSaving,
    channelModelsReady,
    syncTurnSettings,
    openSession,
  }: TurnOptions,
) {
  const { session, openStory, busy, viewScope, error, guarded, refreshContextStats } = page;
  const viewApi = viewScope.request;
  const { input, ooc, regenerateNote } = storyComposer;
  const { quickEffort, allowEdit, updateVariables, requestOptions } = turnControls;
  const { followLatest, trackScroll, draftReadingOffset, holdDraft, scroll, captureReplyPosition } = reader;
  const activeTurn = ref<TurnRecord | null>(null),
    draft = ref('');
  const draftBreaks = ref<number[]>([]);
  const draftSegments = computed(() => splitStorySegments(draft.value, draftBreaks.value));
  const trace = ref<TraceEvent[]>([]);
  let events: ReturnType<typeof observeTurn> | undefined;
  /** Turn actions are reachable only while a turn is shown. */
  function currentTurn(): TurnRecord {
    if (!activeTurn.value) throw new Error('没有进行中的回合');
    return activeTurn.value;
  }
  const regeneratingId = computed(() =>
    busy.value && activeTurn.value?.request?.mode === 'regenerate' ? currentTurn().request.message_id : null,
  );

  const pendingInput = ref<PendingInput | null>(null);
  // Finished turns are reopened without replaying SSE, so recover their input
  // from the persisted request, including replacements awaiting an atomic commit.
  const visiblePendingInput = computed((): PendingInput | null => {
    const request = activeTurn.value?.request;
    if (request?.write_ending && !request.ooc) return null;
    if (pendingInput.value) return pendingInput.value;
    if (!request) return null;
    const text = request.mode === 'regenerate' ? request.replacement_text : request.text;
    return text || request.ooc ? { raw: text || '', ooc: request.ooc } : null;
  });
  const pendingLore = ref<LoreRecord[]>([]);
  const pendingVisible = computed(
    () =>
      activeTurn.value &&
      (['queued', 'running', 'awaiting_review'].includes(currentTurn().status) ||
        canRetryTurn(activeTurn.value, session.value)),
  );
  function restoreTurn(turn: TurnRecord | null) {
    activeTurn.value = turn;
    pendingInput.value = turn?.input_ready?.message ?? null;
    pendingLore.value = turn?.input_ready?.lore_admissions ?? [];
    draft.value = turn?.draft ?? '';
    draftBreaks.value = turn?.draft_breaks ?? [];
  }
  function clearTurn() {
    restoreTurn(null);
  }

  const regenerateIncludeReply = ref(false);
  const variablePreferenceSaving = ref(false);
  const rewriteExpanded = ref(false);
  const rewriteToggle = ref<HTMLButtonElement>();
  const retryNote = ref(''),
    retryIncludeReply = ref(false);
  const turnContinuation = createTurnContinuation();
  const pendingContinuation = turnContinuation.pending;
  const sendAfterReview = ref(false);
  watch(
    () => session.value?.id,
    (id) => {
      turnContinuation.cancel();
      storyComposer.select(id);
      pendingInput.value = null;
      pendingLore.value = [];
    },
    { flush: 'sync' },
  );
  watch(
    () => [session.value?.id ?? loadingId(), activeTurn.value?.id, activeTurn.value?.status],
    () => {
      retryNote.value = activeTurn.value?.request?.regenerate_note || '';
      retryIncludeReply.value = !!activeTurn.value?.request?.regenerate_include_reply;
      const request = activeTurn.value?.status !== 'committed' ? activeTurn.value?.request : null;
      allowEdit.value = !!request?.allow_content_edit;
    },
  );
  watch([updateVariables, () => allowEdit.value], () => {
    if (!busy.value) void refreshContextStats();
  });
  watch(
    () => [
      session.value?.id,
      session.value?.update_variables,
      session.value?.disabled_tools,
      activeTurn.value?.id,
      activeTurn.value?.status,
    ],
    () => {
      // Running/reviewed turns show their captured permission; future turns use
      // the conversation preference, including after navigation or a reload.
      const turn = activeTurn.value;
      const request =
        turn && ['queued', 'running', 'awaiting_review'].includes(turn.status) ? turn.request : null;
      updateVariables.value =
        !!(request?.update_variables ?? session.value?.update_variables) &&
        !session.value?.disabled_tools?.includes('patch_state');
    },
  );
  async function saveUpdateVariables() {
    const sid = openStory().id,
      token = viewScope.current();
    variablePreferenceSaving.value = true;
    try {
      const updated = await viewApi(
        `/sessions/${sid}/options?changes_only=true`,
        { expected_revision: openStory().revision, update_variables: updateVariables.value },
        'PUT',
      );
      // Patch in place; the conversation settings page keeps its own unsaved draft.
      openStory().update_variables = updated.update_variables;
      openStory().revision = updated.revision;
    } catch (e: any) {
      if (viewScope.owns(token)) {
        updateVariables.value = !!openStory().update_variables;
        error.value = e.message;
      }
    } finally {
      variablePreferenceSaving.value = false;
    }
  }
  function setEffort(value: string) {
    quickEffort.value = value;
    if (session.value) {
      localStorage.setItem(`tavern-effort-${openStory().id}`, value);
      void refreshContextStats();
    }
  }
  function prepareStory(id: string) {
    regenerateIncludeReply.value = false;
    rewriteExpanded.value = false;
    quickEffort.value = localStorage.getItem(`tavern-effort-${id}`) || 'inherit';
  }
  function storyTurnOptions() {
    return {
      operation_id: crypto.randomUUID(),
      expected_revision: openStory().revision,
      ...requestOptions.value,
    };
  }

  const retryableTurn = computed(() =>
    canRetryTurn(activeTurn.value, session.value) ? activeTurn.value : null,
  );
  // Continuing and starting over are separate, explicit choices; continuing
  // replays the saved context and can keep failing the same way.
  const canOfferResume = computed(() => !!retryableTurn.value?.resumable);
  const resumeBlocked = computed(() =>
    retryableTurn.value
      ? resumeBlocker(retryableTurn.value, openStory(), {
          allow_content_edit: retryableTurn.value.request.write_ending ? false : allowEdit.value,
          update_variables: retryableTurn.value.request.write_ending ? false : updateVariables.value,
          regenerate_include_reply: retryIncludeReply.value,
        })
      : null,
  );
  const suggestRestart = computed(() => (retryableTurn.value?.resume_failures ?? 0) >= 2);
  // Sending a new message while a story turn is unfinished waits for the
  // user's choice; the chosen retry then sends it once the turn is saved.
  const sendAfterRetry = ref(false);
  // The automatic send reads the live draft. Keep advisor options out of it
  // from the initial retry choice through commit, including the review step.
  const inputOptionBlocker = computed(() => {
    if (session.value?.sealed_at) return '故事已完结，不能再填入剧情';
    const ending = session.value?.snapshot?.story?.ending;
    if (ending?.draft || ending?.question) return '正在审阅结局，返回故事后可填入';
    if (sendAfterRetry.value || pendingContinuation.value || sendAfterReview.value)
      return '已安排自动接发，暂不可填入';
    return busy.value ? '正文生成中，暂不可填入' : '';
  });
  watch(
    () => retryableTurn.value?.id,
    () => (sendAfterRetry.value = false),
  );
  const retryStatus = computed(() => {
    const turn = retryableTurn.value;
    if (!turn) return '';
    const parts = [
      turn.request.expected_revision !== openStory().revision
        ? '会话设置已变更，需按当前设置重新开始本轮。'
        : turn.status === 'cancelled'
          ? '本次生成已停止，草稿未提交。'
          : '本次生成失败，正文与状态未提交。',
    ];
    if (canOfferResume.value && suggestRestart.value)
      parts.push(`已连续 ${turn.resume_failures} 次继续仍未完成，建议重新开始本轮。`);
    if (sendAfterRetry.value) parts.push('请先选择如何完成上一轮，保存成功后会自动发送输入框中的新发言。');
    return parts.join('');
  });
  watch(
    () => activeTurn.value?.status,
    (status) => {
      const request = retryableTurn.value?.request;
      // Failed input stays directly editable; an automatic floating panel would
      // cover its retry controls. Plain regeneration keeps its rewrite options.
      rewriteExpanded.value =
        status === 'error' && request?.mode === 'regenerate' && request.replacement_text == null;
    },
  );
  const latestReply = computed(() =>
    session.value?.messages.at(-1)?.role === 'assistant' && session.value?.messages.at(-1)?.parent
      ? openStory().messages.at(-1)
      : null,
  );
  const regenerationNote = computed({
    get: () => (retryableTurn.value ? retryNote.value : regenerateNote.value),
    set: (value: string) => {
      if (retryableTurn.value) retryNote.value = value;
      else regenerateNote.value = value;
    },
  });
  const regenerationIncludeReply = computed({
    get: () => (retryableTurn.value ? retryIncludeReply.value : regenerateIncludeReply.value),
    set: (value: boolean) => {
      if (retryableTurn.value) retryIncludeReply.value = value;
      else regenerateIncludeReply.value = value;
    },
  });
  const canReferenceReply = computed(() =>
    retryableTurn.value ? retryableTurn.value.request.mode === 'regenerate' : !!latestReply.value,
  );
  async function closeRewriteOptions() {
    rewriteExpanded.value = false;
    await nextTick();
    rewriteToggle.value?.focus({ preventScroll: true });
  }

  const editing = useMessageEditing(page, {
    reader,
    activeTurn,
    retryableTurn,
    visiblePendingInput,
    latestReply,
    rewriteExpanded,
    contextBusy,
    clearTurn,
    submitEditedInput,
  });
  const { editingMessageId } = editing;
  function submitEditedInput(request: EditedInput) {
    return submitStoryTurn({
      ...request,
      ...storyTurnOptions(),
      resume_turn_id: null,
      regenerate_note: '',
      regenerate_include_reply: false,
    });
  }

  async function regenerateReply() {
    if (
      busy.value ||
      variablePreferenceSaving.value ||
      editingMessageId.value ||
      activeTurn.value?.status === 'awaiting_review'
    )
      return;
    if (retryableTurn.value) await retryTurn(false);
    else if (latestReply.value) await send('regenerate', latestReply.value, '', regenerateNote.value);
  }
  /** Resume keeps the saved progress; otherwise the same input starts over from the pre-turn state. */
  async function retryTurn(resume: boolean) {
    if (!retryableTurn.value || busy.value || variablePreferenceSaving.value || editingMessageId.value)
      return;
    if (resume && resumeBlocked.value) return;
    const turn = retryableTurn.value;
    const sendNext = sendAfterRetry.value && !!(input.value.trim() || ooc.value.trim());
    await submitStoryTurn(
      {
        ...turn.request,
        ...storyTurnOptions(),
        ...(turn.request.write_ending ? { allow_content_edit: false, update_variables: false } : {}),
        // The rewrite note belongs to starting over; a continuation keeps its own.
        regenerate_note: resume ? turn.request.regenerate_note : retryNote.value.trim(),
        regenerate_include_reply: retryIncludeReply.value,
        resume_turn_id: resume ? turn.id : null,
      },
      sendNext,
    );
  }
  async function send(
    mode: 'send' | 'regenerate' = 'send',
    message?: StoryMessageRecord,
    text?: string,
    note = '',
  ) {
    if (!session.value || busy.value || activeTurn.value?.status === 'awaiting_review') return;
    const sid = session.value.id;
    const value = text ?? input.value;
    // Only the composer carries ooc text; plain regeneration reuses the stored message's.
    const oocValue = mode === 'send' && text === undefined ? ooc.value.trim() : '';
    if (mode === 'send' && !value.trim() && !oocValue) return;
    if (mode === 'send' && retryableTurn.value) {
      input.value = value;
      sendAfterRetry.value = true;
      return;
    }
    const submitted = await submitStoryTurn({
      ...storyTurnOptions(),
      text: value,
      ooc: oocValue,
      mode,
      message_id: message?.id,
      regenerate_note: note,
      regenerate_include_reply: mode === 'regenerate' && regenerateIncludeReply.value,
    });
    if (submitted && mode === 'send') storyComposer.sent(sid, value, oocValue);
  }
  async function writeEnding(ooc: string) {
    return submitStoryTurn({
      ...storyTurnOptions(),
      mode: 'send',
      text: '',
      ooc,
      write_ending: true,
      update_variables: false,
      allow_content_edit: false,
    });
  }
  async function submitStoryTurn(
    request: TurnRequest,
    continueWithInput = false,
  ): Promise<TurnRecord | false> {
    if (!session.value || session.value.sealed_at || busy.value || variablePreferenceSaving.value)
      return false;
    if (savingStorySettings.value) {
      notify('请等待当前修改保存完成。');
      return false;
    }
    if (
      modelSaving.value ||
      contextBusy.value ||
      !session.value.channel_origin ||
      !channelModelsReady.value
    ) {
      notify(
        contextBusy.value
          ? '请先完成或取消上下文整理。'
          : !session.value.channel_origin
            ? '请先确认此对话的渠道归属。'
            : '请先配置此渠道的模型连接。',
      );
      return false;
    }
    const sid = openStory().id,
      token = viewScope.current();
    context.beginTurn();
    busy.value = true;
    error.value = '';
    pendingInput.value = null;
    pendingLore.value = [];
    try {
      const turn: TurnRecord = await api(`/sessions/${sid}/turns`, request);
      if (!viewScope.owns(token)) return turn;
      const story = openStory();
      story.opening_editable = false;
      activeTurn.value = turn;
      const pendingText = request.mode === 'regenerate' ? request.replacement_text : request.text;
      if (pendingText || request.ooc) pendingInput.value = { raw: pendingText || '', ooc: request.ooc };
      regenerateNote.value = '';
      regenerateIncludeReply.value = false;
      rewriteExpanded.value = false;
      if (!story.turns.some((record) => record.id === turn.id)) story.work_count += 1;
      if (continueWithInput) turnContinuation.start(turn.id, token);
      void scroll('reply');
      observe(turn.id);
      return turn;
    } catch (e: any) {
      if (viewScope.owns(token)) {
        error.value = e.message;
        busy.value = false;
        void refreshContextStats();
      }
      return false;
    }
  }

  function observe(id: string) {
    events?.close();
    const sid = openStory().id,
      token = viewScope.current();
    // Rebuild from sequence zero on reopen instead of appending replay to a draft snapshot.
    const ownsTurn = () => viewScope.owns(token) && activeTurn.value?.id === id;
    draft.value = '';
    draftBreaks.value = [];
    trace.value = [];
    events = observeTurn(
      id,
      ownsTurn,
      (event) => {
        // A reader who just reached the end resumes following before this event's
        // content lands; its scroll event may only arrive after the growth.
        if (!followLatest.value) trackScroll();
        if (event.kind === 'text' || event.kind === 'text_reset') {
          draft.value = turnDraft(draft.value, event);
          if (event.payload.breaks) draftBreaks.value = event.payload.breaks;
          else if (event.kind === 'text_reset') draftBreaks.value = [];
          void scroll();
        } else {
          const reading = draftReadingOffset();
          trace.value.push(event);
          context.observeUsage(event);
          if (event.kind === 'story_prefix_debug') notify(event.payload.message);
          if (event.kind === 'input_ready') {
            pendingInput.value = event.payload.message;
            pendingLore.value =
              event.payload.lore_admissions ??
              (event.payload.lore_injections || []).filter(
                (r: { source_ids?: string[] }) => r.source_ids?.at(-1) === event.payload.message.id,
              );
          }
          if (reading !== undefined) void holdDraft(reading);
          else void scroll();
          if (event.kind === 'error') error.value = turnError(event.payload.message);
        }
      },
      async () => {
        try {
          const settingsSync = syncTurnSettings();
          const { messages, head, revision } = openStory();
          const query = new URLSearchParams({ reader: 'true' });
          if (head && messages.at(-1)?.id === head) {
            query.set('after_message', head);
            query.set('base_revision', String(revision));
          }
          const [turn, result]: [TurnRecord, Session & { messages_after?: string }] = await Promise.all([
            api(`/turns/${id}?reader=true`),
            api(`/sessions/${sid}?${query}`),
          ]);
          if (!ownsTurn()) return;
          const { messages_after, ...updated } = result;
          if (messages_after) {
            if (messages_after !== head) throw Error('返回的阅读进度与当前分支不匹配，请重新打开对话。');
            updated.messages = updated.messages.length ? [...messages, ...updated.messages] : messages;
          }
          const restorePosition = captureReplyPosition();
          const completedReply = turn.status === 'committed' ? lastAssistant(updated.messages) : null;
          activeTurn.value = turn;
          draft.value = turn.draft;
          draftBreaks.value = turn.draft_breaks || [];
          busy.value = false;
          session.value = updated;
          await restorePosition(completedReply?.id, ownsTurn);
          if (!ownsTurn()) return;
          const summary = sessions.value.find((item) => item.id === sid);
          if (summary)
            Object.assign(summary, {
              revision: updated.revision,
              title: updated.title,
              persona: updated.persona,
            });
          await settingsSync;
          if (!ownsTurn()) return;
          // Install the committed session/revision before treating the composer
          // as the next turn. Failed continuations never consume its input.
          if (turnContinuation.finish(turn, token)) await send();
          else await refreshContextStats();
        } catch (e: any) {
          if (ownsTurn()) {
            turnContinuation.cancel();
            error.value = e.message;
            busy.value = false;
          }
        }
      },
    );
  }

  async function stop() {
    turnContinuation.cancel();
    if (activeTurn.value) await guarded(() => viewApi(`/turns/${currentTurn().id}/cancel?reader=true`, {}));
  }
  async function review(accept: boolean) {
    const sid = openStory().id,
      token = viewScope.current();
    await guarded(async () => {
      const turn: TurnRecord = await viewApi(`/turns/${currentTurn().id}/review?reader=true`, { accept });
      if (!viewScope.owns(token)) return;
      const sendNext = turnContinuation.finish(turn, token);
      const opening = openSession(sid),
        openingToken = viewScope.current();
      // openSession resets the old view's continuation. Its draft will be sent
      // only after both the reviewed story and its settings have been restored.
      sendAfterReview.value = sendNext;
      await Promise.all([opening, syncTurnSettings()]);
      if (!viewScope.owns(openingToken)) return;
      sendAfterReview.value = false;
      if (sendNext && session.value?.id === sid) await send();
    });
  }

  function detach() {
    sendAfterReview.value = false;
    events?.close();
    events = undefined;
    trace.value = [];
  }
  onScopeDispose(() => events?.close());

  return {
    activeTurn,
    draft,
    draftSegments,
    pendingInput,
    pendingLore,
    visiblePendingInput,
    pendingVisible,
    regeneratingId,
    rewriteExpanded,
    rewriteToggle,
    retryableTurn,
    pendingContinuation,
    canOfferResume,
    resumeBlocked,
    suggestRestart,
    retryStatus,
    inputOptionBlocker,
    regenerationNote,
    regenerationIncludeReply,
    canReferenceReply,
    latestReply,
    closeRewriteOptions,
    regenerateReply,
    retryTurn,
    variablePreferenceSaving,
    saveUpdateVariables,
    setEffort,
    send,
    stop,
    review,
    trace,
    editing,
    writeEnding,
    prepareStory,
    restoreTurn,
    clearTurn,
    detach,
    observe,
  };
}
