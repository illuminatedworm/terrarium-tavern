<script setup lang="ts">
import { ref } from 'vue';
import { api } from '../../lib/api';
import { CHATGPT_USAGE_URL, chatgptState } from '../../lib/chatgptAccounts';
import AppModal from '../common/AppModal.vue';
const busy = ref(false),
  error = ref('');
async function dismiss() {
  if (busy.value) return;
  busy.value = true;
  try {
    await api('/auth/chatgpt/welcome', {});
    chatgptState.welcome_required = false;
  } catch (value) {
    error.value = String(value);
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <Teleport to="body">
    <div
      v-if="chatgptState.welcome_required"
      class="modal-backdrop chatgpt-welcome"
      @keydown.esc.prevent.stop="dismiss"
    >
      <AppModal label="正在使用 SIWC" size="small" @close="dismiss">
        <h2>正在使用 Sign In With ChatGPT（SIWC）</h2>
        <p>
          选择此连接的 Agent 请求将计入你的 ChatGPT 订阅额度，并遵循你在 ChatGPT 中设置的额度及 credits
          使用权限。连接应用不会增加独立额度。
        </p>
        <p>各 Agent 仍使用各自选择的提供商和模型。</p>
        <p><a :href="CHATGPT_USAGE_URL" target="_blank" rel="noopener noreferrer">管理用量</a></p>
        <p v-if="error" role="alert">{{ error }}</p>
        <button data-modal-focus type="button" class="primary" :disabled="busy" @click="dismiss">
          知道了
        </button>
      </AppModal>
    </div>
  </Teleport>
</template>
