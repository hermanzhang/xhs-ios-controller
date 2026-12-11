from __future__ import annotations

import asyncio
import base64
import io
import json
import random
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageEnhance
from sqlalchemy import select

from backend.automation.daily_rhythm import (
    DailyRhythmCoordinator,
    GoldenSchedulePlan,
    assign_golden_publish_plan,
    assign_golden_publish_time,
    effective_curfew_bounds,
    exit_xhs_to_home_safe,
    is_curfew_wake_golden_time,
    is_in_time_window,
    to_local,
)
from backend.automation.ocr_perception import (
    analyze_screen,
    find_block,
    find_xml_editor_body_xy,
    parse_xml_reply_ui,
    parse_xml_tab_bar,
)
from backend.automation.photo_picker import (
    PickerCell,
    PickerLayout,
    _compact_ws,
    compute_thumb_vector,
    find_matching_cell,
    find_xml_action_button,
    find_xml_row_switch_state,
    parse_picker_xml,
)
from backend.automation.recent_browser import RecentPublishBrowser
from backend.automation.user_simulator import FreeBrowseSimulator
from backend.automation.worker import WorkerRegistry
from backend.automation.youtube_publisher import execute_real_youtube_short_publish
from backend.config import PUBLISH_MEDIA_DIR
from backend.core.mobile_driver import driver_xhs_app_id, driver_youtube_app_id, is_android_driver, is_xhs_app_id
from backend.core.device_manager import DeviceManager
from backend.core.virtual_device import VirtualDeviceSession
from backend.core.wda_client import format_exc_reason
from backend.database import get_session
from backend.models.orm import AppSetting, Device, NoteLinkMapping, PublishTask, SafeWordReplacement
from backend.models.schemas import PublishRequest
from backend.services.webhook import send_alert_async


PUBLISH_BLOCKED_CUES = (
    "微信",
    "微信号",
    "加微",
    "加v",
    "vx",
    "v信",
    "绿泡泡",
    "小绿",
    "qq群",
    "二维码",
    "淘宝",
    "某宝",
    "拼多多",
    "滴滴我",
    "私我",
    "外链",
    "http://",
    "https://",
    "100%有效",
    "全网最低",
    "全网第一",
    "绝对有效",
    "根治",
    "包治",
)


def _is_flat_image(img: Image.Image) -> bool:
    if img.width < 96 or img.height < 96:
        return True
    extrema = img.convert("L").getextrema()
    return (int(extrema[1]) - int(extrema[0])) <= 6


def _compute_dhash(img: Image.Image) -> str:
    """Compute 64-bit difference hash hex string for perceptual near-duplicate image detection."""
    if _is_flat_image(img):
        return ""
    gray = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    pixels = list((getattr(gray, "get_flattened_data", None) or gray.getdata)())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            if pixels[offset + col] > pixels[offset + col + 1]:
                bits = (bits << 1) | 1
            else:
                bits <<= 1
    return f"{bits:016x}"


def _hamming_distance(h1: str, h2: str) -> int:
    if not h1 or not h2 or len(h1) != len(h2):
        return 64
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def _perturb_publish_image(rgb: Image.Image) -> Image.Image:
    """Apply imperceptible crop + brightness/contrast micro-variance to avoid uniform net-image fingerprints."""
    out = rgb
    if out.width >= 120 and out.height >= 120:
        dx1 = random.randint(1, 3)
        dy1 = random.randint(1, 3)
        dx2 = random.randint(1, 3)
        dy2 = random.randint(1, 3)
        cropped = out.crop((dx1, dy1, out.width - dx2, out.height - dy2))
        out = cropped.resize(rgb.size, Image.Resampling.LANCZOS)
    out = ImageEnhance.Brightness(out).enhance(random.uniform(0.985, 1.015))
    out = ImageEnhance.Contrast(out).enhance(random.uniform(0.985, 1.015))
    return out


def _check_publish_compliance(
    title: str, content: str, tags: list[str], safe_rules: list[SafeWordReplacement]
) -> list[str]:
    combined = f"{title} {content} {' '.join(tags)}".lower()
    hits: list[str] = []
    for cue in PUBLISH_BLOCKED_CUES:
        if cue in combined and cue not in hits:
            hits.append(cue)
    for r in safe_rules:
        if r.enabled and r.action == "block" and r.risky_word:
            rw = r.risky_word.lower()
            if rw in combined and r.risky_word not in hits:
                hits.append(r.risky_word)
    return hits


def _prepare_publish_tags(tags: list[str], *, shuffle_tags: bool = True) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in tags:
        t = (raw or "").strip().lstrip("#")
        if t and t not in seen:
            seen.add(t)
            cleaned.append(t)
    if len(cleaned) > 8:
        cleaned = cleaned[:8]
    if shuffle_tags and len(cleaned) > 2:
        rest = cleaned[1:]
        random.shuffle(rest)
        cleaned = [cleaned[0], *rest]
    return cleaned


VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"})
IOS_VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v"})


def is_video_path(path: Path | str) -> bool:
    return Path(str(path)).suffix.lower() in VIDEO_EXTENSIONS


def _detect_video_source(item: str, head_bytes: bytes, content_type: str = "") -> tuple[bool, str]:
    """Detect whether an upload/path/URL/base64 item is a video and return (is_video, ext)."""
    low_item = (item or "").strip().lower()
    ct = (content_type or "").split(";")[0].strip().lower()

    if low_item.startswith("data:video/"):
        mime = low_item[5:].split(";", 1)[0]
        ext_map = {"video/mp4": ".mp4", "video/quicktime": ".mov", "video/x-m4v": ".m4v", "video/webm": ".webm"}
        return True, ext_map.get(mime, ".mp4")

    if not low_item.startswith("data:"):
        clean_path = low_item.split("?", 1)[0].split("#", 1)[0]
        ext = Path(clean_path).suffix.lower()
        if ext in VIDEO_EXTENSIONS:
            return True, ext

    if ct.startswith("video/"):
        ext_map = {"video/mp4": ".mp4", "video/quicktime": ".mov", "video/x-m4v": ".m4v", "video/webm": ".webm", "video/x-matroska": ".mkv"}
        return True, ext_map.get(ct, ".mp4")

    if len(head_bytes) >= 12 and head_bytes[4:8] == b"ftyp":
        brand = head_bytes[8:12]
        return True, ".mov" if brand == b"qt  " else ".mp4"
    if head_bytes.startswith(b"\x1a\x45\xdf\xa3"):
        return True, ".webm"
    if len(head_bytes) >= 12 and head_bytes[:4] == b"RIFF" and head_bytes[8:12] == b"AVI ":
        return True, ".avi"
    return False, ".jpg"


async def _run_proc(*args: str, timeout: float = 120.0) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, b"", b"timeout"
    return int(proc.returncode or 0), out, err


async def _probe_video_codec(path: Path) -> str:
    ffprobe_bin = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    if not Path(ffprobe_bin).exists():
        return ""
    rc, out, _ = await _run_proc(
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_name",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
        timeout=15.0,
    )
    if rc == 0:
        return out.decode("utf-8", errors="ignore").strip().splitlines()[0].strip().lower() if out.strip() else ""
    return ""


async def _extract_video_cover_and_dhash(video_path: Path, cover_path: Path) -> str:
    """Extract frame 0 (matching iOS Photos kCMTimeZero thumbnail) as primary cover, plus 0.3s fallback."""
    ffmpeg_bin = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not Path(ffmpeg_bin).exists():
        return ""
    for ss in ("0", "0.3"):
        rc, _, _ = await _run_proc(
            ffmpeg_bin,
            "-y",
            "-ss",
            ss,
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(cover_path),
            timeout=25.0,
        )
        if rc == 0 and cover_path.exists() and cover_path.stat().st_size > 0:
            break
    # Also capture an alternate 0.3s frame so visual matching tolerates keyframe-seek differences
    alt_path = cover_path.with_name(f"{video_path.stem}_cover_alt.jpg")
    if cover_path.exists() and not alt_path.exists():
        await _run_proc(
            ffmpeg_bin,
            "-y",
            "-ss",
            "0.3",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(alt_path),
            timeout=15.0,
        )
    if not cover_path.exists() or cover_path.stat().st_size == 0:
        return ""
    try:
        with Image.open(cover_path) as im:
            return _compute_dhash(im.convert("RGB"))
    except Exception:
        return ""


async def _prepare_video_asset(
    src_path: Path,
    target_dir: Path,
    idx: int,
    ext: str,
    *,
    perturb: bool = True,
) -> tuple[Path, str]:
    """Ensure video is iOS Photos compatible (.mp4/.mov/.m4v H.264/HEVC), strip dup metadata, and extract cover."""
    ffmpeg_bin = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    has_ffmpeg = Path(ffmpeg_bin).exists()
    codec = await _probe_video_codec(src_path) if has_ffmpeg else ""
    ios_friendly_ext = ext if ext in IOS_VIDEO_EXTENSIONS else ".mp4"
    ios_friendly_codec = (not codec) or codec in {"h264", "hevc", "h265", "mpeg4"}
    needs_transcode = (ext not in IOS_VIDEO_EXTENSIONS) or (not ios_friendly_codec)

    if needs_transcode:
        if not has_ffmpeg:
            raise ValueError(f"当前系统未安装 ffmpeg，无法将 {ext} 视频转换为 iPhone 支持的 MP4 格式")
        out_path = target_dir / f"{idx:02d}.mp4"
        rc, _, err = await _run_proc(
            ffmpeg_bin,
            "-y",
            "-i",
            str(src_path),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "veryfast",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(out_path),
            timeout=180.0,
        )
        if rc != 0 or not out_path.exists() or out_path.stat().st_size == 0:
            raise ValueError(f"视频转码为 MP4 失败：{err.decode('utf-8', errors='ignore')[-200:]}")
    else:
        out_path = target_dir / f"{idx:02d}{ios_friendly_ext}"
        remux_ok = False
        if perturb and has_ffmpeg:
            rc, _, _ = await _run_proc(
                ffmpeg_bin,
                "-y",
                "-i",
                str(src_path),
                "-map_metadata",
                "-1",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(out_path),
                timeout=45.0,
            )
            remux_ok = rc == 0 and out_path.exists() and out_path.stat().st_size > 0
        if not remux_ok and src_path.resolve() != out_path.resolve():
            shutil.copyfile(src_path, out_path)

    cover_path = target_dir / f"{idx:02d}_cover.jpg"
    dhash = await _extract_video_cover_and_dhash(out_path, cover_path)
    return out_path, dhash


async def resolve_media_inputs(
    images: list[str], task_key: str, *, perturb: bool = True
) -> tuple[list[Path], list[str]]:
    """Normalize local paths, HTTP URLs, or base64 strings into iOS-ready images or MP4/MOV video + cover."""
    target_dir = PUBLISH_MEDIA_DIR / task_key
    target_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    hashes: list[str] = []
    kinds: list[str] = []

    async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as http:
        for idx, raw_item in enumerate(images, start=1):
            item = (raw_item or "").strip()
            if not item:
                continue

            raw_bytes: bytes | None = None
            local_src: Path | None = None
            content_type = ""
            if item.startswith("http://") or item.startswith("https://"):
                resp = await http.get(item)
                resp.raise_for_status()
                raw_bytes = resp.content
                content_type = resp.headers.get("content-type", "")
            elif (item.startswith("data:image") or item.startswith("data:video")) and "," in item:
                header, b64_part = item.split(",", 1)
                if "video/" in header.lower():
                    content_type = header[5:].split(";", 1)[0]
                raw_bytes = base64.b64decode(b64_part)
            elif len(item) > 128 and "/" not in item and "\\" not in item:
                raw_bytes = base64.b64decode(item)
            else:
                local_path = Path(item).expanduser()
                if not local_path.exists() or not local_path.is_file():
                    raise FileNotFoundError(f"媒体文件不存在：{item}")
                local_src = local_path

            if local_src is not None:
                with local_src.open("rb") as fh:
                    head = fh.read(32)
            else:
                assert raw_bytes is not None
                head = raw_bytes[:32]

            is_vid, vid_ext = _detect_video_source(item, head, content_type)
            if is_vid:
                kinds.append("video")
                if "image" in kinds:
                    raise ValueError("小红书暂不支持在同一个发布任务中混传视频与图片，请分开发布")
                if kinds.count("video") > 1:
                    raise ValueError("小红书视频笔记每次仅支持发布 1 个视频")

                tmp_src = local_src
                cleanup_tmp = False
                if tmp_src is None:
                    assert raw_bytes is not None
                    tmp_src = target_dir / f"raw_{idx:02d}{vid_ext}"
                    tmp_src.write_bytes(raw_bytes)
                    cleanup_tmp = True
                try:
                    out_path, dhash = await _prepare_video_asset(
                        tmp_src, target_dir, idx, vid_ext, perturb=perturb
                    )
                finally:
                    if cleanup_tmp and tmp_src.exists():
                        tmp_src.unlink(missing_ok=True)
                if dhash:
                    hashes.append(dhash)
                saved.append(out_path)
                continue

            kinds.append("image")
            if "video" in kinds:
                raise ValueError("小红书暂不支持在同一个发布任务中混传视频与图片，请分开发布")
            if raw_bytes is None and local_src is not None:
                raw_bytes = local_src.read_bytes()
            assert raw_bytes is not None

            with Image.open(io.BytesIO(raw_bytes)) as img:
                rgb = img.convert("RGB")
                dhash = _compute_dhash(rgb)
                if dhash:
                    hashes.append(dhash)
                final_img = _perturb_publish_image(rgb) if perturb else rgb
                out_path = target_dir / f"{idx:02d}.jpg"
                q = random.randint(89, 96) if perturb else 92
                final_img.save(out_path, format="JPEG", quality=q)
                saved.append(out_path)

    if not saved:
        raise ValueError("未解析到任何有效图片或视频")
    return saved, hashes


def _split_body_and_tags(content: str, tags: list[str]) -> tuple[str, list[str]]:
    """Separate main prose from hashtags, merging and deduplicating inline #tags and explicit tags."""
    raw = (content or "").strip()
    lines = raw.splitlines()
    extracted: list[str] = []

    # Peel trailing lines that consist solely of #hashtags (e.g. "#AI穿搭 #粉色大衣")
    while lines:
        last = lines[-1].strip()
        if last and re.fullmatch(r"(?:#[^\s#]+(?:\s+|$))+", last):
            for tok in re.findall(r"#([^\s#]+)", last):
                extracted.append(tok)
            lines.pop()
        else:
            break

    extracted.reverse()
    prose = "\n".join(lines).strip()

    seen: set[str] = set()
    merged_tags: list[str] = []
    for raw_tag in [*extracted, *tags]:
        t = raw_tag.strip().lstrip("#")
        if t and t not in seen and f"#{t}" not in prose:
            seen.add(t)
            merged_tags.append(t)
    return prose, merged_tags


def _format_full_content(content: str, tags: list[str]) -> str:
    prose, merged_tags = _split_body_and_tags(content, tags)
    if not merged_tags:
        return prose
    tag_line = " ".join(f"#{t}" for t in merged_tags)
    return f"{prose}\n{tag_line}".strip() if prose else tag_line


XHS_CAMERA_CUES = ("拍照", "拍同款", "模板", "语音", "拍摄与直播", "相机", "写文字")
XHS_EDITOR_CUES = ("填写标题", "添加标题", "添加正文", "发笔记", "发布笔记", "存草稿", "保存草稿", "参与话题")
XHS_ACTION_SHEET_CUES = ("从相册选择",)
XHS_BOTTOM_TAB_LABELS = frozenset({"首页", "市集", "购物", "消息", "我"})
XHS_POPUP_DISMISS_CUES = ("允许完全访问", "允许访问所有照片", "允许所有照片", "允许", "以后再说", "我知道了", "跳过", "暂不更新")


def _probe_video_duration_sync(video_path: Path) -> float | None:
    ffprobe_bin = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    if not Path(ffprobe_bin).exists():
        return None
    try:
        res = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=8.0,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            val = float(res.stdout.strip().splitlines()[0])
            return val if val > 0 else None
    except Exception:
        return None
    return None


def _ensure_video_frame0_sync(video_path: Path) -> Path | None:
    """Ensure an exact t=0.0s frame exists for matching iOS Photos video thumbnails (even for older queued tasks)."""
    frame0 = video_path.with_name(f"{video_path.stem}_frame0.jpg")
    if frame0.exists() and frame0.stat().st_size > 0:
        return frame0
    ffmpeg_bin = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not Path(ffmpeg_bin).exists():
        return None
    try:
        res = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-ss",
                "0",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(frame0),
            ],
            capture_output=True,
            timeout=15.0,
            check=False,
        )
        if res.returncode == 0 and frame0.exists() and frame0.stat().st_size > 0:
            return frame0
    except Exception:
        return None
    return None


def _load_target_durations(media_paths: list[Path] | None) -> list[float | None]:
    if not media_paths:
        return []
    return [_probe_video_duration_sync(p) if (p.exists() and is_video_path(p)) else None for p in media_paths[:9]]


def _load_target_vectors(media_paths: list[Path] | None) -> list[Any]:
    if not media_paths:
        return []
    vecs: list[Any] = []
    for p in media_paths[:9]:
        if not p.exists() or not p.is_file():
            return []
        if is_video_path(p):
            cand_imgs: list[Path] = []
            f0 = _ensure_video_frame0_sync(p)
            if f0 is not None:
                cand_imgs.append(f0)
            cover = p.with_name(f"{p.stem}_cover.jpg")
            if cover.exists():
                cand_imgs.append(cover)
            alt = p.with_name(f"{p.stem}_cover_alt.jpg")
            if alt.exists():
                cand_imgs.append(alt)
            if not cand_imgs:
                return []
            sub_vecs: list[list[float]] = []
            for img_p in cand_imgs:
                try:
                    with Image.open(img_p) as im:
                        sub_vecs.append(compute_thumb_vector(im, crop_square=True, mask_video_duration=True))
                except Exception:
                    continue
            if not sub_vecs:
                return []
            vecs.append(sub_vecs if len(sub_vecs) > 1 else sub_vecs[0])
        else:
            try:
                with Image.open(p) as im:
                    vecs.append(compute_thumb_vector(im, crop_square=True))
            except Exception:
                return []
    return vecs


def _picker_layout_signature(layout: PickerLayout) -> tuple[Any, ...]:
    return (
        layout.photos_tab_selected,
        layout.videos_tab_selected,
        layout.selected_count,
        tuple(
            (round(c.x, 1), round(c.y, 1), round(c.w, 1), round(c.h, 1), c.is_selected, c.is_video)
            for c in layout.cells[:24]
        ),
    )


def _nearest_cell_selected(layout: PickerLayout, ref: PickerCell) -> bool:
    best = min(
        layout.cells,
        key=lambda c: abs(c.x - ref.x) + abs(c.y - ref.y),
        default=None,
    )
    if best is None:
        return False
    if abs(best.x - ref.x) + abs(best.y - ref.y) > max(ref.w, 40.0):
        return False
    return best.is_selected


def _find_nearest_unselected_cell(
    layout: PickerLayout, ref: PickerCell, *, media_kind: str = "image"
) -> PickerCell | None:
    want_video = media_kind == "video"
    best = min(
        (
            c
            for c in layout.cells
            if not c.is_selected and (c.is_video or layout.videos_tab_selected if want_video else not c.is_video)
        ),
        key=lambda c: abs(c.x - ref.x) + abs(c.y - ref.y),
        default=None,
    )
    if best is None:
        return None
    if abs(best.x - ref.x) + abs(best.y - ref.y) > max(ref.w, 40.0):
        return None
    return best


def _find_block_compact(blocks: list[Any], cues: tuple[str, ...]) -> Any | None:
    hit = find_block(blocks, cues)
    if hit is not None:
        return hit
    norm_cues = tuple(_compact_ws(c) for c in cues if _compact_ws(c))
    for blk in blocks:
        norm_txt = _compact_ws(getattr(blk, "text", ""))
        if any(cue in norm_txt for cue in norm_cues):
            return blk
    return None


def _sample_radio_stats(shot_bytes: bytes, nx: float, ny: float) -> tuple[float, float] | None:
    """Measure (mean_luma, bright_pixel_ratio) around a radio/checkbox circle ROI; None for non-image mock bytes."""
    if not shot_bytes:
        return None
    try:
        with Image.open(io.BytesIO(shot_bytes)) as im:
            gray = im.convert("L")
            w, h = gray.size
            cx = int(round(nx * w))
            cy = int(round(ny * h))
            r = max(8, int(round(0.03 * w)))
            x1 = max(0, cx - r)
            y1 = max(0, cy - r)
            x2 = min(w, cx + r + 1)
            y2 = min(h, cy + r + 1)
            if x2 <= x1 or y2 <= y1:
                return None
            crop = gray.crop((x1, y1, x2, y2))
            vals = list((getattr(crop, "get_flattened_data", None) or crop.getdata)())
    except Exception:
        return None
    if not vals:
        return None
    mean_v = sum(vals) / len(vals)
    bright_frac = sum(1 for v in vals if v > 170) / len(vals)
    return mean_v, bright_frac


class PublishManager:
    """Queues and executes automated Xiaohongshu publishing tasks on connected iPhones."""

    def __init__(self, manager: DeviceManager, workers: WorkerRegistry) -> None:
        self.manager = manager
        self.workers = workers
        self._running = False
        self._task: asyncio.Task[Any] | None = None
        self._device_locks: dict[str, asyncio.Lock] = {}
        self._inflight_task_ids: set[int] = set()
        self.browser = RecentPublishBrowser(manager, workers, self._lock_for)
        self.user_sim = FreeBrowseSimulator(manager, workers, self._lock_for)
        self.rhythm = DailyRhythmCoordinator(manager, workers, self.user_sim, self._lock_for)

    async def recover_stale_running_tasks(self) -> int:
        """Reset orphan 'running' tasks left behind by prior server restarts/crashes."""
        now = datetime.now(timezone.utc)
        recovered = 0
        async with get_session() as db:
            stale = (
                await db.execute(select(PublishTask).where(PublishTask.status == "running"))
            ).scalars().all()
            for row in stale:
                if row.id in self._inflight_task_ids:
                    continue
                row.status = "failed"
                row.progress_message = "上次执行因服务重启或超时中断，可点重跑或立即执行"
                if not (row.error_message or "").strip():
                    row.error_message = "任务未完成（服务重启/意外中断导致停留在运行态）"
                row.completed_at = now
                recovered += 1
            if recovered:
                await db.commit()
        return recovered

    async def start(self) -> None:
        await self.recover_stale_running_tasks()
        self._running = True
        self._task = asyncio.create_task(self._queue_loop())
        await self.browser.start()
        await self.rhythm.start()

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
        await self.rhythm.stop()
        await self.browser.stop()
        await self.user_sim.stop_all()

    def _lock_for(self, udid: str) -> asyncio.Lock:
        if udid not in self._device_locks:
            self._device_locks[udid] = asyncio.Lock()
        return self._device_locks[udid]

    async def resolve_target_udids(self, req: PublishRequest) -> list[str]:
        devices = await self.manager.list_devices_with_stats()
        online = [d for d in devices if d["status"] != "offline"]

        if req.target_udids:
            valid = [u for u in req.target_udids if any(d["udid"] == u for d in online)]
            if not valid:
                raise ValueError("指定的 target_udids 均不在线")
            return valid

        if req.device_udid:
            if not any(d["udid"] == req.device_udid for d in online):
                raise ValueError(f"设备 {req.device_udid} 不在线")
            return [req.device_udid]

        if req.group_name.strip():
            matched = [d["udid"] for d in online if d["group_name"] == req.group_name.strip()]
            if not matched:
                raise ValueError(f"分组 [{req.group_name}] 下没有在线设备")
            return matched

        ready = [d["udid"] for d in online if d["wda_ready"]]
        if ready:
            return [ready[0]]
        if online:
            return [online[0]["udid"]]
        raise ValueError("当前没有在线设备，请先插线连接 iPhone 或添加演示设备")

    async def enqueue_publish(self, req: PublishRequest) -> list[PublishTask]:
        udids = await self.resolve_target_udids(req)
        task_key = uuid.uuid4().hex[:12]

        created: list[PublishTask] = []
        now_local = datetime.now().astimezone()
        async with get_session() as db:
            setting = await db.get(AppSetting, 1) or AppSetting(id=1)
            safe_rules = (
                await db.execute(select(SafeWordReplacement).where(SafeWordReplacement.enabled.is_(True)))
            ).scalars().all()

            clean_tags = _prepare_publish_tags(
                req.tags, shuffle_tags=bool(getattr(setting, "publish_shuffle_tags", True))
            )
            if (
                req.target_platform == "xiaohongshu"
                and req.mode == "publish"
                and bool(getattr(setting, "publish_precheck_enabled", True))
            ):
                risk_hits = _check_publish_compliance(req.title, req.content, clean_tags, safe_rules)
                if risk_hits:
                    raise ValueError(
                        f"发布合规预检拦截，包含高危违禁或导流词：{', '.join(risk_hits[:5])}；请修改文案或改用草稿模式"
                    )

            media_inputs = [*req.images, *getattr(req, "videos", [])]
            media_paths, media_hashes = await resolve_media_inputs(
                media_inputs,
                task_key,
                perturb=bool(getattr(setting, "publish_media_perturb_enabled", True)),
            )
            if req.target_platform == "youtube" and not any(is_video_path(p) for p in media_paths):
                raise ValueError("YouTube Shorts 发布必须包含 1 个有效视频文件（MP4/MOV/M4V/WebM）")

            if req.mode == "publish" and media_hashes and bool(getattr(setting, "publish_media_dedup_enabled", True)):
                cutoff_utc = datetime.now(timezone.utc) - timedelta(days=30)
                past_tasks = (
                    await db.execute(
                        select(PublishTask).where(
                            PublishTask.target_platform == req.target_platform,
                            PublishTask.mode == "publish",
                            PublishTask.status.in_(["queued", "running", "completed"]),
                            PublishTask.created_at >= cutoff_utc,
                        )
                    )
                ).scalars().all()
                for old in past_tasks:
                    try:
                        old_hashes = json.loads(old.media_hashes_json or "[]")
                    except Exception:
                        old_hashes = []
                    for nh in media_hashes:
                        if any(_hamming_distance(nh, oh) <= 5 for oh in old_hashes):
                            prefix = "视频指纹去重拦截" if req.target_platform == "youtube" else "图片指纹去重拦截"
                            raise ValueError(
                                f"{prefix}：检测到与近期内容《{old.title[:14]}》高度相似素材，请更换素材防止搬运判定"
                            )

            media_json = json.dumps([str(p) for p in media_paths], ensure_ascii=False)
            hashes_json = json.dumps(media_hashes, ensure_ascii=False)
            tags_json = json.dumps(clean_tags, ensure_ascii=False)

            stagger_step = max(0, int(getattr(setting, "multi_device_stagger_minutes", 20) or 0))
            for idx, udid in enumerate(udids):
                sched_at = req.scheduled_at
                win_expires = None
                slot_name = ""
                prog_msg = "已入队，等待发布"
                use_golden = (
                    req.respect_golden_window
                    if req.respect_golden_window is not None
                    else bool(setting.daily_rhythm_enabled and setting.publish_hold_for_golden_window)
                )
                if sched_at is None and req.mode == "publish" and use_golden:
                    plan = await self.schedule_task_into_golden_slot(
                        db,
                        setting,
                        udid,
                        now_local,
                        stagger_idx=idx,
                        stagger_step=stagger_step,
                        target_platform=req.target_platform,
                    )
                    sched_at = plan.scheduled_utc
                    win_expires = plan.window_expires_utc
                    slot_name = plan.slot_name
                    sched_local_str = to_local(sched_at).strftime("%m-%d %H:%M:%S")
                    prog_msg = f"已排期至 {slot_name} ({sched_local_str})"

                row = PublishTask(
                    device_udid=udid,
                    target_platform=req.target_platform,
                    youtube_visibility=req.youtube_visibility,
                    title=req.title.strip(),
                    content=req.content.strip(),
                    tags_json=tags_json,
                    media_paths_json=media_json,
                    media_hashes_json=hashes_json,
                    mode=req.mode,
                    source=req.source,
                    mark_ai_content=req.mark_ai_content,
                    item_keywords=req.link_mapping.item_keywords if req.link_mapping else "",
                    reply_template=req.link_mapping.reply_template if req.link_mapping else "",
                    dm_guide_text=req.link_mapping.dm_guide_text if req.link_mapping else "",
                    auto_resume_worker=req.auto_resume_worker,
                    scheduled_at=sched_at,
                    golden_slot_name=slot_name,
                    window_expires_at=win_expires,
                    reschedule_count=0,
                    status="queued",
                    progress_message=prog_msg,
                )
                db.add(row)
                created.append(row)
            await db.commit()
            for row in created:
                await db.refresh(row)

        await self.manager.broadcast("publish_updated", {"task_ids": [r.id for r in created]})
        return created

    async def schedule_task_into_golden_slot(
        self,
        db: Any,
        setting: AppSetting,
        udid: str,
        now_local: datetime,
        *,
        stagger_idx: int = 0,
        stagger_step: int = 0,
        force_different_from: datetime | None = None,
        skip_task_id: int | None = None,
        target_platform: str = "xiaohongshu",
    ) -> GoldenSchedulePlan:
        """Assign an open golden window plan with bounded multi-device stagger that never overflows slot end."""
        stmt = select(PublishTask).where(
            PublishTask.device_udid == udid,
            PublishTask.target_platform == target_platform,
            PublishTask.mode == "publish",
            PublishTask.status.in_(["queued", "running", "completed"]),
        )
        if skip_task_id is not None:
            stmt = stmt.where(PublishTask.id != skip_task_id)
        existing_rows = (await db.execute(stmt)).scalars().all()
        existing_local = [
            to_local(r.scheduled_at or r.completed_at or r.created_at)
            for r in existing_rows
        ]
        plan = assign_golden_publish_plan(
            now_local,
            setting,
            existing_local,
            force_different_from=force_different_from,
        )
        if stagger_idx > 0 and stagger_step > 0:
            sched_l = to_local(plan.scheduled_utc)
            exp_l = to_local(plan.window_expires_utc)
            shifted = sched_l + timedelta(minutes=stagger_idx * stagger_step + random.randint(2, 9))
            latest_safe = exp_l - timedelta(seconds=45)
            earliest_safe = max(now_local + timedelta(seconds=30), plan.slot_start_local + timedelta(seconds=60))
            if shifted <= latest_safe:
                plan.scheduled_utc = shifted.astimezone(timezone.utc)
            elif earliest_safe <= latest_safe:
                span = max(0, int((latest_safe - earliest_safe).total_seconds()))
                bounded = earliest_safe + timedelta(seconds=random.randint(0, span)) if span > 0 else latest_safe
                plan.scheduled_utc = bounded.astimezone(timezone.utc)
        return plan

    async def _process_queue_tick(
        self,
        *,
        now_utc: datetime | None = None,
        now_local: datetime | None = None,
    ) -> tuple[list[int], list[int]]:
        """Run one scheduler tick: enforce window-expiry guard, curfew-wake exceptions & dispatch due tasks."""
        now = now_utc or datetime.now(timezone.utc)
        cur_local = now_local or datetime.now().astimezone()
        cur_hm = cur_local.strftime("%H:%M")
        dispatched: list[int] = []
        rescheduled: list[int] = []

        async with get_session() as db:
            setting = await db.get(AppSetting, 1)
            in_curfew = False
            wake_slot = None
            if setting and setting.daily_rhythm_enabled:
                curfew_s, curfew_e = effective_curfew_bounds(cur_local, setting)
                in_curfew = is_in_time_window(cur_hm, curfew_s, curfew_e)
                if in_curfew:
                    wake_slot = is_curfew_wake_golden_time(cur_local, setting)

            due_tasks = (
                await db.execute(
                    select(PublishTask)
                    .where(PublishTask.status == "queued")
                    .order_by(PublishTask.created_at.asc())
                )
            ).scalars().all()

            strict_guard = bool(getattr(setting, "golden_strict_window_guard", True)) if setting else True
            for task in due_tasks:
                if task.id in self._inflight_task_ids:
                    continue
                if task.scheduled_at is not None:
                    sched = task.scheduled_at if task.scheduled_at.tzinfo else task.scheduled_at.replace(tzinfo=timezone.utc)
                    if sched > now:
                        continue

                if (
                    task.mode == "publish"
                    and setting
                    and setting.daily_rhythm_enabled
                    and strict_guard
                    and task.window_expires_at is not None
                ):
                    exp = task.window_expires_at if task.window_expires_at.tzinfo else task.window_expires_at.replace(tzinfo=timezone.utc)
                    if now > exp:
                        new_plan = await self.schedule_task_into_golden_slot(
                            db, setting, task.device_udid, cur_local, skip_task_id=task.id
                        )
                        task.scheduled_at = new_plan.scheduled_utc
                        task.window_expires_at = new_plan.window_expires_utc
                        task.golden_slot_name = new_plan.slot_name
                        task.reschedule_count = int(task.reschedule_count or 0) + 1
                        task.progress_message = (
                            f"已错过原黄金窗，顺延至 {new_plan.slot_name} "
                            f"({to_local(new_plan.scheduled_utc).strftime('%m-%d %H:%M:%S')})"
                        )
                        rescheduled.append(task.id)
                        continue

                if in_curfew:
                    allow_wake_pub = bool(
                        wake_slot is not None and task.scheduled_at is not None and task.mode == "publish"
                    )
                    if not allow_wake_pub:
                        continue

                self._inflight_task_ids.add(task.id)
                asyncio.create_task(self._run_with_lock(task.id, task.device_udid))
                dispatched.append(task.id)

            if rescheduled:
                await db.commit()

        if rescheduled:
            await self.manager.broadcast("publish_updated", {"task_ids": rescheduled})
        return dispatched, rescheduled

    async def _queue_loop(self) -> None:
        while self._running:
            try:
                await self._process_queue_tick()
                await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                break
            except Exception:
                await asyncio.sleep(3.0)

    async def _run_with_lock(self, task_id: int, udid: str) -> None:
        try:
            async with self._lock_for(udid):
                await asyncio.wait_for(self._execute_task(task_id), timeout=480.0)
        except Exception as exc:
            await self._update_task(
                task_id,
                status="failed",
                progress="发布调度超时或异常",
                error=format_exc_reason(exc),
                completed=True,
            )
        finally:
            self._inflight_task_ids.discard(task_id)

    async def _update_task(
        self,
        task_id: int,
        *,
        status: str | None = None,
        progress: str | None = None,
        error: str | None = None,
        completed: bool = False,
    ) -> PublishTask | None:
        async with get_session() as db:
            row = await db.get(PublishTask, task_id)
            if not row:
                return None
            if status is not None:
                row.status = status
            if progress is not None:
                row.progress_message = progress
            if error is not None:
                row.error_message = error
            if completed:
                row.completed_at = datetime.now(timezone.utc)
            await db.commit()
            await db.refresh(row)
        await self.manager.broadcast("publish_updated", {"task_id": task_id, "status": row.status, "progress": row.progress_message})
        return row

    async def _execute_task(self, task_id: int) -> None:
        async with get_session() as db:
            task = await db.get(PublishTask, task_id)
            if not task or task.status != "queued":
                return
            setting = await db.get(AppSetting, 1)
            device = await db.get(Device, task.device_udid)

        rt = self.manager.get_runtime(task.device_udid)
        if not rt or not rt.wda_ready:
            await self._update_task(
                task_id,
                status="failed",
                progress="设备离线或 WDA 未启动",
                error="请确认手机已连接且已启动 WDA 服务",
                completed=True,
            )
            return

        existing_worker = self.workers.workers.get(task.device_udid)
        was_worker_running = bool(existing_worker and existing_worker.is_running)

        try:
            if was_worker_running:
                await self.workers.stop_device(task.device_udid, status="online", action_label="暂停值守·执行自动发布")
            media_paths = [Path(p) for p in json.loads(task.media_paths_json or "[]")]
            media_kind = "video" if any(is_video_path(p) for p in media_paths) else "image"
            target_platform = (getattr(task, "target_platform", "xiaohongshu") or "xiaohongshu").strip().lower()
            yt_visibility = (getattr(task, "youtube_visibility", "public") or "public").strip().lower()
            is_youtube = target_platform == "youtube"
            await self._update_task(
                task_id,
                status="running",
                progress="正在将视频写入手机相册..." if media_kind == "video" else "正在将图片写入手机相册...",
            )
            tags = json.loads(task.tags_json or "[]")
            full_content = _format_full_content(task.content, tags)

            # Push in forward order so chronological bottom-up pickers align 01..N left-to-right;
            # real-device picker matches each saved image/video visually regardless of album sort order.
            is_virtual_drv = isinstance(rt.driver, VirtualDeviceSession)
            for media_path in media_paths:
                await rt.driver.save_media_to_photos(
                    media_path.read_bytes(),
                    media_type="video" if is_video_path(media_path) else "photo",
                    filename=media_path.name,
                )
                await asyncio.sleep(0.1 if is_virtual_drv else random.uniform(0.85, 2.05))

            if is_virtual_drv:
                if is_youtube:
                    await self._update_task(task_id, progress="演示机模拟打开 YouTube Shorts 选视频...")
                    await asyncio.sleep(0.5)
                    if task.mark_ai_content:
                        await self._update_task(task_id, progress="演示机模拟勾选 YouTube「已修改的内容 / Altered content」...")
                        await asyncio.sleep(0.3)
                    await self._update_task(
                        task_id,
                        progress=f"演示机模拟上传 YouTube Shorts（{'存草稿' if task.mode == 'draft' else yt_visibility}）...",
                    )
                else:
                    await self._update_task(
                        task_id,
                        progress="演示机模拟进入小红书发布器选视频..." if media_kind == "video" else "演示机模拟进入小红书发布器选图...",
                    )
                    await asyncio.sleep(0.6)
                    if task.mark_ai_content:
                        await self._update_task(task_id, progress="演示机模拟勾选「AI 生成内容」自主声明...")
                        await asyncio.sleep(0.3)
                    await self._update_task(task_id, progress=f"正在填写标题与正文（{'存草稿' if task.mode == 'draft' else '直接发布'}）...")
                rt.driver.publish_note(
                    task.title,
                    full_content,
                    len(media_paths),
                    mode=task.mode,
                    mark_ai_content=bool(task.mark_ai_content),
                    target_platform=target_platform,
                    youtube_visibility=yt_visibility,
                )
                await asyncio.sleep(0.6)
            else:
                if is_youtube:
                    async def _yt_prog(msg: str) -> None:
                        await self._update_task(task_id, progress=msg)

                    ok, err = await execute_real_youtube_short_publish(
                        driver=rt.driver,
                        title=task.title,
                        content=task.content,
                        tags=tags,
                        mode=task.mode,
                        visibility=yt_visibility,
                        mark_ai_content=bool(task.mark_ai_content),
                        humanize_typing=bool(getattr(setting, "humanize_typing_enabled", True)) if setting else True,
                        pre_warmup=bool(getattr(setting, "publish_pre_warmup_enabled", True)) if setting else True,
                        media_paths=media_paths,
                        target_vectors=_load_target_vectors(media_paths),
                        expected_durations=_load_target_durations(media_paths),
                        update_progress=_yt_prog,
                    )
                else:
                    ok, err = await self._execute_real_xhs_publish(
                        task_id,
                        rt.driver,
                        task.title,
                        task.content,
                        tags,
                        len(media_paths),
                        task.mode,
                        bool(task.mark_ai_content),
                        humanize_typing=bool(getattr(setting, "humanize_typing_enabled", True)) if setting else True,
                        pre_warmup=bool(getattr(setting, "publish_pre_warmup_enabled", True)) if setting else True,
                        media_paths=media_paths,
                        media_kind=media_kind,
                    )
                if not ok:
                    if err == "CAPTCHA_BLOCK":
                        await self._update_task(task_id, status="paused_captcha", progress="发布遇到风控验证，已暂停待人工", error=err, completed=True)
                        # Lock device in paused_captcha so daily_rhythm & workers stop waking it until manual review
                        async with get_session() as db:
                            dev_row = await db.get(Device, task.device_udid)
                            if dev_row:
                                dev_row.status = "paused_captcha"
                                await db.commit()
                        rt.monitor_stage = "paused_captcha"
                        rt.current_action = "发布触发风控验证，已熔断暂停"
                        await self.manager.broadcast(
                            "device_status",
                            {
                                "udid": task.device_udid,
                                "status": "paused_captcha",
                                "monitor_stage": "paused_captcha",
                                "current_action": rt.current_action,
                            },
                        )
                        if setting and device:
                            plat_cn = "YouTube Shorts" if is_youtube else "小红书笔记"
                            await send_alert_async(
                                setting.webhook_enabled,
                                setting.webhook_url,
                                f"发布任务触发验证 [{device.alias}]",
                                f"发布{plat_cn}《{task.title}》时触发风控弹窗，请人工接管。",
                            )
                        return
                    await self._update_task(task_id, status="failed", progress="自动发布失败", error=err, completed=True)
                    if task.auto_resume_worker and was_worker_running:
                        try:
                            await self.workers.start_device(task.device_udid)
                        except Exception:
                            pass
                    else:
                        if is_youtube and not is_virtual_drv:
                            try:
                                await rt.driver.press_home()
                            except Exception:
                                pass
                        else:
                            await exit_xhs_to_home_safe(rt.driver, setting=setting)
                    return

            # Auto-register outfit link mapping for Xiaohongshu tasks when caller provided link_mapping parameters
            if (not is_youtube) and (task.item_keywords.strip() or task.reply_template.strip()):
                async with get_session() as db:
                    db.add(
                        NoteLinkMapping(
                            note_title_keyword=task.title[:20],
                            item_keywords=task.item_keywords.strip() or "同款,链接",
                            reply_template=task.reply_template.strip() or "{call}，同款放主页橱窗啦{ending} {emoji}",
                            dm_guide_text=task.dm_guide_text.strip(),
                            enabled=True,
                        )
                    )
                    await db.commit()

            done_label = (
                ("YouTube 草稿已保存" if task.mode == "draft" else "YouTube Shorts 发布成功")
                if is_youtube
                else ("已存草稿箱" if task.mode == "draft" else "发布成功")
            )
            await self._update_task(
                task_id,
                status="completed",
                progress=done_label,
                completed=True,
            )

            if task.auto_resume_worker and was_worker_running:
                await self.workers.start_device(task.device_udid)
            elif is_youtube:
                if not is_virtual_drv:
                    try:
                        await rt.driver.press_home()
                    except Exception:
                        pass
            elif task.mode == "draft" or not (setting and bool(getattr(setting, "daily_rhythm_enabled", True))):
                # Drafts and non-rhythm publishes won't trigger post-publish browse -> return phone to Home screen
                await exit_xhs_to_home_safe(rt.driver, setting=setting)

        except Exception as exc:
            await self._update_task(
                task_id,
                status="failed",
                progress="发布异常",
                error=format_exc_reason(exc, platform=rt.platform),
                completed=True,
            )
            if task.auto_resume_worker and was_worker_running:
                try:
                    await self.workers.start_device(task.device_udid)
                except Exception:
                    pass
            elif "rt" in locals() and rt is not None:
                await exit_xhs_to_home_safe(rt.driver, setting=setting if "setting" in locals() else None)

    async def _analyze_shot(self, shot: bytes, xml: str = "") -> Any:
        if xml:
            try:
                return await analyze_screen(shot, xml)
            except TypeError:
                pass
        return await analyze_screen(shot)

    async def _dismiss_editor_keyboard(self, driver: Any) -> bool:
        """Close the publish-editor soft keyboard reliably on both iOS (XML/OCR '完成') and Android (dumpsys IME + KEYCODE_BACK)."""
        if is_android_driver(driver) and hasattr(driver, "hide_keyboard"):
            for _ in range(2):
                if await driver.hide_keyboard():
                    return True
                await asyncio.sleep(random.uniform(0.35, 0.55))
            return not (await driver.is_keyboard_visible() if hasattr(driver, "is_keyboard_visible") else False)

        for _ in range(3):
            shot = await driver.screenshot_bytes()
            xml = await driver.source_xml() if hasattr(driver, "source_xml") else ""
            perc = await self._analyze_shot(shot, xml)
            if perc.is_risk_blocked:
                raise RuntimeError("CAPTCHA_BLOCK")

            kbd_top = parse_xml_reply_ui(xml).get("keyboard_top") if xml else None
            done_xy: tuple[float, float] | None = None
            if xml and hasattr(driver, "window_size"):
                win_w, win_h = await driver.window_size()
                done_xy = find_xml_action_button(xml, win_w, win_h, ("完成", "收起"))
            if done_xy is None:
                done_blk = find_block([b for b in perc.blocks if 0.42 <= b.cy <= 0.72 and b.cx >= 0.72], ("完成", "收起"))
                if done_blk is not None:
                    done_xy = (done_blk.cx, done_blk.cy)

            if kbd_top is None and done_xy is None:
                return True

            if done_xy is not None:
                await driver.tap_norm(done_xy[0], done_xy[1])
            else:
                await driver.tap_norm(0.48, 0.075)
            await asyncio.sleep(random.uniform(0.55, 0.85))
        return False

    async def _mark_ai_content_declaration(self, task_id: int, driver: Any) -> bool:
        """Locate and toggle Xiaohongshu's AI-generated content declaration on the publish editor."""
        await self._update_task(task_id, progress="正在勾选小红书「AI 生成内容」声明...")
        ai_cues = ("含AI合成内容", "含AI合成", "AI生成", "AI合成", "AI创作", "AI内容", "含AI", "由AI")
        decl_entry_cues = ("笔记内容声明", "内容声明", "自主声明", "添加声明", "标记或声明")

        for attempt in range(3):
            shot = await driver.screenshot_bytes()
            xml = await driver.source_xml() if hasattr(driver, "source_xml") else ""
            if xml and parse_xml_reply_ui(xml).get("keyboard_top") is not None:
                await self._dismiss_editor_keyboard(driver)
                shot = await driver.screenshot_bytes()
                xml = await driver.source_xml() if hasattr(driver, "source_xml") else ""
            elif is_android_driver(driver) and hasattr(driver, "is_keyboard_visible") and await driver.is_keyboard_visible():
                await self._dismiss_editor_keyboard(driver)
                shot = await driver.screenshot_bytes()
                xml = await driver.source_xml() if hasattr(driver, "source_xml") else ""
            perc = await self._analyze_shot(shot, xml)
            if perc.is_risk_blocked:
                raise RuntimeError("CAPTCHA_BLOCK")

            ai_xy = await self._resolve_button_xy(
                driver, perc, ai_cues, include_accessible_rows=True, ignore_spaces=True
            )
            if ai_xy is None:
                entry_xy = await self._resolve_button_xy(
                    driver, perc, decl_entry_cues, include_accessible_rows=True, ignore_spaces=True
                )
                # Scroll down before ever falling back to '高级选项' (on current XHS builds '高级选项' sits above '笔记内容声明')
                if entry_xy is None and attempt == 2:
                    adv_xy = await self._resolve_button_xy(
                        driver, perc, ("高级选项",), include_accessible_rows=True, ignore_spaces=True
                    )
                    if adv_xy is not None:
                        await driver.tap_norm(adv_xy[0], adv_xy[1])
                        await asyncio.sleep(random.uniform(0.85, 1.35))
                        shot = await driver.screenshot_bytes()
                        perc = await analyze_screen(shot)
                        if perc.is_risk_blocked:
                            raise RuntimeError("CAPTCHA_BLOCK")
                        entry_xy = await self._resolve_button_xy(
                            driver, perc, decl_entry_cues, include_accessible_rows=True, ignore_spaces=True
                        )

                if entry_xy is not None:
                    if entry_xy[1] > 0.875:
                        await driver.swipe_norm(0.50, 0.65, 0.50, 0.42, duration_ms=280, bezier=False)
                        await asyncio.sleep(0.65)
                        shot = await driver.screenshot_bytes()
                        perc = await analyze_screen(shot)
                        entry_xy = await self._resolve_button_xy(
                            driver, perc, decl_entry_cues, include_accessible_rows=True, ignore_spaces=True
                        ) or entry_xy
                    await driver.tap_norm(entry_xy[0], entry_xy[1])
                    await asyncio.sleep(random.uniform(0.85, 1.35))
                    shot = await driver.screenshot_bytes()
                    perc = await analyze_screen(shot)
                    if perc.is_risk_blocked:
                        raise RuntimeError("CAPTCHA_BLOCK")
                    ai_xy = await self._resolve_button_xy(
                        driver, perc, ai_cues, include_accessible_rows=True, ignore_spaces=True
                    )

            if ai_xy is not None:
                win_w_d, win_h_d = await driver.window_size() if hasattr(driver, "window_size") else (414.0, 896.0)
                pre_radio = _sample_radio_stats(shot, 0.898, ai_xy[1])
                unneeded_xy = await self._resolve_button_xy(
                    driver, perc, ("无需声明",), include_accessible_rows=True, ignore_spaces=True
                )
                await driver.tap_norm(ai_xy[0], ai_xy[1])
                await asyncio.sleep(random.uniform(0.60, 0.95))
                shot2 = await driver.screenshot_bytes()
                xml2 = await driver.source_xml() if hasattr(driver, "source_xml") else ""
                perc2 = await self._analyze_shot(shot2, xml2)
                if perc2.is_risk_blocked:
                    raise RuntimeError("CAPTCHA_BLOCK")

                decl_sheet_open = any(
                    k in _compact_ws(perc2.full_text) for k in ("无需声明", "原创声明", "内容为自行拍摄")
                )
                radio_verified = True
                # Prefer native XML Switch/RadioButton checked state (immune to Light Mode vs Dark Mode luminance)
                ai_xml_state = find_xml_row_switch_state(xml2, win_w_d, win_h_d, ai_cues) if xml2 else None
                if ai_xml_state is not None:
                    if not ai_xml_state[0]:
                        await driver.tap_norm(ai_xml_state[1], ai_xml_state[2], jitter=False)
                        await asyncio.sleep(random.uniform(0.55, 0.85))
                        shot2 = await driver.screenshot_bytes()
                        xml2 = await driver.source_xml() if hasattr(driver, "source_xml") else ""
                        perc2 = await self._analyze_shot(shot2, xml2)
                        if perc2.is_risk_blocked:
                            raise RuntimeError("CAPTCHA_BLOCK")
                        ai_xml_state2 = find_xml_row_switch_state(xml2, win_w_d, win_h_d, ai_cues) if xml2 else None
                        radio_verified = bool(ai_xml_state2 and ai_xml_state2[0])
                elif decl_sheet_open and pre_radio is not None:
                    post_radio = _sample_radio_stats(shot2, 0.898, ai_xy[1])
                    changed = bool(
                        post_radio is not None
                        and (abs(post_radio[0] - pre_radio[0]) >= 15.0 or abs(post_radio[1] - pre_radio[1]) >= 0.15)
                    )
                    if not changed:
                        # Retry tapping the right-hand radio circle directly in case row label tap didn't toggle
                        await driver.tap_norm(0.898, ai_xy[1], jitter=False)
                        await asyncio.sleep(random.uniform(0.60, 0.90))
                        shot2 = await driver.screenshot_bytes()
                        xml2 = await driver.source_xml() if hasattr(driver, "source_xml") else ""
                        perc2 = await self._analyze_shot(shot2, xml2)
                        if perc2.is_risk_blocked:
                            raise RuntimeError("CAPTCHA_BLOCK")
                        post_radio2 = _sample_radio_stats(shot2, 0.898, ai_xy[1])
                        changed = bool(
                            post_radio2 is not None
                            and (abs(post_radio2[0] - pre_radio[0]) >= 15.0 or abs(post_radio2[1] - pre_radio[1]) >= 0.15)
                        )
                        decl_sheet_open = any(
                            k in _compact_ws(perc2.full_text) for k in ("无需声明", "原创声明", "内容为自行拍摄")
                        )
                    if decl_sheet_open and not changed and unneeded_xy is not None:
                        unneeded_stats = _sample_radio_stats(shot2, 0.898, unneeded_xy[1])
                        if unneeded_stats is not None and unneeded_stats[1] >= 0.30:
                            radio_verified = False

                # Also enable 原创声明 switch if it is currently OFF (XML native Switch state first, luma fallback for iOS).
                if decl_sheet_open:
                    yuanc_xml_state = find_xml_row_switch_state(xml2, win_w_d, win_h_d, ("原创声明", "原创")) if xml2 else None
                    if yuanc_xml_state is not None:
                        if not yuanc_xml_state[0]:
                            await driver.tap_norm(yuanc_xml_state[1], yuanc_xml_state[2], jitter=False)
                            await asyncio.sleep(random.uniform(0.40, 0.65))
                            shot2 = await driver.screenshot_bytes()
                            xml2 = await driver.source_xml() if hasattr(driver, "source_xml") else ""
                            perc2 = await self._analyze_shot(shot2, xml2)
                            if perc2.is_risk_blocked:
                                raise RuntimeError("CAPTCHA_BLOCK")
                    else:
                        yuanc_xy = await self._resolve_button_xy(
                            driver, perc2, ("原创声明",), include_accessible_rows=True, ignore_spaces=True
                        )
                        if yuanc_xy is not None:
                            pre_switch = _sample_radio_stats(shot2, 0.898, yuanc_xy[1])
                            if pre_switch is not None and pre_switch[0] < 180.0:
                                await driver.tap_norm(0.898, yuanc_xy[1], jitter=False)
                                await asyncio.sleep(random.uniform(0.40, 0.65))
                                shot2 = await driver.screenshot_bytes()
                                perc2 = await analyze_screen(shot2)
                                if perc2.is_risk_blocked:
                                    raise RuntimeError("CAPTCHA_BLOCK")
                                post_switch = _sample_radio_stats(shot2, 0.898, yuanc_xy[1])
                                if post_switch is not None and post_switch[0] < 180.0:
                                    await driver.tap_norm(0.898, yuanc_xy[1], jitter=False)
                                    await asyncio.sleep(random.uniform(0.40, 0.65))
                                    shot2 = await driver.screenshot_bytes()
                                    perc2 = await analyze_screen(shot2)

                confirm_btn = find_block(perc2.blocks, ("确定", "完成", "保存"))
                if confirm_btn:
                    await driver.tap_norm(confirm_btn.cx, confirm_btn.cy)
                    await asyncio.sleep(random.uniform(0.55, 0.90))
                    shot2 = await driver.screenshot_bytes()
                    perc2 = await analyze_screen(shot2)
                elif decl_sheet_open:
                    # Tap high header area above Title/Body so dismissing sheet never refocuses text & opens keyboard
                    await driver.tap_norm(0.48, 0.075)
                    await asyncio.sleep(random.uniform(0.55, 0.90))
                    shot2 = await driver.screenshot_bytes()
                    perc2 = await analyze_screen(shot2)
                    if any(k in _compact_ws(perc2.full_text) for k in ("无需声明", "原创声明", "内容为自行拍摄")):
                        await driver.swipe_norm(0.50, 0.52, 0.50, 0.88, duration_ms=300)
                        await asyncio.sleep(random.uniform(0.55, 0.85))
                        shot2 = await driver.screenshot_bytes()
                        perc2 = await analyze_screen(shot2)
                else:
                    close_btn = find_block(perc2.blocks, ("关闭", "返回"))
                    if close_btn and not find_block(perc2.blocks, ("发笔记", "发布笔记", "存草稿")):
                        await driver.tap_norm(close_btn.cx, close_btn.cy)
                        await asyncio.sleep(random.uniform(0.55, 0.90))
                        shot2 = await driver.screenshot_bytes()
                        perc2 = await analyze_screen(shot2)

                still_open = any(k in _compact_ws(perc2.full_text) for k in ("无需声明", "原创声明"))
                if radio_verified and not still_open:
                    return True
                if not radio_verified:
                    return False

            if attempt < 2:
                await driver.swipe_norm(0.5, 0.72, 0.5, 0.36, duration_ms=random.randint(290, 420))
                await asyncio.sleep(random.uniform(0.65, 1.1))

        return False

    async def _input_body_with_tags(
        self, driver: Any, content: str, tags: list[str], *, humanize_typing: bool = True
    ) -> None:
        """Type body prose and insert hashtags interactively so Xiaohongshu converts them into clickable topic tags."""
        prose, merged_tags = _split_body_and_tags(content, tags)
        if prose:
            await driver.input_text(prose, submit=False, humanize=humanize_typing, allow_pasteboard=False)
            await asyncio.sleep(random.uniform(0.35, 0.75))
        if not merged_tags:
            return
        if prose:
            await driver.input_text("\n", submit=False, humanize=False, allow_pasteboard=False)
            await asyncio.sleep(random.uniform(0.22, 0.45))

        for tag in merged_tags[:10]:
            await driver.input_text(f"#{tag}", submit=False, humanize=humanize_typing, allow_pasteboard=False)
            await asyncio.sleep(random.uniform(0.75, 1.35))
            shot = await driver.screenshot_bytes()
            perc = await analyze_screen(shot)
            # Look for topic autocomplete suggestions (usually showing browse count like "万" / "浏览" or exact tag)
            suggestion = None
            for b in perc.blocks:
                if b.cy > 0.35 and (tag in b.text) and ("浏览" in b.text or "万" in b.text or "笔记" in b.text):
                    suggestion = b
                    break
            if suggestion is None:
                # Fallback: pick any standalone tag row below the input cursor region that isn't the '#tag' text itself
                for b in perc.blocks:
                    if 0.42 <= b.cy <= 0.72 and tag in b.text and not b.text.strip().startswith("#"):
                        suggestion = b
                        break
            if suggestion:
                await driver.tap_norm(suggestion.cx, suggestion.cy)
                await asyncio.sleep(random.uniform(0.30, 0.65))
            else:
                await driver.input_text(" ", submit=False, humanize=False, allow_pasteboard=False)
                await asyncio.sleep(random.uniform(0.18, 0.35))

    async def _snap_and_check_risk(self, driver: Any) -> Any:
        shot = await driver.screenshot_bytes()
        perc = await analyze_screen(shot)
        if perc.is_risk_blocked:
            raise RuntimeError("CAPTCHA_BLOCK")
        return perc

    async def _dismiss_common_alerts(self, driver: Any, perc: Any) -> Any:
        for _ in range(2):
            btn = find_block(perc.blocks, XHS_POPUP_DISMISS_CUES)
            if not btn:
                break
            await driver.tap_norm(btn.cx, btn.cy)
            await asyncio.sleep(random.uniform(0.7, 1.2))
            perc = await self._snap_and_check_risk(driver)
        return perc

    async def _ensure_xhs_open_picker(
        self, task_id: int, driver: Any, *, pre_warmup: bool
    ) -> Any:
        await self._update_task(task_id, progress="正在打开小红书并进入发布选图页...")
        xhs_app_id = driver_xhs_app_id(driver)
        await driver.launch_app(xhs_app_id)
        await asyncio.sleep(random.uniform(1.6, 2.5))

        if hasattr(driver, "active_app_bundle_id"):
            fg = await driver.active_app_bundle_id()
            if fg and not is_xhs_app_id(fg):
                await driver.launch_app(xhs_app_id)
                await asyncio.sleep(random.uniform(1.4, 2.2))

        perc = await self._snap_and_check_risk(driver)
        perc = await self._dismiss_common_alerts(driver, perc)

        def _has_main_tab_bar(p: Any) -> bool:
            bottom_hits = {b.text.strip() for b in p.blocks if b.cy > 0.86}
            if len(XHS_BOTTOM_TAB_LABELS & bottom_hits) >= 2:
                return True
            if any(t in bottom_hits for t in ("首页", "消息")) and ("我" in bottom_hits or "市集" in bottom_hits or "购物" in bottom_hits):
                return True
            return False

        def _is_plus_action_sheet(p: Any) -> bool:
            return "从相册选择" in p.full_text and any(k in p.full_text for k in ("写文字", "拍摄与直播", "取消"))

        # Ensure we start on a Xiaohongshu main tab screen with bottom '+' visible (or '+' sheet already open)
        if not _has_main_tab_bar(perc) and not _is_plus_action_sheet(perc):
            for _ in range(2):
                back_btn = find_block([b for b in perc.blocks if b.cy < 0.14 and b.cx < 0.22], ("<", "返回", "关闭"))
                if back_btn:
                    await driver.tap_norm(back_btn.cx, back_btn.cy)
                    await asyncio.sleep(random.uniform(0.8, 1.3))
                else:
                    await driver.tap_norm(0.07, 0.07)
                    await asyncio.sleep(random.uniform(0.8, 1.2))
                perc = await self._snap_and_check_risk(driver)
                if _has_main_tab_bar(perc) or _is_plus_action_sheet(perc):
                    break

        if not _has_main_tab_bar(perc) and not _is_plus_action_sheet(perc):
            if hasattr(driver, "terminate_app"):
                await driver.terminate_app(xhs_app_id)
                await asyncio.sleep(0.8)
            await driver.launch_app(xhs_app_id)
            await asyncio.sleep(random.uniform(1.8, 2.6))
            perc = await self._snap_and_check_risk(driver)
            perc = await self._dismiss_common_alerts(driver, perc)

        if pre_warmup and _has_main_tab_bar(perc):
            await self._update_task(task_id, progress="发布前拟人热身浏览 1~2 屏...")
            home_tab = find_block([b for b in perc.blocks if b.cy > 0.88 and b.cx < 0.25], ("首页",))
            if home_tab:
                await driver.tap_norm(home_tab.cx, home_tab.cy)
                await asyncio.sleep(random.uniform(1.0, 1.7))
            for _ in range(random.randint(1, 2)):
                rx = random.uniform(0.44, 0.56)
                await driver.swipe_norm(
                    rx,
                    random.uniform(0.68, 0.77),
                    rx + random.uniform(-0.04, 0.04),
                    random.uniform(0.28, 0.44),
                    duration_ms=random.randint(300, 460),
                    bezier=True,
                )
                await asyncio.sleep(random.uniform(1.8, 3.2))
            perc = await self._snap_and_check_risk(driver)

        for attempt in range(2):
            if not _is_plus_action_sheet(perc):
                # Re-verify we haven't drifted off main tabs before pressing '+'
                if not _has_main_tab_bar(perc):
                    home_tab = find_block([b for b in perc.blocks if b.cy > 0.82 and b.cx < 0.25], ("首页",))
                    if home_tab:
                        await driver.tap_norm(home_tab.cx, home_tab.cy)
                        await asyncio.sleep(1.0)
                # Resolve '+' via XML TabBar first (avoids pressing Android 3-button Home bar at y=0.94!)
                xml_tabs = parse_xml_tab_bar(getattr(perc, "source_xml", ""))
                plus_xy = xml_tabs.get("发布") or xml_tabs.get("发布标签")
                if plus_xy is None and xml_tabs:
                    tab_ys = [pt[1] for pt in xml_tabs.values()]
                    plus_xy = (0.50, sum(tab_ys) / len(tab_ys))
                if plus_xy is None:
                    bottom_ocr_ys = [b.cy for b in perc.blocks if b.cy > 0.82 and b.text.strip() in XHS_BOTTOM_TAB_LABELS]
                    plus_xy = (0.50, (sum(bottom_ocr_ys) / len(bottom_ocr_ys)) if bottom_ocr_ys else 0.94)
                await driver.tap_norm(plus_xy[0], plus_xy[1])
                await asyncio.sleep(random.uniform(1.3, 2.1))
                perc = await self._snap_and_check_risk(driver)
                perc = await self._dismiss_common_alerts(driver, perc)

            if _is_plus_action_sheet(perc):
                album_row = find_block(perc.blocks, XHS_ACTION_SHEET_CUES)
                await driver.tap_norm(album_row.cx if album_row else 0.50, album_row.cy if album_row else 0.72)
                await asyncio.sleep(random.uniform(1.4, 2.2))
                perc = await self._snap_and_check_risk(driver)
                perc = await self._dismiss_common_alerts(driver, perc)
            elif not find_block(perc.blocks, ("下一步",)) and any(k in perc.full_text for k in XHS_CAMERA_CUES):
                album_btn = find_block(perc.blocks, ("从相册选择", "相册"))
                if album_btn:
                    await driver.tap_norm(album_btn.cx, album_btn.cy)
                    await asyncio.sleep(random.uniform(1.0, 1.6))
                    perc = await self._snap_and_check_risk(driver)

            fg_now = await driver.active_app_bundle_id() if hasattr(driver, "active_app_bundle_id") else ""
            is_ios_photos = (not is_android_driver(driver)) and ("图库" in perc.full_text and "下一步" not in perc.full_text)
            in_xhs_picker = (
                not _is_plus_action_sheet(perc)
                and (
                    "下一步" in perc.full_text
                    or "最近项目" in perc.full_text
                    or "所有照片" in perc.full_text
                    or ("相册" in perc.full_text and not is_ios_photos)
                    or ("全部" in perc.full_text and ("视频" in perc.full_text or "照片" in perc.full_text or "图片" in perc.full_text or "实况" in perc.full_text))
                )
            )
            if (not fg_now or is_xhs_app_id(fg_now)) and not is_ios_photos and (
                in_xhs_picker or any(k in perc.full_text for k in XHS_EDITOR_CUES)
            ):
                return perc
            if fg_now and not is_xhs_app_id(fg_now):
                await driver.launch_app(xhs_app_id)
                await asyncio.sleep(1.2)
                perc = await self._snap_and_check_risk(driver)
            elif attempt == 0:
                await asyncio.sleep(0.8)

        raise RuntimeError(f"未能进入小红书选图页面（当前场景：{perc.scene} / 识别：{perc.full_text[:45] or '空屏或未解锁'}）")

    async def _capture_picker_state(
        self, driver: Any
    ) -> tuple[Any, PickerLayout | None, Image.Image | None]:
        shot = await driver.screenshot_bytes()
        perc = await analyze_screen(shot)
        if perc.is_risk_blocked:
            raise RuntimeError("CAPTCHA_BLOCK")
        if any(k in perc.full_text for k in XHS_EDITOR_CUES):
            return perc, None, None
        if not hasattr(driver, "source_xml") or not hasattr(driver, "window_size"):
            return perc, None, None
        try:
            with Image.open(io.BytesIO(shot)) as im:
                screen_img = im.convert("RGB")
        except Exception:
            return perc, None, None
        xml_text = await driver.source_xml()
        win_w, win_h = await driver.window_size()
        layout = parse_picker_xml(xml_text, win_w, win_h)
        return perc, layout, screen_img

    async def _resolve_button_xy(
        self,
        driver: Any,
        perc: Any,
        cues: tuple[str, ...],
        *,
        exact_fallback: str | None = None,
        include_accessible_rows: bool = False,
        ignore_spaces: bool = False,
    ) -> tuple[float, float] | None:
        btn = _find_block_compact(perc.blocks, cues) if ignore_spaces else find_block(perc.blocks, cues)
        if btn is None and exact_fallback:
            btn = next((b for b in perc.blocks if b.text.strip() == exact_fallback), None)
        if btn is not None:
            return btn.cx, btn.cy
        if hasattr(driver, "source_xml") and hasattr(driver, "window_size"):
            xml_text = await driver.source_xml()
            win_w, win_h = await driver.window_size()
            xml_cues = (*cues, exact_fallback) if exact_fallback else cues
            return find_xml_action_button(
                xml_text,
                win_w,
                win_h,
                xml_cues,
                include_accessible_rows=include_accessible_rows,
            )
        return None

    async def _locate_target_with_nudges(
        self,
        driver: Any,
        target_vecs: list[Any],
        target_idx: int,
        perc: Any,
        layout: PickerLayout,
        screen_img: Image.Image,
        *,
        media_kind: str = "image",
        expected_durations: list[float | None] | None = None,
    ) -> tuple[Any, PickerLayout | None, Image.Image | None, PickerCell | None]:
        newest_first = is_android_driver(driver)
        for _ in range(3):
            tappable, clipped, clip_dir, _ = find_matching_cell(
                target_vecs,
                target_idx,
                layout,
                screen_img,
                media_kind=media_kind,
                expected_durations=expected_durations,
                newest_first=newest_first,
            )
            if tappable is not None:
                return perc, layout, screen_img, tappable
            if clipped is None or not clip_dir:
                break
            prev_sig = _picker_layout_signature(layout)
            if clip_dir == "clipped_bottom":
                await driver.swipe_norm(0.50, 0.58, 0.50, 0.36, duration_ms=280, bezier=False)
            else:
                await driver.swipe_norm(0.50, 0.36, 0.50, 0.58, duration_ms=280, bezier=False)
            await asyncio.sleep(0.55)
            perc, new_layout, new_img = await self._capture_picker_state(driver)
            if new_layout is None or new_img is None:
                return perc, new_layout, new_img, None
            layout, screen_img = new_layout, new_img
            if _picker_layout_signature(layout) == prev_sig:
                tappable2, _, _, _ = find_matching_cell(
                    target_vecs,
                    target_idx,
                    layout,
                    screen_img,
                    media_kind=media_kind,
                    expected_durations=expected_durations,
                )
                return perc, layout, screen_img, tappable2
        return perc, layout, screen_img, None

    async def _sweep_for_target(
        self,
        driver: Any,
        target_vecs: list[Any],
        target_idx: int,
        perc: Any,
        layout: PickerLayout,
        screen_img: Image.Image,
        *,
        swipe_args: tuple[float, float, float, float],
        max_swipes: int,
        media_kind: str = "image",
        expected_durations: list[float | None] | None = None,
    ) -> tuple[Any, PickerLayout | None, Image.Image | None, PickerCell | None]:
        fx, fy, tx, ty = swipe_args
        for _ in range(max_swipes):
            prev_sig = _picker_layout_signature(layout)
            await driver.swipe_norm(fx, fy, tx, ty, duration_ms=300, bezier=False)
            await asyncio.sleep(0.60)
            perc, new_layout, new_img = await self._capture_picker_state(driver)
            if new_layout is None or new_img is None:
                return perc, new_layout, new_img, None
            layout, screen_img = new_layout, new_img
            perc, layout2, img2, found = await self._locate_target_with_nudges(
                driver,
                target_vecs,
                target_idx,
                perc,
                layout,
                screen_img,
                media_kind=media_kind,
                expected_durations=expected_durations,
            )
            if layout2 is None or img2 is None:
                return perc, layout2, img2, None
            layout, screen_img = layout2, img2
            if found is not None:
                return perc, layout, screen_img, found
            if _picker_layout_signature(layout) == prev_sig:
                break
        return perc, layout, screen_img, None

    async def _pick_visual_media_cells(
        self,
        task_id: int,
        driver: Any,
        target_vecs: list[Any],
        perc: Any,
        layout: PickerLayout,
        screen_img: Image.Image,
        *,
        media_kind: str = "image",
        expected_durations: list[float | None] | None = None,
    ) -> tuple[Any, PickerLayout | None]:
        total = len(target_vecs)
        unit_label = "个待发布视频" if media_kind == "video" else "张待发布图片"
        for target_idx in range(total):
            await self._update_task(
                task_id, progress=f"正在视觉匹配并勾选第 {target_idx + 1}/{total} {unit_label}..."
            )
            perc, layout2, img2, found = await self._locate_target_with_nudges(
                driver,
                target_vecs,
                target_idx,
                perc,
                layout,
                screen_img,
                media_kind=media_kind,
                expected_durations=expected_durations,
            )
            if layout2 is None or img2 is None:
                return perc, layout2
            layout, screen_img = layout2, img2

            # For videos, immediately switch to the '视频' tab BEFORE sweeping through hundreds of photos!
            if found is None and media_kind == "video" and layout.videos_tab_center and not layout.videos_tab_selected:
                await driver.tap_norm(*layout.videos_tab_center, jitter=False)
                await asyncio.sleep(1.0)
                perc, layout2, img2 = await self._capture_picker_state(driver)
                if layout2 is None or img2 is None:
                    return perc, layout2
                layout, screen_img = layout2, img2
                perc, layout2, img2, found = await self._locate_target_with_nudges(
                    driver,
                    target_vecs,
                    target_idx,
                    perc,
                    layout,
                    screen_img,
                    media_kind=media_kind,
                    expected_durations=expected_durations,
                )
                if layout2 is None or img2 is None:
                    return perc, layout2
                layout, screen_img = layout2, img2

            if found is None:
                # Bounded downward sweep toward newest items
                perc, layout2, img2, found = await self._sweep_for_target(
                    driver,
                    target_vecs,
                    target_idx,
                    perc,
                    layout,
                    screen_img,
                    swipe_args=(0.50, 0.62, 0.50, 0.28),
                    max_swipes=3 if media_kind == "video" else 4,
                    media_kind=media_kind,
                    expected_durations=expected_durations,
                )
                if layout2 is None or img2 is None:
                    return perc, layout2
                layout, screen_img = layout2, img2

            if found is None:
                # Bounded upward sweep (capped tightly for videos so picker never scrolls wildly)
                perc, layout2, img2, found = await self._sweep_for_target(
                    driver,
                    target_vecs,
                    target_idx,
                    perc,
                    layout,
                    screen_img,
                    swipe_args=(0.50, 0.30, 0.50, 0.72),
                    max_swipes=4 if media_kind == "video" else 6,
                    media_kind=media_kind,
                    expected_durations=expected_durations,
                )
                if layout2 is None or img2 is None:
                    return perc, layout2
                layout, screen_img = layout2, img2

            if found is None and media_kind != "video" and layout.photos_tab_center and not layout.photos_tab_selected:
                # Switch to '照片' tab for images and do a bounded rescan
                await driver.tap_norm(*layout.photos_tab_center, jitter=False)
                await asyncio.sleep(1.0)
                perc, layout2, img2 = await self._capture_picker_state(driver)
                if layout2 is None or img2 is None:
                    return perc, layout2
                layout, screen_img = layout2, img2
                perc, layout2, img2, found = await self._locate_target_with_nudges(
                    driver,
                    target_vecs,
                    target_idx,
                    perc,
                    layout,
                    screen_img,
                    media_kind=media_kind,
                    expected_durations=expected_durations,
                )
                if layout2 is None or img2 is None:
                    return perc, layout2
                layout, screen_img = layout2, img2
                if found is None:
                    perc, layout2, img2, found = await self._sweep_for_target(
                        driver,
                        target_vecs,
                        target_idx,
                        perc,
                        layout,
                        screen_img,
                        swipe_args=(0.50, 0.70, 0.50, 0.24),
                        max_swipes=4,
                        media_kind=media_kind,
                        expected_durations=expected_durations,
                    )
                    if layout2 is None or img2 is None:
                        return perc, layout2
                    layout, screen_img = layout2, img2
                if found is None:
                    perc, layout2, img2, found = await self._sweep_for_target(
                        driver,
                        target_vecs,
                        target_idx,
                        perc,
                        layout,
                        screen_img,
                        swipe_args=(0.50, 0.30, 0.50, 0.74),
                        max_swipes=4,
                        media_kind=media_kind,
                        expected_durations=expected_durations,
                    )
                    if layout2 is None or img2 is None:
                        return perc, layout2
                    layout, screen_img = layout2, img2

            if found is None:
                raise RuntimeError(
                    f"未能在小红书相册中匹配到第 {target_idx + 1}/{total} {unit_label}（已停止选择，避免误选相册中其他照片或视频）"
                )

            prev_count = layout.selected_count
            tap_x = found.btn_cx / layout.win_w
            tap_y = found.btn_cy / layout.win_h
            confirmed = False
            for tap_try in range(2):
                await driver.tap_norm(tap_x, tap_y, jitter=False)
                await asyncio.sleep(random.uniform(0.50, 0.80))
                perc, post_layout, post_img = await self._capture_picker_state(driver)
                if post_layout is None or post_img is None:
                    return perc, post_layout
                layout, screen_img = post_layout, post_img
                if layout.selected_count > prev_count or _nearest_cell_selected(layout, found):
                    confirmed = True
                    break
                if tap_try == 0:
                    re_cell = _find_nearest_unselected_cell(layout, found, media_kind=media_kind)
                    if media_kind == "video" and re_cell is not None:
                        # Single-video tabs sometimes open preview on cell-center tap instead of corner button
                        tap_x = (re_cell.x + re_cell.w / 2.0) / layout.win_w
                        tap_y = (re_cell.y + re_cell.h / 2.0) / layout.win_h
                    elif re_cell is not None:
                        tap_x = re_cell.btn_cx / layout.win_w
                        tap_y = re_cell.btn_cy / layout.win_h

            if not confirmed:
                raise RuntimeError(
                    f"已定位第 {target_idx + 1}/{total} {unit_label}但勾选未生效（当前已选 {layout.selected_count} 项），已中止以防错发"
                )

        return perc, layout

    async def _advance_to_editor(
        self,
        task_id: int,
        driver: Any,
        image_count: int,
        media_paths: list[Path] | None = None,
        *,
        media_kind: str = "image",
    ) -> Any:
        await self._update_task(
            task_id,
            progress="正在选取刚推送的待发布视频..." if media_kind == "video" else f"正在选取刚推送的 {image_count} 张穿搭图...",
        )
        pick_total = 1 if media_kind == "video" else min(9, max(1, image_count))
        target_vecs = _load_target_vectors(media_paths)
        target_durs = _load_target_durations(media_paths) if media_kind == "video" else None
        perc, layout, screen_img = await self._capture_picker_state(driver)

        if target_vecs and layout is not None and screen_img is not None:
            perc, layout = await self._pick_visual_media_cells(
                task_id,
                driver,
                target_vecs,
                perc,
                layout,
                screen_img,
                media_kind=media_kind,
                expected_durations=target_durs,
            )
        elif not any(k in perc.full_text for k in XHS_EDITOR_CUES):
            # Fallback 3-column checkbox grid (used only when XML / image bytes are unavailable, e.g. mock drivers)
            for i in range(pick_total):
                col = i % 3
                row = i // 3
                cx = 0.291 + col * 0.333
                cy = 0.210 + row * 0.154
                await driver.tap_norm(cx, cy, jitter=True)
                await asyncio.sleep(random.uniform(0.32, 0.68))
            perc = await self._snap_and_check_risk(driver)

        if not any(k in perc.full_text for k in XHS_EDITOR_CUES):
            next_xy: tuple[float, float] | None = None
            if layout is not None and layout.next_btn_visible and layout.next_btn_center:
                if layout.selected_count <= 0:
                    raise RuntimeError("选图数量为 0，已中止点击「下一步」以防误触发空选状态")
                next_xy = layout.next_btn_center
            else:
                next_cues = ("下一步", "完成", "使用") if media_kind == "video" else ("下一步",)
                next_xy = await self._resolve_button_xy(driver, perc, next_cues)
            await driver.tap_norm(next_xy[0] if next_xy else 0.74, next_xy[1] if next_xy else 0.93)
            await asyncio.sleep(random.uniform(1.8, 2.8) if media_kind == "video" else random.uniform(1.4, 2.3))
            perc = await self._snap_and_check_risk(driver)

        # Filter/trim/edit stage often requires a second '下一步' (or '完成'/'使用' for video trimmers)
        edit_cues = ("下一步", "完成", "使用", "确认") if media_kind == "video" else ("下一步",)
        max_next_steps = 3 if media_kind == "video" else 2
        for _ in range(max_next_steps):
            if any(k in perc.full_text for k in XHS_EDITOR_CUES):
                return perc
            next2_xy = await self._resolve_button_xy(driver, perc, edit_cues)
            if next2_xy:
                await driver.tap_norm(next2_xy[0], next2_xy[1])
                await asyncio.sleep(random.uniform(1.6, 2.6) if media_kind == "video" else random.uniform(1.2, 2.0))
                perc = await self._snap_and_check_risk(driver)
            else:
                await asyncio.sleep(1.3 if media_kind == "video" else 1.1)
                perc = await self._snap_and_check_risk(driver)
                if any(k in perc.full_text for k in XHS_EDITOR_CUES):
                    return perc
                break

        raise RuntimeError(
            f"未识别到小红书笔记编辑页（当前场景：{perc.scene} / 识别：{perc.full_text[:45] or '空屏'}），已中止以防误触"
        )

    async def _execute_real_xhs_publish(
        self,
        task_id: int,
        driver: Any,
        title: str,
        content: str,
        tags: list[str],
        image_count: int,
        mode: str,
        mark_ai_content: bool = True,
        *,
        humanize_typing: bool = True,
        pre_warmup: bool = True,
        media_paths: list[Path] | None = None,
        media_kind: str = "image",
    ) -> tuple[bool, str]:
        try:
            perc = await self._ensure_xhs_open_picker(task_id, driver, pre_warmup=pre_warmup)
            if not any(k in perc.full_text for k in XHS_EDITOR_CUES):
                perc = await self._advance_to_editor(
                    task_id, driver, image_count, media_paths=media_paths, media_kind=media_kind
                )
        except RuntimeError as exc:
            return False, str(exc)

        # Editor page confirmed: fill title and content
        await self._update_task(task_id, progress="已确认进入编辑页，正在填写标题与正文标签...")
        title_field = find_block(perc.blocks, ("填写标题", "添加标题"))
        await driver.tap_norm(title_field.cx if title_field else 0.35, title_field.cy if title_field else 0.30)
        await asyncio.sleep(random.uniform(0.40, 0.80))
        await driver.input_text(title[:20], submit=False, humanize=humanize_typing, allow_pasteboard=False)
        await asyncio.sleep(random.uniform(0.40, 0.85))

        # Re-capture post-title layout (opening the keyboard shifts the editor and Title has lower hit-slop)
        body_shot = await driver.screenshot_bytes()
        body_xml = await driver.source_xml() if hasattr(driver, "source_xml") else ""
        body_perc = await analyze_screen(body_shot)
        if body_perc.is_risk_blocked:
            return False, "CAPTCHA_BLOCK"
        body_xy = find_xml_editor_body_xy(body_xml) if body_xml else None
        if body_xy is None:
            content_field = find_block(body_perc.blocks, ("添加正文", "正文", "分享此刻"))
            if content_field is not None:
                body_xy = (max(0.28, content_field.cx), min(0.46, content_field.cy + 0.06))
            else:
                fallback_cy = min(0.46, max(0.35, (title_field.cy + 0.11) if title_field else 0.35))
                body_xy = (0.35, fallback_cy)
        await driver.tap_norm(body_xy[0], body_xy[1])
        await asyncio.sleep(random.uniform(0.40, 0.75))
        await self._input_body_with_tags(driver, content, tags, humanize_typing=humanize_typing)
        await asyncio.sleep(random.uniform(0.45, 0.90))

        # Reliably dismiss keyboard (via XML/OCR '完成') before locating declaration rows or buttons
        await self._dismiss_editor_keyboard(driver)

        if mark_ai_content:
            try:
                ai_marked = await self._mark_ai_content_declaration(task_id, driver)
            except RuntimeError as exc:
                if str(exc) == "CAPTCHA_BLOCK":
                    return False, "CAPTCHA_BLOCK"
                raise
            if not ai_marked:
                return False, "未在发布页成功识别或勾选「含 AI 合成内容」声明，已中止提交（如需跳过请关闭 AI 内容声明开关）"

        await self._update_task(task_id, progress="正在提交存草稿..." if mode == "draft" else "正在点击发布笔记...")
        shot = await driver.screenshot_bytes()
        perc = await analyze_screen(shot)
        if perc.is_risk_blocked:
            return False, "CAPTCHA_BLOCK"
        if mode == "draft":
            draft_xy = await self._resolve_button_xy(driver, perc, ("存草稿", "保存草稿"))
            if not draft_xy:
                return False, "未在发布页识别到「存草稿」按钮"
            await driver.tap_norm(draft_xy[0], draft_xy[1])
            await asyncio.sleep(random.uniform(0.75, 1.15))
            confirm_shot = await driver.screenshot_bytes()
            confirm_perc = await analyze_screen(confirm_shot)
            if confirm_perc.is_risk_blocked:
                return False, "CAPTCHA_BLOCK"
            if any(k in _compact_ws(confirm_perc.full_text) for k in ("确认保存", "保存笔记至草稿箱")):
                save_xy = await self._resolve_button_xy(driver, confirm_perc, (), exact_fallback="保存")
                if not save_xy:
                    return False, "弹出保存草稿确认框后未识别到「保存」按钮"
                await driver.tap_norm(save_xy[0], save_xy[1])
        else:
            pub_xy = await self._resolve_button_xy(driver, perc, ("发笔记", "发布笔记"), exact_fallback="发布")
            if not pub_xy:
                return False, "未在发布页识别到「发笔记 / 发布笔记」按钮"
            await driver.tap_norm(pub_xy[0], pub_xy[1])

        # Post-publish OCR outcome verification to catch silent rejections, keyboard occlusion, or captchas
        await asyncio.sleep(random.uniform(3.0, 4.8))
        post_shot = await driver.screenshot_bytes()
        post_xml = await driver.source_xml() if hasattr(driver, "source_xml") else ""
        post_perc = await self._analyze_shot(post_shot, post_xml)
        if post_perc.is_risk_blocked:
            return False, "CAPTCHA_BLOCK"
        if mode == "draft" and any(k in _compact_ws(post_perc.full_text) for k in ("确认保存", "保存笔记至草稿箱")):
            return False, "点击「存草稿」后确认弹窗仍未关闭，未能确认存入草稿箱"
        for err_cue in ("包含敏感", "违规", "无法发布", "请修改", "发布失败", "网络异常", "审核不通过", "操作过于频繁"):
            if err_cue in post_perc.full_text:
                return False, f"发布页提示：{err_cue}"
        if mode != "draft":
            compact_post = _compact_ws(post_perc.full_text)
            still_on_editor = ("发笔记" in compact_post or "发布笔记" in compact_post) and any(
                k in compact_post for k in ("添加正文", "填写标题", "存草稿", "笔记内容声明")
            )
            if still_on_editor:
                return False, "点击「发笔记」后仍停留在发布编辑页（可能被键盘遮挡或表单未通过），未能确认发布成功"
        return True, ""
