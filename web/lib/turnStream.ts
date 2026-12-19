import { responseData } from './storyPresentation';
import type { StoryRequestContextInput } from './types';

/** Events are replayable. A subscription belongs to one view, never global state. */
export interface TurnEvent {
  seq: number;
  kind: string;
  payload: Record<string, any>;
}
/** A row of the turn trace: a streamed event, or a script log added by the page. */
export type TraceEvent = Pick<TurnEvent, 'kind' | 'payload'>;

export type TurnContextInput = StoryRequestContextInput | 'new_window' | null;

export function turnContextInput(current: TurnContextInput, event: TurnEvent): TurnContextInput {
  if (event.kind === 'context_rollover' || event.kind === 'context_compacted') return 'new_window';
  if (event.kind === 'usage' && event.payload.context_input) return event.payload.context_input;
  return current;
}

/** A model step can become tool activity or be rejected after text was previewed. */
export function turnDraft(current: string, event: TurnEvent): string {
  if (typeof event.payload.text !== 'string') return current;
  if (event.kind === 'text_reset') return event.payload.text;
  return event.kind === 'text' ? current + event.payload.text : current;
}

export function eventCursor() {
  let sequence = 0;
  return (event: TurnEvent): boolean => {
    if (!Number.isSafeInteger(event.seq) || event.seq <= sequence) return false;
    sequence = event.seq;
    return true;
  };
}

export function requestScope() {
  let version = 0;
  return {
    enter: () => ++version,
    current: () => version,
    owns: (token: number) => token === version,
  };
}

export function observeTurn(
  id: string,
  owns: () => boolean,
  receive: (event: TurnEvent) => void,
  end: () => Promise<void>,
) {
  const stream = new EventSource(`/api/turns/${id}/events?reader=true`);
  const accept = eventCursor();
  let closed = false;
  let first = true;
  let pending: TurnEvent | undefined;
  let frame: number | undefined;
  function flush() {
    if (frame !== undefined) cancelAnimationFrame(frame);
    frame = undefined;
    const event = pending;
    pending = undefined;
    if (event && !closed && owns()) receive(event);
  }
  function close() {
    if (closed) return;
    closed = true;
    flush();
    stream.close();
  }
  stream.onmessage = (message) => {
    if (closed || !owns()) return;
    const event = responseData(JSON.parse(message.data)) as TurnEvent;
    if (!accept(event)) return;
    // Show the first fragment immediately. During replay a single browser frame can
    // contain hundreds of consecutive fragments, but only needs one DOM update.
    if (event.kind === 'text' && !first && !event.payload.breaks) {
      if (pending) event.payload.text = pending.payload.text + event.payload.text;
      pending = event;
      frame ??= requestAnimationFrame(flush);
      return;
    }
    flush();
    first = event.kind !== 'text';
    receive(event);
  };
  stream.addEventListener('end', () => {
    if (closed) return;
    flush();
    close();
    if (owns()) void end();
  });
  // EventSource handles transport reconnects using Last-Event-ID.
  return { close };
}
