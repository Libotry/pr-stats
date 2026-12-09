"""Read-only REST API adaptation; pagination is explicit, validated and bounded."""
from __future__ import annotations

from datetime import datetime, timezone
import re
from urllib.parse import quote, urlsplit, urlunsplit

from .config import repo_name
from .errors import StatsError
from .policy import nonnegative


def timestamp(value: object, field: str = "timestamp") -> datetime:
    if not isinstance(value, str):
        raise StatsError("SCHEMA_INVALID", f"Missing {field}")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError
        return result.astimezone(timezone.utc)
    except ValueError:
        raise StatsError("SCHEMA_INVALID", f"Invalid timezone-aware {field}") from None


def identity(value: object, field: str) -> int:
    parsed = nonnegative(value, field)
    if parsed == 0:
        raise StatsError("SCHEMA_INVALID", f"{field} must be positive")
    return parsed


class GitHubClient:
    def __init__(self, transport):
        self.transport = transport
        self.visibility: dict[str, bool] = {}
        self.private_repo_names: set[str] = set()

    def observe_visibility(self, pr: dict, repo: str) -> None:
        base = pr.get("base")
        metadata = base.get("repo") if isinstance(base, dict) else None
        if repo.lower() in self.visibility and (not isinstance(metadata, dict) or type(metadata.get("private")) is not bool):
            raise StatsError("SCHEMA_INVALID", "PR lacks repository visibility evidence")
        if isinstance(metadata, dict) and metadata.get("private") is True:
            self.private_repo_names.add(repo.lower())
            if self.visibility.get(repo.lower()) is False:
                raise StatsError("REPO_VISIBILITY_CHANGED", "Repository became private during collection; rerun in secure storage")

    def pages(self, path: str, params: dict | None = None, *, max_items: int = 100000):
        initial_path = path
        current = path
        query = {"per_page": 100, **(params or {})}
        seen: set[str] = set()
        count = 0
        while current:
            marker = current + repr(sorted((query or {}).items()))
            if marker in seen:
                raise StatsError("ENUMERATION_INCOMPLETE", "Pagination cycle detected")
            seen.add(marker)
            data, headers = self.transport.get(current, query)
            if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
                raise StatsError("SCHEMA_INVALID", "Expected an API array of objects")
            count += len(data)
            if count > max_items:
                raise StatsError("RESOURCE_LIMIT", "API enumeration exceeds its item budget")
            yield data
            next_url = None
            for item in headers.get("link", "").split(","):
                match = re.match(r'\s*<([^>]+)>;\s*rel="next"', item)
                if match:
                    next_url = match[1]
            if next_url:
                parsed = urlsplit(next_url)
                if (parsed.scheme != "https" or parsed.netloc != "api.github.com" or
                        parsed.path != initial_path or parsed.fragment or parsed.username):
                    raise StatsError("UNSAFE_URL", "Rejected an unexpected pagination URL")
                current = urlunsplit(parsed)
                query = None
            else:
                current = None

    def repository(self, name: str) -> dict:
        name = repo_name(name)
        data, _ = self.transport.get(f"/repos/{name}")
        return self.normalize_repo(data)

    @staticmethod
    def normalize_repo(data: object) -> dict:
        if not isinstance(data, dict) or type(data.get("private")) is not bool:
            raise StatsError("SCHEMA_INVALID", "Invalid repository metadata")
        try:
            name = repo_name(data["full_name"])
        except (KeyError, TypeError, StatsError):
            raise StatsError("SCHEMA_INVALID", "Invalid canonical repository name") from None
        return {"id": identity(data.get("id"), "repository id"), "full_name": name,
                "private": data["private"], "enumeration_status": "unknown"}

    def organization_repositories(self, org: str):
        for page in self.pages(f"/orgs/{quote(org, safe='')}/repos", {"type": "all"}, max_items=100000):
            for data in page:
                yield self.normalize_repo(data)

    def pull_requests(self, repo: str):
        for page in self.pages(f"/repos/{repo}/pulls",
                               {"state": "all", "sort": "created", "direction": "asc"}):
            for pr in page:
                self.observe_visibility(pr, repo)
            yield from page

    def detail(self, repo: str, number: int) -> dict:
        data, _ = self.transport.get(f"/repos/{repo}/pulls/{number}")
        if not isinstance(data, dict):
            raise StatsError("SCHEMA_INVALID", "Invalid PR detail")
        self.observe_visibility(data, repo)
        for field in ("additions", "deletions", "changed_files"):
            nonnegative(data.get(field), field)
        return data

    def files(self, repo: str, number: int) -> list[dict]:
        files = []
        seen = set()
        for page in self.pages(f"/repos/{repo}/pulls/{number}/files", max_items=3000):
            for item in page:
                filename = item.get("filename")
                if not isinstance(filename, str) or not filename or filename in seen:
                    raise StatsError("FILES_INCOMPLETE", "Missing or repeated filename in file pagination")
                seen.add(filename)
                for field in ("additions", "deletions"):
                    nonnegative(item.get(field), field)
                files.append({key: item.get(key) for key in
                              ("filename", "previous_filename", "status", "additions", "deletions", "patch")})
        return files


def version(pr: dict) -> tuple:
    try:
        values = (pr["updated_at"], pr["head"]["sha"], pr["base"]["sha"],
                  pr["changed_files"], pr["additions"], pr["deletions"])
    except (KeyError, TypeError):
        raise StatsError("SCHEMA_INVALID", "Missing PR consistency fields") from None
    if any(not isinstance(v, str) or not v for v in values[:3]):
        raise StatsError("SCHEMA_INVALID", "Invalid PR consistency fields")
    timestamp(values[0], "updated_at")
    return values
