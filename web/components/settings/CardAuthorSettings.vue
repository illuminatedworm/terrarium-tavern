<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { channelProviders, providerChannel, type Channel } from '../../lib/channels';
import { chooseSettingsProvider, modelProfileTarget } from '../../lib/modelConnections';
import type { CacheHints } from './CacheSettingsEditor.vue';
import ChannelSwitch from '../common/ChannelSwitch.vue';
import type { CardAuthorConfig, ModelProfile, Provider, WebSettings } from '../../lib/settingsDocument';
import ModelProfileEditor from './ModelProfileEditor.vue';
import WebModeSettings from './WebModeSettings.vue';
const props = defineProps<{
  value: CardAuthorConfig;
  profile: ModelProfile;
  providers: Provider[];
  services: WebSettings;
  effortOptions: Array<{ value: string; label: string }>;
  flush: () => Promise<unknown>;
}>();
defineEmits<{ checked: []; services: [] }>();

// A single Card Author profile remembers connections in both channels. Keep the
// selected tab even when that channel has no provider yet.
const target = modelProfileTarget('card_author');
const provider = computed(() => props.providers.find((item) => item.id === props.profile.provider_id));
const channel = ref<Channel>(providerChannel(provider.value));
const visibleProviders = computed(() => channelProviders(props.providers, channel.value));
watch(provider, (value) => {
  if (value) channel.value = providerChannel(value);
});
function switchChannel(value: Channel) {
  channel.value = value;
  const providers = visibleProviders.value;
  const previous = providers.find((item) => item.id in props.profile.provider_connections);
  chooseSettingsProvider(props.profile, previous ?? providers[0]);
}
const cacheHints: CacheHints = ({ officialApi, retention, implicit }) => {
  const follow = officialApi && retention === 'openai_ttl';
  return {
    cloud: follow ? '同一应用数据目录内的制卡对话共用缓存计费分组，可复用尚有效的固定提示与工具定义。' : '',
    runtime: follow
      ? '在制卡对话右侧打开“缓存”可调整断点策略。新对话默认每完成 1 轮跟进到最新回复所在回合的末尾。同轮工具续答不推进。'
      : implicit
        ? ''
        : '当前制卡接入使用固定前缀，按回复跟进适用于支持显式断点的 OpenAI 官方 API 模型。',
  };
};
</script>
<template>
  <div class="agent-settings card-author-settings">
    <ModelProfileEditor
      :profile="profile"
      :providers="visibleProviders"
      :target="target"
      :cache-hints="cacheHints"
      label="制卡 agent 模型"
      :effort-options="effortOptions"
      :flush="flush"
      @checked="$emit('checked')"
    >
      <template #channel>
        <ChannelSwitch :model-value="channel" @update:model-value="switchChannel" />
      </template>
    </ModelProfileEditor>
    <fieldset>
      <legend>创作与上下文</legend>
      <div class="agent-setting-grid">
        <label
          >上下文提醒比例<input
            v-model.number="value.pressure_ratio"
            type="number"
            min="0.25"
            max="0.9"
            step="0.05"
        /></label>
        <label
          >创作进度上限（tokens）<input
            v-model.number="value.handoff_tokens"
            type="number"
            min="128"
            max="16384"
        /></label>
      </div>
      <label
        >每次发送或继续的模型请求上限<input v-model.number="value.max_steps" type="number" min="2" max="100"
      /></label>
    </fieldset>
    <WebModeSettings :value="value.web" :services="services" @services="$emit('services')" />
    <fieldset>
      <legend>制卡 agent 系统提示词</legend>
      <p class="muted">
        保存后从下一次发送或继续生效，用户角色库权限按本轮选择，角色卡和世界书仍需审阅后保存。
      </p>
      <slot />
    </fieldset>
  </div>
</template>
