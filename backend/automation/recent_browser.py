from __future__ import annotations

import asyncio
import json
import random
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.automation.ocr_perception import (
    OCRBlock,
    analyze_screen,
    find_block,
    parse_xml_feed_ui,
    parse_xml_search_ui,
)
from backend.config import SCREENSHOT_DIR
from backend.core.mobile_driver import driver_xhs_app_id
from backend.core.device_manager import DeviceManager
from backend.core.virtual_device import VirtualDeviceSession
from backend.database import get_session
from backend.models.orm import AppSetting, Device, PublishBrowseLog, PublishTask
from backend.services.webhook import send_alert_async


def _utc_aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _extract_match_tokens(title: str) -> list[str]:
    clean = re.sub(r"[\s，。！？!?,、~～|｜/\[\]【】()（）]+", " ", title or "").strip()
    tokens: list[str] = []
    compact = clean.replace(" ", "")
    if len(compact) >= 4:
        tokens.append(compact[:6])
    for part in clean.split():
        if len(part) >= 2:
            tokens.append(part)
        if len(part) >= 6:
            tokens.extend(part[i : i + 4] for i in range(0, min(len(part) - 3, 12), 3))
    seen: set[str] = set()
    uniq: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            uniq.append(tok)
    return uniq


def _title_matches(ocr_text: str, note_title: str) -> bool:
    hay = re.sub(r"\s+", "", ocr_text or "").lower()
    if not hay:
        return False
    tokens = _extract_match_tokens(note_title)
    if not tokens:
        return False
    hits = sum(1 for tok in tokens if tok.lower() in hay)
    return hits >= 1 and (hits >= 2 or len(tokens[0]) >= 4 and tokens[0].lower() in hay or len(tokens) == 1)


def _is_note_detail_screen(scene: str, blocks: list[OCRBlock]) -> bool:
    if scene == "XHS_NOTE_DETAIL":
        return True
    joined = " ".join(b.text for b in blocks)
    if any(bad in joined for bad in ("评论和@", "赞和收藏", "本地草稿")):
        return False
    return any(cue in joined for cue in ("说点什么", "爱评论的人", "条评论", "评论区", "作者"))


class RiskBlockAbort(RuntimeError):
    def __init__(self, reason: str, shot: bytes) -> None:
        super().__init__(reason)
        self.reason = reason
        self.shot = shot


async def check_screen_safe(driver: Any) -> tuple[Any, bytes]:
    shot = await driver.screenshot_bytes()
    xml = ""
    try:
        xml = await driver.source_xml()
    except Exception:
        pass
    perc = await analyze_screen(shot, xml)
    if perc.is_risk_blocked:
        raise RiskBlockAbort(perc.risk_reason, shot)
    return perc, shot


async def set_device_action_state(
    manager: DeviceManager, udid: str, action: str, status: str | None = None
) -> None:
    rt = manager.get_runtime(udid)
    if rt:
        rt.current_action = action
    if status is not None:
        async with get_session() as db:
            dev = await db.get(Device, udid)
            if dev:
                dev.status = status
                await db.commit()
    await manager.broadcast(
        "device_status",
        {"udid": udid, "current_action": action, **({"status": status} if status else {})},
    )


async def handle_browse_risk_block(
    *,
    manager: DeviceManager,
    udid: str,
    setting: AppSetting,
    reason: str,
    shot: bytes,
    alert_prefix: str = "浏览触发风控",
) -> None:
    fname = f"paused_captcha_{udid[:8]}_{int(datetime.now().timestamp())}.jpg"
    (SCREENSHOT_DIR / fname).write_bytes(shot)
    async with get_session() as db:
        dev = await db.get(Device, udid)
        alias = dev.alias if dev else udid
        if dev:
            dev.status = "paused_captcha"
            dev.last_error = reason
            await db.commit()
    await set_device_action_state(manager, udid, f"{alert_prefix}：{reason}", status="paused_captcha")
    await send_alert_async(
        setting.webhook_enabled,
        setting.webhook_url,
        f"{alert_prefix} [{alias}]",
        f"{reason}，请人工处理后恢复。",
    )


async def open_home_and_search(driver: Any, query: str, *, allow_suggestion: bool = True) -> tuple[Any, bytes]:
    is_virtual = isinstance(driver, VirtualDeviceSession)
    perc, shot = await check_screen_safe(driver)
    was_search_page = perc.scene == "XHS_SEARCH_RESULTS"
    if not was_search_page:
        # Step back out of sub-pages (e.g. notification / detail) if bottom tab bar is absent
        for _ in range(3):
            xml_ui = parse_xml_feed_ui(perc.source_xml) if perc.source_xml else {}
            if xml_ui.get("popup_dismiss_btn"):
                pb = xml_ui["popup_dismiss_btn"]
                await driver.tap_norm(pb["cx"], pb["cy"])
                await asyncio.sleep(0.2 if is_virtual else random.uniform(0.5, 0.9))
                perc, shot = await check_screen_safe(driver)
                continue
            if perc.scene == "XHS_HOME_FEED":
                break
            tab_home = (xml_ui.get("tab_bar") or {}).get("首页")
            home_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx < 0.25], ("首页",))
            if tab_home:
                await driver.tap_norm(tab_home[0], tab_home[1])
            elif home_tab:
                await driver.tap_norm(home_tab.cx, home_tab.cy)
            elif xml_ui.get("back_btn"):
                bx, by = xml_ui["back_btn"]
                await driver.tap_norm(bx, by)
            else:
                back_btn = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
                if not back_btn:
                    break
                await driver.tap_norm(back_btn.cx, back_btn.cy)
            await asyncio.sleep(0.4 if is_virtual else random.uniform(0.9, 1.5))
            perc, shot = await check_screen_safe(driver)

        xml_ui = parse_xml_feed_ui(perc.source_xml) if perc.source_xml else {}
        search_btn_xml = xml_ui.get("search_btn")
        search_btn = find_block([b for b in perc.blocks if b.cy < 0.16], ("搜索", "大家都在搜"))
        if search_btn_xml:
            await driver.tap_norm(search_btn_xml[0], search_btn_xml[1])
        elif search_btn:
            await driver.tap_norm(search_btn.cx, search_btn.cy)
        else:
            nav_ref = find_block([b for b in perc.blocks if b.cy < 0.16], ("发现", "关注", "附近"))
            await driver.tap_norm(0.91, nav_ref.cy if nav_ref else 0.075)
        await asyncio.sleep(0.25 if is_virtual else random.uniform(0.8, 1.4))
        perc, shot = await check_screen_safe(driver)

    xml_search = parse_xml_search_ui(perc.source_xml) if perc.source_xml else {}
    search_input_xml = xml_search.get("search_input")
    search_box = find_block([b for b in perc.blocks if b.cy < 0.15 and b.cx < 0.75], ("搜",))
    if search_input_xml:
        await driver.tap_norm(search_input_xml[0], search_input_xml[1])
    else:
        await driver.tap_norm(search_box.cx if search_box else 0.42, search_box.cy if search_box else 0.075)
    await asyncio.sleep(0.15 if is_virtual else random.uniform(0.35, 0.65))
    if (not is_virtual) and was_search_page:
        clear_xml = xml_search.get("clear_btn")
        if clear_xml:
            await driver.tap_norm(clear_xml[0], clear_xml[1])
        else:
            # Clear existing search query via the inline 'x' icon on the right side of search bar
            await driver.tap_norm(0.775, 0.078)
        await asyncio.sleep(random.uniform(0.25, 0.45))

    clean_q = query[:24]
    picked_suggestion = False
    if (not is_virtual) and allow_suggestion and len(clean_q) >= 2 and random.random() < 0.30:
        await driver.input_text(clean_q, submit=False, humanize=True, allow_pasteboard=False)
        await asyncio.sleep(random.uniform(0.7, 1.25))
        sugg_perc, _ = await check_screen_safe(driver)
        cue = clean_q[:2].lower()
        dropdown = [
            b
            for b in sugg_perc.blocks
            if 0.14 <= b.cy <= 0.48 and 0.10 <= b.cx <= 0.85 and cue in b.text.lower()
        ]
        if dropdown:
            chosen = random.choice(dropdown[:3])
            await driver.tap_norm(chosen.cx, chosen.cy)
            picked_suggestion = True
            await asyncio.sleep(random.uniform(1.2, 2.0))

    if not picked_suggestion:
        await driver.input_text(clean_q, submit=True, humanize=not is_virtual, allow_pasteboard=False)
        await asyncio.sleep(0.3 if is_virtual else random.uniform(1.2, 2.0))

    perc, shot = await check_screen_safe(driver)
    if not find_block([b for b in perc.blocks if b.cy < 0.24], ("全部", "综合", "最新", "笔记", "图文", "图片")):
        search_trigger = find_block(
            [b for b in perc.blocks if (b.cy < 0.15 and b.cx > 0.78) or (b.cy > 0.72 and b.cx > 0.72)],
            ("搜索",),
        )
        if search_trigger:
            await driver.tap_norm(search_trigger.cx, search_trigger.cy)
            await asyncio.sleep(0.3 if is_virtual else random.uniform(1.4, 2.2))
            perc, shot = await check_screen_safe(driver)
    return perc, shot


async def simulate_note_reading(
    *,
    driver: Any,
    media_count: int,
    min_stay: float,
    max_stay: float,
    cancel_check: Callable[[], bool] | None = None,
    allow_horizontal_swipe: bool = True,
) -> tuple[int, int, int]:
    """Perform pure human-like note viewing: adapt to video vs multi-image, flip images, scroll body/comments, dwell."""
    start_ts = time.monotonic()
    target_dwell = random.uniform(float(min_stay), float(max_stay))

    def _stopped() -> bool:
        return bool(cancel_check and cancel_check()) or (time.monotonic() - start_ts) >= target_dwell

    await asyncio.sleep(min(2.6, max(0.15, target_dwell * 0.2)))
    if _stopped():
        return max(1, round(time.monotonic() - start_ts)), 0, 0

    is_video = False
    if not isinstance(driver, VirtualDeviceSession):
        try:
            init_perc, _ = await check_screen_safe(driver)
            if any(cue in init_perc.full_text for cue in ("清屏", "倍速", "选集", "弹幕")):
                is_video = True
        except RiskBlockAbort:
            raise
        except Exception:
            pass

    done_flips = 0
    if allow_horizontal_swipe and not is_video:
        max_flips = 1 if target_dwell < 4 else (min(4, max(1, media_count - 1)) if media_count > 1 else 1)
        flips = random.randint(1, max_flips)
        for _ in range(flips):
            if _stopped():
                break
            await driver.swipe_norm(
                random.uniform(0.76, 0.86),
                random.uniform(0.29, 0.41),
                random.uniform(0.14, 0.25),
                random.uniform(0.29, 0.41),
                duration_ms=random.randint(260, 440),
                bezier=True,
            )
            done_flips += 1
            await check_screen_safe(driver)
            if _stopped():
                break
            await asyncio.sleep(min(2.6, max(0.15, target_dwell * random.uniform(0.12, 0.20))))

        # Occasionally swipe back 1 photo as if re-checking outfit details
        if done_flips >= 2 and not _stopped() and random.random() < 0.35:
            await driver.swipe_norm(
                random.uniform(0.18, 0.26),
                random.uniform(0.29, 0.41),
                random.uniform(0.75, 0.85),
                random.uniform(0.29, 0.41),
                duration_ms=random.randint(250, 390),
                bezier=True,
            )
            await check_screen_safe(driver)
            await asyncio.sleep(min(1.8, max(0.15, target_dwell * 0.12)))

    scrolls = 2 if target_dwell < 4 else random.randint(1, 4)
    done_scrolls = 0
    for idx in range(scrolls):
        if cancel_check and cancel_check():
            break
        if _stopped() and not (isinstance(driver, VirtualDeviceSession) and done_scrolls < 2):
            break
        rx = random.uniform(0.43, 0.57)
        if idx > 0 and random.random() < 0.18:
            # Occasional short scroll up to re-read an interesting comment or paragraph
            await driver.swipe_norm(rx, 0.42, rx, 0.60, duration_ms=random.randint(280, 420), bezier=True)
        else:
            await driver.swipe_norm(
                rx,
                random.uniform(0.68, 0.78),
                rx + random.uniform(-0.04, 0.04),
                random.uniform(0.26, 0.42),
                duration_ms=random.randint(330, 560),
                bezier=True,
            )
        done_scrolls += 1
        await check_screen_safe(driver)
        if _stopped():
            break
        await asyncio.sleep(min(2.9, max(0.15, target_dwell * random.uniform(0.12, 0.22))))

    while not _stopped():
        remaining = target_dwell - (time.monotonic() - start_ts)
        if remaining <= 0.2:
            break
        await asyncio.sleep(min(0.8, remaining))

    elapsed = max(1, round(time.monotonic() - start_ts))
    return elapsed, done_flips, done_scrolls


class RecentPublishBrowser:
    """Simulates normal user click & browse behavior on notes published within the recent window."""

    def __init__(
        self,
        manager: DeviceManager,
        workers: Any,
        lock_provider: Callable[[str], asyncio.Lock],
    ) -> None:
        self.manager = manager
        self.workers = workers
        self._lock_for = lock_provider
        self._running = False
        self._task: asyncio.Task[Any] | None = None
        self._inflight_keys: set[tuple[int, str]] = set()

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._browse_loop())

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()

    async def _browse_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(15.0)
                await self.run_due_browse_cycle(limit=1, wait=False)
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(5.0)

    async def list_recent_published_tasks(
        self, db: AsyncSession, window_minutes: int
    ) -> list[PublishTask]:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(minutes=max(1, window_minutes))
        rows = (
            await db.execute(
                select(PublishTask)
                .where(
                    PublishTask.target_platform == "xiaohongshu",
                    PublishTask.status == "completed",
                    PublishTask.mode == "publish",
                    PublishTask.completed_at.is_not(None),
                )
                .order_by(PublishTask.completed_at.desc())
                .limit(50)
            )
        ).scalars().all()
        return [r for r in rows if (_utc_aware(r.completed_at) or cutoff) >= cutoff]

    async def _pick_viewer_for_task(
        self, db: AsyncSession, task: PublishTask, setting: AppSetting, *, min_settle_sec: int = 15
    ) -> str | None:
        now = datetime.now(timezone.utc)
        completed_at = _utc_aware(task.completed_at)
        if completed_at and (now - completed_at).total_seconds() < min_settle_sec:
            return None

        logs = (
            await db.execute(
                select(PublishBrowseLog)
                .where(PublishBrowseLog.publish_task_id == task.id)
                .order_by(PublishBrowseLog.created_at.desc())
            )
        ).scalars().all()

        completed_logs = [lg for lg in logs if lg.status == "completed"]
        if len(completed_logs) >= max(1, setting.recent_publish_browse_target):
            return None

        if logs:
            latest_at = _utc_aware(logs[0].created_at)
            if latest_at and (now - latest_at).total_seconds() < 45:
                return None

        dev_rows = (await db.execute(select(Device))).scalars().all()
        status_map = {d.udid: d.status for d in dev_rows}

        eligible: list[str] = []
        for udid, rt in self.manager.runtimes.items():
            if not rt.wda_ready:
                continue
            st = status_map.get(udid, "online")
            if st in ("offline", "paused_captcha", "error"):
                continue
            if self._lock_for(udid).locked():
                continue
            if (task.id, udid) in self._inflight_keys:
                continue
            eligible.append(udid)

        if not eligible:
            return None

        viewed_udids = {lg.viewer_udid for lg in completed_logs}
        other_devices = [u for u in eligible if u != task.device_udid]
        # Prefer devices idle ("online") over active reply workers ("running")
        other_devices.sort(key=lambda u: 0 if status_map.get(u) == "online" else 1)

        for u in other_devices:
            if u not in viewed_udids:
                return u
        for u in other_devices:
            last_for_dev = next((lg for lg in completed_logs if lg.viewer_udid == u), None)
            if last_for_dev and (now - (_utc_aware(last_for_dev.created_at) or now)).total_seconds() >= 90:
                return u

        # Single-device pool fallback: publisher phone simulates user browsing its own new note
        if not other_devices and task.device_udid in eligible:
            u = task.device_udid
            last_self = next((lg for lg in completed_logs if lg.viewer_udid == u), None)
            if last_self is None or (now - (_utc_aware(last_self.created_at) or now)).total_seconds() >= 90:
                return u
        return None

    async def run_due_browse_cycle(
        self,
        *,
        limit: int = 3,
        wait: bool = False,
        ignore_enabled: bool = False,
        min_settle_sec: int = 15,
    ) -> list[dict[str, Any]]:
        async with get_session() as db:
            setting = await db.get(AppSetting, 1)
            if not setting:
                setting = AppSetting(id=1)
            if not ignore_enabled and not setting.recent_publish_browse_enabled:
                return []
            if not ignore_enabled and setting.daily_rhythm_enabled:
                from backend.automation.daily_rhythm import is_in_time_window

                now_hm = datetime.now().strftime("%H:%M")
                if is_in_time_window(now_hm, setting.curfew_start or "00:00", setting.curfew_end or "10:00"):
                    return []
                # Single-device pool delegates full post-publish browsing to DailyRhythmCoordinator
                if len(self.manager.runtimes) <= 1:
                    return []

            candidates = await self.list_recent_published_tasks(db, setting.recent_publish_window_minutes)
            chosen: list[tuple[int, str]] = []
            used_viewers: set[str] = set()
            for task in candidates:
                viewer = await self._pick_viewer_for_task(db, task, setting, min_settle_sec=min_settle_sec)
                if viewer and viewer not in used_viewers:
                    chosen.append((task.id, viewer))
                    used_viewers.add(viewer)
                if len(chosen) >= limit:
                    break

        results: list[dict[str, Any]] = []
        for task_id, viewer in chosen:
            if wait:
                results.append(await self.execute_browse(task_id, viewer))
            else:
                self._spawn_browse(task_id, viewer)
                results.append({"task_id": task_id, "viewer_udid": viewer, "status": "scheduled"})
        return results

    def _spawn_browse(self, task_id: int, viewer_udid: str) -> None:
        key = (task_id, viewer_udid)
        if key in self._inflight_keys:
            return
        self._inflight_keys.add(key)

        async def _runner() -> None:
            try:
                await self.execute_browse(task_id, viewer_udid)
            finally:
                self._inflight_keys.discard(key)

        asyncio.create_task(_runner())

    async def trigger_browse_for_task(
        self,
        task_id: int,
        viewer_udids: list[str] | None = None,
        *,
        wait: bool = False,
    ) -> list[dict[str, Any]]:
        async with get_session() as db:
            task = await db.get(PublishTask, task_id)
            if not task:
                raise LookupError("发布任务不存在")

            requested = [u.strip() for u in (viewer_udids or []) if u.strip()]
            viewers: list[str] = []
            if requested:
                for u in requested:
                    rt = self.manager.get_runtime(u)
                    if rt and rt.wda_ready:
                        viewers.append(u)
            else:
                candidates = [u for u, rt in self.manager.runtimes.items() if rt.wda_ready and u != task.device_udid]
                if not candidates and (rt := self.manager.get_runtime(task.device_udid)) and rt.wda_ready:
                    candidates = [task.device_udid]
                if candidates:
                    viewers = [candidates[0]]

        if not viewers:
            raise ValueError("当前没有在线且 WDA 就绪的可执行设备")

        results: list[dict[str, Any]] = []
        for viewer in viewers:
            if wait:
                results.append(await self.execute_browse(task_id, viewer))
            else:
                self._spawn_browse(task_id, viewer)
                results.append({"task_id": task_id, "viewer_udid": viewer, "status": "scheduled"})
        return results

    async def _set_runtime_action(self, udid: str, action: str, status: str | None = None) -> None:
        await set_device_action_state(self.manager, udid, action, status)

    async def _record_log(
        self,
        *,
        task: PublishTask,
        viewer_udid: str,
        entry_path: str,
        dwell_seconds: int,
        image_swipes: int,
        content_scrolls: int,
        status: str,
        detail: str,
    ) -> dict[str, Any]:
        async with get_session() as db:
            row = PublishBrowseLog(
                publish_task_id=task.id,
                note_title=task.title,
                publisher_udid=task.device_udid,
                viewer_udid=viewer_udid,
                entry_path=entry_path,
                dwell_seconds=dwell_seconds,
                image_swipes=image_swipes,
                content_scrolls=content_scrolls,
                status=status,
                detail=detail[:250],
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
        await self.manager.broadcast(
            "publish_updated",
            {"task_id": task.id, "browse_status": status, "viewer_udid": viewer_udid},
        )
        return {
            "id": row.id,
            "task_id": task.id,
            "viewer_udid": viewer_udid,
            "entry_path": entry_path,
            "dwell_seconds": dwell_seconds,
            "image_swipes": image_swipes,
            "content_scrolls": content_scrolls,
            "status": status,
            "detail": detail,
        }

    async def execute_browse(self, task_id: int, viewer_udid: str) -> dict[str, Any]:
        async with self._lock_for(viewer_udid):
            async with get_session() as db:
                task = await db.get(PublishTask, task_id)
                viewer_dev = await db.get(Device, viewer_udid)
                pub_dev = await db.get(Device, task.device_udid) if task else None
                setting = await db.get(AppSetting, 1)

            if not task:
                return {"task_id": task_id, "viewer_udid": viewer_udid, "status": "failed", "detail": "任务不存在"}
            if not setting:
                setting = AppSetting(id=1)

            rt = self.manager.get_runtime(viewer_udid)
            if not rt or not rt.wda_ready:
                return {"task_id": task_id, "viewer_udid": viewer_udid, "status": "failed", "detail": "设备未就绪"}

            existing_worker = self.workers.workers.get(viewer_udid)
            was_worker_running = bool(existing_worker and existing_worker.is_running)
            risk_paused = False
            try:
                media_count = max(1, len(json.loads(task.media_paths_json or "[]")))
            except Exception:
                media_count = 1
            min_stay = max(1, min(setting.recent_publish_min_stay_sec, setting.recent_publish_max_stay_sec))
            max_stay = max(min_stay, setting.recent_publish_max_stay_sec)

            try:
                if was_worker_running:
                    await self.workers.stop_device(viewer_udid, status="online", action_label="模拟正常用户浏览新发笔记")
                else:
                    await self._set_runtime_action(viewer_udid, f"准备浏览新发笔记《{task.title[:10]}》")

                if isinstance(rt.driver, VirtualDeviceSession):
                    return await self._browse_virtual_note(
                        task=task,
                        vdev=rt.driver,
                        viewer_udid=viewer_udid,
                        media_count=media_count,
                        min_stay=min_stay,
                        max_stay=max_stay,
                    )

                return await self._browse_real_note(
                    task=task,
                    driver=rt.driver,
                    viewer_udid=viewer_udid,
                    publisher_account=(pub_dev.xhs_account if pub_dev else ""),
                    media_count=media_count,
                    min_stay=min_stay,
                    max_stay=max_stay,
                )

            except RiskBlockAbort as risk:
                risk_paused = True
                await handle_browse_risk_block(
                    manager=self.manager,
                    udid=viewer_udid,
                    setting=setting,
                    reason=risk.reason,
                    shot=risk.shot,
                    alert_prefix="浏览新发笔记触发风控",
                )
                return await self._record_log(
                    task=task,
                    viewer_udid=viewer_udid,
                    entry_path="search",
                    dwell_seconds=0,
                    image_swipes=0,
                    content_scrolls=0,
                    status="paused_captcha",
                    detail=risk.reason,
                )

            except Exception as exc:
                return await self._record_log(
                    task=task,
                    viewer_udid=viewer_udid,
                    entry_path="search",
                    dwell_seconds=0,
                    image_swipes=0,
                    content_scrolls=0,
                    status="failed",
                    detail=str(exc),
                )

            finally:
                if not risk_paused:
                    if was_worker_running:
                        await self.workers.start_device(viewer_udid)
                    else:
                        from backend.automation.daily_rhythm import exit_xhs_to_home_safe

                        await exit_xhs_to_home_safe(rt.driver, setting=setting)
                        await self._set_runtime_action(viewer_udid, "待机")

    async def _check_screen(self, driver: Any) -> tuple[Any, bytes]:
        return await check_screen_safe(driver)

    async def _simulate_detail_reading(
        self,
        *,
        driver: Any,
        viewer_udid: str,
        title: str,
        media_count: int,
        min_stay: int,
        max_stay: int,
    ) -> tuple[int, int, int]:
        await self._set_runtime_action(viewer_udid, f"模拟浏览《{title[:10]}》...")
        return await simulate_note_reading(
            driver=driver,
            media_count=media_count,
            min_stay=min_stay,
            max_stay=max_stay,
        )

    async def _browse_virtual_note(
        self,
        *,
        task: PublishTask,
        vdev: VirtualDeviceSession,
        viewer_udid: str,
        media_count: int,
        min_stay: int,
        max_stay: int,
    ) -> dict[str, Any]:
        is_self = viewer_udid == task.device_udid
        await vdev.launch_app(driver_xhs_app_id(vdev))
        await self._check_screen(vdev)

        if is_self:
            entry_path = "profile"
            await vdev.tap_norm(0.90, 0.95)  # Switch to '我' profile tab
            await self._check_screen(vdev)
            await vdev.tap_norm(0.26, 0.66)  # Open first published note card
        else:
            entry_path = "search"
            await vdev.tap_norm(0.10, 0.95)  # Switch to '首页'
            await self._check_screen(vdev)
            await vdev.tap_norm(0.91, 0.075)  # Tap Search icon
            await vdev.input_text(task.title[:20], submit=True)
            await self._check_screen(vdev)
            await vdev.tap_norm(0.30, 0.36)  # Open matched card

        vdev.note_title = task.title
        await self._check_screen(vdev)

        dwell, flips, scrolls = await self._simulate_detail_reading(
            driver=vdev,
            viewer_udid=viewer_udid,
            title=task.title,
            media_count=media_count,
            min_stay=min_stay,
            max_stay=max_stay,
        )

        await vdev.tap_norm(0.08, 0.07)
        await vdev.launch_app(driver_xhs_app_id(vdev))
        vdev.browsed_notes.append(
            {
                "task_id": task.id,
                "title": task.title,
                "entry_path": entry_path,
                "dwell_seconds": dwell,
                "image_swipes": flips,
                "content_scrolls": scrolls,
            }
        )
        return await self._record_log(
            task=task,
            viewer_udid=viewer_udid,
            entry_path=entry_path,
            dwell_seconds=dwell,
            image_swipes=flips,
            content_scrolls=scrolls,
            status="completed",
            detail=f"演示机正常浏览完成（停留 {dwell}s，翻图 {flips} 次，下滑 {scrolls} 次）",
        )

    async def _enter_via_profile(self, driver: Any, title: str) -> bool:
        perc, _ = await self._check_screen(driver)
        me_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx > 0.75], ("我",))
        await driver.tap_norm(me_tab.cx if me_tab else 0.90, me_tab.cy if me_tab else 0.95)
        await asyncio.sleep(1.5)

        perc, _ = await self._check_screen(driver)
        notes_tab = find_block([b for b in perc.blocks if 0.36 <= b.cy <= 0.66], ("笔记",))
        if notes_tab:
            await driver.tap_norm(notes_tab.cx, notes_tab.cy)
            await asyncio.sleep(0.8)
            perc, _ = await self._check_screen(driver)

        for b in perc.blocks:
            if b.cy > 0.48 and _title_matches(b.text, title):
                await driver.tap_norm(b.cx, max(0.48, b.cy - 0.04))
                await asyncio.sleep(1.5)
                det_perc, _ = await self._check_screen(driver)
                if _is_note_detail_screen(det_perc.scene, det_perc.blocks):
                    return True

        # If profile is verified via follower stats and not matched via text (e.g. cover-only), tap newest non-draft post card
        joined = perc.full_text
        if "获赞与收藏" in joined or ("关注" in joined and "粉丝" in joined):
            draft_left = any(
                b.cx < 0.50 and 0.48 <= b.cy <= 0.82 and ("草稿" in b.text)
                for b in perc.blocks
            )
            card_cx = 0.74 if draft_left else 0.26
            await driver.tap_norm(card_cx, 0.66)
            await asyncio.sleep(1.5)
            det_perc, _ = await self._check_screen(driver)
            if _is_note_detail_screen(det_perc.scene, det_perc.blocks):
                return True
        return False

    async def _enter_via_search(self, driver: Any, title: str, publisher_account: str = "") -> bool:
        perc, _ = await open_home_and_search(driver, title[:20])

        # Check current results, then try '最新' sort tab (ideal for <10 min posts) and 1 scroll
        for step in range(3):
            for b in perc.blocks:
                if 0.17 <= b.cy <= 0.88 and _title_matches(b.text, title):
                    await driver.tap_norm(b.cx, max(0.22, b.cy - 0.04))
                    await asyncio.sleep(1.5)
                    det_perc, _ = await self._check_screen(driver)
                    if _is_note_detail_screen(det_perc.scene, det_perc.blocks):
                        return True
            if step == 0:
                latest_tab = find_block([b for b in perc.blocks if b.cy < 0.26], ("最新",))
                if latest_tab:
                    await driver.tap_norm(latest_tab.cx, latest_tab.cy)
                    await asyncio.sleep(1.5)
                    perc, _ = await self._check_screen(driver)
                    continue
            if step == 1:
                await driver.swipe_norm(0.50, 0.72, 0.50, 0.34, duration_ms=360, bezier=True)
                await asyncio.sleep(1.1)
                perc, _ = await self._check_screen(driver)

        # Fallback: search publisher account name if configured
        if publisher_account.strip():
            acct = publisher_account.strip()
            back_btn = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.2], ("返回", "<"))
            if back_btn:
                await driver.tap_norm(back_btn.cx, back_btn.cy)
                await asyncio.sleep(0.8)
            else:
                await driver.tap_norm(0.42, 0.075)
                await asyncio.sleep(0.5)
            await driver.input_text(acct, submit=True)
            await asyncio.sleep(1.5)
            perc, _ = await self._check_screen(driver)
            user_tab = find_block([b for b in perc.blocks if b.cy < 0.24], ("用户",))
            if user_tab:
                await driver.tap_norm(user_tab.cx, user_tab.cy)
                await asyncio.sleep(1.2)
                perc, _ = await self._check_screen(driver)
            acct_row = find_block([b for b in perc.blocks if 0.18 <= b.cy <= 0.70], (acct,))
            if acct_row:
                await driver.tap_norm(acct_row.cx, acct_row.cy)
                await asyncio.sleep(1.4)
                perc, _ = await self._check_screen(driver)
                for b in perc.blocks:
                    if b.cy > 0.48 and _title_matches(b.text, title):
                        await driver.tap_norm(b.cx, max(0.48, b.cy - 0.04))
                        await asyncio.sleep(1.5)
                        det_perc, _ = await self._check_screen(driver)
                        if _is_note_detail_screen(det_perc.scene, det_perc.blocks):
                            return True
        return False

    async def _browse_real_note(
        self,
        *,
        task: PublishTask,
        driver: Any,
        viewer_udid: str,
        publisher_account: str,
        media_count: int,
        min_stay: int,
        max_stay: int,
    ) -> dict[str, Any]:
        is_self = viewer_udid == task.device_udid
        await driver.launch_app(driver_xhs_app_id(driver))
        await asyncio.sleep(1.8)

        entry_path = "profile" if is_self else "search"
        entered = False
        if is_self:
            # Anti-self-farm safety: never search own exact note title from publisher device
            await self._set_runtime_action(viewer_udid, f"进入个人主页查看刚发的笔记《{task.title[:10]}》...")
            entered = await self._enter_via_profile(driver, task.title)
        else:
            await self._set_runtime_action(viewer_udid, f"搜索新发笔记《{task.title[:10]}》...")
            entered = await self._enter_via_search(driver, task.title, publisher_account)

        if not entered:
            await driver.launch_app(driver_xhs_app_id(driver))
            return await self._record_log(
                task=task,
                viewer_udid=viewer_udid,
                entry_path=entry_path,
                dwell_seconds=0,
                image_swipes=0,
                content_scrolls=0,
                status="not_found",
                detail="暂未在搜索/主页结果中匹配到该新发笔记（可能尚未被搜索索引）",
            )

        dwell, flips, scrolls = await self._simulate_detail_reading(
            driver=driver,
            viewer_udid=viewer_udid,
            title=task.title,
            media_count=media_count,
            min_stay=min_stay,
            max_stay=max_stay,
        )

        perc, _ = await self._check_screen(driver)
        back_btn = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<"))
        await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
        await asyncio.sleep(1.0)

        return await self._record_log(
            task=task,
            viewer_udid=viewer_udid,
            entry_path=entry_path,
            dwell_seconds=dwell,
            image_swipes=flips,
            content_scrolls=scrolls,
            status="completed",
            detail=f"正常用户模拟浏览完成（停留 {dwell}s，看图滑动 {flips} 次，内容下滑 {scrolls} 次）",
        )
