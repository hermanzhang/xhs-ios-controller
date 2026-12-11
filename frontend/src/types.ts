export interface DeviceItem {
  udid: string;
  name: string;
  alias: string;
  xhs_account: string;
  group_name: string;
  platform?: 'ios' | 'android';
  ios_version: string;
  model: string;
  connection_type: 'usb' | 'virtual';
  wda_port: number;
  mjpeg_port: number;
  status: 'offline' | 'online' | 'running' | 'paused' | 'paused_captcha' | 'error';
  worker_mode: 'comments' | 'dm' | 'both';
  reply_depth: 'top_only' | 'all';
  auto_like: boolean;
  active_start: string;
  active_end: string;
  persona_prompt: string;
  last_error: string;
  reply_cooldown_until?: string | null;
  today_replies: number;
  current_action: string;
  monitor_stage?: string;
  current_scene?: string;
  last_scan_at?: string;
  last_scan_summary?: string;
  wda_ready: boolean;
  developer_mode: boolean;
}

export interface SystemStatus {
  diagnostics: {
    xcode_installed: boolean;
    wda_cloned: boolean;
    has_signing_identity: boolean;
    ocr_ready: boolean;
    adb_installed?: boolean;
    uiautomator2_installed?: boolean;
  };
  online_count: number;
  running_count: number;
  alert_count: number;
  today_replies: number;
  pending_notes_count: number;
  needs_human_count: number;
  pending_interactions_count?: number;
  publish_active_count: number;
}

export interface IntentRule {
  id: number;
  name: string;
  intent_type: 'LINK_REQUEST' | 'AI_TOOL_QUERY' | 'PRAISE_CHAT' | 'IGNORE_RISK';
  keywords: string;
  exclude_keywords: string;
  template: string;
  like_comment: boolean;
  priority: number;
  enabled: boolean;
  group_scope: string;
}

export interface NoteMapping {
  id: number;
  note_title_keyword: string;
  item_keywords: string;
  reply_template: string;
  dm_guide_text: string;
  album_photo_index: number | null;
  enabled: boolean;
  hit_count: number;
}

export interface PendingNote {
  id: number;
  note_fingerprint: string;
  note_title: string;
  sample_comment: string;
  screenshot_path: string;
  device_udid: string;
  status: string;
  created_at: string;
}

export interface DmRule {
  id: number;
  name: string;
  keywords: string;
  reply_text: string;
  album_photo_index: number | null;
  priority: number;
  enabled: boolean;
}

export interface SafeWord {
  id: number;
  risky_word: string;
  safe_variants: string;
  action: 'replace' | 'block';
  enabled: boolean;
}

export interface AppSettings {
  reply_engine_mode: 'rules_only' | 'ai_only' | 'rules_first_ai_fallback';
  ai_enabled: boolean;
  ai_base_url: string;
  ai_api_key_masked: string;
  has_api_key: boolean;
  ai_model: string;
  ai_system_prompt: string;
  ai_use_vision: boolean;
  hourly_limit: number;
  daily_limit: number;
  min_delay_sec: number;
  max_delay_sec: number;
  single_user_per_note_limit: number;
  praise_like_only_pct?: number;
  reply_dedup_similarity_pct?: number;
  risk_cooldown_minutes?: number;
  comment_detail_entry_pct?: number;
  public_comment_block_offplatform?: boolean;
  high_intent_keywords: string;
  webhook_url: string;
  webhook_enabled: boolean;
  spintax_vars_json: string;
  recent_publish_browse_enabled: boolean;
  recent_publish_window_minutes: number;
  recent_publish_browse_target: number;
  recent_publish_min_stay_sec: number;
  recent_publish_max_stay_sec: number;
  daily_rhythm_enabled: boolean;
  curfew_start: string;
  curfew_end: string;
  daily_publish_limit: number;
  golden_slot_1_enabled?: boolean;
  golden_slot_1_start: string;
  golden_slot_1_end: string;
  golden_slot_1_weight?: number;
  golden_slot_2_enabled?: boolean;
  golden_slot_2_start: string;
  golden_slot_2_end: string;
  golden_slot_2_weight?: number;
  golden_slot_3_enabled?: boolean;
  golden_slot_3_start?: string;
  golden_slot_3_end?: string;
  golden_slot_3_weight?: number;
  golden_slot_3_allow_curfew_wake?: boolean;
  golden_slot_pick_mode?: 'weighted_random' | 'chronological';
  golden_in_window_random?: boolean;
  golden_strict_window_guard?: boolean;
  publish_min_gap_minutes?: number;
  publish_pre_lock_minutes?: number;
  browse_min_minutes: number;
  browse_max_minutes: number;
  daily_browse_sessions_limit: number;
  rest_min_minutes: number;
  rest_max_minutes: number;
  publish_hold_for_golden_window: boolean;
  cold_exit_probability_pct?: number;
  weekend_offset_minutes?: number;
  fragment_reply_in_rhythm?: boolean;
  multi_device_stagger_minutes?: number;
  humanize_typing_enabled?: boolean;
  publish_media_perturb_enabled?: boolean;
  publish_media_dedup_enabled?: boolean;
  publish_precheck_enabled?: boolean;
  publish_pre_warmup_enabled?: boolean;
  publish_shuffle_tags?: boolean;
}

export interface RepliedLog {
  id: number;
  device_udid: string;
  channel: 'comment' | 'dm';
  note_title: string;
  user_name: string;
  comment_text: string;
  intent_type: string;
  reply_text: string;
  match_source: string;
  status: 'sent' | 'pending' | 'skipped' | 'needs_human' | 'paused_captcha' | 'failed';
  fail_reason?: string;
  like_sent?: boolean;
  screenshot_path: string;
  created_at: string;
  replied_at?: string | null;
}

export interface NoteInteractionItem {
  id: number;
  device_udid: string;
  channel: 'comment' | 'dm';
  user_name: string;
  comment_text: string;
  intent_type: string;
  reply_text: string;
  match_source: string;
  status: 'sent' | 'pending' | 'skipped' | 'needs_human' | 'paused_captcha' | 'failed';
  fail_reason?: string;
  like_sent: boolean;
  screenshot_path: string;
  created_at: string;
  replied_at: string | null;
}

export interface NoteInteractionGroup {
  note_fingerprint: string;
  note_title: string;
  cover_url: string;
  device_udid: string;
  total_count: number;
  sent_count: number;
  pending_count: number;
  skipped_count: number;
  latest_at: string;
  items: NoteInteractionItem[];
}

export interface PublishTaskItem {
  id: number;
  device_udid: string;
  target_platform?: 'xiaohongshu' | 'youtube';
  youtube_visibility?: 'public' | 'unlisted' | 'private';
  title: string;
  content: string;
  tags: string[];
  media_count: number;
  media_urls: string[];
  media_type?: 'image' | 'video';
  cover_url?: string;
  mode: 'publish' | 'draft';
  source: 'api' | 'upload' | 'ui';
  mark_ai_content: boolean;
  item_keywords: string;
  reply_template: string;
  dm_guide_text: string;
  auto_resume_worker: boolean;
  status: 'queued' | 'running' | 'completed' | 'paused_captcha' | 'failed' | 'cancelled';
  progress_message: string;
  error_message: string;
  scheduled_at: string | null;
  golden_slot_name?: string;
  window_expires_at?: string | null;
  reschedule_count?: number;
  created_at: string;
  completed_at: string | null;
  browse_count?: number;
  within_recent_window?: boolean;
}

export interface PublishBrowseLogItem {
  id: number;
  publish_task_id: number;
  note_title: string;
  publisher_udid: string;
  viewer_udid: string;
  entry_path: string;
  dwell_seconds: number;
  image_swipes: number;
  content_scrolls: number;
  status: string;
  detail: string;
  created_at: string;
}

export type BrowseRuleMode = 'search' | 'discover_category' | 'channel' | 'mixed';

export interface BrowseRuleItem {
  id: number;
  name: string;
  rule_mode: BrowseRuleMode;
  search_keywords: string;
  search_tab: string;
  target_channel: string;
  content_category: string;
  match_keywords: string;
  duration_minutes: number;
  min_stay_sec: number;
  max_stay_sec: number;
  visit_creator_profiles: boolean;
  switch_content_modes: boolean;
  strict_match?: boolean;
  weight: number;
  use_in_auto_rhythm: boolean;
  enabled: boolean;
  hit_count: number;
  created_at: string;
}

export interface FreeBrowseSessionItem {
  udid: string;
  running: boolean;
  is_manual?: boolean;
  rule_id?: number | null;
  rule_name?: string;
  rule_mode?: BrowseRuleMode;
  search_tab?: string;
  target_channel?: string;
  content_category?: string;
  match_keywords?: string;
  keyword: string;
  duration_seconds: number;
  remaining_seconds: number;
  min_stay_sec: number;
  max_stay_sec: number;
  visit_creator_profiles?: boolean;
  switch_content_modes?: boolean;
  strict_match?: boolean;
  notes_viewed: number;
  creators_visited?: number;
  channel_switches?: number;
  current_channel_label?: string;
  target_verified?: boolean;
  verification_note?: string;
  matched_notes_count?: number;
  off_topic_notes_count?: number;
  fallback_clicks_count?: number;
  drift_repairs_count?: number;
  ad_skipped_count?: number;
  audit_id?: number | null;
  screenshot_urls?: string[];
  started_at: string;
  ends_at: string;
  status: string;
  message: string;
}

export interface BrowseAuditEntryItem {
  index: number;
  title: string;
  matched: boolean;
  matched_terms: string[];
  fallback_used: boolean;
  ts: string;
}

export interface BrowseAuditTimelineItem {
  ts: string;
  kind: string;
  detail: string;
}

export interface BrowseExecutionAuditItem {
  id: number;
  device_udid: string;
  rule_id: number | null;
  rule_name: string;
  rule_mode: BrowseRuleMode | string;
  is_manual: boolean;
  strict_match: boolean;
  expected_target: string;
  target_verified: boolean;
  verification_note: string;
  status: string;
  duration_seconds: number;
  notes_viewed: number;
  matched_notes_count: number;
  off_topic_notes_count: number;
  match_rate_pct: number;
  fallback_clicks_count: number;
  drift_repairs_count: number;
  ad_skipped_count: number;
  creators_visited: number;
  channel_switches: number;
  entries: BrowseAuditEntryItem[];
  timeline: BrowseAuditTimelineItem[];
  screenshot_urls: string[];
  started_at: string;
  ended_at: string | null;
}

export interface RhythmPlanItem {
  udid: string;
  stage: string;
  next_open_at: string | null;
  last_exit_at?: string | null;
  active_browse_type: string;
  last_handled_publish_id: number;
  note: string;
}

export interface RhythmLogItem {
  id: number;
  device_udid: string;
  session_type: string;
  related_publish_task_id: number;
  duration_seconds: number;
  notes_viewed: number;
  creators_visited: number;
  detail: string;
  started_at: string;
}

export interface DailyRhythmStatus {
  daily_rhythm_enabled: boolean;
  in_curfew: boolean;
  curfew_start: string;
  curfew_end: string;
  effective_curfew_end?: string;
  daily_publish_limit: number;
  published_or_queued_today: number;
  golden_slot_pick_mode?: string;
  golden_in_window_random?: boolean;
  golden_strict_window_guard?: boolean;
  golden_slots: { key?: string; name: string; start: string; end: string; weight?: number; allow_curfew_wake?: boolean }[];
  browse_min_minutes: number;
  browse_max_minutes: number;
  daily_browse_sessions_limit: number;
  rest_min_minutes: number;
  rest_max_minutes: number;
  sessions_today: number;
  avg_browse_minutes: number;
  plans: RhythmPlanItem[];
  logs: RhythmLogItem[];
}
