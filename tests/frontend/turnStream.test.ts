import { afterEach, expect, it, vi } from 'vitest';
import {
  eventCursor,
  observeTurn,
  requestScope,
  turnContextInput,
  turnDraft,
  type TurnContextInput,
  type TurnEvent,
} from '../../web/lib/turnStream';
import { auxiliaryLabels, latestAuxiliary } from '../../web/lib/kemini';

afterEach(() => vi.unstubAllGlobals());

it('keeps experimental records separate from prose and replaces them on response replay', () => {
  const parts = [{ kind: 'thinking', text: '<script>literal record</script>' }];
  const events: TurnEvent[] = [
    { seq: 1, kind: 'kemini_auxiliary', payload: { items: parts } },
    { seq: 2, kind: 'text', payload: { text: '正文' } },
  ];
  expect(events.reduce(turnDraft, '')).toBe('正文');
  expect(latestAuxiliary(events)).toEqual(parts);
  expect(auxiliaryLabels.thinking).toBe('显式思考');
  events.push({ seq: 3, kind: 'kemini_auxiliary', payload: { items: [] } });
  expect(latestAuxiliary(events)).toEqual([]);
  expect(latestAuxiliary([])).toEqual([]);
});

it('keeps old measurements out of the new window across event replay', () => {
  const accept = eventCursor();
  const sample = { request_number: 1, tokens: 120, context_limit: 1000, input_scope: 'request', delta: null };
  const first = { seq: 1, kind: 'usage', payload: { context_input: sample } };
  const rollover = { seq: 2, kind: 'context_rollover', payload: {} };
  const second = {
    seq: 3,
    kind: 'usage',
    payload: { context_input: { ...sample, request_number: 2, tokens: 40 } },
  };
  const compacted = { seq: 4, kind: 'context_compacted', payload: {} };
  let current: TurnContextInput = null;
  const states = [first, rollover, rollover, first, second, compacted, second]
    .filter(accept)
    .map((event) => (current = turnContextInput(current, event)));
  expect(states).toEqual([sample, 'new_window', second.payload.context_input, 'new_window']);
});

it('invalidates pending responses on every view transition', () => {
  const scope = requestScope(),
    first = scope.enter();
  expect(scope.owns(first)).toBe(true);
  const second = scope.enter();
  expect(scope.owns(first)).toBe(false);
  expect(scope.owns(second)).toBe(true);
});

it('replays tool preambles, rejected previews and terminal replacements without concatenating them', () => {
  const events: TurnEvent[] = [
    { seq: 1, kind: 'text', payload: { text: '先查找资料' } },
    { seq: 2, kind: 'text_reset', payload: { text: '' } },
    { seq: 3, kind: 'story_tool', payload: { name: 'read_state' } },
    { seq: 4, kind: 'text', payload: { text: '过早的正文' } },
    { seq: 5, kind: 'text_reset', payload: { text: '' } },
    { seq: 6, kind: 'text', payload: { text: '第一段' } },
    { seq: 7, kind: 'text', payload: { text: '第二段' } },
    { seq: 8, kind: 'text_reset', payload: { text: '脚本处理后的完整正文' } },
  ];
  const accept = eventCursor();
  const reconnect = [...events.slice(0, 6), ...events.slice(3)];
  expect(reconnect.filter(accept).reduce(turnDraft, '')).toBe('脚本处理后的完整正文');
  expect(events.reduce(turnDraft, '')).toBe('脚本处理后的完整正文');
});

it('batches replay within a frame and ignores stale chunks and end events after switching sessions', () => {
  const frames: FrameRequestCallback[] = [];
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => frames.push(callback));
  vi.stubGlobal('cancelAnimationFrame', vi.fn());
  let stream!: Source;
  class Source {
    constructor() {
      stream = this;
    }
    onmessage?: (event: { data: string }) => void;
    end?: () => void;
    close = vi.fn();
    addEventListener(_name: string, handler: () => void) {
      this.end = handler;
    }
  }
  vi.stubGlobal('EventSource', Source);
  const scope = requestScope();
  const token = scope.enter();
  let draft = '';
  const end = vi.fn(async () => {});
  const observer = observeTurn(
    'first',
    () => scope.owns(token),
    (event) => {
      draft = turnDraft(draft, event);
    },
    end,
  );
  const chunk = { data: JSON.stringify({ seq: 1, kind: 'text', payload: { text: '临时正文' } }) };
  stream.onmessage!(chunk);
  stream.onmessage!(chunk);
  expect(draft).toBe('临时正文');
  const send = (seq: number, text: string) =>
    stream.onmessage!({ data: JSON.stringify({ seq, kind: 'text', payload: { text } }) });
  send(2, '第一');
  send(2, '重复');
  send(3, '帧');
  expect(frames).toHaveLength(1);
  expect(draft).toBe('临时正文');
  frames.shift()!(0);
  expect(draft).toBe('临时正文第一帧');
  send(4, '迟到');
  scope.enter();
  frames.shift()!(1);
  stream.onmessage!({ data: JSON.stringify({ seq: 5, kind: 'text_reset', payload: { text: '' } }) });
  stream.end!();
  expect(draft).toBe('临时正文第一帧');
  expect(stream.close).toHaveBeenCalledOnce();
  expect(end).not.toHaveBeenCalled();
  observer.close();
});
