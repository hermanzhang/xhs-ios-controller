from __future__ import annotations

import asyncio
import io
import json
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from backend.config import OCR_BINARY


@dataclass
class OCRBlock:
    text: str
    x: float
    y: float
    w: float
    h: float

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0


@dataclass
class ScreenPerception:
    scene: str  # XHS_CAPTCHA_BLOCK | XHS_LOGIN_EXPIRED | XHS_MESSAGES_LIST | XHS_COMMENT_NOTIFICATIONS | XHS_NOTE_DETAIL | XHS_DM_CHAT | XHS_HOME_FEED | XHS_SEARCH_RESULTS | XHS_PROFILE | XHS_SUBPAGE | OTHER
    blocks: list[OCRBlock]
    full_text: str
    is_risk_blocked: bool = False
    risk_reason: str = ""


SCENE_LABELS: dict[str, str] = {
    "XHS_COMMENT_NOTIFICATIONS": "收到的评论和@",
    "XHS_MESSAGES_LIST": "消息列表",
    "XHS_HOME_FEED": "首页/发现流",
    "XHS_PROFILE": "个人主页",
    "XHS_CREATOR_PROFILE": "博主账号主页",
    "XHS_SEARCH_RESULTS": "搜索结果页",
    "XHS_NOTE_DETAIL": "笔记详情页",
    "XHS_DM_CHAT": "私信对话",
    "XHS_SUBPAGE": "小红书二级页面",
    "XHS_CAPTCHA_BLOCK": "风控验证码拦截",
    "XHS_LOGIN_EXPIRED": "登录失效拦截",
    "OTHER": "未知页面/桌面",
}


@dataclass
class ParsedCommentCard:
    user_name: str
    comment_text: str
    anchor_cy: float
    card_cx: float
    card_cy: float
    reply_btn: OCRBlock | None
    like_btn: OCRBlock | None
    thumb_box: tuple[float, float, float, float] | None = None


def parse_comment_notifications_from_xml(source_xml: str) -> list[ParsedCommentCard]:
    """Parse exact Unicode comment cards, buttons, and right-side thumbnail bounds from WDA XML."""
    raw = (source_xml or "").strip()
    if not raw or not raw.startswith("<"):
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []

    app = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    try:
        app_w = max(float(app.attrib.get("width", 414)) if app is not None else 414.0, 1.0)
        app_h = max(float(app.attrib.get("height", 896)) if app is not None else 896.0, 1.0)
    except (TypeError, ValueError):
        app_w, app_h = 414.0, 896.0

    badge_noise = {"你的粉丝", "（你的粉丝", "(你的粉丝", "作者", "关注", "互相关注", "去发布"}
    cards: list[ParsedCommentCard] = []

    for cell in root.iter("XCUIElementTypeCell"):
        if cell.attrib.get("visible", "true") != "true":
            continue
        try:
            cy_top = float(cell.attrib.get("y", 0))
            ch = float(cell.attrib.get("height", 0))
        except (TypeError, ValueError):
            continue
        if ch < 70 or cy_top < 40 or cy_top >= app_h - 45:
            continue

        statics: list[tuple[float, float, float, float, str, bool]] = []
        textviews: list[tuple[float, float, float, float, str]] = []
        thumbs: list[tuple[float, float, float, float]] = []

        for el in cell.iter():
            t = el.tag
            try:
                ex = float(el.attrib.get("x", 0))
                ey = float(el.attrib.get("y", 0))
                ew = float(el.attrib.get("width", 0))
                eh = float(el.attrib.get("height", 0))
            except (TypeError, ValueError):
                continue
            vis = el.attrib.get("visible", "true") == "true"
            if ew <= 0 or eh <= 0:
                continue

            if t == "XCUIElementTypeStaticText":
                txt = (el.attrib.get("value") or el.attrib.get("label") or el.attrib.get("name") or "").strip()
                if txt:
                    statics.append((ex, ey, ew, eh, txt, vis))
            elif t == "XCUIElementTypeTextView":
                txt = (el.attrib.get("value") or el.attrib.get("label") or "").replace("\ufffc", " ").strip()
                txt = re.sub(r"\s+", " ", txt)
                if txt:
                    textviews.append((ex, ey, ew, eh, txt))
            elif t in ("XCUIElementTypeImage", "XCUIElementTypeOther") and vis:
                if ex >= 0.78 * app_w and 25 <= ew <= 80 and 25 <= eh <= 80:
                    thumbs.append((ex / app_w, ey / app_h, ew / app_w, eh / app_h))

        anchor = next(
            (s for s in statics if s[5] and ("评论了你的" in s[4] or "回复了" in s[4])),
            None,
        )
        if anchor is None:
            continue
        anchor_y = anchor[1]
        anchor_cy = (anchor[1] + anchor[3] / 2.0) / app_h
        if not (0.08 <= anchor_cy <= 0.90):
            continue

        reply_el = next((s for s in statics if s[5] and s[4] == "回复" and s[0] < 0.45 * app_w), None)
        like_el = next(
            (s for s in statics if s[5] and (s[4] == "赞" or "♡" in s[4]) and 0.25 * app_w <= s[0] <= 0.65 * app_w),
            None,
        )
        user_candidates = sorted(
            (
                s
                for s in statics
                if s[0] < 0.72 * app_w
                and cy_top <= s[1] < anchor_y - 2
                and s[4].strip() not in badge_noise
                and "收到的评论" not in s[4]
            ),
            key=lambda s: s[0],
        )
        user_name = (user_candidates[0][4].strip() if user_candidates else "小红书粉丝")[:32] or "小红书粉丝"

        if textviews:
            comment_text = textviews[0][4]
        else:
            body_lines = [
                s[4]
                for s in statics
                if s[1] > anchor_y + 8
                and (reply_el is None or s[1] < reply_el[1] - 8)
                and s[0] < 0.75 * app_w
                and s[4] not in ("回复", "赞")
            ]
            comment_text = " ".join(body_lines).strip()
        if not comment_text:
            continue

        reply_btn = (
            OCRBlock(
                text="回复",
                x=reply_el[0] / app_w,
                y=reply_el[1] / app_h,
                w=reply_el[2] / app_w,
                h=reply_el[3] / app_h,
            )
            if reply_el is not None
            else None
        )
        like_btn = (
            OCRBlock(
                text="赞",
                x=like_el[0] / app_w,
                y=like_el[1] / app_h,
                w=like_el[2] / app_w,
                h=like_el[3] / app_h,
            )
            if like_el is not None
            else None
        )
        cards.append(
            ParsedCommentCard(
                user_name=user_name,
                comment_text=comment_text,
                anchor_cy=anchor_cy,
                card_cx=0.45,
                card_cy=min(0.86, anchor_cy + 0.03),
                reply_btn=reply_btn,
                like_btn=like_btn,
                thumb_box=thumbs[0] if thumbs else None,
            )
        )
    return cards


def parse_comment_notifications(blocks: list[OCRBlock], source_xml: str = "") -> list[ParsedCommentCard]:
    """Extract structured comment items and action buttons from Xiaohongshu '收到的评论和@' screen."""
    xml_cards = parse_comment_notifications_from_xml(source_xml)
    if xml_cards:
        return xml_cards

    anchors = sorted(
        (b for b in blocks if 0.10 <= b.cy <= 0.90 and ("评论了你的" in b.text or "回复了" in b.text)),
        key=lambda b: b.cy,
    )
    cards: list[ParsedCommentCard] = []
    badge_noise = {"你的粉丝", "（你的粉丝", "(你的粉丝", "作者", "关注", "互相关注"}

    for idx, anchor in enumerate(anchors):
        next_y = anchors[idx + 1].cy - 0.055 if idx + 1 < len(anchors) else 0.96

        # Action row directly below the comment body
        action_candidates = [b for b in blocks if anchor.cy + 0.01 < b.cy < next_y]
        reply_btn = next((b for b in action_candidates if "回复" in b.text and b.cx < 0.38), None)
        like_btn = next(
            (
                b
                for b in action_candidates
                if ("赞" in b.text or "♡" in b.text)
                and 0.28 <= b.cx <= 0.60
                and (reply_btn is None or abs(b.cy - reply_btn.cy) <= 0.03)
            ),
            None,
        )

        # User nickname directly above the anchor line
        user_candidates = sorted(
            (
                b
                for b in blocks
                if max(0.09, anchor.cy - 0.065) <= b.cy < anchor.cy - 0.005
                and b.cx < 0.75
                and b.text.strip() not in badge_noise
                and "收到的评论" not in b.text
            ),
            key=lambda b: b.x,
        )
        raw_user = user_candidates[0].text.strip() if user_candidates else "小红书粉丝"
        for noise in ("（你的粉丝", "(你的粉丝", "你的粉丝"):
            raw_user = raw_user.replace(noise, "").strip()
        user_name = raw_user[:32] or "小红书粉丝"

        # Comment text lines between anchor and action row
        text_end_y = (reply_btn.cy - 0.015) if reply_btn else (next_y - 0.02)
        body_blocks = [
            b.text.strip()
            for b in blocks
            if anchor.cy + 0.01 < b.cy < text_end_y
            and b.cx < 0.80
            and "回复" not in b.text
        ]
        comment_text = " ".join(t for t in body_blocks if t)
        if not comment_text:
            continue

        cards.append(
            ParsedCommentCard(
                user_name=user_name,
                comment_text=comment_text,
                anchor_cy=anchor.cy,
                card_cx=0.45,
                card_cy=min(0.86, anchor.cy + 0.03),
                reply_btn=reply_btn,
                like_btn=like_btn,
            )
        )
    return cards


def extract_profile_note_covers(image_bytes: bytes, source_xml: str) -> list[tuple[str, bytes]]:
    """Extract (note_title, jpeg_cover_bytes) pairs from visible published note cards on XHS_PROFILE."""
    raw = (source_xml or "").strip()
    if not image_bytes or not raw or not raw.startswith("<"):
        return []
    try:
        root = ET.fromstring(raw)
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    except Exception:
        return []

    pw, ph = img.size
    app = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    try:
        aw = max(float(app.attrib.get("width", 414)) if app is not None else 414.0, 1.0)
        ah = max(float(app.attrib.get("height", 896)) if app is not None else 896.0, 1.0)
    except (TypeError, ValueError):
        aw, ah = 414.0, 896.0

    results: list[tuple[str, bytes]] = []
    skip_texts = {"笔记", "视频", "日常", "收藏", "赞过", "草稿箱"}
    for cell in root.iter("XCUIElementTypeCell"):
        if cell.attrib.get("visible", "true") != "true":
            continue
        lbl = (cell.attrib.get("label") or cell.attrib.get("name") or "").strip()
        if lbl not in ("笔记", "视频") and "来自" not in lbl:
            continue
        imgs = [
            ch
            for ch in cell.iter("XCUIElementTypeImage")
            if float(ch.attrib.get("width", 0) or 0) >= 120 and float(ch.attrib.get("height", 0) or 0) >= 120
        ]
        if not imgs:
            continue
        img_el = imgs[0]
        try:
            ix = float(img_el.attrib.get("x", 0))
            iy = float(img_el.attrib.get("y", 0))
            iw = float(img_el.attrib.get("width", 0))
            ih = float(img_el.attrib.get("height", 0))
        except (TypeError, ValueError):
            continue
        img_bottom = iy + ih
        # Title sits just below the cover image inside the cell (above author/time row)
        title_candidates: list[tuple[float, str]] = []
        for st in cell.iter("XCUIElementTypeStaticText"):
            txt = (st.attrib.get("value") or st.attrib.get("label") or "").strip()
            if not txt or txt in skip_texts or "草稿箱" in txt or txt.isdigit():
                continue
            try:
                sy = float(st.attrib.get("y", 0))
            except (TypeError, ValueError):
                continue
            if sy >= img_bottom - 6:
                title_candidates.append((sy, txt))
        title_candidates.sort(key=lambda item: item[0])
        if not title_candidates:
            continue
        note_title = title_candidates[0][1][:80]
        if "小时前" in note_title or "天前" in note_title or note_title.startswith("昨天"):
            continue

        x1 = max(0, int(ix / aw * pw))
        y1 = max(0, int(iy / ah * ph))
        x2 = min(pw, int((ix + iw) / aw * pw))
        y2 = min(ph, int((iy + ih) / ah * ph))
        if x2 - x1 < 40 or y2 - y1 < 40:
            continue
        buf = io.BytesIO()
        img.crop((x1, y1, x2, y2)).save(buf, format="JPEG", quality=88)
        results.append((note_title, buf.getvalue()))
    return results


CAPTCHA_CUES = (
    "安全验证",
    "滑块验证",
    "拖动滑块",
    "向右滑动",
    "请完成验证",
    "操作过于频繁",
    "操作频繁",
    "网络异常或账号受限",
    "人机验证",
)

LOGIN_CUES = ("登录后查看更多", "手机号登录", "一键登录", "登录失效")


async def recognize_image_bytes(image_bytes: bytes) -> list[OCRBlock]:
    if not image_bytes:
        return []

    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp.write(image_bytes)
        tmp_path = Path(tmp.name)

    try:
        if OCR_BINARY.exists():
            proc = await asyncio.create_subprocess_exec(
                str(OCR_BINARY),
                str(tmp_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8.0)
            if proc.returncode == 0 and stdout:
                raw = json.loads(stdout.decode("utf-8"))
                return [
                    OCRBlock(
                        text=str(item.get("text", "")).strip(),
                        x=float(item.get("x", 0.0)),
                        y=float(item.get("y", 0.0)),
                        w=float(item.get("w", 0.0)),
                        h=float(item.get("h", 0.0)),
                    )
                    for item in raw
                    if str(item.get("text", "")).strip()
                ]
        # Fallback to tesseract CLI if Vision binary is absent
        proc = await asyncio.create_subprocess_exec(
            "tesseract",
            str(tmp_path),
            "stdout",
            "-l",
            "chi_sim+eng",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8.0)
        lines = [line.strip() for line in stdout.decode("utf-8", errors="ignore").splitlines() if line.strip()]
        return [OCRBlock(text=line, x=0.1, y=0.1 + i * 0.05, w=0.8, h=0.04) for i, line in enumerate(lines[:16])]
    except Exception:
        return []
    finally:
        tmp_path.unlink(missing_ok=True)


async def analyze_screen(image_bytes: bytes, source_xml: str = "") -> ScreenPerception:
    blocks = await recognize_image_bytes(image_bytes)
    joined = " | ".join(b.text for b in blocks)
    combined = f"{joined} {source_xml}"

    for cue in CAPTCHA_CUES:
        if cue in combined:
            return ScreenPerception(
                scene="XHS_CAPTCHA_BLOCK",
                blocks=blocks,
                full_text=joined,
                is_risk_blocked=True,
                risk_reason=f"检测到风控/验证弹窗：{cue}",
            )

    for cue in LOGIN_CUES:
        if cue in combined:
            return ScreenPerception(
                scene="XHS_LOGIN_EXPIRED",
                blocks=blocks,
                full_text=joined,
                is_risk_blocked=True,
                risk_reason=f"检测到登录状态异常：{cue}",
            )

    top_joined = " | ".join(b.text for b in blocks if b.cy <= 0.22)
    is_search_results = (
        'scene="XHS_SEARCH_RESULTS"' in source_xml
        or ("取消" in joined and ("全部" in joined or "最新" in joined or "猜你想搜" in joined))
        or (
            "搜索" in top_joined
            and "全部" in top_joined
            and any(k in top_joined for k in ("用户", "商品", "图片", "视频", "图文", "综合", "最新"))
        )
    )

    if (
        'scene="XHS_COMMENT_NOTIFICATIONS"' in source_xml
        or (("收到的评论" in joined or "评论和" in joined or "评论了你的笔记" in joined) and "赞和收藏" not in joined)
    ):
        scene = "XHS_COMMENT_NOTIFICATIONS"
    elif (
        'scene="XHS_NOTE_DETAIL"' in source_xml
        or ("说点什么" in joined)
        or ("让大家听到你的声音" in joined)
        or ("有话要说" in joined)
        or ("快来评论" in joined)
        or ("爱评论的人" in joined)
        or ("相关搜索" in joined)
        or (
            ("评论区" in joined or bool(re.search(r"评论\s*\d+", joined)))
            and "收到的评论" not in joined
            and "评论和" not in joined
            and "新增关注" not in joined
        )
    ):
        scene = "XHS_NOTE_DETAIL"
    elif 'scene="XHS_DM_CHAT"' in source_xml or ("发消息" in joined and "发送" in joined):
        scene = "XHS_DM_CHAT"
    elif (
        'scene="XHS_MESSAGES_LIST"' in source_xml
        or ("赞和收藏" in joined and ("评论和" in joined or "新增关注" in joined or "消息" in joined))
        or ("消息" in joined and "评论和" in joined and "评论了你的笔记" not in joined)
    ):
        scene = "XHS_MESSAGES_LIST"
    elif is_search_results:
        scene = "XHS_SEARCH_RESULTS"
    elif 'scene="XHS_CREATOR_PROFILE"' in source_xml or (
        "获赞与收藏" in joined and ("发私信" in joined or "TA的" in joined or ("粉丝" in joined and "编辑资料" not in joined and "我" not in joined))
    ):
        scene = "XHS_CREATOR_PROFILE"
    elif (
        'scene="XHS_PROFILE"' in source_xml
        or ("获赞与收藏" in joined and ("笔记" in joined or "编辑资料" in joined or "编辑主页" in joined))
        or ("笔记" in joined and "日常" in joined and ("收藏" in joined or "赞过" in joined or "草稿箱" in joined) and "发私信" not in joined)
    ):
        scene = "XHS_PROFILE"
    elif (
        'scene="XHS_HOME_FEED"' in source_xml
        or (
            "关注" in joined
            and "发现" in joined
            and "相关搜索" not in joined
            and "说点什么" not in joined
            and "获赞与收藏" not in joined
            and "编辑主页" not in joined
        )
        or ("首页" in joined and "消息" in joined and "赞和收藏" not in joined and "获赞与收藏" not in joined)
    ):
        scene = "XHS_HOME_FEED"
    elif any(b.cy < 0.14 and b.cx < 0.22 and b.text.strip() in {"<", "〈", "返回"} for b in blocks):
        scene = "XHS_SUBPAGE"
    else:
        scene = "OTHER"

    return ScreenPerception(scene=scene, blocks=blocks, full_text=joined)


def find_block(blocks: list[OCRBlock], keywords: tuple[str, ...] | list[str]) -> OCRBlock | None:
    for block in blocks:
        for kw in keywords:
            if kw and kw in block.text:
                return block
    return None


def _el_norm_box(el: ET.Element, app_w: float, app_h: float) -> tuple[float, float, float, float] | None:
    try:
        x = float(el.attrib.get("x", 0))
        y = float(el.attrib.get("y", 0))
        w = float(el.attrib.get("width", 0))
        h = float(el.attrib.get("height", 0))
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0 or app_w <= 0 or app_h <= 0:
        return None
    return (x + w / 2.0) / app_w, (y + h / 2.0) / app_h, y / app_h, (y + h) / app_h


def compact_match_text(text: str) -> str:
    """Normalize usernames and comment snippets by removing spaces and emoji/OCR symbol drift."""
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", text or "").lower()


def users_match(a: str, b: str) -> bool:
    ca = compact_match_text(a)
    cb = compact_match_text(b)
    if not ca or not cb:
        return False
    return ca == cb or (min(len(ca), len(cb)) >= 2 and (ca in cb or cb in ca))


def find_note_comment_reply_xy(
    blocks: list[OCRBlock], user_name: str, comment_text: str
) -> tuple[float, float] | None:
    """Locate the inline '回复' button for a specific fan comment visible on XHS_NOTE_DETAIL / comment drawer."""
    rec_comment = compact_match_text(comment_text)
    if not rec_comment:
        return None
    prefix = rec_comment[:8]

    user_blocks = sorted(
        (b for b in blocks if 0.10 <= b.cy <= 0.86 and b.cx < 0.72 and users_match(b.text, user_name)),
        key=lambda b: b.cy,
    )
    for ub in user_blocks:
        body_candidates = [
            b
            for b in blocks
            if 0.005 <= (b.cy - ub.cy) <= 0.11
            and b.cx < 0.85
            and "回复" not in b.text
        ]
        matched_body: OCRBlock | None = None
        for cb in body_candidates:
            comp = compact_match_text(cb.text)
            if not comp:
                continue
            if comp.startswith(prefix) or rec_comment.startswith(comp[:8]):
                matched_body = cb
                break
            if len(rec_comment) >= 8 and (prefix in comp or comp[:8] in rec_comment):
                matched_body = cb
                break
        if matched_body is None:
            continue

        # Locate '回复' either standalone or at the tail of '1小时前 辽宁 回复' below matched comment
        reply_candidates = sorted(
            (
                b
                for b in blocks
                if -0.005 <= (b.cy - matched_body.cy) <= 0.09
                and b.cx < 0.72
                and "回复" in b.text
                and "回复了" not in b.text
                and "回复 @" not in b.text
                and "回复@" not in b.text
                and "回复 " not in b.text.strip()[:3]  # exclude '回复 晓晚穿搭：买'
            ),
            key=lambda b: b.cy,
        )
        if not reply_candidates:
            continue
        rb = reply_candidates[0]
        txt = rb.text.strip()
        if txt == "回复" or txt.endswith("回复") and len(txt) <= 4:
            return rb.cx, rb.cy
        if txt.endswith("回复"):
            return min(0.95, rb.x + max(rb.w * 0.88, rb.w - 0.03)), rb.cy
    return None


_REPLY_TARGET_PLACEHOLDER_RE = re.compile(
    r"^\s*回复\s*(?:@([^\s:：][^:：]*)|([^\s:：][^:：]{0,40})\s*[:：])\s*$"
)
_STATIC_INPUT_PLACEHOLDERS = ("回复 @", "回复@", "说点什么", "爱评论的人", "让大家听到你的声音", "发消息")


def extract_reply_target_placeholder(text: str) -> str:
    """Return the recipient name when text is an XHS reply placeholder ('回复 @xxx' or '回复 xxx:')."""
    clean = (text or "").strip()
    if not clean:
        return ""
    m = _REPLY_TARGET_PLACEHOLDER_RE.match(clean)
    if not m:
        return ""
    return (m.group(1) or m.group(2) or "").strip()


def _is_input_placeholder(text: str) -> bool:
    clean = (text or "").strip()
    if not clean:
        return True
    if extract_reply_target_placeholder(clean):
        return True
    return any(clean.startswith(p) for p in _STATIC_INPUT_PLACEHOLDERS)


def _parse_xml_root(source_xml: str) -> tuple[ET.Element, float, float] | None:
    raw = (source_xml or "").strip()
    if not raw or not raw.startswith("<"):
        return None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None
    app = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    try:
        app_w = float(app.attrib.get("width", 414)) if app is not None else 414.0
        app_h = float(app.attrib.get("height", 896)) if app is not None else 896.0
    except (TypeError, ValueError):
        app_w, app_h = 414.0, 896.0
    return root, max(app_w, 1.0), max(app_h, 1.0)


def parse_xml_reply_ui(source_xml: str) -> dict[str, Any]:
    """Extract visible keyboard, input field, reply target, non-keyboard send button, and back button from WDA XML."""
    result: dict[str, Any] = {
        "keyboard_top": None,
        "input_box": None,
        "reply_target": "",
        "send_btn": None,
        "back_btn": None,
    }
    parsed = _parse_xml_root(source_xml)
    if parsed is None:
        return result
    root, app_w, app_h = parsed

    keyboard_nodes: set[ET.Element] = set()
    cell_nodes: set[ET.Element] = set()
    for el in root.iter():
        if el.tag == "XCUIElementTypeKeyboard" and el.attrib.get("visible", "true") == "true":
            box = _el_norm_box(el, app_w, app_h)
            if box and 0.45 <= box[2] <= 0.90:
                if result["keyboard_top"] is None or box[2] < result["keyboard_top"]:
                    result["keyboard_top"] = box[2]
            for child in el.iter():
                keyboard_nodes.add(child)
        elif el.tag == "XCUIElementTypeCell":
            for child in el.iter():
                cell_nodes.add(child)

    kbd_top: float | None = result["keyboard_top"]
    max_input_cy = kbd_top if kbd_top is not None else 0.96

    for el in root.iter():
        if el in keyboard_nodes or el.attrib.get("visible", "true") != "true":
            continue
        box = _el_norm_box(el, app_w, app_h)
        if not box:
            continue
        cx, cy, top_y, _ = box

        if el.tag in ("XCUIElementTypeTextView", "XCUIElementTypeTextField", "XCUIElementTypeSearchField"):
            if el in cell_nodes:
                continue
            if 0.25 <= cy <= 0.96 and top_y < max_input_cy and el.attrib.get("enabled", "true") == "true":
                placeholder_attr = (el.attrib.get("placeholderValue") or "").strip()
                raw_val = (el.attrib.get("value") or el.attrib.get("label") or "").strip()
                all_child_texts = [
                    (c.attrib.get("value") or c.attrib.get("label") or "").strip()
                    for c in el
                    if c.tag == "XCUIElementTypeStaticText"
                ]
                visible_child_texts = [
                    (c.attrib.get("value") or c.attrib.get("label") or "").strip()
                    for c in el
                    if c.tag == "XCUIElementTypeStaticText" and c.attrib.get("visible", "true") == "true"
                ]
                for ph in [raw_val, placeholder_attr, *all_child_texts]:
                    target_name = extract_reply_target_placeholder(ph)
                    if target_name and cy >= 0.30 and not result["reply_target"]:
                        result["reply_target"] = target_name
                        break
                if not raw_val or raw_val == placeholder_attr or _is_input_placeholder(raw_val):
                    val = " ".join(
                        t for t in visible_child_texts if t and not _is_input_placeholder(t)
                    ).strip()
                else:
                    val = raw_val
                if result["input_box"] is None or cy >= 0.35:
                    result["input_box"] = (cx, cy, val)

        elif el.tag == "XCUIElementTypeButton":
            btn_text = (
                el.attrib.get("name")
                or el.attrib.get("label")
                or el.attrib.get("value")
                or el.attrib.get("accessibilityIdentifier")
                or ""
            ).strip()
            # Match "发送" or accessibility id variants like "send", "SendButton"
            is_send = "发送" in btn_text or btn_text.lower() in ("send", "sendbutton", "send_btn")
            # Lower threshold to 0.60: XHS note-detail reply bar places the send pill at cx≈0.63–0.68
            if is_send and cx >= 0.60:
                max_cy = kbd_top if kbd_top is not None else 0.78
                if 0.30 <= cy < max_cy:
                    result["send_btn"] = (cx, cy)
            elif cy < 0.14 and cx < 0.22:
                low_name = btn_text.lower()
                if any(k in low_name for k in ("navi back", "back", "返回", "<", "〈")):
                    result["back_btn"] = (cx, cy)

    return result


def parse_xml_tab_bar(source_xml: str) -> dict[str, tuple[float, float]]:
    """Extract bottom navigation tab centers ('首页', '市集', '消息', '我') from XCUIElementTypeTabBar."""
    tabs: dict[str, tuple[float, float]] = {}
    parsed = _parse_xml_root(source_xml)
    if parsed is None:
        return tabs
    root, app_w, app_h = parsed

    known = ("首页", "市集", "发布标签", "消息", "我")
    for tabbar in root.iter("XCUIElementTypeTabBar"):
        if tabbar.attrib.get("visible", "true") != "true":
            continue
        for el in tabbar.iter():
            if el.attrib.get("visible", "true") != "true":
                continue
            box = _el_norm_box(el, app_w, app_h)
            if not box or box[1] < 0.85:
                continue
            name = (el.attrib.get("name") or "").strip()
            label = (el.attrib.get("label") or "").strip()
            val = (el.attrib.get("value") or "").strip()
            for k in known:
                if name == k or label == k or val == k:
                    if k not in tabs:
                        tabs[k] = (box[0], box[1])
                    break
    return tabs


def parse_xml_search_ui(source_xml: str) -> dict[str, Any]:
    """Extract top Xiaohongshu search input field, clear/cancel/search/back buttons from WDA XML."""
    result: dict[str, Any] = {
        "search_input": None,
        "cancel_btn": None,
        "clear_btn": None,
        "search_btn": None,
        "back_btn": None,
    }
    parsed = _parse_xml_root(source_xml)
    if parsed is None:
        return result
    root, app_w, app_h = parsed

    excluded = set()
    for el in root.iter():
        if el.tag in ("XCUIElementTypeKeyboard", "XCUIElementTypeCell"):
            for child in el.iter():
                excluded.add(child)

    search_placeholders = ("搜索", "搜你想看", "大家都在搜")
    for el in root.iter():
        if el in excluded or el.attrib.get("visible", "true") != "true":
            continue
        box = _el_norm_box(el, app_w, app_h)
        if not box:
            continue
        cx, cy, _, _ = box
        if el.tag in ("XCUIElementTypeSearchField", "XCUIElementTypeTextField", "XCUIElementTypeTextView"):
            if 0.02 <= cy <= 0.22 and el.attrib.get("enabled", "true") == "true":
                ph_attr = (el.attrib.get("placeholderValue") or "").strip()
                raw_val = (el.attrib.get("value") or el.attrib.get("label") or "").strip()
                val = "" if (not raw_val or raw_val == ph_attr or raw_val in search_placeholders) else raw_val
                if result["search_input"] is None:
                    result["search_input"] = (cx, cy, val)
        elif el.tag == "XCUIElementTypeButton":
            btn_name = (el.attrib.get("name") or "").strip()
            btn_label = (el.attrib.get("label") or "").strip()
            btn_val = (el.attrib.get("value") or "").strip()
            btn_text = btn_label or btn_name or btn_val
            low = btn_text.lower()
            if cy <= 0.20 and cx >= 0.72 and ("取消" in btn_text or "cancel" in low):
                result["cancel_btn"] = (cx, cy)
            elif cy <= 0.20 and cx >= 0.72 and (
                "搜索" in btn_text or "recommend_search_button" in btn_name.lower()
            ):
                result["search_btn"] = (cx, cy)
            elif cy <= 0.16 and cx <= 0.22 and any(k in low for k in ("navi back", "back", "返回", "<", "〈")):
                result["back_btn"] = (cx, cy)
            elif 0.02 <= cy <= 0.20 and 0.52 <= cx <= 0.88:
                if low in ("clear", "clear text", "清除", "清空", "删除", "x") or "清除" in btn_text:
                    result["clear_btn"] = (cx, cy)
    return result


def find_xml_menu_button(
    source_xml: str, targets: tuple[str, ...], *, cy_max: float = 0.85
) -> tuple[float, float] | None:
    """Locate a floating iOS edit menu item ('全选', '拷贝', '粘贴', etc.) from WDA XML."""
    parsed = _parse_xml_root(source_xml)
    if parsed is None:
        return None
    root, app_w, app_h = parsed

    norm_targets = [t.strip().lower() for t in targets if t.strip()]
    exact_hits: list[tuple[int, float, float]] = []
    sub_hits: list[tuple[int, float, float]] = []

    for el in root.iter():
        if el.tag not in ("XCUIElementTypeMenuItem", "XCUIElementTypeButton"):
            continue
        if el.attrib.get("visible", "true") != "true" or el.attrib.get("enabled", "true") != "true":
            continue
        box = _el_norm_box(el, app_w, app_h)
        if not box or box[1] >= cy_max:
            continue
        pri = 0 if el.tag == "XCUIElementTypeMenuItem" else 1
        candidates = [
            (el.attrib.get("name") or "").strip().lower(),
            (el.attrib.get("label") or "").strip().lower(),
            (el.attrib.get("value") or "").strip().lower(),
        ]
        if any(c in norm_targets for c in candidates if c):
            exact_hits.append((pri, box[0], box[1]))
        elif any(tgt in c for c in candidates if c for tgt in norm_targets):
            sub_hits.append((pri, box[0], box[1]))

    if exact_hits:
        exact_hits.sort(key=lambda item: item[0])
        return (exact_hits[0][1], exact_hits[0][2])
    if sub_hits:
        sub_hits.sort(key=lambda item: item[0])
        return (sub_hits[0][1], sub_hits[0][2])
    return None


def find_xml_editor_body_xy(source_xml: str) -> tuple[float, float] | None:
    """Locate a safe tap point inside XHS publish-editor body TextView, strictly clear of Title hit-slop."""
    parsed = _parse_xml_root(source_xml)
    if parsed is None:
        return None
    root, app_w, app_h = parsed
    for el in root.iter("XCUIElementTypeTextView"):
        if el.attrib.get("visible", "true") != "true" or el.attrib.get("enabled", "true") == "false":
            continue
        box = _el_norm_box(el, app_w, app_h)
        if not box:
            continue
        cx, _, top_y, bot_y = box
        name = (el.attrib.get("name") or el.attrib.get("label") or "").strip()
        px_h = (bot_y - top_y) * app_h
        if px_h >= 75 and 0.22 <= top_y <= 0.48 and ("正文" in name or px_h >= 120):
            safe_cy = min(bot_y - 0.03, top_y + min((bot_y - top_y) * 0.40, 80.0 / app_h))
            return (max(0.25, min(0.65, cx)), safe_cy)
    return None
