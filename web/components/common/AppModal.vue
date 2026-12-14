<script setup lang="ts">
import Icon from './Icon.vue';
import { vModal } from '../../lib/modal';
defineProps<{ label: string; size?: 'small' | 'medium' | 'large' }>();
defineEmits<{ close: [] }>();
</script>

<template>
  <section
    v-modal
    class="modal"
    :class="[`modal-${size || 'medium'}`, { wide: size === 'large' }]"
    role="dialog"
    aria-modal="true"
    :aria-label="label"
  >
    <button class="close" aria-label="关闭" title="关闭" @click="$emit('close')">
      <Icon name="close" :size="16" />
    </button>
    <div class="modal-scroll"><slot /></div>
  </section>
</template>
