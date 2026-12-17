<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { Provider } from '../../lib/settingsDocument';
import { channelLabels, channelProviders, type Channel } from '../../lib/channels';
import ChannelSwitch from '../common/ChannelSwitch.vue';
import { chatgptState, loginPending, subscriptionProvider } from '../../lib/chatgptAccounts';
import ChatGPTConnection from './ChatGPTConnection.vue';
import ChatGPTWelcome from './ChatGPTWelcome.vue';
const props = defineProps<{
  providers: Provider[];
  flush: () => Promise<unknown>;
  initialChannel?: Channel;
}>();
const channel = ref<Channel>(props.initialChannel || 'standard');
const visible = computed(() => channelProviders(props.providers, channel.value));
const emit = defineEmits<{ 'update:providers': [providers: Provider[]]; channel: [channel: Channel] }>();
watch(channel, (value) => emit('channel', value));
function add(officialApi = false) {
  emit('update:providers', [
    ...props.providers,
    {
      id: crypto.randomUUID(),
      name:
        channel.value === 'chatgpt' ? (officialApi ? 'OpenAI 官方 API' : 'Sign In With ChatGPT') : '新提供商',
      base_url: 'https://api.openai.com',
      api_key: '',
      use_proxy: false,
      auth_mode:
        channel.value === 'chatgpt' ? (officialApi ? 'openai_api_key' : 'chatgpt_subscription') : 'api_key',
      chatgpt_account_id: null,
    },
  ]);
}
</script>
<template>
  <div class="settings-section-heading">
    <p class="muted">按渠道独立管理连接，对话创建后不能跨渠道切换。</p>
  </div>
  <ChannelSwitch v-model="channel" />
  <div class="settings-section-heading">
    <div>
      <h3>{{ channelLabels[channel] }}</h3>
      <p class="muted">
        {{
          channel === 'chatgpt'
            ? '可通过 Sign In With ChatGPT（SIWC）使用订阅额度，也可连接 OpenAI 官方 API。各角色独立选择连接与计费来源。'
            : '使用 API Key 连接提供商，支持各类兼容接口。'
        }}
      </p>
    </div>
    <div class="actions">
      <button @click="add()">{{ channel === 'chatgpt' ? '添加 SIWC 连接' : '添加提供商' }}</button>
      <button v-if="channel === 'chatgpt'" @click="add(true)">添加官方 API</button>
    </div>
  </div>
  <section
    v-for="provider in visible"
    :key="provider.id"
    class="provider-editor"
    :class="{ 'official-provider': channel === 'chatgpt' }"
  >
    <details :open="!subscriptionProvider(provider) || !provider.chatgpt_account_id">
      <summary class="provider-summary">
        <span
          ><strong>{{ provider.name || '新提供商' }}</strong
          ><small>{{
            subscriptionProvider(provider)
              ? 'SIWC · 工作区账号 · 订阅计费'
              : provider.auth_mode === 'openai_api_key'
                ? 'OpenAI 官方 API · API 计费'
                : 'API Key 连接'
          }}</small></span
        >
        <span class="provider-summary-status" v-if="subscriptionProvider(provider)">{{
          chatgptState.accounts.find((a) => a.id === provider.chatgpt_account_id)?.status === 'connected'
            ? '已连接'
            : '待连接'
        }}</span>
        <span class="provider-summary-action">{{
          subscriptionProvider(provider) ? '管理账号' : '管理连接'
        }}</span>
      </summary>
      <div class="settings-field-grid">
        <label>名称<input v-model="provider.name" /></label>
        <label v-if="!subscriptionProvider(provider)"
          >Base URL（主域名）<input v-model="provider.base_url" placeholder="https://api.openai.com"
        /></label>
        <label v-if="!subscriptionProvider(provider)"
          >接口密钥<input
            v-model="provider.api_key"
            type="password"
            autocomplete="off"
            :placeholder="provider.has_api_key ? '已保存，留空保留' : '输入密钥'"
        /></label>
        <label class="settings-check"
          ><span>使用接口代理</span><input v-model="provider.use_proxy" type="checkbox"
        /></label>
      </div>
      <p v-if="provider.uses_env_api_key && !provider.api_key" class="muted">
        当前文本生成和连接检查使用后端环境变量 TAVERN_API_KEY。可在上方保存此连接的专用密钥。
        获取模型列表、配音和生图不读取该环境变量。
      </p>
      <p v-if="provider.auth_mode === 'openai_api_key'" class="muted">
        固定使用 Responses，程序追加 /v1/responses；只填写主机地址，不含 /v1。自定义主机须支持 OpenAI
        官方协议。
      </p>
      <ChatGPTConnection v-if="subscriptionProvider(provider)" :provider="provider" :flush="flush" />
      <button
        class="danger-button"
        :disabled="providers.length <= 1 || loginPending(provider.id)"
        @click="
          emit(
            'update:providers',
            providers.filter((p) => p.id !== provider.id),
          )
        "
      >
        删除提供商
      </button>
    </details>
  </section>
  <p v-if="!visible.length" class="muted">此渠道尚未配置连接。</p>
  <p class="channel-provider-note muted">
    {{
      channel === 'chatgpt'
        ? '官方渠道新建的剧情对话默认使用云端 compact，可在会话中改用本地换窗。参谋 agent 的整理方式单独设置。'
        : '普通渠道的剧情对话使用本地换窗。此处创建的连接保持普通渠道归属。'
    }}
  </p>
  <ChatGPTWelcome />
</template>
<style scoped>
.provider-summary {
  display: flex;
  align-items: center;
  gap: 20px;
  padding: 18px 0;
  cursor: pointer;
  list-style: none;
}
.provider-summary > span:first-child {
  flex: 1;
  display: grid;
  gap: 7px;
}
.provider-summary strong {
  color: var(--text-primary);
  font-size: var(--fs-lg);
  font-weight: 500;
}
.provider-summary small {
  color: var(--text-muted);
  font-size: var(--fs-md);
}
.provider-summary-status {
  color: var(--success);
  font-size: var(--fs-md);
}
.provider-summary-action {
  border: 1px solid var(--border-control);
  border-radius: var(--radius-xs);
  padding: 9px 14px;
  font-size: var(--fs-md);
}
.official-provider {
  border: 1px solid var(--border-control);
  border-radius: var(--radius-xs);
  padding: 0 20px;
  margin: 18px 0 28px;
}
.official-provider details[open] {
  padding-bottom: 18px;
}
.settings-section-heading h3 {
  margin: 12px 0;
  font-size: var(--fs-xl);
  font-weight: 500;
}
@media (max-width: 620px) {
  .provider-summary {
    flex-wrap: wrap;
    gap: 10px;
  }
  .provider-summary > span:first-child {
    min-width: 100%;
  }
  .official-provider {
    padding: 0 14px;
  }
}
</style>
