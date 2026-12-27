# -*- coding: utf-8 -*-
"""Local HTTP server and Windows desktop helpers for MediaCleanerApp."""

from __future__ import annotations

import argparse
import ctypes
import datetime
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

# Ensure local module import works when launched from any cwd
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

_BUNDLED_BIN = APP_DIR.parent / "bin"
if _BUNDLED_BIN.exists():
    _cur_path = os.environ.get("PATH", "")
    if str(_BUNDLED_BIN) not in _cur_path:
        os.environ["PATH"] = str(_BUNDLED_BIN) + os.pathsep + _cur_path

def _default_download_dir() -> str:
    videos = Path.home() / "Videos"
    base = videos if videos.exists() else (Path.home() / "Desktop")
    return str(base / "无水印原片")

import parsers  # noqa: E402
import discovery  # noqa: E402

STATIC_DIR = APP_DIR / "static"
CONFIG_FILE = APP_DIR / "config.json"
HISTORY_FILE = APP_DIR / "history.json"
LOG_FILE = APP_DIR / "app.log"
MAX_HISTORY = 50

DEFAULT_CONFIG: dict[str, Any] = {
    "download_dir": _default_download_dir(),
    "use_edge_cookies": False,
    "direct_domestic": True,
    "auto_save_after_parse": False,
    "organize_mode": "flat",
    "multi_thread": True,
    "download_subtitles": False,
}

_state_lock = threading.Lock()
_log_lock = threading.Lock()
_tasks: dict[str, dict[str, Any]] = {}
_batches: dict[str, dict[str, Any]] = {}
_kernel_tasks: dict[str, dict[str, Any]] = {}
_server_ref: Optional[ThreadingHTTPServer] = None
_lifecycle: dict[str, Any] = {
    "started_at": time.time(),
    "ever_seen": False,
    "last_ping": time.time(),
    "close_requested_at": 0.0,
}


def log_event(message: str, reset: bool = False) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {message}\n"
    with _log_lock:
        try:
            mode = "w" if reset else "a"
            with open(LOG_FILE, mode, encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass


def _mark_client_seen() -> None:
    with _state_lock:
        _lifecycle["ever_seen"] = True
        _lifecycle["last_ping"] = time.time()
        _lifecycle["close_requested_at"] = 0.0


def _mark_client_closed() -> None:
    with _state_lock:
        _lifecycle["close_requested_at"] = time.time()


def _has_active_download() -> bool:
    with _state_lock:
        if any(t.get("status") in ("queued", "downloading", "merging") for t in _tasks.values()):
            return True
        if any(b.get("status") in ("running",) for b in _batches.values()):
            return True
        if any(k.get("status") in ("running",) for k in _kernel_tasks.values()):
            return True
        return False


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


def load_config() -> dict[str, Any]:
    with _state_lock:
        cfg = dict(DEFAULT_CONFIG)
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception:
                pass
        return cfg


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    with _state_lock:
        cfg = dict(DEFAULT_CONFIG)
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg.update(loaded)
            except Exception:
                pass
        allowed = {
            "download_dir",
            "use_edge_cookies",
            "direct_domestic",
            "auto_save_after_parse",
            "organize_mode",
            "multi_thread",
            "download_subtitles",
        }
        valid_org = {"flat", "platform", "platform_author", "date"}
        for k, v in updates.items():
            if k in allowed:
                if k == "download_dir" and isinstance(v, str) and v.strip():
                    cfg[k] = str(Path(v.strip()))
                elif k == "organize_mode":
                    if v in valid_org:
                        cfg[k] = v
                elif k != "download_dir":
                    cfg[k] = bool(v)
        CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            Path(cfg["download_dir"]).mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return cfg


def _load_history_unlocked() -> list[dict[str, Any]]:
    if not HISTORY_FILE.exists():
        return []
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def _save_history_unlocked(items: list[dict[str, Any]]) -> None:
    HISTORY_FILE.write_text(
        json.dumps(items[:MAX_HISTORY], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_history() -> list[dict[str, Any]]:
    with _state_lock:
        return _load_history_unlocked()


def save_history(items: list[dict[str, Any]]) -> None:
    with _state_lock:
        _save_history_unlocked(items)


def append_history(entry: dict[str, Any]) -> None:
    with _state_lock:
        items = _load_history_unlocked()
        items.insert(0, entry)
        _save_history_unlocked(items)


def delete_history(item_id: str) -> bool:
    with _state_lock:
        items = _load_history_unlocked()
        new_items = [x for x in items if x.get("id") != item_id]
        if len(new_items) == len(items):
            return False
        _save_history_unlocked(new_items)
        return True


def read_windows_clipboard() -> str:
    """Safely read Unicode text from Windows clipboard using 64-bit safe ctypes."""
    if os.name != "nt":
        return ""
    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.IsClipboardFormatAvailable.argtypes = [ctypes.c_uint]
    user32.IsClipboardFormatAvailable.restype = ctypes.c_bool
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool

    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool

    opened = False
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        if not user32.OpenClipboard(None):
            return ""
        opened = True
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            text = ctypes.wstring_at(ptr)
            return text or ""
        finally:
            kernel32.GlobalUnlock(handle)
    except Exception:
        return ""
    finally:
        if opened:
            try:
                user32.CloseClipboard()
            except Exception:
                pass


def write_windows_clipboard(text: str) -> bool:
    """Safely write Unicode text to Windows clipboard using 64-bit safe ctypes."""
    if os.name != "nt":
        return False
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_bool
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_bool
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_bool

    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_bool
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    raw = (str(text) + "\0").encode("utf-16-le")
    opened = False
    hmem = None
    try:
        if not user32.OpenClipboard(None):
            return False
        opened = True
        if not user32.EmptyClipboard():
            return False
        hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            kernel32.GlobalFree(hmem)
            return False
        ctypes.memmove(ptr, raw, len(raw))
        kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            return False
        # Ownership transferred to Windows; do NOT free hmem
        hmem = None
        return True
    except Exception:
        if hmem:
            try:
                kernel32.GlobalFree(hmem)
            except Exception:
                pass
        return False
    finally:
        if opened:
            try:
                user32.CloseClipboard()
            except Exception:
                pass


def pick_folder_dialog(initial_dir: str) -> str:
    """Native Windows FolderBrowserDialog via PowerShell WinForms (zero tkinter dependency)."""
    safe_init = (initial_dir or _default_download_dir()).replace("'", "''")
    ps_script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; $f.Opacity = 0; $f.ShowInTaskbar = $false; "
        "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$d.Description = '选择无水印原片保存目录'; "
        "$d.ShowNewFolderButton = $true; "
        f"if (Test-Path '{safe_init}') {{ $d.SelectedPath = '{safe_init}' }}; "
        "if ($d.ShowDialog($f) -eq [System.Windows.Forms.DialogResult]::OK) { [Console]::Write($d.SelectedPath) }; "
        "$f.Dispose()"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            timeout=120,
            creationflags=creationflags,
        )
        return proc.stdout.decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""

def _guess_content_type(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    explicit = {
        ".mp4": "video/mp4",
        ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg",
        ".webm": "video/webm",
        ".mkv": "video/x-matroska",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }
    if ext in explicit:
        return explicit[ext]
    mt, _ = mimetypes.guess_type(str(file_path))
    return mt or "application/octet-stream"


def _parse_range_header(range_header: str, file_size: int) -> Optional[tuple[int, int]]:
    m = re.match(r"bytes=(\d*)-(\d*)", (range_header or "").strip())
    if not m or file_size <= 0:
        return None
    s_str, e_str = m.group(1), m.group(2)
    if s_str == "" and e_str == "":
        return None
    if s_str == "":
        suffix = int(e_str)
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(s_str)
        end = int(e_str) if e_str else file_size - 1
    if start >= file_size or end < start:
        return None
    return start, min(end, file_size - 1)


def _human_size(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KB"
    if num < 1024 * 1024 * 1024:
        return f"{num / (1024 * 1024):.1f} MB"
    return f"{num / (1024 * 1024 * 1024):.2f} GB"


class MediaHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Silence noisy default stdout logging (especially under pythonw)
        return

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        route = parsed_url.path
        qs = urllib.parse.parse_qs(parsed_url.query)

        if route == "/" or route == "/index.html":
            index_file = STATIC_DIR / "index.html"
            if not index_file.exists():
                log_event(f"GET {route} -> 404 index.html missing")
                self._send_json({"ok": False, "error": "index.html missing"}, 404)
                return
            _mark_client_seen()
            log_event(f"GET {route} -> 200")
            data = index_file.read_bytes()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            return

        if route == "/api/health":
            self._send_json({"ok": True, "app": "MediaCleanerApp", "version": "1.0"})
            return

        if route == "/api/config":
            log_event("GET /api/config -> 200")
            self._send_json({"ok": True, "config": load_config()})
            return

        if route == "/api/history":
            log_event("GET /api/history -> 200")
            items = load_history()
            enriched = []
            for item in items:
                copy_item = dict(item)
                files = copy_item.get("files") or []
                primary = files[0] if files else ""
                copy_item["exists"] = bool(primary and Path(primary).exists())
                enriched.append(copy_item)
            self._send_json({"ok": True, "items": enriched})
            return

        if route == "/api/clipboard":
            self._send_json({"ok": True, "text": read_windows_clipboard()})
            return

        if route == "/api/task":
            task_id = (qs.get("id") or [""])[0]
            with _state_lock:
                task = _tasks.get(task_id)
                if not task:
                    self._send_json({"ok": False, "error": "任务不存在"}, 404)
                    return
                snapshot = dict(task)
            self._send_json({"ok": True, "task": snapshot})
            return

        if route == "/api/batch_status":
            batch_id = (qs.get("id") or [""])[0]
            with _state_lock:
                batch = _batches.get(batch_id)
                if not batch:
                    self._send_json({"ok": False, "error": "批量任务不存在"}, 404)
                    return
                snapshot = {
                    "id": batch["id"],
                    "status": batch["status"],
                    "total": batch["total"],
                    "done": batch["done"],
                    "skipped": batch["skipped"],
                    "failed": batch["failed"],
                    "cancelled": batch["cancelled"],
                    "items": [dict(x) for x in batch["items"]],
                }
            self._send_json({"ok": True, "batch": snapshot})
            return

        if route == "/api/bili/status":
            cfg = load_config()
            self._send_json(discovery.bili_login_status(no_proxy=bool(cfg.get("direct_domestic", True))))
            return

        if route == "/api/bili/qr_poll":
            key = (qs.get("key") or [""])[0]
            cfg = load_config()
            self._send_json(discovery.bili_qr_poll(key, no_proxy=bool(cfg.get("direct_domestic", True))))
            return

        if route == "/api/kernel_info":
            import yt_dlp
            self._send_json({
                "ok": True,
                "yt_dlp_version": getattr(yt_dlp.version, "__version__", "unknown"),
                "ffmpeg": shutil.which("ffmpeg") or "",
                "python": sys.version.split()[0],
            })
            return

        if route == "/api/kernel_update_status":
            kid = (qs.get("id") or [""])[0]
            with _state_lock:
                kt = _kernel_tasks.get(kid)
                if not kt:
                    self._send_json({"ok": False, "error": "更新任务不存在"}, 404)
                    return
                snapshot = dict(kt)
            self._send_json({"ok": True, "task": snapshot})
            return

        if route == "/api/proxy":
            target_url = (qs.get("url") or [""])[0]
            referer = (qs.get("referer") or [""])[0]
            mime_override = (qs.get("mime") or [""])[0]
            self._handle_proxy(target_url, referer, mime_override)
            return

        if route == "/api/local_file":
            hist_id = (qs.get("id") or [""])[0]
            idx_str = (qs.get("index") or ["0"])[0]
            try:
                idx = max(0, int(idx_str))
            except ValueError:
                idx = 0
            self._handle_local_file(hist_id, idx)
            return

        self._send_json({"ok": False, "error": "Not found"}, 404)

    def do_POST(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        route = parsed_url.path

        try:
            body = self._read_json_body()
        except Exception:
            self._send_json({"ok": False, "error": "请求 JSON 格式错误"}, 400)
            return

        if route == "/api/config":
            cfg = save_config(body)
            self._send_json({"ok": True, "config": cfg})
            return

        if route == "/api/pick_folder":
            cfg = load_config()
            selected = pick_folder_dialog(cfg.get("download_dir") or _default_download_dir())
            if selected:
                cfg = save_config({"download_dir": selected})
            self._send_json({"ok": True, "selected": selected, "config": cfg})
            return

        if route == "/api/parse":
            raw_text = str(body.get("text") or "")
            cfg = load_config()
            try:
                data = parsers.parse_media(raw_text, cfg)
                log_event(f"POST /api/parse -> ok ({(data.get('platform') or {}).get('name')}) {str(data.get('url') or '')[:60]}")
                self._send_json(data)
            except parsers.UserFacingError as e:
                log_event(f"POST /api/parse -> user_error: {str(e)[:100]}")
                self._send_json({"ok": False, "error": str(e)}, 200)
            except Exception as e:
                log_event(f"POST /api/parse -> error: {str(e)[:100]}")
                self._send_json({"ok": False, "error": f"解析出现异常：{str(e)[:120]}"}, 200)
            return

        if route == "/api/download":
            parsed_data = body.get("parsed")
            quality = str(body.get("quality") or "best")
            trim_start = str(body.get("trim_start") or "").strip()
            trim_end = str(body.get("trim_end") or "").strip()
            dl_subs = bool(body.get("download_subtitles", False))
            if not isinstance(parsed_data, dict) or not parsed_data.get("url"):
                self._send_json({"ok": False, "error": "缺少已解析的作品信息"}, 400)
                return
            task_id = uuid.uuid4().hex[:12]
            task_state = {
                "id": task_id,
                "status": "queued",
                "percent": 0.0,
                "speed": "",
                "message": "正在准备下载…",
                "result": None,
                "history_id": "",
                "error": "",
            }
            with _state_lock:
                _tasks[task_id] = task_state
            cfg = load_config()
            t = threading.Thread(
                target=self._run_download_task,
                args=(task_id, parsed_data, quality, cfg, trim_start, trim_end, dl_subs),
                daemon=True,
            )
            t.start()
            self._send_json({"ok": True, "task_id": task_id})
            return

        if route == "/api/batch_start":
            self._handle_batch_start(body)
            return

        if route == "/api/batch_cancel":
            bid = str(body.get("id") or "")
            with _state_lock:
                if bid in _batches:
                    _batches[bid]["cancelled"] = True
            self._send_json({"ok": True})
            return

        if route == "/api/trim":
            self._handle_local_trim(body)
            return

        if route == "/api/bili/qr_generate":
            cfg = load_config()
            try:
                res = discovery.bili_qr_generate(no_proxy=bool(cfg.get("direct_domestic", True)))
                self._send_json(res)
            except Exception as e:
                self._send_json({"ok": False, "error": f"生成二维码失败：{e}"})
            return

        if route == "/api/clipboard_set":
            text = str(body.get("text") or "")
            ok = write_windows_clipboard(text)
            self._send_json({"ok": ok})
            return

        if route == "/api/bili/logout":
            self._send_json(discovery.bili_logout())
            return

        if route == "/api/discover/author":
            cfg = load_config()
            parsed_data = body.get("parsed") if isinstance(body.get("parsed"), dict) else None
            raw_url = str(body.get("url") or "")
            count = int(body.get("count") or 5)
            res = discovery.get_author_works(parsed=parsed_data, url=raw_url, count=count, config=cfg)
            self._send_json(res)
            return

        if route == "/api/discover/similar":
            cfg = load_config()
            parsed_data = body.get("parsed")
            if not isinstance(parsed_data, dict):
                self._send_json({"ok": False, "error": "请先解析一条作品"}, 400)
                return
            count = int(body.get("count") or 5)
            force_platform = str(body.get("force_platform") or "")
            res = discovery.get_similar_works(parsed=parsed_data, count=count, config=cfg, force_platform=force_platform)
            self._send_json(res)
            return

        if route == "/api/kernel_update":
            kid = uuid.uuid4().hex[:12]
            with _state_lock:
                _kernel_tasks[kid] = {
                    "id": kid,
                    "status": "running",
                    "message": "正在升级 yt-dlp 解析内核…",
                    "output": "",
                    "new_version": "",
                }
            threading.Thread(target=self._run_kernel_update, args=(kid,), daemon=True).start()
            self._send_json({"ok": True, "task_id": kid})
            return

        if route == "/api/open_external_url":
            ext_url = str(body.get("url") or "").strip()
            if not ext_url.startswith(("http://", "https://")):
                self._send_json({"ok": False, "error": "invalid url"}, 400)
                return
            try:
                webbrowser.open(ext_url)
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, 500)
            return

        if route == "/api/open_folder":
            self._handle_open_folder(body)
            return

        if route == "/api/open_file":
            self._handle_open_file(body)
            return

        if route == "/api/ping":
            _mark_client_seen()
            log_event("POST /api/ping")
            self._send_json({"ok": True})
            return

        if route == "/api/client_closed":
            _mark_client_closed()
            log_event("POST /api/client_closed")
            self._send_json({"ok": True})
            return

        if route == "/api/shutdown":
            log_event("POST /api/shutdown")
            self._send_json({"ok": True, "message": "shutting down"})
            if _server_ref is not None:
                threading.Thread(target=_server_ref.shutdown, daemon=True).start()
            return

        self._send_json({"ok": False, "error": "Not found"}, 404)

    def do_DELETE(self) -> None:
        parsed_url = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed_url.query)
        if parsed_url.path == "/api/history":
            item_id = (qs.get("id") or [""])[0]
            if not item_id:
                self._send_json({"ok": False, "error": "缺少 id"}, 400)
                return
            ok = delete_history(item_id)
            self._send_json({"ok": ok})
            return
        self._send_json({"ok": False, "error": "Not found"}, 404)

    def _record_history_entry(
        self,
        parsed_data: dict[str, Any],
        result: dict[str, Any],
        quality: str,
        title_override: str = "",
    ) -> str:
        hist_id = uuid.uuid4().hex[:12]
        files = result.get("files") or []
        file_size = int(result.get("file_size") or 0)
        entry = {
            "id": hist_id,
            "media_key": parsers.normalize_media_key(parsed_data.get("url") or ""),
            "platform": parsed_data.get("platform") or {"key": "generic", "name": "通用平台"},
            "title": title_override or parsed_data.get("title") or "未命名作品",
            "author": parsed_data.get("author") or "未知作者",
            "media_type": parsed_data.get("media_type") or "video",
            "files": files,
            "primary_file": result.get("primary_file") or "",
            "save_dir": result.get("save_dir") or "",
            "file_size": file_size,
            "file_size_text": _human_size(file_size),
            "cover_url": parsed_data.get("cover_url") or "",
            "source_url": parsed_data.get("url") or "",
            "referer": parsed_data.get("referer") or "",
            "resolution": parsed_data.get("resolution") or "",
            "quality": quality,
            "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
        append_history(entry)
        return hist_id

    def _run_download_task(
        self,
        task_id: str,
        parsed_data: dict[str, Any],
        quality: str,
        cfg: dict[str, Any],
        trim_start: str = "",
        trim_end: str = "",
        dl_subs: bool = False,
    ) -> None:
        def update(fields: dict[str, Any]) -> None:
            with _state_lock:
                if task_id in _tasks:
                    _tasks[task_id].update(fields)

        try:
            update({"status": "downloading", "message": "开始获取高清原片…"})
            result = parsers.download_media(
                task={"id": task_id},
                parsed=parsed_data,
                quality=quality,
                config=cfg,
                progress_cb=update,
                trim_start=trim_start,
                trim_end=trim_end,
                download_subtitles=dl_subs,
            )
            file_size = int(result.get("file_size") or 0)
            title_ov = ""
            if trim_start or trim_end:
                title_ov = f"[片段 {trim_start or '00:00'}-{trim_end or '末尾'}] {parsed_data.get('title') or '未命名作品'}"
            hist_id = self._record_history_entry(parsed_data, result, quality, title_override=title_ov)
            update(
                {
                    "status": "done",
                    "percent": 100.0,
                    "speed": "",
                    "message": f"保存成功（{_human_size(file_size)}）",
                    "result": result,
                    "history_id": hist_id,
                }
            )
        except parsers.UserFacingError as e:
            update({"status": "error", "error": str(e), "message": str(e)})
        except Exception as e:
            msg = f"下载失败：{str(e)[:160]}"
            update({"status": "error", "error": msg, "message": msg})

    def _handle_batch_start(self, body: dict[str, Any]) -> None:
        urls_in = body.get("urls")
        if isinstance(urls_in, list) and urls_in:
            urls = [str(u).strip() for u in urls_in if str(u).strip().startswith(("http://", "https://"))]
        else:
            raw_text = str(body.get("text") or "")
            urls = parsers.extract_all_urls(raw_text)
        if not urls:
            self._send_json({"ok": False, "error": "未识别到任何有效链接"}, 400)
            return

        quality = str(body.get("quality") or "best")
        skip_dup = bool(body.get("skip_duplicates", True))
        dl_subs = bool(body.get("download_subtitles", False))
        cfg = load_config()

        batch_id = uuid.uuid4().hex[:12]
        items = [
            {
                "index": idx,
                "url": u,
                "title": u,
                "platform": parsers.detect_platform(u)["name"],
                "status": "queued",
                "percent": 0.0,
                "speed": "",
                "message": "排队中…",
                "history_id": "",
            }
            for idx, u in enumerate(urls)
        ]
        with _state_lock:
            _batches[batch_id] = {
                "id": batch_id,
                "status": "running",
                "total": len(items),
                "done": 0,
                "skipped": 0,
                "failed": 0,
                "cancelled": False,
                "items": items,
            }

        def run_batch() -> None:
            existing_keys: set[str] = set()
            if skip_dup:
                for h in load_history():
                    primary = h.get("primary_file") or (h.get("files") or [""])[0]
                    if primary and Path(primary).exists():
                        mk = h.get("media_key") or parsers.normalize_media_key(h.get("source_url") or "")
                        if mk:
                            existing_keys.add(mk)

            def process_one(item_idx: int, u: str) -> None:
                with _state_lock:
                    b = _batches.get(batch_id)
                    if not b or b["cancelled"]:
                        if b:
                            b["items"][item_idx].update({"status": "cancelled", "message": "已取消"})
                        return
                    b["items"][item_idx].update({"status": "parsing", "message": "正在解析…"})

                try:
                    if skip_dup:
                        k_pre = parsers.normalize_media_key(u)
                        if k_pre and k_pre in existing_keys:
                            with _state_lock:
                                _batches[batch_id]["items"][item_idx].update(
                                    {"status": "skipped", "percent": 100.0, "message": "已存在（跳过重复）"}
                                )
                                _batches[batch_id]["skipped"] += 1
                            return

                    parsed_data = parsers.parse_media(u, cfg)
                    mk = parsers.normalize_media_key(parsed_data.get("url") or u)
                    with _state_lock:
                        _batches[batch_id]["items"][item_idx].update(
                            {
                                "title": parsed_data.get("title") or u,
                                "platform": (parsed_data.get("platform") or {}).get("name") or "",
                                "status": "downloading",
                                "message": "开始下载…",
                            }
                        )
                    if skip_dup and mk and mk in existing_keys:
                        with _state_lock:
                            _batches[batch_id]["items"][item_idx].update(
                                {"status": "skipped", "percent": 100.0, "message": "已存在（跳过重复）"}
                            )
                            _batches[batch_id]["skipped"] += 1
                        return

                    def cb(fields: dict[str, Any]) -> None:
                        with _state_lock:
                            if batch_id in _batches:
                                it = _batches[batch_id]["items"][item_idx]
                                if "percent" in fields:
                                    it["percent"] = fields["percent"]
                                if "speed" in fields:
                                    it["speed"] = fields["speed"]
                                if "message" in fields:
                                    it["message"] = fields["message"]

                    result = parsers.download_media(
                        task={"id": f"{batch_id}_{item_idx}"},
                        parsed=parsed_data,
                        quality=quality,
                        config=cfg,
                        progress_cb=cb,
                        download_subtitles=dl_subs,
                    )
                    hist_id = self._record_history_entry(parsed_data, result, quality)
                    if mk:
                        existing_keys.add(mk)
                    fsize = _human_size(int(result.get("file_size") or 0))
                    with _state_lock:
                        _batches[batch_id]["items"][item_idx].update(
                            {
                                "status": "done",
                                "percent": 100.0,
                                "speed": "",
                                "message": f"已完成（{fsize}）",
                                "history_id": hist_id,
                            }
                        )
                        _batches[batch_id]["done"] += 1
                except Exception as e:
                    with _state_lock:
                        _batches[batch_id]["items"][item_idx].update(
                            {"status": "error", "speed": "", "message": f"失败：{str(e)[:80]}"}
                        )
                        _batches[batch_id]["failed"] += 1

            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(process_one, i, u) for i, u in enumerate(urls)]
                for f in futs:
                    try:
                        f.result()
                    except Exception:
                        pass
            with _state_lock:
                if batch_id in _batches:
                    _batches[batch_id]["status"] = "cancelled" if _batches[batch_id]["cancelled"] else "done"

        threading.Thread(target=run_batch, daemon=True).start()
        self._send_json({"ok": True, "batch_id": batch_id, "total": len(urls)})

    def _handle_local_trim(self, body: dict[str, Any]) -> None:
        hist_id = str(body.get("history_id") or "").strip()
        start_str = str(body.get("start") or "").strip()
        end_str = str(body.get("end") or "").strip()
        if not hist_id:
            self._send_json({"ok": False, "error": "缺少 history_id"}, 400)
            return
        matched = next((x for x in load_history() if x.get("id") == hist_id), None)
        if not matched:
            self._send_json({"ok": False, "error": "未找到对应的本地记录"}, 404)
            return
        src_path = Path(matched.get("primary_file") or (matched.get("files") or [""])[0])
        if not src_path.exists() or not src_path.is_file():
            self._send_json({"ok": False, "error": "本地原片文件不存在"}, 404)
            return
        start_s = parsers.parse_timecode(start_str)
        end_s = parsers.parse_timecode(end_str)
        if start_s is None and end_s is None:
            self._send_json({"ok": False, "error": "请填写开始或结束时间（例如 00:05 至 00:20）"}, 400)
            return
        slug = f"{parsers._fmt_tc_slug(start_s)}-{parsers._fmt_tc_slug(end_s)}"
        dest_path = src_path.with_name(f"{src_path.stem}_片段_{slug}.mp4")
        try:
            sz = parsers.trim_video_lossless(str(src_path), start_s, end_s, dest_path)
            fake_parsed = {
                "platform": matched.get("platform"),
                "title": matched.get("title"),
                "author": matched.get("author"),
                "media_type": "video",
                "cover_url": matched.get("cover_url"),
                "url": matched.get("source_url"),
                "referer": matched.get("referer"),
                "resolution": matched.get("resolution"),
            }
            new_hist_id = self._record_history_entry(
                fake_parsed,
                {"files": [str(dest_path)], "primary_file": str(dest_path), "file_size": sz, "save_dir": str(dest_path.parent)},
                "clip",
                title_override=f"[片段 {start_str or '00:00'}-{end_str or '末尾'}] {matched.get('title') or '未命名'}",
            )
            self._send_json({
                "ok": True,
                "history_id": new_hist_id,
                "file": str(dest_path),
                "file_size_text": _human_size(sz),
            })
        except Exception as e:
            self._send_json({"ok": False, "error": f"截取失败：{str(e)[:160]}"})

    def _run_kernel_update(self, kid: str) -> None:
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-U", "yt-dlp"],
                capture_output=True,
                text=True,
                timeout=180,
                creationflags=creationflags,
            )
            ver_proc = subprocess.run(
                [sys.executable, "-c", "import yt_dlp; print(yt_dlp.version.__version__)"],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=creationflags,
            )
            new_ver = (ver_proc.stdout or "").strip()
            out_txt = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-600:]
            with _state_lock:
                if proc.returncode == 0:
                    _kernel_tasks[kid].update({
                        "status": "done",
                        "message": f"内核已更新至 yt-dlp {new_ver or '最新版'}（重启小助手后完全生效）",
                        "output": out_txt,
                        "new_version": new_ver,
                    })
                else:
                    _kernel_tasks[kid].update({
                        "status": "error",
                        "message": "更新失败，请检查网络或代理设置",
                        "output": out_txt,
                    })
        except Exception as e:
            with _state_lock:
                _kernel_tasks[kid].update({
                    "status": "error",
                    "message": f"更新异常：{e}",
                    "output": str(e),
                })

    def _handle_proxy(self, target_url: str, referer: str, mime_override: str = "") -> None:
        if not target_url.startswith(("http://", "https://")):
            self._send_json({"ok": False, "error": "invalid url"}, 400)
            return

        platform = parsers.detect_platform(target_url)
        cfg = load_config()
        no_proxy_primary = bool(cfg.get("direct_domestic", True)) and (
            platform["is_domestic"]
            or any(k in target_url.lower() for k in ("douyinvod", "byteimg", "xhscdn", "bilivideo", "hdslb", "kwimgs", "yximgs", "sinaimg"))
        )
        headers = {
            "User-Agent": parsers.MOBILE_UA if "douyin" in referer.lower() or "douyin" in target_url.lower() else parsers.DESKTOP_UA,
        }
        if referer:
            headers["Referer"] = referer
        range_hdr = self.headers.get("Range")
        if range_hdr:
            headers["Range"] = range_hdr

        attempts = [no_proxy_primary, not no_proxy_primary] if no_proxy_primary else [False, True]
        resp = None
        last_err: Optional[Exception] = None
        for np_flag in attempts:
            opener = parsers._http_opener(no_proxy=np_flag)
            req = urllib.request.Request(target_url, headers=headers)
            try:
                resp = opener.open(req, timeout=20)
                break
            except urllib.error.HTTPError as e:
                if e.code in (200, 206):
                    resp = e
                    break
                last_err = e
                continue
            except Exception as e:
                last_err = e
                continue

        if resp is None:
            self._send_json({"ok": False, "error": f"proxy error: {last_err}"}, 502)
            return

        try:
            with resp:
                status = getattr(resp, "status", None) or resp.getcode() or 200
                self.send_response(status)
                for h_name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                    val = resp.headers.get(h_name)
                    if h_name == "Content-Type" and mime_override and (not val or "octet-stream" in val.lower()):
                        val = mime_override
                    if val:
                        self.send_header(h_name, val)
                if not resp.headers.get("Accept-Ranges"):
                    self.send_header("Accept-Ranges", "bytes")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _handle_local_file(self, hist_id: str, index: int) -> None:
        if not hist_id:
            self._send_json({"ok": False, "error": "missing id"}, 400)
            return
        items = load_history()
        matched = next((x for x in items if x.get("id") == hist_id), None)
        if not matched:
            self._send_json({"ok": False, "error": "history item not found"}, 404)
            return
        files = matched.get("files") or []
        if index >= len(files):
            self._send_json({"ok": False, "error": "file index out of range"}, 404)
            return
        file_path = Path(files[index]).resolve()
        if not file_path.exists() or not file_path.is_file():
            self._send_json({"ok": False, "error": "file missing on disk"}, 404)
            return

        file_size = file_path.stat().st_size
        content_type = _guess_content_type(file_path)
        range_hdr = self.headers.get("Range")
        byte_range = _parse_range_header(range_hdr, file_size) if range_hdr else None

        try:
            if byte_range is not None:
                start, end = byte_range
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Content-Length", str(length))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(64 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            else:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(file_size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with open(file_path, "rb") as f:
                    while True:
                        chunk = f.read(64 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _handle_open_folder(self, body: dict[str, Any]) -> None:
        cfg = load_config()
        raw_path = str(body.get("path") or "").strip()
        hist_id = str(body.get("id") or "").strip()

        target: Optional[Path] = None
        if hist_id:
            items = load_history()
            matched = next((x for x in items if x.get("id") == hist_id), None)
            if matched:
                primary = matched.get("primary_file") or (matched.get("files") or [""])[0]
                if primary and Path(primary).exists():
                    target = Path(primary)
                elif matched.get("save_dir") and Path(matched["save_dir"]).exists():
                    target = Path(matched["save_dir"])
        elif raw_path:
            # Allow config download_dir or any recorded history path
            dl_dir = Path(cfg["download_dir"]).resolve()
            cand = Path(raw_path).resolve()
            allowed_paths = {dl_dir}
            for item in load_history():
                for fp in item.get("files") or []:
                    try:
                        allowed_paths.add(Path(fp).resolve())
                    except Exception:
                        pass
                if item.get("save_dir"):
                    try:
                        allowed_paths.add(Path(item["save_dir"]).resolve())
                    except Exception:
                        pass
            if cand in allowed_paths and cand.exists():
                target = cand
        else:
            dl_dir = Path(cfg["download_dir"])
            dl_dir.mkdir(parents=True, exist_ok=True)
            target = dl_dir

        if target is None or not target.exists():
            self._send_json({"ok": False, "error": "目录或文件不存在"}, 404)
            return

        try:
            if target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                os.startfile(str(target))
            self._send_json({"ok": True})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)

    def _handle_open_file(self, body: dict[str, Any]) -> None:
        hist_id = str(body.get("id") or "").strip()
        if not hist_id:
            self._send_json({"ok": False, "error": "缺少 id"}, 400)
            return
        matched = next((x for x in load_history() if x.get("id") == hist_id), None)
        if not matched:
            self._send_json({"ok": False, "error": "记录不存在"}, 404)
            return
        primary = matched.get("primary_file") or (matched.get("files") or [""])[0]
        if not primary or not Path(primary).exists():
            self._send_json({"ok": False, "error": "本地文件已被移动或删除"}, 404)
            return
        try:
            os.startfile(str(Path(primary)))
            self._send_json({"ok": True})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)


def _start_watchdog(server: ThreadingHTTPServer) -> None:
    def loop() -> None:
        while True:
            time.sleep(1.0)
            if _has_active_download():
                continue
            now = time.time()
            with _state_lock:
                started_at = float(_lifecycle["started_at"])
                ever_seen = bool(_lifecycle["ever_seen"])
                last_ping = float(_lifecycle["last_ping"])
                close_at = float(_lifecycle["close_requested_at"])
            should_stop = False
            reason = ""
            if close_at > 0 and (now - close_at) >= 4.0 and last_ping < close_at:
                should_stop = True
                reason = "client_closed"
            elif ever_seen and (now - last_ping) >= 30.0:
                should_stop = True
                reason = "heartbeat_timeout"
            elif not ever_seen and (now - started_at) >= 90.0:
                should_stop = True
                reason = "no_client_attached"
            if should_stop:
                log_event(f"Watchdog shutting down server: {reason}")
                server.shutdown()
                return

    t = threading.Thread(target=loop, daemon=True)
    t.start()


def main() -> None:
    global _server_ref
    parser = argparse.ArgumentParser(description="MediaCleanerApp local server")
    parser.add_argument("--port", type=int, default=18923)
    parser.add_argument("--no-auto-exit", action="store_true")
    args = parser.parse_args()

    log_event(
        f"Starting MediaCleanerApp server on 127.0.0.1:{args.port} (auto_exit={not args.no_auto_exit})",
        reset=True,
    )
    with _state_lock:
        now = time.time()
        _lifecycle["started_at"] = now
        _lifecycle["ever_seen"] = False
        _lifecycle["last_ping"] = now
        _lifecycle["close_requested_at"] = 0.0

    cfg = load_config()
    try:
        Path(cfg["download_dir"]).mkdir(parents=True, exist_ok=True)
    except Exception as e:
        log_event(f"Failed to ensure download_dir: {e}")

    try:
        server = ReusableThreadingHTTPServer(("127.0.0.1", args.port), MediaHandler)
    except Exception as e:
        log_event(f"Server bind failed: {e}")
        raise

    server.daemon_threads = True
    _server_ref = server
    if not args.no_auto_exit:
        _start_watchdog(server)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        log_event(f"Unhandled server error: {e}")
    finally:
        log_event("Server stopped cleanly")
        server.server_close()


if __name__ == "__main__":
    main()
