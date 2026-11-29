"""Offline controls for the transport observer, not live provider evidence."""
import asyncio
import copy
import hashlib
import json
import os

import httpx
import pytest

from backend.live_request_audit import AuditRejected, RequestAudit, install_request_audit
from win07_attempts import CATALOG, COMPLETIONS, verify_attempts
from win07_oracle import MODELS

KEY = "synthetic-inference-key"
FINGERPRINT = hashlib.sha256(KEY.encode()).hexdigest()
HEADERS = {"Authorization": "Bearer " + KEY}


def normal_journal(pid=123):
    rows = [{"event": "startup", "pid": pid}]
    for ident, model in enumerate((None, *MODELS, *MODELS, MODELS[0]), 1):
        rows.append({"event": "attempt", "id": ident, "auth_verified": True,
                     "kind": "completion" if model else "catalog", "model": model,
                     "method": "POST" if model else "GET", "url": COMPLETIONS if model else CATALOG})
        rows.append({"event": "response", "id": ident, "status": 200})
    return rows


def read_journal(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_journal_normal():
    verify_attempts(normal_journal(), 123)


@pytest.mark.parametrize("change,expected", [
    (lambda rows: rows[0].update(pid=456), "wrong audit process identity"),
    (lambda rows: rows.append({"event": "blocked", "reason": "unapproved route"}), "blocked, failed or unexpected transport event"),
    (lambda rows: rows[2].update(event="transport_error"), "blocked, failed or unexpected transport event"),
    (lambda rows: rows[4].update(status=429), "non-success transport response"),
    (lambda rows: rows.pop(), "incomplete or extra transport attempts"),
    (lambda rows: rows[3].update(auth_verified=False), "invalid transport attempt"),
    (lambda rows: rows[3].update(model="paid/model"), "unexpected transport route"),
    (lambda rows: rows[3].update(url="https://example.com/"), "unexpected transport route"),
    (lambda rows: rows[3].update(model=MODELS[1]), "wrong transport model distribution"),
    (lambda rows: rows[15].update(model=MODELS[1]), "wrong transport Chairman"),
    (lambda rows: rows.insert(2, copy.deepcopy(rows[2])), "unmatched transport response"),
    (lambda rows: rows.insert(3, rows.pop(2)), "transport stage order mismatch"),
    (lambda rows: rows[1].update(prompt="secret"), "invalid transport attempt"),
])
def test_journal_reject(change, expected):
    rows = normal_journal()
    change(rows)
    with pytest.raises(ValueError, match=expected):
        verify_attempts(rows, 123)


def test_transport_hooks_preserve_real_boundary(monkeypatch, tmp_path):
    sent = []
    def sync_send(_transport, request):
        sent.append(request)
        return httpx.Response(200, json={"data": []}, request=request)
    async def async_send(_transport, request):
        sent.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "real-boundary-fixture"}}]}, request=request)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", sync_send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_send)
    journal = tmp_path / "audit.jsonl"
    install_request_audit(journal, FINGERPRINT)
    with httpx.Client(trust_env=False) as client:
        assert client.get(CATALOG, headers=HEADERS).json() == {"data": []}
    async def run():
        async with httpx.AsyncClient(trust_env=False) as client:
            for models in (MODELS, MODELS, MODELS[:1]):
                replies = await asyncio.gather(*(client.post(COMPLETIONS, headers=HEADERS,
                    json={"model": model, "messages": [{"role": "user", "content": "private prompt"}]}) for model in models))
                assert all(r.json()["choices"][0]["message"]["content"] == "real-boundary-fixture" for r in replies)
    asyncio.run(run())
    assert len(sent) == 8
    assert all(request.headers["Authorization"] == HEADERS["Authorization"] for request in sent)
    verify_attempts(read_journal(journal), os.getpid())
    assert all(secret not in journal.read_text() for secret in (KEY, FINGERPRINT, "private prompt", "real-boundary-fixture"))


@pytest.mark.parametrize("url,headers,payload,expected", [
    ("https://example.com/private", HEADERS, {"model": MODELS[0], "messages": []}, "unapproved route"),
    (COMPLETIONS, {"Authorization": "Bearer other-secret"}, {"model": MODELS[0], "messages": []}, "credential mismatch"),
    (COMPLETIONS, HEADERS, {"model": "paid/secret", "messages": []}, "unapproved model or messages"),
    (COMPLETIONS, HEADERS, {"model": MODELS[0], "messages": [], "models": ["paid/model"]}, "unapproved payload fields"),
    (COMPLETIONS, HEADERS, {"model": MODELS[0], "messages": [], "tools": [{}]}, "unapproved tools"),
])
def test_unsafe_requests_never_enter_transport(monkeypatch, tmp_path, url, headers, payload, expected):
    called = []
    async def send(*args):
        called.append(True)
        raise AssertionError("unsafe network boundary entered")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *args: called.append(True))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    journal = tmp_path / "audit.jsonl"
    install_request_audit(journal, FINGERPRINT)
    async def run():
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.post(url, headers=headers, json=payload)
    with pytest.raises(AuditRejected, match=expected):
        asyncio.run(run())
    assert not called
    assert read_journal(journal)[-1] == {"event": "blocked", "reason": expected}
    with pytest.raises(ValueError, match="blocked, failed"):
        verify_attempts(read_journal(journal), os.getpid())
    assert all(secret not in journal.read_text() for secret in (KEY, "other-secret", "paid/secret", "example.com/private"))


@pytest.mark.parametrize("failure", [httpx.ConnectError("private connection detail"), asyncio.CancelledError()])
def test_transport_errors_preserved(monkeypatch, tmp_path, failure):
    async def send(*_args):
        raise failure
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda *args: None)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    journal = tmp_path / "audit.jsonl"
    install_request_audit(journal, FINGERPRINT)
    async def run():
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.post(COMPLETIONS, headers=HEADERS, json={"model": MODELS[0], "messages": []})
    with pytest.raises(type(failure)):
        asyncio.run(run())
    assert read_journal(journal)[-1] == {"event": "transport_error", "id": 1}
    assert "private connection detail" not in journal.read_text()


def test_exclusive_journal(tmp_path):
    journal = tmp_path / "audit.jsonl"
    with pytest.raises(AuditRejected):
        RequestAudit(journal, "wrong")
    assert not journal.exists()
    RequestAudit(journal, FINGERPRINT)
    original = journal.read_bytes()
    with pytest.raises(FileExistsError):
        RequestAudit(journal, FINGERPRINT)
    assert journal.read_bytes() == original


def test_real_default_transport_blocks_loopback(tmp_path, monkeypatch):
    # Real local HTTP transport, no mock send. A wrong route must never connect.
    import socket
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.1)
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", httpx.HTTPTransport.handle_request)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", httpx.AsyncHTTPTransport.handle_async_request)
        install_request_audit(tmp_path / "audit.jsonl", FINGERPRINT)
        with httpx.Client(trust_env=False) as client:
            with pytest.raises(AuditRejected, match="unapproved route"):
                client.get(f"http://127.0.0.1:{listener.getsockname()[1]}/", headers=HEADERS)
        with pytest.raises(TimeoutError):
            listener.accept()


def test_keyless_startup():
    from win07_attempts import verify_startup
    verify_startup([{"event": "startup", "pid": 123}], 123)


@pytest.mark.parametrize("rows,pid", [([], 123), ([{"event": "startup", "pid": 1}], 123),
    ([{"event": "startup", "pid": 123}, {"event": "blocked"}], 123),
    ([{"event": "startup", "pid": 123}, {"event": "attempt", "id": 1}], 123),
    ([{"event": "startup", "pid": 123, "secret": "unexpected"}], 123),
    ([{"event": "startup", "pid": 0}], 0)])
def test_keyless_startup_reject(rows, pid):
    from win07_attempts import verify_startup
    with pytest.raises(ValueError, match="invalid or nonempty keyless audit journal"):
        verify_startup(rows, pid)
