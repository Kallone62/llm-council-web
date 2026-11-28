"""Read-only, local provider ledger audit; do not give the EXE a management key."""
import argparse
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

from win07_oracle import require, verify_round
from win07_attempts import verify_attempts
from win07_provider import get_data, reconcile_activity, verify_catalog, verify_key, verify_key_identity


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
    verify_attempts(evidence["transport_attempts"], evidence["listener_pid"])
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        identity = verify_key_identity(get_data(client, "/keys/" + fingerprint, management_key), fingerprint)
        rows = get_data(client, "/activity", management_key, {"date": day, "api_key_hash": fingerprint})
    counts = reconcile_activity(rows, day, evidence["events"][-1]["metadata"]["usage"])
    fields = ("date", "model", "endpoint_id", "provider_name", "requests", "prompt_tokens", "completion_tokens")
    ledger = [{**{field: row[field] for field in fields}, "usage": str(row["usage"]),
               "byok_usage_inference": str(row["byok_usage_inference"])} for row in rows]
    return {"status": "PROVIDER_ACTIVITY_PASS", "utc_day": day, "package_sha256": expected_sha,
            "audited_utc": datetime.now(timezone.utc).isoformat(), "key_identity": identity,
            "counts": counts, "activity": ledger}


def write_receipt(path, receipt, raw_evidence, keys):
    encoded = json.dumps({**receipt, "round_evidence_sha256": hashlib.sha256(raw_evidence).hexdigest()},
                         ensure_ascii=True, indent=2)
    require(all(key and key not in encoded for key in keys) and "sk-or-v1-" not in encoded,
            "credential detected in activity evidence")
    with path.open("x", encoding="utf-8") as file:
        file.write(encoded)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("sha256", help="Expected SHA256 from accepted CI artifact")
    parser.add_argument("receipt", type=Path, help="New private activity receipt JSON")
    args = parser.parse_args()
    key = os.environ.get("WIN07_OPENROUTER_KEY", "").strip()
    management = os.environ.get("WIN07_ACTIVITY_KEY", "").strip()
    if not key or not management:
        print("WIN-07 ACTIVITY BLOCKED: separate local credentials required", flush=True)
        return 2
    try:
        require(not args.receipt.exists(), "activity receipt already exists")
        raw = args.evidence.read_bytes()
        receipt = audit(json.loads(raw), args.sha256.lower(), key, management)
        write_receipt(args.receipt, receipt, raw, (key, management))
    except Exception as exc:
        print(f"WIN-07 ACTIVITY FAIL/BLOCKED: {type(exc).__name__}", flush=True)
        return 1
    print("WIN-07 PROVIDER_ACTIVITY_PASS: " + json.dumps(receipt["counts"], sort_keys=True), flush=True)
    print("Independent review of full acceptance and all CI gates remains required", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
