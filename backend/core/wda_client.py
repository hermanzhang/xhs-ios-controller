from __future__ import annotations

import asyncio
import base64
import math
import random
from typing import Any

import httpx

from backend.config import XHS_BUNDLE_ID


class WDAClient:
    """Async HTTP client for WebDriverAgent running on an iOS device over USB port forwarding."""

    def __init__(self, wda_port: int, mjpeg_port: int, timeout: float = 10.0) -> None:
        self.wda_port = wda_port
        self.mjpeg_port = mjpeg_port
        self.base_url = f"http://127.0.0.1:{wda_port}"
        self.mjpeg_url = f"http://127.0.0.1:{mjpeg_port}"
        self.timeout = timeout
        self._session_id: str | None = None
        self._screen_size: tuple[int, int] | None = None
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=timeout)

    async def close(self) -> None:
        await self._client.aclose()

    async def status(self) -> dict[str, Any]:
        resp = await self._client.get("/status")
        resp.raise_for_status()
        return resp.json()

    async def is_healthy(self) -> bool:
        try:
            data = await self.status()
            return bool(data.get("value", {}).get("ready", True))
        except Exception:
            return False

    async def ensure_session(self, bundle_id: str | None = None) -> str:
        if self._session_id:
            try:
                resp = await self._client.get(f"/session/{self._session_id}/window/size")
                if resp.status_code == 200:
                    return self._session_id
            except Exception:
                self._session_id = None

        caps: dict[str, Any] = {"capabilities": {"alwaysMatch": {}}}
        if bundle_id:
            caps["capabilities"]["alwaysMatch"]["bundleId"] = bundle_id
        resp = await self._client.post("/session", json=caps)
        resp.raise_for_status()
        payload = resp.json()
        session_id = payload.get("sessionId") or payload.get("value", {}).get("sessionId")
        if not session_id:
            raise RuntimeError(f"WDA returned no sessionId: {payload}")
        self._session_id = session_id
        return session_id

    async def window_size(self) -> tuple[int, int]:
        if self._screen_size:
            return self._screen_size
        sid = await self.ensure_session()
        resp = await self._client.get(f"/session/{sid}/window/size")
        resp.raise_for_status()
        val = resp.json().get("value", {})
        w = int(val.get("width", 390))
        h = int(val.get("height", 844))
        self._screen_size = (w, h)
        return self._screen_size

    async def _to_points(self, nx: float, ny: float, jitter: bool = True) -> tuple[int, int]:
        w, h = await self.window_size()
        px = nx * w
        py = ny * h
        if jitter:
            # Truncated Gaussian thumb drift mimics real human finger accuracy
            px += max(-5.0, min(5.0, random.gauss(0.0, 1.7)))
            py += max(-5.0, min(5.0, random.gauss(0.0, 1.7)))
        return max(1, min(w - 1, round(px))), max(1, min(h - 1, round(py)))

    async def screenshot_bytes(self) -> bytes:
        resp = await self._client.get("/screenshot")
        resp.raise_for_status()
        b64 = resp.json().get("value", "")
        return base64.b64decode(b64)

    async def source_xml(self) -> str:
        resp = await self._client.get("/source")
        resp.raise_for_status()
        return str(resp.json().get("value", ""))

    async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
        sid = await self.ensure_session()
        x, y = await self._to_points(nx, ny, jitter=jitter)
        actions = {
            "actions": [
                {
                    "type": "pointer",
                    "id": "finger1",
                    "parameters": {"pointerType": "touch"},
                    "actions": [
                        {"type": "pointerMove", "duration": 0, "x": x, "y": y},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pause", "duration": random.randint(48, 128)},
                        {"type": "pointerUp", "button": 0},
                    ],
                }
            ]
        }
        resp = await self._client.post(f"/session/{sid}/actions", json=actions)
        if resp.status_code >= 400:
            await self._client.post(f"/session/{sid}/wda/tap/0", json={"x": x, "y": y})

    async def swipe_norm(
        self,
        fx: float,
        fy: float,
        tx: float,
        ty: float,
        duration_ms: int = 380,
        bezier: bool = True,
    ) -> None:
        sid = await self.ensure_session()
        x1, y1 = await self._to_points(fx, fy, jitter=True)
        x2, y2 = await self._to_points(tx, ty, jitter=True)

        if not bezier:
            await self._client.post(
                f"/session/{sid}/wda/dragfromtoforduration",
                json={"fromX": x1, "fromY": y1, "toX": x2, "toY": y2, "duration": duration_ms / 1000.0},
            )
            return

        # Quadratic Bezier curve with slight perpendicular offset for human-like swipe physics
        dx, dy = x2 - x1, y2 - y1
        dist = max(1.0, math.hypot(dx, dy))
        perp_x, perp_y = -dy / dist, dx / dist
        arch = random.uniform(-0.08, 0.08) * dist
        cx = (x1 + x2) / 2.0 + perp_x * arch
        cy = (y1 + y2) / 2.0 + perp_y * arch

        steps = random.randint(6, 13)
        step_dur = max(16, round(duration_ms * random.uniform(0.88, 1.15)) // steps)
        pointer_actions: list[dict[str, Any]] = [
            {"type": "pointerMove", "duration": 0, "x": x1, "y": y1},
            {"type": "pointerDown", "button": 0},
        ]
        for i in range(1, steps + 1):
            t = i / steps
            # Ease-out cubic timing curve with mild midpoint variation
            eased = 1 - (1 - t) ** random.uniform(2.6, 3.3)
            bx = round((1 - eased) ** 2 * x1 + 2 * (1 - eased) * eased * cx + eased ** 2 * x2)
            by = round((1 - eased) ** 2 * y1 + 2 * (1 - eased) * eased * cy + eased ** 2 * y2)
            jit_dur = max(14, step_dur + random.randint(-6, 9))
            pointer_actions.append({"type": "pointerMove", "duration": jit_dur, "x": bx, "y": by})
        if random.random() < 0.18:
            pointer_actions.append({"type": "pause", "duration": random.randint(25, 65)})
        pointer_actions.append({"type": "pointerUp", "button": 0})

        resp = await self._client.post(
            f"/session/{sid}/actions",
            json={"actions": [{"type": "pointer", "id": "finger1", "parameters": {"pointerType": "touch"}, "actions": pointer_actions}]},
        )
        if resp.status_code >= 400:
            await self._client.post(
                f"/session/{sid}/wda/dragfromtoforduration",
                json={"fromX": x1, "fromY": y1, "toX": x2, "toY": y2, "duration": duration_ms / 1000.0},
            )

    async def set_pasteboard(self, text: str) -> None:
        sid = await self.ensure_session()
        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        await self._client.post(
            f"/session/{sid}/wda/setPasteboard",
            json={"contentType": "plaintext", "content": encoded},
        )

    async def input_text(
        self,
        text: str,
        submit: bool = False,
        *,
        humanize: bool = True,
        allow_pasteboard: bool = False,
    ) -> None:
        sid = await self.ensure_session()
        if allow_pasteboard:
            try:
                await self.set_pasteboard(text)
            except Exception:
                pass

        clean = text or ""
        if not humanize or len(clean) <= 2:
            payload_text = f"{clean}\n" if submit else clean
            resp = await self._client.post(f"/session/{sid}/wda/keys", json={"value": list(payload_text)})
            resp.raise_for_status()
            return

        # Type in human-sized bursts with micro-pauses instead of instantaneous 0ms dump
        idx = 0
        short_mode = len(clean) <= 24
        while idx < len(clean):
            step = random.randint(1, 3) if short_mode else random.randint(3, 8)
            chunk = clean[idx : idx + step]
            idx += step
            resp = await self._client.post(f"/session/{sid}/wda/keys", json={"value": list(chunk)})
            resp.raise_for_status()
            if idx < len(clean):
                await asyncio.sleep(random.uniform(0.06, 0.22) if short_mode else random.uniform(0.10, 0.36))

        if submit:
            await asyncio.sleep(random.uniform(0.14, 0.34))
            resp = await self._client.post(f"/session/{sid}/wda/keys", json={"value": ["\n"]})
            resp.raise_for_status()

    async def launch_app(self, bundle_id: str = XHS_BUNDLE_ID) -> None:
        sid = await self.ensure_session()
        await self._client.post(f"/session/{sid}/wda/apps/launch", json={"bundleId": bundle_id})

    async def terminate_app(self, bundle_id: str = XHS_BUNDLE_ID) -> None:
        try:
            sid = await self.ensure_session()
            await self._client.post(f"/session/{sid}/wda/apps/terminate", json={"bundleId": bundle_id})
        except Exception:
            await self.press_home()

    async def press_home(self) -> None:
        await self._client.post("/wda/homescreen")

    async def save_media_to_photos(self, media_bytes: bytes) -> None:
        encoded = base64.b64encode(media_bytes).decode("ascii")
        resp = await self._client.post("/wda/saveMedia", json={"content": encoded}, timeout=30.0)
        if resp.status_code == 404:
            raise RuntimeError("当前手机上的 WDA 不支持 /wda/saveMedia，请使用项目内新版 WDA 重新编译安装一次")
        resp.raise_for_status()
