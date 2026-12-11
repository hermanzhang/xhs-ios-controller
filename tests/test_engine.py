from __future__ import annotations

import asyncio
import base64
import io

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.database as db_mod
from backend.automation.ocr_perception import analyze_screen
from backend.automation.publisher import _format_full_content
from backend.automation.reply_engine import decide_reply
from backend.core.virtual_device import VirtualDeviceSession
from backend.main import create_app, device_manager, publish_manager, worker_registry
from backend.models.orm import Device, NoteLinkMapping
from backend.services.ai_service import _build_chat_payload
from backend.services.spintax import apply_safe_words, render_spintax


@pytest.fixture
async def isolated_db(tmp_path, monkeypatch):
    test_db_url = f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    test_engine = create_async_engine(test_db_url, echo=False, future=True, connect_args={"timeout": 30})
    test_factory = async_sessionmaker(test_engine, expire_on_commit=False, class_=AsyncSession)
    monkeypatch.setattr(db_mod, "engine", test_engine)
    monkeypatch.setattr(db_mod, "async_session_factory", test_factory)
    publish_manager.rhythm.plans.clear()
    await db_mod.init_db()
    try:
        yield test_factory
    finally:
        publish_manager.rhythm.plans.clear()
        await test_engine.dispose()


def test_spintax_and_safe_words():
    rendered = render_spintax(
        "{call}，{这件|这套}去{guide}看{ending}",
        {"call": "宝子|姐妹", "guide": "主页橱窗", "ending": "呀"},
    )
    assert "{" not in rendered and "}" not in rendered
    assert any(c in rendered for c in ("宝子", "姐妹"))
    assert "主页橱窗" in rendered

    from backend.models.orm import SafeWordReplacement

    rules = [
        SafeWordReplacement(risky_word="微信", safe_variants="小窗", action="replace", enabled=True),
        SafeWordReplacement(risky_word="违禁外链", safe_variants="", action="block", enabled=True),
    ]
    cleaned, blocked, triggered = apply_safe_words("加微信发你", rules)
    assert not blocked
    assert cleaned == "加小窗发你"
    assert triggered == ["微信"]

    _, blocked2, _ = apply_safe_words("点击违禁外链购买", rules)
    assert blocked2

    p_gpt6 = _build_chat_payload("gpt-6.2-sol", [{"role": "user", "content": "hi"}], 128, temperature=0.7)
    assert "max_completion_tokens" in p_gpt6 and "max_tokens" not in p_gpt6 and "temperature" not in p_gpt6

    p_ds = _build_chat_payload("deepseek-chat", [{"role": "user", "content": "hi"}], 128, temperature=0.7)
    assert p_ds["max_tokens"] == 128 and p_ds["temperature"] == 0.7

    formatted = _format_full_content("穿搭正文\n#AI穿搭 #风衣", ["AI穿搭", "显瘦"])
    assert formatted.count("#AI穿搭") == 1
    assert "#风衣" in formatted and "#显瘦" in formatted


@pytest.mark.asyncio
async def test_virtual_device_ocr_and_reply_flow(isolated_db):
    vdev = VirtualDeviceSession(udid="TEST-VDEV-01")
    shot_msg = await vdev.screenshot_bytes()
    p1 = await analyze_screen(shot_msg, await vdev.source_xml())
    assert p1.scene == "XHS_MESSAGES_LIST"
    assert not p1.is_risk_blocked

    # Trigger CAPTCHA demo and ensure hard risk stop detects it
    vdev.trigger_captcha_demo()
    shot_cap = await vdev.screenshot_bytes()
    p2 = await analyze_screen(shot_cap, await vdev.source_xml())
    assert p2.is_risk_blocked
    assert p2.scene == "XHS_CAPTCHA_BLOCK"

    # Test reply engine intent classification & pending note capture
    async with db_mod.get_session() as db:
        dev = Device(udid="TEST-VDEV-01", alias="测试机", group_name="all", auto_like=True)
        # Matches seeded "美拉德" mapping
        dec_link = await decide_reply(
            db,
            device=dev,
            channel="comment",
            note_title="秋日美拉德风衣穿搭",
            user_name="粉丝A",
            comment_text="求风衣链接！",
            check_dedup=False,
        )
        assert dec_link.action == "send"
        assert dec_link.intent_type == "LINK_REQUEST"
        assert dec_link.match_source == "note_mapping"

        # Unknown note creates pending note entry
        dec_pending = await decide_reply(
            db,
            device=dev,
            channel="comment",
            note_title="全新法式碎花连衣裙AI试穿",
            user_name="粉丝B",
            comment_text="裙子求链接呀",
            screenshot_bytes=shot_msg,
            check_dedup=False,
        )
        assert dec_pending.action == "send"
        assert dec_pending.pending_note_created

        # High-intent commercial keyword flags needs_human
        dec_biz = await decide_reply(
            db,
            device=dev,
            channel="comment",
            note_title="秋日美拉德风衣穿搭",
            user_name="品牌方",
            comment_text="博主你好，请问接商务合作寄拍吗",
            check_dedup=False,
        )
        assert dec_biz.action == "needs_human"
        await db.rollback()


@pytest.mark.asyncio
async def test_api_endpoints_end_to_end(isolated_db):
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_sys = await client.get("/api/system/status")
        assert res_sys.status_code == 200
        assert "diagnostics" in res_sys.json()

        res_sim = await client.post(
            "/api/tools/simulate-reply",
            json={"note_title": "美拉德风衣", "comment_text": "求风衣链接", "channel": "comment"},
        )
        assert res_sim.status_code == 200
        assert res_sim.json()["action"] == "send"
        assert res_sim.json()["intent_type"] == "LINK_REQUEST"

        res_spin = await client.post(
            "/api/tools/spintax-preview",
            json={"template": "{call}好{ending}", "count": 3},
        )
        assert res_spin.status_code == 200
        assert len(res_spin.json()["samples"]) == 3

        res_ai_missing = await client.post(
            "/api/tools/test-ai",
            json={"ai_base_url": "https://api.openai.com/v1", "ai_api_key": "", "ai_model": "gpt-4o-mini"},
        )
        assert res_ai_missing.status_code == 200
        assert not res_ai_missing.json()["ok"]
        assert "API Key" in res_ai_missing.json()["message"]

        # Spawn virtual device and test automated publish API + linked NoteLinkMapping creation
        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            await _assert_virtual_api_flow(client, isolated_db, v_udid)
        finally:
            await publish_manager.user_sim.stop_all()
            await worker_registry.stop_device(v_udid)
            await device_manager.remove_virtual_device(v_udid)


async def _assert_virtual_api_flow(client: AsyncClient, isolated_db, v_udid: str) -> None:

        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (210, 180, 150)).save(buf, format="JPEG")
        b64_img = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        res_pub = await client.post(
            "/api/publish",
            json={
                "device_udid": v_udid,
                "title": "法式焦糖针织穿搭",
                "content": "秋日氛围感满分",
                "tags": ["AI穿搭", "法式穿搭"],
                "images": [b64_img],
                "mode": "publish",
                "mark_ai_content": True,
                "link_mapping": {
                    "item_keywords": "针织衫,半身裙",
                    "reply_template": "{call}，同款针织衫在主页橱窗哦{ending}",
                },
            },
        )
        assert res_pub.status_code == 200
        task_id = res_pub.json()["task_ids"][0]

        # Start reply worker first to verify publish cleanly pauses & resumes running worker
        res_start = await client.post(f"/api/devices/{v_udid}/worker/start")
        assert res_start.status_code == 200
        assert worker_registry.workers[v_udid].is_running
        await publish_manager._execute_task(task_id)
        assert worker_registry.workers[v_udid].is_running

        # Configure short stay window and verify simulated normal-user browse on recent published note
        res_set = await client.patch(
            "/api/settings",
            json={
                "recent_publish_browse_enabled": True,
                "recent_publish_window_minutes": 10,
                "recent_publish_browse_target": 2,
                "recent_publish_min_stay_sec": 1,
                "recent_publish_max_stay_sec": 2,
            },
        )
        assert res_set.status_code == 200

        res_browse = await client.post(f"/api/publish/tasks/{task_id}/browse?wait=true")
        assert res_browse.status_code == 200
        runs = res_browse.json()["runs"]
        assert len(runs) == 1
        assert runs[0]["status"] == "completed"
        assert runs[0]["image_swipes"] >= 1
        assert runs[0]["content_scrolls"] >= 2
        assert worker_registry.workers[v_udid].is_running
        assert len(device_manager.get_runtime(v_udid).driver.browsed_notes) == 1

        res_logs = await client.get(f"/api/publish/browse-logs?task_id={task_id}")
        assert res_logs.status_code == 200
        assert len(res_logs.json()) == 1

        res_wave = await client.post("/api/publish/browse-recent?wait=true")
        assert res_wave.status_code == 200

        # Test user-specified duration free-browse start/status/stop with multi-creator & channel switching
        res_free = await client.post(
            "/api/browse/start",
            json={
                "udids": [v_udid],
                "duration_seconds": 11,
                "keyword": "",
                "min_stay_sec": 1,
                "max_stay_sec": 1,
                "visit_creator_profiles": True,
                "switch_content_modes": True,
            },
        )
        assert res_free.status_code == 200
        assert res_free.json()["sessions"][0]["duration_seconds"] == 11
        sess = None
        for _ in range(56):
            await asyncio.sleep(0.25)
            res_free_status = await client.get("/api/browse/status")
            assert res_free_status.status_code == 200
            sess = next(s for s in res_free_status.json() if s["udid"] == v_udid)
            if not sess["running"]:
                break
        assert sess is not None and not sess["running"]
        assert sess["notes_viewed"] >= 2
        assert sess["creators_visited"] >= 1
        assert sess["channel_switches"] >= 1
        assert worker_registry.workers[v_udid].is_running

        # Verify multi-keyword content switching + explicit stop mid-session works cleanly too
        res_free2 = await client.post(
            "/api/browse/start",
            json={"udids": [v_udid], "duration_minutes": 1.0, "keyword": "穿搭,风衣"},
        )
        assert res_free2.status_code == 200
        await asyncio.sleep(0.3)
        res_stop2 = await client.post("/api/browse/stop", json={"udids": [v_udid]})
        assert res_stop2.status_code == 200
        assert not res_stop2.json()["sessions"][0]["running"]
        assert worker_registry.workers[v_udid].is_running

        await worker_registry.stop_device(v_udid)

        res_task = await client.get(f"/api/publish/tasks/{task_id}")
        assert res_task.status_code == 200
        task_data = res_task.json()
        assert task_data["status"] == "completed"
        assert task_data["browse_count"] == 1
        assert task_data["within_recent_window"] is True
        assert task_data["source"] == "api"
        assert task_data["mark_ai_content"] is True
        assert len(task_data["media_urls"]) == 1
        assert device_manager.get_runtime(v_udid).driver.published_notes[-1]["ai_declared"] == "true"

        res_media = await client.get(task_data["media_urls"][0])
        assert res_media.status_code == 200

        res_api_list = await client.get("/api/publish/tasks?source=api")
        assert res_api_list.status_code == 200
        assert any(item["id"] == task_id for item in res_api_list.json())

        res_retry = await client.post(f"/api/publish/tasks/{task_id}/retry")
        assert res_retry.status_code == 200
        assert (await client.get(f"/api/publish/tasks/{task_id}")).json()["status"] == "queued"

        res_patch = await client.patch(
            f"/api/publish/tasks/{task_id}",
            json={"tags": ["AI穿搭", "法式针织", "显白"]},
        )
        assert res_patch.status_code == 200
        assert "显白" in res_patch.json()["tags"]

        res_del = await client.delete(f"/api/publish/tasks/{task_id}")
        assert res_del.status_code == 200

        res_html_doc = await client.get("/api-docs")
        assert res_html_doc.status_code == 200
        assert "POST /api/publish" in res_html_doc.text

        res_md_doc = await client.get("/api-docs.md")
        assert res_md_doc.status_code == 200
        assert "mark_ai_content" in res_md_doc.text

        async with isolated_db() as session:
            mapping = (
                await session.execute(
                    select(NoteLinkMapping).where(NoteLinkMapping.note_title_keyword == "法式焦糖针织穿搭")
                )
            ).scalars().first()
            assert mapping is not None
            assert "针织衫" in mapping.item_keywords


@pytest.mark.asyncio
async def test_recent_publish_window_and_viewer_selection(isolated_db):
    from datetime import datetime, timedelta, timezone
    from backend.models.orm import AppSetting, PublishTask

    u_pub = await device_manager.spawn_virtual_device(alias="发布机")
    u_other = await device_manager.spawn_virtual_device(alias="浏览机")
    try:
        now = datetime.now(timezone.utc)
        async with db_mod.get_session() as db:
            t_recent = PublishTask(
                device_udid=u_pub,
                title="5分钟前刚发的穿搭",
                content="正文",
                mode="publish",
                status="completed",
                completed_at=now - timedelta(minutes=5),
            )
            t_old = PublishTask(
                device_udid=u_pub,
                title="15分钟前发的穿搭",
                content="正文",
                mode="publish",
                status="completed",
                completed_at=now - timedelta(minutes=15),
            )
            t_draft = PublishTask(
                device_udid=u_pub,
                title="2分钟前存的草稿",
                content="正文",
                mode="draft",
                status="completed",
                completed_at=now - timedelta(minutes=2),
            )
            db.add_all([t_recent, t_old, t_draft])
            await db.commit()
            await db.refresh(t_recent)

            recent_list = await publish_manager.browser.list_recent_published_tasks(db, 10)
            titles = [t.title for t in recent_list]
            assert "5分钟前刚发的穿搭" in titles
            assert "15分钟前发的穿搭" not in titles
            assert "2分钟前存的草稿" not in titles

            setting = await db.get(AppSetting, 1)
            picked = await publish_manager.browser._pick_viewer_for_task(db, t_recent, setting, min_settle_sec=15)
            assert picked == u_other

        await device_manager.remove_virtual_device(u_other)
        u_other = ""
        async with db_mod.get_session() as db:
            setting = await db.get(AppSetting, 1)
            picked_single = await publish_manager.browser._pick_viewer_for_task(db, t_recent, setting, min_settle_sec=15)
            assert picked_single == u_pub
    finally:
        if u_other:
            await device_manager.remove_virtual_device(u_other)
        await device_manager.remove_virtual_device(u_pub)


@pytest.mark.asyncio
async def test_interactions_parser_sync_and_manual_reply(isolated_db):
    from backend.automation.ocr_perception import OCRBlock, parse_comment_notifications

    sample_blocks = [
        OCRBlock(text="收到的评论和©", x=0.35, y=0.06, w=0.30, h=0.03),
        OCRBlock(text="脑力训练营", x=0.14, y=0.12, w=0.20, h=0.025),
        OCRBlock(text="（你的粉丝", x=0.34, y=0.12, w=0.12, h=0.025),
        OCRBlock(text="评论了你的笔记 刚刚", x=0.15, y=0.15, w=0.28, h=0.02),
        OCRBlock(text="@点点 ai这套衣服有购买链接吗", x=0.15, y=0.17, w=0.50, h=0.025),
        OCRBlock(text="② 回复", x=0.18, y=0.22, w=0.10, h=0.025),
        OCRBlock(text="⑦赞", x=0.36, y=0.22, w=0.08, h=0.025),
        OCRBlock(text="HERMAN", x=0.14, y=0.82, w=0.14, h=0.025),
        OCRBlock(text="评论了你的笔记 2分钟前", x=0.15, y=0.85, w=0.34, h=0.02),
        OCRBlock(text="@点点 ai 这穿搭适合温度是多少", x=0.15, y=0.87, w=0.50, h=0.025),
        OCRBlock(text="① 回复", x=0.18, y=0.91, w=0.10, h=0.025),
        OCRBlock(text="⑦赞", x=0.36, y=0.91, w=0.08, h=0.025),
    ]
    parsed = parse_comment_notifications(sample_blocks)
    assert len(parsed) == 2
    assert parsed[0].user_name == "脑力训练营"
    assert "购买链接" in parsed[0].comment_text
    assert parsed[0].reply_btn is not None and parsed[0].like_btn is not None
    assert parsed[1].user_name == "HERMAN"
    assert "温度" in parsed[1].comment_text

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            vdev = device_manager.get_runtime(v_udid).driver
            # Start from HOME_FEED (NOT comment inbox) to prove sync auto-navigates: 首页 -> 消息 -> 评论和@
            vdev.scene = "XHS_HOME_FEED"
            res_sync = await client.post("/api/interactions/sync", json={"device_udid": v_udid})
            assert res_sync.status_code == 200
            assert res_sync.json()["scene"] == "XHS_COMMENT_NOTIFICATIONS"
            assert res_sync.json()["new_count"] >= 1

            res_devs = await client.get("/api/devices")
            assert res_devs.status_code == 200
            dev_info = next(d for d in res_devs.json() if d["udid"] == v_udid)
            assert dev_info["current_scene"] == "收到的评论和@"
            assert dev_info["last_scan_summary"]

            res_notes = await client.get("/api/interactions/notes")
            assert res_notes.status_code == 200
            groups = res_notes.json()
            assert len(groups) == 1
            first_item = groups[0]["items"][-1]
            rec_id = first_item["id"]

            res_draft = await client.post(f"/api/interactions/{rec_id}/ai-draft")
            assert res_draft.status_code == 200
            assert res_draft.json()["reply_text"]

            res_reply = await client.post(
                f"/api/interactions/{rec_id}/reply",
                json={"reply_text": "宝子这套在主页橱窗置顶第一位哦~", "execute_on_phone": True},
            )
            assert res_reply.status_code == 200

            res_after = await client.get("/api/interactions/notes?status=sent")
            assert res_after.status_code == 200
            assert res_after.json()[0]["sent_count"] >= 1
        finally:
            await device_manager.remove_virtual_device(v_udid)


@pytest.mark.asyncio
async def test_daily_rhythm_curfew_golden_slots_and_avg_cap(isolated_db) -> None:
    from datetime import datetime, timedelta, timezone
    from backend.automation.daily_rhythm import (
        assign_golden_publish_time,
        is_in_time_window,
        pick_adaptive_browse_seconds,
        to_local,
    )
    from backend.models.orm import AppSetting, PublishTask

    # 1. Curfew checks (00:00~10:00)
    assert is_in_time_window("00:00", "00:00", "10:00") is True
    assert is_in_time_window("09:59", "00:00", "10:00") is True
    assert is_in_time_window("10:00", "00:00", "10:00") is False
    assert is_in_time_window("12:30", "00:00", "10:00") is False
    assert is_in_time_window("23:30", "23:00", "08:00") is True

    # 2. Chronological 2-slot rollover (explicit 2-slot mode) + next-day rollover
    tz = datetime.now().astimezone().tzinfo
    setting = AppSetting(
        id=1,
        daily_rhythm_enabled=True,
        curfew_start="00:00",
        curfew_end="10:00",
        daily_publish_limit=2,
        golden_slot_1_start="12:05",
        golden_slot_1_end="13:15",
        golden_slot_2_start="18:45",
        golden_slot_2_end="20:30",
        golden_slot_3_enabled=False,
        golden_slot_pick_mode="chronological",
        browse_min_minutes=4,
        browse_max_minutes=10,
    )
    today_local = datetime.now().astimezone().replace(second=0, microsecond=0)
    morning_1030 = today_local.replace(hour=10, minute=30)
    t1_utc = assign_golden_publish_time(morning_1030, setting, [])
    t1_loc = to_local(t1_utc)
    assert t1_loc.date() == morning_1030.date()
    assert 12 <= t1_loc.hour <= 13

    t2_utc = assign_golden_publish_time(morning_1030, setting, [t1_loc])
    t2_loc = to_local(t2_utc)
    assert t2_loc.date() == morning_1030.date()
    assert 18 <= t2_loc.hour <= 20

    # 3rd task hits daily_publish_limit=2 -> deferred to tomorrow slot 1
    t3_utc = assign_golden_publish_time(morning_1030, setting, [t1_loc, t2_loc])
    t3_loc = to_local(t3_utc)
    assert t3_loc.date() == morning_1030.date() + timedelta(days=1)
    assert 12 <= t3_loc.hour <= 13

    # 3. Adaptive browse durations: cumulative average <= 10 minutes (600s)
    past_sec: list[int] = [600]  # Even if an earlier session hit 10m
    for _ in range(5):
        sec = pick_adaptive_browse_seconds(setting, past_sec)
        assert 240 <= sec <= 600
        past_sec.append(sec)
    assert (sum(past_sec) / len(past_sec)) <= 600.0

    # 4. Coordinator state machine + HTTP /api/rhythm/status
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_status = await client.get("/api/rhythm/status")
        assert res_status.status_code == 200
        body = res_status.json()
        assert body["curfew_start"] == "00:00"
        assert body["curfew_end"] == "10:00"
        assert body["daily_publish_limit"] == 2
        assert len(body["golden_slots"]) == 3

        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            rt = device_manager.get_runtime(v_udid)
            assert rt is not None

            # A. During 03:30 curfew -> must enter curfew_sleep and NEVER start browsing
            curfew_dt = today_local.replace(hour=3, minute=30)
            await publish_manager.rhythm._tick_device(
                udid=v_udid,
                rt=rt,
                setting=setting,
                now_local=curfew_dt,
                pub_rows=[],
                log_rows=[],
            )
            plan = publish_manager.rhythm.plans[v_udid]
            assert plan.stage == "curfew_sleep"
            assert "严禁打开小红书" in plan.note

            # A2. Explicit manual rule execution overrides automatic curfew sleep and is NOT killed mid-run
            rules = (await client.get("/api/browse-rules")).json()
            assert len(rules) >= 1
            res_manual_curfew = await client.post(
                f"/api/browse-rules/{rules[0]['id']}/run",
                json={"udids": [v_udid], "duration_seconds": 6, "auto_resume_worker": True},
            )
            assert res_manual_curfew.status_code == 200
            assert res_manual_curfew.json()["sessions"][0]["is_manual"] is True
            await publish_manager.rhythm._tick_device(
                udid=v_udid,
                rt=rt,
                setting=setting,
                now_local=curfew_dt,
                pub_rows=[],
                log_rows=[],
            )
            assert plan.stage == "manual_browsing"
            assert publish_manager.user_sim.sessions[v_udid].running is True

            # Automatic (non-manual) browse session during curfew MUST still be terminated
            publish_manager.user_sim.sessions[v_udid].is_manual = False
            await publish_manager.rhythm._tick_device(
                udid=v_udid,
                rt=rt,
                setting=setting,
                now_local=curfew_dt,
                pub_rows=[],
                log_rows=[],
            )
            assert plan.stage == "curfew_sleep"
            assert publish_manager.user_sim.sessions[v_udid].running is False

            # B. Inside golden publish slot 12:30 with queued publish -> wait BEFORE browsing
            golden_dt = today_local.replace(hour=12, minute=30)
            queued_pub = PublishTask(
                id=9001,
                device_udid=v_udid,
                title="冬日穿搭黄金时段发布",
                content="测试发布优先于刷视频",
                status="queued",
                scheduled_at=golden_dt.astimezone(timezone.utc),
            )
            await publish_manager.rhythm._tick_device(
                udid=v_udid,
                rt=rt,
                setting=setting,
                now_local=golden_dt,
                pub_rows=[queued_pub],
                log_rows=[],
            )
            assert plan.stage == "waiting_publish"

            # C. Publish completes -> now triggers post_publish_browsing!
            completed_pub = PublishTask(
                id=9001,
                device_udid=v_udid,
                title="冬日穿搭黄金时段发布",
                content="测试发布完成",
                status="completed",
                scheduled_at=golden_dt.astimezone(timezone.utc),
                completed_at=datetime.now(timezone.utc) - timedelta(seconds=30),
            )
            await publish_manager.rhythm._tick_device(
                udid=v_udid,
                rt=rt,
                setting=setting,
                now_local=golden_dt,
                pub_rows=[completed_pub],
                log_rows=[],
            )
            assert plan.stage == "post_publish_browsing"
            assert plan.active_browse_type == "post_publish_browse"

            # Stop session and tick again -> exits to desktop ("resting") + logs RhythmSessionLog
            await publish_manager.user_sim.stop_sessions([v_udid], wait_cleanup=True)
            await publish_manager.rhythm._tick_device(
                udid=v_udid,
                rt=rt,
                setting=setting,
                now_local=golden_dt,
                pub_rows=[completed_pub],
                log_rows=[],
            )
            assert plan.stage == "resting"
            res_after = await client.get("/api/rhythm/status")
            assert res_after.status_code == 200
            assert len(res_after.json()["logs"]) >= 1
        finally:
            await publish_manager.user_sim.stop_all()
            await worker_registry.stop_device(v_udid)
            await device_manager.remove_virtual_device(v_udid)


@pytest.mark.asyncio
async def test_browse_rules_search_and_category_execution(isolated_db) -> None:
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Seeded defaults exist
        res_list = await client.get("/api/browse-rules")
        assert res_list.status_code == 200
        assert len(res_list.json()) >= 2

        # 2. Create custom search rule with tab filter ("图文")
        res_create = await client.post(
            "/api/browse-rules",
            json={
                "name": "美拉德风衣搜图文规则",
                "rule_mode": "search",
                "search_keywords": "美拉德风衣,秋冬叠穿",
                "search_tab": "图文",
                "target_channel": "发现",
                "content_category": "穿搭",
                "match_keywords": "风衣",
                "duration_minutes": 1,
                "min_stay_sec": 1,
                "max_stay_sec": 1,
                "visit_creator_profiles": False,
                "switch_content_modes": True,
                "weight": 150,
                "use_in_auto_rhythm": True,
                "enabled": True,
            },
        )
        assert res_create.status_code == 200
        rule_id = res_create.json()["id"]

        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            vdev = device_manager.get_runtime(v_udid).driver

            # 3. Execute saved search rule for 4 seconds -> sets search query + search_tab ("图文")
            res_run = await client.post(
                f"/api/browse-rules/{rule_id}/run",
                json={"udids": [v_udid], "duration_seconds": 4, "auto_resume_worker": False},
            )
            assert res_run.status_code == 200
            assert res_run.json()["rule"]["hit_count"] == 1
            assert res_run.json()["sessions"][0]["rule_mode"] == "search"

            sess = None
            for _ in range(30):
                await asyncio.sleep(0.25)
                res_st = await client.get("/api/browse/status")
                sess = next(s for s in res_st.json() if s["udid"] == v_udid)
                if not sess["running"]:
                    break
            assert sess is not None and not sess["running"]
            assert vdev.search_tab == "图文"
            assert vdev.search_query in ("美拉德风衣", "秋冬叠穿")
            assert sess["notes_viewed"] >= 1

            # 4. Run inline discover_category mode ("美妆") -> taps category chip "美妆"
            res_cat = await client.post(
                "/api/browse/start",
                json={
                    "udids": [v_udid],
                    "rule_mode": "discover_category",
                    "content_category": "美妆",
                    "match_keywords": "大衣,显瘦",
                    "duration_seconds": 4,
                    "min_stay_sec": 1,
                    "max_stay_sec": 1,
                    "visit_creator_profiles": False,
                    "switch_content_modes": False,
                    "auto_resume_worker": False,
                },
            )
            assert res_cat.status_code == 200
            for _ in range(30):
                await asyncio.sleep(0.25)
                res_st2 = await client.get("/api/browse/status")
                s2 = next(s for s in res_st2.json() if s["udid"] == v_udid)
                if not s2["running"]:
                    break
            assert vdev.home_category == "美妆"

            # 5. Update & Delete rule
            res_patch = await client.patch(
                f"/api/browse-rules/{rule_id}",
                json={
                    "name": "美拉德风衣搜图文规则-v2",
                    "rule_mode": "search",
                    "search_keywords": "美拉德风衣",
                    "search_tab": "最新",
                    "target_channel": "发现",
                    "content_category": "穿搭",
                    "match_keywords": "风衣",
                    "duration_minutes": 5,
                    "min_stay_sec": 8,
                    "max_stay_sec": 18,
                    "visit_creator_profiles": True,
                    "switch_content_modes": True,
                    "weight": 160,
                    "use_in_auto_rhythm": True,
                    "enabled": True,
                },
            )
            assert res_patch.status_code == 200
            assert res_patch.json()["rule"]["search_tab"] == "最新"

            res_del = await client.delete(f"/api/browse-rules/{rule_id}")
            assert res_del.status_code == 200
        finally:
            await device_manager.remove_virtual_device(v_udid)


@pytest.mark.asyncio
async def test_antibot_hardening_persistence_and_fragment_inbox(isolated_db) -> None:
    from datetime import datetime, timedelta, timezone
    from backend.automation.daily_rhythm import DailyRhythmCoordinator, effective_curfew_bounds
    from backend.models.orm import AppSetting, DeviceRhythmState

    tz = datetime.now().astimezone().tzinfo
    s = AppSetting(
        id=1,
        daily_rhythm_enabled=True,
        curfew_start="00:00",
        curfew_end="10:00",
        weekend_offset_minutes=45,
        cold_exit_probability_pct=100,
        fragment_reply_in_rhythm=True,
        multi_device_stagger_minutes=20,
        humanize_typing_enabled=True,
        browse_min_minutes=4,
        browse_max_minutes=10,
        rest_min_minutes=45,
        rest_max_minutes=90,
    )

    # 1. Weekend morning extension
    friday = datetime(2026, 11, 27, 9, 30, tzinfo=tz)  # Friday
    saturday = datetime(2026, 11, 28, 10, 20, tzinfo=tz)  # Saturday
    assert effective_curfew_bounds(friday, s) == ("00:00", "10:00")
    assert effective_curfew_bounds(saturday, s) == ("00:00", "10:45")

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 2. Settings round-trip for anti-bot controls
        res_patch = await client.patch(
            "/api/settings",
            json={
                "cold_exit_probability_pct": 100,
                "weekend_offset_minutes": 45,
                "fragment_reply_in_rhythm": True,
                "multi_device_stagger_minutes": 25,
                "humanize_typing_enabled": True,
            },
        )
        assert res_patch.status_code == 200
        res_get = await client.get("/api/settings")
        assert res_get.status_code == 200
        cfg = res_get.json()
        assert cfg["cold_exit_probability_pct"] == 100
        assert cfg["weekend_offset_minutes"] == 45
        assert cfg["multi_device_stagger_minutes"] == 25

        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            rt = device_manager.get_runtime(v_udid)
            assert rt is not None
            vdev = rt.driver

            # 3. input_text default avoids forcing iOS clipboard overwrite
            await vdev.input_text("AI穿搭风衣", submit=True, humanize=True, allow_pasteboard=False)
            assert vdev.pasteboard_writes == 0

            # 4. Curfew cold termination + DeviceRhythmState persistence
            await publish_manager.rhythm._tick_device(
                udid=v_udid,
                rt=rt,
                setting=s,
                now_local=datetime(2026, 11, 27, 2, 15, tzinfo=tz),
                pub_rows=[],
                log_rows=[],
            )
            assert vdev.cold_closed is True

            # 5. Daytime browse finish -> fragmented inbox pass -> cold exit -> persistence survives restart
            await publish_manager.user_sim.start_sessions(
                udids=[v_udid],
                duration_seconds=3,
                keyword="AI穿搭",
                min_stay_sec=1,
                max_stay_sec=1,
                visit_creator_profiles=False,
                switch_content_modes=False,
                auto_resume_worker=False,
            )
            await asyncio.sleep(0.3)
            await publish_manager.user_sim.stop_sessions([v_udid], wait_cleanup=True)
            vdev.cold_closed = False
            plan = publish_manager.rhythm._plan_for(v_udid)
            plan.active_browse_type = "free_browse"
            plan.active_browse_started_at = datetime.now(timezone.utc) - timedelta(seconds=10)

            await publish_manager.rhythm._tick_device(
                udid=v_udid,
                rt=rt,
                setting=s,
                now_local=datetime(2026, 11, 27, 15, 0, tzinfo=tz),
                pub_rows=[],
                log_rows=[],
                device_index=1,
            )
            assert plan.stage == "resting"
            assert vdev.cold_closed is True
            saved_next_open = plan.next_open_at
            assert saved_next_open is not None

            # Simulate server restart with a brand-new DailyRhythmCoordinator hydrating from SQLite
            fresh_rhythm = DailyRhythmCoordinator(
                device_manager, worker_registry, publish_manager.user_sim, publish_manager._lock_for
            )
            await fresh_rhythm._hydrate_plans_from_db([v_udid])
            restored = fresh_rhythm.plans.get(v_udid)
            assert restored is not None
            assert restored.stage == "resting"
            assert restored.next_open_at is not None
            assert abs((restored.next_open_at - saved_next_open).total_seconds()) < 2.0
        finally:
            await device_manager.remove_virtual_device(v_udid)


@pytest.mark.asyncio
async def test_comment_reply_antiban_likeonly_similarity_and_cooldown(isolated_db) -> None:
    from backend.models.orm import AppSetting, IntentRule, RepliedRecord

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Configure strict comment anti-risk settings
        res_cfg = await client.patch(
            "/api/settings",
            json={
                "praise_like_only_pct": 100,
                "reply_dedup_similarity_pct": 65,
                "risk_cooldown_minutes": 120,
                "comment_detail_entry_pct": 35,
                "public_comment_block_offplatform": True,
            },
        )
        assert res_cfg.status_code == 200

        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            async with db_mod.get_session() as db:
                dev = await db.get(Device, v_udid)
                setting = await db.get(AppSetting, 1)
                assert dev is not None and setting is not None

                # 1. Pure non-question praise -> returns like_only instead of posting text
                dec_praise = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="秋日穿搭",
                    user_name="纯夸路人",
                    comment_text="太好看绝美了！！",
                    check_dedup=False,
                )
                assert dec_praise.action == "like_only"

                # 2. Genuine question inside PRAISE_CHAT STILL gets answered ("160能穿吗")
                dec_q = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="秋日穿搭",
                    user_name="提问路人",
                    comment_text="好好看请问160能穿吗？",
                    check_dedup=False,
                )
                assert dec_q.action == "send"

                # 3. Off-platform diversion words blocked on public comment channel
                bad_rule = IntentRule(
                    name="违规测试规则",
                    intent_type="PRAISE_CHAT",
                    keywords="暗号测试",
                    template="宝子加vx看详情哦",
                    like_comment=False,
                    priority=1,
                    enabled=True,
                )
                db.add(bad_rule)
                await db.commit()

                dec_off = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="秋日穿搭",
                    user_name="路人C",
                    comment_text="暗号测试请问有吗",
                    check_dedup=False,
                )
                assert dec_off.action == "needs_human"
                await db.delete(bad_rule)

                # 4. Similarity guard triggers variation vs previous sent replies
                fixed_rule = IntentRule(
                    name="固定文案查重测试",
                    intent_type="AI_TOOL_QUERY",
                    keywords="查重指令",
                    template="这是AI穿搭生成灵感图哦",
                    like_comment=True,
                    priority=2,
                    enabled=True,
                )
                db.add(fixed_rule)
                db.add(
                    RepliedRecord(
                        device_udid=v_udid,
                        channel="comment",
                        note_fingerprint="fp1",
                        note_title="秋日穿搭",
                        user_name="历史粉丝",
                        comment_hash="h1",
                        comment_text="查重指令历史",
                        intent_type="AI_TOOL_QUERY",
                        reply_text="这是AI穿搭生成灵感图哦",
                        match_source="rule",
                        status="sent",
                    )
                )
                await db.commit()

                dec_sim = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="秋日穿搭",
                    user_name="新粉丝",
                    comment_text="查重指令新问题",
                    check_dedup=False,
                )
                assert dec_sim.action == "send"
                assert dec_sim.reply_text != "这是AI穿搭生成灵感图哦"
                await db.delete(fixed_rule)
                await db.commit()

                # 5. Failure cooldown auto-locks worker and API clear-cooldown unlocks it
                worker = worker_registry.get_or_create(v_udid)
                await worker._trigger_risk_cooldown(setting, dev, "小红书提示：操作过于频繁")
                ok_limit, msg_limit = await worker._check_rate_limits(setting)
                assert not ok_limit
                assert "静默冷却" in msg_limit

            res_clear = await client.post(f"/api/devices/{v_udid}/worker/clear-cooldown")
            assert res_clear.status_code == 200
            ok_after, _ = await worker._check_rate_limits(setting)
            assert ok_after
        finally:
            await device_manager.remove_virtual_device(v_udid)


@pytest.mark.asyncio
async def test_publish_antiban_perturb_dedup_compliance_and_tags(isolated_db) -> None:
    from PIL import ImageDraw
    from backend.automation.publisher import _compute_dhash, _hamming_distance, _prepare_publish_tags

    # 1. Tag shuffling preserves primary tag[0], deduplicates, and caps at 8 tags
    prepared = _prepare_publish_tags(
        ["#核心AI穿搭", "美拉德风衣", "小个子穿搭", "风衣", "显瘦", "日常", "通勤", "早秋", "ootd", "多标签"],
        shuffle_tags=True,
    )
    assert prepared[0] == "核心AI穿搭"
    assert len(prepared) == 8

    # 2. Build a textured 160x160 test image (non-flat so real dHash applies)
    img = Image.new("RGB", (160, 160), (240, 225, 210))
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 25, 95, 130], fill=(110, 75, 55))
    draw.ellipse([75, 40, 145, 120], fill=(180, 130, 95))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    textured_b64 = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    assert len(_compute_dhash(img)) == 16

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 3. Settings round-trip for publish anti-risk flags
        res_set = await client.patch(
            "/api/settings",
            json={
                "publish_media_perturb_enabled": True,
                "publish_media_dedup_enabled": True,
                "publish_precheck_enabled": True,
                "publish_pre_warmup_enabled": True,
                "publish_shuffle_tags": True,
            },
        )
        assert res_set.status_code == 200

        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            # 4. Compliance pre-check blocks prohibited/off-platform cues in publish mode
            res_bad = await client.post(
                "/api/publish",
                json={
                    "device_udid": v_udid,
                    "title": "全网最低价穿搭分享",
                    "content": "喜欢加vx看详情",
                    "tags": ["AI穿搭"],
                    "images": [textured_b64],
                    "mode": "publish",
                    "respect_golden_window": False,
                },
            )
            assert res_bad.status_code == 400
            assert "发布合规预检拦截" in res_bad.json()["detail"]

            # 5. Clean publish succeeds and saves dHash + perturbed JPEG
            res_ok = await client.post(
                "/api/publish",
                json={
                    "device_udid": v_udid,
                    "title": "秋日美拉德大衣日常分享",
                    "content": "温暖又显瘦的一身日常搭配灵感",
                    "tags": ["AI穿搭", "美拉德穿搭"],
                    "images": [textured_b64],
                    "mode": "publish",
                    "respect_golden_window": False,
                },
            )
            assert res_ok.status_code == 200

            # 6. Duplicate/similar image pushed again in publish mode is blocked by dHash dedup
            res_dup = await client.post(
                "/api/publish",
                json={
                    "device_udid": v_udid,
                    "title": "换个标题重发同一套图",
                    "content": "再来一次相同构图测试",
                    "tags": ["AI穿搭"],
                    "images": [textured_b64],
                    "mode": "publish",
                    "respect_golden_window": False,
                },
            )
            assert res_dup.status_code == 400
            assert "图片指纹去重拦截" in res_dup.json()["detail"]

            # 7. Draft mode bypasses hard block cleanly for manual inspection
            res_draft = await client.post(
                "/api/publish",
                json={
                    "device_udid": v_udid,
                    "title": "草稿箱测试保存",
                    "content": "先存草稿查看排版",
                    "tags": ["AI穿搭"],
                    "images": [textured_b64],
                    "mode": "draft",
                },
            )
            assert res_draft.status_code == 200
        finally:
            await device_manager.remove_virtual_device(v_udid)


@pytest.mark.asyncio
async def test_browse_rule_antidrift_verification_and_audit(isolated_db) -> None:
    from backend.config import SCREENSHOT_DIR

    app = create_app()
    transport = ASGITransport(app=app)
    created_shots: list[str] = []
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            vdev = device_manager.get_runtime(v_udid).driver

            # 1. Horizontal scrolled category + first-screen ads + unexpected wrong-page drift
            res_rule = await client.post(
                "/api/browse-rules",
                json={
                    "name": "防跑偏健身闭环校验规则",
                    "rule_mode": "discover_category",
                    "target_channel": "发现",
                    "content_category": "健身",
                    "match_keywords": "显瘦,风衣,大衣",
                    "duration_minutes": 1,
                    "min_stay_sec": 1,
                    "max_stay_sec": 1,
                    "visit_creator_profiles": False,
                    "switch_content_modes": False,
                    "strict_match": False,
                    "weight": 120,
                    "use_in_auto_rhythm": True,
                    "enabled": True,
                },
            )
            assert res_rule.status_code == 200
            rule_id = res_rule.json()["id"]

            vdev.sim_extra_category = "健身"
            vdev.sim_force_ad_first_screen = True
            vdev.sim_drift_once_to_wrong_page = True

            res_run = await client.post(
                f"/api/browse-rules/{rule_id}/run",
                json={"udids": [v_udid], "duration_seconds": 8, "auto_resume_worker": False},
            )
            assert res_run.status_code == 200
            for _ in range(56):
                await asyncio.sleep(0.25)
                sess = next(s for s in (await client.get("/api/browse/status")).json() if s["udid"] == v_udid)
                if not sess["running"]:
                    break

            assert vdev.sim_category_bar_scrolled is True
            assert vdev.home_category == "健身"

            audits = (await client.get(f"/api/browse-audits?rule_id={rule_id}")).json()
            assert len(audits) == 1
            a1 = audits[0]
            created_shots.extend(a1["screenshot_urls"])
            assert a1["target_verified"] is True
            assert a1["ad_skipped_count"] >= 2
            assert a1["drift_repairs_count"] >= 1
            assert a1["matched_notes_count"] >= 1
            assert a1["off_topic_notes_count"] == 0
            assert a1["match_rate_pct"] == 100.0
            assert len(a1["entries"]) >= 1
            assert any(ev["kind"] == "drift_repaired" for ev in a1["timeline"])
            assert any(ev["kind"] == "category_scroll_found" for ev in a1["timeline"])
            assert len(a1["screenshot_urls"]) >= 1
            res_img = await client.get(a1["screenshot_urls"][0])
            assert res_img.status_code == 200

            # 2. Strict match mode avoids blind fallback clicks when match_keywords never appear
            vdev.sim_force_ad_first_screen = False
            vdev.sim_drift_once_to_wrong_page = False
            res_strict = await client.post(
                "/api/browse-rules",
                json={
                    "name": "严格不盲点搜索规则",
                    "rule_mode": "search",
                    "search_keywords": "美拉德风衣",
                    "search_tab": "图文",
                    "match_keywords": "完全不会出现的无关词XYZ",
                    "duration_minutes": 1,
                    "min_stay_sec": 1,
                    "max_stay_sec": 1,
                    "visit_creator_profiles": False,
                    "switch_content_modes": False,
                    "strict_match": True,
                    "weight": 100,
                    "use_in_auto_rhythm": False,
                    "enabled": True,
                },
            )
            assert res_strict.status_code == 200
            strict_id = res_strict.json()["id"]
            assert res_strict.json()["rule"]["strict_match"] is True

            res_run2 = await client.post(
                f"/api/browse-rules/{strict_id}/run",
                json={"udids": [v_udid], "duration_seconds": 4, "auto_resume_worker": False},
            )
            assert res_run2.status_code == 200
            for _ in range(40):
                await asyncio.sleep(0.25)
                sess2 = next(s for s in (await client.get("/api/browse/status")).json() if s["udid"] == v_udid)
                if not sess2["running"]:
                    break

            audits2 = (await client.get(f"/api/browse-audits?rule_id={strict_id}")).json()
            assert len(audits2) == 1
            a2 = audits2[0]
            created_shots.extend(a2["screenshot_urls"])
            assert a2["target_verified"] is True
            assert a2["fallback_clicks_count"] == 0
            assert a2["notes_viewed"] == 0
            assert any(ev["kind"] == "strict_skip" for ev in a2["timeline"])
        finally:
            await publish_manager.user_sim.stop_all()
            await device_manager.remove_virtual_device(v_udid)
            for u in created_shots:
                fname = u.rsplit("/", 1)[-1]
                (SCREENSHOT_DIR / fname).unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_wda_resilience_chunking_and_exc_formatting() -> None:
    import httpx
    from backend.core.wda_client import WDAClient, _chunk_input_text, format_exc_reason

    # 1. Empty ReadTimeout must never format to empty string
    msg = format_exc_reason(httpx.ReadTimeout(""))
    assert "ReadTimeout" in msg and len(msg) > 15

    # 2. Long body uses paragraph chunking instead of 50+ micro-bursts
    long_body = (
        "一件烟蓝马甲，按明天要穿的外套和下装翻。🧶\n\n"
        "① 配直筒裤：白衬衫翻出小领子，奶油圆领只留一圈浅色。\n"
        "② 配半裙：细条纹衬衫和窄半高领，看看哪一种更衬深蓝裙。\n"
        "③ 加短外套：固定同一件灰夹克，比较衬衫袖口和贴腕针织袖口露出来的样子。\n"
    )
    chunks = _chunk_input_text(long_body, humanize=True)
    assert 3 <= len(chunks) <= 10
    assert "".join(chunks) == long_body

    # 3. WDAClient retries cleanly after RemoteProtocolError keep-alive drop + strips failing emoji cleanly
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if request.url.path.endswith("/wda/keys"):
            body = json.loads(request.content.decode("utf-8"))
            val = "".join(body.get("value", []))
            if "🧶" in val:
                return httpx.Response(500, json={"error": "typing failed"})
            return httpx.Response(200, json={"value": None})
        return httpx.Response(200, json={"value": {"ready": True, "width": 390, "height": 844}})

    import json
    client = WDAClient(wda_port=18100, mjpeg_port=19100, transport=httpx.MockTransport(handler))
    client._session_id = "sid-1"
    try:
        st = await client.status()
        assert st["value"]["ready"] is True
        assert len(calls) == 2

        await client.input_text("早春马甲🧶叠穿", humanize=False)
        assert any(p.endswith("/wda/keys") for _, p in calls)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_publish_closed_loop_fail_fast_orphan_recovery_and_run_now(isolated_db, monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.models.orm import PublishTask

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            # 1. Stale 'running' orphan task gets cleanly recovered on startup
            async with isolated_db() as session:
                stale_task = PublishTask(
                    device_udid=v_udid,
                    title="卡死残留草稿",
                    content="测试断线恢复",
                    tags_json="[]",
                    media_paths_json="[]",
                    mode="draft",
                    status="running",
                    progress_message="正在填写笔记标题与正文标签...",
                )
                session.add(stale_task)
                await session.commit()
                await session.refresh(stale_task)
                stale_id = stale_task.id

            recovered = await publish_manager.recover_stale_running_tasks()
            assert recovered >= 1
            t_rec = (await client.get(f"/api/publish/tasks/{stale_id}")).json()
            assert t_rec["status"] == "failed"
            assert t_rec["error_message"]

            # 2. run-now clears future scheduled_at, force-fail resets running state
            buf = io.BytesIO()
            Image.new("RGB", (140, 140), (190, 160, 140)).save(buf, format="JPEG")
            b64_img = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
            future_iso = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
            res_sched = await client.post(
                "/api/publish",
                json={
                    "device_udid": v_udid,
                    "title": "定时插队测试笔记",
                    "content": "正文测试",
                    "tags": ["AI穿搭"],
                    "images": [b64_img],
                    "mode": "publish",
                    "scheduled_at": future_iso,
                },
            )
            assert res_sched.status_code == 200
            tid = res_sched.json()["task_ids"][0]
            assert (await client.get(f"/api/publish/tasks/{tid}")).json()["scheduled_at"] is not None

            res_now = await client.post(f"/api/publish/tasks/{tid}/run-now")
            assert res_now.status_code == 200
            t_now = (await client.get(f"/api/publish/tasks/{tid}")).json()
            assert t_now["scheduled_at"] is None
            assert t_now["status"] == "queued"

            async with isolated_db() as session:
                row = await session.get(PublishTask, tid)
                row.status = "running"
                await session.commit()
            res_ff = await client.post(f"/api/publish/tasks/{tid}/force-fail")
            assert res_ff.status_code == 200
            assert (await client.get(f"/api/publish/tasks/{tid}")).json()["status"] == "failed"

            # 3. Real publish flow fails fast if screen stays in iOS Photos ('图库') instead of blind-typing
            typed_calls: list[str] = []

            class _FakePhotosTrappedDriver:
                async def launch_app(self, bundle_id: str = "") -> None:
                    return None

                async def active_app_bundle_id(self) -> str:
                    return "com.apple.mobileslideshow"

                async def screenshot_bytes(self) -> bytes:
                    return b"fakeimg"

                async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
                    return None

                async def swipe_norm(self, *args, **kwargs) -> None:
                    return None

                async def input_text(self, text: str, **kwargs) -> None:
                    typed_calls.append(text)

            async def fake_analyze(_: bytes) -> ScreenPerception:
                return ScreenPerception(
                    scene="OTHER",
                    blocks=[OCRBlock(text="图库", x=0.1, y=0.07, w=0.1, h=0.04)],
                    full_text="17:54 | 图库 | 2022年9月 | 选择 | 全部",
                )

            import backend.automation.publisher as pub_mod
            with monkeypatch.context() as mp:
                mp.setattr(pub_mod, "analyze_screen", fake_analyze)
                ok, err = await publish_manager._execute_real_xhs_publish(
                    tid,
                    _FakePhotosTrappedDriver(),
                    "测试标题",
                    "测试正文",
                    ["穿搭"],
                    1,
                    "draft",
                    pre_warmup=False,
                )
            assert ok is False
            assert ("选图页面" in err or "编辑页" in err)
            assert typed_calls == []

            # 4. Full real-iOS state-machine simulation (NoteDetail recovery -> '+' Action Sheet -> Picker -> Editor -> AI modal dismiss -> 发笔记)
            # Verify OCR scene classifier distinguishes Note Detail with 相关搜索+关注+发现 from Home Feed
            import backend.automation.ocr_perception as ocr_mod
            async def _fake_rec(_: bytes):
                return [
                    OCRBlock(text="小猫妹", x=0.2, y=0.07, w=0.2, h=0.04),
                    OCRBlock(text="关注", x=0.75, y=0.07, w=0.1, h=0.04),
                    OCRBlock(text="发现穿搭好物", x=0.2, y=0.35, w=0.4, h=0.05),
                    OCRBlock(text="相关搜索：卫仕爆爆袋", x=0.2, y=0.80, w=0.5, h=0.04),
                ]
            with monkeypatch.context() as mp:
                mp.setattr(ocr_mod, "recognize_image_bytes", _fake_rec)
                parsed_det = await ocr_mod.analyze_screen(b"fake")
            assert parsed_det.scene == "XHS_NOTE_DETAIL"

            # Verify real Xiaohongshu Search Results bar ('搜索' + '全部=' + '图片/视频/综合' without '取消')
            async def _fake_search_rec(_: bytes):
                return [
                    OCRBlock(text="美拉德风衣", x=0.22, y=0.06, w=0.30, h=0.04),
                    OCRBlock(text="搜索", x=0.86, y=0.06, w=0.08, h=0.04),
                    OCRBlock(text="全部=", x=0.08, y=0.11, w=0.08, h=0.04),
                    OCRBlock(text="图片", x=0.51, y=0.11, w=0.08, h=0.04),
                    OCRBlock(text="视频", x=0.65, y=0.11, w=0.08, h=0.04),
                    OCRBlock(text="最新", x=0.39, y=0.15, w=0.08, h=0.04),
                ]
            with monkeypatch.context() as mp:
                mp.setattr(ocr_mod, "recognize_image_bytes", _fake_search_rec)
                parsed_sr = await ocr_mod.analyze_screen(b"fake")
            assert parsed_sr.scene == "XHS_SEARCH_RESULTS"

            stage_calls: list[tuple[str, float, float]] = []

            class _FakeRealXHSFlowDriver:
                def __init__(self) -> None:
                    self.stage = "note_detail"  # -> home -> action_sheet -> picker -> filter -> editor -> ai_decl -> editor_clean -> published
                    self.typed: list[str] = []

                async def launch_app(self, bundle_id: str = "") -> None:
                    if self.stage == "note_detail":
                        self.stage = "home"

                async def terminate_app(self, bundle_id: str = "") -> None:
                    self.stage = "home"

                async def active_app_bundle_id(self) -> str:
                    return "com.xingin.discover"

                async def screenshot_bytes(self) -> bytes:
                    return b"fakeimg"

                async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
                    stage_calls.append((self.stage, round(nx, 2), round(ny, 2)))
                    if self.stage == "note_detail" and ny < 0.15:
                        self.stage = "home"
                    elif self.stage == "home" and 0.40 <= nx <= 0.60 and ny >= 0.88:
                        self.stage = "action_sheet"
                    elif self.stage == "action_sheet" and 0.65 <= ny <= 0.77:
                        self.stage = "picker"
                    elif self.stage == "picker" and nx >= 0.80 and ny >= 0.88:
                        self.stage = "filter"
                    elif self.stage == "filter" and nx >= 0.80 and ny >= 0.88:
                        self.stage = "editor"
                    elif self.stage == "editor" and 0.78 <= ny <= 0.88 and nx <= 0.35:
                        self.stage = "ai_decl"
                    elif self.stage == "ai_decl" and 0.74 <= ny <= 0.82:
                        self.stage = "ai_decl_selected"
                    elif self.stage == "ai_decl_selected" and ny <= 0.42:
                        self.stage = "editor_ready"
                    elif self.stage == "editor_ready" and nx >= 0.55 and ny >= 0.88:
                        self.stage = "published"

                async def swipe_norm(self, *args, **kwargs) -> None:
                    return None

                async def input_text(self, text: str, **kwargs) -> None:
                    self.typed.append(text)

            flow_drv = _FakeRealXHSFlowDriver()

            async def fake_flow_analyze(_: bytes) -> ScreenPerception:
                st = flow_drv.stage
                if st == "note_detail":
                    return ScreenPerception(
                        scene="XHS_NOTE_DETAIL",
                        blocks=[OCRBlock(text="<", x=0.05, y=0.05, w=0.05, h=0.04), OCRBlock(text="相关搜索：测试", x=0.2, y=0.80, w=0.4, h=0.04)],
                        full_text="< | 小猫妹 | 关注 | 相关搜索：测试",
                    )
                if st == "home":
                    return ScreenPerception(
                        scene="XHS_HOME_FEED",
                        blocks=[
                            OCRBlock(text="首页", x=0.08, y=0.92, w=0.08, h=0.04),
                            OCRBlock(text="消息", x=0.68, y=0.92, w=0.08, h=0.04),
                            OCRBlock(text="我", x=0.86, y=0.92, w=0.06, h=0.04),
                        ],
                        full_text="发现 | 关注 | 首页 | 消息 | 我",
                    )
                if st == "action_sheet":
                    return ScreenPerception(
                        scene="OTHER",
                        blocks=[
                            OCRBlock(text="从相册选择", x=0.38, y=0.70, w=0.24, h=0.04),
                            OCRBlock(text="相机", x=0.45, y=0.76, w=0.10, h=0.04),
                            OCRBlock(text="写文字", x=0.42, y=0.84, w=0.16, h=0.04),
                            OCRBlock(text="取消", x=0.45, y=0.91, w=0.10, h=0.04),
                        ],
                        full_text="从相册选择 | 相机 | 拍摄与直播 | 写文字 | 取消",
                    )
                if st == "picker":
                    return ScreenPerception(
                        scene="OTHER",
                        blocks=[OCRBlock(text="下一步", x=0.82, y=0.90, w=0.12, h=0.05)],
                        full_text="全部 | 视频 | 照片 | 下一步",
                    )
                if st == "filter":
                    return ScreenPerception(
                        scene="OTHER",
                        blocks=[OCRBlock(text="下一步", x=0.82, y=0.90, w=0.12, h=0.05)],
                        full_text="选择音乐 | 滤镜 | 文字 | 下一步",
                    )
                if st in ("editor", "editor_ready"):
                    return ScreenPerception(
                        scene="OTHER",
                        blocks=[
                            OCRBlock(text="存草稿", x=0.82, y=0.05, w=0.10, h=0.04),
                            OCRBlock(text="添加标题", x=0.08, y=0.22, w=0.16, h=0.04),
                            OCRBlock(text="添加正文", x=0.08, y=0.26, w=0.16, h=0.04),
                            OCRBlock(text="笔记内容声明＞", x=0.08, y=0.81, w=0.22, h=0.04),
                            OCRBlock(text="发笔记", x=0.62, y=0.91, w=0.14, h=0.05),
                        ],
                        full_text="存草稿 | 添加标题 | 添加正文 | 笔记内容声明＞ | 发日常 | 发笔记",
                    )
                if st in ("ai_decl", "ai_decl_selected"):
                    return ScreenPerception(
                        scene="OTHER",
                        blocks=[
                            OCRBlock(text="存草稿", x=0.82, y=0.05, w=0.10, h=0.04),
                            OCRBlock(text="含AI合成内容", x=0.12, y=0.76, w=0.20, h=0.04),
                            OCRBlock(text="无需声明", x=0.10, y=0.93, w=0.14, h=0.04),
                        ],
                        full_text="存草稿 | 原创声明 | 含AI合成内容 | 无需声明",
                    )
                return ScreenPerception(scene="XHS_HOME_FEED", blocks=[], full_text="发布成功")

            monkeypatch.setattr(pub_mod, "analyze_screen", fake_flow_analyze)
            ok2, err2 = await publish_manager._execute_real_xhs_publish(
                tid,
                flow_drv,
                "真实UI适配测试",
                "正文一段两段",
                ["穿搭"],
                2,
                "publish",
                mark_ai_content=True,
                pre_warmup=False,
            )
            assert ok2 is True, f"unexpected error: {err2}"
            assert flow_drv.stage == "published"
            assert "真实UI适配测试" in flow_drv.typed
        finally:
            await device_manager.remove_virtual_device(v_udid)


@pytest.mark.asyncio
async def test_visual_photo_picker_matches_exact_images_and_fails_loud_when_missing(isolated_db, monkeypatch, tmp_path):
    """Verify XML + visual picker ignores videos, picks newest duplicates & scrolls uncovered tray rows."""
    import io
    from PIL import Image, ImageDraw
    from backend.automation.photo_picker import parse_picker_xml
    from backend.automation.worker import WorkerRegistry
    from backend.automation.publisher import PublishManager
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.core.device_manager import DeviceManager
    import backend.automation.publisher as pub_mod

    def _make_pattern_img(path: Path, bg: tuple[int, int, int], fg: tuple[int, int, int], shape: str) -> Image.Image:
        im = Image.new("RGB", (300, 400), bg)
        draw = ImageDraw.Draw(im)
        if shape == "diag":
            draw.polygon([(20, 40), (280, 60), (240, 360), (40, 320)], fill=fg)
            draw.ellipse((90, 120, 210, 240), fill=(250, 245, 235))
        elif shape == "bars":
            draw.rectangle((30, 50, 130, 360), fill=fg)
            draw.rectangle((160, 80, 270, 340), fill=(bg[0] // 2, 200, fg[2]))
        elif shape == "cross":
            draw.rectangle((110, 20, 190, 380), fill=fg)
            draw.rectangle((20, 150, 280, 230), fill=(240, 190, 70))
        else:
            draw.ellipse((40, 60, 260, 340), fill=fg)
        im.save(path, format="JPEG", quality=95)
        return im

    def _center_sq(im: Image.Image, size: int = 138) -> Image.Image:
        cw, ch = im.size
        m = min(cw, ch)
        return im.crop(((cw - m) // 2, (ch - m) // 2, (cw + m) // 2, (ch + m) // 2)).resize((size, size))

    p1 = tmp_path / "01.jpg"
    p2 = tmp_path / "02.jpg"
    p3 = tmp_path / "03.jpg"
    distract_a = tmp_path / "dist_a.jpg"
    distract_b = tmp_path / "dist_b.jpg"
    im1 = _make_pattern_img(p1, (235, 220, 205), (45, 75, 130), "diag")
    im2 = _make_pattern_img(p2, (220, 235, 210), (165, 65, 75), "bars")
    im3 = _make_pattern_img(p3, (210, 220, 240), (35, 115, 95), "cross")
    dis_a = _make_pattern_img(distract_a, (60, 60, 65), (210, 210, 180), "circle")
    dis_b = _make_pattern_img(distract_b, (240, 235, 230), (120, 95, 75), "circle")

    # 15 cells (5 rows x 3 cols):
    # Row 0 (y=171): [video 3:36, older img2 copy, distractor A]
    # Row 1 (y=310): [distractor B, img1, distractor A]
    # Row 2 (y=448): [distractor B, distractor A, img2 (newer!)]
    # Row 3 (y=586): [distractor A, distractor B, distractor A]
    # Row 4 (y=725): [distractor B, img3 (covered once tray opens at y=735!), distractor A]
    grid_spec = [
        ("video_336", dis_a, True),
        ("img2_old", im2, False),
        ("dis_a", dis_a, False),
        ("dis_b", dis_b, False),
        ("img1", im1, False),
        ("dis_a2", dis_a, False),
        ("dis_b2", dis_b, False),
        ("dis_a3", dis_a, False),
        ("img2_new", im2, False),
        ("dis_a4", dis_a, False),
        ("dis_b3", dis_b, False),
        ("dis_a5", dis_a, False),
        ("dis_b4", dis_b, False),
        ("img3", im3, False),
        ("dis_a6", dis_a, False),
    ]

    class _PickerSimDriver:
        def __init__(self, spec):
            self.spec = spec
            self.stage = "picker"
            self.scroll_offset = 0.0
            self.selected_indices: list[int] = []
            self.tapped_tags: list[str] = []
            self.typed: list[str] = []

        async def launch_app(self, bundle_id: str = "") -> None:
            return None

        async def active_app_bundle_id(self) -> str:
            return "com.xingin.discover"

        async def window_size(self) -> tuple[int, int]:
            return (414, 896)

        def _tray_top(self) -> float:
            return 735.0 if self.selected_indices else 896.0

        def _cell_rect(self, idx: int) -> tuple[float, float, float, float]:
            row = idx // 3
            col = idx % 3
            x = col * 138.0
            y = 171.0 + row * 138.5 - self.scroll_offset
            return (x, y, 138.0, 138.0)

        async def screenshot_bytes(self) -> bytes:
            im = Image.new("RGB", (414, 896), (20, 20, 22))
            draw = ImageDraw.Draw(im)
            if self.stage == "picker":
                for idx, (_, src_im, _) in enumerate(self.spec):
                    x, y, w, h = self._cell_rect(idx)
                    if y + h < 132 or y > 896:
                        continue
                    im.paste(_center_sq(src_im, 138), (int(x), int(y)))
                    # Draw circle checkbox overlay top-right to verify robustness against overlay
                    fill_col = (255, 50, 75) if idx in self.selected_indices else (60, 60, 60)
                    draw.ellipse((x + 108, y + 5, x + 132, y + 29), fill=fill_col, outline=(255, 255, 255), width=2)
                # Header mask (y=0..132)
                draw.rectangle((0, 0, 414, 132), fill=(18, 18, 20))
                if self.selected_indices:
                    draw.rectangle((0, 735, 414, 896), fill=(22, 22, 25))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=92)
            return buf.getvalue()

        async def source_xml(self) -> str:
            if self.stage != "picker":
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeButton type="XCUIElementTypeButton" name="存草稿" label="存草稿" visible="true" x="28" y="810" width="52" height="44"/>'
                    '</XCUIElementTypeApplication>'
                )
            tray_top = self._tray_top()
            lines = [
                '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">',
                '<XCUIElementTypeButton type="XCUIElementTypeButton" name="全部" label="全部" value="1" traits="Selected, Button" visible="true" x="0" y="88" width="83" height="44"/>',
                '<XCUIElementTypeButton type="XCUIElementTypeButton" name="照片" label="照片" visible="true" x="165" y="88" width="84" height="44"/>',
                '<XCUIElementTypeCollectionView type="XCUIElementTypeCollectionView" visible="true" x="0" y="132" width="414" height="764">',
            ]
            for idx, (_, _, is_vid) in enumerate(self.spec):
                x, y, w, h = self._cell_rect(idx)
                bx, by = x + 108, y + 5
                bvis = "true" if (by + 12 >= 136 and by + 12 <= tray_top - 4) else "false"
                sel = idx in self.selected_indices
                bname = str(self.selected_indices.index(idx) + 1) if sel else "capa photo3 c"
                btraits = "Selected, Button" if sel else "Button"
                bval = ' value="1"' if sel else ""
                lines.append(f'<XCUIElementTypeCell type="XCUIElementTypeCell" index="{idx}" visible="true" x="{int(x)}" y="{int(y)}" width="138" height="138">')
                lines.append(f'<XCUIElementTypeButton type="XCUIElementTypeButton" name="{bname}" label="{bname}"{bval} traits="{btraits}" visible="{bvis}" x="{int(bx)}" y="{int(by)}" width="25" height="25"/>')
                if is_vid:
                    lines.append(f'<XCUIElementTypeStaticText type="XCUIElementTypeStaticText" name="3:36" label="3:36" value="3:36" visible="true" x="{int(x + 95)}" y="{int(y + 115)}" width="38" height="18"/>')
                lines.append("</XCUIElementTypeCell>")
            lines.append("</XCUIElementTypeCollectionView>")
            if self.selected_indices:
                # Tray CollectionView with 54x54 cells must NOT pollute grid cell list
                lines.append('<XCUIElementTypeCollectionView type="XCUIElementTypeCollectionView" visible="true" x="0" y="735" width="414" height="75">')
                lines.append('<XCUIElementTypeCell type="XCUIElementTypeCell" visible="true" x="16" y="738" width="54" height="54"/>')
                lines.append("</XCUIElementTypeCollectionView>")
                lines.append('<XCUIElementTypeButton type="XCUIElementTypeButton" name="下一步" label="下一步" visible="true" x="212" y="814" width="186" height="40">')
                lines.append(f'<XCUIElementTypeStaticText type="XCUIElementTypeStaticText" name="下一步({len(self.selected_indices)})" label="下一步({len(self.selected_indices)})" value="下一步({len(self.selected_indices)})" visible="false" x="275" y="825" width="61" height="18"/>')
                lines.append("</XCUIElementTypeButton>")
            lines.append("</XCUIElementTypeApplication>")
            return "\n".join(lines)

        async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
            px, py = nx * 414.0, ny * 896.0
            if self.stage == "picker":
                if self.selected_indices and 210 <= px <= 400 and 812 <= py <= 858:
                    self.tapped_tags.append("下一步")
                    self.stage = "editor"
                    return
                tray_top = self._tray_top()
                for idx, (tag, _, _) in enumerate(self.spec):
                    x, y, w, h = self._cell_rect(idx)
                    bx, by = x + 108, y + 5
                    if by + 12 >= 136 and by + 12 <= tray_top - 4 and (bx - 4) <= px <= (bx + 29) and (by - 4) <= py <= (by + 29):
                        if idx in self.selected_indices:
                            self.selected_indices.remove(idx)
                        else:
                            self.selected_indices.append(idx)
                        self.tapped_tags.append(tag)
                        return
            elif self.stage == "editor" and py >= 800 and px <= 100:
                self.tapped_tags.append("存草稿")
                self.stage = "drafted"

        async def swipe_norm(self, fx: float, fy: float, tx: float, ty: float, **kwargs) -> None:
            if self.stage == "picker":
                dy_pts = (fy - ty) * 896.0
                max_scroll = 150.0 if self.selected_indices else 0.0
                self.scroll_offset = max(0.0, min(max_scroll, self.scroll_offset + dy_pts * 0.5))

        async def input_text(self, text: str, **kwargs) -> None:
            self.typed.append(text)

    # First verify XML parser ignores 54x54 tray cells and identifies 3:36 video
    sim = _PickerSimDriver(grid_spec)
    sim.selected_indices.append(4)
    parsed = parse_picker_xml(await sim.source_xml(), 414.0, 896.0)
    assert parsed is not None
    assert len(parsed.cells) == 15  # 54x54 tray cell excluded
    assert parsed.cells[0].is_video is True
    assert parsed.cells[4].is_selected is True
    assert parsed.selected_count == 1
    assert parsed.next_btn_visible is True
    sim.selected_indices.clear()

    dm = DeviceManager()
    pm = PublishManager(dm, WorkerRegistry(dm))

    async def fake_picker_analyze(_: bytes) -> ScreenPerception:
        if sim.stage == "picker":
            # Simulate OCR missing white-on-red '下一步' text so XML fallback must also work
            return ScreenPerception(scene="OTHER", blocks=[], full_text="最近项目 | 全部 | 照片")
        if sim.stage == "editor":
            # Simulate OCR missing small bottom-left '存草稿' label so XML fallback is verified
            return ScreenPerception(
                scene="OTHER",
                blocks=[
                    OCRBlock(text="填写标题", x=0.08, y=0.22, w=0.20, h=0.04),
                    OCRBlock(text="添加正文", x=0.08, y=0.30, w=0.20, h=0.04),
                ],
                full_text="填写标题 | 添加正文",
            )
        return ScreenPerception(scene="OTHER", blocks=[], full_text="已保存草稿")

    monkeypatch.setattr(pub_mod, "analyze_screen", fake_picker_analyze)
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(pub_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))

    ok, err = await pm._execute_real_xhs_publish(
        99,
        sim,
        "马甲通勤8套",
        "正文内容测试",
        ["穿搭"],
        3,
        "draft",
        mark_ai_content=False,
        pre_warmup=False,
        media_paths=[p1, p2, p3],
    )
    assert ok is True, f"unexpected failure: {err}"
    assert sim.stage == "drafted"
    # Selected order must be img1 -> img2_new (not img2_old!) -> img3 (uncovered by scrolling!) -> 下一步 -> 存草稿
    assert sim.tapped_tags == ["img1", "img2_new", "img3", "下一步", "存草稿"]

    # Negative test: when target images are missing from album, fail loudly without picking wrong cells
    bad_spec = [("video_336", dis_a, True), ("dis_a", dis_a, False), ("dis_b", dis_b, False)] * 5
    bad_sim = _PickerSimDriver(bad_spec)
    sim = bad_sim  # reuse fake_picker_analyze reference
    ok_bad, err_bad = await pm._execute_real_xhs_publish(
        100,
        bad_sim,
        "不存在的图片",
        "正文内容测试",
        ["穿搭"],
        1,
        "draft",
        mark_ai_content=False,
        pre_warmup=False,
        media_paths=[p1],
    )
    assert ok_bad is False
    assert "匹配到第 1/1 张" in err_bad
    assert bad_sim.tapped_tags == []


@pytest.mark.asyncio
async def test_ai_content_declaration_real_sheet_scroll_spacing_and_verification(isolated_db, monkeypatch):
    """Verify AI declaration scrolls past 高级选项, matches spaced '含 AI 合成内容', retries radio circle, and fails loud."""
    import io
    from PIL import Image, ImageDraw
    from backend.automation.worker import WorkerRegistry
    from backend.automation.publisher import PublishManager
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.core.device_manager import DeviceManager
    import backend.automation.publisher as pub_mod

    class _AIDeclDriver:
        def __init__(self, *, require_radio_circle: bool = True, always_fail_toggle: bool = False):
            self.stage = "editor_top"  # editor_top -> editor_scrolled -> sheet_open -> editor_done -> drafted
            self.require_radio_circle = require_radio_circle
            self.always_fail_toggle = always_fail_toggle
            self.ai_checked = False
            self.events: list[str] = []
            self.typed: list[str] = []

        async def launch_app(self, bundle_id: str = "") -> None:
            return None

        async def active_app_bundle_id(self) -> str:
            return "com.xingin.discover"

        async def window_size(self) -> tuple[int, int]:
            return (414, 896)

        async def screenshot_bytes(self) -> bytes:
            im = Image.new("RGB", (414, 896), (22, 22, 24))
            draw = ImageDraw.Draw(im)
            if self.stage == "sheet_open":
                draw.rectangle((0, 435, 414, 896), fill=(35, 35, 38))
                # AI row at y=671..720 (center cy=695 -> 0.776); right circle at x=372 (0.898)
                ai_col = (230, 230, 235) if self.ai_checked else (50, 50, 54)
                draw.ellipse((360, 683, 384, 707), fill=ai_col)
                # 无需声明 at y=828..876 (center cy=852 -> 0.951)
                un_col = (50, 50, 54) if self.ai_checked else (230, 230, 235)
                draw.ellipse((360, 840, 384, 864), fill=un_col)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=92)
            return buf.getvalue()

        async def source_xml(self) -> str:
            if self.stage == "editor_top":
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeButton type="XCUIElementTypeButton" name="存草稿" label="存草稿" visible="true" x="320" y="52" width="78" height="28"/>'
                    '<XCUIElementTypeButton type="XCUIElementTypeButton" name="高级选项" label="高级选项" visible="true" x="0" y="680" width="414" height="44"/>'
                    "</XCUIElementTypeApplication>"
                )
            if self.stage in ("editor_scrolled", "editor_done", "drafted"):
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeButton type="XCUIElementTypeButton" name="存草稿" label="存草稿" visible="true" x="320" y="52" width="78" height="28"/>'
                    '<XCUIElementTypeButton type="XCUIElementTypeButton" name="高级选项" label="高级选项" visible="true" x="0" y="520" width="414" height="44"/>'
                    '<XCUIElementTypeStaticText type="XCUIElementTypeStaticText" name="笔记内容声明" label="笔记内容声明" value="笔记内容声明" visible="true" x="16" y="580" width="78" height="18"/>'
                    "</XCUIElementTypeApplication>"
                )
            # sheet_open: includes accessible=false full-sheet wrapper AND accessible=true row with spaces
            return (
                '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                '<XCUIElementTypeOther type="XCUIElementTypeOther" name="原创声明 含 AI 合成内容 无需声明" accessible="false" visible="true" x="0" y="435" width="414" height="461">'
                '<XCUIElementTypeOther type="XCUIElementTypeOther" name="含 AI 合成内容" label="含 AI 合成内容" accessible="true" visible="true" x="16" y="671" width="382" height="49"/>'
                '<XCUIElementTypeOther type="XCUIElementTypeOther" name="无需声明" label="无需声明" accessible="true" visible="true" x="36" y="828" width="342" height="48"/>'
                "</XCUIElementTypeOther>"
                "</XCUIElementTypeApplication>"
            )

        async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
            px, py = nx * 414.0, ny * 896.0
            if self.stage == "editor_top" and 675 <= py <= 725:
                self.events.append("wrong_adv_options")
                return
            if self.stage == "editor_scrolled" and 570 <= py <= 605 and px <= 120:
                self.events.append("open_decl_sheet")
                self.stage = "sheet_open"
                return
            if self.stage == "sheet_open":
                if 668 <= py <= 722:
                    if self.always_fail_toggle:
                        self.events.append("tap_ai_ignored")
                    elif (not self.require_radio_circle) or px >= 340:
                        self.ai_checked = True
                        self.events.append("checked_ai_radio")
                    else:
                        self.events.append("tap_ai_row_center_no_toggle")
                    return
                if py <= 350:
                    self.events.append("dismiss_sheet")
                    self.stage = "editor_done"
                    return
            if self.stage in ("editor_done", "editor_scrolled") and px >= 310 and py <= 90:
                self.events.append("tap_save_draft")
                self.stage = "drafted"

        async def swipe_norm(self, fx: float, fy: float, tx: float, ty: float, **kwargs) -> None:
            if self.stage == "editor_top" and fy > ty:
                self.events.append("scroll_down_for_decl")
                self.stage = "editor_scrolled"

        async def input_text(self, text: str, **kwargs) -> None:
            self.typed.append(text)

    dm = DeviceManager()
    pm = PublishManager(dm, WorkerRegistry(dm))

    async def fake_ai_analyze(_: bytes) -> ScreenPerception:
        st = cur_drv.stage
        if st in ("editor_top", "editor_scrolled", "editor_done"):
            return ScreenPerception(
                scene="OTHER",
                blocks=[
                    OCRBlock(text="存草稿", x=0.77, y=0.05, w=0.18, h=0.03),
                    OCRBlock(text="添加标题", x=0.04, y=0.22, w=0.20, h=0.04),
                    OCRBlock(text="添加正文", x=0.04, y=0.28, w=0.20, h=0.04),
                ],
                full_text="存草稿 | 添加标题 | 添加正文",
            )
        if st == "sheet_open":
            # Keep literal spaces '含 AI 合成内容' as emitted by real Xiaohongshu React Native view
            return ScreenPerception(
                scene="OTHER",
                blocks=[
                    OCRBlock(text="原创声明", x=0.08, y=0.52, w=0.18, h=0.03),
                    OCRBlock(text="含 AI 合成内容", x=0.06, y=0.76, w=0.30, h=0.03),
                    OCRBlock(text="无需声明", x=0.08, y=0.93, w=0.16, h=0.03),
                ],
                full_text="原创声明 | 含 AI 合成内容 | 无需声明",
            )
        return ScreenPerception(scene="OTHER", blocks=[], full_text="已保存草稿")

    monkeypatch.setattr(pub_mod, "analyze_screen", fake_ai_analyze)
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(pub_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))

    # 1. Scroll finds 笔记内容声明 (without touching 高级选项), retries right radio circle, verifies & saves draft
    cur_drv = _AIDeclDriver(require_radio_circle=True, always_fail_toggle=False)
    ok_ai, err_ai = await pm._execute_real_xhs_publish(
        201, cur_drv, "AI宣言测试", "正文", ["穿搭"], 1, "draft", mark_ai_content=True, pre_warmup=False
    )
    assert ok_ai is True, f"unexpected error: {err_ai}"
    assert "wrong_adv_options" not in cur_drv.events
    assert "checked_ai_radio" in cur_drv.events
    assert cur_drv.ai_checked is True
    assert cur_drv.stage == "drafted"

    # 2. If radio still refuses to toggle on real modal, draft mode must FAIL loudly rather than save unmarked draft
    cur_drv = _AIDeclDriver(always_fail_toggle=True)
    ok_fail, err_fail = await pm._execute_real_xhs_publish(
        202, cur_drv, "AI未勾选阻断测试", "正文", ["穿搭"], 1, "draft", mark_ai_content=True, pre_warmup=False
    )
    assert ok_fail is False
    assert "含 AI 合成内容" in err_fail
    assert "tap_save_draft" not in cur_drv.events


@pytest.mark.asyncio
async def test_golden_window_weighted_random_morning_curfew_wake_and_benchmark(isolated_db) -> None:
    """Verify 06:15-06:50 curfew wake, in-window randomness, window guard, stagger clamp, pre-lock & benchmark."""
    import base64
    import io
    import random
    from datetime import datetime, timedelta, timezone
    from PIL import Image
    from backend.automation.daily_rhythm import (
        assign_golden_publish_plan,
        benchmark_golden_scheduler,
        to_local,
    )
    from backend.models.orm import AppSetting, PublishTask

    tz = datetime.now().astimezone().tzinfo
    day = datetime(2026, 12, 2, tzinfo=tz)  # Wednesday
    setting = AppSetting(
        id=1,
        daily_rhythm_enabled=True,
        curfew_start="00:00",
        curfew_end="10:00",
        daily_publish_limit=2,
        golden_slot_1_enabled=True,
        golden_slot_1_start="12:05",
        golden_slot_1_end="13:15",
        golden_slot_1_weight=35,
        golden_slot_2_enabled=True,
        golden_slot_2_start="18:45",
        golden_slot_2_end="20:30",
        golden_slot_2_weight=45,
        golden_slot_3_enabled=True,
        golden_slot_3_start="06:15",
        golden_slot_3_end="06:50",
        golden_slot_3_weight=20,
        golden_slot_3_allow_curfew_wake=True,
        golden_slot_pick_mode="weighted_random",
        golden_in_window_random=True,
        golden_strict_window_guard=True,
        publish_min_gap_minutes=90,
        publish_pre_lock_minutes=8,
    )

    # 1. In-window submit at 18:50 spreads randomly across remaining window [18:51:30, 20:27] (NOT 6~25s)
    rng = random.Random(123)
    in_win_now = day.replace(hour=18, minute=50, second=0)
    samples = [to_local(assign_golden_publish_plan(in_win_now, setting, [], rng=rng).scheduled_utc) for _ in range(30)]
    offsets_min = [(s - in_win_now).total_seconds() / 60.0 for s in samples]
    assert min(offsets_min) >= 1.4
    assert max(offsets_min) >= 35.0
    assert all(s.hour * 60 + s.minute <= 20 * 60 + 27 for s in samples)

    # 2. Weighted slot picking at 10:30 picks BOTH midday (12-13) and evening (18-20), not always slot 1
    morning_now = day.replace(hour=10, minute=30, second=0)
    picked_hours = [to_local(assign_golden_publish_plan(morning_now, setting, [], rng=rng).scheduled_utc).hour for _ in range(60)]
    assert any(12 <= h <= 13 for h in picked_hours)
    assert any(18 <= h <= 20 for h in picked_hours)

    # 3. Morning 06:15-06:50 slot allowed at 05:30 despite 00:00-10:00 curfew when allow_curfew_wake=True
    early_0530 = day.replace(hour=5, minute=30, second=0)
    morning_plan = assign_golden_publish_plan(
        early_0530,
        AppSetting(
            id=1,
            daily_rhythm_enabled=True,
            curfew_start="00:00",
            curfew_end="10:00",
            golden_slot_1_enabled=False,
            golden_slot_2_enabled=False,
            golden_slot_3_enabled=True,
            golden_slot_3_start="06:15",
            golden_slot_3_end="06:50",
            golden_slot_3_allow_curfew_wake=True,
        ),
        [],
        rng=rng,
    )
    m_loc = to_local(morning_plan.scheduled_utc)
    assert m_loc.date() == day.date()
    assert 6 * 60 + 15 <= m_loc.hour * 60 + m_loc.minute <= 6 * 60 + 50
    assert morning_plan.slot_name == "早班晨发档"

    # 4. API + Queue expiry guard + Curfew wake exemption + Pre-lock decoupling + Multi-device stagger clamp
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        v1 = (await client.post("/api/devices/virtual")).json()["data"]["udid"]
        v2 = (await client.post("/api/devices/virtual")).json()["data"]["udid"]
        try:
            buf = io.BytesIO()
            Image.new("RGB", (140, 140), (185, 165, 145)).save(buf, format="JPEG")
            b64_img = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

            res_p = await client.post(
                "/api/publish",
                json={
                    "target_udids": [v1, v2],
                    "title": "三档黄金随机调度测试",
                    "content": "测试多机防越窗错峰",
                    "tags": ["穿搭"],
                    "images": [b64_img],
                    "mode": "publish",
                    "respect_golden_window": True,
                },
            )
            assert res_p.status_code == 200
            tasks = res_p.json()["tasks"]
            assert len(tasks) == 2
            tid1, tid2 = tasks[0]["id"], tasks[1]["id"]
            assert tasks[0]["golden_slot_name"] != ""
            assert tasks[0]["window_expires_at"] is not None

            # Verify multi-device scheduled times both stay within their golden window bounds
            for t in tasks:
                st = to_local(datetime.fromisoformat(t["scheduled_at"]))
                exp = to_local(datetime.fromisoformat(t["window_expires_at"]))
                assert st <= exp

            # Reroll random time via API
            old_sched = tasks[0]["scheduled_at"]
            res_reroll = await client.post(f"/api/publish/tasks/{tid1}/reschedule-golden")
            assert res_reroll.status_code == 200
            assert res_reroll.json()["task"]["reschedule_count"] == 1
            assert res_reroll.json()["task"]["scheduled_at"] != old_sched

            # Simulate missed golden window at 15:30 -> _process_queue_tick MUST reschedule, NOT execute in cold hour!
            async with isolated_db() as db:
                row1 = await db.get(PublishTask, tid1)
                row1.scheduled_at = day.replace(hour=12, minute=25, second=0).astimezone(timezone.utc)
                row1.window_expires_at = day.replace(hour=13, minute=14, second=0).astimezone(timezone.utc)
                row1.golden_slot_name = "午休高峰第 1 档"
                row2 = await db.get(PublishTask, tid2)
                row2.status = "cancelled"
                await db.commit()

            cold_1530 = day.replace(hour=15, minute=30, second=0)
            dispatched, rescheduled = await publish_manager._process_queue_tick(
                now_utc=cold_1530.astimezone(timezone.utc), now_local=cold_1530
            )
            assert tid1 not in dispatched
            assert tid1 in rescheduled
            t1_after = (await client.get(f"/api/publish/tasks/{tid1}")).json()
            assert t1_after["reschedule_count"] >= 2
            new_sched_loc = to_local(datetime.fromisoformat(t1_after["scheduled_at"]))
            assert new_sched_loc > cold_1530

            # Morning 06:30 curfew wake: schedule row1 at 06:22 inside 06:15-06:50 while curfew is 00:00-10:00
            async with isolated_db() as db:
                row1 = await db.get(PublishTask, tid1)
                row1.scheduled_at = day.replace(hour=6, minute=22, second=0).astimezone(timezone.utc)
                row1.window_expires_at = day.replace(hour=6, minute=49, second=0).astimezone(timezone.utc)
                row1.golden_slot_name = "早班晨发档"
                await db.commit()

            # At 03:30 (curfew, outside 06:15-06:50): blocked cleanly
            rt1 = device_manager.get_runtime(v1)
            assert rt1 is not None
            await publish_manager.rhythm._tick_device(
                udid=v1, rt=rt1, setting=setting, now_local=day.replace(hour=3, minute=30), pub_rows=[], log_rows=[]
            )
            assert publish_manager.rhythm.plans[v1].stage == "curfew_sleep"

            # At 06:28 (inside 06:15-06:50 morning golden slot, though < 10:00 curfew): rhythm yields to waiting_publish and queue dispatches!
            async with isolated_db() as db:
                r_live = await db.get(PublishTask, tid1)
                pub_list = [r_live]
            t_0628 = day.replace(hour=6, minute=28, second=0)
            await publish_manager.rhythm._tick_device(
                udid=v1, rt=rt1, setting=setting, now_local=t_0628, pub_rows=pub_list, log_rows=[]
            )
            assert publish_manager.rhythm.plans[v1].stage == "waiting_publish"
            disp_morn, _ = await publish_manager._process_queue_tick(
                now_utc=t_0628.astimezone(timezone.utc), now_local=t_0628
            )
            assert tid1 in disp_morn
            # Wait deterministically until morning task finishes execution & releases device lock
            for _ in range(50):
                if tid1 not in publish_manager._inflight_task_ids and not publish_manager._lock_for(v1).locked():
                    break
                await asyncio.sleep(0.1)

            # Pre-lock decoupling: at 18:46 when next publish is 20:20 (> 8m away), rhythm does NOT freeze in waiting_publish
            far_pub = PublishTask(
                id=9902,
                device_udid=v1,
                title="远期晚档任务",
                status="queued",
                scheduled_at=day.replace(hour=20, minute=20).astimezone(timezone.utc),
                window_expires_at=day.replace(hour=20, minute=29).astimezone(timezone.utc),
            )
            publish_manager.rhythm.plans[v1].stage = "resting"
            publish_manager.rhythm.plans[v1].next_open_at = day.replace(hour=19, minute=30)
            await publish_manager.rhythm._tick_device(
                udid=v1, rt=rt1, setting=setting, now_local=day.replace(hour=18, minute=46), pub_rows=[far_pub], log_rows=[]
            )
            assert publish_manager.rhythm.plans[v1].stage != "waiting_publish"

            await publish_manager.rhythm._tick_device(
                udid=v1, rt=rt1, setting=setting, now_local=day.replace(hour=20, minute=14), pub_rows=[far_pub], log_rows=[]
            )
            assert publish_manager.rhythm.plans[v1].stage == "waiting_publish"

            # Offline Monte Carlo benchmark proof via API
            res_bm = await client.post("/api/rhythm/benchmark-golden?trials=400")
            assert res_bm.status_code == 200
            m = res_bm.json()["metrics"]
            assert m["upgraded_golden"]["cold_hour_leakage_pct"] == 0.0
            assert m["legacy_hold"]["cold_hour_leakage_pct"] > 0.0
            assert m["upgraded_golden"]["shannon_entropy_bits"] > m["fixed_cron"]["shannon_entropy_bits"]
            assert m["upgraded_golden"]["shannon_entropy_bits"] > m["legacy_hold"]["shannon_entropy_bits"]
            assert m["upgraded_golden"]["rhythm_deadlock_pct"] < m["legacy_hold"]["rhythm_deadlock_pct"]
        finally:
            await publish_manager.user_sim.stop_all()
            await device_manager.remove_virtual_device(v1)
            await device_manager.remove_virtual_device(v2)


@pytest.mark.asyncio
async def test_manual_reply_fail_loud_and_timestamp_utc(isolated_db, monkeypatch) -> None:
    from datetime import datetime
    import backend.automation.worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception, parse_xml_reply_ui
    from backend.core.device_manager import ManagedRuntime
    from backend.main import worker_registry
    from backend.models.orm import Device, RepliedRecord

    real_open_xml = (
        '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeTextView type="XCUIElementTypeTextView" value="" enabled="true" visible="true" x="24" y="411" width="366" height="40">'
        '<XCUIElementTypeStaticText value="回复 @Mashimaro🐰" enabled="true" visible="true" x="29" y="411" width="356" height="17"/>'
        '</XCUIElementTypeTextView>'
        '<XCUIElementTypeButton name="发送" label="发送" enabled="true" visible="true" x="344" y="470" width="58" height="32"/>'
        '<XCUIElementTypeKeyboard enabled="true" visible="true" x="0" y="595" width="414" height="243">'
        '<XCUIElementTypeButton name="发送" label="发送" enabled="true" visible="true" x="310" y="770" width="102" height="49"/>'
        '</XCUIElementTypeKeyboard>'
        '</XCUIElementTypeApplication>'
    )
    parsed_ui = parse_xml_reply_ui(real_open_xml)
    assert parsed_ui["keyboard_top"] == pytest.approx(595 / 896, abs=0.002)
    assert parsed_ui["send_btn"][0] == pytest.approx(373 / 414, abs=0.002)
    assert parsed_ui["send_btn"][1] == pytest.approx(486 / 896, abs=0.002)

    udid = "FAKE-REAL-REPLY-01"
    rec_time = datetime(2026, 11, 29, 13, 37, 38)  # naive UTC stored by SQLite
    async with isolated_db() as db:
        db.add(Device(udid=udid, name="Test iPhone", alias="测试真机", group_name="all", connection_type="usb"))
        rec = RepliedRecord(
            device_udid=udid,
            channel="comment",
            note_fingerprint="note-fp-sweater",
            note_title="一件烟蓝针织马甲，8套通勤穿法",
            user_name="Mashimaro &",
            comment_hash="hash-sweater-01",
            comment_text="酒红开衫",
            intent_type="PENDING",
            reply_text="",
            match_source="sync",
            status="pending",
            created_at=rec_time,
        )
        db.add(rec)
        await db.commit()
        await db.refresh(rec)
        rec_id = rec.id

    class _ManualReplySimDriver:
        def __init__(self) -> None:
            self.mode = "no_open"  # no_open | drop_input | ok_after_scroll
            self.scrolled = False
            self.reply_drawer = False
            self.in_detail = False
            self.typed_value = ""
            self.taps: list[tuple[float, float]] = []

        async def screenshot_bytes(self) -> bytes:
            return b"fake-jpeg"

        async def source_xml(self) -> str:
            if self.reply_drawer:
                escaped = self.typed_value.replace('"', "")
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    f'<XCUIElementTypeTextView type="XCUIElementTypeTextView" value="{escaped}" enabled="true" visible="true" x="24" y="411" width="366" height="40"/>'
                    '<XCUIElementTypeButton name="发送" label="发送" enabled="true" visible="true" x="344" y="470" width="58" height="32"/>'
                    '<XCUIElementTypeKeyboard enabled="true" visible="true" x="0" y="595" width="414" height="243">'
                    '<XCUIElementTypeButton name="发送" label="发送" enabled="true" visible="true" x="310" y="770" width="102" height="49"/>'
                    '</XCUIElementTypeKeyboard>'
                    '</XCUIElementTypeApplication>'
                )
            if self.in_detail:
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeButton name="返回" label="返回" enabled="true" visible="true" x="16" y="59" width="26" height="26"/>'
                    '</XCUIElementTypeApplication>'
                )
            return '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896"/>'

        async def tap_norm(self, x: float, y: float) -> None:
            self.taps.append((x, y))
            if self.mode == "no_open":
                return
            if self.reply_drawer and 0.85 <= x <= 0.96 and 0.50 <= y <= 0.58:
                # Non-keyboard send pill tapped -> submit and close drawer into note detail
                self.reply_drawer = False
                self.in_detail = True
                return
            if self.in_detail and x < 0.15 and y < 0.14:
                self.in_detail = False
                return
            if not self.reply_drawer and self.scrolled and 0.15 <= x <= 0.35 and 0.45 <= y <= 0.56:
                self.reply_drawer = True
            elif self.mode == "drop_input" and not self.reply_drawer and 0.15 <= x <= 0.35 and 0.22 <= y <= 0.30:
                self.reply_drawer = True

        async def swipe_norm(self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 340) -> None:
            if y1 > y2:
                self.scrolled = True

        async def input_text(self, text: str, submit: bool = False) -> None:
            if self.mode != "drop_input":
                self.typed_value = text

        async def launch_app(self, bundle_id: str) -> None:
            return

    sim = _ManualReplySimDriver()
    orig_sleep = asyncio.sleep

    async def fake_analyze(image_bytes: bytes, source_xml: str = "") -> ScreenPerception:
        if sim.reply_drawer:
            blocks = [
                OCRBlock(text="评论 3", x=0.04, y=0.12, w=0.10, h=0.02),
                OCRBlock(text="让大家听到你的声音", x=0.19, y=0.17, w=0.30, h=0.02),
                OCRBlock(text="发送", x=0.86, y=0.53, w=0.08, h=0.02),
                OCRBlock(text="发送", x=0.83, y=0.87, w=0.08, h=0.02),
            ]
            if sim.typed_value:
                blocks.append(OCRBlock(text=sim.typed_value[:10], x=0.06, y=0.45, w=0.60, h=0.02))
            else:
                blocks.append(OCRBlock(text="回复 @Mashimaro", x=0.06, y=0.45, w=0.30, h=0.02))
            return ScreenPerception(scene="XHS_NOTE_DETAIL", blocks=blocks, full_text=" | ".join(b.text for b in blocks))

        if sim.in_detail:
            blocks = [
                OCRBlock(text="<", x=0.05, y=0.07, w=0.05, h=0.03),
                OCRBlock(text="评论 3", x=0.04, y=0.12, w=0.10, h=0.02),
                OCRBlock(text="让大家听到你的声音", x=0.19, y=0.17, w=0.30, h=0.02),
            ]
            return ScreenPerception(scene="XHS_NOTE_DETAIL", blocks=blocks, full_text=" | ".join(b.text for b in blocks))

        # Received Comments notifications screen
        if sim.mode == "ok_after_scroll" and not sim.scrolled:
            # First screen ONLY has quoted follow-up "买 您是想看酒红开衫..." — must NOT collide with "酒红开衫"
            blocks = [
                OCRBlock(text="收到的评论和@", x=0.35, y=0.06, w=0.30, h=0.02),
                OCRBlock(text="Mashimaro&", x=0.15, y=0.12, w=0.22, h=0.02),
                OCRBlock(text="回复了你的评论 5分钟前", x=0.15, y=0.15, w=0.32, h=0.02),
                OCRBlock(text="买 您是想看酒红开衫怎么搭，还是想找同款…", x=0.15, y=0.18, w=0.60, h=0.02),
                OCRBlock(text="① 回复", x=0.19, y=0.24, w=0.09, h=0.02),
            ]
        else:
            y_off = 0.24 if sim.mode == "ok_after_scroll" else 0.0
            blocks = [
                OCRBlock(text="收到的评论和@", x=0.35, y=0.06, w=0.30, h=0.02),
                OCRBlock(text="Mashimaro&", x=0.15, y=0.12 + y_off, w=0.22, h=0.02),
                OCRBlock(text="评论了你的笔记 1小时前", x=0.15, y=0.15 + y_off, w=0.32, h=0.02),
                OCRBlock(text="酒红开衫", x=0.15, y=0.18 + y_off, w=0.18, h=0.02),
                OCRBlock(text="① 回复", x=0.19, y=0.24 + y_off, w=0.09, h=0.02),
            ]
        return ScreenPerception(
            scene="XHS_COMMENT_NOTIFICATIONS", blocks=blocks, full_text=" | ".join(b.text for b in blocks)
        )

    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid,
        connection_type="usb",
        wda_port=8199,
        mjpeg_port=9199,
        wda_ready=True,
        developer_mode=True,
        driver=sim,  # type: ignore[arg-type]
    )
    app = create_app()
    transport = ASGITransport(app=app)
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod, "analyze_screen", fake_analyze)
        mp.setattr(worker_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))
        try:
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Verify naive SQLite UTC timestamps are serialized with explicit +00:00 timezone offset
                res_list = await client.get("/api/interactions/notes")
                assert res_list.status_code == 200
                item0 = res_list.json()[0]["items"][0]
                assert item0["created_at"].endswith("+00:00")

                # 2. Fail-loud when keyboard / input bar fails to open (must NOT return 200 or mark sent)
                reply_body = "你是想看酒红开衫怎么搭，还是想找同款呀？🍷"
                res_fail1 = await client.post(
                    f"/api/interactions/{rec_id}/reply",
                    json={"reply_text": reply_body, "execute_on_phone": True},
                )
                assert res_fail1.status_code == 400
                res_notes1 = await client.get("/api/interactions/notes")
                it1 = res_notes1.json()[0]["items"][0]
                assert it1["status"] == "failed"
                assert "未能打开评论输入框" in it1["fail_reason"]
                assert it1["reply_text"] == reply_body

                # 3. Fail-loud when input box stays empty after input_text (never blind-tap and claim sent)
                sim.mode = "drop_input"
                res_fail2 = await client.post(
                    f"/api/interactions/{rec_id}/reply",
                    json={"reply_text": reply_body, "execute_on_phone": True},
                )
                assert res_fail2.status_code == 400
                res_notes2 = await client.get("/api/interactions/notes")
                it2 = res_notes2.json()[0]["items"][0]
                assert it2["status"] == "failed"
                assert "未接收到回复文本" in it2["fail_reason"]

                # 4. Scroll past quoted "买 ..." card, match OCR-drifted "Mashimaro&" / "酒红开衫", verify & send!
                sim.mode = "ok_after_scroll"
                sim.reply_drawer = False
                sim.taps.clear()
                res_ok = await client.post(
                    f"/api/interactions/{rec_id}/reply",
                    json={"reply_text": reply_body, "execute_on_phone": True},
                )
                assert res_ok.status_code == 200
                assert sim.scrolled is True
                # Confirmed it tapped XHS's non-keyboard send pill (y ~ 0.542), NEVER keyboard return (y ~ 0.887)
                assert any(0.88 <= tx <= 0.93 and 0.52 <= ty <= 0.56 for tx, ty in sim.taps)
                assert not any(ty > 0.80 for _, ty in sim.taps)
                assert sim.in_detail is False  # stepped back cleanly to notifications screen

                res_notes3 = await client.get("/api/interactions/notes")
                it3 = res_notes3.json()[0]["items"][0]
                assert it3["status"] == "sent"
                assert it3["fail_reason"] == ""
                assert it3["replied_at"].endswith("+00:00")
        finally:
            device_manager.runtimes.pop(udid, None)
            worker_registry.workers.pop(udid, None)


@pytest.mark.asyncio
async def test_per_card_cover_attribution_xml_parsing_and_canonical_dedup(
    isolated_db, monkeypatch, tmp_path
) -> None:
    import io
    import json
    from PIL import Image, ImageDraw
    import backend.automation.worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception, parse_comment_notifications
    from backend.automation.reply_engine import (
        compute_comment_hash,
        compute_note_fingerprint,
        decide_reply,
        records_refer_same_comment,
    )
    from backend.core.device_manager import ManagedRuntime
    from backend.main import worker_registry
    from backend.models.orm import Device, PublishTask, RepliedRecord

    # 1. Pure canonical dedup & false-positive safety invariants
    assert records_refer_same_comment("Mashimaro &", "酒红开衫", "Mashimaro🐰", "酒红开衫") is True
    assert records_refer_same_comment("Mashimaro d", "酒红开衫", "Mashimaro🐰", "酒红开衫") is True
    assert (
        records_refer_same_comment(
            "Mashimaro&", "买 您是想看酒红开衫怎么搭，还是想找同款…", "Mashimaro🐰", "买"
        )
        is True
    )
    assert (
        records_refer_same_comment(
            "IviaSIlllalo",
            "买 您是想看酒红开衫怎么搭，还是想找同款⋯",
            "Mashimaro&",
            "买 您是想看酒红开衫怎么搭，还是想找同款…",
        )
        is True
    )
    assert (
        records_refer_same_comment(
            "脑力训练营", "@点点 ai这套衣服有购买链接吗", "脑力训练营", "@点点 这套衣服有购买链接吗"
        )
        is True
    )
    # Two different fans writing a short identical comment must NOT be collapsed into one
    assert records_refer_same_comment("Alice", "酒红开衫", "Bob", "酒红开衫") is False

    # 2. Build visually distinct cover images (blue draft, pink coat, manual burgundy, unknown green/yellow)
    def make_patterned_cover(bg: tuple[int, int, int], accent: tuple[int, int, int], flip: bool = False) -> Image.Image:
        im = Image.new("RGB", (200, 268), bg)
        draw = ImageDraw.Draw(im)
        if not flip:
            draw.rectangle((15, 20, 95, 230), fill=accent)
            draw.ellipse((115, 45, 185, 145), fill=(255, 255, 255))
        else:
            draw.ellipse((20, 30, 100, 130), fill=accent)
            draw.rectangle((110, 40, 190, 240), fill=(30, 30, 45))
        return im

    draft_cover_path = tmp_path / "draft_vest.jpg"
    pink_cover_path = tmp_path / "pink_coat.jpg"
    make_patterned_cover((40, 75, 130), (220, 225, 240), flip=False).save(draft_cover_path)
    pink_img = make_patterned_cover((235, 185, 195), (160, 70, 95), flip=True)
    pink_img.save(pink_cover_path)
    burgundy_img = make_patterned_cover((230, 215, 200), (130, 25, 45), flip=False)
    unknown_img = make_patterned_cover((35, 140, 75), (245, 215, 40), flip=True)

    # Profile screenshot containing only the manual published burgundy note (NOT in PublishTask)
    prof_shot_img = Image.new("RGB", (414, 896), (18, 18, 22))
    prof_shot_img.paste(burgundy_img.resize((201, 267)), (209, 233))
    prof_buf = io.BytesIO()
    prof_shot_img.save(prof_buf, format="JPEG")
    prof_xml = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeCell label="笔记" visible="true" x="209" y="233" width="201" height="367">'
        '<XCUIElementTypeImage visible="true" x="209" y="233" width="201" height="267"/>'
        '<XCUIElementTypeStaticText value="冬日约会穿什么？从咖啡馆到散步的4套" visible="true" x="219" y="509" width="181" height="41"/>'
        '<XCUIElementTypeStaticText value="4小时前" visible="true" x="248" y="573" width="109" height="15"/>'
        '</XCUIElementTypeCell>'
        '</XCUIElementTypeApplication>'
    )

    # Notification screenshot containing 3 distinct cards:
    # Card 1 -> burgundy thumb (manual note); Card 2 -> pink coat thumb; Card 3 -> unknown thumb
    noti_img = Image.new("RGB", (414, 896), (20, 20, 24))
    sq_burg = burgundy_img.crop((0, 34, 200, 234)).resize((40, 41))
    sq_pink = pink_img.crop((0, 34, 200, 234)).resize((40, 41))
    sq_unk = unknown_img.crop((0, 34, 200, 234)).resize((40, 41))
    noti_img.paste(sq_burg, (359, 108))
    noti_img.paste(sq_pink, (359, 283))
    noti_img.paste(sq_unk, (359, 433))
    noti_buf = io.BytesIO()
    noti_img.save(noti_buf, format="JPEG")
    noti_bytes = noti_buf.getvalue()

    noti_xml = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeStaticText value="收到的评论和@" visible="true" x="151" y="56" width="112" height="20"/>'
        '<XCUIElementTypeCell visible="true" x="0" y="88" width="414" height="176">'
        '<XCUIElementTypeStaticText value="Mashimaro🐰" visible="true" x="65" y="109" width="93" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="132" width="84" height="18"/>'
        '<XCUIElementTypeTextView value="酒红开衫" visible="true" x="65" y="157" width="279" height="17"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="220" width="25" height="16"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="108" width="40" height="41"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="263" width="414" height="151">'
        '<XCUIElementTypeStaticText value="脑力训练营" visible="true" x="65" y="285" width="70" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="307" width="84" height="18"/>'
        '<XCUIElementTypeTextView value="@点点\ufffc\ufffc 这套衣服有购买链接吗" visible="true" x="65" y="332" width="279" height="18"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="370" width="25" height="15"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="283" width="40" height="41"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="413" width="414" height="151">'
        '<XCUIElementTypeStaticText value="路人小美" visible="true" x="65" y="435" width="70" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="457" width="84" height="18"/>'
        '<XCUIElementTypeTextView value="颜色真好看" visible="true" x="65" y="482" width="200" height="18"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="520" width="25" height="15"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="433" width="40" height="41"/>'
        '</XCUIElementTypeCell>'
        '</XCUIElementTypeApplication>'
    )

    xml_cards = parse_comment_notifications([], source_xml=noti_xml)
    assert [c.user_name for c in xml_cards] == ["Mashimaro🐰", "脑力训练营", "路人小美"]
    assert xml_cards[1].comment_text == "@点点 这套衣服有购买链接吗"
    assert xml_cards[0].thumb_box is not None

    udid = "FAKE-PER-CARD-01"
    async with isolated_db() as db:
        db.add(Device(udid=udid, name="Test", alias="封面归因机", group_name="all", connection_type="usb"))
        # Latest task is a DRAFT (must NOT steal comments from live published notes!)
        db.add(
            PublishTask(
                device_udid=udid,
                title="粉色大衣怎么搭",
                mode="draft",
                status="completed",
                media_paths_json=json.dumps([str(pink_cover_path)]),
            )
        )
        db.add(
            PublishTask(
                device_udid=udid,
                title="一件烟蓝针织马甲",
                mode="draft",
                status="completed",
                media_paths_json=json.dumps([str(draft_cover_path)]),
            )
        )
        # Pre-existing already-replied records with legacy OCR drift
        db.add(
            RepliedRecord(
                device_udid=udid,
                channel="comment",
                note_fingerprint=compute_note_fingerprint("冬日约会穿什么？从咖啡馆到散步的4套"),
                note_title="冬日约会穿什么？从咖啡馆到散步的4套",
                user_name="Mashimaro &",
                comment_hash=compute_comment_hash("Mashimaro &", "酒红开衫"),
                comment_text="酒红开衫",
                reply_text="已回复过",
                status="sent",
            )
        )
        db.add(
            RepliedRecord(
                device_udid=udid,
                channel="comment",
                note_fingerprint=compute_note_fingerprint("粉色大衣怎么搭"),
                note_title="粉色大衣怎么搭",
                user_name="脑力训练营",
                comment_hash=compute_comment_hash("脑力训练营", "@点点 ai这套衣服有购买链接吗"),
                comment_text="@点点 ai这套衣服有购买链接吗",
                reply_text="已回复过",
                status="sent",
            )
        )
        await db.commit()

    class _CoverSyncDriver:
        def __init__(self) -> None:
            self.on_profile = False

        async def screenshot_bytes(self) -> bytes:
            return prof_buf.getvalue() if self.on_profile else noti_bytes

        async def source_xml(self) -> str:
            return prof_xml if self.on_profile else noti_xml

        async def tap_norm(self, x: float, y: float) -> None:
            if not self.on_profile and x > 0.85 and y > 0.85:
                self.on_profile = True
            elif self.on_profile and 0.60 <= x <= 0.80 and y > 0.85:
                self.on_profile = False

        async def swipe_norm(self, *args, **kwargs) -> None:
            return

        async def launch_app(self, bundle_id: str) -> None:
            return

    drv = _CoverSyncDriver()
    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid,
        connection_type="usb",
        wda_port=8197,
        mjpeg_port=9197,
        wda_ready=True,
        developer_mode=True,
        driver=drv,  # type: ignore[arg-type]
    )
    orig_cover_dir = worker_mod.NOTE_COVER_DIR
    worker_mod.NOTE_COVER_DIR = tmp_path / "note_covers"
    orig_sleep = asyncio.sleep

    async def fake_analyze(image_bytes: bytes, source_xml: str = "") -> ScreenPerception:
        if "冬日约会穿什么" in source_xml:
            return ScreenPerception(
                scene="XHS_PROFILE",
                blocks=[
                    OCRBlock(text="消息", x=0.65, y=0.92, w=0.08, h=0.04),
                    OCRBlock(text="我", x=0.86, y=0.92, w=0.08, h=0.04),
                ],
                full_text="笔记 | 日常 | 收藏",
            )
        return ScreenPerception(
            scene="XHS_COMMENT_NOTIFICATIONS",
            blocks=[
                OCRBlock(text="收到的评论和@", x=0.35, y=0.06, w=0.30, h=0.02),
                OCRBlock(text="消息", x=0.65, y=0.92, w=0.08, h=0.04),
                OCRBlock(text="我", x=0.86, y=0.92, w=0.08, h=0.04),
            ],
            full_text="收到的评论和@",
        )

    w = worker_registry.get_or_create(udid)
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod, "analyze_screen", fake_analyze)
        mp.setattr(worker_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))
        try:
            w.harvest_profile_covers(prof_buf.getvalue(), prof_xml)
            res = await w.sync_visible_comments(auto_navigate=False)
            # Only the truly new card (路人小美) is inserted; Mashimaro & 脑力训练营 dedup without error
            assert res["new_count"] == 1

            async with isolated_db() as db:
                all_rows = (
                    await db.execute(select(RepliedRecord).where(RepliedRecord.device_udid == udid))
                ).scalars().all()
                titles = {r.user_name: r.note_title for r in all_rows}
                assert len(all_rows) == 3
                # Draft task '一件烟蓝针织马甲' received ZERO comments!
                assert all("烟蓝" not in r.note_title for r in all_rows)
                assert titles["路人小美"].startswith("未归类笔记 (")

                # decide_reply dedups across OCR drift for both existing records
                dev = await db.get(Device, udid)
                d1 = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="冬日约会穿什么？从咖啡馆到散步的4套",
                    user_name="Mashimaro🐰",
                    comment_text="酒红开衫",
                    check_dedup=True,
                )
                d2 = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="粉色大衣怎么搭",
                    user_name="脑力训练营",
                    comment_text="@点点 这套衣服有购买链接吗",
                    check_dedup=True,
                )
                assert d1.action == "skip" and d1.match_source == "dedup"
                assert d2.action == "skip" and d2.match_source == "dedup"
        finally:
            worker_mod.NOTE_COVER_DIR = orig_cover_dir
            device_manager.runtimes.pop(udid, None)
            worker_registry.workers.pop(udid, None)



@pytest.mark.asyncio
async def test_reply_checks_current_screen_and_target_recipient(isolated_db, monkeypatch) -> None:
    import backend.automation.worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception, find_note_comment_reply_xy
    from backend.core.device_manager import ManagedRuntime
    from backend.main import worker_registry
    from backend.models.orm import Device, RepliedRecord

    # 1. Inline '回复' extraction matches real XHS comment drawer layout ('1小时前 辽宁 回复')
    detail_blocks = [
        OCRBlock(text="评论 3", x=0.035, y=0.125, w=0.097, h=0.016),
        OCRBlock(text="让大家听到你的声音", x=0.192, y=0.174, w=0.305, h=0.019),
        OCRBlock(text="Mashimaro", x=0.154, y=0.231, w=0.173, h=0.016),
        OCRBlock(text="酒红开衫", x=0.151, y=0.254, w=0.139, h=0.018),
        OCRBlock(text="1小时前 辽宁 回复", x=0.151, y=0.282, w=0.270, h=0.015),
    ]
    inline_xy = find_note_comment_reply_xy(detail_blocks, "Mashimaro &", "酒红开衫")
    assert inline_xy is not None
    assert 0.36 <= inline_xy[0] <= 0.42 and abs(inline_xy[1] - 0.2895) < 0.01

    udid = "FAKE-CUR-SCREEN-01"
    async with isolated_db() as db:
        db.add(Device(udid=udid, name="Test iPhone", alias="当前界面校验机", group_name="all", connection_type="usb"))
        rec = RepliedRecord(
            device_udid=udid,
            channel="comment",
            note_fingerprint="note-fp-cur",
            note_title="一件烟蓝针织马甲",
            user_name="Mashimaro &",
            comment_hash="hash-cur-01",
            comment_text="酒红开衫",
            intent_type="PENDING",
            reply_text="",
            match_source="sync",
            status="pending",
        )
        db.add(rec)
        await db.commit()
        await db.refresh(rec)

    class _CurrentScreenDriver:
        def __init__(self) -> None:
            self.scene_state = "note_detail_comment"  # note_detail_comment | open_self | open_other
            self.reply_drawer = False
            self.typed_value = ""
            self.other_draft = ""
            self.back_tapped = False
            self.taps: list[tuple[float, float]] = []

        async def screenshot_bytes(self) -> bytes:
            return b"fake-jpeg"

        async def source_xml(self) -> str:
            if self.reply_drawer or self.scene_state in ("open_self", "open_other"):
                ph = "回复 @路人甲" if self.scene_state == "open_other" else "回复 @Mashimaro🐰"
                val = self.other_draft if self.scene_state == "open_other" else self.typed_value
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    f'<XCUIElementTypeTextView type="XCUIElementTypeTextView" value="{val}" enabled="true" visible="true" x="24" y="411" width="366" height="40">'
                    f'<XCUIElementTypeStaticText value="{ph}" enabled="true" visible="true" x="29" y="411" width="356" height="17"/>'
                    '</XCUIElementTypeTextView>'
                    '<XCUIElementTypeButton name="发送" label="发送" enabled="true" visible="true" x="344" y="470" width="58" height="32"/>'
                    '<XCUIElementTypeKeyboard enabled="true" visible="true" x="0" y="595" width="414" height="243"/>'
                    '</XCUIElementTypeApplication>'
                )
            return (
                '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                '<XCUIElementTypeButton name="返回" label="返回" enabled="true" visible="true" x="16" y="59" width="26" height="26"/>'
                '</XCUIElementTypeApplication>'
            )

        async def tap_norm(self, x: float, y: float) -> None:
            self.taps.append((x, y))
            if x < 0.15 and y < 0.14:
                self.back_tapped = True
                return
            if self.scene_state == "note_detail_comment" and not self.reply_drawer and 0.35 <= x <= 0.43 and 0.27 <= y <= 0.31:
                self.reply_drawer = True
                return
            if (self.reply_drawer or self.scene_state == "open_self") and 0.85 <= x <= 0.96 and 0.50 <= y <= 0.58:
                self.reply_drawer = False
                self.scene_state = "sent_done"

        async def swipe_norm(self, *args, **kwargs) -> None:
            return

        async def input_text(self, text: str, submit: bool = False) -> None:
            self.typed_value = text

        async def launch_app(self, bundle_id: str) -> None:
            return

    sim = _CurrentScreenDriver()
    orig_sleep = asyncio.sleep

    async def fake_analyze(image_bytes: bytes, source_xml: str = "") -> ScreenPerception:
        if sim.scene_state == "open_other":
            blocks = [
                OCRBlock(text="回复 @路人甲", x=0.06, y=0.45, w=0.30, h=0.02),
                OCRBlock(text="发送", x=0.86, y=0.53, w=0.08, h=0.02),
            ]
            return ScreenPerception(scene="XHS_NOTE_DETAIL", blocks=blocks, full_text=" | ".join(b.text for b in blocks))
        if sim.reply_drawer or sim.scene_state == "open_self":
            blocks = [
                OCRBlock(text="发送", x=0.86, y=0.53, w=0.08, h=0.02),
                OCRBlock(text=sim.typed_value[:10] if sim.typed_value else "回复 @Mashimaro", x=0.06, y=0.45, w=0.45, h=0.02),
            ]
            return ScreenPerception(scene="XHS_NOTE_DETAIL", blocks=blocks, full_text=" | ".join(b.text for b in blocks))
        return ScreenPerception(
            scene="XHS_NOTE_DETAIL", blocks=detail_blocks, full_text=" | ".join(b.text for b in detail_blocks)
        )

    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid,
        connection_type="usb",
        wda_port=8198,
        mjpeg_port=9198,
        wda_ready=True,
        developer_mode=True,
        driver=sim,  # type: ignore[arg-type]
    )
    w = worker_registry.get_or_create(udid)
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod, "analyze_screen", fake_analyze)
        mp.setattr(worker_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))
        try:
            # A. Refuse when open reply box is targeting a different user with draft text
            sim.scene_state = "open_other"
            sim.other_draft = "别人未发完的草稿"
            ok_wrong, msg_wrong = await w.send_manual_reply_on_phone(rec, "测试回复内容")
            assert ok_wrong is False
            assert "路人甲" in msg_wrong
            ok_submit_wrong, msg_submit_wrong, _ = await w._submit_reply_text(
                sim, "测试回复内容", expected_user=rec.user_name
            )
            assert ok_submit_wrong is False
            assert "不一致" in msg_submit_wrong

            # B. Already open for Mashimaro -> sends directly without navigating away
            sim.scene_state = "open_self"
            sim.typed_value = ""
            ok_open, msg_open = await w.send_manual_reply_on_phone(rec, "你是想看酒红开衫怎么搭吗？")
            assert ok_open is True
            assert "当前回复框" in msg_open
            assert sim.back_tapped is False

            # C. Already on XHS_NOTE_DETAIL comment sheet showing Mashimaro's comment -> taps inline '回复' & sends directly
            sim.scene_state = "note_detail_comment"
            sim.reply_drawer = False
            sim.typed_value = ""
            sim.back_tapped = False
            ok_cur, msg_cur = await w.send_manual_reply_on_phone(rec, "直接在当前评论页回复你呀~")
            assert ok_cur is True
            assert "当前笔记评论区" in msg_cur
            assert sim.back_tapped is False
        finally:
            device_manager.runtimes.pop(udid, None)
            worker_registry.workers.pop(udid, None)


@pytest.mark.asyncio
async def test_per_card_cover_attribution_xml_parsing_and_canonical_dedup(
    isolated_db, monkeypatch, tmp_path
) -> None:
    import io
    import json
    from PIL import Image, ImageDraw
    import backend.automation.worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception, parse_comment_notifications
    from backend.automation.reply_engine import (
        compute_comment_hash,
        compute_note_fingerprint,
        decide_reply,
        records_refer_same_comment,
    )
    from backend.core.device_manager import ManagedRuntime
    from backend.main import worker_registry
    from backend.models.orm import Device, PublishTask, RepliedRecord

    # 1. Pure canonical dedup & false-positive safety invariants
    assert records_refer_same_comment("Mashimaro &", "酒红开衫", "Mashimaro🐰", "酒红开衫") is True
    assert records_refer_same_comment("Mashimaro d", "酒红开衫", "Mashimaro🐰", "酒红开衫") is True
    assert (
        records_refer_same_comment(
            "Mashimaro&", "买 您是想看酒红开衫怎么搭，还是想找同款…", "Mashimaro🐰", "买"
        )
        is True
    )
    assert (
        records_refer_same_comment(
            "IviaSIlllalo",
            "买 您是想看酒红开衫怎么搭，还是想找同款⋯",
            "Mashimaro&",
            "买 您是想看酒红开衫怎么搭，还是想找同款…",
        )
        is True
    )
    assert (
        records_refer_same_comment(
            "脑力训练营", "@点点 ai这套衣服有购买链接吗", "脑力训练营", "@点点 这套衣服有购买链接吗"
        )
        is True
    )
    # Two different fans writing a short identical comment must NOT be collapsed into one
    assert records_refer_same_comment("Alice", "酒红开衫", "Bob", "酒红开衫") is False

    # 2. Build visually distinct cover images (blue draft, pink coat, manual burgundy, unknown green/yellow)
    def make_patterned_cover(bg: tuple[int, int, int], accent: tuple[int, int, int], flip: bool = False) -> Image.Image:
        im = Image.new("RGB", (200, 268), bg)
        draw = ImageDraw.Draw(im)
        if not flip:
            draw.rectangle((15, 20, 95, 230), fill=accent)
            draw.ellipse((115, 45, 185, 145), fill=(255, 255, 255))
        else:
            draw.ellipse((20, 30, 100, 130), fill=accent)
            draw.rectangle((110, 40, 190, 240), fill=(30, 30, 45))
        return im

    draft_cover_path = tmp_path / "draft_vest.jpg"
    pink_cover_path = tmp_path / "pink_coat.jpg"
    make_patterned_cover((40, 75, 130), (220, 225, 240), flip=False).save(draft_cover_path)
    pink_img = make_patterned_cover((235, 185, 195), (160, 70, 95), flip=True)
    pink_img.save(pink_cover_path)
    burgundy_img = make_patterned_cover((230, 215, 200), (130, 25, 45), flip=False)
    unknown_img = make_patterned_cover((35, 140, 75), (245, 215, 40), flip=True)

    # Profile screenshot containing only the manual published burgundy note (NOT in PublishTask)
    prof_shot_img = Image.new("RGB", (414, 896), (18, 18, 22))
    prof_shot_img.paste(burgundy_img.resize((201, 267)), (209, 233))
    prof_buf = io.BytesIO()
    prof_shot_img.save(prof_buf, format="JPEG")
    prof_xml = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeCell label="笔记" visible="true" x="209" y="233" width="201" height="367">'
        '<XCUIElementTypeImage visible="true" x="209" y="233" width="201" height="267"/>'
        '<XCUIElementTypeStaticText value="冬日约会穿什么？从咖啡馆到散步的4套" visible="true" x="219" y="509" width="181" height="41"/>'
        '<XCUIElementTypeStaticText value="4小时前" visible="true" x="248" y="573" width="109" height="15"/>'
        '</XCUIElementTypeCell>'
        '</XCUIElementTypeApplication>'
    )

    # Notification screenshot containing 3 distinct cards:
    # Card 1 -> burgundy thumb (manual note); Card 2 -> pink coat thumb; Card 3 -> unknown thumb
    noti_img = Image.new("RGB", (414, 896), (20, 20, 24))
    sq_burg = burgundy_img.crop((0, 34, 200, 234)).resize((40, 41))
    sq_pink = pink_img.crop((0, 34, 200, 234)).resize((40, 41))
    sq_unk = unknown_img.crop((0, 34, 200, 234)).resize((40, 41))
    noti_img.paste(sq_burg, (359, 108))
    noti_img.paste(sq_pink, (359, 283))
    noti_img.paste(sq_unk, (359, 433))
    noti_buf = io.BytesIO()
    noti_img.save(noti_buf, format="JPEG")
    noti_bytes = noti_buf.getvalue()

    noti_xml = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeStaticText value="收到的评论和@" visible="true" x="151" y="56" width="112" height="20"/>'
        '<XCUIElementTypeCell visible="true" x="0" y="88" width="414" height="176">'
        '<XCUIElementTypeStaticText value="Mashimaro🐰" visible="true" x="65" y="109" width="93" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="132" width="84" height="18"/>'
        '<XCUIElementTypeTextView value="酒红开衫" visible="true" x="65" y="157" width="279" height="17"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="220" width="25" height="16"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="108" width="40" height="41"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="263" width="414" height="151">'
        '<XCUIElementTypeStaticText value="脑力训练营" visible="true" x="65" y="285" width="70" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="307" width="84" height="18"/>'
        '<XCUIElementTypeTextView value="@点点\ufffc\ufffc 这套衣服有购买链接吗" visible="true" x="65" y="332" width="279" height="18"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="370" width="25" height="15"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="283" width="40" height="41"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="413" width="414" height="151">'
        '<XCUIElementTypeStaticText value="路人小美" visible="true" x="65" y="435" width="70" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="457" width="84" height="18"/>'
        '<XCUIElementTypeTextView value="颜色真好看" visible="true" x="65" y="482" width="200" height="18"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="520" width="25" height="15"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="433" width="40" height="41"/>'
        '</XCUIElementTypeCell>'
        '</XCUIElementTypeApplication>'
    )

    xml_cards = parse_comment_notifications([], source_xml=noti_xml)
    assert [c.user_name for c in xml_cards] == ["Mashimaro🐰", "脑力训练营", "路人小美"]
    assert xml_cards[1].comment_text == "@点点 这套衣服有购买链接吗"
    assert xml_cards[0].thumb_box is not None

    udid = "FAKE-PER-CARD-01"
    async with isolated_db() as db:
        db.add(Device(udid=udid, name="Test", alias="封面归因机", group_name="all", connection_type="usb"))
        # Latest task is a DRAFT (must NOT steal comments from live published notes!)
        db.add(
            PublishTask(
                device_udid=udid,
                title="粉色大衣怎么搭",
                mode="draft",
                status="completed",
                media_paths_json=json.dumps([str(pink_cover_path)]),
            )
        )
        db.add(
            PublishTask(
                device_udid=udid,
                title="一件烟蓝针织马甲",
                mode="draft",
                status="completed",
                media_paths_json=json.dumps([str(draft_cover_path)]),
            )
        )
        # Pre-existing already-replied records with legacy OCR drift
        db.add(
            RepliedRecord(
                device_udid=udid,
                channel="comment",
                note_fingerprint=compute_note_fingerprint("冬日约会穿什么？从咖啡馆到散步的4套"),
                note_title="冬日约会穿什么？从咖啡馆到散步的4套",
                user_name="Mashimaro &",
                comment_hash=compute_comment_hash("Mashimaro &", "酒红开衫"),
                comment_text="酒红开衫",
                reply_text="已回复过",
                status="sent",
            )
        )
        db.add(
            RepliedRecord(
                device_udid=udid,
                channel="comment",
                note_fingerprint=compute_note_fingerprint("粉色大衣怎么搭"),
                note_title="粉色大衣怎么搭",
                user_name="脑力训练营",
                comment_hash=compute_comment_hash("脑力训练营", "@点点 ai这套衣服有购买链接吗"),
                comment_text="@点点 ai这套衣服有购买链接吗",
                reply_text="已回复过",
                status="sent",
            )
        )
        await db.commit()

    class _CoverSyncDriver:
        def __init__(self) -> None:
            self.on_profile = False

        async def screenshot_bytes(self) -> bytes:
            return prof_buf.getvalue() if self.on_profile else noti_bytes

        async def source_xml(self) -> str:
            return prof_xml if self.on_profile else noti_xml

        async def tap_norm(self, x: float, y: float) -> None:
            if not self.on_profile and x > 0.85 and y > 0.85:
                self.on_profile = True
            elif self.on_profile and 0.60 <= x <= 0.80 and y > 0.85:
                self.on_profile = False

        async def swipe_norm(self, *args, **kwargs) -> None:
            return

        async def launch_app(self, bundle_id: str) -> None:
            return

    drv = _CoverSyncDriver()
    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid,
        connection_type="usb",
        wda_port=8197,
        mjpeg_port=9197,
        wda_ready=True,
        developer_mode=True,
        driver=drv,  # type: ignore[arg-type]
    )
    orig_cover_dir = worker_mod.NOTE_COVER_DIR
    worker_mod.NOTE_COVER_DIR = tmp_path / "note_covers"
    orig_sleep = asyncio.sleep

    async def fake_analyze(image_bytes: bytes, source_xml: str = "") -> ScreenPerception:
        if "冬日约会穿什么" in source_xml:
            return ScreenPerception(
                scene="XHS_PROFILE",
                blocks=[
                    OCRBlock(text="消息", x=0.65, y=0.92, w=0.08, h=0.04),
                    OCRBlock(text="我", x=0.86, y=0.92, w=0.08, h=0.04),
                ],
                full_text="笔记 | 日常 | 收藏",
            )
        return ScreenPerception(
            scene="XHS_COMMENT_NOTIFICATIONS",
            blocks=[
                OCRBlock(text="收到的评论和@", x=0.35, y=0.06, w=0.30, h=0.02),
                OCRBlock(text="消息", x=0.65, y=0.92, w=0.08, h=0.04),
                OCRBlock(text="我", x=0.86, y=0.92, w=0.08, h=0.04),
            ],
            full_text="收到的评论和@",
        )

    w = worker_registry.get_or_create(udid)
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod, "analyze_screen", fake_analyze)
        mp.setattr(worker_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))
        try:
            w.harvest_profile_covers(prof_buf.getvalue(), prof_xml)
            res = await w.sync_visible_comments(auto_navigate=False)
            # Only the truly new card (路人小美) is inserted; Mashimaro & 脑力训练营 dedup without error
            assert res["new_count"] == 1

            async with isolated_db() as db:
                all_rows = (
                    await db.execute(select(RepliedRecord).where(RepliedRecord.device_udid == udid))
                ).scalars().all()
                titles = {r.user_name: r.note_title for r in all_rows}
                assert len(all_rows) == 3
                # Draft task '一件烟蓝针织马甲' received ZERO comments!
                assert all("烟蓝" not in r.note_title for r in all_rows)
                assert titles["路人小美"].startswith("未归类笔记 (")

                # decide_reply dedups across OCR drift for both existing records
                dev = await db.get(Device, udid)
                d1 = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="冬日约会穿什么？从咖啡馆到散步的4套",
                    user_name="Mashimaro🐰",
                    comment_text="酒红开衫",
                    check_dedup=True,
                )
                d2 = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="粉色大衣怎么搭",
                    user_name="脑力训练营",
                    comment_text="@点点 这套衣服有购买链接吗",
                    check_dedup=True,
                )
                assert d1.action == "skip" and d1.match_source == "dedup"
                assert d2.action == "skip" and d2.match_source == "dedup"
        finally:
            worker_mod.NOTE_COVER_DIR = orig_cover_dir
            device_manager.runtimes.pop(udid, None)
            worker_registry.workers.pop(udid, None)


@pytest.mark.asyncio
async def test_per_card_cover_attribution_xml_parsing_and_canonical_dedup(
    isolated_db, monkeypatch, tmp_path
) -> None:
    import io
    import json
    from PIL import Image, ImageDraw
    import backend.automation.worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception, parse_comment_notifications
    from backend.automation.reply_engine import (
        compute_comment_hash,
        compute_note_fingerprint,
        decide_reply,
        records_refer_same_comment,
    )
    from backend.core.device_manager import ManagedRuntime
    from backend.main import worker_registry
    from backend.models.orm import Device, PublishTask, RepliedRecord

    # 1. Pure canonical dedup & false-positive safety invariants
    assert records_refer_same_comment("Mashimaro &", "酒红开衫", "Mashimaro🐰", "酒红开衫") is True
    assert records_refer_same_comment("Mashimaro d", "酒红开衫", "Mashimaro🐰", "酒红开衫") is True
    assert (
        records_refer_same_comment(
            "Mashimaro&", "买 您是想看酒红开衫怎么搭，还是想找同款…", "Mashimaro🐰", "买"
        )
        is True
    )
    assert (
        records_refer_same_comment(
            "IviaSIlllalo",
            "买 您是想看酒红开衫怎么搭，还是想找同款⋯",
            "Mashimaro&",
            "买 您是想看酒红开衫怎么搭，还是想找同款…",
        )
        is True
    )
    assert (
        records_refer_same_comment(
            "脑力训练营", "@点点 ai这套衣服有购买链接吗", "脑力训练营", "@点点 这套衣服有购买链接吗"
        )
        is True
    )
    # Two different fans writing a short identical comment must NOT be collapsed into one
    assert records_refer_same_comment("Alice", "酒红开衫", "Bob", "酒红开衫") is False

    # 2. Build visually distinct cover images (blue draft, pink coat, manual burgundy, unknown green/yellow)
    def make_patterned_cover(bg: tuple[int, int, int], accent: tuple[int, int, int], flip: bool = False) -> Image.Image:
        im = Image.new("RGB", (200, 268), bg)
        draw = ImageDraw.Draw(im)
        if not flip:
            draw.rectangle((15, 20, 95, 230), fill=accent)
            draw.ellipse((115, 45, 185, 145), fill=(255, 255, 255))
        else:
            draw.ellipse((20, 30, 100, 130), fill=accent)
            draw.rectangle((110, 40, 190, 240), fill=(30, 30, 45))
        return im

    draft_cover_path = tmp_path / "draft_vest.jpg"
    pink_cover_path = tmp_path / "pink_coat.jpg"
    make_patterned_cover((40, 75, 130), (220, 225, 240), flip=False).save(draft_cover_path)
    pink_img = make_patterned_cover((235, 185, 195), (160, 70, 95), flip=True)
    pink_img.save(pink_cover_path)
    burgundy_img = make_patterned_cover((230, 215, 200), (130, 25, 45), flip=False)
    unknown_img = make_patterned_cover((35, 140, 75), (245, 215, 40), flip=True)

    # Profile screenshot containing only the manual published burgundy note (NOT in PublishTask)
    prof_shot_img = Image.new("RGB", (414, 896), (18, 18, 22))
    prof_shot_img.paste(burgundy_img.resize((201, 267)), (209, 233))
    prof_buf = io.BytesIO()
    prof_shot_img.save(prof_buf, format="JPEG")
    prof_xml = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeCell label="笔记" visible="true" x="209" y="233" width="201" height="367">'
        '<XCUIElementTypeImage visible="true" x="209" y="233" width="201" height="267"/>'
        '<XCUIElementTypeStaticText value="冬日约会穿什么？从咖啡馆到散步的4套" visible="true" x="219" y="509" width="181" height="41"/>'
        '<XCUIElementTypeStaticText value="4小时前" visible="true" x="248" y="573" width="109" height="15"/>'
        '</XCUIElementTypeCell>'
        '</XCUIElementTypeApplication>'
    )

    # Notification screenshot containing 3 distinct cards:
    # Card 1 -> burgundy thumb (manual note); Card 2 -> pink coat thumb; Card 3 -> unknown thumb
    noti_img = Image.new("RGB", (414, 896), (20, 20, 24))
    sq_burg = burgundy_img.crop((0, 34, 200, 234)).resize((40, 41))
    sq_pink = pink_img.crop((0, 34, 200, 234)).resize((40, 41))
    sq_unk = unknown_img.crop((0, 34, 200, 234)).resize((40, 41))
    noti_img.paste(sq_burg, (359, 108))
    noti_img.paste(sq_pink, (359, 283))
    noti_img.paste(sq_unk, (359, 433))
    noti_buf = io.BytesIO()
    noti_img.save(noti_buf, format="JPEG")
    noti_bytes = noti_buf.getvalue()

    noti_xml = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeStaticText value="收到的评论和@" visible="true" x="151" y="56" width="112" height="20"/>'
        '<XCUIElementTypeCell visible="true" x="0" y="88" width="414" height="176">'
        '<XCUIElementTypeStaticText value="Mashimaro🐰" visible="true" x="65" y="109" width="93" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="132" width="84" height="18"/>'
        '<XCUIElementTypeTextView value="酒红开衫" visible="true" x="65" y="157" width="279" height="17"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="220" width="25" height="16"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="108" width="40" height="41"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="263" width="414" height="151">'
        '<XCUIElementTypeStaticText value="脑力训练营" visible="true" x="65" y="285" width="70" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="307" width="84" height="18"/>'
        '<XCUIElementTypeTextView value="@点点\ufffc\ufffc 这套衣服有购买链接吗" visible="true" x="65" y="332" width="279" height="18"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="370" width="25" height="15"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="283" width="40" height="41"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="413" width="414" height="151">'
        '<XCUIElementTypeStaticText value="路人小美" visible="true" x="65" y="435" width="70" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="457" width="84" height="18"/>'
        '<XCUIElementTypeTextView value="颜色真好看" visible="true" x="65" y="482" width="200" height="18"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="520" width="25" height="15"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="433" width="40" height="41"/>'
        '</XCUIElementTypeCell>'
        '</XCUIElementTypeApplication>'
    )

    xml_cards = parse_comment_notifications([], source_xml=noti_xml)
    assert [c.user_name for c in xml_cards] == ["Mashimaro🐰", "脑力训练营", "路人小美"]
    assert xml_cards[1].comment_text == "@点点 这套衣服有购买链接吗"
    assert xml_cards[0].thumb_box is not None

    udid = "FAKE-PER-CARD-01"
    async with isolated_db() as db:
        db.add(Device(udid=udid, name="Test", alias="封面归因机", group_name="all", connection_type="usb"))
        # Latest task is a DRAFT (must NOT steal comments from live published notes!)
        db.add(
            PublishTask(
                device_udid=udid,
                title="粉色大衣怎么搭",
                mode="draft",
                status="completed",
                media_paths_json=json.dumps([str(pink_cover_path)]),
            )
        )
        db.add(
            PublishTask(
                device_udid=udid,
                title="一件烟蓝针织马甲",
                mode="draft",
                status="completed",
                media_paths_json=json.dumps([str(draft_cover_path)]),
            )
        )
        # Pre-existing already-replied records with legacy OCR drift
        db.add(
            RepliedRecord(
                device_udid=udid,
                channel="comment",
                note_fingerprint=compute_note_fingerprint("冬日约会穿什么？从咖啡馆到散步的4套"),
                note_title="冬日约会穿什么？从咖啡馆到散步的4套",
                user_name="Mashimaro &",
                comment_hash=compute_comment_hash("Mashimaro &", "酒红开衫"),
                comment_text="酒红开衫",
                reply_text="已回复过",
                status="sent",
            )
        )
        db.add(
            RepliedRecord(
                device_udid=udid,
                channel="comment",
                note_fingerprint=compute_note_fingerprint("粉色大衣怎么搭"),
                note_title="粉色大衣怎么搭",
                user_name="脑力训练营",
                comment_hash=compute_comment_hash("脑力训练营", "@点点 ai这套衣服有购买链接吗"),
                comment_text="@点点 ai这套衣服有购买链接吗",
                reply_text="已回复过",
                status="sent",
            )
        )
        await db.commit()

    class _CoverSyncDriver:
        def __init__(self) -> None:
            self.on_profile = False

        async def screenshot_bytes(self) -> bytes:
            return prof_buf.getvalue() if self.on_profile else noti_bytes

        async def source_xml(self) -> str:
            return prof_xml if self.on_profile else noti_xml

        async def tap_norm(self, x: float, y: float) -> None:
            if not self.on_profile and x > 0.85 and y > 0.85:
                self.on_profile = True
            elif self.on_profile and 0.60 <= x <= 0.80 and y > 0.85:
                self.on_profile = False

        async def swipe_norm(self, *args, **kwargs) -> None:
            return

        async def launch_app(self, bundle_id: str) -> None:
            return

    drv = _CoverSyncDriver()
    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid,
        connection_type="usb",
        wda_port=8197,
        mjpeg_port=9197,
        wda_ready=True,
        developer_mode=True,
        driver=drv,  # type: ignore[arg-type]
    )
    orig_cover_dir = worker_mod.NOTE_COVER_DIR
    worker_mod.NOTE_COVER_DIR = tmp_path / "note_covers"
    orig_sleep = asyncio.sleep

    async def fake_analyze(image_bytes: bytes, source_xml: str = "") -> ScreenPerception:
        if "冬日约会穿什么" in source_xml:
            return ScreenPerception(
                scene="XHS_PROFILE",
                blocks=[
                    OCRBlock(text="消息", x=0.65, y=0.92, w=0.08, h=0.04),
                    OCRBlock(text="我", x=0.86, y=0.92, w=0.08, h=0.04),
                ],
                full_text="笔记 | 日常 | 收藏",
            )
        return ScreenPerception(
            scene="XHS_COMMENT_NOTIFICATIONS",
            blocks=[
                OCRBlock(text="收到的评论和@", x=0.35, y=0.06, w=0.30, h=0.02),
                OCRBlock(text="消息", x=0.65, y=0.92, w=0.08, h=0.04),
                OCRBlock(text="我", x=0.86, y=0.92, w=0.08, h=0.04),
            ],
            full_text="收到的评论和@",
        )

    w = worker_registry.get_or_create(udid)
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod, "analyze_screen", fake_analyze)
        mp.setattr(worker_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))
        try:
            w.harvest_profile_covers(prof_buf.getvalue(), prof_xml)
            res = await w.sync_visible_comments(auto_navigate=False)
            # Only the truly new card (路人小美) is inserted; Mashimaro & 脑力训练营 dedup without error
            assert res["new_count"] == 1

            async with isolated_db() as db:
                all_rows = (
                    await db.execute(select(RepliedRecord).where(RepliedRecord.device_udid == udid))
                ).scalars().all()
                titles = {r.user_name: r.note_title for r in all_rows}
                assert len(all_rows) == 3
                # Draft task '一件烟蓝针织马甲' received ZERO comments!
                assert all("烟蓝" not in r.note_title for r in all_rows)
                assert titles["路人小美"].startswith("未归类笔记 (")

                # decide_reply dedups across OCR drift for both existing records
                dev = await db.get(Device, udid)
                d1 = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="冬日约会穿什么？从咖啡馆到散步的4套",
                    user_name="Mashimaro🐰",
                    comment_text="酒红开衫",
                    check_dedup=True,
                )
                d2 = await decide_reply(
                    db,
                    device=dev,
                    channel="comment",
                    note_title="粉色大衣怎么搭",
                    user_name="脑力训练营",
                    comment_text="@点点 这套衣服有购买链接吗",
                    check_dedup=True,
                )
                assert d1.action == "skip" and d1.match_source == "dedup"
                assert d2.action == "skip" and d2.match_source == "dedup"
        finally:
            worker_mod.NOTE_COVER_DIR = orig_cover_dir
            device_manager.runtimes.pop(udid, None)
            worker_registry.workers.pop(udid, None)









def test_reply_ui_ignores_cell_textview_and_parses_colon_target() -> None:
    from backend.automation.ocr_perception import (
        OCRBlock,
        find_xml_menu_button,
        parse_xml_reply_ui,
        parse_xml_search_ui,
        parse_xml_tab_bar,
    )
    from backend.automation.worker import _reply_text_entered

    open_xml = (
        '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeTable type="XCUIElementTypeTable" x="0" y="90" width="414" height="806">'
        '<XCUIElementTypeCell type="XCUIElementTypeCell" x="0" y="740" width="414" height="120" enabled="true" visible="true">'
        '<XCUIElementTypeTextView type="XCUIElementTypeTextView" value="这篇笔记没有直接附带购买链接，喜欢的话可以在评论区留言" enabled="true" visible="true" x="74" y="781" width="320" height="44"/>'
        '</XCUIElementTypeCell>'
        '</XCUIElementTypeTable>'
        '<XCUIElementTypeTextView type="XCUIElementTypeTextView" value="" enabled="true" visible="true" x="24" y="411" width="366" height="40">'
        '<XCUIElementTypeStaticText value="回复 雅:" enabled="true" visible="true" x="29" y="411" width="120" height="17"/>'
        '</XCUIElementTypeTextView>'
        '<XCUIElementTypeButton name="发送" label="发送" enabled="true" visible="true" x="344" y="470" width="58" height="32"/>'
        '<XCUIElementTypeKeyboard enabled="true" visible="true" x="0" y="595" width="414" height="243"/>'
        '</XCUIElementTypeApplication>'
    )
    ui_open = parse_xml_reply_ui(open_xml)
    assert ui_open["reply_target"] == "雅"
    assert ui_open["input_box"] is not None
    assert ui_open["input_box"][2] == ""
    assert ui_open["send_btn"] is not None
    assert ui_open["keyboard_top"] is not None

    collapsed_xml = (
        '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeTable type="XCUIElementTypeTable" x="0" y="90" width="414" height="806">'
        '<XCUIElementTypeCell type="XCUIElementTypeCell" x="0" y="740" width="414" height="120" enabled="true" visible="true">'
        '<XCUIElementTypeTextView type="XCUIElementTypeTextView" value="这篇笔记没有直接附带购买链接，喜欢的话可以在评论区留言" enabled="true" visible="true" x="74" y="781" width="320" height="44"/>'
        '</XCUIElementTypeCell>'
        '</XCUIElementTypeTable>'
        '</XCUIElementTypeApplication>'
    )
    ui_collapsed = parse_xml_reply_ui(collapsed_xml)
    assert ui_collapsed["keyboard_top"] is None
    assert ui_collapsed["input_box"] is None
    assert ui_collapsed["send_btn"] is None

    reply_text = "🙏🏻谢谢您喜欢这件燕麦短大衣，我平时在这里分享搭配，这件我这边没有卖～"
    unrelated_blocks = [
        OCRBlock(text="燕麦短大衣是哪家的？", x=0.18, y=0.35, w=0.40, h=0.02),
        OCRBlock(text="这篇笔记没有直接附带购买链接", x=0.18, y=0.87, w=0.60, h=0.03),
    ]
    assert _reply_text_entered(reply_text, unrelated_blocks, collapsed_xml) is False

    entered_xml = open_xml.replace('value=""', f'value="{reply_text}"')
    assert _reply_text_entered(reply_text, unrelated_blocks, entered_xml) is True

    wrong_draft_xml = open_xml.replace('value=""', 'value="别人草稿内容完全不一样"')
    assert _reply_text_entered(reply_text, unrelated_blocks, wrong_draft_xml) is False

    search_xml = (
        '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeSearchField type="XCUIElementTypeSearchField" value="燕麦大衣" placeholderValue="大家都在搜" enabled="true" visible="true" x="42" y="54" width="286" height="34"/>'
        '<XCUIElementTypeButton name="clear" label="清除" enabled="true" visible="true" x="304" y="60" width="20" height="20"/>'
        '<XCUIElementTypeButton name="取消" label="取消" enabled="true" visible="true" x="348" y="54" width="52" height="34"/>'
        '<XCUIElementTypeMenuItem name="全选" label="全选" enabled="true" visible="true" x="40" y="18" width="54" height="32"/>'
        '<XCUIElementTypeMenuItem name="拷贝" label="拷贝" enabled="true" visible="true" x="98" y="18" width="54" height="32"/>'
        '</XCUIElementTypeApplication>'
    )
    sui = parse_xml_search_ui(search_xml)
    assert sui["search_input"] is not None and sui["search_input"][2] == "燕麦大衣"
    assert sui["clear_btn"] is not None
    assert sui["cancel_btn"] is not None
    assert find_xml_menu_button(search_xml, ("全选",)) is not None
    assert find_xml_menu_button(search_xml, ("拷贝",)) is not None

    real_xhs_search_xml = (
        '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeButton name="返回" label="返回" enabled="true" visible="true" x="16" y="59" width="22" height="22"/>'
        '<XCUIElementTypeTextView value="燕麦大衣" enabled="true" visible="true" x="59" y="59" width="248" height="22"/>'
        '<XCUIElementTypeButton name="recommend_search_button" label="搜索" enabled="true" visible="true" x="352" y="59" width="30" height="22"/>'
        '<XCUIElementTypeTabBar name="标签页栏" visible="true" x="0" y="818" width="414" height="78">'
        '<XCUIElementTypeStaticText name="首页" label="首页" value="首页" visible="true" x="0" y="818" width="83" height="44"/>'
        '<XCUIElementTypeStaticText name="消息" label="消息" value="消息" visible="true" x="248" y="818" width="84" height="44"/>'
        '</XCUIElementTypeTabBar>'
        '</XCUIElementTypeApplication>'
    )
    real_sui = parse_xml_search_ui(real_xhs_search_xml)
    assert real_sui["search_input"] is not None and real_sui["search_input"][2] == "燕麦大衣"
    assert real_sui["back_btn"] is not None
    assert real_sui["search_btn"] is not None
    tabs = parse_xml_tab_bar(real_xhs_search_xml)
    assert abs(tabs["首页"][0] - 0.10) < 0.02 and abs(tabs["首页"][1] - 0.938) < 0.01
    assert abs(tabs["消息"][0] - 0.70) < 0.02 and abs(tabs["消息"][1] - 0.938) < 0.01


@pytest.mark.asyncio
async def test_manual_reply_modal_collapse_recovers_via_search_copy_and_paste(
    isolated_db, monkeypatch
) -> None:
    import backend.automation.worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.core.device_manager import ManagedRuntime
    from backend.main import worker_registry
    from backend.models.orm import Device, RepliedRecord

    udid = "FAKE-SEARCH-COPY-01"
    target_reply = "🙏🏻谢谢您喜欢这件燕麦短大衣，我平时在这里分享搭配，这件我这边没有卖～"
    async with isolated_db() as db:
        db.add(Device(udid=udid, name="Test iPhone", alias="粘贴恢复测试机", group_name="all", connection_type="usb"))
        rec = RepliedRecord(
            device_udid=udid,
            channel="comment",
            note_fingerprint="note-fp-ya",
            note_title="冬日约会穿什么？从咖啡馆到散步的4套",
            user_name="雅",
            comment_hash="hash-ya-01",
            comment_text="燕麦短大衣是哪家的？",
            intent_type="PENDING",
            reply_text=target_reply,
            match_source="sync",
            status="failed",
            fail_reason="未识别到输入框旁「发送」按钮，未能发出回复",
        )
        db.add(rec)
        await db.commit()
        await db.refresh(rec)

    class _CollapseThenPasteDriver:
        def __init__(self) -> None:
            self.screen = "notifications"  # notifications | messages | home | search
            self.reply_modal_open = False
            self.reply_text = ""
            self.search_text = "旧搜索词"
            self.search_menu = ""  # "" | focused | select_all | copy
            self.reply_menu = ""   # "" | paste
            self.clipboard = ""
            self.sent_texts: list[str] = []
            self.break_paste = False
            self.paste_invoked = 0
            self.search_submitted = False

        async def screenshot_bytes(self) -> bytes:
            return b"fake-jpeg"

        async def source_xml(self) -> str:
            if self.screen == "notifications":
                cell_xml = (
                    '<XCUIElementTypeTable type="XCUIElementTypeTable" x="0" y="90" width="414" height="806">'
                    '<XCUIElementTypeCell type="XCUIElementTypeCell" x="0" y="88" width="414" height="176" enabled="true" visible="true">'
                    '<XCUIElementTypeStaticText value="雅" enabled="true" visible="true" x="65" y="109" width="93" height="18"/>'
                    '<XCUIElementTypeStaticText value="评论了你的笔记" enabled="true" visible="true" x="65" y="132" width="84" height="18"/>'
                    '<XCUIElementTypeTextView value="燕麦短大衣是哪家的？" enabled="true" visible="true" x="65" y="157" width="279" height="17"/>'
                    '<XCUIElementTypeStaticText value="回复" enabled="true" visible="true" x="93" y="220" width="25" height="16"/>'
                    '<XCUIElementTypeImage enabled="true" visible="true" x="359" y="108" width="40" height="41"/>'
                    '</XCUIElementTypeCell>'
                    '<XCUIElementTypeCell type="XCUIElementTypeCell" x="0" y="740" width="414" height="120" enabled="true" visible="true">'
                    '<XCUIElementTypeTextView type="XCUIElementTypeTextView" value="这篇笔记没有直接附带购买链接" enabled="true" visible="true" x="74" y="781" width="320" height="44"/>'
                    '</XCUIElementTypeCell>'
                    '</XCUIElementTypeTable>'
                )
                modal_xml = ""
                if self.reply_modal_open:
                    menu_xml = ""
                    if self.reply_menu == "paste":
                        menu_xml = '<XCUIElementTypeMenuItem name="粘贴" label="粘贴" enabled="true" visible="true" x="20" y="362" width="56" height="43"/>'
                    modal_xml = (
                        f'<XCUIElementTypeTextView type="XCUIElementTypeTextView" value="{self.reply_text}" enabled="true" visible="true" x="24" y="411" width="366" height="40">'
                        '<XCUIElementTypeStaticText value="回复 雅:" enabled="true" visible="true" x="29" y="411" width="120" height="17"/>'
                        '</XCUIElementTypeTextView>'
                        '<XCUIElementTypeButton name="发送" label="发送" enabled="true" visible="true" x="344" y="470" width="58" height="32"/>'
                        f'{menu_xml}'
                        '<XCUIElementTypeKeyboard enabled="true" visible="true" x="0" y="595" width="414" height="243"/>'
                    )
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeButton name="返回" label="返回" enabled="true" visible="true" x="16" y="59" width="26" height="26"/>'
                    f'{cell_xml}{modal_xml}'
                    '</XCUIElementTypeApplication>'
                )
            if self.screen == "home":
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeButton enabled="true" visible="true" x="364" y="44" width="44" height="45"/>'
                    '<XCUIElementTypeTabBar name="标签页栏" visible="true" x="0" y="818" width="414" height="78">'
                    '<XCUIElementTypeStaticText name="首页" label="首页" value="首页" visible="true" x="0" y="818" width="83" height="44"/>'
                    '<XCUIElementTypeStaticText name="消息" label="消息" value="消息" visible="true" x="248" y="818" width="84" height="44"/>'
                    '</XCUIElementTypeTabBar>'
                    '</XCUIElementTypeApplication>'
                )
            if self.screen == "search":
                clr_xml = (
                    '<XCUIElementTypeButton name="clear" label="清除" enabled="true" visible="true" x="304" y="60" width="20" height="20"/>'
                    if self.search_text
                    else ""
                )
                menu_xml = ""
                if self.search_menu == "select_all":
                    menu_xml = '<XCUIElementTypeMenuItem name="全选" label="全选" enabled="true" visible="true" x="137" y="108" width="57" height="43"/>'
                elif self.search_menu == "copy":
                    menu_xml = '<XCUIElementTypeMenuItem name="拷贝" label="拷贝" enabled="true" visible="true" x="79" y="129" width="57" height="43"/>'
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeButton name="返回" label="返回" enabled="true" visible="true" x="16" y="59" width="22" height="22"/>'
                    f'<XCUIElementTypeTextView type="XCUIElementTypeTextView" value="{self.search_text}" enabled="true" visible="true" x="59" y="59" width="248" height="22"/>'
                    f'{clr_xml}'
                    '<XCUIElementTypeButton name="recommend_search_button" label="搜索" enabled="true" visible="true" x="352" y="59" width="30" height="22"/>'
                    f'{menu_xml}'
                    '<XCUIElementTypeKeyboard enabled="true" visible="true" x="0" y="595" width="414" height="243"/>'
                    '</XCUIElementTypeApplication>'
                )
            if self.screen == "messages":
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeTabBar name="标签页栏" visible="true" x="0" y="818" width="414" height="78">'
                    '<XCUIElementTypeStaticText name="首页" label="首页" value="首页" visible="true" x="0" y="818" width="83" height="44"/>'
                    '<XCUIElementTypeStaticText name="消息" label="消息" value="消息" visible="true" x="248" y="818" width="84" height="44"/>'
                    '</XCUIElementTypeTabBar>'
                    '</XCUIElementTypeApplication>'
                )
            return '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896"></XCUIElementTypeApplication>'

        async def tap_norm(self, x: float, y: float) -> None:
            if self.screen == "notifications":
                if self.reply_modal_open:
                    if self.reply_menu == "paste" and 0.04 <= x <= 0.22 and 0.39 <= y <= 0.46:
                        self.reply_text = self.clipboard
                        self.reply_menu = ""
                        self.paste_invoked += 1
                        return
                    if 0.85 <= x <= 0.96 and 0.50 <= y <= 0.58 and self.reply_text:
                        self.sent_texts.append(self.reply_text)
                        self.reply_modal_open = False
                        self.reply_text = ""
                        self.reply_menu = ""
                        return
                    if 0.15 <= x <= 0.85 and 0.43 <= y <= 0.52:
                        if not self.break_paste:
                            self.reply_menu = "paste"
                        return
                    self.reply_modal_open = False
                    return
                if x < 0.15 and y < 0.14:
                    self.screen = "messages"
                    return
                if 0.15 <= x <= 0.35 and 0.22 <= y <= 0.29:
                    self.reply_modal_open = True
                    return
            elif self.screen == "messages":
                if 0.91 <= y <= 0.96 and x < 0.25:
                    self.screen = "home"
                    return
                if 0.65 <= x <= 0.95 and 0.18 <= y <= 0.30:
                    self.screen = "notifications"
                    return
            elif self.screen == "home":
                if y < 0.16 and x > 0.80:
                    self.screen = "search"
                    self.search_menu = ""
                    return
                # Simulate real iPhone XHS TabBar strictly inside y=[0.913, 0.962]; 0.95+ would miss
                if 0.91 <= y <= 0.948 and 0.60 <= x <= 0.80:
                    self.screen = "messages"
                    return
            elif self.screen == "search":
                if self.search_menu == "select_all" and 0.30 <= x <= 0.48 and 0.11 <= y <= 0.18:
                    self.search_menu = "copy"
                    return
                if self.search_menu == "copy" and 0.18 <= x <= 0.35 and 0.14 <= y <= 0.20:
                    self.clipboard = self.search_text
                    self.search_menu = ""
                    return
                # Left back button returns cleanly; tapping right-top '搜索' marks search_submitted=True!
                if x < 0.15 and y < 0.14:
                    self.screen = "home"
                    self.search_menu = ""
                    return
                if x >= 0.84 and y <= 0.18:
                    self.search_submitted = True
                    return
                if 0.68 <= x <= 0.83 and 0.04 <= y <= 0.12:
                    self.search_text = ""
                    self.search_menu = ""
                    return
                if 0.12 <= x <= 0.72 and 0.04 <= y <= 0.13 and self.search_text:
                    # Simulate real UIKit: tap 1 focuses/places caret, tap 2 shows '全选' menu!
                    self.search_menu = "select_all" if self.search_menu == "focused" else "focused"

        async def swipe_norm(self, *args, **kwargs) -> None:
            return

        async def input_text(self, text: str, submit: bool = False, **kwargs) -> None:
            # Real XHS quirk: /wda/keys in reply modal collapses it, while /wda/keys in Search Bar works cleanly!
            if self.screen == "search":
                self.search_text = text
            elif self.reply_modal_open:
                self.reply_modal_open = False
                self.reply_text = ""

        async def launch_app(self, bundle_id: str) -> None:
            return

    sim = _CollapseThenPasteDriver()
    orig_sleep = asyncio.sleep

    async def fake_analyze(image_bytes: bytes, source_xml: str = "") -> ScreenPerception:
        if sim.screen == "notifications":
            blocks = [
                OCRBlock(text="收到的评论和@", x=0.35, y=0.06, w=0.30, h=0.02),
                OCRBlock(text="雅", x=0.18, y=0.15, w=0.10, h=0.02),
                OCRBlock(text="燕麦短大衣是哪家的？", x=0.18, y=0.20, w=0.45, h=0.02),
                OCRBlock(text="这篇笔记没有直接附带购买链接", x=0.18, y=0.87, w=0.60, h=0.03),
            ]
            if sim.reply_modal_open:
                blocks.append(OCRBlock(text="发送", x=0.84, y=0.53, w=0.10, h=0.02))
            return ScreenPerception(scene="XHS_COMMENT_NOTIFICATIONS", blocks=blocks, full_text=" | ".join(b.text for b in blocks))
        if sim.screen == "messages":
            blocks = [
                OCRBlock(text="消息", x=0.45, y=0.06, w=0.10, h=0.02),
                OCRBlock(text="评论和@", x=0.78, y=0.22, w=0.14, h=0.03),
                OCRBlock(text="首页", x=0.10, y=0.92, w=0.08, h=0.04),
                OCRBlock(text="99+", x=0.70, y=0.92, w=0.08, h=0.04),  # Badge covers '消息' OCR
            ]
            return ScreenPerception(scene="XHS_MESSAGES_LIST", blocks=blocks, full_text=" | ".join(b.text for b in blocks))
        if sim.screen == "home":
            blocks = [
                OCRBlock(text="关注", x=0.31, y=0.065, w=0.08, h=0.02),
                OCRBlock(text="发现", x=0.45, y=0.065, w=0.10, h=0.02),
                OCRBlock(text="首页", x=0.10, y=0.92, w=0.08, h=0.04),
                OCRBlock(text="99+", x=0.70, y=0.92, w=0.08, h=0.04),  # Badge covers '消息' OCR
            ]
            return ScreenPerception(scene="XHS_HOME_FEED", blocks=blocks, full_text=" | ".join(b.text for b in blocks))
        blocks = [
            OCRBlock(text="搜索", x=0.86, y=0.06, w=0.08, h=0.02),
        ]
        return ScreenPerception(scene="XHS_SEARCH_RESULTS", blocks=blocks, full_text=" | ".join(b.text for b in blocks))

    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid,
        connection_type="usb",
        wda_port=8199,
        mjpeg_port=9199,
        wda_ready=True,
        developer_mode=True,
        driver=sim,  # type: ignore[arg-type]
    )
    w = worker_registry.get_or_create(udid)
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod, "analyze_screen", fake_analyze)
        mp.setattr(worker_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))
        try:
            # First ensure fail-loud when paste menu fails to appear after recovery
            sim.break_paste = True
            ok_fail, msg_fail = await w.send_manual_reply_on_phone(rec, target_reply)
            assert ok_fail is False
            assert "粘贴" in msg_fail
            assert sim.sent_texts == []

            # Now allow native Paste -> collapses /wda/keys -> copies in Search Bar -> reopens -> pastes -> sends!
            sim.break_paste = False
            sim.screen = "notifications"
            sim.reply_modal_open = False
            ok_pass, msg_pass = await w.send_manual_reply_on_phone(rec, target_reply)
            assert ok_pass is True, msg_pass
            assert sim.clipboard == target_reply
            assert sim.paste_invoked == 1
            assert sim.sent_texts == [target_reply]
            assert sim.search_submitted is False
            assert sim.screen == "notifications"
        finally:
            device_manager.runtimes.pop(udid, None)
            worker_registry.workers.pop(udid, None)


@pytest.mark.asyncio
async def test_publish_keyboard_dismissal_body_tap_and_draft_confirm_popup(
    isolated_db, monkeypatch
) -> None:
    """Verify XML body tap isolation, XML Done dismissal before AI declaration, and exact 保存 draft confirm."""
    import io
    from PIL import Image, ImageDraw
    import backend.automation.publisher as pub_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception, find_xml_editor_body_xy
    from backend.automation.publisher import PublishManager
    from backend.automation.worker import WorkerRegistry
    from backend.core.device_manager import DeviceManager

    class _RealPublishQuirksDriver:
        def __init__(self) -> None:
            self.kbd_open = False
            self.focused = "none"  # none | title | body
            self.title_val = ""
            self.body_val = ""
            self.decl_open = False
            self.ai_checked = False
            self.draft_confirm_open = False
            self.saved = False
            self.taps: list[tuple[float, float]] = []

        async def launch_app(self, bundle_id: str = "") -> None:
            return None

        async def active_app_bundle_id(self) -> str:
            return "com.xingin.discover"

        async def window_size(self) -> tuple[int, int]:
            return (414, 896)

        async def screenshot_bytes(self) -> bytes:
            im = Image.new("RGB", (414, 896), (22, 22, 24))
            draw = ImageDraw.Draw(im)
            if self.decl_open:
                draw.rectangle((0, 435, 414, 896), fill=(35, 35, 38))
                ai_col = (230, 230, 235) if self.ai_checked else (50, 50, 54)
                un_col = (50, 50, 54) if self.ai_checked else (230, 230, 235)
                draw.ellipse((360, 683, 384, 707), fill=ai_col)
                draw.ellipse((360, 840, 384, 864), fill=un_col)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=92)
            return buf.getvalue()

        async def source_xml(self) -> str:
            if self.saved:
                return '<XCUIElementTypeApplication x="0" y="0" width="414" height="896"></XCUIElementTypeApplication>'
            if self.draft_confirm_open:
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeStaticText value="确认保存笔记至草稿箱吗？" enabled="true" visible="true" x="108" y="410" width="200" height="24"/>'
                    '<XCUIElementTypeButton name="取消" label="取消" enabled="true" visible="true" x="72" y="472" width="135" height="21"/>'
                    '<XCUIElementTypeButton name="保存" label="保存" enabled="true" visible="true" x="207" y="458" width="135" height="49"/>'
                    '</XCUIElementTypeApplication>'
                )
            if self.decl_open:
                return (
                    '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                    '<XCUIElementTypeOther name="含 AI 合成内容" label="含 AI 合成内容" accessible="true" visible="true" x="16" y="671" width="382" height="49"/>'
                    '<XCUIElementTypeOther name="无需声明" label="无需声明" accessible="true" visible="true" x="36" y="828" width="342" height="48"/>'
                    '</XCUIElementTypeApplication>'
                )
            kbd = ""
            if self.kbd_open:
                kbd = (
                    '<XCUIElementTypeButton type="XCUIElementTypeButton" name="完成" label="完成" enabled="true" visible="true" x="362" y="506" width="40" height="44"/>'
                    '<XCUIElementTypeKeyboard enabled="true" visible="true" x="0" y="595" width="414" height="243"/>'
                )
            return (
                '<XCUIElementTypeApplication type="XCUIElementTypeApplication" x="0" y="0" width="414" height="896">'
                '<XCUIElementTypeButton name="存草稿" label="存草稿" enabled="true" visible="true" x="320" y="52" width="78" height="28"/>'
                f'<XCUIElementTypeTextField value="{self.title_val or "添加标题"}" placeholderValue="添加标题" enabled="true" visible="true" x="15" y="205" width="359" height="22"/>'
                f'<XCUIElementTypeTextView name="添加正文" label="添加正文" value="{self.body_val}" enabled="true" visible="true" x="0" y="242" width="414" height="214"/>'
                f'{kbd}'
                '</XCUIElementTypeApplication>'
            )

        async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
            px, py = nx * 414.0, ny * 896.0
            self.taps.append((nx, ny))
            if self.draft_confirm_open:
                # Only exact '保存' button closes & commits draft; tapping message title (py < 455) must NOT save
                if 207 <= px <= 342 and 458 <= py <= 507:
                    self.draft_confirm_open = False
                    self.saved = True
                return
            if self.decl_open:
                if 668 <= py <= 722:
                    self.ai_checked = True
                    self.decl_open = False
                return
            if self.kbd_open and 355 <= px <= 408 and 500 <= py <= 555:
                self.kbd_open = False
                return
            # Title hit-slop extends down to y=258 (matching real XHS quirk) -> py=252 still focuses Title!
            if 200 <= py <= 258:
                self.focused = "title"
                self.kbd_open = True
                return
            if 260 <= py <= 456 and not self.kbd_open or (260 <= py <= 456):
                # Do not steal tap into body when tapping upper nav header (py <= 120)
                self.focused = "body"
                self.kbd_open = True
                return
            if px >= 310 and py <= 90 and not self.kbd_open:
                self.draft_confirm_open = True
                return
            if (not self.kbd_open) and 730 <= py <= 770 and px <= 180:
                self.decl_open = True

        async def swipe_norm(self, *args, **kwargs) -> None:
            return None

        async def input_text(self, text: str, submit: bool = False, **kwargs) -> None:
            if self.focused == "title":
                self.title_val = (self.title_val + text)[:20]
            elif self.focused == "body":
                self.body_val += text

    # Direct XML body helper check matches live XHS coordinates strictly below Title hit-slop
    drv = _RealPublishQuirksDriver()
    body_pt = find_xml_editor_body_xy(await drv.source_xml())
    assert body_pt is not None
    assert body_pt[1] * 896.0 > 260.0

    async def fake_analyze(_: bytes) -> ScreenPerception:
        if drv.saved:
            return ScreenPerception(scene="XHS_HOME_FEED", blocks=[OCRBlock(text="发现", x=0.45, y=0.06, w=0.10, h=0.02)], full_text="关注 | 发现")
        if drv.draft_confirm_open:
            # Message block with '保存' appears BEFORE the exact '保存' button, matching real Vision OCR order!
            return ScreenPerception(
                scene="OTHER",
                blocks=[
                    OCRBlock(text="确认保存笔记至草稿箱吗？", x=0.25, y=0.46, w=0.50, h=0.03),
                    OCRBlock(text="取消", x=0.20, y=0.52, w=0.28, h=0.04),
                    OCRBlock(text="保存", x=0.52, y=0.52, w=0.30, h=0.04),
                ],
                full_text="确认保存笔记至草稿箱吗？ | 取消 | 保存",
            )
        if drv.decl_open:
            return ScreenPerception(
                scene="OTHER",
                blocks=[
                    OCRBlock(text="含 AI 合成内容", x=0.06, y=0.76, w=0.30, h=0.03),
                    OCRBlock(text="无需声明", x=0.08, y=0.93, w=0.16, h=0.03),
                ],
                full_text="原创声明 | 含 AI 合成内容 | 无需声明",
            )
        blocks = [
            OCRBlock(text="存草稿", x=0.77, y=0.05, w=0.18, h=0.03),
            OCRBlock(text="添加标题", x=0.04, y=0.22, w=0.20, h=0.04),
            OCRBlock(text="添加正文", x=0.04, y=0.27, w=0.20, h=0.02),  # at cy=0.28 -> edge of Title hit-slop!
        ]
        # Intentionally OMIT '完成' from OCR when kbd_open=True so XML toolbar button resolution is exercised!
        if not drv.kbd_open:
            blocks.append(OCRBlock(text="笔记内容声明", x=0.04, y=0.83, w=0.28, h=0.02))
        return ScreenPerception(scene="OTHER", blocks=blocks, full_text=" | ".join(b.text for b in blocks))

    dm = DeviceManager()
    pm = PublishManager(dm, WorkerRegistry(dm))
    monkeypatch.setattr(pub_mod, "analyze_screen", fake_analyze)
    orig_sleep = asyncio.sleep
    monkeypatch.setattr(pub_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))

    ok, err = await pm._execute_real_xhs_publish(
        301, drv, "深灰大衣只加一点酒红，你选哪边？", "同一件深灰大衣\n\n看第2张", [], 1, "draft", True, pre_warmup=False
    )
    assert ok is True, err
    assert drv.title_val == "深灰大衣只加一点酒红，你选哪边？"
    assert drv.body_val.startswith("同一件深灰大衣")
    assert drv.ai_checked is True
    assert drv.saved is True


@pytest.mark.asyncio
async def test_comment_sync_filters_already_replied_self_leak_and_cross_title_dedup(isolated_db, monkeypatch):
    """Verify sync detects manual phone replies ('作者'), self-reply text leaks, card '已回复', and emoji/placeholder title drift."""
    from backend.automation import worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception, parse_comment_notifications
    from backend.automation.reply_engine import compute_comment_hash, compute_note_fingerprint, decide_reply
    from backend.core.device_manager import ManagedRuntime
    from backend.models.orm import RepliedRecord

    # 1. XML parser prefers fan's StaticText above a quoted parent TextView and detects cell '已回复'
    noti_xml = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeStaticText value="收到的评论和@" visible="true" x="151" y="56" width="112" height="20"/>'
        '<XCUIElementTypeCell visible="true" x="0" y="90" width="414" height="170">'
        '<XCUIElementTypeStaticText value="Mashimaro🐰" visible="true" x="65" y="108" width="95" height="18"/>'
        '<XCUIElementTypeStaticText value="回复了你的评论" visible="true" x="65" y="130" width="90" height="16"/>'
        '<XCUIElementTypeStaticText value="好的谢谢" visible="true" x="65" y="152" width="80" height="18"/>'
        '<XCUIElementTypeTextView value="谢谢您喜欢这件酒红开衫呀🤎 我平时在这里分享搭配，目前这件我这边没有卖～" visible="true" x="65" y="178" width="270" height="34"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="222" width="25" height="16"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="265" width="414" height="155">'
        '<XCUIElementTypeStaticText value="小七" visible="true" x="65" y="285" width="40" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="307" width="84" height="16"/>'
        '<XCUIElementTypeTextView value="好看" visible="true" x="65" y="330" width="60" height="18"/>'
        '<XCUIElementTypeStaticText value="已回复" visible="true" x="140" y="370" width="42" height="16"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="370" width="25" height="16"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="425" width="414" height="155">'
        '<XCUIElementTypeStaticText value="豆安安" visible="true" x="65" y="445" width="55" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="467" width="84" height="16"/>'
        '<XCUIElementTypeTextView value="小腿细短靴，粗长靴" visible="true" x="65" y="490" width="160" height="18"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="530" width="25" height="16"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="445" width="40" height="40"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="585" width="414" height="155">'
        '<XCUIElementTypeStaticText value="新粉丝AA" visible="true" x="65" y="605" width="70" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="627" width="84" height="16"/>'
        '<XCUIElementTypeTextView value="这件大衣链接有吗" visible="true" x="65" y="650" width="140" height="18"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="690" width="25" height="16"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="605" width="40" height="40"/>'
        '</XCUIElementTypeCell>'
        '<XCUIElementTypeCell visible="true" x="0" y="745" width="414" height="155">'
        '<XCUIElementTypeStaticText value="老粉BB" visible="true" x="65" y="765" width="55" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="787" width="84" height="16"/>'
        '<XCUIElementTypeTextView value="这套粉色大衣真显白" visible="true" x="65" y="810" width="160" height="18"/>'
        '<XCUIElementTypeStaticText value="回复" visible="true" x="93" y="850" width="25" height="16"/>'
        '<XCUIElementTypeImage visible="true" x="359" y="765" width="40" height="40"/>'
        '</XCUIElementTypeCell>'
        '</XCUIElementTypeApplication>'
    )
    parsed = parse_comment_notifications([], source_xml=noti_xml)
    assert parsed[0].comment_text == "好的谢谢"
    assert "酒红开衫" in parsed[0].quoted_text
    assert parsed[1].already_replied is True
    assert parsed[2].already_replied is False

    # 2. Full sync check with mocked driver:
    # - 豆安安 (failed in DB, manually replied on phone with '作者' badge) -> promoted to 'sent' (manual_phone), NOT added as pending
    # - 老粉BB (already sent under '粉色大衣怎么搭？' without emoji) -> cross-title deduped even if resolved as '💗粉色大衣怎么搭？'
    # - 新粉丝AA (genuinely unreplied on phone) -> added as pending (new_count == 1)
    # - Mashimaro self-reply leak -> ignored when comment_text equals our own sent reply_text
    udid = "TEST-SYNC-REPLIED-01"
    async with isolated_db() as db:
        db.add(Device(udid=udid, name="iPhone", alias="评论去重测试机", group_name="all", connection_type="usb"))
        db.add(
            RepliedRecord(
                device_udid=udid,
                channel="comment",
                note_fingerprint=compute_note_fingerprint("同一条短裙，配短靴还是长靴？"),
                note_title="同一条短裙，配短靴还是长靴？",
                user_name="豆安安",
                comment_hash=compute_comment_hash("豆安安", "小腿细短靴，粗长靴"),
                comment_text="小腿细短靴，粗长靴",
                reply_text="谢谢姐妹分享~",
                status="failed",
                fail_reason="old fail",
            )
        )
        db.add(
            RepliedRecord(
                device_udid=udid,
                channel="comment",
                note_fingerprint=compute_note_fingerprint("粉色大衣怎么搭？一周7套左右对照"),
                note_title="粉色大衣怎么搭？一周7套左右对照",
                user_name="老粉BB",
                comment_hash=compute_comment_hash("老粉BB", "这套粉色大衣真显白"),
                comment_text="这套粉色大衣真显白",
                reply_text="谢谢喜欢呀",
                status="sent",
            )
        )
        db.add(
            RepliedRecord(
                device_udid=udid,
                channel="comment",
                note_fingerprint=compute_note_fingerprint("冬日约会穿什么？从咖啡馆到散步的4套"),
                note_title="冬日约会穿什么？从咖啡馆到散步的4套",
                user_name="Mashimaro🐰",
                comment_hash=compute_comment_hash("Mashimaro🐰", "买"),
                comment_text="买",
                reply_text="谢谢你喜欢这件酒红开衫呀🤎 我平时在这里分享搭配，这件我这边没有卖～",
                status="sent",
            )
        )
        await db.commit()

    class _SyncCheckDriver:
        def __init__(self) -> None:
            self.detail_for: str | None = None
            self.sheet_closed = False

        async def screenshot_bytes(self) -> bytes:
            return b""

        async def source_xml(self) -> str:
            if self.detail_for:
                return ""
            # Replace first cell with self-reply leak (no StaticText above TextView) to test self-reply filter
            return noti_xml.replace(
                '<XCUIElementTypeStaticText value="好的谢谢" visible="true" x="65" y="152" width="80" height="18"/>',
                "",
            )

        async def tap_norm(self, x: float, y: float) -> None:
            if self.detail_for is None:
                py = y * 896.0
                if 425 <= py <= 580:
                    self.detail_for = "dou"
                    self.sheet_closed = False
                elif 585 <= py <= 740:
                    self.detail_for = "xin"
                    self.sheet_closed = False
                elif 745 <= py <= 900:
                    self.detail_for = "lao"
                    self.sheet_closed = False
            else:
                if y <= 0.14 and x <= 0.22:
                    self.detail_for = None
                    self.sheet_closed = False
                elif 0.14 <= y <= 0.25 and x >= 0.70:
                    self.sheet_closed = True

        async def swipe_norm(self, *args, **kwargs) -> None:
            return None

    drv = _SyncCheckDriver()
    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid,
        connection_type="usb",
        wda_port=8195,
        mjpeg_port=9195,
        wda_ready=True,
        developer_mode=True,
        driver=drv,  # type: ignore[arg-type]
    )

    async def fake_analyze(_shot: bytes, source_xml: str = "") -> ScreenPerception:
        if drv.detail_for == "dou":
            if drv.sheet_closed:
                blocks = [
                    OCRBlock(text="<", x=0.04, y=0.06, w=0.05, h=0.03),
                    OCRBlock(text="同一条短裙，配短靴还是长靴？", x=0.05, y=0.55, w=0.60, h=0.03),
                ]
            else:
                blocks = [
                    OCRBlock(text="<", x=0.04, y=0.06, w=0.05, h=0.03),
                    OCRBlock(text="关闭评论区", x=0.72, y=0.18, w=0.20, h=0.03),
                    OCRBlock(text="豆安安", x=0.14, y=0.35, w=0.16, h=0.02),
                    OCRBlock(text="小腿细短靴，粗长靴", x=0.14, y=0.38, w=0.35, h=0.025),
                    OCRBlock(text="3天前 浙江 回复", x=0.14, y=0.41, w=0.22, h=0.02),
                    OCRBlock(text="晓晚穿搭 作者", x=0.20, y=0.45, w=0.24, h=0.02),
                    OCRBlock(text="对呀看腿型选更显瘦", x=0.20, y=0.48, w=0.36, h=0.025),
                ]
            return ScreenPerception(scene="XHS_NOTE_DETAIL", blocks=blocks, full_text=" | ".join(b.text for b in blocks))

        if drv.detail_for == "xin":
            if drv.sheet_closed:
                blocks = [
                    OCRBlock(text="<", x=0.04, y=0.06, w=0.05, h=0.03),
                    OCRBlock(text="编辑于 1天前广东 含ai生成内容 1200浏览", x=0.05, y=0.42, w=0.65, h=0.025),
                    OCRBlock(text="藏青A字裙，配多长的羽绒服？", x=0.05, y=0.55, w=0.60, h=0.03),
                ]
            else:
                # Fan replied to author ("回复 晓晚穿搭 作者") must NOT be misread as author's own reply!
                blocks = [
                    OCRBlock(text="<", x=0.04, y=0.06, w=0.05, h=0.03),
                    OCRBlock(text="关闭评论区", x=0.72, y=0.18, w=0.20, h=0.03),
                    OCRBlock(text="新粉丝AA", x=0.14, y=0.35, w=0.16, h=0.02),
                    OCRBlock(text="这件大衣链接有吗", x=0.14, y=0.38, w=0.35, h=0.025),
                    OCRBlock(text="1小时前 河北 回复 晓晚穿搭 作者", x=0.14, y=0.41, w=0.45, h=0.02),
                    OCRBlock(text="其他粉丝", x=0.14, y=0.47, w=0.18, h=0.02),
                    OCRBlock(text="另一条无关评论", x=0.14, y=0.50, w=0.30, h=0.025),
                ]
            return ScreenPerception(scene="XHS_NOTE_DETAIL", blocks=blocks, full_text=" | ".join(b.text for b in blocks))

        if drv.detail_for == "lao":
            blocks = [
                OCRBlock(text="<", x=0.04, y=0.06, w=0.05, h=0.03),
                OCRBlock(text="💗粉色大衣怎么搭？一周7套左右对照", x=0.05, y=0.55, w=0.65, h=0.03),
            ]
            return ScreenPerception(scene="XHS_NOTE_DETAIL", blocks=blocks, full_text=" | ".join(b.text for b in blocks))

        return ScreenPerception(
            scene="XHS_COMMENT_NOTIFICATIONS",
            blocks=[OCRBlock(text="收到的评论和@", x=0.35, y=0.06, w=0.30, h=0.02)],
            full_text="收到的评论和@",
        )

    orig_sleep = asyncio.sleep
    w = worker_registry.get_or_create(udid)
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod, "analyze_screen", fake_analyze)
        mp.setattr(worker_mod.asyncio, "sleep", lambda *_a, **_kw: orig_sleep(0))
        res = await w.sync_visible_comments(auto_navigate=False)

    # Only '新粉丝AA' is genuinely unreplied -> new_count == 1
    assert res["new_count"] == 1
    async with isolated_db() as db:
        rows = (
            await db.execute(select(RepliedRecord).where(RepliedRecord.device_udid == udid).order_by(RepliedRecord.id.asc()))
        ).scalars().all()
        by_user = {r.user_name: r for r in rows}
        assert by_user["豆安安"].status == "sent"
        assert by_user["豆安安"].match_source == "manual_phone"
        assert by_user["新粉丝AA"].status == "pending"
        # Metadata line '编辑于...' was skipped so real title was resolved
        assert by_user["新粉丝AA"].note_title == "藏青A字裙，配多长的羽绒服？"
        assert "Mashimaro🐰" in by_user and len([r for r in rows if r.user_name == "Mashimaro🐰"]) == 1
        assert "老粉BB" in by_user and len([r for r in rows if r.user_name == "老粉BB"]) == 1

        # decide_reply cross-title dedup works even with emoji variation
        dev = await db.get(Device, udid)
        d_lao = await decide_reply(
            db,
            device=dev,
            channel="comment",
            note_title="💗粉色大衣怎么搭？一周7套左右对照",
            user_name="老粉BB",
            comment_text="这套粉色大衣真显白",
            check_dedup=True,
        )
        assert d_lao.action == "skip" and d_lao.match_source == "dedup"


@pytest.mark.asyncio
async def test_note_detail_sync_ignores_other_creators_notes_and_metadata(isolated_db, monkeypatch):
    """Syncing on XHS_NOTE_DETAIL must refuse other creators' notes ('关注') and parse own note comments cleanly."""
    from backend.automation import worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.core.device_manager import ManagedRuntime

    udid = "TEST-NOTE-DETAIL-SYNC-01"
    async with isolated_db() as db:
        db.add(Device(udid=udid, name="iPhone", alias="笔记详情测试", group_name="all", connection_type="usb"))
        await db.commit()

    class _DetailDriver:
        def __init__(self, other_creator: bool) -> None:
            self.other_creator = other_creator

        async def screenshot_bytes(self) -> bytes:
            return b""

        async def source_xml(self) -> str:
            return ""

    drv = _DetailDriver(other_creator=True)
    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid,
        connection_type="usb",
        wda_port=8194,
        mjpeg_port=9194,
        wda_ready=True,
        developer_mode=True,
        driver=drv,  # type: ignore[arg-type]
    )

    async def fake_analyze(_shot: bytes, source_xml: str = "") -> ScreenPerception:
        if drv.other_creator:
            blocks = [
                OCRBlock(text="<", x=0.04, y=0.07, w=0.05, h=0.03),
                OCRBlock(text="海豹王 XX", x=0.22, y=0.07, w=0.20, h=0.03),
                OCRBlock(text="关注", x=0.78, y=0.07, w=0.10, h=0.03),
                OCRBlock(text="seal mood | 黑暗海豹", x=0.05, y=0.68, w=0.40, h=0.03),
                OCRBlock(text="黑暗海豹，合作愉快", x=0.05, y=0.73, w=0.40, h=0.03),
            ]
        else:
            blocks = [
                OCRBlock(text="<", x=0.04, y=0.07, w=0.05, h=0.03),
                OCRBlock(text="编辑于 3天前广东 含ai生成内容 4657浏览", x=0.05, y=0.20, w=0.70, h=0.025),
                OCRBlock(text="同一条短裙，配短靴还是长靴？", x=0.05, y=0.25, w=0.60, h=0.03),
                OCRBlock(text="薯薯王", x=0.14, y=0.45, w=0.16, h=0.02),
                OCRBlock(text="长裙配短靴，短裙配长靴", x=0.14, y=0.48, w=0.40, h=0.025),
                OCRBlock(text="2天前 浙江 回复", x=0.14, y=0.51, w=0.22, h=0.02),
                OCRBlock(text="晓晚穿搭 作者", x=0.20, y=0.55, w=0.24, h=0.02),
                OCRBlock(text="这个搭法好记", x=0.20, y=0.58, w=0.25, h=0.02),
                OCRBlock(text="1天前 广东 回复", x=0.20, y=0.61, w=0.20, h=0.02),
                OCRBlock(text="小美", x=0.14, y=0.67, w=0.12, h=0.02),
                OCRBlock(text="黑色短靴显瘦", x=0.14, y=0.70, w=0.26, h=0.025),
                OCRBlock(text="1小时前 北京 回复", x=0.14, y=0.73, w=0.22, h=0.02),
            ]
        return ScreenPerception(scene="XHS_NOTE_DETAIL", blocks=blocks, full_text=" | ".join(b.text for b in blocks))

    w = worker_registry.get_or_create(udid)
    with monkeypatch.context() as mp:
        mp.setattr(worker_mod, "analyze_screen", fake_analyze)
        res_other = await w.sync_visible_comments(auto_navigate=False)
        assert res_other["captured"] == 0
        assert res_other["new_count"] == 0

        drv.other_creator = False
        res_own = await w.sync_visible_comments(auto_navigate=False)
        # Only '小美' is unreplied; '薯薯王' already has '作者' reply -> new_count == 1
        assert res_own["new_count"] == 1
        assert res_own["note_title"] == "同一条短裙，配短靴还是长靴？"


@pytest.mark.asyncio
async def test_video_publish_upload_picker_and_wda_save_media(isolated_db, monkeypatch, tmp_path) -> None:
    """Verify video upload, ffmpeg cover extraction, video picker matching, and WDA saveMedia video payload."""
    import io
    import shutil
    import subprocess
    from pathlib import Path
    from PIL import Image, ImageDraw
    import httpx
    from backend.automation import publisher as pub_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.automation.photo_picker import parse_picker_xml, find_matching_cell
    from backend.core.device_manager import ManagedRuntime
    from backend.core.wda_client import WDAClient

    ffmpeg_bin = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    assert Path(ffmpeg_bin).exists(), "ffmpeg must be installed for video publishing tests"

    # 1. Generate a real 0.6s crimson MP4 clip and a dummy JPEG image
    vid_path = tmp_path / "demo_clip.mp4"
    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0xB22234:s=240x320:d=0.6",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(vid_path),
        ],
        capture_output=True,
        check=True,
    )
    assert proc.returncode == 0 and vid_path.exists()
    vid_bytes = vid_path.read_bytes()

    img_buf = io.BytesIO()
    Image.new("RGB", (200, 200), (40, 90, 200)).save(img_buf, format="JPEG")
    jpg_bytes = img_buf.getvalue()

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res_vdev = await client.post("/api/devices/virtual")
        assert res_vdev.status_code == 200
        v_udid = res_vdev.json()["data"]["udid"]
        try:
            # 2. Mixed video + image upload and >1 video upload must be rejected cleanly
            res_mix = await client.post(
                "/api/publish/upload",
                data={"title": "混传测试", "device_udid": v_udid, "mode": "draft"},
                files=[
                    ("files", ("demo.mp4", vid_bytes, "video/mp4")),
                    ("files", ("pic.jpg", jpg_bytes, "image/jpeg")),
                ],
            )
            assert res_mix.status_code == 400

            res_two_vids = await client.post(
                "/api/publish/upload",
                data={"title": "双视频测试", "device_udid": v_udid, "mode": "draft"},
                files=[
                    ("files", ("a.mp4", vid_bytes, "video/mp4")),
                    ("files", ("b.mp4", vid_bytes, "video/mp4")),
                ],
            )
            assert res_two_vids.status_code == 400

            # 3. Valid single video upload via /api/publish/upload
            res_up = await client.post(
                "/api/publish/upload",
                data={
                    "title": "酒红穿搭视频测试",
                    "content": "动态上身效果来了",
                    "tags": "AI穿搭,视频穿搭",
                    "device_udid": v_udid,
                    "mode": "draft",
                    "mark_ai_content": "true",
                    "respect_golden_window": "false",
                },
                files=[("files", ("outfit.mp4", vid_bytes, "video/mp4"))],
            )
            assert res_up.status_code == 200, res_up.text
            payload = res_up.json()
            assert "视频" in payload["message"]
            task_info = payload["tasks"][0]
            assert task_info["media_type"] == "video"
            assert task_info["media_urls"][0].endswith(".mp4")
            assert task_info["cover_url"].endswith("_cover.jpg")

            # Media serving returns video/mp4 and cover image/jpeg
            res_mp4 = await client.get(task_info["media_urls"][0])
            assert res_mp4.status_code == 200
            assert "video/mp4" in res_mp4.headers.get("content-type", "")
            res_cov = await client.get(task_info["cover_url"])
            assert res_cov.status_code == 200
            assert "image/jpeg" in res_cov.headers.get("content-type", "")

            # Execute queued task directly against virtual device driver
            await publish_manager._execute_task(task_info["id"])
            cur = (await client.get(f"/api/publish/tasks/{task_info['id']}")).json()
            assert cur["status"] == "completed"
            vdev = device_manager.get_runtime(v_udid).driver
            assert vdev.last_pushed_media_type == "video"
        finally:
            if "task_info" in locals() and task_info.get("media_urls"):
                key_dir = pub_mod.PUBLISH_MEDIA_DIR / task_info["media_urls"][0].split("/")[-2]
                shutil.rmtree(key_dir, ignore_errors=True)
            await device_manager.remove_virtual_device(v_udid)

    # 4. Picker parser & visual video cell matcher: ignore photo of same color, select video cell with duration badge
    # Synthesize picker screenshot with [0]=blue photo, [1]=crimson photo (distractor), [2]=crimson video with '0:01' badge
    picker_img = Image.new("RGB", (414, 896), (255, 255, 255))
    draw = ImageDraw.Draw(picker_img)
    cells_spec = [
        (2, 130, 134, 134, (40, 90, 200), False),
        (140, 130, 134, 134, (178, 34, 52), False),
        (278, 130, 134, 134, (178, 34, 52), True),
    ]
    cell_xmls: list[str] = []
    for idx, (cx, cy, cw, ch, col, is_vid) in enumerate(cells_spec):
        draw.rectangle([cx, cy, cx + cw, cy + ch], fill=col)
        if is_vid:
            draw.rectangle([cx + 76, cy + 104, cx + 128, cy + 126], fill=(20, 20, 20))
        extra = (
            f'<XCUIElementTypeStaticText type="XCUIElementTypeStaticText" name="0:01" label="0:01" value="0:01" visible="true" x="{cx + 80}" y="{cy + 106}" width="40" height="16"/>'
            if is_vid
            else ""
        )
        cell_xmls.append(
            f'<XCUIElementTypeCell type="XCUIElementTypeCell" index="{idx}" visible="true" x="{cx}" y="{cy}" width="{cw}" height="{ch}">'
            f'<XCUIElementTypeButton type="XCUIElementTypeButton" name="" value="" visible="true" x="{cx + cw - 30}" y="{cy + 5}" width="25" height="25"/>'
            f"{extra}</XCUIElementTypeCell>"
        )
    picker_xml = (
        '<XCUIElementTypeApplication type="XCUIElementTypeApplication" width="414" height="896">'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="全部" value="1" visible="true" x="30" y="92" width="48" height="24"/>'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="视频" value="0" visible="true" x="100" y="92" width="48" height="24"/>'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="照片" value="0" visible="true" x="170" y="92" width="48" height="24"/>'
        '<XCUIElementTypeCollectionView type="XCUIElementTypeCollectionView" visible="true" x="0" y="124" width="414" height="650">'
        f'{"".join(cell_xmls)}'
        "</XCUIElementTypeCollectionView>"
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="下一步" visible="true" x="290" y="820" width="90" height="40"/>'
        "</XCUIElementTypeApplication>"
    )
    layout = parse_picker_xml(picker_xml, 414, 896)
    assert layout is not None and layout.videos_tab_center is not None
    assert layout.cells[2].is_video is True and layout.cells[1].is_video is False

    resolved_paths, _ = await pub_mod.resolve_media_inputs([str(vid_path)], "vid_test_01", perturb=False)
    try:
        from backend.automation.photo_picker import compute_thumb_vector
        vecs = pub_mod._load_target_vectors(resolved_paths)
        assert len(vecs) == 1
        best_vid, _, _, _ = find_matching_cell(vecs, 0, layout, picker_img, media_kind="video")
        assert best_vid is not None and best_vid.index == 2
        with Image.open(resolved_paths[0].with_name("01_cover.jpg")) as cov_im:
            img_vecs = [compute_thumb_vector(cov_im, crop_square=True)]
        best_img, _, _, _ = find_matching_cell(img_vecs, 0, layout, picker_img, media_kind="image")
        assert best_img is not None and best_img.index == 1
    finally:
        shutil.rmtree(pub_mod.PUBLISH_MEDIA_DIR / "vid_test_01", ignore_errors=True)

    # 5. WDA save_media_to_photos sends mediaType='video' and gives clear message if old WDA rejects it
    sent_payloads: list[dict] = []

    class _FakeWDAClient(WDAClient):
        def __init__(self, fail_old: bool) -> None:
            super().__init__(8100, 9100)
            self.fail_old = fail_old

        async def _request(self, method: str, path: str, **kwargs):
            sent_payloads.append(kwargs.get("json", {}))
            req_obj = httpx.Request(method, f"http://127.0.0.1:8100{path}")
            if self.fail_old:
                return httpx.Response(400, request=req_obj, json={"value": {"message": "Failed to decode image from data"}})
            return httpx.Response(200, request=req_obj, json={"value": None})

    ok_wda = _FakeWDAClient(fail_old=False)
    await ok_wda.save_media_to_photos(vid_bytes, media_type="auto", filename="01.mp4")
    assert sent_payloads[0]["mediaType"] == "video"
    assert sent_payloads[0]["filename"] == "01.mp4"

    old_wda = _FakeWDAClient(fail_old=True)
    with pytest.raises(RuntimeError, match="Cmd\\+U"):
        await old_wda.save_media_to_photos(vid_bytes, media_type="video", filename="01.mp4")


@pytest.mark.asyncio
async def test_sync_quick_multiscreen_and_opportunistic_reconcile(isolated_db, monkeypatch) -> None:
    import io
    from PIL import Image
    import backend.automation.worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.automation.reply_engine import compute_comment_hash, compute_note_fingerprint
    from backend.core.device_manager import ManagedRuntime
    from backend.main import device_manager, worker_registry
    from backend.models.orm import Device, RepliedRecord

    udid = "quick-multi-udid-001"
    blank_img = Image.new("RGB", (414, 896), (245, 245, 245))
    buf = io.BytesIO()
    blank_img.save(buf, format="JPEG")
    shot_bytes = buf.getvalue()

    async with isolated_db() as db:
        db.add(Device(udid=udid, name="MultiPhone", alias="MultiPhone", status="online"))
        # Pre-seed an unsettled pending record (on screen 2) + dirty metadata/self-reply rows to verify cleanup
        db.add_all(
            [
                RepliedRecord(
                    device_udid=udid,
                    channel="comment",
                    note_fingerprint=compute_note_fingerprint("同一条短裙"),
                    note_title="同一条短裙",
                    user_name="薯薯王",
                    comment_hash=compute_comment_hash("薯薯王", "这个高个会好看"),
                    comment_text="这个高个会好看",
                    reply_text="",
                    status="pending",
                ),
                RepliedRecord(
                    device_udid=udid,
                    channel="comment",
                    note_fingerprint=compute_note_fingerprint("编辑于 3天前广东"),
                    note_title="编辑于 3天前广东 ① 含ai生成内容",
                    user_name="配长靴",
                    comment_hash=compute_comment_hash("配长靴", "4小时前 河北 回复 晓晚穿搭 作者"),
                    comment_text="4小时前 河北 回复 晓晚穿搭 作者",
                    reply_text="",
                    status="pending",
                ),
                RepliedRecord(
                    device_udid=udid,
                    channel="comment",
                    note_fingerprint=compute_note_fingerprint("冬日约会"),
                    note_title="冬日约会",
                    user_name="Mashimaro🐰",
                    comment_hash=compute_comment_hash("Mashimaro🐰", "买"),
                    comment_text="买",
                    reply_text="已私发同款清单宝子",
                    status="sent",
                ),
                RepliedRecord(
                    device_udid=udid,
                    channel="comment",
                    note_fingerprint=compute_note_fingerprint("冬日约会"),
                    note_title="冬日约会",
                    user_name="晓晚穿搭",
                    comment_hash=compute_comment_hash("晓晚穿搭", "已私发同款清单宝子"),
                    comment_text="已私发同款清单宝子",
                    reply_text="",
                    status="pending",
                ),
            ]
        )
        await db.commit()

    xml_screen_1 = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeStaticText value="收到的评论和@" visible="true" x="150" y="55" width="114" height="20"/>'
        '<XCUIElementTypeCell visible="true" x="0" y="100" width="414" height="170">'
        '<XCUIElementTypeStaticText value="小美" visible="true" x="65" y="118" width="60" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="140" width="90" height="16"/>'
        '<XCUIElementTypeTextView value="显瘦吗" visible="true" x="65" y="164" width="200" height="18"/>'
        '<XCUIElementTypeButton name="回复" visible="true" x="65" y="210" width="60" height="26"/>'
        "</XCUIElementTypeCell>"
        "</XCUIElementTypeApplication>"
    )
    xml_screen_2 = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeStaticText value="收到的评论和@" visible="true" x="150" y="55" width="114" height="20"/>'
        '<XCUIElementTypeCell visible="true" x="0" y="100" width="414" height="170">'
        '<XCUIElementTypeStaticText value="薯薯王" visible="true" x="65" y="118" width="60" height="18"/>'
        '<XCUIElementTypeStaticText value="评论了你的笔记" visible="true" x="65" y="140" width="90" height="16"/>'
        '<XCUIElementTypeTextView value="这个高个会好看" visible="true" x="65" y="164" width="200" height="18"/>'
        '<XCUIElementTypeButton name="回复" visible="true" x="65" y="210" width="60" height="26"/>'
        "</XCUIElementTypeCell>"
        "</XCUIElementTypeApplication>"
    )
    detail_blocks_xiaomei = [
        OCRBlock(text="同一条短裙，配短靴还是长靴？", x=0.1, y=0.23, w=0.6, h=0.04),
        OCRBlock(text="小美", x=0.1, y=0.48, w=0.2, h=0.03),
        OCRBlock(text="显瘦吗", x=0.1, y=0.52, w=0.4, h=0.03),
        OCRBlock(text="3天前 · 上海 回复", x=0.1, y=0.555, w=0.4, h=0.025),
        OCRBlock(text="路人丁", x=0.1, y=0.62, w=0.2, h=0.03),
        OCRBlock(text="求同款链接", x=0.1, y=0.66, w=0.4, h=0.03),
        OCRBlock(text="1天前 · 北京 回复", x=0.1, y=0.695, w=0.4, h=0.025),
    ]
    detail_blocks_shushuwang = [
        OCRBlock(text="同一条短裙，配短靴还是长靴？", x=0.1, y=0.23, w=0.6, h=0.04),
        OCRBlock(text="薯薯王", x=0.1, y=0.48, w=0.2, h=0.03),
        OCRBlock(text="这个高个会好看", x=0.1, y=0.52, w=0.4, h=0.03),
        OCRBlock(text="1小时前 · 广东 回复", x=0.1, y=0.555, w=0.4, h=0.025),
        OCRBlock(text="晓晚穿搭 作者", x=0.15, y=0.59, w=0.25, h=0.025),
        OCRBlock(text="小个子也好看", x=0.15, y=0.625, w=0.4, h=0.03),
    ]

    class _MultiScreenDriver:
        def __init__(self) -> None:
            self.screen_idx = 0
            self.in_detail = ""

        async def screenshot_bytes(self) -> bytes:
            return shot_bytes

        async def source_xml(self) -> str:
            if self.in_detail:
                return "<XCUIElementTypeApplication width='414' height='896'><XCUIElementTypeStaticText value='说点什么'/></XCUIElementTypeApplication>"
            return xml_screen_1 if self.screen_idx == 0 else xml_screen_2

        async def tap_norm(self, nx: float, ny: float) -> None:
            if self.in_detail:
                if nx < 0.2 and ny < 0.15:
                    self.in_detail = ""
                return
            self.in_detail = "小美" if self.screen_idx == 0 else "薯薯王"

        async def swipe_norm(self, x1: float, y1: float, x2: float, y2: float, duration_ms: int = 380) -> None:
            if not self.in_detail:
                self.screen_idx = min(self.screen_idx + 1, 2)

    async def fake_analyze(shot: bytes, xml: str = "") -> ScreenPerception:
        if "说点什么" in xml:
            blocks = detail_blocks_xiaomei if driver.in_detail == "小美" else detail_blocks_shushuwang
            return ScreenPerception(scene="XHS_NOTE_DETAIL", blocks=blocks, full_text="说点什么")
        return ScreenPerception(scene="XHS_COMMENT_NOTIFICATIONS", blocks=[], full_text="收到的评论和@")

    driver = _MultiScreenDriver()
    monkeypatch.setattr(worker_mod, "analyze_screen", fake_analyze)
    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid, connection_type="usb", wda_port=8101, mjpeg_port=9101, wda_ready=True, driver=driver
    )
    try:
        res = await worker_registry.get_or_create(udid).sync_visible_comments(
            auto_navigate=False, mode="quick", clean_dirty=True
        )
        assert res["captured"] == 2
        assert res["cleaned_count"] == 2
        async with isolated_db() as db:
            rows = list((await db.execute(select(RepliedRecord).where(RepliedRecord.device_udid == udid))).scalars().all())
        by_user = {r.user_name: r for r in rows}
        # Corrupted metadata row and self-reply leak were removed
        assert "配长靴" not in by_user
        assert "晓晚穿搭" not in by_user
        # Screen 2's 薯薯王 got promoted to sent/manual_phone via note-detail peek
        assert by_user["薯薯王"].status == "sent"
        assert by_user["薯薯王"].match_source == "manual_phone"
        # Screen 1's 小美 AND opportunistic sibling comment 路人丁 were saved under exact note title
        assert "小美" in by_user and by_user["小美"].note_title == "同一条短裙，配短靴还是长靴？"
        assert "路人丁" in by_user and by_user["路人丁"].comment_text == "求同款链接"
    finally:
        device_manager.runtimes.pop(udid, None)


@pytest.mark.asyncio
async def test_sync_full_profile_reconcile_and_foreign_prune(isolated_db, monkeypatch) -> None:
    import io
    from PIL import Image
    import backend.automation.worker as worker_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.automation.reply_engine import compute_comment_hash, compute_note_fingerprint
    from backend.core.device_manager import ManagedRuntime
    from backend.main import device_manager, worker_registry
    from backend.models.orm import Device, RepliedRecord

    udid = "full-profile-udid-002"
    blank_img = Image.new("RGB", (414, 896), (255, 255, 255))
    buf = io.BytesIO()
    blank_img.save(buf, format="JPEG")
    shot_bytes = buf.getvalue()

    async with isolated_db() as db:
        db.add(Device(udid=udid, name="FullPhone", alias="FullPhone", status="online"))
        db.add_all(
            [
                # Placeholder-titled pending row that should heal title AND status from XHS_PROFILE -> note detail
                RepliedRecord(
                    device_udid=udid,
                    channel="comment",
                    note_fingerprint=compute_note_fingerprint("未归类笔记 (112233)"),
                    note_title="未归类笔记 (112233)",
                    user_name="小七",
                    comment_hash=compute_comment_hash("小七", "好看"),
                    comment_text="好看",
                    reply_text="",
                    status="pending",
                ),
                # Pending row from a foreign creator's note that does not exist on user's profile
                RepliedRecord(
                    device_udid=udid,
                    channel="comment",
                    note_fingerprint=compute_note_fingerprint("Hi dark seal"),
                    note_title="Hi dark seal",
                    user_name="seal mood",
                    comment_hash=compute_comment_hash("seal mood", "黑暗海豹"),
                    comment_text="黑暗海豹",
                    reply_text="",
                    status="pending",
                ),
            ]
        )
        await db.commit()

    prof_xml = (
        '<XCUIElementTypeApplication x="0" y="0" width="414" height="896">'
        '<XCUIElementTypeStaticText value="编辑资料" visible="true" x="30" y="180" width="80" height="24"/>'
        '<XCUIElementTypeCell label="笔记" visible="true" x="10" y="230" width="190" height="320">'
        '<XCUIElementTypeImage visible="true" x="10" y="230" width="190" height="250"/>'
        '<XCUIElementTypeStaticText value="冬日约会穿什么" visible="true" x="16" y="490" width="170" height="36"/>'
        "</XCUIElementTypeCell>"
        "</XCUIElementTypeApplication>"
    )

    class _FullProfileDriver:
        def __init__(self) -> None:
            self.scene = "XHS_COMMENT_NOTIFICATIONS"

        async def screenshot_bytes(self) -> bytes:
            return shot_bytes

        async def source_xml(self) -> str:
            if self.scene == "XHS_PROFILE":
                return prof_xml
            if self.scene == "XHS_NOTE_DETAIL":
                return "<XCUIElementTypeApplication width='414' height='896'><XCUIElementTypeStaticText value='说点什么'/></XCUIElementTypeApplication>"
            return (
                '<XCUIElementTypeApplication width="414" height="896">'
                '<XCUIElementTypeButton name="我" visible="true" x="350" y="830" width="40" height="40"/>'
                "</XCUIElementTypeApplication>"
            )

        async def tap_norm(self, nx: float, ny: float) -> None:
            if self.scene == "XHS_COMMENT_NOTIFICATIONS":
                self.scene = "XHS_PROFILE"
            elif self.scene == "XHS_PROFILE":
                self.scene = "XHS_NOTE_DETAIL"
            elif self.scene == "XHS_NOTE_DETAIL" and nx < 0.2 and ny < 0.15:
                self.scene = "XHS_PROFILE"

        async def swipe_norm(self, *args, **kwargs) -> None:
            return None

    async def fake_analyze(shot: bytes, xml: str = "") -> ScreenPerception:
        if driver.scene == "XHS_PROFILE":
            return ScreenPerception(
                scene="XHS_PROFILE",
                blocks=[
                    OCRBlock(text="晓晚穿搭", x=0.15, y=0.10, w=0.3, h=0.04),
                    OCRBlock(text="小红书号：xhs123", x=0.15, y=0.15, w=0.3, h=0.02),
                ],
                full_text="编辑资料 晓晚穿搭",
            )
        if driver.scene == "XHS_NOTE_DETAIL":
            return ScreenPerception(
                scene="XHS_NOTE_DETAIL",
                blocks=[
                    OCRBlock(text="冬日约会穿什么", x=0.1, y=0.20, w=0.6, h=0.04),
                    OCRBlock(text="关闭评论区", x=0.70, y=0.40, w=0.2, h=0.03),
                    OCRBlock(text="小七", x=0.1, y=0.46, w=0.2, h=0.03),
                    OCRBlock(text="好看", x=0.1, y=0.495, w=0.2, h=0.03),
                    OCRBlock(text="1小时前 · 广东 回复", x=0.1, y=0.53, w=0.4, h=0.025),
                    OCRBlock(text="晓晚穿搭 作者", x=0.15, y=0.565, w=0.25, h=0.025),
                    OCRBlock(text="谢谢宝子", x=0.15, y=0.60, w=0.3, h=0.03),
                    OCRBlock(text="刚刚 · 广东 回复", x=0.15, y=0.635, w=0.35, h=0.025),
                    OCRBlock(text="豆安安", x=0.1, y=0.69, w=0.2, h=0.03),
                    OCRBlock(text="什么时候出同款", x=0.1, y=0.725, w=0.4, h=0.03),
                    OCRBlock(text="2小时前 · 广东 回复", x=0.1, y=0.76, w=0.4, h=0.025),
                ],
                full_text="冬日约会穿什么 关闭评论区 说点什么",
            )
        return ScreenPerception(scene="XHS_COMMENT_NOTIFICATIONS", blocks=[], full_text="收到的评论和@")

    driver = _FullProfileDriver()
    monkeypatch.setattr(worker_mod, "analyze_screen", fake_analyze)
    device_manager.runtimes[udid] = ManagedRuntime(
        udid=udid, connection_type="usb", wda_port=8101, mjpeg_port=9101, wda_ready=True, driver=driver
    )
    try:
        res = await worker_registry.get_or_create(udid).sync_visible_comments(
            auto_navigate=True, mode="full", clean_dirty=True
        )
        assert res["scene"] == "XHS_PROFILE"
        assert res["notes_scanned"] == 1
        assert res["cleaned_count"] == 1  # Foreign-creator note "Hi dark seal" pruned
        async with isolated_db() as db:
            rows = list((await db.execute(select(RepliedRecord).where(RepliedRecord.device_udid == udid))).scalars().all())
        by_user = {r.user_name: r for r in rows}
        assert "seal mood" not in by_user
        assert by_user["小七"].status == "sent"
        assert by_user["小七"].note_title == "冬日约会穿什么"
        assert by_user["小七"].match_source == "manual_phone"
        assert by_user["豆安安"].status == "pending"
        assert by_user["豆安安"].note_title == "冬日约会穿什么"
    finally:
        device_manager.runtimes.pop(udid, None)


@pytest.mark.asyncio
async def test_interactions_clean_dirty_and_delete_endpoints(isolated_db) -> None:
    from httpx import ASGITransport, AsyncClient
    from backend.automation.reply_engine import compute_comment_hash, compute_note_fingerprint
    from backend.main import app
    from backend.models.orm import RepliedRecord

    fp_keep = compute_note_fingerprint("保留笔记")
    fp_group = compute_note_fingerprint("批量删除笔记")
    async with isolated_db() as db:
        r_single = RepliedRecord(
            device_udid="dev-del",
            channel="comment",
            note_fingerprint=fp_keep,
            note_title="保留笔记",
            user_name="粉丝甲",
            comment_hash=compute_comment_hash("粉丝甲", "求链接"),
            comment_text="求链接",
            status="pending",
        )
        r_dirty = RepliedRecord(
            device_udid="dev-del",
            channel="comment",
            note_fingerprint=compute_note_fingerprint("编辑于 2天前"),
            note_title="编辑于 2天前",
            user_name="错乱",
            comment_hash=compute_comment_hash("错乱", "1小时前 上海 回复 博主 作者"),
            comment_text="1小时前 上海 回复 博主 作者",
            status="pending",
        )
        r_grp1 = RepliedRecord(
            device_udid="dev-del",
            channel="comment",
            note_fingerprint=fp_group,
            note_title="批量删除笔记",
            user_name="乙",
            comment_hash=compute_comment_hash("乙", "好看"),
            comment_text="好看",
            status="pending",
        )
        r_grp2 = RepliedRecord(
            device_udid="dev-del",
            channel="comment",
            note_fingerprint=fp_group,
            note_title="批量删除笔记",
            user_name="丙",
            comment_hash=compute_comment_hash("丙", "真不错"),
            comment_text="真不错",
            status="sent",
            reply_text="谢谢",
        )
        db.add_all([r_single, r_dirty, r_grp1, r_grp2])
        await db.commit()
        single_id = r_single.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_clean = await client.post("/api/interactions/clean-dirty", json={"device_udid": "dev-del"})
        assert res_clean.status_code == 200
        assert res_clean.json()["cleaned_count"] == 1

        res_del_one = await client.delete(f"/api/interactions/{single_id}")
        assert res_del_one.status_code == 200
        assert (await client.delete(f"/api/interactions/{single_id}")).status_code == 404

        res_del_grp = await client.delete(f"/api/interactions/notes/{fp_group}?device_udid=dev-del")
        assert res_del_grp.status_code == 200
        assert res_del_grp.json()["deleted_count"] == 2
        assert (await client.delete(f"/api/interactions/notes/{fp_group}?device_udid=dev-del")).status_code == 404


@pytest.mark.asyncio
async def test_parse_note_detail_filters_chrome_headers_pinned_badge_and_author_like(isolated_db) -> None:
    from backend.automation.ocr_perception import OCRBlock, parse_note_detail_comments
    from backend.automation.reply_engine import (
        cleanup_dirty_comment_records,
        compute_comment_hash,
        compute_note_fingerprint,
    )
    from backend.models.orm import RepliedRecord

    # Reproduce real XHS note-detail layout: header metrics ('赞和收藏 176', '评论9=', '有话要说，快来评论')
    # right above a pinned ('置顶评论') already-replied comment, plus an unreplied comment with '作者赞过'.
    blocks = [
        OCRBlock(text="同一条短裙，配短靴还是长靴？", x=0.05, y=0.22, w=0.65, h=0.04),
        OCRBlock(text="赞和收藏 176", x=0.05, y=0.35, w=0.25, h=0.025),
        OCRBlock(text="评论9=", x=0.05, y=0.385, w=0.18, h=0.025),
        OCRBlock(text="有话要说，快来评论", x=0.10, y=0.42, w=0.42, h=0.03),
        OCRBlock(text="置顶评论", x=0.08, y=0.46, w=0.14, h=0.022),
        OCRBlock(text="薯薯王", x=0.08, y=0.49, w=0.15, h=0.025),
        OCRBlock(text="长裙配短靴，短裙配长靴", x=0.08, y=0.525, w=0.45, h=0.028),
        OCRBlock(text="2小时前 · 广东 回复", x=0.08, y=0.56, w=0.32, h=0.022),
        OCRBlock(text="晓晚穿搭 作者", x=0.14, y=0.595, w=0.24, h=0.024),
        OCRBlock(text="对呀姐妹", x=0.14, y=0.628, w=0.20, h=0.026),
        OCRBlock(text="刚刚 · 广东 回复", x=0.14, y=0.66, w=0.28, h=0.022),
        OCRBlock(text="小女人,", x=0.08, y=0.71, w=0.15, h=0.025),
        OCRBlock(text="恩德，穿啥短裙能搭配长靴", x=0.08, y=0.745, w=0.45, h=0.028),
        OCRBlock(text="作者赞过", x=0.08, y=0.775, w=0.14, h=0.022),
        OCRBlock(text="3小时前 · 北京 回复", x=0.08, y=0.805, w=0.32, h=0.022),
    ]
    items = parse_note_detail_comments(blocks)
    assert len(items) == 2
    assert items[0]["user_name"] == "薯薯王"
    assert items[0]["comment_text"] == "长裙配短靴，短裙配长靴"
    assert items[0]["already_replied"] is True
    assert items[1]["user_name"] == "小女人,"
    assert items[1]["comment_text"] == "恩德，穿啥短裙能搭配长靴"
    # '作者赞过' must not be confused with an author text reply
    assert items[1]["already_replied"] is False

    # Cleanup removes legacy UI-chrome rows even when pinned artifact was saved as 'sent'
    fp = compute_note_fingerprint("同一条短裙，配短靴还是长靴？")
    async with isolated_db() as db:
        db.add_all(
            [
                RepliedRecord(
                    device_udid="dev-chrome",
                    channel="comment",
                    note_fingerprint=fp,
                    note_title="同一条短裙，配短靴还是长靴？",
                    user_name="薯薯王",
                    comment_hash=compute_comment_hash("薯薯王", "长裙配短靴，短裙配长靴"),
                    comment_text="长裙配短靴，短裙配长靴",
                    status="sent",
                    match_source="manual_phone",
                ),
                RepliedRecord(
                    device_udid="dev-chrome",
                    channel="comment",
                    note_fingerprint=fp,
                    note_title="同一条短裙，配短靴还是长靴？",
                    user_name="赞和收藏 176",
                    comment_hash=compute_comment_hash("赞和收藏 176", "评论9= 有话要说，快来评论 薯薯王 长裙配短靴，短裙配长靴"),
                    comment_text="评论9= 有话要说，快来评论 薯薯王 长裙配短靴，短裙配长靴",
                    status="pending",
                ),
                RepliedRecord(
                    device_udid="dev-chrome",
                    channel="comment",
                    note_fingerprint=fp,
                    note_title="同一条短裙，配短靴还是长靴？",
                    user_name="置顶评论",
                    comment_hash=compute_comment_hash("置顶评论", "小女人， 配长靴"),
                    comment_text="小女人， 配长靴",
                    status="sent",
                    match_source="manual_phone",
                ),
            ]
        )
        await db.commit()
        cleaned = await cleanup_dirty_comment_records(db, device_udid="dev-chrome")
        assert cleaned == 2
        rows = list((await db.execute(select(RepliedRecord).where(RepliedRecord.device_udid == "dev-chrome"))).scalars().all())
        assert [r.user_name for r in rows] == ["薯薯王"]


@pytest.mark.asyncio
async def test_multidevice_interactions_isolation_and_concurrent_sync(isolated_db, monkeypatch) -> None:
    import asyncio
    import time
    from httpx import ASGITransport, AsyncClient
    from backend.automation.reply_engine import compute_comment_hash, compute_note_fingerprint
    from backend.core.device_manager import ManagedRuntime
    from backend.main import app, device_manager, worker_registry
    from backend.models.orm import RepliedRecord

    shared_title = "秋冬短裙穿搭指南"
    fp = compute_note_fingerprint(shared_title)
    async with isolated_db() as db:
        db.add_all(
            [
                RepliedRecord(
                    device_udid="dev-multi-a",
                    channel="comment",
                    note_fingerprint=fp,
                    note_title=shared_title,
                    user_name="粉丝A",
                    comment_hash=compute_comment_hash("粉丝A", "A机评论"),
                    comment_text="A机评论",
                    status="pending",
                ),
                RepliedRecord(
                    device_udid="dev-multi-b",
                    channel="comment",
                    note_fingerprint=fp,
                    note_title=shared_title,
                    user_name="粉丝B",
                    comment_hash=compute_comment_hash("粉丝B", "B机评论"),
                    comment_text="B机评论",
                    status="sent",
                    reply_text="B机已回",
                ),
            ]
        )
        await db.commit()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Same note title on two different devices must appear as two distinct groups
        groups = (await client.get("/api/interactions/notes")).json()
        matched = [g for g in groups if g["note_fingerprint"] == fp]
        assert len(matched) == 2
        assert {g["device_udid"] for g in matched} == {"dev-multi-a", "dev-multi-b"}

        # 2. Deleting note group scoped to dev-multi-a must leave dev-multi-b intact
        del_res = await client.delete(f"/api/interactions/notes/{fp}?device_udid=dev-multi-a")
        assert del_res.status_code == 200
        assert del_res.json()["deleted_count"] == 1
        after = [g for g in (await client.get("/api/interactions/notes")).json() if g["note_fingerprint"] == fp]
        assert len(after) == 1
        assert after[0]["device_udid"] == "dev-multi-b"

        # 3. Multi-device sync runs concurrently via asyncio.gather and aggregates counts
        monkeypatch.setattr(
            device_manager,
            "runtimes",
            {
                "dev-multi-a": ManagedRuntime(
                    udid="dev-multi-a", connection_type="usb", wda_port=8110, mjpeg_port=9110, wda_ready=True, driver=object()
                ),
                "dev-multi-b": ManagedRuntime(
                    udid="dev-multi-b", connection_type="usb", wda_port=8111, mjpeg_port=9111, wda_ready=True, driver=object()
                ),
            },
        )

        async def _fake_sync(self, *, auto_navigate: bool = True, mode: str = "quick", clean_dirty: bool = True):
            await asyncio.sleep(0.25)
            return {
                "scene": "XHS_PROFILE" if mode == "full" else "XHS_COMMENT_NOTIFICATIONS",
                "scene_label": "个人主页笔记全量对账" if mode == "full" else "收到的评论和@",
                "notes_scanned": 2 if mode == "full" else 0,
                "captured": 3,
                "new_count": 1,
                "cleaned_count": 1,
            }

        monkeypatch.setattr(type(worker_registry.get_or_create("dev-multi-a")), "sync_visible_comments", _fake_sync)
        try:
            t0 = time.monotonic()
            sync_res = await client.post("/api/interactions/sync", json={"device_udid": "", "mode": "full"})
            elapsed = time.monotonic() - t0
            assert sync_res.status_code == 200
            body = sync_res.json()
            assert body["notes_scanned"] == 4
            assert body["captured"] == 6
            assert body["new_count"] == 2
            assert body["cleaned_count"] == 2
            assert len(body["device_results"]) == 2
            assert "并发同步 2 台设备" in body["message"]
            # Two 0.25s tasks running concurrently must finish well under 0.45s
            assert elapsed < 0.45
        finally:
            device_manager.runtimes.pop("dev-multi-a", None)
            device_manager.runtimes.pop("dev-multi-b", None)


@pytest.mark.asyncio
async def test_anti_idle_watchdog_swipe_guard_and_captcha_lockout(isolated_db, monkeypatch, tmp_path) -> None:
    from datetime import datetime, timedelta, timezone
    import httpx
    from PIL import Image
    from backend.automation.daily_rhythm import DeviceRhythmPlan, exit_xhs_to_home_safe
    from backend.config import XHS_BUNDLE_ID
    from backend.core.device_manager import ManagedRuntime
    from backend.core.wda_client import WDAClient
    from backend.main import device_manager, publish_manager
    rhythm_coordinator = publish_manager.rhythm
    from backend.models.orm import AppSetting, Device, PublishTask

    # 1. WDAClient.swipe_norm automatically converts accidental float-seconds (e.g. 0.45) to milliseconds
    captured_actions: list[dict] = []

    class _FakeSwipeWDA(WDAClient):
        def __init__(self) -> None:
            super().__init__(8199, 9199)
            self._screen_size = (414, 896)
            self._session_id = "sess-1"

        async def _session_request(self, method: str, path: str, **kwargs):
            captured_actions.append(kwargs.get("json", {}))
            req = httpx.Request(method, f"http://127.0.0.1:8199{path}")
            return httpx.Response(200, request=req, json={"value": None})

        async def _request(self, method: str, path: str, **kwargs):
            req = httpx.Request(method, f"http://127.0.0.1:8199{path}")
            if path == "/wda/activeAppInfo":
                return httpx.Response(200, request=req, json={"value": {"bundleId": XHS_BUNDLE_ID}})
            return httpx.Response(200, request=req, json={"value": None})

    wda = _FakeSwipeWDA()
    await wda.swipe_norm(0.5, 0.78, 0.5, 0.28, 0.45, bezier=False)
    assert captured_actions[0]["duration"] == pytest.approx(0.45, rel=0.05)
    assert await wda.active_app_bundle_id() == XHS_BUNDLE_ID

    # 2. Idle foreground watchdog: daytime 2-min grace -> press_home; curfew -> immediate press_home + terminate
    class _WatchdogDriver:
        def __init__(self) -> None:
            self.active_bundle = XHS_BUNDLE_ID
            self.home_calls = 0
            self.terminate_calls = 0

        async def active_app_bundle_id(self) -> str:
            return self.active_bundle

        async def press_home(self) -> None:
            self.home_calls += 1
            self.active_bundle = "com.apple.springboard"

        async def terminate_app(self, bundle_id: str = XHS_BUNDLE_ID) -> None:
            self.terminate_calls += 1

    wd_udid = "watchdog-udid-001"
    wd_drv = _WatchdogDriver()
    rt_wd = ManagedRuntime(
        udid=wd_udid, connection_type="usb", wda_port=8120, mjpeg_port=9120, wda_ready=True, driver=wd_drv
    )
    setting = AppSetting(id=1, daily_rhythm_enabled=True, curfew_start="00:00", curfew_end="10:00")
    plan = DeviceRhythmPlan(udid=wd_udid, stage="resting")

    # First daytime check starts grace timer (no immediate kick)
    kicked1 = await rhythm_coordinator._enforce_idle_foreground_watchdog(
        udid=wd_udid, rt=rt_wd, plan=plan, setting=setting, in_curfew=False, max_idle_seconds=120
    )
    assert kicked1 is False
    assert plan.idle_xhs_detected_at is not None
    assert wd_drv.home_calls == 0

    # After 2+ minutes of idle foreground XHS, watchdog automatically presses Home
    plan.idle_xhs_detected_at = datetime.now(timezone.utc) - timedelta(seconds=130)
    kicked2 = await rhythm_coordinator._enforce_idle_foreground_watchdog(
        udid=wd_udid, rt=rt_wd, plan=plan, setting=setting, in_curfew=False, max_idle_seconds=120
    )
    assert kicked2 is True
    assert wd_drv.home_calls == 1

    # During curfew, re-opened XHS is immediately returned Home AND terminated
    wd_drv.active_bundle = XHS_BUNDLE_ID
    kicked3 = await rhythm_coordinator._enforce_idle_foreground_watchdog(
        udid=wd_udid, rt=rt_wd, plan=plan, setting=setting, in_curfew=True
    )
    assert kicked3 is True
    assert wd_drv.home_calls == 2
    assert wd_drv.terminate_calls >= 1

    # 3. PublishManager CAPTCHA_BLOCK locks Device.status = paused_captcha; normal failure returns Home
    pub_udid = "pub-risk-udid-002"
    img_file = tmp_path / "pub_test.jpg"
    Image.new("RGB", (200, 200), (120, 140, 180)).save(img_file)

    class _PubDriver:
        def __init__(self) -> None:
            self.home_calls = 0

        async def save_media_to_photos(self, *args, **kwargs) -> None:
            return None

        async def press_home(self) -> None:
            self.home_calls += 1

        async def terminate_app(self, bundle_id: str = XHS_BUNDLE_ID) -> None:
            return None

    pub_drv = _PubDriver()
    async with isolated_db() as db:
        db.add(Device(udid=pub_udid, name="PubRiskPhone", alias="PubRiskPhone", status="online"))
        t_cap = PublishTask(
            device_udid=pub_udid,
            title="风控测试笔记",
            content="测试正文",
            tags_json="[]",
            media_paths_json=f'["{img_file}"]',
            mode="publish",
            status="queued",
        )
        t_fail = PublishTask(
            device_udid=pub_udid,
            title="失败退回测试",
            content="测试正文",
            tags_json="[]",
            media_paths_json=f'["{img_file}"]',
            mode="publish",
            status="queued",
        )
        db.add_all([t_cap, t_fail])
        await db.commit()
        cap_id, fail_id = t_cap.id, t_fail.id

    device_manager.runtimes[pub_udid] = ManagedRuntime(
        udid=pub_udid, connection_type="usb", wda_port=8121, mjpeg_port=9121, wda_ready=True, driver=pub_drv
    )
    try:
        # 3a. CAPTCHA_BLOCK must lock Device.status to paused_captcha
        async def _fake_pub_captcha(*args, **kwargs):
            return False, "CAPTCHA_BLOCK"

        monkeypatch.setattr(publish_manager, "_execute_real_xhs_publish", _fake_pub_captcha)
        await publish_manager._execute_task(cap_id)
        async with isolated_db() as db:
            dev_after = await db.get(Device, pub_udid)
            assert dev_after is not None and dev_after.status == "paused_captcha"
        assert device_manager.runtimes[pub_udid].monitor_stage == "paused_captcha"

        # 3b. Normal publish failure must press Home so XHS doesn't sit on editor page
        async def _fake_pub_fail(*args, **kwargs):
            return False, "模拟发布失败"

        monkeypatch.setattr(publish_manager, "_execute_real_xhs_publish", _fake_pub_fail)
        await publish_manager._execute_task(fail_id)
        assert pub_drv.home_calls >= 1
    finally:
        device_manager.runtimes.pop(pub_udid, None)

    # 4. exit_xhs_to_home_safe works gracefully on drivers without press_home
    assert await exit_xhs_to_home_safe(object()) is False


@pytest.mark.asyncio
async def test_user_simulator_blocks_blind_taps_numeric_noise_and_non_feed_scenes(isolated_db, monkeypatch) -> None:
    import backend.automation.user_simulator as sim_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.automation.user_simulator import BrowseSessionState, _is_non_title_feed_noise
    from backend.config import XHS_BUNDLE_ID
    from backend.main import publish_manager

    sim = publish_manager.user_sim

    # 1. Numeric/like-count/timestamp noise must be rejected; real note titles kept
    assert _is_non_title_feed_noise("1590") is True
    assert _is_non_title_feed_noise("1.2万") is True
    assert _is_non_title_feed_noise("3天前") is True
    assert _is_non_title_feed_noise("综合") is True
    assert _is_non_title_feed_noise("冬日大衣显瘦穿搭指南") is False

    # 2. _pick_feed_card returns None (never blind coordinates) when only noise/empty blocks exist
    noise_blocks = [
        OCRBlock(text="1590", x=0.35, y=0.55, w=0.10, h=0.03),
        OCRBlock(text="2小时前", x=0.15, y=0.60, w=0.15, h=0.03),
        OCRBlock(text="综合", x=0.20, y=0.30, w=0.10, h=0.03),
    ]
    assert sim._pick_feed_card(noise_blocks, set(), ["穿搭"]) is None
    assert sim._pick_feed_card([], set(), None) is None

    # 3. _hunt_and_pick_card refuses to tap on non-feed OTHER scene & recovers when app drifts out of XHS
    class _GuardDriver:
        def __init__(self) -> None:
            self.active_bundle = "com.apple.springboard"
            self.launches = 0
            self.taps = 0

        async def active_app_bundle_id(self) -> str:
            return self.active_bundle

        async def launch_app(self, bundle_id: str = XHS_BUNDLE_ID) -> None:
            self.launches += 1
            self.active_bundle = bundle_id

        async def tap_norm(self, nx: float, ny: float) -> None:
            self.taps += 1

        async def swipe_norm(self, *args, **kwargs) -> None:
            return None

    from datetime import datetime, timedelta, timezone

    drv = _GuardDriver()
    now_dt = datetime.now(timezone.utc)
    state = BrowseSessionState(
        udid="guard-udid",
        duration_seconds=30,
        keyword="穿搭",
        min_stay_sec=5,
        max_stay_sec=10,
        visit_creator_profiles=False,
        switch_content_modes=False,
        auto_resume_worker=False,
        started_at=now_dt,
        ends_at=now_dt + timedelta(seconds=30),
        rule_mode="search",
        keywords_pool=["穿搭"],
        drift_repairs_count=3,
        running=True,
        deadline_monotonic=1e12,
    )

    async def _fake_check_other(driver):
        return ScreenPerception(scene="OTHER", blocks=[], full_text="加载中"), b""

    monkeypatch.setattr(sim_mod, "check_screen_safe", _fake_check_other)
    picked = await sim._hunt_and_pick_card(state, drv, set(), is_virtual=False, pre_perc=None)
    assert picked is None
    # Recovered XHS back to foreground once when it saw springboard
    assert drv.launches == 1
    assert any(ev["kind"] == "scene_skip" for ev in state.audit_timeline)

    # 4. _apply_home_channel_and_category on XHS_COMMENT_NOTIFICATIONS must tap top-left back (<)
    #    and MUST NOT horizontally swipe at y=0.155 (which would swipe open '不再通知 / 删除')!
    class _SubpageDriver:
        def __init__(self) -> None:
            self.taps: list[tuple[float, float]] = []
            self.swipes: list[tuple[float, float, float, float]] = []

        async def active_app_bundle_id(self) -> str:
            return XHS_BUNDLE_ID

        async def tap_norm(self, nx: float, ny: float) -> None:
            self.taps.append((nx, ny))

        async def swipe_norm(self, fx: float, fy: float, tx: float, ty: float, **kwargs) -> None:
            self.swipes.append((fx, fy, tx, ty))

    sub_drv = _SubpageDriver()
    sub_state = BrowseSessionState(
        udid="subpage-udid",
        duration_seconds=30,
        keyword="",
        min_stay_sec=5,
        max_stay_sec=10,
        visit_creator_profiles=False,
        switch_content_modes=False,
        auto_resume_worker=False,
        started_at=now_dt,
        ends_at=now_dt + timedelta(seconds=30),
        rule_mode="discover_category",
        content_category="穿搭",
        running=True,
        deadline_monotonic=1e12,
    )

    async def _fake_check_noti(driver):
        return (
            ScreenPerception(
                scene="XHS_COMMENT_NOTIFICATIONS",
                blocks=[
                    OCRBlock(text="<", x=0.05, y=0.06, w=0.05, h=0.03),
                    OCRBlock(text="收到的评论和@", x=0.35, y=0.06, w=0.30, h=0.03),
                ],
                full_text="收到的评论和@",
            ),
            b"",
        )

    monkeypatch.setattr(sim_mod, "check_screen_safe", _fake_check_noti)
    ok_home, _, _ = await sim._apply_home_channel_and_category(sub_drv, sub_state, is_virtual=False)
    assert ok_home is False
    # Every tap must be top-left back (<), NEVER bottom-left (0.10, 0.95) or top-center (0.45, 0.075)
    assert sub_drv.taps and all(nx < 0.15 and ny < 0.15 for nx, ny in sub_drv.taps)
    # Zero horizontal swipes that would expose '不再通知 / 删除'
    assert sub_drv.swipes == []


@pytest.mark.asyncio
async def test_hybrid_xml_feed_parser_popup_dismiss_and_som_vlm_self_heal(isolated_db, monkeypatch) -> None:
    import io
    from datetime import datetime, timedelta, timezone
    import httpx
    from PIL import Image
    import backend.automation.som_agent as som_mod
    import backend.automation.user_simulator as sim_mod
    from backend.automation.ocr_perception import (
        ScreenPerception,
        analyze_screen,
        extract_xml_interactive_elements,
        parse_xml_feed_ui,
    )
    from backend.automation.som_agent import consult_som_vlm, render_audit_tap_marker, render_som_image
    from backend.automation.user_simulator import BrowseSessionState
    from backend.config import XHS_BUNDLE_ID
    from backend.main import publish_manager
    from backend.models.orm import AppSetting

    # 1. Native WDA XML detects SpringBoard -> IOS_HOME (never confused with note detail!)
    sb_xml = '<XCUIElementTypeApplication name="SpringBoard" bundleId="com.apple.springboard" width="414" height="896"/>'
    im = Image.new("RGB", (414, 896), (30, 30, 36))
    buf = io.BytesIO()
    im.save(buf, format="JPEG")
    jpg_bytes = buf.getvalue()
    perc_sb = await analyze_screen(jpg_bytes, sb_xml)
    assert perc_sb.scene == "IOS_HOME"

    # 2. Native WDA XML parses XHS_HOME_FEED tabs, category chips, popup dismiss, and feed cards (filtering ads!)
    home_xml = (
        '<XCUIElementTypeApplication name="小红书" width="414" height="896">'
        '<XCUIElementTypeButton name="关注" label="关注" visible="true" selected="false" x="100" y="55" width="44" height="28"/>'
        '<XCUIElementTypeButton name="发现" label="发现" visible="true" selected="true" x="185" y="55" width="44" height="28"/>'
        '<XCUIElementTypeButton name="search_btn" label="搜索" visible="true" x="360" y="55" width="36" height="28"/>'
        '<XCUIElementTypeButton name="穿搭" label="穿搭" visible="true" selected="false" x="120" y="110" width="48" height="26"/>'
        '<XCUIElementTypeButton name="all_channel" label="全部频道" visible="true" x="372" y="110" width="32" height="26"/>'
        '<XCUIElementTypeCell visible="true" x="6" y="160" width="196" height="280">'
        '<XCUIElementTypeStaticText value="冬日显瘦大衣穿搭合集" visible="true" x="14" y="370" width="180" height="36"/>'
        '<XCUIElementTypeStaticText value="1590" visible="true" x="150" y="415" width="40" height="16"/>'
        "</XCUIElementTypeCell>"
        '<XCUIElementTypeCell visible="true" x="212" y="160" width="196" height="280">'
        '<XCUIElementTypeStaticText value="限时领券立即购买广告" visible="true" x="220" y="370" width="180" height="36"/>'
        "</XCUIElementTypeCell>"
        '<XCUIElementTypeTabBar visible="true" x="0" y="810" width="414" height="86">'
        '<XCUIElementTypeButton name="首页" label="首页" visible="true" x="10" y="818" width="70" height="44"/>'
        '<XCUIElementTypeButton name="消息" label="消息" visible="true" x="250" y="818" width="70" height="44"/>'
        '<XCUIElementTypeButton name="我" label="我" visible="true" x="334" y="818" width="70" height="44"/>'
        "</XCUIElementTypeTabBar>"
        "</XCUIElementTypeApplication>"
    )
    feed_ui = parse_xml_feed_ui(home_xml)
    assert feed_ui["tab_bar"]["首页"][1] > 0.85
    assert feed_ui["top_channels"]["发现"]["selected"] is True
    assert any(c["label"] == "穿搭" for c in feed_ui["category_chips"])
    assert feed_ui["category_expand_btn"] is not None
    assert len(feed_ui["feed_cards"]) == 2
    assert feed_ui["feed_cards"][0]["is_ad"] is False
    assert feed_ui["feed_cards"][1]["is_ad"] is True

    # XML-first card picker chooses the real non-ad card in upper cover zone (not bottom like count 1590)
    sim = publish_manager.user_sim
    picked = sim._pick_feed_card([], set(), ["穿搭"], source_xml=home_xml)
    assert picked is not None
    cx, cy, snippet, kw_matched, used_fallback, clean_match = picked
    assert "冬日显瘦大衣" in snippet
    assert kw_matched is True and used_fallback is False and clean_match is True
    assert 0.25 <= cy <= 0.35

    # 3. Popup XML auto-dismiss + Set-of-Mark (SoM) image & VLM self-healing
    popup_xml = (
        '<XCUIElementTypeApplication name="小红书" width="414" height="896">'
        '<XCUIElementTypeAlert visible="true" x="50" y="300" width="314" height="240">'
        '<XCUIElementTypeStaticText value="青少年模式提醒" visible="true" x="100" y="340" width="214" height="30"/>'
        '<XCUIElementTypeButton name="我知道了" label="我知道了" visible="true" x="120" y="460" width="174" height="42"/>'
        "</XCUIElementTypeAlert>"
        "</XCUIElementTypeApplication>"
    )
    popup_ui = parse_xml_feed_ui(popup_xml)
    assert popup_ui["popup_dismiss_btn"] is not None
    assert popup_ui["popup_dismiss_btn"]["label"] == "我知道了"

    elements = extract_xml_interactive_elements(popup_xml)
    assert len(elements) == 1 and elements[0]["id"] == 1
    som_img = render_som_image(jpg_bytes, elements)
    assert len(som_img) > 100
    marked_img = render_audit_tap_marker(jpg_bytes, 0.5, 0.5, label="我知道了", source="SoM#1")
    assert len(marked_img) > 100

    # Mock VLM returning structured JSON selecting element #1
    async def _fake_post(client, endpoint, headers, payload):
        req = httpx.Request("POST", endpoint)
        return httpx.Response(
            200,
            request=req,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"page_type":"popup_overlay","on_target":false,"action":"tap","element_id":1,"reason":"关闭青少年模式弹窗"}'
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(som_mod, "_post_chat_completions", _fake_post)
    setting = AppSetting(
        id=1, ai_enabled=True, ai_use_vision=True, ai_base_url="https://api.openai.com/v1", ai_api_key="sk-test", ai_model="gpt-4o"
    )
    decision = await consult_som_vlm(
        setting=setting,
        shot_bytes=jpg_bytes,
        elements=elements,
        goal="回到小红书首页发现页",
        current_scene="OTHER",
    )
    assert decision is not None
    assert decision["action"] == "tap"
    assert decision["element_id"] == 1
    assert decision["target_label"] == "我知道了"

    # End-to-end _try_som_self_heal taps the resolved element #1 and records som_vlm_heal event
    class _HealDriver:
        def __init__(self) -> None:
            self.taps: list[tuple[float, float]] = []

        async def tap_norm(self, nx: float, ny: float) -> None:
            self.taps.append((nx, ny))

    h_drv = _HealDriver()
    now_dt = datetime.now(timezone.utc)
    h_state = BrowseSessionState(
        udid="som-udid",
        duration_seconds=30,
        keyword="",
        min_stay_sec=5,
        max_stay_sec=10,
        visit_creator_profiles=False,
        switch_content_modes=False,
        auto_resume_worker=False,
        started_at=now_dt,
        ends_at=now_dt + timedelta(seconds=30),
        rule_mode="discover_category",
        content_category="穿搭",
        running=True,
        deadline_monotonic=1e12,
        setting_ref=setting,
    )

    async def _fake_after_heal(driver):
        return ScreenPerception(scene="XHS_HOME_FEED", blocks=[], full_text="发现", source_xml=home_xml), jpg_bytes

    monkeypatch.setattr(sim_mod, "check_screen_safe", _fake_after_heal)
    healed, new_perc, _ = await sim._try_som_self_heal(
        h_drv,
        h_state,
        ScreenPerception(scene="OTHER", blocks=[], full_text="青少年模式提醒", source_xml=popup_xml),
        jpg_bytes,
        "关闭弹窗回到首页",
        is_virtual=False,
    )
    assert healed is True
    assert new_perc.scene == "XHS_HOME_FEED"
    assert len(h_drv.taps) == 1
    assert h_state.som_calls_count == 1
    assert any(ev["kind"] == "som_vlm_heal" for ev in h_state.audit_timeline)


@pytest.mark.asyncio
async def test_video_picker_frame0_matching_duration_filter_and_video_tab_first(isolated_db, monkeypatch, tmp_path) -> None:
    import io
    import shutil
    import subprocess
    from pathlib import Path
    from PIL import Image, ImageDraw
    import backend.automation.publisher as pub_mod
    from backend.automation.ocr_perception import ScreenPerception
    from backend.automation.photo_picker import find_matching_cell, parse_picker_xml
    from backend.main import publish_manager

    # 1. Create a real 2-second test MP4 whose frame 0 (blue top / black bottom) differs completely from t=0.3s (orange)
    ffmpeg_bin = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not Path(ffmpeg_bin).exists():
        pytest.skip("ffmpeg not available")
    f0_img = Image.new("RGB", (320, 320), (160, 170, 180))
    ImageDraw.Draw(f0_img).rectangle([0, 180, 320, 320], fill=(15, 10, 12))
    f1_img = Image.new("RGB", (320, 320), (235, 150, 90))
    f0_p = tmp_path / "src_f0.png"
    f1_p = tmp_path / "src_f1.png"
    f0_img.save(f0_p)
    f1_img.save(f1_p)
    vid_p = tmp_path / "01.mp4"
    # Concatenate 0.2s of f0 + 1.8s of f1 -> total 2.0s video with distinct t=0.0s vs t=0.3s frames
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-loop", "1", "-t", "0.2", "-i", str(f0_p),
            "-loop", "1", "-t", "1.8", "-i", str(f1_p),
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p[v]",
            "-map", "[v]",
            "-c:v", "libx264",
            "-r", "10",
            str(vid_p),
        ],
        check=True,
        capture_output=True,
    )
    # Simulate an older task whose 01_cover.jpg was extracted at 0.3s (orange), while iOS Photos displays frame 0!
    f1_img.save(tmp_path / "01_cover.jpg")

    vecs = pub_mod._load_target_vectors([vid_p])
    durs = pub_mod._load_target_durations([vid_p])
    assert len(vecs) == 1 and isinstance(vecs[0], list) and isinstance(vecs[0][0], list)
    assert durs[0] is not None and 1.5 <= durs[0] <= 2.6

    # Build picker screenshot with cell[0]=wrong duration (0:15) same f0 look, cell[1]=right duration (0:02) f0 look
    picker_im = Image.new("RGB", (414, 896), (255, 255, 255))
    picker_im.paste(f0_img.resize((134, 134)), (2, 130))
    picker_im.paste(f0_img.resize((134, 134)), (140, 130))
    xml_videos_tab = (
        '<XCUIElementTypeApplication width="414" height="896">'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="全部" value="0" visible="true" x="30" y="92" width="48" height="24"/>'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="视频" value="1" visible="true" x="100" y="92" width="48" height="24"/>'
        '<XCUIElementTypeCollectionView type="XCUIElementTypeCollectionView" visible="true" x="0" y="124" width="414" height="650">'
        '<XCUIElementTypeCell type="XCUIElementTypeCell" index="0" label="视频 0:15" visible="true" x="2" y="130" width="134" height="134">'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="" value="" visible="true" x="106" y="135" width="25" height="25"/>'
        "</XCUIElementTypeCell>"
        '<XCUIElementTypeCell type="XCUIElementTypeCell" index="1" label="视频 0:02" visible="true" x="140" y="130" width="134" height="134">'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="" value="" visible="true" x="244" y="135" width="25" height="25"/>'
        "</XCUIElementTypeCell>"
        "</XCUIElementTypeCollectionView>"
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="下一步" visible="true" x="290" y="820" width="90" height="40"/>'
        "</XCUIElementTypeApplication>"
    )
    layout_v = parse_picker_xml(xml_videos_tab, 414, 896)
    assert layout_v is not None and layout_v.videos_tab_selected is True
    assert layout_v.cells[0].duration_sec == 15 and layout_v.cells[1].duration_sec == 2
    matched, _, _, _ = find_matching_cell(
        vecs, 0, layout_v, picker_im, media_kind="video", expected_durations=durs
    )
    assert matched is not None and matched.index == 1

    # 2. _pick_visual_media_cells switches to '视频' tab IMMEDIATELY (0 swipes before tab switch!)
    xml_all_tab_photos_only = (
        '<XCUIElementTypeApplication width="414" height="896">'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="全部" value="1" visible="true" x="30" y="92" width="48" height="24"/>'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="视频" value="0" visible="true" x="100" y="92" width="48" height="24"/>'
        '<XCUIElementTypeCollectionView type="XCUIElementTypeCollectionView" visible="true" x="0" y="124" width="414" height="650">'
        '<XCUIElementTypeCell type="XCUIElementTypeCell" index="0" visible="true" x="2" y="130" width="134" height="134">'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="" value="" visible="true" x="106" y="135" width="25" height="25"/>'
        "</XCUIElementTypeCell>"
        "</XCUIElementTypeCollectionView>"
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="下一步" visible="true" x="290" y="820" width="90" height="40"/>'
        "</XCUIElementTypeApplication>"
    )
    buf_p = io.BytesIO()
    picker_im.save(buf_p, format="JPEG")
    shot_p = buf_p.getvalue()

    class _PickerTabDriver:
        def __init__(self) -> None:
            self.on_video_tab = False
            self.selected = False
            self.swipes = 0
            self.taps: list[tuple[float, float]] = []

        async def screenshot_bytes(self) -> bytes:
            return shot_p

        async def window_size(self) -> tuple[int, int]:
            return (414, 896)

        async def source_xml(self) -> str:
            if not self.on_video_tab:
                return xml_all_tab_photos_only
            if self.selected:
                return xml_videos_tab.replace('x="244" y="135" width="25" height="25"', 'x="244" y="135" width="25" height="25" value="1"')
            return xml_videos_tab

        async def tap_norm(self, nx: float, ny: float, **kwargs) -> None:
            self.taps.append((nx, ny))
            if not self.on_video_tab and ny < 0.14:
                self.on_video_tab = True
            elif self.on_video_tab:
                self.selected = True

        async def swipe_norm(self, *args, **kwargs) -> None:
            self.swipes += 1

    async def _fake_analyze(shot: bytes, xml: str = ""):
        return ScreenPerception(scene="OTHER", blocks=[], full_text="全部 视频 照片 下一步")

    monkeypatch.setattr(pub_mod, "analyze_screen", _fake_analyze)
    p_drv = _PickerTabDriver()
    init_layout = parse_picker_xml(xml_all_tab_photos_only, 414, 896)
    assert init_layout is not None
    await publish_manager._pick_visual_media_cells(
        0,
        p_drv,
        vecs,
        ScreenPerception(scene="OTHER", blocks=[], full_text="全部 视频 照片 下一步"),
        init_layout,
        picker_im,
        media_kind="video",
        expected_durations=durs,
    )
    # Switched straight to '视频' tab and selected the video with ZERO album swipes!
    assert p_drv.on_video_tab is True
    assert p_drv.selected is True
    assert p_drv.swipes == 0




@pytest.mark.asyncio
async def test_android_xml_normalization_feed_picker_comments_and_som(monkeypatch) -> None:
    import backend.automation.ocr_perception as ocr_mod
    from backend.automation.ocr_perception import (
        analyze_screen,
        extract_xml_interactive_elements,
        parse_comment_notifications,
        parse_xml_feed_ui,
    )
    from backend.automation.photo_picker import find_xml_action_button, parse_picker_xml
    from backend.automation.xml_normalizer import (
        is_android_hierarchy_xml,
        normalize_ui_xml,
        parse_unified_ui_nodes,
    )

    async def _no_ocr(_img: bytes):
        return []

    monkeypatch.setattr(ocr_mod, "recognize_image_bytes", _no_ocr)

    # 1. Android Home Feed hierarchy XML (1080x2400)
    android_feed_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hierarchy rotation="0">'
        '<node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][1080,2400]">'
        '  <node index="0" text="关注" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" selected="false" bounds="[220,140][360,220]" />'
        '  <node index="1" text="发现" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" selected="true" bounds="[460,140][620,220]" />'
        '  <node index="2" text="" content-desc="搜索" resource-id="com.xingin.xhs:id/search_btn" class="android.widget.ImageView" package="com.xingin.xhs" clickable="true" bounds="[940,140][1040,220]" />'
        '  <node index="3" text="穿搭" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" selected="true" bounds="[40,270][180,350]" />'
        '  <node index="4" text="美妆" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" selected="false" bounds="[210,270][350,350]" />'
        '  <node index="5" class="androidx.recyclerview.widget.RecyclerView" package="com.xingin.xhs" bounds="[0,380][1080,2120]">'
        '    <node index="0" class="android.widget.LinearLayout" package="com.xingin.xhs" clickable="true" bounds="[16,400][528,1120]">'
        '      <node index="0" class="android.widget.ImageView" package="com.xingin.xhs" bounds="[16,400][528,960]" />'
        '      <node index="1" text="早秋温柔针织叠穿指南" class="android.widget.TextView" package="com.xingin.xhs" bounds="[28,980][510,1060]" />'
        '    </node>'
        '    <node index="1" class="android.widget.LinearLayout" package="com.xingin.xhs" clickable="true" bounds="[552,400][1064,1120]">'
        '      <node index="0" text="广告 立即购买同款风衣" class="android.widget.TextView" package="com.xingin.xhs" bounds="[564,980][1040,1060]" />'
        '    </node>'
        '  </node>'
        '  <node index="6" class="android.widget.LinearLayout" package="com.xingin.xhs" bounds="[0,2140][1080,2380]">'
        '    <node index="0" text="首页" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" selected="true" bounds="[30,2170][210,2350]" />'
        '    <node index="1" text="市集" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" bounds="[240,2170][420,2350]" />'
        '    <node index="2" text="消息" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" bounds="[660,2170][840,2350]" />'
        '    <node index="3" text="我" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" bounds="[870,2170][1050,2350]" />'
        '  </node>'
        '</node>'
        '</hierarchy>'
    )
    assert is_android_hierarchy_xml(android_feed_xml) is True
    assert normalize_ui_xml('<XCUIElementTypeApplication name="小红书"/>') == '<XCUIElementTypeApplication name="小红书"/>'

    feed_ui = parse_xml_feed_ui(android_feed_xml)
    assert feed_ui["app_name"] == "小红书"
    assert feed_ui["bundle_id"] == "com.xingin.xhs"
    assert "首页" in feed_ui["tab_bar"] and "消息" in feed_ui["tab_bar"] and "我" in feed_ui["tab_bar"]
    assert feed_ui["top_channels"]["发现"]["selected"] is True
    assert any(c["label"] == "穿搭" and c["selected"] is True for c in feed_ui["category_chips"])
    assert len(feed_ui["feed_cards"]) == 2
    assert feed_ui["feed_cards"][0]["is_ad"] is False and "早秋温柔针织" in feed_ui["feed_cards"][0]["title"]
    assert feed_ui["feed_cards"][1]["is_ad"] is True

    perc_feed = await analyze_screen(b"", source_xml=android_feed_xml)
    assert perc_feed.scene == "XHS_HOME_FEED"

    som_els = extract_xml_interactive_elements(android_feed_xml, [])
    assert len(som_els) >= 5
    nodes = parse_unified_ui_nodes(android_feed_xml)
    assert any(n.role == "TabBar" for n in nodes)

    # 2. Android Launcher -> detected as IOS_HOME (desktop)
    miui_home_xml = (
        '<hierarchy rotation="0">'
        '<node class="android.widget.FrameLayout" package="com.miui.home" bounds="[0,0][1080,2400]">'
        '  <node text="小红书" class="android.widget.TextView" package="com.miui.home" clickable="true" bounds="[120,600][300,820]" />'
        '</node>'
        '</hierarchy>'
    )
    perc_home = await analyze_screen(b"", source_xml=miui_home_xml)
    assert perc_home.scene == "IOS_HOME"

    # 3. Android Media Picker XML (1080x2400) + Publish declaration Switch/Row detection
    android_picker_xml = (
        '<hierarchy rotation="0">'
        '<node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][1080,2400]">'
        '  <node text="全部" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" selected="false" bounds="[80,220][220,300]" />'
        '  <node text="视频" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" selected="true" bounds="[260,220][400,300]" />'
        '  <node class="androidx.recyclerview.widget.RecyclerView" package="com.xingin.xhs" bounds="[0,330][1080,2060]">'
        '    <node index="0" class="android.widget.RelativeLayout" package="com.xingin.xhs" bounds="[4,340][356,692]">'
        '      <node text="0:07" class="android.widget.TextView" package="com.xingin.xhs" bounds="[250,630][346,680]" />'
        '      <node content-desc="未选中" class="android.widget.Button" package="com.xingin.xhs" clickable="true" bounds="[280,350][346,416]" />'
        '    </node>'
        '  </node>'
        '  <node text="下一步" class="android.widget.Button" package="com.xingin.xhs" clickable="true" bounds="[760,2140][1040,2260]" />'
        '</node>'
        '</hierarchy>'
    )
    layout_a = parse_picker_xml(android_picker_xml, 1080, 2400)
    assert layout_a is not None
    assert layout_a.videos_tab_selected is True
    assert len(layout_a.cells) == 1
    assert layout_a.cells[0].is_video is True and layout_a.cells[0].duration_sec == 7
    assert layout_a.next_btn_center is not None

    android_declare_xml = (
        '<hierarchy rotation="0">'
        '<node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][1080,2400]">'
        '  <node content-desc="含 AI 合成内容" class="android.widget.LinearLayout" package="com.xingin.xhs" clickable="true" bounds="[0,1200][1080,1360]">'
        '    <node text="含 AI 合成内容" class="android.widget.Switch" package="com.xingin.xhs" checked="false" bounds="[40,1230][1020,1330]" />'
        '  </node>'
        '  <node text="原创" class="android.widget.CheckBox" package="com.xingin.xhs" checked="false" bounds="[40,1400][300,1500]" />'
        '</node>'
        '</hierarchy>'
    )
    ai_xy = find_xml_action_button(android_declare_xml, 1080, 2400, ("含AI合成内容",), include_accessible_rows=True)
    orig_xy = find_xml_action_button(android_declare_xml, 1080, 2400, ("原创",), include_accessible_rows=True)
    assert ai_xy is not None and 0.45 <= ai_xy[1] <= 0.60
    assert orig_xy is not None and 0.55 <= orig_xy[1] <= 0.66

    # 4. Android Comment Notification list XML (1080x2400 with 165x165px cover thumb & clickable 回复 button)
    android_noti_xml = (
        '<hierarchy rotation="0">'
        '<node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][1080,2400]">'
        '  <node text="收到的评论和@" class="android.widget.TextView" package="com.xingin.xhs" bounds="[360,120][720,190]" />'
        '  <node class="androidx.recyclerview.widget.RecyclerView" package="com.xingin.xhs" bounds="[0,220][1080,2320]">'
        '    <node index="0" class="android.widget.RelativeLayout" package="com.xingin.xhs" bounds="[0,240][1080,680]">'
        '      <node text="奶油泡芙" class="android.widget.TextView" package="com.xingin.xhs" bounds="[180,280][460,340]" />'
        '      <node text="评论了你的笔记 3分钟前" class="android.widget.TextView" package="com.xingin.xhs" bounds="[180,350][560,400]" />'
        '      <node text="这件大衣链接求发一下！" class="android.widget.TextView" package="com.xingin.xhs" bounds="[180,420][780,490]" />'
        '      <node text="回复" class="android.widget.TextView" package="com.xingin.xhs" clickable="true" bounds="[180,530][310,600]" />'
        '      <node class="android.widget.ImageView" package="com.xingin.xhs" bounds="[870,290][1035,455]" />'
        '    </node>'
        '  </node>'
        '</node>'
        '</hierarchy>'
    )
    cards = parse_comment_notifications([], source_xml=android_noti_xml)
    assert len(cards) == 1
    assert cards[0].user_name == "奶油泡芙"
    assert cards[0].comment_text == "这件大衣链接求发一下！"
    assert cards[0].reply_btn is not None
    assert cards[0].thumb_box is not None


@pytest.mark.asyncio
async def test_android_driver_dual_stack_discovery_media_push_and_rhythm(isolated_db, monkeypatch) -> None:
    import io
    from datetime import datetime, timedelta, timezone
    from PIL import Image
    import backend.core.android_client as ac_mod
    import backend.core.device_manager as dm_mod
    from backend.automation.daily_rhythm import DailyRhythmCoordinator, exit_xhs_to_home_safe
    from backend.config import XHS_ANDROID_PACKAGE
    from backend.core.android_client import (
        AndroidDriver,
        parse_adb_devices_output,
        parse_android_foreground_package,
    )
    from backend.core.device_manager import DeviceManager
    from backend.core.mobile_driver import driver_xhs_app_id, is_xhs_app_id
    from backend.models.orm import AppSetting, Device

    # 1. Pure parsers (adb devices -l & dumpsys window foreground package)
    adb_out = (
        "List of devices attached\n"
        "R58W123456A            device usb:1-1 product:dm3q model:SM_S9180 device:dm3q transport_id:2\n"
        "9A1234UNAUTH           unauthorized usb:1-2 transport_id:3\n"
    )
    parsed_devs = parse_adb_devices_output(adb_out)
    assert len(parsed_devs) == 2
    assert parsed_devs[0]["serial"] == "R58W123456A" and parsed_devs[0]["model"] == "SM S9180"
    assert parsed_devs[1]["state"] == "unauthorized"

    assert (
        parse_android_foreground_package(
            "  mCurrentFocus=Window{4a2b3c u0 com.xingin.xhs/com.xingin.xhs.index.v2.IndexActivityV2}\n"
        )
        == "com.xingin.xhs"
    )
    assert (
        parse_android_foreground_package(
            "  mCurrentFocus=Window{77aa88 u0 com.miui.home/com.miui.home.launcher.Launcher}\n"
        )
        == "com.miui.home"
    )

    # 2. AndroidDriver commands with mocked _run_adb (pure ADB mode without requiring uiautomator2)
    adb_calls: list[list[str]] = []
    png_buf = io.BytesIO()
    Image.new("RGB", (60, 120), (120, 180, 220)).save(png_buf, format="PNG")
    fake_png = png_buf.getvalue()

    async def _fake_run_adb(adb_path: str, args: list[str], *, serial: str | None = None, timeout: float = 12.0):
        adb_calls.append(args)
        if args == ["get-state"]:
            return 0, b"device\n", b""
        if args == ["shell", "wm", "size"]:
            return 0, b"Physical size: 1080x2400\nOverride size: 1080x2340\n", b""
        if args == ["exec-out", "screencap", "-p"]:
            return 0, fake_png, b""
        if args[:3] == ["shell", "dumpsys", "window"]:
            return 0, b"mCurrentFocus=Window{123 u0 com.xingin.xhs/.MainActivity}\n", b""
        if args[:3] == ["shell", "dumpsys", "battery"]:
            return 0, b"Current Battery Service state:\n  level: 84\n  temperature: 345\n", b""
        return 0, b"ok\n", b""

    monkeypatch.setattr(ac_mod, "_run_adb", _fake_run_adb)

    drv = AndroidDriver(serial="R58W123456A", adb_path="/usr/local/bin/adb", use_u2=False)
    assert driver_xhs_app_id(drv) == XHS_ANDROID_PACKAGE
    assert is_xhs_app_id(XHS_ANDROID_PACKAGE) is True
    assert await drv.is_healthy() is True
    assert await drv.window_size() == (1080, 2340)

    # Screenshot converts PNG -> JPEG and caches within 150ms TTL
    jpg1 = await drv.screenshot_bytes()
    jpg2 = await drv.screenshot_bytes()
    assert jpg1[:2] == b"\xff\xd8" and jpg1 == jpg2
    assert sum(1 for c in adb_calls if c == ["exec-out", "screencap", "-p"]) == 1

    # Seconds-to-ms guard in swipe_norm (0.4 -> 400ms)
    await drv.swipe_norm(0.5, 0.7, 0.5, 0.3, duration_ms=0.4)
    swipe_cmd = next(c for c in adb_calls if c[:3] == ["shell", "input", "swipe"])
    assert swipe_cmd[-1] == "400"

    # Video media push triggers mkdir + push to stealth Camera dir + MediaStore scan_file + legacy broadcast
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
    await drv.save_media_to_photos(fake_mp4, media_type="auto", filename="demo.mp4")
    assert any(
        c[0] == "push"
        and c[2].startswith("/storage/emulated/0/DCIM/Camera/VID_")
        and c[2].endswith(".mp4")
        for c in adb_calls
    )
    assert not any("XHSController" in " ".join(c) for c in adb_calls)
    assert any("MEDIA_SCANNER_SCAN_FILE" in " ".join(c) for c in adb_calls)
    assert any("scan_file" in " ".join(c) for c in adb_calls)

    # Foreground detection + battery/temp health info
    assert await drv.active_app_bundle_id() == "com.xingin.xhs"
    health = await drv.device_health_info()
    assert health["battery_level"] == 84 and health["temperature_c"] == 34.5

    # 3. Cross-platform exit_xhs_to_home_safe terminates com.xingin.xhs on Android (never iOS bundle!)
    adb_calls.clear()
    exited = await exit_xhs_to_home_safe(drv, force_terminate=True)
    assert exited is True
    assert ["shell", "input", "keyevent", "3"] in adb_calls
    assert ["shell", "am", "force-stop", "com.xingin.xhs"] in adb_calls
    assert not any("com.xingin.discover" in " ".join(c) for c in adb_calls)

    # 4. Dual-stack DeviceManager discovers Android USB device alongside empty iOS usbmux
    dm = DeviceManager()
    async def _fake_list_adb():
        return [
            {
                "udid": "R58W123456A",
                "serial": "R58W123456A",
                "state": "device",
                "name": "Samsung SM S9180",
                "model": "SM S9180",
                "ios_version": "Android 14",
                "platform": "android",
            }
        ]

    monkeypatch.setattr(dm_mod, "list_adb_devices", _fake_list_adb)
    # Force usbmux discovery to yield empty iOS list so test stays isolated from physical Mac USB ports
    import pymobiledevice3.usbmux as usbmux_mod
    async def _empty_mux():
        return []
    monkeypatch.setattr(usbmux_mod, "list_devices", _empty_mux)

    found = await dm.scan_usb_devices()
    assert found == ["R58W123456A"]
    rt = dm.get_runtime("R58W123456A")
    assert rt is not None and rt.platform == "android" and rt.wda_ready is True and rt.current_action == "ADB已就绪"

    ok_wda, msg_wda = await dm.launch_wda_for_device("R58W123456A")
    assert ok_wda is True and "ADB" in msg_wda

    listed = await dm.list_devices_with_stats()
    and_item = next(d for d in listed if d["udid"] == "R58W123456A")
    assert and_item["platform"] == "android" and and_item["ios_version"] == "Android 14"

    # Idle foreground watchdog recognizes com.xingin.xhs and exits safely after threshold
    class _DummyWorkers:
        workers: dict = {}

    class _DummySim:
        sessions: dict = {}

    _locks: dict[str, asyncio.Lock] = {}
    sched = DailyRhythmCoordinator(
        dm, _DummyWorkers(), _DummySim(), lambda u: _locks.setdefault(u, asyncio.Lock())
    )
    plan = sched._plan_for("R58W123456A")
    plan.idle_xhs_detected_at = datetime.now(timezone.utc) - timedelta(seconds=180)
    adb_calls.clear()
    recovered = await sched._enforce_idle_foreground_watchdog(
        udid="R58W123456A", rt=rt, plan=plan, setting=AppSetting(id=1), in_curfew=False
    )
    assert recovered is True
    assert ["shell", "input", "keyevent", "3"] in adb_calls
    await dm.stop()


@pytest.mark.asyncio
async def test_android_adversarial_redteam_regressions(isolated_db, monkeypatch) -> None:
    """Adversarial regression suite verifying every P0/P1 finding caught during red-team review."""
    import backend.core.android_client as ac_mod
    import backend.core.device_manager as dm_mod
    import pymobiledevice3.usbmux as usbmux_mod
    from backend.automation.ocr_perception import (
        extract_profile_note_cards,
        parse_comment_notifications,
        parse_xml_feed_ui,
        parse_xml_reply_ui,
    )
    from backend.automation.photo_picker import find_xml_row_switch_state, parse_picker_xml
    from backend.core.android_client import (
        AndroidDriver,
        _png_to_jpeg,
        parse_android_foreground_package,
    )
    from backend.core.device_manager import DeviceManager
    from backend.models.orm import Device

    # 1. Pure-ADB input_text: zero shell injection, #hashtag safe, \n -> keyevent 66, and NO ADB_INPUT_B64 false positive!
    calls: list[list[str]] = []
    ime_setting = b"com.google.android.inputmethod.latin/com.android.inputmethod.latin.LatinIME\n"
    lock_policy = b"isStatusBarKeyguard=false\nmShowingLockscreen=false\n"

    async def _mock_adb(_path: str, args: list[str], *, serial: str | None = None, timeout: float = 12.0):
        calls.append(args)
        if args == ["get-state"]:
            return 0, b"device\n", b""
        if args == ["shell", "wm", "size"]:
            return 0, b"Physical size: 720x1600\n", b""
        if args == ["shell", "settings", "get", "secure", "default_input_method"]:
            return 0, ime_setting, b""
        if args == ["shell", "dumpsys", "power"]:
            return 0, b"mWakefulness=Awake\n", b""
        if args == ["shell", "dumpsys", "window", "policy"]:
            return 0, lock_policy, b""
        if args[:4] == ["shell", "cmd", "package", "resolve-activity"]:
            return 0, b"priority=0 preferredOrder=0\ncom.xingin.xhs/.index.v2.IndexActivityV2\n", b""
        if args[:3] == ["shell", "uiautomator", "dump"]:
            return 1, b"ERROR: could not get idle state.\n", b""
        return 0, b"Broadcast completed: result=0\n", b""

    monkeypatch.setattr(ac_mod, "_run_adb", _mock_adb)
    drv = AndroidDriver(serial="REDTEAM-01", adb_path="/usr/local/bin/adb", use_u2=False)

    # 1a. ASCII with shell metacharacters, #hashtag, and newline
    await drv.input_text("a;id $(rm -rf) #OOTD (M)\nLine2", humanize=False)
    text_cmds = [c[1] for c in calls if len(c) >= 2 and c[0] == "shell" and c[1].startswith("input text ")]
    assert len(text_cmds) == 2
    assert text_cmds[0].startswith("input text '") and "#OOTD" in text_cmds[0] and ";id" in text_cmds[0]
    assert ["shell", "input", "keyevent", "66"] in calls

    # 1b. Chinese without u2/ADBKeyboard MUST raise loudly (never silently accept result=0!)
    with pytest.raises(RuntimeError, match="uiautomator2|ADBKeyboard"):
        await drv.input_text("你好小红书")

    # 1c. Chinese WITH ADBKeyboard actively selected succeeds cleanly
    ime_setting = b"com.android.adbkeyboard/.AdbIME\n"
    calls.clear()
    await drv.input_text("早秋穿搭", humanize=False)
    assert any("ADB_INPUT_B64" in " ".join(c) for c in calls)

    # 2. launch_app uses am start (NEVER monkey!) and blocks on locked screen
    calls.clear()
    await drv.launch_app("com.xingin.xhs")
    assert any(c[:3] == ["shell", "am", "start"] and "com.xingin.xhs/.index.v2.IndexActivityV2" in c for c in calls)
    assert not any("monkey" in " ".join(c) for c in calls)

    lock_policy = b"isStatusBarKeyguard=true\nmShowingLockscreen=true\n"
    with pytest.raises(RuntimeError, match="锁屏"):
        await drv.launch_app("com.xingin.xhs")

    # 3. source_xml bails immediately on "could not get idle state" without stalling on second dump
    calls.clear()
    assert await drv.source_xml() == ""
    assert sum(1 for c in calls if c[:3] == ["shell", "uiautomator", "dump"]) == 1

    # 4. _png_to_jpeg rejects FLAG_SECURE / text error output instead of caching garbage as JPEG
    with pytest.raises(RuntimeError, match="无效图像|FLAG_SECURE"):
        _png_to_jpeg(b"Status: -1\n")

    # 5. NotificationShade / Keyguard focus is NOT bypassed by mFocusedApp
    shade_dump = (
        "  mCurrentFocus=Window{1234 u0 NotificationShade}\n"
        "  mFocusedApp=ActivityRecord{999 u0 com.xingin.xhs/.MainActivity}\n"
    )
    assert parse_android_foreground_package(shade_dump) == "com.android.systemui"

    # 6. XML normalizer: 720p + off-screen ViewPager2 + visible-to-user="false" + avatar resource-id hijack
    tricky_feed_xml = (
        '<hierarchy rotation="0" screen_w="720" screen_h="1600">'
        '<node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][720,1600]">'
        '  <node class="androidx.viewpager2.widget.ViewPager2$RecyclerViewImpl" package="com.xingin.xhs" bounds="[0,240][720,1420]">'
        '    <node class="androidx.recyclerview.widget.RecyclerView" package="com.xingin.xhs" bounds="[0,240][720,1420]">'
        '      <node class="android.widget.LinearLayout" package="com.xingin.xhs" bounds="[10,250][350,740]">'
        '        <node text="可见穿搭标题测试" class="android.widget.TextView" clickable="true" package="com.xingin.xhs" bounds="[20,620][340,700]" />'
        '      </node>'
        '      <node class="android.widget.LinearLayout" package="com.xingin.xhs" visible-to-user="false" bounds="[370,250][710,740]">'
        '        <node text="隐藏卡片不可见标题" class="android.widget.TextView" package="com.xingin.xhs" bounds="[380,620][700,700]" />'
        '      </node>'
        '    </node>'
        '    <node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[720,240][1440,1420]">'
        '      <node text="离屏预加载页" class="android.widget.TextView" package="com.xingin.xhs" bounds="[740,400][1400,500]" />'
        '    </node>'
        '  </node>'
        '</node>'
        '</hierarchy>'
    )
    feed = parse_xml_feed_ui(tricky_feed_xml)
    assert len(feed["feed_cards"]) == 1
    assert feed["feed_cards"][0]["title"] == "可见穿搭标题测试"
    assert abs(feed["feed_cards"][0]["cx"] - (180.0 / 720.0)) < 0.02

    # 6b. Avatar ImageView resource-id ("a3f") MUST NOT hijack fan user_name!
    avatar_noti_xml = (
        '<hierarchy rotation="0" screen_w="1080" screen_h="2400">'
        '<node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][1080,2400]">'
        '  <node class="androidx.recyclerview.widget.RecyclerView" package="com.xingin.xhs" bounds="[0,220][1080,2320]">'
        '    <node class="android.widget.RelativeLayout" package="com.xingin.xhs" bounds="[0,240][1080,680]">'
        '      <node resource-id="com.xingin.xhs:id/a3f" class="android.widget.ImageView" clickable="true" package="com.xingin.xhs" bounds="[36,280][144,388]" />'
        '      <node text="真实粉丝小丸子" class="android.widget.TextView" clickable="true" package="com.xingin.xhs" bounds="[180,280][480,340]" />'
        '      <node text="评论了你的笔记 1分钟前" class="android.widget.TextView" package="com.xingin.xhs" bounds="[180,350][560,400]" />'
        '      <node text="求同款链接！" class="android.widget.TextView" package="com.xingin.xhs" bounds="[180,420][680,490]" />'
        '      <node text="回复" class="android.widget.TextView" clickable="true" package="com.xingin.xhs" bounds="[180,530][310,600]" />'
        '    </node>'
        '  </node>'
        '</node>'
        '</hierarchy>'
    )
    noti_cards = parse_comment_notifications([], source_xml=avatar_noti_xml)
    assert len(noti_cards) == 1 and noti_cards[0].user_name == "真实粉丝小丸子"

    # 6c. Picker: outer ViewPager2 + full-cell clickable thumbnail ImageView + corner CheckBox + 下一步(1)
    tricky_picker_xml = (
        '<hierarchy rotation="0" screen_w="1080" screen_h="2400">'
        '<node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][1080,2400]">'
        '  <node text="图片" class="android.widget.TextView" clickable="true" selected="true" package="com.xingin.xhs" bounds="[260,210][400,290]" />'
        '  <node class="androidx.viewpager2.widget.ViewPager2$RecyclerViewImpl" package="com.xingin.xhs" bounds="[0,320][1080,2060]">'
        '    <node class="androidx.recyclerview.widget.RecyclerView" package="com.xingin.xhs" bounds="[0,320][1080,2060]">'
        '      <node index="0" class="android.widget.RelativeLayout" package="com.xingin.xhs" bounds="[4,330][356,682]">'
        '        <node class="android.widget.ImageView" clickable="true" package="com.xingin.xhs" bounds="[4,330][356,682]" />'
        '        <node class="android.widget.CheckBox" checked="false" clickable="true" package="com.xingin.xhs" bounds="[282,340][346,404]" />'
        '      </node>'
        '    </node>'
        '  </node>'
        '  <node text="下一步(1)" class="android.widget.Button" clickable="true" package="com.xingin.xhs" bounds="[760,2140][1040,2260]" />'
        '</node>'
        '</hierarchy>'
    )
    lay = parse_picker_xml(tricky_picker_xml, 1080, 2400)
    assert lay is not None and lay.photos_tab_selected is True
    assert lay.next_btn_center is not None and lay.selected_count == 1
    assert len(lay.cells) == 1
    # Corner checkbox chosen (cx ~ 314), NOT full-cell thumbnail center (cx ~ 180)!
    assert lay.cells[0].btn_cx >= 280.0 and lay.cells[0].btn_cy <= 420.0

    # 6d. Android Profile note card extraction (no iOS label="笔记") + native Switch state on declaration sheet
    android_prof_xml = (
        '<hierarchy rotation="0" screen_w="1080" screen_h="2400">'
        '<node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][1080,2400]">'
        '  <node class="androidx.recyclerview.widget.RecyclerView" package="com.xingin.xhs" bounds="[0,760][1080,2220]">'
        '    <node class="android.widget.LinearLayout" package="com.xingin.xhs" bounds="[16,780][528,1500]">'
        '      <node class="android.widget.ImageView" clickable="true" package="com.xingin.xhs" bounds="[16,780][528,1360]" />'
        '      <node text="安卓实测风衣叠穿笔记" class="android.widget.TextView" clickable="true" package="com.xingin.xhs" bounds="[28,1380][510,1450]" />'
        '    </node>'
        '  </node>'
        '</node>'
        '</hierarchy>'
    )
    prof_cards = extract_profile_note_cards(b"", android_prof_xml)
    assert len(prof_cards) == 1 and prof_cards[0]["title"] == "安卓实测风衣叠穿笔记"

    decl_xml = (
        '<hierarchy rotation="0" screen_w="1080" screen_h="2400">'
        '<node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][1080,2400]">'
        '  <node text="原创声明" class="android.widget.TextView" package="com.xingin.xhs" bounds="[40,1180][300,1260]" />'
        '  <node class="android.widget.Switch" checked="true" package="com.xingin.xhs" bounds="[900,1180][1030,1260]" />'
        '  <node text="含 AI 合成内容" class="android.widget.CheckBox" checked="false" package="com.xingin.xhs" bounds="[40,1360][1020,1460]" />'
        '</node>'
        '</hierarchy>'
    )
    sw_orig = find_xml_row_switch_state(decl_xml, 1080, 2400, ("原创声明",))
    sw_ai = find_xml_row_switch_state(decl_xml, 1080, 2400, ("含AI合成内容",))
    assert sw_orig is not None and sw_orig[0] is True
    assert sw_ai is not None and sw_ai[0] is False

    # 6e. Android reply UI: "回复 奶油泡芙" (no @/:) + FastInputIME low send button at cy=0.92
    and_reply_xml = (
        '<hierarchy rotation="0" screen_w="1080" screen_h="2400">'
        '<node class="android.widget.FrameLayout" package="com.xingin.xhs" bounds="[0,0][1080,2400]">'
        '  <node text="回复 奶油泡芙" class="android.widget.EditText" enabled="true" package="com.xingin.xhs" bounds="[40,2140][840,2260]" />'
        '  <node text="发送" class="android.widget.Button" clickable="true" package="com.xingin.xhs" bounds="[860,2150][1040,2250]" />'
        '</node>'
        '</hierarchy>'
    )
    rui = parse_xml_reply_ui(and_reply_xml)
    assert rui["reply_target"] == "奶油泡芙"
    assert rui["input_box"] is not None
    assert rui["send_btn"] is not None and rui["send_btn"][1] > 0.85

    # 7. DeviceManager lifecycle: unauthorized -> device refreshes DB; transient None does NOT disconnect; device -> offline marks unready; virtual UDID collision prevented
    dm = DeviceManager()
    async def _empty_mux():
        return []
    monkeypatch.setattr(usbmux_mod, "list_devices", _empty_mux)

    adb_state_box: dict[str, Any] = {
        "result": [
            {
                "udid": "RT-AND-01",
                "serial": "RT-AND-01",
                "state": "unauthorized",
                "name": "Android",
                "model": "Android",
                "ios_version": "Android",
                "platform": "android",
            }
        ]
    }
    async def _dyn_adb(**_kw):
        return adb_state_box["result"]
    monkeypatch.setattr(dm_mod, "list_adb_devices", _dyn_adb)

    await dm.scan_usb_devices()
    rt1 = dm.get_runtime("RT-AND-01")
    assert rt1 is not None and rt1.wda_ready is False

    # User taps Allow USB Debugging -> metadata refreshes in DB!
    adb_state_box["result"] = [
        {
            "udid": "RT-AND-01",
            "serial": "RT-AND-01",
            "state": "device",
            "name": "Xiaomi 14",
            "model": "23127PN0CC",
            "ios_version": "Android 14",
            "platform": "android",
        }
    ]
    await dm.scan_usb_devices()
    assert rt1.wda_ready is True
    async with isolated_db() as db:
        row = await db.get(Device, "RT-AND-01")
        assert row is not None and row.name == "Xiaomi 14" and row.ios_version == "Android 14"

    # Transient ADB timeout (returns None) MUST NOT tear down live Android runtime!
    adb_state_box["result"] = None
    await dm.scan_usb_devices()
    assert dm.get_runtime("RT-AND-01") is not None and dm.get_runtime("RT-AND-01").wda_ready is True

    # ADB state flips to offline -> runtime flips wda_ready=False
    adb_state_box["result"] = [
        {
            "udid": "RT-AND-01",
            "serial": "RT-AND-01",
            "state": "offline",
            "name": "Android",
            "model": "Android",
            "ios_version": "Android",
            "platform": "android",
        }
    ]
    await dm.scan_usb_devices()
    assert dm.get_runtime("RT-AND-01").wda_ready is False

    # Virtual device UDID collision test after deleting an earlier virtual device
    v1 = await dm.spawn_virtual_device(platform="ios")
    v2 = await dm.spawn_virtual_device(platform="android")
    await dm.remove_virtual_device(v1)
    v3 = await dm.spawn_virtual_device(platform="android")
    assert v2 != v3 and v2 in dm.runtimes and v3 in dm.runtimes
    await dm.stop()


@pytest.mark.asyncio
async def test_youtube_shorts_publish_bilingual_ios_android_and_api(isolated_db, monkeypatch, tmp_path) -> None:
    """Verify cross-platform (iOS+Android) bilingual YouTube Shorts publisher, API, fleet launch, and XHS isolation."""
    import io
    import shutil
    import subprocess
    from pathlib import Path
    from PIL import Image, ImageDraw
    import backend.automation.youtube_publisher as yt_mod
    from backend.automation.ocr_perception import OCRBlock, ScreenPerception
    from backend.automation.publisher import _load_target_durations, _load_target_vectors
    from backend.automation.youtube_publisher import (
        execute_real_youtube_short_publish,
        format_youtube_shorts_caption,
        parse_youtube_picker_xml,
    )
    from backend.config import YOUTUBE_ANDROID_PACKAGE, YOUTUBE_IOS_BUNDLE_ID
    from backend.core.mobile_driver import driver_youtube_app_id, is_youtube_app_id
    from backend.main import create_app, device_manager, publish_manager

    # 1. Caption formatting respects YouTube Shorts 100-char ceiling & deduplicates hashtags
    cap = format_youtube_shorts_caption(
        "Autumn Trench Coat AI Lookbook #OOTD",
        "Chic daily styling ideas for petite girls",
        ["#OOTD", "Shorts", "AIStyle", "FallFashion"],
        max_len=100,
    )
    assert len(cap) <= 100
    assert cap.lower().count("#ootd") == 1
    assert "#Shorts" in cap and "#AIStyle" in cap

    # 2. Bilingual YouTube Picker XML parsing (iOS English + Android Chinese, excluding Camera tile)
    ios_yt_picker = (
        '<XCUIElementTypeApplication width="414" height="896">'
        '<XCUIElementTypeButton type="XCUIElementTypeButton" name="Videos" value="1" visible="true" x="100" y="92" width="60" height="26"/>'
        '<XCUIElementTypeCollectionView type="XCUIElementTypeCollectionView" visible="true" x="0" y="130" width="414" height="680">'
        '<XCUIElementTypeCell type="XCUIElementTypeCell" index="0" label="Camera" visible="true" x="2" y="134" width="134" height="180"/>'
        '<XCUIElementTypeCell type="XCUIElementTypeCell" index="1" label="Video 15 seconds" visible="true" x="140" y="134" width="134" height="180"/>'
        '<XCUIElementTypeCell type="XCUIElementTypeCell" index="2" label="Video 0:02" visible="true" x="278" y="134" width="134" height="180"/>'
        "</XCUIElementTypeCollectionView>"
        "</XCUIElementTypeApplication>"
    )
    lay_ios = parse_youtube_picker_xml(ios_yt_picker, 414, 896)
    assert lay_ios is not None and lay_ios.videos_tab_selected is True
    assert len(lay_ios.cells) == 2  # Camera tile excluded
    assert [c.duration_sec for c in lay_ios.cells] == [15, 2]

    # 3. Create real 2-second test video and run full Android Chinese YouTube Shorts state machine
    ffmpeg_bin = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not Path(ffmpeg_bin).exists():
        pytest.skip("ffmpeg not available")
    target_img = Image.new("RGB", (240, 320), (35, 95, 195))
    ImageDraw.Draw(target_img).ellipse([50, 70, 190, 210], fill=(245, 210, 60))
    other_img = Image.new("RGB", (240, 320), (190, 60, 50))
    t_png = tmp_path / "yt_src.png"
    target_img.save(t_png)
    vid_path = tmp_path / "short_01.mp4"
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-loop", "1", "-t", "2.0", "-i", str(t_png),
            "-vf", "format=yuv420p",
            "-c:v", "libx264",
            "-r", "10",
            str(vid_path),
        ],
        check=True,
        capture_output=True,
    )
    target_vecs = _load_target_vectors([vid_path])
    expected_durs = _load_target_durations([vid_path])

    picker_im = Image.new("RGB", (1080, 2400), (18, 18, 22))
    picker_im.paste(other_img.resize((352, 460)), (6, 360))
    picker_im.paste(target_img.resize((352, 460)), (364, 360))
    picker_buf = io.BytesIO()
    picker_im.save(picker_buf, format="JPEG")
    picker_jpg = picker_buf.getvalue()

    blank_buf = io.BytesIO()
    Image.new("RGB", (1080, 2400), (24, 24, 28)).save(blank_buf, format="JPEG")
    blank_jpg = blank_buf.getvalue()

    class _FakeAndroidYouTubeDriver:
        platform = "android"
        xhs_app_id = "com.xingin.xhs"

        def __init__(self) -> None:
            self.stage = "home"
            self.launched: list[str] = []
            self.typed: list[str] = []
            self.kbd_hidden = False
            self.visibility = "公开"
            self.audience = "选择观众"
            self.ai_checked = False
            self.processing_ticks = 0
            self.force_stuck_after_upload = False
            self.force_risk = False
            self.missing_ai_row = False

        async def window_size(self) -> tuple[int, int]:
            return (1080, 2400)

        async def active_app_bundle_id(self) -> str:
            return YOUTUBE_ANDROID_PACKAGE

        async def launch_app(self, bundle_id: str = "") -> None:
            self.launched.append(bundle_id)

        async def press_home(self) -> None:
            self.stage = "desktop"

        async def press_back(self) -> None:
            if self.stage in ("vis_page", "aud_page", "ai_page"):
                self.stage = "details"

        async def is_keyboard_visible(self) -> bool:
            return False

        async def hide_keyboard(self) -> bool:
            self.kbd_hidden = True
            return True

        async def swipe_norm(self, *args, **kwargs) -> None:
            return

        async def input_text(self, text: str, submit: bool = False, **kwargs) -> None:
            self.typed.append(text)

        async def screenshot_bytes(self) -> bytes:
            return picker_jpg if self.stage == "picker" else blank_jpg

        async def source_xml(self) -> str:
            if self.force_risk:
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node text="Verify it\'s you" class="android.widget.TextView" package="com.google.android.youtube" bounds="[120,600][960,720]" />'
                    '</node></hierarchy>'
                )
            if self.stage == "home":
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node class="android.widget.LinearLayout" package="com.google.android.youtube" bounds="[0,2140][1080,2340]">'
                    '    <node text="首页" class="android.widget.TextView" clickable="true" package="com.google.android.youtube" bounds="[20,2160][200,2320]" />'
                    '    <node text="Shorts" class="android.widget.TextView" clickable="true" package="com.google.android.youtube" bounds="[220,2160][400,2320]" />'
                    '    <node content-desc="创建" class="android.widget.ImageView" clickable="true" package="com.google.android.youtube" bounds="[460,2160][620,2320]" />'
                    '    <node text="订阅内容" class="android.widget.TextView" clickable="true" package="com.google.android.youtube" bounds="[660,2160][840,2320]" />'
                    '    <node text="我" class="android.widget.TextView" clickable="true" package="com.google.android.youtube" bounds="[860,2160][1040,2320]" />'
                    '  </node>'
                    '</node></hierarchy>'
                )
            if self.stage == "sheet":
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node text="创建短视频" class="android.widget.TextView" clickable="true" package="com.google.android.youtube" bounds="[80,1520][680,1640]" />'
                    '  <node text="上传视频" class="android.widget.TextView" clickable="true" package="com.google.android.youtube" bounds="[80,1680][680,1800]" />'
                    '</node></hierarchy>'
                )
            if self.stage == "camera":
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node content-desc="添加" class="android.widget.ImageView" clickable="true" package="com.google.android.youtube" bounds="[60,1860][210,2010]" />'
                    '  <node text="短视频" class="android.widget.TextView" clickable="true" selected="true" package="com.google.android.youtube" bounds="[360,2160][520,2260]" />'
                    '</node></hierarchy>'
                )
            if self.stage == "picker":
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node text="添加到短视频" class="android.widget.TextView" package="com.google.android.youtube" bounds="[300,120][780,200]" />'
                    '  <node text="视频" class="android.widget.TextView" clickable="true" selected="true" package="com.google.android.youtube" bounds="[120,230][260,310]" />'
                    '  <node class="androidx.recyclerview.widget.RecyclerView" package="com.google.android.youtube" bounds="[0,340][1080,2200]">'
                    '    <node index="0" class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[6,360][358,820]">'
                    '      <node text="0:18" class="android.widget.TextView" package="com.google.android.youtube" bounds="[220,760][340,810]" />'
                    '    </node>'
                    '    <node index="1" class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[364,360][716,820]">'
                    '      <node text="0:02" class="android.widget.TextView" package="com.google.android.youtube" bounds="[580,760][700,810]" />'
                    '    </node>'
                    '  </node>'
                    '</node></hierarchy>'
                )
            if self.stage == "trim":
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node text="完成" class="android.widget.Button" clickable="true" package="com.google.android.youtube" bounds="[780,2080][1020,2200]" />'
                    '</node></hierarchy>'
                )
            if self.stage == "processing":
                self.processing_ticks += 1
                if self.processing_ticks >= 2:
                    self.stage = "editor"
                    return await self.source_xml()
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node text="正在处理..." class="android.widget.TextView" package="com.google.android.youtube" bounds="[300,1100][780,1200]" />'
                    '</node></hierarchy>'
                )
            if self.stage == "editor":
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node text="下一步" class="android.widget.Button" clickable="true" package="com.google.android.youtube" bounds="[780,2100][1020,2220]" />'
                    '</node></hierarchy>'
                )
            if self.stage == "details":
                ai_node = (
                    ""
                    if self.missing_ai_row
                    else '<node text="已修改的内容" class="android.widget.TextView" clickable="true" package="com.google.android.youtube" bounds="[60,1360][680,1480]" />'
                )
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node text="添加详情" class="android.widget.TextView" package="com.google.android.youtube" bounds="[140,120][480,200]" />'
                    '  <node text="为你的短视频添加说明" class="android.widget.EditText" enabled="true" package="com.google.android.youtube" bounds="[60,420][980,620]" />'
                    f'  <node text="可见性" content-desc="可见性 {self.visibility}" class="android.widget.TextView" clickable="true" package="com.google.android.youtube" bounds="[60,920][680,1040]" />'
                    f'  <node text="{self.audience}" class="android.widget.TextView" clickable="true" package="com.google.android.youtube" bounds="[60,1120][680,1240]" />'
                    f"  {ai_node}"
                    '  <node text="上传短视频" class="android.widget.Button" clickable="true" package="com.google.android.youtube" bounds="[140,2100][940,2240]" />'
                    '</node></hierarchy>'
                )
            if self.stage == "vis_page":
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node text="公开" class="android.widget.RadioButton" clickable="true" checked="true" package="com.google.android.youtube" bounds="[60,420][900,520]" />'
                    '  <node text="不公开列出" class="android.widget.RadioButton" clickable="true" checked="false" package="com.google.android.youtube" bounds="[60,620][900,720]" />'
                    '  <node text="私享" class="android.widget.RadioButton" clickable="true" checked="false" package="com.google.android.youtube" bounds="[60,820][900,920]" />'
                    '</node></hierarchy>'
                )
            if self.stage == "aud_page":
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    '  <node text="是，内容是面向儿童的" class="android.widget.RadioButton" clickable="true" checked="false" package="com.google.android.youtube" bounds="[60,520][960,620]" />'
                    '  <node text="不，内容不是面向儿童的" class="android.widget.RadioButton" clickable="true" checked="false" package="com.google.android.youtube" bounds="[60,720][960,820]" />'
                    '</node></hierarchy>'
                )
            if self.stage == "ai_page":
                chk = "true" if self.ai_checked else "false"
                return (
                    '<hierarchy screen_w="1080" screen_h="2400">'
                    '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                    f'  <node text="是" class="android.widget.RadioButton" clickable="true" checked="{chk}" package="com.google.android.youtube" bounds="[60,560][900,660]" />'
                    '  <node text="否" class="android.widget.RadioButton" clickable="true" checked="false" package="com.google.android.youtube" bounds="[60,760][900,860]" />'
                    '</node></hierarchy>'
                )
            return (
                '<hierarchy screen_w="1080" screen_h="2400">'
                '<node class="android.widget.FrameLayout" package="com.google.android.youtube" bounds="[0,0][1080,2400]">'
                '  <node text="正在上传到你的视频" class="android.widget.TextView" package="com.google.android.youtube" bounds="[120,2100][880,2200]" />'
                '</node></hierarchy>'
            )

        async def tap_norm(self, nx: float, ny: float, **kwargs) -> None:
            if self.stage == "home" and 0.40 <= nx <= 0.60 and ny >= 0.85:
                self.stage = "sheet"
            elif self.stage == "sheet" and 0.60 <= ny <= 0.72:
                self.stage = "camera"
            elif self.stage == "camera" and nx <= 0.30 and 0.72 <= ny <= 0.90:
                self.stage = "picker"
            elif self.stage == "picker" and 0.33 <= nx <= 0.68 and 0.14 <= ny <= 0.40:
                self.stage = "trim"
            elif self.stage == "trim" and nx >= 0.65 and ny >= 0.80:
                self.stage = "processing"
            elif self.stage == "editor" and nx >= 0.65 and ny >= 0.80:
                self.stage = "details"
            elif self.stage == "details":
                if 0.36 <= ny <= 0.46:
                    self.stage = "vis_page"
                elif 0.46 <= ny <= 0.54:
                    self.stage = "aud_page"
                elif 0.54 <= ny <= 0.65 and not self.missing_ai_row:
                    self.stage = "ai_page"
                elif ny >= 0.84:
                    if not self.force_stuck_after_upload:
                        self.stage = "uploaded"
            elif self.stage == "vis_page" and 0.24 <= ny <= 0.34:
                self.visibility = "不公开列出"
            elif self.stage == "aud_page" and 0.28 <= ny <= 0.38:
                self.audience = "不，内容不是面向儿童的"
            elif self.stage == "ai_page" and 0.20 <= ny <= 0.32:
                self.ai_checked = True

    orig_sleep = asyncio.sleep
    async def _fast_sleep(_sec: float = 0) -> None:
        await orig_sleep(0)

    async def _fake_yt_analyze(_img: bytes, source_xml: str = ""):
        return ScreenPerception(scene="OTHER", blocks=[], full_text="", source_xml=source_xml)

    monkeypatch.setattr(yt_mod.asyncio, "sleep", _fast_sleep)
    monkeypatch.setattr(yt_mod, "analyze_screen", _fake_yt_analyze)

    yt_drv = _FakeAndroidYouTubeDriver()
    assert driver_youtube_app_id(yt_drv) == YOUTUBE_ANDROID_PACKAGE
    assert is_youtube_app_id(YOUTUBE_IOS_BUNDLE_ID) is True
    progress_msgs: list[str] = []

    async def _rec_prog(m: str) -> None:
        progress_msgs.append(m)

    ok, err = await execute_real_youtube_short_publish(
        driver=yt_drv,
        title="早秋风衣AI穿搭",
        content="小个子显高秘籍",
        tags=["Shorts", "AI穿搭"],
        mode="publish",
        visibility="unlisted",
        mark_ai_content=True,
        humanize_typing=False,
        pre_warmup=False,
        media_paths=[vid_path],
        target_vectors=target_vecs,
        expected_durations=expected_durs,
        update_progress=_rec_prog,
    )
    assert ok is True and err == ""
    assert yt_drv.launched == [YOUTUBE_ANDROID_PACKAGE]
    assert yt_drv.visibility == "不公开列出"
    assert yt_drv.audience == "不，内容不是面向儿童的"
    assert yt_drv.ai_checked is True
    assert yt_drv.kbd_hidden is True
    assert yt_drv.typed and "早秋风衣AI穿搭" in yt_drv.typed[0] and "#Shorts" in yt_drv.typed[0]

    # 3b. Fail-loud when upload tap leaves Details screen still open
    yt_stuck = _FakeAndroidYouTubeDriver()
    yt_stuck.stage = "details"
    yt_stuck.force_stuck_after_upload = True
    ok_s, err_s = await execute_real_youtube_short_publish(
        driver=yt_stuck,
        title="Test Stuck",
        content="",
        tags=["Shorts"],
        mode="publish",
        visibility="public",
        mark_ai_content=False,
        humanize_typing=False,
        pre_warmup=False,
        media_paths=[vid_path],
        target_vectors=target_vecs,
        expected_durations=expected_durs,
        update_progress=_rec_prog,
    )
    assert ok_s is False and "仍停留在详情填写页" in err_s

    # 3c. Fail-loud when mark_ai_content=True and Altered content row missing
    yt_noai = _FakeAndroidYouTubeDriver()
    yt_noai.stage = "details"
    yt_noai.missing_ai_row = True
    ok_a, err_a = await execute_real_youtube_short_publish(
        driver=yt_noai,
        title="Test Missing AI",
        content="",
        tags=[],
        mode="publish",
        visibility="public",
        mark_ai_content=True,
        humanize_typing=False,
        pre_warmup=False,
        media_paths=[vid_path],
        target_vectors=target_vecs,
        expected_durations=expected_durs,
        update_progress=_rec_prog,
    )
    assert ok_a is False and "已修改的内容" in err_a

    # 3d. Risk gate returns CAPTCHA_BLOCK
    yt_risk = _FakeAndroidYouTubeDriver()
    yt_risk.force_risk = True
    ok_r, err_r = await execute_real_youtube_short_publish(
        driver=yt_risk,
        title="Test Risk",
        content="",
        tags=[],
        mode="publish",
        visibility="public",
        mark_ai_content=False,
        humanize_typing=False,
        pre_warmup=False,
        media_paths=[vid_path],
        target_vectors=target_vecs,
        expected_durations=expected_durs,
        update_progress=_rec_prog,
    )
    assert ok_r is False and err_r == "CAPTCHA_BLOCK"

    # 4. REST API + Virtual execution + cross-platform dedup & RecentPublishBrowser isolation
    udid = await device_manager.spawn_virtual_device(alias="YT演示机", platform="android")
    app = create_app()
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 4a. Reject image-only payload when target_platform="youtube"
            bad_res = await client.post(
                "/api/publish",
                json={
                    "device_udid": udid,
                    "target_platform": "youtube",
                    "title": "Images should fail",
                    "images": [str(t_png)],
                    "respect_golden_window": False,
                },
            )
            assert bad_res.status_code == 422

            # 4b. Publish SAME video to Xiaohongshu AND YouTube Shorts (cross-platform dedup MUST allow both!)
            xhs_res = await client.post(
                "/api/publish",
                json={
                    "device_udid": udid,
                    "target_platform": "xiaohongshu",
                    "title": "小红书同源视频",
                    "videos": [str(vid_path)],
                    "respect_golden_window": False,
                },
            )
            assert xhs_res.status_code == 200

            yt_res = await client.post(
                "/api/publish/upload",
                data={
                    "device_udid": udid,
                    "target_platform": "youtube",
                    "youtube_visibility": "unlisted",
                    "title": "YouTube Same Video Short",
                    "tags": "Shorts,AIStyle",
                    "mode": "publish",
                    "mark_ai_content": "true",
                    "respect_golden_window": "false",
                },
                files=[("files", ("short_01.mp4", vid_path.read_bytes(), "video/mp4"))],
            )
            assert yt_res.status_code == 200
            yt_task_id = yt_res.json()["task_ids"][0]
            assert yt_res.json()["tasks"][0]["target_platform"] == "youtube"
            assert yt_res.json()["tasks"][0]["youtube_visibility"] == "unlisted"

            # Execute queued YouTube task on virtual device
            await publish_manager._execute_task(yt_task_id)

            # Filter tasks by target_platform="youtube"
            yt_list = await client.get("/api/publish/tasks?target_platform=youtube")
            assert yt_list.status_code == 200
            yt_rows = yt_list.json()
            assert len(yt_rows) == 1
            assert yt_rows[0]["status"] == "completed"
            assert yt_rows[0]["within_recent_window"] is False  # Never routed into XHS post-publish browse!

            # RecentPublishBrowser ignores YouTube tasks
            async with isolated_db() as db:
                recent_xhs = await publish_manager.browser.list_recent_published_tasks(db, 60)
                assert all(r.target_platform == "xiaohongshu" for r in recent_xhs)

            # Launch YouTube single-device & group endpoints succeed
            r_launch = await client.post(f"/api/devices/{udid}/launch-youtube")
            assert r_launch.status_code == 200 and r_launch.json()["ok"] is True
            r_grp = await client.post(
                "/api/group/command",
                json={"udids": [udid], "action": "launch_youtube", "jitter": False},
            )
            assert r_grp.status_code == 200 and r_grp.json()["ok"] is True
    finally:
        await device_manager.remove_virtual_device(udid)
