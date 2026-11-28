"""Read-only, local provider ledger audit; do not give the EXE a management key."""
import argparse
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

from win07_oracle import require, verify_round
from win07_provider import get_data, verify_activity, verify_catalog, verify_key


def audit(evidence, expected_sha, inference_key, management_key):
    import httpx

    require(inference_key and management_key and inference_key != management_key, "separate credentials required")
    require(evidence.get("status") == "ROUND_PASS_ACTIVITY_PENDING" and evidence.get("package_sha256") == expected_sha,
            "wrong run evidence identity")
    fingerprint = hashlib.sha256(inference_key.encode()).hexdigest()
    require(evidence.get("key_sha256") == fingerprint, "inference key differs from live run")
    day = evidence["utc_day"]
    require(date.fromisoformat(day) < datetime.now(timezone.utc).date(), "activity UTC day not complete")
    verify_key(evidence["key_before"])
    verify_key(evidence["key_after"])
    verify_catalog([{"id": model, "pricing": prices} for model, prices in evidence["catalog_prices"].items()])
    question = evidence["rest"]["messages"][0]["content"]
    verify_round(evidence["events"], evidence["rest"], evidence["disk"], question)
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        rows = get_data(client, "/activity", management_key, {"date": day, "api_key_hash": fingerprint})
    return verify_activity(rows, day)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("sha256", help="Expected SHA256 from accepted CI artifact")
    args = parser.parse_args()
    key = os.environ.get("WIN07_OPENROUTER_KEY", "").strip()
    management = os.environ.get("WIN07_ACTIVITY_KEY", "").strip()
    if not key or not management:
        print("WIN-07 ACTIVITY BLOCKED: separate local credentials required", flush=True)
        return 2
    try:
        evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
        counts = audit(evidence, args.sha256.lower(), key, management)
    except Exception as exc:
        print(f"WIN-07 ACTIVITY FAIL/BLOCKED: {type(exc).__name__}", flush=True)
        return 1
    print("WIN-07 PROVIDER_ACTIVITY_PASS: " + json.dumps(counts, sort_keys=True), flush=True)
    print("Independent review of full acceptance and all CI gates remains required", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
