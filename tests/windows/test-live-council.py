"""Explicit local WIN-07 Windows execution; never run as a normal PR test.

Use a disposable Windows user/runner and a dedicated, unused zero-budget key.
No provider inference is issued by this harness; the real installed EXE does it.
Provider activity auditing is a separate read-only gate after the UTC day ends.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile

from win07_oracle import MODELS, require, verify_round
from win07_provider import get_data, verify_catalog, verify_key
from win07_display import assert_rendered_text, deanonymize
from win07_attempts import verify_attempts

QUESTION = "Give a brief explanation of why the sky appears blue. Use plain text."
HEADINGS = ("Stage 1: Individual Responses", "Stage 2: Peer Rankings", "Stage 3: Final Council Answer")
PLACEHOLDER = "Ask a question or continue this conversation... (Shift+Enter for new line)"


def key_from_environment():
    return os.environ.get("WIN07_OPENROUTER_KEY", "").strip()


def isolated_env(local):
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("WIN07_", "OPENROUTER_", "LLM_COUNCIL_"))
           and not k.upper().endswith(("_API_KEY", "_TOKEN", "_SECRET"))
           and k.upper() not in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}}
    env.update(LOCALAPPDATA=str(local), LLM_COUNCIL_NO_BROWSER="1", LLM_COUNCIL_NO_TRAY="1")
    return env


def key_snapshot(data):
    fields = ("limit", "limit_remaining", "usage", "byok_usage")
    flags = ("is_management_key", "is_provisioning_key", "include_byok_in_limit")
    return {**{field: str(data[field]) for field in fields}, **{field: data[field] for field in flags}}


def save_evidence(path, evidence, key):
    encoded = json.dumps(evidence, ensure_ascii=True, indent=2)
    require(key not in encoded and "sk-or-v1-" not in encoded, "credential detected in evidence")
    path.write_text(encoded, encoding="utf-8")


def load_helpers():
    spec = importlib.util.spec_from_file_location("win03_upgrade", Path(__file__).with_name("test-real-upgrade.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def response_matches(response, method, path, base):
    return response.request.method == method and response.url == base + path


def browser_round(page, win03, data, key, expect):
    base = win03.BASE
    forbidden = []

    def route(request_route):
        if request_route.request.url.startswith(base + "/"):
            request_route.continue_()
        else:
            forbidden.append(True)
            request_route.abort()

    page.route("**/*", route)
    with page.expect_response(lambda r: response_matches(r, "GET", "/api/settings", base)) as loaded:
        result = page.goto(base + "/app/", wait_until="domcontentloaded")
    require(result.status == 200 and loaded.value.json()["api_key_configured"] is True, "browser settings not ready")
    with page.expect_response(lambda r: response_matches(r, "POST", "/api/conversations", base)) as created:
        page.get_by_role("button", name="+ New Conversation", exact=True).click()
    require(created.value.status == 200, "conversation creation failed")
    cid = created.value.json()["id"]
    path = "/api/conversations/" + cid
    entry = page.get_by_placeholder(PLACEHOLDER)
    expect(entry).to_be_editable()
    entry.fill(QUESTION)
    with page.expect_response(lambda r: response_matches(r, "POST", path + "/message/stream", base), timeout=30000) as streamed:
        page.get_by_role("button", name="Send", exact=True).click()
    response = streamed.value
    require(response.status == 200 and response.headers.get("content-type", "").startswith("text/event-stream"),
            "live stream rejected")
    require(response.request.post_data_json == {"content": QUESTION, "verdict_type": "synthesis", "include_dissent": False},
            "unexpected browser message request")
    expect(entry).to_be_editable(timeout=420000)
    events = [json.loads(line[6:]) for line in response.body().decode("utf-8").splitlines() if line.startswith("data: ")]
    rest = win03.api(path)
    disk = json.loads((data / (cid + ".json")).read_text(encoding="utf-8"))
    verify_round(events, rest, disk, QUESTION)
    for heading in HEADINGS:
        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
    answer = rest["messages"][-1]
    stage1, stage2 = page.locator(".stage1"), page.locator(".stage2")
    for stage, identity, content, rows in ((stage1, ".model-name", ".response-text", answer["stage1"]),
                                            (stage2, ".ranking-model", ".ranking-content", answer["stage2"])):
        expect(stage.locator(".tabs button")).to_have_count(3)
        for row in rows:
            stage.get_by_role("button", name=row["model"].split("/", 1)[1], exact=True).click()
            expect(stage.locator(identity)).to_have_text(row["model"])
            expect(stage.locator(content)).to_be_visible()
            if identity == ".model-name":
                assert_rendered_text(row["response"], stage.locator(content).text_content())
            else:
                labels = answer["metadata"]["label_to_model"]
                assert_rendered_text(deanonymize(row["ranking"], labels), stage.locator(content).text_content())
                expected = [labels[label]["model"].split("/", 1)[1] for label in row["parsed_ranking"]["ranking"]]
                expect(stage.locator(".parsed-ranking li")).to_have_text(expected)
    expect(page.locator(".aggregate-item .rank-model")).to_have_text(
        [row["model"].split("/", 1)[1] for row in answer["metadata"]["aggregate_rankings"]])
    expect(page.locator(".stage3 .chairman-label")).to_have_text("Chairman: " + MODELS[0].split("/", 1)[1])
    expect(page.locator(".stage3 .final-text")).to_be_visible()
    assert_rendered_text(answer["stage3"]["response"], page.locator(".stage3 .final-text").text_content())
    expect(page.locator(".loading-indicator, .stage-loading, .council-error, .stage3-error")).to_have_count(0)
    require(not forbidden and key not in page.content(), "external browser traffic or key exposure")
    require(win03.api(path) == rest and json.loads((data / (cid + ".json")).read_text(encoding="utf-8")) == rest,
            "tab selection changed saved round")
    return {"events": events, "rest": rest, "disk": disk, "ui_headings": list(HEADINGS)}


def installed_round(candidate, expected_sha, key, output):
    import httpx
    import psutil
    from playwright.sync_api import expect, sync_playwright

    win03 = load_helpers()
    win03.verify_zip(candidate, expected_sha)
    require(win03.listener() is None, "port 8001 occupied")
    shortcut = win03.desktop_shortcut()
    require(not shortcut.exists(), "disposable Windows profile with unused shortcut required")
    started = datetime.now(timezone.utc)
    start_date = started.date().isoformat()
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        before = get_data(client, "/key", key)
        verify_key(before)
        catalog = get_data(client, "/models", key)
        verify_catalog(catalog)
        with tempfile.TemporaryDirectory(prefix="council-win07-") as folder:
            work = Path(folder)
            local = work / "local"
            target = local / "Programs" / "LLMCouncilWeb"
            exe = target / "LLMCouncilWeb.exe"
            env = isolated_env(local)
            journal = work / "transport.jsonl"
            install_env = {**env, "LLM_COUNCIL_WIN07_AUDIT": str(journal),
                           "LLM_COUNCIL_WIN07_KEY_SHA256": hashlib.sha256(key.encode()).hexdigest()}
            try:
                installer = win03.ROOT / "scripts" / "install.ps1"
                result, _ = win03.run_installer(installer, candidate, install_env, work, 100)
                require(result.returncode == 0, "actual installer failed")
                process, settings = win03.wait_ready(exe, win03.ENGINE)
                require(settings["profile"] == "free" and settings["models"] == list(MODELS)
                        and settings["api_key_configured"] is False, "candidate Free defaults incorrect")
                require(win03.api("/api/settings/openrouter-key", "PUT", {"api_key": key}) == {"configured": True},
                        "credential setup failed")
                current = win03.api("/api/settings")
                require(current["profile"] == "free" and current["models"] == list(MODELS)
                        and current["api_key_configured"] is True and key not in json.dumps(current), "effective settings unsafe")
                require(win03.api("/api/conversations") == [], "candidate not clean")
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True, env=env)
                    try:
                        evidence = browser_round(browser.new_page(), win03, target / "data" / "conversations", key, expect)
                    finally:
                        browser.close()
                require(win03.listener() == process.pid and process.is_running(), "candidate listener changed")
                require(journal.is_file(), "candidate transport audit missing")
                attempts = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
                verify_attempts(attempts, process.pid)
                evidence.update(listener_pid=process.pid, transport_attempts=attempts)
                after = get_data(client, "/key", key)
                verify_key(after)
                finished = datetime.now(timezone.utc)
                require(finished.date().isoformat() == start_date, "round crossed UTC day boundary")
                evidence.update(status="ROUND_PASS_ACTIVITY_PENDING", utc_day=start_date, package_sha256=expected_sha,
                                app_version=win03.APP_VERSION, engine_version=win03.ENGINE,
                                key_sha256=hashlib.sha256(key.encode()).hexdigest(),
                                started_utc=started.isoformat(), finished_utc=finished.isoformat(),
                                key_before=key_snapshot(before), key_after=key_snapshot(after),
                                catalog_prices={row["id"]: {k: str(v) for k, v in row["pricing"].items()}
                                                for row in catalog if row["id"] in MODELS})
                save_evidence(output, evidence, key)
            finally:
                # Kill only the isolated installed candidate, never a foreign listener.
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
    parser.add_argument("sha256", help="Expected SHA256 from the accepted CI artifact")
    parser.add_argument("evidence", type=Path, help="Private output JSON, not an existing file")
    parser.add_argument("--execute-live", action="store_true", required=True)
    args = parser.parse_args()
    key = key_from_environment()
    if os.name != "nt" or not key:
        print("WIN-07 BLOCKED: Windows and dedicated inference key required", flush=True)
        return 2
    if args.evidence.exists():
        print("WIN-07 BLOCKED: evidence file already exists", flush=True)
        return 2
    try:
        installed_round(args.candidate.resolve(), args.sha256.lower(), key, args.evidence.resolve())
    except Exception as exc:
        # Never expose arbitrary HTTP/Playwright exceptions, credentials or raw logs.
        print(f"WIN-07 FAIL/BLOCKED: {type(exc).__name__}", flush=True)
        return 1
    print("WIN-07 ROUND_PASS_ACTIVITY_PENDING: provider activity and full acceptance still open", flush=True)
    return 2


if __name__ == "__main__":
    sys.exit(main())
