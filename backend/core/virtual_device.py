from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import Literal

from PIL import Image, ImageDraw, ImageFont

from backend.config import XHS_ANDROID_PACKAGE, XHS_IOS_BUNDLE_ID

ScreenScene = Literal[
    "XHS_MESSAGES_LIST",
    "XHS_COMMENT_NOTIFICATIONS",
    "XHS_NOTE_DETAIL",
    "XHS_DM_LIST",
    "XHS_DM_CHAT",
    "XHS_HOME_FEED",
    "XHS_SEARCH_RESULTS",
    "XHS_PROFILE",
    "XHS_CREATOR_PROFILE",
    "XHS_CAPTCHA_BLOCK",
]


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


@dataclass
class VirtualComment:
    user: str
    text: str
    replied_by_me: str = ""
    liked: bool = False


@dataclass
class VirtualDeviceSession:
    """In-memory iPhone simulator screen for offline UI verification and demo runs."""

    udid: str
    alias: str = "演示虚拟机-AI穿搭"
    platform: str = "ios"
    scene: ScreenScene = "XHS_MESSAGES_LIST"
    note_title: str = "秋日美拉德风衣AI穿搭灵感"
    pending_input: str = ""
    unread_comments: int = 3
    unread_dm: int = 1
    comments: list[VirtualComment] = field(
        default_factory=lambda: [
            VirtualComment(user="栗子汽水", text="这件风衣好好看！求链接姐妹"),
            VirtualComment(user="奶盐芝士", text="请问这是用什么AI软件生成的呀"),
            VirtualComment(user="小熊软糖", text="显高又气质绝了，160能穿吗"),
        ]
    )
    active_comment_idx: int = 0
    dm_messages: list[tuple[str, str]] = field(
        default_factory=lambda: [("粉丝-小桃", "姐妹你好，刚看到笔记想领美拉德风衣链接")]
    )
    width: int = 390
    height: int = 844
    pushed_media_count: int = 0
    last_pushed_media_type: str = "photo"
    published_notes: list[dict[str, str]] = field(default_factory=list)
    prev_scene: ScreenScene = "XHS_COMMENT_NOTIFICATIONS"
    search_query: str = ""
    browse_gallery_index: int = 1
    browse_scroll_count: int = 0
    feed_scroll_count: int = 0
    feed_tab: str = "发现"
    home_category: str = "穿搭"
    search_tab: str = "全部"
    active_creator: str = "麦麦穿搭"
    scene_stack: list[ScreenScene] = field(default_factory=list)
    browsed_notes: list[dict[str, object]] = field(default_factory=list)
    cold_closed: bool = False
    app_launch_count: int = 0
    pasteboard_writes: int = 0
    sim_force_ad_first_screen: bool = False
    sim_extra_category: str = ""
    sim_category_bar_scrolled: bool = False
    sim_drift_once_to_wrong_page: bool = False

    @property
    def xhs_app_id(self) -> str:
        return XHS_ANDROID_PACKAGE if self.platform == "android" else XHS_IOS_BUNDLE_ID

    async def close(self) -> None:
        return None

    async def active_app_bundle_id(self) -> str:
        return "" if self.cold_closed else self.xhs_app_id

    async def is_healthy(self) -> bool:
        return True

    async def window_size(self) -> tuple[int, int]:
        return (self.width, self.height)

    async def source_xml(self) -> str:
        return f'<XCUIElementTypeApplication name="小红书" scene="{self.scene}" />'

    async def launch_app(self, bundle_id: str = "") -> None:
        self.app_launch_count += 1
        self.cold_closed = False
        self.scene = "XHS_MESSAGES_LIST"

    async def terminate_app(self, bundle_id: str = "") -> None:
        self.cold_closed = True
        self.feed_scroll_count = 0
        self.scene = "XHS_MESSAGES_LIST"

    async def press_home(self) -> None:
        self.scene = "XHS_MESSAGES_LIST"

    async def tap_norm(self, nx: float, ny: float, jitter: bool = True) -> None:
        if self.scene == "XHS_CAPTCHA_BLOCK":
            # User manually interacts on screen wall to pass simulated gate
            if ny > 0.50:
                self.scene = "XHS_MESSAGES_LIST"
            return

        if self.scene == "XHS_MESSAGES_LIST":
            if ny >= 0.89:
                if nx <= 0.25:
                    self.scene = "XHS_HOME_FEED"
                elif nx >= 0.78:
                    self.scene = "XHS_PROFILE"
                return
            if 0.16 <= ny <= 0.30:
                if nx < 0.35:
                    return
                if nx > 0.65:
                    self.scene = "XHS_COMMENT_NOTIFICATIONS"
                    return
            if ny >= 0.34:
                self.scene = "XHS_DM_CHAT"
                return
        elif self.scene == "XHS_HOME_FEED":
            if ny >= 0.89:
                if 0.55 <= nx <= 0.78:
                    self.scene = "XHS_MESSAGES_LIST"
                elif nx >= 0.78:
                    self.scene = "XHS_PROFILE"
                return
            if ny <= 0.14:
                if nx >= 0.80:
                    self.search_query = ""
                    self.scene = "XHS_SEARCH_RESULTS"
                elif 0.18 <= nx <= 0.34:
                    self.feed_tab = "关注"
                elif 0.35 <= nx <= 0.56:
                    self.feed_tab = "发现"
                elif 0.57 <= nx <= 0.78:
                    self.feed_tab = "附近"
                return
            if 0.14 < ny <= 0.21:
                cat_slots = [("穿搭", 0.04, 0.24), ("美妆", 0.25, 0.45), ("日常", 0.46, 0.68), (self.sim_extra_category if (self.sim_category_bar_scrolled and self.sim_extra_category) else "家居", 0.69, 0.94)]
                for cat_label, lo, hi in cat_slots:
                    if lo <= nx <= hi:
                        self.home_category = cat_label
                        return
            if 0.21 <= ny <= 0.86:
                if self.sim_drift_once_to_wrong_page:
                    self.sim_drift_once_to_wrong_page = False
                    self.scene = "XHS_PROFILE"
                    return
                creators = ("麦麦穿搭", "栗子极简衣橱", "小梨显瘦日记", "法式松弛感")
                topics = ("早秋温柔针织搭配", "小个子大衣显高术", "氛围感美拉德叠穿", "通勤风衣平价合集")
                idx = (self.feed_scroll_count + (1 if nx >= 0.5 else 0)) % len(creators)
                self.active_creator = creators[idx]
                self.note_title = f"[{self.home_category or self.feed_tab}] {topics[idx]}"
                self.scene_stack.append("XHS_HOME_FEED")
                self.prev_scene = "XHS_HOME_FEED"
                self.browse_gallery_index = 1
                self.browse_scroll_count = 0
                self.scene = "XHS_NOTE_DETAIL"
                return
        elif self.scene == "XHS_SEARCH_RESULTS":
            if ny < 0.14 and nx < 0.15:
                self.scene = "XHS_HOME_FEED"
                return
            if 0.10 <= ny <= 0.18:
                for tab_label, lo, hi in (("全部", 0.02, 0.20), ("图文", 0.21, 0.38), ("视频", 0.39, 0.56), ("最新", 0.57, 0.75), ("最热", 0.76, 0.96)):
                    if lo <= nx <= hi:
                        self.search_tab = tab_label
                        return
            if 0.18 < ny <= 0.86:
                if self.sim_drift_once_to_wrong_page:
                    self.sim_drift_once_to_wrong_page = False
                    self.scene = "XHS_PROFILE"
                    return
                self.active_creator = "穿搭研究所"
                self.note_title = f"{self.search_query or 'AI穿搭'}实穿分享"
                self.scene_stack.append("XHS_SEARCH_RESULTS")
                self.prev_scene = "XHS_SEARCH_RESULTS"
                self.browse_gallery_index = 1
                self.browse_scroll_count = 0
                self.scene = "XHS_NOTE_DETAIL"
                return
        elif self.scene == "XHS_CREATOR_PROFILE":
            if ny < 0.12 and nx < 0.20:
                self.scene = self.scene_stack.pop() if self.scene_stack else "XHS_NOTE_DETAIL"
                return
            if 0.45 <= ny <= 0.86:
                self.note_title = f"{self.active_creator}的另一篇热门穿搭"
                self.scene_stack.append("XHS_CREATOR_PROFILE")
                self.prev_scene = "XHS_CREATOR_PROFILE"
                self.browse_gallery_index = 1
                self.browse_scroll_count = 0
                self.scene = "XHS_NOTE_DETAIL"
                return
        elif self.scene == "XHS_PROFILE":
            if ny >= 0.89:
                if nx <= 0.25:
                    self.scene = "XHS_HOME_FEED"
                elif 0.55 <= nx <= 0.78:
                    self.scene = "XHS_MESSAGES_LIST"
                return
            if 0.45 <= ny <= 0.86:
                self.scene_stack.append("XHS_PROFILE")
                self.prev_scene = "XHS_PROFILE"
                self.browse_gallery_index = 1
                self.browse_scroll_count = 0
                self.scene = "XHS_NOTE_DETAIL"
                return
        elif self.scene == "XHS_COMMENT_NOTIFICATIONS":
            if ny < 0.12 and nx < 0.2:
                self.scene = "XHS_MESSAGES_LIST"
                return
            if 0.16 <= ny <= 0.75:
                idx = min(len(self.comments) - 1, max(0, int((ny - 0.16) / 0.16)))
                self.active_comment_idx = idx
                self.scene_stack.append("XHS_COMMENT_NOTIFICATIONS")
                self.prev_scene = "XHS_COMMENT_NOTIFICATIONS"
                self.scene = "XHS_NOTE_DETAIL"
                return
        elif self.scene == "XHS_NOTE_DETAIL":
            if ny < 0.12 and nx < 0.2:
                self.scene = self.scene_stack.pop() if self.scene_stack else self.prev_scene
                return
            if ny < 0.12 and 0.20 <= nx <= 0.72:
                self.scene_stack.append("XHS_NOTE_DETAIL")
                self.scene = "XHS_CREATOR_PROFILE"
                return
            if nx > 0.75 and 0.56 <= ny <= 0.66:
                self.comments[self.active_comment_idx].liked = True
                return
            if nx > 0.78 and ny >= 0.85 and self.pending_input:
                self.comments[self.active_comment_idx].replied_by_me = self.pending_input
                self.pending_input = ""
                self.unread_comments = max(0, self.unread_comments - 1)
                return
        elif self.scene == "XHS_DM_CHAT":
            if ny < 0.12 and nx < 0.2:
                self.scene = "XHS_MESSAGES_LIST"
                return
            if nx > 0.78 and ny >= 0.85 and self.pending_input:
                self.dm_messages.append(("我", self.pending_input))
                self.pending_input = ""
                self.unread_dm = 0

    async def swipe_norm(
        self, fx: float, fy: float, tx: float, ty: float, duration_ms: int | float = 380, bezier: bool = True
    ) -> None:
        if self.scene == "XHS_CAPTCHA_BLOCK" and abs(tx - fx) > 0.2:
            self.scene = "XHS_MESSAGES_LIST"
            return
        if self.scene == "XHS_NOTE_DETAIL":
            if abs(tx - fx) > 0.25 and fy < 0.55:
                self.browse_gallery_index += 1
            elif fy - ty > 0.20:
                self.browse_scroll_count += 1
        elif self.scene in ("XHS_HOME_FEED", "XHS_SEARCH_RESULTS", "XHS_CREATOR_PROFILE"):
            if self.scene == "XHS_HOME_FEED" and abs(tx - fx) > 0.25 and 0.09 <= fy <= 0.22:
                self.sim_category_bar_scrolled = True
            elif fy - ty > 0.15:
                self.feed_scroll_count += 1

    async def input_text(
        self, text: str, submit: bool = False, *, humanize: bool = True, allow_pasteboard: bool = False
    ) -> None:
        if allow_pasteboard:
            self.pasteboard_writes += 1
        self.pending_input = text
        if self.scene == "XHS_SEARCH_RESULTS":
            self.search_query = text.strip()
            self.pending_input = ""
            return
        if submit and self.scene == "XHS_NOTE_DETAIL":
            self.comments[self.active_comment_idx].replied_by_me = text
            self.pending_input = ""
            self.unread_comments = max(0, self.unread_comments - 1)
        elif submit and self.scene == "XHS_DM_CHAT":
            self.dm_messages.append(("我", text))
            self.pending_input = ""
            self.unread_dm = 0

    def trigger_captcha_demo(self) -> None:
        self.scene = "XHS_CAPTCHA_BLOCK"

    def reset_demo_unread(self) -> None:
        for item in self.comments:
            item.replied_by_me = ""
            item.liked = False
        self.unread_comments = len(self.comments)
        self.unread_dm = 1
        self.scene = "XHS_MESSAGES_LIST"

    async def save_media_to_photos(
        self, media_bytes: bytes, *, media_type: str = "auto", filename: str = ""
    ) -> None:
        self.pushed_media_count += 1
        if media_type in ("photo", "video"):
            self.last_pushed_media_type = media_type
        elif filename.lower().endswith((".mp4", ".mov", ".m4v")) or (len(media_bytes) >= 12 and media_bytes[4:8] == b"ftyp"):
            self.last_pushed_media_type = "video"
        else:
            self.last_pushed_media_type = "photo"

    def publish_note(
        self,
        title: str,
        full_content: str,
        image_count: int,
        mode: str = "publish",
        mark_ai_content: bool = True,
        *,
        target_platform: str = "xiaohongshu",
        youtube_visibility: str = "public",
    ) -> None:
        self.note_title = title
        self.published_notes.append(
            {
                "platform": target_platform,
                "title": title,
                "content": full_content,
                "images": str(image_count),
                "mode": mode,
                "visibility": youtube_visibility if target_platform == "youtube" else "",
                "ai_declared": "true" if mark_ai_content else "false",
            }
        )
        self.scene = "XHS_MESSAGES_LIST"

    async def screenshot_bytes(self) -> bytes:
        img = Image.new("RGB", (self.width, self.height), (250, 250, 252))
        draw = ImageDraw.Draw(img)
        f_title = _load_font(20)
        f_body = _load_font(15)
        f_small = _load_font(12)

        # Status bar
        draw.rectangle([0, 0, self.width, 44], fill=(255, 255, 255))
        draw.text((20, 14), "15:24", fill=(20, 20, 20), font=f_small)
        draw.text((285, 14), "5G  98%", fill=(20, 20, 20), font=f_small)

        # Nav bar
        draw.rectangle([0, 44, self.width, 94], fill=(255, 255, 255))
        draw.line([0, 94, self.width, 94], fill=(235, 235, 240), width=1)

        if self.scene == "XHS_MESSAGES_LIST":
            draw.text((168, 58), "消息", fill=(25, 25, 25), font=f_title)
            # Three shortcut boxes
            cards = [
                (22, "赞和收藏", (255, 235, 238), 0),
                (140, "新增关注", (232, 244, 255), 0),
                (258, "评论和@", (232, 250, 240), self.unread_comments),
            ]
            for cx, label, bg, badge in cards:
                draw.rounded_rectangle([cx, 120, cx + 106, 225], radius=14, fill=bg)
                draw.text((cx + 18, 165), label, fill=(35, 35, 35), font=f_body)
                if badge > 0:
                    draw.ellipse([cx + 76, 128, cx + 98, 150], fill=(255, 36, 66))
                    draw.text((cx + 83, 131), str(badge), fill=(255, 255, 255), font=f_small)

            draw.text((20, 255), "私信消息", fill=(120, 120, 130), font=f_small)
            draw.rounded_rectangle([16, 285, 374, 365], radius=12, fill=(255, 255, 255), outline=(235, 235, 240))
            draw.text((28, 300), self.dm_messages[0][0], fill=(25, 25, 25), font=f_body)
            draw.text((28, 328), self.dm_messages[-1][1][:22], fill=(120, 120, 130), font=f_small)
            if self.unread_dm > 0:
                draw.ellipse([338, 312, 360, 334], fill=(255, 36, 66))
                draw.text((345, 315), str(self.unread_dm), fill=(255, 255, 255), font=f_small)
            draw.rectangle([0, 788, self.width, self.height], fill=(255, 255, 255))
            draw.line([0, 788, self.width, 788], fill=(235, 235, 240), width=1)
            for bx, blabel in ((30, "首页"), (125, "购物"), (258, "消息"), (340, "我")):
                draw.text((bx, 808), blabel, fill=(255, 36, 66) if blabel == "消息" else (90, 90, 100), font=f_small)

        elif self.scene == "XHS_HOME_FEED":
            draw.text((88, 58), "关注", fill=(255, 36, 66) if self.feed_tab == "关注" else (130, 130, 140), font=f_body)
            draw.text((170, 56), "发现", fill=(255, 36, 66) if self.feed_tab == "发现" else (25, 25, 25), font=f_title)
            draw.text((258, 58), "附近", fill=(255, 36, 66) if self.feed_tab == "附近" else (130, 130, 140), font=f_body)
            draw.text((338, 58), "搜索", fill=(60, 60, 70), font=f_small)
            cat4 = self.sim_extra_category if (self.sim_category_bar_scrolled and self.sim_extra_category) else "家居"
            for cx, cl in ((28, "穿搭"), (116, "美妆"), (204, "日常"), (292, cat4)):
                draw.text((cx, 126), cl, fill=(255, 36, 66) if self.home_category == cl else (105, 105, 115), font=f_small)
            if self.sim_force_ad_first_screen and self.feed_scroll_count == 0:
                left_title = "广告 · 热卖旗舰店直降"
                right_title = "直播中 · 立即去购买"
            else:
                left_title = self.published_notes[-1]["title"] if (self.published_notes and self.feed_scroll_count == 0) else f"{self.home_category} · 显瘦风衣 #{self.feed_scroll_count + 1}"
                right_title = f"大衣叠穿灵感 #{self.feed_scroll_count + 2}"
            draw.rounded_rectangle([14, 174, 188, 412], radius=12, fill=(255, 255, 255), outline=(232, 232, 238))
            draw.rounded_rectangle([18, 178, 184, 340], radius=10, fill=(242, 224, 218))
            draw.text((26, 350), left_title[:14], fill=(25, 25, 25), font=f_small)
            draw.text((26, 380), "赞助" if (self.sim_force_ad_first_screen and self.feed_scroll_count == 0) else "麦麦穿搭", fill=(120, 120, 130), font=f_small)
            draw.rounded_rectangle([202, 174, 376, 412], radius=12, fill=(255, 255, 255), outline=(232, 232, 238))
            draw.rounded_rectangle([206, 178, 372, 340], radius=10, fill=(226, 234, 244))
            draw.text((214, 350), right_title[:14], fill=(25, 25, 25), font=f_small)
            draw.text((214, 380), "直播带货" if (self.sim_force_ad_first_screen and self.feed_scroll_count == 0) else "栗子极简衣橱", fill=(120, 120, 130), font=f_small)
            draw.rectangle([0, 788, self.width, self.height], fill=(255, 255, 255))
            for bx, blabel in ((30, "首页"), (125, "购物"), (258, "消息"), (340, "我")):
                draw.text((bx, 808), blabel, fill=(255, 36, 66) if blabel == "首页" else (90, 90, 100), font=f_small)

        elif self.scene == "XHS_CREATOR_PROFILE":
            draw.text((18, 58), "< 返回", fill=(60, 60, 60), font=f_body)
            draw.text((140, 58), f"{self.active_creator}", fill=(25, 25, 25), font=f_title)
            draw.text((26, 130), self.active_creator, fill=(20, 20, 20), font=f_title)
            draw.text((26, 168), "关注 86   粉丝 1.8w   获赞与收藏 9.4w", fill=(100, 100, 110), font=f_small)
            draw.text((26, 210), "关注", fill=(255, 36, 66), font=f_body)
            draw.text((98, 210), "发私信", fill=(60, 60, 70), font=f_body)
            draw.text((34, 358), "TA的笔记", fill=(255, 36, 66), font=f_body)
            draw.rounded_rectangle([16, 405, 190, 640], radius=12, fill=(255, 255, 255), outline=(232, 232, 238))
            draw.text((28, 575), f"{self.active_creator} · 穿搭1", fill=(25, 25, 25), font=f_small)
            draw.rounded_rectangle([202, 405, 376, 640], radius=12, fill=(255, 255, 255), outline=(232, 232, 238))
            draw.text((212, 575), f"{self.active_creator} · 穿搭2", fill=(25, 25, 25), font=f_small)

        elif self.scene == "XHS_SEARCH_RESULTS":
            draw.text((18, 58), "<", fill=(60, 60, 60), font=f_title)
            draw.rounded_rectangle([46, 50, 315, 84], radius=16, fill=(240, 241, 245))
            draw.text((60, 60), self.search_query[:18] or "搜你想看的内容", fill=(30, 30, 30), font=f_small)
            draw.text((332, 60), "取消", fill=(80, 80, 90), font=f_small)
            for tx, tl in ((26, "全部"), (98, "图文"), (170, "视频"), (242, "最新"), (314, "最热")):
                draw.text((tx, 106), tl, fill=(255, 36, 66) if tl == self.search_tab else (110, 110, 120), font=f_small)
            if self.sim_force_ad_first_screen and self.feed_scroll_count == 0:
                show_title = "广告 · 旗舰店热卖商品"
                sub_badge = "赞助 · 去购买"
            else:
                show_title = self.search_query or (self.published_notes[-1]["title"] if self.published_notes else self.note_title)
                sub_badge = "3分钟前 · 新发布"
            draw.rounded_rectangle([14, 146, 188, 392], radius=12, fill=(255, 255, 255), outline=(232, 232, 238))
            draw.rounded_rectangle([18, 150, 184, 315], radius=10, fill=(242, 224, 218))
            draw.text((26, 326), show_title[:14], fill=(25, 25, 25), font=f_small)
            draw.text((26, 354), sub_badge, fill=(255, 36, 66), font=f_small)

        elif self.scene == "XHS_PROFILE":
            draw.text((168, 58), "我的主页", fill=(25, 25, 25), font=f_title)
            draw.text((26, 130), self.alias, fill=(20, 20, 20), font=f_title)
            draw.text((26, 200), "关注 12   粉丝 386   获赞与收藏 1.2k", fill=(100, 100, 110), font=f_small)
            draw.text((34, 368), "笔记", fill=(255, 36, 66), font=f_body)
            draw.text((120, 368), "收藏", fill=(120, 120, 130), font=f_body)
            latest_title = self.published_notes[-1]["title"] if self.published_notes else self.note_title
            draw.rounded_rectangle([16, 415, 190, 660], radius=12, fill=(255, 255, 255), outline=(232, 232, 238))
            draw.rounded_rectangle([20, 419, 186, 580], radius=10, fill=(242, 224, 218))
            draw.text((28, 592), latest_title[:13], fill=(25, 25, 25), font=f_small)
            draw.text((28, 620), "刚刚发布", fill=(255, 36, 66), font=f_small)
            draw.rectangle([0, 788, self.width, self.height], fill=(255, 255, 255))
            for bx, blabel in ((30, "首页"), (125, "购物"), (258, "消息"), (340, "我")):
                draw.text((bx, 808), blabel, fill=(255, 36, 66) if blabel == "我" else (90, 90, 100), font=f_small)

        elif self.scene == "XHS_COMMENT_NOTIFICATIONS":
            draw.text((18, 58), "< 返回", fill=(60, 60, 60), font=f_body)
            draw.text((146, 58), "评论和@", fill=(25, 25, 25), font=f_title)
            y = 115
            for idx, item in enumerate(self.comments):
                bg = (255, 255, 255) if not item.replied_by_me else (244, 248, 245)
                draw.rounded_rectangle([16, y, 374, y + 115], radius=12, fill=bg, outline=(232, 232, 238))
                draw.text((28, y + 14), f"{item.user} 评论了你的笔记", fill=(30, 30, 30), font=f_body)
                draw.text((28, y + 42), item.text[:22], fill=(60, 60, 70), font=f_body)
                status_tag = f"已回复: {item.replied_by_me[:14]}" if item.replied_by_me else "未回复 · 点击去回复"
                color = (40, 160, 90) if item.replied_by_me else (255, 36, 66)
                draw.text((28, y + 78), status_tag, fill=color, font=f_small)
                y += 132

        elif self.scene == "XHS_NOTE_DETAIL":
            draw.text((18, 58), "< 返回", fill=(60, 60, 60), font=f_body)
            draw.text((96, 58), self.active_creator, fill=(25, 25, 25), font=f_title)
            draw.text((310, 60), "关注", fill=(255, 36, 66), font=f_small)
            # Simulated outfit preview box
            draw.rounded_rectangle([16, 110, 374, 340], radius=14, fill=(238, 226, 214))
            draw.text((34, 180), f"[第 {self.browse_gallery_index} 张] AI穿搭图 · 下滑 {self.browse_scroll_count} 次", fill=(95, 65, 45), font=f_body)
            draw.text((20, 355), self.note_title, fill=(20, 20, 20), font=f_title)
            draw.line([16, 405, 374, 405], fill=(230, 230, 235), width=1)
            draw.text((20, 420), "评论区", fill=(100, 100, 110), font=f_small)

            c = self.comments[self.active_comment_idx]
            draw.rounded_rectangle([16, 450, 374, 580], radius=12, fill=(255, 255, 255), outline=(230, 230, 235))
            draw.text((28, 464), c.user, fill=(100, 100, 115), font=f_small)
            draw.text((28, 492), c.text, fill=(25, 25, 25), font=f_body)
            draw.text((310, 492), "♥ 已赞" if c.liked else "♡ 赞", fill=(255, 36, 66) if c.liked else (130, 130, 130), font=f_small)
            if c.replied_by_me:
                draw.text((36, 535), f"作者回复：{c.replied_by_me[:20]}", fill=(40, 150, 85), font=f_small)

            # Bottom reply input bar
            draw.rectangle([0, 740, self.width, self.height], fill=(255, 255, 255))
            draw.rounded_rectangle([16, 756, 290, 804], radius=20, fill=(242, 243, 247))
            draw.text((30, 770), self.pending_input[:18] or "说点什么...", fill=(40, 40, 40) if self.pending_input else (150, 150, 160), font=f_body)
            draw.rounded_rectangle([302, 756, 374, 804], radius=20, fill=(255, 36, 66))
            draw.text((322, 770), "发送", fill=(255, 255, 255), font=f_body)

        elif self.scene == "XHS_DM_CHAT":
            draw.text((18, 58), "< 返回", fill=(60, 60, 60), font=f_body)
            draw.text((135, 58), "粉丝-小桃", fill=(25, 25, 25), font=f_title)
            y = 120
            for sender, msg in self.dm_messages[-5:]:
                is_me = sender == "我"
                bg = (255, 232, 236) if is_me else (255, 255, 255)
                x1 = 100 if is_me else 20
                draw.rounded_rectangle([x1, y, x1 + 265, y + 66], radius=12, fill=bg, outline=(232, 232, 238))
                draw.text((x1 + 12, y + 18), msg[:20], fill=(30, 30, 30), font=f_body)
                y += 84
            draw.rectangle([0, 740, self.width, self.height], fill=(255, 255, 255))
            draw.rounded_rectangle([16, 756, 290, 804], radius=20, fill=(242, 243, 247))
            draw.text((30, 770), self.pending_input[:18] or "发消息...", fill=(130, 130, 140), font=f_body)
            draw.rounded_rectangle([302, 756, 374, 804], radius=20, fill=(255, 36, 66))
            draw.text((322, 770), "发送", fill=(255, 255, 255), font=f_body)

        elif self.scene == "XHS_CAPTCHA_BLOCK":
            draw.rectangle([0, 0, self.width, self.height], fill=(40, 42, 48))
            draw.rounded_rectangle([32, 210, 358, 610], radius=18, fill=(255, 255, 255))
            draw.text((105, 240), "安全验证提示", fill=(220, 40, 50), font=f_title)
            draw.text((62, 286), "请完成下方滑块验证后继续", fill=(80, 80, 90), font=f_body)
            draw.rounded_rectangle([54, 330, 336, 460], radius=10, fill=(225, 232, 240))
            draw.text((108, 385), "[ 人工滑块验证区 ]", fill=(90, 100, 115), font=f_body)
            draw.rounded_rectangle([54, 495, 336, 545], radius=24, fill=(240, 242, 245))
            draw.ellipse([58, 499, 104, 541], fill=(255, 36, 66))
            draw.text((130, 510), "向右拖动滑块验证", fill=(120, 120, 130), font=f_small)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82)
        return buf.getvalue()
