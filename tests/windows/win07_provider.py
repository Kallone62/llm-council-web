"""Read-only OpenRouter gates for a dedicated zero-budget WIN-07 key."""
from collections import Counter
from decimal import Decimal
from datetime import date, datetime, timezone
import re

from win07_oracle import MODELS, require, text_present

ROOT = "https://openrouter.ai/api/v1"
PRICE_FIELDS = {"prompt", "completion", "request"}
PRICE_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def exact_zero(value):
    # Parse real HTTP JSON with Decimal; do not accept float underflow or bool.
    if type(value) is str:
        if not PRICE_NUMBER.fullmatch(value):
            return False
        try:
            value = Decimal(value)
        except ArithmeticError:
            return False
    return type(value) in (int, Decimal) and Decimal(value).is_finite() and Decimal(value).is_zero()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate provider JSON key")
        result[key] = value
    return result


def get_data(client, path, key, params=None):
    # Only documented read-only endpoints, never follow redirects.
    require(path in ("/key", "/models", "/activity") or re.fullmatch(r"/keys/[0-9a-f]{64}", path),
            "unexpected provider endpoint")
    response = client.get(ROOT + path, headers={"Authorization": "Bearer " + key}, params=params,
                          follow_redirects=False)
    require(response.status_code == 200, "provider read-only request failed")
    return response.json(parse_float=Decimal, object_pairs_hook=unique_object)["data"]


def verify_key(data):
    require(data.get("is_management_key") is False and data.get("is_provisioning_key") is False,
            "dedicated inference key required")
    require(data.get("include_byok_in_limit") is True, "zero cap must include BYOK")
    require(all(exact_zero(data.get(field)) for field in ("limit", "limit_remaining", "usage", "byok_usage")),
            "dedicated zero-budget and unused key required")


def verify_catalog(rows):
    seen = set()
    for row in rows:
        model = row.get("id")
        if model not in MODELS:
            continue
        prices = row.get("pricing")
        require(model not in seen and isinstance(prices, dict) and PRICE_FIELDS.issubset(prices)
                and all(exact_zero(value) for value in prices.values()), "unverified Free catalog pricing")
        seen.add(model)
    require(seen == set(MODELS), "configured Free model absent from catalog")


def verify_activity(rows, run_date):
    # Provider /activity is a completed-UTC-day, per-key, endpoint-grouped ledger.
    require(date.fromisoformat(run_date) < datetime.now(timezone.utc).date(), "activity UTC day not complete")
    counts = Counter()
    for row in rows:
        require(row.get("date") == run_date and row.get("model") in MODELS
                and text_present(row.get("endpoint_id")) and text_present(row.get("provider_name")),
                "unexpected provider activity route")
        require(all(exact_zero(row.get(field)) for field in ("usage", "byok_usage_inference")),
                "nonzero or unknown provider activity charge")
        requests = row.get("requests")
        require(type(requests) is int and requests > 0, "invalid provider request count")
        tokens = [row.get(field) for field in ("prompt_tokens", "completion_tokens")]
        require(all(type(n) is int and n >= 0 for n in tokens) and sum(tokens) > 0,
                "missing provider token evidence")
        counts[row["model"]] += requests
    require(counts == Counter({model: 3 if model == MODELS[0] else 2 for model in MODELS}),
            "provider activity request mismatch")
    return dict(counts)


def verify_key_identity(data, fingerprint):
    require(data.get("hash") == fingerprint, "provider key identity mismatch")
    require(data.get("include_byok_in_limit") is True
            and all(exact_zero(data.get(field)) for field in ("limit", "limit_remaining", "usage", "byok_usage")),
            "provider key budget or usage mismatch")
    return {"hash": fingerprint, "include_byok_in_limit": True,
            **{field: str(data[field]) for field in ("limit", "limit_remaining", "usage", "byok_usage")}}


def reconcile_activity(rows, run_date, usage):
    counts = verify_activity(rows, run_date)
    fields = ("prompt_tokens", "completion_tokens")
    require(set(usage["by_model"]) == set(counts), "application usage model mismatch")
    for model in counts:
        bucket = usage["by_model"][model]
        require(type(bucket.get("requests")) is int and bucket["requests"] == counts[model],
                "application request count mismatch")
        for field in fields:
            actual = sum(row[field] for row in rows if row["model"] == model)
            require(type(bucket.get(field)) is int and bucket[field] == actual,
                    "provider/application model token mismatch")
    for field in fields:
        total = usage["total"].get(field)
        require(type(total) is int and total == sum(row[field] for row in rows),
                "provider/application total token mismatch")
    return counts
