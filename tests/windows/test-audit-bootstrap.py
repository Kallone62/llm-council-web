"""WIN-07 packaged observer bootstrap, deliberately without provider credentials."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import urllib.error

from win07_oracle import MODELS, require
from win07_attempts import verify_startup


def load_driver():
    spec = importlib.util.spec_from_file_location("win07_live", Path(__file__).with_name("test-live-council.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_keyless(win03, settings):
    require(settings["profile"] == "free" and settings["models"] == list(MODELS)
            and settings["api_key_configured"] is False, "packaged keyless Free settings mismatch")
    entry = win03.api("/api/conversations", "POST", {})
    detail = "/api/conversations/" + entry["id"]
    try:
        win03.api(detail + "/message/stream", "POST", {"content": "No key bootstrap probe"})
    except urllib.error.HTTPError as exc:
        require(exc.code == 400 and "API key" in json.load(exc)["detail"], "keyless round not explicitly rejected")
    else:
        raise ValueError("keyless round accepted")
    require(win03.api(detail)["messages"] == [], "keyless round changed conversation")


def check_journal(path, pid):
    require(path.is_file(), "audit startup journal missing")
    verify_startup([json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()], pid)


def exercise(candidate):
    import psutil

    driver = load_driver()
    win03 = driver.load_helpers()
    win03.verify_zip(candidate)
    require(win03.listener() is None, "port 8001 occupied")
    shortcut = win03.desktop_shortcut()
    require(not shortcut.exists(), "unused test desktop required")
    with tempfile.TemporaryDirectory(prefix="council-win07-bootstrap-") as folder:
        work = Path(folder)
        local = work / "local"
        target = local / "Programs" / "LLMCouncilWeb"
        exe = target / "LLMCouncilWeb.exe"
        env = driver.isolated_env(local)
        # A fingerprint only: no usable or synthetic inference key is set.
        fingerprint = hashlib.sha256(b"win07-keyless-bootstrap").hexdigest()
        first, absent, restored = (work / name for name in ("first.jsonl", "absent.jsonl", "restored.jsonl"))
        def audit_env(journal):
            return {**env, "LLM_COUNCIL_WIN07_AUDIT": str(journal), "LLM_COUNCIL_WIN07_KEY_SHA256": fingerprint}

        def launch(child_env):
            child = subprocess.Popen([str(exe)], cwd=target, env=child_env)
            process, settings = win03.wait_ready(exe, win03.ENGINE)
            require(process.pid == child.pid, "unexpected bootstrap process identity")
            return process, settings

        def stop(process):
            win03.stop(process)
            win03.require_stopped()

        try:
            result, _ = win03.run_installer(win03.ROOT / "scripts" / "install.ps1", candidate, audit_env(first), work, 100)
            require(result.returncode == 0, "audited installer bootstrap failed")
            process, settings = win03.wait_ready(exe, win03.ENGINE)
            check_journal(first, process.pid)
            verify_keyless(win03, settings)
            check_journal(first, process.pid)
            require(not (target / ".env").exists(), "keyless bootstrap created credential file")
            stop(process)
            print("WIN-07 packaged audit startup and keyless rejection PASS", flush=True)

            process, settings = launch(env)
            verify_keyless(win03, settings)
            try:
                check_journal(absent, process.pid)
            except ValueError as exc:
                require(str(exc) == "audit startup journal missing", "wrong negative control rejection")
            else:
                raise ValueError("ordinary launch falsely accepted as audited")
            require(not absent.exists(), "ordinary launch unexpectedly created audit journal")
            stop(process)
            print("WIN-07 audit-disabled negative control detected: audit startup journal missing", flush=True)

            process, settings = launch(audit_env(restored))
            verify_keyless(win03, settings)
            check_journal(restored, process.pid)
            stop(process)
            print("WIN-07 packaged audit genuine restore PASS (no provider calls)", flush=True)
        finally:
            for proc in psutil.process_iter(["exe"]):
                try:
                    if proc.info["exe"] and Path(proc.info["exe"]).resolve() == exe.resolve():
                        win03.stop(proc)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if shortcut.exists():
                shortcut.unlink()
            win03.require_stopped()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    require(os.name == "nt", "Windows required for packaged audit bootstrap")
    exercise(args.candidate.resolve())


if __name__ == "__main__":
    main()
