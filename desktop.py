"""Windows launcher. The HTTP service lives exactly as long as the app window."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import webbrowser
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

TITLE = "专利智研 · PatentMind"


def data_directory(explicit: Path | None) -> Path:
    if explicit:
        path = explicit.resolve()
    else:
        path = Path(os.environ["LOCALAPPDATA"]) / "PatentMind-Agent"
    path.mkdir(parents=True, exist_ok=True)
    return path


def acquire_instance(root: Path, stack: ExitStack) -> bool:
    # A second service could mark the first service's active jobs as interrupted.
    key = hashlib.sha256(os.fsencode(os.path.normcase(root))).hexdigest()[:32]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateMutexW(None, False, rf"Local\PatentMind-{key}")
    status = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(status)
    stack.callback(kernel.CloseHandle, handle)
    if status != 183:  # ERROR_ALREADY_EXISTS
        return True
    user = ctypes.windll.user32
    hwnd = user.FindWindowW(None, TITLE)
    if hwnd:
        if user.IsIconic(hwnd):
            user.ShowWindow(hwnd, 9)
        user.SetForegroundWindow(hwnd)
    return False


def browser_window(url: str) -> None:
    target = urlsplit(url)
    if target.scheme != "http" or target.hostname != "127.0.0.1":
        raise ValueError("浏览器仅允许连接本机服务")
    for folder in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        if not os.environ.get(folder):
            continue
        edge = Path(os.environ[folder]) / "Microsoft/Edge/Application/msedge.exe"
        if not edge.is_file():
            continue
        with tempfile.TemporaryDirectory(prefix="PatentMind-", ignore_cleanup_errors=True) as profile:
            proc = subprocess.run(
                [
                    str(edge),
                    f"--user-data-dir={profile}",
                    "--no-proxy-server",
                    "--disable-background-mode",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-sync",
                    "--app=" + url,
                ],
                check=False,
            )
            if proc.returncode == 0:
                return
    # A browser tab can be closed or reloaded independently of this process.
    # This small control window keeps the service alive until the user exits.
    if not webbrowser.open(url, new=1):
        raise RuntimeError("没有可用的默认浏览器")
    ctypes.windll.user32.MessageBoxW(
        None,
        "专利智研已在默认浏览器打开。\n\n使用期间请保留此窗口。"
        "结束工作后，单击“确定”停止本地服务并退出。",
        TITLE,
        0x40,
    )


def edge_window(url: str, check: bool = False) -> None:
    import webview
    from webview.platforms import winforms

    if not winforms.is_chromium:
        raise RuntimeError("未检测到 Microsoft Edge WebView2")
    webview.settings["ALLOW_FILE_URLS"] = False
    webview.settings["ALLOW_DOWNLOADS"] = True
    user = ctypes.windll.user32
    width, height = user.GetSystemMetrics(0), user.GetSystemMetrics(1)
    window = webview.create_window(
        TITLE,
        url,
        width=min(1380, width - 48),
        height=min(900, height - 86),
        min_size=(min(1024, width - 16), min(700, height - 60)),
        maximized=width < 1280 or height < 800,
        background_color="#f5f8fa",
        text_select=True,
        hidden=check,
    )
    ready = threading.Event()
    final_close = threading.Event()
    flushing = threading.Event()
    timed_out = threading.Event()

    def flush_and_close():
        # Never block the synchronous WinForms closing callback on WebView2.
        saved = False
        try:
            window.run_js("""
                window.__pmSaved = 0;
                Promise.resolve().then(() => window.flushDraftOnExit?.())
                    .then(() => { window.__pmSaved = 1 }, () => { window.__pmSaved = -1 });
            """)
            for _ in range(120):
                status = window.run_js("window.__pmSaved")
                if status:
                    saved = status == 1
                    break
                time.sleep(0.025)
        except Exception:
            pass
        if (
            not saved
            and not check
            and ctypes.windll.user32.MessageBoxW(
                None, "暂时无法确认草稿已保存。仍要退出吗？", TITLE, 0x134
            )
            != 6
        ):
            flushing.clear()
            return
        final_close.set()
        window.destroy()

    def closing():
        if final_close.is_set() or not window.events.loaded.is_set():
            return True
        if not flushing.is_set():
            flushing.set()
            threading.Thread(target=flush_and_close, daemon=True).start()
        return False

    def verify_startup():
        deadline = time.monotonic() + 25
        while not window.events.closed.is_set() and time.monotonic() < deadline:
            if not window.events.loaded.wait(0.2):
                continue
            if not check:
                return
            if window.run_js("""Boolean(document.querySelector('#rail')?.children.length &&
                              document.querySelector('#page')?.innerText.trim() &&
                              !document.querySelector('#page').innerText.includes('正在打开本地专利库'))"""):
                ready.set()
                window.destroy()
                return
            time.sleep(0.1)
        if not window.events.closed.is_set():
            timed_out.set()
            window.destroy()

    window.events.closing += closing
    webview.start(
        verify_startup,
        gui="edgechromium",
        private_mode=True,
        localization={"windows.fileFilter.allFiles": "所有文件"},
    )
    if timed_out.is_set() or (check and not ready.is_set()):
        raise RuntimeError("WebView2 窗口未能加载应用界面")


def self_test(url: str, window: bool) -> None:
    """Probe the actual packaged assets and native libraries, entirely offline."""
    from docx import Document
    from openpyxl import Workbook
    from rapidocr_onnxruntime import RapidOCR
    from vector_index import assets_present, embed
    from reports import export
    from toolkit import NAMES, schema
    import pypdfium2
    import requests
    import bs4
    import webview

    local = build_opener(ProxyHandler({}))
    with local.open(url, timeout=15) as response:
        if response.status != 200 or b"<html" not in response.read().lower():
            raise RuntimeError("无法读取主页面")
    origin, key = url.split("#", 1)
    request = Request(
        origin + "state", data=b"{}", headers={"X-PM": key, "Content-Type": "application/json"}
    )
    with local.open(request, timeout=15) as response:
        state = json.load(response)["result"]
        if not {"topics", "stats", "usage"} <= state.keys():
            raise RuntimeError("无法读取本地状态")
    Document()
    Workbook().close()
    for name in NAMES:
        schema(name)
    RapidOCR()
    if assets_present() and len(embed("电机散热")) != 1536:
        raise RuntimeError("本地语义检索模型加载失败")
    with tempfile.TemporaryDirectory() as tmp:
        export(Path(tmp), "pdf", "专利智研", [{"role": "user", "content": "离线检查"}], [])
    if not assets_present():
        print("Optional vector assets absent. Local full-text search is available.")
    print("Local service, tool schemas, OCR and report checks passed.")
    if window:
        edge_window(url, check=True)


def main() -> int:
    # Keep proxy policy local to this application process and its webview.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        os.environ.pop(name, None)
    os.environ["NO_PROXY"] = "*"
    os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = "--no-proxy-server"
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--test-window", action="store_true")
    args = parser.parse_args()
    testing = args.self_test or args.test_window
    root = None
    with ExitStack() as stack:
        try:
            if testing and args.data_dir is None:
                args.data_dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            root = data_directory(args.data_dir)
            if not acquire_instance(root, stack):
                return 2 if testing else 0
            import server

            service = server.start(root)
            stack.callback(service.close)
            if testing:
                self_test(service.url, args.test_window)
                (root / "self-test.txt").write_text("OK\n", encoding="utf-8")
            elif args.browser:
                browser_window(service.url)
            else:
                try:
                    edge_window(service.url)
                except Exception:
                    browser_window(service.url)
            return 0
        except Exception as exc:
            if testing:
                if root:
                    (root / "self-test.txt").write_text(traceback.format_exc(), encoding="utf-8")
                if sys.stderr:
                    traceback.print_exc()
            else:
                ctypes.windll.user32.MessageBoxW(
                    None,
                    f"无法启动专利智研（{type(exc).__name__}）。\n"
                    "请检查运行依赖是否完整、数据目录是否可写。"
                    f"\n\n数据目录：{root or '未能创建'}",
                    TITLE,
                    0x10,
                )
            return 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    raise SystemExit(main())
