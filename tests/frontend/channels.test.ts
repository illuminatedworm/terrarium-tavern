import { describe, expect, it } from 'vitest';
import {
  blankChannelProfile,
  channelProviders,
  providerChannel,
  storyProfileKey,
} from '../../web/lib/channels';
import type { ModelProfile, Provider } from '../../web/lib/settingsDocument';
import { modelProfileTarget } from '../../web/lib/modelConnections';

const providers: Provider[] = [
  {
    id: 'api',
    name: 'OpenAI API Key',
    base_url: 'https://api.openai.com',
    use_proxy: false,
    auth_mode: 'api_key',
  },
  {
    id: 'official',
    name: 'ChatGPT',
    base_url: 'https://api.openai.com',
    use_proxy: false,
    auth_mode: 'chatgpt_subscription',
  },
];
describe('channel origin', () => {
  it('uses authentication family, never the provider name or OpenAI domain', () => {
    expect(providerChannel(providers[0])).toBe('standard');
    expect(channelProviders(providers, 'chatgpt').map((p) => p.id)).toEqual(['official']);
    expect(channelProviders(providers, 'standard').map((p) => p.id)).toEqual(['api']);
  });
  it('keeps the official model profile separate from ordinary profiles', () => {
    expect(storyProfileKey('standard')).toBe('model');
    expect(storyProfileKey('chatgpt')).toBe('official_model');
    expect(modelProfileTarget('story', 'standard')).toEqual({
      probePath: '/settings/probe?role=story&channel=standard',
      errorPrefix: 'story.model.',
      adapterLane: 'story',
    });
    expect(modelProfileTarget('advisor', 'chatgpt')).toEqual({
      probePath: '/settings/probe?role=advisor&channel=chatgpt',
      errorPrefix: 'shared.advisor.official_model.',
      adapterLane: 'advisor',
    });
    // Research checks its own profile, but the report adapter belongs to the story.
    expect(modelProfileTarget('novel_research', 'chatgpt')).toEqual({
      probePath: '/settings/probe?role=novel_research&channel=chatgpt',
      errorPrefix: 'story.novel_research.official_model.',
      adapterLane: undefined,
    });
    expect(modelProfileTarget('card_author')).toEqual({
      probePath: '/settings/probe?role=card_author',
      errorPrefix: 'shared.card_author.',
      adapterLane: 'card_author',
    });
  });
  it('does not copy a model or capabilities across channels', () => {
    const base = {
      provider_id: 'api',
      model: 'vendor-model',
      capability: 'accepted',
      capability_key: 'old',
      cache: { mode: 'runtime', request: { custom: true } },
    } as unknown as ModelProfile;
    const result = blankChannelProfile(base, providers, 'chatgpt');
    expect(result.provider_id).toBe('official');
    expect(result.model).toBe('');
    expect(result.capability).toBe('unknown');
    expect(result.api_mode).toBe('responses');
    expect(base.model).toBe('vendor-model');
    expect(blankChannelProfile(base, providers.slice(0, 1), 'chatgpt').provider_id).toBe('');
  });
});
