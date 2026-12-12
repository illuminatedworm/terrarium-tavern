import { visibleLoreData } from './loreRecords';
import { previewCardData } from './cardPreview';
import { parseStoryDisplay } from '../../compat/presentation';
import { snapshotMacros } from '../../compat/variable-macros';
import { STORY_SEGMENT_SEPARATOR, splitStorySegments } from './storySegments';
import type { StoryContent, StoryPresentation } from '../../compat/presentation';
export type { StoryContent, StoryPresentation } from '../../compat/presentation';

/** The card name shown for a message: its snapshot's card, else the session card. */
export function messageCharacter(message: any, session: any): string {
  const card = typeof session.card_data === 'string' ? JSON.parse(session.card_data) : session.card_data;
  const document = message.snapshot?.content?.document || card?.document || {};
  const data = previewCardData(document);
  return data.nickname || data.name || '';
}

/** Display parts with the same macro expansion the reader shows. `persona`
 * overrides {{user}}, so a shared copy can use another form of address. */
export function messageContents(
  message: any,
  session: any,
  { panel = false, persona = session.persona || '用户' } = {},
): StoryContent[] {
  const parts = (panel ? message.presentation?.panel : message.presentation?.body) || [
    { format: 'markdown', text: message.raw || '' },
  ];
  const character = messageCharacter(message, session);
  return parts.map((part: StoryContent) => ({
    ...part,
    text: snapshotMacros(part.text, message.snapshot?.state, message.snapshot?.scopes)
      .replace(/\{\{user\}\}/gi, () => persona)
      .replace(/\{\{char\}\}/gi, () => character),
  }));
}

/** Copy keeps the literal Markdown prose and leaves card interfaces behind. */
export function copyableText(message: any, session: any): string {
  return messageContents(message, session)
    .filter((part) => part.format === 'markdown')
    .map((part) => part.text)
    .join('')
    .trim();
}

/** Normalize imported display formats once, at the response-data boundary.
 * An extracted HTML document must never go through Markdown a second time.
 * raw/model/display remain lossless source fields for editing and export.
 */
export function createPresentationCache(limit = 16 * 1024 * 1024, entries = 128) {
  const cache = new Map<string, { value: StoryPresentation; size: number }>();
  let size = 0;
  return (text: string, role = 'assistant', breaks: readonly number[] = []) => {
    const key = role + '\0' + breaks.join(',') + '\0' + text;
    const hit = cache.get(key);
    if (hit) {
      cache.delete(key);
      cache.set(key, hit);
      return hit.value;
    }
    const value: StoryPresentation = { body: [], panel: [] };
    for (const [index, segment] of splitStorySegments(text, breaks).entries()) {
      const parsed = parseStoryDisplay(segment, role);
      if (index) value.body.push({ format: 'markdown', text: STORY_SEGMENT_SEPARATOR, segmentBreak: true });
      value.body.push(...parsed.body);
      value.panel.push(...parsed.panel);
    }
    for (const part of [...value.body, ...value.panel]) Object.freeze(part);
    Object.freeze(value.body);
    Object.freeze(value.panel);
    Object.freeze(value);
    const cost =
      2 * (key.length + [...value.body, ...value.panel].reduce((n, part) => n + part.text.length, 0));
    if (cost <= limit) {
      cache.set(key, { value, size: cost });
      size += cost;
      while (size > limit || cache.size > entries) {
        const oldest = cache.keys().next().value!;
        size -= cache.get(oldest)!.size;
        cache.delete(oldest);
      }
    }
    return value;
  };
}
export const storyPresentation = createPresentationCache();

export function responseData<T>(value: T): T {
  return visibleLoreData(value, (item) => {
    if (typeof item.raw === 'string' && typeof item.display === 'string' && item.snapshot && item.role) {
      return {
        ...item,
        presentation: storyPresentation(item.display, item.role, item.story_segments?.display),
      };
    }
    return item;
  });
}
