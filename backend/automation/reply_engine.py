from __future__ import annotations

import hashlib
import json
import random
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.automation.ocr_perception import compact_match_text, users_match
from backend.config import DEFAULT_SPINTAX_VARS, SCREENSHOT_DIR
from backend.models.orm import (
    AppSetting,
    Device,
    DmRule,
    IntentRule,
    NoteLinkMapping,
    PendingNote,
    RepliedRecord,
    SafeWordReplacement,
)
from backend.services.ai_service import generate_ai_reply
from backend.services.spintax import apply_safe_words, render_spintax


@dataclass
class ReplyDecision:
    action: str  # send | skip | needs_human | like_only
    intent_type: str
    reply_text: str
    match_source: str  # rule | note_mapping | ai | fallback | dedup
    like_comment: bool = False
    album_photo_index: int | None = None
    reason: str = ""
    pending_note_created: bool = False


OFFPLATFORM_RISK_CUES = (
    "微信",
    "微信号",
    "加微",
    "加v",
    "vx",
    "v信",
    "绿泡泡",
    "小绿",
    "扣扣",
    "qq",
    "二维码",
    "淘宝",
    "某宝",
    "拼多多",
    "pdd",
    "滴滴我",
    "私我",
    "外链",
    "http://",
    "https://",
    "小🍊",
    "🍎",
)

FALLBACK_CHAT_TEMPLATES = (
    "{哈哈|}谢谢{call}支持{ending} {开心分享给你|平时自己也很喜欢这样穿} {emoji}",
    "{收到啦|看到啦}{ending} {谢谢喜欢呀|一起交流好看搭配} {emoji}",
    "谢谢{call}{ending} {后面还会继续更更多日常|你喜欢就好呀} {emoji}",
)


def _find_offplatform_cues(text: str) -> list[str]:
    low = (text or "").lower()
    return [cue for cue in OFFPLATFORM_RISK_CUES if cue in low]


def _reply_similarity(a: str, b: str) -> float:
    ca = re.sub(r"[^\w\u4e00-\u9fff]+", "", (a or "").lower())
    cb = re.sub(r"[^\w\u4e00-\u9fff]+", "", (b or "").lower())
    if not ca or not cb:
        return 0.0
    return SequenceMatcher(None, ca, cb).ratio()


def _is_non_question_praise(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    question_cues = ("?", "？", "吗", "呢", "几", "多少", "怎么", "什么", "哪个", "哪家", "哪里", "求", "链接", "同款", "适合")
    return not any(q in t for q in question_cues)


def compute_comment_hash(user_name: str, comment_text: str) -> str:
    raw = f"{user_name.strip()}::{comment_text.strip()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def canonical_comment_key(comment_text: str) -> str:
    """Normalize OCR/XML comment text across ellipsis, '@点点 ai' spacing, and emoji/symbol drift."""
    s = (comment_text or "").replace("\ufffc", " ").replace("…", " ").replace("⋯", " ").strip()
    s = re.sub(r"@点点\s*(?:ai)?", "@点点", s, flags=re.IGNORECASE)
    return compact_match_text(s)


def records_refer_same_comment(
    u1: str, c1: str, u2: str, c2: str, existing_reply: str = ""
) -> bool:
    """Check whether two scanned records describe the same notification comment despite OCR drift."""
    nc1 = canonical_comment_key(c1)
    nc2 = canonical_comment_key(c2)
    if not nc1 or not nc2:
        return False

    u_match = users_match(u1, u2)
    # Exact canonical comment match
    if nc1 == nc2:
        # Short comments (e.g. '酒红开衫') still require compatible user; long unique strings tolerate severe OCR user corruption
        return u_match or len(nc1) >= 12

    # Quoted reply vs parent+quote concatenation (e.g. XML '买' vs OCR '买 您是想看酒红开衫...')
    longer, shorter = (nc1, nc2) if len(nc1) >= len(nc2) else (nc2, nc1)
    if shorter and longer.startswith(shorter):
        rem = longer[len(shorter) :]
        norm_reply = canonical_comment_key(existing_reply)
        if u_match and rem:
            if norm_reply and (rem[:6] in norm_reply or norm_reply[:6] in rem):
                return True
            if len(rem) >= 6:
                return True
        if len(shorter) >= 12:
            return True
    return False


def compute_note_fingerprint(note_title: str) -> str:
    normalized = (note_title or "default_note").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]


def is_placeholder_note_title(note_title: str) -> bool:
    """True when title is a fallback/unresolved/metadata label rather than a real note title."""
    t = (note_title or "").strip()
    if not t or t in ("default_note", "小红书笔记互动", "未识别标题笔记"):
        return True
    if t.startswith("未归类笔记") or t.startswith("编辑于"):
        return True
    if "含ai生成" in t.lower() or "浏览" in t and "编辑于" in t:
        return True
    return False


def note_titles_compatible(
    t1: str, fp1: str, t2: str, fp2: str, *, allow_placeholder: bool = True
) -> bool:
    """True when two titles likely refer to the same note across emoji/truncation/fallback drift."""
    if fp1 and fp2 and fp1 == fp2:
        return True
    if allow_placeholder and (is_placeholder_note_title(t1) or is_placeholder_note_title(t2)):
        return True
    nt1 = compact_match_text(t1)
    nt2 = compact_match_text(t2)
    if not nt1 or not nt2:
        return allow_placeholder
    if nt1 == nt2:
        return True
    shorter, longer = (nt1, nt2) if len(nt1) <= len(nt2) else (nt2, nt1)
    return len(shorter) >= 6 and shorter in longer


def reply_matches_self_text(comment_text: str, reply_text: str) -> bool:
    """Detect when a pulled card text is actually our own previously sent reply text (e.g. quoted reply leak)."""
    c_norm = canonical_comment_key((comment_text or "").replace("您", "你"))
    r_norm = canonical_comment_key((reply_text or "").replace("您", "你"))
    if len(c_norm) < 8 or len(r_norm) < 8:
        return False
    if c_norm == r_norm or c_norm in r_norm or r_norm in c_norm:
        return True
    return SequenceMatcher(None, c_norm, r_norm).ratio() >= 0.78


def find_matching_comment_record(
    rows: list[RepliedRecord],
    note_title: str,
    user_name: str,
    comment_text: str,
    *,
    skip_pending: bool = False,
) -> RepliedRecord | None:
    """Find an existing RepliedRecord matching the comment across OCR/title/self-reply drift."""
    note_fp = compute_note_fingerprint(note_title)
    c_hash = compute_comment_hash(user_name, comment_text)
    candidates = [r for r in rows if not (skip_pending and r.status == "pending")]

    # Pass 1: exact note_fingerprint match first
    for r in candidates:
        if r.note_fingerprint != note_fp:
            continue
        if r.comment_hash == c_hash or records_refer_same_comment(
            r.user_name, r.comment_text, user_name, comment_text, r.reply_text
        ):
            return r
        if r.status == "sent" and reply_matches_self_text(comment_text, r.reply_text) and users_match(r.user_name, user_name):
            return r

    # Pass 2: cross-title match when note title had emoji/truncation/fallback drift
    for r in candidates:
        if r.note_fingerprint == note_fp:
            continue
        title_ok = note_titles_compatible(r.note_title, r.note_fingerprint, note_title, note_fp)
        if not title_ok:
            continue
        if r.comment_hash == c_hash or records_refer_same_comment(
            r.user_name, r.comment_text, user_name, comment_text, r.reply_text
        ):
            return r
        if r.status == "sent" and reply_matches_self_text(comment_text, r.reply_text) and users_match(r.user_name, user_name):
            return r

    return None


def _is_ui_chrome_comment_row(row: RepliedRecord) -> bool:
    """Identify rows parsed from XHS note chrome/badges rather than a real fan comment."""
    uname = (row.user_name or "").strip()
    comment = (row.comment_text or "").strip()
    if uname in {"置顶评论", "置顶", "作者赞过", "热评", "神评", "首评", "精选", "评论区", "相关搜索"}:
        return True
    if uname.startswith(("赞和收藏", "赞和评论", "有话要说", "快来评论", "说点什么")) or re.match(
        r"^评论\s*\d+", uname
    ):
        return True
    if ("有话要说" in comment and "快来评论" in comment) or re.match(r"^评论\s*\d+\s*=", comment):
        return True
    return False


def _is_corrupted_comment_row(row: RepliedRecord) -> bool:
    """Identify legacy OCR-garbled rows (metadata headers, author-reply timestamps) that are not real fan comments."""
    if _is_ui_chrome_comment_row(row):
        return True
    title = (row.note_title or "").strip()
    comment = (row.comment_text or "").strip()
    if title.startswith("编辑于") or ("含ai生成" in title.lower()):
        return True
    if re.search(r"(?:^|\s)回复\s+\S+(?:\s+\S+){0,2}\s+作者\s*$", comment):
        return True
    if not comment:
        return True
    return False


async def cleanup_dirty_comment_records(
    db: AsyncSession,
    *,
    device_udid: str = "",
    valid_note_titles: set[str] | None = None,
) -> int:
    """Remove corrupted/self-leaked/duplicate non-sent comment rows (and foreign notes when full profile titles are known)."""
    stmt = select(RepliedRecord).where(RepliedRecord.channel == "comment")
    if device_udid:
        stmt = stmt.where(RepliedRecord.device_udid == device_udid)
    rows = list((await db.execute(stmt.order_by(RepliedRecord.id.asc()))).scalars().all())
    if not rows:
        return 0

    sent_by_dev: dict[str, list[RepliedRecord]] = {}
    for r in rows:
        if r.status == "sent" and not _is_ui_chrome_comment_row(r):
            sent_by_dev.setdefault(r.device_udid, []).append(r)

    valid_fps = {
        (vt.strip(), compute_note_fingerprint(vt.strip()))
        for vt in (valid_note_titles or set())
        if vt and vt.strip() and not is_placeholder_note_title(vt.strip())
    }

    to_delete_ids: set[int] = set()
    for r in rows:
        # UI chrome rows (e.g. '置顶评论' / '赞和收藏 176') are always parsing artifacts, even if marked sent.
        if _is_ui_chrome_comment_row(r):
            to_delete_ids.add(r.id)
            continue
        if r.status == "sent":
            continue
        if _is_corrupted_comment_row(r):
            to_delete_ids.add(r.id)
            continue
        if any(reply_matches_self_text(r.comment_text, s.reply_text) for s in sent_by_dev.get(r.device_udid, [])):
            to_delete_ids.add(r.id)
            continue
        if valid_fps and not is_placeholder_note_title(r.note_title):
            if not any(
                note_titles_compatible(r.note_title, r.note_fingerprint, vt, vfp, allow_placeholder=False)
                for vt, vfp in valid_fps
            ):
                to_delete_ids.add(r.id)

    # Deduplicate remaining rows referencing the exact same fan comment on a compatible note.
    status_rank = {"sent": 5, "needs_human": 4, "pending": 3, "failed": 2, "skipped": 1}
    survivors: list[RepliedRecord] = []
    # Sort best-first so the canonical surviving record comes first.
    candidates = sorted(
        (r for r in rows if r.id not in to_delete_ids),
        key=lambda r: (
            status_rank.get(r.status, 0),
            0 if is_placeholder_note_title(r.note_title) else 1,
            r.id,
        ),
        reverse=True,
    )
    for r in candidates:
        dup = next(
            (
                kept
                for kept in survivors
                if kept.device_udid == r.device_udid
                and note_titles_compatible(
                    kept.note_title, kept.note_fingerprint, r.note_title, r.note_fingerprint
                )
                and (
                    kept.comment_hash == r.comment_hash
                    or records_refer_same_comment(
                        kept.user_name, kept.comment_text, r.user_name, r.comment_text, kept.reply_text
                    )
                )
            ),
            None,
        )
        if dup is not None:
            to_delete_ids.add(r.id)
        else:
            survivors.append(r)

    if not to_delete_ids:
        return 0
    for r in rows:
        if r.id in to_delete_ids:
            await db.delete(r)
    await db.commit()
    return len(to_delete_ids)


def _split_keywords(raw: str) -> list[str]:
    return [part.strip().lower() for part in raw.replace("，", ",").replace("\n", ",").split(",") if part.strip()]


def _match_keywords(text: str, keywords_raw: str, exclude_raw: str = "") -> bool:
    low = text.lower()
    excludes = _split_keywords(exclude_raw)
    if any(ex in low for ex in excludes):
        return False
    kws = _split_keywords(keywords_raw)
    return any(kw in low for kw in kws)


def _load_spintax_vars(setting: AppSetting) -> dict[str, str]:
    try:
        parsed = json.loads(setting.spintax_vars_json or "{}")
        if isinstance(parsed, dict):
            return {**DEFAULT_SPINTAX_VARS, **{str(k): str(v) for k, v in parsed.items()}}
    except Exception:
        pass
    return dict(DEFAULT_SPINTAX_VARS)


async def _ensure_pending_note(
    db: AsyncSession,
    *,
    device_udid: str,
    note_title: str,
    sample_comment: str,
    screenshot_bytes: bytes | None,
) -> bool:
    fp = compute_note_fingerprint(note_title)
    existing = (
        await db.execute(select(PendingNote).where(PendingNote.note_fingerprint == fp))
    ).scalars().first()
    if existing:
        return False

    shot_path = ""
    if screenshot_bytes:
        file_path = SCREENSHOT_DIR / f"pending_{fp}.jpg"
        file_path.write_bytes(screenshot_bytes)
        shot_path = f"/api/screenshots/{file_path.name}"

    db.add(
        PendingNote(
            note_fingerprint=fp,
            note_title=note_title or "未识别标题笔记",
            sample_comment=sample_comment[:300],
            screenshot_path=shot_path,
            device_udid=device_udid,
            status="pending",
        )
    )
    await db.flush()
    return True


async def decide_reply(
    db: AsyncSession,
    *,
    device: Device,
    channel: str,
    note_title: str,
    user_name: str,
    comment_text: str,
    screenshot_bytes: bytes | None = None,
    check_dedup: bool = True,
    allow_like_only: bool = True,
) -> ReplyDecision:
    setting = await db.get(AppSetting, 1)
    if setting is None:
        setting = AppSetting(id=1)

    note_fp = compute_note_fingerprint(note_title)

    if check_dedup:
        dev_rows = (
            await db.execute(
                select(RepliedRecord)
                .where(
                    RepliedRecord.device_udid == device.udid,
                    RepliedRecord.channel == channel,
                )
                .order_by(RepliedRecord.id.desc())
                .limit(500)
            )
        ).scalars().all()
        dup = find_matching_comment_record(
            list(dev_rows), note_title, user_name, comment_text, skip_pending=True
        )
        if dup is not None:
            return ReplyDecision(
                action="skip",
                intent_type=dup.intent_type or "DEDUP",
                reply_text="",
                match_source="dedup",
                reason="命中去重记录，跳过重复回复",
            )

        if channel == "comment" and user_name:
            user_replies_count = sum(
                1
                for r in dev_rows
                if r.status == "sent"
                and users_match(r.user_name, user_name)
                and note_titles_compatible(r.note_title, r.note_fingerprint, note_title, note_fp, allow_placeholder=False)
            )
            if user_replies_count >= setting.single_user_per_note_limit:
                return ReplyDecision(
                    action="needs_human",
                    intent_type="FOLLOW_UP",
                    reply_text="",
                    match_source="dedup",
                    reason=f"同一粉丝在本笔记已回复 {user_replies_count} 次，追问转为待人工处理",
                )

    # High-intent commercial/collab lead check
    if _match_keywords(comment_text, setting.high_intent_keywords):
        return ReplyDecision(
            action="needs_human",
            intent_type="HIGH_INTENT",
            reply_text="",
            match_source="rule",
            reason="检测到商务/合作/定制等高意向评论，已转待人工并触发提醒",
        )

    spintax_vars = _load_spintax_vars(setting)
    safe_rules = (await db.execute(select(SafeWordReplacement).where(SafeWordReplacement.enabled.is_(True)))).scalars().all()

    intent_type = "PRAISE_CHAT"
    raw_reply = ""
    template_used = ""
    match_source = "fallback"
    like_comment = device.auto_like
    album_photo_index: int | None = None
    pending_created = False
    matched_rule_obj: IntentRule | None = None

    if channel == "dm":
        dm_rules = (
            await db.execute(select(DmRule).where(DmRule.enabled.is_(True)).order_by(DmRule.priority.asc()))
        ).scalars().all()
        for rule in dm_rules:
            if _match_keywords(comment_text, rule.keywords):
                intent_type = "LINK_REQUEST"
                raw_reply = render_spintax(rule.reply_text, spintax_vars)
                album_photo_index = rule.album_photo_index
                match_source = "rule"
                break
        # Check note mapping dm_guide_text if note_title matches
        if not raw_reply:
            mappings = (await db.execute(select(NoteLinkMapping).where(NoteLinkMapping.enabled.is_(True)))).scalars().all()
            for mp in mappings:
                if (mp.note_title_keyword and mp.note_title_keyword.lower() in note_title.lower()) or _match_keywords(
                    comment_text, mp.item_keywords
                ):
                    if mp.dm_guide_text:
                        intent_type = "LINK_REQUEST"
                        raw_reply = render_spintax(mp.dm_guide_text, spintax_vars)
                        album_photo_index = mp.album_photo_index
                        match_source = "note_mapping"
                        mp.hit_count += 1
                        break
    else:
        # Comment channel
        rules = (
            await db.execute(select(IntentRule).where(IntentRule.enabled.is_(True)).order_by(IntentRule.priority.asc()))
        ).scalars().all()

        matched_rule: IntentRule | None = None
        for rule in rules:
            if rule.group_scope not in ("all", "", device.group_name):
                continue
            if _match_keywords(comment_text, rule.keywords, rule.exclude_keywords):
                matched_rule = rule
                break

        if matched_rule and matched_rule.intent_type == "IGNORE_RISK":
            return ReplyDecision(
                action="skip",
                intent_type="IGNORE_RISK",
                reply_text="",
                match_source="rule",
                reason=f"命中屏蔽规则 [{matched_rule.name}]，静默跳过",
            )

        use_rules = setting.reply_engine_mode in ("rules_only", "rules_first_ai_fallback")
        if use_rules and matched_rule:
            matched_rule_obj = matched_rule
            intent_type = matched_rule.intent_type
            like_comment = matched_rule.like_comment and device.auto_like

            if intent_type == "LINK_REQUEST":
                mappings = (
                    await db.execute(select(NoteLinkMapping).where(NoteLinkMapping.enabled.is_(True)))
                ).scalars().all()
                matched_mapping: NoteLinkMapping | None = None
                for mp in mappings:
                    title_hit = bool(mp.note_title_keyword and mp.note_title_keyword.lower() in note_title.lower())
                    item_hit = bool(mp.item_keywords and _match_keywords(comment_text, mp.item_keywords))
                    if title_hit or item_hit:
                        matched_mapping = mp
                        break

                if matched_mapping:
                    matched_mapping.hit_count += 1
                    template_used = matched_mapping.reply_template
                    raw_reply = render_spintax(template_used, spintax_vars)
                    match_source = "note_mapping"
                else:
                    pending_created = await _ensure_pending_note(
                        db,
                        device_udid=device.udid,
                        note_title=note_title,
                        sample_comment=comment_text,
                        screenshot_bytes=screenshot_bytes,
                    )
                    template_used = matched_rule.template
                    raw_reply = render_spintax(template_used, spintax_vars)
                    match_source = "rule"
            else:
                template_used = matched_rule.template
                raw_reply = render_spintax(template_used, spintax_vars)
                match_source = "rule"

    # Praise/short non-question comments -> often like-only to avoid spamming 100% replies
    like_only_pct = max(0, min(100, int(getattr(setting, "praise_like_only_pct", 60) or 0)))
    if (
        channel == "comment"
        and allow_like_only
        and like_only_pct > 0
        and match_source != "note_mapping"
        and intent_type == "PRAISE_CHAT"
        and _is_non_question_praise(comment_text)
        and (matched_rule_obj is None or matched_rule_obj.intent_type == "PRAISE_CHAT")
        and random.randint(1, 100) <= like_only_pct
    ):
        return ReplyDecision(
            action="like_only",
            intent_type="PRAISE_CHAT",
            reply_text="",
            match_source=match_source,
            like_comment=True,
            reason="纯夸赞/非提问评论按拟人比例仅点赞不回复，降低同质回复风控",
        )

    # Optional AI mode or fallback
    is_local_ai = "127.0.0.1" in setting.ai_base_url or "localhost" in setting.ai_base_url
    should_call_ai = (
        setting.ai_enabled
        and (bool(setting.ai_api_key.strip()) or is_local_ai)
        and (
            setting.reply_engine_mode == "ai_only"
            or (setting.reply_engine_mode == "rules_first_ai_fallback" and not raw_reply)
        )
    )
    if should_call_ai:
        try:
            ai_intent, ai_text = await generate_ai_reply(
                base_url=setting.ai_base_url,
                api_key=setting.ai_api_key,
                model=setting.ai_model,
                system_prompt=device.persona_prompt or setting.ai_system_prompt,
                note_title=note_title,
                comment_text=comment_text,
                channel=channel,
                known_link_hint=raw_reply,
                screenshot_bytes=screenshot_bytes,
                use_vision=setting.ai_use_vision,
            )
            if ai_intent == "IGNORE_RISK":
                return ReplyDecision(
                    action="skip",
                    intent_type="IGNORE_RISK",
                    reply_text="",
                    match_source="ai",
                    reason="AI 判定为低质/广告/风险评论，跳过回复",
                )
            if ai_text:
                intent_type = ai_intent
                raw_reply = ai_text
                match_source = "ai"
        except Exception as exc:
            if not raw_reply:
                return ReplyDecision(
                    action="needs_human",
                    intent_type=intent_type,
                    reply_text="",
                    match_source="ai",
                    reason=f"AI 调用失败且无规则兜底：{exc}",
                )

    if not raw_reply:
        # Safe polite non-marketing fallback
        template_used = random.choice(FALLBACK_CHAT_TEMPLATES)
        raw_reply = render_spintax(template_used, spintax_vars)
        match_source = "fallback"

    safe_text, blocked, triggered = apply_safe_words(raw_reply, safe_rules)
    if blocked:
        return ReplyDecision(
            action="needs_human",
            intent_type=intent_type,
            reply_text=safe_text,
            match_source=match_source,
            reason=f"触发高危违禁词拦截至待人工处理：{', '.join(triggered)}",
            pending_note_created=pending_created,
        )

    # Strict public-comment off-platform diversion guard
    if channel == "comment" and bool(getattr(setting, "public_comment_block_offplatform", True)):
        off_cues = _find_offplatform_cues(safe_text)
        if off_cues:
            return ReplyDecision(
                action="needs_human",
                intent_type=intent_type,
                reply_text=safe_text,
                match_source=match_source,
                reason=f"公域评论命中引流/谐音敏感词（{', '.join(off_cues[:4])}），已转待人工避免限流",
                pending_note_created=pending_created,
            )

    # Anti-repeat similarity check against recent 20 sent replies on this device
    sim_threshold = max(0.40, min(0.95, float(getattr(setting, "reply_dedup_similarity_pct", 70) or 70) / 100.0))
    recent_texts = (
        await db.execute(
            select(RepliedRecord.reply_text)
            .where(
                RepliedRecord.device_udid == device.udid,
                RepliedRecord.channel == channel,
                RepliedRecord.status == "sent",
            )
            .order_by(RepliedRecord.created_at.desc())
            .limit(20)
        )
    ).scalars().all()
    recent_nonempty = [t for t in recent_texts if t and t.strip()]

    def _max_sim(cand: str) -> float:
        return max((_reply_similarity(cand, old) for old in recent_nonempty), default=0.0)

    if recent_nonempty and _max_sim(safe_text) >= sim_threshold:
        best_cand = safe_text
        best_sim = _max_sim(safe_text)
        reroll_source = template_used or raw_reply
        for _ in range(8):
            alt_raw = render_spintax(reroll_source, spintax_vars)
            alt_safe, alt_blocked, _ = apply_safe_words(alt_raw, safe_rules)
            if alt_blocked:
                continue
            if channel == "comment" and bool(getattr(setting, "public_comment_block_offplatform", True)) and _find_offplatform_cues(alt_safe):
                continue
            sim = _max_sim(alt_safe)
            if sim < best_sim:
                best_sim = sim
                best_cand = alt_safe
            if sim < sim_threshold:
                break

        if best_sim >= sim_threshold:
            prefix = random.choice(("哈哈 ", "嗯嗯~ ", "刚看到呀，", "对的，"))
            suffix = random.choice((" 希望帮到你", " ~", " 嘻嘻", " 欢迎常来玩"))
            varied = f"{prefix}{best_cand}{suffix}".strip()
            if _max_sim(varied) < best_sim:
                best_cand = varied
                best_sim = _max_sim(varied)

        if best_sim >= 0.88 and channel == "comment" and allow_like_only and intent_type == "PRAISE_CHAT":
            return ReplyDecision(
                action="like_only",
                intent_type=intent_type,
                reply_text="",
                match_source=match_source,
                like_comment=True,
                reason="近期回复文本重复度过高，自动转为仅点赞不回复防止刷屏判定",
            )
        safe_text = best_cand

    return ReplyDecision(
        action="send",
        intent_type=intent_type,
        reply_text=safe_text,
        match_source=match_source,
        like_comment=like_comment,
        album_photo_index=album_photo_index,
        reason="匹配成功" + (f"（已自动替换安全词: {', '.join(triggered)}）" if triggered else ""),
        pending_note_created=pending_created,
    )
