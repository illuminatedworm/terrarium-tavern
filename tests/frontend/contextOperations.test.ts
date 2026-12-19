import { createRenderer, defineComponent, h, nextTick, provide, reactive, ref, ssrContextKey } from 'vue';
import { createSessionController, storyEditsKey, useStoryEdits } from '../../web/lib/sessionController';
import { describe, expect, it, vi } from 'vitest';
import { useContextOperations } from '../../web/composables/useContextOperations';
import StoryNotes from '../../web/components/story/StoryNotes.vue';
import type { Session } from '../../web/lib/types';

const request = vi.hoisted(() => vi.fn());
vi.mock('../../web/lib/api', () => ({ api: request }));
const renderer = createRenderer<any, any>({
  patchProp() {},
  insert() {},
  remove() {},
  createElement: () => ({}),
  createText: () => ({}),
  createComment: () => ({}),
  setText() {},
  setElementText() {},
  parentNode: () => null,
  nextSibling: () => null,
});
describe('context operation completion', () => {
  it('reuses the saved handoff without sending text and discards stale reads', async () => {
    const reads: { resolve: (value: any) => void; reject: (reason: Error) => void }[] = [];
    request.mockReset();
    request.mockImplementation((url, body) =>
      url.endsWith('/new-context?changes_only=true')
        ? Promise.resolve({ id: 'story', revision: body.expected_revision + 1, window: { start: 2 } })
        : new Promise((resolve, reject) => reads.push({ resolve, reject })),
    );
    const props = reactive({
      session: {
        id: 'story',
        revision: 1,
        messages: [{}, {}, {}],
        snapshot: { story: { plot: { text: '大纲' } } },
      } as unknown as Session,
      active: true,
      disabled: false,
    });
    let panel: any;
    const visible = ref(true);
    const accept = vi.fn();
    // Mount just the handlers, with a story owner that outlives the notes panel.
    const notesPanel = defineComponent({
      setup() {
        panel = (StoryNotes as any).setup(props, { expose() {}, emit: vi.fn() });
        return () => null;
      },
    });
    const app = renderer.createApp(
      defineComponent({
        setup() {
          provide(
            storyEditsKey,
            useStoryEdits(() => props.session, createSessionController(), accept, vi.fn()),
          );
          return () => (visible.value ? h(notesPanel) : null);
        },
      }),
    );
    app.provide(ssrContextKey, {});
    app.mount({});
    const notes = (text: string) => ({ handoff: { text }, notes: [] });
    try {
      props.session = { ...props.session, revision: 2 };
      await nextTick();
      reads.shift()!.resolve(notes('## 当前交接\n- 旧版本'));
      await nextTick();
      expect(panel.records.value).toBeNull();
      await panel.newWindow();
      expect(
        request.mock.calls.filter((call) => call[0].endsWith('/new-context?changes_only=true')),
      ).toHaveLength(0);
      reads.shift()!.resolve(notes('## 当前交接\n- 新版本'));
      await nextTick();
      expect(panel.records.value.handoff.text).toContain('新版本');
      expect(panel.keepRecent.value).toBe(2);
      panel.keepRecent.value = 1;
      const write = panel.newWindow();
      const writes = request.mock.calls.filter((call) => call[0].endsWith('/new-context?changes_only=true'));
      expect(writes).toHaveLength(1);
      expect(writes[0][1]).toEqual({ expected_revision: 2, keep_recent: 1 });
      await write;
      expect(accept).toHaveBeenCalledWith({
        ...props.session,
        revision: 3,
        snapshot: { story: { plot: { text: '大纲' }, window: { start: 2 } } },
      });
      props.active = false;
      props.session = { ...props.session, revision: 3 };
      await nextTick();
      expect(reads).toHaveLength(0);
      props.active = true;
      await nextTick();
      const displayed = panel.records.value;
      expect(displayed.handoff.text).toContain('新版本');
      expect(panel.loading.value).toBe(true);
      expect(panel.canSwitch.value).toBe(false);
      reads.shift()!.reject(new Error('读取失败'));
      await nextTick();
      expect(panel.error.value).toBe('读取失败');
      expect(panel.records.value).toBe(displayed);
      expect(panel.canSwitch.value).toBe(false);
      await panel.newWindow();
      expect(
        request.mock.calls.filter((call) => call[0].endsWith('/new-context?changes_only=true')),
      ).toHaveLength(1);
      const retry = panel.refreshNotes();
      expect(panel.records.value).toBe(displayed);
      reads.shift()!.resolve(notes('## 当前交接\n- 已更新'));
      await retry;
      expect(panel.canSwitch.value).toBe(true);
      let finish!: (value: unknown) => void;
      request.mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finish = resolve;
          }),
      );
      const closingWrite = panel.newWindow();
      visible.value = false;
      await nextTick();
      finish({ id: 'story', revision: 4 });
      await closingWrite;
      expect(accept).toHaveBeenLastCalledWith({ ...props.session, revision: 4 });
      props.session = { ...props.session, id: 'other', revision: 0 };
      visible.value = true;
      await nextTick();
      expect(panel.records.value).toBeNull();
      expect(panel.canSwitch.value).toBe(false);
      reads.shift()!.resolve(notes('其他对话交接'));
      await nextTick();
      expect(panel.records.value.handoff.text).toBe('其他对话交接');
    } finally {
      app.unmount();
    }
  });

  it('keeps controls locked until the completed operation has installed its new revision', async () => {
    const session = ref({ id: 'story', channel_origin: 'chatgpt', revision: 1 });
    let finish!: (value: any) => void;
    let operations!: ReturnType<typeof useContextOperations>;
    request.mockReset();
    request.mockImplementation((url: string) =>
      url.endsWith('context-operation')
        ? Promise.resolve({ id: 'op', status: 'completed' })
        : new Promise((resolve) => {
            finish = resolve;
          }),
    );
    const app = renderer.createApp(
      defineComponent({
        setup() {
          operations = useContextOperations(
            () => session.value,
            (value) => {
              session.value = value;
            },
          );
          return () => null;
        },
      }),
    );
    app.mount({});
    await nextTick();
    expect(operations.busy.value).toBe(true);
    await operations.start('enable_local');
    expect(request).toHaveBeenCalledTimes(2);
    finish({ ...session.value, revision: 2, context_strategy: 'openai_compact' });
    await nextTick();
    expect(operations.busy.value).toBe(false);
    expect(session.value.revision).toBe(2);
    app.unmount();
  });

  it('refreshes an immediately completed switch without a polling loop', async () => {
    const session = ref({
      id: 'short-story',
      channel_origin: 'chatgpt',
      revision: 1,
    });
    let operations!: ReturnType<typeof useContextOperations>;
    request.mockReset();
    request.mockImplementation(async (url: string) => {
      if (url.endsWith('context-operation')) return null;
      if (url.endsWith('context-operations'))
        return { id: 'direct-switch', status: 'completed', converted: false };
      return { ...session.value, revision: 2, context_strategy: 'openai_compact' };
    });
    const app = renderer.createApp(
      defineComponent({
        setup() {
          operations = useContextOperations(
            () => session.value,
            (value) => {
              session.value = value;
            },
          );
          return () => null;
        },
      }),
    );
    app.mount({});
    await nextTick();
    await operations.start('enable_compact');
    expect(session.value.revision).toBe(2);
    expect(operations.busy.value).toBe(false);
    expect(request.mock.calls.map((call) => call[0])).toEqual([
      '/sessions/short-story/context-operation',
      '/sessions/short-story/context-operations',
      '/sessions/short-story?reader=true',
    ]);
    app.unmount();
  });

  it('keeps a late context operation result from replacing the newly selected session', async () => {
    const session = ref({ id: 'old', channel_origin: 'chatgpt', revision: 1 });
    let complete!: (value: any) => void;
    request.mockReset();
    request.mockImplementation((url: string) => {
      if (url === '/sessions/old/context-operation')
        return new Promise((resolve) => {
          complete = resolve;
        });
      if (url.endsWith('context-operation')) return Promise.resolve(null);
      throw new Error('Stale operation must not fetch or replace a session');
    });
    let operations!: ReturnType<typeof useContextOperations>;
    const updated = vi.fn();
    const app = renderer.createApp(
      defineComponent({
        setup() {
          operations = useContextOperations(() => session.value, updated);
          return () => null;
        },
      }),
    );
    app.mount({});
    session.value = { ...session.value, id: 'new' };
    await nextTick();
    complete({ id: 'old-op', status: 'completed' });
    await nextTick();
    expect(updated).not.toHaveBeenCalled();
    expect(operations.operation.value).toBeNull();
    expect(operations.busy.value).toBe(false);
    app.unmount();
  });

  it('refreshes a completed session once without restarting polling on equivalent identity', async () => {
    const session = ref({ id: 'story', channel_origin: 'chatgpt', revision: 1 });
    request.mockReset();
    request.mockImplementation(async (url: string) => {
      if (request.mock.calls.length > 8) throw new Error('Unexpected polling loop');
      return url.endsWith('context-operation')
        ? { id: 'operation', status: 'completed' }
        : { ...session.value, revision: 2 };
    });
    const app = renderer.createApp(
      defineComponent({
        setup() {
          useContextOperations(
            () => session.value,
            (value) => {
              session.value = value;
            },
          );
          return () => null;
        },
      }),
    );
    app.mount({});
    for (let i = 0; i < 6; i++) await nextTick();
    expect(session.value.revision).toBe(2);
    expect(request.mock.calls.map((call) => call[0])).toEqual([
      '/sessions/story/context-operation',
      '/sessions/story?reader=true',
    ]);
    app.unmount();
  });
});
