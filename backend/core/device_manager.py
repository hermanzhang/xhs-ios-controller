from __future__ import annotations

import asyncio
import importlib.util
import json
import random
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from backend.config import (
    BASE_DIR,
    DEFAULT_PERSONA_PROMPT,
    MJPEG_PORT_BASE,
    WDA_PORT_BASE,
)
from backend.core.android_client import AndroidDriver, find_adb_binary, list_adb_devices
from backend.core.mobile_driver import MobileDriver, driver_xhs_app_id, driver_youtube_app_id
from backend.core.virtual_device import VirtualDeviceSession
from backend.core.wda_client import WDAClient
from backend.database import get_session
from backend.models.orm import Device, RepliedRecord

DeviceDriver = MobileDriver


@dataclass
class ManagedRuntime:
    udid: str
    driver: DeviceDriver
    connection_type: str
    wda_port: int
    mjpeg_port: int
    platform: str = "ios"
    current_action: str = "待机"
    monitor_stage: str = "idle"
    current_scene: str = "待识别"
    last_scan_at: str = ""
    last_scan_summary: str = ""
    forwarder_tasks: list[asyncio.Task[Any]] = field(default_factory=list)
    xcuitest_proc: asyncio.subprocess.Process | None = None
    wda_ready: bool = False
    developer_mode: bool = True


class DeviceManager:
    """Discovers USB iOS (pymobiledevice3) and Android (ADB) devices, manages port pools, and supports virtual demo devices."""

    def __init__(self) -> None:
        self.runtimes: dict[str, ManagedRuntime] = {}
        self.ws_listeners: set[asyncio.Queue[dict[str, Any]]] = set()
        self._scan_task: asyncio.Task[Any] | None = None
        self._running = False
        self._auto_wda_attempted: set[str] = set()
        self._scan_lock = asyncio.Lock()
        self._android_meta_cache: dict[str, dict[str, str]] = {}
        self._diag_cache: tuple[float, dict[str, Any]] | None = None

    def subscribe_events(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self.ws_listeners.add(q)
        return q

    def unsubscribe_events(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self.ws_listeners.discard(q)

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        msg = {"type": event_type, "payload": payload}
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for q in self.ws_listeners:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                stale.append(q)
        for q in stale:
            self.ws_listeners.discard(q)

    async def start(self) -> None:
        self._running = True
        await self.scan_usb_devices()
        self._scan_task = asyncio.create_task(self._usb_watch_loop())

    async def stop(self) -> None:
        self._running = False
        if self._scan_task:
            self._scan_task.cancel()
        for udid in list(self.runtimes):
            await self._teardown_runtime(udid)

    async def _usb_watch_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(4.0)
                await self.scan_usb_devices()
                for udid, rt in list(self.runtimes.items()):
                    if rt.connection_type == "usb" and not rt.wda_ready:
                        if await rt.driver.is_healthy():
                            rt.wda_ready = True
                            rt.current_action = "ADB已就绪" if rt.platform == "android" else "WDA已就绪"
                            await self.broadcast("device_status", {"udid": udid, "wda_ready": True})
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(2.0)

    async def _allocate_ports(self, udid: str) -> tuple[int, int]:
        async with get_session() as db:
            existing = await db.get(Device, udid)
            if existing and existing.wda_port >= WDA_PORT_BASE:
                return existing.wda_port, existing.mjpeg_port

            used_ports = set((await db.execute(select(Device.wda_port))).scalars().all())
            idx = 0
            while (WDA_PORT_BASE + idx) in used_ports:
                idx += 1
            return WDA_PORT_BASE + idx, MJPEG_PORT_BASE + idx

    async def _start_port_forwarders(self, udid: str, wda_port: int, mjpeg_port: int) -> list[asyncio.Task[Any]]:
        from pymobiledevice3.tcp_forwarder import UsbmuxTcpForwarder

        tasks: list[asyncio.Task[Any]] = []
        for local_port, remote_port in ((wda_port, 8100), (mjpeg_port, 9100)):
            async def _run_forward(lp: int = local_port, rp: int = remote_port) -> None:
                while self._running and udid in self.runtimes:
                    forwarder = UsbmuxTcpForwarder(serial=udid, dst_port=rp, src_port=lp)
                    try:
                        await forwarder.start()
                    except asyncio.CancelledError:
                        break
                    except Exception:
                        await asyncio.sleep(2.0)

            tasks.append(asyncio.create_task(_run_forward()))
        return tasks

    async def scan_usb_devices(self) -> list[str]:
        async with self._scan_lock:
            return await self._scan_usb_devices_locked()

    async def _scan_usb_devices_locked(self) -> list[str]:
        usb_devices: list[dict[str, Any]] = []
        ios_scan_ok = False
        adb_scan_ok = False

        # 1. Discover iOS USB devices via pymobiledevice3/usbmux
        try:
            from pymobiledevice3 import lockdown, usbmux

            mux_list = await usbmux.list_devices()
            ios_scan_ok = True
            for dev in mux_list:
                if getattr(dev, "connection_type", "") != "USB":
                    continue
                udid = dev.serial
                info: dict[str, Any] = {}
                dev_mode = True
                try:
                    ld = await lockdown.create_using_usbmux(serial=udid)
                    try:
                        info = ld.short_info or {}
                        dev_mode = bool(await ld.get_developer_mode_status())
                    finally:
                        await ld.close()
                except Exception:
                    info = {}
                usb_devices.append(
                    {
                        "udid": udid,
                        "name": str(info.get("DeviceName", f"iPhone-{udid[:6]}")),
                        "ios_version": str(info.get("ProductVersion", "18.x")),
                        "model": str(info.get("ProductType", "iPhone")),
                        "platform": "ios",
                        "state": "device",
                        "developer_mode": dev_mode,
                    }
                )
        except Exception:
            ios_scan_ok = False

        # 2. Discover Android USB/ADB devices via adb (returns None on transient ADB failure -> do not tear down!)
        try:
            try:
                adb_list = await list_adb_devices(known_meta=self._android_meta_cache)
            except TypeError:
                adb_list = await list_adb_devices()
            if adb_list is not None:
                adb_scan_ok = True
                seen_udids = {d["udid"] for d in usb_devices}
                for adev in adb_list:
                    if adev["udid"] in seen_udids:
                        continue
                    if adev.get("state") == "device" and adev.get("ios_version") not in ("", "Android"):
                        self._android_meta_cache[adev["udid"]] = {
                            "name": str(adev.get("name") or ""),
                            "model": str(adev.get("model") or ""),
                            "ios_version": str(adev.get("ios_version") or ""),
                            "hw_serial": str(adev.get("hw_serial") or adev["udid"]),
                        }
                    usb_devices.append(
                        {
                            "udid": adev["udid"],
                            "name": adev["name"],
                            "ios_version": adev["ios_version"],
                            "model": adev["model"],
                            "platform": "android",
                            "state": adev.get("state", "device"),
                            "developer_mode": True,
                        }
                    )
        except Exception:
            adb_scan_ok = False

        online_usb_udids = {d["udid"] for d in usb_devices}

        # Mark disconnected USB devices offline (only for platforms whose scan actually succeeded!)
        for udid, rt in list(self.runtimes.items()):
            if rt.connection_type != "usb":
                continue
            if rt.platform == "android" and not adb_scan_ok:
                continue
            if rt.platform == "ios" and not ios_scan_ok:
                continue
            if udid not in online_usb_udids:
                self._android_meta_cache.pop(udid, None)
                await self._teardown_runtime(udid)
                async with get_session() as db:
                    dev_row = await db.get(Device, udid)
                    if dev_row:
                        dev_row.status = "offline"
                        await db.commit()
                await self.broadcast("device_status", {"udid": udid, "status": "offline"})

        # Register / attach newly discovered USB devices & sync live state transitions on existing Android runtimes
        for item in usb_devices:
            udid = item["udid"]
            platform = str(item.get("platform") or "ios").lower()
            adb_state = str(item.get("state") or "device")

            if udid in self.runtimes:
                rt_existing = self.runtimes[udid]
                if platform == "android" and rt_existing.platform == "android":
                    was_ready = rt_existing.wda_ready
                    if adb_state != "device":
                        rt_existing.wda_ready = False
                        rt_existing.current_action = (
                            "请在手机上点击「允许 USB 调试」"
                            if adb_state == "unauthorized"
                            else f"Android 设备状态异常 ({adb_state})"
                        )
                        if isinstance(rt_existing.driver, AndroidDriver):
                            rt_existing.driver.reset_u2_connection()
                        if adb_state in ("offline", "recovery", "sideload"):
                            async with get_session() as db:
                                row = await db.get(Device, udid)
                                if row and row.status != "offline":
                                    row.status = "offline"
                                    await db.commit()
                        if was_ready:
                            await self.broadcast(
                                "device_status",
                                {"udid": udid, "platform": "android", "wda_ready": False},
                            )
                    else:
                        # Refresh DB metadata when transitioning unauthorized/offline -> device!
                        now_ready = was_ready or await rt_existing.driver.is_healthy()
                        rt_existing.wda_ready = now_ready
                        if now_ready and not was_ready:
                            rt_existing.current_action = "ADB已就绪"
                            async with get_session() as db:
                                row = await db.get(Device, udid)
                                if row:
                                    if item["name"] and item["name"] != "Android":
                                        row.name = item["name"]
                                        if not row.alias or row.alias == "Android":
                                            row.alias = item["name"]
                                    if item["model"] and item["model"] != "Android":
                                        row.model = item["model"]
                                    if item["ios_version"] and item["ios_version"] != "Android":
                                        row.ios_version = item["ios_version"]
                                    if row.status == "offline":
                                        row.status = "online"
                                    await db.commit()
                            await self.broadcast(
                                "device_status",
                                {"udid": udid, "platform": "android", "status": "online", "wda_ready": True},
                            )
                continue

            if platform == "android":
                wda_port, mjpeg_port = 0, 0
            else:
                wda_port, mjpeg_port = await self._allocate_ports(udid)

            initial_db_status = "offline" if (platform == "android" and adb_state in ("offline", "recovery", "sideload")) else "online"
            async with get_session() as db:
                row = await db.get(Device, udid)
                if row is None:
                    row = Device(
                        udid=udid,
                        name=item["name"],
                        alias=item["name"],
                        platform=platform,
                        ios_version=item["ios_version"],
                        model=item["model"],
                        connection_type="usb",
                        wda_port=wda_port,
                        mjpeg_port=mjpeg_port,
                        status=initial_db_status,
                        persona_prompt=DEFAULT_PERSONA_PROMPT,
                    )
                    db.add(row)
                else:
                    # Never clobber real saved model/OS metadata with placeholder "Android" during unauthorized reconnects
                    if platform != "android" or adb_state == "device":
                        row.name = item["name"]
                        row.ios_version = item["ios_version"]
                        row.model = item["model"]
                    row.platform = platform
                    row.connection_type = "usb"
                    row.wda_port = wda_port
                    row.mjpeg_port = mjpeg_port
                    if row.status == "offline" and initial_db_status == "online":
                        row.status = "online"
                    elif initial_db_status == "offline":
                        row.status = "offline"
                await db.commit()

            if platform == "android":
                android_driver = AndroidDriver(serial=udid)
                rt = ManagedRuntime(
                    udid=udid,
                    driver=android_driver,
                    connection_type="usb",
                    wda_port=0,
                    mjpeg_port=0,
                    platform="android",
                    developer_mode=True,
                )
                self.runtimes[udid] = rt
                if adb_state == "unauthorized":
                    rt.wda_ready = False
                    rt.current_action = "请在手机上点击「允许 USB 调试」"
                elif adb_state != "device":
                    rt.wda_ready = False
                    rt.current_action = f"Android 设备状态异常 ({adb_state})"
                else:
                    rt.wda_ready = await android_driver.is_healthy()
                    rt.current_action = "ADB已就绪" if rt.wda_ready else "Android设备待连接"
                await self.broadcast(
                    "device_status",
                    {"udid": udid, "platform": "android", "status": initial_db_status, "wda_ready": rt.wda_ready},
                )
                continue

            client = WDAClient(wda_port=wda_port, mjpeg_port=mjpeg_port)
            rt = ManagedRuntime(
                udid=udid,
                driver=client,
                connection_type="usb",
                wda_port=wda_port,
                mjpeg_port=mjpeg_port,
                platform="ios",
                developer_mode=bool(item.get("developer_mode", True)),
            )
            self.runtimes[udid] = rt
            rt.forwarder_tasks = await self._start_port_forwarders(udid, wda_port, mjpeg_port)
            await asyncio.sleep(0.35)
            rt.wda_ready = await client.is_healthy()
            if not rt.developer_mode:
                rt.current_action = "请开启iPhone开发者模式"
            else:
                rt.current_action = "WDA已就绪" if rt.wda_ready else "已插线·待安装/启动WDA"
            await self.broadcast(
                "device_status",
                {"udid": udid, "platform": "ios", "status": "online", "wda_ready": rt.wda_ready},
            )
            if not rt.wda_ready and rt.developer_mode and udid not in self._auto_wda_attempted:
                self._auto_wda_attempted.add(udid)
                asyncio.create_task(self.launch_wda_for_device(udid))

        return [d["udid"] for d in usb_devices]

    async def launch_wda_for_device(self, udid: str) -> tuple[bool, str]:
        rt = self.runtimes.get(udid)
        if rt is None:
            return False, "设备未在线"
        if rt.connection_type == "virtual":
            rt.wda_ready = True
            return True, "模拟设备无需启动 WDA"
        if rt.platform == "android":
            if isinstance(rt.driver, AndroidDriver):
                rt.driver.reset_u2_connection()
                if not await rt.driver.is_healthy():
                    await rt.driver.reconnect_adb()
            if await rt.driver.is_healthy():
                rt.wda_ready = True
                rt.current_action = "ADB已就绪"
                await self.broadcast("device_status", {"udid": udid, "platform": "android", "wda_ready": True})
                return True, "Android ADB 连接已就绪"
            rt.wda_ready = False
            rt.current_action = "请检查 Android USB 调试授权"
            if not find_adb_binary():
                return False, "本机未检测到 adb，请先运行 `brew install android-platform-tools`"
            return False, "Android 设备未就绪，请检查数据线并确认在手机上点击「允许 USB 调试」"

        if await rt.driver.is_healthy():
            rt.wda_ready = True
            rt.current_action = "WDA已就绪"
            return True, "WDA 服务已在运行"

        # Find installed WebDriverAgentRunner bundle ID via pymobiledevice3
        py_bin = sys.executable
        runner_bundle: str | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                py_bin,
                "-m",
                "pymobiledevice3",
                "apps",
                "list",
                "--udid",
                udid,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
            if proc.returncode == 0 and out:
                apps = json.loads(out.decode("utf-8", errors="ignore"))
                if isinstance(apps, dict):
                    for bid in apps:
                        low = bid.lower()
                        if "webdriveragent" in low or (low.endswith(".xctrunner") and not low.startswith("com.apple.")):
                            runner_bundle = bid
                            break
        except Exception:
            pass

        if not runner_bundle:
            rt.current_action = "尚未安装 WDA（需 Xcode 签名安装一次）"
            return False, (
                "手机上尚未安装 WebDriverAgentRunner。请先在 Mac 打开 "
                "vendor/WebDriverAgent/WebDriverAgent.xcodeproj，登录 Apple ID 给 "
                "WebDriverAgentRunner 签名并按 Cmd+U 安装到手机一次。"
            )

        # Spawn pymobiledevice3 xcuitest (uses --userspace iOS 17/18 tunnel automatically, no root required)
        if rt.xcuitest_proc and rt.xcuitest_proc.returncode is None:
            rt.xcuitest_proc.terminate()

        rt.current_action = f"正在拉起 {runner_bundle}"
        rt.xcuitest_proc = await asyncio.create_subprocess_exec(
            py_bin,
            "-m",
            "pymobiledevice3",
            "developer",
            "dvt",
            "xcuitest",
            "--udid",
            udid,
            runner_bundle,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # Poll WDA health up to 12 seconds
        for _ in range(12):
            await asyncio.sleep(1.0)
            if await rt.driver.is_healthy():
                rt.wda_ready = True
                rt.current_action = "WDA已就绪"
                await self.broadcast("device_status", {"udid": udid, "wda_ready": True})
                return True, f"成功拉起 WDA ({runner_bundle})"
            if rt.xcuitest_proc.returncode is not None:
                err_bytes = await rt.xcuitest_proc.stderr.read() if rt.xcuitest_proc.stderr else b""
                err_msg = err_bytes.decode("utf-8", errors="ignore")[-300:]
                return False, f"WDA 启动退出，请检查是否已安装签名或开启开发者模式：{err_msg}"

        return False, "等待 WDA 就绪超时，请确认手机已解锁并信任电脑且安装了 WebDriverAgentRunner"

    async def spawn_virtual_device(self, alias: str = "演示虚拟机-AI穿搭", platform: str = "ios") -> str:
        norm_platform = "android" if str(platform or "").lower() == "android" else "ios"
        prefix = "DEMO-ANDROID" if norm_platform == "android" else "DEMO-IOS18"
        idx = 1
        while f"{prefix}-{idx:02d}" in self.runtimes:
            idx += 1
        udid = f"{prefix}-{idx:02d}"
        wda_port, mjpeg_port = (0, 0) if norm_platform == "android" else await self._allocate_ports(udid)
        session = VirtualDeviceSession(udid=udid, alias=alias, platform=norm_platform)

        async with get_session() as db:
            row = await db.get(Device, udid)
            if row is None:
                row = Device(
                    udid=udid,
                    name="Pixel 8 Pro (模拟演示)" if norm_platform == "android" else "iPhone 16 Pro (模拟演示)",
                    alias=f"{alias}-{idx}",
                    xhs_account="AI穿搭灵感日记",
                    platform=norm_platform,
                    ios_version="Android 14" if norm_platform == "android" else "18.2",
                    model="Pixel 8 Pro" if norm_platform == "android" else "iPhone17,1",
                    connection_type="virtual",
                    wda_port=wda_port,
                    mjpeg_port=mjpeg_port,
                    status="online",
                    persona_prompt=DEFAULT_PERSONA_PROMPT,
                )
                db.add(row)
            else:
                row.platform = norm_platform
                row.status = "online"
            await db.commit()

        self.runtimes[udid] = ManagedRuntime(
            udid=udid,
            driver=session,
            connection_type="virtual",
            wda_port=wda_port,
            mjpeg_port=mjpeg_port,
            platform=norm_platform,
            wda_ready=True,
            current_action="演示机在线",
        )
        await self.broadcast(
            "device_status",
            {"udid": udid, "platform": norm_platform, "status": "online", "wda_ready": True},
        )
        return udid

    async def remove_virtual_device(self, udid: str) -> None:
        rt = self.runtimes.get(udid)
        if rt and rt.connection_type == "virtual":
            await self._teardown_runtime(udid)
            async with get_session() as db:
                row = await db.get(Device, udid)
                if row:
                    await db.delete(row)
                    await db.commit()

    async def _teardown_runtime(self, udid: str) -> None:
        self._auto_wda_attempted.discard(udid)
        rt = self.runtimes.pop(udid, None)
        if not rt:
            return
        for t in rt.forwarder_tasks:
            t.cancel()
        if rt.xcuitest_proc and rt.xcuitest_proc.returncode is None:
            rt.xcuitest_proc.terminate()
        if isinstance(rt.driver, (WDAClient, AndroidDriver)) or hasattr(rt.driver, "close"):
            try:
                await rt.driver.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    def get_runtime(self, udid: str) -> ManagedRuntime | None:
        return self.runtimes.get(udid)

    async def list_devices_with_stats(self) -> list[dict[str, Any]]:
        from datetime import datetime, timezone

        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        async with get_session() as db:
            devices = (await db.execute(select(Device).order_by(Device.created_at.asc()))).scalars().all()
            counts_rows = (
                await db.execute(
                    select(RepliedRecord.device_udid, func.count(RepliedRecord.id))
                    .where(RepliedRecord.status == "sent", RepliedRecord.created_at >= today_start)
                    .group_by(RepliedRecord.device_udid)
                )
            ).all()
            today_map = {udid: cnt for udid, cnt in counts_rows}

        result: list[dict[str, Any]] = []
        for d in devices:
            rt = self.runtimes.get(d.udid)
            status = d.status if rt is not None else "offline"
            result.append(
                {
                    "udid": d.udid,
                    "name": d.name,
                    "alias": d.alias or d.name,
                    "xhs_account": d.xhs_account,
                    "group_name": d.group_name,
                    "platform": d.platform or (rt.platform if rt else "ios"),
                    "ios_version": d.ios_version,
                    "model": d.model,
                    "connection_type": d.connection_type,
                    "wda_port": d.wda_port,
                    "mjpeg_port": d.mjpeg_port,
                    "status": status,
                    "worker_mode": d.worker_mode,
                    "reply_depth": d.reply_depth,
                    "auto_like": d.auto_like,
                    "active_start": d.active_start,
                    "active_end": d.active_end,
                    "persona_prompt": d.persona_prompt,
                    "last_error": d.last_error,
                    "reply_cooldown_until": d.reply_cooldown_until.isoformat() if d.reply_cooldown_until else None,
                    "today_replies": today_map.get(d.udid, 0),
                    "current_action": rt.current_action if rt else "离线",
                    "monitor_stage": rt.monitor_stage if rt else "offline",
                    "current_scene": rt.current_scene if rt else "离线",
                    "last_scan_at": rt.last_scan_at if rt else "",
                    "last_scan_summary": rt.last_scan_summary if rt else "",
                    "wda_ready": rt.wda_ready if rt else False,
                    "developer_mode": rt.developer_mode if rt else True,
                }
            )
        return result

    async def execute_group_action(
        self,
        *,
        udids: list[str],
        action: str,
        x: float | None = None,
        y: float | None = None,
        jitter: bool = True,
    ) -> dict[str, str]:
        results: dict[str, str] = {}

        async def _run_one(udid: str) -> None:
            rt = self.runtimes.get(udid)
            if not rt:
                results[udid] = "离线"
                return
            if jitter:
                await asyncio.sleep(random.uniform(0.05, 0.45))
            try:
                if action == "tap" and x is not None and y is not None:
                    await rt.driver.tap_norm(x, y, jitter=jitter)
                elif action == "swipe_up":
                    await rt.driver.swipe_norm(0.5, 0.72, 0.5, 0.28, duration_ms=360, bezier=True)
                elif action == "swipe_down":
                    await rt.driver.swipe_norm(0.5, 0.30, 0.5, 0.76, duration_ms=360, bezier=True)
                elif action == "launch_xhs":
                    await rt.driver.launch_app(driver_xhs_app_id(rt.driver))
                elif action == "launch_youtube":
                    await rt.driver.launch_app(driver_youtube_app_id(rt.driver))
                elif action == "home":
                    await rt.driver.press_home()
                results[udid] = "ok"
            except Exception as exc:
                results[udid] = f"error: {exc}"

        await asyncio.gather(*(_run_one(u) for u in udids))
        return results

    def environment_diagnostics(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._diag_cache and (now - self._diag_cache[0]) <= 30.0:
            return self._diag_cache[1]
        xcode_app = Path("/Applications/Xcode.app").exists()
        wda_dir = (BASE_DIR / "vendor" / "WebDriverAgent").exists()
        try:
            res = subprocess.run(
                ["security", "find-identity", "-v", "-p", "codesigning"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            has_signing_identity = "0 valid identities found" not in res.stdout
        except Exception:
            has_signing_identity = False

        data = {
            "xcode_installed": xcode_app,
            "wda_cloned": wda_dir,
            "has_signing_identity": has_signing_identity,
            "ocr_ready": (BASE_DIR / "backend" / "tools" / "vision_ocr").exists(),
            "adb_installed": find_adb_binary() is not None,
            "uiautomator2_installed": importlib.util.find_spec("uiautomator2") is not None,
        }
        self._diag_cache = (now, data)
        return data
