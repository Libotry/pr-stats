"""Validated TOML/CLI configuration and timezone-aware half-open windows."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import fnmatch
from pathlib import Path
import re
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import StatsError

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}\Z")
ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}(?:\[bot\])?\Z")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}\Z")
UTC = timezone.utc


def strings(value: object, name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise StatsError("CONFIG_INVALID", f"{name}: expected a list of non-empty strings", 2)
    return list(dict.fromkeys(v.strip() for v in value))


def repo_name(value: str) -> str:
    parts = value.split("/")
    if (len(parts) != 2 or not NAME.fullmatch(parts[0]) or
            not REPOSITORY.fullmatch(parts[1]) or parts[1] in (".", "..")):
        raise StatsError("CONFIG_INVALID", "Repository must be owner/name, e.g. Libotry/pr-stats", 2)
    return value


def ratio(value: object, name: str, *, positive: bool = False) -> Decimal:
    try:
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result > 1 or (positive and result == 0):
            raise ValueError
        return result
    except (ValueError, InvalidOperation):
        raise StatsError("CONFIG_INVALID", f"{name}: expected {'(0, 1]' if positive else '[0, 1]'}", 2) from None


@dataclass
class Config:
    accounts: list[str] = field(default_factory=list)
    all_accounts: bool = False
    orgs: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)
    base_branches: list[str] = field(default_factory=list)
    repo_branches: dict[str, list[str]] = field(default_factory=dict)
    start: str | None = None
    end: str | None = None
    all_time: bool = False
    timezone: str = "Asia/Shanghai"
    exclude_repo_patterns: list[str] = field(default_factory=lambda: ["*bak", "*dev"])
    output: str = "github_pr_stats.xlsx"
    workers: int = 4
    rate: float = 1.0
    max_wait_seconds: int = 7200
    cache_dir: str = ".cache_github_pr_stats"
    no_cache: bool = False
    refresh: bool = False
    anonymous: bool = False
    overwrite: bool = False
    allow_partial: bool = False
    dedup: bool = True
    threshold: Decimal = Decimal("0.90")
    file_overlap: Decimal = Decimal("0.30")
    min_lines: int = 5
    same_author_only: bool = False
    policy_version: str = "baihe-v1"

    def validate(self) -> Config:
        for key in ("accounts", "orgs", "repos", "base_branches", "exclude_repo_patterns"):
            setattr(self, key, strings(getattr(self, key), key))
        for key in ("all_accounts", "all_time", "no_cache", "refresh", "anonymous", "overwrite",
                    "allow_partial", "dedup", "same_author_only"):
            if type(getattr(self, key)) is not bool:
                raise StatsError("CONFIG_INVALID", f"{key}: expected boolean", 2)
        if not self.accounts and not self.all_accounts:
            raise StatsError("CONFIG_INVALID", "Set --account alice or explicitly --all-accounts", 2)
        if self.accounts and self.all_accounts:
            raise StatsError("CONFIG_INVALID", "--account and --all-accounts are mutually exclusive", 2)
        for name in self.accounts:
            if not ACCOUNT.fullmatch(name):
                raise StatsError("CONFIG_INVALID", "Invalid account login (bot logins may end in [bot])", 2)
        for name in self.orgs:
            if not NAME.fullmatch(name):
                raise StatsError("CONFIG_INVALID", "Invalid organization name", 2)
        self.accounts = list(dict.fromkeys(n.lower() for n in self.accounts))
        self.repos = list(dict.fromkeys(repo_name(n).lower() for n in self.repos))
        if not self.orgs and not self.repos:
            raise StatsError("CONFIG_INVALID", "Set --org example-org or --only-repo owner/name", 2)
        if not isinstance(self.repo_branches, dict):
            raise StatsError("CONFIG_INVALID", "repo_branches must be a table", 2)
        self.repo_branches = {repo_name(k).lower(): strings(v, "repo_branches")
                              for k, v in self.repo_branches.items()}
        if not self.base_branches and (not self.repos or any(not self.repo_branches.get(r) for r in self.repos)):
            raise StatsError("CONFIG_INVALID", "Set --base main (or branches for every explicit repository)", 2)
        for branch in self.base_branches + [b for values in self.repo_branches.values() for b in values]:
            if any(ord(c) < 32 for c in branch):
                raise StatsError("CONFIG_INVALID", "Branch names must not contain controls", 2)
        if self.policy_version != "baihe-v1":
            raise StatsError("POLICY_INVALID", "Only policy_version=baihe-v1 is supported", 2)
        self.threshold = ratio(self.threshold, "similarity.threshold")
        self.file_overlap = ratio(self.file_overlap, "similarity.file_overlap", positive=True)
        for key, low, high in (("workers", 1, 16), ("min_lines", 1, 1000000),
                               ("max_wait_seconds", 0, 604800)):
            value = getattr(self, key)
            if type(value) is not int or not low <= value <= high:
                raise StatsError("CONFIG_INVALID", f"{key}: expected integer {low}..{high}", 2)
        try:
            r = Decimal(str(self.rate))
            if not r.is_finite() or not 0 < r <= 10:
                raise ValueError
            self.rate = float(r)
        except (InvalidOperation, ValueError):
            raise StatsError("CONFIG_INVALID", "rate must be greater than 0 and at most 10", 2) from None
        if self.no_cache and self.refresh:
            raise StatsError("CONFIG_INVALID", "--no-cache and --refresh are mutually exclusive", 2)
        if not isinstance(self.output, str) or Path(self.output).suffix.lower() != ".xlsx":
            raise StatsError("CONFIG_INVALID", "output must end with .xlsx", 2)
        if not isinstance(self.cache_dir, str) or not self.cache_dir:
            raise StatsError("CONFIG_INVALID", "cache_dir must be a nonempty path", 2)
        self.window()
        return self

    def window(self, observed_at: datetime | None = None) -> tuple[datetime | None, datetime]:
        try:
            tz = ZoneInfo(self.timezone)
            upper = observed_at or datetime.now(UTC)
            if self.all_time:
                if self.start or self.end:
                    raise ValueError("--all-time cannot be combined with dates")
                return None, upper
            if not self.start or not self.end:
                raise ValueError("Set both --start and --end (YYYY-MM-DD), or --all-time")
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.start) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.end):
                raise ValueError("Dates must use YYYY-MM-DD")
            start, end = date.fromisoformat(self.start), date.fromisoformat(self.end)
            if start > end:
                raise ValueError("start must not be after end")
            lower = datetime.combine(start, time.min, tzinfo=tz).astimezone(UTC)
            exclusive = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz).astimezone(UTC)
            return lower, min(exclusive, upper)
        except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError) as exc:
            raise StatsError("CONFIG_INVALID", f"Date/timezone configuration: {exc}", 2) from None

    def excluded(self, repo: str) -> bool:
        return any(fnmatch.fnmatchcase(s.lower(), p.lower())
                   for p in self.exclude_repo_patterns for s in (repo, repo.rsplit("/", 1)[-1]))

    def branches(self, repo: str) -> list[str]:
        return self.repo_branches.get(repo.lower(), self.base_branches)

    def public_spec(self, observed_at: datetime) -> dict:
        spec = asdict(self)
        spec["threshold"] = str(self.threshold)
        spec["file_overlap"] = str(self.file_overlap)
        start, end = self.window(observed_at)
        spec["window"] = {"start": start.isoformat() if start else None, "end": end.isoformat()}
        return spec


def load_config(args: argparse.Namespace) -> Config:
    raw: dict = {}
    if getattr(args, "config", None):
        try:
            with Path(args.config).open("rb") as stream:
                raw = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError):
            raise StatsError("CONFIG_INVALID", "Cannot read/parse TOML configuration", 2) from None
    if raw.pop("schema_version", 1) != 1:
        raise StatsError("CONFIG_INVALID", "Unsupported configuration schema_version", 2)
    sim = raw.pop("similarity", {})
    if not isinstance(sim, dict):
        raise StatsError("CONFIG_INVALID", "similarity must be a TOML table", 2)
    mapping = {"enabled": "dedup", "threshold": "threshold", "file_overlap": "file_overlap",
               "min_lines": "min_lines", "same_author_only": "same_author_only"}
    for key, value in sim.items():
        if key not in mapping:
            raise StatsError("CONFIG_INVALID", f"Unknown similarity option: {key}", 2)
        raw[mapping[key]] = value
    mode = raw.pop("cache_mode", "auto")
    if mode not in ("auto", "off", "refresh"):
        raise StatsError("CONFIG_INVALID", "cache_mode must be auto/off/refresh", 2)
    if mode != "auto":
        raw["no_cache" if mode == "off" else "refresh"] = True
    valid = Config.__dataclass_fields__
    unknown = set(raw) - set(valid)
    if unknown:
        raise StatsError("CONFIG_INVALID", f"Unknown config fields: {', '.join(sorted(unknown))}", 2)
    for key in valid:
        value = getattr(args, key, None)
        if value is not None:
            raw[key] = value
    return Config(**raw).validate()


CONFIG_TEMPLATE = '''schema_version = 1
accounts = ["YOUR_GITHUB_LOGIN"]
orgs = []
repos = ["Libotry/pr-stats"]
base_branches = ["main"]
start = "2026-01-01"
end = "2026-12-31"
timezone = "Asia/Shanghai"
exclude_repo_patterns = ["*bak", "*dev"]
output = "github_pr_stats.xlsx"
policy_version = "baihe-v1"
workers = 4
rate = 1.0
max_wait_seconds = 7200
cache_mode = "auto"

[similarity]
enabled = true
threshold = "0.90"
file_overlap = "0.30"
min_lines = 5
same_author_only = false

# Optional per-repository exact base refs:
# [repo_branches]
# "Libotry/pr-stats" = ["main"]
'''
