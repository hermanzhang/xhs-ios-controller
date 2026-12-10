from __future__ import annotations

import asyncio
import json
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import select

from backend.automation.ocr_perception import (
    OCRBlock,
    extract_xml_interactive_elements,
    find_block,
    parse_xml_feed_ui,
)
from backend.automation.som_agent import consult_som_vlm, render_audit_tap_marker
from backend.automation.recent_browser import (
    RiskBlockAbort,
    check_screen_safe,
    handle_browse_risk_block,
    open_home_and_search,
    set_device_action_state,
    simulate_note_reading,
)
from backend.config import SCREENSHOT_DIR
from backend.core.mobile_driver import driver_xhs_app_id, is_xhs_app_id
from backend.core.device_manager import DeviceManager
from backend.core.virtual_device import VirtualDeviceSession
from backend.core.wda_client import format_exc_reason
from backend.database import get_session
from backend.models.orm import AppSetting, BrowseExecutionAudit, BrowseRule

NAV_LABELS = frozenset(
    {
        "首页", "发现", "附近", "关注", "已关注", "全部", "综合", "最新", "最热", "筛选",
        "图文", "视频", "商品", "用户", "取消", "购物", "消息", "我", "搜索", "推荐",
        "赞", "收藏", "评论", "分享", "展开", "收起",
    }
)
VALID_FEED_SCENES = frozenset({"XHS_HOME_FEED", "XHS_SEARCH_RESULTS"})
_NON_TITLE_NUM_RE = re.compile(r"^[\d.,+\-\s万千wWkK]+$")
_NON_TITLE_TIME_RE = re.compile(
    r"^(?:\d+\s*(?:秒|分钟|小时|天|周|月)前|刚刚|昨天|前天|\d{2,4}[-/.]\d{1,2}(?:[-/.]\d{1,2})?)$"
)


def _is_non_title_feed_noise(text: str) -> bool:
    """Reject like counts ('1590', '1.2万'), timestamps, nav tabs, and tiny fragments so we never tap non-card UI."""
    t = (text or "").strip()
    if not t or t in NAV_LABELS:
        return True
    if _NON_TITLE_NUM_RE.match(t) or _NON_TITLE_TIME_RE.match(t):
        return True
    alnum_cn = re.sub(r"[\W_]+", "", t)
    if len(alnum_cn) < 3 or _NON_TITLE_NUM_RE.match(alnum_cn):
        return True
    return False
DISCOVER_CATEGORY_CUES = ("穿搭", "日常", "护肤", "美妆", "摄影", "家居", "旅行", "美食", "健身")
SEARCH_TAB_ALIASES: dict[str, tuple[str, ...]] = {
    "图文": ("图文", "图片", "笔记"),
    "图片": ("图片", "图文"),
    "全部": ("全部",),
    "视频": ("视频",),
    "最新": ("最新",),
    "最热": ("最热", "热门"),
    "用户": ("用户",),
    "商品": ("商品",),
}
AD_FILTER_CUES = ("广告", "赞助", "直播中", "去购买", "热卖", "旗舰店", "带货", "立即购买", "商品详情")
COMMERCE_DETAIL_CUES = ("立即购买", "加入购物车", "商品详情", "去店铺", "已售")
MAX_AUDIT_SCREENSHOTS = 4


def _fmt_duration(seconds: int) -> str:
    sec = max(0, int(seconds))
    mins, rem = divmod(sec, 60)
    return f"{mins} 分 {rem:02d} 秒" if mins > 0 else f"{rem} 秒"


def _parse_keywords(raw: str) -> list[str]:
    parts = re.split(r"[,，/\n|｜]+", (raw or "").strip())
    return [p.strip() for p in parts if p.strip()]


@dataclass
class BrowseSessionState:
    udid: str
    duration_seconds: int
    keyword: str
    min_stay_sec: int
    max_stay_sec: int
    visit_creator_profiles: bool
    switch_content_modes: bool
    auto_resume_worker: bool
    started_at: datetime
    ends_at: datetime
    deadline_monotonic: float
    rule_id: int | None = None
    rule_name: str = ""
    rule_mode: str = "mixed"  # search | discover_category | channel | mixed
    search_tab: str = "全部"
    target_channel: str = "发现"
    content_category: str = ""
    match_keywords: str = ""
    keywords_pool: list[str] = field(default_factory=list)
    match_pool: list[str] = field(default_factory=list)
    explicit_match_pool: list[str] = field(default_factory=list)
    strict_match: bool = False
    is_manual: bool = False
    running: bool = True
    notes_viewed: int = 0
    creators_visited: int = 0
    channel_switches: int = 0
    current_channel_label: str = "发现"
    active_search_keyword: str = ""
    target_verified: bool = False
    verification_note: str = "待核验目标页面"
    matched_notes_count: int = 0
    off_topic_notes_count: int = 0
    fallback_clicks_count: int = 0
    drift_repairs_count: int = 0
    ad_skipped_count: int = 0
    som_calls_count: int = 0
    setting_ref: AppSetting | None = None
    audit_id: int | None = None
    audit_entries: list[dict[str, Any]] = field(default_factory=list)
    audit_timeline: list[dict[str, Any]] = field(default_factory=list)
    screenshot_filenames: list[str] = field(default_factory=list)
    status: str = "running"
    message: str = "准备启动拟人浏览..."
    task: asyncio.Task[Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        remaining = max(0, int(round(self.deadline_monotonic - time.monotonic()))) if self.running else 0
        return {
            "udid": self.udid,
            "running": self.running,
            "is_manual": self.is_manual,
            "strict_match": self.strict_match,
            "rule_id": self.rule_id,
            "rule_name": self.rule_name,
            "rule_mode": self.rule_mode,
            "search_tab": self.search_tab,
            "target_channel": self.target_channel,
            "content_category": self.content_category,
            "match_keywords": self.match_keywords,
            "keyword": self.keyword,
            "duration_seconds": self.duration_seconds,
            "remaining_seconds": remaining,
            "min_stay_sec": self.min_stay_sec,
            "max_stay_sec": self.max_stay_sec,
            "visit_creator_profiles": self.visit_creator_profiles,
            "switch_content_modes": self.switch_content_modes,
            "notes_viewed": self.notes_viewed,
            "creators_visited": self.creators_visited,
            "channel_switches": self.channel_switches,
            "current_channel_label": self.current_channel_label,
            "target_verified": self.target_verified,
            "verification_note": self.verification_note,
            "matched_notes_count": self.matched_notes_count,
            "off_topic_notes_count": self.off_topic_notes_count,
            "fallback_clicks_count": self.fallback_clicks_count,
            "drift_repairs_count": self.drift_repairs_count,
            "ad_skipped_count": self.ad_skipped_count,
            "audit_id": self.audit_id,
            "screenshot_urls": [f"/api/screenshots/{fn}" for fn in self.screenshot_filenames],
            "started_at": self.started_at.isoformat(),
            "ends_at": self.ends_at.isoformat(),
            "status": self.status,
            "message": self.message,
        }


class FreeBrowseSimulator:
    """Simulates multi-creator, multi-content human Xiaohongshu browsing over a user-set duration."""

    def __init__(
        self,
        manager: DeviceManager,
        workers: Any,
        lock_provider: Callable[[str], asyncio.Lock],
    ) -> None:
        self.manager = manager
        self.workers = workers
        self._lock_for = lock_provider
        self.sessions: dict[str, BrowseSessionState] = {}

    def list_sessions(self) -> list[dict[str, Any]]:
        return [s.to_dict() for s in self.sessions.values()]

    async def start_sessions(
        self,
        *,
        udids: list[str] | None,
        duration_seconds: int,
        keyword: str = "",
        min_stay_sec: int = 8,
        max_stay_sec: int = 20,
        visit_creator_profiles: bool = True,
        switch_content_modes: bool = True,
        strict_match: bool = False,
        auto_resume_worker: bool = True,
        is_manual: bool = False,
        rule_id: int | None = None,
        rule_name: str = "",
        rule_mode: str = "mixed",
        search_tab: str = "全部",
        target_channel: str = "发现",
        content_category: str = "",
        match_keywords: str = "",
    ) -> list[dict[str, Any]]:
        targets = [u.strip() for u in (udids or []) if u.strip()]
        if not targets:
            targets = [u for u, rt in self.manager.runtimes.items() if rt.wda_ready]
        else:
            targets = [u for u in targets if (rt := self.manager.get_runtime(u)) and rt.wda_ready]

        if not targets:
            raise ValueError("当前没有在线且 WDA 就绪的可控设备")

        clean_min = max(1, min(min_stay_sec, max_stay_sec))
        clean_max = max(clean_min, max_stay_sec)
        kw_pool = _parse_keywords(keyword)
        explicit_match_pool = _parse_keywords(match_keywords)
        match_pool = list(explicit_match_pool)
        if content_category.strip() and content_category.strip() != "不限" and content_category.strip() not in match_pool:
            match_pool.insert(0, content_category.strip())
        if rule_mode == "search" and not kw_pool:
            fallback_kw = (content_category or "").strip() or (match_pool[0] if match_pool else "穿搭")
            kw_pool = [fallback_kw]

        await self.stop_sessions(targets, wait_cleanup=True)

        now = datetime.now(timezone.utc)
        ends = now + timedelta(seconds=duration_seconds)
        if rule_mode == "search":
            tab_suffix = f"[{search_tab}]" if search_tab and search_tab != "全部" else ""
            init_label = f"搜索{tab_suffix}:{kw_pool[0]}"
        elif rule_mode == "discover_category":
            init_label = f"类型:{content_category or target_channel or '发现'}"
        elif rule_mode == "channel":
            init_label = f"频道:{target_channel or '发现'}"
        else:
            init_label = f"搜索:{kw_pool[0]}" if kw_pool else (target_channel or "发现")

        started: list[dict[str, Any]] = []
        for udid in targets:
            state = BrowseSessionState(
                udid=udid,
                duration_seconds=duration_seconds,
                keyword=keyword.strip(),
                rule_id=rule_id,
                rule_name=rule_name,
                rule_mode=rule_mode,
                search_tab=search_tab or "全部",
                target_channel=target_channel or "发现",
                content_category=content_category.strip(),
                match_keywords=match_keywords.strip(),
                keywords_pool=kw_pool,
                match_pool=match_pool,
                explicit_match_pool=explicit_match_pool,
                strict_match=bool(strict_match),
                min_stay_sec=clean_min,
                max_stay_sec=clean_max,
                visit_creator_profiles=visit_creator_profiles,
                switch_content_modes=switch_content_modes,
                auto_resume_worker=auto_resume_worker,
                is_manual=is_manual,
                started_at=now,
                ends_at=ends,
                deadline_monotonic=time.monotonic() + float(duration_seconds),
                current_channel_label=init_label,
            )
            self.sessions[udid] = state
            state.task = asyncio.create_task(self._run_session(state))
            started.append(state.to_dict())

        await self.manager.broadcast("browse_status", {"sessions": self.list_sessions()})
        return started

    async def start_from_rule(
        self,
        rule_id: int,
        *,
        udids: list[str] | None = None,
        duration_seconds: int | None = None,
        auto_resume_worker: bool = True,
        is_manual: bool = True,
    ) -> tuple[list[dict[str, Any]], BrowseRule]:
        async with get_session() as db:
            rule = await db.get(BrowseRule, rule_id)
            if not rule:
                raise LookupError("指定的浏览规则不存在")
            rule.hit_count = int(rule.hit_count or 0) + 1
            await db.commit()
            await db.refresh(rule)

        dur_sec = duration_seconds if duration_seconds is not None else max(60, int(rule.duration_minutes or 6) * 60)
        sessions = await self.start_sessions(
            udids=udids,
            duration_seconds=dur_sec,
            keyword=rule.search_keywords or "",
            min_stay_sec=int(rule.min_stay_sec or 8),
            max_stay_sec=int(rule.max_stay_sec or 20),
            visit_creator_profiles=bool(rule.visit_creator_profiles),
            switch_content_modes=bool(rule.switch_content_modes),
            strict_match=bool(getattr(rule, "strict_match", False)),
            auto_resume_worker=auto_resume_worker,
            is_manual=is_manual,
            rule_id=rule.id,
            rule_name=rule.name,
            rule_mode=rule.rule_mode or "search",
            search_tab=rule.search_tab or "全部",
            target_channel=rule.target_channel or "发现",
            content_category=rule.content_category or "",
            match_keywords=rule.match_keywords or "",
        )
        return sessions, rule

    async def stop_sessions(self, udids: list[str] | None = None, *, wait_cleanup: bool = True) -> list[dict[str, Any]]:
        targets = [u for u in (udids or list(self.sessions.keys())) if u in self.sessions]
        tasks_to_wait: list[asyncio.Task[Any]] = []
        for udid in targets:
            state = self.sessions[udid]
            if state.running:
                state.running = False
                state.status = "stopped"
                state.message = f"正在停止（已看 {state.notes_viewed} 篇 · 逛 {state.creators_visited} 个账号）"
                if state.task and not state.task.done():
                    state.task.cancel()
                    tasks_to_wait.append(state.task)

        if wait_cleanup and tasks_to_wait:
            await asyncio.gather(*tasks_to_wait, return_exceptions=True)

        await self.manager.broadcast("browse_status", {"sessions": self.list_sessions()})
        return [self.sessions[u].to_dict() for u in targets]

    async def stop_all(self) -> None:
        await self.stop_sessions(None, wait_cleanup=True)

    def _is_expired(self, state: BrowseSessionState) -> bool:
        return (not state.running) or (time.monotonic() >= state.deadline_monotonic)

    async def _sleep_cancellable(self, state: BrowseSessionState, seconds: float) -> bool:
        end_at = min(state.deadline_monotonic, time.monotonic() + max(0.0, seconds))
        while not self._is_expired(state):
            rem = end_at - time.monotonic()
            if rem <= 0:
                return True
            await asyncio.sleep(min(0.4, rem))
        return False

    def _progress_label(self, state: BrowseSessionState) -> str:
        rem = max(0, int(round(state.deadline_monotonic - time.monotonic())))
        return (
            f"逛[{state.current_channel_label}] · 看 {state.notes_viewed} 篇"
            f" · 切 {state.creators_visited} 博主 · 剩余 {_fmt_duration(rem)}"
        )

    def _record_event(self, state: BrowseSessionState, kind: str, detail: str) -> None:
        if len(state.audit_timeline) < 40:
            state.audit_timeline.append(
                {
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "kind": kind,
                    "detail": detail[:160],
                }
            )

    def _save_audit_screenshot(self, state: BrowseSessionState, shot: bytes | None, tag: str) -> None:
        if not shot or len(state.screenshot_filenames) >= MAX_AUDIT_SCREENSHOTS:
            return
        try:
            SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
            safe_u = re.sub(r"[^A-Za-z0-9_-]", "", state.udid)[-10:] or "dev"
            fname = f"browse_audit_{safe_u}_{int(time.time() * 1000)}_{tag}.jpg"
            (SCREENSHOT_DIR / fname).write_bytes(shot)
            state.screenshot_filenames.append(fname)
        except Exception:
            pass

    def _effective_match_terms(self, state: BrowseSessionState) -> list[str]:
        if state.explicit_match_pool and state.strict_match:
            return list(dict.fromkeys(state.explicit_match_pool))
        terms = list(state.match_pool)
        if state.active_search_keyword and state.active_search_keyword not in terms:
            terms.append(state.active_search_keyword)
        return list(dict.fromkeys(t.strip() for t in terms if t.strip()))

    def _find_matched_terms(self, text: str, terms: list[str]) -> list[str]:
        low = (text or "").lower()
        return [t for t in terms if t.lower() in low]

    def _expected_target_summary(self, state: BrowseSessionState) -> str:
        parts: list[str] = [f"模式:{state.rule_mode}"]
        if state.keywords_pool:
            parts.append(f"关键词:{','.join(state.keywords_pool[:3])}")
        if state.rule_mode == "search" and state.search_tab:
            parts.append(f"筛选:{state.search_tab}")
        if state.rule_mode in ("discover_category", "channel"):
            parts.append(f"频道:{state.target_channel}")
        if state.content_category and state.content_category != "不限":
            parts.append(f"分类:{state.content_category}")
        if state.match_keywords:
            parts.append(f"匹配词:{state.match_keywords[:40]}")
        if state.strict_match:
            parts.append("严格命中")
        return " | ".join(parts)[:250]

    def _is_ad_or_live_card(self, block: OCRBlock, all_blocks: list[OCRBlock]) -> bool:
        if any(c in block.text for c in AD_FILTER_CUES):
            return True
        for other in all_blocks:
            if 0 <= (other.cy - block.cy) <= 0.085 and abs(other.cx - block.cx) <= 0.24:
                if any(c in other.text for c in AD_FILTER_CUES):
                    return True
        return False

    def _pick_feed_card(
        self,
        blocks: list[OCRBlock],
        seen_snippets: set[str],
        match_terms: list[str] | None = None,
        state: BrowseSessionState | None = None,
        source_xml: str = "",
    ) -> tuple[float, float, str, bool, bool, bool] | None:
        """
        Inspect current screen cards (native WDA XML Cells first, OCR fallback), filter Ads/Live promos & numeric noise.
        Returns (cx, cy, snippet, kw_matched, used_fallback, had_preferred_or_no_filter) or None if no valid card exists.
        """
        # Layer 1 (Preferred): Native WDA XML XCUIElementTypeCell feed cards (immune to dark mode / OCR noise)
        if source_xml:
            xml_cards = parse_xml_feed_ui(source_xml).get("feed_cards") or []
            clean_xml: list[dict[str, Any]] = []
            xml_ads = 0
            for c in xml_cards:
                if c.get("is_ad"):
                    xml_ads += 1
                    continue
                title = str(c.get("title") or "").strip()
                if not title or _is_non_title_feed_noise(title):
                    continue
                clean_xml.append(c)
            if xml_ads > 0 and state is not None:
                state.ad_skipped_count += xml_ads
                self._record_event(state, "skipped_ad", f"XML 过滤 {xml_ads} 张广告/直播/购物卡片")
            if clean_xml:
                fresh_xml = [c for c in clean_xml if str(c["title"])[:10] not in seen_snippets]
                pool_xml = fresh_xml or clean_xml
                preferred_xml: list[dict[str, Any]] = []
                if match_terms:
                    low_terms = [t.lower() for t in match_terms if t.strip()]
                    preferred_xml = [
                        c
                        for c in pool_xml
                        if any(t in str(c.get("all_text") or c["title"]).lower() for t in low_terms)
                    ]
                if preferred_xml:
                    chosen = random.choice(preferred_xml[:6])
                    snippet = str(chosen["title"])[:16]
                    seen_snippets.add(str(chosen["title"])[:10])
                    return float(chosen["cx"]), float(chosen["cy"]), snippet, True, False, True
                chosen = random.choice(pool_xml[:6])
                snippet = str(chosen["title"])[:16]
                seen_snippets.add(str(chosen["title"])[:10])
                no_filter = not bool(match_terms)
                return float(chosen["cx"]), float(chosen["cy"]), snippet, no_filter, not no_filter, no_filter

        # Layer 2 (Fallback): OCR text blocks when XML returned no structured feed cells
        raw_candidates = [
            b
            for b in blocks
            if 0.22 <= b.cy <= 0.78
            and 0.08 <= b.cx <= 0.92
            and not _is_non_title_feed_noise(b.text)
        ]
        candidates: list[OCRBlock] = []
        skipped_here = 0
        for b in raw_candidates:
            if self._is_ad_or_live_card(b, blocks):
                skipped_here += 1
            else:
                candidates.append(b)
        if skipped_here > 0 and state is not None:
            state.ad_skipped_count += skipped_here
            self._record_event(state, "skipped_ad", f"过滤 {skipped_here} 张广告/直播/购物卡片")

        fresh = [b for b in candidates if b.text.strip()[:10] not in seen_snippets]
        preferred: list[OCRBlock] = []
        if match_terms:
            low_terms = [t.lower() for t in match_terms if t.strip()]
            preferred = [b for b in (fresh or candidates) if any(t in b.text.lower() for t in low_terms)]

        if preferred:
            chosen = random.choice(preferred[:6])
            snippet = chosen.text.strip()[:16]
            seen_snippets.add(chosen.text.strip()[:10])
            return chosen.cx, max(0.24, chosen.cy - 0.07), snippet, True, False, True

        pool = fresh or candidates
        if pool:
            chosen = random.choice(pool[:6])
            snippet = chosen.text.strip()[:16]
            seen_snippets.add(chosen.text.strip()[:10])
            no_filter = not bool(match_terms)
            return chosen.cx, max(0.24, chosen.cy - 0.07), snippet, no_filter, not no_filter, no_filter

        # Never fabricate blind random coordinates when no valid feed card is visible
        return None

    async def _apply_search_tab(
        self, driver: Any, state: BrowseSessionState, kw: str, is_virtual: bool, pre_perc: Any = None
    ) -> tuple[bool, Any]:
        tab = (state.search_tab or "全部").strip()
        if not tab or tab == "全部":
            state.current_channel_label = f"搜索:{kw}"
            return True, pre_perc
        tab_cues = SEARCH_TAB_ALIASES.get(tab, (tab,))
        perc = pre_perc
        if perc is None:
            perc, _ = await check_screen_safe(driver)
        target_btn = find_block([b for b in perc.blocks if 0.09 <= b.cy <= 0.24], tab_cues)
        if not target_btn:
            await driver.swipe_norm(0.78, 0.145, 0.30, 0.145, duration_ms=280, bezier=True)
            await self._sleep_cancellable(state, 0.15 if is_virtual else 0.6)
            perc, _ = await check_screen_safe(driver)
            target_btn = find_block([b for b in perc.blocks if 0.09 <= b.cy <= 0.24], tab_cues)
        if target_btn:
            await driver.tap_norm(target_btn.cx, target_btn.cy)
            await self._sleep_cancellable(state, 0.15 if is_virtual else 1.1)
            state.current_channel_label = f"搜索[{tab}]:{kw}"
            return True, perc
        state.current_channel_label = f"搜索[未定位{tab}]:{kw}"
        return False, perc

    async def _enter_and_verify_search(
        self, driver: Any, state: BrowseSessionState, kw: str, is_virtual: bool
    ) -> tuple[bool, Any, bytes]:
        state.active_search_keyword = kw
        allow_sugg = state.rule_mode != "search"
        perc, shot = await open_home_and_search(driver, kw, allow_suggestion=allow_sugg)
        if perc.scene != "XHS_SEARCH_RESULTS":
            state.drift_repairs_count += 1
            self._record_event(state, "drift_repaired", f"首次搜索未停留在结果页({perc.scene})，重试搜索[{kw}]")
            perc, shot = await open_home_and_search(driver, kw, allow_suggestion=False)

        tab_ok, perc = await self._apply_search_tab(driver, state, kw, is_virtual, pre_perc=perc)
        if (not is_virtual) and tab_ok and (state.search_tab or "全部").strip() != "全部":
            perc, shot = await check_screen_safe(driver)
        scene_ok = perc.scene == "XHS_SEARCH_RESULTS"
        kw_cue = kw[:2].lower()
        kw_ok = bool(not kw_cue or kw_cue in perc.full_text.lower() or is_virtual)
        state.target_verified = bool(scene_ok and tab_ok and kw_ok)
        if state.target_verified:
            state.verification_note = f"OCR已核验进入搜索结果页 · 关键词[{kw}] · 标签[{state.search_tab or '全部'}]"
            self._record_event(state, "target_verified", state.verification_note)
        else:
            state.verification_note = f"⚠️ 搜索核验未完全通过(场景:{perc.scene}, 标签:{'OK' if tab_ok else '未找到'})"
            self._record_event(state, "target_warn", state.verification_note)
        self._save_audit_screenshot(state, shot, "target")
        return state.target_verified, perc, shot

    async def _dismiss_popup_if_present(
        self, driver: Any, state: BrowseSessionState, perc: Any, is_virtual: bool
    ) -> tuple[bool, Any, bytes]:
        """Auto-dismiss blocking iOS alerts or XHS modal popups detected in native WDA XML."""
        if is_virtual or not getattr(perc, "source_xml", ""):
            return False, perc, b""
        popup = parse_xml_feed_ui(perc.source_xml).get("popup_dismiss_btn")
        if not popup:
            return False, perc, b""
        self._record_event(state, "popup_dismissed", f"XML 检测到遮挡弹窗，自动点击[{popup['label']}]关闭")
        await driver.tap_norm(float(popup["cx"]), float(popup["cy"]))
        await self._sleep_cancellable(state, random.uniform(0.55, 0.95))
        new_perc, new_shot = await check_screen_safe(driver)
        return True, new_perc, new_shot

    async def _try_som_self_heal(
        self,
        driver: Any,
        state: BrowseSessionState,
        perc: Any,
        shot: bytes,
        goal: str,
        is_virtual: bool,
    ) -> tuple[bool, Any, bytes]:
        """
        Hybrid Set-of-Mark (SoM) VLM self-healing fallback.
        Budget-capped (max 3 calls/session) and invoked ONLY when XML+FSM is stuck/drifted or blocked by unknown UI.
        """
        if is_virtual or state.som_calls_count >= 3 or state.setting_ref is None or not shot:
            return False, perc, shot
        elements = extract_xml_interactive_elements(getattr(perc, "source_xml", ""), perc.blocks, max_items=24)
        state.som_calls_count += 1
        decision = await consult_som_vlm(
            setting=state.setting_ref,
            shot_bytes=shot,
            elements=elements,
            goal=goal,
            current_scene=perc.scene,
        )
        if not decision:
            return False, perc, shot

        action = decision["action"]
        reason = decision.get("reason") or ""
        tlabel = decision.get("target_label") or ""
        self._record_event(
            state,
            "som_vlm_heal",
            f"SoM视觉自愈({decision['page_type']}) -> {action}"
            + (f" #{decision['element_id']}[{tlabel}]" if decision.get("element_id") else "")
            + (f"：{reason}" if reason else ""),
        )
        if action == "tap" and decision.get("cx") is not None and decision.get("cy") is not None:
            marked = render_audit_tap_marker(
                decision.get("som_image") or shot,
                float(decision["cx"]),
                float(decision["cy"]),
                label=tlabel,
                source=f"SoM#{decision['element_id']}",
            )
            self._save_audit_screenshot(state, marked, "som_heal")
            await driver.tap_norm(float(decision["cx"]), float(decision["cy"]))
            await self._sleep_cancellable(state, random.uniform(0.85, 1.35))
        elif action == "back":
            xml_back = parse_xml_feed_ui(getattr(perc, "source_xml", "")).get("back_btn")
            bx, by = xml_back if xml_back else (0.065, 0.075)
            await driver.tap_norm(bx, by)
            await self._sleep_cancellable(state, random.uniform(0.75, 1.15))
        elif action == "swipe_up":
            await driver.swipe_norm(0.50, 0.72, 0.48, 0.30, duration_ms=random.randint(320, 440), bezier=True)
            await self._sleep_cancellable(state, random.uniform(0.70, 1.05))
        elif action == "swipe_left_bar":
            await driver.swipe_norm(0.84, 0.155, 0.22, 0.155, duration_ms=300, bezier=True)
            await self._sleep_cancellable(state, random.uniform(0.65, 0.95))
        elif action == "launch_xhs":
            await driver.launch_app(driver_xhs_app_id(driver))
            await self._sleep_cancellable(state, random.uniform(1.1, 1.6))
        elif action == "abort":
            state.running = False
            return True, perc, shot

        new_perc, new_shot = await check_screen_safe(driver)
        return True, new_perc, new_shot

    async def _apply_home_channel_and_category(
        self, driver: Any, state: BrowseSessionState, is_virtual: bool
    ) -> tuple[bool, Any, bytes]:
        state.active_search_keyword = ""
        await self._ensure_xhs_foreground(driver, state, is_virtual)
        perc, shot = await check_screen_safe(driver)

        # FSM Step 1: Dismiss any XML popup & navigate cleanly back to XHS_HOME_FEED
        for _ in range(5):
            dismissed, perc, d_shot = await self._dismiss_popup_if_present(driver, state, perc, is_virtual)
            if dismissed and d_shot:
                shot = d_shot
            if perc.scene == "XHS_HOME_FEED":
                break
            xml_ui = parse_xml_feed_ui(getattr(perc, "source_xml", ""))
            tab_home = (xml_ui.get("tab_bar") or {}).get("首页")
            home_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx < 0.25], ("首页",))
            if tab_home:
                await driver.tap_norm(tab_home[0], tab_home[1])
            elif home_tab:
                await driver.tap_norm(home_tab.cx, home_tab.cy)
            elif perc.scene == "IOS_HOME":
                await driver.launch_app(driver_xhs_app_id(driver))
            else:
                # On sub-pages (e.g. 收到的评论和@, 笔记详情) there is no bottom tab bar: tap top-left back first
                xml_back = xml_ui.get("back_btn")
                back_btn = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
                if xml_back:
                    await driver.tap_norm(xml_back[0], xml_back[1])
                else:
                    await driver.tap_norm(back_btn.cx if back_btn else 0.065, back_btn.cy if back_btn else 0.075)
            await self._sleep_cancellable(state, 0.2 if is_virtual else random.uniform(0.85, 1.25))
            perc, shot = await check_screen_safe(driver)

        # If XML+FSM still couldn't reach XHS_HOME_FEED (e.g. unknown activity popup), try SoM VLM self-heal once
        if perc.scene != "XHS_HOME_FEED":
            healed, perc, shot = await self._try_som_self_heal(
                driver, state, perc, shot, f"回到小红书首页发现页并进入[{state.content_category or '发现'}]", is_virtual
            )
            if healed and perc.scene != "XHS_HOME_FEED":
                xml_ui = parse_xml_feed_ui(getattr(perc, "source_xml", ""))
                tab_home = (xml_ui.get("tab_bar") or {}).get("首页")
                if tab_home:
                    await driver.tap_norm(tab_home[0], tab_home[1])
                    await self._sleep_cancellable(state, random.uniform(0.85, 1.2))
                    perc, shot = await check_screen_safe(driver)

        home_ok = perc.scene == "XHS_HOME_FEED"
        if not home_ok:
            # Never tap top tabs or horizontally swipe category bars when not on XHS_HOME_FEED
            state.target_verified = False
            state.current_channel_label = f"未回到首页({perc.scene})"
            state.verification_note = f"⚠️ 未能回到首页发现页(当前场景:{perc.scene})，已中止分类切换避免误触"
            self._record_event(state, "target_warn", state.verification_note)
            self._save_audit_screenshot(state, shot, "target")
            return False, perc, shot

        # FSM Step 2: Select top primary channel ('发现'/'关注'/'附近') using XML first
        desired_ch = "发现" if state.rule_mode == "discover_category" else (state.target_channel or "发现")
        xml_ui = parse_xml_feed_ui(getattr(perc, "source_xml", ""))
        ch_xml = (xml_ui.get("top_channels") or {}).get(desired_ch)
        if ch_xml:
            if not ch_xml.get("selected"):
                await driver.tap_norm(float(ch_xml["cx"]), float(ch_xml["cy"]))
                await self._sleep_cancellable(state, 0.2 if is_virtual else random.uniform(0.65, 1.0))
                perc, shot = await check_screen_safe(driver)
        else:
            ch_fallbacks = {"关注": (0.24, 0.075), "发现": (0.45, 0.075), "附近": (0.66, 0.075)}
            ch_btn = find_block([b for b in perc.blocks if b.cy <= 0.14], (desired_ch,))
            fx, fy = ch_fallbacks.get(desired_ch, (0.45, 0.075))
            await driver.tap_norm(ch_btn.cx if ch_btn else fx, ch_btn.cy if ch_btn else fy)
            await self._sleep_cancellable(state, 0.2 if is_virtual else random.uniform(0.65, 1.0))
            perc, shot = await check_screen_safe(driver)

        # FSM Step 3: Locate & verify discover category chip (XML chips -> horizontal scroll -> expand -> SoM)
        def _find_category_target(cur_perc: Any, cat_name: str) -> tuple[float, float, str] | None:
            xui = parse_xml_feed_ui(getattr(cur_perc, "source_xml", ""))
            for chip in xui.get("category_chips") or []:
                lbl = str(chip.get("label") or "")
                if lbl == cat_name or cat_name in lbl:
                    return float(chip["cx"]), float(chip["cy"]), "XML"
            ob = find_block([b for b in cur_perc.blocks if 0.10 <= b.cy <= 0.23], (cat_name,))
            if ob:
                return ob.cx, ob.cy, "OCR"
            return None

        cat_ok = True
        cat_source = "XML"
        if state.rule_mode == "discover_category" and state.content_category and state.content_category != "不限":
            cat_hit = _find_category_target(perc, state.content_category)
            if not cat_hit and perc.scene == "XHS_HOME_FEED":
                for _swipe_idx in range(4):
                    await driver.swipe_norm(0.84, 0.155, 0.22, 0.155, duration_ms=300, bezier=True)
                    await self._sleep_cancellable(state, 0.15 if is_virtual else random.uniform(0.55, 0.85))
                    perc, shot = await check_screen_safe(driver)
                    if perc.scene != "XHS_HOME_FEED":
                        break
                    cat_hit = _find_category_target(perc, state.content_category)
                    if cat_hit:
                        self._record_event(state, "category_scroll_found", f"横向滑动发现分类条定位[{state.content_category}]({cat_hit[2]})")
                        break

            # Try right-side channel expand button if still not found in XML strip
            if not cat_hit and perc.scene == "XHS_HOME_FEED":
                exp_btn = parse_xml_feed_ui(getattr(perc, "source_xml", "")).get("category_expand_btn")
                if exp_btn:
                    await driver.tap_norm(exp_btn[0], exp_btn[1])
                    await self._sleep_cancellable(state, 0.2 if is_virtual else random.uniform(0.7, 1.0))
                    perc, shot = await check_screen_safe(driver)
                    exp_hit = find_block([b for b in perc.blocks if 0.12 <= b.cy <= 0.80], (state.content_category,))
                    if exp_hit:
                        cat_hit = (exp_hit.cx, exp_hit.cy, "EXPAND")

            if cat_hit:
                cx_cat, cy_cat, cat_source = cat_hit
                marked_cat = render_audit_tap_marker(shot, cx_cat, cy_cat, label=state.content_category, source=cat_source)
                self._save_audit_screenshot(state, marked_cat, "target")
                await driver.tap_norm(cx_cat, cy_cat)
                await self._sleep_cancellable(state, 0.2 if is_virtual else random.uniform(0.85, 1.25))
                perc, shot = await check_screen_safe(driver)
                state.current_channel_label = f"类型:{state.content_category}"
            else:
                # One SoM visual attempt to locate the category chip if VLM is enabled
                healed_cat, perc, shot = await self._try_som_self_heal(
                    driver,
                    state,
                    perc,
                    shot,
                    f"在小红书发现页顶部分类栏找到并点击[{state.content_category}]分类标签",
                    is_virtual,
                )
                if healed_cat and state.content_category in (perc.full_text or ""):
                    cat_ok = True
                    cat_source = "SoM"
                    state.current_channel_label = f"类型:{state.content_category}"
                elif (not is_virtual) and state.content_category:
                    # Smart anti-drift degradation: if this account's Home strip doesn't expose the category,
                    # cleanly switch to Search for that category instead of browsing off-topic home feed!
                    self._record_event(
                        state,
                        "category_degraded_to_search",
                        f"首页频道栏未找到[{state.content_category}]，自动降级为搜索[{state.content_category}]防止跑偏",
                    )
                    return await self._enter_and_verify_search(driver, state, state.content_category, is_virtual)
                else:
                    cat_ok = False
                    state.current_channel_label = f"发现(未定位:{state.content_category})"
        else:
            state.current_channel_label = f"频道:{desired_ch}"

        state.target_verified = bool(home_ok and cat_ok)
        if state.target_verified:
            state.verification_note = f"{cat_source}已核验首页 · {state.current_channel_label}"
            self._record_event(state, "target_verified", state.verification_note)
        else:
            state.verification_note = f"⚠️ 首页/分类核验未完全通过(场景:{perc.scene}, 分类:{'OK' if cat_ok else '未找到'})"
            self._record_event(state, "target_warn", state.verification_note)
        if not state.screenshot_filenames:
            self._save_audit_screenshot(state, shot, "target")
        return state.target_verified, perc, shot

    async def _ensure_xhs_foreground(
        self, driver: Any, state: BrowseSessionState, is_virtual: bool
    ) -> bool:
        """Verify Xiaohongshu is still the active foreground app before tapping/swiping; recover once if drifted out."""
        if is_virtual or not hasattr(driver, "active_app_bundle_id"):
            return True
        bundle = await driver.active_app_bundle_id()
        if not bundle or is_xhs_app_id(bundle):
            return True
        self._record_event(state, "app_recovered", f"检测到前台切出小红书({bundle})，尝试拉回前台")
        try:
            await driver.launch_app(driver_xhs_app_id(driver))
            if not await self._sleep_cancellable(state, random.uniform(1.0, 1.5)):
                return False
            bundle2 = await driver.active_app_bundle_id()
            return (not bundle2) or is_xhs_app_id(bundle2)
        except Exception:
            return False

    async def _ensure_expected_scene(
        self, state: BrowseSessionState, driver: Any, is_virtual: bool
    ) -> tuple[Any, bytes]:
        """Closed-loop scene guard: verify app & screen match active rule goal; self-heal if drifted."""
        await self._ensure_xhs_foreground(driver, state, is_virtual)
        perc, shot = await check_screen_safe(driver)
        expect_search = state.rule_mode == "search" or (state.rule_mode == "mixed" and bool(state.active_search_keyword))
        if expect_search and perc.scene != "XHS_SEARCH_RESULTS":
            await self._return_to_feed(driver, state, is_virtual)
            perc, shot = await check_screen_safe(driver)
            if perc.scene != "XHS_SEARCH_RESULTS" and state.drift_repairs_count < 3:
                state.drift_repairs_count += 1
                kw = state.active_search_keyword or (state.keywords_pool[0] if state.keywords_pool else "穿搭")
                self._record_event(state, "drift_repaired", f"检测到偏离页({perc.scene})，自动重进搜索[{kw}]")
                _, perc, shot = await self._enter_and_verify_search(driver, state, kw, is_virtual)
            return perc, shot

        if state.rule_mode in ("discover_category", "channel") and perc.scene != "XHS_HOME_FEED":
            await self._return_to_feed(driver, state, is_virtual)
            perc, shot = await check_screen_safe(driver)
            if perc.scene != "XHS_HOME_FEED" and state.drift_repairs_count < 3:
                state.drift_repairs_count += 1
                self._record_event(state, "drift_repaired", f"检测到偏离页({perc.scene})，恢复首页[{state.current_channel_label}]")
                _, perc, shot = await self._apply_home_channel_and_category(driver, state, is_virtual)
        return perc, shot

    async def _hunt_and_pick_card(
        self,
        state: BrowseSessionState,
        driver: Any,
        seen_snippets: set[str],
        is_virtual: bool,
        pre_perc: Any = None,
    ) -> tuple[float, float, str, bool] | None:
        """Scan up to 2~3 valid feed screens for a real card match; never tap blind coordinates or non-feed scenes."""
        eff_terms = self._effective_match_terms(state)
        max_attempts = (3 if state.strict_match else 2) if eff_terms else 1

        for attempt in range(max_attempts):
            if self._is_expired(state):
                return None
            if not await self._ensure_xhs_foreground(driver, state, is_virtual):
                self._record_event(state, "scene_skip", "前台非小红书且拉回失败，跳过本轮点击")
                return None
            if attempt == 0 and pre_perc is not None:
                perc = pre_perc
            else:
                perc, _ = await self._ensure_expected_scene(state, driver, is_virtual)

            if perc.scene not in VALID_FEED_SCENES:
                dismissed, perc, _ = await self._dismiss_popup_if_present(driver, state, perc, is_virtual)
                if perc.scene not in VALID_FEED_SCENES:
                    await self._return_to_feed(driver, state, is_virtual)
                    perc, shot_retry = await check_screen_safe(driver)
                    if perc.scene not in VALID_FEED_SCENES:
                        _, perc, _ = await self._try_som_self_heal(
                            driver,
                            state,
                            perc,
                            shot_retry,
                            f"脱离异常页面({perc.scene})并回到小红书信息流",
                            is_virtual,
                        )
                if perc.scene not in VALID_FEED_SCENES:
                    self._record_event(state, "scene_skip", f"当前页面({perc.scene})非信息流，跳过本轮避免无效点击")
                    return None

            picked_card = self._pick_feed_card(
                perc.blocks,
                seen_snippets,
                eff_terms,
                state=state,
                source_xml=getattr(perc, "source_xml", ""),
            )
            if picked_card is not None:
                cx, cy, snippet, kw_matched, used_fallback, got_clean_match = picked_card
                if got_clean_match:
                    return cx, cy, snippet, used_fallback
            else:
                cx = cy = 0.0
                snippet = ""
                used_fallback = True

            # If ads occupied screen or keywords/cards not yet found, scroll slightly to hunt real matching notes
            if attempt + 1 < (3 if state.strict_match else max(2, max_attempts)):
                self._record_event(state, "scroll_hunt", f"当前屏未命中有效卡片/被广告占位，继续下滑筛选(第{attempt + 1}次)")
                await driver.swipe_norm(
                    random.uniform(0.44, 0.56),
                    random.uniform(0.68, 0.76),
                    random.uniform(0.44, 0.56),
                    random.uniform(0.28, 0.38),
                    duration_ms=random.randint(320, 460),
                    bezier=True,
                )
                await self._sleep_cancellable(state, 0.15 if is_virtual else random.uniform(0.75, 1.15))
                continue

            if picked_card is None:
                self._record_event(state, "empty_skip", "当前屏未识别到有效笔记卡片，跳过本轮避免盲点")
                return None

            if state.strict_match and eff_terms:
                self._record_event(state, "strict_skip", f"严格命中模式：连刷 {attempt + 1} 屏未命中 {eff_terms[:3]}，跳过本次盲点")
                return None

            if used_fallback:
                state.fallback_clicks_count += 1
                self._record_event(state, "fallback_click", f"未见匹配关键词，按偏好兜底打开：{snippet}")
            return cx, cy, snippet, used_fallback
        return None

    def _extract_detail_headline(self, blocks: list[OCRBlock], fallback: str) -> str:
        cands = [
            b.text.strip()
            for b in blocks
            if 0.25 <= b.cy <= 0.74
            and len(b.text.strip()) >= 3
            and b.text.strip() not in NAV_LABELS
            and not b.text.strip().startswith("评论区")
        ]
        if cands:
            best = max(cands, key=len)
            return best[:36]
        return (fallback or "未识标题")[:36]

    def _verify_and_record_opened_note(
        self,
        state: BrowseSessionState,
        det_perc: Any,
        det_shot: bytes,
        tapped_snippet: str,
        fallback_used: bool,
    ) -> bool:
        if any(c in det_perc.full_text for c in COMMERCE_DETAIL_CUES):
            state.ad_skipped_count += 1
            self._record_event(state, "skipped_ad_detail", "误入商品/直播页，立即返回不计入阅读")
            return False

        headline = self._extract_detail_headline(det_perc.blocks, tapped_snippet)
        eff_terms = self._effective_match_terms(state)
        matched_terms = self._find_matched_terms(f"{headline} {det_perc.full_text}", eff_terms)
        is_match = True if not eff_terms else bool(matched_terms)
        if eff_terms:
            if is_match:
                state.matched_notes_count += 1
            else:
                state.off_topic_notes_count += 1

        self._save_audit_screenshot(state, det_shot, "note1")
        if len(state.audit_entries) < 50:
            state.audit_entries.append(
                {
                    "index": len(state.audit_entries) + 1,
                    "title": headline,
                    "matched": is_match,
                    "matched_terms": matched_terms[:5],
                    "fallback_used": fallback_used,
                    "ts": datetime.now(timezone.utc).isoformat(),
                }
            )
        return True

    async def _persist_audit(self, state: BrowseSessionState) -> None:
        final_status = state.status if state.status in ("completed", "stopped", "paused_captcha", "failed") else "completed"
        if not state.target_verified and final_status == "completed" and (state.rule_mode != "mixed" or state.keywords_pool):
            final_status = "drifted"
        elapsed = max(
            1,
            int(round((datetime.now(timezone.utc) - state.started_at).total_seconds())),
        )
        async with get_session() as db:
            row = BrowseExecutionAudit(
                device_udid=state.udid,
                rule_id=state.rule_id,
                rule_name=state.rule_name,
                rule_mode=state.rule_mode,
                is_manual=state.is_manual,
                strict_match=state.strict_match,
                expected_target=self._expected_target_summary(state),
                target_verified=state.target_verified,
                verification_note=state.verification_note[:250],
                status=final_status,
                duration_seconds=min(elapsed, state.duration_seconds + 30),
                notes_viewed=state.notes_viewed,
                matched_notes_count=state.matched_notes_count,
                off_topic_notes_count=state.off_topic_notes_count,
                fallback_clicks_count=state.fallback_clicks_count,
                drift_repairs_count=state.drift_repairs_count,
                ad_skipped_count=state.ad_skipped_count,
                creators_visited=state.creators_visited,
                channel_switches=state.channel_switches,
                entries_json=json.dumps(state.audit_entries, ensure_ascii=False),
                timeline_json=json.dumps(state.audit_timeline, ensure_ascii=False),
                screenshot_paths_json=json.dumps(
                    [f"/api/screenshots/{fn}" for fn in state.screenshot_filenames],
                    ensure_ascii=False,
                ),
                started_at=state.started_at,
                ended_at=datetime.now(timezone.utc),
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            state.audit_id = row.id

    async def _return_to_feed(self, driver: Any, state: BrowseSessionState, is_virtual: bool) -> str:
        for _ in range(4):
            if self._is_expired(state):
                return "OTHER"
            perc, _ = await check_screen_safe(driver)
            dismissed, perc, _ = await self._dismiss_popup_if_present(driver, state, perc, is_virtual)
            if perc.scene in ("XHS_HOME_FEED", "XHS_SEARCH_RESULTS"):
                return perc.scene
            if perc.scene == "IOS_HOME":
                await driver.launch_app(driver_xhs_app_id(driver))
                await asyncio.sleep(0.2 if is_virtual else 1.2)
                continue
            xml_ui = parse_xml_feed_ui(getattr(perc, "source_xml", ""))
            tab_home = (xml_ui.get("tab_bar") or {}).get("首页")
            xml_back = xml_ui.get("back_btn")
            if tab_home and perc.scene != "XHS_SEARCH_RESULTS":
                await driver.tap_norm(tab_home[0], tab_home[1])
            elif xml_back:
                await driver.tap_norm(xml_back[0], xml_back[1])
            else:
                back_btn = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
                await driver.tap_norm(back_btn.cx if back_btn else 0.065, back_btn.cy if back_btn else 0.075)
            await asyncio.sleep(0.15 if is_virtual else random.uniform(0.75, 1.1))
        return "OTHER"

    async def _switch_content_channel(self, state: BrowseSessionState, driver: Any, is_virtual: bool) -> None:
        """Rotate across search keywords, Home top tabs (发现/关注/附近), or Discover category chips based on rule_mode."""
        state.channel_switches += 1
        rt_msg = f"按规则[{state.rule_name or state.rule_mode}]切换浏览内容（第 {state.channel_switches} 次）..."
        await set_device_action_state(self.manager, state.udid, rt_msg)

        if state.rule_mode == "search":
            pool = state.keywords_pool or ([state.content_category] if state.content_category else ["穿搭"])
            next_kw = pool[state.channel_switches % len(pool)]
            await self._return_to_feed(driver, state, is_virtual)
            await self._enter_and_verify_search(driver, state, next_kw, is_virtual)
            return

        if state.rule_mode in ("discover_category", "channel"):
            await self._return_to_feed(driver, state, is_virtual)
            await driver.swipe_norm(0.50, 0.30, 0.50, 0.72, duration_ms=340, bezier=True)
            await self._sleep_cancellable(state, 0.2 if is_virtual else 1.1)
            await self._apply_home_channel_and_category(driver, state, is_virtual)
            return

        if state.keywords_pool:
            # Multi-keyword rotation (or alternate between single keyword and Discover feed)
            if len(state.keywords_pool) > 1:
                next_kw = state.keywords_pool[state.channel_switches % len(state.keywords_pool)]
                await self._return_to_feed(driver, state, is_virtual)
                await self._enter_and_verify_search(driver, state, next_kw, is_virtual)
                return
            elif state.channel_switches % 2 == 1:
                state.active_search_keyword = ""
                state.current_channel_label = "发现"
                await driver.launch_app(driver_xhs_app_id(driver))
                await self._sleep_cancellable(state, 0.2 if is_virtual else 1.2)
                perc, _ = await check_screen_safe(driver)
                home_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx < 0.25], ("首页",))
                if home_tab:
                    await driver.tap_norm(home_tab.cx, home_tab.cy)
                return
            else:
                kw = state.keywords_pool[0]
                await self._enter_and_verify_search(driver, state, kw, is_virtual)
                return

        # Keyword blank: switch across Home tabs / Discover category tags
        perc, _ = await check_screen_safe(driver)
        if perc.scene != "XHS_HOME_FEED":
            home_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx < 0.25], ("首页",))
            if home_tab:
                await driver.tap_norm(home_tab.cx, home_tab.cy)
                await self._sleep_cancellable(state, 0.2 if is_virtual else 1.0)
                perc, _ = await check_screen_safe(driver)

        cat_btns = [
            b for b in perc.blocks
            if 0.10 <= b.cy <= 0.22 and any(c in b.text for c in DISCOVER_CATEGORY_CUES)
        ]
        if cat_btns and random.random() < 0.5:
            picked = random.choice(cat_btns)
            state.current_channel_label = picked.text.strip()[:8]
            await driver.tap_norm(picked.cx, picked.cy)
            await self._sleep_cancellable(state, 0.2 if is_virtual else 1.1)
            return

        tab_choices = [("关注", 0.24, 0.075), ("发现", 0.45, 0.075), ("附近", 0.66, 0.075)]
        other_tabs = [t for t in tab_choices if t[0] != state.current_channel_label]
        chosen_name, fx, fy = random.choice(other_tabs or tab_choices)
        ocr_tab = find_block([b for b in perc.blocks if b.cy <= 0.15], (chosen_name,))
        await driver.tap_norm(ocr_tab.cx if ocr_tab else fx, ocr_tab.cy if ocr_tab else fy)
        state.current_channel_label = chosen_name
        await self._sleep_cancellable(state, 0.2 if is_virtual else 1.1)

    async def _visit_creator_and_second_note(
        self, state: BrowseSessionState, driver: Any, detail_perc: Any, is_virtual: bool
    ) -> None:
        """From Note Detail, click into the creator's account profile and browse another note of theirs."""
        author_target: tuple[float, float] | None = None
        follow_btn = find_block([b for b in detail_perc.blocks if b.cy <= 0.14 and b.cx >= 0.65], ("关注", "已关注"))
        if follow_btn:
            author_target = (max(0.24, follow_btn.cx - 0.30), follow_btn.cy)
        else:
            top_author = [
                b for b in detail_perc.blocks
                if 0.05 <= b.cy <= 0.13
                and 0.16 <= b.cx <= 0.68
                and not any(x in b.text for x in ("<", "返回", "关注", "详情", "分享"))
            ]
            if top_author:
                author_target = (top_author[0].cx, top_author[0].cy)
            else:
                video_author = [
                    b for b in detail_perc.blocks
                    if 0.72 <= b.cy <= 0.88 and b.cx <= 0.55 and "@" in b.text
                ]
                if video_author:
                    author_target = (video_author[0].cx, video_author[0].cy)

        if author_target is None and not is_virtual:
            return

        ax, ay = author_target or (0.35, 0.075)
        await driver.tap_norm(ax, ay)
        if not await self._sleep_cancellable(state, 0.2 if is_virtual else 1.4):
            return

        prof_perc, _ = await check_screen_safe(driver)
        is_creator = prof_perc.scene in ("XHS_CREATOR_PROFILE", "XHS_PROFILE") or any(
            k in prof_perc.full_text for k in ("获赞与收藏", "TA的", "粉丝", "发私信")
        )
        if not is_creator:
            return

        state.creators_visited += 1
        state.message = self._progress_label(state)
        await set_device_action_state(self.manager, state.udid, state.message)
        await self._sleep_cancellable(state, 0.15 if is_virtual else random.uniform(1.0, 1.8))
        if self._is_expired(state):
            return

        # Scroll creator's profile slightly and open a second post from their account
        await driver.swipe_norm(0.50, 0.72, 0.50, 0.44, duration_ms=random.randint(320, 440), bezier=True)
        await self._sleep_cancellable(state, 0.15 if is_virtual else 0.9)
        if self._is_expired(state):
            return

        prof2, _ = await check_screen_safe(driver)
        col_x = random.choice((0.26, 0.74))
        grid_cards = [b for b in prof2.blocks if 0.46 <= b.cy <= 0.82 and len(b.text.strip()) >= 3]
        if grid_cards:
            picked = random.choice(grid_cards[:4])
            await driver.tap_norm(picked.cx, max(0.48, picked.cy - 0.04))
        else:
            await driver.tap_norm(col_x, 0.62)

        if not await self._sleep_cancellable(state, 0.2 if is_virtual else 1.3):
            return

        sub_perc, _ = await check_screen_safe(driver)
        if sub_perc.scene == "XHS_NOTE_DETAIL" or not (
            {"获赞与收藏", "TA的笔记", "发私信"} & {b.text.strip() for b in sub_perc.blocks}
        ):
            rem_now = state.deadline_monotonic - time.monotonic()
            if rem_now > 0.35:
                cap_max = min(max(1.0, state.max_stay_sec * 0.7), rem_now)
                cap_min = min(state.min_stay_sec, cap_max)
                await simulate_note_reading(
                    driver=driver,
                    media_count=3,
                    min_stay=cap_min,
                    max_stay=cap_max,
                    cancel_check=lambda: self._is_expired(state),
                )
                state.notes_viewed += 1
                if is_virtual:
                    driver.browsed_notes.append(
                        {
                            "task_id": 0,
                            "title": f"{driver.active_creator} · 博主主页笔记",
                            "entry_path": "creator_profile",
                        }
                    )

        # Back out to creator profile -> back out to original note -> back out to feed handled by caller
        await driver.tap_norm(0.08, 0.07)
        await self._sleep_cancellable(state, 0.15 if is_virtual else 0.8)

    async def _run_session(self, state: BrowseSessionState) -> None:
        udid = state.udid
        rt = self.manager.get_runtime(udid)
        if not rt or not rt.wda_ready:
            state.running = False
            state.status = "failed"
            state.message = "设备离线或 WDA 未就绪"
            return

        seen_snippets: set[str] = set()
        last_switch_notes = 0
        is_virtual_init = isinstance(rt.driver, VirtualDeviceSession)
        next_switch_delta = 1 if is_virtual_init else (random.randint(3, 5) if state.rule_mode == "search" else random.randint(2, 4))

        async with self._lock_for(udid):
            existing_worker = self.workers.workers.get(udid)
            was_worker_running = bool(existing_worker and existing_worker.is_running)
            risk_paused = False
            is_virtual = isinstance(rt.driver, VirtualDeviceSession)

            async with get_session() as db:
                setting = await db.get(AppSetting, 1) or AppSetting(id=1)
            state.setting_ref = setting

            try:
                if was_worker_running:
                    await self.workers.stop_device(
                        udid,
                        status="online",
                        action_label=f"模拟真实用户浏览中（共 {state.duration_seconds}s）",
                    )

                await set_device_action_state(self.manager, udid, self._progress_label(state))
                await rt.driver.launch_app(driver_xhs_app_id(rt.driver))
                if not await self._sleep_cancellable(state, 0.2 if is_virtual else 1.5):
                    return

                initial_perc: Any = None
                if state.rule_mode == "search" or (state.rule_mode == "mixed" and state.keywords_pool):
                    first_kw = (state.keywords_pool[0] if state.keywords_pool else "") or state.content_category or "穿搭"
                    _, initial_perc, init_shot = await self._enter_and_verify_search(rt.driver, state, first_kw, is_virtual)
                elif state.rule_mode in ("discover_category", "channel"):
                    _, initial_perc, init_shot = await self._apply_home_channel_and_category(rt.driver, state, is_virtual)
                else:
                    perc, shot = await check_screen_safe(rt.driver)
                    init_shot = shot
                    xml_ui = parse_xml_feed_ui(getattr(perc, "source_xml", ""))
                    tab_home = (xml_ui.get("tab_bar") or {}).get("首页")
                    home_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx < 0.25], ("首页",))
                    if tab_home or home_tab or perc.scene != "XHS_HOME_FEED":
                        if tab_home:
                            await rt.driver.tap_norm(tab_home[0], tab_home[1])
                        elif home_tab:
                            await rt.driver.tap_norm(home_tab.cx, home_tab.cy)
                        elif xml_ui.get("back_btn"):
                            bx, by = xml_ui["back_btn"]
                            await rt.driver.tap_norm(bx, by)
                        else:
                            await rt.driver.tap_norm(0.065, 0.075)
                        if not await self._sleep_cancellable(state, 0.2 if is_virtual else 1.0):
                            return
                        perc, shot = await check_screen_safe(rt.driver)
                        init_shot = shot
                    disc_tab = find_block([b for b in perc.blocks if b.cy <= 0.15], ("发现",))
                    if disc_tab:
                        await rt.driver.tap_norm(disc_tab.cx, disc_tab.cy)
                        if not await self._sleep_cancellable(state, 0.15 if is_virtual else 0.6):
                            return
                    initial_perc = perc
                    state.target_verified = perc.scene == "XHS_HOME_FEED"
                    state.verification_note = "已核验进入混合首页推荐流" if state.target_verified else f"⚠️ 混合浏览未进入首页({perc.scene})"
                    self._record_event(state, "target_verified" if state.target_verified else "target_warn", state.verification_note)
                    self._save_audit_screenshot(state, shot, "target")

                # Strict anti-drift gate: if we are NOT on a valid feed scene even after XML+SoM recovery,
                # abort cleanly instead of blindly running 5 minutes of off-topic/invalid taps.
                if (not is_virtual) and initial_perc is not None and initial_perc.scene not in VALID_FEED_SCENES:
                    _, initial_perc, init_shot = await self._try_som_self_heal(
                        rt.driver,
                        state,
                        initial_perc,
                        init_shot,
                        f"进入小红书信息流执行规则[{state.rule_name or state.rule_mode}]",
                        is_virtual,
                    )
                    if initial_perc.scene not in VALID_FEED_SCENES:
                        self._record_event(
                            state,
                            "abort_unverified_target",
                            f"门禁拦截：当前停留在[{initial_perc.scene}]无法进入目标信息流，提前结束防跑偏",
                        )
                        state.status = "stopped"
                        state.message = f"防跑偏门禁：未能进入目标页({initial_perc.scene})，已主动退出"
                        return

                consecutive_no_entry = 0
                while not self._is_expired(state):
                    rem_sec = state.deadline_monotonic - time.monotonic()
                    if rem_sec <= 0.4:
                        break
                    if not await self._ensure_xhs_foreground(rt.driver, state, is_virtual):
                        self._record_event(state, "abort_app_lost", "小红书不在前台且拉回失败，提前结束本轮浏览")
                        break

                    # Rotate channels / keywords irregularly (1~3 notes on real devices)
                    if (
                        state.switch_content_modes
                        and state.notes_viewed >= 1
                        and (state.notes_viewed - last_switch_notes) >= next_switch_delta
                        and rem_sec > (0.5 if is_virtual else 4.0)
                    ):
                        last_switch_notes = state.notes_viewed
                        next_switch_delta = 2 if is_virtual else (random.randint(3, 5) if state.rule_mode == "search" else random.randint(2, 4))
                        initial_perc = None
                        await self._switch_content_channel(state, rt.driver, is_virtual)
                        if self._is_expired(state):
                            break

                    status_msg = self._progress_label(state)
                    state.message = status_msg
                    await set_device_action_state(self.manager, udid, status_msg)

                    # Inspect Screen 0 first when entering Search/Discover rules so top matches/ads are checked cleanly
                    should_pre_swipe = not (
                        state.notes_viewed == 0
                        and (state.rule_mode in ("search", "discover_category") or bool(state.match_pool) or (rem_sec < 2.5))
                    )
                    if should_pre_swipe:
                        pre_swipe_perc, _ = await self._ensure_expected_scene(state, rt.driver, is_virtual)
                        if pre_swipe_perc.scene not in VALID_FEED_SCENES:
                            initial_perc = pre_swipe_perc
                        else:
                            initial_perc = None
                            swipes = 1 if (state.notes_viewed == 0 and is_virtual) else random.randint(1, 4)
                            for idx in range(swipes):
                                if self._is_expired(state):
                                    break
                                rx = random.uniform(0.42, 0.58)
                                if idx == swipes - 1 and swipes >= 2 and random.random() < 0.24:
                                    await rt.driver.swipe_norm(rx, 0.40, rx, 0.59, duration_ms=random.randint(260, 380), bezier=True)
                                else:
                                    fy_start = random.uniform(0.64, 0.79)
                                    ty_end = random.uniform(0.22, 0.48)
                                    await rt.driver.swipe_norm(
                                        rx,
                                        fy_start,
                                        rx + random.uniform(-0.05, 0.05),
                                        ty_end,
                                        duration_ms=random.randint(240, 520),
                                        bezier=True,
                                    )
                                if not await self._sleep_cancellable(state, 0.15 if is_virtual else random.uniform(0.7, 2.1)):
                                    break

                    if self._is_expired(state):
                        break

                    # Natural skim-only burst (~30% on real devices after >=1 read): scroll feed covers without opening
                    rem_after_scroll = state.deadline_monotonic - time.monotonic()
                    if (not is_virtual) and state.notes_viewed >= 1 and rem_after_scroll > 8.0 and random.random() < 0.30:
                        await set_device_action_state(self.manager, udid, "刷信息流浏览封面（未点入）...")
                        await self._sleep_cancellable(state, random.uniform(1.0, 2.4))
                        continue

                    step_pre_perc = initial_perc
                    initial_perc = None
                    picked = await self._hunt_and_pick_card(state, rt.driver, seen_snippets, is_virtual, pre_perc=step_pre_perc)
                    if picked is None:
                        await self._sleep_cancellable(state, 0.2 if is_virtual else 1.1)
                        continue
                    cx, cy, tapped_snippet, fallback_used = picked
                    await rt.driver.tap_norm(cx, cy)
                    if not await self._sleep_cancellable(state, 0.2 if is_virtual else random.uniform(1.1, 1.9)):
                        break

                    if not await self._ensure_xhs_foreground(rt.driver, state, is_virtual):
                        self._record_event(state, "abort_app_lost", "点击后切出小红书且拉回失败，中止本轮避免误触桌面")
                        break

                    det_perc, det_shot = await check_screen_safe(rt.driver)
                    # Strictly require XHS_NOTE_DETAIL (never treat SpringBoard/OTHER/notification subpages as note detail!)
                    entered_detail = det_perc.scene == "XHS_NOTE_DETAIL"

                    if entered_detail:
                        consecutive_no_entry = 0
                        should_read = self._verify_and_record_opened_note(
                            state, det_perc, det_shot, tapped_snippet, fallback_used
                        )
                        if not should_read:
                            await self._return_to_feed(rt.driver, state, is_virtual)
                            continue
                        rem_now = state.deadline_monotonic - time.monotonic()
                        is_quick_bounce = (not is_virtual) and state.notes_viewed >= 1 and rem_now > 5.0 and random.random() < 0.25
                        if is_quick_bounce:
                            # Quick clickbait bounce: glance 1.4~3.2s then leave immediately
                            await self._sleep_cancellable(state, min(rem_now, random.uniform(1.4, 3.2)))
                            state.notes_viewed += 1
                        elif rem_now > 0.35:
                            is_deep_read = (not is_virtual) and random.random() < 0.25
                            scale = 1.25 if is_deep_read else 1.0
                            cap_max = min(float(state.max_stay_sec) * scale, rem_now)
                            cap_min = min(float(state.min_stay_sec), cap_max)
                            await simulate_note_reading(
                                driver=rt.driver,
                                media_count=4,
                                min_stay=cap_min,
                                max_stay=cap_max,
                                cancel_check=lambda: self._is_expired(state),
                            )
                            state.notes_viewed += 1
                            if is_virtual:
                                rt.driver.browsed_notes.append(
                                    {
                                        "task_id": 0,
                                        "title": rt.driver.note_title,
                                        "creator": rt.driver.active_creator,
                                        "channel": state.current_channel_label,
                                    }
                                )

                        # Visit the note creator's profile account & read another post (~50% or first time, never on bounce)
                        should_visit_creator = (
                            (not is_quick_bounce)
                            and state.visit_creator_profiles
                            and (state.creators_visited == 0 or random.random() < 0.45)
                            and (state.deadline_monotonic - time.monotonic()) > (0.6 if is_virtual else 5.0)
                        )
                        if should_visit_creator:
                            await self._visit_creator_and_second_note(state, rt.driver, det_perc, is_virtual)

                        await self._return_to_feed(rt.driver, state, is_virtual)
                    else:
                        consecutive_no_entry += 1
                        self._record_event(
                            state,
                            "tap_no_entry",
                            f"点击[{tapped_snippet or '卡片'}]未进入详情页(当前:{det_perc.scene})，连续第 {consecutive_no_entry} 次",
                        )
                        if consecutive_no_entry >= 4:
                            self._record_event(state, "abort_invalid_taps", "连续多次点击未进入笔记详情页，主动结束本轮避免无效操作")
                            break
                        if consecutive_no_entry >= 2:
                            await self._return_to_feed(rt.driver, state, is_virtual)
                        continue

                    if self._is_expired(state):
                        break
                    await self._sleep_cancellable(state, 0.15 if is_virtual else random.uniform(1.0, 2.4))

                state.status = "completed"
                state.message = (
                    f"模拟浏览完成（看 {state.notes_viewed} 篇 · 逛 {state.creators_visited} 博主"
                    f" · 切 {state.channel_switches} 次内容）"
                )

            except asyncio.CancelledError:
                state.status = "stopped"
                state.message = (
                    f"已停止模拟浏览（看 {state.notes_viewed} 篇 · 逛 {state.creators_visited} 博主）"
                )

            except RiskBlockAbort as risk:
                risk_paused = True
                state.status = "paused_captcha"
                state.message = risk.reason
                await handle_browse_risk_block(
                    manager=self.manager,
                    udid=udid,
                    setting=setting,
                    reason=risk.reason,
                    shot=risk.shot,
                    alert_prefix="模拟浏览触发风控",
                )

            except Exception as exc:
                state.status = "failed"
                state.message = f"模拟浏览异常：{format_exc_reason(exc)[:120]}"

            finally:
                try:
                    try:
                        await self._persist_audit(state)
                    except Exception:
                        pass
                    if not risk_paused:
                        if was_worker_running and state.auto_resume_worker:
                            await self.workers.start_device(udid)
                        else:
                            # Manual browse or stopped/failed session must exit to Home screen instead of idling in XHS
                            if state.is_manual or state.status in ("stopped", "failed"):
                                from backend.automation.daily_rhythm import exit_xhs_to_home_safe

                                await exit_xhs_to_home_safe(rt.driver, setting=setting)
                            await set_device_action_state(self.manager, udid, "待机")
                finally:
                    state.running = False
                    await self.manager.broadcast("browse_status", {"sessions": self.list_sessions()})
