import { loreEnabled, loreEntryId, loreField, type LoreBook } from './loreBook';

export const purposeLabels: Record<string, string> = {
  narrative: '叙事设定',
  mvu_rules: 'MVU 变量规则',
};
export const emptyLoreFilter = () => ({ query: '', enabled: 'all', trigger: 'all', purpose: 'all' });
export type LoreFilter = ReturnType<typeof emptyLoreFilter>;
export function entryPurpose(entry: any): string {
  return entry.extensions?.terrarium?.purpose ?? 'narrative';
}
function loreOrder(entry: Record<string, any>, id: string) {
  const field = (name: string) => loreField(entry, name);
  const constant = field('constant');
  const raw = constant ? field('position') : 0;
  const position = raw === 'before_char' ? 0 : raw === 'after_char' ? 1 : Number(raw ?? 0);
  const numeric = /^\d+$/.test(id);
  return [
    constant ? 0 : 1,
    position,
    position === 4 ? -Number(field('depth') || 0) : 0,
    Number(field('insertion_order') ?? 100),
    numeric ? 0 : 1,
    numeric ? BigInt(id) : id,
  ] as const;
}
export function filterLore(entries: NonNullable<LoreBook['entries']>, filter: LoreFilter) {
  const terms = filter.query.toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const slots = Array.isArray(entries) ? undefined : Object.keys(entries);
  const source = Array.isArray(entries) ? entries : Object.values(entries);
  const rows = [];
  for (let index = 0; index < source.length; index++) {
    const entry = source[index];
    if (filter.enabled !== 'all' && loreEnabled(entry) !== (filter.enabled === 'enabled')) continue;
    if (filter.trigger !== 'all' && !!loreField(entry, 'constant') !== (filter.trigger === 'constant'))
      continue;
    if (filter.purpose !== 'all' && entryPurpose(entry) !== filter.purpose) continue;
    const slot = slots?.[index];
    const id = loreEntryId(entry, index, slot);
    if (terms.length) {
      const text = [
        id,
        ...['name', 'comment', 'keys', 'secondary_keys', 'content'].map((key) => loreField(entry, key)),
      ]
        .flat()
        .join(' ')
        .toLocaleLowerCase();
      if (!terms.every((term) => text.includes(term))) continue;
    }
    // Sort the display projection. Compute each key once, keeping source locations for edits.
    rows.push({ item: { entry, index, slot, id }, order: loreOrder(entry, id) });
  }
  rows.sort(({ order: left }, { order: right }) => {
    for (let index = 0; index < left.length; index++) {
      if (left[index] < right[index]) return -1;
      if (left[index] > right[index]) return 1;
    }
    return 0;
  });
  return rows.map((row) => row.item);
}
