from __future__ import annotations

import asyncio
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import select

from backend.automation.ocr_perception import OCRBlock, find_block
from backend.automation.recent_browser import (
    RiskBlockAbort,
    check_screen_safe,
    handle_browse_risk_block,
    open_home_and_search,
    set_device_action_state,
    simulate_note_reading,
)
from backend.config import XHS_BUNDLE_ID
from backend.core.device_manager import DeviceManager
from backend.core.virtual_device import VirtualDeviceSession
from backend.database import get_session
from backend.models.orm import AppSetting, BrowseRule

NAV_LABELS = frozenset(
    {"首页", "发现", "附近", "关注", "全部", "最新", "最热", "用户", "取消", "购物", "消息", "我", "搜索", "推荐"}
)
DISCOVER_CATEGORY_CUES = ("穿搭", "日常", "护肤", "美妆", "摄影", "家居", "旅行", "美食", "健身")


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
    is_manual: bool = False
    running: bool = True
    notes_viewed: int = 0
    creators_visited: int = 0
    channel_switches: int = 0
    current_channel_label: str = "发现"
    status: str = "running"
    message: str = "准备启动拟人浏览..."
    task: asyncio.Task[Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        remaining = max(0, int(round(self.deadline_monotonic - time.monotonic()))) if self.running else 0
        return {
            "udid": self.udid,
            "running": self.running,
            "is_manual": self.is_manual,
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
        match_pool = _parse_keywords(match_keywords)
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

    def _pick_feed_card(
        self, blocks: list[OCRBlock], seen_snippets: set[str], match_pool: list[str] | None = None
    ) -> tuple[float, float, str]:
        candidates = [
            b
            for b in blocks
            if 0.22 <= b.cy <= 0.78
            and 0.08 <= b.cx <= 0.92
            and len(b.text.strip()) >= 3
            and b.text.strip() not in NAV_LABELS
        ]
        fresh = [b for b in candidates if b.text.strip()[:10] not in seen_snippets]
        preferred: list[OCRBlock] = []
        if match_pool:
            low_terms = [t.lower() for t in match_pool if t.strip()]
            preferred = [b for b in (fresh or candidates) if any(t in b.text.lower() for t in low_terms)]
        pool = preferred or fresh or candidates
        if pool:
            chosen = random.choice(pool[:6])
            snippet = chosen.text.strip()[:10]
            seen_snippets.add(snippet)
            return chosen.cx, max(0.24, chosen.cy - 0.05), snippet
        col_x = random.choice((0.27, 0.73)) + random.uniform(-0.04, 0.04)
        return col_x, random.uniform(0.32, 0.62), ""

    async def _apply_search_tab(self, driver: Any, state: BrowseSessionState, kw: str, is_virtual: bool) -> None:
        tab = (state.search_tab or "全部").strip()
        if not tab or tab == "全部":
            state.current_channel_label = f"搜索:{kw}"
            return
        perc, _ = await check_screen_safe(driver)
        target_btn = find_block([b for b in perc.blocks if 0.09 <= b.cy <= 0.23], (tab,))
        if target_btn:
            await driver.tap_norm(target_btn.cx, target_btn.cy)
            await self._sleep_cancellable(state, 0.2 if is_virtual else 1.1)
        state.current_channel_label = f"搜索[{tab}]:{kw}"

    async def _apply_home_channel_and_category(
        self, driver: Any, state: BrowseSessionState, is_virtual: bool
    ) -> None:
        perc, _ = await check_screen_safe(driver)
        if perc.scene != "XHS_HOME_FEED":
            home_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx < 0.25], ("首页",))
            await driver.tap_norm(home_tab.cx if home_tab else 0.10, home_tab.cy if home_tab else 0.95)
            await self._sleep_cancellable(state, 0.2 if is_virtual else 1.0)
            perc, _ = await check_screen_safe(driver)

        desired_ch = "发现" if state.rule_mode == "discover_category" else (state.target_channel or "发现")
        ch_fallbacks = {"关注": (0.24, 0.075), "发现": (0.45, 0.075), "附近": (0.66, 0.075)}
        ch_btn = find_block([b for b in perc.blocks if b.cy <= 0.14], (desired_ch,))
        fx, fy = ch_fallbacks.get(desired_ch, (0.45, 0.075))
        await driver.tap_norm(ch_btn.cx if ch_btn else fx, ch_btn.cy if ch_btn else fy)
        await self._sleep_cancellable(state, 0.2 if is_virtual else 0.8)

        if state.rule_mode == "discover_category" and state.content_category and state.content_category != "不限":
            perc, _ = await check_screen_safe(driver)
            cat_btn = find_block(
                [b for b in perc.blocks if 0.10 <= b.cy <= 0.22],
                (state.content_category,),
            )
            if cat_btn:
                await driver.tap_norm(cat_btn.cx, cat_btn.cy)
                await self._sleep_cancellable(state, 0.2 if is_virtual else 1.0)
            state.current_channel_label = f"类型:{state.content_category}"
        else:
            state.current_channel_label = f"频道:{desired_ch}"

    async def _return_to_feed(self, driver: Any, state: BrowseSessionState, is_virtual: bool) -> str:
        for _ in range(4):
            if self._is_expired(state):
                return "OTHER"
            perc, _ = await check_screen_safe(driver)
            if perc.scene in ("XHS_HOME_FEED", "XHS_SEARCH_RESULTS"):
                return perc.scene
            back_btn = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<"))
            await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
            await asyncio.sleep(0.15 if is_virtual else 0.9)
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
            await open_home_and_search(driver, next_kw)
            await self._apply_search_tab(driver, state, next_kw, is_virtual)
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
                await open_home_and_search(driver, next_kw)
                await self._apply_search_tab(driver, state, next_kw, is_virtual)
                return
            elif state.channel_switches % 2 == 1:
                state.current_channel_label = "发现"
                await driver.launch_app(XHS_BUNDLE_ID)
                await self._sleep_cancellable(state, 0.2 if is_virtual else 1.2)
                perc, _ = await check_screen_safe(driver)
                home_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx < 0.25], ("首页",))
                if home_tab:
                    await driver.tap_norm(home_tab.cx, home_tab.cy)
                return
            else:
                kw = state.keywords_pool[0]
                await open_home_and_search(driver, kw)
                await self._apply_search_tab(driver, state, kw, is_virtual)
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
        next_switch_delta = 1 if isinstance(rt.driver, VirtualDeviceSession) else random.randint(1, 3)

        async with self._lock_for(udid):
            existing_worker = self.workers.workers.get(udid)
            was_worker_running = bool(existing_worker and existing_worker.is_running)
            risk_paused = False
            is_virtual = isinstance(rt.driver, VirtualDeviceSession)

            async with get_session() as db:
                setting = await db.get(AppSetting, 1) or AppSetting(id=1)

            try:
                if was_worker_running:
                    await self.workers.stop_device(
                        udid,
                        status="online",
                        action_label=f"模拟真实用户浏览中（共 {state.duration_seconds}s）",
                    )

                await set_device_action_state(self.manager, udid, self._progress_label(state))
                await rt.driver.launch_app(XHS_BUNDLE_ID)
                if not await self._sleep_cancellable(state, 0.2 if is_virtual else 1.5):
                    return

                if state.rule_mode == "search" or (state.rule_mode == "mixed" and state.keywords_pool):
                    first_kw = (state.keywords_pool[0] if state.keywords_pool else "") or state.content_category or "穿搭"
                    await open_home_and_search(rt.driver, first_kw)
                    await self._apply_search_tab(rt.driver, state, first_kw, is_virtual)
                elif state.rule_mode in ("discover_category", "channel"):
                    await self._apply_home_channel_and_category(rt.driver, state, is_virtual)
                else:
                    perc, _ = await check_screen_safe(rt.driver)
                    home_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx < 0.25], ("首页",))
                    if home_tab or perc.scene != "XHS_HOME_FEED":
                        await rt.driver.tap_norm(home_tab.cx if home_tab else 0.10, home_tab.cy if home_tab else 0.95)
                        if not await self._sleep_cancellable(state, 0.2 if is_virtual else 1.0):
                            return
                        perc, _ = await check_screen_safe(rt.driver)
                    disc_tab = find_block([b for b in perc.blocks if b.cy <= 0.15], ("发现",))
                    if disc_tab:
                        await rt.driver.tap_norm(disc_tab.cx, disc_tab.cy)
                        if not await self._sleep_cancellable(state, 0.15 if is_virtual else 0.6):
                            return

                while not self._is_expired(state):
                    rem_sec = state.deadline_monotonic - time.monotonic()
                    if rem_sec <= 0.4:
                        break

                    # Rotate channels / keywords irregularly (1~3 notes on real devices)
                    if (
                        state.switch_content_modes
                        and state.notes_viewed >= 1
                        and (state.notes_viewed - last_switch_notes) >= next_switch_delta
                        and rem_sec > (0.5 if is_virtual else 4.0)
                    ):
                        last_switch_notes = state.notes_viewed
                        next_switch_delta = 2 if is_virtual else random.randint(1, 3)
                        await self._switch_content_channel(state, rt.driver, is_virtual)
                        if self._is_expired(state):
                            break

                    status_msg = self._progress_label(state)
                    state.message = status_msg
                    await set_device_action_state(self.manager, udid, status_msg)

                    # Realistic thumb scanning across multiple feed items (varied distance + speed)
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

                    perc, _ = await check_screen_safe(rt.driver)
                    cx, cy, _ = self._pick_feed_card(perc.blocks, seen_snippets, state.match_pool)
                    await rt.driver.tap_norm(cx, cy)
                    if not await self._sleep_cancellable(state, 0.2 if is_virtual else random.uniform(1.1, 1.9)):
                        break

                    det_perc, _ = await check_screen_safe(rt.driver)
                    bottom_nav = {b.text.strip() for b in det_perc.blocks if b.cy > 0.86}
                    entered_detail = det_perc.scene == "XHS_NOTE_DETAIL" or not (
                        {"首页", "发现", "消息", "我"} & bottom_nav
                    )

                    if entered_detail:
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
                state.message = f"模拟浏览异常：{str(exc)[:120]}"

            finally:
                try:
                    if not risk_paused:
                        if was_worker_running and state.auto_resume_worker:
                            await self.workers.start_device(udid)
                        else:
                            await set_device_action_state(self.manager, udid, "待机")
                finally:
                    state.running = False
                    await self.manager.broadcast("browse_status", {"sessions": self.list_sessions()})
