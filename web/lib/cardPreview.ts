import { isInitVar, loreEnabled, loreField, loreTitle } from './loreBook';
import { entryPurpose, purposeLabels } from './loreFilter';

/** Match cards.card_view. An unwrapped card can use data for unrelated metadata. */
export function previewCardData(document: Record<string, any>): Record<string, any> {
  return document.spec && 'data' in document ? document.data : document;
}

export function previewLore(document: Record<string, any>) {
  const entries = previewCardData(document).character_book?.entries || [];
  return Object.entries(entries).map(([key, raw], index) => {
    const entry = raw as Record<string, any>;
    const purpose = entryPurpose(entry);
    const enabled = loreEnabled(entry);
    let stateLabel = enabled ? '' : '未启用';
    if (!enabled && isInitVar(entry)) {
      stateLabel = purpose === 'mvu_rules' ? '初始化与变量规则' : '仅初始化';
    }
    return {
      key,
      title: loreTitle(entry) || `条目 ${index + 1}`,
      content: String(loreField(entry, 'content') || ''),
      enabled,
      stateLabel,
      trigger: loreField(entry, 'constant') ? '常驻' : '条件触发',
      purpose,
      purposeLabel: purposeLabels[purpose],
      keywords: [loreField(entry, 'keys') || []].flat().map(String).filter(Boolean),
    };
  });
}
