import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { api } from '../lib/api';

export function useContextOperations(session: () => any, updated: (value: any) => void) {
  const operation = ref<any>(null),
    error = ref(''),
    submitting = ref(false),
    awaitingSession = ref(false);
  const active = computed(() => ['queued', 'running'].includes(operation.value?.status));
  // Synchronizing a completed operation still locks edits, but is not active maintenance.
  const busy = computed(() => submitting.value || awaitingSession.value || active.value);
  let timer: ReturnType<typeof setTimeout> | undefined;
  let generation = 0;
  let observation = 0;
  async function refresh() {
    const sid = session()?.id,
      ticket = generation,
      read = ++observation;
    if (!sid || session()?.channel_origin !== 'chatgpt') return;
    try {
      const result = await api(`/sessions/${sid}/context-operation`);
      if (generation !== ticket || read !== observation || session()?.id !== sid) return;
      const previous = operation.value;
      const needsSession =
        result?.status === 'completed' &&
        (previous?.status !== 'completed' || previous?.id !== result.id || awaitingSession.value);
      if (needsSession) awaitingSession.value = true;
      operation.value = result;
      if (needsSession) {
        const value = await api(`/sessions/${sid}?reader=true`);
        if (generation === ticket && read === observation && session()?.id === sid) {
          if (value.revision >= session().revision) updated(value);
          awaitingSession.value = false;
        }
      }
      if (generation === ticket && read === observation && ['queued', 'running'].includes(result?.status))
        timer = setTimeout(refresh, 1000);
    } catch (e: any) {
      if (generation === ticket && read === observation) {
        error.value = e.message;
        if (busy.value) timer = setTimeout(refresh, 3000);
      }
    }
  }
  watch(
    [() => session()?.id, () => session()?.channel_origin],
    () => {
      generation++;
      clearTimeout(timer);
      operation.value = null;
      submitting.value = false;
      awaitingSession.value = false;
      error.value = '';
      void refresh();
    },
    { immediate: true },
  );
  async function start(kind: 'enable_compact' | 'compact' | 'enable_local') {
    const sid = session()?.id,
      ticket = generation;
    if (!sid || busy.value) return;
    observation++;
    submitting.value = true;
    error.value = '';
    try {
      const result = await api(`/sessions/${sid}/context-operations`, {
        operation_id: crypto.randomUUID(),
        expected_revision: session().revision,
        kind,
      });
      if (ticket !== generation) return;
      operation.value = result;
      clearTimeout(timer);
      if (result.status === 'completed') {
        awaitingSession.value = true;
        const value = await api(`/sessions/${sid}?reader=true`);
        if (ticket === generation && session()?.id === sid) {
          if (value.revision >= session().revision) updated(value);
          awaitingSession.value = false;
        }
      } else {
        void refresh();
      }
    } catch (e: any) {
      if (ticket === generation) {
        error.value = e.message;
        if (awaitingSession.value) timer = setTimeout(refresh, 3000);
      }
    } finally {
      if (ticket === generation) submitting.value = false;
    }
  }
  async function control(action: 'cancel' | 'resume') {
    const sid = session()?.id,
      op = operation.value,
      ticket = generation;
    if (!sid || !op || submitting.value) return;
    observation++;
    submitting.value = true;
    error.value = '';
    try {
      const value = await api(`/sessions/${sid}/context-operations/${op.id}/${action}`, {});
      if (ticket !== generation) return;
      operation.value = value;
      clearTimeout(timer);
      void refresh();
    } catch (e: any) {
      if (ticket === generation) error.value = e.message;
    } finally {
      if (ticket === generation) submitting.value = false;
    }
  }
  async function automatic(enabled: boolean) {
    const sid = session()?.id,
      ticket = generation;
    if (!sid || busy.value) return;
    observation++;
    submitting.value = true;
    error.value = '';
    try {
      const value = await api(
        `/sessions/${sid}/compact-auto?changes_only=true`,
        { enabled, expected_revision: session().revision },
        'PUT',
      );
      if (ticket === generation && value.revision >= session().revision) updated({ ...session(), ...value });
    } catch (e: any) {
      if (ticket === generation) error.value = e.message;
    } finally {
      if (ticket === generation) submitting.value = false;
    }
  }
  onBeforeUnmount(() => {
    generation++;
    clearTimeout(timer);
  });
  return { operation, error, active, busy, start, control, automatic };
}
export type ContextOperations = ReturnType<typeof useContextOperations>;
