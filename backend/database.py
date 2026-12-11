from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.config import DATABASE_URL, DEFAULT_PERSONA_PROMPT, DEFAULT_SPINTAX_VARS
from backend.models.orm import (
    AppSetting,
    Base,
    BrowseRule,
    DmRule,
    IntentRule,
    NoteLinkMapping,
    SafeWordReplacement,
)

engine = create_async_engine(DATABASE_URL, echo=False, future=True, connect_args={"timeout": 30})
async_session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    async with async_session_factory() as session:
        yield session


async def get_db() -> AsyncIterator[AsyncSession]:
    async with async_session_factory() as session:
        yield session


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.execute(text("PRAGMA busy_timeout=15000"))
        await conn.run_sync(Base.metadata.create_all)
        cols = (await conn.execute(text("PRAGMA table_info(publish_tasks)"))).fetchall()
        col_names = {c[1] for c in cols}
        if "source" not in col_names:
            await conn.execute(text("ALTER TABLE publish_tasks ADD COLUMN source VARCHAR(16) DEFAULT 'api'"))
        if "mark_ai_content" not in col_names:
            await conn.execute(text("ALTER TABLE publish_tasks ADD COLUMN mark_ai_content BOOLEAN DEFAULT 1"))
        if "media_hashes_json" not in col_names:
            await conn.execute(text("ALTER TABLE publish_tasks ADD COLUMN media_hashes_json TEXT DEFAULT '[]'"))
        if "golden_slot_name" not in col_names:
            await conn.execute(text("ALTER TABLE publish_tasks ADD COLUMN golden_slot_name VARCHAR(64) DEFAULT ''"))
        if "window_expires_at" not in col_names:
            await conn.execute(text("ALTER TABLE publish_tasks ADD COLUMN window_expires_at DATETIME"))
        if "reschedule_count" not in col_names:
            await conn.execute(text("ALTER TABLE publish_tasks ADD COLUMN reschedule_count INTEGER DEFAULT 0"))

        setting_cols = {c[1] for c in (await conn.execute(text("PRAGMA table_info(app_settings)"))).fetchall()}
        setting_alters = {
            "recent_publish_browse_enabled": "BOOLEAN DEFAULT 1",
            "recent_publish_window_minutes": "INTEGER DEFAULT 10",
            "recent_publish_browse_target": "INTEGER DEFAULT 2",
            "recent_publish_min_stay_sec": "INTEGER DEFAULT 6",
            "recent_publish_max_stay_sec": "INTEGER DEFAULT 18",
            "daily_rhythm_enabled": "BOOLEAN DEFAULT 1",
            "curfew_start": "VARCHAR(8) DEFAULT '00:00'",
            "curfew_end": "VARCHAR(8) DEFAULT '10:00'",
            "daily_publish_limit": "INTEGER DEFAULT 2",
            "golden_slot_1_enabled": "BOOLEAN DEFAULT 1",
            "golden_slot_1_start": "VARCHAR(8) DEFAULT '12:05'",
            "golden_slot_1_end": "VARCHAR(8) DEFAULT '13:15'",
            "golden_slot_1_weight": "INTEGER DEFAULT 35",
            "golden_slot_2_enabled": "BOOLEAN DEFAULT 1",
            "golden_slot_2_start": "VARCHAR(8) DEFAULT '18:45'",
            "golden_slot_2_end": "VARCHAR(8) DEFAULT '20:30'",
            "golden_slot_2_weight": "INTEGER DEFAULT 45",
            "golden_slot_3_enabled": "BOOLEAN DEFAULT 1",
            "golden_slot_3_start": "VARCHAR(8) DEFAULT '06:15'",
            "golden_slot_3_end": "VARCHAR(8) DEFAULT '06:50'",
            "golden_slot_3_weight": "INTEGER DEFAULT 20",
            "golden_slot_3_allow_curfew_wake": "BOOLEAN DEFAULT 1",
            "golden_slot_pick_mode": "VARCHAR(24) DEFAULT 'weighted_random'",
            "golden_in_window_random": "BOOLEAN DEFAULT 1",
            "golden_strict_window_guard": "BOOLEAN DEFAULT 1",
            "publish_min_gap_minutes": "INTEGER DEFAULT 90",
            "publish_pre_lock_minutes": "INTEGER DEFAULT 8",
            "browse_min_minutes": "INTEGER DEFAULT 4",
            "browse_max_minutes": "INTEGER DEFAULT 10",
            "daily_browse_sessions_limit": "INTEGER DEFAULT 5",
            "rest_min_minutes": "INTEGER DEFAULT 45",
            "rest_max_minutes": "INTEGER DEFAULT 135",
            "publish_hold_for_golden_window": "BOOLEAN DEFAULT 1",
            "cold_exit_probability_pct": "INTEGER DEFAULT 25",
            "weekend_offset_minutes": "INTEGER DEFAULT 45",
            "fragment_reply_in_rhythm": "BOOLEAN DEFAULT 1",
            "multi_device_stagger_minutes": "INTEGER DEFAULT 20",
            "humanize_typing_enabled": "BOOLEAN DEFAULT 1",
            "praise_like_only_pct": "INTEGER DEFAULT 60",
            "reply_dedup_similarity_pct": "INTEGER DEFAULT 70",
            "risk_cooldown_minutes": "INTEGER DEFAULT 120",
            "comment_detail_entry_pct": "INTEGER DEFAULT 35",
            "public_comment_block_offplatform": "BOOLEAN DEFAULT 1",
            "publish_media_perturb_enabled": "BOOLEAN DEFAULT 1",
            "publish_media_dedup_enabled": "BOOLEAN DEFAULT 1",
            "publish_precheck_enabled": "BOOLEAN DEFAULT 1",
            "publish_pre_warmup_enabled": "BOOLEAN DEFAULT 1",
            "publish_shuffle_tags": "BOOLEAN DEFAULT 1",
        }
        for cname, cdef in setting_alters.items():
            if cname not in setting_cols:
                await conn.execute(text(f"ALTER TABLE app_settings ADD COLUMN {cname} {cdef}"))

        dev_cols = {c[1] for c in (await conn.execute(text("PRAGMA table_info(devices)"))).fetchall()}
        if "reply_cooldown_until" not in dev_cols:
            await conn.execute(text("ALTER TABLE devices ADD COLUMN reply_cooldown_until DATETIME"))
        if "platform" not in dev_cols:
            await conn.execute(text("ALTER TABLE devices ADD COLUMN platform VARCHAR(16) DEFAULT 'ios'"))

        reply_cols = {c[1] for c in (await conn.execute(text("PRAGMA table_info(replied_records)"))).fetchall()}
        if "fail_reason" not in reply_cols:
            await conn.execute(text("ALTER TABLE replied_records ADD COLUMN fail_reason VARCHAR(256) DEFAULT ''"))
        if "like_sent" not in reply_cols:
            await conn.execute(text("ALTER TABLE replied_records ADD COLUMN like_sent BOOLEAN DEFAULT 0"))
        if "replied_at" not in reply_cols:
            await conn.execute(text("ALTER TABLE replied_records ADD COLUMN replied_at DATETIME"))

        rule_cols = {c[1] for c in (await conn.execute(text("PRAGMA table_info(browse_rules)"))).fetchall()}
        if "strict_match" not in rule_cols:
            await conn.execute(text("ALTER TABLE browse_rules ADD COLUMN strict_match BOOLEAN DEFAULT 0"))

        pub_cols = {c[1] for c in (await conn.execute(text("PRAGMA table_info(publish_tasks)"))).fetchall()}
        if "target_platform" not in pub_cols:
            await conn.execute(text("ALTER TABLE publish_tasks ADD COLUMN target_platform VARCHAR(24) DEFAULT 'xiaohongshu'"))
        if "youtube_visibility" not in pub_cols:
            await conn.execute(text("ALTER TABLE publish_tasks ADD COLUMN youtube_visibility VARCHAR(16) DEFAULT 'public'"))
    await seed_defaults()


async def seed_defaults() -> None:
    async with async_session_factory() as session:
        setting = await session.get(AppSetting, 1)
        if setting is None:
            session.add(
                AppSetting(
                    id=1,
                    reply_engine_mode="rules_first_ai_fallback",
                    ai_enabled=False,
                    ai_system_prompt=DEFAULT_PERSONA_PROMPT,
                    spintax_vars_json=json.dumps(DEFAULT_SPINTAX_VARS, ensure_ascii=False),
                )
            )

        existing_rules = (await session.execute(select(IntentRule))).scalars().first()
        if existing_rules is None:
            session.add_all(
                [
                    IntentRule(
                        name="恶意广告与黑粉过滤",
                        intent_type="IGNORE_RISK",
                        keywords="加微,兼职,刷单,骗子,假货,丑死,举报",
                        exclude_keywords="",
                        template="",
                        like_comment=False,
                        priority=10,
                    ),
                    IntentRule(
                        name="明确求单品/穿搭链接",
                        intent_type="LINK_REQUEST",
                        keywords="链接,同款,哪家,怎么买,哪里买,求店,店铺,外套,风衣,裤子,裙子,鞋子,包,内搭,开衫,毛衣,大衣",
                        exclude_keywords="AI,软件,工具,提示词,教程",
                        template="{call}，这套的同款已整理好啦，去{guide}就能看到{ending} {emoji}",
                        like_comment=True,
                        priority=20,
                    ),
                    IntentRule(
                        name="问 AI 工具 / 生成教程",
                        intent_type="AI_TOOL_QUERY",
                        keywords="AI,什么软件,哪个软件,怎么做的,怎么生成,提示词,prompt,关键词,模型,即梦,MJ,midjourney",
                        exclude_keywords="",
                        template="对哒这是 AI 穿搭灵感图{ending} 具体做法和灵感我都有整理在主页合集里，感谢喜欢 {emoji}",
                        like_comment=True,
                        priority=30,
                    ),
                    IntentRule(
                        name="纯夸赞 / 尺码身高互动",
                        intent_type="PRAISE_CHAT",
                        keywords="好看,绝了,显瘦,显高,温柔,好美,喜欢,气质,绝美,种草,高级,氛围感,身高,多重,尺码",
                        exclude_keywords="",
                        template="{谢谢|哈哈谢谢}{call}喜欢{ending} {这套配色日常穿确实舒服|今天光线也超好|我自己也很喜欢这身} {emoji}",
                        like_comment=True,
                        priority=40,
                    ),
                ]
            )

        existing_dm = (await session.execute(select(DmRule))).scalars().first()
        if existing_dm is None:
            session.add_all(
                [
                    DmRule(
                        name="私信关键词领穿搭清单",
                        keywords="链接,同款,穿搭,1,清单,怎么买",
                        reply_text="{call}久等啦！这身穿搭的同款清单发你，按图里单品名搜就能找到哦 {emoji}",
                        album_photo_index=None,
                        priority=10,
                    ),
                ]
            )

        existing_safe = (await session.execute(select(SafeWordReplacement))).scalars().first()
        if existing_safe is None:
            session.add_all(
                [
                    SafeWordReplacement(risky_word="微信", safe_variants="", action="block"),
                    SafeWordReplacement(risky_word="vx", safe_variants="", action="block"),
                    SafeWordReplacement(risky_word="绿泡泡", safe_variants="", action="block"),
                    SafeWordReplacement(risky_word="二维码", safe_variants="", action="block"),
                    SafeWordReplacement(risky_word="淘宝", safe_variants="橙色软件", action="replace"),
                    SafeWordReplacement(risky_word="私信", safe_variants="", action="block"),
                ]
            )

        existing_mapping = (await session.execute(select(NoteLinkMapping))).scalars().first()
        if existing_mapping is None:
            session.add(
                NoteLinkMapping(
                    note_title_keyword="美拉德",
                    item_keywords="风衣,外套,阔腿裤",
                    reply_template="{call}，这组美拉德风衣和阔腿裤我放主页橱窗前两个啦，点开就能看到同款{ending} {emoji}",
                    dm_guide_text="美拉德风衣清单已备好，点击主页橱窗第1-2款即可查看~",
                )
            )

        existing_browse_rule = (await session.execute(select(BrowseRule))).scalars().first()
        if existing_browse_rule is None:
            session.add_all(
                [
                    BrowseRule(
                        name="AI穿搭关键词模拟搜索",
                        rule_mode="search",
                        search_keywords="AI穿搭,美拉德风衣,显瘦搭配",
                        search_tab="图文",
                        target_channel="发现",
                        content_category="穿搭",
                        match_keywords="穿搭,风衣,大衣,显瘦",
                        duration_minutes=6,
                        min_stay_sec=8,
                        max_stay_sec=18,
                        visit_creator_profiles=True,
                        switch_content_modes=True,
                        weight=120,
                        use_in_auto_rhythm=True,
                        enabled=True,
                    ),
                    BrowseRule(
                        name="首页发现穿搭垂类逛看",
                        rule_mode="discover_category",
                        search_keywords="",
                        search_tab="全部",
                        target_channel="发现",
                        content_category="穿搭",
                        match_keywords="穿搭,OOTD,大衣,针织",
                        duration_minutes=6,
                        min_stay_sec=8,
                        max_stay_sec=20,
                        visit_creator_profiles=True,
                        switch_content_modes=True,
                        weight=100,
                        use_in_auto_rhythm=True,
                        enabled=True,
                    ),
                ]
            )

        await session.commit()
