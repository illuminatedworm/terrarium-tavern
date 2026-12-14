import { nextTick, ref, watch } from 'vue';

/** The dialogue owns the reading position across virtual rows, streaming drafts and commits. */
export function useStoryReader() {
  const dialogue = ref<{
    jumpTo: (id: string, offset?: number) => Promise<void> | undefined;
    jumpBoundary: (edge: 'start' | 'end') => Promise<void> | undefined;
    releaseAnchor: () => void;
  }>();
  const readingMessageId = ref('');
  const chat = ref<HTMLElement>(),
    draftArticle = ref<HTMLElement>();
  const storyView = ref<'dialogue' | 'work'>('dialogue');
  const followLatest = ref(true);
  const readingPinned = ref(false);
  /**
   * A sent turn follows the latest content only until its reply's start reaches the
   * top: readers start at the beginning and are slower than the model, so the page
   * then stops and the rest grows below. Whatever ends following (this stop, the
   * reader, a jump) also ends the reveal, so returning to the end later is plain
   * following. Sync, so no later follow can still see a stale reveal.
   */
  let revealReply = false;
  watch(
    followLatest,
    (following) => {
      if (!following) revealReply = false;
    },
    { flush: 'sync' },
  );
  function atLatest() {
    const el = chat.value;
    return !!el && el.scrollHeight - el.scrollTop - el.clientHeight <= 48;
  }
  function trackScroll() {
    if (chat.value && !readingPinned.value) followLatest.value = atLatest();
  }
  function pauseFollow(event: WheelEvent) {
    readingPinned.value = false;
    if (event.deltaY < 0 && chat.value && chat.value.scrollHeight > chat.value.clientHeight)
      followLatest.value = false;
  }
  /** Dragging the scrollbar is reading control too; clicks inside the story are not. */
  function grabScrollbar(event: PointerEvent) {
    if (event.target === event.currentTarget) readingPinned.value = false;
  }
  async function navigateMessage(id: string) {
    storyView.value = 'dialogue';
    readingPinned.value = true;
    followLatest.value = false;
    await nextTick();
    await dialogue.value?.jumpTo(id);
  }
  async function locateCacheBreakpoint(id: string | null) {
    if (id) await navigateMessage(id);
    else {
      storyView.value = 'dialogue';
      dialogue.value?.releaseAnchor();
      readingPinned.value = true;
      followLatest.value = false;
      await nextTick();
      chat.value?.scrollTo({ top: 0, behavior: 'instant' });
    }
  }
  async function jumpBoundary(edge: 'start' | 'end') {
    readingPinned.value = true;
    followLatest.value = false;
    await nextTick();
    await dialogue.value?.jumpBoundary(edge);
    // Reaching the end of the newest message is reading the latest: resume following
    // so the floating jump button does not linger over a fully read story.
    if (edge === 'end' && atLatest()) await scroll('latest');
  }
  /**
   * Where the streaming reply sits while not following and its start is on screen
   * or above it. Tool and story activity is listed above the draft and the committed
   * reply replaces it, so these changes must not move the text being read.
   */
  function draftReadingOffset() {
    const scroller = chat.value,
      node = draftArticle.value;
    if (followLatest.value || storyView.value !== 'dialogue' || !scroller || !node) return undefined;
    const top = node.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
    return top < scroller.clientHeight ? top : undefined;
  }
  async function holdDraft(offset: number) {
    await nextTick();
    const scroller = chat.value,
      node = draftArticle.value;
    if (scroller && node)
      scroller.scrollTop += node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - offset;
  }
  /** `start` takes over scrolling: follow the latest content, or reveal a sent turn's reply. */
  async function scroll(start?: 'latest' | 'reply') {
    if (start) {
      readingPinned.value = false;
      dialogue.value?.releaseAnchor();
      followLatest.value = true;
      revealReply = start === 'reply';
    }
    await nextTick();
    const scroller = chat.value;
    if (!scroller || !followLatest.value) return;
    let top = scroller.scrollHeight;
    const node = revealReply ? draftArticle.value : undefined;
    if (node) {
      // Same 16px reading gap as a message jump. Stop before following would pass the
      // start; the pin keeps the end tolerance from resuming following until the reader acts.
      const replyTop =
        scroller.scrollTop + node.getBoundingClientRect().top - scroller.getBoundingClientRect().top - 16;
      if (replyTop < scroller.scrollHeight - scroller.clientHeight) {
        top = replyTop;
        readingPinned.value = true;
        followLatest.value = false;
      }
    }
    scroller.scrollTo({ top, behavior: 'instant' });
  }

  // Capture before the committed message replaces the draft. Recheck ownership
  // after Vue renders so a late stream cannot scroll a newly opened story.
  function captureReplyPosition() {
    const following = followLatest.value,
      top = chat.value?.scrollTop || 0,
      reading = draftReadingOffset();
    revealReply = false;
    return async (replyId: string | undefined, ownsTurn: () => boolean) => {
      await nextTick();
      if (!ownsTurn()) return;
      if (following) await scroll();
      else if (replyId && reading !== undefined) {
        // Keep the reply where its draft was read; the pin also absorbs its
        // activity records, which load after the commit and sit above it.
        readingPinned.value = true;
        await dialogue.value?.jumpTo(replyId, reading);
      } else {
        chat.value?.scrollTo({ top, behavior: 'instant' });
        followLatest.value = false;
      }
    };
  }
  return {
    dialogue,
    readingMessageId,
    chat,
    draftArticle,
    followLatest,
    readingPinned,
    storyView,
    trackScroll,
    pauseFollow,
    grabScrollbar,
    navigateMessage,
    jumpBoundary,
    scroll,
    locateCacheBreakpoint,
    draftReadingOffset,
    holdDraft,
    captureReplyPosition,
  };
}
