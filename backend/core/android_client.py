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
import time
from pathlib import Path
from typing import Any

from PIL import Image

from backend.config import XHS_ANDROID_PACKAGE
from backend.core.wda_client import _chunk_input_text

_ADB_DEVICE_LINE_RE = re.compile(r"^(\S+)\s+(device|offline|unauthorized|recovery|sideload)(?:\s+(.*))?$")
_WM_OVERRIDE_RE = re.compile(r"Override size:\s*(\d+)x(\d+)")
_WM_PHYSICAL_RE = re.compile(r"Physical size:\s*(\d+)x(\d+)")
_FOCUS_WINDOW_RE = re.compile(
    r"(?:mCurrentFocus|mFocusedApp|mResumedActivity|topResumedActivity)[^\n]*?\b([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+)/[^\s}]+",
)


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


def parse_adb_devices_output(raw_text: str) -> list[dict[str, str]]:
    """Parse `adb devices -l` output into structured serial/state/model records."""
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
        devices.append(
            {
                "serial": serial,
                "state": state,
                "model": meta.get("model", "").replace("_", " "),
                "product": meta.get("product", ""),
                "device": meta.get("device", ""),
            }
        )
    return devices


def parse_android_foreground_package(dumpsys_output: str) -> str:
    """Extract foreground Android package name from `dumpsys window` or `dumpsys activity` output."""
    text = dumpsys_output or ""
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


async def list_adb_devices(adb_path: str | None = None) -> list[dict[str, Any]]:
    """Discover USB/TCP Android devices via `adb devices -l`. Returns [] cleanly if adb is unavailable."""
    resolved = adb_path or find_adb_binary()
    if not resolved:
        return []
    try:
        rc, out, _ = await _run_adb(resolved, ["devices", "-l"], timeout=5.0)
    except Exception:
        return []
    if rc != 0:
        return []

    parsed = parse_adb_devices_output(out.decode("utf-8", errors="ignore"))
    results: list[dict[str, Any]] = []
    for item in parsed:
        serial = item["serial"]
        state = item["state"]
        model = item["model"] or item["device"] or "Android"
        os_version = ""
        manufacturer = ""
        if state == "device":
            try:
                rc_p, out_p, _ = await _run_adb(
                    resolved,
                    [
                        "shell",
                        "getprop ro.product.manufacturer; echo __SEP__; getprop ro.product.model; echo __SEP__; getprop ro.build.version.release",
                    ],
                    serial=serial,
                    timeout=4.0,
                )
                if rc_p == 0:
                    parts = [p.strip() for p in out_p.decode("utf-8", errors="ignore").split("__SEP__")]
                    if len(parts) >= 3:
                        manufacturer, prop_model, os_version = parts[0], parts[1], parts[2]
                        if prop_model:
                            model = prop_model
            except Exception:
                pass
        display_name = f"{manufacturer} {model}".strip() if manufacturer and not model.lower().startswith(manufacturer.lower()) else model
        results.append(
            {
                "udid": serial,
                "serial": serial,
                "state": state,
                "name": display_name or f"Android-{serial[-6:]}",
                "model": model or "Android",
                "ios_version": f"Android {os_version}".strip() if os_version else "Android",
                "platform": "android",
            }
        )
    return results


def _png_to_jpeg(raw_bytes: bytes, quality: int = 82) -> bytes:
    if not raw_bytes:
        return raw_bytes
    if raw_bytes[:2] == b"\xff\xd8":
        return raw_bytes
    try:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            rgb = im.convert("RGB")
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality)
            return buf.getvalue()
    except Exception:
        return raw_bytes


def _sanitize_remote_filename(filename: str, media_kind: str) -> str:
    default_ext = ".mp4" if media_kind == "video" else ".jpg"
    stem = Path(filename or "").stem
    ext = Path(filename or "").suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".m4v"}:
        ext = default_ext
    safe_stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_") or ("video" if media_kind == "video" else "photo")
    return f"{int(time.time() * 1000)}_{safe_stem[:32]}{ext}"


class AndroidDriver:
    """
    Async Android device automation driver implementing MobileDriver.
    Uses `uiautomator2` (if installed) for fast Chinese/Emoji input, touch curves, and XML dumps,
    with a complete pure-ADB CLI fallback so every capability remains testable and resilient.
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
        self._screen_size: tuple[int, int] | None = None
        self._screenshot_cache: tuple[float, bytes] | None = None
        self._screenshot_ttl: float = 0.15

    async def close(self) -> None:
        self._u2_device = None
        self._screenshot_cache = None

    def _get_u2_sync(self) -> Any | None:
        if self._u2_unavailable:
            return None
        if self._u2_device is not None:
            return self._u2_device
        try:
            import uiautomator2 as u2  # type: ignore[import-not-found]
        except ImportError:
            self._u2_unavailable = True
            return None
        try:
            self._u2_device = u2.connect(self.serial)
            return self._u2_device
        except Exception:
            return None

    async def _adb(self, args: list[str], *, timeout: float | None = None) -> tuple[int, bytes, bytes]:
        return await _run_adb(self.adb_path, args, serial=self.serial, timeout=timeout or self.timeout)

    async def is_healthy(self) -> bool:
        try:
            rc, out, _ = await self._adb(["get-state"], timeout=4.0)
            return rc == 0 and out.decode("utf-8", errors="ignore").strip() == "device"
        except Exception:
            return False

    async def window_size(self) -> tuple[int, int]:
        if self._screen_size:
            return self._screen_size
        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                w, h = await asyncio.to_thread(u2_dev.window_size)
                if w > 0 and h > 0:
                    self._screen_size = (int(w), int(h))
                    return self._screen_size
            except Exception:
                pass
        rc, out, _ = await self._adb(["shell", "wm", "size"], timeout=6.0)
        text = out.decode("utf-8", errors="ignore") if rc == 0 else ""
        m = _WM_OVERRIDE_RE.search(text) or _WM_PHYSICAL_RE.search(text)
        if m:
            self._screen_size = (int(m.group(1)), int(m.group(2)))
        else:
            self._screen_size = (1080, 2400)
        return self._screen_size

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

        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                def _grab_u2() -> bytes:
                    im = u2_dev.screenshot()
                    buf = io.BytesIO()
                    im.convert("RGB").save(buf, format="JPEG", quality=82)
                    return buf.getvalue()

                jpg = await asyncio.to_thread(_grab_u2)
                if jpg:
                    self._screenshot_cache = (time.monotonic(), jpg)
                    return jpg
            except Exception:
                pass

        rc, out, err = await self._adb(["exec-out", "screencap", "-p"], timeout=14.0)
        if rc != 0 or not out:
            raise RuntimeError(f"Android 截屏失败: {err.decode('utf-8', errors='ignore').strip() or f'rc={rc}'}")
        jpg = await asyncio.to_thread(_png_to_jpeg, out, 82)
        self._screenshot_cache = (time.monotonic(), jpg)
        return jpg

    async def source_xml(self) -> str:
        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                xml_str = await asyncio.to_thread(u2_dev.dump_hierarchy, False)
                if xml_str and "<hierarchy" in xml_str:
                    return xml_str
            except Exception:
                pass

        rc, out, _ = await self._adb(["shell", "uiautomator", "dump", "/dev/tty"], timeout=14.0)
        text = out.decode("utf-8", errors="ignore")
        start = text.find("<?xml")
        if start < 0:
            start = text.find("<hierarchy")
        end = text.rfind("</hierarchy>")
        if rc == 0 and start >= 0 and end > start:
            return text[start : end + len("</hierarchy>")]

        # Fallback for ROMs that block /dev/tty dump
        remote_dump = "/sdcard/xhs_window_dump.xml"
        rc2, _, _ = await self._adb(["shell", "uiautomator", "dump", remote_dump], timeout=14.0)
        if rc2 == 0:
            rc3, out3, _ = await self._adb(["shell", "cat", remote_dump], timeout=10.0)
            if rc3 == 0:
                return out3.decode("utf-8", errors="ignore").strip()
        return ""

    async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
        x, y = await self._to_pixels(nx, ny, jitter=jitter)
        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                hold_sec = random.uniform(0.048, 0.128)

                def _tap_u2() -> None:
                    u2_dev.touch.down(x, y)
                    time.sleep(hold_sec)
                    u2_dev.touch.up(x, y)

                await asyncio.to_thread(_tap_u2)
                return
            except Exception:
                pass
        rc, _, err = await self._adb(["shell", "input", "tap", str(x), str(y)], timeout=10.0)
        if rc != 0:
            raise RuntimeError(f"Android 点击失败: {err.decode('utf-8', errors='ignore').strip()}")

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
            try:
                dx, dy = x2 - x1, y2 - y1
                dist = max(1.0, math.hypot(dx, dy))
                perp_x, perp_y = -dy / dist, dx / dist
                arch = random.uniform(-0.08, 0.08) * dist
                cx = (x1 + x2) / 2.0 + perp_x * arch
                cy = (y1 + y2) / 2.0 + perp_y * arch
                steps = random.randint(6, 13)
                step_sec = max(0.014, (duration_ms * random.uniform(0.88, 1.15) / 1000.0) / steps)
                curve_exp = random.uniform(2.6, 3.3)

                def _bezier_u2() -> None:
                    u2_dev.touch.down(x1, y1)
                    for i in range(1, steps + 1):
                        t = i / steps
                        eased = 1 - (1 - t) ** curve_exp
                        bx = round((1 - eased) ** 2 * x1 + 2 * (1 - eased) * eased * cx + eased ** 2 * x2)
                        by = round((1 - eased) ** 2 * y1 + 2 * (1 - eased) * eased * cy + eased ** 2 * y2)
                        time.sleep(max(0.012, step_sec + random.uniform(-0.006, 0.008)))
                        u2_dev.touch.move(bx, by)
                    if random.random() < 0.18:
                        time.sleep(random.uniform(0.025, 0.065))
                    u2_dev.touch.up(x2, y2)

                await asyncio.to_thread(_bezier_u2)
                return
            except Exception:
                pass

        rc, _, err = await self._adb(
            ["shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms)],
            timeout=14.0,
        )
        if rc != 0:
            raise RuntimeError(f"Android 滑动失败: {err.decode('utf-8', errors='ignore').strip()}")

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
                switched = False
                try:
                    try:
                        u2_dev.set_fastinput_ime(True)
                        switched = True
                    except Exception:
                        switched = False
                    for idx, chunk in enumerate(chunks):
                        u2_dev.send_keys(chunk, clear=False)
                        if idx + 1 < len(chunks):
                            time.sleep(random.uniform(0.18, 0.55) if len(clean) > 36 else random.uniform(0.08, 0.24))
                    if submit:
                        time.sleep(random.uniform(0.14, 0.34))
                        u2_dev.press("enter")
                finally:
                    if switched:
                        try:
                            u2_dev.set_fastinput_ime(False)
                        except Exception:
                            pass

            await asyncio.to_thread(_type_u2)
            return

        # Pure ADB fallback (ASCII direct input; Unicode via ADBKeyboard broadcast or Android clipboard paste)
        for idx, chunk in enumerate(chunks):
            is_ascii = all(32 <= ord(ch) <= 126 for ch in chunk)
            if is_ascii:
                escaped = chunk.replace(" ", "%s")
                for special in ("&", "|", ";", "<", ">", "(", ")", "$", "`", "\\", '"', "'", "*"):
                    escaped = escaped.replace(special, f"\\{special}")
                rc, _, err = await self._adb(["shell", "input", "text", escaped], timeout=14.0)
                if rc != 0:
                    raise RuntimeError(f"Android 文本输入失败: {err.decode('utf-8', errors='ignore').strip()}")
            else:
                b64 = base64.b64encode(chunk.encode("utf-8")).decode("ascii")
                # Try ADBKeyboard broadcast first (no clipboard touch)
                rc_ime, out_ime, _ = await self._adb(
                    ["shell", "am", "broadcast", "-a", "ADB_INPUT_B64", "--es", "msg", b64],
                    timeout=10.0,
                )
                ime_ok = rc_ime == 0 and "result=0" in out_ime.decode("utf-8", errors="ignore").lower()
                if not ime_ok:
                    if allow_pasteboard:
                        quoted = shlex.quote(chunk)
                        rc_cb, _, _ = await self._adb(["shell", f"cmd clipboard set-text {quoted}"], timeout=8.0)
                        if rc_cb == 0:
                            await self._adb(["shell", "input", "keyevent", "279"], timeout=8.0)
                        else:
                            raise RuntimeError("Android 中文输入需安装 uiautomator2（推荐）或 ADBKeyboard 输入法")
                    else:
                        raise RuntimeError("Android 中文输入需安装 uiautomator2（.venv/bin/pip install uiautomator2）以支持 FastInputIME")
            if idx + 1 < len(chunks):
                await asyncio.sleep(random.uniform(0.18, 0.55) if len(clean) > 36 else random.uniform(0.08, 0.24))

        if submit:
            await asyncio.sleep(random.uniform(0.14, 0.34))
            await self._adb(["shell", "input", "keyevent", "66"], timeout=8.0)

    async def launch_app(self, bundle_id: str = XHS_ANDROID_PACKAGE) -> None:
        pkg = bundle_id or self.xhs_app_id
        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                await asyncio.to_thread(u2_dev.app_start, pkg, None, False)
                return
            except Exception:
                pass
        rc, _, err = await self._adb(
            ["shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"],
            timeout=14.0,
        )
        if rc != 0:
            raise RuntimeError(f"Android 启动应用 {pkg} 失败: {err.decode('utf-8', errors='ignore').strip()}")

    async def terminate_app(self, bundle_id: str = XHS_ANDROID_PACKAGE) -> None:
        pkg = bundle_id or self.xhs_app_id
        try:
            rc, _, _ = await self._adb(["shell", "am", "force-stop", pkg], timeout=10.0)
            if rc != 0:
                await self.press_home()
        except Exception:
            await self.press_home()

    async def press_home(self) -> None:
        await self._adb(["shell", "input", "keyevent", "3"], timeout=8.0)

    async def active_app_bundle_id(self) -> str:
        u2_dev = await asyncio.to_thread(self._get_u2_sync)
        if u2_dev is not None:
            try:
                cur = await asyncio.to_thread(u2_dev.app_current)
                pkg = str((cur or {}).get("package") or "").strip()
                if pkg:
                    return pkg
            except Exception:
                pass
        for cmd in (["shell", "dumpsys", "window", "displays"], ["shell", "dumpsys", "activity", "activities"]):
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

        remote_dir = "/sdcard/DCIM/XHSController"
        remote_name = _sanitize_remote_filename(filename, resolved_kind)
        remote_path = f"{remote_dir}/{remote_name}"
        await self._adb(["shell", "mkdir", "-p", remote_dir], timeout=8.0)

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=Path(remote_name).suffix) as tmp:
                tmp.write(media_bytes)
                tmp_path = tmp.name

            push_timeout = 120.0 if resolved_kind == "video" else 35.0
            rc, _, err = await self._adb(["push", tmp_path, remote_path], timeout=push_timeout)
            if rc != 0:
                raise RuntimeError(f"ADB 推送媒体到相册失败: {err.decode('utf-8', errors='ignore').strip()}")

            # Trigger MediaStore indexing so Xiaohongshu's picker sees the newly pushed asset immediately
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
                timeout=10.0,
            )
            # Android 11+ MediaStore ContentProvider scan fallback (best-effort)
            try:
                await self._adb(
                    [
                        "shell",
                        "content",
                        "call",
                        "--uri",
                        "content://media/external/file",
                        "--method",
                        "scan_file",
                        "--arg",
                        remote_path,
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
