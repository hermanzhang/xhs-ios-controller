from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import select

from backend.config import XHS_BUNDLE_ID
from backend.core.device_manager import DeviceManager
from backend.database import get_session
from backend.models.orm import AppSetting, BrowseRule, Device, DeviceRhythmState, PublishTask, RhythmSessionLog


def _local_tz():
    return datetime.now().astimezone().tzinfo


def _parse_hm(hm: str, fallback: tuple[int, int] = (0, 0)) -> dtime:
    try:
        hh, mm = (hm or "").strip().split(":")
        return dtime(hour=max(0, min(23, int(hh))), minute=max(0, min(59, int(mm))))
    except Exception:
        return dtime(hour=fallback[0], minute=fallback[1])


def is_in_time_window(now_hm: str, start_hm: str, end_hm: str) -> bool:
    """Return True if now_hm lies inside [start_hm, end_hm), supporting overnight windows."""
    if not start_hm or not end_hm or start_hm == end_hm:
        return False
    if start_hm < end_hm:
        return start_hm <= now_hm < end_hm
    return now_hm >= start_hm or now_hm < end_hm


def effective_curfew_bounds(now_local: datetime, setting: AppSetting) -> tuple[str, str]:
    """Apply optional weekend morning extension (Sat/Sun wake later naturally)."""
    curfew_s = setting.curfew_start or "00:00"
    curfew_e = setting.curfew_end or "10:00"
    offset = max(0, int(getattr(setting, "weekend_offset_minutes", 0) or 0))
    if offset > 0 and now_local.weekday() >= 5:
        base_t = _parse_hm(curfew_e, (10, 0))
        shifted = datetime.combine(now_local.date(), base_t) + timedelta(minutes=offset)
        if shifted.hour >= 14:
            shifted = shifted.replace(hour=13, minute=59)
        curfew_e = shifted.strftime("%H:%M")
    return curfew_s, curfew_e


def to_local(dt: datetime) -> datetime:
    tz = _local_tz()
    aware = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(tz)


def today_local_bounds_utc(now_local: datetime | None = None) -> tuple[datetime, datetime]:
    cur = now_local or datetime.now().astimezone()
    start_local = cur.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def assign_golden_publish_time(
    now_local: datetime,
    setting: AppSetting,
    existing_publish_times_local: list[datetime],
) -> datetime:
    """
    Pick the next open golden publish timestamp (default 12:05-13:15 and 18:45-20:30),
    honoring curfew_start..curfew_end and daily_publish_limit (default 2/day).
    Returns timezone-aware UTC datetime.
    """
    tz = now_local.tzinfo or _local_tz()
    curfew_s = setting.curfew_start or "00:00"
    curfew_e = setting.curfew_end or "10:00"
    daily_cap = max(1, int(setting.daily_publish_limit or 2))

    raw_slots = [
        (setting.golden_slot_1_start or "12:05", setting.golden_slot_1_end or "13:15"),
        (setting.golden_slot_2_start or "18:45", setting.golden_slot_2_end or "20:30"),
    ]

    for day_offset in range(0, 14):
        target_day: date = (now_local + timedelta(days=day_offset)).date()
        day_count = sum(1 for dt in existing_publish_times_local if dt.date() == target_day)
        if day_count >= daily_cap:
            continue

        for s_hm, e_hm in raw_slots:
            s_dt = datetime.combine(target_day, _parse_hm(s_hm, (12, 5)), tzinfo=tz)
            e_dt = datetime.combine(target_day, _parse_hm(e_hm, (13, 15)), tzinfo=tz)
            if e_dt <= s_dt:
                e_dt += timedelta(days=1)

            if is_in_time_window(s_hm, curfew_s, curfew_e):
                continue

            if e_dt <= now_local + timedelta(seconds=30):
                continue

            slot_busy = any(s_dt <= dt <= e_dt for dt in existing_publish_times_local)
            if slot_busy:
                continue

            if s_dt <= now_local <= e_dt:
                candidate = min(e_dt - timedelta(seconds=15), now_local + timedelta(seconds=random.randint(6, 25)))
                return candidate.astimezone(timezone.utc)

            pad_start = s_dt + timedelta(minutes=2)
            pad_end = max(pad_start, e_dt - timedelta(minutes=5))
            span = max(0, int((pad_end - pad_start).total_seconds()))
            chosen = pad_start + timedelta(seconds=random.randint(0, span)) if span else s_dt
            return chosen.astimezone(timezone.utc)

    fallback = (now_local + timedelta(minutes=30)).astimezone(timezone.utc)
    return fallback


def pick_adaptive_browse_seconds(setting: AppSetting, past_durations_sec_today: list[int]) -> int:
    """
    Choose a randomized single-session duration whose cumulative daily average strictly stays <= 10 minutes
    (target <= browse_max_minutes, capped at 600s, targeting avg ~ 6-8 min).
    """
    hard_cap_sec = max(60, min(600, int(setting.browse_max_minutes or 10) * 60))
    min_sec = max(60, min(hard_cap_sec, int(setting.browse_min_minutes or 4) * 60))
    avg_cap_sec = min(570, hard_cap_sec)  # Keep mean strictly <= 9.5 min (< 10 min)

    n = len(past_durations_sec_today)
    total = sum(past_durations_sec_today)
    budget_max = (n + 1) * avg_cap_sec - total
    effective_high = max(min_sec, min(hard_cap_sec, budget_max))
    return random.randint(int(min_sec), int(effective_high))


def compute_irregular_rest_seconds(setting: AppSetting) -> int:
    low = max(5, min(int(setting.rest_min_minutes or 45), int(setting.rest_max_minutes or 135))) * 60
    high = max(low, int(setting.rest_max_minutes or 135) * 60)
    return random.randint(low, high)


@dataclass
class DeviceRhythmPlan:
    udid: str
    stage: str = "idle"  # curfew_sleep | resting | waiting_publish | browsing | post_publish_browsing | disabled
    next_open_at: datetime | None = None
    last_exit_at: datetime | None = None
    curfew_home_pressed: bool = False
    curfew_terminated_date: str = ""
    active_browse_type: str = ""  # "" | "free_browse" | "post_publish_browse"
    active_publish_id: int | None = None
    active_browse_started_at: datetime | None = None
    last_handled_publish_id: int = 0
    note: str = "等待调度"

    def to_dict(self) -> dict[str, Any]:
        return {
            "udid": self.udid,
            "stage": self.stage,
            "next_open_at": self.next_open_at.isoformat() if self.next_open_at else None,
            "last_exit_at": self.last_exit_at.isoformat() if self.last_exit_at else None,
            "active_browse_type": self.active_browse_type,
            "last_handled_publish_id": self.last_handled_publish_id,
            "note": self.note,
        }


class DailyRhythmCoordinator:
    """
    Enforces:
    1) 00:00~10:00 strict Xiaohongshu curfew (press Home, no opening/publishing/browsing);
    2) 10:00+ irregular open -> browse (mean <= 10 min) -> press Home rest cycles;
    3) 2/day golden publish windows (12:05-13:15 & 18:45-20:30), waiting for publish success BEFORE browsing.
    """

    def __init__(
        self,
        manager: DeviceManager,
        workers: Any,
        user_sim: Any,
        lock_provider: Callable[[str], asyncio.Lock],
    ) -> None:
        self.manager = manager
        self.workers = workers
        self.user_sim = user_sim
        self._lock_for = lock_provider
        self._running = False
        self._task: asyncio.Task[Any] | None = None
        self.plans: dict[str, DeviceRhythmPlan] = {}

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()

    def _plan_for(self, udid: str) -> DeviceRhythmPlan:
        if udid not in self.plans:
            self.plans[udid] = DeviceRhythmPlan(udid=udid)
        return self.plans[udid]

    async def _loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(12.0)
                await self.run_cycle()
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(5.0)

    async def _save_plan_state(self, plan: DeviceRhythmPlan) -> None:
        """Persist per-device next_open_at & exit state across server restarts."""
        async with get_session() as db:
            row = await db.get(DeviceRhythmState, plan.udid)
            if not row:
                row = DeviceRhythmState(device_udid=plan.udid)
                db.add(row)
            row.stage = plan.stage
            row.next_open_at = plan.next_open_at.astimezone(timezone.utc) if plan.next_open_at else None
            row.last_exit_at = plan.last_exit_at.astimezone(timezone.utc) if plan.last_exit_at else None
            row.last_handled_publish_id = int(plan.last_handled_publish_id or 0)
            row.curfew_terminated_date = plan.curfew_terminated_date or ""
            row.note = (plan.note or "")[:250]
            await db.commit()

    async def _hydrate_plans_from_db(self, udids: list[str]) -> None:
        missing = [u for u in udids if u not in self.plans]
        if not missing:
            return
        async with get_session() as db:
            rows = (
                await db.execute(select(DeviceRhythmState).where(DeviceRhythmState.device_udid.in_(missing)))
            ).scalars().all()
        for r in rows:
            self.plans[r.device_udid] = DeviceRhythmPlan(
                udid=r.device_udid,
                stage=r.stage or "idle",
                next_open_at=to_local(r.next_open_at) if r.next_open_at else None,
                last_exit_at=r.last_exit_at,
                curfew_terminated_date=r.curfew_terminated_date or "",
                last_handled_publish_id=int(r.last_handled_publish_id or 0),
                note=r.note or "等待调度",
            )

    async def run_cycle(self, *, force_udid: str | None = None) -> None:
        now_local = datetime.now().astimezone()
        start_utc, end_utc = today_local_bounds_utc(now_local)

        async with get_session() as db:
            setting = await db.get(AppSetting, 1) or AppSetting(id=1)
            devices = (await db.execute(select(Device))).scalars().all()
            status_map = {d.udid: d.status for d in devices}
            pub_rows = (
                await db.execute(
                    select(PublishTask).where(
                        PublishTask.mode == "publish",
                        PublishTask.created_at >= start_utc - timedelta(days=1),
                    )
                )
            ).scalars().all()
            log_rows = (
                await db.execute(
                    select(RhythmSessionLog).where(RhythmSessionLog.started_at >= start_utc)
                )
            ).scalars().all()

        targets = [force_udid] if force_udid else sorted(self.manager.runtimes.keys())
        await self._hydrate_plans_from_db(targets)
        for idx, udid in enumerate(targets):
            rt = self.manager.get_runtime(udid)
            if not rt or not rt.wda_ready:
                continue
            if status_map.get(udid) in ("offline", "paused_captcha", "error"):
                continue
            await self._tick_device(
                udid=udid,
                rt=rt,
                setting=setting,
                now_local=now_local,
                pub_rows=pub_rows,
                log_rows=log_rows,
                device_index=idx,
            )

    async def _pick_auto_browse_rule(self) -> BrowseRule | None:
        """Select an enabled BrowseRule weighted by rule.weight for scheduled daytime sessions."""
        async with get_session() as db:
            rules = (
                await db.execute(
                    select(BrowseRule)
                    .where(BrowseRule.enabled.is_(True), BrowseRule.use_in_auto_rhythm.is_(True))
                    .order_by(BrowseRule.weight.desc(), BrowseRule.id.asc())
                )
            ).scalars().all()
            if not rules:
                return None
            picked = random.choices(rules, weights=[max(1, int(r.weight or 100)) for r in rules], k=1)[0]
            picked.hit_count = int(picked.hit_count or 0) + 1
            await db.commit()
            await db.refresh(picked)
            return picked

    def _active_golden_window(self, now_local: datetime, setting: AppSetting) -> tuple[bool, datetime | None, datetime | None]:
        tz = now_local.tzinfo or _local_tz()
        day = now_local.date()
        for s_hm, e_hm in (
            (setting.golden_slot_1_start or "12:05", setting.golden_slot_1_end or "13:15"),
            (setting.golden_slot_2_start or "18:45", setting.golden_slot_2_end or "20:30"),
        ):
            s_dt = datetime.combine(day, _parse_hm(s_hm, (12, 5)), tzinfo=tz)
            e_dt = datetime.combine(day, _parse_hm(e_hm, (13, 15)), tzinfo=tz)
            if s_dt <= now_local <= e_dt:
                return True, s_dt, e_dt
        return False, None, None

    async def _tick_device(
        self,
        *,
        udid: str,
        rt: Any,
        setting: AppSetting,
        now_local: datetime,
        pub_rows: list[PublishTask],
        log_rows: list[RhythmSessionLog],
        device_index: int = 0,
    ) -> None:
        plan = self._plan_for(udid)
        if not setting.daily_rhythm_enabled:
            plan.stage = "disabled"
            plan.note = "全天拟人作息调度已关闭"
            return

        now_hm = now_local.strftime("%H:%M")
        today_str = now_local.strftime("%Y-%m-%d")
        curfew_s, curfew_e = effective_curfew_bounds(now_local, setting)

        # 1. Strict Night Curfew Lock (00:00 ~ 10:00 + weekend offset) with cold terminate
        if is_in_time_window(now_hm, curfew_s, curfew_e):
            sess = self.user_sim.sessions.get(udid)
            if sess and sess.running:
                if getattr(sess, "is_manual", False):
                    # Explicit user manual trigger runs to completion without automatic curfew kill;
                    # curfew_home_pressed stays False so next tick returns phone to sleep once it ends.
                    plan.stage = "manual_browsing"
                    plan.curfew_home_pressed = False
                    plan.note = f"人工触发规则运行中（不受 {curfew_s}~{curfew_e} 自动宵禁打断）：{sess.message}"
                    rt.monitor_stage = "browsing"
                    rt.current_action = sess.message
                    return
                await self.user_sim.stop_sessions([udid], wait_cleanup=True)

            plan.stage = "curfew_sleep"
            plan.next_open_at = None
            plan.note = f"夜间宵禁时段 ({curfew_s}~{curfew_e})，严禁打开小红书（已清后台退回桌面）"
            worker = self.workers.workers.get(udid)
            if worker and worker.is_running:
                await self.workers.stop_device(udid, status="online", action_label=plan.note)
            if (not plan.curfew_home_pressed or plan.curfew_terminated_date != today_str) and not self._lock_for(udid).locked():
                try:
                    await rt.driver.press_home()
                    await rt.driver.terminate_app(XHS_BUNDLE_ID)
                    plan.curfew_home_pressed = True
                    plan.curfew_terminated_date = today_str
                    plan.last_exit_at = datetime.now(timezone.utc)
                except Exception:
                    pass
                await self._save_plan_state(plan)
            rt.monitor_stage = "sleeping"
            rt.current_scene = f"手机桌面（{curfew_s}-{curfew_e} 休眠）"
            rt.current_action = plan.note
            return

        plan.curfew_home_pressed = False
        dev_logs = [lg for lg in log_rows if lg.device_udid == udid and lg.session_type in ("free_browse", "post_publish_browse")]
        past_durations = [int(lg.duration_seconds) for lg in dev_logs if lg.duration_seconds > 0]
        handled_pub_ids = {int(lg.related_publish_task_id) for lg in dev_logs if lg.related_publish_task_id}

        # 2. Check if managed browse session just completed -> optional fragmented reply pass -> home/cold exit -> rest
        sess = self.user_sim.sessions.get(udid)
        if sess and sess.running:
            plan.stage = plan.active_browse_type or "browsing"
            plan.note = sess.message
            return

        if plan.active_browse_type and sess and not sess.running:
            btype = plan.active_browse_type
            pub_id = plan.active_publish_id
            started = plan.active_browse_started_at or sess.started_at
            plan.active_browse_type = ""
            plan.active_publish_id = None
            plan.active_browse_started_at = None

            elapsed = max(1, int((datetime.now(timezone.utc) - (started if started.tzinfo else started.replace(tzinfo=timezone.utc))).total_seconds()))
            elapsed = min(elapsed, sess.duration_seconds + 30)

            reply_summary = ""
            if bool(getattr(setting, "fragment_reply_in_rhythm", True)) and not self._lock_for(udid).locked():
                try:
                    async with self._lock_for(udid):
                        w = self.workers.get_or_create(udid)
                        if not w.is_running:
                            res_pass = await w.run_fragmented_inbox_pass(max_steps=4, max_replies=2)
                            if res_pass.get("replied", 0) > 0:
                                reply_summary = f" · 顺手回复 {res_pass['replied']} 条互动"
                except Exception:
                    pass

            async with get_session() as db:
                db.add(
                    RhythmSessionLog(
                        device_udid=udid,
                        session_type=btype,
                        related_publish_task_id=pub_id,
                        duration_seconds=elapsed,
                        notes_viewed=sess.notes_viewed,
                        creators_visited=sess.creators_visited,
                        detail=f"{sess.message}{reply_summary}"[:250],
                        started_at=started,
                        ended_at=datetime.now(timezone.utc),
                    )
                )
                await db.commit()

            cold_pct = max(0, min(100, int(getattr(setting, "cold_exit_probability_pct", 25) or 0)))
            did_cold = False
            try:
                if not self._lock_for(udid).locked():
                    await rt.driver.press_home()
                    if cold_pct > 0 and random.randint(1, 100) <= cold_pct:
                        await rt.driver.terminate_app(XHS_BUNDLE_ID)
                        did_cold = True
            except Exception:
                pass

            rest_sec = compute_irregular_rest_seconds(setting)
            stagger_sec = max(0, int(getattr(setting, "multi_device_stagger_minutes", 20) or 0)) * device_index * 60
            plan.next_open_at = now_local + timedelta(seconds=rest_sec + stagger_sec)
            plan.last_exit_at = datetime.now(timezone.utc)
            plan.stage = "resting"
            exit_mode_label = "清后台冷退出回桌面" if did_cold else "退回桌面热挂起"
            plan.note = f"刚结束刷小红书（{round(elapsed / 60, 1)} 分钟{reply_summary}），已{exit_mode_label}休息至 {plan.next_open_at.strftime('%H:%M')}"
            await self._save_plan_state(plan)
            rt.monitor_stage = "sleeping"
            rt.current_scene = "手机桌面（不规律休息中）"
            rt.current_action = plan.note
            return

        # 3. Publish window priority: wait for publish completion BEFORE post-publish browse!
        in_golden, g_start, g_end = self._active_golden_window(now_local, setting)
        dev_pubs = [p for p in pub_rows if p.device_udid == udid]
        has_running_pub = any(p.status == "running" for p in dev_pubs) or self._lock_for(udid).locked()
        has_due_golden_pub = False
        if in_golden and g_start and g_end:
            for p in dev_pubs:
                if p.status != "queued":
                    continue
                sched_l = to_local(p.scheduled_at) if p.scheduled_at else now_local
                if sched_l <= g_end + timedelta(minutes=1):
                    has_due_golden_pub = True
                    break

        if has_running_pub or has_due_golden_pub:
            plan.stage = "waiting_publish"
            plan.note = "当前处于发布时段，严格等待发布成功后再模拟真人刷小红书"
            rt.current_action = plan.note
            return

        # Did a publish succeed today (especially in current golden slot / last 25 min) without post-publish browse yet?
        now_utc = datetime.now(timezone.utc)
        for p in sorted(dev_pubs, key=lambda x: x.id, reverse=True):
            if p.status != "completed" or p.completed_at is None:
                continue
            if p.id in handled_pub_ids or p.id == plan.last_handled_publish_id:
                continue
            comp_utc = p.completed_at if p.completed_at.tzinfo else p.completed_at.replace(tzinfo=timezone.utc)
            comp_local = to_local(comp_utc)
            if comp_local.date() != now_local.date():
                continue
            if (now_utc - comp_utc).total_seconds() < 15:
                plan.stage = "waiting_publish"
                plan.note = f"笔记《{p.title[:10]}》刚发布完成，等待 15s 缓冲后开始真人浏览"
                return
            if (now_utc - comp_utc).total_seconds() <= 1800:
                dur_sec = pick_adaptive_browse_seconds(setting, past_durations)
                rule = await self._pick_auto_browse_rule()
                plan.last_handled_publish_id = p.id
                plan.active_browse_type = "post_publish_browse"
                plan.active_publish_id = p.id
                plan.active_browse_started_at = now_utc
                plan.stage = "post_publish_browsing"
                rule_tag = f"· 规则[{rule.name}]" if rule else ""
                plan.note = f"发布成功！启动 {round(dur_sec / 60, 1)} 分钟发布后真人留存刷小红书{rule_tag}"
                await self.user_sim.start_sessions(
                    udids=[udid],
                    duration_seconds=dur_sec,
                    keyword=(rule.search_keywords if rule and rule.search_keywords else "AI穿搭,冬日大衣,显瘦搭配"),
                    min_stay_sec=int(rule.min_stay_sec) if rule else 8,
                    max_stay_sec=int(rule.max_stay_sec) if rule else 20,
                    visit_creator_profiles=bool(rule.visit_creator_profiles) if rule else True,
                    switch_content_modes=bool(rule.switch_content_modes) if rule else True,
                    strict_match=bool(getattr(rule, "strict_match", False)) if rule else False,
                    auto_resume_worker=False,
                    rule_id=rule.id if rule else None,
                    rule_name=rule.name if rule else "",
                    rule_mode=rule.rule_mode if rule else "mixed",
                    search_tab=rule.search_tab if rule else "全部",
                    target_channel=rule.target_channel if rule else "发现",
                    content_category=rule.content_category if rule else "",
                    match_keywords=rule.match_keywords if rule else "",
                )
                return

        # 4. Irregular daytime rest -> wake -> short (<10m avg) browse -> back to desktop
        if len(dev_logs) >= max(1, int(setting.daily_browse_sessions_limit or 5)):
            plan.stage = "resting"
            plan.note = f"今日已达 {len(dev_logs)} 次开屏浏览目标，手机保持桌面休眠等待黄金发布或明日"
            return

        if plan.next_open_at is None:
            base_delay = random.randint(15, 45) if (len(dev_logs) == 0 and now_hm < "10:45") else random.randint(8, 30)
            stagger_min = max(0, int(getattr(setting, "multi_device_stagger_minutes", 20) or 0)) * device_index
            plan.next_open_at = now_local + timedelta(minutes=base_delay + stagger_min)
            plan.stage = "resting"
            plan.note = f"休整待命中，将于 {plan.next_open_at.strftime('%H:%M')} 不规律打开小红书"
            await self._save_plan_state(plan)
            return

        if now_local >= plan.next_open_at and not self._lock_for(udid).locked():
            dur_sec = pick_adaptive_browse_seconds(setting, past_durations)
            rule = await self._pick_auto_browse_rule()
            plan.active_browse_type = "free_browse"
            plan.active_publish_id = None
            plan.active_browse_started_at = now_utc
            plan.stage = "browsing"
            rule_tag = f"· 规则[{rule.name}]" if rule else ""
            plan.note = f"已随机唤醒打开小红书，本轮预计刷 {round(dur_sec / 60, 1)} 分钟（全天均值 ≤10 分钟）{rule_tag}"
            await self._save_plan_state(plan)
            await self.user_sim.start_sessions(
                udids=[udid],
                duration_seconds=dur_sec,
                keyword=rule.search_keywords if rule else "",
                min_stay_sec=int(rule.min_stay_sec) if rule else 8,
                max_stay_sec=int(rule.max_stay_sec) if rule else 20,
                visit_creator_profiles=bool(rule.visit_creator_profiles) if rule else True,
                switch_content_modes=bool(rule.switch_content_modes) if rule else True,
                strict_match=bool(getattr(rule, "strict_match", False)) if rule else False,
                auto_resume_worker=False,
                rule_id=rule.id if rule else None,
                rule_name=rule.name if rule else "",
                rule_mode=rule.rule_mode if rule else "mixed",
                search_tab=rule.search_tab if rule else "全部",
                target_channel=rule.target_channel if rule else "发现",
                content_category=rule.content_category if rule else "",
                match_keywords=rule.match_keywords if rule else "",
            )

    async def trigger_wake_now(self, udid: str | None = None, *, bypass_curfew: bool = False) -> dict[str, Any]:
        """Allow manual one-click trigger of the next daytime browse session (checks curfew by default)."""
        now_local = datetime.now().astimezone()
        async with get_session() as db:
            setting = await db.get(AppSetting, 1) or AppSetting(id=1)
        now_hm = now_local.strftime("%H:%M")
        curfew_s, curfew_e = effective_curfew_bounds(now_local, setting)
        if not bypass_curfew and setting.daily_rhythm_enabled and is_in_time_window(
            now_hm, curfew_s, curfew_e
        ):
            raise ValueError(f"当前处于夜间宵禁时段 ({curfew_s}-{curfew_e})，不允许打开小红书")

        target = udid or next((u for u, rt in self.manager.runtimes.items() if rt.wda_ready), None)
        if not target:
            raise ValueError("当前没有在线且 WDA 就绪的设备")

        plan = self._plan_for(target)
        plan.next_open_at = now_local - timedelta(seconds=1)
        await self.run_cycle(force_udid=target)
        return plan.to_dict()
