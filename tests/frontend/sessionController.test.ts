import { effectScope, nextTick, reactive } from 'vue';
import { expect, it } from 'vitest';
import {
  createSessionController,
  createStoryComposer,
  StaleView,
  useSessionOptions,
} from '../../web/lib/sessionController';

it('merges advisor preferences without discarding unsaved identity or a newer local edit', async () => {
  const story = reactive({
    persona: '旅人',
    persona_data: { description: '原描述', name: '旅人' },
    policy: null,
    turn_preference: '',
  });
  const scope = effectScope();
  const form = scope.run(() => useSessionOptions(() => story))!;
  try {
    form.draft.value.description = '新描述';
    story.turn_preference = '保留悬念';
    await nextTick();
    expect(form.draft.value.turn_preference).toBe('保留悬念');
    expect(form.changes.value).toEqual({ persona_data: { name: '旅人', description: '新描述' } });
    const submitted = form.changes.value;
    form.draft.value.description = '提交后继续编辑';
    form.draft.value.turn_preference = '本地草稿';
    Object.assign(story, submitted, { turn_preference: '更新后的偏好' });
    await nextTick();
    expect(form.preferenceChanged.value).toBe(true);
    expect(form.changes.value).toEqual({
      persona_data: { name: '旅人', description: '提交后继续编辑' },
      turn_preference: '本地草稿',
    });
    form.discard();
    expect(form.draft.value.turn_preference).toBe('更新后的偏好');
    expect(form.changes.value).toEqual({});
  } finally {
    scope.stop();
  }
});

it('isolates unsent story instructions and clears only the draft whose send was accepted', () => {
  const composer = createStoryComposer();
  composer.select('first');
  composer.input.value = '继续';
  composer.ooc.value = ' 第一段剧情的隐藏说明 ';
  composer.regenerateNote.value = '第一段剧情的重写要求';
  composer.select();
  composer.select('second');
  expect([composer.input.value, composer.ooc.value, composer.regenerateNote.value]).toEqual(['', '', '']);
  composer.input.value = '继续';
  composer.ooc.value = '另一段剧情';
  composer.sent('first', '继续', '第一段剧情的隐藏说明');
  expect(composer.input.value).toBe('继续');
  composer.select('first');
  expect([composer.input.value, composer.ooc.value, composer.regenerateNote.value]).toEqual([
    '',
    '',
    '第一段剧情的重写要求',
  ]);
  composer.select('second');
  expect(composer.ooc.value).toBe('另一段剧情');
});

it('rejects late mutations before they can overwrite the new session', async () => {
  let complete: (value: unknown) => void = () => {};
  const controller = createSessionController(
    () =>
      new Promise((resolve) => {
        complete = resolve;
      }),
  );
  controller.enter();
  const request = controller.request('/sessions/old/options', {}, 'PUT');
  const rejected = expect(request).rejects.toBeInstanceOf(StaleView);
  controller.enter();
  complete({ id: 'old' });
  await rejected;

  const failed = createSessionController(async () => {
    throw Error('旧会话错误');
  });
  const response = failed.request('/sessions/old/options');
  failed.enter();
  await expect(response).rejects.toBeInstanceOf(StaleView);
});

it('accepts a response that still belongs to its originating view', async () => {
  const controller = createSessionController(async () => ({ id: 'current' }));
  controller.enter();
  expect(await controller.request('/sessions/current')).toEqual({ id: 'current' });
});
