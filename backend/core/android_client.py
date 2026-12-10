from __future__ import annotations

import asyncio
import base64
import io
import math
import os
import random
import re
import shlex
import shutil
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

from backend.config import XHS_ANDROID_PACKAGE
from backend.core.wda_client import _chunk_input_text

_ADB_DEVICE_LINE_RE = re.compile(r"^(\S+)\s+(device|offline|unauthorized|recovery|sideload)(?:\s+(.*))?$")
_WM_OVERRIDE_RE = re.compile(r"Override size:\s*(\d+)x(\d+)")
_WM_PHYSICAL_RE = re.compile(r"Physical size:\s*(\d+)x(\d+)")
_FOCUS_WINDOW_RE = re.compile(
    r"(?:mCurrentFocus|mFocusedApp|mResumedActivity|topResumedActivity|ResumedActivity)[^\n]*?\b([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+)/[^\s}]+",
    re.IGNORECASE,
)
_SYSTEM_SHADE_RE = re.compile(r"mCurrentFocus=Window\{[^\n]*(?:NotificationShade|Keyguard|StatusBar|Bouncer)", re.IGNORECASE)
_INJECT_DENIED_CUES = ("inject_events", "securityexception", "permission denied")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"


def find_adb_binary() -> str | None:
    """Locate the Android `adb` executable across env var, PATH, and standard macOS/Linux SDK locations."""
    env_adb = (os.getenv("ANDROID_ADB_PATH") or "").strip()
    if env_adb and Path(env_adb).is_file():
        return env_adb
    which_adb = shutil.which("adb")
    if which_adb:
        return which_adb
    candidates = [
        Path.home() / "Library/Android/sdk/platform-tools/adb",
        Path.home() / "Android/Sdk/platform-tools/adb",
        Path("/opt/homebrew/bin/adb"),
        Path("/usr/local/bin/adb"),
        Path("/usr/bin/adb"),
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


async def _run_adb(
    adb_path: str,
    args: list[str],
    *,
    serial: str | None = None,
    timeout: float = 12.0,
) -> tuple[int, bytes, bytes]:
    cmd = [adb_path]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        raise RuntimeError(f"ADB 命令执行超时 ({timeout:.0f}s): {' '.join(args[:4])}")
    return proc.returncode or 0, stdout, stderr


def _adb_error_detail(out: bytes, err: bytes, rc: int) -> str:
    combined = (err.decode("utf-8", errors="ignore") + "\n" + out.decode("utf-8", errors="ignore")).strip()
    low = combined.lower()
    if any(cue in low for cue in _INJECT_DENIED_CUES):
        return (
            "Android 拒绝注入触控事件（INJECT_EVENTS）：小米/红米请在开发者选项开启「USB 调试（安全设置）」，"
            "OPPO/一加请开启「禁止权限监控」，华为请开启「仅充电模式下允许 ADB 调试」"
        )
    return combined[:240] or f"rc={rc}"


def parse_adb_devices_output(raw_text: str) -> list[dict[str, str]]:
    """Parse `adb devices -l` output into structured serial/state/model/transport records."""
    devices: list[dict[str, str]] = []
    for line in (raw_text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("* "):
            continue
        m = _ADB_DEVICE_LINE_RE.match(line)
        if not m:
            continue
        serial, state, rest = m.group(1), m.group(2), (m.group(3) or "")
        meta: dict[str, str] = {}
        for tok in rest.split():
            if ":" in tok:
                k, v = tok.split(":", 1)
                meta[k.strip()] = v.strip()
        is_tcp = (":" in serial and not serial.startswith("usb:")) or "_adb-tls-" in serial
        is_emu = serial.startswith("emulator-")
        devices.append(
            {
                "serial": serial,
                "state": state,
                "model": meta.get("model", "").replace("_", " "),
                "product": meta.get("product", ""),
                "device": meta.get("device", ""),
                "transport": "emulator" if is_emu else ("tcp" if is_tcp else "usb"),
            }
        )
    return devices


def parse_android_foreground_package(dumpsys_output: str) -> str:
    """Extract foreground Android package name from `dumpsys window` or `dumpsys activity` output."""
    text = dumpsys_output or ""
    # Explicitly detect lockscreen / notification shade holding focus instead of falling through to mFocusedApp
    if _SYSTEM_SHADE_RE.search(text):
        return "com.android.systemui"
    # Prefer mCurrentFocus lines first (exact top visible window across AOSP / MIUI / ColorOS / HarmonyOS)
    for line in text.splitlines():
        if "mCurrentFocus" in line and "null" not in line.lower():
            m = _FOCUS_WINDOW_RE.search(line)
            if m:
                return m.group(1).strip()
    m = _FOCUS_WINDOW_RE.search(text)
    if m:
        return m.group(1).strip()
    return ""


async def list_adb_devices(
    adb_path: str | None = None,
    *,
    known_meta: dict[str, dict[str, str]] | None = None,
) -> list[dict[str, Any]] | None:
    """
    Discover USB/TCP Android devices via `adb devices -l`.
    Returns `[]` when `adb` is not installed or 0 devices are connected; returns `None` on transient ADB command errors
    so DeviceManager does not mass-disconnect active Android runtimes on a temporary timeout.
    """
    resolved = adb_path or find_adb_binary()
    if not resolved:
        return []
    try:
        rc, out, _ = await _run_adb(resolved, ["devices", "-l"], timeout=10.0)
    except Exception:
        return None
    if rc != 0:
        return None

    parsed = parse_adb_devices_output(out.decode("utf-8", errors="ignore"))
    if not parsed:
        return []

    async def _enrich(item: dict[str, str]) -> dict[str, Any]:
        serial = item["serial"]
        state = item["state"]
        model = item["model"] or item["device"] or "Android"
        os_version = ""
        manufacturer = ""
        hw_serial = serial
        cached = (known_meta or {}).get(serial)

        if state == "device":
            if cached and cached.get("model") and cached.get("ios_version") and cached["ios_version"] != "Android":
                return {
                    "udid": serial,
                    "serial": serial,
                    "hw_serial": cached.get("hw_serial", serial),
                    "state": state,
                    "transport": item.get("transport", "usb"),
                    "name": cached.get("name", model),
                    "model": cached["model"],
                    "ios_version": cached["ios_version"],
                    "platform": "android",
                }
            try:
                rc_p, out_p, _ = await _run_adb(
                    resolved,
                    [
                        "shell",
                        "getprop ro.product.manufacturer; echo __SEP__; getprop ro.product.model; echo __SEP__; getprop ro.build.version.release; echo __SEP__; getprop ro.serialno",
                    ],
                    serial=serial,
                    timeout=5.0,
                )
                if rc_p == 0:
                    parts = [p.strip() for p in out_p.decode("utf-8", errors="ignore").split("__SEP__")]
                    if len(parts) >= 3:
                        manufacturer, prop_model, os_version = parts[0], parts[1], parts[2]
                        if prop_model:
                            model = prop_model
                    if len(parts) >= 4 and parts[3]:
                        hw_serial = parts[3]
            except Exception:
                pass
        display_name = (
            f"{manufacturer} {model}".strip()
            if manufacturer and not model.lower().startswith(manufacturer.lower())
            else model
        )
        return {
            "udid": serial,
            "serial": serial,
            "hw_serial": hw_serial,
            "state": state,
            "transport": item.get("transport", "usb"),
            "name": display_name or f"Android-{serial[-6:]}",
            "model": model or "Android",
            "ios_version": f"Android {os_version}".strip() if os_version else "Android",
            "platform": "android",
        }

    enriched = list(await asyncio.gather(*(_enrich(it) for it in parsed)))

    # Deduplicate USB + TCP wireless connections pointing to the same physical hardware serial (prefer USB)
    by_hw: dict[str, dict[str, Any]] = {}
    for dev in enriched:
        hw = dev.get("hw_serial") or dev["udid"]
        prev = by_hw.get(hw)
        if prev is None or (prev.get("transport") != "usb" and dev.get("transport") == "usb"):
            by_hw[hw] = dev
    return list(by_hw.values())


def _png_to_jpeg(raw_bytes: bytes, quality: int = 82) -> bytes:
    """Validate PNG/JPEG screenshot bytes (stripping any linker warning prefix) and convert PNG -> JPEG."""
    if not raw_bytes:
        raise RuntimeError("Android 截屏返回空数据")
    if raw_bytes.startswith(_JPEG_MAGIC):
        return raw_bytes
    png_idx = raw_bytes.find(_PNG_MAGIC)
    if png_idx < 0:
        snippet = raw_bytes[:120].decode("utf-8", errors="ignore").strip()
        raise RuntimeError(f"Android 截屏返回无效图像（可能位于安全/锁屏界面 FLAG_SECURE）: {snippet}")
    clean_png = raw_bytes[png_idx:]
    try:
        with Image.open(io.BytesIO(clean_png)) as im:
            rgb = im.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality)
            return buf.getvalue()
    except Exception as exc:
        raise RuntimeError(f"Android 截屏图像解码失败: {exc}") from exc


def _prepare_android_media_bytes(media_bytes: bytes, media_kind: str, filename: str) -> tuple[bytes, str]:
    """
    Normalize photo/video filename to realistic Camera naming (IMG_/VID_) and strip stale EXIF timestamps
    on photos (plus transcode .webp -> .jpg) so Android MediaStore sorts newly pushed assets at the top.
    """
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    suffix_rand = f"{random.randint(100, 999)}"
    if media_kind == "video":
        ext = Path(filename or "").suffix.lower()
        if ext not in {".mp4", ".m4v"}:
            ext = ".mp4"
        return media_bytes, f"VID_{stamp}_{suffix_rand}{ext}"

    # Photo: re-encode to clean JPEG without stale EXIF DateTimeOriginal so DATE_TAKEN defaults to now
    try:
        with Image.open(io.BytesIO(media_bytes)) as im:
            rgb = im.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=92)
            return buf.getvalue(), f"IMG_{stamp}_{suffix_rand}.jpg"
    except Exception:
        ext = Path(filename or "").suffix.lower()
        if ext not in {".jpg", ".jpeg", ".png"}:
            ext = ".jpg"
        return media_bytes, f"IMG_{stamp}_{suffix_rand}{ext}"


def _encode_adb_input_text_arg(segment: str) -> str:
    """Safely shell-quote an ASCII segment for `adb shell input text` with zero command injection."""
    encoded = segment.replace(" ", "%s")
    return shlex.quote(encoded)


class AndroidDriver:
    """
    Async Android device automation driver implementing MobileDriver.
    Uses `uiautomator2` (if installed) with thread-safe locking & reconnect backoff,
    and falls back cleanly to pure ADB CLI with hardened shell quoting, stealth media naming,
    single-flight screenshot caching, and screen/IME inspection.
    """

    platform: str = "android"
    xhs_app_id: str = XHS_ANDROID_PACKAGE

    def __init__(
        self,
        serial: str,
        *,
        adb_path: str | None = None,
        timeout: float = 14.0,
        use_u2: bool = True,
    ) -> None:
        self.serial = serial
        self.adb_path = adb_path or find_adb_binary() or "adb"
        self.timeout = timeout
        self._use_u2 = use_u2
        self._u2_device: Any | None = None
        self._u2_unavailable: bool = not use_u2
        self._u2_retry_after: float = 0.0
        self._u2_lock = threading.RLock()
        self._shot_lock = asyncio.Lock()
        self._screen_size_cache: tuple[float, tuple[int, int]] | None = None
        self._screen_size_ttl: float = 30.0
        self._screenshot_cache: tuple[float, bytes] | None = None
        self._screenshot_ttl: float = 0.30
        self._launcher_activity_cache: dict[str, str] = {}

    def reset_u2_connection(self) -> None:
        with self._u2_lock:
            self._u2_device = None
            self._u2_retry_after = 0.0

    async def close(self) -> None:
        self.reset_u2_connection()
        self._screenshot_cache = None
        self._screen_size_cache = None

    def _get_u2_sync(self) -> Any | None:
        if self._u2_unavailable:
            return None
        with self._u2_lock:
            if self._u2_device is not None:
                return self._u2_device
            now = time.monotonic()
            if now < self._u2_retry_after:
                return None
            try:
                import uiautomator2 as u2  # type: ignore[import-not-found]
            except ImportError:
                self._u2_unavailable = True
                return None
            try:
                self._u2_device = u2.connect(self.serial)
                return self._u2_device
            except Exception:
                # Back off 15s on failed connect so MJPEG streaming never causes a threadpool DoS storm
                self._u2_retry_after = time.monotonic() + 15.0
                return None

    def _invalidate_u2_sync(self) -> None:
        with self._u2_lock:
            self._u2_device = None
            self._u2_retry_after = time.monotonic() + 15.0

    async def _adb(self, args: list[str], *, timeout: float | None = None) -> tuple[int, bytes, bytes]:
        return await _run_adb(self.adb_path, args, serial=self.serial, timeout=timeout or self.timeout)

    async def reconnect_adb(self) -> None:
        """Best-effort ADB reconnect recovery for offline/flaky Android USB devices."""
        self.reset_u2_connection()
        try:
            await _run_adb(self.adb_path, ["reconnect", "offline"], timeout=5.0)
        except Exception:
            pass

    async def is_healthy(self) -> bool:
        try:
            rc, out, _ = await self._adb(["get-state"], timeout=4.0)
            return rc == 0 and out.decode("utf-8", errors="ignore").strip() == "device"
        except Exception:
            return False

    async def window_size(self) -> tuple[int, int]:
        now = time.monotonic()
        if self._screen_size_cache and (now - self._screen_size_cache[0]) <= self._screen_size_ttl:
            return self._screen_size_cache[1]

        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                def _u2_size() -> tuple[int, int]:
                    with self._u2_lock:
                        w, h = u2_dev.window_size()
                        return int(w), int(h)

                w, h = await asyncio.to_thread(_u2_size)
                if w > 0 and h > 0:
                    self._screen_size_cache = (time.monotonic(), (w, h))
                    return (w, h)
            except Exception:
                self._invalidate_u2_sync()

        rc, out, _ = await self._adb(["shell", "wm", "size"], timeout=6.0)
        text = out.decode("utf-8", errors="ignore") if rc == 0 else ""
        m = _WM_OVERRIDE_RE.search(text) or _WM_PHYSICAL_RE.search(text)
        if m:
            size = (int(m.group(1)), int(m.group(2)))
            self._screen_size_cache = (time.monotonic(), size)
            return size
        # Never cache the fallback resolution permanently!
        return (1080, 2400)

    async def _to_pixels(self, nx: float, ny: float, jitter: bool = True) -> tuple[int, int]:
        w, h = await self.window_size()
        px = nx * w
        py = ny * h
        if jitter:
            sigma = max(1.7, w * 0.0042)
            clamp = max(5.0, w * 0.012)
            px += max(-clamp, min(clamp, random.gauss(0.0, sigma)))
            py += max(-clamp, min(clamp, random.gauss(0.0, sigma)))
        return max(1, min(w - 1, round(px))), max(1, min(h - 1, round(py)))

    async def screenshot_bytes(self) -> bytes:
        now = time.monotonic()
        if self._screenshot_cache and (now - self._screenshot_cache[0]) <= self._screenshot_ttl:
            return self._screenshot_cache[1]

        # Single-flight coalescing prevents concurrent MJPEG streams + workers from stampeding ADB
        async with self._shot_lock:
            now2 = time.monotonic()
            if self._screenshot_cache and (now2 - self._screenshot_cache[0]) <= self._screenshot_ttl:
                return self._screenshot_cache[1]

            u2_dev = await asyncio.to_thread(self._get_u2_sync)
            if u2_dev is not None:
                try:
                    def _grab_u2() -> bytes:
                        with self._u2_lock:
                            im = u2_dev.screenshot()
                            buf = io.BytesIO()
                            im.convert("RGB").save(buf, format="JPEG", quality=82)
                            return buf.getvalue()

                    jpg = await asyncio.to_thread(_grab_u2)
                    if jpg and jpg.startswith(_JPEG_MAGIC):
                        self._screenshot_cache = (time.monotonic(), jpg)
                        return jpg
                except Exception:
                    self._invalidate_u2_sync()

            rc, out, err = await self._adb(["exec-out", "screencap", "-p"], timeout=14.0)
            if rc != 0 or not out:
                raise RuntimeError(f"Android 截屏失败: {_adb_error_detail(out, err, rc)}")
            jpg = await asyncio.to_thread(_png_to_jpeg, out, 82)
            self._screenshot_cache = (time.monotonic(), jpg)
            return jpg

    async def is_keyboard_visible(self) -> bool:
        """Detect whether the Android soft keyboard (IME) is currently shown on screen."""
        try:
            rc, out, _ = await self._adb(["shell", "dumpsys", "input_method"], timeout=5.0)
            if rc == 0:
                text = out.decode("utf-8", errors="ignore")
                if "mInputShown=true" in text or "mIsInputViewShown=true" in text:
                    return True
                if "mInputShown=false" in text:
                    return False
        except Exception:
            pass
        return False

    async def hide_keyboard(self) -> bool:
        """Dismiss the Android soft keyboard deterministically via KEYCODE_BACK only when IME is actually shown."""
        if not await self.is_keyboard_visible():
            return True
        await self.press_back()
        await asyncio.sleep(0.35)
        return not await self.is_keyboard_visible()

    async def ensure_screen_awake(self) -> tuple[bool, str]:
        """Wake sleeping Android display and detect active PIN/lockscreen before blind-tapping."""
        try:
            rc, out, _ = await self._adb(["shell", "dumpsys", "power"], timeout=5.0)
            if rc == 0:
                pwr = out.decode("utf-8", errors="ignore")
                if "mWakefulness=Asleep" in pwr or "mWakefulness=Dozing" in pwr or "Display Power: state=OFF" in pwr:
                    await self._adb(["shell", "input", "keyevent", "224"], timeout=5.0)  # KEYCODE_WAKEUP
                    await asyncio.sleep(0.45)
        except Exception:
            pass
        try:
            rc_w, out_w, _ = await self._adb(["shell", "dumpsys", "window", "policy"], timeout=5.0)
            if rc_w == 0:
                pol = out_w.decode("utf-8", errors="ignore")
                if "isStatusBarKeyguard=true" in pol or "mShowingLockscreen=true" in pol:
                    if "showing=true" in pol or "mShowingLockscreen=true" in pol:
                        return False, "Android 设备当前处于锁屏状态，请解锁并建议在开发者选项开启「充电时不锁定屏幕」"
        except Exception:
            pass
        return True, ""

    def _annotate_hierarchy_xml(self, xml_str: str, win_w: int, win_h: int) -> str:
        """Embed authoritative screen_w/screen_h attributes on `<hierarchy>` so XML normalizer never distorts coords."""
        if not xml_str or "<hierarchy" not in xml_str:
            return xml_str
        return re.sub(
            r"<hierarchy\b([^>]*)>",
            lambda m: f'<hierarchy{m.group(1)} screen_w="{win_w}" screen_h="{win_h}">',
            xml_str,
            count=1,
        )

    async def source_xml(self) -> str:
        win_w, win_h = await self.window_size()
        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                def _dump_u2() -> str:
                    with self._u2_lock:
                        return str(u2_dev.dump_hierarchy(False) or "")

                xml_str = await asyncio.to_thread(_dump_u2)
                if xml_str and "<hierarchy" in xml_str:
                    return self._annotate_hierarchy_xml(xml_str, win_w, win_h)
            except Exception:
                # Reset u2 before falling back to CLI uiautomator so we never trigger UiAutomation mutual eviction
                self._invalidate_u2_sync()

        rc, out, err = await self._adb(["shell", "uiautomator", "dump", "--compressed", "/dev/tty"], timeout=14.0)
        text = out.decode("utf-8", errors="ignore")
        combined_err = (err.decode("utf-8", errors="ignore") + "\n" + text).lower()
        start = text.find("<?xml")
        if start < 0:
            start = text.find("<hierarchy")
        end = text.rfind("</hierarchy>")
        if rc == 0 and start >= 0 and end > start:
            return self._annotate_hierarchy_xml(text[start : end + len("</hierarchy>")], win_w, win_h)

        # If UIAutomator timed out waiting for animation idle, bail immediately instead of stalling another 10s
        if "could not get idle state" in combined_err:
            return ""

        # Fallback for ROMs blocking /dev/tty: use private /data/local/tmp path and clean before & after
        remote_dump = "/data/local/tmp/.xhs_ui_dump.xml"
        await self._adb(["shell", "rm", "-f", remote_dump], timeout=5.0)
        try:
            rc2, _, _ = await self._adb(["shell", "uiautomator", "dump", "--compressed", remote_dump], timeout=14.0)
            if rc2 == 0:
                rc3, out3, _ = await self._adb(["shell", "cat", remote_dump], timeout=8.0)
                if rc3 == 0:
                    raw_file = out3.decode("utf-8", errors="ignore").strip()
                    if "<hierarchy" in raw_file:
                        return self._annotate_hierarchy_xml(raw_file, win_w, win_h)
        finally:
            try:
                await self._adb(["shell", "rm", "-f", remote_dump], timeout=5.0)
            except Exception:
                pass
        return ""

    async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
        x, y = await self._to_pixels(nx, ny, jitter=jitter)
        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            touch_started = False
            try:
                hold_sec = random.uniform(0.048, 0.128)

                def _tap_u2() -> None:
                    nonlocal touch_started
                    with self._u2_lock:
                        u2_dev.touch.down(x, y)
                        touch_started = True
                        try:
                            time.sleep(hold_sec)
                        finally:
                            u2_dev.touch.up(x, y)

                await asyncio.to_thread(_tap_u2)
                return
            except Exception:
                self._invalidate_u2_sync()
                if touch_started:
                    # Never fire a second tap if touch.down already hit the screen (avoids accidental double-tap!)
                    return

        rc, out, err = await self._adb(["shell", "input", "tap", str(x), str(y)], timeout=10.0)
        if rc != 0 or any(c in (out + err).decode("utf-8", errors="ignore").lower() for c in _INJECT_DENIED_CUES):
            raise RuntimeError(f"Android 点击失败: {_adb_error_detail(out, err, rc)}")

    async def long_press_norm(self, nx: float, ny: float, duration_ms: int = 750) -> None:
        """Long-press a normalized coordinate (opens Android EditText Copy/Paste ActionMode menu)."""
        x, y = await self._to_pixels(nx, ny, jitter=False)
        dur = max(450, int(duration_ms))
        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                def _lp_u2() -> None:
                    with self._u2_lock:
                        u2_dev.long_click(x, y, dur / 1000.0)

                await asyncio.to_thread(_lp_u2)
                return
            except Exception:
                self._invalidate_u2_sync()

        rc, out, err = await self._adb(
            ["shell", "input", "swipe", str(x), str(y), str(x), str(y), str(dur)],
            timeout=10.0,
        )
        if rc != 0 or any(c in (out + err).decode("utf-8", errors="ignore").lower() for c in _INJECT_DENIED_CUES):
            raise RuntimeError(f"Android 长按失败: {_adb_error_detail(out, err, rc)}")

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

        x1, y1 = await self._to_pixels(fx, fy, jitter=True)
        x2, y2 = await self._to_pixels(tx, ty, jitter=True)

        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None and bezier:
            touch_started = False
            try:
                dx, dy = x2 - x1, y2 - y1
                dist = max(1.0, math.hypot(dx, dy))
                perp_x, perp_y = -dy / dist, dx / dist
                arch = random.uniform(-0.08, 0.08) * dist
                cx = (x1 + x2) / 2.0 + perp_x * arch
                cy = (y1 + y2) / 2.0 + perp_y * arch
                steps = random.randint(6, 11)
                curve_exp = random.uniform(2.6, 3.3)
                points: list[tuple[int, int]] = [(x1, y1)]
                for i in range(1, steps + 1):
                    t = i / steps
                    eased = 1 - (1 - t) ** curve_exp
                    bx = round((1 - eased) ** 2 * x1 + 2 * (1 - eased) * eased * cx + eased ** 2 * x2)
                    by = round((1 - eased) ** 2 * y1 + 2 * (1 - eased) * eased * cy + eased ** 2 * y2)
                    points.append((bx, by))

                total_sec = duration_ms * random.uniform(0.88, 1.15) / 1000.0

                def _bezier_u2() -> None:
                    nonlocal touch_started
                    with self._u2_lock:
                        # Prefer single server-side RPC swipe_points (avoids USB RTT lag turning swipes into long-press)
                        if hasattr(u2_dev, "swipe_points"):
                            touch_started = True
                            u2_dev.swipe_points(points, max(0.015, total_sec / len(points)))
                            return
                        t_start = time.monotonic()
                        u2_dev.touch.down(x1, y1)
                        touch_started = True
                        try:
                            for idx_p, (bx, by) in enumerate(points[1:], start=1):
                                target_t = t_start + (total_sec * idx_p / steps)
                                rem = target_t - time.monotonic()
                                if rem > 0.005:
                                    time.sleep(rem)
                                u2_dev.touch.move(bx, by)
                        finally:
                            u2_dev.touch.up(x2, y2)

                await asyncio.to_thread(_bezier_u2)
                return
            except Exception:
                self._invalidate_u2_sync()
                if touch_started:
                    return

        rc, out, err = await self._adb(
            ["shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms)],
            timeout=14.0,
        )
        if rc != 0 or any(c in (out + err).decode("utf-8", errors="ignore").lower() for c in _INJECT_DENIED_CUES):
            raise RuntimeError(f"Android 滑动失败: {_adb_error_detail(out, err, rc)}")

    async def _is_adbkeyboard_active(self) -> bool:
        try:
            rc, out, _ = await self._adb(["shell", "settings", "get", "secure", "default_input_method"], timeout=5.0)
            if rc == 0:
                ime = out.decode("utf-8", errors="ignore").strip().lower()
                return "adbkeyboard" in ime or "adbime" in ime
        except Exception:
            pass
        return False

    async def input_text(
        self,
        text: str,
        submit: bool = False,
        *,
        humanize: bool = True,
        allow_pasteboard: bool = False,
    ) -> None:
        clean = text or ""
        chunks = _chunk_input_text(clean, humanize=humanize)

        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            def _type_u2() -> None:
                with self._u2_lock:
                    switched = False
                    set_ime_fn = getattr(u2_dev, "set_input_ime", None) or getattr(u2_dev, "set_fastinput_ime", None)
                    try:
                        if set_ime_fn is not None:
                            try:
                                set_ime_fn(True)
                                switched = True
                            except Exception:
                                switched = False
                        for idx, chunk in enumerate(chunks):
                            # Emit explicit KEYCODE_ENTER for newlines so FastInputIME never drops '\n'
                            lines = chunk.split("\n")
                            for l_idx, line_part in enumerate(lines):
                                if line_part:
                                    u2_dev.send_keys(line_part, clear=False)
                                if l_idx + 1 < len(lines):
                                    u2_dev.press("enter")
                            if idx + 1 < len(chunks):
                                time.sleep(
                                    random.uniform(0.18, 0.55) if len(clean) > 36 else random.uniform(0.08, 0.24)
                                )
                        if submit:
                            time.sleep(random.uniform(0.14, 0.34))
                            if hasattr(u2_dev, "send_action"):
                                try:
                                    u2_dev.send_action("search")
                                except Exception:
                                    u2_dev.press("enter")
                            else:
                                u2_dev.press("enter")
                    finally:
                        if switched and set_ime_fn is not None:
                            try:
                                set_ime_fn(False)
                            except Exception:
                                pass

            try:
                await asyncio.to_thread(_type_u2)
                return
            except Exception:
                self._invalidate_u2_sync()

        # Pure ADB fallback: split newlines into KEYCODE_ENTER; shlex-quote ASCII; verify ADBKeyboard for Unicode
        adb_kb_checked: bool | None = None
        for idx, chunk in enumerate(chunks):
            lines = chunk.split("\n")
            for l_idx, line_part in enumerate(lines):
                if line_part:
                    is_ascii = all(32 <= ord(ch) <= 126 for ch in line_part)
                    if is_ascii:
                        quoted_arg = _encode_adb_input_text_arg(line_part)
                        rc, out, err = await self._adb(["shell", f"input text {quoted_arg}"], timeout=14.0)
                        if rc != 0 or any(
                            c in (out + err).decode("utf-8", errors="ignore").lower() for c in _INJECT_DENIED_CUES
                        ):
                            raise RuntimeError(f"Android 文本输入失败: {_adb_error_detail(out, err, rc)}")
                    else:
                        if adb_kb_checked is None:
                            adb_kb_checked = await self._is_adbkeyboard_active()
                        if not adb_kb_checked:
                            raise RuntimeError(
                                "Android 中文/Emoji 输入需安装 uiautomator2（推荐：.venv/bin/pip install uiautomator2）"
                                "或在手机启用 ADBKeyboard 为当前默认输入法"
                            )
                        b64 = base64.b64encode(line_part.encode("utf-8")).decode("ascii")
                        rc_ime, out_ime, err_ime = await self._adb(
                            ["shell", "am", "broadcast", "-a", "ADB_INPUT_B64", "--es", "msg", b64],
                            timeout=10.0,
                        )
                        if rc_ime != 0:
                            raise RuntimeError(f"Android ADBKeyboard 输入失败: {_adb_error_detail(out_ime, err_ime, rc_ime)}")
                if l_idx + 1 < len(lines):
                    await self._adb(["shell", "input", "keyevent", "66"], timeout=8.0)
            if idx + 1 < len(chunks):
                await asyncio.sleep(random.uniform(0.18, 0.55) if len(clean) > 36 else random.uniform(0.08, 0.24))

        if submit:
            await asyncio.sleep(random.uniform(0.14, 0.34))
            await self._adb(["shell", "input", "keyevent", "66"], timeout=8.0)

    async def _resolve_launcher_component(self, pkg: str) -> str:
        cached = self._launcher_activity_cache.get(pkg)
        if cached:
            return cached
        rc, out, _ = await self._adb(
            ["shell", "cmd", "package", "resolve-activity", "--brief", "-c", "android.intent.category.LAUNCHER", pkg],
            timeout=6.0,
        )
        if rc == 0:
            for line in reversed(out.decode("utf-8", errors="ignore").splitlines()):
                line = line.strip()
                if "/" in line and not line.startswith("priority=") and not line.startswith("No "):
                    self._launcher_activity_cache[pkg] = line
                    return line
        return ""

    async def launch_app(self, bundle_id: str = XHS_ANDROID_PACKAGE) -> None:
        pkg = bundle_id or self.xhs_app_id
        awake, lock_reason = await self.ensure_screen_awake()
        if not awake:
            raise RuntimeError(lock_reason)

        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                def _start_u2() -> None:
                    with self._u2_lock:
                        u2_dev.app_start(pkg, stop=False)

                await asyncio.to_thread(_start_u2)
                return
            except Exception:
                self._invalidate_u2_sync()

        # Launch via `am start` (NEVER `monkey -p` which sets ActivityManager.isUserAMonkey()==true!)
        component = await self._resolve_launcher_component(pkg)
        if component:
            rc, out, err = await self._adb(
                [
                    "shell",
                    "am",
                    "start",
                    "-a",
                    "android.intent.action.MAIN",
                    "-c",
                    "android.intent.category.LAUNCHER",
                    "-n",
                    component,
                ],
                timeout=14.0,
            )
            if rc == 0 and "error:" not in (out + err).decode("utf-8", errors="ignore").lower():
                return

        # Fallback: implicit launcher intent for package (still zero monkey usage)
        rc2, out2, err2 = await self._adb(
            [
                "shell",
                "am",
                "start",
                "-a",
                "android.intent.action.MAIN",
                "-c",
                "android.intent.category.LAUNCHER",
                pkg,
            ],
            timeout=14.0,
        )
        if rc2 != 0 or "error:" in (out2 + err2).decode("utf-8", errors="ignore").lower():
            raise RuntimeError(f"Android 启动应用 {pkg} 失败: {_adb_error_detail(out2, err2, rc2)}")

    async def terminate_app(self, bundle_id: str = XHS_ANDROID_PACKAGE) -> None:
        pkg = bundle_id or self.xhs_app_id
        try:
            rc, _, _ = await self._adb(["shell", "am", "force-stop", pkg], timeout=10.0)
            if rc != 0:
                await self.press_home()
        except Exception:
            await self.press_home()

    async def press_home(self) -> None:
        rc, out, err = await self._adb(["shell", "input", "keyevent", "3"], timeout=8.0)
        if rc != 0 or any(c in (out + err).decode("utf-8", errors="ignore").lower() for c in _INJECT_DENIED_CUES):
            raise RuntimeError(f"Android 返回桌面失败: {_adb_error_detail(out, err, rc)}")

    async def press_back(self) -> None:
        rc, out, err = await self._adb(["shell", "input", "keyevent", "4"], timeout=8.0)
        if rc != 0 or any(c in (out + err).decode("utf-8", errors="ignore").lower() for c in _INJECT_DENIED_CUES):
            raise RuntimeError(f"Android 返回上一页失败: {_adb_error_detail(out, err, rc)}")

    async def active_app_bundle_id(self) -> str:
        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                def _cur_u2() -> str:
                    with self._u2_lock:
                        cur = u2_dev.app_current()
                        return str((cur or {}).get("package") or "").strip()

                pkg = await asyncio.to_thread(_cur_u2)
                if pkg:
                    return pkg
            except Exception:
                self._invalidate_u2_sync()

        for cmd in (
            ["shell", "dumpsys", "window", "displays"],
            ["shell", "dumpsys", "window", "windows"],
            ["shell", "dumpsys", "activity", "top"],
        ):
            try:
                rc, out, _ = await self._adb(cmd, timeout=5.0)
                if rc == 0 and out:
                    pkg = parse_android_foreground_package(out.decode("utf-8", errors="ignore"))
                    if pkg:
                        return pkg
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

        prepared_bytes, remote_name = _prepare_android_media_bytes(media_bytes, resolved_kind, filename)
        remote_dir = "/storage/emulated/0/DCIM/Camera"
        remote_path = f"{remote_dir}/{remote_name}"
        rc_dir, out_dir, err_dir = await self._adb(["shell", "mkdir", "-p", remote_dir], timeout=8.0)
        if rc_dir != 0:
            raise RuntimeError(f"Android 创建相册目录失败: {_adb_error_detail(out_dir, err_dir, rc_dir)}")

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=Path(remote_name).suffix) as tmp:
                tmp.write(prepared_bytes)
                tmp_path = tmp.name

            push_timeout = 120.0 if resolved_kind == "video" else 35.0
            rc, out_p, err = await self._adb(["push", tmp_path, remote_path], timeout=push_timeout)
            if rc != 0:
                raise RuntimeError(f"ADB 推送媒体到相册失败: {_adb_error_detail(out_p, err, rc)}")

            # Canonical Android 11+ MediaStore scan_file (content://media), with scan_volume & legacy broadcast fallback
            scan_ok = False
            try:
                rc_s, out_s, err_s = await self._adb(
                    [
                        "shell",
                        "content",
                        "call",
                        "--uri",
                        "content://media",
                        "--method",
                        "scan_file",
                        "--arg",
                        remote_path,
                    ],
                    timeout=10.0,
                )
                txt_s = (out_s + err_s).decode("utf-8", errors="ignore").lower()
                if rc_s == 0 and "exception" not in txt_s and "null" not in txt_s:
                    scan_ok = True
            except Exception:
                scan_ok = False

            if not scan_ok:
                try:
                    await self._adb(
                        [
                            "shell",
                            "content",
                            "call",
                            "--uri",
                            "content://media",
                            "--method",
                            "scan_volume",
                            "--arg",
                            "external_primary",
                        ],
                        timeout=12.0,
                    )
                except Exception:
                    pass

            # Android <= 9 legacy MediaScanner broadcast (best-effort)
            try:
                await self._adb(
                    [
                        "shell",
                        "am",
                        "broadcast",
                        "-a",
                        "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                        "-d",
                        f"file://{remote_path}",
                    ],
                    timeout=8.0,
                )
            except Exception:
                pass
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    async def device_health_info(self) -> dict[str, Any]:
        """Collect Android battery level and temperature for fleet monitoring."""
        info: dict[str, Any] = {"platform": "android", "battery_level": None, "temperature_c": None}
        try:
            rc, out, _ = await self._adb(["shell", "dumpsys", "battery"], timeout=5.0)
            if rc == 0:
                text = out.decode("utf-8", errors="ignore")
                m_lvl = re.search(r"level:\s*(\d+)", text)
                m_tmp = re.search(r"temperature:\s*(\d+)", text)
                if m_lvl:
                    info["battery_level"] = int(m_lvl.group(1))
                if m_tmp:
                    info["temperature_c"] = round(int(m_tmp.group(1)) / 10.0, 1)
        except Exception:
            pass
        return info
