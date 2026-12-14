<script setup lang="ts">
import { computed, ref } from 'vue';
import type { Provider, SettingsDocument, WebSettings } from '../../lib/settingsDocument';
import { blankChannelProfile, channelProviders, storyProfileKey, type Channel } from '../../lib/channels';
import { modelProfileTarget } from '../../lib/modelConnections';
import ChannelSwitch from '../common/ChannelSwitch.vue';
import ModelProfileEditor from './ModelProfileEditor.vue';
import WebModeSettings from './WebModeSettings.vue';
const props = defineProps<{
  value: SettingsDocument['shared']['advisor'];
  services: WebSettings;
  providers: Provider[];
  initialChannel?: Channel;
  effortOptions: Array<{ value: string; label: string }>;
  flush: () => Promise<unknown>;
}>();
defineEmits<{ checked: []; services: [] }>();
const channel = ref<Channel>(props.initialChannel || 'standard');
const profile = computed(() => props.value[storyProfileKey(channel.value)]);
const target = computed(() => modelProfileTarget('advisor', channel.value));
const providers = computed(() => channelProviders(props.providers, channel.value));
const source = computed({
  get: () => props.value.model_sources[channel.value] || 'story',
  set: (value: 'story' | 'independent') => {
    props.value.model_sources[channel.value] = value;
  },
});
function create() {
  props.value.official_model = blankChannelProfile(props.value.model, props.providers, 'chatgpt');
}
</script>
<template>
  <div class="agent-settings advisor-settings">
    <ChannelSwitch v-model="channel" />
    <label
      >默认模型来源<select v-model="source">
        <option value="story">跟随当前剧情模型</option>
        <option value="independent">使用独立模型</option>
      </select></label
    >
    <ModelProfileEditor
      v-if="source === 'independent' && profile"
      :key="channel"
      :profile="profile"
      :providers="providers"
      :target="target"
      label="参谋 agent 模型"
      :effort-options="effortOptions"
      :flush="flush"
      @checked="$emit('checked')"
    />
    <div v-else-if="source === 'independent'" class="channel-empty">
      <p>尚未配置官方渠道的参谋 agent 模型。</p>
      <button :disabled="!providers.length" @click="create">配置此渠道</button>
    </div>
    <fieldset>
      <legend>故事与咨询上下文</legend>
      <div class="agent-setting-grid">
        <label
          >整理后保留近期咨询（轮）<input v-model.number="value.keep_recent" type="number" min="1" max="100"
        /></label>
      </div>
      <p class="muted">每次新咨询带入当前已提交的剧情窗口。整理只处理旧咨询，原始问答和工具记录可以回查。</p>
      <label class="settings-check"
        ><span>上次有效实测输入超过参谋 agent 容量时自动整理旧咨询</span
        ><input v-model="value.auto_compact" type="checkbox"
      /></label>
      <label
        >官方渠道默认上下文方式<select v-model="value.context_strategy">
          <option value="local">本地咨询摘要</option>
          <option value="openai_compact">云端 compact</option>
        </select></label
      >
      <p class="muted">
        普通 API 使用本地咨询摘要。参谋 agent 摘要只保存讨论进展，不修改故事的 handoff、note 或 plot。
      </p>
      <label
        >每次发送或继续的模型请求上限<input v-model.number="value.max_steps" type="number" min="2" max="100"
      /></label>
    </fieldset>
    <WebModeSettings :value="value.web" :services="services" @services="$emit('services')" />
    <fieldset>
      <legend>参谋 agent 系统提示词</legend>
      <slot />
    </fieldset>
  </div>
</template>
