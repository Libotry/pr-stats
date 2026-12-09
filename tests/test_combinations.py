"""Exhaustive small-factor matrix (stronger than pairwise for these factors)."""
from itertools import product
import unittest

from github_pr_stats.collect import RunOrchestrator
from github_pr_stats.config import Config
from github_pr_stats.github import GitHubClient
from test_collect import FakeTransport, OBSERVED, pr
from test_core import file_change


class CombinationTests(unittest.TestCase):
    def test_scope_branch_patch_similarity_author_matrix(self):
        cases = list(product(("organization", "explicit"), ("main", "multi"),
                             ("complete", "missing"), (False, True), (False, True)))
        self.assertEqual(len(cases), 32)
        covered = set()
        for scope, branch, patch_status, dedup, same_author in cases:
            with self.subTest(scope=scope, branch=branch, patch=patch_status,
                              dedup=dedup, same_author=same_author):
                files = [file_change("src/a.py", 10)]
                if patch_status == "missing":
                    files[0]["patch"] = None
                rows = [pr(1, files=files), pr(2, files=files)]
                conf = Config(accounts=["alice"], orgs=["example"] if scope == "organization" else [],
                              repos=["example/project"] if scope == "explicit" else [],
                              base_branches=["main", "release"] if branch == "multi" else ["main"],
                              all_time=True, dedup=dedup, same_author_only=same_author).validate()
                result = RunOrchestrator(GitHubClient(FakeTransport(rows, files))).run(conf, observed_at=OBSERVED)
                self.assertEqual(result["complete"], not (dedup and patch_status == "missing"))
                self.assertEqual(len(result["pr_stats"]), 2)
                self.assertEqual([int(r["weighted_additions"]) for r in result["pr_stats"]], [10, 10])
                self.assertEqual(len(result["pairs"]), int(dedup and patch_status == "complete"))
            values = (scope, branch, patch_status, dedup, same_author)
            for a in range(len(values)):
                for b in range(a + 1, len(values)):
                    covered.add((a, values[a], b, values[b]))
        # 5 binary factors -> C(5,2) * 4 possible assignments, all independently enumerated.
        self.assertEqual(len(covered), 40)


if __name__ == "__main__":
    unittest.main()
