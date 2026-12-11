from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import random
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from PIL import Image
from sqlalchemy import func, select

from backend.automation.daily_rhythm import exit_xhs_to_home_safe, is_in_time_window
from backend.automation.ocr_perception import (
    OCRBlock,
    ParsedCommentCard,
    SCENE_LABELS,
    ScreenPerception,
    analyze_screen,
    compact_match_text,
    extract_note_detail_title,
    extract_profile_account_name,
    extract_profile_note_cards,
    extract_profile_note_covers,
    extract_reply_target_placeholder,
    find_block,
    find_note_comment_author_reply,
    find_note_comment_reply_xy,
    find_xml_menu_button,
    is_other_creators_note,
    parse_comment_notifications,
    parse_note_detail_comments,
    parse_xml_reply_ui,
    parse_xml_search_ui,
    parse_xml_tab_bar,
    users_match,
)
from backend.automation.reply_engine import (
    canonical_comment_key,
    cleanup_dirty_comment_records,
    compute_comment_hash,
    compute_note_fingerprint,
    decide_reply,
    find_matching_comment_record,
    is_placeholder_note_title,
    records_refer_same_comment,
    reply_matches_self_text,
)
from backend.automation.xml_normalizer import is_android_hierarchy_xml
from backend.config import SCREENSHOT_DIR
from backend.core.mobile_driver import driver_xhs_app_id, is_android_driver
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


async def _human_scroll_up(
    driver: Any,
    *,
    y1_range: tuple[float, float] = (0.74, 0.82),
    y2_range: tuple[float, float] = (0.26, 0.36),
) -> None:
    """Perform a humanized vertical upward scroll with randomized start/end points and millisecond duration."""
    fx = random.uniform(0.42, 0.58)
    tx = max(0.35, min(0.65, fx + random.uniform(-0.05, 0.05)))
    fy = random.uniform(*y1_range)
    ty = random.uniform(*y2_range)
    await driver.swipe_norm(fx, fy, tx, ty, duration_ms=random.randint(340, 520))


def _is_bot_or_self(user_name: str, device: Device, extra_self_names: set[str] | None = None) -> bool:
    clean = user_name.replace(" ", "").strip().lower()
    if not clean:
        return True
    if clean.startswith("点点ai") or clean in {"点点", "作者", "系统", "官方小助手"}:
        return True
    acct = (device.xhs_account or "").replace(" ", "").strip().lower()
    if acct and clean == acct:
        return True
    if extra_self_names:
        for nick in extra_self_names:
            n_clean = (nick or "").replace(" ", "").strip().lower()
            if n_clean and (clean == n_clean or users_match(user_name, nick)):
                return True
    return False


def _compact_match(text: str) -> str:
    """Normalize usernames and comment snippets by stripping whitespace and emoji/OCR symbol noise."""
    return compact_match_text(text)


def _extract_open_reply_target(blocks: list[OCRBlock], source_xml: str = "") -> str:
    """Extract the target recipient shown inside Xiaohongshu's open reply bar when present."""
    xml_target = (parse_xml_reply_ui(source_xml).get("reply_target") or "").strip()
    if xml_target:
        return xml_target
    for b in blocks:
        if 0.30 <= b.cy <= 0.72:
            target = extract_reply_target_placeholder(b.text)
            if target:
                return target
    return ""


def _match_comment_target(
    cards: list[ParsedCommentCard],
    user_name: str,
    comment_text: str,
    reply_text: str = "",
) -> ParsedCommentCard | None:
    """Find the notification card matching a target fan comment, resilient to OCR emoji/AI-badge drift."""
    rec_user = _compact_match(user_name)
    rec_comment = canonical_comment_key(comment_text)
    if not rec_comment:
        return None

    prefix = rec_comment[:8]
    # Pass 1: strict user match + prefix comment match (prevents colliding with quoted reply notifications)
    for card in cards:
        if card.reply_btn is None:
            continue
        card_user = _compact_match(card.user_name)
        card_comment = canonical_comment_key(card.comment_text)
        if not card_comment:
            continue
        user_ok = users_match(card.user_name, user_name) or (
            card_user == rec_user or (bool(rec_user) and (rec_user in card_user or card_user in rec_user))
        )
        comment_ok = card_comment.startswith(prefix) or rec_comment.startswith(card_comment[:8])
        if user_ok and comment_ok:
            return card

    # Pass 2: canonical / substring fallback (handles XML vs legacy quoted OCR records)
    for card in cards:
        if card.reply_btn is None:
            continue
        if records_refer_same_comment(user_name, comment_text, card.user_name, card.comment_text, reply_text):
            return card
        if len(rec_comment) >= 8:
            card_comment = canonical_comment_key(card.comment_text)
            if users_match(card.user_name, user_name) and (prefix in card_comment or card_comment[:8] in rec_comment):
                return card
    return None


def _match_notification_card(cards: list[ParsedCommentCard], record: RepliedRecord) -> ParsedCommentCard | None:
    """Find the notification card matching a saved DB record, resilient to OCR emoji/AI-badge drift."""
    return _match_comment_target(cards, record.user_name, record.comment_text, record.reply_text)


def _find_send_button(blocks: list[OCRBlock], source_xml: str = "") -> OCRBlock | None:
    """Locate Xiaohongshu's send pill strictly above the open keyboard (excluding the iOS keyboard Return key)."""
    xml_ui = parse_xml_reply_ui(source_xml)
    kbd_top = xml_ui.get("keyboard_top")
    is_and = bool(source_xml and (is_android_hierarchy_xml(source_xml) or "com.xingin.xhs" in source_xml))
    max_cy = float(kbd_top) if kbd_top is not None else (0.97 if is_and else 0.78)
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


def _text_matches_reply_probe(expected: str, actual: str) -> bool:
    """Confirm actual typed/pasted text meaningfully overlaps the intended reply string (never matching unrelated text)."""
    val = (actual or "").strip()
    if not val:
        return False
    probe = _compact_match(expected)
    norm_val = _compact_match(val)
    if not probe or not norm_val:
        raw_exp = re.sub(r"\s+", "", expected or "")
        raw_val = re.sub(r"\s+", "", val)
        return bool(raw_exp and (raw_exp in raw_val or raw_val in raw_exp))
    if len(probe) < 2:
        return probe in norm_val
    if len(probe) < 4:
        return len(norm_val) >= 2 and (probe in norm_val or norm_val in probe)
    return (
        probe[:4] in norm_val
        or probe[-4:] in norm_val
        or (len(probe) >= 6 and probe[2:6] in norm_val)
        or (len(norm_val) >= 4 and norm_val[:4] in probe)
    )


def _reply_text_entered(reply_text: str, blocks: list[OCRBlock], source_xml: str = "") -> bool:
    """Verify the intended reply text (or prefix) is actually present inside an open reply input field."""
    probe = _compact_match(reply_text)
    xml_ui = parse_xml_reply_ui(source_xml)
    input_box = xml_ui.get("input_box")
    kbd_top = xml_ui.get("keyboard_top")
    send_btn = xml_ui.get("send_btn")
    if input_box is None and kbd_top is None and send_btn is None:
        return False

    is_and = bool(source_xml and (is_android_hierarchy_xml(source_xml) or "com.xingin.xhs" in source_xml))
    max_cy = float(kbd_top) if kbd_top is not None else (0.97 if is_and else 0.78)
    if input_box is not None and input_box[1] >= 0.25:
        val = (input_box[2] or "").strip()
        if val:
            return _text_matches_reply_probe(reply_text, val)
        # Do not treat other unexposed overlays without keyboard/send button as having entered text
        if kbd_top is None and send_btn is None:
            return False

    # Fall back to OCR only in the open modal band when the active TextView value attribute is unexposed
    min_cy = max(0.36, input_box[1] - 0.09) if input_box is not None else 0.38
    strip_text = _compact_match("".join(b.text for b in blocks if min_cy <= b.cy < max_cy))
    if len(probe) < 2:
        raw_exp = re.sub(r"\s+", "", reply_text or "")
        strip_raw = re.sub(r"\s+", "", "".join(b.text for b in blocks if min_cy <= b.cy < max_cy))
        return bool(raw_exp and raw_exp in strip_raw)
    return probe[:3] in strip_text or (len(probe) >= 6 and probe[2:6] in strip_text)


NOTE_COVER_DIR = SCREENSHOT_DIR.parent / "note_covers"


def _cover_norm_vec(im: Image.Image) -> list[float]:
    resized = im.convert("RGB").resize((24, 24), Image.Resampling.BILINEAR)
    pixels = resized.get_flattened_data() if hasattr(resized, "get_flattened_data") else resized.getdata()
    arr = [float(v) for p in pixels for v in p]
    mean = sum(arr) / max(len(arr), 1)
    centered = [x - mean for x in arr]
    norm = math.sqrt(sum(x * x for x in centered))
    return [x / norm for x in centered] if norm > 1e-6 else centered


def _crop_card_thumbnail(image_bytes: bytes, card: ParsedCommentCard) -> Image.Image | None:
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            w, h = img.size
            if w < 10 or h < 10:
                return None
            if card.thumb_box is not None:
                nx, ny, nw, nh = card.thumb_box
                box = (
                    max(0, int(w * nx)),
                    max(0, int(h * ny)),
                    min(w, int(w * (nx + nw))),
                    min(h, int(h * (ny + nh))),
                )
            else:
                box = (
                    max(0, int(w * 0.855)),
                    max(0, int(h * (card.anchor_cy - 0.042))),
                    min(w, int(w * 0.968)),
                    min(h, int(h * (card.anchor_cy + 0.015))),
                )
            if box[2] <= box[0] or box[3] <= box[1]:
                return None
            return img.crop(box).convert("RGB")
    except Exception:
        return None


def _thumb_sig(image_bytes: bytes, anchor_cy: float, thumb_box: tuple[float, float, float, float] | None = None) -> str:
    """Compute compact perceptual fingerprint of the note thumbnail on the right of a notification card."""
    dummy = ParsedCommentCard(
        user_name="",
        comment_text="",
        anchor_cy=anchor_cy,
        card_cx=0.5,
        card_cy=anchor_cy,
        reply_btn=None,
        like_btn=None,
        thumb_box=thumb_box,
    )
    crop = _crop_card_thumbnail(image_bytes, dummy)
    if crop is None:
        return ""
    try:
        tiny = crop.convert("L").resize((8, 8))
        quantized = bytes(b // 32 for b in tiny.tobytes())
        return hashlib.md5(quantized).hexdigest()[:12]
    except Exception:
        return ""


def _image_vec_variants(path_or_bytes: Path | bytes) -> list[list[float]]:
    try:
        src = Image.open(path_or_bytes) if isinstance(path_or_bytes, Path) else Image.open(io.BytesIO(path_or_bytes))
        with src as raw_im:
            im = raw_im.convert("RGB")
            w, h = im.size
            m = min(w, h)
            sq_center = im.crop(((w - m) // 2, (h - m) // 2, (w + m) // 2, (h + m) // 2))
            sq_top = im.crop((0, 0, m, m))
            return [_cover_norm_vec(im), _cover_norm_vec(sq_center), _cover_norm_vec(sq_top)]
    except Exception:
        return []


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
            dev_rows = (
                await db.execute(
                    select(RepliedRecord)
                    .where(
                        RepliedRecord.device_udid == self.udid,
                        RepliedRecord.channel == channel,
                    )
                    .order_by(RepliedRecord.id.desc())
                    .limit(500)
                )
            ).scalars().all()
            existing = find_matching_comment_record(
                list(dev_rows), note_title, user_name, comment_text, skip_pending=False
            )
            if existing:
                if is_placeholder_note_title(existing.note_title) and not is_placeholder_note_title(note_title):
                    existing.note_title = note_title
                    existing.note_fingerprint = note_fp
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
                    acted = await self._step_real_device(
                        rt.driver, device, setting, perception.scene, perception.blocks, shot, source_xml=xml
                    )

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
                    .where(
                        PublishTask.device_udid == self.udid,
                        PublishTask.target_platform == "xiaohongshu",
                        PublishTask.status == "completed",
                        PublishTask.mode != "draft",
                    )
                    .order_by(PublishTask.completed_at.desc(), PublishTask.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if latest_pub and latest_pub.title.strip():
                return latest_pub.title.strip()
        return "小红书笔记互动"

    def _safe_udid_key(self) -> str:
        return re.sub(r"[^0-9a-zA-Z_-]+", "", self.udid) or "default"

    def _profile_index_path(self) -> Path:
        return NOTE_COVER_DIR / f"index_{self._safe_udid_key()}.json"

    def _self_nickname_path(self) -> Path:
        return NOTE_COVER_DIR / f"nickname_{self._safe_udid_key()}.txt"

    def _get_self_nicknames(self) -> set[str]:
        names: set[str] = set()
        nick_path = self._self_nickname_path()
        if nick_path.exists():
            try:
                val = nick_path.read_text(encoding="utf-8").strip()
                if val:
                    names.add(val)
            except Exception:
                pass
        return names

    def harvest_profile_covers(self, shot: bytes, source_xml: str, *, nickname: str = "") -> int:
        """Persist visible published note titles & cover thumbnails from XHS_PROFILE for zero-tap matching."""
        if nickname and nickname.strip():
            try:
                NOTE_COVER_DIR.mkdir(parents=True, exist_ok=True)
                self._self_nickname_path().write_text(nickname.strip()[:32], encoding="utf-8")
            except Exception:
                pass
        items = extract_profile_note_covers(shot, source_xml)
        if not items:
            return 0
        NOTE_COVER_DIR.mkdir(parents=True, exist_ok=True)
        idx_path = self._profile_index_path()
        try:
            mapping: dict[str, str] = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.exists() else {}
        except Exception:
            mapping = {}
        saved = 0
        udid_key = self._safe_udid_key()
        for title, jpg_bytes in items:
            fp = compute_note_fingerprint(title)
            fname = f"{udid_key}_{fp}.jpg"
            (NOTE_COVER_DIR / fname).write_bytes(jpg_bytes)
            mapping[title] = fname
            saved += 1
        idx_path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")
        return saved

    async def _match_card_cover_title(self, card: ParsedCommentCard, shot: bytes) -> str:
        """Match notification thumbnail crop against harvested profile covers & completed PublishTask media."""
        crop = _crop_card_thumbnail(shot, card)
        if crop is None:
            return ""
        cv = _cover_norm_vec(crop)

        # Build candidates: (title, min_score_threshold, vector_list)
        candidates: list[tuple[str, float, list[list[float]]]] = []
        seen_titles: set[str] = set()

        idx_path = self._profile_index_path()
        if idx_path.exists():
            try:
                mapping: dict[str, str] = json.loads(idx_path.read_text(encoding="utf-8"))
                for title, fname in mapping.items():
                    fpath = NOTE_COVER_DIR / fname
                    if title and fpath.exists():
                        vecs = _image_vec_variants(fpath)
                        if vecs:
                            candidates.append((title, 0.78, vecs))
                            seen_titles.add(title)
            except Exception:
                pass

        async with get_session() as db:
            tasks = (
                await db.execute(
                    select(PublishTask)
                    .where(
                        PublishTask.target_platform == "xiaohongshu",
                        PublishTask.status == "completed",
                    )
                    .order_by(PublishTask.completed_at.desc(), PublishTask.id.desc())
                    .limit(30)
                )
            ).scalars().all()
        for task in tasks:
            title = (task.title or "").strip()
            if not title or title in seen_titles:
                continue
            try:
                paths = [Path(p) for p in json.loads(task.media_paths_json or "[]") if p]
            except Exception:
                paths = []
            vecs: list[list[float]] = []
            for p in paths[:4]:
                if p.exists():
                    vecs.extend(_image_vec_variants(p))
            if vecs:
                # Draft tasks may later be manually published (e.g. 粉色大衣 0.93), but reject weak 0.66 false hits (烟蓝马甲 draft)
                min_score = 0.84 if task.mode == "draft" else 0.78
                candidates.append((title, min_score, vecs))
                seen_titles.add(title)

        if not candidates:
            return ""

        scored: list[tuple[float, float, str]] = []
        for title, min_score, vecs in candidates:
            best = max((sum(a * b for a, b in zip(cv, v)) for v in vecs), default=0.0)
            scored.append((best, min_score, title))
        scored.sort(key=lambda item: item[0], reverse=True)

        top_score, top_req, top_title = scored[0]
        second_score = scored[1][0] if len(scored) > 1 else 0.0
        if top_score >= top_req and (len(scored) == 1 or (top_score - second_score) >= 0.12 or top_score >= 0.88):
            return top_title
        return ""

    async def _lookup_existing_note_title(self, card: ParsedCommentCard) -> str:
        """If this fan comment was already synced under a real note title earlier, reuse it."""
        harvested_titles: set[str] = set()
        idx_path = self._profile_index_path()
        if idx_path.exists():
            try:
                harvested_titles = {k.strip() for k in json.loads(idx_path.read_text(encoding="utf-8")).keys() if k.strip()}
            except Exception:
                pass
        async with get_session() as db:
            rows = (
                await db.execute(
                    select(RepliedRecord)
                    .where(RepliedRecord.device_udid == self.udid, RepliedRecord.channel == "comment")
                    .order_by(RepliedRecord.id.desc())
                    .limit(300)
                )
            ).scalars().all()
            draft_titles = {
                (t or "").strip()
                for t in (
                    await db.execute(
                        select(PublishTask.title).where(
                            PublishTask.device_udid == self.udid,
                            PublishTask.target_platform == "xiaohongshu",
                            PublishTask.mode == "draft",
                        )
                    )
                ).scalars().all()
            }
            pub_titles = {
                (t or "").strip()
                for t in (
                    await db.execute(
                        select(PublishTask.title).where(
                            PublishTask.device_udid == self.udid,
                            PublishTask.target_platform == "xiaohongshu",
                            PublishTask.mode != "draft",
                        )
                    )
                ).scalars().all()
            }
        # Only distrust draft titles that have never been confirmed published or replied to
        untrusted_drafts = draft_titles - pub_titles - harvested_titles
        for r in rows:
            nt = (r.note_title or "").strip()
            if is_placeholder_note_title(nt):
                continue
            if nt in untrusted_drafts and r.status != "sent":
                continue
            if records_refer_same_comment(r.user_name, r.comment_text, card.user_name, card.comment_text, r.reply_text):
                return nt
            if r.status == "sent" and users_match(r.user_name, card.user_name) and reply_matches_self_text(card.comment_text, r.reply_text):
                return nt
        return ""

    async def sync_cards_pending(
        self, device: Device, note_title: str, cards: list[ParsedCommentCard]
    ) -> int:
        """Persist newly seen unreplied fan comments while deduplicating OCR/title drift & self-replies."""
        note_fp = compute_note_fingerprint(note_title)
        self_names = self._get_self_nicknames()
        inserted = 0
        dirty = False
        now_ts = datetime.now(timezone.utc)
        async with get_session() as db:
            dev_rows = list(
                (
                    await db.execute(
                        select(RepliedRecord)
                        .where(
                            RepliedRecord.device_udid == self.udid,
                            RepliedRecord.channel == "comment",
                        )
                        .order_by(RepliedRecord.id.desc())
                        .limit(500)
                    )
                ).scalars().all()
            )
            for card in cards:
                if _is_bot_or_self(card.user_name, device, self_names):
                    continue
                c_hash = compute_comment_hash(card.user_name, card.comment_text)
                existing = find_matching_comment_record(
                    dev_rows, note_title, card.user_name, card.comment_text, skip_pending=False
                )
                if existing is None and any(
                    r.status == "sent" and reply_matches_self_text(card.comment_text, r.reply_text)
                    for r in dev_rows
                ):
                    # Self-reply text leaked as a notification card -> never re-queue as pending
                    continue

                if existing is not None:
                    if is_placeholder_note_title(existing.note_title) and not is_placeholder_note_title(note_title):
                        existing.note_title = note_title
                        existing.note_fingerprint = note_fp
                        dirty = True
                    if card.already_replied and existing.status in ("pending", "failed"):
                        existing.status = "sent"
                        existing.fail_reason = ""
                        existing.match_source = "manual_phone"
                        if not existing.reply_text:
                            existing.reply_text = card.replied_hint or "[手机端已人工回复]"
                        existing.replied_at = existing.replied_at or now_ts
                        dirty = True
                    continue

                if card.already_replied:
                    row = RepliedRecord(
                        device_udid=self.udid,
                        channel="comment",
                        note_fingerprint=note_fp,
                        note_title=note_title,
                        user_name=card.user_name,
                        comment_hash=c_hash,
                        comment_text=card.comment_text,
                        intent_type="MANUAL_REPLIED",
                        reply_text=card.replied_hint or "[手机端已人工回复]",
                        match_source="manual_phone",
                        status="sent",
                        replied_at=now_ts,
                    )
                    db.add(row)
                    dev_rows.append(row)
                    dirty = True
                    continue

                row = RepliedRecord(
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
                db.add(row)
                dev_rows.append(row)
                inserted += 1
            if inserted or dirty:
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

    def _find_menu_action_xy(
        self,
        source_xml: str,
        blocks: list[OCRBlock],
        labels: tuple[str, ...],
        *,
        cy_max: float = 0.85,
    ) -> tuple[float, float] | None:
        xml_hit = find_xml_menu_button(source_xml, labels, cy_max=cy_max)
        if xml_hit is not None:
            return xml_hit
        low_labels = [lbl.strip().lower() for lbl in labels if lbl.strip()]
        for b in blocks:
            if not (0.02 <= b.cy < cy_max):
                continue
            txt = b.text.strip().lower()
            if txt in low_labels or (len(txt) <= 8 and any(lbl in txt for lbl in low_labels)):
                return (b.cx, b.cy)
        return None

    async def _copy_text_via_xhs_search(self, driver: Any, text: str) -> bool:
        """Navigate within Xiaohongshu to Search Bar, type text, Select-All + Copy natively, and exit back."""
        shot, xml, perc = await self._capture_screen_and_xml(driver)
        if perc.is_risk_blocked:
            return False

        def _is_search_input_ready(sui: dict[str, Any], blks: list[OCRBlock]) -> bool:
            if sui.get("search_input") is None:
                return False
            ocr_cancel = find_block([b for b in blks if b.cy <= 0.18 and b.cx >= 0.72], ("取消",))
            if sui.get("cancel_btn") is not None or ocr_cancel is not None:
                return True
            ocr_search = find_block([b for b in blks if b.cy <= 0.18 and b.cx >= 0.72], ("搜索",))
            return sui.get("back_btn") is not None and (sui.get("search_btn") is not None or ocr_search is not None)

        search_ui = parse_xml_search_ui(xml)
        for _ in range(8):
            search_ui = parse_xml_search_ui(xml)
            if _is_search_input_ready(search_ui, perc.blocks):
                break

            if parse_xml_reply_ui(xml).get("keyboard_top") is not None:
                await driver.tap_norm(0.50, 0.24)
                await asyncio.sleep(0.50)
                shot, xml, perc = await self._capture_screen_and_xml(driver)
                if perc.is_risk_blocked:
                    return False
                continue

            xml_search_btn = find_xml_menu_button(xml, ("搜索",), cy_max=0.18)
            ocr_search_btn = find_block([b for b in perc.blocks if b.cy < 0.16], ("搜索", "大家都在搜"))
            nav_ref = find_block([b for b in perc.blocks if b.cy < 0.16], ("发现", "关注", "附近"))
            xml_tabs = parse_xml_tab_bar(xml)
            home_ocr = find_block([b for b in perc.blocks if b.cy > 0.86 and b.cx < 0.25], ("首页",))
            home_xy = xml_tabs.get("首页") or ((home_ocr.cx, home_ocr.cy) if home_ocr is not None else None)

            if perc.scene == "XHS_HOME_FEED" or nav_ref is not None:
                tx, ty = xml_search_btn or (
                    (ocr_search_btn.cx, ocr_search_btn.cy)
                    if ocr_search_btn is not None
                    else (0.925, nav_ref.cy if nav_ref is not None else 0.074)
                )
                await driver.tap_norm(tx, ty)
                await asyncio.sleep(0.75)
            elif home_xy is not None:
                await driver.tap_norm(home_xy[0], home_xy[1])
                await asyncio.sleep(0.75)
            else:
                xml_back = parse_xml_reply_ui(xml).get("back_btn")
                ocr_back = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
                if xml_back is not None:
                    await driver.tap_norm(xml_back[0], xml_back[1])
                elif ocr_back is not None:
                    await driver.tap_norm(ocr_back.cx, ocr_back.cy)
                else:
                    await driver.tap_norm(0.065, 0.078)
                await asyncio.sleep(0.75)

            shot, xml, perc = await self._capture_screen_and_xml(driver)
            if perc.is_risk_blocked:
                return False

        search_ui = parse_xml_search_ui(xml)
        search_box = search_ui.get("search_input")
        if not _is_search_input_ready(search_ui, perc.blocks) or search_box is None:
            return False

        async def _exit_search_cleanly(cur_xml: str, cur_blocks: list[OCRBlock]) -> None:
            for _ in range(2):
                cur_sui = parse_xml_search_ui(cur_xml)
                if cur_sui.get("search_input") is None:
                    return
                exit_xy = cur_sui.get("cancel_btn")
                if exit_xy is None:
                    c_blk = find_block([b for b in cur_blocks if b.cy <= 0.18 and b.cx >= 0.72], ("取消",))
                    exit_xy = (c_blk.cx, c_blk.cy) if c_blk is not None else cur_sui.get("back_btn")
                if exit_xy is None:
                    b_blk = find_block([b for b in cur_blocks if b.cy <= 0.16 and b.cx <= 0.22], ("返回", "<", "〈"))
                    exit_xy = (b_blk.cx, b_blk.cy) if b_blk is not None else (0.065, 0.078)
                await driver.tap_norm(exit_xy[0], exit_xy[1])
                await asyncio.sleep(0.60)
                _, cur_xml, cur_perc = await self._capture_screen_and_xml(driver)
                cur_blocks = cur_perc.blocks

        # Clear any pre-existing search text safely before typing reply_text
        if search_ui.get("clear_btn") is not None:
            cx_clr, cy_clr = search_ui["clear_btn"]
            await driver.tap_norm(cx_clr, cy_clr)
            await asyncio.sleep(0.35)
            shot, xml, perc = await self._capture_screen_and_xml(driver)
            if perc.is_risk_blocked:
                await _exit_search_cleanly(xml, perc.blocks)
                return False
            search_ui = parse_xml_search_ui(xml)
            search_box = search_ui.get("search_input") or search_box
        elif (search_box[2] or "").strip():
            for _ in range(3):
                await driver.tap_norm(search_box[0], search_box[1])
                await asyncio.sleep(0.40)
                shot, xml, perc = await self._capture_screen_and_xml(driver)
                if perc.is_risk_blocked:
                    await _exit_search_cleanly(xml, perc.blocks)
                    return False
                sel_all = self._find_menu_action_xy(xml, perc.blocks, ("全选", "Select All"), cy_max=0.40)
                if sel_all is not None:
                    await driver.tap_norm(sel_all[0], sel_all[1])
                    await asyncio.sleep(0.40)
                    shot, xml, perc = await self._capture_screen_and_xml(driver)
                    cut_xy = self._find_menu_action_xy(xml, perc.blocks, ("剪切", "Cut"), cy_max=0.40)
                    if cut_xy is not None:
                        await driver.tap_norm(cut_xy[0], cut_xy[1])
                        await asyncio.sleep(0.35)
                        shot, xml, perc = await self._capture_screen_and_xml(driver)
                        search_ui = parse_xml_search_ui(xml)
                        search_box = search_ui.get("search_input") or search_box
                    break

        if parse_xml_reply_ui(xml).get("keyboard_top") is None:
            await driver.tap_norm(search_box[0], search_box[1])
            await asyncio.sleep(0.35)

        await driver.input_text(text, submit=False, humanize=False)
        await asyncio.sleep(0.55)
        shot, xml, perc = await self._capture_screen_and_xml(driver)
        if perc.is_risk_blocked:
            await _exit_search_cleanly(xml, perc.blocks)
            return False

        search_ui = parse_xml_search_ui(xml)
        entered_box = search_ui.get("search_input")
        entered_val = (entered_box[2] if entered_box else "") or ""
        ocr_top_val = "".join(b.text for b in perc.blocks if b.cy <= 0.16 and b.cx < 0.78)
        if not (_text_matches_reply_probe(text, entered_val) or _text_matches_reply_probe(text, ocr_top_val)):
            await _exit_search_cleanly(xml, perc.blocks)
            return False

        sx, sy, _ = entered_box or search_box
        copied_ok = False
        for _attempt in range(3):
            await driver.tap_norm(sx, sy)
            await asyncio.sleep(0.45)
            shot, xml, perc = await self._capture_screen_and_xml(driver)
            if perc.is_risk_blocked:
                await _exit_search_cleanly(xml, perc.blocks)
                return False
            sel_all = self._find_menu_action_xy(xml, perc.blocks, ("全选", "Select All"), cy_max=0.40)
            copy_xy = self._find_menu_action_xy(xml, perc.blocks, ("拷贝", "复制", "Copy"), cy_max=0.40)
            if copy_xy is not None and sel_all is None:
                await driver.tap_norm(copy_xy[0], copy_xy[1])
                await asyncio.sleep(0.35)
                copied_ok = True
                break
            if sel_all is not None:
                await driver.tap_norm(sel_all[0], sel_all[1])
                await asyncio.sleep(0.45)
                shot, xml, perc = await self._capture_screen_and_xml(driver)
                if perc.is_risk_blocked:
                    await _exit_search_cleanly(xml, perc.blocks)
                    return False
                copy_xy = self._find_menu_action_xy(xml, perc.blocks, ("拷贝", "复制", "Copy"), cy_max=0.40)
                if copy_xy is not None:
                    await driver.tap_norm(copy_xy[0], copy_xy[1])
                    await asyncio.sleep(0.35)
                    copied_ok = True
                    break

        await _exit_search_cleanly(xml, perc.blocks)
        return copied_ok

    async def _paste_into_open_reply_box(
        self, driver: Any
    ) -> tuple[bool, bytes, str, ScreenPerception]:
        """Bring up the native iOS edit menu inside an open reply input box and tap '粘贴'."""
        shot = b""
        xml = ""
        perc: ScreenPerception | None = None
        input_box: tuple[float, float, str] | None = None
        modal_ready = False
        for _ in range(3):
            shot, xml, perc = await self._capture_screen_and_xml(driver)
            if perc.is_risk_blocked:
                return False, shot, xml, perc
            xml_ui = parse_xml_reply_ui(xml)
            input_box = xml_ui.get("input_box")
            if input_box is not None or xml_ui.get("keyboard_top") is not None or xml_ui.get("send_btn") is not None:
                modal_ready = True
                break
            await asyncio.sleep(0.45)
        if not modal_ready or perc is None:
            return False, shot, xml, perc or ScreenPerception(scene="OTHER", blocks=[], full_text="")

        ix = max(0.18, min(0.32, input_box[0] - 0.22)) if input_box is not None else 0.24
        iy = input_box[1] if input_box is not None else 0.48
        for _attempt in range(3):
            # Tap the same coordinate consistently: UIKit sets cursor on tap 1 and pops UIMenuController on tap 2
            await driver.tap_norm(ix, iy)
            await asyncio.sleep(0.45)
            shot, xml, perc = await self._capture_screen_and_xml(driver)
            if perc.is_risk_blocked:
                return False, shot, xml, perc
            kbd_top = parse_xml_reply_ui(xml).get("keyboard_top")
            max_cy = float(kbd_top) if kbd_top is not None else 0.78
            paste_xy = self._find_menu_action_xy(xml, perc.blocks, ("粘贴", "Paste"), cy_max=max_cy)
            if paste_xy is not None:
                await driver.tap_norm(paste_xy[0], paste_xy[1])
                await asyncio.sleep(0.55)
                shot, xml, perc = await self._capture_screen_and_xml(driver)
                return True, shot, xml, perc
        return False, shot, xml, perc

    async def _navigate_and_open_comment_reply(
        self,
        driver: Any,
        *,
        user_name: str,
        comment_text: str,
        reply_text_hint: str = "",
        prefer_note_detail: bool = True,
    ) -> tuple[bool, str, str]:
        """Navigate to the matching fan comment screen and tap its '回复' button."""
        _, xml, perc = await self._capture_screen_and_xml(driver)
        if perc.is_risk_blocked:
            return False, perc.scene, perc.risk_reason

        for _ in range(7):
            if perc.scene == "XHS_COMMENT_NOTIFICATIONS":
                break
            if prefer_note_detail and perc.scene == "XHS_NOTE_DETAIL":
                note_reply_xy = find_note_comment_reply_xy(perc.blocks, user_name, comment_text)
                if note_reply_xy is not None:
                    await driver.tap_norm(note_reply_xy[0], note_reply_xy[1])
                    await asyncio.sleep(0.9)
                    return True, "note_detail", ""
            moved = await self._navigate_toward_inbox(
                driver, perc.scene, perc.blocks, for_sync=True, source_xml=xml
            )
            if not moved:
                break
            await asyncio.sleep(1.1)
            _, xml, perc = await self._capture_screen_and_xml(driver)
            if perc.is_risk_blocked:
                return False, perc.scene, perc.risk_reason

        if perc.scene == "XHS_COMMENT_NOTIFICATIONS":
            target: ParsedCommentCard | None = None
            prev_sig: tuple[int, str, str] | None = None
            for scroll_idx in range(4):
                if scroll_idx > 0:
                    await driver.swipe_norm(0.50, 0.72, 0.50, 0.36, duration_ms=340)
                    await asyncio.sleep(0.9)
                    _, xml, perc = await self._capture_screen_and_xml(driver)
                    if perc.is_risk_blocked:
                        return False, perc.scene, perc.risk_reason
                    if perc.scene != "XHS_COMMENT_NOTIFICATIONS":
                        break
                cards = parse_comment_notifications(perc.blocks, source_xml=xml)
                target = _match_comment_target(cards, user_name, comment_text, reply_text_hint)
                if target is not None:
                    break
                sig = (len(cards), cards[0].user_name if cards else "", cards[-1].comment_text if cards else "")
                if prev_sig is not None and sig == prev_sig:
                    break
                prev_sig = sig

            if perc.scene != "XHS_COMMENT_NOTIFICATIONS" or target is None or target.reply_btn is None:
                return (
                    False,
                    "notifications",
                    f"已在「收到的评论和@」核对当前界面，未见到 [{user_name}] 该条评论的回复按钮，请切到该评论后再发送",
                )

            await driver.tap_norm(target.reply_btn.cx, target.reply_btn.cy)
            await asyncio.sleep(0.9)
            return True, "notifications", ""

        return (
            False,
            perc.scene,
            f"当前手机在 [{SCENE_LABELS.get(perc.scene, perc.scene)}]，未找到目标评论所在的回复界面，已中止发送",
        )

    async def _submit_reply_text(
        self,
        driver: Any,
        reply_text: str,
        input_cy_hint: float = 0.58,
        expected_user: str = "",
        on_dismiss_recover: Callable[[], Awaitable[bool]] | None = None,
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
            is_and_drv = is_android_driver(driver)
            has_send = _find_send_button_xy(perc.blocks, xml) is not None
            has_kbd = xml_ui.get("keyboard_top") is not None
            input_box = xml_ui.get("input_box")
            ocr_max_cy = 0.96 if is_and_drv else 0.78
            has_ocr_box = any(
                0.34 <= b.cy <= ocr_max_cy
                and (
                    bool(extract_reply_target_placeholder(b.text))
                    or "说点什么" in b.text
                    or "善语结善缘" in b.text
                    or "发送" in b.text
                )
                for b in perc.blocks
            )
            if has_kbd or has_send or has_ocr_box or (is_and_drv and input_box is not None):
                input_ready = True
                break
            if attempt == 0 and input_box is not None and input_box[1] >= 0.30:
                await driver.tap_norm(input_box[0], input_box[1])
            await asyncio.sleep(0.45)

        if not input_ready or perc is None:
            return False, "未能打开评论输入框/键盘（未检测到输入栏或发送按钮），已中止以免误报发送成功", shot or None

        exp_user = (expected_user or "").strip()
        if exp_user and exp_user != "小红书粉丝":
            open_target = _extract_open_reply_target(perc.blocks, xml)
            if open_target and not users_match(open_target, exp_user):
                return False, f"当前回复框对象为 [@{open_target}]，与目标粉丝 [{exp_user}] 不一致，已中止发送", shot

        def _has_exact_draft(src_xml: str) -> bool:
            box = parse_xml_reply_ui(src_xml).get("input_box")
            val = (box[2] or "").strip() if box is not None else ""
            if not val:
                return False
            if val == (reply_text or "").strip():
                return True
            p_exp = _compact_match(reply_text)
            return bool(p_exp and _compact_match(val) == p_exp)

        # 2. Enter text (unless the exact complete draft is already in the box) and verify before tapping 发送
        if not _has_exact_draft(xml):
            await driver.input_text(reply_text, submit=False)
            await asyncio.sleep(0.55)
            shot, xml, perc = await self._capture_screen_and_xml(driver)
            if perc.is_risk_blocked:
                return False, perc.risk_reason, shot

            if not _reply_text_entered(reply_text, perc.blocks, xml):
                xml_ui = parse_xml_reply_ui(xml)
                input_box = xml_ui.get("input_box")
                if input_box is not None and input_box[1] >= 0.30:
                    await driver.tap_norm(input_box[0], input_box[1])
                    await asyncio.sleep(0.30)
                    await driver.input_text(reply_text, submit=False)
                    await asyncio.sleep(0.55)
                    shot, xml, perc = await self._capture_screen_and_xml(driver)
                    if perc.is_risk_blocked:
                        return False, perc.risk_reason, shot

                if not _reply_text_entered(reply_text, perc.blocks, xml):
                    xml_ui = parse_xml_reply_ui(xml)
                    modal_open = (
                        xml_ui.get("keyboard_top") is not None
                        or xml_ui.get("input_box") is not None
                        or _find_send_button_xy(perc.blocks, xml) is not None
                    )
                    if (not modal_open) and on_dismiss_recover is not None and not isinstance(driver, VirtualDeviceSession):
                        await self._set_device_status(
                            "running" if self.is_running else "online",
                            "直接输入触发弹窗收起，改用搜索栏复制并粘贴回复...",
                            stage="replying",
                            scene_id=perc.scene,
                        )
                        copied = await self._copy_text_via_xhs_search(driver, reply_text)
                        if not copied:
                            return False, "输入文本时回复框意外收起，且通过搜索栏复制回复文本失败，已中止发送", shot
                        reopened = await on_dismiss_recover()
                        if not reopened:
                            return False, "已复制回复内容但未能重新定位并打开该评论的回复框，已中止发送", shot
                        shot, xml, perc = await self._capture_screen_and_xml(driver)
                        if perc.is_risk_blocked:
                            return False, perc.risk_reason, shot
                        if exp_user and exp_user != "小红书粉丝":
                            open_target = _extract_open_reply_target(perc.blocks, xml)
                            if open_target and not users_match(open_target, exp_user):
                                return False, f"重开回复框对象为 [@{open_target}]，与目标粉丝 [{exp_user}] 不一致，已中止发送", shot
                        if not _has_exact_draft(xml):
                            paste_ok, shot, xml, perc = await self._paste_into_open_reply_box(driver)
                            if perc.is_risk_blocked:
                                return False, perc.risk_reason, shot
                            if not paste_ok:
                                return False, "重新打开回复框后未识别到「粘贴」菜单，未能填入回复内容", shot

                if not _reply_text_entered(reply_text, perc.blocks, xml):
                    return False, "评论输入框未接收到回复文本，已中止以免误报已发送", shot

        # 3. Require explicit non-keyboard 发送 button (never tap blind background coords and pretend success).
        #    Always take a fresh screenshot here: when the exact draft was already in the box (skipping text
        #    entry above), `perc`/`xml` come from the initial keyboard-open check and may be slightly stale
        #    relative to the current keyboard layout.  One extra capture costs ~200 ms but eliminates the
        #    "send button not found" false failures that occur when the XML snapshot lags behind the UI.
        send_shot, send_xml, send_perc = await self._capture_screen_and_xml(driver)
        if send_perc.is_risk_blocked:
            return False, send_perc.risk_reason, send_shot
        send_xy = _find_send_button_xy(send_perc.blocks, send_xml)
        # Broaden OCR fallback: if XML + standard OCR both miss it, scan cx≥0.60 (not 0.70) across the
        # reply-box band.  This covers XHS note-detail view where the send pill sits at ~cx=0.63–0.68.
        if send_xy is None:
            xml_kbd = parse_xml_reply_ui(send_xml).get("keyboard_top")
            max_cy = float(xml_kbd) if xml_kbd is not None else (0.97 if is_android_driver(driver) else 0.78)
            wide_send = [b for b in send_perc.blocks if 0.35 <= b.cy < max_cy and b.cx >= 0.60 and "发送" in b.text]
            if wide_send:
                send_xy = (wide_send[0].cx, wide_send[0].cy)
        if send_xy is None:
            return False, "未识别到输入框旁「发送」按钮，未能发出此回复", send_shot
        shot = send_shot  # keep the latest screenshot for post-send verification bookkeeping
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
        is_and_post = is_android_driver(driver)
        still_typing = (
            still_send is not None
            or (
                (xml_after_ui.get("keyboard_top") is not None or (is_and_post and xml_after_ui.get("input_box") is not None))
                and _reply_text_entered(reply_text, perc_after.blocks, xml_after)
            )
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
                (xml_after2_ui.get("keyboard_top") is not None or (is_and_post and xml_after2_ui.get("input_box") is not None))
                and _reply_text_entered(reply_text, perc_after2.blocks, xml_after2)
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
            await driver.launch_app(driver_xhs_app_id(driver))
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

        xml_tabs = parse_xml_tab_bar(source_xml)
        xml_msg_xy = xml_tabs.get("消息")
        msg_tab = find_block([b for b in blocks if b.cy > 0.86 and 0.55 <= b.cx <= 0.84], ("消息",))
        if xml_msg_xy or msg_tab or scene in ("XHS_HOME_FEED", "XHS_PROFILE"):
            await self._set_device_status(
                "running" if self.is_running else "online",
                "正在自动从底栏切换至 [消息]...",
                stage="navigating",
                scene_id=scene,
            )
            tx, ty = xml_msg_xy or ((msg_tab.cx, msg_tab.cy) if msg_tab is not None else (0.700, 0.938))
            await driver.tap_norm(tx, ty)
            return True

        xml_ui = parse_xml_reply_ui(source_xml)
        xml_back = xml_ui.get("back_btn")
        back_btn = find_block([b for b in blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
        if xml_back or back_btn or scene in ("XHS_SUBPAGE", "XHS_SEARCH_RESULTS", "XHS_NOTE_DETAIL", "XHS_CREATOR_PROFILE"):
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
        await driver.launch_app(driver_xhs_app_id(driver))
        return True

    async def _peek_card_detail(
        self, driver: Any, card: ParsedCommentCard
    ) -> tuple[str, str | None, list[dict[str, Any]]]:
        """Tap a notification card once to read its note title, verify if '作者' replied, and collect visible sibling comments."""
        if isinstance(driver, VirtualDeviceSession):
            return "", None, []
        try:
            await self._set_device_status(
                "running" if self.is_running else "online",
                f"正在核对 [{card.user_name}] 所属笔记及是否已回复...",
                stage="navigating",
                scene_id="XHS_COMMENT_NOTIFICATIONS",
            )
            if card.thumb_box is not None:
                tx = card.thumb_box[0] + card.thumb_box[2] / 2.0
                ty = card.thumb_box[1] + card.thumb_box[3] / 2.0
            else:
                tx = 0.915
                ty = max(0.10, card.anchor_cy - 0.015)
            await driver.tap_norm(tx, ty)
            await asyncio.sleep(random.uniform(1.05, 1.55))
            det_shot, det_xml, det_perc = await self._capture_screen_and_xml(driver)
            title = ""
            author_reply: str | None = None
            extra_items: list[dict[str, Any]] = []
            if not det_perc.is_risk_blocked and det_perc.scene == "XHS_NOTE_DETAIL":
                if not is_other_creators_note(det_perc.blocks, det_xml):
                    extra_items = parse_note_detail_comments(det_perc.blocks)
                    author_reply = find_note_comment_author_reply(
                        det_perc.blocks, card.user_name, card.comment_text
                    )
                    # Do one gentle scroll inside the comment drawer if target comment was pushed below fold
                    has_target_comment = any(
                        users_match(it["user_name"], card.user_name)
                        and records_refer_same_comment(card.user_name, card.comment_text, it["user_name"], it["comment_text"])
                        for it in extra_items
                    )
                    if author_reply is None and not has_target_comment:
                        await _human_scroll_up(driver, y1_range=(0.74, 0.81), y2_range=(0.38, 0.46))
                        await asyncio.sleep(random.uniform(0.55, 0.95))
                        det_shot, det_xml, det_perc = await self._capture_screen_and_xml(driver)
                        if not det_perc.is_risk_blocked and det_perc.scene == "XHS_NOTE_DETAIL":
                            extra_items.extend(parse_note_detail_comments(det_perc.blocks))
                            author_reply = find_note_comment_author_reply(
                                det_perc.blocks, card.user_name, card.comment_text
                            )
                # Collapse comment half-sheet if '关闭评论区' exists so note body/title becomes visible
                close_sheet = find_block(det_perc.blocks, ("关闭评论区",))
                if close_sheet:
                    await driver.tap_norm(close_sheet.cx, close_sheet.cy)
                    await asyncio.sleep(random.uniform(0.45, 0.80))
                    det_shot, det_xml, det_perc = await self._capture_screen_and_xml(driver)
                if not det_perc.is_risk_blocked and det_perc.scene == "XHS_NOTE_DETAIL":
                    title = extract_note_detail_title(det_perc.blocks, det_xml)
            back_xml = parse_xml_reply_ui(det_xml).get("back_btn")
            back_btn = find_block([b for b in det_perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
            if back_xml:
                await driver.tap_norm(back_xml[0], back_xml[1])
            else:
                await driver.tap_norm(back_btn.cx if back_btn else 0.065, back_btn.cy if back_btn else 0.080)
            await asyncio.sleep(random.uniform(0.75, 1.15))
            return title, author_reply, extra_items
        except Exception:
            return "", None, []

    async def _peek_card_on_note_detail(
        self, driver: Any, card: ParsedCommentCard
    ) -> tuple[str, str | None]:
        """Tap a notification card once to read its true note title and check if '作者' already replied."""
        title, author_reply, _ = await self._peek_card_detail(driver, card)
        return title, author_reply

    async def _resolve_card_with_extras(
        self,
        driver: Any,
        card: ParsedCommentCard,
        shot: bytes,
        *,
        allow_peek: bool = False,
        force_peek_replied: bool = False,
        allow_fallback: bool = True,
    ) -> tuple[str, str | None, list[dict[str, Any]]]:
        """Resolve a notification card's note title, verify via note detail if needed, and return visible sibling comments."""
        sig = _thumb_sig(shot, card.anchor_cy, card.thumb_box)
        cached_title = self._thumb_title_cache.get(sig, "") if sig else ""

        visual_title = cached_title or await self._match_card_cover_title(card, shot)
        if visual_title and sig and not cached_title:
            self._thumb_title_cache[sig] = visual_title

        hist_title = "" if visual_title else await self._lookup_existing_note_title(card)
        resolved = visual_title or hist_title

        author_reply: str | None = None
        extra_items: list[dict[str, Any]] = []
        should_peek = (not isinstance(driver, VirtualDeviceSession)) and (
            force_peek_replied or (allow_peek and not resolved)
        )
        if should_peek:
            peek_title, author_reply, extra_items = await self._peek_card_detail(driver, card)
            if peek_title and not resolved:
                resolved = peek_title
                if sig:
                    self._thumb_title_cache[sig] = peek_title

        if resolved:
            return resolved, author_reply, extra_items
        if not allow_fallback:
            return "", author_reply, extra_items
        if sig:
            # Never poison cache or merge an unrecognized note into a draft task
            return f"未归类笔记 ({sig[:6]})", author_reply, extra_items
        return await self._resolve_default_note_title(), author_reply, extra_items

    async def _resolve_card_title_and_replied(
        self,
        driver: Any,
        card: ParsedCommentCard,
        shot: bytes,
        *,
        allow_peek: bool = False,
        force_peek_replied: bool = False,
        allow_fallback: bool = True,
    ) -> tuple[str, str | None]:
        """Resolve a notification card's note title and optionally verify via note detail if already replied."""
        title, author_reply, _ = await self._resolve_card_with_extras(
            driver,
            card,
            shot,
            allow_peek=allow_peek,
            force_peek_replied=force_peek_replied,
            allow_fallback=allow_fallback,
        )
        return title, author_reply

    async def _resolve_title_for_card(
        self,
        driver: Any,
        card: ParsedCommentCard,
        shot: bytes,
        *,
        allow_peek: bool = False,
        allow_fallback: bool = True,
    ) -> str:
        title, _ = await self._resolve_card_title_and_replied(
            driver, card, shot, allow_peek=allow_peek, allow_fallback=allow_fallback
        )
        return title

    async def _harvest_profile_and_return(self, driver: Any) -> int:
        """Briefly visit XHS_PROFILE ('我') to index manual/live note covers, then return to 收到的评论和@."""
        harvested = 0
        try:
            for _ in range(4):
                shot, xml, perc = await self._capture_screen_and_xml(driver)
                if perc.is_risk_blocked:
                    return harvested
                if perc.scene == "XHS_PROFILE":
                    nick = extract_profile_account_name(perc.blocks, xml)
                    harvested += self.harvest_profile_covers(shot, xml, nickname=nick)
                    break
                me_btn = find_block([b for b in perc.blocks if b.cy > 0.85], ("我",))
                if me_btn:
                    await driver.tap_norm(me_btn.cx, me_btn.cy)
                else:
                    back_xml = parse_xml_reply_ui(xml).get("back_btn")
                    back_ocr = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
                    if back_xml:
                        await driver.tap_norm(back_xml[0], back_xml[1])
                    elif back_ocr:
                        await driver.tap_norm(back_ocr.cx, back_ocr.cy)
                    else:
                        break
                await asyncio.sleep(0.9)

            for _ in range(4):
                _, xml, perc = await self._capture_screen_and_xml(driver)
                if perc.is_risk_blocked or perc.scene == "XHS_COMMENT_NOTIFICATIONS":
                    break
                moved = await self._navigate_toward_inbox(driver, perc.scene, perc.blocks, for_sync=True, source_xml=xml)
                if not moved:
                    break
                await asyncio.sleep(0.9)
        except Exception:
            pass
        return harvested

    async def _step_real_device(
        self,
        driver: Any,
        device: Device,
        setting: AppSetting,
        scene: str,
        blocks: list[OCRBlock],
        shot: bytes,
        *,
        source_xml: str = "",
    ) -> bool:
        if scene == "XHS_PROFILE":
            nick = extract_profile_account_name(blocks, source_xml)
            self.harvest_profile_covers(shot, source_xml, nickname=nick)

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
                back_btn = find_block(blocks, ("返回", "<", "〈"))
                await self._set_device_status("running", "仅私信值守模式，返回消息页", stage="navigating", scene_id=scene)
                await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                return False

            cards = parse_comment_notifications(blocks, source_xml=source_xml)
            self_names = self._get_self_nicknames()
            valid_cards = [c for c in cards if not _is_bot_or_self(c.user_name, device, self_names)]
            bot_skipped = len(cards) - len(valid_cards)

            actionable_pending = 0
            resolved_titles: dict[int, str] = {}
            for idx, card in enumerate(valid_cards):
                t, author_reply = await self._resolve_card_title_and_replied(
                    driver, card, shot, allow_peek=(idx == 0 and not card.already_replied)
                )
                if author_reply is not None:
                    card.already_replied = True
                    card.replied_hint = author_reply
                resolved_titles[idx] = t
                await self.sync_cards_pending(device, t, [card])

            for idx, card in enumerate(valid_cards):
                if card.already_replied:
                    continue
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
                    async def _reopen_card_reply(
                        target_user: str = card.user_name,
                        target_comment: str = card.comment_text,
                        target_reply: str = decision.reply_text,
                    ) -> bool:
                        opened_ok, _, _ = await self._navigate_and_open_comment_reply(
                            driver,
                            user_name=target_user,
                            comment_text=target_comment,
                            reply_text_hint=target_reply,
                            prefer_note_detail=False,
                        )
                        return opened_ok

                    sent_ok, fail_msg, fail_shot = await self._submit_reply_text(
                        driver,
                        decision.reply_text,
                        input_cy_hint=0.58,
                        expected_user=target_expected_user,
                        on_dismiss_recover=_reopen_card_reply,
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
                    _, _, post_det_perc = await self._capture_screen_and_xml(driver)
                    if post_det_perc.scene != "XHS_COMMENT_NOTIFICATIONS":
                        back_btn = find_block(post_det_perc.blocks or det_perc.blocks, ("返回", "<", "〈"))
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

                async def _reopen_notif_reply(
                    target_user: str = card.user_name,
                    target_comment: str = card.comment_text,
                    target_reply: str = decision.reply_text,
                ) -> bool:
                    opened_ok, _, _ = await self._navigate_and_open_comment_reply(
                        driver,
                        user_name=target_user,
                        comment_text=target_comment,
                        reply_text_hint=target_reply,
                        prefer_note_detail=False,
                    )
                    return opened_ok

                sent_ok, fail_msg, fail_shot = await self._submit_reply_text(
                    driver,
                    decision.reply_text,
                    input_cy_hint=opened_input.cy if opened_input else 0.58,
                    expected_user=card.user_name,
                    on_dismiss_recover=_reopen_notif_reply,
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
            if is_other_creators_note(blocks, source_xml) or any(
                cue in " ".join(b.text for b in blocks)
                for cue in ("广告", "赞助", "去看看", "立即购买", "领券购买")
            ):
                back_btn = find_block(blocks, ("返回", "<", "〈"))
                await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                return False

            note_title = extract_note_detail_title(blocks, source_xml) or await self._resolve_default_note_title()
            parsed_items = parse_note_detail_comments(blocks)
            self_names = self._get_self_nicknames()
            if not parsed_items:
                # Never fabricate comments from raw note/ad body text when no structured comment rows exist
                back_btn = find_block(blocks, ("返回", "<", "〈"))
                await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                return False
            chosen = next(
                (
                    item
                    for item in parsed_items
                    if not _is_bot_or_self(item["user_name"], device, self_names)
                    and not (device.reply_depth == "top_only" and item["already_replied"])
                ),
                None,
            )
            if chosen is None:
                back_btn = find_block(blocks, ("返回", "<", "〈"))
                await driver.tap_norm(back_btn.cx if back_btn else 0.08, back_btn.cy if back_btn else 0.07)
                return False
            user_name = chosen["user_name"]
            comment_text = chosen["comment_text"]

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
        await self._navigate_toward_inbox(driver, scene, blocks, for_sync=False, source_xml=source_xml)
        return False

    async def _set_runtime_replying(self, user_name: str) -> None:
        rt = self.manager.get_runtime(self.udid)
        if rt:
            rt.current_action = f"正在回复粉丝 [{user_name}]"
        await self.manager.broadcast(
            "device_status", {"udid": self.udid, "current_action": f"正在回复粉丝 [{user_name}]"}
        )

    def _cards_from_note_items(
        self, dev: Device, items: list[dict[str, Any]]
    ) -> list[ParsedCommentCard]:
        """Convert parsed note-detail comment dicts into fan-only ParsedCommentCard entries."""
        self_names = self._get_self_nicknames()
        cards: list[ParsedCommentCard] = []
        seen_local: set[tuple[str, str]] = set()
        for item in items:
            uname = str(item.get("user_name") or "").strip()
            ctext = str(item.get("comment_text") or "").strip()
            if not uname or not ctext or _is_bot_or_self(uname, dev, self_names):
                continue
            key = (compact_match_text(uname), compact_match_text(ctext)[:32])
            if key in seen_local:
                continue
            seen_local.add(key)
            cards.append(
                ParsedCommentCard(
                    user_name=uname,
                    comment_text=ctext,
                    anchor_cy=float(item.get("anchor_cy") or 0.5),
                    card_cx=0.5,
                    card_cy=float(item.get("anchor_cy") or 0.5),
                    reply_btn=None,
                    like_btn=None,
                    already_replied=bool(item.get("already_replied")),
                    replied_hint=str(item.get("replied_hint") or ""),
                )
            )
        return cards

    async def _navigate_to_profile(self, driver: Any) -> tuple[bytes, str, ScreenPerception, int]:
        """Navigate from any foreground Xiaohongshu screen to XHS_PROFILE ('我')."""
        steps = 0
        shot = b""
        xml = ""
        perc: ScreenPerception | None = None
        for _ in range(6):
            shot, xml, perc = await self._capture_screen_and_xml(driver)
            rt = self.manager.get_runtime(self.udid)
            if rt:
                rt.current_scene = SCENE_LABELS.get(perc.scene, perc.scene)
            if perc.is_risk_blocked:
                raise ValueError(perc.risk_reason)
            if perc.scene == "XHS_PROFILE":
                return shot, xml, perc, steps
            tab_me = parse_xml_tab_bar(xml).get("我")
            me_ocr = find_block([b for b in perc.blocks if b.cy > 0.85], ("我",))
            if tab_me:
                await driver.tap_norm(tab_me[0], tab_me[1])
            elif me_ocr:
                await driver.tap_norm(me_ocr.cx, me_ocr.cy)
            else:
                back_xml = parse_xml_reply_ui(xml).get("back_btn")
                back_ocr = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
                if back_xml:
                    await driver.tap_norm(back_xml[0], back_xml[1])
                elif back_ocr:
                    await driver.tap_norm(back_ocr.cx, back_ocr.cy)
                else:
                    await driver.tap_norm(0.065, 0.080)
            steps += 1
            await asyncio.sleep(random.uniform(0.80, 1.25))
        assert perc is not None
        return shot, xml, perc, steps

    async def _sync_profile_notes_full(
        self, driver: Any, dev: Device, *, clean_dirty: bool = True
    ) -> dict[str, Any]:
        """Authoritatively reconcile published profile notes, comments, and '作者' replies directly from XHS_PROFILE."""
        now_mono = asyncio.get_running_loop().time()
        last_full = getattr(self, "_last_full_sync_mono", 0.0)
        if last_full > 0.0 and (now_mono - last_full) < 12.0:
            raise ValueError("全量对账冷却中（防止短时间高频进出笔记触发风控），请稍候几秒再试")
        self._last_full_sync_mono = now_mono

        shot, xml, perc, steps_nav = await self._navigate_to_profile(driver)
        if perc.scene != "XHS_PROFILE":
            scene_label = SCENE_LABELS.get(perc.scene, perc.scene)
            raise ValueError(f"全量对账未能切换到个人主页「我」，当前停留在 [{scene_label}]")

        nick = extract_profile_account_name(perc.blocks, xml)
        self.harvest_profile_covers(shot, xml, nickname=nick)

        harvested_titles: set[str] = set()
        first_note_title = ""
        visited_keys: set[str] = set()
        prev_prof_sig: tuple[str, ...] = ()
        reached_bottom = False
        notes_scanned = 0
        captured_total = 0
        added_total = 0
        replied_total = 0

        for p_idx in range(3):
            profile_cards = extract_profile_note_cards(shot, xml)
            prof_sig = tuple(compact_match_text(c["title"])[:24] for c in profile_cards if c.get("title"))
            if p_idx > 0 and (not prof_sig or prof_sig == prev_prof_sig):
                reached_bottom = True
                break
            prev_prof_sig = prof_sig

            for pcard in profile_cards:
                card_title = str(pcard.get("title") or "").strip()
                tkey = compact_match_text(card_title)[:24]
                if not tkey or tkey in visited_keys or notes_scanned >= 8:
                    continue
                visited_keys.add(tkey)
                notes_scanned += 1
                harvested_titles.add(card_title)
                if not first_note_title:
                    first_note_title = card_title

                await self._set_device_status(
                    "online",
                    f"全量对账：正在核对笔记 ({notes_scanned})《{card_title[:18]}》",
                    stage="scanning",
                    scene_id="XHS_PROFILE",
                )
                await driver.tap_norm(float(pcard["cx"]), float(pcard["cy"]))
                await asyncio.sleep(random.uniform(0.95, 1.55))
                d_shot, d_xml, d_perc = await self._capture_screen_and_xml(driver)
                if d_perc.is_risk_blocked:
                    raise ValueError(d_perc.risk_reason)

                if d_perc.scene == "XHS_NOTE_DETAIL":
                    real_title = extract_note_detail_title(d_perc.blocks, d_xml) or card_title
                    if real_title and not is_placeholder_note_title(real_title):
                        harvested_titles.add(real_title)
                        if is_placeholder_note_title(first_note_title) or first_note_title == card_title:
                            first_note_title = real_title

                    if not is_other_creators_note(d_perc.blocks, d_xml):
                        if not parse_note_detail_comments(d_perc.blocks) and not find_block(d_perc.blocks, ("关闭评论区",)):
                            # Scroll down past the note body so inline comments appear
                            await _human_scroll_up(driver, y1_range=(0.70, 0.78), y2_range=(0.22, 0.30))
                            await asyncio.sleep(random.uniform(0.55, 0.95))
                            d_shot, d_xml, d_perc = await self._capture_screen_and_xml(driver)
                            if (
                                d_perc.scene == "XHS_NOTE_DETAIL"
                                and not parse_note_detail_comments(d_perc.blocks)
                                and not find_block(d_perc.blocks, ("关闭评论区",))
                            ):
                                comment_trigger = find_block(
                                    [b for b in d_perc.blocks if b.cy > 0.88 and b.cx > 0.65],
                                    ("评论",),
                                )
                                await driver.tap_norm(
                                    comment_trigger.cx if comment_trigger else 0.84,
                                    comment_trigger.cy if comment_trigger else 0.935,
                                )
                                await asyncio.sleep(random.uniform(0.65, 1.05))
                                d_shot, d_xml, d_perc = await self._capture_screen_and_xml(driver)

                        prev_c_sig: tuple[tuple[str, str, bool], ...] = ()
                        for c_page in range(3):
                            if d_perc.is_risk_blocked:
                                raise ValueError(d_perc.risk_reason)
                            if d_perc.scene != "XHS_NOTE_DETAIL":
                                break
                            items = parse_note_detail_comments(d_perc.blocks)
                            page_sig = tuple(
                                (
                                    compact_match_text(str(it["user_name"])),
                                    compact_match_text(str(it["comment_text"]))[:24],
                                    bool(it["already_replied"]),
                                )
                                for it in items
                            )
                            if c_page > 0 and (not page_sig or page_sig == prev_c_sig):
                                break
                            prev_c_sig = page_sig
                            cards_page = self._cards_from_note_items(dev, items)
                            captured_total += len(cards_page)
                            replied_total += sum(1 for c in cards_page if c.already_replied)
                            added_total += await self.sync_cards_pending(dev, real_title, cards_page)
                            if c_page < 2:
                                await _human_scroll_up(driver, y1_range=(0.74, 0.81), y2_range=(0.34, 0.44))
                                await asyncio.sleep(random.uniform(0.55, 0.95))
                                d_shot, d_xml, d_perc = await self._capture_screen_and_xml(driver)

                for _ in range(3):
                    if d_perc.scene == "XHS_PROFILE":
                        break
                    back_xml = parse_xml_reply_ui(d_xml).get("back_btn")
                    back_btn = find_block([b for b in d_perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("返回", "<", "〈"))
                    if back_xml:
                        await driver.tap_norm(back_xml[0], back_xml[1])
                    else:
                        await driver.tap_norm(back_btn.cx if back_btn else 0.065, back_btn.cy if back_btn else 0.080)
                    await asyncio.sleep(random.uniform(0.65, 1.05))
                    d_shot, d_xml, d_perc = await self._capture_screen_and_xml(driver)
                shot, xml, perc = d_shot, d_xml, d_perc

            if notes_scanned >= 8:
                break
            if p_idx < 2:
                await _human_scroll_up(driver, y1_range=(0.74, 0.82), y2_range=(0.26, 0.35))
                await asyncio.sleep(random.uniform(0.75, 1.15))
                shot, xml, perc = await self._capture_screen_and_xml(driver)
                if perc.is_risk_blocked or perc.scene != "XHS_PROFILE":
                    break
                nick = extract_profile_account_name(perc.blocks, xml) or nick
                self.harvest_profile_covers(shot, xml, nickname=nick)

        cleaned = 0
        if clean_dirty:
            async with get_session() as db:
                cleaned = await cleanup_dirty_comment_records(
                    db,
                    device_udid=self.udid,
                    valid_note_titles=harvested_titles if reached_bottom else None,
                )

        clean_seg = f"，清理异常 {cleaned} 条" if cleaned else ""
        summary = (
            f"全量对账完成 · 核查 {notes_scanned} 篇笔记，"
            f"扫描 {captured_total} 条评论（手机端已回 {replied_total} 条），新增 {added_total} 条待回{clean_seg}"
        )
        await self._set_device_status("online", summary, stage="scanning", scene_id="XHS_PROFILE", summary=summary)
        return {
            "scene": "XHS_PROFILE",
            "scene_label": "个人主页笔记全量对账",
            "navigated_steps": steps_nav,
            "note_title": first_note_title,
            "notes_scanned": notes_scanned,
            "captured": captured_total,
            "new_count": added_total,
            "cleaned_count": cleaned,
        }

    async def sync_visible_comments(
        self,
        *,
        auto_navigate: bool = True,
        mode: str = "quick",
        clean_dirty: bool = True,
    ) -> dict[str, Any]:
        """Autonomously navigate to comments/profile and synchronize phone replies into DB."""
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
            if mode == "full" and not is_virtual:
                return await self._sync_profile_notes_full(rt.driver, dev, clean_dirty=clean_dirty)

            steps_navigated = 0
            shot = b""
            xml = ""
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
                    added = await self.sync_cards_pending(dev, note_title, cards)
                    valid_cnt = len(cards)
                    already_replied_skipped = 0
                else:
                    self_names = self._get_self_nicknames()
                    seen_card_keys: set[tuple[str, str]] = set()
                    all_valid_cards: list[ParsedCommentCard] = []
                    prev_screen_sig: tuple[tuple[str, str], ...] = ()
                    added = 0
                    first_title = ""
                    peeks_done = 0
                    already_replied_skipped = 0
                    harvested_once = False

                    for screen_idx in range(3):
                        cards = parse_comment_notifications(perc.blocks, source_xml=xml)
                        screen_sig = tuple(
                            (compact_match_text(c.user_name), compact_match_text(c.comment_text)[:24])
                            for c in cards
                        )
                        if screen_idx > 0 and (not screen_sig or screen_sig == prev_screen_sig):
                            break
                        prev_screen_sig = screen_sig

                        valid_sync_cards = []
                        for c in cards:
                            if _is_bot_or_self(c.user_name, dev, self_names):
                                continue
                            ckey = (compact_match_text(c.user_name), compact_match_text(c.comment_text)[:32])
                            if ckey in seen_card_keys:
                                continue
                            seen_card_keys.add(ckey)
                            valid_sync_cards.append(c)
                            all_valid_cards.append(c)

                        if screen_idx == 0 and not harvested_once and not self._profile_index_path().exists():
                            needs_profile_harvest = False
                            for c in valid_sync_cards:
                                t_pre = await self._resolve_title_for_card(
                                    rt.driver, c, shot, allow_peek=False, allow_fallback=False
                                )
                                if not t_pre and _thumb_sig(shot, c.anchor_cy, c.thumb_box):
                                    needs_profile_harvest = True
                                    break
                            if needs_profile_harvest:
                                harvested_once = True
                                harvested = await self._harvest_profile_and_return(rt.driver)
                                if harvested > 0:
                                    shot, xml, perc = await self._capture_screen_and_xml(rt.driver)
                                    if perc.scene == "XHS_COMMENT_NOTIFICATIONS":
                                        cards = parse_comment_notifications(perc.blocks, source_xml=xml)
                                        # Recompute current screen cards with freshly indexed profile covers
                                        seen_card_keys.clear()
                                        all_valid_cards.clear()
                                        valid_sync_cards = []
                                        for c in cards:
                                            if _is_bot_or_self(c.user_name, dev, self_names):
                                                continue
                                            ckey = (
                                                compact_match_text(c.user_name),
                                                compact_match_text(c.comment_text)[:32],
                                            )
                                            if ckey not in seen_card_keys:
                                                seen_card_keys.add(ckey)
                                                valid_sync_cards.append(c)
                                                all_valid_cards.append(c)

                        async with get_session() as db:
                            dev_rows = list(
                                (
                                    await db.execute(
                                        select(RepliedRecord)
                                        .where(
                                            RepliedRecord.device_udid == self.udid,
                                            RepliedRecord.channel == "comment",
                                        )
                                        .order_by(RepliedRecord.id.desc())
                                        .limit(500)
                                    )
                                ).scalars().all()
                            )

                        for c in valid_sync_cards:
                            t_no_peek, _ = await self._resolve_card_title_and_replied(
                                rt.driver, c, shot, allow_peek=False, allow_fallback=False
                            )
                            is_self_leak = any(
                                r.status == "sent" and reply_matches_self_text(c.comment_text, r.reply_text)
                                for r in dev_rows
                            )
                            known = None
                            if t_no_peek or len(canonical_comment_key(c.comment_text)) >= 10:
                                known = find_matching_comment_record(
                                    dev_rows, t_no_peek, c.user_name, c.comment_text, skip_pending=False
                                )
                            is_settled = c.already_replied or is_self_leak or (
                                known is not None and known.status in ("sent", "skipped", "needs_human")
                            )
                            extra_items: list[dict[str, Any]] = []
                            if is_settled:
                                if c.already_replied or is_self_leak or (known is not None and known.status == "sent"):
                                    already_replied_skipped += 1
                                card_title = t_no_peek or (known.note_title if known else "") or await self._resolve_title_for_card(
                                    rt.driver, c, shot, allow_peek=False
                                )
                            else:
                                can_peek = peeks_done < 12
                                card_title, author_reply, extra_items = await self._resolve_card_with_extras(
                                    rt.driver,
                                    c,
                                    shot,
                                    allow_peek=can_peek,
                                    force_peek_replied=can_peek,
                                )
                                if can_peek:
                                    peeks_done += 1
                                if author_reply is not None:
                                    c.already_replied = True
                                    c.replied_hint = author_reply
                                    already_replied_skipped += 1

                            if not first_title:
                                first_title = card_title
                            added += await self.sync_cards_pending(dev, card_title, [c])
                            if extra_items and not is_placeholder_note_title(card_title):
                                sibling_cards = self._cards_from_note_items(dev, extra_items)
                                if sibling_cards:
                                    added += await self.sync_cards_pending(dev, card_title, sibling_cards)

                        if screen_idx < 2:
                            await _human_scroll_up(rt.driver, y1_range=(0.74, 0.82), y2_range=(0.25, 0.34))
                            await asyncio.sleep(random.uniform(0.75, 1.15))
                            shot, xml, perc = await self._capture_screen_and_xml(rt.driver)
                            if perc.is_risk_blocked or perc.scene != "XHS_COMMENT_NOTIFICATIONS":
                                break

                    note_title = first_title or await self._resolve_default_note_title()
                    valid_cnt = len(all_valid_cards)

                cleaned = 0
                if clean_dirty and not is_virtual:
                    async with get_session() as db:
                        cleaned = await cleanup_dirty_comment_records(db, device_udid=self.udid)

                replied_seg = f"，过滤已回复 {already_replied_skipped} 条" if (not is_virtual and already_replied_skipped) else ""
                clean_seg = f"，清理异常 {cleaned} 条" if cleaned else ""
                summary = f"自动定位 [{scene_label}] · 扫到有效粉丝 {valid_cnt} 条{replied_seg}，新增 {added} 条待回{clean_seg}"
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
                    "cleaned_count": cleaned,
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
                    if is_other_creators_note(perc.blocks, xml):
                        summary = f"当前在 [{scene_label}] 为他人笔记详情页，未抓取他人笔记评论"
                        await self._set_device_status("online", summary, stage="scanning", scene_id=perc.scene, summary=summary)
                        return {
                            "scene": perc.scene,
                            "scene_label": scene_label,
                            "navigated_steps": steps_navigated,
                            "note_title": "",
                            "captured": 0,
                            "new_count": 0,
                            "cleaned_count": 0,
                        }
                    note_title = extract_note_detail_title(perc.blocks, xml) or await self._resolve_default_note_title()
                    cards = self._cards_from_note_items(dev, parse_note_detail_comments(perc.blocks))
                added = await self.sync_cards_pending(dev, note_title, cards)
                cleaned = 0
                if clean_dirty and not is_virtual:
                    async with get_session() as db:
                        cleaned = await cleanup_dirty_comment_records(db, device_udid=self.udid)
                clean_seg = f"，清理异常 {cleaned} 条" if cleaned else ""
                summary = f"在 [{scene_label}] 扫到 {len(cards)} 条，新增 {added} 条待回{clean_seg}"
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
                    "cleaned_count": cleaned,
                }

            return {
                "scene": perc.scene,
                "scene_label": scene_label,
                "navigated_steps": steps_navigated,
                "note_title": "",
                "captured": 0,
                "new_count": 0,
                "cleaned_count": 0,
            }
        finally:
            if was_running:
                await self.start()
            else:
                # Return to Home screen after one-shot sync so XHS does not stay idling in foreground
                await exit_xhs_to_home_safe(rt.driver)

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

            async def _reopen_record_reply() -> bool:
                opened_ok, _, _ = await self._navigate_and_open_comment_reply(
                    rt.driver,
                    user_name=record.user_name,
                    comment_text=record.comment_text,
                    reply_text_hint=record.reply_text,
                    prefer_note_detail=True,
                )
                return opened_ok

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
                        rt.driver,
                        reply_text,
                        input_cy_hint=0.55,
                        expected_user=record.user_name,
                        on_dismiss_recover=_reopen_record_reply,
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

            # 1B & 2. Reuse unified locator on current note detail or navigate to 收到的评论和@
            opened_ok, loc_kind, err_msg = await self._navigate_and_open_comment_reply(
                rt.driver,
                user_name=record.user_name,
                comment_text=record.comment_text,
                reply_text_hint=record.reply_text,
                prefer_note_detail=True,
            )
            if not opened_ok:
                return False, err_msg

            ok, fail_msg, _ = await self._submit_reply_text(
                rt.driver,
                reply_text,
                input_cy_hint=0.55,
                expected_user=record.user_name,
                on_dismiss_recover=_reopen_record_reply,
            )
            if not ok:
                return False, fail_msg

            if loc_kind == "note_detail":
                return True, "已在当前笔记评论区确认发出回复"

            # Tapping '回复' may push into the note's comment drawer; step back to '收到的评论和@' cleanly when safe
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
        except Exception as exc:
            return False, f"手机操作异常：{format_exc_reason(exc)}"
        finally:
            if was_running:
                await self.start()
            else:
                # Return to Home screen after one-shot manual reply so XHS does not stay idling in foreground
                await exit_xhs_to_home_safe(rt.driver)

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
            # Fragmented inbox pass must navigate strictly to inbox/notifications (never scrape an open browsed note/ad)
            if perc.scene not in ("XHS_MESSAGES_LIST", "XHS_COMMENT_NOTIFICATIONS", "XHS_DM_CHAT"):
                await self._navigate_toward_inbox(rt.driver, perc.scene, perc.blocks, for_sync=False, source_xml=xml)
                await asyncio.sleep(0.15 if is_virtual else random.uniform(1.0, 1.8))
                continue

            if is_virtual:
                acted = await self._step_virtual_device(rt.driver, device, setting, perc.scene, shot)
            else:
                acted = await self._step_real_device(
                    rt.driver, device, setting, perc.scene, perc.blocks, shot, source_xml=xml
                )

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
