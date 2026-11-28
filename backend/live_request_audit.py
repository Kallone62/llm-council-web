"""Opt-in WIN-07 HTTPX transport audit; ordinary desktop launches are untouched.

Observe the pinned engine's real default HTTP transports, without replacing
responses. Reject unsafe routes before network I/O and record only safe fields.
"""
from functools import wraps
from hashlib import sha256
from pathlib import Path
import hmac
import json
import os
import re
from threading import Lock

import httpx

from .free_profile import FREE_MODELS, OPENROUTER_CATALOG_URL, _unique_json_object

COMPLETIONS_URL = "https://openrouter.ai/api/v1/chat/completions"
ALLOWED_PAYLOAD = {"model", "messages", "tools", "tool_choice", "max_tokens",
                   "temperature", "reasoning", "session_id"}


class AuditRejected(RuntimeError):
    """A request was stopped before the actual transport was entered."""


class RequestAudit:
    def __init__(self, path, fingerprint):
        if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise AuditRejected("Invalid WIN-07 key fingerprint")
        self.path = Path(path)
        self.fingerprint = fingerprint
        self.lock = Lock()
        self.sequence = 0
        with self.path.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": "startup", "pid": os.getpid()}) + "\n")

    def _append(self, row):
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, separators=(",", ":")) + "\n")

    def _describe(self, request):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not hmac.compare_digest(
                sha256(auth[7:].encode()).hexdigest(), self.fingerprint):
            raise AuditRejected("credential mismatch")
        route = (request.method, str(request.url))
        if route == ("GET", OPENROUTER_CATALOG_URL):
            return {"kind": "catalog", "model": None, "method": "GET", "url": OPENROUTER_CATALOG_URL}
        if route != ("POST", COMPLETIONS_URL):
            raise AuditRejected("unapproved route")
        try:
            payload = json.loads(request.content, object_pairs_hook=_unique_json_object)
        except (ValueError, UnicodeError, httpx.RequestNotRead) as exc:
            raise AuditRejected("invalid payload") from exc
        if not isinstance(payload, dict) or not set(payload).issubset(ALLOWED_PAYLOAD):
            raise AuditRejected("unapproved payload fields")
        model = payload.get("model")
        if model not in FREE_MODELS or not isinstance(payload.get("messages"), list):
            raise AuditRejected("unapproved model or messages")
        if payload.get("tools", []) != [] or payload.get("tool_choice", "none") != "none":
            raise AuditRejected("unapproved tools")
        return {"kind": "completion", "model": model, "method": "POST", "url": COMPLETIONS_URL}

    def begin(self, request):
        with self.lock:
            try:
                fields = self._describe(request)
            except AuditRejected as exc:
                self._append({"event": "blocked", "reason": str(exc)})
                raise
            self.sequence += 1
            ident = self.sequence
            self._append({"event": "attempt", "id": ident, "auth_verified": True, **fields})
            return ident

    def finish(self, ident, *, status=None):
        with self.lock:
            row = {"event": "transport_error", "id": ident} if status is None else {
                "event": "response", "id": ident, "status": status}
            self._append(row)


def install_request_audit(path, fingerprint):
    audit = RequestAudit(path, fingerprint)
    sync_send = httpx.HTTPTransport.handle_request
    async_send = httpx.AsyncHTTPTransport.handle_async_request

    @wraps(sync_send)
    def observed_sync(transport, request):
        ident = audit.begin(request)
        try:
            response = sync_send(transport, request)
        except BaseException:
            audit.finish(ident)
            raise
        audit.finish(ident, status=response.status_code)
        return response

    @wraps(async_send)
    async def observed_async(transport, request):
        ident = audit.begin(request)
        try:
            response = await async_send(transport, request)
        except BaseException:
            audit.finish(ident)
            raise
        audit.finish(ident, status=response.status_code)
        return response

    httpx.HTTPTransport.handle_request = observed_sync
    httpx.AsyncHTTPTransport.handle_async_request = observed_async
