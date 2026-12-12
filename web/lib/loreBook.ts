type LoreEntry = Record<string, any>;
export interface LoreBook {
  entries?: LoreEntry[] | Record<string, LoreEntry>;
  [key: string]: any;
}

const isObject = (value: unknown): value is Record<string, any> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

/** Match cards.lore_title: ST's comment first, the optional V2/V3 name as fallback. */
export function loreTitle(entry: LoreEntry | null | undefined): string {
  return entry ? String(loreField(entry, 'comment') || loreField(entry, 'name') || '') : '';
}

export function isInitVar(entry: LoreEntry | null | undefined): boolean {
  return /\[initvar\]/i.test(loreTitle(entry));
}

// Legacy spellings the runtime reads after the main field (context.activate_lore).
const loreFieldAliases: Record<string, string> = {
  scan_depth: 'scanDepth',
  insertion_order: 'order',
  keys: 'key',
  secondary_keys: 'keysecondary',
};
// Unlike the numeric scan fields and switches, these preserve an explicit
// extension null in cards.lore_entry_view, even if the root has a value.
const keepNull = new Set([
  'comment',
  'name',
  'use_regex',
  'group',
  'group_weight',
  'group_override',
  'delay',
]);

function loreFieldSources(entry: LoreEntry, field: string) {
  // Match cards.lore_entries: the main spelling before its alias, extensions first
  // within each spelling. List even the copies that are unset.
  return [field, loreFieldAliases[field]]
    .filter(Boolean)
    .flatMap((key) => [
      ...(entry.extensions && Object.hasOwn(entry.extensions, key)
        ? [{ owner: entry.extensions as LoreEntry, key, path: `extensions.${key}` }]
        : []),
      ...(Object.hasOwn(entry, key) ? [{ owner: entry, key, path: key }] : []),
    ]);
}

/** The list and sort only need values. Build the source descriptions just for the open form. */
export function loreField(entry: LoreEntry, field: string): any {
  const extension = entry.extensions?.[field];
  if (extension != null || (extension === null && keepNull.has(field))) return extension;
  const alias = loreFieldAliases[field];
  return entry[field] ?? (alias ? (entry.extensions?.[alias] ?? entry[alias] ?? undefined) : undefined);
}

/** A keyed ST book uses the object key instead of its top-level uid. */
export function loreEntryId(entry: LoreEntry, index: number | string, slot?: string): string {
  return String(loreField(entry, 'id') ?? entry.extensions?.uid ?? slot ?? entry.uid ?? index);
}

export function loreEnabled(entry: LoreEntry): boolean {
  return Boolean(loreField(entry, 'enabled') ?? !loreField(entry, 'disable'));
}

export function setLoreEnabled(entry: LoreEntry, enabled: boolean): void {
  const disabled = loreFieldSources(entry, 'disable');
  if (!disabled.length || loreFieldSources(entry, 'enabled').length) setLoreField(entry, 'enabled', enabled);
  for (const source of disabled) source.owner[source.key] = !enabled;
}

export function loreEnabledHelp(entry: LoreEntry): string {
  const sources = [...loreFieldSources(entry, 'enabled'), ...loreFieldSources(entry, 'disable')];
  const source = sources.find((item) => item.owner[item.key] != null);
  if (!source) return '默认启用。';
  const paths = sources.map((item) => `${item.path} = ${item.owner[item.key]}`);
  return `当前生效字段为 ${source.path}。修改时同步已有开关（${paths.join('、')}），disable 与 enabled 取值相反。`;
}

/** Sync every existing copy so no hidden location keeps an old value; create the main field if none. */
export function setLoreField(entry: LoreEntry, field: string, value: unknown): void {
  const sources = loreFieldSources(entry, field);
  if (!sources.length) entry[field] = value;
  else for (const source of sources) source.owner[source.key] = value;
}

export function loreFieldHelp(entry: LoreEntry, field: string, fallback: string): string {
  const sources = loreFieldSources(entry, field);
  const [source, ...others] = sources.filter((item) => keepNull.has(field) || item.owner[item.key] != null);
  const unset = sources
    .filter((item) => !keepNull.has(field) && item.owner[item.key] == null)
    .map((item) => item.path);
  const nulls = unset.length ? `${unset.join('、')} 为 null，视为未设置。` : '';
  if (!source)
    return `未设置${fallback ? `，默认${fallback}` : ''}。${nulls}修改后写入 ${unset.join('、') || field}。`;
  if (['content', 'keys', 'secondary_keys', 'comment', 'name'].includes(field)) {
    const shadowed = others.length ? `优先于 ${others.map((item) => item.path).join('、')}。` : '';
    return `当前生效字段为 ${source.path}。${shadowed}${nulls}修改会同步已有位置，可在“全部参数”中核对原文。`;
  }
  const current = `当前生效：${source.path} = ${JSON.stringify(source.owner[source.key])}。`;
  if (!others.length && !unset.length) return `${current}修改会写回此字段。`;
  const values = others.map((item) => `${item.path} = ${JSON.stringify(item.owner[item.key])}`);
  const conflict = others.some((item) => item.owner[item.key] !== source.owner[source.key]);
  const shadowed = values.length
    ? `${conflict ? '被覆盖的冲突值' : '其他同值位置'}：${values.join('；')}。`
    : '';
  return `${current}${shadowed}${nulls}修改会同步写入以上所有位置。`;
}

const loreFlagAliases = {
  matchWholeWords: 'match_whole_words',
  excludeRecursion: 'exclude_recursion',
  preventRecursion: 'prevent_recursion',
  caseSensitive: 'case_sensitive',
} as const;
type LoreFlag = keyof typeof loreFlagAliases;

function loreFlagSources(entry: LoreEntry, field: LoreFlag) {
  // Match cards.lore_entries: camelCase first, extensions first within each spelling.
  return [field, loreFlagAliases[field]].flatMap((key) => [
    ...(entry.extensions && Object.hasOwn(entry.extensions, key)
      ? [{ owner: entry.extensions as LoreEntry, key, path: `extensions.${key}` }]
      : []),
    ...(Object.hasOwn(entry, key) ? [{ owner: entry, key, path: key }] : []),
  ]);
}

export function loreFlagValue(entry: LoreEntry, field: LoreFlag): boolean {
  const source = loreFlagSources(entry, field)[0];
  return source ? Boolean(source.owner[source.key]) : false;
}

export function loreFlagHelp(entry: LoreEntry, field: LoreFlag): string {
  const [source, ...others] = loreFlagSources(entry, field);
  if (!source) return `未设置，默认关闭；修改后写入 extensions.${loreFlagAliases[field]}。`;
  const current = `当前生效：${source.path} = ${JSON.stringify(source.owner[source.key])}。`;
  if (!others.length) return `${current}修改开关会写回此字段。`;
  const values = others.map((item) => `${item.path} = ${JSON.stringify(item.owner[item.key])}`);
  const conflict = others.some((item) => item.owner[item.key] !== source.owner[source.key]);
  return `${current}${conflict ? '同义字段冲突' : '其他同义字段'}：${values.join('；')}。修改开关会同步所有已有同义字段。`;
}

export function setLoreFlag(entry: LoreEntry, field: LoreFlag, value: boolean): void {
  const sources = loreFlagSources(entry, field);
  if (!sources.length) (entry.extensions ??= {})[loreFlagAliases[field]] = value;
  else for (const source of sources) source.owner[source.key] = value;
}

function entryId(entry: LoreEntry, key: string, keyed: boolean) {
  if (!isObject(entry) || (entry.extensions !== undefined && !isObject(entry.extensions)))
    throw Error('世界书条目及其扩展必须为对象');
  // Match cards.lore_entries: V2/V3 IDs and ST's uid are strings or numbers only.
  for (const fields of [entry, entry.extensions ?? {}])
    for (const field of ['id', 'uid'])
      if (Object.hasOwn(fields, field) && !['string', 'number'].includes(typeof fields[field]))
        throw Error(`世界书条目 ${field} 必须为字符串或数字`);
  return loreEntryId(entry, key, keyed ? key : undefined);
}

export function appendLoreBook(current: LoreBook | null | undefined, imported: unknown): LoreBook {
  if (!isObject(imported) || (!Array.isArray(imported.entries) && !isObject(imported.entries)))
    throw Error('世界书 entries 无效');
  const book: LoreBook = JSON.parse(
    JSON.stringify(current ?? { ...imported, entries: Array.isArray(imported.entries) ? [] : {} }),
  );
  const entries = (book.entries ??= []);
  if (!Array.isArray(entries) && !isObject(entries)) throw Error('世界书 entries 无效');
  const used = new Set(
    Object.entries(entries).map(([key, entry]) => entryId(entry, key, !Array.isArray(entries))),
  );
  for (const [key, raw] of Object.entries(imported.entries)) {
    let id = entryId(raw, key, !Array.isArray(imported.entries));
    const entry: LoreEntry = JSON.parse(JSON.stringify(raw));
    if (Array.isArray(entries) && !Array.isArray(imported.entries)) entry.uid = key;
    const collision = used.has(id);
    if (collision) {
      do id = crypto.randomUUID();
      while (used.has(id));
    }
    // Imported index/key identities must stay stable at their new location.
    if (entry.id === undefined || collision) entry.id = id;
    if (collision && entry.extensions?.id !== undefined) entry.extensions.id = id;
    used.add(id);
    if (Array.isArray(entries)) entries.push(entry);
    else {
      let target = Array.isArray(imported.entries) ? id : key;
      while (Object.hasOwn(entries, target)) target = crypto.randomUUID();
      Object.defineProperty(entries, target, {
        value: entry,
        enumerable: true,
        writable: true,
        configurable: true,
      });
    }
  }
  return book;
}
