"""Offline harness safety and dynamic-rendering controls."""
import importlib.util
from pathlib import Path
import pytest

from win07_display import assert_rendered_text, deanonymize
from win07_activity import audit
from win07_oracle import MODELS

spec = importlib.util.spec_from_file_location("win07_live", Path(__file__).with_name("test-live-council.py"))
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


def test_display():
    assert_rendered_text("# Answer\n\n**Blue** light. [Source](https://example.com)", "Answer\nBlue light. Source")
    source = deanonymize('Response A is best.\n\n```json\n{"ranking":["Response A"]}\n```',
                         {"Response A": {"model": MODELS[0]}})
    assert_rendered_text(source, 'gemma-4-31b-it:free is best.\n{"ranking":["**gemma-4-31b-it:free**"]}')


def test_wrong_display():
    with pytest.raises(ValueError, match="rendered text differs"):
        assert_rendered_text("The real answer", "The wrong answer")


def test_env_isolation(monkeypatch, tmp_path):
    for name in ("WIN07_OPENROUTER_KEY", "WIN07_ACTIVITY_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY",
                 "GITHUB_TOKEN", "HTTP_PROXY", "LLM_COUNCIL_CONFIG"):
        monkeypatch.setenv(name, "never-pass-to-exe")
    env = live.isolated_env(tmp_path)
    assert "never-pass-to-exe" not in env.values()
    assert env["LOCALAPPDATA"] == str(tmp_path)
    assert env["LLM_COUNCIL_NO_BROWSER"] == env["LLM_COUNCIL_NO_TRAY"] == "1"


def test_evidence_leak(tmp_path):
    path = tmp_path / "evidence.json"
    with pytest.raises(ValueError, match="credential detected"):
        live.save_evidence(path, {"secret": "synthetic-secret"}, "synthetic-secret")
    assert not path.exists()
    with pytest.raises(ValueError, match="credential detected"):
        live.save_evidence(path, {"unexpected": "sk-or-v1-example"}, "synthetic-secret")
    assert not path.exists()
    live.save_evidence(path, {"status": "pending"}, "synthetic-secret")
    assert path.is_file()


@pytest.mark.parametrize("evidence,key,management,expected", [
    ({}, "same", "same", "separate credentials required"),
    ({}, "inference", "management", "wrong run evidence identity"),
    ({"status": "ROUND_PASS_ACTIVITY_PENDING", "package_sha256": "abc", "key_sha256": "wrong"},
     "inference", "management", "inference key differs from live run"),
])
def test_audit_preconditions(evidence, key, management, expected):
    with pytest.raises(ValueError, match=expected):
        audit(evidence, "abc", key, management)


def test_activity_receipt(tmp_path):
    import hashlib
    import json
    from win07_activity import write_receipt
    path = tmp_path / "receipt.json"
    raw = b"exact round evidence"
    receipt = {"status": "PROVIDER_ACTIVITY_PASS", "counts": {"free": 7}}
    write_receipt(path, receipt, raw, ("inference-fixture", "management-fixture"))
    assert json.loads(path.read_text()) == {**receipt, "round_evidence_sha256": hashlib.sha256(raw).hexdigest()}
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        write_receipt(path, {"status": "different"}, raw, ("inference-fixture", "management-fixture"))
    assert path.read_bytes() == original


@pytest.mark.parametrize("secret", ["inference-fixture", "management-fixture", "sk-or-v1-unexpected"])
def test_activity_receipt_leak(tmp_path, secret):
    from win07_activity import write_receipt
    path = tmp_path / "receipt.json"
    with pytest.raises(ValueError, match="credential detected"):
        write_receipt(path, {"status": secret}, b"round", ("inference-fixture", "management-fixture"))
    assert not path.exists()


@pytest.mark.parametrize("case", ["normal", "wrong-key", "token-mismatch", "blocked-attempt"])
def test_audit_provider_http_boundary(monkeypatch, case):
    import copy
    import hashlib
    import httpx
    from test_win07_oracle import fixture
    from test_win07_provider import KEY, CATALOG, DAY
    from test_win07_attempts import normal_journal
    inference, management = "inference-fixture", "management-fixture"
    fingerprint = hashlib.sha256(inference.encode()).hexdigest()
    events, rest, _, _ = fixture()
    usage = events[-1]["metadata"]["usage"]
    for bucket in [*usage["by_model"].values(), usage["total"]]:
        bucket.update(prompt_tokens=6 * bucket["requests"], completion_tokens=4 * bucket["requests"])
    rows = [{"date": DAY, "model": model, "provider_name": "fixture-provider", "endpoint_id": str(i),
             "requests": bucket["requests"], "prompt_tokens": bucket["prompt_tokens"],
             "completion_tokens": bucket["completion_tokens"], "usage": 0, "byok_usage_inference": 0,
             "label": "must not appear in receipt"}
            for i, (model, bucket) in enumerate(usage["by_model"].items())]
    if case == "token-mismatch":
        rows[0]["completion_tokens"] += 1
    evidence = {"status": "ROUND_PASS_ACTIVITY_PENDING", "package_sha256": "abc", "key_sha256": fingerprint,
                "utc_day": DAY, "key_before": KEY, "key_after": KEY,
                "catalog_prices": {row["id"]: row["pricing"] for row in CATALOG},
                "events": events, "rest": rest, "disk": copy.deepcopy(rest),
                "listener_pid": 123, "transport_attempts": normal_journal()}
    if case == "blocked-attempt":
        evidence["transport_attempts"].append({"event": "blocked", "reason": "unapproved route"})
    observed = []
    def handler(request):
        assert request.method == "GET" and request.url.host == "openrouter.ai"
        assert request.headers["Authorization"] == "Bearer " + management
        observed.append(request.url.path)
        if request.url.path == "/api/v1/keys/" + fingerprint:
            return httpx.Response(200, json={"data": {**KEY, "hash": "wrong" if case == "wrong-key" else fingerprint,
                                                      "label": "must not appear in receipt"}})
        assert request.url.path == "/api/v1/activity"
        assert dict(request.url.params) == {"date": DAY, "api_key_hash": fingerprint}
        return httpx.Response(200, json={"data": rows})
    original = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))
    if case == "normal":
        receipt = audit(evidence, "abc", inference, management)
        assert receipt["counts"] == {model: bucket["requests"] for model, bucket in usage["by_model"].items()}
        assert all("label" not in row for row in receipt["activity"]) and "label" not in receipt["key_identity"]
    elif case == "blocked-attempt":
        with pytest.raises(ValueError, match="blocked, failed"):
            audit(evidence, "abc", inference, management)
        assert not observed
        return
    else:
        with pytest.raises(ValueError, match="provider key identity mismatch" if case == "wrong-key" else
                           "provider/application model token mismatch"):
            audit(evidence, "abc", inference, management)
    assert observed == ["/api/v1/keys/" + fingerprint] + ([] if case == "wrong-key" else ["/api/v1/activity"])
