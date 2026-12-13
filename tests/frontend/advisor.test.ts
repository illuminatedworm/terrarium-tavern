import { describe, expect, it } from 'vitest';
import { advisorOffers, advisorRunning, eventCursor, type AdvisorRun } from '../../web/lib/advisor';
import { createStoryComposer } from '../../web/lib/sessionController';

describe('advisor observation', () => {
  it('deduplicates replayed SSE events without dropping the next event', () => {
    const cursor = eventCursor();
    const event = (seq: number) => ({ seq, kind: 'text', payload: { text: '片段' } });
    expect(cursor.accept(event(3))).toBe(true);
    expect(cursor.accept(event(3))).toBe(false);
    expect(cursor.accept(event(2))).toBe(false);
    expect(cursor.accept(event(4))).toBe(true);
    expect(eventCursor().accept(event(1))).toBe(true);
  });
  it('does not treat a recoverable stopped consultation as running', () => {
    expect(advisorRunning({ status: 'running' } as AdvisorRun)).toBe(true);
    expect(advisorRunning({ status: 'queued' } as AdvisorRun)).toBe(true);
    expect(advisorRunning({ status: 'error', resumable: true } as AdvisorRun)).toBe(false);
    expect(advisorRunning(null)).toBe(false);
  });
  it('applies a story input option to the in-story and OOC drafts separately', () => {
    const call = (id: string, name: string, args: object) => ({
      role: 'assistant',
      content: '',
      tool_calls: [{ id, function: { name, arguments: JSON.stringify(args) } }],
    });
    const result = (id: string, body: object) => ({
      role: 'tool',
      tool_call_id: id,
      content: JSON.stringify(body),
    });
    const offers = advisorOffers([
      call('a', 'offer_inputs', { options: ['推门进去'] }),
      result('a', { shown: true }),
      call('b', 'offer_titles', { titles: ['雨夜'], request_ref: 'Q2' }),
      result('b', { error: '参数无效' }),
      call('c', 'offer_inputs', {
        options: [{ text: ' 等一等。 ', ooc: ' 切到船长视角。 ' }, { ooc: '只写这一轮。' }],
      }),
      result('c', { shown: true }),
    ]);
    expect(offers.titles).toEqual([]);
    const composer = createStoryComposer();
    composer.input.value = '我敲了敲门。';
    composer.ooc.value = '保留悬念。';
    composer.appendInputOption(offers.inputs[0]);
    expect(composer.oocOpen.value).toBe(false);
    composer.appendInputOption(offers.inputs[1]);
    expect(composer.oocOpen.value).toBe(true);
    composer.appendInputOption(offers.inputs[2]);
    expect(composer.input.value).toBe('我敲了敲门。\n推门进去\n等一等。');
    expect(composer.ooc.value).toBe('保留悬念。\n切到船长视角。\n只写这一轮。');
  });
});
