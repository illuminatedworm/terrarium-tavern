import { describe, expect, it } from 'vitest';
import { responseData, storyPresentation } from '../../web/lib/storyPresentation';
import {
  shareDocument,
  shareEntries,
  shareMessages,
  shareRangeLabel,
  shareRounds,
} from '../../web/lib/conversationShare';
import { orderedStoryContents, type VisualOutput } from '../../web/lib/visuals';

it('interleaves delivered graphics without remounting body blocks or guessing rewritten boundaries', () => {
  const first = '第一段正文。';
  const html = '<div><script>console.log("once")</script>完整的第二段界面</div>';
  const body = storyPresentation(`${first}\n\n${html}`, 'assistant', [first.length]).body;
  const output: VisualOutput = {
    specs: Array.from({ length: 3 }, () => ({
      root: 'root',
      elements: {},
      state: { selection: '', detail: '' },
    })),
    order: ['visual', 'story', 'visual', 'story', 'visual'],
  };
  const initial = orderedStoryContents(body, null);
  const loaded = orderedStoryContents(body, output);
  expect(loaded.unaligned).toBe(false);
  expect(loaded.items.map((item) => item.key)).toEqual([
    'visual-0',
    'content-0',
    'visual-1',
    'content-1',
    'content-2',
    'visual-2',
  ]);
  // Inserting graphics only adds new sibling keys; the existing iframe/prose
  // components and their complete source remain the same keyed nodes.
  expect(loaded.items.filter((item) => item.kind === 'content')).toEqual(initial.items);
  expect(loaded.items.filter((item) => item.kind === 'content').at(-1)).toMatchObject({
    content: { format: 'html', text: html },
  });
  const rewritten = storyPresentation('<div>整篇回调后的完整结果</div>', 'assistant').body;
  const fallback = orderedStoryContents(rewritten, output);
  expect(fallback.unaligned).toBe(true);
  expect(fallback.items.map((item) => item.key)).toEqual(['content-0', 'visual-0', 'visual-1', 'visual-2']);
  expect(fallback.items[0]).toMatchObject({ content: { text: '<div>整篇回调后的完整结果</div>' } });
});

// Like imported ST status interfaces: <head>/<body>, blank lines, indented CSS
// and script containing markup. Markdown's indented-code heuristic cuts this up.
const document = `<head>
<style>
:root { --accent: cyan; }

        * { box-sizing: border-box; }
        body { color: var(--accent); }
    </style>
    <script>
        const markup = '<div>not the panel root</div>';
        const state = getAllVariables().stat_data;
    </script>
</head>

<body>
    <div id="monitor">

        <div class="header">状态栏</div>
    </div>
</body>`;

describe('normalized story presentation data', () => {
  it('keeps HTML with optional descendant end tags and retains following narrative', () => {
    const html = '<table><tr><td>生命<td>45</table>';
    expect(storyPresentation(`前文。\n\n${html}\n后文。`, 'assistant')).toEqual({
      body: [
        { format: 'markdown', text: '前文。\n\n' },
        { format: 'html', text: html },
        { format: 'markdown', text: '\n后文。' },
      ],
      panel: [],
    });
  });
  it.each(['', 'html'])('keeps a complete HTML document from a %s fence intact', (lang) => {
    const source = `前文。\n\n\`\`\`${lang}\n${document}\n\`\`\`\n后文。`;
    const presentation = storyPresentation(source, 'assistant');
    expect(presentation.panel).toEqual([{ format: 'html', text: document }]);
    expect(presentation.body.every((part) => part.format === 'markdown')).toBe(true);
    const prose = presentation.body.map((part) => part.text).join('');
    expect(prose).toContain('前文。');
    expect(prose).toContain('后文。');
    expect(prose).not.toContain('box-sizing');
  });

  it('normalizes unfenced documents to the same HTML payload', () => {
    const presentation = storyPresentation(`前文。\n\n${document}\n后文。`, 'assistant');
    expect(presentation.panel).toEqual([{ format: 'html', text: document }]);
    expect(presentation.body.map((part) => part.text).join('')).toEqual('前文。\n\n\n后文。');
  });

  it('preserves a non-MVU raw document as HTML without selecting indented CSS or JS', () => {
    const plain = document.replace('getAllVariables().stat_data', '{}');
    expect(storyPresentation(plain, 'assistant')).toEqual({
      body: [{ format: 'html', text: plain }],
      panel: [],
    });
  });

  it('normalizes API and event message data without changing stored fields or variable values', () => {
    const marker = { id: 'removed', anchor_id: 'g', manually_removed: true };
    const state = { stat_data: { hp: 45, lore_injections: [marker] } };
    const message = {
      id: 'reply',
      role: 'assistant',
      raw: '原文',
      model: '模型文本',
      display: `\`\`\`html\n${document}\n\`\`\``,
      snapshot: { state, lore_injections: [marker] },
    };
    const source = { messages: [message], pending: { messages: [message] }, book: { entries: [message] } };
    const result = responseData(source);
    expect((result.messages[0] as any).presentation.panel).toEqual([{ format: 'html', text: document }]);
    expect((result.pending.messages[0] as any).presentation).toEqual(
      (result.messages[0] as any).presentation,
    );
    expect(result.messages[0]).toMatchObject({ ...message, snapshot: { state, lore_injections: [] } });
    expect((message as any).presentation).toBeUndefined();
    expect(result.messages[0].snapshot.state).toBe(state);
    expect(result.book).toBe(source.book);
  });

  it('respects a deliberately empty display produced by hiding rules', () => {
    const result = responseData({
      role: 'assistant',
      raw: '<initvar>hp: 45</initvar>',
      display: '',
      snapshot: {},
    });
    expect((result as any).presentation).toEqual({ body: [{ format: 'markdown', text: '' }], panel: [] });
  });

  it('preserves prose and every CSS-only HTML block without requiring an MVU script', () => {
    const first =
      '<style>.status{color:cyan}</style><div class="status">余额：{{format_message_variable::stat_data.Money}}</div>';
    const second = '<details><summary>属性</summary>生命：{{get_message_variable::stat_data.hp.0}}</details>';
    const source = `开头。\n\n\`\`\`html\n${first}\n\`\`\`\n\n中间。\n\n\`\`\`html\n${second}\n\`\`\`\n\n结尾。`;
    const view = storyPresentation(source, 'assistant');
    expect(view.panel).toEqual([]);
    expect(view.body.filter((part) => part.format === 'html').map((part) => part.text)).toEqual([
      first,
      second,
    ]);
    expect(
      view.body
        .filter((part) => part.format === 'markdown')
        .map((part) => part.text)
        .join(''),
    ).toMatch(/开头。[\s\S]*中间。[\s\S]*结尾。/);
  });

  it('shares only the reading text of the chosen rounds under the chosen form of address', () => {
    const message = (id: string, role: string, parent: string | null, display: string, extra = {}) => ({
      id,
      role,
      parent,
      raw: display,
      display,
      snapshot: {},
      ...extra,
    });
    const { messages } = responseData({
      messages: [
        message('g', 'assistant', null, '欢迎，{{user}}。'),
        message('u1', 'user', 'g', '我是阿明。'),
        message('r1', 'assistant', 'u1', `阿明推门。\n\n\`\`\`html\n${document}\n\`\`\``, {
          retrieval_query: '检索线索原文',
          auxiliary: [{ text: '生成附属记录' }],
        }),
        message('u2', 'user', 'r1', '第二轮'),
        message('r2', 'assistant', 'u2', '第二轮回复'),
      ],
    });
    const session = { persona: '阿明', card_data: { document: { name: '星' } }, messages };
    const rounds = shareRounds(messages);
    expect(rounds.map((round) => round.label)).toEqual(['第 1 轮', '第 2 轮', '第 3 轮']);
    expect(shareRangeLabel(rounds, 1, 3)).toBe('共 3 轮');
    expect(shareRangeLabel(rounds, 1, 1)).toBe('第 1 轮');
    const names = { alias: '旅人', character: '星' };
    const entries = shareEntries(shareMessages(rounds, 1, 2), session, names);
    expect(entries.map((entry) => entry.speaker)).toEqual(['星', '旅人', '星']);
    expect(shareEntries(shareMessages(rounds, 1, 2, true), session, names)).toEqual([entries[0], entries[2]]);
    const html = shareDocument({
      title: '星',
      portrait: '',
      range: shareRangeLabel(rounds, 1, 2),
      css: '',
      messages: entries.map((entry) => ({ ...entry, html: entry.parts.map((part) => part.text).join('') })),
    });
    expect(html).toContain("default-src 'none'");
    expect(html).toContain('第 1–2 轮');
    expect(html).toMatch(/欢迎，旅人。[\s\S]*我是旅人。[\s\S]*旅人推门。/);
    // The MVU status panel, internal records and the real persona name stay out.
    for (const hidden of ['stat_data', '检索线索原文', '生成附属记录', '阿明', '第二轮']) {
      expect(html).not.toContain(hidden);
    }
  });
});
