"""Collection orchestration; missing data is not zero and flags never deduct LOC."""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from datetime import datetime, timezone
import hashlib
import json
import os
import time
import uuid

from .config import Config
from .errors import StatsError
from .github import GitHubClient, identity, timestamp, version
from .policy import aggregate
from .similarity import build_signature, compare


def bounded_map(function, values, workers: int):
    """At most 2*workers submitted tasks, including active calls. Drain on cancel."""
    iterator = iter(values)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        pending = set()
        for _ in range(workers * 2):
            value = next(iterator, None)
            if value is None:
                break
            pending.add(executor.submit(function, value))
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                yield future.result()
                value = next(iterator, None)
                if value is not None:
                    pending.add(executor.submit(function, value))


def resource_check() -> int:
    """Peak RSS safety guard, not a promise of total virtual-address-space bounds."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class Memory(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                    (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetCurrentProcess.restype = wintypes.HANDLE
            memory = Memory()
            memory.cb = ctypes.sizeof(memory)
            get_info = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
            get_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD)
            get_info.restype = wintypes.BOOL
            ok = get_info(kernel.GetCurrentProcess(), ctypes.byref(memory), memory.cb)
            rss = memory.PeakWorkingSetSize if ok else 0
        else:
            import resource
            import sys
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    except (ImportError, AttributeError, OSError):
        rss = 0
    if rss > 1536 * 1024 * 1024:
        raise StatsError("RESOURCE_LIMIT", "Process exceeds the 1.5 GiB RSS safety budget")
    return rss


def matches(pr: dict, config: Config, repo: dict, start, end) -> bool:
    if not pr.get("merged_at"):
        return False
    merged = timestamp(pr["merged_at"], "merged_at")
    if (start is not None and merged < start) or merged >= end:
        return False
    base = pr.get("base")
    user = pr.get("user")
    if not isinstance(base, dict) or not isinstance(base.get("ref"), str):
        raise StatsError("SCHEMA_INVALID", "PR base branch is missing")
    if base["ref"] not in config.branches(repo["full_name"]):
        return False
    if user is not None and not isinstance(user, dict):
        raise StatsError("SCHEMA_INVALID", "Invalid PR author")
    if config.all_accounts:
        return True
    return ((user or {}).get("login") or "").lower() in config.accounts


def record(pr: dict, repo: dict) -> dict:
    user = pr.get("user") or {}
    number = identity(pr.get("number"), "PR number")
    merged = timestamp(pr.get("merged_at"), "merged_at")
    login = user.get("login") or f"unknown:{user.get('id', 'deleted')}"
    return {"repo_id": repo["id"], "repo": repo["full_name"], "number": number,
            "title": str(pr.get("title") or ""), "url": f"https://github.com/{repo['full_name']}/pull/{number}",
            "author_id": user.get("id"), "author_login": login,
            "base_ref": pr["base"]["ref"], "merged_at": merged.isoformat(),
            "additions": None, "deletions": None, "weighted_additions": None,
            "breakdown": None, "file_count": None, "files_status": "unknown",
            "patch_status": "unknown", "similarity_status": "unknown", "reason_codes": []}


def collect_one(client: GitHubClient, repo: dict, candidate: dict, config: Config, start, end) -> tuple:
    rec = record(candidate, repo)
    try:
        for attempt in range(2):
            before = client.detail(repo["full_name"], rec["number"])
            if not matches(before, config, repo, start, end):
                raise StatsError("PR_CHANGED", "Previously matched PR no longer satisfies the scope")
            rec = record(before, repo)
            rec.update(additions=before["additions"], deletions=before["deletions"])
            previous_version = version(before)
            # Oversized PR cannot be fully classified via this endpoint.
            if before["changed_files"] > 3000:
                raise StatsError("FILES_INCOMPLETE", "PR exceeds the GitHub 3000-file endpoint limit")
            began = time.monotonic()
            wait_counter = getattr(client.transport, "thread_wait_seconds", lambda: 0.0)
            waited_before = wait_counter()
            files = client.files(repo["full_name"], rec["number"])
            after = client.detail(repo["full_name"], rec["number"])
            if time.monotonic() - began - (wait_counter() - waited_before) > 120:
                raise StatsError("TASK_TIMEOUT", "PR file collection exceeded its active-time budget")
            if previous_version != version(after):
                if attempt == 0:
                    continue
                raise StatsError("PR_CHANGED", "PR changed during both collection attempts")
            if not matches(after, config, repo, start, end):
                raise StatsError("PR_CHANGED", "PR qualification changed during file collection")
            totals = aggregate(files)
            if len(files) != before["changed_files"]:
                raise StatsError("FILES_INCOMPLETE", "File count differs from PR changed_files")
            if (totals["additions"], totals["deletions"]) != (before["additions"], before["deletions"]):
                raise StatsError("COUNTS_MISMATCH", "File counters disagree with PR detail")
            rec.update(totals, files_status="complete", updated_at=before["updated_at"],
                       head_sha=before["head"]["sha"], base_sha=before["base"]["sha"])
            return rec, files, None
    except StatsError as exc:
        rec["reason_codes"].append(exc.code)
        return rec, [], exc.issue("files", repo=repo["full_name"], pr_number=rec["number"])
    raise AssertionError("unreachable")


class RunOrchestrator:
    def __init__(self, client: GitHubClient, progress=None):
        self.client = client
        self.progress = progress or (lambda *a, **k: None)

    def run(self, config: Config, *, observed_at: datetime | None = None) -> dict:
        began = time.monotonic()
        observed = observed_at or datetime.now(timezone.utc)
        start, end = config.window(observed)
        run_id = str(uuid.uuid4())
        result = {"schema_version": 1, "run_id": run_id, "policy_version": config.policy_version,
                  "created_at": observed.isoformat(), "complete": True, "private": False,
                  "spec": config.public_spec(observed), "repositories": [], "pr_stats": [],
                  "file_changes": [], "pairs": [], "issues": [], "metrics": {}, "traces": []}
        spec_json = json.dumps(result["spec"], sort_keys=True).encode()
        result["spec"]["scope_hash"] = hashlib.sha256(spec_json).hexdigest()
        result["spec"]["visibility"] = "public-only" if config.anonymous else "credential-visible-only"
        self.progress("discovery", run_id=run_id)
        repos: dict[int, dict] = {}
        excluded = []
        if config.repos:
            found = [self.client.repository(name) for name in config.repos]
        else:
            found = []
            for org in config.orgs:
                found.extend(self.client.organization_repositories(org))
        for repo in found:
            if config.excluded(repo["full_name"]):
                excluded.append(repo["full_name"])
            else:
                repos[repo["id"]] = repo
        if len(repos) > 200:
            raise StatsError("RESOURCE_LIMIT", "Scope exceeds 200 repositories; split the run")
        result["repositories"] = sorted(repos.values(), key=lambda r: r["full_name"].lower())
        # Excluded private names are still sensitive metadata in the manifest.
        result["private"] = any(r["private"] for r in found)
        result["spec"]["excluded_repositories"] = sorted(set(excluded))
        self.client.visibility = {r["full_name"].lower(): r["private"] for r in repos.values()}
        # Never persist private metadata or patches in the shared response cache.
        if hasattr(self.client.transport, "public_repo_paths"):
            self.client.transport.public_repo_paths = {r["full_name"].lower() for r in repos.values() if not r["private"]}
        if result["private"]:
            from pathlib import Path
            from .security import StorageGuard
            StorageGuard.require(Path(config.output).absolute().parent, private=True)
        self.progress("enumeration", repository_count=len(repos))

        def enumerate_repo(repo):
            items, issues, seen = [], [], set()
            repo["collection_started_at"] = datetime.now(timezone.utc).isoformat()
            try:
                for pr in self.client.pull_requests(repo["full_name"]):
                    number = identity(pr.get("number"), "PR number")
                    if number in seen:
                        raise StatsError("ENUMERATION_INCOMPLETE", "Repeated PR in pagination; scope may have drifted")
                    seen.add(number)
                    created = timestamp(pr.get("created_at"), "created_at")
                    if created >= observed:
                        continue
                    if matches(pr, config, repo, start, end):
                        items.append(pr)
                        if len(items) > 20000:
                            raise StatsError("RESOURCE_LIMIT", "More than 20000 matched PRs; split the scope")
                repo["enumeration_status"] = "complete"
            except StatsError as exc:
                repo["enumeration_status"] = "partial"
                issues.append(exc.issue("enumeration", repo=repo["full_name"]))
            return repo, items, issues

        enumerated = list(bounded_map(enumerate_repo, result["repositories"], config.workers))
        if sum(len(items) for _, items, _ in enumerated) > 20000:
            raise StatsError("RESOURCE_LIMIT", "More than 20000 matched PRs; split the scope")
        metrics = {"candidate_pairs": 0, "compared_pairs": 0, "peak_rss_bytes": 0}
        salt = os.urandom(32)
        for repo, candidates, issues in sorted(enumerated, key=lambda item: item[0]["full_name"].lower()):
            result["issues"].extend(issues)
            records_and_files = []
            possible_partners = defaultdict(int)
            for candidate in candidates:
                user = candidate.get("user") or {}
                author = (user.get("id") or user.get("login") or "unknown:deleted") if config.same_author_only else None
                possible_partners[author] += 1
            self.progress("files", repo_id=repo["id"], matched_pr_count=len(candidates))
            for rec, files, issue in bounded_map(
                    lambda pr: collect_one(self.client, repo, pr, config, start, end), candidates, config.workers):
                result["pr_stats"].append(rec)
                if issue:
                    result["issues"].append(issue)
                result["file_changes"].extend({"repo_id": repo["id"], "pr_number": rec["number"],
                                               **{k: v for k, v in f.items() if k != "patch"}} for f in files)
                # Build hashes now, release patch strings before collecting the next PR.
                signature = None
                author = (rec["author_id"] or rec["author_login"]) if config.same_author_only else None
                if (config.dedup and possible_partners[author] >= 2 and
                        rec["files_status"] == "complete" and rec["additions"] >= config.min_lines):
                    try:
                        signature = build_signature(files, salt)
                        rec["patch_status"] = "complete"
                    except StatsError as exc:
                        signature = exc
                records_and_files.append((rec, signature))
                metrics["peak_rss_bytes"] = max(metrics["peak_rss_bytes"], resource_check())
            # Missing files (or even missing detail counters) do not prove that
            # the failed PR could not be a comparison partner for a known PR.
            eligible = [(r, s) for r, s in records_and_files if r["additions"] is None or
                        r["additions"] >= config.min_lines]
            grouped = defaultdict(int)
            unknown_group = defaultdict(bool)
            for rec, sig in eligible:
                group = (rec["author_id"] or rec["author_login"]) if config.same_author_only else None
                grouped[group] += 1
                unknown_group[group] |= rec["files_status"] != "complete" or isinstance(sig, StatsError)
            signatures = []
            for rec, signature in records_and_files:
                group = rec["author_id"] or rec["author_login"] if config.same_author_only else None
                if not config.dedup:
                    rec["similarity_status"] = rec["patch_status"] = "disabled"
                elif rec["files_status"] != "complete":
                    rec["similarity_status"] = "unknown"
                elif rec["additions"] < config.min_lines or grouped[group] < 2:
                    rec["similarity_status"] = rec["patch_status"] = "skipped"
                elif signature is None or isinstance(signature, StatsError):
                    if signature is None:
                        signature = StatsError("PR_CHANGED", "Comparison eligibility changed during collection")
                    rec["similarity_status"] = rec["patch_status"] = "unknown"
                    rec["reason_codes"].append(signature.code)
                    result["issues"].append(signature.issue("similarity", repo=rec["repo"], pr_number=rec["number"]))
                else:
                    rec["similarity_status"] = "partial" if unknown_group[group] else "complete"
                    signatures.append((rec, signature))
            try:
                pairs, counts = compare(signatures, threshold=config.threshold, file_overlap=config.file_overlap,
                                        same_author_only=config.same_author_only)
                result["pairs"].extend(pairs)
                for key, value in counts.items():
                    metrics[key] += value
            except StatsError as exc:
                result["issues"].append(exc.issue("similarity", repo=repo["full_name"]))
                for rec, _ in signatures:
                    rec["similarity_status"] = "unknown"
                    rec["reason_codes"].append(exc.code)
            repo["collection_finished_at"] = datetime.now(timezone.utc).isoformat()
        if self.client.private_repo_names:
            result["private"] = True
            for repo in result["repositories"]:
                if repo["full_name"].lower() in self.client.private_repo_names:
                    repo["private"] = True
        result["pr_stats"].sort(key=lambda r: (r["repo"].lower(), r["number"]))
        result["file_changes"].sort(key=lambda f: (f["repo_id"], f["pr_number"], f["filename"]))
        result["issues"].sort(key=lambda i: (i.get("repo", ""), i.get("pr_number", 0), i["code"]))
        result["pairs"].sort(key=lambda p: (p["repo"], p["pr_a"], p["pr_b"]))
        result["complete"] = not result["issues"]
        metrics.update(matched_pr_count=len(result["pr_stats"]),
                       files_complete_pr_count=sum(r["files_status"] == "complete" for r in result["pr_stats"]),
                       patch_complete_pr_count=sum(r["patch_status"] == "complete" for r in result["pr_stats"]),
                       run_duration_seconds=round(time.monotonic() - began, 6))
        transport_metrics = getattr(self.client.transport, "metrics", {})
        result["metrics"] = {**transport_metrics, **metrics}
        result["traces"] = getattr(self.client.transport, "spans", [])
        return result
