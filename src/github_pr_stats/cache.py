"""Public-response-only JSON cache with an OS-held, crash-released lock.

Usage: ``with ResponseCache(directory, principal) as cache: ...``. The caller must
only put known public API contents. Transport additionally enforces an explicit
public-repository allowlist. Every cache hit still requires online revalidation.
``principal`` may be a credential: only a locally keyed HMAC is persisted.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import time

from .errors import StatsError
from .security import validate_output_directory

SCHEMA_VERSION = 1
TTL_SECONDS = 86400
MAX_BYTES = 2 * 1024 ** 3
MAX_ENTRY_BYTES = 32 * 1024 ** 2
_CACHE_NAME = re.compile(r"v1-[0-9a-f]{64}-[0-9a-f]{64}\.json(?:\.corrupt)?\Z")
_SAFE_HEADERS = {"etag", "last-modified", "link", "content-type", "x-ratelimit-limit",
                 "x-ratelimit-remaining", "x-ratelimit-reset", "x-ratelimit-resource"}


def _encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("utf-8")


class ResponseCache:
    def __init__(self, directory: Path, principal: str, *, clock=time.time,
                 ttl_seconds: float = TTL_SECONDS, max_bytes: int = MAX_BYTES):
        self.directory = Path(directory)
        self._principal = principal
        self._clock = clock
        self.ttl_seconds = min(float(ttl_seconds), TTL_SECONDS)
        self.max_bytes = min(int(max_bytes), MAX_BYTES)
        if not math.isfinite(self.ttl_seconds) or self.ttl_seconds <= 0 or self.max_bytes <= 0:
            raise StatsError("CACHE_INVALID", "Cache TTL and byte budget must be positive.", 2)
        self._file = None
        self._namespace = None
        self._mutex = threading.RLock()

    def __enter__(self):
        with self._mutex:
            if self._file is not None:
                raise StatsError("CACHE_BUSY", "Cache context is already open.", 2)
            # Validate existing ancestors before creating a dedicated public cache directory.
            if not self.directory.exists():
                parent = self.directory.absolute().parent
                while not parent.exists():
                    parent = parent.parent
                validate_output_directory(parent)
                # This cache is public-only. Windows inherits the validated parent
                # ACL (mkdir(0700) can discard sandbox SIDs); POSIX remains 0700.
                self.directory.mkdir(mode=0o777 if os.name == 'nt' else 0o700, parents=True, exist_ok=True)
            self.directory = validate_output_directory(self.directory)
            lock = self.directory / ".github-pr-stats.lock"
            if lock.is_symlink():
                raise StatsError("CACHE_INVALID", "Cache lock must not be a symbolic link.", 2)
            self._file = open(lock, "a+b")
            try:
                if os.name == "nt":
                    import msvcrt
                    self._file.seek(0, os.SEEK_END)
                    if self._file.tell() == 0:
                        self._file.write(b"\0")
                        self._file.flush()
                    self._file.seek(0)
                    msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self._file.close()
                self._file = None
                raise StatsError("CACHE_BUSY", "Another process holds the cache OS lock.", 2) from None
            try:
                marker = self.directory / ".github-pr-stats-cache-v1"
                if marker.is_symlink():
                    raise StatsError("CACHE_INVALID", "Cache marker must not be a symbolic link.", 2)
                if marker.exists() and (marker.stat().st_size > 100 or marker.read_bytes() != b"github-pr-stats public cache schema=1\n"):
                    raise StatsError("CACHE_INVALID", "Cache ownership marker is invalid.", 2)
                if not marker.exists():
                    self._atomic(marker, b"github-pr-stats public cache schema=1\n")
                keypath = self.directory / ".namespace-key"
                if keypath.is_symlink():
                    raise StatsError("CACHE_INVALID", "Cache namespace key must not be a symbolic link.", 2)
                if not keypath.exists():
                    self._atomic(keypath, os.urandom(32))
                if keypath.stat().st_size != 32:
                    raise StatsError("CACHE_INVALID", "Cache namespace key is invalid.", 2)
                key = keypath.read_bytes()
                if len(key) != 32:
                    raise StatsError("CACHE_INVALID", "Cache namespace key is invalid.", 2)
                if self._namespace is None:
                    self._namespace = hmac.new(key, self._principal.encode("utf-8"), hashlib.sha256).hexdigest()
                self._principal = ""  # Do not retain a duplicate credential in the cache object.
                self._prune()
                return self
            except BaseException:
                self.__exit__(None, None, None)
                raise

    def __exit__(self, exc_type, exc, tb):
        with self._mutex:
            if self._file is not None:
                try:
                    if os.name == "nt":
                        import msvcrt
                        self._file.seek(0)
                        msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
                finally:
                    self._file.close()
                    self._file = None
        return False

    def _path(self, key: str) -> Path:
        if self._file is None or self._namespace is None:
            raise StatsError("CACHE_NOT_OPEN", "Use ResponseCache inside its context manager.", 2)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / f"v1-{self._namespace}-{digest}.json"

    def get(self, key: str) -> dict | None:
        with self._mutex:
            path = self._path(key)
            if not path.exists():
                return None
            try:
                if path.is_symlink() or path.stat().st_size > MAX_ENTRY_BYTES + 65536:
                    raise ValueError
                payload = json.loads(path.read_bytes())
                entry = payload["entry"]
                if (payload["schema"] != SCHEMA_VERSION
                        or not hmac.compare_digest(payload["hash"], hashlib.sha256(_encode(entry)).hexdigest())
                        or not self._valid(entry)):
                    raise ValueError
                age = self._clock() - entry["created_at"]
                if age < 0 or age >= self.ttl_seconds:
                    path.unlink()
                    return None
                os.utime(path, (self._clock(), self._clock()))  # LRU, independent of entry TTL.
                return entry
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                if not path.is_symlink():
                    try:
                        path.replace(path.with_suffix(".json.corrupt"))
                    except OSError:
                        pass
                return None

    @staticmethod
    def _valid(entry: object) -> bool:
        return (isinstance(entry, dict) and isinstance(entry.get("data"), (dict, list))
                and isinstance(entry.get("headers"), dict)
                and all(isinstance(k, str) and isinstance(v, str) and k in _SAFE_HEADERS
                        and len(v) <= 65536 and not any(ord(c) < 32 or ord(c) == 127 for c in v)
                        for k, v in entry["headers"].items())
                and (entry.get("etag") is None or (isinstance(entry["etag"], str)
                     and len(entry["etag"]) <= 8192 and not any(ord(c) < 32 or ord(c) == 127 for c in entry["etag"])))
                and isinstance(entry.get("created_at"), (int, float))
                and not isinstance(entry["created_at"], bool) and math.isfinite(entry["created_at"]))

    def put(self, key: str, entry: dict) -> None:
        with self._mutex:
            path = self._path(key)
            try:
                clean = {"data": entry["data"],
                         "headers": {str(k).lower(): str(v) for k, v in entry["headers"].items()
                                     if str(k).lower() in _SAFE_HEADERS},
                         "etag": entry.get("etag"), "created_at": entry["created_at"]}
                if not self._valid(clean):
                    raise ValueError
                encoded = _encode({"schema": SCHEMA_VERSION, "entry": clean,
                                   "hash": hashlib.sha256(_encode(clean)).hexdigest()})
                if len(encoded) > MAX_ENTRY_BYTES or len(encoded) > self.max_bytes:
                    return
                self._atomic(path, encoded)
                self._prune()
            except (KeyError, TypeError, ValueError, RecursionError):
                raise StatsError("CACHE_INVALID", "Cache entry must contain structured JSON, headers, etag and created_at.", 2) from None
            except OSError:
                raise StatsError("CACHE_IO", "Could not atomically store the public response cache.", 5) from None

    def invalidate(self, key: str) -> None:
        with self._mutex:
            path = self._path(key)
            if path.is_symlink():
                raise StatsError("CACHE_INVALID", "Cache entry must not be a symbolic link.", 2)
            path.unlink(missing_ok=True)

    def _atomic(self, path: Path, data: bytes) -> None:
        if path.parent != self.directory or path.is_symlink():
            raise StatsError("CACHE_INVALID", "Unsafe cache target.", 2)
        fd, name = tempfile.mkstemp(prefix=".pr-stats-", dir=self.directory)
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                os.chmod(temp, 0o600)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
            os.utime(path, (self._clock(), self._clock()))
        finally:
            temp.unlink(missing_ok=True)

    def _prune(self) -> None:
        # Only delete our recognizable digest entries, under this validated directory.
        entries = []
        for path in self.directory.iterdir():
            if _CACHE_NAME.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                info = path.stat()
                if self._clock() - info.st_mtime >= self.ttl_seconds:
                    path.unlink(missing_ok=True)
                else:
                    entries.append((info.st_mtime, info.st_size, path))
        metadata = sum((self.directory / name).stat().st_size for name in
                       ('.github-pr-stats.lock', '.github-pr-stats-cache-v1', '.namespace-key'))
        total = metadata + sum(size for _, size, _ in entries)
        for _, size, path in sorted(entries):
            if total <= self.max_bytes:
                break
            path.unlink(missing_ok=True)
            total -= size
