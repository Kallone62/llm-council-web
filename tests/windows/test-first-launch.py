"""WIN-02: installed Windows EXE, real visible Chrome and native tray actions."""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import time
import urllib.request

import psutil
from playwright.sync_api import sync_playwright
from pywinauto import Desktop, keyboard
from pywinauto.findwindows import ElementNotFoundError, ElementAmbiguousError

ROOT = Path(__file__).resolve().parents[2]
URL = "http://localhost:8001/app/"
API = "http://127.0.0.1:8001/api/settings"
TITLE = "LLM Council Web"


class AcceptanceFailure(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise AcceptanceFailure(message)


def wait_for(predicate, message, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.25)
    raise AcceptanceFailure(message)


def settings():
    with urllib.request.urlopen(API, timeout=3) as response:
        return json.load(response)


def listener_pid():
    pids = {c.pid for c in psutil.net_connections(kind="tcp")
            if c.status == psutil.CONN_LISTEN and c.laddr.port == 8001}
    require(len(pids) <= 1, "multiple listener owners")
    return next(iter(pids), None)


def matching_chrome(profile):
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            if (proc.info["name"] or "").lower() != "chrome.exe":
                continue
            args = proc.info["cmdline"] or []
            if any(arg.startswith("--type=") for arg in args):
                continue
            if any(arg.startswith("--user-data-dir=") and
                   Path(arg.partition("=")[2]).resolve() == profile.resolve()
                   for arg in args):
                yield proc
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue


def chrome_windows(profile):
    pids = {proc.pid for proc in matching_chrome(profile)}
    return [w for w in Desktop(backend="win32").windows(class_name="Chrome_WidgetWin_1")
            if w.process_id() in pids and w.is_visible() and TITLE in w.window_text()]


def shell_windows():
    return [w for w in Desktop(backend="uia").windows()
            if w.class_name() in {
                "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
                "NotifyIconOverflowWindow", "TopLevelWindowForOverflowXamlIsland"
            } or w.window_text() in {"Notification Overflow", "System tray overflow window"}]


def find_named(windows, name, kind=None):
    for window in windows:
        try:
            for item in window.descendants():
                if (item.window_text() == name and item.is_visible() and
                        (kind is None or item.element_info.control_type == kind)):
                    rect = item.rectangle()
                    if rect.width() > 0 and rect.height() > 0:
                        return item
        except (ElementNotFoundError, ElementAmbiguousError):
            continue
    return None


def tray_icon():
    return find_named(shell_windows(), TITLE)


def overflow_button():
    return next((button for name in (
        "Show hidden icons", "Show Hidden Icons", "Notification Chevron"
    ) if (button := find_named(shell_windows(), name))), None)


def reveal_tray():
    icon = tray_icon()
    if icon:
        return icon
    chevron = overflow_button()
    require(chevron is not None, "tray icon missing: overflow control unavailable")
    chevron.click_input()
    return wait_for(tray_icon, "tray icon missing", seconds=15)


def open_menu():
    reveal_tray().click_input(button="right")

    def menu_items():
        windows = [w for w in Desktop(backend="uia").windows()
                   if w.class_name() == "#32768" or w.element_info.control_type == "Menu"]
        open_item = find_named(windows, "Open LLM Council", "MenuItem")
        quit_item = find_named(windows, "Quit LLM Council", "MenuItem")
        return (open_item, quit_item) if open_item and quit_item else None

    return wait_for(menu_items, "native tray menu missing")


def connect_browser(playwright, profile, error):
    window = wait_for(lambda: next(iter(chrome_windows(profile)), None), error)
    port_file = profile / "DevToolsActivePort"
    wait_for(port_file.is_file, "visible Chrome lacks DevTools endpoint")
    port = int(port_file.read_text(encoding="utf-8").splitlines()[0])
    browser = playwright.chromium.connect_over_cdp(
        f"http://127.0.0.1:{port}", timeout=10000
    )
    page = wait_for(lambda: next(
        (page for context in browser.contexts for page in context.pages
         if page.url == URL), None
    ), "launched browser did not navigate to the app")
    page.get_by_role("button", name="+ New Conversation", exact=True).wait_for(
        state="visible", timeout=15000
    )
    page.get_by_text("No conversations yet", exact=True).wait_for(
        state="visible", timeout=15000
    )
    require(page.title() == TITLE, "incorrect browser title")
    data = settings()
    require(data["profile"] == "free" and data["api_key_configured"] is False,
            "installed API not ready with Free/no-key settings")
    return window, page


def stop_process(proc):
    try:
        if proc.is_running():
            proc.kill()
            proc.wait(timeout=10)
    except psutil.NoSuchProcess:
        pass


def test_launch(package, evidence):
    evidence.mkdir(parents=True, exist_ok=True)
    require(os.name == "nt", "interactive Windows desktop required")
    user32 = ctypes.windll.user32
    user32.OpenInputDesktop.restype = ctypes.c_void_p
    user32.CloseDesktop.argtypes = [ctypes.c_void_p]
    handle = user32.OpenInputDesktop(0, False, 0x0001)
    require(bool(handle), "interactive Windows input desktop unavailable")
    user32.CloseDesktop(handle)
    require(bool(shell_windows()), "interactive Windows taskbar unavailable")
    require(listener_pid() is None, "test requires an unused port 8001")
    require(not any(os.environ.get(k) for k in (
        "OPENROUTER_API_KEY", "LLM_COUNCIL_CONFIG", "LLM_COUNCIL_UI_DATA_DIR"
    )), "test requires an unconfigured environment")
    chrome = next((p for p in (
        Path(os.environ["ProgramFiles"]) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ["ProgramFiles(x86)"]) / "Google/Chrome/Application/chrome.exe"
    ) if p.is_file()), None)
    require(chrome is not None, "installed Chrome required")
    desktop_dir = Path(subprocess.check_output(
        ["pwsh", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
        text=True
    ).strip())
    require(desktop_dir.is_dir(), "real desktop directory required")
    shortcut = desktop_dir / "LLM Council Web.lnk"
    require(not shortcut.exists(), "test requires an unused desktop shortcut")
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    declared = Path(str(package) + ".sha256").read_text().split()[0]
    require(digest == declared.lower(), "candidate ZIP hash mismatch")
    print(f"WIN-02 candidate SHA256: {digest}", flush=True)

    with tempfile.TemporaryDirectory(prefix="council-win02-") as directory:
        temp = Path(directory)
        profile = temp / "chrome-profile"
        local = temp / "local"
        local.mkdir()
        exe = local / "Programs/LLMCouncilWeb/LLMCouncilWeb.exe"
        env = dict(os.environ)
        for key in ("LLM_COUNCIL_NO_BROWSER", "LLM_COUNCIL_NO_TRAY"):
            env.pop(key, None)
        env["LOCALAPPDATA"] = str(local)
        # Actual webbrowser preference, not a stub or test-launched browser.
        env["BROWSER"] = (
            f'"{chrome.as_posix()}" --user-data-dir="{profile.as_posix()}" '
            "--remote-debugging-port=0 --no-first-run --no-default-browser-check "
            "--disable-background-mode --disable-background-networking "
            "--disable-component-update --new-window %s &"
        )
        proc = None
        try:
            require(not list(matching_chrome(profile)), "test browser already running")
            with (evidence / "installer.log").open("w", encoding="utf-8") as log:
                result = subprocess.run(
                    ["pwsh", "-NoProfile", "-File", str(ROOT / "scripts/install.ps1"),
                     "-PackageZip", str(package)], env=env, stdout=log,
                    stderr=subprocess.STDOUT, timeout=90
                )
            require(result.returncode == 0, "real installer failed")
            require(shortcut.is_file(), "installer shortcut missing")
            data = exe.read_bytes()
            pe = struct.unpack_from("<I", data, 0x3C)[0]
            require(struct.unpack_from("<H", data, pe + 24 + 68)[0] == 2,
                    "installed executable is not GUI subsystem")
            pid = wait_for(listener_pid, "installed listener missing")
            proc = psutil.Process(pid)
            require(Path(proc.exe()).resolve() == exe.resolve(),
                    "listener is not the installed EXE")
            with sync_playwright() as playwright:
                window, page = connect_browser(
                    playwright, profile, "automatic browser launch missing"
                )
                page.screenshot(path=evidence / "first-ui.png")
                print("WIN-02 automatic visible browser and rendered UI/API PASS", flush=True)
                window.set_focus()
                keyboard.send_keys("%{F4}")
                wait_for(lambda: not chrome_windows(profile), "browser did not close")
                wait_for(lambda: not list(matching_chrome(profile)),
                         "browser process did not exit")
                require(proc.is_running() and listener_pid() == pid,
                        "closing browser incorrectly stopped application")
                require(settings()["profile"] == "free", "API unavailable after browser close")
                print("WIN-02 browser closed; application still serving PASS", flush=True)

                open_item, _ = open_menu()
                open_item.parent().capture_as_image().save(evidence / "tray-menu.png")
                open_item.click_input()
                _, page = connect_browser(
                    playwright, profile, "tray Open did not reopen browser"
                )
                page.screenshot(path=evidence / "reopened-ui.png")
                print("WIN-02 native tray Open and visible browser PASS", flush=True)

                _, quit_item = open_menu()
                quit_item.click_input()
                try:
                    code = proc.wait(timeout=25)
                except psutil.TimeoutExpired as exc:
                    raise AcceptanceFailure("tray Quit did not stop application") from exc
                require(code == 0, "tray Quit returned nonzero process exit")
                wait_for(lambda: listener_pid() is None, "tray Quit left port listening")
                wait_for(lambda: tray_icon() is None, "tray Quit left visible icon")
                chevron = overflow_button()
                if chevron:
                    chevron.click_input()
                    time.sleep(0.5)
                    require(tray_icon() is None, "tray Quit left overflow icon")
                    keyboard.send_keys("{ESC}")
                print("WIN-02 native tray Quit, exit 0 and released port PASS", flush=True)
        finally:
            if proc is not None:
                stop_process(proc)
            for candidate in psutil.process_iter(["exe"]):
                try:
                    if candidate.info["exe"] and Path(candidate.info["exe"]).resolve() == exe.resolve():
                        stop_process(candidate)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            for browser_proc in list(matching_chrome(profile)):
                stop_process(browser_proc)
            if shortcut.exists():
                shortcut.unlink()
            logs = local / "LLMCouncilWeb/logs"
            if logs.exists():
                for logfile in logs.glob("*.log"):
                    (evidence / logfile.name).write_bytes(logfile.read_bytes())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("package", type=Path)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    try:
        test_launch(args.package.resolve(), args.evidence.resolve())
    except AcceptanceFailure as exc:
        print(f"WIN-02 FAIL: {exc}", flush=True)
        return 1
    print("WIN-02 genuine interactive first launch PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
