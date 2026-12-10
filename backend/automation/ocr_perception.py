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

from backend.automation.xml_normalizer import normalize_ui_xml
from backend.config import OCR_BINARY
from backend.core.mobile_driver import is_home_launcher_app_id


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
    scene: str  # XHS_CAPTCHA_BLOCK | XHS_LOGIN_EXPIRED | XHS_MESSAGES_LIST | XHS_COMMENT_NOTIFICATIONS | XHS_NOTE_DETAIL | XHS_DM_CHAT | XHS_HOME_FEED | XHS_SEARCH_RESULTS | XHS_PROFILE | XHS_SUBPAGE | IOS_HOME | OTHER
    blocks: list[OCRBlock]
    full_text: str
    is_risk_blocked: bool = False
    risk_reason: str = ""
    source_xml: str = ""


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
    "IOS_HOME": "手机桌面",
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
    already_replied: bool = False
    replied_hint: str = ""
    quoted_text: str = ""


_REPLIED_CELL_CUES = ("已回复", "作者已回复", "你回复了", "我的回复")
_NOTIF_META_RE = re.compile(
    r"^(?:刚刚|\d+\s*(?:秒|分钟|小时|天)前|昨天|前天|\d{1,2}-\d{1,2})(?:\s+[\u4e00-\u9fff]{2,10})?$"
)


def _is_replied_cell_cue(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if any(cue in t for cue in _REPLIED_CELL_CUES):
        return True
    return bool(re.match(r"^(?:我|作者)\s*[:：]", t))


def parse_comment_notifications_from_xml(source_xml: str) -> list[ParsedCommentCard]:
    """Parse exact Unicode comment cards, buttons, and right-side thumbnail bounds from WDA/Android XML."""
    parsed = _parse_xml_root(source_xml)
    if parsed is None:
        return []
    root, app_w, app_h = parsed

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
        if ch < max(60.0, app_h * 0.075) or cy_top < app_h * 0.04 or cy_top >= app_h * 0.95:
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

            is_img_btn = t == "XCUIElementTypeButton" and el.attrib.get("isImage") == "true"
            if t == "XCUIElementTypeStaticText":
                txt = (el.attrib.get("value") or el.attrib.get("label") or el.attrib.get("name") or "").strip()
                if txt:
                    statics.append((ex, ey, ew, eh, txt, vis))
            elif t == "XCUIElementTypeButton" and not is_img_btn:
                txt = (el.attrib.get("label") or el.attrib.get("name") or "").strip()
                if not txt:
                    raw_v = (el.attrib.get("value") or "").strip()
                    if raw_v not in ("0", "1"):
                        txt = raw_v
                if txt and not txt.endswith("头像"):
                    statics.append((ex, ey, ew, eh, txt, vis))
            elif t == "XCUIElementTypeTextView":
                txt = (el.attrib.get("value") or el.attrib.get("label") or "").replace("\ufffc", " ").strip()
                txt = re.sub(r"\s+", " ", txt)
                if txt:
                    textviews.append((ex, ey, ew, eh, txt))
            elif (t in ("XCUIElementTypeImage", "XCUIElementTypeOther") or is_img_btn) and vis:
                if (
                    ex >= 0.76 * app_w
                    and (0.05 * app_w <= ew <= 0.24 * app_w)
                    and (0.025 * app_h <= eh <= 0.14 * app_h)
                ):
                    thumbs.append((ex / app_w, ey / app_h, ew / app_w, eh / app_h))

        anchor = next(
            (s for s in statics if s[5] and ("评论了你的" in s[4] or "回复了" in s[4])),
            None,
        )
        if anchor is None:
            continue
        anchor_x = anchor[0]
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
                if 0.10 * app_w <= s[0] < 0.72 * app_w
                and cy_top <= s[1] < anchor_y - 2
                and s[4].strip() not in badge_noise
                and not s[4].strip().endswith("头像")
                and "收到的评论" not in s[4]
            ),
            key=lambda s: s[0],
        )
        user_name = (user_candidates[0][4].strip() if user_candidates else "小红书粉丝")[:32] or "小红书粉丝"

        textviews.sort(key=lambda tv: tv[1])
        cell_texts = [s[4] for s in statics] + [tv[4] for tv in textviews]
        replied_cue = next((t for t in cell_texts if _is_replied_cell_cue(t)), "")
        already_replied = bool(replied_cue)
        quoted_text = ""

        # Check StaticText comment lines between anchor and the first TextView: in XHS "回复了你的评论"
        # cards, the fan's actual new comment often sits above a quoted parent TextView.
        first_tv_y = textviews[0][1] if textviews else None
        upper_static_lines = [
            s[4]
            for s in sorted(statics, key=lambda item: item[1])
            if s[1] > anchor_y + 4
            and (first_tv_y is not None and s[1] < first_tv_y - 4)
            and (reply_el is None or s[1] < reply_el[1] - 6)
            and s[0] < 0.75 * app_w
            and s[4] not in ("回复", "赞")
            and not _is_replied_cell_cue(s[4])
            and not _NOTIF_META_RE.match(s[4].strip())
        ]
        if textviews and upper_static_lines:
            comment_text = " ".join(upper_static_lines).strip()
            quoted_text = textviews[0][4]
        elif textviews:
            comment_text = textviews[0][4]
            if len(textviews) > 1:
                quoted_text = textviews[1][4]
        else:
            body_items = [
                s
                for s in sorted(statics, key=lambda item: item[1])
                if s[1] > anchor_y + max(4.0, app_h * 0.005)
                and (reply_el is None or s[1] < reply_el[1] - max(4.0, app_h * 0.005))
                and s[0] < 0.75 * app_w
                and s[4] not in ("回复", "赞")
                and not _is_replied_cell_cue(s[4])
                and not _NOTIF_META_RE.match(s[4].strip())
            ]
            # Separate indented quoted parent comment lines on Android ("回复了你的评论") from fan's own comment
            primary_lines: list[str] = []
            quote_lines: list[str] = []
            for idx_b, item_b in enumerate(body_items):
                if idx_b > 0 and (item_b[0] >= anchor_x + app_w * 0.025 or item_b[4].startswith(("原评论", "我的评论"))):
                    quote_lines.append(item_b[4])
                else:
                    primary_lines.append(item_b[4])
            comment_text = " ".join(primary_lines).strip()
            quoted_text = " ".join(quote_lines).strip()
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
                already_replied=already_replied,
                replied_hint=replied_cue,
                quoted_text=quoted_text,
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
        replied_cue_blk = next((b for b in action_candidates if _is_replied_cell_cue(b.text)), None)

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
            and not _is_replied_cell_cue(b.text)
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
                already_replied=replied_cue_blk is not None,
                replied_hint=replied_cue_blk.text.strip() if replied_cue_blk is not None else "",
            )
        )
    return cards


def extract_profile_note_cards(image_bytes: bytes, source_xml: str) -> list[dict[str, Any]]:
    """Extract {'title', 'cx', 'cy', 'cover_bytes'} dicts for visible published note cards on XHS_PROFILE."""
    parsed = _parse_xml_root(source_xml)
    if parsed is None:
        return []
    root, aw, ah = parsed

    img: Image.Image | None = None
    pw, ph = 0, 0
    if image_bytes:
        try:
            img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
            pw, ph = img.size
        except Exception:
            img = None

    results: list[dict[str, Any]] = []
    skip_texts = {"笔记", "视频", "日常", "收藏", "赞过", "草稿箱"}
    for cell in root.iter("XCUIElementTypeCell"):
        if cell.attrib.get("visible", "true") != "true":
            continue
        try:
            cy_top = float(cell.attrib.get("y", 0))
            cw = float(cell.attrib.get("width", 0))
            ch = float(cell.attrib.get("height", 0))
        except (TypeError, ValueError):
            continue
        lbl = (cell.attrib.get("label") or cell.attrib.get("name") or "").strip()
        is_ios_note_cell = lbl in ("笔记", "视频") or "来自" in lbl
        is_geo_note_cell = (0.34 * aw <= cw <= 0.58 * aw) and (ch >= 0.14 * ah) and (cy_top >= 0.22 * ah)
        if not (is_ios_note_cell or is_geo_note_cell):
            continue
        imgs = [
            ch_el
            for ch_el in cell.iter()
            if (
                ch_el.tag == "XCUIElementTypeImage"
                or (ch_el.tag == "XCUIElementTypeButton" and ch_el.attrib.get("isImage") == "true")
            )
            and float(ch_el.attrib.get("width", 0) or 0) >= max(100.0, aw * 0.28)
            and float(ch_el.attrib.get("height", 0) or 0) >= max(100.0, ah * 0.10)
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
        has_draft_cue = False
        title_candidates: list[tuple[float, str]] = []
        for st in cell.iter():
            if st.tag != "XCUIElementTypeStaticText" and not (
                st.tag == "XCUIElementTypeButton" and st.attrib.get("isText") == "true"
            ):
                continue
            txt = (st.attrib.get("value") or st.attrib.get("label") or st.attrib.get("name") or "").strip()
            if "草稿箱" in txt or txt == "草稿":
                has_draft_cue = True
                break
            if not txt or txt in skip_texts or txt.isdigit():
                continue
            try:
                sy = float(st.attrib.get("y", 0))
            except (TypeError, ValueError):
                continue
            if sy >= img_bottom - max(6.0, ah * 0.012):
                title_candidates.append((sy, txt))
        if has_draft_cue:
            continue
        title_candidates.sort(key=lambda item: item[0])
        if not title_candidates:
            continue
        note_title = title_candidates[0][1][:80]
        if "小时前" in note_title or "天前" in note_title or note_title.startswith("昨天"):
            continue

        cover_bytes = b""
        if img is not None:
            x1 = max(0, int(ix / aw * pw))
            y1 = max(0, int(iy / ah * ph))
            x2 = min(pw, int((ix + iw) / aw * pw))
            y2 = min(ph, int((iy + ih) / ah * ph))
            if x2 - x1 < 40 or y2 - y1 < 40:
                continue
            buf = io.BytesIO()
            img.crop((x1, y1, x2, y2)).save(buf, format="JPEG", quality=88)
            cover_bytes = buf.getvalue()

        results.append(
            {
                "title": note_title,
                "cx": (ix + iw / 2.0) / aw,
                "cy": (iy + ih / 2.0) / ah,
                "cover_bytes": cover_bytes,
            }
        )
    return results


def extract_profile_note_covers(image_bytes: bytes, source_xml: str) -> list[tuple[str, bytes]]:
    """Extract (note_title, jpeg_cover_bytes) pairs from visible published note cards on XHS_PROFILE."""
    if not image_bytes:
        return []
    return [
        (card["title"], card["cover_bytes"])
        for card in extract_profile_note_cards(image_bytes, source_xml)
        if card["cover_bytes"]
    ]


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

    xml_feed = parse_xml_feed_ui(source_xml) if source_xml else {}
    xml_tabs = xml_feed.get("tab_bar") or {}
    xml_top_channels = xml_feed.get("top_channels") or {}
    xml_app_name = str(xml_feed.get("app_name") or "").lower()
    xml_bundle_id = str(xml_feed.get("bundle_id") or "").lower()

    top_joined = " | ".join(b.text for b in blocks if b.cy <= 0.22)
    xml_search = parse_xml_search_ui(source_xml) if source_xml else {}
    xml_has_search_query = bool(
        xml_search.get("search_input") and (xml_search["search_input"][2] or "").strip()
    )
    is_search_results = (
        'scene="XHS_SEARCH_RESULTS"' in source_xml
        or ("取消" in joined and ("全部" in joined or "最新" in joined or "猜你想搜" in joined))
        or (
            "搜索" in top_joined
            and "全部" in top_joined
            and any(k in top_joined for k in ("用户", "商品", "图片", "视频", "图文", "综合", "最新"))
        )
        or (
            xml_has_search_query
            and not xml_tabs
            and any(
                c.get("label") in ("全部", "图文", "视频", "综合", "最新", "最热", "用户", "商品")
                for c in (xml_feed.get("category_chips") or [])
            )
        )
    )

    ocr_text_set = {b.text.strip() for b in blocks}
    is_desktop_ocr = (
        {"App Store", "设置", "Safari 浏览器"} <= ocr_text_set
        or {"设置", "相机", "相册"} <= ocr_text_set
        or {"应用商店", "设置", "时钟"} <= ocr_text_set
    )
    if is_home_launcher_app_id(xml_app_name) or is_home_launcher_app_id(xml_bundle_id) or is_desktop_ocr:
        scene = "IOS_HOME"
    elif (
        'scene="XHS_COMMENT_NOTIFICATIONS"' in source_xml
        or (("收到的评论" in joined or "评论和" in joined or "评论了你的笔记" in joined) and "赞和收藏" not in joined)
    ):
        scene = "XHS_COMMENT_NOTIFICATIONS"
    elif is_search_results:
        scene = "XHS_SEARCH_RESULTS"
    elif (
        'scene="XHS_NOTE_DETAIL"' in source_xml
        or ("说点什么" in joined)
        or ("让大家听到你的声音" in joined)
        or ("有话要说" in joined)
        or ("快来评论" in joined)
        or ("爱评论的人" in joined)
        or ("善语结善缘" in joined)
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
            bool(xml_tabs.get("首页"))
            and (bool(xml_top_channels) or bool(xml_feed.get("feed_cards")))
            and "获赞与收藏" not in joined
            and "赞和收藏" not in joined
            and "编辑主页" not in joined
        )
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
    elif (
        xml_feed.get("back_btn") is not None
        or any(b.cy < 0.14 and b.cx < 0.22 and b.text.strip() in {"<", "〈", "返回"} for b in blocks)
    ):
        scene = "XHS_SUBPAGE"
    else:
        scene = "OTHER"

    return ScreenPerception(scene=scene, blocks=blocks, full_text=joined, source_xml=source_xml)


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


def _match_note_comment_body(
    blocks: list[OCRBlock], user_name: str, comment_text: str
) -> list[tuple[OCRBlock, OCRBlock]]:
    """Find matching (user_block, comment_body_block) pairs on XHS_NOTE_DETAIL comment drawer."""
    rec_comment = compact_match_text(comment_text)
    if not rec_comment:
        return []
    prefix = rec_comment[:8]

    user_blocks = sorted(
        (b for b in blocks if 0.10 <= b.cy <= 0.86 and b.cx < 0.72 and users_match(b.text, user_name)),
        key=lambda b: b.cy,
    )
    matches: list[tuple[OCRBlock, OCRBlock]] = []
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
        if matched_body is not None:
            matches.append((ub, matched_body))
    return matches


def find_note_comment_reply_xy(
    blocks: list[OCRBlock], user_name: str, comment_text: str
) -> tuple[float, float] | None:
    """Locate the inline '回复' button for a specific fan comment visible on XHS_NOTE_DETAIL / comment drawer."""
    for _, matched_body in _match_note_comment_body(blocks, user_name, comment_text):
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


def _is_author_badge_text(text: str) -> bool:
    """True when text represents the note author's badge/header (not a fan's '回复 xxx 作者' quote or '作者赞过')."""
    t = (text or "").strip()
    if not t or "回复" in t or "赞过" in t:
        return False
    if t == "作者" or t.endswith("作者") or t.startswith("作者"):
        if re.search(r"(?:刚刚|秒前|分钟前|小时前|天前|昨天|前天)", t):
            return False
        return True
    return False


def find_note_comment_author_reply(
    blocks: list[OCRBlock], user_name: str, comment_text: str
) -> str | None:
    """Check if the matched fan comment on XHS_NOTE_DETAIL already has an '作者' reply beneath it."""
    matches = _match_note_comment_body(blocks, user_name, comment_text)
    if not matches:
        return None

    for ub, matched_body in matches:
        # Locate the fan's own action row ('回复') so sub-replies sit strictly below it.
        action_rows = sorted(
            (
                b
                for b in blocks
                if 0.0 <= (b.cy - matched_body.cy) <= 0.09
                and b.cx < 0.72
                and "回复" in b.text
                and "回复了" not in b.text
                and "回复 " not in b.text.strip()[:3]
            ),
            key=lambda b: b.cy,
        )
        sub_start_y = (action_rows[0].cy + 0.005) if action_rows else (matched_body.cy + 0.025)
        following = sorted(
            (b for b in blocks if sub_start_y <= b.cy <= min(0.88, matched_body.cy + 0.24) and b.cx < 0.85),
            key=lambda b: b.cy,
        )
        for idx, b in enumerate(following):
            txt = b.text.strip()
            if not txt:
                continue
            if _is_author_badge_text(txt):
                # Author reply body sits right below the '作者' badge row
                reply_lines = [
                    r.text.strip()
                    for r in following[idx + 1 :]
                    if 0.004 <= (r.cy - b.cy) <= 0.075
                    and "回复" not in r.text
                    and not _NOTIF_META_RE.match(r.text.strip())
                    and not _is_author_badge_text(r.text)
                ]
                return (" ".join(reply_lines)[:120] or "作者已回复")
            # Stop if we encounter a non-indented new root-level user row (another fan comment)
            if b.x <= ub.x + 0.02 and not _NOTIF_META_RE.match(txt) and "展开" not in txt and "回复" not in txt:
                # Only treat as a new root comment if there's an action row further down or it's clearly outside indent
                if (b.cy - sub_start_y) >= 0.025:
                    break
    return None


def is_other_creators_note(blocks: list[OCRBlock], source_xml: str = "") -> bool:
    """True when XHS_NOTE_DETAIL displays a follow pill ('关注'/'已关注'/'互相关注') indicating another user's note."""
    follow_labels = {"关注", "已关注", "互相关注", "+关注", "+ 关注"}
    for b in blocks:
        if b.cy <= 0.16 and b.cx >= 0.55 and b.text.strip() in follow_labels:
            return True
    parsed = _parse_xml_root(source_xml)
    if parsed is not None:
        root, app_w, app_h = parsed
        for el in root.iter():
            if el.tag not in ("XCUIElementTypeButton", "XCUIElementTypeStaticText"):
                continue
            if el.attrib.get("visible", "true") != "true":
                continue
            box = _el_norm_box(el, app_w, app_h)
            if not box or box[1] > 0.16 or box[0] < 0.55:
                continue
            txt = (el.attrib.get("name") or el.attrib.get("label") or el.attrib.get("value") or "").strip()
            if txt in follow_labels:
                return True
    return False


_NOTE_TITLE_SKIP_CUES = (
    "说点什么",
    "让大家听到",
    "有话要说",
    "快来评论",
    "爱评论",
    "关注",
    "评论区",
    "关闭评论区",
    "赞和收藏",
    "赞",
    "收藏",
    "作者",
    "首评",
    "展开",
    "到底了",
    "明天继续",
    "公开可见",
    "编辑和权限设置",
    "编辑于",
    "含ai",
    "含 ai",
    "浏览",
    "你的粉丝",
    "回复",
    "相关搜索",
)


def extract_note_detail_title(blocks: list[OCRBlock], source_xml: str = "") -> str:
    """Extract the note title cleanly on XHS_NOTE_DETAIL, skipping metadata ('编辑于...', '浏览', etc.)."""
    candidates = [
        b.text.strip()
        for b in blocks
        if 0.12 <= b.cy <= 0.80
        and len(b.text.strip()) >= 3
        and not b.text.strip().startswith("#")
        and not any(bad in b.text.lower() for bad in _NOTE_TITLE_SKIP_CUES)
        and not _NOTIF_META_RE.match(b.text.strip())
    ]
    if candidates:
        return candidates[0][:60]
    return ""


def _is_note_comment_divider(text: str) -> bool:
    """True for note-detail header/divider/prompt blocks sitting above the comment list (hard ceiling for reverse chunking)."""
    t = (text or "").strip()
    if not t:
        return False
    low = t.lower()
    if any(
        cue in low
        for cue in (
            "赞和收藏",
            "赞和评论",
            "有话要说",
            "快来评论",
            "说点什么",
            "让大家听到",
            "爱评论",
            "编辑和权限",
            "公开可见",
            "关闭评论区",
            "相关搜索",
            "大家都在搜",
            "含ai",
            "含 ai",
        )
    ):
        return True
    if t.startswith(("编辑于", "共")) and ("评论" in t or t.startswith("编辑于")):
        return True
    if re.match(r"^评论(?:\s*\d+\s*=?|区)?$", t):
        return True
    return False


_COMMENT_BADGE_NOISE = {"置顶评论", "置顶", "作者赞过", "热评", "神评", "首评", "精选"}


def _is_comment_badge_noise(text: str) -> bool:
    """True for pin/highlight/expand chrome inside a comment cell that must not become user_name or comment_text."""
    t = (text or "").strip()
    if not t:
        return True
    if t in _COMMENT_BADGE_NOISE:
        return True
    if re.match(r"^(?:展开|查看)(?:全部|更多)?\s*\d*\s*条?回复$", t):
        return True
    return False


def parse_note_detail_comments(blocks: list[OCRBlock]) -> list[dict[str, Any]]:
    """Parse fan comment items visible on XHS_NOTE_DETAIL, detecting whether each already has an '作者' reply."""
    # Find comment action rows ('回复' or '4小时前 河北 回复', excluding '回复 xxx 作者' quote lines)
    action_rows = sorted(
        (
            b
            for b in blocks
            if 0.25 <= b.cy <= 0.86
            and b.cx < 0.72
            and "回复" in b.text
            and "回复了" not in b.text
            and "回复 @" not in b.text
            and "回复@" not in b.text
            and "回复 " not in b.text.strip()[:3]
        ),
        key=lambda b: b.cy,
    )
    items: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    prev_action_y = 0.12
    for act in action_rows:
        # Keep divider blocks in raw_chunk so the reverse walk stops cleanly at header/divider boundaries.
        raw_chunk = sorted(
            (
                b
                for b in blocks
                if prev_action_y < b.cy < act.cy - 0.002
                and b.cx < 0.85
                and "回复 " not in b.text.strip()[:3]
            ),
            key=lambda b: b.cy,
        )
        prev_action_y = act.cy + 0.005
        # Walk bottom-up from the action row and stop at large vertical gaps (> 0.075) or any note-header divider.
        chunk_rev: list[OCRBlock] = []
        cursor_cy = act.cy
        for b in reversed(raw_chunk):
            if _is_note_comment_divider(b.text) or (cursor_cy - b.cy) > 0.075:
                break
            if not _is_comment_badge_noise(b.text):
                chunk_rev.append(b)
            cursor_cy = b.cy
        chunk = list(reversed(chunk_rev))
        if len(chunk) < 2:
            continue
        if any(_is_author_badge_text(b.text) for b in chunk):
            # This action row belongs to the author's own reply row
            continue
        uname = re.sub(r"^(?:置顶评论|置顶|热评|神评|首评)\s+", "", chunk[0].text.strip())[:32].strip()
        if not uname or _NOTIF_META_RE.match(uname) or _is_comment_badge_noise(uname):
            continue
        ctext = " ".join(b.text.strip() for b in chunk[1:] if b.text.strip() and not _NOTIF_META_RE.match(b.text.strip()))
        if not ctext:
            continue
        key = (uname, ctext)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        author_reply = find_note_comment_author_reply(blocks, uname, ctext)
        items.append(
            {
                "user_name": uname,
                "comment_text": ctext,
                "anchor_cy": chunk[0].cy,
                "already_replied": author_reply is not None,
                "replied_hint": author_reply or "",
            }
        )
    return items


def extract_profile_account_name(blocks: list[OCRBlock], source_xml: str = "") -> str:
    """Extract the logged-in account's display nickname from XHS_PROFILE."""
    skip = {"小红书号", "ip属地", "编辑资料", "编辑主页", "关注", "粉丝", "获赞与收藏", "笔记", "日常", "收藏", "赞过", "草稿箱", "我", "消息", "首页", "市集"}
    for b in sorted(blocks, key=lambda item: item.cy):
        if 0.08 <= b.cy <= 0.24 and 0.18 <= b.cx <= 0.78:
            t = b.text.strip()
            low = t.lower()
            if len(t) >= 2 and not any(k in low for k in skip):
                return t[:32]
    return ""


_REPLY_TARGET_PLACEHOLDER_RE = re.compile(
    r"^\s*回复\s*(?:@([^\s:：][^:：]*)|([^\s:：][^:：]{0,40})\s*[:：]|([^\s@:：]{1,32}))\s*$"
)
_REPLY_TARGET_NON_USER = frozenset({"评论", "消息", "一下", "内容", "私信", "作者", "ta", "TA"})
_STATIC_INPUT_PLACEHOLDERS = (
    "回复 @",
    "回复@",
    "说点什么",
    "爱评论的人",
    "让大家听到你的声音",
    "发消息",
    "善语结善缘",
    "友善评论",
    "发条评论",
)


def extract_reply_target_placeholder(text: str) -> str:
    """Return the recipient name when text is an XHS reply placeholder ('回复 @xxx', '回复 xxx:', or Android '回复 xxx')."""
    clean = (text or "").strip()
    if not clean:
        return ""
    m = _REPLY_TARGET_PLACEHOLDER_RE.match(clean)
    if not m:
        return ""
    candidate = (m.group(1) or m.group(2) or m.group(3) or "").strip()
    if candidate in _REPLY_TARGET_NON_USER:
        return ""
    return candidate


def _is_input_placeholder(text: str) -> bool:
    clean = (text or "").strip()
    if not clean:
        return True
    if extract_reply_target_placeholder(clean):
        return True
    return any(clean.startswith(p) for p in _STATIC_INPUT_PLACEHOLDERS)


def _parse_xml_root(source_xml: str) -> tuple[ET.Element, float, float] | None:
    raw = normalize_ui_xml(source_xml).strip()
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
    app_el = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    is_android_xml = bool(app_el is not None and (app_el.attrib.get("bundleId") == "com.xingin.xhs" or app_w >= 700))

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
            aid_low = (el.attrib.get("accessibilityIdentifier") or "").strip().lower()
            # Match "发送" or accessibility id variants like "send", "SendButton"
            is_send = (
                "发送" in btn_text
                or btn_text.lower() in ("send", "sendbutton", "send_btn")
                or aid_low in ("send", "sendbutton", "send_btn", "tv_send", "btn_send")
            )
            # On Android FastInputIME (0px height), the bottom reply send button sits at cy~0.85-0.96
            if is_send and cx >= 0.60:
                max_cy = kbd_top if kbd_top is not None else (0.97 if is_android_xml else 0.78)
                if 0.30 <= cy < max_cy:
                    result["send_btn"] = (cx, cy)
            elif cy < 0.14 and cx < 0.22:
                low_name = f"{btn_text.lower()} {aid_low}"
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

    known = ("首页", "市集", "购物", "发布标签", "发布", "消息", "我")
    for tabbar in root.iter("XCUIElementTypeTabBar"):
        if tabbar.attrib.get("visible", "true") != "true":
            continue
        for el in tabbar.iter():
            if el.attrib.get("visible", "true") != "true":
                continue
            box = _el_norm_box(el, app_w, app_h)
            if not box or box[1] < 0.80:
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
        nh = bot_y - top_y
        if nh >= 0.06 and 0.20 <= top_y <= 0.50 and ("正文" in name or nh >= 0.11):
            safe_cy = min(bot_y - 0.03, top_y + min(nh * 0.40, 0.09))
            return (max(0.25, min(0.65, cx)), safe_cy)
    return None


_XML_POPUP_DISMISS_EXACT = frozenset(
    {
        "我知道了", "以后再说", "暂不", "暂不开启", "暂时不了", "跳过", "关闭",
        "不再提示", "稍后再说", "不允许", "以后", "知道了", "close", "dismiss",
        "skip", "not now", "don't allow",
    }
)
_XML_FEED_AD_CUES = ("广告", "赞助", "直播中", "去看看", "领券", "立即购买", "热卖", "商品")
_XML_CARD_NUM_RE = re.compile(r"^[\d.,+\-\s万千wWkK]+$")
_XML_CARD_TIME_RE = re.compile(r"^(?:\d+\s*(?:秒|分钟|小时|天|周|月)前|刚刚|昨天|前天)$")


def _el_norm_rect(el: ET.Element, app_w: float, app_h: float) -> tuple[float, float, float, float] | None:
    """Return normalized (x, y, w, h) rect for a visible element."""
    try:
        x = float(el.attrib.get("x", 0))
        y = float(el.attrib.get("y", 0))
        w = float(el.attrib.get("width", 0))
        h = float(el.attrib.get("height", 0))
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0 or app_w <= 0 or app_h <= 0:
        return None
    return x / app_w, y / app_h, w / app_w, h / app_h


def _el_primary_text(el: ET.Element) -> str:
    for attr in ("label", "value", "name"):
        v = (el.attrib.get(attr) or "").strip()
        if v:
            return v
    return ""


def parse_xml_feed_ui(source_xml: str) -> dict[str, Any]:
    """
    Parse native WDA iOS Accessibility XML for Xiaohongshu feed/navigation chrome, popups, and feed cards.
    Immune to dark mode and OCR contrast drops.
    """
    result: dict[str, Any] = {
        "app_name": "",
        "bundle_id": "",
        "tab_bar": {},
        "back_btn": None,
        "search_btn": None,
        "top_channels": {},
        "category_chips": [],
        "category_expand_btn": None,
        "popup_dismiss_btn": None,
        "feed_cards": [],
    }
    parsed = _parse_xml_root(source_xml)
    if parsed is None:
        return result
    root, app_w, app_h = parsed

    app = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    if app is not None:
        result["app_name"] = (app.attrib.get("name") or app.attrib.get("bundleId") or "").strip()
        result["bundle_id"] = (app.attrib.get("bundleId") or "").strip()

    result["tab_bar"] = parse_xml_tab_bar(source_xml)

    # Track alert/sheet subtrees for safe popup dismissal
    alert_nodes: set[ET.Element] = set()
    for el in root.iter():
        if el.tag in ("XCUIElementTypeAlert", "XCUIElementTypeSheet"):
            for child in el.iter():
                alert_nodes.add(child)

    seen_chips: set[str] = set()
    seen_cards: set[tuple[int, int, str]] = set()
    for el in root.iter():
        if el.attrib.get("visible", "true") != "true":
            continue
        rect = _el_norm_rect(el, app_w, app_h)
        if not rect:
            continue
        nx, ny, nw, nh = rect
        cx, cy = nx + nw / 2.0, ny + nh / 2.0
        txt = _el_primary_text(el)
        low = txt.lower()
        name_low = (el.attrib.get("name") or "").strip().lower()
        aid_low = (el.attrib.get("accessibilityIdentifier") or "").strip().lower()
        is_selected = (
            el.attrib.get("selected", "false") == "true"
            or "Selected" in (el.attrib.get("traits") or "")
            or (el.tag in ("XCUIElementTypeSwitch", "XCUIElementTypeButton") and el.attrib.get("value") == "1")
        )

        # 1. Popup / Alert / Dialog dismiss buttons
        if el.tag in ("XCUIElementTypeButton", "XCUIElementTypeStaticText"):
            in_alert = el in alert_nodes
            is_dismiss_label = low in _XML_POPUP_DISMISS_EXACT or (
                in_alert and low in {"取消", "cancel", "好", "ok", "允许"}
            )
            is_modal_close_icon = (
                in_alert
                and el.tag == "XCUIElementTypeButton"
                and (0.14 <= cy <= 0.86)
                and nw <= 0.14
                and nh <= 0.08
                and any(k in f"{name_low} {aid_low}" for k in ("close", "dismiss", "popup_close", "dialog_close", "关闭"))
            )
            if (is_dismiss_label or is_modal_close_icon) and result["popup_dismiss_btn"] is None:
                # Never confuse top search bar '取消' with a popup dismiss
                if not (cy <= 0.18 and low in {"取消", "cancel"}):
                    result["popup_dismiss_btn"] = {"label": txt or name_low or "关闭", "cx": cx, "cy": cy}

        # 2. Top-left back button & top-right search magnifying glass
        if el.tag == "XCUIElementTypeButton" and cy <= 0.14:
            id_text = f"{low} {name_low} {aid_low}"
            if cx <= 0.22 and result["back_btn"] is None:
                if any(k in id_text for k in ("navi back", "back", "返回", "<", "〈")):
                    result["back_btn"] = (cx, cy)
            elif cx >= 0.80 and result["search_btn"] is None:
                if "搜索" in txt or "search" in id_text:
                    result["search_btn"] = (cx, cy)

        # 3. Top primary channels ('关注' / '发现' / '附近')
        if el.tag in ("XCUIElementTypeButton", "XCUIElementTypeStaticText", "XCUIElementTypeOther") and 0.04 <= cy <= 0.13:
            if txt in ("关注", "发现", "附近") and txt not in result["top_channels"]:
                result["top_channels"][txt] = {"cx": cx, "cy": cy, "selected": is_selected}

        # 4. Discover/Search horizontal category/tab strip (0.09 <= cy <= 0.23)
        if 0.09 <= cy <= 0.23 and el.tag in ("XCUIElementTypeButton", "XCUIElementTypeStaticText", "XCUIElementTypeCell"):
            if cx >= 0.86 and nw <= 0.14 and result["category_expand_btn"] is None:
                if any(k in f"{low} {name_low} {aid_low}" for k in ("频道", "展开", "更多", "all_channel", "channel_more", "arrow")):
                    result["category_expand_btn"] = (cx, cy)
            elif 1 <= len(txt) <= 8 and txt not in ("关注", "发现", "附近", "搜索", "取消") and txt not in seen_chips:
                if not _XML_CARD_NUM_RE.match(txt):
                    seen_chips.add(txt)
                    result["category_chips"].append(
                        {"label": txt, "cx": cx, "cy": cy, "selected": is_selected}
                    )

        # 5. Two-column feed note cards (XCUIElementTypeCell)
        if el.tag == "XCUIElementTypeCell" and 0.14 <= ny <= 0.82 and 0.34 <= nw <= 0.56 and nh >= 0.14:
            texts: list[str] = []
            for child in el.iter():
                if child.attrib.get("visible", "true") != "true":
                    continue
                if child.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeTextView") or (
                    child.tag == "XCUIElementTypeButton" and child.attrib.get("isText") == "true"
                ):
                    ct = _el_primary_text(child)
                    if ct:
                        texts.append(ct)
            cell_label = (el.attrib.get("label") or el.attrib.get("name") or "").strip()
            if cell_label and cell_label not in ("笔记", "cell") and cell_label not in texts:
                texts.insert(0, cell_label)

            joined_cell = " ".join(texts)
            is_ad = any(cue in joined_cell for cue in _XML_FEED_AD_CUES)
            title_cands = [
                t
                for t in texts
                if len(re.sub(r"[\W_]+", "", t)) >= 3
                and not _XML_CARD_NUM_RE.match(t)
                and not _XML_CARD_TIME_RE.match(t)
            ]
            if not title_cands:
                continue
            best_title = max(title_cands, key=len)[:60]
            ckey = (round(cx * 20), round(cy * 20), best_title[:12])
            if ckey in seen_cards:
                continue
            seen_cards.add(ckey)
            # Tap upper cover/title region (38% down from cell top) to avoid bottom author/like-heart bar
            safe_cy = min(0.84, max(0.18, ny + nh * 0.38))
            result["feed_cards"].append(
                {
                    "title": best_title,
                    "all_text": joined_cell[:160],
                    "cx": cx,
                    "cy": safe_cy,
                    "box": (nx, ny, nw, nh),
                    "is_ad": is_ad,
                }
            )

    return result


def extract_xml_interactive_elements(
    source_xml: str,
    blocks: list[OCRBlock] | None = None,
    *,
    max_items: int = 24,
) -> list[dict[str, Any]]:
    """
    Extract numbered interactive UI elements (Set-of-Mark candidates) from WDA XML, falling back to OCR blocks.
    Each item has: id (1..N), role, label, cx, cy, box=(x, y, w, h).
    """
    elements: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()

    parsed = _parse_xml_root(source_xml)
    if parsed is not None:
        root, app_w, app_h = parsed
        interactive_tags = {
            "XCUIElementTypeButton": "Button",
            "XCUIElementTypeCell": "Cell",
            "XCUIElementTypeSearchField": "SearchField",
            "XCUIElementTypeTextField": "TextField",
            "XCUIElementTypeLink": "Link",
        }
        for el in root.iter():
            if len(elements) >= max_items:
                break
            role = interactive_tags.get(el.tag)
            if not role or el.attrib.get("visible", "true") != "true" or el.attrib.get("enabled", "true") == "false":
                continue
            rect = _el_norm_rect(el, app_w, app_h)
            if not rect:
                continue
            nx, ny, nw, nh = rect
            if nw < 0.03 or nh < 0.02 or (nw > 0.96 and nh > 0.85):
                continue
            cx, cy = nx + nw / 2.0, ny + nh / 2.0
            # For feed cells, place tap marker in upper cover region
            if role == "Cell" and nh >= 0.14:
                cy = min(0.86, ny + nh * 0.38)
            bucket = (round(cx * 18), round(cy * 18))
            if bucket in seen:
                continue
            label = _el_primary_text(el)
            if not label and role == "Cell":
                sub_texts = [
                    _el_primary_text(c)
                    for c in el.iter()
                    if c.tag in ("XCUIElementTypeStaticText", "XCUIElementTypeTextView") and _el_primary_text(c)
                ]
                label = " ".join(sub_texts[:2])
            if not label:
                label = (el.attrib.get("name") or role).strip()
            seen.add(bucket)
            elements.append(
                {
                    "id": len(elements) + 1,
                    "role": role,
                    "label": label[:36],
                    "cx": cx,
                    "cy": cy,
                    "box": (nx, ny, nw, nh),
                }
            )

    if len(elements) < 4 and blocks:
        for b in blocks:
            if len(elements) >= max_items:
                break
            txt = b.text.strip()
            if not txt:
                continue
            bucket = (round(b.cx * 18), round(b.cy * 18))
            if bucket in seen:
                continue
            seen.add(bucket)
            elements.append(
                {
                    "id": len(elements) + 1,
                    "role": "Text",
                    "label": txt[:36],
                    "cx": b.cx,
                    "cy": b.cy,
                    "box": (b.x, b.y, b.w, b.h),
                }
            )
    return elements
