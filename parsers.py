# -*- coding: utf-8 -*-
"""Multi-platform watermark-free media parser and downloader engine."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional

import yt_dlp

APP_DIR = Path(__file__).resolve().parent
_BUNDLED_BIN = APP_DIR.parent / "bin"
if _BUNDLED_BIN.exists():
    _cur_path = os.environ.get("PATH", "")
    if str(_BUNDLED_BIN) not in _cur_path:
        os.environ["PATH"] = str(_BUNDLED_BIN) + os.pathsep + _cur_path

def _default_download_dir() -> str:
    videos = Path.home() / "Videos"
    base = videos if videos.exists() else (Path.home() / "Desktop")
    return str(base / "无水印原片")

COOKIES_TXT = APP_DIR / "cookies.txt"
BILI_COOKIES_TXT = APP_DIR / "bili_cookies.txt"
_edge_cookie_lock_until = 0.0

MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 "
    "Mobile/15E148 Safari/604.1"
)
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class UserFacingError(Exception):
    """Error whose message is safe and friendly to show directly to the user."""


def extract_url(raw_text: str) -> str:
    """Extract first valid media URL or bare Bilibili BV ID from share text."""
    if not raw_text:
        return ""
    text = str(raw_text).strip()
    match = re.search(
        r"https?://[^\s<>\"'`\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+",
        text,
        flags=re.IGNORECASE,
    )
    if match:
        url = match.group(0)
        # Strip trailing Chinese/English punctuation commonly attached in share text
        url = url.rstrip("，。！？；：、】）》”’\"'.,!?;:)>]}")
        return url
    bv_match = re.search(r"\b(BV[0-9A-Za-z]{10})\b", text)
    if bv_match:
        return f"https://www.bilibili.com/video/{bv_match.group(1)}"
    return ""


def extract_all_urls(raw_text: str) -> list[str]:
    """Extract all unique media URLs or bare BV IDs in order from pasted text."""
    if not raw_text:
        return []
    text = str(raw_text).strip()
    found: list[str] = []
    seen: set[str] = set()
    url_re = re.compile(
        r"https?://[^\s<>\"'`\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+",
        flags=re.IGNORECASE,
    )
    for m in url_re.finditer(text):
        u = m.group(0).rstrip("，。！？；：、】）》”’\"'.,!?;:)>]}")
        if u and u not in seen:
            seen.add(u)
            found.append(u)
    for m in re.finditer(r"\b(BV[0-9A-Za-z]{10})\b", text):
        bv_url = f"https://www.bilibili.com/video/{m.group(1)}"
        if bv_url not in seen and m.group(1) not in " ".join(found):
            seen.add(bv_url)
            found.append(bv_url)
    return found


def normalize_media_key(url: str) -> str:
    """Return canonical deduplication key for a media URL."""
    if not url:
        return ""
    low = url.lower()
    if "douyin.com" in low or "iesdouyin.com" in low:
        aweme_id, _ = _find_douyin_aweme_id(url)
        if aweme_id:
            return f"douyin:{aweme_id}"
    if "bilibili.com" in low or "b23.tv" in low:
        m = re.search(r"\b(BV[0-9A-Za-z]{10})\b", url)
        if m:
            return f"bilibili:{m.group(1)}"
    if "xiaohongshu.com" in low:
        m = re.search(r"/(?:explore|item|discovery/item)/([0-9a-fA-F]{16,})", url)
        if m:
            return f"xhs:{m.group(1).lower()}"
    try:
        parsed = urllib.parse.urlparse(url)
        keep_q = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query)
            if not (k.startswith("utm_") or k.startswith("share_") or k in ("spm_id_from", "from_ssr", "from_aid", "ts", "region", "mid", "u_code", "did", "iid", "with_sec_did", "activity_info", "ug_share_id"))
        ]
        clean_q = urllib.parse.urlencode(sorted(keep_q))
        return urllib.parse.urlunparse((parsed.scheme, parsed.netloc.lower(), parsed.path.rstrip("/"), "", clean_q, ""))
    except Exception:
        return url.strip()


def resolve_save_dir(config: dict[str, Any], platform_name: str = "", author_name: str = "") -> Path:
    """Resolve target directory respecting organize_mode."""
    base = Path(config.get("download_dir") or _default_download_dir())
    mode = str(config.get("organize_mode") or "flat")
    if mode == "platform" and platform_name:
        return base / _clean_filename_part(platform_name, 16)
    if mode == "platform_author" and platform_name:
        p_dir = _clean_filename_part(platform_name, 16)
        a_dir = _clean_filename_part(author_name or "未知作者", 24)
        return base / p_dir / a_dir
    if mode == "date":
        return base / datetime.datetime.now().strftime("%Y-%m-%d")
    return base


def parse_timecode(ts: str) -> Optional[float]:
    """Parse 'SS', 'MM:SS', or 'HH:MM:SS' (with optional .ms) into seconds."""
    if ts is None:
        return None
    s = str(ts).strip()
    if not s:
        return None
    s = s.replace("：", ":")
    parts = s.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 1:
        sec = nums[0]
    elif len(nums) == 2:
        sec = nums[0] * 60 + nums[1]
    elif len(nums) == 3:
        sec = nums[0] * 3600 + nums[1] * 60 + nums[2]
    else:
        return None
    return sec if sec >= 0 else None


def _fmt_tc_slug(sec: Optional[float]) -> str:
    if sec is None:
        return "end"
    total = int(round(sec))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h > 0 else f"{m:02d}m{s:02d}s"


def trim_video_lossless(
    src_or_url: str,
    start_s: Optional[float],
    end_s: Optional[float],
    dest_path: Path,
    headers: Optional[dict[str, str]] = None,
) -> int:
    """Losslessly trim local or remote video using ffmpeg -c copy."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise UserFacingError("未找到 FFmpeg，无法执行无损片段截取。")
    if start_s is not None and end_s is not None and end_s <= start_s:
        raise UserFacingError("结束时间必须大于开始时间。")

    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if src_or_url.startswith(("http://", "https://")) and headers:
        hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items() if v)
        if hdr_lines:
            cmd += ["-headers", hdr_lines]
    if start_s is not None and start_s > 0:
        cmd += ["-ss", f"{start_s:.3f}"]
    cmd += ["-i", src_or_url]
    if end_s is not None:
        if start_s is not None and start_s > 0:
            cmd += ["-t", f"{end_s - start_s:.3f}"]
        else:
            cmd += ["-to", f"{end_s:.3f}"]
    cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(dest_path)]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0 or not dest_path.exists() or dest_path.stat().st_size < 4096:
        if dest_path.exists():
            try:
                dest_path.unlink()
            except OSError:
                pass
        raise RuntimeError((proc.stderr or "ffmpeg trim failed")[:200])
    return dest_path.stat().st_size


def detect_platform(url: str) -> dict[str, Any]:
    """Identify media platform and whether it is a domestic Chinese platform."""
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except Exception:
        host = ""

    mapping = [
        (("douyin.com", "iesdouyin.com"), "douyin", "抖音", True),
        (("bilibili.com", "b23.tv"), "bilibili", "B站", True),
        (("xiaohongshu.com", "xhslink.com"), "xiaohongshu", "小红书", True),
        (("kuaishou.com", "chenzhongtech.com"), "kuaishou", "快手", True),
        (("weibo.com", "weibo.cn"), "weibo", "微博", True),
        (("youtube.com", "youtu.be"), "youtube", "YouTube", False),
        (("tiktok.com",), "tiktok", "TikTok", False),
        (("x.com", "twitter.com"), "twitter", "X / Twitter", False),
        (("instagram.com",), "instagram", "Instagram", False),
    ]
    for domains, key, name, is_domestic in mapping:
        if any(host == d or host.endswith("." + d) for d in domains):
            return {"key": key, "name": name, "is_domestic": is_domestic}
    return {"key": "generic", "name": "通用平台", "is_domestic": False}


def _http_opener(no_proxy: bool = False) -> urllib.request.OpenerDirector:
    if no_proxy:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _http_get_text(
    url: str,
    headers: Optional[dict[str, str]] = None,
    no_proxy: bool = True,
    timeout: int = 15,
) -> tuple[str, str]:
    """Fetch URL and return (final_url, decoded_text)."""
    opener = _http_opener(no_proxy=no_proxy)
    req = urllib.request.Request(url, headers=headers or {})
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        try:
            text = raw.decode(charset, errors="replace")
        except LookupError:
            text = raw.decode("utf-8", errors="replace")
        return final_url, text


def _resolve_redirect_url(
    url: str,
    headers: Optional[dict[str, str]] = None,
    no_proxy: bool = True,
    timeout: int = 12,
) -> str:
    opener = _http_opener(no_proxy=no_proxy)
    req = urllib.request.Request(url, headers=headers or {})
    with opener.open(req, timeout=timeout) as resp:
        return resp.geturl()


def _find_douyin_aweme_id(text: str) -> tuple[str, bool]:
    """Return (aweme_id, is_note) from a Douyin URL."""
    for pat, is_note in [
        (r"/note/(\d+)", True),
        (r"/slides/(\d+)", True),
        (r"/video/(\d+)", False),
        (r"[?&]modal_id=(\d+)", False),
    ]:
        m = re.search(pat, text)
        if m:
            return m.group(1), is_note
    return "", False


def _extract_json_after_marker(text: str, marker: str) -> Any:
    idx = text.find(marker)
    if idx < 0:
        return None
    pos = idx + len(marker)
    while pos < len(text) and text[pos] in " \t\r\n":
        pos += 1
    if pos >= len(text) or text[pos] not in "{[":
        return None
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(text, pos)
    return obj


def _find_douyin_item(obj: Any) -> Optional[dict[str, Any]]:
    if isinstance(obj, dict):
        if "videoInfoRes" in obj and isinstance(obj["videoInfoRes"], dict):
            items = obj["videoInfoRes"].get("item_list")
            if isinstance(items, list) and items:
                return items[0]
        for v in obj.values():
            found = _find_douyin_item(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_douyin_item(v)
            if found:
                return found
    return None


def _format_duration(seconds: Any) -> str:
    try:
        sec = float(seconds)
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    total = int(round(sec))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _clean_filename_part(name: str, max_len: int = 36) -> str:
    if not name:
        return ""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", str(name))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned


def _human_mb(size_bytes: int) -> str:
    if not size_bytes or size_bytes <= 0:
        return ""
    mb = size_bytes / (1024 * 1024)
    if mb >= 100:
        return f"{mb:.0f} MB"
    return f"{mb:.1f} MB"


def _probe_douyin_tier(
    play_url: str,
    headers: dict[str, str],
    no_proxy: bool,
) -> Optional[dict[str, Any]]:
    """Probe a Douyin play endpoint with Range bytes=0-1 to get exact file size and CDN URL."""
    opener = _http_opener(no_proxy=no_proxy)
    probe_headers = dict(headers)
    probe_headers["Range"] = "bytes=0-1"
    req = urllib.request.Request(play_url, headers=probe_headers)
    try:
        with opener.open(req, timeout=10) as resp:
            cr = resp.headers.get("Content-Range") or ""
            cl = resp.headers.get("Content-Length") or ""
            total = 0
            if "/" in cr:
                tail = cr.rsplit("/", 1)[-1].strip()
                if tail.isdigit():
                    total = int(tail)
            elif cl.isdigit():
                total = int(cl)
            return {
                "play_url": play_url,
                "cdn_url": resp.geturl(),
                "size_bytes": total,
                "content_type": resp.headers.get("Content-Type") or "",
            }
    except Exception:
        return None


def _short_id(url: str) -> str:
    return hashlib.md5(url.encode("utf-8", errors="ignore")).hexdigest()[:8]


def _pick_first_url(node: Any) -> str:
    if isinstance(node, str) and node.startswith("http"):
        return node
    if isinstance(node, dict):
        ul = node.get("url_list")
        if isinstance(ul, list):
            for u in ul:
                if isinstance(u, str) and u.startswith("http"):
                    return u
        for k in ("url", "masterUrl", "urlDefault"):
            val = node.get(k)
            if isinstance(val, str) and val.startswith("http"):
                return val
    return ""


def parse_douyin(url: str, no_proxy: bool = True) -> Optional[dict[str, Any]]:
    """Parse Douyin video or image gallery share link into watermark-free URLs."""
    headers = {
        "User-Agent": MOBILE_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://www.douyin.com/",
    }
    try:
        aweme_id, is_note = _find_douyin_aweme_id(url)
        final_url = url
        if not aweme_id:
            final_url = _resolve_redirect_url(url, headers=headers, no_proxy=no_proxy)
            aweme_id, is_note = _find_douyin_aweme_id(final_url)
        if not aweme_id:
            return None

        share_urls = (
            [
                f"https://www.iesdouyin.com/share/note/{aweme_id}/",
                f"https://www.iesdouyin.com/share/video/{aweme_id}/",
            ]
            if is_note
            else [
                f"https://www.iesdouyin.com/share/video/{aweme_id}/",
                f"https://www.iesdouyin.com/share/note/{aweme_id}/",
            ]
        )

        item = None
        for share_url in share_urls:
            try:
                _, html = _http_get_text(share_url, headers=headers, no_proxy=no_proxy)
            except Exception:
                continue
            router_data = _extract_json_after_marker(html, "window._ROUTER_DATA =")
            if router_data is None:
                router_data = _extract_json_after_marker(html, "window._ROUTER_DATA=")
            if isinstance(router_data, dict):
                loader_data = router_data.get("loaderData", router_data)
                item = _find_douyin_item(loader_data)
                if item:
                    break

        if not item:
            return None

        title = (item.get("desc") or "").strip() or f"抖音作品_{aweme_id}"
        au_obj = item.get("author") or {}
        author = (au_obj.get("nickname") or "").strip() or "未知作者"
        sec_uid = (au_obj.get("sec_uid") or "").strip()
        author_info = {
            "name": author,
            "avatar": _pick_first_url(au_obj.get("avatar_larger") or au_obj.get("avatar_thumb")),
            "signature": (au_obj.get("signature") or "").strip(),
            "unique_id": str(au_obj.get("unique_id") or au_obj.get("short_id") or ""),
            "sec_uid": sec_uid,
            "profile_url": f"https://www.douyin.com/user/{sec_uid}" if sec_uid else "",
        }
        video_obj = item.get("video") or {}
        cover_url = _pick_first_url(video_obj.get("origin_cover")) or _pick_first_url(
            video_obj.get("cover")
        )
        raw_dur = video_obj.get("duration") or item.get("duration") or 0
        # Douyin duration is typically in milliseconds
        dur_sec = raw_dur / 1000.0 if isinstance(raw_dur, (int, float)) and raw_dur > 600 else raw_dur
        audio_url = _pick_first_url(((item.get("music") or {}).get("play_url")))

        images_raw = item.get("images") or []
        if isinstance(images_raw, list) and images_raw:
            images = []
            live_photos = []
            for idx, img in enumerate(images_raw, 1):
                u = _pick_first_url(img)
                if u:
                    images.append(u)
                if isinstance(img, dict) and isinstance(img.get("video"), dict):
                    lv_raw = _pick_first_url(img["video"].get("play_addr"))
                    if lv_raw:
                        lv_wm_free = lv_raw.replace("/playwm/", "/play/")
                        live_photos.append({"index": idx, "image_url": u, "video_url": lv_wm_free})
            if images:
                if not cover_url:
                    cover_url = images[0]
                lp_tag = f" + {len(live_photos)} 实况" if live_photos else ""
                qualities = [{"id": "best", "label": f"全部无水印原图 ({len(images)} 张{lp_tag})"}]
                if audio_url:
                    qualities.append({"id": "audio_only", "label": "仅提取背景音频 (MP3)"})
                return {
                    "ok": True,
                    "url": final_url,
                    "platform": {"key": "douyin", "name": "抖音", "is_domestic": True},
                    "media_type": "gallery",
                    "title": title,
                    "author": author,
                    "author_info": author_info,
                    "duration": _format_duration(dur_sec),
                    "resolution": f"{len(images)} 张原图{lp_tag}",
                    "cover_url": cover_url,
                    "direct_url": "",
                    "images": images,
                    "live_photos": live_photos,
                    "audio_url": audio_url,
                    "referer": "https://www.douyin.com/",
                    "needs_merge_for_preview": False,
                    "qualities": qualities,
                    "parser_used": "douyin_direct",
                }

        play_addr = video_obj.get("play_addr") or {}
        raw_video_url = _pick_first_url(play_addr)
        if not raw_video_url:
            return None

        wm_free_url = raw_video_url.replace("/playwm/", "/play/")
        if "/playwm" in wm_free_url:
            wm_free_url = wm_free_url.replace("/playwm", "/play")

        width = video_obj.get("width") or play_addr.get("width") or 0
        height = video_obj.get("height") or play_addr.get("height") or 0
        resolution = f"{width}×{height}" if width and height else "无水印原画"

        # Extract video_id to probe true uploader master (ratio=default) vs 1080p vs 720p
        parsed_raw = urllib.parse.urlparse(raw_video_url)
        qs_raw = urllib.parse.parse_qs(parsed_raw.query)
        video_id = (qs_raw.get("video_id") or [""])[0] or (play_addr.get("uri") or "")

        tiers_found: list[dict[str, Any]] = []
        if video_id:
            tier_defs = [
                ("origin", f"https://aweme.snssdk.com/aweme/v1/play/?video_id={video_id}&ratio=default&line=0"),
                ("1080p", f"https://aweme.snssdk.com/aweme/v1/play/?video_id={video_id}&ratio=1080p&line=0"),
                ("720p", f"https://aweme.snssdk.com/aweme/v1/play/?video_id={video_id}&ratio=720p&line=0"),
            ]
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [
                    (name, pool.submit(_probe_douyin_tier, u, headers, no_proxy))
                    for name, u in tier_defs
                ]
                for name, fut in futures:
                    info = fut.result()
                    if info and info.get("size_bytes", 0) > 10 * 1024:
                        info["tier"] = name
                        tiers_found.append(info)

        qualities: list[dict[str, str]] = []
        quality_urls: dict[str, str] = {}
        preview_note = ""
        direct_url = wm_free_url

        if tiers_found:
            priority = {"origin": 3, "1080p": 2, "720p": 1}
            by_size: dict[int, dict[str, Any]] = {}
            for t in tiers_found:
                sz = int(t["size_bytes"])
                prev = by_size.get(sz)
                if prev is None or priority.get(t["tier"], 0) > priority.get(prev["tier"], 0):
                    by_size[sz] = t
            unique_tiers = sorted(by_size.values(), key=lambda x: x["size_bytes"], reverse=True)

            best_tier = unique_tiers[0]
            best_size = int(best_tier["size_bytes"])
            has_smaller = len(unique_tiers) > 1
            best_label_head = "无水印真原片" if (best_tier["tier"] == "origin" and has_smaller) else "无水印高清原片"
            qualities.append({
                "id": "best",
                "label": f"{best_label_head} ({resolution} · {_human_mb(best_size)})",
            })
            quality_urls["best"] = best_tier["play_url"]

            for t in unique_tiers[1:]:
                tname = t["tier"]
                tsz = int(t["size_bytes"])
                if tname == "1080p":
                    qualities.append({"id": "1080p", "label": f"1080P 高清压缩版 ({_human_mb(tsz)})"})
                    quality_urls["1080p"] = t["play_url"]
                elif tname == "720p":
                    qualities.append({"id": "720p", "label": f"720P 轻量版 ({_human_mb(tsz)})"})
                    quality_urls["720p"] = t["play_url"]
                elif tname == "origin":
                    qualities.append({"id": "origin", "label": f"原始档位 ({_human_mb(tsz)})"})
                    quality_urls["origin"] = t["play_url"]

            # Use smooth 1080p/720p tier for inline preview when master is huge (>60 MB)
            preview_tier = best_tier
            if best_size > 60 * 1024 * 1024 and len(unique_tiers) > 1:
                prefer_1080 = next((t for t in unique_tiers[1:] if t["tier"] == "1080p"), None)
                preview_tier = prefer_1080 or unique_tiers[1]
                preview_note = f"在线预览为流畅高清流，点击下方下载默认保存 {_human_mb(best_size)} 无水印真原片"
            direct_url = preview_tier["cdn_url"]
        else:
            # Fallback to original wm_free_url redirect
            try:
                direct_url = _resolve_redirect_url(
                    wm_free_url, headers=headers, no_proxy=no_proxy, timeout=10
                )
            except Exception:
                direct_url = wm_free_url
            qualities.append({"id": "best", "label": f"无水印高清原片 ({resolution})"})
            quality_urls["best"] = wm_free_url

        if audio_url:
            qualities.append({"id": "audio_only", "label": "仅提取背景音频 (M4A/MP3)"})

        return {
            "ok": True,
            "url": final_url,
            "platform": {"key": "douyin", "name": "抖音", "is_domestic": True},
            "media_type": "video",
            "title": title,
            "author": author,
            "author_info": author_info,
            "duration": _format_duration(dur_sec),
            "resolution": resolution,
            "cover_url": cover_url,
            "direct_url": direct_url,
            "preview_note": preview_note,
            "quality_urls": quality_urls,
            "images": [],
            "live_photos": [],
            "audio_url": audio_url,
            "referer": "https://www.douyin.com/",
            "needs_merge_for_preview": False,
            "qualities": qualities,
            "parser_used": "douyin_direct",
        }
    except Exception:
        return None


def parse_xiaohongshu(url: str, no_proxy: bool = True) -> Optional[dict[str, Any]]:
    """Parse Xiaohongshu note (video or image gallery) into watermark-free URLs."""
    headers = {
        "User-Agent": DESKTOP_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://www.xiaohongshu.com/",
    }
    try:
        final_url, html = _http_get_text(url, headers=headers, no_proxy=no_proxy)
        marker_idx = html.find("window.__INITIAL_STATE__=")
        if marker_idx < 0:
            marker_idx = html.find("window.__INITIAL_STATE__ =")
        if marker_idx < 0:
            return None

        eq_idx = html.find("=", marker_idx)
        script_end = html.find("</script>", eq_idx)
        if eq_idx < 0 or script_end < 0:
            return None
        json_text = html[eq_idx + 1 : script_end].strip().rstrip(";")
        # Replace JS undefined literals carefully so stdlib json can decode
        json_text = re.sub(r":\s*undefined\b", ":null", json_text)
        json_text = re.sub(r",\s*undefined\b", ",null", json_text)
        json_text = re.sub(r"\[\s*undefined\b", "[null", json_text)
        data = json.loads(json_text)

        note_map = ((data.get("note") or {}).get("noteDetailMap")) or {}
        if not isinstance(note_map, dict) or not note_map:
            return None

        note_data = None
        for entry in note_map.values():
            if isinstance(entry, dict) and isinstance(entry.get("note"), dict):
                n = entry["note"]
                if n.get("video") or n.get("imageList"):
                    note_data = n
                    break
        if not note_data:
            return None

        title = (note_data.get("title") or note_data.get("desc") or "").strip() or "小红书作品"
        user_obj = note_data.get("user") or {}
        author = (user_obj.get("nickname") or "").strip() or "未知作者"
        xhs_uid = str(user_obj.get("userId") or "")
        author_info = {
            "name": author,
            "avatar": user_obj.get("avatar") or "",
            "user_id": xhs_uid,
            "profile_url": f"https://www.xiaohongshu.com/user/profile/{xhs_uid}" if xhs_uid else "",
        }

        # Check video note first
        video = note_data.get("video") or {}
        stream = ((video.get("media") or {}).get("stream")) or {}
        direct_video = ""
        width = 0
        height = 0
        for codec in ("h264", "h265", "av1"):
            candidates = stream.get(codec) or []
            if isinstance(candidates, list) and candidates:
                best = sorted(
                    candidates,
                    key=lambda x: (x.get("height") or 0, x.get("avgBitrate") or 0),
                    reverse=True,
                )[0]
                u = best.get("masterUrl") or _pick_first_url(best.get("backupUrls"))
                if u:
                    direct_video = u
                    width = best.get("width") or 0
                    height = best.get("height") or 0
                    break

        image_list = note_data.get("imageList") or []
        images = []
        live_photos = []
        for idx, img in enumerate(image_list, 1):
            if not isinstance(img, dict):
                continue
            u = img.get("urlDefault") or img.get("urlPre") or _pick_first_url(img)
            if not u:
                continue
            if u.startswith("//"):
                u = "https:" + u
            images.append(u)
            if img.get("livePhoto") and isinstance(img.get("stream"), dict):
                lp_stream = img["stream"]
                for codec in ("h264", "h265"):
                    cands = lp_stream.get(codec) or []
                    if isinstance(cands, list) and cands:
                        lv_url = cands[0].get("masterUrl") or _pick_first_url(cands[0].get("backupUrls"))
                        if lv_url:
                            live_photos.append({"index": idx, "image_url": u, "video_url": lv_url})
                            break

        cover_url = images[0] if images else ""
        if direct_video:
            resolution = f"{width}×{height}" if width and height else "无水印原画"
            return {
                "ok": True,
                "url": final_url,
                "platform": {"key": "xiaohongshu", "name": "小红书", "is_domestic": True},
                "media_type": "video",
                "title": title,
                "author": author,
                "author_info": author_info,
                "duration": _format_duration((video.get("capa") or {}).get("duration")),
                "resolution": resolution,
                "cover_url": cover_url,
                "direct_url": direct_video,
                "images": [],
                "live_photos": [],
                "audio_url": "",
                "referer": "https://www.xiaohongshu.com/",
                "needs_merge_for_preview": False,
                "qualities": [
                    {"id": "best", "label": f"无水印高清原片 ({resolution})"},
                    {"id": "audio_only", "label": "仅提取音频 (M4A)"},
                ],
                "parser_used": "xhs_direct",
            }

        if images:
            lp_tag = f" + {len(live_photos)} 实况" if live_photos else ""
            return {
                "ok": True,
                "url": final_url,
                "platform": {"key": "xiaohongshu", "name": "小红书", "is_domestic": True},
                "media_type": "gallery",
                "title": title,
                "author": author,
                "author_info": author_info,
                "duration": "",
                "resolution": f"{len(images)} 张原图{lp_tag}",
                "cover_url": cover_url,
                "direct_url": "",
                "images": images,
                "live_photos": live_photos,
                "audio_url": "",
                "referer": "https://www.xiaohongshu.com/",
                "needs_merge_for_preview": False,
                "qualities": [{"id": "best", "label": f"全部无水印原图 ({len(images)} 张{lp_tag})"}],
                "parser_used": "xhs_direct",
            }
        return None
    except Exception:
        return None


def _build_ydl_base_opts(
    use_edge_cookies: bool = False,
    no_proxy: bool = False,
    url: str = "",
) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "format_sort": ["res", "fps", "vbr", "tbr", "vcodec:h264", "acodec:m4a"],
    }
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        opts["ffmpeg_location"] = ffmpeg_path
    if no_proxy:
        opts["proxy"] = ""
    low_url = (url or "").lower()
    if ("bilibili.com" in low_url or "b23.tv" in low_url) and BILI_COOKIES_TXT.exists():
        # Prefer dedicated QR-login Bilibili cookies (never locked by Edge!)
        opts["cookiefile"] = str(BILI_COOKIES_TXT)
    elif use_edge_cookies and time.time() >= _edge_cookie_lock_until:
        opts["cookiesfrombrowser"] = ("edge",)
    elif COOKIES_TXT.exists():
        opts["cookiefile"] = str(COOKIES_TXT)
    return opts


def _is_cookie_lock_error(err: Exception) -> bool:
    low = str(err).lower()
    return any(
        k in low
        for k in (
            "could not copy",
            "permissionerror",
            "dpapi",
            "cookiesfrombrowser",
            "database is locked",
            "cookie database",
        )
    )


def _friendly_ydl_error(err: Exception, platform_name: str, use_edge_cookies: bool) -> UserFacingError:
    msg = str(err)
    low = msg.lower()
    if _is_cookie_lock_error(err):
        return UserFacingError(
            "读取 Edge 浏览器登录态失败（可能 Edge 主窗口正在占用 Cookie 文件）。"
            "请先关闭 Edge 主窗口，或在右上角设置中关闭“使用 Edge 登录态”后重试。"
        )
    if any(k in low for k in ("captcha", "verify", "412", "precondition failed", "fresh cookies")):
        if platform_name == "抖音":
            return UserFacingError(
                "抖音当前触发了风控/登录校验，无法直接抓取。你可以尝试在设置中开启“使用 Edge 登录态”（需先在 Edge 登录抖音并关闭主窗口）或稍后重试。"
            )
        return UserFacingError(
            f"{platform_name} 当前触发了验证或需要登录态。可在右上角设置中开启“使用 Edge 登录态”后重试（若已开启请确认浏览器已登录）。"
        )
    if "unsupported url" in low:
        return UserFacingError("暂不支持该链接格式，请检查是否复制了完整的视频或图文分享链接。")
    if any(k in low for k in ("private", "login required", "members-only", "sign in")):
        return UserFacingError(f"该 {platform_name} 内容设为私密或需要登录后查看，请在设置中开启“使用 Edge 登录态”后重试。")
    if any(k in low for k in ("timed out", "connection", "urlopen error", "name or service not known", "ssl")):
        return UserFacingError("网络连接超时或被重置。可尝试切换右上角设置中的“国内平台直连”开关后重试。")
    return UserFacingError(f"解析失败：{msg[:160]}")


def parse_with_ytdlp(
    url: str,
    use_edge_cookies: bool = False,
    no_proxy: bool = False,
) -> dict[str, Any]:
    """Parse video metadata and available quality presets via yt-dlp."""
    global _edge_cookie_lock_until
    platform = detect_platform(url)
    cookie_fallback_note = ""
    try_edge = use_edge_cookies and time.time() >= _edge_cookie_lock_until
    if use_edge_cookies and not try_edge:
        cookie_fallback_note = "Edge 占用 Cookie，已自动用游客高清模式解析（B站推荐在设置中扫码登录）"
    opts = _build_ydl_base_opts(use_edge_cookies=try_edge, no_proxy=no_proxy, url=url)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        if try_edge and _is_cookie_lock_error(e):
            _edge_cookie_lock_until = time.time() + 30.0
            opts_guest = _build_ydl_base_opts(use_edge_cookies=False, no_proxy=no_proxy, url=url)
            try:
                with yt_dlp.YoutubeDL(opts_guest) as ydl:
                    info = ydl.extract_info(url, download=False)
                cookie_fallback_note = "Edge 占用 Cookie，已自动用游客高清模式解析（B站推荐在设置中扫码登录）"
            except Exception as e2:
                raise _friendly_ydl_error(e2, platform["name"], False) from e2
        else:
            raise _friendly_ydl_error(e, platform["name"], try_edge) from e

    if not info:
        raise UserFacingError("未能获取到作品信息，请确认链接是否有效。")
    if "entries" in info and info["entries"]:
        entries = [e for e in info["entries"] if e]
        if entries:
            info = entries[0]

    formats = info.get("formats") or []
    short_edges = set()
    progressive_mp4 = []
    max_w = info.get("width") or 0
    max_h = info.get("height") or 0

    for f in formats:
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        h = f.get("height") or 0
        w = f.get("width") or 0
        if vcodec != "none" and (h or w):
            se = min(int(w), int(h)) if (w and h) else int(h or w)
            short_edges.add(se)
            if (h * w) > (max_h * max_w) or (not max_h and h > max_h):
                max_h = h
                max_w = w
        if (
            vcodec != "none"
            and acodec != "none"
            and (f.get("ext") == "mp4" or "mp4" in str(f.get("container") or ""))
            and str(f.get("url") or "").startswith("http")
        ):
            progressive_mp4.append(f)

    # Sort progressive MP4 candidates by height then tbr descending
    progressive_mp4.sort(key=lambda x: (x.get("height") or 0, x.get("tbr") or 0), reverse=True)
    direct_url = ""
    referer = ""
    if progressive_mp4:
        picked = progressive_mp4[0]
        direct_url = picked.get("url") or ""
        hdrs = picked.get("http_headers") or info.get("http_headers") or {}
        referer = hdrs.get("Referer") or hdrs.get("referer") or ""

    # If Bilibili, always prefer proper Referer
    if platform["key"] == "bilibili" and not referer:
        referer = "https://www.bilibili.com/"

    # Check whether DASH streams require merging for full HD preview
    needs_merge = not bool(direct_url)

    # Estimate best video+audio size for clear display
    best_v = None
    best_a = None
    for f in formats:
        vc = f.get("vcodec") or "none"
        ac = f.get("acodec") or "none"
        if vc != "none":
            vscore = (
                int(f.get("height") or 0),
                float(f.get("fps") or 0),
                float(f.get("vbr") or f.get("tbr") or 0),
                1 if str(vc).startswith(("avc", "h264")) else 0,
            )
            if best_v is None or vscore > best_v[0]:
                best_v = (vscore, f)
        elif ac != "none":
            ascore = (float(f.get("abr") or f.get("tbr") or 0), 1 if f.get("ext") == "m4a" else 0)
            if best_a is None or ascore > best_a[0]:
                best_a = (ascore, f)
    est_bytes = 0
    if best_v:
        vf = best_v[1]
        est_bytes += int(vf.get("filesize") or vf.get("filesize_approx") or 0)
        if best_a and (vf.get("acodec") or "none") == "none":
            af = best_a[1]
            est_bytes += int(af.get("filesize") or af.get("filesize_approx") or 0)
    size_tag = f" · 约 {_human_mb(est_bytes)}" if est_bytes > 0 else ""

    is_vertical = bool(max_h > max_w and max_w > 0)
    short_edge = min(max_w, max_h) if (max_w and max_h) else max_h
    orient = "竖屏" if is_vertical else ""
    res_tag = f" · {short_edge}P{orient}" if short_edge else ""
    qualities = [{"id": "best", "label": f"最高画质 (自动合并音画 MP4{res_tag}{size_tag})"}]
    for target, label in ((2160, "4K 超清 (MP4)"), (1080, "1080P 高清 (MP4)"), (720, "720P 高清 (MP4)"), (480, "480P 标清 (MP4)")):
        if any(se >= target for se in short_edges) or (target == 720 and short_edge >= 680):
            qualities.append({"id": str(target), "label": label})
    qualities.append({"id": "audio_only", "label": "仅提取高清音频 (M4A)"})

    resolution = f"{max_w}×{max_h}" if max_w and max_h else (f"{max_h}P" if max_h else "高清原画")
    title = (info.get("title") or "").strip() or f"{platform['name']}视频"
    author = (info.get("uploader") or info.get("channel") or info.get("creator") or "").strip() or "未知作者"
    cover_url = info.get("thumbnail") or ""
    if not cover_url and info.get("thumbnails"):
        cover_url = info["thumbnails"][-1].get("url") or ""

    author_info: dict[str, Any] = {
        "name": author,
        "avatar": "",
        "profile_url": info.get("uploader_url") or info.get("channel_url") or "",
    }
    parts: list[dict[str, Any]] = []
    webpage_url = info.get("webpage_url") or url
    preview_note = cookie_fallback_note
    locked_qualities: list[str] = []

    max_fps = max((float(f.get("fps") or 0) for f in formats if (f.get("vcodec") or "none") != "none"), default=0.0)

    if platform["key"] == "bilibili":
        mid = str(info.get("uploader_id") or "")
        bv_match = re.search(r"\b(BV[0-9A-Za-z]{10})\b", webpage_url)
        if bv_match:
            try:
                import discovery
                bmeta = discovery.get_bili_video_meta(bv_match.group(1), no_proxy=no_proxy)
                if bmeta.get("mid"):
                    mid = bmeta["mid"]
                    author_info["mid"] = mid
                    author_info["profile_url"] = bmeta.get("profile_url") or f"https://space.bilibili.com/{mid}"
                if bmeta.get("owner_face"):
                    author_info["avatar"] = bmeta["owner_face"]
                if len(bmeta.get("pages") or []) > 1:
                    parts = bmeta["pages"]
                if bmeta.get("preview_url") and not direct_url:
                    direct_url = bmeta["preview_url"]
                    needs_merge = False
                    bnote = "在线预览为 B站流畅直链，点击下方下载默认无损合成最高画质原片"
                    preview_note = f"{bnote} · {cookie_fallback_note}" if cookie_fallback_note else bnote
                for qlabel in bmeta.get("accept_description") or []:
                    if ("8K" in qlabel or "超清" in qlabel or "4K" in qlabel) and short_edge < 2000:
                        locked_qualities.append(qlabel)
                    elif ("1080P60" in qlabel or "高码率" in qlabel or "高帧率" in qlabel or "杜比" in qlabel or "HDR" in qlabel) and (max_fps < 50 or not bmeta.get("bili_logged_in")):
                        locked_qualities.append(qlabel)
            except Exception:
                pass
        if mid and not author_info.get("profile_url"):
            author_info["mid"] = mid
            author_info["profile_url"] = f"https://space.bilibili.com/{mid}"

    return {
        "ok": True,
        "url": webpage_url,
        "platform": platform,
        "media_type": "video",
        "title": title,
        "author": author,
        "author_info": author_info,
        "duration": _format_duration(info.get("duration")),
        "resolution": resolution,
        "is_vertical": is_vertical,
        "cover_url": cover_url,
        "direct_url": direct_url,
        "preview_note": preview_note,
        "locked_qualities": locked_qualities,
        "images": [],
        "live_photos": [],
        "audio_url": "",
        "parts": parts,
        "referer": referer,
        "needs_merge_for_preview": needs_merge,
        "qualities": qualities,
        "parser_used": "yt-dlp",
    }


def parse_media(raw_text: str, config: dict[str, Any]) -> dict[str, Any]:
    """Extract URL and parse media via dedicated watermark-free parser or yt-dlp."""
    url = extract_url(raw_text)
    if not url:
        raise UserFacingError("未在输入内容中识别到有效链接，请粘贴抖音 / B站 / 小红书等分享链接或口令。")

    platform = detect_platform(url)
    direct_domestic = bool(config.get("direct_domestic", True))
    use_edge_cookies = bool(config.get("use_edge_cookies", False))

    no_proxy_primary = direct_domestic and platform["is_domestic"]
    attempts = [no_proxy_primary, not no_proxy_primary] if platform["is_domestic"] else [False]

    # 1. Try dedicated watermark-free parsers first
    if platform["key"] == "douyin":
        for np_flag in attempts:
            res = parse_douyin(url, no_proxy=np_flag)
            if res:
                return res
    elif platform["key"] == "xiaohongshu":
        for np_flag in attempts:
            res = parse_xiaohongshu(url, no_proxy=np_flag)
            if res:
                return res

    # 2. Fallback to yt-dlp (supports 1000+ platforms) with proxy/direct retry for domestic sites
    last_err: Optional[Exception] = None
    for np_flag in attempts:
        try:
            return parse_with_ytdlp(url, use_edge_cookies=use_edge_cookies, no_proxy=np_flag)
        except UserFacingError as e:
            last_err = e
            # Don't retry cookie lock errors with different proxy settings
            if "Edge 浏览器登录态" in str(e):
                raise
            continue
    if last_err:
        raise last_err
    raise UserFacingError("解析失败，请稍后重试。")


def _stream_download(
    url: str,
    dest_path: Path,
    headers: dict[str, str],
    no_proxy: bool,
    progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    min_bytes: int = 1024,
) -> int:
    opener = _http_opener(no_proxy=no_proxy)
    req = urllib.request.Request(url, headers=headers)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    downloaded = 0
    start = time.time()
    try:
        with opener.open(req, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            with open(tmp_path, "wb") as f:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        elapsed = max(time.time() - start, 0.001)
                        speed_mb = (downloaded / (1024 * 1024)) / elapsed
                        pct = (downloaded / total * 100.0) if total > 0 else 0.0
                        if total > 0:
                            msg = f"正在下载高清原片… {downloaded / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB"
                        else:
                            msg = f"正在下载高清原片… {downloaded / (1024 * 1024):.1f} MB"
                        progress_cb(
                            {
                                "status": "downloading",
                                "percent": round(min(pct, 99.0), 1),
                                "speed": f"{speed_mb:.2f} MB/s",
                                "message": msg,
                            }
                        )
        if downloaded < min_bytes:
            raise ValueError(f"下载文件异常过小（{downloaded} bytes）")
        if dest_path.exists():
            dest_path.unlink()
        tmp_path.replace(dest_path)
        return downloaded
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _guess_image_ext(url: str) -> str:
    path = urllib.parse.urlparse(url).path.lower()
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        if path.endswith(ext):
            return ext
    if "webp" in url.lower():
        return ".webp"
    if "png" in url.lower():
        return ".png"
    return ".jpg"


def _chunked_download(
    url: str,
    dest_path: Path,
    headers: dict[str, str],
    no_proxy: bool,
    progress_cb: Optional[Callable[[dict[str, Any]], None]] = None,
    num_threads: int = 8,
    chunk_size: int = 4 * 1024 * 1024,
    min_bytes: int = 10 * 1024,
) -> int:
    """Multi-threaded HTTP Range chunked downloader with persistent .part resume."""
    opener = _http_opener(no_proxy=no_proxy)
    probe_hdrs = dict(headers)
    probe_hdrs["Range"] = "bytes=0-0"
    total = 0
    supports_range = False
    try:
        req = urllib.request.Request(url, headers=probe_hdrs)
        with opener.open(req, timeout=15) as resp:
            if resp.status == 206:
                cr = resp.headers.get("Content-Range") or ""
                if "/" in cr:
                    tail = cr.rsplit("/", 1)[-1].strip()
                    if tail.isdigit():
                        total = int(tail)
                        supports_range = True
            else:
                cl = resp.headers.get("Content-Length") or ""
                if cl.isdigit():
                    total = int(cl)
    except Exception:
        return _stream_download(url, dest_path, headers, no_proxy, progress_cb, min_bytes)

    if not supports_range or total < 8 * 1024 * 1024:
        return _stream_download(url, dest_path, headers, no_proxy, progress_cb, min_bytes)

    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    meta_path = dest_path.with_suffix(dest_path.suffix + ".part.meta.json")

    chunks: list[tuple[int, int, int]] = []
    idx = 0
    pos = 0
    while pos < total:
        end = min(pos + chunk_size - 1, total - 1)
        chunks.append((idx, pos, end))
        pos = end + 1
        idx += 1

    done_ids: set[int] = set()
    if part_path.exists() and meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (
                meta.get("total") == total
                and meta.get("chunk_size") == chunk_size
                and part_path.stat().st_size == total
            ):
                done_ids = {int(i) for i in (meta.get("done") or [])}
        except Exception:
            done_ids = set()

    if not done_ids:
        with open(part_path, "wb") as f:
            f.truncate(total)
        meta_path.write_text(
            json.dumps({"total": total, "chunk_size": chunk_size, "done": []}),
            encoding="utf-8",
        )

    pending = [c for c in chunks if c[0] not in done_ids]
    already_bytes = sum((end - start + 1) for cid, start, end in chunks if cid in done_ids)
    lock = threading.Lock()
    state = {"downloaded": already_bytes, "done": set(done_ids), "last_report": 0.0}
    start_time = time.time()

    def report(force: bool = False) -> None:
        if not progress_cb:
            return
        now = time.time()
        if not force and (now - state["last_report"]) < 0.25:
            return
        state["last_report"] = now
        dl = state["downloaded"]
        elapsed = max(now - start_time, 0.001)
        speed_mb = max((dl - already_bytes) / (1024 * 1024) / elapsed, 0.0)
        pct = min(dl / total * 100.0, 99.0)
        progress_cb(
            {
                "status": "downloading",
                "percent": round(pct, 1),
                "speed": f"{speed_mb:.2f} MB/s",
                "message": f"多线程加速 ({num_threads}线程) … {dl / (1024 * 1024):.1f} / {total / (1024 * 1024):.1f} MB",
            }
        )

    def fetch_chunk(cid: int, c_start: int, c_end: int) -> None:
        expected = c_end - c_start + 1
        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                local_opener = _http_opener(no_proxy=no_proxy)
                ch_hdrs = dict(headers)
                ch_hdrs["Range"] = f"bytes={c_start}-{c_end}"
                req = urllib.request.Request(url, headers=ch_hdrs)
                buf = bytearray()
                with local_opener.open(req, timeout=30) as resp:
                    if resp.status not in (200, 206):
                        raise RuntimeError(f"HTTP {resp.status}")
                    while True:
                        block = resp.read(128 * 1024)
                        if not block:
                            break
                        buf.extend(block)
                if len(buf) != expected:
                    raise RuntimeError(f"chunk {cid} incomplete: {len(buf)}/{expected}")
                with lock:
                    with open(part_path, "r+b") as f:
                        f.seek(c_start)
                        f.write(buf)
                    state["downloaded"] += expected
                    state["done"].add(cid)
                    meta_path.write_text(
                        json.dumps({"total": total, "chunk_size": chunk_size, "done": sorted(state["done"])}),
                        encoding="utf-8",
                    )
                    report(force=False)
                return
            except Exception as e:
                last_err = e
                time.sleep(0.5 * (attempt + 1))
        raise RuntimeError(f"分块 {cid} 下载失败：{last_err}")

    report(force=True)
    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        futs = [pool.submit(fetch_chunk, cid, cs, ce) for cid, cs, ce in pending]
        for fut in as_completed(futs):
            fut.result()

    if part_path.stat().st_size != total or total < min_bytes:
        raise ValueError("多线程下载文件校验未通过，可点击重试续传")

    if dest_path.exists():
        dest_path.unlink()
    part_path.replace(dest_path)
    if meta_path.exists():
        try:
            meta_path.unlink()
        except OSError:
            pass
    return total


def _download_with_ytdlp(
    url: str,
    download_dir: Path,
    base_name: str,
    quality: str,
    config: dict[str, Any],
    platform: dict[str, Any],
    progress_cb: Callable[[dict[str, Any]], None],
    download_subtitles: bool = False,
    is_vertical: bool = False,
) -> tuple[list[Path], int]:
    global _edge_cookie_lock_until
    is_audio = quality == "audio_only"
    dim = "width" if is_vertical else "height"
    best_fb = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best"
    format_map = {
        "best": best_fb,
        "2160": f"bestvideo[{dim}<=2160][ext=mp4]+bestaudio[ext=m4a]/bestvideo[{dim}<=2160]+bestaudio/best[{dim}<=2160]/{best_fb}",
        "1080": f"bestvideo[{dim}<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[{dim}<=1080]+bestaudio/best[{dim}<=1080]/{best_fb}",
        "720": f"bestvideo[{dim}<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[{dim}<=720]+bestaudio/best[{dim}<=720]/{best_fb}",
        "480": f"bestvideo[{dim}<=480][ext=mp4]+bestaudio[ext=m4a]/bestvideo[{dim}<=480]+bestaudio/best[{dim}<=480]/{best_fb}",
        "audio_only": "bestaudio[ext=m4a]/bestaudio/best",
    }
    fmt = format_map.get(quality, format_map["best"])
    outtmpl = str(download_dir / f"{base_name}.%(ext)s")

    def hook(d: dict[str, Any]) -> None:
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            dl = d.get("downloaded_bytes") or 0
            pct = (dl / total * 100.0) if total > 0 else 0.0
            spd = d.get("speed") or 0
            speed_str = f"{spd / (1024 * 1024):.2f} MB/s" if spd else "计算中…"
            progress_cb(
                {
                    "status": "downloading",
                    "percent": round(min(pct, 99.0), 1),
                    "speed": speed_str,
                    "message": f"正在下载… {pct:.0f}%" if total else "正在下载…",
                }
            )
        elif status == "finished":
            progress_cb(
                {
                    "status": "merging",
                    "percent": 99.0,
                    "speed": "",
                    "message": "正在使用 FFmpeg 无损封装高清音画…",
                }
            )

    direct_domestic = bool(config.get("direct_domestic", True))
    use_edge_cookies = bool(config.get("use_edge_cookies", False))
    no_proxy_primary = direct_domestic and platform.get("is_domestic", False)
    attempts = [no_proxy_primary, not no_proxy_primary] if platform.get("is_domestic", False) else [False]

    last_err: Optional[Exception] = None
    for np_flag in attempts:
        try_edge = use_edge_cookies and time.time() >= _edge_cookie_lock_until
        cookie_modes = [try_edge, False] if try_edge else [False]
        for use_ck in cookie_modes:
            opts = _build_ydl_base_opts(use_edge_cookies=use_ck, no_proxy=np_flag, url=url)
            opts["format"] = fmt
            opts["outtmpl"] = outtmpl
            opts["progress_hooks"] = [hook]
            opts["overwrites"] = True
            if not is_audio:
                opts["merge_output_format"] = "mp4"
            if download_subtitles and not is_audio:
                opts["writesubtitles"] = True
                opts["writeautomaticsub"] = True
                opts["subtitleslangs"] = ["zh-Hans", "zh-CN", "zh", "ai-zh", "en"]
                opts["subtitlesformat"] = "srt"
                opts["postprocessors"] = [{"key": "FFmpegSubtitlesConvertor", "format": "srt"}]
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    target = Path(ydl.prepare_filename(info))
                    if not is_audio:
                        mp4_candidate = target.with_suffix(".mp4")
                        if mp4_candidate.exists():
                            target = mp4_candidate
                    if not target.exists():
                        matches = sorted(
                            (p for p in download_dir.glob(f"{base_name}.*") if p.suffix.lower() not in (".srt", ".vtt", ".ass")),
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        if matches:
                            target = matches[0]
                    if not target.exists():
                        raise UserFacingError("下载完成但未找到输出文件。")
                    out_files = [target]
                    total_sz = target.stat().st_size
                    if download_subtitles:
                        for sub_p in sorted(download_dir.glob(f"{base_name}*.srt")):
                            out_files.append(sub_p)
                            total_sz += sub_p.stat().st_size
                    return out_files, total_sz
            except Exception as e:
                if use_ck and _is_cookie_lock_error(e):
                    _edge_cookie_lock_until = time.time() + 30.0
                    continue
                last_err = e
                if isinstance(e, UserFacingError):
                    raise
                fe = _friendly_ydl_error(e, platform.get("name", "平台"), use_ck)
                if "Edge 浏览器登录态" in str(fe):
                    raise fe
                last_err = fe
                break

    if last_err:
        raise last_err
    raise UserFacingError("下载失败，请稍后重试。")


def download_media(
    task: dict[str, Any],
    parsed: dict[str, Any],
    quality: str,
    config: dict[str, Any],
    progress_cb: Callable[[dict[str, Any]], None],
    trim_start: str = "",
    trim_end: str = "",
    download_subtitles: bool = False,
) -> dict[str, Any]:
    """Download parsed video, gallery (+Live Photos), cover, audio, or trimmed clip."""
    platform = parsed.get("platform") or {"key": "generic", "name": "通用平台", "is_domestic": False}
    plat_name = _clean_filename_part(platform.get("name") or "视频", 12)
    author = _clean_filename_part(parsed.get("author") or "作者", 16)
    title = _clean_filename_part(parsed.get("title") or "无标题", 36)
    sid = _short_id(parsed.get("url") or str(time.time()))
    base_name = f"{plat_name}_{author}_{title}_{sid}".strip("_")

    download_dir = resolve_save_dir(config, plat_name, author)
    download_dir.mkdir(parents=True, exist_ok=True)

    direct_domestic = bool(config.get("direct_domestic", True))
    multi_thread = bool(config.get("multi_thread", True))
    no_proxy_primary = direct_domestic and platform.get("is_domestic", False)
    referer = parsed.get("referer") or ""
    dl_headers = {"User-Agent": MOBILE_UA if platform["key"] == "douyin" else DESKTOP_UA}
    if referer:
        dl_headers["Referer"] = referer

    # Cover-only download
    if quality == "cover_only":
        cover_url = parsed.get("cover_url") or ""
        if not cover_url:
            raise UserFacingError("未找到可下载的高清封面地址。")
        ext = _guess_image_ext(cover_url)
        dest = download_dir / f"{base_name}_封面{ext}"
        progress_cb({"status": "downloading", "percent": 30.0, "speed": "", "message": "正在保存高清封面…"})
        attempts = [no_proxy_primary, not no_proxy_primary] if platform.get("is_domestic") else [False]
        for np_flag in attempts:
            try:
                sz = _stream_download(cover_url, dest, headers=dl_headers, no_proxy=np_flag, progress_cb=None, min_bytes=512)
                return {"files": [str(dest)], "primary_file": str(dest), "file_size": sz, "save_dir": str(download_dir)}
            except Exception:
                continue
        raise UserFacingError("高清封面下载失败，请稍后重试。")

    # Gallery download mode (Douyin/XHS image sets + Live Photos + BGM)
    if parsed.get("media_type") == "gallery" and quality != "audio_only":
        images = parsed.get("images") or []
        live_photos = parsed.get("live_photos") or []
        if not images:
            raise UserFacingError("未找到可下载的图片地址。")
        folder = download_dir / base_name
        folder.mkdir(parents=True, exist_ok=True)
        files: list[str] = []
        total_size = 0

        total_count = len(images) + len(live_photos)
        done_count = 0
        for idx, img_url in enumerate(images, 1):
            ext = _guess_image_ext(img_url)
            dest = folder / f"{idx:02d}{ext}"
            progress_cb(
                {
                    "status": "downloading",
                    "percent": round(done_count / max(total_count, 1) * 100.0, 1),
                    "speed": "",
                    "message": f"正在保存原图 {idx}/{len(images)}…",
                }
            )
            ok = False
            for np_flag in ([no_proxy_primary, not no_proxy_primary] if platform.get("is_domestic") else [False]):
                try:
                    sz = _stream_download(img_url, dest, headers=dl_headers, no_proxy=np_flag, progress_cb=None, min_bytes=512)
                    total_size += sz
                    files.append(str(dest))
                    ok = True
                    break
                except Exception:
                    continue
            if not ok:
                raise UserFacingError(f"第 {idx} 张图片下载失败，请稍后重试。")
            done_count += 1

        for lp in live_photos:
            lv_url = lp.get("video_url") or ""
            if not lv_url:
                continue
            lp_idx = int(lp.get("index") or 0)
            lp_dest = folder / f"{lp_idx:02d}_实况.mp4"
            progress_cb(
                {
                    "status": "downloading",
                    "percent": round(done_count / max(total_count, 1) * 100.0, 1),
                    "speed": "",
                    "message": f"正在保存实况图视频 {lp_idx:02d}…",
                }
            )
            for np_flag in ([no_proxy_primary, not no_proxy_primary] if platform.get("is_domestic") else [False]):
                try:
                    sz = _stream_download(lv_url, lp_dest, headers=dl_headers, no_proxy=np_flag, progress_cb=None, min_bytes=1024)
                    total_size += sz
                    files.append(str(lp_dest))
                    break
                except Exception:
                    continue
            done_count += 1

        audio_url = parsed.get("audio_url") or ""
        if audio_url:
            try:
                bgm_dest = folder / "背景音乐.mp3"
                sz = _stream_download(audio_url, bgm_dest, headers=dl_headers, no_proxy=no_proxy_primary, progress_cb=None, min_bytes=512)
                total_size += sz
                files.append(str(bgm_dest))
            except Exception:
                pass

        return {
            "files": files,
            "primary_file": files[0],
            "file_size": total_size,
            "save_dir": str(folder),
        }

    # Parse optional trim range
    start_s = parse_timecode(trim_start)
    end_s = parse_timecode(trim_end)
    want_trim = (start_s is not None or end_s is not None) and quality != "audio_only"
    if want_trim and start_s is not None and end_s is not None and end_s <= start_s:
        raise UserFacingError("截取结束时间必须大于开始时间。")
    trim_slug = f"_片段_{_fmt_tc_slug(start_s)}-{_fmt_tc_slug(end_s)}" if want_trim else ""

    # Video download mode: direct stream for Douyin / XHS watermark-free parser
    parser_used = parsed.get("parser_used") or ""
    quality_urls = parsed.get("quality_urls") or {}
    download_url = quality_urls.get(quality) or parsed.get("direct_url") or ""
    if parser_used in ("douyin_direct", "xhs_direct") and download_url and quality != "audio_only":
        dest = download_dir / f"{base_name}{trim_slug}.mp4"
        if want_trim:
            progress_cb({"status": "merging", "percent": 35.0, "speed": "", "message": "正在远程无损截取指定片段…"})
            try:
                cdn_url = _resolve_redirect_url(download_url, headers=dl_headers, no_proxy=no_proxy_primary, timeout=12)
                sz = trim_video_lossless(cdn_url, start_s, end_s, dest, headers=dl_headers)
                return {"files": [str(dest)], "primary_file": str(dest), "file_size": sz, "save_dir": str(download_dir)}
            except Exception:
                pass  # Fallback to downloading full then trimming locally

        raw_dest = download_dir / (f"{base_name}_tmp_full.mp4" if want_trim else f"{base_name}.mp4")
        dl_fn = _chunked_download if multi_thread else _stream_download
        attempts = [no_proxy_primary, not no_proxy_primary] if platform.get("is_domestic") else [False]
        for np_flag in attempts:
            try:
                sz = dl_fn(
                    download_url,
                    raw_dest,
                    headers=dl_headers,
                    no_proxy=np_flag,
                    progress_cb=progress_cb,
                    min_bytes=10 * 1024,
                )
                if want_trim:
                    progress_cb({"status": "merging", "percent": 95.0, "speed": "", "message": "正在 FFmpeg 无损截取指定片段…"})
                    sz = trim_video_lossless(str(raw_dest), start_s, end_s, dest)
                    try:
                        raw_dest.unlink()
                    except OSError:
                        pass
                    return {"files": [str(dest)], "primary_file": str(dest), "file_size": sz, "save_dir": str(download_dir)}
                return {
                    "files": [str(raw_dest)],
                    "primary_file": str(raw_dest),
                    "file_size": sz,
                    "save_dir": str(download_dir),
                }
            except Exception:
                continue

    # Audio-only direct download when direct parser provided audio_url
    if quality == "audio_only" and parser_used in ("douyin_direct", "xhs_direct") and parsed.get("audio_url"):
        dest = download_dir / f"{base_name}.mp3"
        try:
            sz = _stream_download(
                parsed["audio_url"],
                dest,
                headers=dl_headers,
                no_proxy=no_proxy_primary,
                progress_cb=progress_cb,
                min_bytes=1024,
            )
            return {
                "files": [str(dest)],
                "primary_file": str(dest),
                "file_size": sz,
                "save_dir": str(download_dir),
            }
        except Exception:
            pass

    target_files, sz = _download_with_ytdlp(
        url=parsed["url"],
        download_dir=download_dir,
        base_name=base_name,
        quality=quality,
        config=config,
        platform=platform,
        progress_cb=progress_cb,
        download_subtitles=download_subtitles,
        is_vertical=bool(parsed.get("is_vertical")),
    )
    if want_trim and target_files:
        primary_src = target_files[0]
        clip_dest = download_dir / f"{base_name}{trim_slug}.mp4"
        progress_cb({"status": "merging", "percent": 96.0, "speed": "", "message": "正在 FFmpeg 无损截取指定片段…"})
        clip_sz = trim_video_lossless(str(primary_src), start_s, end_s, clip_dest)
        try:
            primary_src.unlink()
        except OSError:
            pass
        new_files = [str(clip_dest)] + [str(p) for p in target_files[1:]]
        return {
            "files": new_files,
            "primary_file": str(clip_dest),
            "file_size": clip_sz + sum(p.stat().st_size for p in target_files[1:] if p.exists()),
            "save_dir": str(download_dir),
        }

    return {
        "files": [str(p) for p in target_files],
        "primary_file": str(target_files[0]),
        "file_size": sz,
        "save_dir": str(download_dir),
    }
