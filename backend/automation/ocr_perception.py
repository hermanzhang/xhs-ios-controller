from __future__ import annotations

import asyncio
import json
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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


def parse_comment_notifications(blocks: list[OCRBlock]) -> list[ParsedCommentCard]:
    """Extract structured comment items and action buttons from Xiaohongshu '收到的评论和@' screen."""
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
    elif 'scene="XHS_PROFILE"' in source_xml or ("获赞与收藏" in joined and ("笔记" in joined or "编辑资料" in joined or "编辑主页" in joined)):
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


def parse_xml_reply_ui(source_xml: str) -> dict[str, Any]:
    """Extract visible keyboard, input field, reply target, non-keyboard send button, and back button from WDA XML."""
    result: dict[str, Any] = {
        "keyboard_top": None,
        "input_box": None,
        "reply_target": "",
        "send_btn": None,
        "back_btn": None,
    }
    raw = (source_xml or "").strip()
    if not raw or not raw.startswith("<"):
        return result
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return result

    app = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    try:
        app_w = float(app.attrib.get("width", 414)) if app is not None else 414.0
        app_h = float(app.attrib.get("height", 896)) if app is not None else 896.0
    except (TypeError, ValueError):
        app_w, app_h = 414.0, 896.0
    app_w = max(app_w, 1.0)
    app_h = max(app_h, 1.0)

    keyboard_nodes: set[ET.Element] = set()
    for el in root.iter():
        if el.tag == "XCUIElementTypeKeyboard" and el.attrib.get("visible", "true") == "true":
            box = _el_norm_box(el, app_w, app_h)
            if box and 0.45 <= box[2] <= 0.90:
                if result["keyboard_top"] is None or box[2] < result["keyboard_top"]:
                    result["keyboard_top"] = box[2]
            for child in el.iter():
                keyboard_nodes.add(child)

    kbd_top: float | None = result["keyboard_top"]
    placeholder_prefixes = ("回复 @", "回复@", "说点什么", "爱评论的人", "让大家听到你的声音", "发消息")

    for el in root.iter():
        if el in keyboard_nodes or el.attrib.get("visible", "true") != "true":
            continue
        box = _el_norm_box(el, app_w, app_h)
        if not box:
            continue
        cx, cy, top_y, _ = box

        if el.tag in ("XCUIElementTypeTextView", "XCUIElementTypeTextField", "XCUIElementTypeSearchField"):
            if 0.12 <= cy <= 0.96 and el.attrib.get("enabled", "true") == "true":
                raw_val = (el.attrib.get("value") or el.attrib.get("label") or "").strip()
                val = raw_val
                child_texts = [
                    (c.attrib.get("value") or c.attrib.get("label") or "").strip()
                    for c in el
                    if c.tag == "XCUIElementTypeStaticText"
                ]
                for ph in [raw_val, *child_texts]:
                    m_target = re.match(r"回复\s*@(.+)", ph)
                    if m_target and cy >= 0.30 and not result["reply_target"]:
                        result["reply_target"] = m_target.group(1).strip()
                if not val or any(val.startswith(p) for p in placeholder_prefixes):
                    non_ph = " ".join(
                        t for t in child_texts if t and not any(t.startswith(p) for p in placeholder_prefixes)
                    ).strip()
                    val = non_ph
                if result["input_box"] is None or cy >= 0.35:
                    result["input_box"] = (cx, cy, val)

        elif el.tag == "XCUIElementTypeButton":
            btn_text = (el.attrib.get("name") or el.attrib.get("label") or el.attrib.get("value") or "").strip()
            if "发送" in btn_text and cx >= 0.65:
                max_cy = kbd_top if kbd_top is not None else 0.78
                if 0.30 <= cy < max_cy:
                    result["send_btn"] = (cx, cy)
            elif cy < 0.14 and cx < 0.22:
                low_name = btn_text.lower()
                if any(k in low_name for k in ("navi back", "back", "返回", "<", "〈")):
                    result["back_btn"] = (cx, cy)

    return result
