"""WIN-03: upgrade two actual published Windows releases using the candidate installer."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.request
import zipfile

import psutil

from win03_oracle import (
    AcceptanceFailure, assert_config_path, assert_payload, assert_preserved, digest,
    payload_manifest, require, user_state,
)

ROOT = Path(__file__).resolve().parents[2]
BASE = "http://127.0.0.1:8001"
APP_VERSION = "1.1.0-beta.5"  # Known release-label discrepancy; WIN-09 owns its repair.
ENGINE = "0.53.0+eng31.1.cache1"
FREE_MODELS = [
    "google/gemma-4-31b-it:free",
    "qwen/qwen3.8-27b:free",
    "nvidia/nemotron-3-super-120b-a12b:free",
]
RELEASES = {
    "beta.5": ("67cc9be84f1317adcfcaa59b0764c10a5fbf479123b6a1c8765f239f8b18d7c4",
               "0.53.0", "native"),
    "beta.6": ("10d1a205acc51397633f50f1c95da3222dfaadaac907c21f276ea9e3d6570946",
               ENGINE, "free"),
}
KEY = "win03-synthetic-key-never-used-for-inference"


def api(path, method="GET", body=None):
    request = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)


def verify_zip(path, pinned=None):
    sidecar = Path(str(path) + ".sha256")
    declared = re.match(r"^[a-fA-F0-9]{64}", sidecar.read_text(encoding="ascii"))
    actual = digest(path)
    require(declared is not None and declared.group().lower() == actual, "ZIP SHA256 mismatch")
    require(pinned is None or actual == pinned, "published release SHA256 mismatch")
    print(f"WIN-03 package SHA256: {actual}", flush=True)


def extract(path, folder):
    with zipfile.ZipFile(path) as archive:
        archive.extractall(folder)
    result = folder / "LLMCouncilWeb"
    require((result / "LLMCouncilWeb.exe").is_file(), "published EXE missing")
    return result


def listener():
    owners = {c.pid for c in psutil.net_connections(kind="tcp")
              if c.status == psutil.CONN_LISTEN and c.laddr.port == 8001}
    require(len(owners) <= 1, "unexpected multiple listener owners")
    return next(iter(owners), None)


def wait_ready(exe, version):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        pid = listener()
        if pid is not None:
            process = psutil.Process(pid)
            require(Path(process.exe()).resolve() == exe.resolve(), "wrong installed listener process")
            try:
                current = api("/api/settings")
                health = api("/")
                with urllib.request.urlopen(BASE + "/app/", timeout=5) as response:
                    html = response.read()
            except OSError:
                time.sleep(0.25)
                continue
            require(b'<div id="root"' in html, "installed React UI missing")
            require(health["version"] == APP_VERSION and
                    current["about"]["app_version"] == APP_VERSION,
                    "unexpected running app version")
            require(current["about"]["engine_version"] == version,
                    "unexpected running native engine version")
            assert_config_path(current["config_path"], exe.parent / "llm_council.yaml")
            print(f"WIN-03 runtime config identity: {current['config_path']!r} matches "
                  f"{str(exe.parent / 'llm_council.yaml')!r}", flush=True)
            require(current["environment_overrides"] == [], "unexpected environment overrides")
            require(process.is_running() and listener() == pid, "installed listener disappeared")
            require(KEY not in json.dumps(current), "API key leaked in settings response")
            return process, current
        time.sleep(0.25)
    raise AcceptanceFailure("installed EXE did not become ready")


def stop(proc):
    if proc is not None:
        try:
            if proc.is_running():
                proc.kill()
                proc.wait(timeout=15)
        except psutil.NoSuchProcess:
            pass


def require_stopped():
    deadline = time.monotonic() + 10
    while listener() is not None and time.monotonic() < deadline:
        time.sleep(0.25)
    require(listener() is None, "prior listener did not stop")


def fixture_settings(kind):
    native = kind == "native"
    return {
        "profile": "balanced" if native else "free",
        "use_profile_models": not native,
        "models": FREE_MODELS[:2] if native else FREE_MODELS,
        "chairman": FREE_MODELS[0],
        "synthesis_mode": "debate" if native else "consensus",
        "exclude_self_votes": not native,
        "style_normalization": "off",
        "max_reviewers": 2,
        "rubric_enabled": False,
        "safety_enabled": False,
        "bias_audit_enabled": False,
        "cache_enabled": native,
        "cache_ttl_seconds": 321 if native else 0,
        "timeout_multiplier": 1.7,
    }


def check_settings(actual, expected):
    require(all(actual.get(key) == value for key, value in expected.items()),
            "effective user settings changed")
    require(actual["api_key_configured"] is True, "preserved API key not loaded")
    require(KEY not in json.dumps(actual), "API key leaked in settings response")


def seed_history(target):
    expected = []
    for i in range(2):
        entry = api("/api/conversations", "POST", {})
        entry["title"] = f"WIN03 prior history {i} \u00e7"
        entry["messages"] = [
            {"role": "user", "content": f"Prior question {i} \u00f6"},
            {"role": "assistant",
             "stage1": [{"model": FREE_MODELS[0], "response": f"Prior candidate {i}"}],
             "stage2": [], "stage3": {"model": FREE_MODELS[0], "response": f"Prior final {i}"},
             "metadata": {"status": "success"}},
        ]
        path = target / "data" / "conversations" / (entry["id"] + ".json")
        require(path.is_file(), "old API did not persist conversation")
        path.write_text(json.dumps(entry, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        expected.append(entry)
    # Non-conversation data must also survive the existing complete-data copy contract.
    extra = target / "data" / "fixture" / "nested.txt"
    extra.parent.mkdir(parents=True)
    extra.write_bytes(b"WIN03 opaque prior data\n")
    return expected


def check_history(expected):
    listing = api("/api/conversations")
    require({x["id"] for x in listing} == {x["id"] for x in expected},
            "conversation list changed")
    for entry in expected:
        summary = next(x for x in listing if x["id"] == entry["id"])
        require(summary["title"] == entry["title"] and summary["message_count"] == 2,
                "conversation metadata changed")
        require(api("/api/conversations/" + entry["id"]) == entry, "conversation content changed")


def desktop_shortcut():
    desktop = subprocess.check_output(
        ["pwsh", "-NoProfile", "-Command", "[Environment]::GetFolderPath('Desktop')"],
        text=True,
    ).strip()
    require(bool(desktop) and Path(desktop).is_dir(), "real desktop directory required")
    return Path(desktop) / "LLM Council Web.lnk"


@contextmanager
def isolated_prior_install(old_zip, tag, candidate, evidence, label):
    """Real pinned old package, isolated profile and cleanup shared by upgrade tests."""
    evidence.mkdir(parents=True, exist_ok=True)
    old_sha, engine, kind = RELEASES[tag]
    verify_zip(old_zip, old_sha)
    verify_zip(candidate)
    require(listener() is None, f"{label} requires unused port 8001")
    shortcut = desktop_shortcut()
    require(not shortcut.exists(), f"{label} requires unused desktop shortcut")
    with tempfile.TemporaryDirectory(prefix=f"council-{label.lower()}-") as folder:
        temp = Path(folder)
        local = temp / "local"
        target = local / "Programs" / "LLMCouncilWeb"
        target.parent.mkdir(parents=True)
        extract(old_zip, temp / "prior").rename(target)
        exe = target / "LLMCouncilWeb.exe"
        env = dict(os.environ)
        env.update(LOCALAPPDATA=str(local), LLM_COUNCIL_NO_BROWSER="1", LLM_COUNCIL_NO_TRAY="1")
        try:
            yield local, target, exe, env, shortcut, engine, kind
        finally:
            for proc in psutil.process_iter(["exe"]):
                try:
                    if proc.info["exe"] and Path(proc.info["exe"]).resolve() == exe.resolve():
                        stop(proc)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if shortcut.exists():
                shortcut.unlink()
            logs = local / "LLMCouncilWeb" / "logs"
            if logs.exists():
                for logfile in logs.glob("*.log"):
                    (evidence / logfile.name).write_bytes(logfile.read_bytes())
            require_stopped()


def launch_prior(exe, env, engine):
    started = subprocess.Popen([str(exe)], cwd=exe.parent, env=env)
    proc = psutil.Process(started.pid)
    try:
        running, settings = wait_ready(exe, engine)
        require(running.pid == proc.pid, "prior EXE PID mismatch")
        return proc, settings
    except BaseException:
        stop(proc)
        raise


def seed_prior(target, kind):
    require(api("/api/settings/openrouter-key", "PUT", {"api_key": KEY}) == {"configured": True},
            "prior key fixture failed")
    desired = fixture_settings(kind)
    check_settings(api("/api/settings", "PUT", desired), desired)
    check_settings(api("/api/settings"), desired)
    history = seed_history(target)
    check_history(history)
    return desired, history


def run_installer(installer, package, env, evidence, timeout):
    installer_log = evidence / "installer.log"
    with installer_log.open("w", encoding="utf-8") as log:
        result = subprocess.run(
            ["pwsh", "-NoProfile", "-File", str(installer), "-PackageZip", str(package)],
            env=env, stdout=log, stderr=subprocess.STDOUT, timeout=timeout,
        )
    return result, installer_log.read_text(encoding="utf-8", errors="replace")


def exercise(old_zip, tag, candidate, candidate_manifest, installer, evidence):
    with isolated_prior_install(old_zip, tag, candidate, evidence, "WIN-03") as context:
        local, target, exe, env, shortcut, old_engine, kind = context
        old_payload = payload_manifest(target)
        old_proc = new_proc = None
        try:
            require(not (target / ".env").exists(), "published package includes unexpected key file")
            old_proc, before = launch_prior(exe, env, old_engine)
            require(before["api_key_configured"] is False, "prior package not clean")
            desired, expected_history = seed_prior(target, kind)
            stop(old_proc)
            require_stopped()
            prior_state = user_state(target)
            require(".env" in prior_state and "llm_council.yaml" in prior_state and
                    len(prior_state["data"]) == 3, "old fixture incomplete")
            require(KEY in (target / ".env").read_text(encoding="utf-8"), "old key missing on disk")
            print(f"WIN-03 {tag} actual old engine {old_engine}; {kind} fixture and old REST PASS", flush=True)
            result, _ = run_installer(installer, candidate, env, evidence, 90)
            require(result.returncode == 0, "candidate installer failed")
            # Preservation is checked independently before trusting new runtime readiness.
            assert_preserved(target, prior_state)
            assert_payload(target, candidate_manifest)
            new_proc, after = wait_ready(exe, ENGINE)
            require(new_proc.pid != old_proc.pid, "prior process still serving")
            check_settings(after, desired)
            check_history(expected_history)
            assert_preserved(target, prior_state)
            backups = list(target.parent.glob("LLMCouncilWeb.backup-*"))
            require(len(backups) == 1, "prior installation backup missing")
            assert_preserved(backups[0], prior_state)
            assert_payload(backups[0], old_payload)
            require(shortcut.is_file(), "updated desktop shortcut missing")
            print(f"WIN-03 {tag} -> candidate: key/YAML/history bytes, effective settings, REST, "
                  f"candidate payload and engine {ENGINE}, backup PASS", flush=True)
        finally:
            stop(new_proc)
            stop(old_proc)



def upgrade_inputs():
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
    installer = ROOT / "scripts/install.ps1"
    original = installer.read_text(encoding="utf-8")
    source_hash = digest(installer)
    candidate_hash = digest(candidate)
    old_zips = {tag: args.prior_releases.resolve() / tag / candidate.name for tag in RELEASES}
    return candidate, evidence, installer, original, source_hash, candidate_hash, old_zips


def mutation_script(folder, original, name, replacements):
    mutated = original
    for anchor, replacement in replacements:
        require(mutated.count(anchor) == 1, f"mutation anchor missing or ambiguous: {name}")
        mutated = mutated.replace(anchor, replacement)
    script = folder / (name + ".ps1")
    script.write_text(mutated, encoding="utf-8")
    return script


def assert_mutation_rejected(label, name, expected, run):
    try:
        run()
    except AcceptanceFailure as failure:
        require(str(failure) == expected, f"wrong mutation rejection: {name}: {failure}")
        print(f"{label} negative control detected: {name}: {expected}", flush=True)
    else:
        raise AcceptanceFailure(f"mutation escaped acceptance: {name}")


def assert_originals_unchanged(installer, package, source_hash, package_hash):
    require(digest(installer) == source_hash and digest(package) == package_hash,
            "production installer or genuine candidate modified")


def main():
    candidate, evidence, installer, original, source_hash, candidate_hash, old_zips = upgrade_inputs()
    mutations = [
        ("missing-key", "@('.env', 'llm_council.yaml')", "@('llm_council.yaml')",
         "API key file not preserved"),
        ("missing-yaml", "@('.env', 'llm_council.yaml')", "@('.env')",
         "user YAML not preserved"),
        ("missing-data", "Copy-Item -Path $oldData -Destination (Join-Path $payload 'data') -Recurse -Force",
         "Write-Host 'WIN03 mutant omitted old data'", "conversation data not preserved"),
        ("old-payload", "Move-Item -Path $payload -Destination $target",
         "Copy-Item -Path $backup -Destination $target -Recurse",
         "candidate application payload mismatch"),
    ]
    with tempfile.TemporaryDirectory(prefix="council-win03-candidate-") as directory:
        temp = Path(directory)
        verify_zip(candidate)
        expected_payload = payload_manifest(extract(candidate, temp / "candidate"))
        for tag, old_zip in old_zips.items():
            exercise(old_zip, tag, candidate, expected_payload, installer, evidence / ("normal-" + tag))
        for name, anchor, replacement, expected in mutations:
            mutant = mutation_script(temp, original, name, [(anchor, replacement)])
            assert_mutation_rejected("WIN-03", name, expected, lambda: exercise(
                old_zips["beta.5"], "beta.5", candidate, expected_payload, mutant, evidence / name))
        assert_originals_unchanged(installer, candidate, source_hash, candidate_hash)
        for tag, old_zip in old_zips.items():
            exercise(old_zip, tag, candidate, expected_payload, installer, evidence / ("restored-" + tag))
    print("WIN-03 both real releases, all four mutations and genuine restore PASS", flush=True)


if __name__ == "__main__":
    main()
