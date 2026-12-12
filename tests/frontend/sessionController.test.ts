import { expect, it } from 'vitest';
import { createSessionController, createStoryComposer, StaleView } from '../../web/lib/sessionController';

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
