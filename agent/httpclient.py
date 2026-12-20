"""Minimal HTTP client on urllib: timeouts on every call, retries with backoff."""

from __future__ import annotations

import json
import logging
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)

RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self):
        if not self.body:
            return None
        content_type = self.headers.get("content-type", "").lower()
        stripped = self.body.lstrip()
        if "text/html" in content_type or stripped.startswith((b"<!DOCTYPE", b"<!doctype", b"<html", b"<HTML")):
            raise HttpError(
                self.status,
                "expected JSON but received HTML (check authentication token or endpoint URL)",
                self.body,
            )
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HttpError(self.status, f"invalid JSON response: {exc}", self.body) from exc


class HttpError(Exception):
    def __init__(self, status: int, message: str, body: bytes = b"") -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.body = body


Transport = Callable[[urllib.request.Request, float], Response]


def urllib_transport(req: urllib.request.Request, timeout: float) -> Response:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (https URLs from config)
            return Response(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
    except urllib.error.HTTPError as err:
        return Response(err.code, {k.lower(): v for k, v in (err.headers or {}).items()}, err.read() or b"")


class HttpClient:
    def __init__(
        self,
        transport: Transport = urllib_transport,
        retries: int = 3,
        backoff: float = 1.5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._transport = transport
        self._retries = retries
        self._backoff = backoff
        self._sleep = sleep

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body=None,
        raw_body: bytes | None = None,
        content_type: str = "application/json",
        timeout: float = 30,
        retries: int | None = None,
    ) -> Response:
        data = None
        all_headers = {"Accept": "application/json", "User-Agent": "golden-agent/0.1"}
        all_headers.update(headers or {})
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            all_headers["Content-Type"] = content_type
        elif raw_body is not None:
            data = raw_body
            all_headers["Content-Type"] = content_type

        attempts = 1 + (self._retries if retries is None else retries)
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            req = urllib.request.Request(url, data=data, headers=all_headers, method=method)
            try:
                resp = self._transport(req, timeout)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last_error = exc
                log.warning("HTTP %s %s failed (attempt %d/%d): %s", method, _safe(url), attempt, attempts, exc)
            else:
                if resp.status == 203:
                    raise HttpError(
                        resp.status,
                        f"{method} {_safe(url)} returned non-authoritative response (invalid or expired PAT)",
                        resp.body,
                    )
                if resp.status < 400:
                    return resp
                if resp.status not in RETRY_STATUSES or attempt == attempts:
                    raise HttpError(resp.status, f"{method} {_safe(url)}", resp.body)
                last_error = HttpError(resp.status, f"{method} {_safe(url)}", resp.body)
                log.warning(
                    "HTTP %s %s returned %d (attempt %d/%d)", method, _safe(url), resp.status, attempt, attempts
                )
                retry_after = resp.headers.get("retry-after", "")
                if retry_after.isdigit():
                    self._sleep(min(int(retry_after), 60))
                    continue
            if attempt < attempts:
                self._sleep(self._backoff**attempt + random.uniform(0, 0.5))
        assert last_error is not None
        raise last_error


def _safe(url: str) -> str:
    """URL without its query string (may carry tokens or api versions)."""
    return url.split("?", 1)[0]
