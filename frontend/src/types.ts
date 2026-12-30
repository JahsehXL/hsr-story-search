export interface FeedbackStorage {
  used_bytes: number;
  max_bytes: number;
  used_percent: number;
  total_count: number;
  pending_count: number;
  resolved_count: number;
  attachment_count: number;
  full: boolean;
  max_attachment_bytes: number;
  max_per_hour: number;
}

export interface FeedbackAttachment {
  id: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
}

export interface FeedbackContext {
  mission_id?: string;
  mission_name?: string;
  chapter?: string;
  world?: string;
  version?: string;
  line_id?: string;
  sentence_id?: string;
  speaker?: string;
  text?: string;
  script?: string;
  branch?: string;
  query?: string;
  mode?: string;
}

export interface FeedbackItem {
  id: string;
  category: 'missing' | 'display' | 'feature' | 'other' | string;
  content: string;
  context: FeedbackContext;
  status: 'pending' | 'resolved' | string;
  ip_masked: string;
  size_bytes: number;
  attachment_count: number;
  created_at: string;
  updated_at: string;
  attachments: FeedbackAttachment[];
}

export interface FeedbackListResponse {
  storage: FeedbackStorage;
  total: number;
  items: FeedbackItem[];
}

export interface Status {
  mode: 'local' | 'server';
  authenticated: boolean;
  public_readonly?: boolean;
  mcp_enabled?: boolean;
  admin: boolean;
  version: string;
  data: { ready: boolean; snapshot: string; stats: Record<string, number | string> };
  embedding: { ready: boolean; index_ready?: boolean; server_key_ready?: boolean; compatible: boolean; model: string; dimension: number; indexed: number; total: number; index_model?: string; index_request_dimensions?: number; index_identity?: { model: string; dimension: number; query_prefix: string; document_prefix: string; extra_body: Record<string, unknown> } };
  cg?: CgStatus;
  feedback?: Partial<FeedbackStorage>;
  jobs?: Job[];
}

export interface Filters { world: string; version: string; type: string; character: string }
export type SearchMode = 'text' | 'hybrid' | 'cg';
export interface Catalog { worlds: string[]; versions: string[]; types: string[]; characters: string[]; total_characters?: number }
export interface MatchedMission {
  mission_id: string;
  mission_name: string;
  chapter: string;
  world: string;
  type?: string;
  version: string;
  version_status: string;
  line_count?: number;
  exact?: boolean;
}
export interface DialogueOrigin {
  title: string;
  origins: { kind: 'trigger' | 'shared_config' | 'workflow'; name: string; task_version?: string }[];
}
export interface Result {
  dialogue_origin?: DialogueOrigin;
  chunk_id: number;
  mission_id: string;
  mission_name: string;
  chapter: string;
  world: string;
  type?: string;
  version: string;
  version_status: string;
  speaker: string;
  text: string;
  display_text?: string;
  line_id: string;
  script: string;
  branch: string;
  match_type: string;
  cg_story_location?: CgStoryTarget['location'];
  kind?: string;
  matched_field?: 'text' | 'speaker' | 'mission' | 'metadata';
  score: number;
}
export interface SearchResponse {
  results: Result[];
  matched_missions?: MatchedMission[];
  total: number;
  truncated?: boolean;
  search_mode: string;
  notice?: string;
  notice_code?: string;
  elapsed_ms: number;
  snapshot: string;
}
export interface CgStatus {
  ready: boolean;
  semantic_ready: boolean;
  revision: string;
  video_count: number;
  frame_count: number;
  embedding?: Status['embedding'];
}
export interface CgStoryTarget {
  mission_id: string;
  mission_name: string;
  line_id: string;
  script: string;
  snapshot: string;
  location?: 'caption' | 'context';
}
export interface CgHit {
  image_key: string;
  time_ms: number;
  match_kind: 'frame' | 'action';
  description: string;
  people?: string[];
  evidence_start_ms?: number | null;
  evidence_end_ms?: number | null;
  story_target?: CgStoryTarget | null;
}
export interface CgFilters { character: string; version: string; mission_id: string }
export interface CgFilterOptions {
  cg_revision: string;
  snapshot: string;
  characters: string[];
  versions: string[];
  missions: { mission_id: string; mission_name: string }[];
}
export interface CgTimeline {
  cg_revision: string;
  snapshot: string;
  video_id: string;
  filename: string;
  version: string;
  duration_ms: number;
  frames: (CgHit & { people: string[]; caption: string })[];
}
export interface CgResult {
  video_id: string;
  filename: string;
  version: string;
  hits: CgHit[];
}
export interface CgSearchResponse {
  cg_revision: string;
  snapshot: string;
  results: CgResult[];
  total: number;
  truncated: boolean;
  elapsed_ms: number;
  notice: string;
  notice_code?: string;
  search_mode: 'hybrid' | 'text';
}
export interface Mission {
  order_notice?: string;
  id: string;
  name: string;
  chapter: string;
  world: string;
  type: string;
  version: string;
  version_source: string;
  version_status: string;
}
export interface DialogueLine {
  dialogue_origin?: DialogueOrigin;
  scene_label?: string;
  id: string;
  mission_id: string;
  script: string;
  sequence: number;
  position: number;
  sentence_id: string;
  speaker: string;
  text: string;
  kind: string;
  branch: string;
  trigger: string;
}
export interface MissionResponse {
  mission: Mission;
  anchor_line_id?: string | null;
  anchor_missing?: boolean;
  lines: DialogueLine[];
  edges: { script: string; source: string; target: string; kind: string }[];
  recalls?: { name?: string; title?: string; path?: string; description?: string; verified?: boolean | number }[];
  ordered_scripts?: string[];
  optional_scripts?: string[];
  total: number;
  offset?: number;
  has_more?: boolean;
  snapshot?: string;
}
export interface Job {
  id: string;
  kind: string;
  status: string;
  phase?: string;
  done: number;
  total: number;
  message: string;
  error?: string;
  created_at?: string;
}
export interface Settings {
  recommended_embedding?: Omit<Settings['embedding'], 'api_key_set'>;
  embedding: {
    base_url: string;
    model: string;
    dimensions: number | null;
    query_prefix: string;
    document_prefix: string;
    extra_body: Record<string, unknown>;
    batch_size: number;
    concurrency: number;
    timeout: number;
    api_key_set: boolean;
  };
  updates: { repository: string; manifest_url: string; github_mirror: string };
  limits: { search_per_minute: number; daily_api_calls: number };
}
export interface Bookmark { key: string; result: Result; query: string; saved_at: string; snapshot?: string }
