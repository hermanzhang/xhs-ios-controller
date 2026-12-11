from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, Field, model_validator


class DeviceUpdate(BaseModel):
    alias: str | None = None
    xhs_account: str | None = None
    group_name: str | None = None
    worker_mode: Literal["comments", "dm", "both"] | None = None
    reply_depth: Literal["top_only", "all"] | None = None
    auto_like: bool | None = None
    active_start: str | None = None
    active_end: str | None = None
    persona_prompt: str | None = None


class DeviceOut(BaseModel):
    udid: str
    name: str
    alias: str
    xhs_account: str
    group_name: str
    ios_version: str
    model: str
    platform: str = "ios"
    connection_type: str
    wda_port: int
    mjpeg_port: int
    status: str
    worker_mode: str
    reply_depth: str
    auto_like: bool
    active_start: str
    active_end: str
    persona_prompt: str
    last_error: str
    reply_cooldown_until: datetime | None = None
    today_replies: int = 0
    current_action: str = "待机"
    monitor_stage: str = "idle"
    current_scene: str = "待识别"
    last_scan_at: str = ""
    last_scan_summary: str = ""

    model_config = {"from_attributes": True}


class IntentRuleIn(BaseModel):
    name: str
    intent_type: Literal["LINK_REQUEST", "AI_TOOL_QUERY", "PRAISE_CHAT", "IGNORE_RISK"]
    keywords: str = ""
    exclude_keywords: str = ""
    template: str = ""
    like_comment: bool = True
    priority: int = 100
    enabled: bool = True
    group_scope: str = "all"


class IntentRuleOut(IntentRuleIn):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}


class NoteMappingIn(BaseModel):
    note_title_keyword: str = ""
    item_keywords: str = ""
    reply_template: str
    dm_guide_text: str = ""
    album_photo_index: int | None = None
    enabled: bool = True


class NoteMappingOut(NoteMappingIn):
    id: int
    hit_count: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class PendingNoteResolveIn(BaseModel):
    note_title_keyword: str
    item_keywords: str = ""
    reply_template: str
    dm_guide_text: str = ""
    album_photo_index: int | None = None


class PendingNoteOut(BaseModel):
    id: int
    note_fingerprint: str
    note_title: str
    sample_comment: str
    screenshot_path: str
    device_udid: str
    status: str
    created_at: datetime

    model_config = {"from_attributes": True}


class DmRuleIn(BaseModel):
    name: str
    keywords: str
    reply_text: str
    album_photo_index: int | None = None
    priority: int = 100
    enabled: bool = True


class DmRuleOut(DmRuleIn):
    id: int
    created_at: datetime

    model_config = {"from_attributes": True}


class SafeWordIn(BaseModel):
    risky_word: str
    safe_variants: str = ""
    action: Literal["replace", "block"] = "replace"
    enabled: bool = True


class SafeWordOut(SafeWordIn):
    id: int

    model_config = {"from_attributes": True}


class AppSettingUpdate(BaseModel):
    reply_engine_mode: Literal["rules_only", "ai_only", "rules_first_ai_fallback"] | None = None
    ai_enabled: bool | None = None
    ai_base_url: str | None = None
    ai_api_key: str | None = None
    ai_model: str | None = None
    ai_system_prompt: str | None = None
    ai_use_vision: bool | None = None
    hourly_limit: int | None = Field(default=None, ge=1, le=200)
    daily_limit: int | None = Field(default=None, ge=1, le=1000)
    min_delay_sec: int | None = Field(default=None, ge=5, le=600)
    max_delay_sec: int | None = Field(default=None, ge=5, le=1200)
    single_user_per_note_limit: int | None = Field(default=None, ge=1, le=20)
    praise_like_only_pct: int | None = Field(default=None, ge=0, le=100)
    reply_dedup_similarity_pct: int | None = Field(default=None, ge=40, le=95)
    risk_cooldown_minutes: int | None = Field(default=None, ge=10, le=480)
    comment_detail_entry_pct: int | None = Field(default=None, ge=0, le=100)
    public_comment_block_offplatform: bool | None = None
    high_intent_keywords: str | None = None
    webhook_url: str | None = None
    webhook_enabled: bool | None = None
    spintax_vars_json: str | None = None
    recent_publish_browse_enabled: bool | None = None
    recent_publish_window_minutes: int | None = Field(default=None, ge=1, le=120)
    recent_publish_browse_target: int | None = Field(default=None, ge=1, le=20)
    recent_publish_min_stay_sec: int | None = Field(default=None, ge=1, le=60)
    recent_publish_max_stay_sec: int | None = Field(default=None, ge=2, le=120)
    daily_rhythm_enabled: bool | None = None
    curfew_start: str | None = None
    curfew_end: str | None = None
    daily_publish_limit: int | None = Field(default=None, ge=1, le=10)
    golden_slot_1_enabled: bool | None = None
    golden_slot_1_start: str | None = None
    golden_slot_1_end: str | None = None
    golden_slot_1_weight: int | None = Field(default=None, ge=1, le=500)
    golden_slot_2_enabled: bool | None = None
    golden_slot_2_start: str | None = None
    golden_slot_2_end: str | None = None
    golden_slot_2_weight: int | None = Field(default=None, ge=1, le=500)
    golden_slot_3_enabled: bool | None = None
    golden_slot_3_start: str | None = None
    golden_slot_3_end: str | None = None
    golden_slot_3_weight: int | None = Field(default=None, ge=1, le=500)
    golden_slot_3_allow_curfew_wake: bool | None = None
    golden_slot_pick_mode: Literal["weighted_random", "chronological"] | None = None
    golden_in_window_random: bool | None = None
    golden_strict_window_guard: bool | None = None
    publish_min_gap_minutes: int | None = Field(default=None, ge=0, le=360)
    publish_pre_lock_minutes: int | None = Field(default=None, ge=1, le=60)
    browse_min_minutes: int | None = Field(default=None, ge=1, le=10)
    browse_max_minutes: int | None = Field(default=None, ge=1, le=10)
    daily_browse_sessions_limit: int | None = Field(default=None, ge=1, le=20)
    rest_min_minutes: int | None = Field(default=None, ge=5, le=240)
    rest_max_minutes: int | None = Field(default=None, ge=10, le=360)
    publish_hold_for_golden_window: bool | None = None
    cold_exit_probability_pct: int | None = Field(default=None, ge=0, le=100)
    weekend_offset_minutes: int | None = Field(default=None, ge=0, le=180)
    fragment_reply_in_rhythm: bool | None = None
    multi_device_stagger_minutes: int | None = Field(default=None, ge=0, le=90)
    humanize_typing_enabled: bool | None = None
    publish_media_perturb_enabled: bool | None = None
    publish_media_dedup_enabled: bool | None = None
    publish_precheck_enabled: bool | None = None
    publish_pre_warmup_enabled: bool | None = None
    publish_shuffle_tags: bool | None = None


class SpintaxPreviewRequest(BaseModel):
    template: str
    count: int = Field(default=5, ge=1, le=20)
    apply_safe_words: bool = True
    spintax_vars: dict[str, str] | None = None


class ReplySimulateRequest(BaseModel):
    note_title: str = "秋日美拉德穿搭分享"
    comment_text: str
    user_name: str = "测试粉丝"
    channel: Literal["comment", "dm"] = "comment"


class TouchRequest(BaseModel):
    x: float  # normalized 0..1
    y: float  # normalized 0..1


class SwipeRequest(BaseModel):
    from_x: float
    from_y: float
    to_x: float
    to_y: float
    duration_ms: int = 380


class TextInputRequest(BaseModel):
    text: str
    submit: bool = False


class GroupCommandRequest(BaseModel):
    udids: list[str]
    action: Literal["tap", "swipe_up", "swipe_down", "launch_xhs", "launch_youtube", "home", "start_worker", "stop_worker"]
    x: float | None = None
    y: float | None = None
    jitter: bool = True


class RepliedRecordOut(BaseModel):
    id: int
    device_udid: str
    channel: str
    note_fingerprint: str
    note_title: str
    user_name: str
    comment_hash: str
    comment_text: str
    intent_type: str
    reply_text: str
    match_source: str
    status: str
    fail_reason: str = ""
    like_sent: bool = False
    screenshot_path: str
    created_at: datetime
    replied_at: datetime | None = None

    model_config = {"from_attributes": True}


class InteractionSyncRequest(BaseModel):
    device_udid: str = ""
    mode: Literal["quick", "full"] = "quick"
    clean_dirty: bool = True


class ManualInteractionReplyRequest(BaseModel):
    reply_text: str = Field(..., min_length=1, max_length=500)
    execute_on_phone: bool = True


class ApiStatusResponse(BaseModel):
    ok: bool
    message: str = ""
    data: Any = None


class PublishLinkMappingIn(BaseModel):
    item_keywords: str = ""
    reply_template: str = ""
    dm_guide_text: str = ""


class PublishRequest(BaseModel):
    device_udid: str | None = None
    target_udids: list[str] = Field(default_factory=list)
    group_name: str = ""
    target_platform: Literal["xiaohongshu", "youtube"] = "xiaohongshu"
    youtube_visibility: Literal["public", "unlisted", "private"] = "public"
    title: str = Field(..., min_length=1, max_length=100)
    content: str = ""
    tags: list[str] = Field(default_factory=list)
    images: list[str] = Field(default_factory=list, max_length=18)
    videos: list[str] = Field(default_factory=list, max_length=3)
    mode: Literal["publish", "draft"] = "publish"
    source: Literal["api", "upload", "ui"] = "api"
    mark_ai_content: bool = True
    scheduled_at: datetime | None = None
    respect_golden_window: bool | None = None
    auto_resume_worker: bool = True
    link_mapping: PublishLinkMappingIn | None = None

    @model_validator(mode="after")
    def _validate_media_non_empty(self) -> "PublishRequest":
        if not self.images and not self.videos:
            raise ValueError("请至少提供 1 张图片或 1 个视频")
        if self.target_platform == "youtube" and not self.videos:
            raise ValueError("YouTube Shorts 发布仅支持视频，请通过 videos 字段或上传 1 个视频文件")
        return self


class PublishTaskOut(BaseModel):
    id: int
    device_udid: str
    target_platform: str = "xiaohongshu"
    youtube_visibility: str = "public"
    title: str
    content: str
    tags: list[str]
    media_count: int
    media_urls: list[str]
    media_type: str = "image"
    cover_url: str = ""
    mode: str
    source: str
    mark_ai_content: bool
    item_keywords: str
    reply_template: str
    dm_guide_text: str
    auto_resume_worker: bool
    status: str
    progress_message: str
    error_message: str
    scheduled_at: datetime | None
    golden_slot_name: str = ""
    window_expires_at: datetime | None = None
    reschedule_count: int = 0
    created_at: datetime
    completed_at: datetime | None
    browse_count: int = 0
    within_recent_window: bool = False


class PublishTaskUpdateIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=100)
    content: str | None = None
    tags: list[str] | None = None
    mode: Literal["publish", "draft"] | None = None
    youtube_visibility: Literal["public", "unlisted", "private"] | None = None
    mark_ai_content: bool | None = None


class PublishBrowseRequest(BaseModel):
    viewer_udids: list[str] = Field(default_factory=list)


class PublishBrowseLogOut(BaseModel):
    id: int
    publish_task_id: int
    note_title: str
    publisher_udid: str
    viewer_udid: str
    entry_path: str
    dwell_seconds: int
    image_swipes: int
    content_scrolls: int
    status: str
    detail: str
    created_at: datetime

    model_config = {"from_attributes": True}


class FreeBrowseStartRequest(BaseModel):
    udids: list[str] = Field(default_factory=list)
    rule_id: int | None = None
    rule_mode: Literal["search", "discover_category", "channel", "mixed"] = "mixed"
    search_tab: str = "全部"
    target_channel: str = "发现"
    content_category: str = ""
    match_keywords: str = ""
    duration_minutes: float | None = Field(default=None, gt=0, le=240)
    duration_seconds: int | None = Field(default=None, ge=1, le=14400)
    keyword: str = ""
    min_stay_sec: int = Field(default=8, ge=1, le=120)
    max_stay_sec: int = Field(default=20, ge=1, le=180)
    visit_creator_profiles: bool = True
    switch_content_modes: bool = True
    strict_match: bool = False
    auto_resume_worker: bool = True


class FreeBrowseStopRequest(BaseModel):
    udids: list[str] = Field(default_factory=list)


class BrowseRuleIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    rule_mode: Literal["search", "discover_category", "channel", "mixed"] = "search"
    search_keywords: str = ""
    search_tab: str = "全部"
    target_channel: str = "发现"
    content_category: str = "穿搭"
    match_keywords: str = ""
    duration_minutes: int = Field(default=6, ge=1, le=120)
    min_stay_sec: int = Field(default=8, ge=1, le=120)
    max_stay_sec: int = Field(default=20, ge=1, le=180)
    visit_creator_profiles: bool = True
    switch_content_modes: bool = True
    strict_match: bool = False
    weight: int = Field(default=100, ge=1, le=1000)
    use_in_auto_rhythm: bool = True
    enabled: bool = True


class BrowseRuleOut(BrowseRuleIn):
    id: int
    hit_count: int
    created_at: datetime

    model_config = {"from_attributes": True}


class BrowseRuleRunRequest(BaseModel):
    udids: list[str] = Field(default_factory=list)
    duration_seconds: int | None = Field(default=None, ge=1, le=14400)
    auto_resume_worker: bool = True
