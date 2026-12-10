from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from PIL import Image

from backend.automation.xml_normalizer import normalize_ui_xml


PICKER_TAB_NAMES = frozenset({"全部", "视频", "照片", "图片", "实况图", "全屏图"})
_DURATION_RE = re.compile(r"(?:^|\s)(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s|$)")
_NEXT_COUNT_RE = re.compile(r"下一步\s*\((\d+)\)")


def _parse_duration_seconds(text: str) -> int | None:
    m = _DURATION_RE.search(text or "")
    if not m:
        return None
    if m.group(3) is not None:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    return int(m.group(1)) * 60 + int(m.group(2))


@dataclass(slots=True)
class PickerCell:
    index: int
    x: float
    y: float
    w: float
    h: float
    btn_x: float
    btn_y: float
    btn_w: float
    btn_h: float
    btn_visible: bool
    is_selected: bool
    is_video: bool
    duration_sec: int | None = None

    @property
    def btn_cx(self) -> float:
        return self.btn_x + self.btn_w / 2.0

    @property
    def btn_cy(self) -> float:
        return self.btn_y + self.btn_h / 2.0


@dataclass(slots=True)
class PickerLayout:
    win_w: float
    win_h: float
    header_bottom: float
    tray_top: float
    photos_tab_center: tuple[float, float] | None
    photos_tab_selected: bool
    next_btn_center: tuple[float, float] | None
    next_btn_visible: bool
    selected_count: int
    cells: list[PickerCell]
    videos_tab_center: tuple[float, float] | None = None
    videos_tab_selected: bool = False


def _fattr(el: ET.Element, key: str, default: float = 0.0) -> float:
    raw = el.attrib.get(key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _is_true(val: str | None) -> bool:
    return str(val or "").strip().lower() == "true"


def parse_picker_xml(xml_text: str, win_w: float, win_h: float) -> PickerLayout | None:
    """Parse WDA or Android accessibility XML of Xiaohongshu's media picker into structured cells & safe bounds."""
    if not xml_text or not xml_text.strip():
        return None
    norm_xml = normalize_ui_xml(xml_text, fallback_w=win_w, fallback_h=win_h)
    try:
        root = ET.fromstring(norm_xml)
    except ET.ParseError:
        return None

    win_w = max(1.0, float(win_w))
    win_h = max(1.0, float(win_h))

    tab_bottoms: list[float] = []
    photos_tab_center: tuple[float, float] | None = None
    photos_tab_selected = False
    videos_tab_center: tuple[float, float] | None = None
    videos_tab_selected = False
    tray_tops: list[float] = []
    next_btn_center: tuple[float, float] | None = None
    next_btn_visible = False
    next_count: int | None = None

    for el in root.iter():
        etype = el.attrib.get("type", "")
        name = (el.attrib.get("name") or "").strip()
        label = (el.attrib.get("label") or "").strip()
        val = (el.attrib.get("value") or "").strip()
        traits = el.attrib.get("traits") or ""
        vis = _is_true(el.attrib.get("visible"))
        x = _fattr(el, "x")
        y = _fattr(el, "y")
        w = _fattr(el, "width")
        h = _fattr(el, "height")

        if etype in ("XCUIElementTypeButton", "XCUIElementTypeStaticText", "XCUIElementTypeCell"):
            btn_name = name or label or val
            if btn_name in PICKER_TAB_NAMES and w > 20 and h > 16 and y < win_h * 0.22:
                tab_bottoms.append(y + h)
                tab_sel = val == "1" or "Selected" in traits or _is_true(el.attrib.get("selected"))
                if btn_name in ("照片", "图片") and (photos_tab_center is None or etype == "XCUIElementTypeButton"):
                    photos_tab_center = ((x + w / 2.0) / win_w, (y + h / 2.0) / win_h)
                    photos_tab_selected = tab_sel
                elif btn_name == "视频" and (videos_tab_center is None or etype == "XCUIElementTypeButton"):
                    videos_tab_center = ((x + w / 2.0) / win_w, (y + h / 2.0) / win_h)
                    videos_tab_selected = tab_sel

        if etype in ("XCUIElementTypeButton", "XCUIElementTypeStaticText"):
            btn_name = name or label or val
            is_next_btn = btn_name == "下一步" or btn_name.startswith("下一步(") or btn_name.startswith("下一步 (")
            if is_next_btn and w > 40 and h > 20 and (next_btn_center is None or etype == "XCUIElementTypeButton"):
                next_btn_center = ((x + w / 2.0) / win_w, (y + h / 2.0) / win_h)
                next_btn_visible = vis
                if vis and y > win_h * 0.65:
                    tray_tops.append(y)
            elif etype == "XCUIElementTypeButton" and vis and y > win_h * 0.60 and (
                btn_name.startswith("已选中")
                or btn_name in {"一键成片", "删除"}
            ):
                tray_tops.append(y)

        if vis and h > 0:
            for candidate_txt in (name, label, val):
                m = _NEXT_COUNT_RE.search(candidate_txt)
                if m:
                    next_count = int(m.group(1))
                    break

    # Locate the primary grid CollectionView (prefer innermost CollectionView holding square photo cells, avoiding outer ViewPager2/bottom tray)
    grid_cv: ET.Element | None = None
    grid_score = (-1, -1.0)
    min_cell_dim = max(60.0, win_w * 0.16)
    max_cell_dim = win_w * 0.45
    for el in root.iter():
        if el.attrib.get("type") != "XCUIElementTypeCollectionView":
            continue
        w = _fattr(el, "width")
        h = _fattr(el, "height")
        y = _fattr(el, "y")
        if w >= win_w * 0.70 and h >= win_h * 0.28 and y < win_h * 0.45:
            direct_grid_cells = sum(
                1
                for ch in el
                if ch.attrib.get("type") == "XCUIElementTypeCell"
                and min_cell_dim <= _fattr(ch, "width") <= max_cell_dim
                and min_cell_dim <= _fattr(ch, "height") <= max_cell_dim
            )
            score = (direct_grid_cells, w * h)
            if score > grid_score:
                grid_score = score
                grid_cv = el
        elif _is_true(el.attrib.get("visible")) and min(40.0, win_h * 0.045) <= h <= max(140.0, win_h * 0.16) and y > win_h * 0.60:
            tray_tops.append(y)

    if grid_cv is None:
        return None

    grid_y = _fattr(grid_cv, "y")
    header_bottom = max(tab_bottoms) if tab_bottoms else grid_y
    if header_bottom <= 0:
        header_bottom = win_h * 0.145
    tray_top = min(tray_tops) if tray_tops else (win_h * 0.90)

    cells: list[PickerCell] = []
    for idx, el in enumerate(grid_cv.iter()):
        if el.attrib.get("type") != "XCUIElementTypeCell":
            continue
        cx = _fattr(el, "x")
        cy = _fattr(el, "y")
        cw = _fattr(el, "width")
        ch = _fattr(el, "height")
        if cw < min_cell_dim or ch < min_cell_dim or cw > win_w * 0.55:
            continue

        btn_el: ET.Element | None = None
        is_video = False
        duration_sec: int | None = None
        for child in el.iter():
            ctype = child.attrib.get("type", "")
            # Pick only small upper-right corner checkbox candidates (never a full-cell clickable thumbnail ImageView!)
            if child is not el and btn_el is None and ctype in ("XCUIElementTypeButton", "XCUIElementTypeSwitch", "XCUIElementTypeOther"):
                cbx = _fattr(child, "x")
                cby = _fattr(child, "y")
                cbw = _fattr(child, "width")
                cbh = _fattr(child, "height")
                is_corner_sized = (
                    cbw >= 14.0
                    and cbh >= 14.0
                    and cbw <= cw * 0.48
                    and cbh <= ch * 0.48
                    and cbx >= cx + cw * 0.42
                    and cby <= cy + ch * 0.48
                )
                if is_corner_sized and (
                    ctype in ("XCUIElementTypeButton", "XCUIElementTypeSwitch")
                    or _is_true(child.attrib.get("accessible"))
                ):
                    btn_el = child
            for attr_k in ("name", "label", "value"):
                txt = (child.attrib.get(attr_k) or "").strip()
                if not txt:
                    continue
                parsed_dur = _parse_duration_seconds(txt)
                if parsed_dur is not None:
                    is_video = True
                    if duration_sec is None:
                        duration_sec = parsed_dur
                elif "视频" in txt or "video" in txt.lower():
                    is_video = True

        if btn_el is not None:
            bx = _fattr(btn_el, "x")
            by = _fattr(btn_el, "y")
            bw = max(16.0, _fattr(btn_el, "width", 25.0))
            bh = max(16.0, _fattr(btn_el, "height", 25.0))
            btn_vis = _is_true(btn_el.attrib.get("visible"))
            bname = (btn_el.attrib.get("name") or "").strip()
            btraits = btn_el.attrib.get("traits") or ""
            bval = (btn_el.attrib.get("value") or "").strip()
            bsel = _is_true(btn_el.attrib.get("selected"))
            child_num = any(
                (c.attrib.get("value") or c.attrib.get("name") or "").strip().isdigit()
                for c in btn_el.iter()
            )
            is_selected = bsel or ("Selected" in btraits) or (bval == "1") or bname.isdigit() or child_num
        else:
            pad = max(25.0, cw * 0.24)
            bx = cx + cw - pad - max(5.0, cw * 0.04)
            by = cy + max(5.0, ch * 0.04)
            bw = pad
            bh = pad
            btn_vis = (by + bh / 2.0) >= (header_bottom + 4.0) and (by + bh / 2.0) <= (tray_top - 4.0)
            is_selected = False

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
                btn_x=bx,
                btn_y=by,
                btn_w=bw,
                btn_h=bh,
                btn_visible=btn_vis,
                is_selected=is_selected,
                is_video=is_video,
                duration_sec=duration_sec,
            )
        )

    if not cells:
        return None

    selected_cells = sum(1 for c in cells if c.is_selected)
    selected_count = next_count if next_count is not None else selected_cells

    return PickerLayout(
        win_w=win_w,
        win_h=win_h,
        header_bottom=header_bottom,
        tray_top=tray_top,
        photos_tab_center=photos_tab_center,
        photos_tab_selected=photos_tab_selected,
        next_btn_center=next_btn_center,
        next_btn_visible=next_btn_visible,
        selected_count=selected_count,
        cells=cells,
        videos_tab_center=videos_tab_center,
        videos_tab_selected=videos_tab_selected,
    )


def compute_thumb_vector(
    im: Image.Image, *, crop_square: bool = True, size: int = 32, mask_video_duration: bool = False
) -> list[float]:
    """Compute masked RGB vector invariant to 1px grid borders and top-right/top-left/video-duration overlays."""
    rgb = im.convert("RGB")
    if crop_square:
        cw, ch = rgb.size
        m = min(cw, ch)
        left = (cw - m) // 2
        top = (ch - m) // 2
        rgb = rgb.crop((left, top, left + m, top + m))

    cw, ch = rgb.size
    ix = max(1, int(cw * 0.03))
    iy = max(1, int(ch * 0.03))
    if cw > 2 * ix + 8 and ch > 2 * iy + 8:
        rgb = rgb.crop((ix, iy, cw - ix, ch - iy))

    small = rgb.resize((size, size), Image.Resampling.BILINEAR)
    px = small.load()
    vals: list[float] = []
    for y in range(size):
        fy = y / size
        for x in range(size):
            fx = x / size
            # Exclude top-right selection badge (○ / number) and top-left GIF badge
            if (fx >= 0.66 and fy <= 0.34) or (fx <= 0.28 and fy <= 0.25):
                continue
            # Also exclude bottom-right duration pill ('00:15') when matching video thumbnails
            if mask_video_duration and fx >= 0.54 and fy >= 0.72:
                continue
            r, g, b = px[x, y]
            vals.extend((float(r), float(g), float(b)))
    return vals


def score_thumb_vectors(v1: list[float], v2: list[float]) -> tuple[float, float]:
    """Return (pearson_correlation, channel_mae) between two equally sized thumbnail vectors."""
    n = len(v1)
    if n == 0 or n != len(v2):
        return 0.0, 255.0
    m1 = sum(v1) / n
    m2 = sum(v2) / n
    mae = sum(abs(a - b) for a, b in zip(v1, v2)) / n
    d1 = math.sqrt(sum((a - m1) ** 2 for a in v1))
    d2 = math.sqrt(sum((b - m2) ** 2 for b in v2))
    # Handle synthetic solid-color test images where variance is ~0
    if d1 < 3.0 * math.sqrt(n) and d2 < 3.0 * math.sqrt(n):
        return max(0.0, 1.0 - mae / 64.0), mae
    if d1 < 1e-6 or d2 < 1e-6:
        return 0.0, mae
    num = sum((a - m1) * (b - m2) for a, b in zip(v1, v2))
    return num / (d1 * d2), mae


def cell_viewport_status(cell: PickerCell, layout: PickerLayout) -> tuple[float, str]:
    """Return (visible_height_ratio, 'tappable'|'clipped_top'|'clipped_bottom')."""
    vis_top = max(cell.y, layout.header_bottom)
    vis_bot = min(cell.y + cell.h, layout.tray_top)
    vis_ratio = max(0.0, vis_bot - vis_top) / max(1.0, cell.h)
    if (
        vis_ratio >= 0.72
        and cell.btn_visible
        and (layout.header_bottom + 4.0) <= cell.btn_cy <= (layout.tray_top - 4.0)
    ):
        return vis_ratio, "tappable"
    if cell.btn_cy < (layout.header_bottom + 4.0) or cell.y < (layout.header_bottom - 10.0):
        return vis_ratio, "clipped_top"
    return vis_ratio, "clipped_bottom"


def _crop_cell_from_screenshot(
    cell: PickerCell, layout: PickerLayout, screen_img: Image.Image
) -> Image.Image | None:
    sw, sh = screen_img.size
    x1 = max(0, int(round(cell.x / layout.win_w * sw)))
    y1 = max(0, int(round(cell.y / layout.win_h * sh)))
    x2 = min(sw, int(round((cell.x + cell.w) / layout.win_w * sw)))
    y2 = min(sh, int(round((cell.y + cell.h) / layout.win_h * sh)))
    if x2 - x1 < 24 or y2 - y1 < 24:
        return None
    return screen_img.crop((x1, y1, x2, y2))


def _score_candidate_group(
    vec_or_group: list[float] | list[list[float]], cvec: list[float]
) -> tuple[float, float]:
    """Score a cell vector against either a single target vector or a list of candidate video-frame vectors."""
    if not vec_or_group:
        return 0.0, 255.0
    if isinstance(vec_or_group[0], list):
        best_corr, best_mae = -1.0, 255.0
        for sub in vec_or_group:  # type: ignore[union-attr]
            corr, mae = score_thumb_vectors(sub, cvec)
            if corr > best_corr or (abs(corr - best_corr) < 1e-6 and mae < best_mae):
                best_corr, best_mae = corr, mae
        return best_corr, best_mae
    return score_thumb_vectors(vec_or_group, cvec)  # type: ignore[arg-type]


def find_matching_cell(
    target_vecs: list[list[float]] | list[list[float] | list[list[float]]],
    target_idx: int,
    layout: PickerLayout,
    screen_img: Image.Image,
    *,
    min_corr: float | None = None,
    max_mae: float | None = None,
    media_kind: str = "image",
    expected_durations: list[float | None] | None = None,
    newest_first: bool = False,
) -> tuple[PickerCell | None, PickerCell | None, str | None, float]:
    """Find the best matching unselected photo/video cell for target_vecs[target_idx].

    Returns (best_tappable, best_clipped, clipped_direction, best_corr).
    """
    tappable: list[tuple[float, float, PickerCell]] = []
    clipped: list[tuple[float, float, str, PickerCell]] = []
    cur_vec = target_vecs[target_idx]
    other_vecs = [v for k, v in enumerate(target_vecs) if k > target_idx]
    want_video = media_kind == "video"
    eff_min_corr = (0.80 if want_video else 0.84) if min_corr is None else min_corr
    eff_max_mae = (38.0 if want_video else 34.0) if max_mae is None else max_mae
    exp_dur = (
        expected_durations[target_idx]
        if (expected_durations and target_idx < len(expected_durations))
        else None
    )

    for cell in layout.cells:
        if cell.is_selected:
            continue
        if not want_video and cell.is_video:
            continue
        if want_video and not cell.is_video and not layout.videos_tab_selected:
            continue
        if want_video and exp_dur is not None and cell.duration_sec is not None:
            if abs(cell.duration_sec - exp_dur) > 2.5:
                continue
        vis_ratio, status = cell_viewport_status(cell, layout)
        if vis_ratio < 0.72:
            continue
        crop = _crop_cell_from_screenshot(cell, layout, screen_img)
        if crop is None:
            continue
        # Only crop square cleanly if cell itself is close to full height; otherwise crop_square
        # on a heavily clipped cell would distort vertical alignment.
        cvec = compute_thumb_vector(crop, crop_square=False, mask_video_duration=want_video)
        corr, mae = _score_candidate_group(cur_vec, cvec)
        if corr < eff_min_corr or mae > eff_max_mae:
            continue

        # Anti-steal guard: do not match a cell that strongly belongs to a subsequent image
        if other_vecs:
            other_best = max(_score_candidate_group(ov, cvec)[0] for ov in other_vecs)
            if other_best >= 0.90 and other_best > corr + 0.04:
                continue

        if status == "tappable":
            tappable.append((corr, mae, cell))
        else:
            clipped.append((corr, mae, status, cell))

    if tappable:
        max_corr = max(c[0] for c in tappable)
        near_best = [c for c in tappable if c[0] >= max_corr - 0.025]
        # iOS sorts newest at bottom-right (reverse=True); Android sorts newest at top-left (newest_first=True)
        if newest_first:
            near_best.sort(key=lambda item: (round(item[2].y / 24.0), item[2].x, -item[0]))
        else:
            near_best.sort(key=lambda item: (round(item[2].y / 24.0), item[2].x, item[0]), reverse=True)
        chosen = near_best[0]
        return chosen[2], None, None, chosen[0]

    if clipped:
        max_corr = max(c[0] for c in clipped)
        near_best = [c for c in clipped if c[0] >= max_corr - 0.025]
        if newest_first:
            near_best.sort(key=lambda item: (round(item[3].y / 24.0), item[3].x, -item[0]))
        else:
            near_best.sort(key=lambda item: (round(item[3].y / 24.0), item[3].x, item[0]), reverse=True)
        chosen_c = near_best[0]
        return None, chosen_c[3], chosen_c[2], chosen_c[0]

    return None, None, None, 0.0


def _compact_ws(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def find_xml_action_button(
    xml_text: str,
    win_w: float,
    win_h: float,
    cues: tuple[str, ...],
    *,
    include_accessible_rows: bool = False,
) -> tuple[float, float] | None:
    """Fallback locator for Xiaohongshu buttons and list rows (e.g. '存草稿', '笔记内容声明', '含 AI 合成内容') in WDA/Android XML."""
    if not xml_text or not xml_text.strip():
        return None
    norm_xml = normalize_ui_xml(xml_text, fallback_w=win_w, fallback_h=win_h)
    try:
        root = ET.fromstring(norm_xml)
    except ET.ParseError:
        return None

    win_w = max(1.0, float(win_w))
    win_h = max(1.0, float(win_h))
    norm_cues = tuple(_compact_ws(c) for c in cues if _compact_ws(c))
    if not norm_cues:
        return None

    target_types = (
        ("XCUIElementTypeButton", "XCUIElementTypeSwitch", "XCUIElementTypeStaticText", "XCUIElementTypeOther")
        if include_accessible_rows
        else ("XCUIElementTypeButton", "XCUIElementTypeSwitch", "XCUIElementTypeStaticText")
    )
    type_rank = {
        "XCUIElementTypeButton": 0,
        "XCUIElementTypeSwitch": 0,
        "XCUIElementTypeStaticText": 1,
        "XCUIElementTypeOther": 2,
    }
    candidates: list[tuple[int, int, float, float, float]] = []

    max_row_h = max(110.0, win_h * 0.15)
    for el in root.iter():
        etype = el.attrib.get("type", "")
        if etype not in target_types:
            continue
        if not _is_true(el.attrib.get("visible")):
            continue
        w = _fattr(el, "width")
        h = _fattr(el, "height")
        if w <= 8 or h <= 8:
            continue
        if etype == "XCUIElementTypeOther":
            # Avoid giant container overlays; match only interactive row-sized accessible elements
            if not _is_true(el.attrib.get("accessible")) or h > max_row_h or w < 24:
                continue
        x = _fattr(el, "x")
        y = _fattr(el, "y")
        texts = [
            _compact_ws(el.attrib.get("name") or ""),
            _compact_ws(el.attrib.get("label") or ""),
            _compact_ws(el.attrib.get("value") or ""),
        ]
        for cue in norm_cues:
            if any(t == cue for t in texts):
                candidates.append((0, type_rank[etype], w * h, (x + w / 2.0) / win_w, (y + h / 2.0) / win_h))
                break
            if any(cue in t for t in texts):
                candidates.append((1, type_rank[etype], w * h, (x + w / 2.0) / win_w, (y + h / 2.0) / win_h))
                break

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    _, _, _, cx, cy = candidates[0]
    return (cx, cy)


def find_xml_row_switch_state(
    xml_text: str,
    win_w: float,
    win_h: float,
    cues: tuple[str, ...],
) -> tuple[bool, float, float] | None:
    """
    Find a Switch / CheckBox / RadioButton matching or aligned horizontally with a declaration row cue
    (e.g. '含 AI 合成内容', '原创声明') and return `(is_checked, cx_norm, cy_norm)`.
    """
    if not xml_text or not xml_text.strip():
        return None
    norm_xml = normalize_ui_xml(xml_text, fallback_w=win_w, fallback_h=win_h)
    try:
        root = ET.fromstring(norm_xml)
    except ET.ParseError:
        return None

    win_w = max(1.0, float(win_w))
    win_h = max(1.0, float(win_h))
    norm_cues = tuple(_compact_ws(c) for c in cues if _compact_ws(c))
    if not norm_cues:
        return None

    switches: list[tuple[bool, float, float, str]] = []
    cue_rows_y: list[float] = []
    for el in root.iter():
        if not _is_true(el.attrib.get("visible")):
            continue
        w = _fattr(el, "width")
        h = _fattr(el, "height")
        if w <= 8 or h <= 8:
            continue
        x = _fattr(el, "x")
        y = _fattr(el, "y")
        cx = (x + w / 2.0) / win_w
        cy = (y + h / 2.0) / win_h
        etype = el.attrib.get("type", "")
        texts = " ".join(
            _compact_ws(el.attrib.get(k) or "") for k in ("name", "label", "value")
        )
        if etype == "XCUIElementTypeSwitch":
            checked = _is_true(el.attrib.get("selected")) or el.attrib.get("value") == "1"
            switches.append((checked, cx, cy, texts))
        if any(cue in texts for cue in norm_cues):
            cue_rows_y.append(cy)

    # 1. Direct cue match on the Switch/CheckBox/RadioButton itself
    for checked, cx, cy, texts in switches:
        if any(cue in texts for cue in norm_cues):
            return (checked, cx, cy)

    # 2. Switch horizontally aligned on the same row as the text label
    for row_y in cue_rows_y:
        aligned = [s for s in switches if abs(s[2] - row_y) <= 0.045]
        if aligned:
            aligned.sort(key=lambda s: abs(s[2] - row_y))
            return (aligned[0][0], aligned[0][1], aligned[0][2])
    return None
