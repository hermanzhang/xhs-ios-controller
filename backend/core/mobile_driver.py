from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from backend.config import (
    ANDROID_LAUNCHER_PACKAGES,
    XHS_ANDROID_PACKAGE,
    XHS_APP_IDS,
    XHS_IOS_BUNDLE_ID,
    YOUTUBE_ANDROID_PACKAGE,
    YOUTUBE_APP_IDS,
    YOUTUBE_IOS_BUNDLE_ID,
)


@runtime_checkable
class MobileDriver(Protocol):
    """Platform-agnostic device driver contract implemented by WDAClient (iOS), AndroidDriver, and VirtualDeviceSession."""

    platform: str  # "ios" | "android"
    xhs_app_id: str

    async def is_healthy(self) -> bool: ...
    async def window_size(self) -> tuple[int, int]: ...
    async def screenshot_bytes(self) -> bytes: ...
    async def source_xml(self) -> str: ...
    async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None: ...
    async def swipe_norm(
        self,
        fx: float,
        fy: float,
        tx: float,
        ty: float,
        duration_ms: int | float = 380,
        bezier: bool = True,
    ) -> None: ...
    async def input_text(
        self,
        text: str,
        submit: bool = False,
        *,
        humanize: bool = True,
        allow_pasteboard: bool = False,
    ) -> None: ...
    async def launch_app(self, bundle_id: str = ...) -> None: ...
    async def terminate_app(self, bundle_id: str = ...) -> None: ...
    async def press_home(self) -> None: ...
    async def active_app_bundle_id(self) -> str: ...
    async def save_media_to_photos(
        self, media_bytes: bytes, *, media_type: str = "auto", filename: str = ""
    ) -> None: ...
    async def close(self) -> None: ...


def driver_platform(driver: Any) -> str:
    plat = str(getattr(driver, "platform", "ios") or "ios").strip().lower()
    return "android" if plat == "android" else "ios"


def is_android_driver(driver: Any) -> bool:
    return driver_platform(driver) == "android"


def driver_xhs_app_id(driver: Any) -> str:
    explicit = str(getattr(driver, "xhs_app_id", "") or "").strip()
    if explicit:
        return explicit
    return XHS_ANDROID_PACKAGE if driver_platform(driver) == "android" else XHS_IOS_BUNDLE_ID


def is_xhs_app_id(app_id: str) -> bool:
    return (app_id or "").strip() in XHS_APP_IDS


def driver_youtube_app_id(driver: Any) -> str:
    return YOUTUBE_ANDROID_PACKAGE if driver_platform(driver) == "android" else YOUTUBE_IOS_BUNDLE_ID


def is_youtube_app_id(app_id: str) -> bool:
    return (app_id or "").strip() in YOUTUBE_APP_IDS


def driver_app_id_for_platform(driver: Any, target_platform: str) -> str:
    if (target_platform or "").strip().lower() == "youtube":
        return driver_youtube_app_id(driver)
    return driver_xhs_app_id(driver)


def is_home_launcher_app_id(app_id: str) -> bool:
    low = (app_id or "").strip().lower()
    if not low:
        return False
    if low in ("springboard", "com.apple.springboard") or low in ANDROID_LAUNCHER_PACKAGES:
        return True
    return "launcher" in low or low.endswith(".home")
