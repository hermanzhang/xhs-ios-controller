from __future__ import annotations

import base64
import io
import json
import re
from typing import Any

import httpx
from PIL import Image, ImageDraw

from backend.models.orm import AppSetting
from backend.services.ai_service import (
    _build_chat_payload,
    _is_local_endpoint,
    _post_chat_completions,
)

VALID_SOM_ACTIONS = frozenset({"tap", "back", "swipe_up", "swipe_left_bar", "launch_xhs", "abort"})


def render_som_image(
    shot_bytes: bytes,
    elements: list[dict[str, Any]],
    *,
    max_width: int = 720,
) -> bytes:
    """Overlay numbered Set-of-Mark (SoM) bounding boxes on a downscaled screenshot for VLM grounding."""
    if not shot_bytes:
        return b""
    try:
        im = Image.open(io.BytesIO(shot_bytes)).convert("RGB")
    except Exception:
        return shot_bytes

    w, h = im.size
    if w > max_width and w > 0:
        ratio = max_width / float(w)
        im = im.resize((max_width, max(1, int(round(h * ratio)))), Image.Resampling.LANCZOS)
        w, h = im.size

    draw = ImageDraw.Draw(im)
    for el in elements:
        box = el.get("box")
        if not box or len(box) != 4:
            continue
        nx, ny, nw, nh = box
        x1 = max(1, min(w - 2, int(round(nx * w))))
        y1 = max(1, min(h - 2, int(round(ny * h))))
        x2 = max(x1 + 4, min(w - 1, int(round((nx + nw) * w))))
        y2 = max(y1 + 4, min(h - 1, int(round((ny + nh) * h))))

        role = str(el.get("role") or "")
        color = (255, 59, 48) if role == "Button" else (0, 199, 190) if role == "Cell" else (255, 179, 0)
        draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

        tag = str(el.get("id", ""))
        tw = max(18, len(tag) * 9 + 8)
        th = 16
        bx2 = min(w - 1, x1 + tw)
        by2 = min(h - 1, y1 + th)
        draw.rectangle([x1, y1, bx2, by2], fill=color)
        draw.text((x1 + 4, y1 + 2), tag, fill=(255, 255, 255))

    out = io.BytesIO()
    im.save(out, format="JPEG", quality=78)
    return out.getvalue()


def render_audit_tap_marker(
    shot_bytes: bytes,
    cx: float,
    cy: float,
    *,
    label: str = "",
    source: str = "XML",
) -> bytes:
    """Draw a Midscene-style target reticle and decision source tag on an audit screenshot."""
    if not shot_bytes:
        return b""
    try:
        im = Image.open(io.BytesIO(shot_bytes)).convert("RGB")
    except Exception:
        return shot_bytes

    w, h = im.size
    px = max(8, min(w - 8, int(round(cx * w))))
    py = max(8, min(h - 8, int(round(cy * h))))
    draw = ImageDraw.Draw(im)

    r_outer = max(14, int(round(min(w, h) * 0.032)))
    r_inner = max(5, r_outer // 3)
    draw.ellipse([px - r_outer, py - r_outer, px + r_outer, py + r_outer], outline=(255, 45, 85), width=4)
    draw.ellipse([px - r_inner, py - r_inner, px + r_inner, py + r_inner], fill=(255, 45, 85))

    # ASCII-safe compact badge so PIL default bitmap font always renders crisply
    ascii_source = re.sub(r"[^A-Za-z0-9#_-]+", "", source or "XML")[:16] or "XML"
    badge = f"[{ascii_source}]"
    bx1 = max(4, min(w - 110, px + r_outer + 6))
    by1 = max(4, min(h - 24, py - 10))
    draw.rectangle([bx1, by1, bx1 + len(badge) * 7 + 12, by1 + 20], fill=(20, 20, 24), outline=(255, 45, 85), width=2)
    draw.text((bx1 + 6, by1 + 4), badge, fill=(255, 255, 255))

    out = io.BytesIO()
    im.save(out, format="JPEG", quality=82)
    return out.getvalue()


def _parse_json_object(raw_text: str) -> dict[str, Any] | None:
    clean = (raw_text or "").strip()
    if not clean:
        return None
    # Strip markdown fences if model wrapped JSON
    clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", clean, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        obj = json.loads(clean)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", clean)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


async def consult_som_vlm(
    *,
    setting: AppSetting | None,
    shot_bytes: bytes,
    elements: list[dict[str, Any]],
    goal: str,
    current_scene: str,
) -> dict[str, Any] | None:
    """
    Hybrid Set-of-Mark (SoM) visual self-healing call.
    Only invoked when XML+FSM encounters an unknown screen, blocking popup, or repeated drift.
    Strictly constrains tap targets to numbered XML/OCR elements (never hallucinates raw coordinates).
    """
    if not setting or not bool(getattr(setting, "ai_enabled", False)) or not bool(getattr(setting, "ai_use_vision", False)):
        return None
    base_url = (getattr(setting, "ai_base_url", "") or "").strip()
    model = (getattr(setting, "ai_model", "") or "").strip()
    api_key = (getattr(setting, "ai_api_key", "") or "").strip()
    effective_key = api_key or ("ollama" if _is_local_endpoint(base_url) else "")
    if not base_url or not model or not effective_key or not shot_bytes:
        return None

    som_bytes = render_som_image(shot_bytes, elements)
    if not som_bytes:
        return None

    el_lines = [
        f"#{e['id']} [{e['role']}] {e['label']} (x={e['cx']:.2f}, y={e['cy']:.2f})"
        for e in elements[:24]
    ]
    el_index = "\n".join(el_lines) if el_lines else "(无可点控件编号)"

    system_prompt = (
        "你是小红书手机自动化（iOS/Android）防跑偏视觉审计与脱困助手（Set-of-Mark 模式）。\n"
        "截图上已经为可点击控件标注了编号框 #1..#N。请你严格基于画面判断当前页面类型，并给出下一步最安全的脱困/纠偏动作。\n"
        "严禁瞎编坐标；选择 tap 时必须给出列表中真实存在的 element_id。\n"
        "若画面是手机桌面或非小红书 App，action 返回 launch_xhs。\n"
        "若画面有活动弹窗/升级弹窗/权限弹窗遮挡，找到关闭/跳过/我知道了按钮并 tap。\n"
        "若画面是通知页/私信页/笔记详情页且需要返回首页，action 返回 back 或点击左上角返回按钮。\n"
        "若完全无法恢复或触发异常页面，action 返回 abort。\n"
        "严格只返回 JSON 对象：\n"
        '{"page_type":"home_feed|search_results|note_detail|popup_overlay|comment_notifications|subpage|ios_home|ad_or_commerce|other",'
        '"on_target":false,"action":"tap|back|swipe_up|swipe_left_bar|launch_xhs|abort","element_id":null,"reason":"简短中文原因"}'
    )

    user_text = (
        f"当前目标：{goal}\n"
        f"规则解析场景：{current_scene}\n"
        f"当前屏幕可点编号列表：\n{el_index}\n"
        "请输出 JSON："
    )
    b64 = base64.b64encode(som_bytes).decode("ascii")
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ],
        },
    ]

    endpoint = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {effective_key}", "Content-Type": "application/json"}
    payload = _build_chat_payload(model, messages, max_output_tokens=260, temperature=0.1)

    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await _post_chat_completions(client, endpoint, headers, payload)
            if resp.status_code >= 400:
                return None
            data = resp.json()
            msg = data["choices"][0]["message"]
            raw = (msg.get("content") or msg.get("reasoning_content") or "").strip()
    except Exception:
        return None

    parsed = _parse_json_object(raw)
    if not parsed:
        return None

    action = str(parsed.get("action") or "").strip().lower()
    if action not in VALID_SOM_ACTIONS:
        return None

    result: dict[str, Any] = {
        "page_type": str(parsed.get("page_type") or "other").strip().lower(),
        "on_target": bool(parsed.get("on_target", False)),
        "action": action,
        "element_id": None,
        "cx": None,
        "cy": None,
        "target_label": "",
        "reason": str(parsed.get("reason") or "")[:120],
        "som_image": som_bytes,
    }

    if action == "tap":
        raw_id = parsed.get("element_id")
        try:
            el_id = int(raw_id)
        except (TypeError, ValueError):
            return None
        by_id = {int(e["id"]): e for e in elements}
        target = by_id.get(el_id)
        if not target:
            return None
        result["element_id"] = el_id
        result["cx"] = float(target["cx"])
        result["cy"] = float(target["cy"])
        result["target_label"] = str(target.get("label") or f"#{el_id}")

    return result
