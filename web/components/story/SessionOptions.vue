<script setup lang="ts">
import { computed, ref } from 'vue';
import ExpandableTextarea from '../common/ExpandableTextarea.vue';
import FieldHelp from '../common/FieldHelp.vue';
import Icon from '../common/Icon.vue';
import PreferencePresetPicker from '../settings/PreferencePresetPicker.vue';
import PolicySelect from '../settings/PolicySelect.vue';
import { useSessionOptions, type SessionOptionsDraft } from '../../lib/sessionController';
import type { SettingsDocument } from '../../lib/settingsDocument';
import type { Session } from '../../lib/types';

/** Inspector "会话设置" page. Edits stay in a local draft until saved. */
const props = defineProps<{
  session: Session;
  notice: string;
  scriptsEnabled: boolean;
  permissionDisabled: boolean;
  preferencePrompt: string;
  inheritedPolicy?: string;
  settings: SettingsDocument;
  exportDisabled: boolean;
  exporting: boolean;
  saving: boolean;
}>();
const emit = defineEmits<{
  'message-adapter': [];
  'export-request': [];
  save: [draft: SessionOptionsDraft];
  'script-permission': [enabled: boolean];
  'presets-saved': [settings: SettingsDocument];
  'manage-presets': [];
}>();

const { draft, changes, discard, preferenceChanged } = useSessionOptions(() => props.session);
const dirty = computed(() => Object.keys(changes.value).length > 0);
const advanced = ref(false);
</script>

<template>
  <section class="inspector-options" aria-label="会话设置">
    <header class="inspector-options-head">
      <h2><Icon name="sliders" :size="20" />会话设置</h2>
      <p class="options-summary">
        <span v-if="dirty" class="options-dirty">有未保存修改</span>
        <span v-else-if="notice" role="status" class="options-saved">{{ notice }}</span>
        <span v-else>仅影响当前对话，随剧情进度继承</span>
      </p>
    </header>

    <section class="options-section" aria-labelledby="options-identity">
      <h3 id="options-identity"><span>01</span>身份</h3>
      <label class="options-field">你的身份<input v-model="draft.persona" /></label>
      <label class="options-field"
        >用户完整描述<ExpandableTextarea
          v-model="draft.description"
          label="用户完整描述"
          placeholder="外貌、背景、性格、能力与边界"
      /></label>
    </section>

    <section class="options-section" aria-labelledby="options-preference">
      <h3 id="options-preference"><span>02</span>本轮偏好</h3>
      <label class="options-field"
        ><span
          >补充当前对话的系统提示（可选）<FieldHelp
            tooltip="仅补充当前对话的系统提示，保存后持续生效；清空可取消。" /></span
        ><ExpandableTextarea
          v-model="draft.turn_preference"
          label="本轮偏好"
          :prefix="preferencePrompt"
          placeholder="例如：多用对话推进，节奏放缓，给我留下行动空间。"
      /></label>
      <div
        v-if="preferenceChanged && changes.turn_preference !== undefined"
        class="options-dirty"
        role="status"
      >
        本轮偏好已有更新。保存会用上方草稿替换当前偏好。
        <details>
          <summary>查看已保存的偏好</summary>
          <p>{{ session.turn_preference || '（空）' }}</p>
        </details>
        <button
          class="quiet"
          @click="
            draft.turn_preference = session.turn_preference;
            preferenceChanged = false;
          "
        >
          使用已保存的偏好
        </button>
      </div>
      <PreferencePresetPicker
        :key="session.id"
        v-model="draft.turn_preference"
        :revision="session.revision"
        :settings="settings"
        @saved="emit('presets-saved', $event)"
        @manage="emit('manage-presets')"
      />
    </section>

    <section class="options-section" aria-labelledby="options-policy">
      <h3 id="options-policy"><span>03</span>修改保存方式</h3>
      <PolicySelect v-model="draft.policy" :inherited-policy="inheritedPolicy" compact />
    </section>

    <section class="options-section" aria-labelledby="options-card">
      <h3 id="options-card"><span>04</span>角色卡</h3>
      <label class="options-switch"
        ><span>启用此对话的角色卡脚本</span
        ><input
          type="checkbox"
          class="switch"
          role="switch"
          :checked="scriptsEnabled"
          :disabled="permissionDisabled"
          @change="emit('script-permission', ($event.target as HTMLInputElement).checked)"
      /></label>
    </section>

    <section class="options-section" aria-labelledby="options-advanced">
      <button class="options-advanced" :aria-expanded="advanced" @click="advanced = !advanced">
        <h3 id="options-advanced"><span>05</span>高级</h3>
        <small>消息适配 · 导出请求</small>
        <Icon :name="advanced ? 'chevron-up' : 'chevron-down'" :size="16" />
      </button>
      <div v-if="advanced" class="options-actions">
        <button @click="emit('message-adapter')">消息适配</button
        ><button
          :disabled="exportDisabled"
          title="调试用：导出按当前分支和输入编译的下次请求 messages（JSON）；只读预览不运行神经召回。给他人阅读请用顶栏的“分享对话”"
          @click="emit('export-request')"
        >
          {{ exporting ? '正在导出…' : '导出请求（调试）' }}
        </button>
      </div>
    </section>

    <div v-if="dirty" class="options-savebar">
      <span>有未保存修改</span>
      <button class="quiet" :disabled="saving" @click="discard">放弃</button>
      <button class="primary" :disabled="saving" @click="emit('save', changes)">
        {{ saving ? '请稍候…' : '保存' }}
      </button>
    </div>
  </section>
</template>
