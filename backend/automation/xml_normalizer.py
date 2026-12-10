from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_TAB_BAR_CUES = frozenset({"首页", "市集", "消息", "我", "发布"})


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
) -> str:
    low_cls = (cls or "").lower()
    low_id = res_tail.lower()
    cy = (y + h / 2.0) / max(1, app_h)

    if is_alert_container:
        return "XCUIElementTypeAlert"
    if is_tabbar_container:
        return "XCUIElementTypeTabBar"

    if any(k in low_cls for k in ("recyclerview", "gridview", "listview", "abslistview")):
        return "XCUIElementTypeCollectionView"
    if parent_is_collection and w >= 60 and h >= 60:
        return "XCUIElementTypeCell"
    if "edittext" in low_cls or "autocompletetextview" in low_cls:
        if cy <= 0.22 and (any(k in low_id for k in ("search", "query", "keyword")) or "搜" in text or "搜" in desc):
            return "XCUIElementTypeSearchField"
        if h >= max(75, int(app_h * 0.085)):
            return "XCUIElementTypeTextView"
        return "XCUIElementTypeTextField"
    if any(k in low_cls for k in ("switch", "checkbox", "togglebutton", "radiobutton")):
        return "XCUIElementTypeSwitch"
    if "button" in low_cls or (clickable and any(k in low_cls for k in ("textview", "imageview", "view"))):
        return "XCUIElementTypeButton"
    if "textview" in low_cls:
        return "XCUIElementTypeStaticText"
    if "imageview" in low_cls:
        return "XCUIElementTypeImage"
    return "XCUIElementTypeOther"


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

    max_r = int(fallback_w) if fallback_w > 0 else 0
    max_b = int(fallback_h) if fallback_h > 0 else 0
    pkg_counts: dict[str, int] = {}
    for el in src_root.iter("node"):
        b = _parse_bounds(el.attrib.get("bounds", ""))
        if b:
            max_r = max(max_r, b[0] + b[2])
            max_b = max(max_b, b[1] + b[3])
        pkg = (el.attrib.get("package") or "").strip()
        if pkg and pkg != "com.android.systemui":
            pkg_counts[pkg] = pkg_counts.get(pkg, 0) + 1

    app_w = max(max_r, 1080)
    app_h = max(max_b, 1920)
    primary_pkg = max(pkg_counts.items(), key=lambda kv: kv[1])[0] if pkg_counts else ""
    app_name = "小红书" if primary_pkg == "com.xingin.xhs" else (primary_pkg or "AndroidApp")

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

    def _convert(node: ET.Element, parent_out: ET.Element, *, parent_is_collection: bool = False) -> None:
        b = _parse_bounds(node.attrib.get("bounds", ""))
        if not b:
            for ch in node:
                if ch.tag == "node":
                    _convert(ch, parent_out, parent_is_collection=parent_is_collection)
            return
        x, y, w, h = b
        cls = (node.attrib.get("class") or "").strip()
        text = (node.attrib.get("text") or "").strip()
        desc = (node.attrib.get("content-desc") or "").strip()
        res_id = (node.attrib.get("resource-id") or "").strip()
        res_tail = _android_res_tail(res_id)
        enabled = node.attrib.get("enabled", "true").lower() == "true"
        selected = node.attrib.get("selected", "false").lower() == "true"
        checked = node.attrib.get("checked", "false").lower() == "true"
        clickable = node.attrib.get("clickable", "false").lower() == "true"

        # Detect bottom tab bar container (holds 首页 / 消息 / 我 near bottom edge)
        is_tabbar = False
        if y >= int(app_h * 0.84) and w >= int(app_w * 0.70):
            desc_texts = {
                (c.attrib.get("text") or c.attrib.get("content-desc") or "").strip()
                for c in node.iter("node")
            }
            if len(desc_texts & _TAB_BAR_CUES) >= 2:
                is_tabbar = True

        # Detect Android AlertDialog / Dialog container
        low_id = res_tail.lower()
        is_alert = any(k in low_id for k in ("alerttitle", "parentpanel", "dialog_root", "modal_container"))

        tag = _map_android_class_to_xcui(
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
        )

        # Pick canonical name / label / value attributes expected by downstream parsers
        is_on = selected or checked
        name_val = text or desc or res_tail
        label_val = desc or text
        val_attr = "1" if (tag in ("XCUIElementTypeSwitch", "XCUIElementTypeButton") and is_on) else text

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
            "visible": "true",
            "accessible": "true" if (clickable or bool(text) or bool(desc)) else "false",
            "enabled": "true" if enabled else "false",
            "selected": "true" if is_on else "false",
            "traits": "Selected" if is_on else "",
            "index": node.attrib.get("index", "0"),
        }
        el_out = ET.SubElement(parent_out, tag, attrs)
        next_parent_is_col = tag == "XCUIElementTypeCollectionView"
        for ch in node:
            if ch.tag == "node":
                _convert(ch, el_out, parent_is_collection=next_parent_is_col)

    for child in src_root:
        if child.tag == "node":
            _convert(child, out_app, parent_is_collection=False)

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


def parse_unified_ui_nodes(raw_xml: str) -> list[UINode]:
    """Parse either iOS WDA XML or Android UIAutomator XML into flat normalized UINode list (0..1 coords)."""
    norm = normalize_ui_xml(raw_xml)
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
                checked=el.attrib.get("value") == "1",
                clickable=el.tag in ("XCUIElementTypeButton", "XCUIElementTypeCell", "XCUIElementTypeSwitch"),
            )
        )
    return nodes
