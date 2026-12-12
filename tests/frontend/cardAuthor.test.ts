import { describe, expect, it, vi } from 'vitest';
import {
  cardName,
  draftReview,
  editorTimeline,
  type EditorCard,
  type EditorMessage,
  type EditorRun,
} from '../../web/lib/cardAuthor';
import { previewCardData, previewLore } from '../../web/lib/cardPreview';
import { createFormDraft } from '../../web/lib/formDraft';

const run = (id: string, status = 'completed'): EditorRun => ({
  id,
  status,
  request: { text: '要求' },
  response: '',
  error: null,
});
const message = (ref: string, role: string, run: string): EditorMessage => ({ ref, role, run, content: ref });
const keys = (messages: EditorMessage[], runs: EditorRun[]) =>
  editorTimeline(messages, runs).map((item) => item.key);

describe('editor conversation chronology', () => {
  it('places each run immediately above its own assistant reply, even when text repeats', () => {
    const messages = [
      message('H1', 'user', 'a'),
      message('H2', 'assistant', 'a'),
      message('H3', 'user', 'b'),
      message('H4', 'assistant', 'b'),
    ];
    expect(keys(messages, [run('a'), run('b')])).toEqual([
      'message:H1',
      'run:a',
      'message:H2',
      'message:H3',
      'run:b',
      'message:H4',
    ]);
  });
  it('keeps cancelled, failed and resumed attempts in their original exchange', () => {
    const messages = [
      message('H1', 'user', 'a'),
      message('H2', 'assistant', 'c'),
      message('H3', 'user', 'd'),
      message('H4', 'assistant', 'd'),
    ];
    const runs = [
      run('a', 'cancelled'),
      { ...run('b', 'error'), request: { text: '', resume_run_id: 'a' } },
      { ...run('c'), request: { text: '', resume_run_id: 'b' } },
      run('d'),
    ];
    expect(keys(messages, runs)).toEqual([
      'message:H1',
      'run:a',
      'run:b',
      'run:c',
      'message:H2',
      'message:H3',
      'run:d',
      'message:H4',
    ]);
  });
  it('retains live runs without an answer and older messages without a matching run', () => {
    const messages = [message('H1', 'assistant', 'legacy'), message('H2', 'user', 'live')];
    expect(keys(messages, [run('live', 'running')])).toEqual(['message:H1', 'message:H2', 'run:live']);
    expect(keys([], [run('resume', 'running')])).toEqual(['run:resume']);
  });
  it('does not duplicate process records for multiple messages owned by one run', () => {
    const messages = [
      message('H1', 'user', 'a'),
      message('H2', 'assistant', 'a'),
      message('H3', 'assistant', 'a'),
    ];
    expect(keys(messages, [run('a')])).toEqual(['message:H1', 'run:a', 'message:H2', 'message:H3']);
    expect(messages.map((item) => item.ref)).toEqual(['H1', 'H2', 'H3']);
  });
});

describe('current draft reading preview', () => {
  it('keeps the original revision of a restored form through further edits until explicitly discarded', () => {
    let saved: string | null = null;
    vi.stubGlobal('sessionStorage', {
      getItem: () => saved,
      setItem: (_key: string, value: string) => {
        saved = value;
      },
      removeItem: () => {
        saved = null;
      },
    });
    try {
      const restore = vi.fn();
      const first = createFormDraft('card', 0, restore);
      first.write({ document: { name: '本地修改' } });
      const reopened = createFormDraft('card', 1, restore);
      expect(restore).toHaveBeenCalledWith({ document: { name: '本地修改' }, revision: 0 });
      expect(reopened.conflict.value).toBe(true);
      reopened.write({ document: { name: '继续编辑' } });
      const restored = createFormDraft('card', 1, restore);
      expect(restored.revision.value).toBe(0);
      restored.reset(1);
      expect(saved).toBeNull();
      expect(restored.conflict.value).toBe(false);
      expect(restored.revision.value).toBe(1);
    } finally {
      vi.unstubAllGlobals();
    }
  });
  it('keeps portrait-only changes visible through save, removal and undo', () => {
    const card: EditorCard = {
      ref: 'C1',
      card: 'saved-card',
      kind: 'draft',
      document: { name: '雾港' },
      base_document: { name: '雾港' },
      source: { container: 'json' },
      base_revision: 0,
      brief: '',
      portrait_changed: false,
    };
    expect(draftReview(card)).toMatchObject({ count: 0, status: '与已保存版本一致' });
    card.source = { container: 'png', original: 'portrait' };
    card.portrait_changed = true;
    expect(draftReview(card)).toEqual({ changes: [], count: 1, status: '独立草稿 · 有未保存修改' });
    expect(draftReview(card, true)).toMatchObject({ count: 1, status: '本轮未完成版本' });
    card.portrait_changed = false; // Saved portrait becomes the library baseline.
    expect(draftReview(card)).toMatchObject({ count: 0, status: '与已保存版本一致' });
    const saved = structuredClone(card);
    card.source = { container: 'json', original: null };
    card.portrait_changed = true;
    expect(draftReview(card)).toEqual({ changes: [], count: 1, status: '独立草稿 · 有未保存修改' });
    expect(draftReview(saved)).toMatchObject({ count: 0, status: '与已保存版本一致' });
    // A library worldbook draft has no card ID but a saved target of its own.
    const book = {
      ...structuredClone(saved),
      card: null,
      worldbook: 'book',
      document: {},
      base_document: {},
    };
    expect(draftReview(book)).toMatchObject({ count: 0, status: '与已保存版本一致' });
    expect(cardName(book)).toBe('未命名世界书');
  });

  it('uses the current wrapped document and preserves complete object-style worldbook entries', () => {
    const entry = {
      comment: '灯塔',
      content: '长篇设定\n'.repeat(500) + '完整末尾',
      enabled: true,
      constant: true,
      extensions: { terrarium: { purpose: 'mvu_rules' } },
    };
    const document = {
      name: '旧的顶层镜像',
      spec: 'chara_card_v2',
      data: { name: '当前草稿', character_book: { entries: { 'key/a': entry } } },
    };
    const before = JSON.stringify(document);
    expect(previewCardData(document).name).toBe('当前草稿');
    expect(previewLore(document)).toEqual([
      {
        key: 'key/a',
        title: '灯塔',
        content: entry.content,
        enabled: true,
        stateLabel: '',
        trigger: '常驻',
        purpose: 'mvu_rules',
        purposeLabel: 'MVU 变量规则',
        keywords: [],
      },
    ]);
    expect(JSON.stringify(document)).toBe(before);
  });
  it('handles absent books, legacy switches, names and normalized extension overrides', () => {
    expect(previewLore({ character_book: null })).toEqual([]);
    expect(previewCardData({ name: '原卡', data: { name: '额外信息' } }).name).toBe('原卡');
    expect(
      previewLore({
        character_book: {
          entries: [
            {
              name: '停用项',
              disable: true,
              key: ['雾港'],
              content: '保留正文',
              extensions: { content: null },
            },
            { content: '默认标题', constant: false, extensions: { constant: true, enabled: false } },
          ],
        },
      }),
    ).toMatchObject([
      { title: '停用项', enabled: false, keywords: ['雾港'], content: '保留正文' },
      { title: '条目 2', enabled: false, trigger: '常驻' },
    ]);
  });
});
