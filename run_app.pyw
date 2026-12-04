import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

_CREATE_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _is_port_open(port: int, timeout: float = 0.03) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


def _check_docuforge_health(port: int, timeout: float = 0.4) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as resp:
            if resp.status != 200:
                return False
            return b"DocuForge" in resp.read()
    except Exception:
        return False


def find_port(start: int = 8765, end: int = 8785) -> tuple[int, bool]:
    for p in range(start, end + 1):
        if not _is_port_open(p):
            return p, False
        if _check_docuforge_health(p):
            return p, True
    return start, False


def _find_chromium_browser() -> Optional[str]:
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for cand in candidates:
        if cand and cand.is_file():
            return str(cand)
    return None


def _launch_app_window(url: str) -> None:
    browser = _find_chromium_browser()
    if browser:
        si = None
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
        try:
            subprocess.Popen(
                [browser, f"--app={url}", "--window-size=1280,820"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
                startupinfo=si,
            )
            return
        except Exception:
            pass
    webbrowser.open(url)


def main() -> None:
    log_dir = PROJECT_ROOT / "workspaces" / "_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    sys.stdout = open(log_dir / "app_stdout.log", "a", encoding="utf-8", buffering=1)
    sys.stderr = open(log_dir / "app_stderr.log", "a", encoding="utf-8", buffering=1)

    headless = bool(os.environ.get("DOCUFORGE_NO_BROWSER"))
    port, already_running = find_port()
    url = f"http://127.0.0.1:{port}"

    if already_running:
        if not headless:
            _launch_app_window(url)
        return

    listen_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
    listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listen_sock.bind(("127.0.0.1", port))
    listen_sock.listen(128)
    listen_sock.set_inheritable(True)

    import uvicorn
    from app.main import _cleanup_temp_workspaces, app, set_uvicorn_server

    _cleanup_temp_workspaces()
    legacy_webview_dir = PROJECT_ROOT / "workspaces" / "_webview"
    if legacy_webview_dir.exists():
        import shutil
        shutil.rmtree(legacy_webview_dir, ignore_errors=True)

    config = uvicorn.Config(
        app=app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        log_config=None,
        access_log=False,
        loop="asyncio",
        http="h11",
        ws="none",
        lifespan="off",
        interface="asgi3",
    )
    server = uvicorn.Server(config)
    set_uvicorn_server(server)

    if not headless:
        def _wait_and_open() -> None:
            for _ in range(200):
                if _check_docuforge_health(port, timeout=0.3):
                    break
                time.sleep(0.03)
            _launch_app_window(url)

        threading.Thread(target=_wait_and_open, name="docuforge-launcher", daemon=True).start()

    try:
        server.run(sockets=[listen_sock])
    finally:
        try:
            _cleanup_temp_workspaces()
        except Exception:
            pass
        try:
            listen_sock.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
