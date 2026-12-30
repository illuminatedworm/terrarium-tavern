<script setup lang="ts">
import { computed } from 'vue';
import { toolLabels } from '../../lib/advisor';

const props = defineProps<{ webEnabled: boolean; disabled: boolean }>();
const emit = defineEmits<{ select: [question: string] }>();

const questions = computed(() => [
  {
    label: '最近发生了什么？',
    detail: '理清人物关系和疑点',
    question: '最近发生了哪些关键事件？帮我理一理人物之间的关系和还没解开的疑点。',
  },
  {
    label: '下一步怎么走？',
    detail: '点选台词或行动',
    question: `接下来我可以怎么说、怎么做？请给我几个不同方向的${toolLabels.offer_inputs}，让我点选。`,
  },
  {
    label: '漏看了哪些设定？',
    detail: '查人物资料和世界书',
    question: '帮我查查人物资料和世界书，看看当前场景里有哪些容易忽略的设定。',
  },
  {
    label: '什么在影响局面？',
    detail: '查变量、记忆和规划',
    question: '当前变量和记忆里，哪些信息会影响眼前的局面？如果有剧情规划，请分开列出。',
  },
  {
    label: '哪里尽兴，哪里费劲？',
    detail: '哪些事总要我安排？',
    question: '请用内置指引和我一起复盘最近几段互动。聊聊哪里尽兴、哪里费劲，也看看哪些事一直靠我推动。',
  },
  {
    label: '追加本轮偏好',
    detail: '填入示例，改好再发',
    question: '请把“放慢节奏，多用对话推进剧情”加入本轮偏好，保留其他偏好。',
  },
  {
    label: '回顾之前的咨询',
    detail: '哪些已定，哪些待定？',
    question: '帮我翻翻之前的咨询。我们当时讨论过哪些走向？哪些有了结论，哪些还没定？',
  },
  {
    label: '给对话起名',
    detail: '按剧情拟几个备选标题',
    question: '请根据已经发生的剧情，给这个对话起几个风格不同的标题让我选。',
  },
  ...(props.webEnabled
    ? [
        {
          label: '联网对照原著',
          detail: '列出差异和出处，不剧透后续',
          question: '请联网查查原著里这一段和当前剧情有哪些不同。附上出处，先别剧透后续。',
        },
      ]
    : []),
]);
</script>

<template>
  <div class="advisor-questions" role="group" aria-label="预设问题">
    <button
      v-for="{ label, detail, question } in questions"
      :key="label"
      type="button"
      :title="question"
      :disabled="disabled"
      @click="emit('select', question)"
    >
      <span>{{ label }}</span>
      <small>{{ detail }}</small>
    </button>
  </div>
</template>
