import { computed, nextTick, onMounted, onBeforeUnmount, ref, watch } from 'vue';
import { clampRightWidth, defaultReadingLayout, type ReadingLayout } from '../lib/dataTransfer';

const inspectorPages = [
  { id: 'advisor', label: '参谋', icon: 'compass' },
  { id: 'cache', label: '缓存', icon: 'bolt' },
  { id: 'tools', label: '工具', icon: 'wrench' },
  { id: 'novel', label: '调查', icon: 'book' },
  { id: 'mvu', label: 'MVU 变量', icon: 'braces' },
  { id: 'scene', label: '场景', icon: 'map' },
  { id: 'media', label: '配音与生图', icon: 'media' },
  { id: 'options', label: '会话设置', icon: 'sliders' },
];

/** Drawer visibility is transient. Inspector instances stay associated with their story. */
export function useSidebars(sessionId: () => string | undefined, inStory: () => boolean) {
  const sidebarSection = ref(
    ['cards', 'worldbooks', 'editor'].includes(localStorage.getItem('tavern-sidebar-section') || '')
      ? localStorage.getItem('tavern-sidebar-section')!
      : 'sessions',
  );
  watch(sidebarSection, (value) => localStorage.setItem('tavern-sidebar-section', value));
  const layout = ref<ReadingLayout>({
    ...defaultReadingLayout(window.innerWidth),
    ...JSON.parse(localStorage.getItem('tavern-layout') || '{}'),
  });
  watch(layout, (value) => localStorage.setItem('tavern-layout', JSON.stringify(value)), { deep: true });
  // On <html> so teleported dialogs and popovers follow the same material choice.
  watch(
    () => layout.value.glass !== false,
    (glass) => document.documentElement.classList.toggle('no-glass', !glass),
    { immediate: true },
  );
  const mobileSidebarQuery = window.matchMedia('(max-width: 620px)');
  const mobileSidebar = ref(mobileSidebarQuery.matches);
  const rightOverlayQuery = window.matchMedia('(max-width: 1200px)');
  const rightOverlay = ref(rightOverlayQuery.matches);
  // Drawers are transient on narrow screens: a stored "expanded" state (often saved
  // while a desktop window was being narrowed) must not reopen one over the story.
  if (rightOverlay.value) layout.value.rightCollapsed = true;
  if (mobileSidebar.value) layout.value.leftCollapsed = true;
  const rightDrawerOpen = computed(() => rightOverlay.value && inStory() && !layout.value.rightCollapsed);
  watch(
    rightDrawerOpen,
    (open) => {
      if (open) layout.value.leftCollapsed = true;
    },
    { immediate: true },
  );

  const inspectorTab = ref('mvu');
  const advisorSeen = ref('');
  // Mirrors the left rail: clicking the open page collapses, any other page opens there.
  function openInspector(id: string) {
    if (inspectorTab.value === id && !layout.value.rightCollapsed) return void toggleRightSidebar();
    showInspector(id);
  }
  function showInspector(id: string) {
    inspectorTab.value = id;
    if (layout.value.rightCollapsed) void toggleRightSidebar();
  }
  async function followToolSource(id: string) {
    showInspector(id);
    await nextTick();
    document.getElementById(`inspector-tab-${id}`)?.focus();
  }
  // Once opened, the advisor chat stays mounted for this story so a running reply
  // survives switching to another inspector page.
  watch([inspectorTab, sessionId], ([tab, id]) => {
    if (tab === 'advisor' && id) advisorSeen.value = id;
  });
  // The inspector pages mount when first shown for a story and then stay mounted, so
  // collapsing the inspector or visiting the advisor keeps the card status panel alive
  // instead of rebuilding its frame on every reopen. The media page keeps its own draft and scroll.
  const inspectorSeen = ref('');
  const mediaSeen = ref('');
  watch(
    [() => layout.value.rightCollapsed, inspectorTab, sessionId],
    ([collapsed, tab, id]) => {
      if (collapsed || !id) return;
      if (tab === 'media') mediaSeen.value = id;
      else if (tab !== 'advisor') inspectorSeen.value = id;
    },
    { immediate: true },
  );

  const leftSidebarClose = ref<HTMLButtonElement | null>(null);
  const mobileSidebarButton = ref<HTMLButtonElement | null>(null);
  const rightSidebarToggle = ref<HTMLButtonElement | null>(null);
  const rightSidebarOpen = ref<HTMLButtonElement | null>(null);
  function syncMobileSidebar(event: MediaQueryListEvent) {
    mobileSidebar.value = event.matches;
  }
  function syncRightOverlay(event: MediaQueryListEvent) {
    rightOverlay.value = event.matches;
    // Zooming or narrowing a desktop window must not pop the inspector open over the story.
    if (event.matches) layout.value.rightCollapsed = true;
  }
  async function toggleLeftSidebar() {
    if (layout.value.leftCollapsed && mobileSidebar.value) layout.value.rightCollapsed = true;
    layout.value.leftCollapsed = !layout.value.leftCollapsed;
    if (!mobileSidebar.value) return;
    await nextTick();
    (layout.value.leftCollapsed ? mobileSidebarButton.value : leftSidebarClose.value)?.focus();
  }
  async function toggleRightSidebar() {
    if (layout.value.rightCollapsed && rightOverlay.value) layout.value.leftCollapsed = true;
    layout.value.rightCollapsed = !layout.value.rightCollapsed;
    if (!rightOverlay.value) return;
    await nextTick();
    (layout.value.rightCollapsed ? rightSidebarOpen.value : rightSidebarToggle.value)?.focus();
  }
  function closeRightSidebar() {
    if (!layout.value.rightCollapsed) void toggleRightSidebar();
  }
  const readingStyle = computed(() => ({
    '--story-font-size': layout.value.fontSize + 'px',
    '--story-line-height': layout.value.lineHeight,
    '--reading-width': layout.value.readingWidth + 'px',
    '--story-font-family':
      layout.value.fontFamily === 'serif'
        ? '"Noto Serif SC", "SimSun", Georgia, serif'
        : '"Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", sans-serif',
  }));
  let stopRightResize: undefined | (() => void);
  function resizeRightBy(delta: number) {
    layout.value.rightWidth = clampRightWidth(layout.value.rightWidth + delta);
  }
  function startRightResize(event: PointerEvent) {
    if (layout.value.rightCollapsed || rightOverlay.value) return;
    event.preventDefault();
    stopRightResize?.();
    const startX = event.clientX,
      startWidth = layout.value.rightWidth;
    const move = (e: PointerEvent) => {
      layout.value.rightWidth = clampRightWidth(startWidth + startX - e.clientX);
    };
    const stop = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', stop);
      document.body.classList.remove('resizing-sidebar');
      stopRightResize = undefined;
    };
    stopRightResize = stop;
    document.body.classList.add('resizing-sidebar');
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', stop);
  }
  onMounted(() => {
    mobileSidebarQuery.addEventListener('change', syncMobileSidebar);
    rightOverlayQuery.addEventListener('change', syncRightOverlay);
  });
  onBeforeUnmount(() => {
    mobileSidebarQuery.removeEventListener('change', syncMobileSidebar);
    rightOverlayQuery.removeEventListener('change', syncRightOverlay);
    stopRightResize?.();
  });

  return {
    layout,
    readingStyle,
    sidebarSection,
    inspectorTab,
    inspectorPages,
    advisorSeen,
    inspectorSeen,
    mediaSeen,
    mobileSidebar,
    rightOverlay,
    rightDrawerOpen,
    leftSidebarClose,
    mobileSidebarButton,
    rightSidebarToggle,
    rightSidebarOpen,
    toggleLeftSidebar,
    toggleRightSidebar,
    closeRightSidebar,
    startRightResize,
    resizeRightBy,
    openInspector,
    showInspector,
    followToolSource,
  };
}
