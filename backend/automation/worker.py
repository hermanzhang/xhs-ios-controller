from __future__ import annotations

import asyncio
import hashlib
import io
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from PIL import Image
from sqlalchemy import func, select

from backend.automation.daily_rhythm import is_in_time_window
from backend.automation.ocr_perception import (
    OCRBlock,
    ParsedCommentCard,
    SCENE_LABELS,
    ScreenPerception,
    analyze_screen,
    compact_match_text,
    find_block,
    find_note_comment_reply_xy,
    parse_comment_notifications,
    parse_xml_reply_ui,
    users_match,
)
from backend.automation.reply_engine import compute_comment_hash, compute_note_fingerprint, decide_reply
from backend.config import SCREENSHOT_DIR, XHS_BUNDLE_ID
from backend.core.device_manager import DeviceManager
from backend.core.virtual_device import VirtualDeviceSession
from backend.core.wda_client import format_exc_reason
from backend.database import get_session
from backend.models.orm import AppSetting, Device, PublishTask, RepliedRecord
from backend.services.webhook import send_alert_async


def _within_active_window(start_hm: str, end_hm: str) -> bool:
    now_hm = datetime.now().strftime("%H:%M")
    if start_hm <= end_hm:
        return start_hm <= now_hm <= end_hm
    return now_hm >= start_hm or now_hm <= end_hm


def _is_bot_or_self(user_name: str, device: Device) -> bool:
    clean = user_name.replace(" ", "").strip().lower()
    if not clean:
        return True
    if clean.startswith("点点ai") or clean in {"点点", "作者", "系统", "官方小助手"}:
        return True
    acct = (device.xhs_account or "").replace(" ", "").strip().lower()
    if acct and clean == acct:
        return True
    return False


def _compact_match(text: str) -> str:
    """Normalize usernames and comment snippets by stripping whitespace and emoji/OCR symbol noise."""
    return compact_match_text(text)


def _extract_open_reply_target(blocks: list[OCRBlock], source_xml: str = "") -> str:
    """Extract the '@fan' recipient shown inside Xiaohongshu's open reply bar when present."""
    xml_target = (parse_xml_reply_ui(source_xml).get("reply_target") or "").strip()
    if xml_target:
        return xml_target
    for b in blocks:
        if 0.30 <= b.cy <= 0.72:
            m = re.match(r"回复\s*@(.+)", b.text.strip())
            if m:
                return m.group(1).strip()
    return ""


def _match_notification_card(cards: list[ParsedCommentCard], record: RepliedRecord) -> ParsedCommentCard | None:
    """Find the notification card matching a saved DB record, resilient to OCR emoji drift and short quotes."""
    rec_user = _compact_match(record.user_name)
    rec_comment = _compact_match(record.comment_text)
    if not rec_comment:
        return None

    prefix = rec_comment[:8]
    # Pass 1: strict user match + prefix comment match (prevents colliding with quoted reply notifications)
    for card in cards:
        if card.reply_btn is None:
            continue
        card_user = _compact_match(card.user_name)
        card_comment = _compact_match(card.comment_text)
        if not card_comment:
            continue
        user_ok = (card_user == rec_user) or (bool(rec_user) and (rec_user in card_user or card_user in rec_user))
        comment_ok = card_comment.startswith(prefix) or rec_comment.startswith(card_comment[:8])
        if user_ok and comment_ok:
            return card

    # Pass 2: substring fallback only when comment snippet is long enough to avoid false positives
    if len(rec_comment) >= 8:
        for card in cards:
            if card.reply_btn is None:
                continue
            card_user = _compact_match(card.user_name)
            card_comment = _compact_match(card.comment_text)
            user_ok = (card_user == rec_user) or (bool(rec_user) and (rec_user in card_user or card_user in rec_user))
            if user_ok and (prefix in card_comment or card_comment[:8] in rec_comment):
                return card
    return None


def _find_send_button(blocks: list[OCRBlock], source_xml: str = "") -> OCRBlock | None:
    """Locate Xiaohongshu's send pill strictly above the open keyboard (excluding the iOS keyboard Return key)."""
    xml_ui = parse_xml_reply_ui(source_xml)
    kbd_top = xml_ui.get("keyboard_top")
    max_cy = float(kbd_top) if kbd_top is not None else 0.78
    above_kbd = [b for b in blocks if 0.35 <= b.cy < max_cy and b.cx >= 0.70 and "发送" in b.text]
    if above_kbd:
        return above_kbd[0]
    return None


def _find_send_button_xy(blocks: list[OCRBlock], source_xml: str = "") -> tuple[float, float] | None:
    """Resolve exact normalized coordinates of the non-keyboard '发送' pill from XML first, then OCR."""
    xml_ui = parse_xml_reply_ui(source_xml)
    if xml_ui.get("send_btn") is not None:
        return xml_ui["send_btn"]
    btn = _find_send_button(blocks, source_xml=source_xml)
    return (btn.cx, btn.cy) if btn is not None else None


def _reply_text_entered(reply_text: str, blocks: list[OCRBlock], source_xml: str = "") -> bool:
    """Verify the intended reply text (or prefix) is actually present in the open input field or strip."""
    probe = _compact_match(reply_text)
    xml_ui = parse_xml_reply_ui(source_xml)
    input_box = xml_ui.get("input_box")
    kbd_top = xml_ui.get("keyboard_top")
    max_cy = float(kbd_top) if kbd_top is not None else 0.78

    if input_box is not None and input_box[1] >= 0.30:
        val = (input_box[2] or "").strip()
        if val:
            if len(probe) < 2:
                return True
            norm_val = _compact_match(val)
            return probe[:4] in norm_val or probe[-4:] in norm_val or len(norm_val) >= min(4, len(probe))
        # Fall back to OCR check in the input region in case custom TextView value attribute is unexposed

    strip_text = _compact_match("".join(b.text for b in blocks if 0.28 <= b.cy < max_cy))
    if len(probe) < 2:
        return bool(input_box and (input_box[2] or "").strip())
    return probe[:3] in strip_text or (len(probe) >= 6 and probe[2:6] in strip_text)


def _thumb_sig(image_bytes: bytes, anchor_cy: float) -> str:
    """Compute compact perceptual fingerprint of the note thumbnail on the right of a notification card."""
    if not image_bytes:
        return ""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            box = (
                max(0, int(w * 0.84)),
                max(0, int(h * (anchor_cy - 0.045))),
                min(w, int(w * 0.96)),
                min(h, int(h * (anchor_cy + 0.045))),
            )
            if box[2] <= box[0] or box[3] <= box[1]:
                return ""
            tiny = img.crop(box).convert("L").resize((8, 8))
            quantized = bytes(b // 32 for b in tiny.tobytes())
            return hashlib.md5(quantized).hexdigest()[:12]
    except Exception:
        return ""


class DeviceWorker:
    """Autonomous per-device Xiaohongshu monitor & reply coroutine with risk meltdowns."""

    def __init__(self, udid: str, manager: DeviceManager) -> None:
        self.udid = udid
        self.manager = manager
        self._task: asyncio.Task[Any] | None = None
        self._running = False
        self._idle_noti_ticks = 0
        self._next_scroll_tick = random.randint(2, 4)
        self._next_refresh_tick = random.randint(4, 6)
        self._next_back_tick = random.randint(6, 9)
        self._thumb_title_cache: dict[str, str] = {}

    @property
    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.is_running:
            return
        self._running = True
        await self._set_device_status("running", "正在启动值守协程", stage="navigating")
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self, status: str = "online", action_label: str = "已暂停") -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        await self._set_device_status(status, action_label, stage="idle" if status == "online" else status)

    async def _set_device_status(
        self,
        status: str,
        action_label: str,
        error: str | None = None,
        *,
        stage: str | None = None,
        scene_id: str | None = None,
        summary: str | None = None,
    ) -> None:
        rt = self.manager.get_runtime(self.udid)
        if rt:
            rt.current_action = action_label
            if stage is not None:
                rt.monitor_stage = stage
            if scene_id is not None:
                rt.current_scene = SCENE_LABELS.get(scene_id, scene_id)
            if summary is not None:
                rt.last_scan_summary = summary
                rt.last_scan_at = datetime.now(timezone.utc).isoformat()
        async with get_session() as db:
            dev = await db.get(Device, self.udid)
            if dev and (dev.status != status or error is not None):
                dev.status = status
                if error is not None:
                    dev.last_error = error
                await db.commit()
        await self.manager.broadcast(
            "device_status",
            {
                "udid": self.udid,
                "status": status,
                "current_action": action_label,
                "monitor_stage": rt.monitor_stage if rt else (stage or "idle"),
                "current_scene": rt.current_scene if rt else "待识别",
                "last_scan_at": rt.last_scan_at if rt else "",
                "last_scan_summary": rt.last_scan_summary if rt else "",
                "last_error": error or "",
            },
        )

    async def _check_rate_limits(self, setting: AppSetting) -> tuple[bool, str]:
        now = datetime.now(timezone.utc)
        hour_ago = now - timedelta(hours=1)
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        async with get_session() as db:
            dev = await db.get(Device, self.udid)
            if dev and dev.reply_cooldown_until is not None:
                cool = dev.reply_cooldown_until if dev.reply_cooldown_until.tzinfo else dev.reply_cooldown_until.replace(tzinfo=timezone.utc)
                if cool > now:
                    local_hm = cool.astimezone().strftime("%H:%M")
                    return False, f"触发评论防风控静默冷却，将于 {local_hm} 自动恢复"
            hourly_cnt = (
                await db.execute(
                    select(func.count(RepliedRecord.id)).where(
                        RepliedRecord.device_udid == self.udid,
                        RepliedRecord.status == "sent",
                        RepliedRecord.created_at >= hour_ago,
                    )
                )
            ).scalar_one()
            daily_cnt = (
                await db.execute(
                    select(func.count(RepliedRecord.id)).where(
                        RepliedRecord.device_udid == self.udid,
                        RepliedRecord.status == "sent",
                        RepliedRecord.created_at >= today_start,
                    )
                )
            ).scalar_one()

        if hourly_cnt >= setting.hourly_limit:
            return False, f"达到每小时安全上限 ({hourly_cnt}/{setting.hourly_limit})，冷却等待中"
        if daily_cnt >= setting.daily_limit:
            return False, f"达到每日安全上限 ({daily_cnt}/{setting.daily_limit})，今日休眠"
        return True, ""

    async def _trigger_risk_cooldown(self, setting: AppSetting, device: Device, reason: str) -> None:
        """Auto-freeze commenting for risk_cooldown_minutes when Xiaohongshu flags frequency or content warnings."""
        mins = max(10, int(getattr(setting, "risk_cooldown_minutes", 120) or 120))
        until_utc = datetime.now(timezone.utc) + timedelta(minutes=mins)
        async with get_session() as db:
            dev = await db.get(Device, self.udid)
            if dev:
                dev.reply_cooldown_until = until_utc
                dev.last_error = reason[:250]
                await db.commit()
        local_hm = until_utc.astimezone().strftime("%H:%M")
        label = f"评论风控提示，已自动静默 {mins} 分钟至 {local_hm}"
        self._running = False
        await self._set_device_status("online", label, error=reason[:200], stage="rate_limited")
        await send_alert_async(
            setting.webhook_enabled,
            setting.webhook_url,
            f"评论防风控自动静默 [{device.alias}]",
            f"检测到 {reason}，已主动暂停自动回复至 {local_hm}（可进后台手动清除冷却）。",
        )

    async def _record_log(
        self,
        *,
        channel: str,
        note_title: str,
        user_name: str,
        comment_text: str,
        intent_type: str,
        reply_text: str,
        match_source: str,
        status: str,
        fail_reason: str = "",
        like_sent: bool = False,
        screenshot_bytes: bytes | None = None,
    ) -> None:
        note_fp = compute_note_fingerprint(note_title)
        c_hash = compute_comment_hash(user_name, comment_text)
        shot_url = ""
        if screenshot_bytes and status in ("paused_captcha", "needs_human", "failed"):
            fname = f"{status}_{self.udid[:8]}_{int(datetime.now().timestamp())}.jpg"
            (SCREENSHOT_DIR / fname).write_bytes(screenshot_bytes)
            shot_url = f"/api/screenshots/{fname}"

        now_ts = datetime.now(timezone.utc)
        async with get_session() as db:
            existing = (
                await db.execute(
                    select(RepliedRecord).where(
                        RepliedRecord.device_udid == self.udid,
                        RepliedRecord.channel == channel,
                        RepliedRecord.note_fingerprint == note_fp,
                        RepliedRecord.comment_hash == c_hash,
                    )
                )
            ).scalars().first()
            if existing:
                existing.status = status
                existing.reply_text = reply_text
                existing.intent_type = intent_type
                existing.match_source = match_source
                existing.fail_reason = fail_reason[:250]
                existing.like_sent = existing.like_sent or like_sent
                if status == "sent":
                    existing.replied_at = now_ts
                if shot_url:
                    existing.screenshot_path = shot_url
            else:
                db.add(
                    RepliedRecord(
                        device_udid=self.udid,
                        channel=channel,
                        note_fingerprint=note_fp,
                        note_title=note_title,
                        user_name=user_name,
                        comment_hash=c_hash,
                        comment_text=comment_text,
                        intent_type=intent_type,
                        reply_text=reply_text,
                        match_source=match_source,
                        status=status,
                        fail_reason=fail_reason[:250],
                        like_sent=like_sent,
                        screenshot_path=shot_url,
                        replied_at=now_ts if status == "sent" else None,
                    )
                )
            await db.commit()

        await self.manager.broadcast(
            "reply_log",
            {
                "device_udid": self.udid,
                "channel": channel,
                "note_title": note_title,
                "user_name": user_name,
                "comment_text": comment_text,
                "reply_text": reply_text,
                "status": status,
                "intent_type": intent_type,
            },
        )

    async def _run_loop(self) -> None:
        # Stagger start across group devices to avoid simultaneous burst signatures
        await asyncio.sleep(random.uniform(0.5, 2.5))

        while self._running:
            try:
                rt = self.manager.get_runtime(self.udid)
                if not rt:
                    await self.stop("offline", "设备已断开")
                    break

                async with get_session() as db:
                    device = await db.get(Device, self.udid)
                    setting = await db.get(AppSetting, 1)

                if not device or not setting:
                    await asyncio.sleep(3.0)
                    continue

                if setting.daily_rhythm_enabled and is_in_time_window(
                    datetime.now().strftime("%H:%M"),
                    setting.curfew_start or "00:00",
                    setting.curfew_end or "10:00",
                ):
                    try:
                        await rt.driver.press_home()
                    except Exception:
                        pass
                    await self._set_device_status(
                        "running",
                        f"夜间宵禁 ({setting.curfew_start}-{setting.curfew_end})，严禁打开小红书",
                        stage="sleeping",
                    )
                    await asyncio.sleep(30.0)
                    continue

                if not _within_active_window(device.active_start, device.active_end):
                    await self._set_device_status(
                        "running",
                        f"非工作时段 ({device.active_start}-{device.active_end}) 休眠中",
                        stage="sleeping",
                    )
                    await asyncio.sleep(30.0)
                    continue

                within_quota, quota_msg = await self._check_rate_limits(setting)
                if not within_quota:
                    await self._set_device_status("running", quota_msg, stage="rate_limited")
                    await asyncio.sleep(60.0)
                    continue

                # Watchdog check on WDA connectivity
                if not await rt.driver.is_healthy():
                    await self._set_device_status("running", "WDA心跳丢失，自动重拉中...", stage="navigating")
                    ok, msg = await self.manager.launch_wda_for_device(self.udid)
                    if not ok:
                        await self._set_device_status("error", "WDA 重连失败", error=msg, stage="error")
                        await asyncio.sleep(10.0)
                        continue

                shot = await rt.driver.screenshot_bytes()
                xml = ""
                try:
                    xml = await rt.driver.source_xml()
                except Exception:
                    pass

                perception = await analyze_screen(shot, xml)
                rt.current_scene = SCENE_LABELS.get(perception.scene, perception.scene)

                # Hard safety meltdown on CAPTCHA / login risk
                if perception.is_risk_blocked:
                    await self._record_log(
                        channel="comment",
                        note_title="风控拦截",
                        user_name="系统",
                        comment_text=perception.risk_reason,
                        intent_type="RISK_BLOCK",
                        reply_text="",
                        match_source="ocr",
                        status="paused_captcha",
                        screenshot_bytes=shot,
                    )
                    await self._set_device_status(
                        "paused_captcha",
                        f"已熔断：{perception.risk_reason}",
                        error=perception.risk_reason,
                        stage="paused_captcha",
                        scene_id=perception.scene,
                    )
                    await send_alert_async(
                        setting.webhook_enabled,
                        setting.webhook_url,
                        f"设备 [{device.alias}] 需要人工接管",
                        f"{perception.risk_reason}。请在 Mac 群控屏幕墙双击该设备手动完成验证后恢复。",
                    )
                    self._running = False
                    break

                # Process current screen according to driver type / detected Xiaohongshu scene
                acted = False
                if isinstance(rt.driver, VirtualDeviceSession):
                    acted = await self._step_virtual_device(rt.driver, device, setting, perception.scene, shot)
                else:
                    acted = await self._step_real_device(rt.driver, device, setting, perception.scene, perception.blocks, shot)

                if acted:
                    delay = random.randint(min(setting.min_delay_sec, setting.max_delay_sec), max(setting.min_delay_sec, setting.max_delay_sec))
                    if isinstance(rt.driver, VirtualDeviceSession):
                        delay = min(delay, 6)
                    await self._set_device_status(
                        "running",
                        f"回复已确认发送，安全冷却 {delay}s",
                        stage="cooldown",
                        scene_id=perception.scene,
                    )
                    await asyncio.sleep(delay)
                elif rt.monitor_stage == "navigating":
                    await asyncio.sleep(0.5 if isinstance(rt.driver, VirtualDeviceSession) else 1.5)
                else:
                    summary_txt = rt.last_scan_summary or "等待新互动"
                    await self._set_device_status(
                        "running",
                        f"[{rt.current_scene}] {summary_txt}",
                        stage="scanning",
                        scene_id=perception.scene,
                    )
                    await asyncio.sleep(3.5 if isinstance(rt.driver, VirtualDeviceSession) else random.uniform(5.0, 9.0))

            except asyncio.CancelledError:
                break
            except Exception as exc:
                await self._set_device_status("running", f"单轮巡检异常: {str(exc)[:40]}", stage="error")
                await asyncio.sleep(5.0)

    async def _step_virtual_device(
        self,
        vdev: VirtualDeviceSession,
        device: Device,
        setting: AppSetting,
        scene: str,
        shot: bytes,
    ) -> bool:
        if scene == "XHS_MESSAGES_LIST":
            if device.worker_mode in ("comments", "both") and vdev.unread_comments > 0:
                await self._set_device_status("running", "发现评论红点，点击进入 [评论和@]")
                await vdev.tap_norm(0.80, 0.22)
                return False
            if device.worker_mode in ("dm", "both") and vdev.unread_dm > 0:
                await self._set_device_status("running", "发现新私信，进入对话")
                await vdev.tap_norm(0.45, 0.38)
                return False
            return False

        if scene == "XHS_COMMENT_NOTIFICATIONS":
            for idx, item in enumerate(vdev.comments):
                if not item.replied_by_me:
                    await self._set_device_status("running", f"查看粉丝 [{item.user}] 评论")
                    await vdev.tap_norm(0.5, 0.20 + idx * 0.16)
                    return False
            await vdev.tap_norm(0.10, 0.08)
            return False

        if scene == "XHS_NOTE_DETAIL":
            c = vdev.comments[vdev.active_comment_idx]
            async with get_session() as db:
                decision = await decide_reply(
                    db,
                    device=device,
                    channel="comment",
                    note_title=vdev.note_title,
                    user_name=c.user,
                    comment_text=c.text,
                    screenshot_bytes=shot,
                )
                await db.commit()

            if decision.action == "send":
                if decision.like_comment and not c.liked and random.random() < 0.78:
                    await vdev.tap_norm(0.84, 0.60)
                await vdev.input_text(decision.reply_text, submit=True)
                await self._record_log(
                    channel="comment",
                    note_title=vdev.note_title,
                    user_name=c.user,
                    comment_text=c.text,
                    intent_type=decision.intent_type,
                    reply_text=decision.reply_text,
                    match_source=decision.match_source,
                    status="sent",
                )
                await asyncio.sleep(0.8)
                await vdev.tap_norm(0.10, 0.08)
                return True
            elif decision.action == "like_only":
                if not c.liked:
                    await vdev.tap_norm(0.84, 0.60)
                await self._record_log(
                    channel="comment",
                    note_title=vdev.note_title,
                    user_name=c.user,
                    comment_text=c.text,
                    intent_type=decision.intent_type,
                    reply_text="[仅点赞不回复]",
                    match_source=decision.match_source,
                    status="skipped",
                    fail_reason=decision.reason,
                    like_sent=True,
                )
                await vdev.tap_norm(0.10, 0.08)
                return False
            else:
                await self._record_log(
                    channel="comment",
                    note_title=vdev.note_title,
                    user_name=c.user,
                    comment_text=c.text,
                    intent_type=decision.intent_type,
                    reply_text=decision.reply_text,
                    match_source=decision.match_source,
                    status="needs_human" if decision.action == "needs_human" else "skipped",
                    screenshot_bytes=shot,
                )
                if decision.action == "needs_human":
                    await send_alert_async(
                        setting.webhook_enabled,
                        setting.webhook_url,
                        f"高意向/待人工评论 [{device.alias}]",
                        f"粉丝 {c.user}：{c.text}",
                    )
                await vdev.tap_norm(0.10, 0.08)
                return False

        if scene == "XHS_DM_CHAT":
            last_sender, last_msg = vdev.dm_messages[-1]
            if last_sender == "我":
                await vdev.tap_norm(0.10, 0.08)
                return False
            async with get_session() as db:
                decision = await decide_reply(
                    db,
                    device=device,
                    channel="dm",
                    note_title=vdev.note_title,
                    user_name=last_sender,
                    comment_text=last_msg,
                    screenshot_bytes=shot,
                )
                await db.commit()

            if decision.action == "send":
                await vdev.input_text(decision.reply_text, submit=True)
                await self._record_log(
                    channel="dm",
                    note_title="私信会话",
                    user_name=last_sender,
                    comment_text=last_msg,
                    intent_type=decision.intent_type,
                    reply_text=decision.reply_text,
                    match_source=decision.match_source,
                    status="sent",
                )
                await asyncio.sleep(0.8)
                await vdev.tap_norm(0.10, 0.08)
                return True
            await vdev.tap_norm(0.10, 0.08)
            return False

        return False

    async def _resolve_default_note_title(self) -> str:
        async with get_session() as db:
            latest_pub = (
                await db.execute(
                    select(PublishTask)
                    .where(PublishTask.device_udid == self.udid, PublishTask.status == "completed")
                    .order_by(PublishTask.completed_at.desc(), PublishTask.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if latest_pub and latest_pub.title.strip():
                return latest_pub.title.strip()
        return "小红书笔记互动"

    async def sync_cards_pending(
        self, device: Device, note_title: str, cards: list[ParsedCommentCard]
    ) -> int:
        """Persist any newly seen fan comments as pending so they immediately show in Note Interactions."""
        note_fp = compute_note_fingerprint(note_title)
        inserted = 0
        async with get_session() as db:
            for card in cards:
                if _is_bot_or_self(card.user_name, device):
                    continue
                c_hash = compute_comment_hash(card.user_name, card.comment_text)
                existing = (
                    await db.execute(
                        select(RepliedRecord).where(
                            RepliedRecord.device_udid == self.udid,
                            RepliedRecord.channel == "comment",
                            RepliedRecord.note_fingerprint == note_fp,
                            RepliedRecord.comment_hash == c_hash,
                        )
                    )
                ).scalars().first()
                if existing is None:
                    db.add(
                        RepliedRecord(
                            device_udid=self.udid,
                            channel="comment",
                            note_fingerprint=note_fp,
                            note_title=note_title,
                            user_name=card.user_name,
                            comment_hash=c_hash,
                            comment_text=card.comment_text,
                            intent_type="PENDING",
                            reply_text="",
                            match_source="sync",
                            status="pending",
                        )
                    )
                    inserted += 1
            if inserted:
                await db.commit()
        if inserted:
            await self.manager.broadcast("reply_log", {"device_udid": self.udid, "synced": inserted})
        return inserted

    async def _capture_screen_and_xml(self, driver: Any) -> tuple[bytes, str, ScreenPerception]:
        shot = await driver.screenshot_bytes()
        xml = ""
        try:
            xml = await driver.source_xml()
        except Exception:
            xml = ""
        perc = await analyze_screen(shot, xml)
        return shot, xml, perc

    async def _submit_reply_text(
        self,
        driver: Any,
        reply_text: str,
        input_cy_hint: float = 0.58,
        expected_user: str = "",
    ) -> tuple[bool, str, bytes | None]:
        # 1. Confirm reply input field / keyboard is genuinely open before typing
        shot = b""
        xml = ""
        perc: ScreenPerception | None = None
        input_ready = False
        for attempt in range(3):
            shot, xml, perc = await self._capture_screen_and_xml(driver)
            if perc.is_risk_blocked:
                return False, perc.risk_reason, shot
            xml_ui = parse_xml_reply_ui(xml)
            has_send = _find_send_button_xy(perc.blocks, xml) is not None
            has_kbd = xml_ui.get("keyboard_top") is not None
            input_box = xml_ui.get("input_box")
            has_ocr_box = any(
                0.34 <= b.cy <= 0.78 and ("回复 @" in b.text or "回复@" in b.text or "发送" in b.text)
                for b in perc.blocks
            )
            if has_kbd or has_send or has_ocr_box:
                input_ready = True
                break
            if attempt == 0 and input_box is not None and input_box[1] >= 0.35:
                await driver.tap_norm(input_box[0], input_box[1])
            await asyncio.sleep(0.45)

        if not input_ready or perc is None:
            return False, "未能打开评论输入框/键盘（未检测到输入栏或发送按钮），已中止以免误报发送成功", shot or None

        exp_user = (expected_user or "").strip()
        if exp_user and exp_user != "小红书粉丝":
            open_target = _extract_open_reply_target(perc.blocks, xml)
            if open_target and not users_match(open_target, exp_user):
                return False, f"当前回复框对象为 [@{open_target}]，与目标粉丝 [{exp_user}] 不一致，已中止发送", shot

        # 2. Enter text and verify it actually reached the open input box before tapping 发送
        await driver.input_text(reply_text, submit=False)
        await asyncio.sleep(0.55)
        shot, xml, perc = await self._capture_screen_and_xml(driver)
        if perc.is_risk_blocked:
            return False, perc.risk_reason, shot

        if not _reply_text_entered(reply_text, perc.blocks, xml):
            xml_ui = parse_xml_reply_ui(xml)
            input_box = xml_ui.get("input_box")
            if input_box is not None and input_box[1] >= 0.35:
                await driver.tap_norm(input_box[0], input_box[1])
                await asyncio.sleep(0.30)
                await driver.input_text(reply_text, submit=False)
                await asyncio.sleep(0.55)
                shot, xml, perc = await self._capture_screen_and_xml(driver)
                if perc.is_risk_blocked:
                    return False, perc.risk_reason, shot
            if not _reply_text_entered(reply_text, perc.blocks, xml):
                return False, "评论输入框未接收到回复文本，已中止以免误报已发送", shot

        # 3. Require explicit non-keyboard 发送 button (never tap blind background coords and pretend success)
        send_xy = _find_send_button_xy(perc.blocks, xml)
        if send_xy is None:
            return False, "未识别到输入框旁「发送」按钮，未能发出回复", shot
        await driver.tap_norm(send_xy[0], send_xy[1])

        # 4. Verify post-send outcome: no risk/error cues and reply box/draft actually dismissed
        await asyncio.sleep(1.0)
        shot_after, xml_after, perc_after = await self._capture_screen_and_xml(driver)
        if perc_after.is_risk_blocked:
            return False, perc_after.risk_reason, shot_after

        fail_cues = ("发送失败", "包含敏感", "无法发送", "操作过于频繁", "休息一下", "不符合规范", "评论已删除", "网络异常", "暂时无法")
        for cue in fail_cues:
            if cue in perc_after.full_text:
                return False, f"小红书提示：{cue}", shot_after

        still_send = _find_send_button_xy(perc_after.blocks, xml_after)
        xml_after_ui = parse_xml_reply_ui(xml_after)
        still_typing = (
            still_send is not None
            or (xml_after_ui.get("keyboard_top") is not None and _reply_text_entered(reply_text, perc_after.blocks, xml_after))
        )
        if still_typing:
            retry_xy = still_send or send_xy
            await driver.tap_norm(retry_xy[0], retry_xy[1])
            await asyncio.sleep(1.0)
            shot_after2, xml_after2, perc_after2 = await self._capture_screen_and_xml(driver)
            if perc_after2.is_risk_blocked:
                return False, perc_after2.risk_reason, shot_after2
            for cue in fail_cues:
                if cue in perc_after2.full_text:
                    return False, f"小红书提示：{cue}", shot_after2
            still_send2 = _find_send_button_xy(perc_after2.blocks, xml_after2)
            xml_after2_ui = parse_xml_reply_ui(xml_after2)
            if still_send2 is not None or (
                xml_after2_ui.get("keyboard_top") is not None and _reply_text_entered(reply_text, perc_after2.blocks, xml_after2)
            ):
                return False, "点击发送后输入框仍未收起，未能确认发出", shot_after2

        return True, "", None

    async def _navigate_toward_inbox(
        self, driver: Any, scene: str, blocks: list[OCRBlock], *, for_sync: bool = False, source_xml: str = ""
    ) -> bool:
        """Autonomously guide Xiaohongshu toward Message Center -> Received Comments."""
        if isinstance(driver, VirtualDeviceSession):
            if scene in ("XHS_HOME_FEED", "XHS_PROFILE"):
                await driver.tap_norm(0.70, 0.95)
                return True
            if scene == "XHS_MESSAGES_LIST":
                await driver.tap_norm(0.80, 0.22)
                return True
            if scene in ("XHS_SEARCH_RESULTS", "XHS_DM_CHAT"):
                await driver.tap_norm(0.08, 0.07)
                return True
            await driver.launch_app(XHS_BUNDLE_ID)
            return True

        if scene == "XHS_MESSAGES_LIST":
            btn = find_block(blocks, ("评论和@", "评论和©", "评论和", "评论与@"))
            if btn:
                await self._set_device_status(
                    "running" if self.is_running else "online",
                    "正在自动进入 [收到的评论和@]...",
                    stage="navigating",
                    scene_id=scene,
                )
                await driver.tap_norm(btn.cx, btn.cy)
                return True
            if not for_sync:
                dm_candidates = [b for b in blocks if 0.34 <= b.cy <= 0.72 and len(b.text) >= 2]
                if dm_candidates:
                    await driver.tap_norm(dm_candidates[0].cx, dm_candidates[0].cy)
                    return True
            return False

        msg_tab = find_block([b for b in blocks if b.cy > 0.86 and 0.55 <= b.cx <= 0.84], ("消息",))
        if msg_tab or scene in ("XHS_HOME_FEED", "XHS_PROFILE"):
            await self._set_device_status(
                "running" if self.is_running else "online",
                "正在自动从底栏切换至 [消息]...",
                stage="navigating",
                scene_id=scene,
            )
            await driver.tap_norm(msg_tab.cx if msg_tab else 0.70, msg_tab.cy if msg_tab else 0.95)
            return True

        xml_ui = parse_xml_reply_ui(source_xml)
        xml_back = xml_ui.get("back_btn")
        back_btn = find_block([b for b in blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
        if xml_back or back_btn or scene in ("XHS_SUBPAGE", "XHS_SEARCH_RESULTS", "XHS_NOTE_DETAIL"):
            await self._set_device_status(
                "running" if self.is_running else "online",
                "正在从当前页面返回寻找 [消息] 入口...",
                stage="navigating",
                scene_id=scene,
            )
            if xml_back:
                await driver.tap_norm(xml_back[0], xml_back[1])
            elif back_btn:
                await driver.tap_norm(back_btn.cx, back_btn.cy)
            else:
                await driver.tap_norm(0.065, 0.080)
            return True

        await self._set_device_status(
            "running" if self.is_running else "online",
            "正在拉起小红书并定位到评论通知页...",
            stage="navigating",
            scene_id=scene,
        )
        await driver.launch_app(XHS_BUNDLE_ID)
        return True

    async def _resolve_title_for_card(
        self, driver: Any, card: ParsedCommentCard, shot: bytes, *, allow_peek: bool = False
    ) -> str:
        sig = _thumb_sig(shot, card.anchor_cy)
        if sig and sig in self._thumb_title_cache:
            return self._thumb_title_cache[sig]

        fallback = await self._resolve_default_note_title()
        if not allow_peek or isinstance(driver, VirtualDeviceSession):
            if sig:
                self._thumb_title_cache[sig] = fallback
            return fallback

        try:
            await self._set_device_status(
                "running" if self.is_running else "online",
                f"正在识别 [{card.user_name}] 评论所属笔记标题...",
                stage="navigating",
                scene_id="XHS_COMMENT_NOTIFICATIONS",
            )
            await driver.tap_norm(0.90, card.anchor_cy)
            await asyncio.sleep(1.3)
            det_shot = await driver.screenshot_bytes()
            det_perc = await analyze_screen(det_shot)
            title = fallback
            if not det_perc.is_risk_blocked:
                candidates = [
                    b.text.strip()
                    for b in det_perc.blocks
                    if 0.12 <= b.cy <= 0.80
                    and len(b.text.strip()) >= 4
                    and not any(bad in b.text for bad in ("说点什么", "爱评论", "关注", "评论区", "赞", "收藏", "作者"))
                ]
                if candidates:
                    title = candidates[0][:60]
            back_btn = find_block([b for b in det_perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<"))
            await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
            await asyncio.sleep(0.9)
            if sig:
                self._thumb_title_cache[sig] = title
            return title
        except Exception:
            return fallback

    async def _step_real_device(
        self,
        driver: Any,
        device: Device,
        setting: AppSetting,
        scene: str,
        blocks: list[OCRBlock],
        shot: bytes,
    ) -> bool:
        if scene == "XHS_MESSAGES_LIST":
            if device.worker_mode in ("comments", "both"):
                btn = find_block(blocks, ("评论和@", "评论和©", "评论和", "评论与@"))
                if btn:
                    await self._set_device_status("running", "消息页定位到 [评论和@]，自动点入", stage="navigating", scene_id=scene)
                    await driver.tap_norm(btn.cx, btn.cy)
                    return False
            if device.worker_mode in ("dm", "both"):
                dm_candidates = [b for b in blocks if 0.34 <= b.cy <= 0.72 and len(b.text) >= 2]
                if dm_candidates:
                    await self._set_device_status("running", "消息页未见评论入口，尝试查看最新私信", stage="navigating", scene_id=scene)
                    await driver.tap_norm(dm_candidates[0].cx, dm_candidates[0].cy)
                    return False
            return False

        if scene == "XHS_COMMENT_NOTIFICATIONS":
            if device.worker_mode == "dm":
                back_btn = find_block(blocks, ("返回", "<"))
                await self._set_device_status("running", "仅私信值守模式，返回消息页", stage="navigating", scene_id=scene)
                await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                return False

            cards = parse_comment_notifications(blocks)
            valid_cards = [c for c in cards if not _is_bot_or_self(c.user_name, device)]
            bot_skipped = len(cards) - len(valid_cards)

            actionable_pending = 0
            resolved_titles: dict[int, str] = {}
            for idx, card in enumerate(valid_cards):
                t = await self._resolve_title_for_card(driver, card, shot, allow_peek=(idx == 0))
                resolved_titles[idx] = t
                await self.sync_cards_pending(device, t, [card])

            for idx, card in enumerate(valid_cards):
                note_title = resolved_titles.get(idx) or await self._resolve_default_note_title()
                await self._set_device_status(
                    "running",
                    f"正在用 AI/规则评估 [{card.user_name}] 的评论...",
                    stage="thinking",
                    scene_id=scene,
                )
                async with get_session() as db:
                    decision = await decide_reply(
                        db,
                        device=device,
                        channel="comment",
                        note_title=note_title,
                        user_name=card.user_name,
                        comment_text=card.comment_text,
                        screenshot_bytes=shot,
                    )
                    await db.commit()

                if decision.action == "skip":
                    if decision.match_source != "dedup":
                        await self._record_log(
                            channel="comment",
                            note_title=note_title,
                            user_name=card.user_name,
                            comment_text=card.comment_text,
                            intent_type=decision.intent_type,
                            reply_text="",
                            match_source=decision.match_source,
                            status="skipped",
                        )
                    continue

                if decision.action == "like_only":
                    liked_ok = False
                    if card.like_btn:
                        await driver.tap_norm(card.like_btn.cx, card.like_btn.cy)
                        liked_ok = True
                        await asyncio.sleep(random.uniform(0.4, 0.9))
                    await self._record_log(
                        channel="comment",
                        note_title=note_title,
                        user_name=card.user_name,
                        comment_text=card.comment_text,
                        intent_type=decision.intent_type,
                        reply_text="[仅点赞不回复]",
                        match_source=decision.match_source,
                        status="skipped",
                        fail_reason=decision.reason,
                        like_sent=liked_ok,
                    )
                    continue

                if decision.action == "needs_human":
                    actionable_pending += 1
                    await self._record_log(
                        channel="comment",
                        note_title=note_title,
                        user_name=card.user_name,
                        comment_text=card.comment_text,
                        intent_type=decision.intent_type,
                        reply_text=decision.reply_text,
                        match_source=decision.match_source,
                        status="needs_human",
                        screenshot_bytes=shot,
                    )
                    await send_alert_async(
                        setting.webhook_enabled,
                        setting.webhook_url,
                        f"高意向/待人工评论 [{device.alias}]",
                        f"{card.user_name}：{card.comment_text}",
                    )
                    continue

                # Natural human variation: occasionally enter the original note detail to inspect before replying
                detail_pct = max(0, min(100, int(getattr(setting, "comment_detail_entry_pct", 35) or 0)))
                if detail_pct > 0 and random.randint(1, 100) <= detail_pct:
                    await self._set_device_status(
                        "running",
                        f"点进原笔记查看上下文后再回复 [{card.user_name}]...",
                        stage="navigating",
                        scene_id=scene,
                    )
                    await driver.tap_norm(0.90, card.anchor_cy)
                    await asyncio.sleep(random.uniform(2.2, 4.6))
                    det_shot, det_xml, det_perc = await self._capture_screen_and_xml(driver)
                    if det_perc.is_risk_blocked:
                        return False
                    if det_perc.scene != "XHS_NOTE_DETAIL":
                        # Did not land on note detail page -> return cleanly rather than sending on wrong screen
                        await self._navigate_toward_inbox(
                            driver, det_perc.scene, det_perc.blocks, for_sync=False, source_xml=det_xml
                        )
                        return False
                    liked_ok = False
                    if decision.like_comment and random.random() < 0.75:
                        like_btn = find_block(det_perc.blocks, ("赞", "♡"))
                        if like_btn and like_btn.cy > 0.42:
                            await driver.tap_norm(like_btn.cx, like_btn.cy)
                            liked_ok = True
                            await asyncio.sleep(random.uniform(0.35, 0.75))
                    comment_reply_xy = find_note_comment_reply_xy(det_perc.blocks, card.user_name, card.comment_text)
                    target_expected_user = card.user_name if comment_reply_xy is not None else ""
                    if comment_reply_xy is not None:
                        await driver.tap_norm(comment_reply_xy[0], comment_reply_xy[1])
                    else:
                        input_bar = find_block(
                            [b for b in det_perc.blocks if b.cy >= 0.75],
                            ("说点什么", "让大家听到你的声音", "爱评论的人"),
                        )
                        if not input_bar:
                            back_btn = find_block(det_perc.blocks, ("返回", "<", "〈"))
                            await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                            return False
                        await driver.tap_norm(input_bar.cx, input_bar.cy)
                    await asyncio.sleep(random.uniform(0.6, 1.1))
                    sent_ok, fail_msg, fail_shot = await self._submit_reply_text(
                        driver, decision.reply_text, input_cy_hint=0.58, expected_user=target_expected_user
                    )
                    if not sent_ok and fail_msg.startswith("小红书提示："):
                        await self._record_log(
                            channel="comment",
                            note_title=note_title,
                            user_name=card.user_name,
                            comment_text=card.comment_text,
                            intent_type=decision.intent_type,
                            reply_text=decision.reply_text,
                            match_source=decision.match_source,
                            status="failed",
                            fail_reason=fail_msg,
                            like_sent=liked_ok,
                            screenshot_bytes=fail_shot or det_shot,
                        )
                        back_btn = find_block(det_perc.blocks, ("返回", "<", "〈"))
                        await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                        await self._trigger_risk_cooldown(setting, device, fail_msg)
                        return False
                    await self._record_log(
                        channel="comment",
                        note_title=note_title,
                        user_name=card.user_name,
                        comment_text=card.comment_text,
                        intent_type=decision.intent_type,
                        reply_text=decision.reply_text,
                        match_source=decision.match_source,
                        status="sent" if sent_ok else "failed",
                        fail_reason=fail_msg,
                        like_sent=liked_ok,
                        screenshot_bytes=fail_shot,
                    )
                    await asyncio.sleep(random.uniform(0.8, 1.5))
                    back_btn = find_block(det_perc.blocks, ("返回", "<", "〈"))
                    await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                    if sent_ok:
                        self._idle_noti_ticks = 0
                        return True
                    break

                # decision.action == "send": confirm still on XHS_COMMENT_NOTIFICATIONS before tapping card '回复'
                if idx > 0:
                    _, _, chk_perc = await self._capture_screen_and_xml(driver)
                    if chk_perc.is_risk_blocked:
                        return False
                    if chk_perc.scene != "XHS_COMMENT_NOTIFICATIONS":
                        break
                if card.reply_btn is None:
                    await self._set_device_status("running", f"滚动展开 [{card.user_name}] 的回复按钮...", stage="navigating", scene_id=scene)
                    if card.anchor_cy > 0.72:
                        await driver.swipe_norm(0.50, 0.70, 0.50, 0.42, duration_ms=340)
                    else:
                        await driver.tap_norm(card.card_cx, card.card_cy)
                    return False

                await self._set_device_status(
                    "running",
                    f"正在回应 [{card.user_name}]：{decision.reply_text[:14]}...",
                    stage="replying",
                    scene_id=scene,
                )
                liked_ok = False
                if decision.like_comment and card.like_btn and random.random() < 0.75:
                    await driver.tap_norm(card.like_btn.cx, card.like_btn.cy)
                    liked_ok = True
                    await asyncio.sleep(random.uniform(0.35, 0.75))

                await driver.tap_norm(card.reply_btn.cx, card.reply_btn.cy)
                await asyncio.sleep(random.uniform(0.7, 1.2))
                shot_kbd, xml_kbd, perc_kbd = await self._capture_screen_and_xml(driver)
                if perc_kbd.is_risk_blocked:
                    return False

                xml_kbd_ui = parse_xml_reply_ui(xml_kbd)
                opened_input = find_block(
                    [b for b in perc_kbd.blocks if b.cy >= 0.35],
                    ("回复", "说点什么", "发送"),
                )
                if not opened_input and xml_kbd_ui.get("keyboard_top") is None and xml_kbd_ui.get("send_btn") is None:
                    await self._record_log(
                        channel="comment",
                        note_title=note_title,
                        user_name=card.user_name,
                        comment_text=card.comment_text,
                        intent_type=decision.intent_type,
                        reply_text=decision.reply_text,
                        match_source=decision.match_source,
                        status="failed",
                        fail_reason="点击卡片「回复」后未检测到评论输入键盘弹出",
                        screenshot_bytes=shot_kbd,
                    )
                    break

                sent_ok, fail_msg, fail_shot = await self._submit_reply_text(
                    driver,
                    decision.reply_text,
                    input_cy_hint=opened_input.cy if opened_input else 0.58,
                    expected_user=card.user_name,
                )
                if not sent_ok:
                    await self._record_log(
                        channel="comment",
                        note_title=note_title,
                        user_name=card.user_name,
                        comment_text=card.comment_text,
                        intent_type=decision.intent_type,
                        reply_text=decision.reply_text,
                        match_source=decision.match_source,
                        status="failed",
                        fail_reason=fail_msg,
                        like_sent=liked_ok,
                        screenshot_bytes=fail_shot or shot_kbd,
                    )
                    if fail_msg.startswith("小红书提示："):
                        await self._trigger_risk_cooldown(setting, device, fail_msg)
                        return False
                    continue

                await self._record_log(
                    channel="comment",
                    note_title=note_title,
                    user_name=card.user_name,
                    comment_text=card.comment_text,
                    intent_type=decision.intent_type,
                    reply_text=decision.reply_text,
                    match_source=decision.match_source,
                    status="sent",
                    like_sent=liked_ok,
                )
                self._idle_noti_ticks = 0
                await self._set_device_status(
                    "running",
                    f"已确认回复 [{card.user_name}]",
                    stage="cooldown",
                    scene_id=scene,
                    summary=f"刚回复 {card.user_name}（本屏识别 {len(cards)} 条，有效 {len(valid_cards)} 条）",
                )
                return True

            self._idle_noti_ticks += 1
            summary = f"本屏 {len(cards)} 条通知（有效粉丝 {len(valid_cards)} 条 / 助手与自己 {bot_skipped} 条，待人工 {actionable_pending} 条）"
            await self._set_device_status(
                "running",
                f"收到的评论已扫完 · {summary}",
                stage="scanning",
                scene_id=scene,
                summary=summary,
            )

            if self._idle_noti_ticks == self._next_scroll_tick:
                await self._set_device_status("running", "向下翻一屏查找更多历史评论...", stage="navigating", scene_id=scene, summary=summary)
                await driver.swipe_norm(0.50, random.uniform(0.70, 0.78), random.uniform(0.46, 0.54), random.uniform(0.32, 0.40), duration_ms=random.randint(320, 440))
            elif self._idle_noti_ticks == self._next_refresh_tick:
                await self._set_device_status("running", "正在下拉刷新最新评论通知...", stage="navigating", scene_id=scene, summary=summary)
                await driver.swipe_norm(0.50, random.uniform(0.26, 0.32), random.uniform(0.46, 0.54), random.uniform(0.68, 0.76), duration_ms=random.randint(320, 440))
            elif self._idle_noti_ticks >= self._next_back_tick:
                self._idle_noti_ticks = 0
                self._next_scroll_tick = random.randint(2, 4)
                self._next_refresh_tick = random.randint(4, 6)
                self._next_back_tick = random.randint(6, 9)
                if device.worker_mode == "both":
                    back_btn = find_block(blocks, ("返回", "<"))
                    await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
            return False

        if scene == "XHS_NOTE_DETAIL":
            title_blocks = [b.text for b in blocks if 0.12 <= b.cy <= 0.45]
            note_title = " ".join(title_blocks[:2])[:80] or await self._resolve_default_note_title()
            comment_blocks = [
                b for b in blocks
                if 0.46 <= b.cy <= 0.80 and len(b.text) >= 2 and "说点什么" not in b.text
            ]
            if not comment_blocks:
                await driver.swipe_norm(0.50, 0.72, 0.50, 0.36, duration_ms=340)
                return False

            user_name = comment_blocks[0].text[:32]
            if _is_bot_or_self(user_name, device):
                back_btn = find_block(blocks, ("返回", "<"))
                await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                return False
            comment_text = " ".join(b.text for b in comment_blocks[1:3]) or comment_blocks[0].text
            if device.reply_depth == "top_only" and any("作者" in b.text or "已回复" in b.text for b in comment_blocks):
                back_btn = find_block(blocks, ("返回", "<"))
                await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                return False

            async with get_session() as db:
                decision = await decide_reply(
                    db,
                    device=device,
                    channel="comment",
                    note_title=note_title,
                    user_name=user_name,
                    comment_text=comment_text,
                    screenshot_bytes=shot,
                )
                await db.commit()

            if decision.action == "send":
                liked_ok = False
                if decision.like_comment:
                    like_btn = find_block(blocks, ("赞", "♡"))
                    if like_btn and like_btn.cy > 0.42:
                        await driver.tap_norm(like_btn.cx, like_btn.cy)
                        liked_ok = True
                        await asyncio.sleep(0.4)
                comment_reply_xy = find_note_comment_reply_xy(blocks, user_name, comment_text)
                if comment_reply_xy is not None:
                    await driver.tap_norm(comment_reply_xy[0], comment_reply_xy[1])
                    expected_target = user_name
                else:
                    input_bar = find_block(
                        [b for b in blocks if b.cy >= 0.75],
                        ("说点什么", "让大家听到你的声音", "爱评论的人"),
                    )
                    if not input_bar:
                        back_btn = find_block(blocks, ("返回", "<", "〈"))
                        await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                        return False
                    await driver.tap_norm(input_bar.cx, input_bar.cy)
                    expected_target = ""
                await asyncio.sleep(0.7)
                sent_ok, fail_msg, fail_shot = await self._submit_reply_text(
                    driver, decision.reply_text, input_cy_hint=0.58, expected_user=expected_target
                )
                await self._record_log(
                    channel="comment",
                    note_title=note_title,
                    user_name=user_name,
                    comment_text=comment_text,
                    intent_type=decision.intent_type,
                    reply_text=decision.reply_text,
                    match_source=decision.match_source,
                    status="sent" if sent_ok else "failed",
                    fail_reason=fail_msg,
                    like_sent=liked_ok,
                    screenshot_bytes=fail_shot,
                )
                await asyncio.sleep(0.8)
                back_btn = find_block(blocks, ("返回", "<"))
                await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                return sent_ok

            await self._record_log(
                channel="comment",
                note_title=note_title,
                user_name=user_name,
                comment_text=comment_text,
                intent_type=decision.intent_type,
                reply_text=decision.reply_text,
                match_source=decision.match_source,
                status="needs_human" if decision.action == "needs_human" else "skipped",
                screenshot_bytes=shot,
            )
            if decision.action == "needs_human":
                await send_alert_async(
                    setting.webhook_enabled,
                    setting.webhook_url,
                    f"高意向/待人工评论 [{device.alias}]",
                    f"{user_name}：{comment_text}",
                )
            back_btn = find_block(blocks, ("返回", "<"))
            await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
            return False

        if scene == "XHS_DM_CHAT":
            msg_blocks = [b for b in blocks if 0.14 <= b.cy <= 0.80 and b.cx < 0.65]
            if not msg_blocks:
                await driver.tap_norm(0.08, 0.07)
                return False
            latest_text = msg_blocks[-1].text
            sender = (blocks[1].text if len(blocks) > 1 else "私信粉丝")[:32]
            async with get_session() as db:
                decision = await decide_reply(
                    db,
                    device=device,
                    channel="dm",
                    note_title="私信会话",
                    user_name=sender,
                    comment_text=latest_text,
                    screenshot_bytes=shot,
                )
                await db.commit()

            if decision.action == "send":
                input_bar = find_block(blocks, ("发消息",))
                await driver.tap_norm(input_bar.cx if input_bar else 0.35, input_bar.cy if input_bar else 0.94)
                await asyncio.sleep(0.6)
                sent_ok, fail_msg, fail_shot = await self._submit_reply_text(
                    driver, decision.reply_text, input_cy_hint=0.60
                )
                await self._record_log(
                    channel="dm",
                    note_title="私信会话",
                    user_name=sender,
                    comment_text=latest_text,
                    intent_type=decision.intent_type,
                    reply_text=decision.reply_text,
                    match_source=decision.match_source,
                    status="sent" if sent_ok else "failed",
                    fail_reason=fail_msg,
                    screenshot_bytes=fail_shot,
                )
                await asyncio.sleep(1.0)
                await driver.tap_norm(0.08, 0.07)
                return sent_ok

            await driver.tap_norm(0.08, 0.07)
            return False

        # Autonomous navigation from any other screen (首页发现 / 个人主页 / 搜索 / 子页面 / 桌面) toward 收到的评论和@
        await self._navigate_toward_inbox(driver, scene, blocks, for_sync=False)
        return False

    async def _set_runtime_replying(self, user_name: str) -> None:
        rt = self.manager.get_runtime(self.udid)
        if rt:
            rt.current_action = f"正在回复粉丝 [{user_name}]"
        await self.manager.broadcast(
            "device_status", {"udid": self.udid, "current_action": f"正在回复粉丝 [{user_name}]"}
        )

    async def sync_visible_comments(self, *, auto_navigate: bool = True) -> dict[str, Any]:
        """Autonomously navigate to Received Comments if needed and sync visible fan comments into DB."""
        rt = self.manager.get_runtime(self.udid)
        if not rt or not rt.wda_ready:
            raise ValueError("设备离线或 WDA 未就绪")

        was_running = self.is_running
        if was_running:
            await self.stop(status="online", action_label="正在优先抓取同步最新评论...")

        try:
            async with get_session() as db:
                dev = await db.get(Device, self.udid)
            if not dev:
                dev = Device(udid=self.udid, alias="设备")

            is_virtual = isinstance(rt.driver, VirtualDeviceSession)
            steps_navigated = 0
            shot = b""
            perc = None

            for _ in range(5):
                shot = await rt.driver.screenshot_bytes()
                xml = ""
                try:
                    xml = await rt.driver.source_xml()
                except Exception:
                    pass
                perc = await analyze_screen(shot, xml)
                rt.current_scene = SCENE_LABELS.get(perc.scene, perc.scene)
                if perc.is_risk_blocked:
                    raise ValueError(perc.risk_reason)
                if perc.scene in ("XHS_COMMENT_NOTIFICATIONS", "XHS_NOTE_DETAIL") or not auto_navigate:
                    break
                moved = await self._navigate_toward_inbox(
                    rt.driver, perc.scene, perc.blocks, for_sync=True, source_xml=xml
                )
                if not moved:
                    break
                steps_navigated += 1
                await asyncio.sleep(0.2 if is_virtual else 1.3)

            assert perc is not None
            scene_label = SCENE_LABELS.get(perc.scene, perc.scene)

            if perc.scene == "XHS_COMMENT_NOTIFICATIONS":
                if is_virtual:
                    vdev: VirtualDeviceSession = rt.driver  # type: ignore[assignment]
                    note_title = vdev.note_title
                    cards = [
                        ParsedCommentCard(
                            user_name=c.user,
                            comment_text=c.text,
                            anchor_cy=0.5,
                            card_cx=0.5,
                            card_cy=0.5,
                            reply_btn=None,
                            like_btn=None,
                        )
                        for c in vdev.comments
                        if not c.replied_by_me
                    ]
                else:
                    cards = parse_comment_notifications(perc.blocks)
                    note_title = (
                        await self._resolve_title_for_card(rt.driver, cards[0], shot, allow_peek=False)
                        if cards
                        else await self._resolve_default_note_title()
                    )
                added = await self.sync_cards_pending(dev, note_title, cards)
                valid_cnt = sum(1 for c in cards if not _is_bot_or_self(c.user_name, dev))
                summary = f"自动定位 [{scene_label}] · 扫到 {len(cards)} 条（有效粉丝 {valid_cnt} 条），新增 {added} 条待回"
                await self._set_device_status(
                    "online",
                    summary,
                    stage="scanning",
                    scene_id=perc.scene,
                    summary=summary,
                )
                return {
                    "scene": perc.scene,
                    "scene_label": scene_label,
                    "navigated_steps": steps_navigated,
                    "note_title": note_title,
                    "captured": valid_cnt,
                    "new_count": added,
                }

            if perc.scene == "XHS_NOTE_DETAIL":
                if isinstance(rt.driver, VirtualDeviceSession):
                    note_title = rt.driver.note_title
                    cards = [
                        ParsedCommentCard(
                            user_name=c.user,
                            comment_text=c.text,
                            anchor_cy=0.5,
                            card_cx=0.5,
                            card_cy=0.5,
                            reply_btn=None,
                            like_btn=None,
                        )
                        for c in rt.driver.comments
                        if not c.replied_by_me
                    ]
                else:
                    title_blocks = [b.text for b in perc.blocks if 0.12 <= b.cy <= 0.45]
                    note_title = " ".join(title_blocks[:2])[:80] or await self._resolve_default_note_title()
                    comment_blocks = [
                        b for b in perc.blocks if 0.46 <= b.cy <= 0.80 and len(b.text) >= 2 and "说点什么" not in b.text
                    ]
                    cards = []
                    if comment_blocks:
                        uname = comment_blocks[0].text[:32]
                        ctext = " ".join(b.text for b in comment_blocks[1:3]) or comment_blocks[0].text
                        cards.append(
                            ParsedCommentCard(
                                user_name=uname,
                                comment_text=ctext,
                                anchor_cy=comment_blocks[0].cy,
                                card_cx=0.5,
                                card_cy=comment_blocks[0].cy,
                                reply_btn=None,
                                like_btn=None,
                            )
                        )
                added = await self.sync_cards_pending(dev, note_title, cards)
                summary = f"在 [{scene_label}] 扫到 {len(cards)} 条，新增 {added} 条待回"
                await self._set_device_status(
                    "online",
                    summary,
                    stage="scanning",
                    scene_id=perc.scene,
                    summary=summary,
                )
                return {
                    "scene": perc.scene,
                    "scene_label": scene_label,
                    "navigated_steps": steps_navigated,
                    "note_title": note_title,
                    "captured": len(cards),
                    "new_count": added,
                }

            return {
                "scene": perc.scene,
                "scene_label": scene_label,
                "navigated_steps": steps_navigated,
                "note_title": "",
                "captured": 0,
                "new_count": 0,
            }
        finally:
            if was_running:
                await self.start()

    async def send_manual_reply_on_phone(self, record: RepliedRecord, reply_text: str) -> tuple[bool, str]:
        """Attempt to send a manual reply for a saved comment directly on the connected device."""
        rt = self.manager.get_runtime(self.udid)
        if not rt or not rt.wda_ready:
            return False, "设备离线或 WDA 未就绪"
        was_running = self.is_running
        if was_running:
            await self.stop(status="online", action_label=f"人工回复粉丝 [{record.user_name}]")
        try:
            if isinstance(rt.driver, VirtualDeviceSession):
                await rt.driver.input_text(reply_text, submit=True)
                return True, "演示机已确认发送手动回复"

            # 1. Inspect the CURRENT screen first before navigating away
            _, xml, perc = await self._capture_screen_and_xml(rt.driver)
            if perc.is_risk_blocked:
                return False, perc.risk_reason

            # 1A. Already inside an open reply dialog on the current screen
            xml_ui = parse_xml_reply_ui(xml)
            dialog_open = xml_ui.get("keyboard_top") is not None or _find_send_button_xy(perc.blocks, xml) is not None
            if dialog_open:
                open_target = _extract_open_reply_target(perc.blocks, xml)
                target_matches = bool(open_target and users_match(open_target, record.user_name))
                if not target_matches and not open_target:
                    # Fallback context verification when '@name' placeholder isn't visible
                    rec_c = _compact_match(record.comment_text)[:8]
                    top_text = _compact_match(" ".join(b.text for b in perc.blocks if b.cy < 0.55))
                    if users_match(top_text, record.user_name) and rec_c and rec_c in top_text:
                        target_matches = True
                if target_matches:
                    ok, fail_msg, _ = await self._submit_reply_text(
                        rt.driver, reply_text, input_cy_hint=0.55, expected_user=record.user_name
                    )
                    if not ok:
                        return False, fail_msg
                    return True, "已在当前回复框确认发出回复"

                # Do not discard someone else's non-empty draft; fail clearly instead of blind navigation
                open_box = xml_ui.get("input_box")
                if open_box and (open_box[2] or "").strip():
                    who = f"@{open_target}" if open_target else "其他输入框"
                    return False, f"当前手机正打开 [{who}] 且已有未发送内容，已中止以免误发"
                # Empty unrelated keyboard overlay -> dismiss safely and continue checking current screen / inbox
                await rt.driver.tap_norm(0.50, 0.24)
                await asyncio.sleep(0.6)
                _, xml, perc = await self._capture_screen_and_xml(rt.driver)
                if perc.is_risk_blocked:
                    return False, perc.risk_reason

            # 1B. Already on note detail / comment sheet showing this fan's comment & inline '回复' button
            if perc.scene == "XHS_NOTE_DETAIL":
                note_reply_xy = find_note_comment_reply_xy(perc.blocks, record.user_name, record.comment_text)
                if note_reply_xy is not None:
                    await rt.driver.tap_norm(note_reply_xy[0], note_reply_xy[1])
                    await asyncio.sleep(0.9)
                    ok, fail_msg, _ = await self._submit_reply_text(
                        rt.driver, reply_text, input_cy_hint=0.55, expected_user=record.user_name
                    )
                    if not ok:
                        return False, fail_msg
                    return True, "已在当前笔记评论区确认发出回复"

            # 2. If not already on matching comment screen, navigate toward 收到的评论和@ (or hit matching note comment along the way)
            for _ in range(7):
                if perc.scene == "XHS_COMMENT_NOTIFICATIONS":
                    break
                if perc.scene == "XHS_NOTE_DETAIL":
                    note_reply_xy = find_note_comment_reply_xy(perc.blocks, record.user_name, record.comment_text)
                    if note_reply_xy is not None:
                        await rt.driver.tap_norm(note_reply_xy[0], note_reply_xy[1])
                        await asyncio.sleep(0.9)
                        ok, fail_msg, _ = await self._submit_reply_text(
                            rt.driver, reply_text, input_cy_hint=0.55, expected_user=record.user_name
                        )
                        if not ok:
                            return False, fail_msg
                        return True, "已在当前笔记评论区确认发出回复"
                moved = await self._navigate_toward_inbox(
                    rt.driver, perc.scene, perc.blocks, for_sync=True, source_xml=xml
                )
                if not moved:
                    break
                await asyncio.sleep(1.1)
                _, xml, perc = await self._capture_screen_and_xml(rt.driver)
                if perc.is_risk_blocked:
                    return False, perc.risk_reason

            if perc.scene == "XHS_COMMENT_NOTIFICATIONS":
                target: ParsedCommentCard | None = None
                prev_sig: tuple[int, str, str] | None = None
                for scroll_idx in range(4):
                    if scroll_idx > 0:
                        await rt.driver.swipe_norm(0.50, 0.72, 0.50, 0.36, duration_ms=340)
                        await asyncio.sleep(0.9)
                        _, xml, perc = await self._capture_screen_and_xml(rt.driver)
                        if perc.is_risk_blocked:
                            return False, perc.risk_reason
                        if perc.scene != "XHS_COMMENT_NOTIFICATIONS":
                            break
                    cards = parse_comment_notifications(perc.blocks)
                    target = _match_notification_card(cards, record)
                    if target is not None:
                        break
                    sig = (len(cards), cards[0].user_name if cards else "", cards[-1].comment_text if cards else "")
                    if prev_sig is not None and sig == prev_sig:
                        break
                    prev_sig = sig

                if perc.scene != "XHS_COMMENT_NOTIFICATIONS" or target is None or target.reply_btn is None:
                    return False, f"已在「收到的评论和@」核对当前界面，未见到 [{record.user_name}] 该条评论的回复按钮，请切到该评论后再发送"

                await rt.driver.tap_norm(target.reply_btn.cx, target.reply_btn.cy)
                await asyncio.sleep(0.9)
                ok, fail_msg, _ = await self._submit_reply_text(
                    rt.driver, reply_text, input_cy_hint=0.55, expected_user=record.user_name
                )
                if not ok:
                    return False, fail_msg

                # Tapping '回复' pushes into the note's comment drawer; step back to '收到的评论和@' cleanly when safe
                try:
                    _, post_xml, post_perc = await self._capture_screen_and_xml(rt.driver)
                    if post_perc.scene == "XHS_NOTE_DETAIL":
                        post_back = parse_xml_reply_ui(post_xml).get("back_btn")
                        if post_back:
                            await rt.driver.tap_norm(post_back[0], post_back[1])
                        else:
                            ocr_back = find_block(
                                [b for b in post_perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈")
                            )
                            if ocr_back:
                                await rt.driver.tap_norm(ocr_back.cx, ocr_back.cy)
                except Exception:
                    pass
                return True, "已在手机「收到的评论和@」确认发出回复"

            return False, f"当前手机在 [{SCENE_LABELS.get(perc.scene, perc.scene)}]，未找到目标评论所在的回复界面，已中止发送"
        except Exception as exc:
            return False, f"手机操作异常：{format_exc_reason(exc)}"
        finally:
            if was_running:
                await self.start()

    async def run_fragmented_inbox_pass(self, *, max_steps: int = 5, max_replies: int = 2) -> dict[str, Any]:
        """
        Execute one bounded human-like inbox check during a daytime wake-up session
        instead of pinning Xiaohongshu open on the notification screen all day.
        """
        rt = self.manager.get_runtime(self.udid)
        if not rt or not rt.wda_ready:
            return {"checked": 0, "replied": 0, "risk_blocked": False}

        async with get_session() as db:
            device = await db.get(Device, self.udid)
            setting = await db.get(AppSetting, 1)
        if not device or not setting:
            return {"checked": 0, "replied": 0, "risk_blocked": False}

        within_quota, _ = await self._check_rate_limits(setting)
        if not within_quota:
            return {"checked": 0, "replied": 0, "risk_blocked": False}

        is_virtual = isinstance(rt.driver, VirtualDeviceSession)
        checked = 0
        replied = 0
        for _ in range(max_steps):
            shot = await rt.driver.screenshot_bytes()
            xml = ""
            try:
                xml = await rt.driver.source_xml()
            except Exception:
                pass
            perc = await analyze_screen(shot, xml)
            rt.current_scene = SCENE_LABELS.get(perc.scene, perc.scene)
            if perc.is_risk_blocked:
                await self._set_device_status(
                    "paused_captcha",
                    f"碎片巡检风控熔断：{perc.risk_reason}",
                    error=perc.risk_reason,
                    stage="paused_captcha",
                    scene_id=perc.scene,
                )
                return {"checked": checked, "replied": replied, "risk_blocked": True}

            checked += 1
            if perc.scene not in ("XHS_MESSAGES_LIST", "XHS_COMMENT_NOTIFICATIONS", "XHS_NOTE_DETAIL", "XHS_DM_CHAT"):
                await self._navigate_toward_inbox(rt.driver, perc.scene, perc.blocks, for_sync=False)
                await asyncio.sleep(0.15 if is_virtual else random.uniform(1.0, 1.8))
                continue

            if is_virtual:
                acted = await self._step_virtual_device(rt.driver, device, setting, perc.scene, shot)
            else:
                acted = await self._step_real_device(rt.driver, device, setting, perc.scene, perc.blocks, shot)

            if acted:
                replied += 1
                if replied >= max_replies:
                    break
                await asyncio.sleep(0.2 if is_virtual else random.uniform(2.5, 5.5))
            else:
                # Reached idle inbox with nothing actionable left -> return cleanly
                if perc.scene in ("XHS_COMMENT_NOTIFICATIONS", "XHS_MESSAGES_LIST") and checked >= 2:
                    break
                await asyncio.sleep(0.15 if is_virtual else random.uniform(0.9, 1.6))

        await self._set_device_status("online", f"碎片互动巡检完成（本轮回复 {replied} 条）", stage="idle")
        return {"checked": checked, "replied": replied, "risk_blocked": False}


class WorkerRegistry:
    def __init__(self, manager: DeviceManager) -> None:
        self.manager = manager
        self.workers: dict[str, DeviceWorker] = {}

    def get_or_create(self, udid: str) -> DeviceWorker:
        if udid not in self.workers:
            self.workers[udid] = DeviceWorker(udid, self.manager)
        return self.workers[udid]

    async def start_device(self, udid: str) -> None:
        w = self.get_or_create(udid)
        await w.start()

    async def stop_device(self, udid: str, status: str = "online", action_label: str = "已暂停") -> None:
        w = self.workers.get(udid)
        if w:
            await w.stop(status=status, action_label=action_label)

    async def stop_all(self) -> None:
        for w in list(self.workers.values()):
            await w.stop()
