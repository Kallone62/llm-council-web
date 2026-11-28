"""WIN-05 real failed-upgrade acceptance against a published previous Windows EXE."""
import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import zipfile

import psutil

from win03_oracle import AcceptanceFailure, digest, manifest, require, payload_manifest
from win05_oracle import INDEX, assert_restored, fault_package

spec = importlib.util.spec_from_file_location("win03_upgrade", Path(__file__).with_name("test-real-upgrade.py"))
win03 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(win03)

READINESS_ERRORS = {
    "wrong-ui": "Installed EXE did not serve the React UI.",
    "missing-ui": "Installed EXE did not become ready on its own loopback listener.",
}


def create_prior_shortcut(exe, shortcut, env):
    command = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:WIN05_SHORTCUT); "
        "$s.TargetPath = $env:WIN05_EXE; "
        "$s.WorkingDirectory = Split-Path $env:WIN05_EXE -Parent; "
        "$s.IconLocation = $env:WIN05_EXE; $s.Description = 'Prior release shortcut'; $s.Save()"
    )
    subprocess.run(["pwsh", "-NoProfile", "-Command", command], check=True,
                   env={**env, "WIN05_SHORTCUT": str(shortcut), "WIN05_EXE": str(exe)}, timeout=15)
    require(shortcut.is_file(), "prior shortcut fixture missing")


def launch(exe, env, engine):
    started = subprocess.Popen([str(exe)], cwd=exe.parent, env=env)
    proc = psutil.Process(started.pid)
    try:
        running, settings = win03.wait_ready(exe, engine)
        require(proc.pid == running.pid, "previous EXE PID mismatch")
        return proc, settings
    except BaseException:
        win03.stop(proc)
        raise


def exercise(old_zip, tag, package, installer, evidence, case):
    evidence.mkdir(parents=True, exist_ok=True)
    old_sha, engine, kind = win03.RELEASES[tag]
    win03.verify_zip(old_zip, old_sha)
    win03.verify_zip(package)
    require(win03.listener() is None, "WIN-05 requires unused port")
    shortcut = win03.desktop_shortcut()
    require(not shortcut.exists(), "WIN-05 requires unused shortcut")
    with tempfile.TemporaryDirectory(prefix="council-win05-") as folder:
        temp = Path(folder)
        local = temp / "local"
        target = local / "Programs" / "LLMCouncilWeb"
        target.parent.mkdir(parents=True)
        win03.extract(old_zip, temp / "prior").rename(target)
        exe = target / "LLMCouncilWeb.exe"
        env = dict(os.environ)
        env.update(LOCALAPPDATA=str(local), LLM_COUNCIL_NO_BROWSER="1", LLM_COUNCIL_NO_TRAY="1")
        proc = reopened = None
        try:
            proc, _ = launch(exe, env, engine)
            require(win03.api("/api/settings/openrouter-key", "PUT", {"api_key": win03.KEY}) == {"configured": True},
                    "prior key fixture failed")
            desired = win03.fixture_settings(kind)
            win03.check_settings(win03.api("/api/settings", "PUT", desired), desired)
            history = win03.seed_history(target)
            win03.check_history(history)
            win03.stop(proc)
            win03.require_stopped()
            create_prior_shortcut(exe, shortcut, env)
            prior = manifest(target)
            shortcut_hash = digest(shortcut)
            require(prior["LLMCouncilWeb.exe"] == digest(exe), "prior EXE fixture mismatch")

            installer_log = evidence / "installer.log"
            with installer_log.open("w", encoding="utf-8") as log:
                result = subprocess.run(
                    ["pwsh", "-NoProfile", "-File", str(installer), "-PackageZip", str(package)],
                    env=env, stdout=log, stderr=subprocess.STDOUT, timeout=115,
                )
            output = installer_log.read_text(encoding="utf-8", errors="replace")
            require("Upgrade YAML preflight passed" in output, "failure occurred before valid YAML preflight")
            require(result.returncode != 0, "failed upgrade reported success")
            require("Installed to " not in output, "failed upgrade printed success")
            if case == "missing-ui":
                # A packaged GUI can exit or remain blocked on its startup error dialog.
                require(READINESS_ERRORS[case] in output or
                        "Installed EXE exited before readiness." in output,
                        "missing UI lacked explicit readiness error")
            else:
                require(READINESS_ERRORS[case] in output, "wrong UI lacked explicit readiness error")
            require("Previous installation restored." in output, "rollback completion not reported")
            assert_restored(target, prior, shortcut, shortcut_hash)
            require(win03.listener() is None, "failed candidate still owns listener")
            for p in psutil.process_iter(["exe"]):
                try:
                    require(not p.info["exe"] or Path(p.info["exe"]).resolve() != exe.resolve(),
                            "failed candidate process survived rollback")
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            logs = local / "LLMCouncilWeb" / "logs"
            startup = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in logs.glob("*.log"))
            require("Upgrade YAML validation passed" in startup, "actual staged validator did not pass")
            if case == "missing-ui":
                require("The React frontend files are missing." in startup, "actual candidate startup error missing")
            else:
                require("Serving LLM Council Web at " in startup, "actual candidate server launch missing")
            reopened, settings = launch(exe, env, engine)
            win03.check_settings(settings, desired)
            win03.check_history(history)
            assert_restored(target, prior, shortcut, shortcut_hash)
            print(f"WIN-05 {tag}/{case}: preflight PASS, readiness RED, full rollback and old EXE/API PASS", flush=True)
        finally:
            win03.stop(reopened)
            win03.stop(proc)
            for p in psutil.process_iter(["exe"]):
                try:
                    if p.info["exe"] and Path(p.info["exe"]).resolve() == exe.resolve():
                        win03.stop(p)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if shortcut.exists():
                shortcut.unlink()
            logs = local / "LLMCouncilWeb" / "logs"
            if logs.exists():
                for logfile in logs.glob("*.log"):
                    (evidence / logfile.name).write_bytes(logfile.read_bytes())
            win03.require_stopped()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("candidate", type=Path)
    parser.add_argument("prior_releases", type=Path)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    require(os.name == "nt", "Windows runner required")
    require(not any(os.environ.get(k) for k in (
        "OPENROUTER_API_KEY", "LLM_COUNCIL_CONFIG", "LLM_COUNCIL_UI_DATA_DIR"
    )), "unconfigured runner required")
    candidate = args.candidate.resolve()
    evidence = args.evidence.resolve()
    installer = win03.ROOT / "scripts/install.ps1"
    original = installer.read_text(encoding="utf-8")
    source_hash, candidate_hash = digest(installer), digest(candidate)
    prior = {tag: args.prior_releases.resolve() / tag / candidate.name for tag in win03.RELEASES}
    win03.verify_zip(candidate)
    with tempfile.TemporaryDirectory(prefix="council-win05-faults-") as folder:
        temp = Path(folder)
        packages = {}
        for case in READINESS_ERRORS:
            package = temp / (case + ".zip")
            fault_package(candidate, package, case)
            packages[case] = package
            with zipfile.ZipFile(candidate) as genuine, zipfile.ZipFile(package) as damaged:
                expected = {p: genuine.read(p) for p in genuine.namelist() if p != INDEX and not p.endswith("/")}
                actual = {p: damaged.read(p) for p in damaged.namelist() if p != INDEX and not p.endswith("/")}
                require(actual == expected, "fault altered non-UI payload")
                if case == "wrong-ui":
                    require(b'<div id="root"' not in damaged.read(INDEX), "fault UI still ready")
                else:
                    require(INDEX not in damaged.namelist(), "fault UI still present")

        cases = [("beta.5", "wrong-ui"), ("beta.6", "missing-ui")]
        for tag, case in cases:
            exercise(prior[tag], tag, packages[case], installer, evidence / ("normal-" + case), case)

        mutations = [
            ("skip-upgrade-readiness", "Assert-CleanInstallReady $proc $freshInstall",
             "if ($freshInstall) { Assert-CleanInstallReady $proc $freshInstall }",
             "failed upgrade reported success"),
            ("skip-restore", "Move-Item -Path $backup -Destination $target",
             "Write-Host 'WIN05 mutant left backup stranded'",
             "previous installation missing after rollback"),
        ]
        for name, anchor, replacement, error in mutations:
            require(original.count(anchor) == 1, f"mutation anchor missing or ambiguous: {name}")
            mutant = temp / (name + ".ps1")
            mutant.write_text(original.replace(anchor, replacement), encoding="utf-8")
            try:
                exercise(prior["beta.5"], "beta.5", packages["wrong-ui"], mutant, evidence / name, "wrong-ui")
            except AcceptanceFailure as failure:
                require(str(failure) == error, f"wrong mutation rejection: {name}: {failure}")
                print(f"WIN-05 negative control detected: {name}: {error}", flush=True)
            else:
                raise AcceptanceFailure(f"mutation escaped acceptance: {name}")
        require(digest(installer) == source_hash and digest(candidate) == candidate_hash,
                "production installer or genuine package changed")
        for tag, case in cases:
            exercise(prior[tag], tag, packages[case], installer, evidence / ("restored-" + case), case)

        # The restored production installer still performs genuine successful upgrades.
        expected_payload = payload_manifest(win03.extract(candidate, temp / "genuine"))
        for tag, old_zip in prior.items():
            win03.exercise(old_zip, tag, candidate, expected_payload, installer, evidence / ("genuine-" + tag))
    print("WIN-05 real readiness failures, rollback, exact mutations and genuine restore PASS", flush=True)


if __name__ == "__main__":
    main()
