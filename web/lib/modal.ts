import type { ObjectDirective } from 'vue';

// Each custom modal is teleported to body inside its own backdrop. Native
// <dialog> elements keep the browser's focus and background management.
const layers: { dialog: HTMLElement; trigger: HTMLElement | null }[] = [];
const isolated = new Set<HTMLElement>();

function isolateBackground() {
  const active = layers.at(-1)?.dialog;
  for (const node of isolated) {
    if (!active || !node.isConnected || node.contains(active)) {
      node.inert = false;
      isolated.delete(node);
    }
  }
  if (!active) return;
  for (const node of Array.from(document.body.children)) {
    // Only release inert flags we set. Live notifications must remain accessible.
    if (
      !(node instanceof HTMLElement) ||
      node.inert ||
      node.contains(active) ||
      node.matches('script, style, link, dialog, [role="alert"], [role="tooltip"]')
    )
      continue;
    node.inert = true;
    isolated.add(node);
  }
}

const controls = 'button, a[href], input, select, textarea, summary, [tabindex], [contenteditable="true"]';
function canTab(node: HTMLElement) {
  return (
    node.tabIndex >= 0 &&
    !node.matches(':disabled') &&
    !node.closest('[inert]') &&
    node.getClientRects().length > 0 &&
    getComputedStyle(node).visibility === 'visible'
  );
}

function focusInitial(dialog: HTMLElement) {
  const preferred = dialog.querySelector<HTMLElement>('[data-modal-focus], [autofocus]');
  const target =
    preferred && canTab(preferred)
      ? preferred
      : Array.from(dialog.querySelectorAll<HTMLElement>(controls)).find(canTab);
  target?.focus({ preventScroll: true });
}

function trapTab(event: KeyboardEvent) {
  if (event.key !== 'Tab' || event.defaultPrevented) return;
  const dialog = event.currentTarget as HTMLElement;
  const nodes = Array.from(dialog.querySelectorAll<HTMLElement>(controls));
  const first = nodes.find(canTab),
    last = nodes.reverse().find(canTab);
  if (document.activeElement === (event.shiftKey ? first : last)) {
    event.preventDefault();
    (event.shiftKey ? last : first)?.focus();
  }
}

/** Bind an optional explicit return target for editors opened programmatically. */
export const vModal: ObjectDirective<HTMLElement, HTMLElement | undefined> = {
  mounted(dialog, { value }) {
    const active = document.activeElement;
    const trigger = value ?? (active instanceof HTMLElement && active !== document.body ? active : null);
    layers.push({ dialog, trigger });
    dialog.addEventListener('keydown', trapTab);
    isolateBackground();
    focusInitial(dialog);
  },
  updated(dialog) {
    // Replacing one panel with another can remove the focused button.
    if (dialog === layers.at(-1)?.dialog && document.activeElement === document.body) focusInitial(dialog);
  },
  unmounted(dialog) {
    dialog.removeEventListener('keydown', trapTab);
    const index = layers.findIndex((layer) => layer.dialog === dialog);
    if (index < 0) return;
    const [{ trigger }] = layers.splice(index, 1);
    // A discard can close both a confirmation and the editor beneath it.
    const child = layers[index];
    if (child) child.trigger = trigger;
    isolateBackground();
    if (child) return;
    if (trigger?.isConnected) trigger.focus({ preventScroll: true });
    const parent = layers.at(-1)?.dialog;
    if (parent && !parent.contains(document.activeElement)) focusInitial(parent);
  },
};
