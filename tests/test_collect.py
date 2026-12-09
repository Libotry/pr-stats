from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import unittest

from github_pr_stats.collect import RunOrchestrator
from github_pr_stats.config import Config
from github_pr_stats.errors import StatsError
from github_pr_stats.github import GitHubClient

from test_core import file_change, fixture_files

OBSERVED = datetime(2027, 1, 1, tzinfo=timezone.utc)


def pr(number=1, *, author="Alice", merged="2026-02-01T00:00:00Z", base="main", files=None):
    files = fixture_files() if files is None else files
    return {"number": number, "created_at": "2024-01-01T00:00:00Z", "merged_at": merged,
            "updated_at": "2026-02-01T00:00:00Z", "user": {"id": 42, "login": author},
            "base": {"ref": base, "sha": "a" * 40, "repo": {"id": 1, "private": False}}, "head": {"sha": "b" * 40},
            "title": "Example", "changed_files": len(files),
            "additions": sum(f["additions"] for f in files), "deletions": sum(f["deletions"] for f in files)}


class FakeTransport:
    def __init__(self, prs=None, files=None, page_size=100):
        self.prs = prs if prs is not None else [pr()]
        self.file_rows = files if files is not None else fixture_files()
        self.page_size = page_size
        self.requests = []
        self.public_repo_paths = set()
        self.metrics = {}
        self.spans = []
        self.changed = False
        self.broken = None

    def get(self, path, params=None):
        from urllib.parse import urlsplit, parse_qs
        original = path
        if path.startswith("https://"):
            split = urlsplit(path)
            path = split.path
            params = {k: v[0] for k, v in parse_qs(split.query).items()}
        params = params or {}
        self.requests.append((original, deepcopy(params)))
        if self.broken and self.broken in path:
            raise StatsError("NETWORK_ERROR", "Injected failure")
        if path == "/repos/example/project":
            return {"id": 1, "full_name": "example/project", "private": False}, {}
        if path == "/orgs/example/repos":
            return [{"id": 1, "full_name": "example/project", "private": False}], {}
        if path == "/repos/example/project/pulls":
            # Strict negative contract: reject parameters copied from GitCode.
            if set(params) - {"state", "sort", "direction", "per_page", "page"}:
                raise AssertionError("Unsupported query parameter")
            if params.get("state") not in ("all", None):
                raise AssertionError("state=merged is not a GitHub parameter")
            rows = self.prs
        elif path.endswith("/files"):
            rows = self.file_rows
        else:
            number = int(path.rsplit("/", 1)[1])
            data = deepcopy(next(p for p in self.prs if p["number"] == number))
            if self.changed:
                data["head"]["sha"] = str(len(self.requests)) * 40
            return data, {}
        page = int(params.get("page", 1))
        result = deepcopy(rows[(page - 1) * self.page_size:page * self.page_size])
        headers = {}
        if page * self.page_size < len(rows):
            headers["link"] = f'<https://api.github.com{path}?per_page=100&page={page + 1}>; rel="next"'
        return result, headers


def run(transport, **options):
    conf = Config(accounts=["alice"], repos=["example/project"], base_branches=["main"],
                  start="2026-01-01", end="2026-12-31", **options).validate()
    return RunOrchestrator(GitHubClient(transport)).run(conf, observed_at=OBSERVED)


class CollectionTests(unittest.TestCase):
    def test_f1_end_to_end_early_created_late_merged(self):
        transport = FakeTransport()
        result = run(transport)
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["pr_stats"]), 1)
        stat = result["pr_stats"][0]
        self.assertEqual(Decimal(stat["weighted_additions"]), 132)
        self.assertEqual(stat["similarity_status"], "skipped")
        self.assertEqual(result["metrics"]["matched_pr_count"], 1)
        self.assertEqual(len(result["file_changes"]), 6)
        self.assertTrue(all("patch" not in f for f in result["file_changes"]))
        self.assertEqual(transport.public_repo_paths, {"example/project"})

    def test_boundaries_author_base_and_unmerged(self):
        prs = [pr(1, merged="2025-12-31T16:00:00Z"),
               pr(2, merged="2026-12-31T15:59:59.999999Z"),
               pr(3, merged="2026-12-31T16:00:00Z"), pr(4, author="bob"),
               pr(5, base="release"), pr(6, merged=None)]
        result = run(FakeTransport(prs=prs, page_size=1), dedup=False)
        self.assertEqual([r["number"] for r in result["pr_stats"]], [1, 2])
        self.assertTrue(result["complete"])

    def test_similarity_marks_without_subtraction(self):
        files = [file_change("a.py", 19)]
        result = run(FakeTransport([pr(1, files=files), pr(2, files=files)], files))
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["pairs"]), 1)
        self.assertEqual(sum(Decimal(r["weighted_additions"]) for r in result["pr_stats"]), 38)
        self.assertEqual(result["metrics"]["matched_pr_count"], 2)

    def test_missing_patch_unknown_but_weight_kept(self):
        files = fixture_files()
        files[0]["patch"] = None
        transport = FakeTransport([pr(1), pr(2)], files)
        result = run(transport)
        self.assertFalse(result["complete"])
        self.assertEqual([r["similarity_status"] for r in result["pr_stats"]], ["unknown", "unknown"])
        self.assertEqual([Decimal(r["weighted_additions"]) for r in result["pr_stats"]], [132, 132])
        self.assertTrue(run(transport, dedup=False)["complete"])

    def test_missing_patch_ineligible_does_not_fail(self):
        files = [file_change("a.py", 4)]
        files[0]["patch"] = None
        result = run(FakeTransport([pr(1, files=files), pr(2, files=files)], files))
        self.assertTrue(result["complete"])
        self.assertEqual([r["similarity_status"] for r in result["pr_stats"]], ["skipped", "skipped"])

    def test_bad_files_not_counted_as_zero(self):
        result = run(FakeTransport(files=fixture_files()[:3]))
        self.assertFalse(result["complete"])
        stat = result["pr_stats"][0]
        self.assertIsNone(stat["weighted_additions"])
        self.assertEqual(stat["additions"], 300)
        self.assertEqual(result["issues"][0]["code"], "FILES_INCOMPLETE")
        huge = pr()
        huge["changed_files"] = 3001
        result = run(FakeTransport([huge]))
        self.assertEqual(result["issues"][0]["code"], "FILES_INCOMPLETE")

    def test_sha_changes_twice(self):
        transport = FakeTransport()
        transport.changed = True
        result = run(transport)
        self.assertEqual(result["issues"][0]["code"], "PR_CHANGED")
        self.assertIsNone(result["pr_stats"][0]["weighted_additions"])
        self.assertEqual(sum(path.endswith("/files") for path, _ in transport.requests), 2)

    def test_duplicate_page_and_network_failure(self):
        result = run(FakeTransport([pr(1), pr(1)], page_size=1), dedup=False)
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["pr_stats"]), 1)
        self.assertEqual(result["issues"][0]["code"], "ENUMERATION_INCOMPLETE")
        transport = FakeTransport()
        transport.broken = "/files"
        result = run(transport)
        self.assertFalse(result["complete"])
        self.assertIsNone(result["pr_stats"][0]["weighted_additions"])

    def test_scope_override_dedup_and_zero(self):
        transport = FakeTransport(prs=[])
        conf = Config(accounts=["alice"], orgs=["unused"], repos=["example/project", "EXAMPLE/project"],
                      base_branches=["main"], all_time=True).validate()
        result = RunOrchestrator(GitHubClient(transport)).run(conf, observed_at=OBSERVED)
        self.assertTrue(result["complete"])
        self.assertEqual(result["pr_stats"], [])
        self.assertEqual(len(result["repositories"]), 1)
        self.assertFalse(any("/orgs/" in path for path, _ in transport.requests))

    def test_failed_partner_keeps_comparison_coverage_partial(self):
        files = [file_change("a.py", 19)]
        class FailedPartner(FakeTransport):
            def get(self, path, params=None):
                if path.endswith("/2/files"):
                    raise StatsError("NETWORK_ERROR", "Injected failure")
                return super().get(path, params)
        result = run(FailedPartner([pr(1, files=files), pr(2, files=files)], files))
        self.assertFalse(result["complete"])
        self.assertEqual(result["pr_stats"][0]["similarity_status"], "partial")
        self.assertEqual(result["pr_stats"][1]["similarity_status"], "unknown")
        self.assertEqual(result["pairs"], [])

    def test_excluded_private_names_still_require_secure_output(self):
        from unittest.mock import patch
        class PrivateDiscovery(FakeTransport):
            def get(self, path, params=None):
                if path == "/orgs/example/repos":
                    return [{"id": 99, "full_name": "example/secretdev", "private": True}], {}
                return super().get(path, params)
        conf = Config(accounts=["alice"], orgs=["example"], base_branches=["main"], all_time=True).validate()
        with patch("github_pr_stats.security.StorageGuard.require", side_effect=StatsError("SECURE_STORAGE_REQUIRED", "test", 4)) as guard:
            with self.assertRaises(StatsError):
                RunOrchestrator(GitHubClient(PrivateDiscovery())).run(conf, observed_at=OBSERVED)
            self.assertTrue(guard.call_args.kwargs["private"])

    def test_public_to_private_visibility_drift_never_yields_new_content(self):
        class VisibilityDrift(FakeTransport):
            def get(self, path, params=None):
                value, headers = super().get(path, params)
                if isinstance(value, dict) and "number" in value:
                    value["base"]["repo"]["private"] = True
                    value["title"] = "PRIVATE NEW TITLE"
                return value, headers
        result = run(VisibilityDrift())
        self.assertTrue(result["private"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["issues"][0]["code"], "REPO_VISIBILITY_CHANGED")
        self.assertEqual(result["file_changes"], [])
        self.assertNotIn("PRIVATE NEW TITLE", str(result))

    def test_malicious_pagination(self):
        class Evil:
            def get(self, *args):
                return [], {"link": '<https://evil.invalid/repos/example/project/pulls?page=2>; rel="next"'}
        with self.assertRaises(StatsError) as cm:
            list(GitHubClient(Evil()).pull_requests("example/project"))
        self.assertEqual(cm.exception.code, "UNSAFE_URL")


if __name__ == "__main__":
    unittest.main()
