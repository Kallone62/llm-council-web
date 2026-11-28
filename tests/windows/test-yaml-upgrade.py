"""WIN-04: use actual released EXEs and the candidate installer for YAML upgrades."""
import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile

import psutil
import yaml

from win03_oracle import (
    AcceptanceFailure, assert_payload, assert_preserved, digest, manifest,
    payload_manifest, require, user_state,
)

# Reuse WIN-03's established actual EXE/API and data fixture helpers.
spec = importlib.util.spec_from_file_location("win03_upgrade", Path(__file__).with_name("test-real-upgrade.py"))
win03 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(win03)

REJECTION = "Existing YAML cannot be safely loaded by the new engine. Previous installation unchanged."
MISSING = "Existing llm_council.yaml is missing. Previous installation unchanged."
INVALID_CASES = (
    "syntax", "empty", "nonmapping", "duplicate", "mixed", "invalid-schema",
    "legacy-free-tier", "free-route-conflict", "missing",
)


def change_yaml(path, case):
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    if case == "envelope":
        text = yaml.safe_dump({"council": document}, sort_keys=False)
    elif case == "syntax":
        text = "council: [\n"
    elif case == "empty":
        text = "# no settings\n"
    elif case == "nonmapping":
        text = "- one\n- two\n"
    elif case == "duplicate":
        text = path.read_text(encoding="utf-8") + "\ncouncil:\n  models: [paid/model]\n"
    elif case == "mixed":
        text = yaml.safe_dump({**document, "council": document}, sort_keys=False)
    elif case == "invalid-schema":
        document["council"]["synthesis_mode"] = "impossible"
        text = yaml.safe_dump(document, sort_keys=False)
    elif case == "legacy-free-tier":
        document["tiers"]["default"] = "free"
        text = yaml.safe_dump(document, sort_keys=False)
    elif case == "free-route-conflict":
        document["gateways"]["model_routing"] = {win03.FREE_MODELS[0]: "requesty"}
        text = yaml.safe_dump(document, sort_keys=False)
    elif case == "missing":
        path.unlink()
        return
    else:
        raise ValueError(case)
    path.write_text(text, encoding="utf-8")


def launch_prior(exe, env, engine):
    started = subprocess.Popen([str(exe)], cwd=exe.parent, env=env)
    proc = psutil.Process(started.pid)
    try:
        running, settings = win03.wait_ready(exe, engine)
        require(running.pid == proc.pid, "prior EXE PID mismatch")
        return proc, settings
    except BaseException:
        win03.stop(proc)
        raise


def exercise(old_zip, tag, candidate, candidate_payload, installer, evidence, case):
    evidence.mkdir(parents=True, exist_ok=True)
    old_sha, engine, _ = win03.RELEASES[tag]
    win03.verify_zip(old_zip, old_sha)
    win03.verify_zip(candidate)
    require(win03.listener() is None, "WIN-04 requires unused port")
    shortcut = win03.desktop_shortcut()
    require(not shortcut.exists(), "WIN-04 requires unused shortcut")
    with tempfile.TemporaryDirectory(prefix="council-win04-") as folder:
        temp = Path(folder)
        local = temp / "local"
        target = local / "Programs" / "LLMCouncilWeb"
        target.parent.mkdir(parents=True)
        win03.extract(old_zip, temp / "prior").rename(target)
        exe = target / "LLMCouncilWeb.exe"
        env = dict(os.environ)
        env.update(LOCALAPPDATA=str(local), LLM_COUNCIL_NO_BROWSER="1", LLM_COUNCIL_NO_TRAY="1")
        proc = new_proc = None
        try:
            proc, _ = launch_prior(exe, env, engine)
            require(win03.api("/api/settings/openrouter-key", "PUT", {"api_key": win03.KEY}) == {"configured": True},
                    "prior key fixture failed")
            kind = "native" if tag == "beta.5" and case == "envelope" else "free"
            desired = win03.fixture_settings(kind)
            win03.check_settings(win03.api("/api/settings", "PUT", desired), desired)
            history = win03.seed_history(target)
            win03.check_history(history)
            win03.stop(proc)
            win03.require_stopped()
            change_yaml(target / "llm_council.yaml", case)

            if case == "envelope":
                # Prove the actual prior release can load the legacy shape.
                proc, old_settings = launch_prior(exe, env, engine)
                win03.check_settings(old_settings, desired)
                win03.check_history(history)
                win03.stop(proc)
                win03.require_stopped()
            prior_manifest = manifest(target)
            prior_state = user_state(target)
            old_payload = payload_manifest(target)
            installer_log = evidence / "installer.log"
            with installer_log.open("w", encoding="utf-8") as log:
                result = subprocess.run(
                    ["pwsh", "-NoProfile", "-File", str(installer), "-PackageZip", str(candidate)],
                    env=env, stdout=log, stderr=subprocess.STDOUT, timeout=100,
                )
            output = installer_log.read_text(encoding="utf-8", errors="replace")
            if case != "envelope":
                require(result.returncode != 0, "invalid YAML upgrade reported success")
                expected = MISSING if case == "missing" else REJECTION
                require(expected in output, "invalid YAML upgrade lacked explicit rejection")
                require("Installed to " not in output, "invalid YAML printed installation success")
                require(manifest(target) == prior_manifest, "rejected YAML changed previous installation")
                require(not list(target.parent.glob("LLMCouncilWeb.backup-*")), "rejection moved prior installation")
                require(not shortcut.exists(), "rejection created shortcut")
                require(win03.listener() is None, "rejection started a server")
                print(f"WIN-04 {tag}/{case}: explicit rejection, full prior manifest unchanged PASS", flush=True)
                return

            require(result.returncode == 0, "legacy YAML upgrade failed")
            assert_preserved(target, prior_state)
            assert_payload(target, candidate_payload)
            new_proc, after = win03.wait_ready(exe, win03.ENGINE)
            win03.check_settings(after, desired)
            win03.check_history(history)
            assert_preserved(target, prior_state)
            backups = list(target.parent.glob("LLMCouncilWeb.backup-*"))
            require(len(backups) == 1, "legacy upgrade backup missing")
            assert_preserved(backups[0], prior_state)
            assert_payload(backups[0], old_payload)
            require(shortcut.is_file(), "legacy upgrade shortcut missing")
            print(f"WIN-04 {tag}/envelope: actual legacy {kind} settings, byte preservation and new runtime PASS", flush=True)
        finally:
            win03.stop(new_proc)
            win03.stop(proc)
            for candidate_proc in psutil.process_iter(["exe"]):
                try:
                    if candidate_proc.info["exe"] and Path(candidate_proc.info["exe"]).resolve() == exe.resolve():
                        win03.stop(candidate_proc)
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
    package = args.candidate.resolve()
    evidence = args.evidence.resolve()
    installer = win03.ROOT / "scripts/install.ps1"
    original = installer.read_text(encoding="utf-8")
    source_hash = digest(installer)
    package_hash = digest(package)
    old = {tag: args.prior_releases.resolve() / tag / package.name for tag in win03.RELEASES}

    def run(tag, case, script, label):
        exercise(old[tag], tag, package, expected_payload, script, evidence / label, case)

    with tempfile.TemporaryDirectory(prefix="council-win04-candidate-") as folder:
        temp = Path(folder)
        win03.verify_zip(package)
        expected_payload = payload_manifest(win03.extract(package, temp / "candidate"))
        for tag in old:
            run(tag, "envelope", installer, "normal-" + tag + "-envelope")
        for case in INVALID_CASES:
            run("beta.6", case, installer, "normal-" + case)

        mutations = [
            ("skip-preflight-syntax", "Assert-UpgradeConfig $payload",
             "Write-Host 'WIN04 mutant bypassed validation'", "beta.6", "syntax",
             "invalid YAML upgrade reported success"),
            ("skip-preflight-free-route", "Assert-UpgradeConfig $payload",
             "Write-Host 'WIN04 mutant bypassed validation'", "beta.6", "free-route-conflict",
             "invalid YAML upgrade reported success"),
            ("reset-legacy-native", "@('.env', 'llm_council.yaml')", "@('.env')",
             "beta.5", "envelope", "user YAML not preserved"),
        ]
        for name, anchor, replacement, tag, case, error in mutations:
            require(original.count(anchor) == 1, f"mutation anchor missing or ambiguous: {name}")
            mutant = temp / (name + ".ps1")
            mutated = original.replace(anchor, replacement)
            if name == "skip-preflight-syntax":
                # WIN-05 adds an independent readiness barrier: malformed YAML can
                # now fail the running Settings API even if preflight is bypassed.
                # Disable that barrier only in this compound negative control;
                # keep the original exact unsafe-success oracle and production tests.
                readiness = "Assert-CleanInstallReady $proc $freshInstall"
                require(mutated.count(readiness) == 1, "WIN-05 readiness mutation anchor missing")
                mutated = mutated.replace(readiness, "Write-Host 'WIN04 mutant bypassed readiness'")
            mutant.write_text(mutated, encoding="utf-8")
            try:
                run(tag, case, mutant, name)
            except AcceptanceFailure as failure:
                require(str(failure) == error, f"wrong mutation rejection: {name}: {failure}")
                print(f"WIN-04 negative control detected: {name}: {error}", flush=True)
            else:
                raise AcceptanceFailure(f"mutation escaped acceptance: {name}")
        require(digest(installer) == source_hash and digest(package) == package_hash,
                "production installer or candidate changed")
        for tag in old:
            run(tag, "envelope", installer, "restored-" + tag + "-envelope")
        for case in INVALID_CASES:
            run("beta.6", case, installer, "restored-" + case)
    print("WIN-04 legacy preservation, all invalid rejections, negative controls and restore PASS", flush=True)


if __name__ == "__main__":
    main()
