"""Offline negative controls for provider evidence; no live calls."""
import copy
import json
from decimal import Decimal

import httpx
import pytest
from win07_oracle import MODELS
from win07_provider import get_data, verify_activity, verify_catalog, verify_key

DAY = "2026-01-01"
KEY = {"is_management_key": False, "is_provisioning_key": False, "include_byok_in_limit": True,
       "limit": 0, "limit_remaining": 0, "usage": 0, "byok_usage": 0}
CATALOG = [{"id": model, "pricing": {"prompt": "0", "completion": "0", "request": "0"}} for model in MODELS]
ACTIVITY = [{"date": DAY, "model": m, "provider_name": "fixture", "endpoint_id": str(i),
             "requests": 3 if i == 0 else 2, "usage": 0, "byok_usage_inference": 0,
             "prompt_tokens": 1, "completion_tokens": 1} for i, m in enumerate(MODELS)]


def test_normal():
    verify_key(KEY)
    verify_catalog(CATALOG)
    assert sum(verify_activity(ACTIVITY, DAY).values()) == 7


@pytest.mark.parametrize("field,value", [("is_management_key", True), ("is_provisioning_key", None),
    ("include_byok_in_limit", False), ("limit", None), ("limit_remaining", 1), ("usage", False),
    ("byok_usage", Decimal("1e-500"))])
def test_key_reject(field, value):
    with pytest.raises(ValueError):
        verify_key({**KEY, field: value})


@pytest.mark.parametrize("change", [lambda rows: rows.pop(), lambda rows: rows.append(rows[0]),
    lambda rows: rows[0]["pricing"].pop("request"), lambda rows: rows[0]["pricing"].update(prompt="1e-500"),
    lambda rows: rows[0]["pricing"].update(image=False), lambda rows: rows[0]["pricing"].update(completion=None)])
def test_catalog_reject(change):
    rows = copy.deepcopy(CATALOG)
    change(rows)
    with pytest.raises(ValueError):
        verify_catalog(rows)


@pytest.mark.parametrize("change", [lambda rows: rows.clear(), lambda rows: rows.pop(),
    lambda rows: rows[0].update(model="paid/model"), lambda rows: rows[0].update(requests=4),
    lambda rows: rows[0].update(usage="0.00001"), lambda rows: rows[0].pop("byok_usage_inference"),
    lambda rows: rows[0].update(provider_name=""), lambda rows: rows[0].update(date="2025-01-01"),
    lambda rows: rows[0].update(prompt_tokens=0, completion_tokens=0)])
def test_activity_reject(change):
    rows = copy.deepcopy(ACTIVITY)
    change(rows)
    with pytest.raises(ValueError):
        verify_activity(rows, DAY)


def test_future_activity_reject():
    with pytest.raises(ValueError, match="UTC day not complete"):
        verify_activity([], "2099-01-01")


def test_read_only_http_and_exact_decimal():
    def handler(request):
        assert request.method == "GET" and str(request.url) == "https://openrouter.ai/api/v1/models"
        assert request.headers["Authorization"] == "Bearer synthetic"
        return httpx.Response(200, content=b'{"data":[{"pricing":{"prompt":1e-500}}]}')
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        data = get_data(client, "/models", "synthetic")
        assert data[0]["pricing"]["prompt"] == Decimal("1e-500")
        with pytest.raises(ValueError, match="unexpected provider endpoint"):
            get_data(client, "/chat/completions", "synthetic")


@pytest.mark.parametrize("response", [httpx.Response(302, headers={"Location":"https://example.com"}),
    httpx.Response(200, content=b'{"data": [], "data": []}'), httpx.Response(401)])
def test_http_failure(response):
    with httpx.Client(transport=httpx.MockTransport(lambda _: response), follow_redirects=True) as client:
        with pytest.raises(ValueError):
            get_data(client, "/key", "synthetic")


def test_provider_key_identity():
    from win07_provider import verify_key_identity
    fingerprint = "a" * 64
    identity = {**KEY, "hash": fingerprint, "label": "secret name"}
    result = verify_key_identity(identity, fingerprint)
    assert result == {"hash": fingerprint, "include_byok_in_limit": True,
                      "limit": "0", "limit_remaining": "0", "usage": "0", "byok_usage": "0"}
    for change in ({"hash": "b" * 64}, {"limit": None}, {"usage": "1e-500"}, {"include_byok_in_limit": False}):
        with pytest.raises(ValueError):
            verify_key_identity({**identity, **change}, fingerprint)


def test_provider_key_lookup_path():
    fingerprint = "a" * 64
    def handler(request):
        assert request.method == "GET"
        assert str(request.url) == "https://openrouter.ai/api/v1/keys/" + fingerprint
        assert request.headers["Authorization"] == "Bearer management-fixture"
        return httpx.Response(200, json={"data": {"hash": fingerprint}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert get_data(client, "/keys/" + fingerprint, "management-fixture") == {"hash": fingerprint}
        for path in ("/keys/../key", "/keys/" + fingerprint + "/extra", "/keys/short"):
            with pytest.raises(ValueError, match="unexpected provider endpoint"):
                get_data(client, path, "management-fixture")


def usage_fixture():
    return {"by_model": {row["model"]: {field: row[field] for field in ("requests", "prompt_tokens", "completion_tokens")}
                         for row in ACTIVITY},
            "total": {"prompt_tokens": 3, "completion_tokens": 3}}


def test_activity_reconcile():
    from win07_provider import reconcile_activity
    assert sum(reconcile_activity(ACTIVITY, DAY, usage_fixture()).values()) == 7
    # Endpoint split is allowed, but its sum must match the application's model.
    rows = copy.deepcopy(ACTIVITY)
    rows[0].update(requests=2, prompt_tokens=1, completion_tokens=0)
    rows.append({**rows[0], "endpoint_id": "other", "requests": 1, "prompt_tokens": 0, "completion_tokens": 1})
    assert sum(reconcile_activity(rows, DAY, usage_fixture()).values()) == 7


@pytest.mark.parametrize("change,expected", [
    (lambda u: u["by_model"].pop(MODELS[0]), "application usage model mismatch"),
    (lambda u: u["by_model"][MODELS[0]].update(requests=2), "application request count mismatch"),
    (lambda u: u["by_model"][MODELS[0]].update(prompt_tokens=2), "provider/application model token mismatch"),
    (lambda u: u["by_model"][MODELS[0]].update(completion_tokens=True), "provider/application model token mismatch"),
    (lambda u: u["total"].update(prompt_tokens=4), "provider/application total token mismatch"),
    (lambda u: u["total"].pop("completion_tokens"), "provider/application total token mismatch"),
])
def test_activity_reconcile_reject(change, expected):
    from win07_provider import reconcile_activity
    usage = usage_fixture()
    change(usage)
    with pytest.raises(ValueError, match=expected):
        reconcile_activity(ACTIVITY, DAY, usage)
