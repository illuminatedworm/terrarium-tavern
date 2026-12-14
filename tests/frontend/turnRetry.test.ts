import { effectScope, nextTick, ref } from 'vue';
import { expect, it, vi } from 'vitest';
import { useStoryReader } from '../../web/composables/useStoryReader';
import { useStoryTurns } from '../../web/composables/useStoryTurns';
import * as transport from '../../web/lib/api';
import {
  createSessionController,
  createStoryComposer,
  createTurnControls,
} from '../../web/lib/sessionController';
import type { Session, TurnRecord } from '../../web/lib/types';
import { canRetryTurn, createTurnContinuation, resumeBlocker } from '../../web/lib/turnRetry';

it('submits the saved retry separately from the next draft and ignores acceptance after navigation', async () => {
  const scope = effectScope();
  const viewScope = createSessionController();
  const storyComposer = createStoryComposer();
  const turnControls = createTurnControls();
  const session = ref<Session | null>(null);
  const busy = ref(false);
  const failed = {
    id: 'old-turn',
    status: 'error',
    resumable: true,
    draft: '',
    request: {
      mode: 'send',
      operation_id: 'original',
      expected_revision: 3,
      text: '上次发言',
      ooc: '上次要求',
    },
  } as TurnRecord;
  let finish!: (value: TurnRecord) => void;
  const post = vi.spyOn(transport, 'api').mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  try {
    const turns = scope.run(() =>
      useStoryTurns(
        {
          session,
          viewScope,
          busy,
          openStory: () => session.value!,
          error: ref(''),
          guarded: (action) => action(),
          refreshContextStats: vi.fn(),
        },
        {
          storyComposer,
          turnControls,
          sessions: ref([]),
          reader: useStoryReader(),
          context: { beginTurn: vi.fn(), observeUsage: vi.fn() },
          loadingId: () => undefined,
          contextBusy: ref(false),
          savingStorySettings: ref(false),
          modelSaving: ref(false),
          channelModelsReady: ref(true),
          syncTurnSettings: vi.fn(),
          openSession: vi.fn(),
        },
      ),
    )!;
    session.value = {
      id: 'first',
      channel_origin: 'standard',
      revision: 3,
      turns: [failed],
      messages: [],
    } as unknown as Session;
    turns.restoreTurn(failed);
    await nextTick();
    storyComposer.input.value = '自动接发草稿';
    await turns.send();
    expect(post).not.toHaveBeenCalled();
    const sending = turns.retryTurn(true);
    expect(post).toHaveBeenCalledWith(
      '/sessions/first/turns',
      expect.objectContaining({
        expected_revision: 3,
        resume_turn_id: failed.id,
        text: '上次发言',
        ooc: '上次要求',
        operation_id: expect.not.stringMatching(/^original$/),
      }),
    );
    viewScope.enter();
    turns.detach();
    session.value = { ...session.value, id: 'second', turns: [] };
    turns.clearTurn();
    busy.value = false;
    storyComposer.input.value = '另一段对话';
    finish({ ...failed, id: 'resumed', status: 'queued' });
    await sending;
    expect(turns.activeTurn.value).toBeNull();
    expect(turns.pendingContinuation.value).toBeNull();
    expect(storyComposer.input.value).toBe('另一段对话');
    storyComposer.select('first');
    expect(storyComposer.input.value).toBe('自动接发草稿');
  } finally {
    post.mockRestore();
    scope.stop();
  }
});

it('keeps failed input retryable after settings edits, but not after moving branches or a newer turn', () => {
  const turn = { id: 'failed', status: 'error', retry_head: 'greeting', request: { expected_revision: 0 } };
  const session = { revision: 2, head: 'greeting', turns: [{ id: 'failed' }] };
  expect(canRetryTurn(turn, session)).toBe(true);
  expect(canRetryTurn(turn, { ...session, head: 'another-branch' })).toBe(false);
  expect(canRetryTurn(turn, { ...session, turns: [{ id: 'newer' }] })).toBe(false);
  const resumable = {
    resumable: true,
    request: { operation_id: 'original', expected_revision: 2, allow_content_edit: true },
  };
  const current = session;
  // Changed authorization or settings block continuing with a visible reason,
  // never by quietly turning the continuation into a fresh start.
  expect(resumeBlocker(resumable, current, { allow_content_edit: true })).toBeNull();
  expect(resumeBlocker(resumable, { ...current, revision: 3 }, { allow_content_edit: true })).toContain(
    '会话设置已变更',
  );
  expect(resumeBlocker(resumable, current, { allow_content_edit: false })).toContain('授权已改变');
});

it('releases the next input once after its matching commit, retaining review and blocking failed or stale work', () => {
  const continuation = createTurnContinuation();
  continuation.start('resumed', 1);
  expect(continuation.finish({ id: 'resumed', status: 'awaiting_review' }, 1)).toBe(false);
  expect(continuation.pending.value).toEqual({ turnId: 'resumed', view: 1 });
  expect(continuation.finish({ id: 'another', status: 'committed' }, 1)).toBe(false);
  expect(continuation.finish({ id: 'resumed', status: 'committed' }, 1)).toBe(true);
  expect(continuation.finish({ id: 'resumed', status: 'committed' }, 1)).toBe(false);
  expect(continuation.pending.value).toBeNull();
  continuation.start('failed', 1);
  expect(continuation.finish({ id: 'failed', status: 'error' }, 1)).toBe(false);
  expect(continuation.pending.value).toBeNull();
  continuation.start('cancelled', 1);
  continuation.cancel();
  expect(continuation.finish({ id: 'cancelled', status: 'committed' }, 1)).toBe(false);
  continuation.start('new-view', 2);
  expect(continuation.finish({ id: 'new-view', status: 'committed' }, 1)).toBe(false);
  expect(continuation.pending.value).toEqual({ turnId: 'new-view', view: 2 });
});
