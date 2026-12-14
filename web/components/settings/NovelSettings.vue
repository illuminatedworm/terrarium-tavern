<script setup lang="ts">
import { computed, ref } from 'vue';
import type { ModelProfile, Provider } from '../../lib/settingsDocument';
import type { NovelConfig } from '../../lib/novel';
import { channelProviders, storyProfileKey, type Channel } from '../../lib/channels';
import { modelProfileTarget } from '../../lib/modelConnections';
import ChannelSwitch from '../common/ChannelSwitch.vue';
import ModelProfileEditor from './ModelProfileEditor.vue';
import GlobalMessageAdapter from './GlobalMessageAdapter.vue';
import { adapterApis } from '../../lib/messageAdapter';
const props = defineProps<{
  value: NovelConfig;
  main: ModelProfile;
  officialMain: ModelProfile | null;
  providers: Provider[];
  initialChannel?: Channel;
  effortOptions: Array<{ value: string; label: string }>;
  flush: () => Promise<unknown>;
}>();
defineEmits<{ checked: [] }>();
const channel = ref<Channel>(props.initialChannel || 'standard');
const key = computed(() => storyProfileKey(channel.value));
const target = computed(() => modelProfileTarget('novel_research', channel.value));
const base = computed(() => (channel.value === 'chatgpt' ? props.officialMain : props.main));
const deliveryApi = computed(() => (channel.value === 'chatgpt' ? 'responses' : props.main.api_mode));
const deliveryApiLabel = computed(() => adapterApis.find((item) => item.value === deliveryApi.value)?.label);
const profile = computed(() => props.value[key.value]);
function follow(value: boolean) {
  props.value[key.value] = value ? null : base.value ? JSON.parse(JSON.stringify(base.value)) : null;
}
</script>
<template>
  <div class="agent-settings">
    <ChannelSwitch v-model="channel" />
    <label class="settings-check"
      ><span>跟随当前对话的模型</span
      ><input
        type="checkbox"
        :checked="!profile"
        :disabled="!base && !profile"
        @change="follow(($event.target as HTMLInputElement).checked)"
    /></label>
    <p v-if="!profile" class="muted">
      创建时沿用当前对话的模型与生成参数，并建立独立的上下文。当前全局模型：{{
        base?.model || '尚未配置此渠道'
      }}。
    </p>
    <div class="profile-editor">
      <ModelProfileEditor
        v-if="profile"
        :key="channel"
        :profile="profile"
        :providers="channelProviders(providers, channel)"
        :target="target"
        label="用户指定的资料调查模型"
        :effort-options="effortOptions"
        :flush="flush"
        @checked="$emit('checked')"
      />
      <GlobalMessageAdapter
        v-if="base"
        :model-value="base.message_adapter"
        :api-mode="deliveryApi"
        lane="story"
        :type-ids="['novel_research', 'novel_status']"
        @update:model-value="base.message_adapter = $event"
      />
    </div>
    <p v-if="base" class="muted">
      汇报消息适配决定剧情模型如何接收报告、提问、失败通知和运行状态。当前接口：{{
        deliveryApiLabel
      }}。这里与「游玩 → 模型与生成」同一渠道的消息适配共用设置。撤回本页会一并撤回两个渠道的消息适配。
    </p>
    <p v-else class="muted">请先在「游玩 → 模型与生成」配置官方渠道的剧情模型，再设置汇报消息适配。</p>
    <p class="muted">
      调查者不能选择或更换模型。配置在创建时固定，修改只影响新建调查者；旧调查的实际模型在「调查」页显示。
    </p>
    <fieldset>
      <legend>每个调查者的独立额度</legend>
      <div class="agent-setting-grid">
        <label
          >最多模型请求（次）<input
            v-model.number="value.max_requests"
            type="number"
            min="2"
            max="100" /></label
        ><label
          >累计运行时限（秒）<input v-model.number="value.timeout_seconds" type="number" min="30" max="3600"
        /></label>
      </div>
    </fieldset>
    <p class="muted">
      压缩计入调用次数，工具和网络等待计时；等待剧情模型
      回答、完成后空闲不计时。跨轮、恢复和追问不刷新额度。每个分支同时最多三个调查者，每轮最多新建五次，重试不刷新启动次数。
    </p>
    <p class="muted">
      上下文压缩使用固定机制。OpenAI 官方渠道使用云端压缩，普通 API
      使用当前调查模型生成摘要。完整阅读过程可回查，不建立故事记忆。
    </p>
  </div>
</template>
