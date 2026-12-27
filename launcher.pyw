# -*- coding: utf-8 -*-
"""Portable silent desktop launcher for 无水印高清原片助手."""

from __future__ import annotations

import ctypes
import datetime
import json
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT_DIR = APP_DIR.parent
APP_PY = APP_DIR / "app.py"
LOG_FILE = APP_DIR / "launcher.log"
BROWSER_PROFILE = ROOT_DIR / ".browser_profile"
PORT = 18923
BASE_URL = f"http://127.0.0.1:{PORT}"

BROWSER_CANDIDATES = [
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
]


def log(msg: str, reset: bool = False) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        mode = "w" if reset else "a"
        with open(LOG_FILE, mode, encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def show_error(title: str, message: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)
    except Exception:
        pass


def is_server_alive(timeout: float = 0.6) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{BASE_URL}/api/health", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return bool(data.get("ok"))
    except Exception:
        return False


def find_pythonw() -> str:
    bundled = ROOT_DIR / "runtime" / "pythonw.exe"
    if bundled.exists():
        return str(bundled)
    sibling = Path(sys.executable).with_name("pythonw.exe")
    if sibling.exists():
        return str(sibling)
    return sys.executable


def find_browser() -> Path | None:
    for cand in BROWSER_CANDIDATES:
        if cand.exists():
            return cand
    return None


def start_server() -> bool:
    runner = find_pythonw()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    log(f"Starting server with {runner} {APP_PY} --port {PORT}")
    try:
        subprocess.Popen(
            [runner, str(APP_PY), "--port", str(PORT)],
            cwd=str(APP_DIR),
            creationflags=creationflags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        log(f"Failed to spawn server: {e}")
        return False

    deadline = time.time() + 12.0
    while time.time() < deadline:
        if is_server_alive(timeout=0.5):
            log("Server health check OK")
            return True
        time.sleep(0.2)
    log("Server health check timed out")
    return False


def main() -> None:
    log("Portable launcher invoked", reset=True)
    if is_server_alive():
        log("Reusing already-running server")
    else:
        if not start_server():
            show_error(
                "无水印高清原片助手 - 启动失败",
                f"本地解析服务未能启动（端口 {PORT}）。\n请确认已将整个压缩包完整解压，不要在压缩包预览窗口中直接运行。\n日志：{APP_DIR / 'app.log'}",
            )
            return

    browser = find_browser()
    if browser is not None:
        BROWSER_PROFILE.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(browser),
            f"--app={BASE_URL}",
            "--window-size=1060,820",
            f"--user-data-dir={BROWSER_PROFILE}",
            "--no-proxy-server",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if "msedge" in browser.name.lower():
            cmd.append("--disable-features=msEdgeSidebarV2")
        log(f"Launching standalone window: {browser}")
        try:
            subprocess.Popen(cmd, cwd=str(APP_DIR))
        except Exception as e:
            log(f"Browser launch failed, falling back: {e}")
            webbrowser.open(BASE_URL)
    else:
        log("No Edge/Chrome found; opening default browser")
        webbrowser.open(BASE_URL)


if __name__ == "__main__":
    main()
