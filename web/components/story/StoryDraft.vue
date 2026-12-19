<script setup lang="ts">
import { computed, type ObjectDirective } from 'vue';
import type { AgentActivity } from '../../lib/agentActivity';
import { draftStoryContents } from '../../lib/visuals';
import { stableDraftEnd } from '../../lib/storyMarkdown';
import { renderStoryText } from '../../lib/storyText';
import StorySegmentDivider from './StorySegmentDivider.vue';
import StoryVisuals from './StoryVisuals.vue';

const props = defineProps<{ segments: string[]; activities: AgentActivity[] }>();
const emit = defineEmits<{ compose: [text: string] }>();
const items = computed(() => draftStoryContents(props.segments, props.activities));

// Keep the same flat .prose DOM and sanitizer as committed prose. Each draft
// segment owns its stable prefix. Replacements can invalidate that prefix.
const prefixes = new WeakMap<HTMLElement, { text: string; last: ChildNode | null }>();
function renderDraft(root: HTMLElement, text: string) {
  const previous = prefixes.get(root);
  let start = 0;
  if (previous && text.startsWith(previous.text)) {
    start = previous.text.length;
    while (root.lastChild && root.lastChild !== previous.last) root.lastChild.remove();
  } else {
    root.replaceChildren();
    prefixes.delete(root);
  }
  const end = stableDraftEnd(text, start);
  if (end > start) {
    root.insertAdjacentHTML('beforeend', renderStoryText(text.slice(start, end)));
    prefixes.set(root, { text: text.slice(0, end), last: root.lastChild });
  }
  if (end < text.length) root.insertAdjacentHTML('beforeend', renderStoryText(text.slice(end)));
}
const vDraftProse: ObjectDirective<HTMLElement, string> = {
  mounted: (el, { value }) => renderDraft(el, value),
  updated(el, { value, oldValue }) {
    if (value !== oldValue) renderDraft(el, value);
  },
};
</script>

<template>
  <template v-for="item in items" :key="item.key">
    <StoryVisuals
      v-if="item.kind === 'visual'"
      :spec="item.spec"
      preview
      @compose="emit('compose', $event)"
    />
    <template v-else>
      <StorySegmentDivider v-if="item.divider" />
      <div v-draft-prose="item.text" class="prose" />
    </template>
  </template>
</template>
