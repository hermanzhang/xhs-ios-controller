from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = BASE_DIR / "backend"
FRONTEND_DIST_DIR = BASE_DIR / "frontend" / "dist"
DATA_DIR = BASE_DIR / "data"
SCREENSHOT_DIR = DATA_DIR / "screenshots"
PUBLISH_MEDIA_DIR = DATA_DIR / "publish_media"
WDA_DIR = BASE_DIR / "vendor" / "WebDriverAgent"
OCR_BINARY = BACKEND_DIR / "tools" / "vision_ocr"

DATA_DIR.mkdir(parents=True, exist_ok=True)
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
PUBLISH_MEDIA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "xhs_controller.db"
DATABASE_URL = f"sqlite+aiosqlite:///{DB_PATH}"

SERVER_HOST = os.getenv("XHS_HOST", "127.0.0.1")
SERVER_PORT = int(os.getenv("XHS_PORT", "8765"))

WDA_PORT_BASE = 8100
MJPEG_PORT_BASE = 9100
MAX_MANAGED_DEVICES = 30

XHS_IOS_BUNDLE_ID = "com.xingin.discover"
XHS_ANDROID_PACKAGE = "com.xingin.xhs"
XHS_BUNDLE_ID = XHS_IOS_BUNDLE_ID
XHS_APP_IDS = frozenset({XHS_IOS_BUNDLE_ID, XHS_ANDROID_PACKAGE})
YOUTUBE_IOS_BUNDLE_ID = "com.google.ios.youtube"
YOUTUBE_ANDROID_PACKAGE = "com.google.android.youtube"
YOUTUBE_APP_IDS = frozenset({YOUTUBE_IOS_BUNDLE_ID, YOUTUBE_ANDROID_PACKAGE})
ANDROID_LAUNCHER_PACKAGES = frozenset(
    {
        "com.android.launcher",
        "com.android.launcher2",
        "com.android.launcher3",
        "com.android.quickstep",
        "com.google.android.apps.nexuslauncher",
        "com.miui.home",
        "com.huawei.android.launcher",
        "com.hihonor.android.launcher",
        "com.oppo.launcher",
        "com.coloros.launcher",
        "com.bbk.launcher2",
        "com.vivo.launcher",
        "com.sec.android.app.launcher",
        "com.oneplus.launcher",
        "net.oneplus.launcher",
        "com.meizu.flyme.launcher",
        "app.lawnchair",
    }
)

DEFAULT_SPINTAX_VARS = {
    "call": "宝子|姐妹|集美|亲",
    "emoji": "✨|🌸|💕|🤍|🫶",
    "ending": "呀|哦|啦~|呀~",
    "guide": "主页橱窗|主页合集|个人主页",
}

DEFAULT_PERSONA_PROMPT = (
    "你是一位热情真诚的小红书 AI 穿搭博主助手，说话自然接地气，像真实女生分享日常一样回复粉丝评论。"
    "回复控制在 15~45 个字之间，礼貌、有亲和力，不要用生硬的客服腔或广告违禁词。"
)
