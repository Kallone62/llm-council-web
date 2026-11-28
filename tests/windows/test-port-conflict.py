"""WIN-06 actual Windows EXE/installer against foreign and previous-release listeners."""
from contextlib import contextmanager
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request

import psutil

from win03_oracle import assert_payload, assert_preserved, digest, manifest, payload_manifest, require, user_state
from win06_fixture import SETTINGS, UI
from win06_output import diagnostic_text

spec = importlib.util.spec_from_file_location("win03_upgrade", Path(__file__).with_name("test-real-upgrade.py"))
win03 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(win03)

EARLY = "Port 8001 is already in use. Close the other LLM Council instance or stop the service using this port before installing."
LATE = "Port 8001 is already in use by another process. Installation cannot continue."


def await_condition(predicate, message, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.2)
    require(False, message)


def wait_foreign_listener(child, log_path):
    """Require the actual spawned interpreter to own the socket, not a redirector."""
    deadline = time.monotonic() + 15
    marker = f"WIN06 foreign listener ready: PID={child.pid} port=8001"
    while time.monotonic() < deadline:
        owner = win03.listener()
        output = log_path.read_text(encoding="utf-8", errors="replace")
        require(child.poll() is None, f"foreign process exited: {child.returncode}; log={output!r}")
        if owner == child.pid and marker in output:
            return
        time.sleep(0.2)
    require(False, f"foreign listener did not start: spawned PID={child.pid}, "
                   f"listener PID={win03.listener()}, log={log_path.read_text(encoding='utf-8', errors='replace')!r}")


@contextmanager
def foreign_listener(evidence):
    evidence.mkdir(parents=True, exist_ok=True)
    require(win03.listener() is None, "WIN-06 requires unused port")
    requests = evidence / "foreign-requests.log"
    requests.write_text("", encoding="utf-8")
    log_path = evidence / "foreign-process.log"
    # Windows venv python.exe is a redirector; the stdlib-only server needs
    # the real interpreter so Popen.pid is the HTTP listener's actual PID.
    with log_path.open("w", encoding="utf-8") as log:
        child = subprocess.Popen(
            [sys._base_executable, str(Path(__file__).with_name("win06_fixture.py")), "8001", str(requests)],
            stdout=log, stderr=subprocess.STDOUT,
        )
        process = psutil.Process(child.pid)
        try:
            wait_foreign_listener(child, log_path)
            print(f"WIN-06 foreign process verified: spawned/listener PID={child.pid}", flush=True)
            with urllib.request.urlopen(win03.BASE + "/app/", timeout=5) as response:
                require(response.status == 200 and response.read() == UI, "foreign UI fixture invalid")
            require(win03.api("/api/settings") == SETTINGS, "foreign settings fixture invalid")
            baseline = requests.read_bytes()
            yield process, requests, baseline
        finally:
            win03.stop(process)


def check_foreign(process, requests, baseline):
    require(process.is_running() and win03.listener() == process.pid, "foreign process or listener was disturbed")
    require(requests.read_bytes() == baseline, "installer or launcher contacted foreign HTTP service")
    require(win03.api("/") == {"service": "WIN06 foreign"}, "foreign service no longer responds")
    return requests.read_bytes()


def check_rejected(result, output, expected):
    require(result.returncode != 0, "port-conflicted installer reported success")
    require("Installed to " not in output, "port-conflicted installer printed success")
    require(expected in diagnostic_text(output), "port conflict not explicitly reported")


def cleanup_candidate(exe):
    for process in psutil.process_iter(["exe"]):
        try:
            if process.info["exe"] and Path(process.info["exe"]).resolve() == exe.resolve():
                win03.stop(process)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass


def direct_collision(candidate, temp, env, process, requests, baseline):
    extracted = win03.extract(candidate, temp / "direct")
    exe = extracted / "LLMCouncilWeb.exe"
    log_dir = Path(env["LOCALAPPDATA"]) / "LLMCouncilWeb" / "logs"
    child = subprocess.Popen([str(exe)], cwd=extracted, env=env)
    launched = psutil.Process(child.pid)
    try:
        def port_error():
            return any("Port 8001 is already in use." in log.read_text(encoding="utf-8", errors="replace")
                       for log in log_dir.glob("*.log"))
        await_condition(port_error, "direct EXE did not report port collision")
        return check_foreign(process, requests, baseline)
    finally:
        win03.stop(launched)


def clean_case(candidate, installer, evidence, expected, recovery=False, direct=False):
    evidence.mkdir(parents=True, exist_ok=True)
    shortcut = win03.desktop_shortcut()
    require(not shortcut.exists(), "WIN-06 requires unused shortcut")
    with tempfile.TemporaryDirectory(prefix="council-win06-clean-") as folder:
        temp = Path(folder)
        local = temp / "local"
        target = local / "Programs" / "LLMCouncilWeb"
        exe = target / "LLMCouncilWeb.exe"
        env = dict(os.environ, LOCALAPPDATA=str(local), LLM_COUNCIL_NO_BROWSER="1", LLM_COUNCIL_NO_TRAY="1")
        installed = None
        try:
            with foreign_listener(evidence) as (foreign, requests, baseline):
                if direct:
                    baseline = direct_collision(candidate, temp, env, foreign, requests, baseline)
                result, output = win03.run_installer(installer, candidate, env, evidence, 100)
                check_rejected(result, output, expected)
                require(not target.exists(), "failed clean install left target")
                require(not shortcut.exists(), "failed clean install left shortcut")
                require(not list(target.parent.glob("LLMCouncilWeb.backup-*")), "failed clean install created backup")
                check_foreign(foreign, requests, baseline)
                print(f"WIN-06 clean/{expected == LATE}: explicit collision, no install and foreign service unchanged PASS", flush=True)
            win03.require_stopped()
            if recovery:
                recovery_evidence = evidence / "recovery"
                recovery_evidence.mkdir()
                result, _ = win03.run_installer(installer, candidate, env, recovery_evidence, 100)
                require(result.returncode == 0, "clean recovery installer failed")
                installed, settings = win03.wait_ready(exe, win03.ENGINE)
                require(settings["profile"] == "free" and settings["use_profile_models"] is True
                        and settings["api_key_configured"] is False, "clean recovery settings incorrect")
                require(win03.api("/api/conversations") == [], "clean recovery has unexpected history")
                assert_payload(target, payload_manifest(win03.extract(candidate, temp / "genuine")))
                require(shortcut.is_file(), "clean recovery shortcut missing")
                print("WIN-06 genuine clean recovery PASS", flush=True)
        finally:
            win03.stop(installed)
            cleanup_candidate(exe)
            if shortcut.exists():
                shortcut.unlink()
            win03.require_stopped()
            for logfile in (local / "LLMCouncilWeb" / "logs").glob("*.log"):
                (evidence / logfile.name).write_bytes(logfile.read_bytes())


def prior_case(old_zip, tag, candidate, expected_payload, installer, evidence):
    with win03.isolated_prior_install(old_zip, tag, candidate, evidence, "WIN-06") as context:
        _, target, exe, env, shortcut, engine, kind = context
        prior = upgraded = None
        try:
            prior, _ = win03.launch_prior(exe, env, engine)
            desired, history = win03.seed_prior(target, kind)
            before = manifest(target)
            state = user_state(target)
            old_payload = payload_manifest(target)
            result, output = win03.run_installer(installer, candidate, env, evidence, 100)
            check_rejected(result, output, EARLY)
            require(prior.is_running() and win03.listener() == prior.pid, "existing application process was disturbed")
            require(manifest(target) == before, "port-conflicted upgrade changed previous installation")
            require(not shortcut.exists(), "port-conflicted upgrade changed shortcut")
            require(not list(target.parent.glob("LLMCouncilWeb.backup-*")), "port-conflicted upgrade moved previous installation")
            win03.check_settings(win03.api("/api/settings"), desired)
            win03.check_history(history)
            print(f"WIN-06 {tag} live old EXE/PID and full prior data unchanged PASS", flush=True)
            win03.stop(prior)
            win03.require_stopped()
            recovery_evidence = evidence / "recovery"
            recovery_evidence.mkdir()
            result, _ = win03.run_installer(installer, candidate, env, recovery_evidence, 100)
            require(result.returncode == 0, "upgrade recovery installer failed")
            assert_preserved(target, state)
            assert_payload(target, expected_payload)
            upgraded, settings = win03.wait_ready(exe, win03.ENGINE)
            require(upgraded.pid != prior.pid, "old process served recovery")
            win03.check_settings(settings, desired)
            win03.check_history(history)
            backups = list(target.parent.glob("LLMCouncilWeb.backup-*"))
            require(len(backups) == 1, "upgrade recovery backup missing")
            assert_preserved(backups[0], state)
            assert_payload(backups[0], old_payload)
            require(shortcut.is_file(), "upgrade recovery shortcut missing")
            print(f"WIN-06 {tag} genuine upgrade recovery and backup PASS", flush=True)
        finally:
            win03.stop(upgraded)
            win03.stop(prior)


def main():
    candidate, evidence, installer, original, source_hash, candidate_hash, old = win03.upgrade_inputs()
    win03.verify_zip(candidate)
    with tempfile.TemporaryDirectory(prefix="council-win06-controls-") as folder:
        temp = Path(folder)
        expected_payload = payload_manifest(win03.extract(candidate, temp / "genuine"))
        clean_case(candidate, installer, evidence / "normal-foreign", EARLY, recovery=True, direct=True)
        for tag, old_zip in old.items():
            prior_case(old_zip, tag, candidate, expected_payload, installer, evidence / ("normal-" + tag))

        # A deterministic simulation of a listener appearing after the early check:
        # the actual launch/readiness/cleanup path is unchanged.
        early = ("    Assert-InstallPortAvailable\n", "    # WIN06 isolated late-arrival control\n")
        late = win03.mutation_script(temp, original, "late-arrival", [early])
        clean_case(candidate, late, evidence / "late-arrival", LATE)

        # Remove only the two independent ownership barriers in the late-arrival control.
        # Foreign service provides the precise UI/settings response expected by readiness.
        conflict = (
            "        if (@($listener | Where-Object { $_.OwningProcess -ne $Process.Id }).Count -gt 0) {\n"
            "            throw 'Port 8001 is already in use by another process. Installation cannot continue.'\n"
            "        }",
            "        # WIN06 mutant ignores foreign owner",
        )
        ownership = (
            "if ($listener -and @($listener | Where-Object { $_.OwningProcess -eq $Process.Id }).Count -eq 1) {",
            "if ($listener) {",
        )
        mutant = win03.mutation_script(temp, original, "wrong-owner", [early, conflict, ownership])
        win03.assert_mutation_rejected("WIN-06", "wrong-owner", "port-conflicted installer reported success",
                                       lambda: clean_case(candidate, mutant, evidence / "wrong-owner", LATE))
        win03.assert_originals_unchanged(installer, candidate, source_hash, candidate_hash)
        clean_case(candidate, installer, evidence / "restored-foreign", EARLY, recovery=True, direct=True)
        for tag, old_zip in old.items():
            prior_case(old_zip, tag, candidate, expected_payload, installer, evidence / ("restored-" + tag))
    print("WIN-06 real foreign and previous listeners, late collision, exact mutation and genuine recovery PASS", flush=True)


if __name__ == "__main__":
    main()
