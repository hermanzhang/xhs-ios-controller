from __future__ import annotations

import asyncio
import io
import random
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Awaitable, Callable

from PIL import Image

from backend.automation.ocr_perception import OCRBlock, analyze_screen, find_block, parse_xml_reply_ui
from backend.automation.photo_picker import (
    PickerCell,
    PickerLayout,
    _compact_ws,
    _parse_duration_seconds,
    find_matching_cell,
    find_xml_row_switch_state,
)
from backend.automation.xml_normalizer import normalize_ui_xml
from backend.core.mobile_driver import driver_youtube_app_id, is_android_driver, is_youtube_app_id

# Bilingual (Simplified/Traditional Chinese + English) UI cues for iOS & Android YouTube Apps
YT_RISK_CUES = (
    "Verify it's you",
    "Verify it’s you",
    "验证您的身份",
    "验证你的身份",
    "Sign in to YouTube",
    "登录 YouTube",
    "Account suspended",
    "账号已停用",
    "Unusual activity",
    "异常活动",
    "CAPTCHA",
    "安全验证",
)

YT_POPUP_DISMISS_CUES = (
    "Not now",
    "暂不",
    "以后再说",
    "No thanks",
    "不用了",
    "Skip",
    "跳过",
    "Allow Full Access",
    "允许完全访问",
    "Allow all",
    "全部允许",
    "Allow",
    "允许",
    "Got it",
    "知道了",
    "Dismiss",
    "关闭",
)

YT_BOTTOM_TAB_LABELS = frozenset({"Home", "Shorts", "Subscriptions", "You", "首页", "订阅内容", "订阅", "我"})
YT_CREATE_CUES = ("Create", "创建", "制作", "建立", "tab_create", "pivot_bar_create", "id.ui.browse.create")
YT_CREATE_SHORT_CUES = ("Create a Short", "创建短视频", "制作短视频", "建立 Shorts", "Short", "短视频")
YT_GALLERY_BTN_CUES = ("Add", "添加", "新增", "Gallery", "相册", "图库", "Media picker", "选择媒体", "Photo library", "照片图库")
YT_PICKER_CUES = (
    "Add to Short",
    "添加到短视频",
    "新增至 Shorts",
    "Recents",
    "最近项目",
    "Gallery",
    "图库",
    "Videos",
    "视频",
    "All",
    "全部",
    "Create a Short",
    "创建短视频",
)
YT_TRIM_DONE_CUES = ("Done", "完成")
YT_NEXT_CUES = ("Next", "下一步", "继续")
YT_PROCESSING_CUES = ("Processing", "正在处理", "處理中")

YT_DETAILS_SCREEN_CUES = (
    "Add details",
    "添加详情",
    "新增詳細資訊",
    "Caption your Short",
    "为你的短视频添加说明",
    "为您的短视频添加说明",
    "為 Shorts 加上說明",
    "Upload Short",
    "上传短视频",
    "上傳 Shorts",
    "Select audience",
    "选择观众",
    "選取目標對象",
    "Altered content",
    "已修改的内容",
    "經過修改的內容",
)

YT_CAPTION_FIELD_CUES = (
    "Caption your Short",
    "为你的短视频添加说明",
    "为您的短视频添加说明",
    "為 Shorts 加上說明",
    "Create a title",
    "创建标题",
    "Title",
    "标题",
)

YT_VISIBILITY_ROW_CUES = ("Visibility", "可见性", "瀏覽權限")
YT_VISIBILITY_OPT_CUES: dict[str, tuple[str, ...]] = {
    "public": ("Public", "公开", "公開"),
    "unlisted": ("Unlisted", "不公开列出", "不公開"),
    "private": ("Private", "私享", "私人"),
}

YT_AUDIENCE_ROW_CUES = ("Select audience", "选择观众", "選取目標對象", "Audience", "观众", "目標對象")
YT_NOT_FOR_KIDS_CUES = (
    "No, it's not made for kids",
    "No, it’s not made for kids",
    "不，内容不是面向儿童的",
    "不是面向儿童",
    "不，這部影片不是為兒童打造",
    "Not made for kids",
)

YT_AI_ROW_CUES = (
    "Altered content",
    "已修改的内容",
    "經過修改的內容",
    "Altered or synthetic",
    "合成内容",
)
YT_AI_YES_CUES = ("Yes", "是", "是，包含", "Yes, it includes")

YT_UPLOAD_SHORT_CUES = ("Upload Short", "上传短视频", "上傳 Shorts", "Upload video", "上传视频", "Upload", "上传")
YT_SAVE_DRAFT_CUES = ("Save draft", "保存草稿", "儲存草稿")
YT_ERROR_CUES = (
    "Upload failed",
    "上传失败",
    "上傳失敗",
    "Couldn't upload",
    "无法上传",
    "無法上傳",
    "Daily upload limit",
    "已达每日上传上限",
    "Something went wrong",
    "出了点问题",
    "网络异常",
)

_DURATION_TEXT_SEC_RE = re.compile(r"(\d{1,3})\s*(?:seconds?|secs?|秒)", re.IGNORECASE)


def format_youtube_shorts_caption(
    title: str,
    content: str = "",
    tags: list[str] | None = None,
    *,
    max_len: int = 100,
) -> str:
    """
    Build a concise YouTube Shorts caption (<=100 chars): title + clean #hashtags (+ optional snippet if room remains).
    """
    clean_title = re.sub(r"\s+", " ", (title or "").strip())
    clean_tags: list[str] = []
    seen_low: set[str] = set()
    for raw in tags or []:
        t = re.sub(r"\s+", "", str(raw or "").strip().lstrip("#"))
        if not t:
            continue
        low = t.lower()
        if low in seen_low or f"#{low}" in clean_title.lower():
            continue
        seen_low.add(low)
        clean_tags.append(f"#{t}")

    parts: list[str] = [clean_title] if clean_title else []
    current = " ".join(parts)

    # Append hashtags while respecting YouTube Shorts 100-char ceiling
    for tag in clean_tags:
        candidate = f"{current} {tag}".strip() if current else tag
        if len(candidate) <= max_len:
            current = candidate

    # Append concise content snippet only if title + tags leave ample space and title doesn't already cover it
    clean_content = re.sub(r"\s+", " ", (content or "").strip())
    if clean_content and clean_content not in current and len(current) + 8 < max_len:
        rem = max_len - len(current) - 3
        if rem >= 6:
            snippet = clean_content[:rem].rstrip()
            current = f"{current} | {snippet}".strip(" |")

    return current[:max_len].strip()


def _compact_low(text: str) -> str:
    return re.sub(r"\s+", "", (text or "")).lower()


def _parse_yt_duration(text: str) -> int | None:
    d = _parse_duration_seconds(text)
    if d is not None:
        return d
    m = _DURATION_TEXT_SEC_RE.search(text or "")
    if m:
        return int(m.group(1))
    return None


def find_youtube_xml_element(
    xml_text: str,
    win_w: float,
    win_h: float,
    cues: tuple[str, ...],
    *,
    x_min: float = 0.0,
    x_max: float = 1.0,
    y_min: float = 0.0,
    y_max: float = 1.0,
    roles: tuple[str, ...] | None = None,
    allow_containers: bool = True,
) -> tuple[float, float] | None:
    """Case-insensitive bilingual XML element locator across iOS WDA and Android UIAutomator trees."""
    if not xml_text or not xml_text.strip():
        return None
    norm_xml = normalize_ui_xml(xml_text, fallback_w=win_w, fallback_h=win_h)
    try:
        root = ET.fromstring(norm_xml)
    except ET.ParseError:
        return None

    app = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    eff_w = max(1.0, float(app.attrib.get("width", win_w) or win_w) if app is not None else float(win_w or 414))
    eff_h = max(1.0, float(app.attrib.get("height", win_h) or win_h) if app is not None else float(win_h or 896))

    norm_cues = tuple(_compact_low(c) for c in cues if _compact_low(c))
    if not norm_cues:
        return None

    default_roles = (
        (
            "XCUIElementTypeButton",
            "XCUIElementTypeSwitch",
            "XCUIElementTypeTextView",
            "XCUIElementTypeTextField",
            "XCUIElementTypeStaticText",
            "XCUIElementTypeCell",
            "XCUIElementTypeOther",
        )
        if allow_containers
        else (
            "XCUIElementTypeButton",
            "XCUIElementTypeSwitch",
            "XCUIElementTypeTextView",
            "XCUIElementTypeTextField",
            "XCUIElementTypeStaticText",
        )
    )
    target_roles = roles or default_roles
    role_rank = {
        "XCUIElementTypeButton": 0,
        "XCUIElementTypeSwitch": 0,
        "XCUIElementTypeTextView": 0,
        "XCUIElementTypeTextField": 0,
        "XCUIElementTypeStaticText": 1,
        "XCUIElementTypeCell": 2,
        "XCUIElementTypeOther": 3,
    }
    candidates: list[tuple[int, int, float, float, float]] = []

    for el in root.iter():
        etype = el.attrib.get("type") or el.tag
        if etype not in target_roles:
            continue
        if str(el.attrib.get("visible", "true")).lower() != "true":
            continue
        if str(el.attrib.get("enabled", "true")).lower() == "false":
            continue
        try:
            x = float(el.attrib.get("x", 0))
            y = float(el.attrib.get("y", 0))
            w = float(el.attrib.get("width", 0))
            h = float(el.attrib.get("height", 0))
        except (TypeError, ValueError):
            continue
        if w <= 8 or h <= 8:
            continue
        if etype == "XCUIElementTypeOther" and (h > eff_h * 0.22 or w < 20):
            continue
        cx = (x + w / 2.0) / eff_w
        cy = (y + h / 2.0) / eff_h
        if not (x_min <= cx <= x_max and y_min <= cy <= y_max):
            continue

        texts = [
            _compact_low(el.attrib.get(k) or "")
            for k in ("name", "label", "value", "placeholderValue", "accessibilityIdentifier")
        ]
        texts = [t for t in texts if t]
        if not texts:
            continue

        for cue in norm_cues:
            if any(t == cue for t in texts):
                candidates.append((0, role_rank.get(etype, 4), w * h, cx, cy))
                break
            if len(cue) >= 2 and any(cue in t for t in texts):
                candidates.append((1, role_rank.get(etype, 4), w * h, cx, cy))
                break

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][3], candidates[0][4]


def _find_bilingual_ocr_xy(
    blocks: list[OCRBlock],
    cues: tuple[str, ...],
    *,
    x_min: float = 0.0,
    x_max: float = 1.0,
    y_min: float = 0.0,
    y_max: float = 1.0,
) -> tuple[float, float] | None:
    norm_cues = tuple(_compact_low(c) for c in cues if _compact_low(c))
    exact_hits: list[OCRBlock] = []
    sub_hits: list[OCRBlock] = []
    for b in blocks:
        if not (x_min <= b.cx <= x_max and y_min <= b.cy <= y_max):
            continue
        bt = _compact_low(b.text)
        if not bt:
            continue
        if any(bt == c for c in norm_cues):
            exact_hits.append(b)
        elif any(len(c) >= 2 and c in bt for c in norm_cues):
            sub_hits.append(b)
    if exact_hits:
        return exact_hits[0].cx, exact_hits[0].cy
    if sub_hits:
        return sub_hits[0].cx, sub_hits[0].cy
    return None


def parse_youtube_picker_xml(xml_text: str, win_w: float, win_h: float) -> PickerLayout | None:
    """
    Parse YouTube Shorts media gallery XML (iOS WDA or Android UIAutomator) into a PickerLayout
    where each cell's tap point is the tile center (tapping opens Trim/Preview directly).
    """
    if not xml_text or not xml_text.strip():
        return None
    norm_xml = normalize_ui_xml(xml_text, fallback_w=win_w, fallback_h=win_h)
    try:
        root = ET.fromstring(norm_xml)
    except ET.ParseError:
        return None

    app = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    eff_w = max(1.0, float(app.attrib.get("width", win_w) or win_w) if app is not None else float(win_w or 414))
    eff_h = max(1.0, float(app.attrib.get("height", win_h) or win_h) if app is not None else float(win_h or 896))

    min_cell_w = eff_w * 0.18
    max_cell_w = eff_w * 0.45
    min_cell_h = eff_h * 0.08
    max_cell_h = eff_h * 0.42

    videos_tab_center: tuple[float, float] | None = None
    videos_tab_selected = False
    header_bottom = eff_h * 0.14
    tray_top = eff_h * 0.94

    # Detect Videos tab / filter chip if present
    for el in root.iter():
        if str(el.attrib.get("visible", "true")).lower() != "true":
            continue
        try:
            x = float(el.attrib.get("x", 0))
            y = float(el.attrib.get("y", 0))
            w = float(el.attrib.get("width", 0))
            h = float(el.attrib.get("height", 0))
        except (TypeError, ValueError):
            continue
        if w <= 16 or h <= 14 or y > eff_h * 0.25:
            continue
        txt = (el.attrib.get("name") or el.attrib.get("label") or el.attrib.get("value") or "").strip()
        if txt in ("Videos", "视频", "影片"):
            videos_tab_center = ((x + w / 2.0) / eff_w, (y + h / 2.0) / eff_h)
            videos_tab_selected = (
                str(el.attrib.get("selected", "false")).lower() == "true"
                or "Selected" in (el.attrib.get("traits") or "")
                or el.attrib.get("value") == "1"
            )
            header_bottom = max(header_bottom, y + h)

    # Prefer CollectionView containing grid tiles; otherwise scan visible square/portrait tile cells directly
    grid_cv: ET.Element | None = None
    best_score = (-1, -1.0)
    for el in root.iter():
        if (el.attrib.get("type") or el.tag) != "XCUIElementTypeCollectionView":
            continue
        try:
            w = float(el.attrib.get("width", 0))
            h = float(el.attrib.get("height", 0))
            y = float(el.attrib.get("y", 0))
        except (TypeError, ValueError):
            continue
        if w >= eff_w * 0.70 and h >= eff_h * 0.28 and y < eff_h * 0.55:
            direct_tiles = sum(
                1
                for ch in el
                if (ch.attrib.get("type") or ch.tag) == "XCUIElementTypeCell"
                and min_cell_w <= float(ch.attrib.get("width", 0) or 0) <= max_cell_w
                and min_cell_h <= float(ch.attrib.get("height", 0) or 0) <= max_cell_h
            )
            sc = (direct_tiles, w * h)
            if sc > best_score:
                best_score = sc
                grid_cv = el

    if grid_cv is not None:
        header_bottom = max(header_bottom, float(grid_cv.attrib.get("y", 0) or 0))
        raw_candidates = [
            ch for ch in grid_cv.iter() if (ch.attrib.get("type") or ch.tag) == "XCUIElementTypeCell"
        ]
    else:
        raw_candidates = [
            el
            for el in root.iter()
            if (el.attrib.get("type") or el.tag) in ("XCUIElementTypeCell", "XCUIElementTypeButton")
        ]

    cells: list[PickerCell] = []
    seen_pos: set[tuple[int, int]] = set()
    for idx, el in enumerate(raw_candidates):
        if str(el.attrib.get("visible", "true")).lower() != "true":
            continue
        try:
            cx = float(el.attrib.get("x", 0))
            cy = float(el.attrib.get("y", 0))
            cw = float(el.attrib.get("width", 0))
            ch = float(el.attrib.get("height", 0))
        except (TypeError, ValueError):
            continue
        if not (min_cell_w <= cw <= max_cell_w and min_cell_h <= ch <= max_cell_h):
            continue
        if cy + ch <= header_bottom or cy >= tray_top:
            continue
        pos_key = (round(cx / 18.0), round(cy / 18.0))
        if pos_key in seen_pos:
            continue
        seen_pos.add(pos_key)

        is_video = False
        duration_sec: int | None = None
        is_camera_tile = False
        for child in el.iter():
            for attr_k in ("name", "label", "value", "accessibilityIdentifier"):
                txt = (child.attrib.get(attr_k) or "").strip()
                if not txt:
                    continue
                low = txt.lower()
                if any(k in low for k in ("camera", "record", "拍摄", "相机", "錄影")):
                    is_camera_tile = True
                parsed_d = _parse_yt_duration(txt)
                if parsed_d is not None:
                    is_video = True
                    if duration_sec is None:
                        duration_sec = parsed_d
                elif "video" in low or "视频" in txt or "影片" in txt:
                    is_video = True
        if is_camera_tile:
            continue

        # YouTube picker selects & opens Trim when tapping the tile center
        center_x = cx + cw / 2.0
        center_y = cy + ch / 2.0
        tile_vis = (center_y >= header_bottom + 6.0) and (center_y <= tray_top - 6.0)
        try:
            raw_idx = int(el.attrib.get("index", idx))
        except ValueError:
            raw_idx = idx
        cells.append(
            PickerCell(
                index=raw_idx,
                x=cx,
                y=cy,
                w=cw,
                h=ch,
                btn_x=center_x - 16.0,
                btn_y=center_y - 16.0,
                btn_w=32.0,
                btn_h=32.0,
                btn_visible=tile_vis,
                is_selected=False,
                is_video=is_video or videos_tab_selected,
                duration_sec=duration_sec,
            )
        )

    if not cells:
        return None

    return PickerLayout(
        win_w=eff_w,
        win_h=eff_h,
        header_bottom=header_bottom,
        tray_top=tray_top,
        photos_tab_center=None,
        photos_tab_selected=False,
        next_btn_center=None,
        next_btn_visible=False,
        selected_count=0,
        cells=cells,
        videos_tab_center=videos_tab_center,
        videos_tab_selected=videos_tab_selected,
    )


def _check_youtube_risk(full_text: str, xml_text: str) -> str:
    combined = f"{full_text} {xml_text}".lower()
    for cue in YT_RISK_CUES:
        if cue.lower() in combined:
            return cue
    return ""


def _is_on_details_screen(full_text: str, xml_text: str) -> bool:
    comb = _compact_low(f"{full_text} {xml_text}")
    return any(_compact_low(c) in comb for c in YT_DETAILS_SCREEN_CUES)


def _is_on_picker_screen(full_text: str, xml_text: str, win_w: float, win_h: float) -> bool:
    if parse_youtube_picker_xml(xml_text, win_w, win_h) is not None:
        return True
    comb = _compact_low(f"{full_text} {xml_text}")
    return any(_compact_low(c) in comb for c in ("addtoshort", "添加到短视频", "recents", "最近项目"))


async def _capture_yt_state(driver: Any) -> tuple[bytes, str, Any, float, float]:
    shot = await driver.screenshot_bytes()
    xml = await driver.source_xml() if hasattr(driver, "source_xml") else ""
    win_w, win_h = await driver.window_size() if hasattr(driver, "window_size") else (414.0, 896.0)
    try:
        perc = await analyze_screen(shot, xml)
    except TypeError:
        perc = await analyze_screen(shot)
    return shot, xml, perc, float(win_w), float(win_h)


async def _resolve_yt_target(
    xml: str,
    blocks: list[OCRBlock],
    win_w: float,
    win_h: float,
    cues: tuple[str, ...],
    *,
    x_min: float = 0.0,
    x_max: float = 1.0,
    y_min: float = 0.0,
    y_max: float = 1.0,
    roles: tuple[str, ...] | None = None,
    allow_containers: bool = True,
) -> tuple[float, float] | None:
    xy = find_youtube_xml_element(
        xml,
        win_w,
        win_h,
        cues,
        x_min=x_min,
        x_max=x_max,
        y_min=y_min,
        y_max=y_max,
        roles=roles,
        allow_containers=allow_containers,
    )
    if xy is not None:
        return xy
    return _find_bilingual_ocr_xy(blocks, cues, x_min=x_min, x_max=x_max, y_min=y_min, y_max=y_max)


async def _step_back_yt(driver: Any, xml: str, blocks: list[OCRBlock], win_w: float, win_h: float) -> None:
    if is_android_driver(driver) and hasattr(driver, "press_back"):
        await driver.press_back()
        return
    back_xy = await _resolve_yt_target(
        xml,
        blocks,
        win_w,
        win_h,
        ("Navigate up", "Back", "返回", "Close", "关闭", "<", "〈"),
        x_max=0.22,
        y_max=0.14,
    )
    if back_xy is not None:
        await driver.tap_norm(back_xy[0], back_xy[1])
    else:
        await driver.tap_norm(0.07, 0.075)


async def _dismiss_yt_keyboard(driver: Any) -> bool:
    if is_android_driver(driver) and hasattr(driver, "hide_keyboard"):
        for _ in range(2):
            if await driver.hide_keyboard():
                return True
            await asyncio.sleep(0.35)
        return not (await driver.is_keyboard_visible() if hasattr(driver, "is_keyboard_visible") else False)

    for _ in range(3):
        _, xml, perc, win_w, win_h = await _capture_yt_state(driver)
        kbd_top = parse_xml_reply_ui(xml).get("keyboard_top") if xml else None
        done_xy = await _resolve_yt_target(
            xml,
            perc.blocks,
            win_w,
            win_h,
            ("Done", "完成", "收起", "Hide keyboard"),
            x_min=0.68,
            y_min=0.40,
            y_max=0.72,
        )
        if kbd_top is None and done_xy is None:
            return True
        if done_xy is not None:
            await driver.tap_norm(done_xy[0], done_xy[1])
        else:
            await driver.tap_norm(0.50, 0.08)
        await asyncio.sleep(random.uniform(0.45, 0.75))
    return False


async def _dismiss_yt_popups(driver: Any) -> tuple[bytes, str, Any, float, float]:
    shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
    for _ in range(2):
        btn_xy = await _resolve_yt_target(
            xml,
            perc.blocks,
            win_w,
            win_h,
            YT_POPUP_DISMISS_CUES,
            y_min=0.18,
            y_max=0.92,
            roles=("XCUIElementTypeButton", "XCUIElementTypeStaticText"),
            allow_containers=False,
        )
        # Do not dismiss "Done"/"允许" if we are already on the main Details or Picker screen
        if btn_xy is None or _is_on_details_screen(perc.full_text, xml):
            break
        await driver.tap_norm(btn_xy[0], btn_xy[1])
        await asyncio.sleep(random.uniform(0.6, 1.0))
        shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
    return shot, xml, perc, win_w, win_h


async def _find_youtube_create_button(
    xml: str, blocks: list[OCRBlock], win_w: float, win_h: float
) -> tuple[float, float]:
    """Locate the bottom-center YouTube '+' Create button without hitting Android's 3-button nav bar."""
    create_xy = await _resolve_yt_target(
        xml,
        blocks,
        win_w,
        win_h,
        YT_CREATE_CUES,
        x_min=0.35,
        x_max=0.65,
        y_min=0.80,
        y_max=0.98,
    )
    if create_xy is not None:
        return create_xy

    # Derive exact tab bar Y from Home / Shorts / Subscriptions / You tabs when '+' has no text/desc
    tab_ys: list[float] = []
    for label in ("Home", "Shorts", "Subscriptions", "You", "首页", "订阅内容", "我"):
        pt = find_youtube_xml_element(xml, win_w, win_h, (label,), y_min=0.80, y_max=0.98)
        if pt is not None:
            tab_ys.append(pt[1])
    if not tab_ys:
        for b in blocks:
            if b.cy >= 0.80 and b.text.strip() in YT_BOTTOM_TAB_LABELS:
                tab_ys.append(b.cy)
    y_est = (sum(tab_ys) / len(tab_ys)) if tab_ys else 0.935
    return (0.50, min(0.955, max(0.84, y_est)))


async def execute_real_youtube_short_publish(
    *,
    driver: Any,
    title: str,
    content: str,
    tags: list[str],
    mode: str,
    visibility: str,
    mark_ai_content: bool,
    humanize_typing: bool,
    pre_warmup: bool,
    media_paths: list[Path],
    target_vectors: list[Any],
    expected_durations: list[float | None],
    update_progress: Callable[[str], Awaitable[None]],
) -> tuple[bool, str]:
    """
    End-to-end cross-platform (iOS + Android) YouTube Shorts publisher with bilingual CN/EN UI matching,
    visual+duration video selection, caption formatting, visibility/audience/AI disclosure, and fail-loud checks.
    """
    yt_app_id = driver_youtube_app_id(driver)
    norm_vis = visibility if visibility in ("public", "unlisted", "private") else "public"

    await update_progress("正在打开 YouTube 并进入 Shorts 创作页...")
    await driver.launch_app(yt_app_id)
    await asyncio.sleep(random.uniform(1.6, 2.5))

    if hasattr(driver, "active_app_bundle_id"):
        fg = await driver.active_app_bundle_id()
        if fg and not is_youtube_app_id(fg):
            await driver.launch_app(yt_app_id)
            await asyncio.sleep(random.uniform(1.4, 2.2))

    shot, xml, perc, win_w, win_h = await _dismiss_yt_popups(driver)
    risk_hit = _check_youtube_risk(perc.full_text, xml)
    if risk_hit or perc.is_risk_blocked:
        return False, "CAPTCHA_BLOCK"

    # Optional light warmup swipe on YouTube Home/Shorts feed
    if pre_warmup and not _is_on_picker_screen(perc.full_text, xml, win_w, win_h) and not _is_on_details_screen(perc.full_text, xml):
        await update_progress("发布前在 YouTube 拟人热身浏览 1 屏...")
        rx = random.uniform(0.44, 0.56)
        await driver.swipe_norm(
            rx,
            random.uniform(0.68, 0.76),
            rx + random.uniform(-0.04, 0.04),
            random.uniform(0.30, 0.44),
            duration_ms=random.randint(300, 440),
            bezier=True,
        )
        await asyncio.sleep(random.uniform(1.4, 2.4))
        shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)

    # Stage 1: Navigate to YouTube Shorts Gallery Picker
    reached_picker = _is_on_picker_screen(perc.full_text, xml, win_w, win_h)
    for _ in range(4):
        if reached_picker or _is_on_details_screen(perc.full_text, xml):
            break
        # Check if Create Bottom Sheet is already open ("Create a Short" / "创建短视频")
        sheet_short_xy = await _resolve_yt_target(
            xml,
            perc.blocks,
            win_w,
            win_h,
            ("Create a Short", "创建短视频", "制作短视频", "建立 Shorts"),
            y_min=0.35,
            y_max=0.92,
        )
        if sheet_short_xy is not None:
            await driver.tap_norm(sheet_short_xy[0], sheet_short_xy[1])
            await asyncio.sleep(random.uniform(1.2, 1.8))
            shot, xml, perc, win_w, win_h = await _dismiss_yt_popups(driver)
            reached_picker = _is_on_picker_screen(perc.full_text, xml, win_w, win_h)
            continue

        # Check if on Shorts Camera screen (bottom-left Gallery / Add button visible)
        gallery_xy = await _resolve_yt_target(
            xml,
            perc.blocks,
            win_w,
            win_h,
            YT_GALLERY_BTN_CUES,
            x_max=0.32,
            y_min=0.70,
            y_max=0.94,
        )
        if gallery_xy is not None:
            # Ensure "Short / 短视频" creation mode is selected if mode switcher is shown
            short_mode_xy = await _resolve_yt_target(
                xml,
                perc.blocks,
                win_w,
                win_h,
                ("Short", "短视频"),
                y_min=0.86,
                y_max=0.98,
            )
            if short_mode_xy is not None:
                await driver.tap_norm(short_mode_xy[0], short_mode_xy[1])
                await asyncio.sleep(0.45)
            await driver.tap_norm(gallery_xy[0], gallery_xy[1])
            await asyncio.sleep(random.uniform(1.2, 1.8))
            shot, xml, perc, win_w, win_h = await _dismiss_yt_popups(driver)
            reached_picker = _is_on_picker_screen(perc.full_text, xml, win_w, win_h)
            continue

        # Otherwise tap bottom-center '+' Create button
        plus_xy = await _find_youtube_create_button(xml, perc.blocks, win_w, win_h)
        await driver.tap_norm(plus_xy[0], plus_xy[1])
        await asyncio.sleep(random.uniform(1.2, 1.9))
        shot, xml, perc, win_w, win_h = await _dismiss_yt_popups(driver)
        if _check_youtube_risk(perc.full_text, xml):
            return False, "CAPTCHA_BLOCK"
        reached_picker = _is_on_picker_screen(perc.full_text, xml, win_w, win_h)

    if not reached_picker and not _is_on_details_screen(perc.full_text, xml):
        return (
            False,
            f"未能进入 YouTube Shorts 选视频界面（当前识别：{perc.full_text[:45] or '空屏或未登录 YouTube'}）",
        )

    # Stage 2: Visually match & pick target video (frame-0 + duration filter; fail loud if missing!)
    if not _is_on_details_screen(perc.full_text, xml):
        await update_progress("正在 YouTube 相册中视觉匹配目标短视频...")
        layout = parse_youtube_picker_xml(xml, win_w, win_h)
        if layout is None:
            return False, "未能解析 YouTube 相册视频列表，已中止以防误选错误视频"

        # Switch to Videos tab immediately if exposed and not selected
        if layout.videos_tab_center and not layout.videos_tab_selected:
            await driver.tap_norm(*layout.videos_tab_center, jitter=False)
            await asyncio.sleep(1.0)
            shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
            layout = parse_youtube_picker_xml(xml, win_w, win_h) or layout

        newest_first = is_android_driver(driver)
        matched_cell: PickerCell | None = None
        for sweep in range(4):
            screen_im = Image.open(io.BytesIO(shot)).convert("RGB")
            if target_vectors:
                found, clipped, clip_dir, _ = find_matching_cell(
                    target_vectors,
                    0,
                    layout,
                    screen_im,
                    media_kind="video",
                    expected_durations=expected_durations,
                    newest_first=newest_first,
                )
                if found is not None:
                    matched_cell = found
                    break
                if clipped is not None and clip_dir:
                    if clip_dir == "clipped_bottom":
                        await driver.swipe_norm(0.50, 0.62, 0.50, 0.36, duration_ms=300, bezier=False)
                    else:
                        await driver.swipe_norm(0.50, 0.36, 0.50, 0.62, duration_ms=300, bezier=False)
                    await asyncio.sleep(0.65)
                    shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
                    layout = parse_youtube_picker_xml(xml, win_w, win_h) or layout
                    continue
            if sweep < 3:
                await driver.swipe_norm(0.50, 0.66, 0.50, 0.28, duration_ms=340, bezier=True)
                await asyncio.sleep(0.75)
                shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
                layout = parse_youtube_picker_xml(xml, win_w, win_h) or layout

        if matched_cell is None:
            return False, "未能在 YouTube 相册中匹配到待发布视频（已中止选择，防止误发相册中其他视频）"

        await driver.tap_norm(matched_cell.btn_cx / layout.win_w, matched_cell.btn_cy / layout.win_h, jitter=False)
        await asyncio.sleep(random.uniform(1.3, 2.0))

    # Stage 3: Advance through Trim ("Done"/"完成"), Processing spinner, and Shorts Editor ("Next"/"下一步")
    await update_progress("正在确认视频片段并进入 YouTube Shorts 详情页...")
    for _ in range(10):
        shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
        if _check_youtube_risk(perc.full_text, xml):
            return False, "CAPTCHA_BLOCK"
        if _is_on_details_screen(perc.full_text, xml):
            break

        # Wait politely while YouTube processes/transcodes the Short clip
        comb_proc = _compact_low(f"{perc.full_text} {xml}")
        if any(_compact_low(c) in comb_proc for c in YT_PROCESSING_CUES):
            await asyncio.sleep(2.2)
            continue

        # Trim step shows "Done" / "完成"; Shorts Editor shows "Next" / "下一步" (bottom-right or top-right)
        done_xy = await _resolve_yt_target(
            xml, perc.blocks, win_w, win_h, YT_TRIM_DONE_CUES, x_min=0.55, y_min=0.72, y_max=0.98
        ) or await _resolve_yt_target(
            xml, perc.blocks, win_w, win_h, YT_TRIM_DONE_CUES, x_min=0.68, y_min=0.04, y_max=0.16
        )
        if done_xy is not None:
            await driver.tap_norm(done_xy[0], done_xy[1])
            await asyncio.sleep(random.uniform(1.6, 2.4))
            continue

        next_xy = await _resolve_yt_target(
            xml, perc.blocks, win_w, win_h, YT_NEXT_CUES, x_min=0.55, y_min=0.72, y_max=0.98
        ) or await _resolve_yt_target(
            xml, perc.blocks, win_w, win_h, YT_NEXT_CUES, x_min=0.68, y_min=0.04, y_max=0.16
        )
        if next_xy is not None:
            await driver.tap_norm(next_xy[0], next_xy[1])
            await asyncio.sleep(random.uniform(1.2, 2.0))
            continue

        # Fallback: bottom-right checkmark button in Shorts editor (if icon-only with accessibility label)
        check_xy = await _resolve_yt_target(
            xml,
            perc.blocks,
            win_w,
            win_h,
            ("Confirm", "确定", "确认", "Check", "checkmark", "next_button", "done_button"),
            x_min=0.70,
            y_min=0.75,
            y_max=0.98,
        )
        if check_xy is not None:
            await driver.tap_norm(check_xy[0], check_xy[1])
            await asyncio.sleep(random.uniform(1.2, 2.0))
            continue
        await asyncio.sleep(1.0)

    if not _is_on_details_screen(perc.full_text, xml):
        return False, f"未能进入 YouTube Shorts 详情填写页（当前识别：{perc.full_text[:45] or '未知界面'}）"

    # Stage 4: Fill Shorts Caption (Title + #tags, <=100 chars)
    caption = format_youtube_shorts_caption(title, content, tags, max_len=100)
    await update_progress("正在填写 YouTube Shorts 标题与话题标签...")
    caption_xy = await _resolve_yt_target(
        xml,
        perc.blocks,
        win_w,
        win_h,
        YT_CAPTION_FIELD_CUES,
        y_min=0.08,
        y_max=0.45,
    )
    if caption_xy is None:
        # Fallback: locate primary TextView/TextField in top half of Details screen
        caption_xy = find_youtube_xml_element(
            xml,
            win_w,
            win_h,
            ("title", "caption", "说明", "标题"),
            y_min=0.08,
            y_max=0.45,
            roles=("XCUIElementTypeTextView", "XCUIElementTypeTextField"),
        )
    if caption_xy is not None:
        await driver.tap_norm(caption_xy[0], caption_xy[1])
    else:
        await driver.tap_norm(0.45, 0.22)
    await asyncio.sleep(random.uniform(0.45, 0.75))
    await driver.input_text(caption, submit=False, humanize=humanize_typing, allow_pasteboard=False)
    await asyncio.sleep(random.uniform(0.45, 0.75))
    await _dismiss_yt_keyboard(driver)

    # Stage 5: Set Visibility (Public / Unlisted / Private)
    shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
    target_vis_cues = YT_VISIBILITY_OPT_CUES[norm_vis]
    await update_progress(f"正在确认 YouTube 可见性（{target_vis_cues[1]}）...")
    vis_row_xy = await _resolve_yt_target(xml, perc.blocks, win_w, win_h, YT_VISIBILITY_ROW_CUES, y_min=0.22, y_max=0.86)
    if vis_row_xy is not None:
        # Check if desired visibility is already active on the Details row before tapping in
        already_vis = await _resolve_yt_target(
            xml,
            perc.blocks,
            win_w,
            win_h,
            target_vis_cues,
            y_min=max(0.18, vis_row_xy[1] - 0.05),
            y_max=min(0.90, vis_row_xy[1] + 0.06),
        )
        if already_vis is None:
            await driver.tap_norm(vis_row_xy[0], vis_row_xy[1])
            await asyncio.sleep(random.uniform(0.75, 1.15))
            shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
            opt_xy = await _resolve_yt_target(xml, perc.blocks, win_w, win_h, target_vis_cues, y_min=0.14, y_max=0.82)
            if opt_xy is None:
                return False, f"打开可见性页面后未识别到「{target_vis_cues[1]} / {target_vis_cues[0]}」选项"
            await driver.tap_norm(opt_xy[0], opt_xy[1])
            await asyncio.sleep(random.uniform(0.55, 0.85))
            shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
            if not _is_on_details_screen(perc.full_text, xml):
                await _step_back_yt(driver, xml, perc.blocks, win_w, win_h)
                await asyncio.sleep(random.uniform(0.65, 1.0))
                shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)

    # Stage 6: Ensure Audience is set to "No, it's not made for kids"
    await update_progress("正在确认观众设置（非面向儿童）...")
    aud_row_xy = await _resolve_yt_target(xml, perc.blocks, win_w, win_h, YT_AUDIENCE_ROW_CUES, y_min=0.25, y_max=0.86)
    if aud_row_xy is not None:
        already_nfk = await _resolve_yt_target(
            xml,
            perc.blocks,
            win_w,
            win_h,
            YT_NOT_FOR_KIDS_CUES,
            y_min=max(0.20, aud_row_xy[1] - 0.05),
            y_max=min(0.90, aud_row_xy[1] + 0.06),
        )
        if already_nfk is None:
            await driver.tap_norm(aud_row_xy[0], aud_row_xy[1])
            await asyncio.sleep(random.uniform(0.75, 1.15))
            shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
            nfk_xy = await _resolve_yt_target(xml, perc.blocks, win_w, win_h, YT_NOT_FOR_KIDS_CUES, y_min=0.16, y_max=0.85)
            if nfk_xy is not None:
                await driver.tap_norm(nfk_xy[0], nfk_xy[1])
                await asyncio.sleep(random.uniform(0.55, 0.85))
            shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
            if not _is_on_details_screen(perc.full_text, xml):
                await _step_back_yt(driver, xml, perc.blocks, win_w, win_h)
                await asyncio.sleep(random.uniform(0.65, 1.0))
                shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)

    # Stage 7: Mark YouTube "Altered content / 已修改的内容" (AI synthetic disclosure)
    if mark_ai_content:
        await update_progress("正在勾选 YouTube「已修改的内容 / Altered content」AI 声明...")
        ai_row_xy: tuple[float, float] | None = None
        for scroll_try in range(3):
            ai_row_xy = await _resolve_yt_target(xml, perc.blocks, win_w, win_h, YT_AI_ROW_CUES, y_min=0.20, y_max=0.86)
            if ai_row_xy is not None:
                break
            if scroll_try < 2:
                await driver.swipe_norm(0.50, 0.72, 0.50, 0.36, duration_ms=320, bezier=True)
                await asyncio.sleep(0.7)
                shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
        if ai_row_xy is None:
            return False, "未在 YouTube 详情页识别到「已修改的内容 / Altered content」AI 声明入口，已中止发布（如需跳过请关闭 AI 内容声明开关）"

        await driver.tap_norm(ai_row_xy[0], ai_row_xy[1])
        await asyncio.sleep(random.uniform(0.75, 1.15))
        shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
        if _check_youtube_risk(perc.full_text, xml):
            return False, "CAPTCHA_BLOCK"

        yes_sw = find_xml_row_switch_state(xml, win_w, win_h, YT_AI_YES_CUES) if xml else None
        if yes_sw is not None:
            if not yes_sw[0]:
                await driver.tap_norm(yes_sw[1], yes_sw[2], jitter=False)
                await asyncio.sleep(random.uniform(0.55, 0.85))
                shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)
                yes_sw2 = find_xml_row_switch_state(xml, win_w, win_h, YT_AI_YES_CUES) if xml else None
                if yes_sw2 is not None and not yes_sw2[0]:
                    return False, "点击 YouTube AI 声明「是 / Yes」后未确认选中，已中止发布"
        else:
            yes_xy = await _resolve_yt_target(xml, perc.blocks, win_w, win_h, YT_AI_YES_CUES, y_min=0.18, y_max=0.78)
            if yes_xy is None:
                return False, "进入 YouTube AI 声明页后未识别到「是 / Yes」选项，已中止发布"
            await driver.tap_norm(yes_xy[0], yes_xy[1])
            await asyncio.sleep(random.uniform(0.55, 0.85))
            shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)

        if not _is_on_details_screen(perc.full_text, xml):
            await _step_back_yt(driver, xml, perc.blocks, win_w, win_h)
            await asyncio.sleep(random.uniform(0.65, 1.0))
            shot, xml, perc, win_w, win_h = await _capture_yt_state(driver)

    # Stage 8: Submit ("Save draft" vs "Upload Short") & Post-Submit Outcome Verification
    if mode == "draft":
        await update_progress("正在将 YouTube Shorts 保存到草稿...")
        draft_xy = await _resolve_yt_target(xml, perc.blocks, win_w, win_h, YT_SAVE_DRAFT_CUES, y_min=0.72, y_max=0.98)
        if draft_xy is None:
            return False, "未在 YouTube 详情页识别到「保存草稿 / Save draft」按钮"
        await driver.tap_norm(draft_xy[0], draft_xy[1])
    else:
        await update_progress("正在点击「上传短视频 / Upload Short」发布...")
        upload_xy = await _resolve_yt_target(xml, perc.blocks, win_w, win_h, YT_UPLOAD_SHORT_CUES, y_min=0.72, y_max=0.98)
        if upload_xy is None:
            return False, "未在 YouTube 详情页识别到「上传短视频 / Upload Short」按钮"
        await driver.tap_norm(upload_xy[0], upload_xy[1])

    await asyncio.sleep(random.uniform(3.0, 4.5))
    _, post_xml, post_perc, _, _ = await _capture_yt_state(driver)
    if _check_youtube_risk(post_perc.full_text, post_xml) or post_perc.is_risk_blocked:
        return False, "CAPTCHA_BLOCK"

    post_comb = _compact_low(f"{post_perc.full_text} {post_xml}")
    for err_cue in YT_ERROR_CUES:
        if _compact_low(err_cue) in post_comb:
            return False, f"YouTube 发布提示异常：{err_cue}"

    if mode != "draft":
        still_upload_btn = find_youtube_xml_element(
            post_xml, win_w, win_h, YT_UPLOAD_SHORT_CUES, y_min=0.72, y_max=0.98
        ) or _find_bilingual_ocr_xy(post_perc.blocks, YT_UPLOAD_SHORT_CUES, y_min=0.72, y_max=0.98)
        if still_upload_btn is not None and _is_on_details_screen(post_perc.full_text, post_xml):
            return False, "点击「上传短视频 / Upload Short」后仍停留在详情填写页（可能存在未填项或被键盘遮挡），未能确认上传成功"

    return True, ""
