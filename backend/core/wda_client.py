from __future__ import annotations

import asyncio
import base64
import math
import random
from pathlib import Path
from typing import Any

import httpx

from backend.config import XHS_BUNDLE_ID


def format_exc_reason(exc: BaseException) -> str:
    msg = str(exc).strip()
    name = type(exc).__name__
    if msg:
        return f"{name}: {msg}"
    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError)):
        return f"{name}: WDA 响应超时（请检查手机是否亮屏解锁且 WDA 服务正常）"
    return f"{name}: WDA 连接异常或手机端未响应"


def _chunk_input_text(clean: str, *, humanize: bool) -> list[str]:
    if not clean:
        return []
    if not humanize or len(clean) <= 12:
        return [clean]
    if len(clean) <= 36:
        chunks: list[str] = []
        idx = 0
        while idx < len(clean):
            step = random.randint(6, 12)
            chunks.append(clean[idx : idx + step])
            idx += step
        return chunks

    # For long post bodies, send paragraph/sentence chunks (24~44 chars) to avoid 50+ WDA RPC stalls
    chunks = []
    for line in clean.splitlines(keepends=True):
        if len(line) <= 44:
            chunks.append(line)
            continue
        idx = 0
        while idx < len(line):
            step = random.randint(24, 44)
            chunks.append(line[idx : idx + step])
            idx += step
    return [c for c in chunks if c]


class WDAClient:
    """Async HTTP client for WebDriverAgent running on an iOS device over USB port forwarding."""

    def __init__(
        self,
        wda_port: int,
        mjpeg_port: int,
        timeout: float = 12.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.wda_port = wda_port
        self.mjpeg_port = mjpeg_port
        self.base_url = f"http://127.0.0.1:{wda_port}"
        self.mjpeg_url = f"http://127.0.0.1:{mjpeg_port}"
        self.timeout = timeout
        self._transport = transport
        self._session_id: str | None = None
        self._screen_size: tuple[int, int] | None = None
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=timeout, transport=transport)

    async def _reset_client(self) -> None:
        try:
            await self._client.aclose()
        except Exception:
            pass
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=self.timeout, transport=self._transport)

    async def close(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        retries: int = 1,
        retry_on_timeout: bool = False,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                req_kw = dict(kwargs)
                if timeout is not None:
                    req_kw["timeout"] = timeout
                return await self._client.request(method, path, **req_kw)
            except (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadError) as exc:
                last_exc = exc
                if attempt < retries:
                    await self._reset_client()
                    await asyncio.sleep(0.25)
                    continue
                raise
            except httpx.TimeoutException as exc:
                last_exc = exc
                if retry_on_timeout and attempt < retries:
                    await self._reset_client()
                    await asyncio.sleep(0.35)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    async def _session_request(
        self,
        method: str,
        subpath: str,
        *,
        retries: int = 1,
        retry_on_timeout: bool = False,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        for attempt in range(retries + 1):
            sid = await self.ensure_session()
            resp = await self._request(
                method,
                f"/session/{sid}{subpath}",
                retries=retries,
                retry_on_timeout=retry_on_timeout,
                timeout=timeout,
                **kwargs,
            )
            if resp.status_code == 404 and attempt < retries and "invalid session" in (resp.text or "").lower():
                self._session_id = None
                continue
            return resp
        return resp

    async def status(self) -> dict[str, Any]:
        resp = await self._request("GET", "/status", retry_on_timeout=True)
        resp.raise_for_status()
        return resp.json()

    async def active_app_bundle_id(self) -> str:
        try:
            resp = await self._request("GET", "/wda/activeAppInfo", retries=1, retry_on_timeout=True, timeout=6.0)
            if resp.status_code == 200:
                return str(resp.json().get("value", {}).get("bundleId", "") or "")
        except Exception:
            pass
        return ""

    async def is_healthy(self) -> bool:
        try:
            data = await self.status()
            return bool(data.get("value", {}).get("ready", True))
        except Exception:
            return False

    async def ensure_session(self, bundle_id: str | None = None) -> str:
        if self._session_id:
            try:
                resp = await self._request("GET", f"/session/{self._session_id}/window/size", retries=1, retry_on_timeout=True, timeout=6.0)
                if resp.status_code == 200:
                    return self._session_id
            except Exception:
                self._session_id = None
            self._session_id = None

        caps: dict[str, Any] = {"capabilities": {"alwaysMatch": {}}}
        if bundle_id:
            caps["capabilities"]["alwaysMatch"]["bundleId"] = bundle_id
        resp = await self._request("POST", "/session", retries=1, retry_on_timeout=True, json=caps)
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
        resp = await self._session_request("GET", "/window/size", retry_on_timeout=True)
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
        resp = await self._request("GET", "/screenshot", retries=1, retry_on_timeout=True, timeout=14.0)
        resp.raise_for_status()
        b64 = resp.json().get("value", "")
        return base64.b64decode(b64)

    async def source_xml(self) -> str:
        resp = await self._request("GET", "/source", retries=1, retry_on_timeout=True, timeout=14.0)
        resp.raise_for_status()
        return str(resp.json().get("value", ""))

    async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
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
        resp = await self._session_request("POST", "/actions", json=actions, timeout=14.0)
        if resp.status_code >= 400:
            await self._session_request("POST", "/wda/tap/0", json={"x": x, "y": y}, timeout=14.0)

    async def swipe_norm(
        self,
        fx: float,
        fy: float,
        tx: float,
        ty: float,
        duration_ms: int | float = 380,
        bezier: bool = True,
    ) -> None:
        # Guard against callers passing seconds (e.g. 0.45) instead of milliseconds (450)
        if 0 < duration_ms < 10:
            duration_ms = round(duration_ms * 1000)
        duration_ms = max(180, int(duration_ms))
        x1, y1 = await self._to_points(fx, fy, jitter=True)
        x2, y2 = await self._to_points(tx, ty, jitter=True)

        if not bezier:
            await self._session_request(
                "POST",
                "/wda/dragfromtoforduration",
                json={"fromX": x1, "fromY": y1, "toX": x2, "toY": y2, "duration": duration_ms / 1000.0},
                timeout=14.0,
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

        resp = await self._session_request(
            "POST",
            "/actions",
            json={"actions": [{"type": "pointer", "id": "finger1", "parameters": {"pointerType": "touch"}, "actions": pointer_actions}]},
            timeout=14.0,
        )
        if resp.status_code >= 400:
            await self._session_request(
                "POST",
                "/wda/dragfromtoforduration",
                json={"fromX": x1, "fromY": y1, "toX": x2, "toY": y2, "duration": duration_ms / 1000.0},
                timeout=14.0,
            )

    async def set_pasteboard(self, text: str) -> None:
        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        await self._session_request(
            "POST",
            "/wda/setPasteboard",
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
        if allow_pasteboard:
            try:
                await self.set_pasteboard(text)
            except Exception:
                pass

        clean = text or ""
        chunks = _chunk_input_text(clean, humanize=humanize)
        for idx, chunk in enumerate(chunks):
            req_timeout = max(25.0, 12.0 + len(chunk) * 0.45)
            try:
                resp = await self._session_request(
                    "POST",
                    "/wda/keys",
                    json={"value": list(chunk)},
                    timeout=req_timeout,
                )
                resp.raise_for_status()
            except Exception:
                # Some iOS builds reject supplementary emojis (>0xFFFF) in XCPointerEventPath; strip & retry BMP text cleanly
                bmp_chunk = "".join(c for c in chunk if ord(c) <= 0xFFFF)
                if bmp_chunk and bmp_chunk != chunk:
                    resp2 = await self._session_request(
                        "POST",
                        "/wda/keys",
                        json={"value": list(bmp_chunk)},
                        timeout=req_timeout,
                    )
                    resp2.raise_for_status()
                elif not bmp_chunk and chunk:
                    continue
                else:
                    raise
            if idx + 1 < len(chunks):
                await asyncio.sleep(random.uniform(0.18, 0.55) if len(clean) > 36 else random.uniform(0.08, 0.24))

        if submit:
            await asyncio.sleep(random.uniform(0.14, 0.34))
            resp = await self._session_request("POST", "/wda/keys", json={"value": ["\n"]}, timeout=16.0)
            resp.raise_for_status()

    async def launch_app(self, bundle_id: str = XHS_BUNDLE_ID) -> None:
        await self._session_request(
            "POST",
            "/wda/apps/launch",
            retry_on_timeout=True,
            timeout=16.0,
            json={"bundleId": bundle_id},
        )

    async def terminate_app(self, bundle_id: str = XHS_BUNDLE_ID) -> None:
        try:
            await self._session_request(
                "POST",
                "/wda/apps/terminate",
                timeout=12.0,
                json={"bundleId": bundle_id},
            )
        except Exception:
            await self.press_home()

    async def press_home(self) -> None:
        await self._request("POST", "/wda/homescreen", retries=1, timeout=10.0)

    async def active_app_bundle_id(self) -> str:
        """Lightweight WDA query for the current foreground app bundleId (no screenshot/XML overhead)."""
        for use_session in (False, True):
            try:
                if use_session:
                    resp = await self._session_request("GET", "/wda/activeAppInfo", timeout=5.0)
                else:
                    resp = await self._request("GET", "/wda/activeAppInfo", retries=0, timeout=5.0)
                if resp.status_code != 200:
                    continue
                val = resp.json().get("value") or {}
                bid = str(val.get("bundleId") or "").strip()
                if bid:
                    return bid
            except Exception:
                continue
        return ""

    async def save_media_to_photos(
        self, media_bytes: bytes, *, media_type: str = "auto", filename: str = ""
    ) -> None:
        resolved_kind = media_type if media_type in ("photo", "video") else "photo"
        if media_type == "auto":
            ext = Path(filename).suffix.lower() if filename else ""
            has_ftyp = len(media_bytes) >= 12 and media_bytes[4:8] == b"ftyp"
            if ext in {".mp4", ".mov", ".m4v"} or has_ftyp:
                resolved_kind = "video"
        resolved_name = filename or ("video.mp4" if resolved_kind == "video" else "photo.jpg")
        encoded = base64.b64encode(media_bytes).decode("ascii")
        timeout = 120.0 if resolved_kind == "video" else 35.0
        resp = await self._request(
            "POST",
            "/wda/saveMedia",
            retries=1,
            json={"content": encoded, "mediaType": resolved_kind, "filename": resolved_name},
            timeout=timeout,
        )
        if resp.status_code == 404:
            raise RuntimeError("当前手机上的 WDA 不支持 /wda/saveMedia，请使用项目内新版 WDA 重新编译安装一次")
        if resolved_kind == "video" and resp.status_code == 400 and "Failed to decode image from data" in resp.text:
            raise RuntimeError(
                "当前手机上运行的 WDA 仍是旧版（仅支持写入图片，不支持写入视频），请用 Xcode 打开 vendor/WebDriverAgent 按 Cmd+U 重新编译安装一次"
            )
        resp.raise_for_status()
