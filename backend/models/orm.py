from __future__ import annotations

from datetime import datetime, timezone
from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Device(Base):
    __tablename__ = "devices"

    udid: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="iPhone")
    alias: Mapped[str] = mapped_column(String(128), default="")
    xhs_account: Mapped[str] = mapped_column(String(128), default="")
    group_name: Mapped[str] = mapped_column(String(64), default="默认分组")
    ios_version: Mapped[str] = mapped_column(String(32), default="")
    model: Mapped[str] = mapped_column(String(64), default="")
    platform: Mapped[str] = mapped_column(String(16), default="ios")  # ios | android
    connection_type: Mapped[str] = mapped_column(String(16), default="usb")  # usb | virtual
    wda_port: Mapped[int] = mapped_column(Integer, default=8100)
    mjpeg_port: Mapped[int] = mapped_column(Integer, default=9100)
    status: Mapped[str] = mapped_column(String(32), default="offline")
    worker_mode: Mapped[str] = mapped_column(String(16), default="both")  # comments | dm | both
    reply_depth: Mapped[str] = mapped_column(String(16), default="top_only")  # top_only | all
    auto_like: Mapped[bool] = mapped_column(Boolean, default=True)
    active_start: Mapped[str] = mapped_column(String(8), default="09:00")
    active_end: Mapped[str] = mapped_column(String(8), default="23:30")
    persona_prompt: Mapped[str] = mapped_column(Text, default="")
    last_error: Mapped[str] = mapped_column(Text, default="")
    reply_cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class IntentRule(Base):
    __tablename__ = "intent_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128))
    intent_type: Mapped[str] = mapped_column(String(32))  # LINK_REQUEST | AI_TOOL_QUERY | PRAISE_CHAT | IGNORE_RISK
    keywords: Mapped[str] = mapped_column(Text, default="")
    exclude_keywords: Mapped[str] = mapped_column(Text, default="")
    template: Mapped[str] = mapped_column(Text, default="")
    like_comment: Mapped[bool] = mapped_column(Boolean, default=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    group_scope: Mapped[str] = mapped_column(String(64), default="all")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class NoteLinkMapping(Base):
    __tablename__ = "note_link_mappings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    note_title_keyword: Mapped[str] = mapped_column(String(256), default="")
    item_keywords: Mapped[str] = mapped_column(Text, default="")
    reply_template: Mapped[str] = mapped_column(Text, default="")
    dm_guide_text: Mapped[str] = mapped_column(Text, default="")
    album_photo_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    hit_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class PendingNote(Base):
    __tablename__ = "pending_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    note_fingerprint: Mapped[str] = mapped_column(String(128), unique=True)
    note_title: Mapped[str] = mapped_column(String(256), default="")
    sample_comment: Mapped[str] = mapped_column(Text, default="")
    screenshot_path: Mapped[str] = mapped_column(Text, default="")
    device_udid: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | resolved | ignored
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DmRule(Base):
    __tablename__ = "dm_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128))
    keywords: Mapped[str] = mapped_column(Text, default="")
    reply_text: Mapped[str] = mapped_column(Text, default="")
    album_photo_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SafeWordReplacement(Base):
    __tablename__ = "safe_word_replacements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    risky_word: Mapped[str] = mapped_column(String(64), unique=True)
    safe_variants: Mapped[str] = mapped_column(String(256), default="")
    action: Mapped[str] = mapped_column(String(16), default="replace")  # replace | block
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class AppSetting(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    reply_engine_mode: Mapped[str] = mapped_column(String(32), default="rules_first_ai_fallback")
    ai_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    ai_base_url: Mapped[str] = mapped_column(String(256), default="https://api.deepseek.com/v1")
    ai_api_key: Mapped[str] = mapped_column(String(256), default="")
    ai_model: Mapped[str] = mapped_column(String(128), default="deepseek-chat")
    ai_system_prompt: Mapped[str] = mapped_column(Text, default="")
    ai_use_vision: Mapped[bool] = mapped_column(Boolean, default=False)
    hourly_limit: Mapped[int] = mapped_column(Integer, default=8)
    daily_limit: Mapped[int] = mapped_column(Integer, default=30)
    min_delay_sec: Mapped[int] = mapped_column(Integer, default=65)
    max_delay_sec: Mapped[int] = mapped_column(Integer, default=165)
    single_user_per_note_limit: Mapped[int] = mapped_column(Integer, default=1)
    praise_like_only_pct: Mapped[int] = mapped_column(Integer, default=60)
    reply_dedup_similarity_pct: Mapped[int] = mapped_column(Integer, default=70)
    risk_cooldown_minutes: Mapped[int] = mapped_column(Integer, default=120)
    comment_detail_entry_pct: Mapped[int] = mapped_column(Integer, default=35)
    public_comment_block_offplatform: Mapped[bool] = mapped_column(Boolean, default=True)
    high_intent_keywords: Mapped[str] = mapped_column(Text, default="合作,商务,寄拍,定制,批量,广告,广子")
    webhook_url: Mapped[str] = mapped_column(String(512), default="")
    webhook_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    spintax_vars_json: Mapped[str] = mapped_column(Text, default="{}")
    recent_publish_browse_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    recent_publish_window_minutes: Mapped[int] = mapped_column(Integer, default=10)
    recent_publish_browse_target: Mapped[int] = mapped_column(Integer, default=2)
    recent_publish_min_stay_sec: Mapped[int] = mapped_column(Integer, default=6)
    recent_publish_max_stay_sec: Mapped[int] = mapped_column(Integer, default=18)
    daily_rhythm_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    curfew_start: Mapped[str] = mapped_column(String(8), default="00:00")
    curfew_end: Mapped[str] = mapped_column(String(8), default="10:00")
    daily_publish_limit: Mapped[int] = mapped_column(Integer, default=2)
    golden_slot_1_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    golden_slot_1_start: Mapped[str] = mapped_column(String(8), default="12:05")
    golden_slot_1_end: Mapped[str] = mapped_column(String(8), default="13:15")
    golden_slot_1_weight: Mapped[int] = mapped_column(Integer, default=35)
    golden_slot_2_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    golden_slot_2_start: Mapped[str] = mapped_column(String(8), default="18:45")
    golden_slot_2_end: Mapped[str] = mapped_column(String(8), default="20:30")
    golden_slot_2_weight: Mapped[int] = mapped_column(Integer, default=45)
    golden_slot_3_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    golden_slot_3_start: Mapped[str] = mapped_column(String(8), default="06:15")
    golden_slot_3_end: Mapped[str] = mapped_column(String(8), default="06:50")
    golden_slot_3_weight: Mapped[int] = mapped_column(Integer, default=20)
    golden_slot_3_allow_curfew_wake: Mapped[bool] = mapped_column(Boolean, default=True)
    golden_slot_pick_mode: Mapped[str] = mapped_column(String(24), default="weighted_random")  # weighted_random | chronological
    golden_in_window_random: Mapped[bool] = mapped_column(Boolean, default=True)
    golden_strict_window_guard: Mapped[bool] = mapped_column(Boolean, default=True)
    publish_min_gap_minutes: Mapped[int] = mapped_column(Integer, default=90)
    publish_pre_lock_minutes: Mapped[int] = mapped_column(Integer, default=8)
    browse_min_minutes: Mapped[int] = mapped_column(Integer, default=4)
    browse_max_minutes: Mapped[int] = mapped_column(Integer, default=10)
    daily_browse_sessions_limit: Mapped[int] = mapped_column(Integer, default=5)
    rest_min_minutes: Mapped[int] = mapped_column(Integer, default=45)
    rest_max_minutes: Mapped[int] = mapped_column(Integer, default=135)
    publish_hold_for_golden_window: Mapped[bool] = mapped_column(Boolean, default=True)
    cold_exit_probability_pct: Mapped[int] = mapped_column(Integer, default=25)
    weekend_offset_minutes: Mapped[int] = mapped_column(Integer, default=45)
    fragment_reply_in_rhythm: Mapped[bool] = mapped_column(Boolean, default=True)
    multi_device_stagger_minutes: Mapped[int] = mapped_column(Integer, default=20)
    humanize_typing_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    publish_media_perturb_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    publish_media_dedup_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    publish_precheck_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    publish_pre_warmup_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    publish_shuffle_tags: Mapped[bool] = mapped_column(Boolean, default=True)


class RepliedRecord(Base):
    __tablename__ = "replied_records"
    __table_args__ = (
        UniqueConstraint("device_udid", "channel", "note_fingerprint", "comment_hash", name="uq_reply_dedup"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_udid: Mapped[str] = mapped_column(String(128), index=True)
    channel: Mapped[str] = mapped_column(String(16), default="comment")  # comment | dm
    note_fingerprint: Mapped[str] = mapped_column(String(128), default="")
    note_title: Mapped[str] = mapped_column(String(256), default="")
    user_name: Mapped[str] = mapped_column(String(128), default="")
    comment_hash: Mapped[str] = mapped_column(String(64), index=True)
    comment_text: Mapped[str] = mapped_column(Text, default="")
    intent_type: Mapped[str] = mapped_column(String(32), default="")
    reply_text: Mapped[str] = mapped_column(Text, default="")
    match_source: Mapped[str] = mapped_column(String(32), default="rule")
    status: Mapped[str] = mapped_column(String(32), default="sent")  # sent | pending | skipped | needs_human | paused_captcha | failed
    fail_reason: Mapped[str] = mapped_column(String(256), default="")
    like_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    screenshot_path: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PublishTask(Base):
    __tablename__ = "publish_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_udid: Mapped[str] = mapped_column(String(128), index=True)
    target_platform: Mapped[str] = mapped_column(String(24), default="xiaohongshu", index=True)  # xiaohongshu | youtube
    youtube_visibility: Mapped[str] = mapped_column(String(16), default="public")  # public | unlisted | private
    title: Mapped[str] = mapped_column(String(128), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    tags_json: Mapped[str] = mapped_column(Text, default="[]")
    media_paths_json: Mapped[str] = mapped_column(Text, default="[]")
    media_hashes_json: Mapped[str] = mapped_column(Text, default="[]")
    mode: Mapped[str] = mapped_column(String(16), default="publish")  # publish | draft
    source: Mapped[str] = mapped_column(String(16), default="api")  # api | upload | ui
    mark_ai_content: Mapped[bool] = mapped_column(Boolean, default=True)
    item_keywords: Mapped[str] = mapped_column(Text, default="")
    reply_template: Mapped[str] = mapped_column(Text, default="")
    dm_guide_text: Mapped[str] = mapped_column(Text, default="")
    auto_resume_worker: Mapped[bool] = mapped_column(Boolean, default=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    golden_slot_name: Mapped[str] = mapped_column(String(64), default="")
    window_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reschedule_count: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)  # queued | running | completed | paused_captcha | failed | cancelled
    progress_message: Mapped[str] = mapped_column(String(256), default="排队等待执行")
    error_message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PublishBrowseLog(Base):
    __tablename__ = "publish_browse_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    publish_task_id: Mapped[int] = mapped_column(Integer, index=True)
    note_title: Mapped[str] = mapped_column(String(128), default="")
    publisher_udid: Mapped[str] = mapped_column(String(128), default="")
    viewer_udid: Mapped[str] = mapped_column(String(128), index=True)
    entry_path: Mapped[str] = mapped_column(String(32), default="search")  # search | profile | virtual
    dwell_seconds: Mapped[int] = mapped_column(Integer, default=0)
    image_swipes: Mapped[int] = mapped_column(Integer, default=0)
    content_scrolls: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(32), default="completed")  # completed | not_found | paused_captcha | failed
    detail: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)


class RhythmSessionLog(Base):
    __tablename__ = "rhythm_session_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_udid: Mapped[str] = mapped_column(String(128), index=True)
    session_type: Mapped[str] = mapped_column(String(32), default="free_browse")  # free_browse | post_publish_browse | curfew_exit | rest_break
    related_publish_task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    notes_viewed: Mapped[int] = mapped_column(Integer, default=0)
    creators_visited: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[str] = mapped_column(String(256), default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BrowseRule(Base):
    __tablename__ = "browse_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128))
    rule_mode: Mapped[str] = mapped_column(String(32), default="search")  # search | discover_category | channel | mixed
    search_keywords: Mapped[str] = mapped_column(Text, default="")
    search_tab: Mapped[str] = mapped_column(String(32), default="全部")  # 全部 | 图文 | 视频 | 最新 | 最热
    target_channel: Mapped[str] = mapped_column(String(32), default="发现")  # 发现 | 关注 | 附近
    content_category: Mapped[str] = mapped_column(String(64), default="穿搭")  # 穿搭 | 美妆 | 护肤 | 日常 | 家居 | 旅行 | 美食 | 摄影 | 健身 ...
    match_keywords: Mapped[str] = mapped_column(Text, default="")
    duration_minutes: Mapped[int] = mapped_column(Integer, default=6)
    min_stay_sec: Mapped[int] = mapped_column(Integer, default=8)
    max_stay_sec: Mapped[int] = mapped_column(Integer, default=20)
    visit_creator_profiles: Mapped[bool] = mapped_column(Boolean, default=True)
    switch_content_modes: Mapped[bool] = mapped_column(Boolean, default=True)
    strict_match: Mapped[bool] = mapped_column(Boolean, default=False)
    weight: Mapped[int] = mapped_column(Integer, default=100)
    use_in_auto_rhythm: Mapped[bool] = mapped_column(Boolean, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    hit_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class DeviceRhythmState(Base):
    __tablename__ = "device_rhythm_states"

    device_udid: Mapped[str] = mapped_column(String(128), primary_key=True)
    stage: Mapped[str] = mapped_column(String(32), default="idle")
    next_open_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_exit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_handled_publish_id: Mapped[int] = mapped_column(Integer, default=0)
    curfew_terminated_date: Mapped[str] = mapped_column(String(16), default="")
    note: Mapped[str] = mapped_column(String(256), default="等待调度")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class BrowseExecutionAudit(Base):
    __tablename__ = "browse_execution_audits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_udid: Mapped[str] = mapped_column(String(128), index=True)
    rule_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    rule_name: Mapped[str] = mapped_column(String(128), default="")
    rule_mode: Mapped[str] = mapped_column(String(32), default="mixed")
    is_manual: Mapped[bool] = mapped_column(Boolean, default=False)
    strict_match: Mapped[bool] = mapped_column(Boolean, default=False)
    expected_target: Mapped[str] = mapped_column(String(256), default="")
    target_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    verification_note: Mapped[str] = mapped_column(String(256), default="")
    status: Mapped[str] = mapped_column(String(32), default="completed")
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    notes_viewed: Mapped[int] = mapped_column(Integer, default=0)
    matched_notes_count: Mapped[int] = mapped_column(Integer, default=0)
    off_topic_notes_count: Mapped[int] = mapped_column(Integer, default=0)
    fallback_clicks_count: Mapped[int] = mapped_column(Integer, default=0)
    drift_repairs_count: Mapped[int] = mapped_column(Integer, default=0)
    ad_skipped_count: Mapped[int] = mapped_column(Integer, default=0)
    creators_visited: Mapped[int] = mapped_column(Integer, default=0)
    channel_switches: Mapped[int] = mapped_column(Integer, default=0)
    entries_json: Mapped[str] = mapped_column(Text, default="[]")
    timeline_json: Mapped[str] = mapped_column(Text, default="[]")
    screenshot_paths_json: Mapped[str] = mapped_column(Text, default="[]")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
