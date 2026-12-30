/** Response shapes of the story API (`src/tavern/storage/store.py`).
 *
 * Character documents, snapshots and MVU state are user-authored JSON with no fixed
 * schema, so they stay `JsonObject`; everything the app itself defines is typed. */
import type { Channel } from './channels';
import type { LoreRecord } from './loreRecords';
import type { ConversationCacheUsage } from './editorContextStats';
import type { ConversationModelSelection } from './settingsDocument';
import type { StoryPresentation } from './storyPresentation';

export type JsonObject = Record<string, any>;

export type TurnStatus =
  | 'queued'
  | 'running'
  | 'awaiting_review'
  | 'committed'
  | 'error'
  | 'interrupted'
  | 'cancelled'
  | 'rejected';

/** `Store.card()`; editor surfaces add client-only `_`-prefixed markers. */
export interface CardRecord {
  id: string;
  name: string;
  original: string;
  container: string;
  resources: Record<string, string>;
  permission: number;
  document: JsonObject;
  /** `diagnose()`: `interaction` is `needs_runtime_test` when the card has character scripts. */
  report: JsonObject & { variables?: string; interaction?: string };
  revision: number;
  session_id?: string;
  _draftOnly?: boolean;
  _editorKey?: string;
}

export interface CardSummary {
  id: string;
  name: string;
  revision: number;
  description: string | null;
  variables: string | null;
  portrait: string | null;
}

/** `GET /worldbooks` rows; `entries` is the entry count. */
export interface WorldbookSummary {
  id: string;
  name: string;
  revision: number;
  created: number;
  entries: number;
}

/** A library worldbook; `book` is the stored ST or V2 worldbook JSON. */
export interface Worldbook extends Omit<WorldbookSummary, 'entries'> {
  book: JsonObject;
}

/** `snapshot.worldbooks`: one mounted library book and its copied entry IDs. */
export interface WorldbookMount {
  id: string;
  name: string;
  revision: number;
  entries: string[];
}

/** `GET /cards/{id}/defaults`: new-conversation preselection; `version` 0 means unset. */
export interface CardDefaults {
  persona_id: string | null;
  worldbook_ids: string[];
  version: number;
}

/** Sidebar projection. Portraits always belong to the frozen session card. */
export interface EndingExchange {
  player: string;
  reply: string;
}

export interface StoryEnding {
  active: boolean;
  extended: boolean;
  wishes: string;
  source: 'discussion' | 'player';
  invitation: 'none' | 'shown' | 'dismissed';
  exchanges: EndingExchange[];
  draft: { history: string; chapters: string[]; farewell: string } | null;
  question: boolean;
}

export interface SessionSummary {
  sealed_at?: number | null;
  id: string;
  title: string;
  name: string;
  persona: string;
  created: number;
  channel_origin: Channel | null;
  kemini: number;
  portrait: string | null;
  revision: number;
}

export interface StoryMessageRecord {
  ending_exchanges?: EndingExchange[];
  id: string;
  parent: string | null;
  role: 'user' | 'assistant';
  raw: string;
  model: string;
  display: string;
  /** The user's out-of-character text; empty for replies and older messages. */
  ooc?: string;
  snapshot: JsonObject;
  lore_admissions?: LoreRecord[];
  created: number;
  versions?: string[];
  version_index?: number;
  /** Branch position (`H1` is the greeting), derived by `Store.history()`. */
  ref?: string;
  /** Added client-side by `api()` for rendering. */
  presentation?: StoryPresentation;
}

export interface TurnRequest {
  write_ending?: boolean;
  operation_id: string;
  expected_revision: number;
  mode?: 'send' | 'regenerate';
  text?: string;
  /** Out-of-character text for a new or replaced input; plain regeneration reuses the stored one. */
  ooc?: string;
  message_id?: string | null;
  replacement_text?: string | null;
  regenerate_note?: string;
  regenerate_include_reply?: boolean;
  update_variables?: boolean;
  allow_content_edit?: boolean;
  reasoning_effort?: string | null;
  resume_turn_id?: string | null;
}

/** `Store.turn()`. */
export interface TurnRecord {
  id: string;
  session: string;
  status: TurnStatus;
  /** The submitted `TurnRequest`. */
  request: TurnRequest;
  draft: string;
  draft_breaks?: number[];
  error: string | null;
  pending: JsonObject | null;
  resumable: boolean;
  /** How many failed continuations in a row led to this turn. */
  resume_failures: number;
  retry_head: string | null;
  input_ready?: { message: PendingInput; lore_admissions: LoreRecord[] } | null;
}

/** `Store.session()`: one opened story with its current branch. */
export interface Session {
  sealed_at?: number | null;
  work_count: number;
  media_config: import('./media').MediaConfig;
  media_source: import('./media').MediaSource;
  media_story_model: import('./media').ModelKey;
  novel_enabled?: boolean;
  novel_active?: number;
  id: string;
  card: string;
  head: string;
  revision: number;
  title: string;
  persona: string;
  persona_data: JsonObject;
  channel_origin: Channel | null;
  kemini: boolean;
  unicode_story: boolean;
  opening_editable: boolean;
  policy: string | null;
  policy_effective: string;
  /** `{}` until the conversation picks a model of its own. */
  model_selection: ConversationModelSelection | { provider_id?: undefined };
  context_strategy: string;
  compact_auto: boolean;
  update_variables: boolean;
  plot_enabled: boolean;
  disabled_tools: string[];
  tool_result_options: Record<string, Record<string, boolean>>;
  turn_preference: string;
  cache_breakpoint_auto: boolean;
  cache_breakpoint_message: string | null;
  cache_breakpoint_effective_id: string | null;
  cache_breakpoint_follow: JsonObject;
  cache_breakpoint_reason: string;
  card_data: CardRecord | null;
  messages: StoryMessageRecord[];
  snapshot: JsonObject;
  /** The ten latest turn summaries. Review and retry require a full TurnRecord. */
  turns: Pick<TurnRecord, 'id' | 'status' | 'draft' | 'error'>[];
}

/** `GET /card-edits`: drafts kept after their library card was deleted. */
export interface OrphanDraft {
  id: string;
  name: string;
}

/** `GET /card-author/conversations` rows. */
export interface CardConversationSummary {
  id: string;
  title: string;
  status: string;
  resumable: boolean;
  revision: number;
  reference_count?: number;
  card_count?: number;
  channel_origin: Channel | null;
}

/** `GET /sessions/{id}/branches`: every message of the story, across branches. */
export type BranchMessage = Pick<StoryMessageRecord, 'id' | 'parent' | 'role' | 'raw' | 'created'>;

/** A composer input displayed until its turn commits. */
export type PendingInput = Pick<StoryMessageRecord, 'raw'> &
  Partial<Pick<StoryMessageRecord, 'id' | 'display' | 'ooc'>>;

export interface StoryContextStats {
  context_limit: number;
  context_usage?: import('./contextUsage').ContextUsage;
  /** The planned cache breakpoint of this request. */
  cache?: { scope: string; revision: number; message_id: string | null };
  cache_usage: ConversationCacheUsage | null;
  cache_usage_expires_at: number | null;
}

/** Input measured for one completed play request, independent of the next-request preview. */
export interface StoryRequestContextInput {
  request_number: number;
  tokens: number | null;
  context_limit: number;
  input_scope: 'request' | 'last_iteration';
  delta: number | null;
}

/** Complete next-request sources and the latest provider observation. */
export type StoryContextPreview = JsonObject &
  StoryContextStats & {
    trace: JsonObject[];
    tools?: JsonObject[];
    usage: JsonObject | null;
    local_estimate?: import('./localEstimate').LocalEstimate;
    compaction_opaque?: boolean;
  };
