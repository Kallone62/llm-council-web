"""Quiet Windows desktop launcher for the original UI + Amiable Council engine.

The frozen EXE has the GUI subsystem (no terminal). Run the unmodified
production React UI and FastAPI on loopback and manage lifetime from a tray
icon. Logs are saved in the user's local application data folder.
"""

from __future__ import annotations

import ctypes
from datetime import date
import multiprocessing
import os
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path


HOST = "127.0.0.1"
PORT = 8001
URL = f"http://localhost:{PORT}/app/"


def frontend_dist() -> Path:
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return root / "frontend" / "dist"


def _log_path() -> Path:
    """Writable logs must not depend on the executable installation directory."""
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    log_dir = base / "LLMCouncilWeb" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / f"council-{date.today().isoformat()}.log"


def _configure_gui_logging() -> Path:
    path = _log_path()
    # PyInstaller --windowed sets stdout/stderr to None; uvicorn and libraries
    # still need valid streams for logging and traceback reporting.
    stream = path.open("a", encoding="utf-8", buffering=1)
    sys.stdout = stream
    sys.stderr = stream
    print(f"Starting LLM Council Web; log: {path}", flush=True)
    return path


def _message_box(message: str, *, error: bool = False) -> None:
    """Show startup errors without relying on a console or Tk installation."""
    if os.name == "nt":
        ctypes.windll.user32.MessageBoxW(
            None,
            message,
            "LLM Council Web",
            0x10 if error else 0x40,
        )
    else:
        print(message, file=sys.stderr)


def _open_browser_when_ready() -> None:
    for _ in range(80):
        try:
            with urllib.request.urlopen(URL, timeout=1) as response:
                if response.status == 200:
                    webbrowser.open(URL)
                    return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(0.25)
    print(f"Could not open {URL}. Open it manually in your browser.", flush=True)


def _ensure_local_port_available() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
        try:
            check.bind((HOST, PORT))
        except OSError as exc:
            raise RuntimeError(
                f"Port {PORT} is already in use. Close the other LLM Council "
                "instance from its tray icon, then try again."
            ) from exc


def _start_tray(server):
    """Windows system tray: open the app or exit without a terminal window."""
    import pystray
    from PIL import Image

    # Use the exact same user-provided SVG, rasterized during packaging.
    tray_path = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "brand" / "icon-64.png"
    if not tray_path.is_file():
        raise RuntimeError(f"Packaged LLM Council tray icon is missing: {tray_path}")
    with Image.open(tray_path) as source:
        image = source.convert("RGBA")

    def open_app(_icon, _item):
        webbrowser.open(URL)

    def quit_app(icon, _item):
        server.should_exit = True
        icon.stop()

    icon = pystray.Icon(
        "LLMCouncilWeb",
        image,
        "LLM Council Web",
        menu=pystray.Menu(
            pystray.MenuItem("Open LLM Council", open_app, default=True),
            pystray.MenuItem("Quit LLM Council", quit_app),
        ),
    )
    icon.run_detached()
    return icon


def main() -> None:
    from fastapi.staticfiles import StaticFiles

    built = frontend_dist()
    if not (built / "index.html").is_file():
        raise RuntimeError(
            "The React frontend files are missing. Extract the complete "
            "release ZIP, including the _internal folder, before launching."
        )

    _ensure_local_port_available()

    audit_path = os.getenv("LLM_COUNCIL_WIN07_AUDIT")
    audit_key = os.getenv("LLM_COUNCIL_WIN07_KEY_SHA256")
    if audit_path or audit_key:
        if not audit_path or not audit_key:
            raise RuntimeError("Incomplete WIN-07 transport audit configuration.")
        from backend.live_request_audit import install_request_audit

        install_request_audit(audit_path, audit_key)

    # Import after the frozen-data path and executable location are set;
    # backend.config resolves the external YAML, .env and JSON storage then.
    from backend.main import app
    import uvicorn

    # Preserve the existing FastAPI API routes and SSE engine pipeline.
    app.mount("/app", StaticFiles(directory=str(built), html=True), name="frontend")

    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORT, log_level="info"))
    tray = None
    try:
        # Skip the tray only in explicitly headless automated smoke tests.
        if os.getenv("LLM_COUNCIL_NO_TRAY") != "1":
            tray = _start_tray(server)
        if os.getenv("LLM_COUNCIL_NO_BROWSER") != "1":
            threading.Thread(target=_open_browser_when_ready, daemon=True).start()
        print(f"Serving LLM Council Web at {URL}", flush=True)
        server.run()
    finally:
        if tray is not None:
            tray.stop()


def _validate_staged_upgrade() -> int:
    """Installer-only preflight using this exact packaged engine; no UI or network."""
    try:
        from backend import config as app_config
        from backend.upgrade_config import validate_upgrade_config

        path = app_config.DEFAULT_COUNCIL_CONFIG_PATH
        if not app_config.get_council_config_path().samefile(path):
            raise ValueError("Configuration override points outside the staged installation")
        validate_upgrade_config(path)

        # Reuse the production Free safety guard, not an independent policy.
        # A missing key is valid at upgrade time; conflicts must still fail.
        from fastapi import HTTPException
        from backend.main import _free_run_guard

        try:
            _free_run_guard()
        except HTTPException as exc:
            if exc.status_code != 400:
                raise
    except Exception as exc:
        # Validation errors can contain YAML values or credentials. Do not log them.
        print(f"Upgrade YAML validation rejected ({type(exc).__name__}). "
              "Review llm_council.yaml and environment overrides.", flush=True)
        return 2
    print("Upgrade YAML validation passed", flush=True)
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    log_path = None
    try:
        log_path = _configure_gui_logging()
        if sys.argv[1:] == ["--validate-upgrade-config"]:
            sys.exit(_validate_staged_upgrade())
        main()
    except Exception as exc:
        traceback.print_exc()
        details = f"\n\nDetails saved to:\n{log_path}" if log_path else ""
        _message_box(
            f"LLM Council Web could not start.\n\n{exc}{details}",
            error=True,
        )
        sys.exit(1)
