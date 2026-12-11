from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.automation.daily_rhythm import (
    benchmark_golden_scheduler,
    effective_curfew_bounds,
    get_golden_slots,
    is_in_time_window,
    to_local,
    today_local_bounds_utc,
)
from backend.automation.publisher import PublishManager, VIDEO_EXTENSIONS, is_video_path
from backend.automation.reply_engine import cleanup_dirty_comment_records, decide_reply
from backend.automation.worker import WorkerRegistry
from backend.config import DEFAULT_SPINTAX_VARS, PUBLISH_MEDIA_DIR, SCREENSHOT_DIR
from backend.core.device_manager import DeviceManager
from backend.core.mobile_driver import driver_xhs_app_id, driver_youtube_app_id
from backend.core.virtual_device import VirtualDeviceSession
from backend.database import get_db, get_session
from backend.models.orm import (
    AppSetting,
    BrowseExecutionAudit,
    BrowseRule,
    Device,
    DmRule,
    IntentRule,
    NoteLinkMapping,
    PendingNote,
    PublishBrowseLog,
    PublishTask,
    RepliedRecord,
    RhythmSessionLog,
    SafeWordReplacement,
)
from backend.models.schemas import (
    ApiStatusResponse,
    AppSettingUpdate,
    BrowseRuleIn,
    BrowseRuleRunRequest,
    DeviceUpdate,
    DmRuleIn,
    FreeBrowseStartRequest,
    FreeBrowseStopRequest,
    GroupCommandRequest,
    IntentRuleIn,
    InteractionSyncRequest,
    ManualInteractionReplyRequest,
    NoteMappingIn,
    PendingNoteResolveIn,
    PublishBrowseRequest,
    PublishLinkMappingIn,
    PublishRequest,
    PublishTaskUpdateIn,
    ReplySimulateRequest,
    SafeWordIn,
    SpintaxPreviewRequest,
    SwipeRequest,
    TextInputRequest,
    TouchRequest,
)
from backend.services.ai_service import test_ai_connection
from backend.services.spintax import apply_safe_words, render_spintax
from backend.services.webhook import send_webhook_alert


def _iso_utc(dt: datetime | None) -> str | None:
    """Serialize naive SQLite UTC datetimes with explicit UTC offset so browser local time matches."""
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


def create_api_router(manager: DeviceManager, workers: WorkerRegistry, publisher: PublishManager) -> APIRouter:
    router = APIRouter(prefix="/api")

    @router.get("/system/status")
    async def system_status(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        devices = await manager.list_devices_with_stats()
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        today_replies = (
            await db.execute(
                select(func.count(RepliedRecord.id)).where(
                    RepliedRecord.status == "sent", RepliedRecord.created_at >= today_start
                )
            )
        ).scalar_one()
        pending_notes = (
            await db.execute(select(func.count(PendingNote.id)).where(PendingNote.status == "pending"))
        ).scalar_one()
        needs_human = (
            await db.execute(
                select(func.count(RepliedRecord.id)).where(
                    RepliedRecord.status.in_(["needs_human", "paused_captcha"])
                )
            )
        ).scalar_one()
        pending_interactions = (
            await db.execute(
                select(func.count(RepliedRecord.id)).where(
                    RepliedRecord.status.in_(["pending", "needs_human", "paused_captcha"])
                )
            )
        ).scalar_one()
        publish_active_count = (
            await db.execute(
                select(func.count(PublishTask.id)).where(PublishTask.status.in_(["queued", "running", "paused_captcha"]))
            )
        ).scalar_one()
        return {
            "diagnostics": manager.environment_diagnostics(),
            "online_count": sum(1 for d in devices if d["status"] != "offline"),
            "running_count": sum(1 for d in devices if d["status"] == "running"),
            "alert_count": sum(1 for d in devices if d["status"] in ("paused_captcha", "error")),
            "today_replies": today_replies,
            "pending_notes_count": pending_notes,
            "needs_human_count": needs_human,
            "pending_interactions_count": pending_interactions,
            "publish_active_count": publish_active_count,
        }

    # --- Devices & Real-time Screen Control ---

    @router.get("/devices")
    async def list_devices() -> list[dict[str, Any]]:
        return await manager.list_devices_with_stats()

    @router.post("/devices/scan")
    async def scan_devices() -> ApiStatusResponse:
        found = await manager.scan_usb_devices()
        return ApiStatusResponse(ok=True, message=f"扫描完成，在线 USB 设备 {len(found)} 台", data=found)

    @router.post("/devices/virtual")
    async def add_virtual_device(platform: str = Query(default="ios")) -> ApiStatusResponse:
        udid = await manager.spawn_virtual_device(platform=platform)
        return ApiStatusResponse(ok=True, message=f"已添加演示测试设备 {udid}", data={"udid": udid})

    @router.delete("/devices/{udid}")
    async def remove_device(udid: str, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if rt and rt.connection_type == "virtual":
            await workers.stop_device(udid)
            await manager.remove_virtual_device(udid)
            return ApiStatusResponse(ok=True, message="演示设备已移除")
        dev = await db.get(Device, udid)
        if not dev:
            raise HTTPException(status_code=404, detail="设备不存在")
        await workers.stop_device(udid)
        await manager._teardown_runtime(udid)
        await db.delete(dev)
        await db.commit()
        return ApiStatusResponse(ok=True, message="设备记录已删除")

    @router.patch("/devices/{udid}")
    async def update_device(udid: str, body: DeviceUpdate, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        dev = await db.get(Device, udid)
        if not dev:
            raise HTTPException(status_code=404, detail="设备不存在")
        for k, v in body.model_dump(exclude_none=True).items():
            setattr(dev, k, v)
        await db.commit()
        await db.refresh(dev)
        return {"ok": True, "udid": dev.udid}

    @router.post("/devices/{udid}/launch-wda")
    async def launch_wda(udid: str) -> ApiStatusResponse:
        ok, msg = await manager.launch_wda_for_device(udid)
        return ApiStatusResponse(ok=ok, message=msg)

    @router.post("/devices/{udid}/worker/start")
    async def start_worker(udid: str) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if not rt:
            raise HTTPException(status_code=400, detail="设备离线，无法启动值守")
        await workers.start_device(udid)
        return ApiStatusResponse(ok=True, message="已启动无人值守回复")

    @router.post("/devices/{udid}/worker/stop")
    async def stop_worker(udid: str) -> ApiStatusResponse:
        await workers.stop_device(udid)
        return ApiStatusResponse(ok=True, message="已暂停值守")

    @router.post("/devices/{udid}/worker/clear-cooldown")
    async def clear_worker_cooldown(udid: str, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        dev = await db.get(Device, udid)
        if not dev:
            raise HTTPException(status_code=404, detail="设备不存在")
        dev.reply_cooldown_until = None
        await db.commit()
        return ApiStatusResponse(ok=True, message="已解除该设备的评论风控静默冷却")

    @router.post("/devices/{udid}/tap")
    async def tap_device(udid: str, body: TouchRequest) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if not rt:
            raise HTTPException(status_code=404, detail="设备未在线")
        if rt.connection_type == "usb" and not rt.wda_ready:
            raise HTTPException(status_code=400, detail="设备控制通道未就绪，请先连接 ADB 或启动 WDA")
        await rt.driver.tap_norm(body.x, body.y, jitter=False)
        return ApiStatusResponse(ok=True)

    @router.post("/devices/{udid}/swipe")
    async def swipe_device(udid: str, body: SwipeRequest) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if not rt:
            raise HTTPException(status_code=404, detail="设备未在线")
        if rt.connection_type == "usb" and not rt.wda_ready:
            raise HTTPException(status_code=400, detail="设备控制通道未就绪，请先连接 ADB 或启动 WDA")
        await rt.driver.swipe_norm(body.from_x, body.from_y, body.to_x, body.to_y, duration_ms=body.duration_ms)
        return ApiStatusResponse(ok=True)

    @router.post("/devices/{udid}/input")
    async def input_device_text(udid: str, body: TextInputRequest) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if not rt:
            raise HTTPException(status_code=404, detail="设备未在线")
        if rt.connection_type == "usb" and not rt.wda_ready:
            raise HTTPException(status_code=400, detail="设备控制通道未就绪，请先连接 ADB 或启动 WDA")
        await rt.driver.input_text(body.text, submit=body.submit)
        return ApiStatusResponse(ok=True)

    @router.post("/devices/{udid}/launch-xhs")
    async def launch_xhs(udid: str) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if not rt:
            raise HTTPException(status_code=404, detail="设备未在线")
        if rt.connection_type == "usb" and not rt.wda_ready:
            raise HTTPException(status_code=400, detail="设备控制通道未就绪，请先连接 ADB 或启动 WDA")
        await rt.driver.launch_app(driver_xhs_app_id(rt.driver))
        return ApiStatusResponse(ok=True, message="已拉起小红书")

    @router.post("/devices/{udid}/launch-youtube")
    async def launch_youtube(udid: str) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if not rt:
            raise HTTPException(status_code=404, detail="设备未在线")
        if rt.connection_type == "usb" and not rt.wda_ready:
            raise HTTPException(status_code=400, detail="设备控制通道未就绪，请先连接 ADB 或启动 WDA")
        await rt.driver.launch_app(driver_youtube_app_id(rt.driver))
        return ApiStatusResponse(ok=True, message="已拉起 YouTube")

    @router.post("/devices/{udid}/home")
    async def home_device(udid: str) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if not rt:
            raise HTTPException(status_code=404, detail="设备未在线")
        if rt.connection_type == "usb" and not rt.wda_ready:
            raise HTTPException(status_code=400, detail="设备控制通道未就绪，请先连接 ADB 或启动 WDA")
        await rt.driver.press_home()
        return ApiStatusResponse(ok=True)

    @router.post("/devices/{udid}/demo/captcha")
    async def demo_trigger_captcha(udid: str) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if not rt or not isinstance(rt.driver, VirtualDeviceSession):
            raise HTTPException(status_code=400, detail="仅支持在演示设备上触发")
        rt.driver.trigger_captcha_demo()
        return ApiStatusResponse(ok=True, message="已触发模拟风控滑块弹窗")

    @router.post("/devices/{udid}/demo/reset")
    async def demo_reset_unread(udid: str) -> ApiStatusResponse:
        rt = manager.get_runtime(udid)
        if not rt or not isinstance(rt.driver, VirtualDeviceSession):
            raise HTTPException(status_code=400, detail="仅支持在演示设备上重置")
        rt.driver.reset_demo_unread()
        return ApiStatusResponse(ok=True, message="已重置模拟未读消息")

    @router.get("/devices/{udid}/screen.jpg")
    async def device_screenshot(udid: str) -> Response:
        rt = manager.get_runtime(udid)
        if not rt:
            raise HTTPException(status_code=404, detail="设备离线")
        try:
            data = await rt.driver.screenshot_bytes()
            return Response(content=data, media_type="image/jpeg")
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"截图失败: {exc}") from exc

    @router.get("/devices/{udid}/stream.mjpeg")
    async def device_stream(
        udid: str,
        request: Request,
        fps: int = Query(default=6, ge=1, le=30),
    ) -> StreamingResponse:
        rt = manager.get_runtime(udid)
        if not rt:
            raise HTTPException(status_code=404, detail="设备离线")
        if rt.connection_type == "usb" and not rt.wda_ready:
            raise HTTPException(status_code=503, detail="设备控制通道尚未就绪")

        # Cap Android ADB screencap FPS server-side to protect USB bandwidth and automation latency
        effective_fps = min(fps, 3) if rt.platform == "android" else fps
        interval = 1.0 / max(1, effective_fps)

        async def _frame_gen():
            while True:
                if await request.is_disconnected():
                    break
                current_rt = manager.get_runtime(udid)
                if not current_rt or (current_rt.connection_type == "usb" and not current_rt.wda_ready):
                    break
                try:
                    frame = await current_rt.driver.screenshot_bytes()
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
                    )
                except Exception:
                    await asyncio.sleep(0.5)
                await asyncio.sleep(interval)

        return StreamingResponse(_frame_gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    @router.post("/group/command")
    async def group_command(body: GroupCommandRequest) -> ApiStatusResponse:
        if body.action == "start_worker":
            started = 0
            for udid in body.udids:
                rt = manager.get_runtime(udid)
                if rt and rt.wda_ready:
                    await workers.start_device(udid)
                    started += 1
            return ApiStatusResponse(ok=True, message=f"已批量启动 {started} 台就绪设备")
        if body.action == "stop_worker":
            for udid in body.udids:
                await workers.stop_device(udid)
            return ApiStatusResponse(ok=True, message=f"已批量暂停 {len(body.udids)} 台设备")

        res = await manager.execute_group_action(
            udids=body.udids, action=body.action, x=body.x, y=body.y, jitter=body.jitter
        )
        return ApiStatusResponse(ok=True, message="群控指令已下发", data=res)

    # --- Intent Rules ---

    @router.get("/rules")
    async def list_rules(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
        rows = (await db.execute(select(IntentRule).order_by(IntentRule.priority.asc(), IntentRule.id.asc()))).scalars().all()
        return [
            {
                "id": r.id,
                "name": r.name,
                "intent_type": r.intent_type,
                "keywords": r.keywords,
                "exclude_keywords": r.exclude_keywords,
                "template": r.template,
                "like_comment": r.like_comment,
                "priority": r.priority,
                "enabled": r.enabled,
                "group_scope": r.group_scope,
            }
            for r in rows
        ]

    @router.post("/rules")
    async def create_rule(body: IntentRuleIn, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        row = IntentRule(**body.model_dump())
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return {"id": row.id, "ok": True}

    @router.patch("/rules/{rule_id}")
    async def update_rule(rule_id: int, body: IntentRuleIn, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(IntentRule, rule_id)
        if not row:
            raise HTTPException(status_code=404, detail="规则不存在")
        for k, v in body.model_dump().items():
            setattr(row, k, v)
        await db.commit()
        return ApiStatusResponse(ok=True, message="规则已更新")

    @router.delete("/rules/{rule_id}")
    async def delete_rule(rule_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(IntentRule, rule_id)
        if not row:
            raise HTTPException(status_code=404, detail="规则不存在")
        await db.delete(row)
        await db.commit()
        return ApiStatusResponse(ok=True)

    # --- Note Link Mappings & Pending Notes Pool ---

    @router.get("/note-mappings")
    async def list_mappings(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
        rows = (await db.execute(select(NoteLinkMapping).order_by(NoteLinkMapping.id.desc()))).scalars().all()
        return [
            {
                "id": m.id,
                "note_title_keyword": m.note_title_keyword,
                "item_keywords": m.item_keywords,
                "reply_template": m.reply_template,
                "dm_guide_text": m.dm_guide_text,
                "album_photo_index": m.album_photo_index,
                "enabled": m.enabled,
                "hit_count": m.hit_count,
            }
            for m in rows
        ]

    @router.post("/note-mappings")
    async def create_mapping(body: NoteMappingIn, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        row = NoteLinkMapping(**body.model_dump())
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return {"id": row.id, "ok": True}

    @router.patch("/note-mappings/{mapping_id}")
    async def update_mapping(mapping_id: int, body: NoteMappingIn, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(NoteLinkMapping, mapping_id)
        if not row:
            raise HTTPException(status_code=404, detail="映射不存在")
        for k, v in body.model_dump().items():
            setattr(row, k, v)
        await db.commit()
        return ApiStatusResponse(ok=True)

    @router.delete("/note-mappings/{mapping_id}")
    async def delete_mapping(mapping_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(NoteLinkMapping, mapping_id)
        if not row:
            raise HTTPException(status_code=404, detail="映射不存在")
        await db.delete(row)
        await db.commit()
        return ApiStatusResponse(ok=True)

    @router.get("/pending-notes")
    async def list_pending_notes(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
        rows = (
            await db.execute(
                select(PendingNote).where(PendingNote.status == "pending").order_by(PendingNote.created_at.desc())
            )
        ).scalars().all()
        return [
            {
                "id": p.id,
                "note_fingerprint": p.note_fingerprint,
                "note_title": p.note_title,
                "sample_comment": p.sample_comment,
                "screenshot_path": p.screenshot_path,
                "device_udid": p.device_udid,
                "status": p.status,
                "created_at": p.created_at.isoformat(),
            }
            for p in rows
        ]

    @router.post("/pending-notes/{pending_id}/resolve")
    async def resolve_pending_note(
        pending_id: int, body: PendingNoteResolveIn, db: AsyncSession = Depends(get_db)
    ) -> ApiStatusResponse:
        pending = await db.get(PendingNote, pending_id)
        if not pending:
            raise HTTPException(status_code=404, detail="待完善笔记不存在")
        db.add(NoteLinkMapping(**body.model_dump(), enabled=True))
        pending.status = "resolved"
        pending.resolved_at = datetime.now(timezone.utc)
        await db.commit()
        return ApiStatusResponse(ok=True, message="已补录单品链接并加入映射库")

    @router.post("/pending-notes/{pending_id}/ignore")
    async def ignore_pending_note(pending_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        pending = await db.get(PendingNote, pending_id)
        if not pending:
            raise HTTPException(status_code=404, detail="记录不存在")
        pending.status = "ignored"
        await db.commit()
        return ApiStatusResponse(ok=True)

    # --- DM Rules & Safe Words ---

    @router.get("/dm-rules")
    async def list_dm_rules(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
        rows = (await db.execute(select(DmRule).order_by(DmRule.priority.asc()))).scalars().all()
        return [
            {
                "id": r.id,
                "name": r.name,
                "keywords": r.keywords,
                "reply_text": r.reply_text,
                "album_photo_index": r.album_photo_index,
                "priority": r.priority,
                "enabled": r.enabled,
            }
            for r in rows
        ]

    @router.post("/dm-rules")
    async def create_dm_rule(body: DmRuleIn, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        row = DmRule(**body.model_dump())
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return {"id": row.id, "ok": True}

    @router.delete("/dm-rules/{rule_id}")
    async def delete_dm_rule(rule_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(DmRule, rule_id)
        if row:
            await db.delete(row)
            await db.commit()
        return ApiStatusResponse(ok=True)

    @router.get("/safe-words")
    async def list_safe_words(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
        rows = (await db.execute(select(SafeWordReplacement).order_by(SafeWordReplacement.id.asc()))).scalars().all()
        return [
            {
                "id": w.id,
                "risky_word": w.risky_word,
                "safe_variants": w.safe_variants,
                "action": w.action,
                "enabled": w.enabled,
            }
            for w in rows
        ]

    @router.post("/safe-words")
    async def create_safe_word(body: SafeWordIn, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        row = SafeWordReplacement(**body.model_dump())
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return {"id": row.id, "ok": True}

    @router.delete("/safe-words/{word_id}")
    async def delete_safe_word(word_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(SafeWordReplacement, word_id)
        if row:
            await db.delete(row)
            await db.commit()
        return ApiStatusResponse(ok=True)

    # --- Settings & Interactive Testers ---

    @router.get("/settings")
    async def get_settings(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        s = await db.get(AppSetting, 1)
        if not s:
            s = AppSetting(id=1)
        return {
            "reply_engine_mode": s.reply_engine_mode,
            "ai_enabled": s.ai_enabled,
            "ai_base_url": s.ai_base_url,
            "ai_api_key_masked": f"{s.ai_api_key[:6]}***" if len(s.ai_api_key) > 6 else ("已配置" if s.ai_api_key else ""),
            "has_api_key": bool(s.ai_api_key.strip()),
            "ai_model": s.ai_model,
            "ai_system_prompt": s.ai_system_prompt,
            "ai_use_vision": s.ai_use_vision,
            "hourly_limit": s.hourly_limit,
            "daily_limit": s.daily_limit,
            "min_delay_sec": s.min_delay_sec,
            "max_delay_sec": s.max_delay_sec,
            "single_user_per_note_limit": s.single_user_per_note_limit,
            "praise_like_only_pct": int(getattr(s, "praise_like_only_pct", 60) or 0),
            "reply_dedup_similarity_pct": int(getattr(s, "reply_dedup_similarity_pct", 70) or 70),
            "risk_cooldown_minutes": int(getattr(s, "risk_cooldown_minutes", 120) or 120),
            "comment_detail_entry_pct": int(getattr(s, "comment_detail_entry_pct", 35) or 0),
            "public_comment_block_offplatform": bool(getattr(s, "public_comment_block_offplatform", True)),
            "high_intent_keywords": s.high_intent_keywords,
            "webhook_url": s.webhook_url,
            "webhook_enabled": s.webhook_enabled,
            "spintax_vars_json": s.spintax_vars_json,
            "recent_publish_browse_enabled": bool(s.recent_publish_browse_enabled),
            "recent_publish_window_minutes": int(s.recent_publish_window_minutes or 10),
            "recent_publish_browse_target": int(s.recent_publish_browse_target or 2),
            "recent_publish_min_stay_sec": int(s.recent_publish_min_stay_sec or 6),
            "recent_publish_max_stay_sec": int(s.recent_publish_max_stay_sec or 18),
            "daily_rhythm_enabled": bool(s.daily_rhythm_enabled),
            "curfew_start": s.curfew_start or "00:00",
            "curfew_end": s.curfew_end or "10:00",
            "daily_publish_limit": int(s.daily_publish_limit or 2),
            "golden_slot_1_enabled": bool(getattr(s, "golden_slot_1_enabled", True)),
            "golden_slot_1_start": s.golden_slot_1_start or "12:05",
            "golden_slot_1_end": s.golden_slot_1_end or "13:15",
            "golden_slot_1_weight": int(getattr(s, "golden_slot_1_weight", 35) or 35),
            "golden_slot_2_enabled": bool(getattr(s, "golden_slot_2_enabled", True)),
            "golden_slot_2_start": s.golden_slot_2_start or "18:45",
            "golden_slot_2_end": s.golden_slot_2_end or "20:30",
            "golden_slot_2_weight": int(getattr(s, "golden_slot_2_weight", 45) or 45),
            "golden_slot_3_enabled": bool(getattr(s, "golden_slot_3_enabled", True)),
            "golden_slot_3_start": getattr(s, "golden_slot_3_start", None) or "06:15",
            "golden_slot_3_end": getattr(s, "golden_slot_3_end", None) or "06:50",
            "golden_slot_3_weight": int(getattr(s, "golden_slot_3_weight", 20) or 20),
            "golden_slot_3_allow_curfew_wake": bool(getattr(s, "golden_slot_3_allow_curfew_wake", True)),
            "golden_slot_pick_mode": getattr(s, "golden_slot_pick_mode", None) or "weighted_random",
            "golden_in_window_random": bool(getattr(s, "golden_in_window_random", True)),
            "golden_strict_window_guard": bool(getattr(s, "golden_strict_window_guard", True)),
            "publish_min_gap_minutes": int(getattr(s, "publish_min_gap_minutes", 90) or 0),
            "publish_pre_lock_minutes": int(getattr(s, "publish_pre_lock_minutes", 8) or 8),
            "browse_min_minutes": int(s.browse_min_minutes or 4),
            "browse_max_minutes": int(s.browse_max_minutes or 10),
            "daily_browse_sessions_limit": int(s.daily_browse_sessions_limit or 5),
            "rest_min_minutes": int(s.rest_min_minutes or 45),
            "rest_max_minutes": int(s.rest_max_minutes or 135),
            "publish_hold_for_golden_window": bool(s.publish_hold_for_golden_window),
            "cold_exit_probability_pct": int(getattr(s, "cold_exit_probability_pct", 25) or 0),
            "weekend_offset_minutes": int(getattr(s, "weekend_offset_minutes", 45) or 0),
            "fragment_reply_in_rhythm": bool(getattr(s, "fragment_reply_in_rhythm", True)),
            "multi_device_stagger_minutes": int(getattr(s, "multi_device_stagger_minutes", 20) or 0),
            "humanize_typing_enabled": bool(getattr(s, "humanize_typing_enabled", True)),
            "publish_media_perturb_enabled": bool(getattr(s, "publish_media_perturb_enabled", True)),
            "publish_media_dedup_enabled": bool(getattr(s, "publish_media_dedup_enabled", True)),
            "publish_precheck_enabled": bool(getattr(s, "publish_precheck_enabled", True)),
            "publish_pre_warmup_enabled": bool(getattr(s, "publish_pre_warmup_enabled", True)),
            "publish_shuffle_tags": bool(getattr(s, "publish_shuffle_tags", True)),
        }

    @router.patch("/settings")
    async def update_settings(body: AppSettingUpdate, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        s = await db.get(AppSetting, 1)
        if not s:
            s = AppSetting(id=1)
            db.add(s)
        for k, v in body.model_dump(exclude_none=True).items():
            # Preserve existing key if user submits empty mask
            if k == "ai_api_key" and v == "":
                continue
            setattr(s, k, v)
        await db.commit()
        return ApiStatusResponse(ok=True, message="全局配置已保存")

    @router.post("/tools/spintax-preview")
    async def spintax_preview(body: SpintaxPreviewRequest, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        s = await db.get(AppSetting, 1)
        vars_dict = dict(DEFAULT_SPINTAX_VARS)
        if s and s.spintax_vars_json:
            try:
                vars_dict.update(json.loads(s.spintax_vars_json))
            except Exception:
                pass
        if body.spintax_vars:
            vars_dict.update(body.spintax_vars)

        safe_rules = (
            await db.execute(select(SafeWordReplacement).where(SafeWordReplacement.enabled.is_(True)))
        ).scalars().all()

        samples: list[dict[str, Any]] = []
        for _ in range(body.count):
            rendered = render_spintax(body.template, vars_dict)
            blocked = False
            triggered: list[str] = []
            if body.apply_safe_words:
                rendered, blocked, triggered = apply_safe_words(rendered, safe_rules)
            samples.append({"text": rendered, "blocked": blocked, "replaced_words": triggered})
        return {"samples": samples}

    @router.post("/tools/simulate-reply")
    async def simulate_reply(body: ReplySimulateRequest, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        dummy_device = Device(udid="SIM-TEST", alias="策略沙盒测试", group_name="all", auto_like=True)
        decision = await decide_reply(
            db,
            device=dummy_device,
            channel=body.channel,
            note_title=body.note_title,
            user_name=body.user_name,
            comment_text=body.comment_text,
            check_dedup=False,
        )
        await db.rollback()  # Do not persist pending notes during dry-run simulation
        return {
            "action": decision.action,
            "intent_type": decision.intent_type,
            "reply_text": decision.reply_text,
            "match_source": decision.match_source,
            "like_comment": decision.like_comment,
            "reason": decision.reason,
        }

    @router.post("/tools/test-ai")
    async def test_ai_endpoint(payload: dict[str, str], db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        s = await db.get(AppSetting, 1)
        base_url = payload.get("ai_base_url") or (s.ai_base_url if s else "")
        api_key = payload.get("ai_api_key") or (s.ai_api_key if s else "")
        model = payload.get("ai_model") or (s.ai_model if s else "")
        system_prompt = payload.get("ai_system_prompt") or (s.ai_system_prompt if s else "")
        sample_comment = payload.get("sample_comment") or ""
        ok, msg = await test_ai_connection(
            base_url,
            api_key,
            model,
            system_prompt=system_prompt,
            sample_comment=sample_comment,
        )
        return ApiStatusResponse(ok=ok, message=msg)

    @router.post("/tools/test-webhook")
    async def test_webhook_endpoint(payload: dict[str, str], db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        s = await db.get(AppSetting, 1)
        url = payload.get("webhook_url") or (s.webhook_url if s else "")
        ok, msg = await send_webhook_alert(url, "AI穿搭群控告警测试", "这是一条测试通知：遇到滑块验证码或商务合作评论时会向此地址发送告警。")
        return ApiStatusResponse(ok=ok, message=msg)

    # --- Logs, Export & Screenshots ---

    @router.get("/logs")
    async def list_logs(
        udid: str = "",
        status: str = "",
        channel: str = "",
        limit: int = Query(default=100, ge=1, le=500),
        db: AsyncSession = Depends(get_db),
    ) -> list[dict[str, Any]]:
        stmt = select(RepliedRecord).order_by(RepliedRecord.created_at.desc()).limit(limit)
        if udid:
            stmt = stmt.where(RepliedRecord.device_udid == udid)
        if status:
            stmt = stmt.where(RepliedRecord.status == status)
        if channel:
            stmt = stmt.where(RepliedRecord.channel == channel)
        rows = (await db.execute(stmt)).scalars().all()
        return [
            {
                "id": r.id,
                "device_udid": r.device_udid,
                "channel": r.channel,
                "note_title": r.note_title,
                "user_name": r.user_name,
                "comment_text": r.comment_text,
                "intent_type": r.intent_type,
                "reply_text": r.reply_text,
                "match_source": r.match_source,
                "status": r.status,
                "fail_reason": r.fail_reason or "",
                "like_sent": bool(r.like_sent),
                "screenshot_path": r.screenshot_path,
                "created_at": _iso_utc(r.created_at),
                "replied_at": _iso_utc(r.replied_at),
            }
            for r in rows
        ]

    # --- Note Interactions (Grouped Comments & Replies) ---

    @router.get("/interactions/notes")
    async def list_note_interactions(
        device_udid: str = "",
        channel: str = "",
        status: str = "",
        q: str = "",
        db: AsyncSession = Depends(get_db),
    ) -> list[dict[str, Any]]:
        stmt = select(RepliedRecord).order_by(RepliedRecord.created_at.desc()).limit(500)
        if device_udid:
            stmt = stmt.where(RepliedRecord.device_udid == device_udid)
        if channel:
            stmt = stmt.where(RepliedRecord.channel == channel)
        if status == "pending_all":
            stmt = stmt.where(RepliedRecord.status.in_(["pending", "needs_human", "paused_captcha", "failed"]))
        elif status:
            stmt = stmt.where(RepliedRecord.status == status)
        rows = (await db.execute(stmt)).scalars().all()

        # Map (device_udid, title) -> first media preview URL, plus per-device harvested profile note covers
        pub_rows = (
            await db.execute(select(PublishTask).order_by(PublishTask.created_at.desc()).limit(200))
        ).scalars().all()
        cover_by_dev_title: dict[tuple[str, str], str] = {}
        cover_by_title: dict[str, str] = {}
        for p in pub_rows:
            tkey = (p.title or "").strip()
            if not tkey:
                continue
            ser = _serialize_publish_task(p)
            if ser["media_urls"]:
                cover_by_dev_title.setdefault((p.device_udid, tkey), ser["media_urls"][0])
                cover_by_title.setdefault(tkey, ser["media_urls"][0])
        note_cover_dir = SCREENSHOT_DIR.parent / "note_covers"
        cover_by_safe_udid_title: dict[tuple[str, str], str] = {}
        for idx_file in note_cover_dir.glob("index_*.json") if note_cover_dir.exists() else []:
            safe_u = idx_file.stem[len("index_") :]
            try:
                entries = json.loads(idx_file.read_text(encoding="utf-8"))
                for tkey, fname in entries.items():
                    if tkey and (note_cover_dir / fname).exists():
                        url = f"/api/note-covers/{fname}"
                        cover_by_safe_udid_title.setdefault((safe_u, tkey), url)
                        cover_by_title.setdefault(tkey, url)
            except Exception:
                pass

        kw = q.strip().lower()
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            if kw:
                hay = f"{r.note_title} {r.user_name} {r.comment_text} {r.reply_text}".lower()
                if kw not in hay:
                    continue
            fp_key = r.note_fingerprint or r.note_title or "default_note"
            grp_key = (r.device_udid, fp_key)
            if grp_key not in grouped:
                title = r.note_title or "小红书笔记互动"
                t_clean = title.strip()
                safe_u = "".join(ch for ch in (r.device_udid or "") if ch.isalnum() or ch in "_-") or "default"
                cover_url = (
                    cover_by_dev_title.get((r.device_udid, t_clean))
                    or cover_by_safe_udid_title.get((safe_u, t_clean))
                    or cover_by_title.get(t_clean, "")
                )
                grouped[grp_key] = {
                    "note_fingerprint": fp_key,
                    "note_title": title,
                    "cover_url": cover_url,
                    "device_udid": r.device_udid,
                    "total_count": 0,
                    "sent_count": 0,
                    "pending_count": 0,
                    "skipped_count": 0,
                    "latest_at": _iso_utc(r.created_at),
                    "items": [],
                }
            grp = grouped[grp_key]
            grp["total_count"] += 1
            if r.status == "sent":
                grp["sent_count"] += 1
            elif r.status in ("pending", "needs_human", "paused_captcha", "failed"):
                grp["pending_count"] += 1
            else:
                grp["skipped_count"] += 1
            grp["items"].append(
                {
                    "id": r.id,
                    "device_udid": r.device_udid,
                    "channel": r.channel,
                    "user_name": r.user_name,
                    "comment_text": r.comment_text,
                    "intent_type": r.intent_type,
                    "reply_text": r.reply_text,
                    "match_source": r.match_source,
                    "status": r.status,
                    "fail_reason": r.fail_reason or "",
                    "like_sent": bool(r.like_sent),
                    "screenshot_path": r.screenshot_path,
                    "created_at": _iso_utc(r.created_at),
                    "replied_at": _iso_utc(r.replied_at),
                }
            )
        return list(grouped.values())

    @router.post("/interactions/sync")
    async def sync_phone_interactions(body: InteractionSyncRequest | None = Body(default=None)) -> dict[str, Any]:
        requested = body.device_udid.strip() if (body and body.device_udid) else ""
        if requested:
            rt_req = manager.get_runtime(requested)
            if rt_req and not rt_req.wda_ready and rt_req.connection_type == "usb":
                await manager.launch_wda_for_device(requested)
            target_udids = [requested]
        else:
            target_udids = [u for u, rt in manager.runtimes.items() if rt.wda_ready]
            if not target_udids:
                usb_unready = [u for u, rt in manager.runtimes.items() if rt.connection_type == "usb"]
                for u in usb_unready:
                    ok_wda, _ = await manager.launch_wda_for_device(u)
                    if ok_wda:
                        target_udids.append(u)
                if not target_udids and usb_unready:
                    raise HTTPException(
                        status_code=400,
                        detail="检测到 USB 手机但通道尚未就绪：iPhone 请解锁并点「启动 WDA」，Android 请允许 USB 调试并点「连接 ADB」",
                    )
        if not target_udids:
            raise HTTPException(status_code=400, detail="当前没有在线且通道就绪的设备")

        mode = body.mode if body else "quick"
        clean_dirty = body.clean_dirty if body else True

        async def _sync_one(u: str) -> dict[str, Any]:
            return await workers.get_or_create(u).sync_visible_comments(
                auto_navigate=True,
                mode=mode,
                clean_dirty=clean_dirty,
            )

        raw_results = await asyncio.gather(*(_sync_one(u) for u in target_udids), return_exceptions=True)

        synced_total = 0
        captured_total = 0
        cleaned_total = 0
        notes_scanned = 0
        last_scene = ""
        scene_label = ""
        device_results: list[dict[str, Any]] = []
        errors: list[str] = []
        for u, res in zip(target_udids, raw_results):
            if isinstance(res, Exception):
                errors.append(f"{u[:8]}: {res}")
                device_results.append({"device_udid": u, "ok": False, "error": str(res)})
                continue
            synced_total += int(res.get("new_count", 0))
            captured_total += int(res.get("captured", 0))
            cleaned_total += int(res.get("cleaned_count", 0))
            notes_scanned += int(res.get("notes_scanned", 0))
            last_scene = str(res.get("scene", ""))
            scene_label = str(res.get("scene_label", last_scene))
            device_results.append({"device_udid": u, "ok": True, **res})

        if errors and len(errors) == len(target_udids):
            raise HTTPException(status_code=400, detail="；".join(errors))

        dev_prefix = f"并发同步 {len(target_udids)} 台设备 · " if len(target_udids) > 1 else ""
        clean_seg = f"，清理异常 {cleaned_total} 条" if cleaned_total else ""
        err_seg = f"（{len(errors)} 台失败：{errors[0]}）" if errors else ""
        if mode == "full":
            msg = f"{dev_prefix}全量对账完成 · 核查 {notes_scanned} 篇笔记，扫描 {captured_total} 条评论，新增待回复 {synced_total} 条{clean_seg}{err_seg}"
        else:
            msg = f"{dev_prefix}已自动定位到 [{scene_label or last_scene}]，识别 {captured_total} 条评论，新增待回复 {synced_total} 条{clean_seg}{err_seg}"
        return {
            "ok": True,
            "mode": mode,
            "scene": last_scene,
            "scene_label": scene_label,
            "notes_scanned": notes_scanned,
            "captured": captured_total,
            "new_count": synced_total,
            "cleaned_count": cleaned_total,
            "device_results": device_results,
            "message": msg,
        }

    @router.post("/interactions/{record_id}/ai-draft")
    async def draft_interaction_reply(record_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        row = await db.get(RepliedRecord, record_id)
        if not row:
            raise HTTPException(status_code=404, detail="互动记录不存在")
        dev = await db.get(Device, row.device_udid) or Device(
            udid=row.device_udid, alias="设备", group_name="all", auto_like=True
        )
        decision = await decide_reply(
            db,
            device=dev,
            channel=row.channel,
            note_title=row.note_title,
            user_name=row.user_name,
            comment_text=row.comment_text,
            check_dedup=False,
        )
        await db.rollback()
        return {
            "ok": True,
            "action": decision.action,
            "intent_type": decision.intent_type,
            "reply_text": decision.reply_text,
            "match_source": decision.match_source,
            "reason": decision.reason,
        }

    @router.post("/interactions/{record_id}/reply")
    async def reply_interaction_record(
        record_id: int, body: ManualInteractionReplyRequest, db: AsyncSession = Depends(get_db)
    ) -> dict[str, Any]:
        row = await db.get(RepliedRecord, record_id)
        if not row:
            raise HTTPException(status_code=404, detail="互动记录不存在")
        reply_text = body.reply_text.strip()
        if body.execute_on_phone:
            ok, msg = await workers.get_or_create(row.device_udid).send_manual_reply_on_phone(row, reply_text)
            if not ok:
                row.status = "failed"
                row.fail_reason = msg[:250]
                row.reply_text = reply_text
                row.match_source = "manual"
                await db.commit()
                await manager.broadcast(
                    "reply_log",
                    {"device_udid": row.device_udid, "record_id": row.id, "status": "failed", "fail_reason": row.fail_reason},
                )
                raise HTTPException(status_code=400, detail=msg)
        row.reply_text = reply_text
        row.status = "sent"
        row.fail_reason = ""
        row.match_source = "manual"
        row.replied_at = datetime.now(timezone.utc)
        await db.commit()
        await manager.broadcast("reply_log", {"device_udid": row.device_udid, "record_id": row.id, "status": "sent"})
        return {"ok": True, "message": "已回复并更新记录"}

    @router.patch("/interactions/{record_id}/status")
    async def update_interaction_status(
        record_id: int, payload: dict[str, str], db: AsyncSession = Depends(get_db)
    ) -> ApiStatusResponse:
        row = await db.get(RepliedRecord, record_id)
        if not row:
            raise HTTPException(status_code=404, detail="互动记录不存在")
        next_status = (payload.get("status") or "").strip()
        if next_status not in {"pending", "sent", "skipped", "needs_human"}:
            raise HTTPException(status_code=400, detail="不支持的状态值")
        row.status = next_status
        await db.commit()
        return ApiStatusResponse(ok=True, message="互动状态已更新")

    @router.post("/interactions/clean-dirty")
    async def clean_dirty_interactions(
        body: InteractionSyncRequest | None = Body(default=None),
        db: AsyncSession = Depends(get_db),
    ) -> dict[str, Any]:
        udid = (body.device_udid or "").strip() if body else ""
        cleaned = await cleanup_dirty_comment_records(db, device_udid=udid)
        return {
            "ok": True,
            "cleaned_count": cleaned,
            "message": f"已清理 {cleaned} 条错乱/自回复/重复异常记录" if cleaned else "未发现需要清理的异常记录",
        }

    @router.delete("/interactions/notes/{note_fingerprint}")
    async def delete_interaction_note_group(
        note_fingerprint: str,
        device_udid: str = "",
        db: AsyncSession = Depends(get_db),
    ) -> dict[str, Any]:
        stmt = delete(RepliedRecord).where(RepliedRecord.note_fingerprint == note_fingerprint)
        if device_udid.strip():
            stmt = stmt.where(RepliedRecord.device_udid == device_udid.strip())
        res = await db.execute(stmt)
        await db.commit()
        deleted = int(res.rowcount or 0)
        if deleted == 0:
            raise HTTPException(status_code=404, detail="该笔记下无互动记录")
        return {
            "ok": True,
            "deleted_count": deleted,
            "message": f"已移除该笔记组下 {deleted} 条本地记录",
        }

    @router.delete("/interactions/{record_id}")
    async def delete_interaction_record(
        record_id: int,
        db: AsyncSession = Depends(get_db),
    ) -> ApiStatusResponse:
        row = await db.get(RepliedRecord, record_id)
        if not row:
            raise HTTPException(status_code=404, detail="互动记录不存在")
        await db.delete(row)
        await db.commit()
        return ApiStatusResponse(ok=True, message="该条互动记录已删除")

    @router.get("/logs/export.csv")
    async def export_logs_csv(db: AsyncSession = Depends(get_db)) -> StreamingResponse:
        rows = (await db.execute(select(RepliedRecord).order_by(RepliedRecord.created_at.desc()).limit(2000))).scalars().all()
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["时间", "设备UDID", "渠道", "笔记标题", "粉丝昵称", "粉丝评论", "意图", "回复内容", "匹配来源", "状态"])
        for r in rows:
            writer.writerow(
                [r.created_at.isoformat(), r.device_udid, r.channel, r.note_title, r.user_name, r.comment_text, r.intent_type, r.reply_text, r.match_source, r.status]
            )
        buf.seek(0)
        return StreamingResponse(
            iter(["\ufeff" + buf.getvalue()]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="xhs_reply_logs.csv"'},
        )

    @router.get("/screenshots/{filename}")
    async def get_screenshot(filename: str) -> Response:
        safe_name = filename.replace("/", "").replace("..", "")
        path = SCREENSHOT_DIR / safe_name
        if not path.exists():
            raise HTTPException(status_code=404, detail="截图不存在")
        return Response(content=path.read_bytes(), media_type="image/jpeg")

    @router.get("/note-covers/{filename}")
    async def get_note_cover(filename: str) -> Response:
        safe_name = filename.replace("/", "").replace("..", "")
        path = SCREENSHOT_DIR.parent / "note_covers" / safe_name
        if not path.exists():
            raise HTTPException(status_code=404, detail="封面图不存在")
        return Response(content=path.read_bytes(), media_type="image/jpeg")

    # --- Automated Publishing API ---

    def _serialize_publish_task(t: PublishTask, *, browse_count: int = 0, window_minutes: int = 10) -> dict[str, Any]:
        raw_paths = json.loads(t.media_paths_json or "[]")
        media_urls: list[str] = []
        media_type = "video" if any(is_video_path(p) for p in raw_paths) else "image"
        cover_url = ""
        for p in raw_paths:
            path_obj = Path(p)
            if path_obj.parent.name and path_obj.name:
                url = f"/api/publish/media/{path_obj.parent.name}/{path_obj.name}"
                media_urls.append(url)
                if not cover_url:
                    if is_video_path(path_obj):
                        cover_obj = path_obj.with_name(f"{path_obj.stem}_cover.jpg")
                        if cover_obj.exists():
                            cover_url = f"/api/publish/media/{path_obj.parent.name}/{cover_obj.name}"
                    else:
                        cover_url = url
        target_platform = getattr(t, "target_platform", "xiaohongshu") or "xiaohongshu"
        youtube_visibility = getattr(t, "youtube_visibility", "public") or "public"
        within_window = False
        if target_platform == "xiaohongshu" and t.status == "completed" and t.mode == "publish" and t.completed_at is not None:
            comp = t.completed_at if t.completed_at.tzinfo else t.completed_at.replace(tzinfo=timezone.utc)
            within_window = (datetime.now(timezone.utc) - comp) <= timedelta(minutes=max(1, window_minutes))
        return {
            "id": t.id,
            "device_udid": t.device_udid,
            "target_platform": target_platform,
            "youtube_visibility": youtube_visibility,
            "title": t.title,
            "content": t.content,
            "tags": json.loads(t.tags_json or "[]"),
            "media_count": len(raw_paths),
            "media_urls": media_urls,
            "media_type": media_type,
            "cover_url": cover_url,
            "mode": t.mode,
            "source": t.source or "api",
            "mark_ai_content": bool(t.mark_ai_content),
            "item_keywords": t.item_keywords or "",
            "reply_template": t.reply_template or "",
            "dm_guide_text": t.dm_guide_text or "",
            "auto_resume_worker": t.auto_resume_worker,
            "status": t.status,
            "progress_message": t.progress_message,
            "error_message": t.error_message,
            "scheduled_at": t.scheduled_at.isoformat() if t.scheduled_at else None,
            "golden_slot_name": getattr(t, "golden_slot_name", "") or "",
            "window_expires_at": t.window_expires_at.isoformat() if getattr(t, "window_expires_at", None) else None,
            "reschedule_count": int(getattr(t, "reschedule_count", 0) or 0),
            "created_at": t.created_at.isoformat(),
            "completed_at": t.completed_at.isoformat() if t.completed_at else None,
            "browse_count": browse_count,
            "within_recent_window": within_window,
        }

    @router.get("/publish/media/{task_key}/{filename}")
    async def get_publish_media(task_key: str, filename: str) -> FileResponse:
        safe_key = task_key.replace("/", "").replace("..", "")
        safe_name = filename.replace("/", "").replace("..", "")
        file_path = PUBLISH_MEDIA_DIR / safe_key / safe_name
        if not file_path.exists() or not file_path.is_file():
            raise HTTPException(status_code=404, detail="媒体文件不存在")
        ext_mime = {
            ".mp4": "video/mp4",
            ".mov": "video/quicktime",
            ".m4v": "video/x-m4v",
            ".webm": "video/webm",
            ".mkv": "video/x-matroska",
            ".avi": "video/x-msvideo",
            ".png": "image/png",
            ".webp": "image/webp",
        }.get(file_path.suffix.lower(), "image/jpeg")
        return FileResponse(path=file_path, media_type=ext_mime)

    @router.post("/publish")
    async def create_publish_task(body: PublishRequest) -> dict[str, Any]:
        try:
            tasks = await publisher.enqueue_publish(body)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"创建发布任务失败: {exc}") from exc
        return {
            "ok": True,
            "message": f"已提交 {len(tasks)} 条发布任务",
            "task_ids": [t.id for t in tasks],
            "tasks": [_serialize_publish_task(t) for t in tasks],
        }

    @router.post("/publish/upload")
    async def create_publish_upload(
        title: str = Form(...),
        content: str = Form(""),
        tags: str = Form(""),
        device_udid: str = Form(""),
        group_name: str = Form(""),
        target_platform: str = Form("xiaohongshu"),
        youtube_visibility: str = Form("public"),
        mode: str = Form("publish"),
        source: str = Form("upload"),
        mark_ai_content: bool = Form(True),
        item_keywords: str = Form(""),
        reply_template: str = Form(""),
        dm_guide_text: str = Form(""),
        auto_resume_worker: bool = Form(True),
        respect_golden_window: bool | None = Form(None),
        files: list[UploadFile] = File(...),
    ) -> dict[str, Any]:
        staging_dir = PUBLISH_MEDIA_DIR / f"_upload_{uuid.uuid4().hex[:10]}"
        encoded_images: list[str] = []
        uploaded_videos: list[str] = []
        try:
            for idx, f in enumerate(files, start=1):
                raw = await f.read()
                if not raw:
                    continue
                fname = (f.filename or "").strip()
                ext = Path(fname).suffix.lower()
                ctype = (f.content_type or "").lower()
                is_vid = (
                    ctype.startswith("video/")
                    or ext in VIDEO_EXTENSIONS
                    or (len(raw) >= 12 and raw[4:8] == b"ftyp")
                )
                if is_vid:
                    staging_dir.mkdir(parents=True, exist_ok=True)
                    vid_ext = ext if ext in VIDEO_EXTENSIONS else ".mp4"
                    dst = staging_dir / f"{idx:02d}{vid_ext}"
                    dst.write_bytes(raw)
                    uploaded_videos.append(str(dst))
                else:
                    mime = ctype if ctype.startswith("image/") else "image/jpeg"
                    encoded_images.append(f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"))
            if not encoded_images and not uploaded_videos:
                raise HTTPException(status_code=400, detail="请至少上传 1 张图片或 1 个视频")
            if encoded_images and uploaded_videos:
                raise HTTPException(status_code=400, detail="暂不支持同时上传图片和视频，请分开发布")
            if len(uploaded_videos) > 1:
                raise HTTPException(status_code=400, detail="视频笔记每次仅支持上传 1 个视频")

            norm_platform = "youtube" if target_platform.strip().lower() == "youtube" else "xiaohongshu"
            norm_vis = youtube_visibility.strip().lower() if youtube_visibility.strip().lower() in ("public", "unlisted", "private") else "public"
            if norm_platform == "youtube" and not uploaded_videos:
                raise HTTPException(status_code=400, detail="YouTube Shorts 发布仅支持上传视频文件（MP4/MOV/M4V/WebM）")

            tag_list = [t.strip() for t in tags.replace("，", ",").split(",") if t.strip()]
            link_mapping = (
                PublishLinkMappingIn(item_keywords=item_keywords, reply_template=reply_template, dm_guide_text=dm_guide_text)
                if (norm_platform == "xiaohongshu" and (item_keywords.strip() or reply_template.strip()))
                else None
            )
            req = PublishRequest(
                device_udid=device_udid.strip() or None,
                group_name=group_name.strip(),
                target_platform=norm_platform,
                youtube_visibility=norm_vis,
                title=title,
                content=content,
                tags=tag_list,
                images=encoded_images,
                videos=uploaded_videos,
                mode="draft" if mode == "draft" else "publish",
                source="ui" if source == "ui" else "upload",
                mark_ai_content=mark_ai_content,
                auto_resume_worker=auto_resume_worker,
                respect_golden_window=respect_golden_window,
                link_mapping=link_mapping,
            )
            try:
                tasks = await publisher.enqueue_publish(req)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

        kind_label = "视频" if uploaded_videos else "图片"
        return {
            "ok": True,
            "message": f"已上传{kind_label}并提交 {len(tasks)} 条发布任务",
            "task_ids": [t.id for t in tasks],
            "tasks": [_serialize_publish_task(t) for t in tasks],
        }

    @router.get("/publish/tasks")
    async def list_publish_tasks(
        device_udid: str = "",
        status: str = "",
        source: str = "",
        target_platform: str = "",
        limit: int = Query(default=50, ge=1, le=200),
        db: AsyncSession = Depends(get_db),
    ) -> list[dict[str, Any]]:
        setting = await db.get(AppSetting, 1)
        window_min = int(setting.recent_publish_window_minutes if setting else 10)
        stmt = select(PublishTask).order_by(PublishTask.created_at.desc()).limit(limit)
        if device_udid:
            stmt = stmt.where(PublishTask.device_udid == device_udid)
        if status:
            stmt = stmt.where(PublishTask.status == status)
        if source:
            stmt = stmt.where(PublishTask.source == source)
        if target_platform:
            stmt = stmt.where(PublishTask.target_platform == target_platform)
        rows = (await db.execute(stmt)).scalars().all()
        task_ids = [r.id for r in rows]
        counts: dict[int, int] = {}
        if task_ids:
            count_rows = (
                await db.execute(
                    select(PublishBrowseLog.publish_task_id, func.count(PublishBrowseLog.id))
                    .where(
                        PublishBrowseLog.publish_task_id.in_(task_ids),
                        PublishBrowseLog.status == "completed",
                    )
                    .group_by(PublishBrowseLog.publish_task_id)
                )
            ).all()
            counts = {tid: int(cnt) for tid, cnt in count_rows}
        return [
            _serialize_publish_task(r, browse_count=counts.get(r.id, 0), window_minutes=window_min)
            for r in rows
        ]

    @router.get("/publish/tasks/{task_id}")
    async def get_publish_task(task_id: int, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        row = await db.get(PublishTask, task_id)
        if not row:
            raise HTTPException(status_code=404, detail="发布任务不存在")
        setting = await db.get(AppSetting, 1)
        window_min = int(setting.recent_publish_window_minutes if setting else 10)
        cnt = (
            await db.execute(
                select(func.count(PublishBrowseLog.id)).where(
                    PublishBrowseLog.publish_task_id == task_id,
                    PublishBrowseLog.status == "completed",
                )
            )
        ).scalar_one()
        return _serialize_publish_task(row, browse_count=int(cnt), window_minutes=window_min)

    @router.get("/publish/browse-logs")
    async def list_publish_browse_logs(
        task_id: int | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        db: AsyncSession = Depends(get_db),
    ) -> list[dict[str, Any]]:
        stmt = select(PublishBrowseLog).order_by(PublishBrowseLog.created_at.desc()).limit(limit)
        if task_id is not None:
            stmt = stmt.where(PublishBrowseLog.publish_task_id == task_id)
        rows = (await db.execute(stmt)).scalars().all()
        return [
            {
                "id": r.id,
                "publish_task_id": r.publish_task_id,
                "note_title": r.note_title,
                "publisher_udid": r.publisher_udid,
                "viewer_udid": r.viewer_udid,
                "entry_path": r.entry_path,
                "dwell_seconds": r.dwell_seconds,
                "image_swipes": r.image_swipes,
                "content_scrolls": r.content_scrolls,
                "status": r.status,
                "detail": r.detail,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]

    @router.post("/publish/tasks/{task_id}/browse")
    async def trigger_publish_browse(
        task_id: int,
        wait: bool = Query(default=False),
        body: PublishBrowseRequest | None = Body(default=None),
    ) -> dict[str, Any]:
        try:
            runs = await publisher.browser.trigger_browse_for_task(
                task_id,
                viewer_udids=body.viewer_udids if body else None,
                wait=wait,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "message": f"已{'完成' if wait else '发起'} {len(runs)} 台设备模拟用户点击浏览",
            "runs": runs,
        }

    @router.post("/publish/browse-recent")
    async def trigger_recent_publish_browse(wait: bool = Query(default=False)) -> dict[str, Any]:
        runs = await publisher.browser.run_due_browse_cycle(
            limit=3,
            wait=wait,
            ignore_enabled=True,
            min_settle_sec=0,
        )
        return {
            "ok": True,
            "message": (
                f"已为最近窗口内发布的内容发起 {len(runs)} 次模拟浏览"
                if runs
                else "最近 10 分钟内暂无待浏览的已发布笔记（或均已达到目标浏览次数）"
            ),
            "runs": runs,
        }

    @router.get("/browse/status")
    async def get_free_browse_status() -> list[dict[str, Any]]:
        return publisher.user_sim.list_sessions()

    @router.post("/browse/start")
    async def start_free_browse(body: FreeBrowseStartRequest) -> dict[str, Any]:
        dur_sec = body.duration_seconds
        if dur_sec is None and body.duration_minutes is not None:
            dur_sec = max(1, round(body.duration_minutes * 60))
        curfew_hint = await _manual_curfew_hint()
        try:
            if body.rule_id is not None:
                sessions, rule = await publisher.user_sim.start_from_rule(
                    body.rule_id,
                    udids=body.udids,
                    duration_seconds=dur_sec,
                    auto_resume_worker=body.auto_resume_worker,
                    is_manual=True,
                )
                return {
                    "ok": True,
                    "message": f"已按规则「{rule.name}」启动 {len(sessions)} 台设备模拟浏览{curfew_hint}",
                    "sessions": sessions,
                }
            final_dur = dur_sec if dur_sec is not None else 600
            sessions = await publisher.user_sim.start_sessions(
                udids=body.udids,
                duration_seconds=final_dur,
                keyword=body.keyword,
                min_stay_sec=body.min_stay_sec,
                max_stay_sec=body.max_stay_sec,
                visit_creator_profiles=body.visit_creator_profiles,
                switch_content_modes=body.switch_content_modes,
                strict_match=body.strict_match,
                auto_resume_worker=body.auto_resume_worker,
                is_manual=True,
                rule_mode=body.rule_mode,
                search_tab=body.search_tab,
                target_channel=body.target_channel,
                content_category=body.content_category,
                match_keywords=body.match_keywords,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "message": f"已启动 {len(sessions)} 台设备模拟真实用户浏览（设定时长 {final_dur} 秒）{curfew_hint}",
            "sessions": sessions,
        }

    # --- Browse Rules (Search / Discover Category / Channel Presets) ---

    async def _manual_curfew_hint() -> str:
        from backend.automation.daily_rhythm import effective_curfew_bounds, is_in_time_window

        async with get_session() as db:
            setting = await db.get(AppSetting, 1) or AppSetting(id=1)
        if not setting.daily_rhythm_enabled:
            return ""
        now_local = datetime.now().astimezone()
        curfew_s, curfew_e = effective_curfew_bounds(now_local, setting)
        if not is_in_time_window(now_local.strftime("%H:%M"), curfew_s, curfew_e):
            return ""
        return f"（当前在作息休眠/宵禁 {curfew_s}~{curfew_e}，已按人工命令放行不被打断）"

    def _serialize_browse_rule(r: BrowseRule) -> dict[str, Any]:
        return {
            "id": r.id,
            "name": r.name,
            "rule_mode": r.rule_mode,
            "search_keywords": r.search_keywords,
            "search_tab": r.search_tab,
            "target_channel": r.target_channel,
            "content_category": r.content_category,
            "match_keywords": r.match_keywords,
            "duration_minutes": int(r.duration_minutes or 6),
            "min_stay_sec": int(r.min_stay_sec or 8),
            "max_stay_sec": int(r.max_stay_sec or 20),
            "visit_creator_profiles": bool(r.visit_creator_profiles),
            "switch_content_modes": bool(r.switch_content_modes),
            "strict_match": bool(getattr(r, "strict_match", False)),
            "weight": int(r.weight or 100),
            "use_in_auto_rhythm": bool(r.use_in_auto_rhythm),
            "enabled": bool(r.enabled),
            "hit_count": int(r.hit_count or 0),
            "created_at": r.created_at.isoformat(),
        }

    @router.get("/browse-rules")
    async def list_browse_rules(db: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
        rows = (
            await db.execute(select(BrowseRule).order_by(BrowseRule.weight.desc(), BrowseRule.id.asc()))
        ).scalars().all()
        return [_serialize_browse_rule(r) for r in rows]

    @router.post("/browse-rules")
    async def create_browse_rule(body: BrowseRuleIn, db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        row = BrowseRule(**body.model_dump())
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return {"ok": True, "id": row.id, "rule": _serialize_browse_rule(row)}

    @router.patch("/browse-rules/{rule_id}")
    async def update_browse_rule(
        rule_id: int, body: BrowseRuleIn, db: AsyncSession = Depends(get_db)
    ) -> dict[str, Any]:
        row = await db.get(BrowseRule, rule_id)
        if not row:
            raise HTTPException(status_code=404, detail="浏览规则不存在")
        for k, v in body.model_dump().items():
            setattr(row, k, v)
        await db.commit()
        await db.refresh(row)
        return {"ok": True, "message": "浏览规则已更新", "rule": _serialize_browse_rule(row)}

    @router.delete("/browse-rules/{rule_id}")
    async def delete_browse_rule(rule_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(BrowseRule, rule_id)
        if not row:
            raise HTTPException(status_code=404, detail="浏览规则不存在")
        await db.delete(row)
        await db.commit()
        return ApiStatusResponse(ok=True, message="浏览规则已删除")

    @router.post("/browse-rules/{rule_id}/run")
    async def run_browse_rule(
        rule_id: int,
        body: BrowseRuleRunRequest | None = Body(default=None),
    ) -> dict[str, Any]:
        req = body or BrowseRuleRunRequest()
        curfew_hint = await _manual_curfew_hint()
        try:
            sessions, rule = await publisher.user_sim.start_from_rule(
                rule_id,
                udids=req.udids,
                duration_seconds=req.duration_seconds,
                auto_resume_worker=req.auto_resume_worker,
                is_manual=True,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "message": f"已按规则「{rule.name}」在 {len(sessions)} 台设备启动模拟浏览{curfew_hint}",
            "sessions": sessions,
            "rule": _serialize_browse_rule(rule),
        }

    @router.post("/browse/stop")
    async def stop_free_browse(body: FreeBrowseStopRequest | None = Body(default=None)) -> dict[str, Any]:
        sessions = await publisher.user_sim.stop_sessions(body.udids if body and body.udids else None)
        return {
            "ok": True,
            "message": f"已停止 {len(sessions)} 台设备的模拟浏览",
            "sessions": sessions,
        }

    def _serialize_browse_audit(a: BrowseExecutionAudit) -> dict[str, Any]:
        def _safe_list(raw: str) -> list[Any]:
            try:
                parsed = json.loads(raw or "[]")
                return parsed if isinstance(parsed, list) else []
            except Exception:
                return []

        checked_total = int(a.matched_notes_count or 0) + int(a.off_topic_notes_count or 0)
        match_rate = round(100.0 * int(a.matched_notes_count or 0) / checked_total, 1) if checked_total > 0 else 100.0
        return {
            "id": a.id,
            "device_udid": a.device_udid,
            "rule_id": a.rule_id,
            "rule_name": a.rule_name,
            "rule_mode": a.rule_mode,
            "is_manual": bool(a.is_manual),
            "strict_match": bool(a.strict_match),
            "expected_target": a.expected_target,
            "target_verified": bool(a.target_verified),
            "verification_note": a.verification_note,
            "status": a.status,
            "duration_seconds": int(a.duration_seconds or 0),
            "notes_viewed": int(a.notes_viewed or 0),
            "matched_notes_count": int(a.matched_notes_count or 0),
            "off_topic_notes_count": int(a.off_topic_notes_count or 0),
            "match_rate_pct": match_rate,
            "fallback_clicks_count": int(a.fallback_clicks_count or 0),
            "drift_repairs_count": int(a.drift_repairs_count or 0),
            "ad_skipped_count": int(a.ad_skipped_count or 0),
            "creators_visited": int(a.creators_visited or 0),
            "channel_switches": int(a.channel_switches or 0),
            "entries": _safe_list(a.entries_json),
            "timeline": _safe_list(a.timeline_json),
            "screenshot_urls": _safe_list(a.screenshot_paths_json),
            "started_at": a.started_at.isoformat(),
            "ended_at": a.ended_at.isoformat() if a.ended_at else None,
        }

    @router.get("/browse-audits")
    async def list_browse_audits(
        rule_id: int | None = Query(default=None),
        udid: str = Query(default=""),
        limit: int = Query(default=15, ge=1, le=50),
        db: AsyncSession = Depends(get_db),
    ) -> list[dict[str, Any]]:
        stmt = select(BrowseExecutionAudit).order_by(BrowseExecutionAudit.id.desc()).limit(limit)
        if rule_id is not None:
            stmt = stmt.where(BrowseExecutionAudit.rule_id == rule_id)
        if udid.strip():
            stmt = stmt.where(BrowseExecutionAudit.device_udid == udid.strip())
        rows = (await db.execute(stmt)).scalars().all()
        return [_serialize_browse_audit(a) for a in rows]

    # --- Daily Rhythm, Night Curfew & Golden Publish Windows ---

    @router.get("/rhythm/status")
    async def get_daily_rhythm_status(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        from backend.automation.daily_rhythm import effective_curfew_bounds, is_in_time_window, to_local, today_local_bounds_utc

        setting = await db.get(AppSetting, 1) or AppSetting(id=1)
        now_local = datetime.now().astimezone()
        start_utc, end_utc = today_local_bounds_utc(now_local)

        today_logs = (
            await db.execute(
                select(RhythmSessionLog)
                .where(RhythmSessionLog.started_at >= start_utc)
                .order_by(RhythmSessionLog.started_at.desc())
            )
        ).scalars().all()
        today_pubs = (
            await db.execute(
                select(PublishTask)
                .where(
                    PublishTask.mode == "publish",
                    PublishTask.created_at >= start_utc - timedelta(days=1),
                )
                .order_by(PublishTask.created_at.desc())
            )
        ).scalars().all()

        today_slot_pubs = [
            p
            for p in today_pubs
            if p.status in ("queued", "running", "completed")
            and to_local(p.scheduled_at or p.completed_at or p.created_at).date() == now_local.date()
        ]
        durations = [lg.duration_seconds for lg in today_logs if lg.duration_seconds > 0]
        avg_min = round((sum(durations) / len(durations)) / 60.0, 1) if durations else 0.0
        curfew_s, curfew_e = effective_curfew_bounds(now_local, setting)
        in_curfew = bool(
            setting.daily_rhythm_enabled
            and is_in_time_window(now_local.strftime("%H:%M"), curfew_s, curfew_e)
        )

        return {
            "daily_rhythm_enabled": bool(setting.daily_rhythm_enabled),
            "in_curfew": in_curfew,
            "curfew_start": curfew_s,
            "curfew_end": setting.curfew_end or "10:00",
            "effective_curfew_end": curfew_e,
            "daily_publish_limit": int(setting.daily_publish_limit or 2),
            "published_or_queued_today": len(today_slot_pubs),
            "golden_slot_pick_mode": getattr(setting, "golden_slot_pick_mode", None) or "weighted_random",
            "golden_in_window_random": bool(getattr(setting, "golden_in_window_random", True)),
            "golden_strict_window_guard": bool(getattr(setting, "golden_strict_window_guard", True)),
            "golden_slots": [
                {
                    "key": sl.slot_key,
                    "name": sl.name,
                    "start": sl.start_hm,
                    "end": sl.end_hm,
                    "weight": sl.weight,
                    "allow_curfew_wake": sl.allow_curfew_wake,
                }
                for sl in get_golden_slots(setting)
            ],
            "browse_min_minutes": int(setting.browse_min_minutes or 4),
            "browse_max_minutes": int(setting.browse_max_minutes or 10),
            "daily_browse_sessions_limit": int(setting.daily_browse_sessions_limit or 5),
            "rest_min_minutes": int(setting.rest_min_minutes or 45),
            "rest_max_minutes": int(setting.rest_max_minutes or 135),
            "sessions_today": len(today_logs),
            "avg_browse_minutes": avg_min,
            "plans": [p.to_dict() for p in publisher.rhythm.plans.values()],
            "logs": [
                {
                    "id": lg.id,
                    "device_udid": lg.device_udid,
                    "session_type": lg.session_type,
                    "related_publish_task_id": lg.related_publish_task_id,
                    "duration_seconds": lg.duration_seconds,
                    "notes_viewed": lg.notes_viewed,
                    "creators_visited": lg.creators_visited,
                    "detail": lg.detail,
                    "started_at": lg.started_at.isoformat(),
                }
                for lg in today_logs[:20]
            ],
        }

    @router.post("/rhythm/trigger-wake")
    async def trigger_rhythm_wake(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        udid = (payload or {}).get("udid") or None
        try:
            plan = await publisher.rhythm.trigger_wake_now(udid=udid, bypass_curfew=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "message": "已触发一轮真人碎片浏览（结束后将自动退出小红书回桌面休息）", "plan": plan}

    @router.post("/rhythm/benchmark-golden")
    async def run_golden_scheduler_benchmark(
        trials: int = Query(default=600, ge=100, le=5000),
        db: AsyncSession = Depends(get_db),
    ) -> dict[str, Any]:
        setting = await db.get(AppSetting, 1) or AppSetting(id=1)
        return {
            "ok": True,
            "trials": trials,
            "metrics": benchmark_golden_scheduler(setting, trials=trials),
        }

    @router.post("/publish/tasks/{task_id}/reschedule-golden")
    async def reschedule_publish_task_golden(
        task_id: int, db: AsyncSession = Depends(get_db)
    ) -> dict[str, Any]:
        row = await db.get(PublishTask, task_id)
        if not row:
            raise HTTPException(status_code=404, detail="发布任务不存在")
        if row.status == "running":
            raise HTTPException(status_code=400, detail="正在执行的任务不可重排")
        setting = await db.get(AppSetting, 1) or AppSetting(id=1)
        now_local = datetime.now().astimezone()
        prev_local = to_local(row.scheduled_at) if row.scheduled_at else None
        plan = await publisher.schedule_task_into_golden_slot(
            db,
            setting,
            row.device_udid,
            now_local,
            force_different_from=prev_local,
            skip_task_id=row.id,
        )
        row.scheduled_at = plan.scheduled_utc
        row.window_expires_at = plan.window_expires_utc
        row.golden_slot_name = plan.slot_name
        row.reschedule_count = int(getattr(row, "reschedule_count", 0) or 0) + 1
        if row.status in ("failed", "cancelled", "paused_captcha"):
            row.status = "queued"
            row.error_message = ""
            row.completed_at = None
        row.progress_message = f"已重抽至 {plan.slot_name} ({to_local(plan.scheduled_utc).strftime('%m-%d %H:%M:%S')})"
        await db.commit()
        await db.refresh(row)
        await manager.broadcast("publish_updated", {"task_id": row.id, "status": row.status})
        return {"ok": True, "message": row.progress_message, "task": _serialize_publish_task(row)}

    @router.patch("/publish/tasks/{task_id}")
    async def update_publish_task(
        task_id: int, body: PublishTaskUpdateIn, db: AsyncSession = Depends(get_db)
    ) -> dict[str, Any]:
        row = await db.get(PublishTask, task_id)
        if not row:
            raise HTTPException(status_code=404, detail="发布任务不存在")
        if row.status == "running":
            raise HTTPException(status_code=400, detail="正在执行的任务不可修改")
        if body.title is not None:
            row.title = body.title.strip()
        if body.content is not None:
            row.content = body.content.strip()
        if body.tags is not None:
            clean_tags = [t.strip().lstrip("#") for t in body.tags if t.strip()]
            row.tags_json = json.dumps(clean_tags, ensure_ascii=False)
        if body.mode is not None:
            row.mode = body.mode
        if body.youtube_visibility is not None:
            row.youtube_visibility = body.youtube_visibility
        if body.mark_ai_content is not None:
            row.mark_ai_content = body.mark_ai_content
        await db.commit()
        await db.refresh(row)
        return _serialize_publish_task(row)

    @router.post("/publish/tasks/{task_id}/cancel")
    async def cancel_publish_task(task_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(PublishTask, task_id)
        if not row:
            raise HTTPException(status_code=404, detail="发布任务不存在")
        if row.status != "queued":
            raise HTTPException(status_code=400, detail=f"当前状态 [{row.status}] 不可取消")
        row.status = "cancelled"
        row.progress_message = "已手动取消"
        await db.commit()
        return ApiStatusResponse(ok=True, message="任务已取消")

    @router.post("/publish/tasks/{task_id}/retry")
    async def retry_publish_task(
        task_id: int,
        immediate: bool = Query(default=False),
        db: AsyncSession = Depends(get_db),
    ) -> ApiStatusResponse:
        row = await db.get(PublishTask, task_id)
        if not row:
            raise HTTPException(status_code=404, detail="发布任务不存在")
        if row.status == "running":
            raise HTTPException(status_code=400, detail="任务正在执行中，若已卡死请先点「中止重置」")
        if immediate:
            row.scheduled_at = None
            row.window_expires_at = None
        elif row.mode == "publish" and row.window_expires_at is not None:
            exp = row.window_expires_at if row.window_expires_at.tzinfo else row.window_expires_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > exp:
                setting = await db.get(AppSetting, 1) or AppSetting(id=1)
                plan = await publisher.schedule_task_into_golden_slot(
                    db, setting, row.device_udid, datetime.now().astimezone(), skip_task_id=row.id
                )
                row.scheduled_at = plan.scheduled_utc
                row.window_expires_at = plan.window_expires_utc
                row.golden_slot_name = plan.slot_name
                row.reschedule_count = int(getattr(row, "reschedule_count", 0) or 0) + 1
        row.status = "queued"
        if immediate:
            row.progress_message = "已转为立即执行，等待调度..."
        elif row.scheduled_at:
            row.progress_message = f"已重排至 {row.golden_slot_name or '黄金时段'} ({to_local(row.scheduled_at).strftime('%m-%d %H:%M:%S')})"
        else:
            row.progress_message = "已重新入队等待执行"
        row.error_message = ""
        row.completed_at = None
        await db.commit()
        await manager.broadcast("publish_updated", {"task_id": row.id, "status": "queued"})
        return ApiStatusResponse(ok=True, message=row.progress_message)

    @router.post("/publish/tasks/{task_id}/run-now")
    async def run_publish_task_now(task_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(PublishTask, task_id)
        if not row:
            raise HTTPException(status_code=404, detail="发布任务不存在")
        if row.status == "running":
            raise HTTPException(status_code=400, detail="任务正在执行中，若已卡死请先点「中止重置」")
        row.scheduled_at = None
        row.window_expires_at = None
        row.golden_slot_name = ""
        row.status = "queued"
        row.progress_message = "已插队转为立即执行，等待真机调度..."
        row.error_message = ""
        row.completed_at = None
        await db.commit()
        await manager.broadcast("publish_updated", {"task_id": row.id, "status": "queued"})
        return ApiStatusResponse(ok=True, message="已插队转为立即执行（跳过黄金时段等待）")

    @router.post("/publish/tasks/{task_id}/force-fail")
    async def force_fail_publish_task(task_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(PublishTask, task_id)
        if not row:
            raise HTTPException(status_code=404, detail="发布任务不存在")
        publisher._inflight_task_ids.discard(task_id)
        row.status = "failed"
        row.progress_message = "已手动中止重置"
        row.error_message = row.error_message or "用户手动终止卡死任务"
        row.completed_at = datetime.now(timezone.utc)
        await db.commit()
        await manager.broadcast("publish_updated", {"task_id": row.id, "status": "failed"})
        return ApiStatusResponse(ok=True, message="已中止卡死任务，现在可重新编辑或立即重跑")

    @router.delete("/publish/tasks/{task_id}")
    async def delete_publish_task(task_id: int, db: AsyncSession = Depends(get_db)) -> ApiStatusResponse:
        row = await db.get(PublishTask, task_id)
        if not row:
            raise HTTPException(status_code=404, detail="发布任务不存在")
        await db.delete(row)
        await db.commit()
        return ApiStatusResponse(ok=True, message="发布记录已删除")

    @router.websocket("/ws/events")
    async def ws_events(websocket: WebSocket) -> None:
        await websocket.accept()
        q = manager.subscribe_events()
        try:
            while True:
                event = await q.get()
                await websocket.send_json(event)
        except WebSocketDisconnect:
            pass
        finally:
            manager.unsubscribe_events(q)

    return router
