from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_TAB_BAR_CUES = frozenset({"首页", "市集", "购物", "消息", "我", "发布", "Home", "Shorts", "Subscriptions", "You", "Create", "订阅内容", "创建"})
_LAYOUT_BUTTON_CLASSES = frozenset({"linearlayout", "framelayout", "relativelayout", "constraintlayout"})
_ALERT_ID_CUES = (
    "parentpanel",
    "dialog_root",
    "dialog_container",
    "modal_container",
    "design_bottom_sheet",
    "custompanel",
    "buttonpanel",
)


@dataclass
class UINode:
    """Platform-agnostic normalized UI element node (iOS WDA XML & Android UIAutomator XML)."""

    role: str
    text: str
    desc: str
    resource_id: str
    x: float
    y: float
    w: float
    h: float
    visible: bool = True
    enabled: bool = True
    selected: bool = False
    checked: bool = False
    clickable: bool = False
    children: list["UINode"] = field(default_factory=list)


def is_android_hierarchy_xml(raw_xml: str) -> bool:
    s = (raw_xml or "").lstrip()
    if not s or not s.startswith("<"):
        return False
    if "XCUIElementType" in s[:600]:
        return False
    return "<hierarchy" in s[:400] or ('bounds="[' in s[:2000] and "<node" in s[:800])


def _parse_bounds(raw: str) -> tuple[int, int, int, int] | None:
    m = _BOUNDS_RE.match((raw or "").strip())
    if not m:
        return None
    x1, y1, x2, y2 = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2 - x1, y2 - y1


def _android_res_tail(res_id: str) -> str:
    clean = (res_id or "").strip()
    if "/" in clean:
        return clean.rsplit("/", 1)[-1]
    return clean


def _has_nested_scroll_container(node: ET.Element) -> bool:
    for ch in node.iter("node"):
        if ch is node:
            continue
        low = (ch.attrib.get("class") or "").lower()
        if any(k in low for k in ("recyclerview", "viewpager", "listview", "gridview", "scrollview")):
            return True
    return False


def _first_child_label(node: ET.Element) -> str:
    for ch in node.iter("node"):
        if ch is node:
            continue
        t = (ch.attrib.get("text") or ch.attrib.get("content-desc") or "").strip()
        if t:
            return t
    return ""


def _map_android_class_to_xcui(
    cls: str,
    *,
    x: int,
    y: int,
    w: int,
    h: int,
    app_w: int,
    app_h: int,
    text: str,
    desc: str,
    res_tail: str,
    clickable: bool,
    parent_is_collection: bool,
    is_tabbar_container: bool,
    is_alert_container: bool,
    node: ET.Element,
) -> tuple[str, bool, bool]:
    """Return (xcui_tag, is_text_widget, is_image_widget)."""
    low_cls = (cls or "").lower()
    simple_cls = low_cls.rsplit(".", 1)[-1] if low_cls else ""
    low_id = res_tail.lower()
    cy = (y + h / 2.0) / max(1, app_h)

    if is_alert_container:
        return "XCUIElementTypeAlert", False, False
    if is_tabbar_container:
        return "XCUIElementTypeTabBar", False, False

    if "viewpager" not in low_cls and any(
        k in simple_cls for k in ("recyclerview", "gridview", "listview", "abslistview")
    ):
        return "XCUIElementTypeCollectionView", False, False
    if parent_is_collection and w >= max(48, int(app_w * 0.14)) and h >= max(48, int(app_h * 0.04)):
        return "XCUIElementTypeCell", False, False
    if "edittext" in simple_cls or "autocompletetextview" in simple_cls:
        if cy <= 0.22 and (any(k in low_id for k in ("search", "query", "keyword")) or "搜" in text or "搜" in desc):
            return "XCUIElementTypeSearchField", True, False
        if "正文" in (text + desc + low_id) or h >= max(64, int(app_h * 0.06)):
            return "XCUIElementTypeTextView", True, False
        return "XCUIElementTypeTextField", True, False
    if any(k in simple_cls for k in ("switch", "checkbox", "togglebutton", "radiobutton")):
        return "XCUIElementTypeSwitch", False, False
    if simple_cls.endswith("button"):
        return "XCUIElementTypeButton", True, "image" in simple_cls
    if "textview" in simple_cls:
        return ("XCUIElementTypeButton" if clickable else "XCUIElementTypeStaticText"), True, False
    if "imageview" in simple_cls:
        return ("XCUIElementTypeButton" if clickable else "XCUIElementTypeImage"), False, True
    if simple_cls == "view" and clickable and w <= int(app_w * 0.80) and h <= int(app_h * 0.14):
        return "XCUIElementTypeButton", False, False
    if (
        simple_cls in _LAYOUT_BUTTON_CLASSES
        and clickable
        and w <= int(app_w * 0.90)
        and h <= int(app_h * 0.14)
        and not _has_nested_scroll_container(node)
    ):
        return "XCUIElementTypeButton", False, False
    return "XCUIElementTypeOther", False, False


def _infer_android_screen_size(
    src_root: ET.Element,
    fallback_w: float,
    fallback_h: float,
) -> tuple[int, int]:
    """
    Determine authoritative Android viewport dimensions without letting off-screen ViewPager2
    children inflate width or dialogs/IME shrink height.
    """
    # 1. Explicit authoritative screen_w / screen_h embedded by AndroidDriver.source_xml()
    try:
        attr_w = int(float(src_root.attrib.get("screen_w", "0") or 0))
        attr_h = int(float(src_root.attrib.get("screen_h", "0") or 0))
        if attr_w > 0 and attr_h > 0:
            return attr_w, attr_h
    except ValueError:
        pass

    # 2. Caller-provided window_size() fallback (e.g. parse_picker_xml / find_xml_action_button)
    if fallback_w > 0 and fallback_h > 0:
        return int(round(fallback_w)), int(round(fallback_h))

    # 3. Infer from top-level root nodes near (0, 0) (avoiding off-screen ViewPager2 children at x >= app_w)
    root_w = 0
    root_h = 0
    for ch in src_root:
        if ch.tag != "node":
            continue
        b = _parse_bounds(ch.attrib.get("bounds", ""))
        if b and b[0] <= 12 and b[1] <= 12:
            root_w = max(root_w, b[0] + b[2])
            root_h = max(root_h, b[1] + b[3])
    if root_w >= 320 and root_h >= 480:
        return root_w, root_h

    # 4. Last resort: bounded scan of visible nodes starting inside positive quadrant
    max_r = 0
    max_b = 0
    for el in src_root.iter("node"):
        if el.attrib.get("visible-to-user", "true").lower() == "false":
            continue
        b = _parse_bounds(el.attrib.get("bounds", ""))
        if b and b[0] >= 0 and b[1] >= 0:
            max_r = max(max_r, b[0] + b[2])
            max_b = max(max_b, b[1] + b[3])
    return (max_r if max_r >= 320 else 1080), (max_b if max_b >= 480 else 2400)


def android_hierarchy_to_wda_xml(
    raw_xml: str,
    *,
    fallback_w: float = 0.0,
    fallback_h: float = 0.0,
) -> str:
    """
    Translate Android UIAutomator hierarchy XML into the unified normalized XML format consumed by
    ocr_perception.py and photo_picker.py so all feed, comment, picker, and SoM parsers work cross-platform.
    """
    if not is_android_hierarchy_xml(raw_xml):
        return raw_xml
    try:
        src_root = ET.fromstring(raw_xml)
    except ET.ParseError:
        return raw_xml

    app_w, app_h = _infer_android_screen_size(src_root, fallback_w, fallback_h)

    pkg_counts: dict[str, int] = {}
    all_pkg_counts: dict[str, int] = {}
    for el in src_root.iter("node"):
        pkg = (el.attrib.get("package") or "").strip()
        if not pkg:
            continue
        all_pkg_counts[pkg] = all_pkg_counts.get(pkg, 0) + 1
        if pkg != "com.android.systemui":
            pkg_counts[pkg] = pkg_counts.get(pkg, 0) + 1

    primary_pkg = (
        max(pkg_counts.items(), key=lambda kv: kv[1])[0]
        if pkg_counts
        else (max(all_pkg_counts.items(), key=lambda kv: kv[1])[0] if all_pkg_counts else "")
    )
    if primary_pkg == "com.xingin.xhs":
        app_name = "小红书"
    elif primary_pkg == "com.google.android.youtube":
        app_name = "YouTube"
    else:
        app_name = primary_pkg or "AndroidApp"

    out_app = ET.Element(
        "XCUIElementTypeApplication",
        {
            "type": "XCUIElementTypeApplication",
            "name": app_name,
            "bundleId": primary_pkg,
            "x": "0",
            "y": "0",
            "width": str(app_w),
            "height": str(app_h),
            "visible": "true",
            "enabled": "true",
        },
    )

    def _convert(
        node: ET.Element,
        parent_out: ET.Element,
        *,
        parent_is_collection: bool = False,
        parent_visible: bool = True,
    ) -> None:
        b = _parse_bounds(node.attrib.get("bounds", ""))
        if not b:
            for ch in node:
                if ch.tag == "node":
                    _convert(
                        ch,
                        parent_out,
                        parent_is_collection=parent_is_collection,
                        parent_visible=parent_visible,
                    )
            return
        x, y, w, h = b
        cls = (node.attrib.get("class") or "").strip()
        text = (node.attrib.get("text") or "").strip()
        desc = (node.attrib.get("content-desc") or "").strip()
        hint = (node.attrib.get("hint") or "").strip()
        res_id = (node.attrib.get("resource-id") or "").strip()
        res_tail = _android_res_tail(res_id)
        enabled = node.attrib.get("enabled", "true").lower() == "true"
        selected = node.attrib.get("selected", "false").lower() == "true"
        checked = node.attrib.get("checked", "false").lower() == "true"
        clickable = node.attrib.get("clickable", "false").lower() == "true"

        vis_attr = node.attrib.get("visible-to-user", "true").lower() != "false"
        in_viewport = (x + w > 0) and (y + h > 0) and (x < app_w) and (y < app_h)
        is_visible = parent_visible and vis_attr and in_viewport

        # Detect bottom tab bar container (supports 3-button nav bars starting around y=0.80)
        is_tabbar = False
        if is_visible and y >= int(app_h * 0.80) and w >= int(app_w * 0.70):
            desc_texts = {
                (c.attrib.get("text") or c.attrib.get("content-desc") or "").strip()
                for c in node.iter("node")
            }
            if len(desc_texts & _TAB_BAR_CUES) >= 2:
                is_tabbar = True

        # Detect Android AlertDialog / BottomSheet container (excluding leaf alertTitle)
        low_id = res_tail.lower()
        is_alert = any(k in low_id for k in _ALERT_ID_CUES)

        tag, is_text_widget, is_image_widget = _map_android_class_to_xcui(
            cls,
            x=x,
            y=y,
            w=w,
            h=h,
            app_w=app_w,
            app_h=app_h,
            text=text,
            desc=desc,
            res_tail=res_tail,
            clickable=clickable,
            parent_is_collection=parent_is_collection,
            is_tabbar_container=is_tabbar,
            is_alert_container=is_alert,
            node=node,
        )

        # Lift child label onto clickable layout-wrapper buttons when container has no own text/desc
        lifted_text = ""
        if tag == "XCUIElementTypeButton" and not text and not desc and not is_image_widget:
            lifted_text = _first_child_label(node)

        # NEVER fall back `name` to obfuscated `res_tail` (keeps ProGuard/avatar IDs strictly in accessibilityIdentifier)
        is_on = selected or checked
        name_val = text or desc or lifted_text
        label_val = desc or text or lifted_text
        val_attr = ("1" if is_on else "0") if tag == "XCUIElementTypeSwitch" else (text or lifted_text)

        attrs = {
            "type": tag,
            "name": name_val,
            "label": label_val,
            "value": val_attr,
            "accessibilityIdentifier": res_tail,
            "x": str(x),
            "y": str(y),
            "width": str(w),
            "height": str(h),
            "visible": "true" if is_visible else "false",
            "accessible": "true" if (clickable or bool(name_val) or bool(label_val)) else "false",
            "enabled": "true" if enabled else "false",
            "selected": "true" if is_on else "false",
            "traits": "Selected" if is_on else "",
            "index": node.attrib.get("index", "0"),
        }
        if hint:
            attrs["placeholderValue"] = hint
        if is_text_widget:
            attrs["isText"] = "true"
        if is_image_widget:
            attrs["isImage"] = "true"

        el_out = ET.SubElement(parent_out, tag, attrs)
        next_parent_is_col = tag == "XCUIElementTypeCollectionView"
        for ch in node:
            if ch.tag == "node":
                _convert(
                    ch,
                    el_out,
                    parent_is_collection=next_parent_is_col,
                    parent_visible=is_visible,
                )

    for child in src_root:
        if child.tag == "node":
            _convert(child, out_app, parent_is_collection=False, parent_visible=True)

    return ET.tostring(out_app, encoding="unicode")


def normalize_ui_xml(
    raw_xml: str,
    *,
    fallback_w: float = 0.0,
    fallback_h: float = 0.0,
) -> str:
    """Pass through iOS WDA XML untouched; normalize Android UIAutomator hierarchy XML seamlessly."""
    if not raw_xml:
        return ""
    if is_android_hierarchy_xml(raw_xml):
        return android_hierarchy_to_wda_xml(raw_xml, fallback_w=fallback_w, fallback_h=fallback_h)
    return raw_xml


def parse_unified_ui_nodes(
    raw_xml: str,
    *,
    fallback_w: float = 0.0,
    fallback_h: float = 0.0,
) -> list[UINode]:
    """Parse either iOS WDA XML or Android UIAutomator XML into flat normalized UINode list (0..1 coords)."""
    norm = normalize_ui_xml(raw_xml, fallback_w=fallback_w, fallback_h=fallback_h)
    if not norm:
        return []
    try:
        root = ET.fromstring(norm)
    except ET.ParseError:
        return []
    app = root if root.tag == "XCUIElementTypeApplication" else root.find(".//XCUIElementTypeApplication")
    app_w = max(1.0, float(app.attrib.get("width", 414)) if app is not None else 414.0)
    app_h = max(1.0, float(app.attrib.get("height", 896)) if app is not None else 896.0)
    nodes: list[UINode] = []
    for el in root.iter():
        if el.tag == "XCUIElementTypeApplication":
            continue
        try:
            x = float(el.attrib.get("x", 0)) / app_w
            y = float(el.attrib.get("y", 0)) / app_h
            w = float(el.attrib.get("width", 0)) / app_w
            h = float(el.attrib.get("height", 0)) / app_h
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        nodes.append(
            UINode(
                role=el.tag.replace("XCUIElementType", ""),
                text=(el.attrib.get("value") or "").strip(),
                desc=(el.attrib.get("label") or el.attrib.get("name") or "").strip(),
                resource_id=(el.attrib.get("accessibilityIdentifier") or "").strip(),
                x=x,
                y=y,
                w=w,
                h=h,
                visible=el.attrib.get("visible", "true") == "true",
                enabled=el.attrib.get("enabled", "true") == "true",
                selected=el.attrib.get("selected", "false") == "true" or "Selected" in (el.attrib.get("traits") or ""),
                checked=(el.tag == "XCUIElementTypeSwitch" and el.attrib.get("value") == "1"),
                clickable=el.tag in ("XCUIElementTypeButton", "XCUIElementTypeCell", "XCUIElementTypeSwitch"),
            )
        )
    return nodes
