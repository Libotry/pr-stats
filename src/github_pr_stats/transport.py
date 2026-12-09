"""Bounded GET-only GitHub transport; no response bodies or credentials in telemetry.

All workers must share one Transport (and therefore one rate/cooldown gate).
Optional keyword-only clock/sleep/sender/jitter hooks support deterministic tests.
A sender receives (urllib.request.Request, timeout) and returns either a response
with read/headers/status/close, or (status, headers, bytes). A production response
is read with a hard 32 MiB bound. Persistence is conservatively restricted to
anonymous requests for explicitly preflighted ``public_repo_paths``. Authenticated
responses never read/write the public cache: repository visibility can change
mid-run. Discovery/preflight are never cached.
"""
from __future__ import annotations

from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import http.client
import math
import random
import re
import socket
import ssl
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, HTTPRedirectHandler, HTTPSHandler, build_opener

from .cache import ResponseCache
from .errors import StatsError

ORIGIN = "https://api.github.com"
API_VERSION = "2026-03-10"
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_LOGIN = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}"
_REPO = r"[A-Za-z0-9_.-]{1,100}"
_PATH = re.compile(rf"/(?:orgs/(?P<org>{_LOGIN})/repos|repos/(?P<owner>{_LOGIN})/(?P<repo>{_REPO})(?P<suffix>/pulls(?:/[1-9][0-9]*(?:/files)?)?)?|rate_limit)\Z")
_QUERY = {"page", "per_page", "state", "sort", "direction", "type", "base", "head"}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Transport:
    def __init__(self, token: str | None, rate: float = 1, max_wait_seconds: int = 7200,
                 timeout: float = 30, cache: ResponseCache | None = None,
                 refresh: bool = False, *, clock=time.time, sleep=time.sleep,
                 sender=None, jitter=random.random):
        if (isinstance(rate, bool) or not math.isfinite(rate) or not 0 < rate <= 10
                or isinstance(max_wait_seconds, bool) or not isinstance(max_wait_seconds, int)
                or not 0 <= max_wait_seconds <= 604800
                or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0):
            raise StatsError("CONFIG_INVALID", "Transport requires rate (0,10], nonnegative wait budget and positive timeout.", 2)
        if token is not None and (not isinstance(token, str) or not token or any(ord(c) < 33 or ord(c) == 127 for c in token)):
            raise StatsError("AUTH_INVALID", "Credential contains invalid characters.", 4)
        self._token = token
        self.rate = rate
        self.timeout = timeout
        self.cache = cache
        self.refresh = refresh
        self.public_repo_paths: set[str] = set()
        self.repository_ids: dict[str, int] = {}
        self.organization_ids: dict[str, int] = {}
        self._clock, self._sleep, self._jitter = clock, sleep, jitter
        if sender is None:
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            opener = build_opener(_NoRedirect(), HTTPSHandler(context=context))
            self._sender = lambda request, seconds: opener.open(request, timeout=seconds)
        else:
            self._sender = sender
        self._lock = threading.RLock()
        self._thread = threading.local()
        self._next_request = 0.0
        self._cooldown_until = 0.0
        self._server_interval = 0.0
        self.max_wait_seconds = max_wait_seconds
        self.metrics = {"requests_total": {}, "retry_total": {}, "rate_wait_seconds": 0.0,
                        "cache_hit_total": 0, "cache_revalidated_total": 0}
        self.spans: list[dict] = []

    @staticmethod
    def _url(path: str, params: dict | None = None) -> str:
        if (not isinstance(path, str) or not path or "\\" in path
                or any(ord(c) < 33 or ord(c) == 127 for c in path)):
            raise StatsError("URL_REJECTED", "GitHub API target is not a safe controlled path.", 4)
        try:
            parts = urlsplit(path)
        except ValueError:
            raise StatsError("URL_REJECTED", "Malformed GitHub API URL.", 4) from None
        if parts.scheme or parts.netloc:
            if parts.scheme != "https" or parts.netloc != "api.github.com":
                raise StatsError("URL_REJECTED", "Only the fixed GitHub API HTTPS origin is allowed.", 4)
        if path.startswith("//") or parts.fragment:
            raise StatsError("URL_REJECTED", "URL authority overrides and fragments are not allowed.", 4)
        route = parts.path if parts.path.startswith("/") else "/" + parts.path
        match = _PATH.fullmatch(route)
        if not match or match.group("repo") in {".", ".."}:
            raise StatsError("URL_REJECTED", "GitHub API path is outside the controlled endpoint set.", 4)
        try:
            pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
            if params is not None:
                if not isinstance(params, dict):
                    raise ValueError
                pairs.extend(params.items())
            query = {}
            allowed = set()
            if match.group("org"):
                allowed = {"type", "sort", "direction", "per_page", "page"}
            elif match.group("suffix") == "/pulls":
                allowed = {"state", "sort", "direction", "base", "head", "per_page", "page"}
            elif match.group("suffix") and match.group("suffix").endswith("/files"):
                allowed = {"per_page", "page"}
            for key, value in pairs:
                if key not in _QUERY or key not in allowed or key in query or isinstance(value, bool) or not isinstance(value, (str, int)):
                    raise ValueError
                value = str(value)
                if any(ord(c) < 32 or ord(c) == 127 for c in value):
                    raise ValueError
                if key in {"page", "per_page"} and (not value.isascii() or not value.isdecimal() or int(value) < 1 or (key == "per_page" and int(value) > 100)):
                    raise ValueError
                query[key] = value
            return urlunsplit(("https", "api.github.com", route, urlencode(sorted(query.items())), ""))
        except (ValueError, TypeError):
            raise StatsError("URL_REJECTED", "API query contains an unsupported, duplicate or unsafe parameter.", 4) from None

    def _cacheable(self, url: str) -> bool:
        """Anonymous + preflighted public pulls only; never authenticated data.

        A public preflight is not a guarantee that a repository stays public.
        Anonymous access must still succeed online before any cached data is used.
        """
        match = _PATH.fullmatch(urlsplit(url).path)
        return bool(self._token is None and match and match.group("suffix") and match.group("owner")
                    and f"{match.group('owner')}/{match.group('repo')}".casefold()
                    in {p.removeprefix('/repos/').strip('/').casefold() for p in self.public_repo_paths})

    @staticmethod
    def _private_repository_hint(data: object) -> bool:
        """Defense in depth: do not persist any nested private/internal repo hint."""
        stack = [data]
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                if value.get("private") is True or value.get("visibility") in ("private", "internal"):
                    return True
                stack.extend(value.values())
            elif isinstance(value, list):
                stack.extend(value)
        return False

    def _wait_gate(self) -> None:
        # Never hold the lock while sleeping: in-flight responses must be able
        # to extend the shared cooldown. Recheck after EVERY wake before sending.
        while True:
            with self._lock:
                now = self._clock()
                delay = max(self._next_request, self._cooldown_until) - now
                if delay <= 0:
                    self._next_request = now + max(1.0 / self.rate, self._server_interval)
                    return
                if self.metrics["rate_wait_seconds"] + delay > self.max_wait_seconds:
                    raise StatsError("RATE_BUDGET_EXCEEDED", "Cumulative rate/retry wait budget exceeded.", retryable=True)
                self.metrics["rate_wait_seconds"] += delay
            before = self._clock()
            try:
                self._sleep(delay)
            finally:
                self._thread.wait_seconds = self.thread_wait_seconds() + max(0.0, self._clock() - before)

    def thread_wait_seconds(self) -> float:
        """Cumulative actual gate/retry sleep for this calling worker only."""
        return getattr(self._thread, "wait_seconds", 0.0)

    def _cooldown(self, delay: float) -> None:
        with self._lock:
            self._cooldown_until = max(self._cooldown_until, self._clock() + max(0.0, delay))

    def _retry_after(self, headers: dict) -> float:
        value = headers.get("retry-after", "").strip()
        try:
            seconds = float(value)
            if math.isfinite(seconds):
                return max(0.0, seconds)
        except ValueError:
            pass
        try:
            instant = parsedate_to_datetime(value)
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
            return max(0.0, instant.timestamp() - self._clock())
        except (ValueError, TypeError, OverflowError):
            return 0.0

    def _quota(self, headers: dict) -> tuple[bool, float]:
        try:
            limit = int(headers["x-ratelimit-limit"])
            remaining = int(headers["x-ratelimit-remaining"])
            reset = float(headers["x-ratelimit-reset"])
            if limit <= 0 or remaining < 0 or not math.isfinite(reset):
                return False, 0.0
            margin = max(1, min(50, math.floor(limit * .01)))
            wait = max(0.0, reset - self._clock()) + 1
            with self._lock:
                if remaining <= margin:
                    self._cooldown_until = max(self._cooldown_until, self._clock() + wait)
                    self._server_interval = 0.0
                else:
                    self._server_interval = max(0.0, (reset - self._clock()) / (remaining - margin))
                    self._next_request = max(self._next_request, self._clock() + self._server_interval)
            return remaining == 0, wait
        except (KeyError, TypeError, ValueError, OverflowError):
            return False, 0.0

    def _send(self, request: Request) -> tuple[int, dict, bytes]:
        try:
            response = self._sender(request, self.timeout)
        except HTTPError as error:
            response = error
        if isinstance(response, tuple):
            status, raw_headers, body = response
            if not isinstance(body, bytes):
                raise StatsError("SCHEMA_INVALID", "HTTP sender must return a byte response.")
            headers = {str(k).lower(): str(v) for k, v in raw_headers.items()}
        else:
            try:
                status = response.status if hasattr(response, "status") else response.code
                headers = {str(k).lower(): str(v) for k, v in response.headers.items()}
                length = headers.get("content-length")
                if length:
                    try:
                        length = int(length)
                    except ValueError:
                        raise StatsError("SCHEMA_INVALID", "GitHub returned an invalid Content-Length header.") from None
                    if length < 0:
                        raise StatsError("SCHEMA_INVALID", "GitHub returned a negative Content-Length header.")
                    if length > MAX_RESPONSE_BYTES:
                        raise StatsError("RESOURCE_LIMIT", "GitHub response exceeds the 32 MiB limit.")
                body = response.read(MAX_RESPONSE_BYTES + 1)
            finally:
                response.close()
        if len(body) > MAX_RESPONSE_BYTES:
            raise StatsError("RESOURCE_LIMIT", "GitHub response exceeds the 32 MiB limit.")
        if any(not re.fullmatch(r"[a-z0-9-]+", k) or len(v) > 65536
               or any(ord(c) < 32 or ord(c) == 127 for c in v) for k, v in headers.items()):
            raise StatsError("SCHEMA_INVALID", "GitHub returned an unsafe response header.")
        return int(status), headers, body

    def _observe_ids(self, url: str, data: object) -> None:
        route = _PATH.fullmatch(urlsplit(url).path)
        if route and route.group("owner") and not route.group("suffix") and isinstance(data, dict):
            repo_id = data.get("id")
            if type(repo_id) is int and repo_id > 0:
                with self._lock:
                    self.repository_ids[f"{route.group('owner')}/{route.group('repo')}".casefold()] = repo_id
        if route and route.group("org") and isinstance(data, list) and data:
            org_prefix = f"{route.group('org').casefold()}/"
            with self._lock:
                for row in data:
                    if isinstance(row, dict):
                        full_name = row.get("full_name")
                        repo_id = row.get("id")
                        if (isinstance(full_name, str) and full_name.casefold().startswith(org_prefix)
                                and full_name.count("/") == 1 and type(repo_id) is int and repo_id > 0):
                            self.repository_ids[full_name.casefold()] = repo_id
            owners = [row.get("owner") for row in data if isinstance(row, dict)]
            if (len(owners) == len(data) and all(isinstance(owner, dict) and
                    str(owner.get("login", "")).casefold() == route.group("org").casefold() and
                    type(owner.get("id")) is int and owner["id"] > 0 for owner in owners)):
                ids = {owner["id"] for owner in owners}
                if len(ids) == 1:
                    with self._lock:
                        self.organization_ids[route.group("org").casefold()] = ids.pop()

    def _validate_links(self, headers: dict, url: str) -> None:
        link = headers.get("link", "")
        if not link:
            return
        # Parse every relation, not just next. No URL from an unchecked header
        # is handed back to the client. Endpoint changes in pagination are denied.
        targets = re.findall(r"<([^<>]+)>", link)
        if not targets or re.sub(r"<[^<>]+>", "", link).count("<") or ">" in re.sub(r"<[^<>]+>", "", link):
            raise StatsError("URL_REJECTED", "Malformed API pagination Link header.", 4)
        source = urlsplit(url)
        route = _PATH.fullmatch(source.path)
        numeric_alias = None
        if route and route.group("owner"):
            with self._lock:
                repo_id = self.repository_ids.get(f"{route.group('owner')}/{route.group('repo')}".casefold())
            if repo_id:
                numeric_alias = f"/repositories/{repo_id}{route.group('suffix') or ''}"
        elif route and route.group("org"):
            with self._lock:
                org_id = self.organization_ids.get(route.group("org").casefold())
            if org_id:
                numeric_alias = f"/organizations/{org_id}/repos"
        for target in targets:
            parsed = urlsplit(target)
            original = target
            # GitHub emits numeric canonical aliases in real Link headers.
            # Translate only IDs proven by the preflight/page metadata; never
            # follow an arbitrary same-host repository or organization ID.
            if (numeric_alias and parsed.scheme == "https" and parsed.netloc == "api.github.com" and
                    parsed.path == numeric_alias):
                target = urlunsplit((parsed.scheme, parsed.netloc, source.path, parsed.query, parsed.fragment))
            safe = self._url(target)
            if urlsplit(safe).path != source.path:
                raise StatsError("URL_REJECTED", "Pagination must remain on the same controlled API endpoint.", 4)
            link = link.replace(f"<{original}>", f"<{safe}>")
        headers["link"] = link

    @staticmethod
    def _json(body: bytes) -> object:
        try:
            data = json.loads(body, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if not isinstance(data, (dict, list)):
                raise ValueError
            stack = [(data, 0)]
            while stack:
                value, depth = stack.pop()
                if depth > 64:
                    raise ValueError
                if isinstance(value, dict):
                    stack.extend((v, depth + 1) for v in value.values())
                elif isinstance(value, list):
                    stack.extend((v, depth + 1) for v in value)
            return data
        except (ValueError, UnicodeError, RecursionError):
            raise StatsError("SCHEMA_INVALID", "GitHub returned invalid, excessively nested or non-structured JSON.") from None

    def get(self, path: str, params: dict | None = None) -> tuple[object, dict]:
        url = self._url(path, params)
        cache_key = f"schema=1 api={API_VERSION} {url}"
        cached = self.cache.get(cache_key) if self.cache and self._cacheable(url) else None
        if cached and self._private_repository_hint(cached["data"]):
            self.cache.invalidate(cache_key)
            cached = None
        # refresh is intentionally also conditional: ALL online cache uses are
        # revalidated; there is never a permanent/offline-hit mode.
        if cached:
            with self._lock:
                self.metrics["cache_hit_total"] += 1
        for attempt in range(1, 6):
            self._wait_gate()
            headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION,
                       "User-Agent": "github-pr-stats/1", "Accept-Encoding": "identity"}
            if self._token:
                headers["Authorization"] = "Bearer " + self._token
            if cached and cached.get("etag"):
                headers["If-None-Match"] = cached["etag"]
            request = Request(url, headers=headers, method="GET")
            start = self._clock()
            status = None
            retry_reason = None
            try:
                status, response_headers, body = self._send(request)
                with self._lock:
                    statuses = self.metrics["requests_total"]
                    statuses[str(status)] = statuses.get(str(status), 0) + 1
                exhausted, quota_wait = self._quota(response_headers)
                if 'partial-results' in response_headers.get('x-github-sso', '').casefold():
                    raise StatsError("SCOPE_UNAVAILABLE", "GitHub reported SSO partial results; organization coverage is incomplete.", 4)
                if status in {401, 403, 404} and self.cache and self._cacheable(url):
                    self.cache.invalidate(cache_key)
                if status == 401:
                    raise StatsError("AUTH_INVALID", "GitHub authentication failed; check the configured credential.", 4)
                if status == 404:
                    raise StatsError("SCOPE_UNAVAILABLE", "GitHub API target is not visible or does not exist.", 4)
                if status in {301, 302, 303, 307, 308}:
                    location = response_headers.get("location", "")
                    destination = self._url(location)
                    # A redirected endpoint never reuses another endpoint's ETag.
                    url, cached = destination, None
                    cache_key = f"schema=1 api={API_VERSION} {url}"
                    retry_reason = "redirect"
                elif status == 304:
                    if not cached:
                        raise StatsError("SCHEMA_INVALID", "GitHub returned 304 without an eligible cached response.")
                    merged = {**cached["headers"], **response_headers}
                    self._validate_links(merged, url)
                    with self._lock:
                        self.metrics["cache_revalidated_total"] += 1
                    self.cache.put(cache_key, {"data": cached["data"], "headers": merged,
                                              "etag": merged.get("etag"), "created_at": self._clock()})
                    return cached["data"], merged
                elif status == 429 or status == 403:
                    message = ""
                    if status == 403:
                        try:
                            parsed = json.loads(body)
                            if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
                                message = parsed["message"].casefold()
                        except (ValueError, UnicodeError, RecursionError):
                            pass
                    is_rate = status == 429 or exhausted or "retry-after" in response_headers or any(
                        word in message for word in ("secondary rate limit", "abuse detection", "api rate limit exceeded"))
                    if not is_rate:
                        code = "AUTH_SSO_REQUIRED" if "x-github-sso" in response_headers else "FORBIDDEN"
                        raise StatsError(code, "GitHub denied access; check read permission and organization SSO authorization.", 4)
                    delay = max(60 * 2 ** (attempt - 1), self._retry_after(response_headers), quota_wait if exhausted else 0)
                    self._cooldown(delay)
                    retry_reason = "rate_limit"
                elif 500 <= status <= 599:
                    self._cooldown(max(2 ** (attempt - 1) + self._jitter(), self._retry_after(response_headers)))
                    retry_reason = "server"
                elif status != 200:
                    raise StatsError("HTTP_ERROR", "GitHub returned an unexpected HTTP status.")
                else:
                    data = self._json(body)
                    self._observe_ids(url, data)
                    self._validate_links(response_headers, url)
                    if self.cache and self._cacheable(url):
                        if self._private_repository_hint(data):
                            self.cache.invalidate(cache_key)
                        else:
                            self.cache.put(cache_key, {"data": data, "headers": response_headers,
                                                      "etag": response_headers.get("etag"), "created_at": self._clock()})
                    return data, response_headers
            except (URLError, TimeoutError, socket.timeout, ConnectionError, OSError, http.client.HTTPException):
                retry_reason = "network"
                self._cooldown(2 ** (attempt - 1) + self._jitter())
                with self._lock:
                    statuses = self.metrics["requests_total"]
                    statuses["network_error"] = statuses.get("network_error", 0) + 1
            finally:
                with self._lock:
                    self.spans.append({"stage": "http", "attempt": attempt, "http_status": status,
                                       "duration_ms": max(0, (self._clock() - start) * 1000)})
            if attempt == 5:
                raise StatsError("RETRIES_EXHAUSTED", "GitHub request failed after five total attempts.", retryable=retry_reason != "redirect")
            with self._lock:
                reasons = self.metrics["retry_total"]
                reasons[retry_reason] = reasons.get(retry_reason, 0) + 1
        raise AssertionError("unreachable")
