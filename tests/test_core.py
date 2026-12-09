from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
import random
import unittest

from github_pr_stats.config import Config
from github_pr_stats.errors import StatsError
from github_pr_stats.policy import WeightPolicy, aggregate
from github_pr_stats.similarity import added_lines, build_signature, compare, jaccard


def file_change(path, additions, deletions=0, prefix="line"):
    lines = [f"-old{i}" for i in range(deletions)] + [f"+{prefix}{i}" for i in range(additions)]
    return {"filename": path, "additions": additions, "deletions": deletions,
            "status": "modified", "patch": f"@@ -1,{deletions} +1,{additions} @@\n" + "\n".join(lines)}


def fixture_files():
    return [file_change("src/a.py", 100, 10), file_change("skill/task.py", 40, 2),
            file_change("docs/a.md", 50, 3), file_change("skill/note.md", 10),
            file_change("cfg/a.yaml", 70, 1), file_change("skill/config.json", 30)]


def config(**kwargs):
    return Config(accounts=["alice"], repos=["example/project"], base_branches=["main"],
                  start="2026-01-01", end="2026-12-31", **kwargs).validate()


class WeightTests(unittest.TestCase):
    def test_independent_f1_oracle(self):
        result = aggregate(fixture_files())
        self.assertEqual((result["additions"], result["deletions"], result["file_count"]), (300, 16, 6))
        self.assertEqual(Decimal(result["weighted_additions"]), Decimal("132.00"))
        self.assertEqual(result["breakdown"], {"code": 100, "skill": 40, "markdown": 60, "config": 100})

    def test_priority_and_compatibility(self):
        inputs = ["skill/a.md", "skill/a.json", "skill/a.py", "skills/a.py", "A.MD", "x.env.prod",
                  "x/skill/a.py", "x/skillish/a.py", "skill\\a.py", ".gitignore", "../outside.py"]
        expected = ["0.2", "0", "0.5", "1", "1", "1", "0.5", "1", "0.5", "0", "1"]
        self.assertEqual([WeightPolicy().classify(p)[1] for p in inputs], list(map(Decimal, expected)))

    def test_1000_seeded_weight_invariants(self):
        rng = random.Random(20261209)
        paths = ["a.py", "skill/a.py", "skill/a.md", "a.json"]
        weights = [Fraction(1), Fraction(1, 2), Fraction(1, 5), Fraction(0)]
        for _ in range(1000):
            values = [rng.randrange(1000001) for _ in range(4)]
            rows = [{"filename": p, "additions": n, "deletions": 2} for p, n in zip(paths, values)]
            oracle = sum((n * w for n, w in zip(values, weights)), Fraction(0))
            result = aggregate(rows)
            self.assertEqual(result["additions"], sum(values))
            self.assertEqual(sum(result["breakdown"].values()), result["additions"])
            self.assertEqual(Decimal(result["weighted_additions"]), Decimal(oracle.numerator) / oracle.denominator)
            rng.shuffle(rows)
            self.assertEqual(aggregate(rows), result)

    def test_invalid_counts_are_not_zeros(self):
        for bad in (None, -1, True, "1"):
            with self.subTest(bad=bad), self.assertRaises(StatsError):
                aggregate([{"filename": "a.py", "additions": bad, "deletions": 0}])


class ConfigTests(unittest.TestCase):
    def test_window_exact_half_open(self):
        start, end = config().window(datetime(2027, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(start.isoformat(), "2025-12-31T16:00:00+00:00")
        self.assertEqual(end.isoformat(), "2026-12-31T16:00:00+00:00")

    def test_dst_calendar_day(self):
        conf = Config(accounts=["alice"], repos=["o/r"], base_branches=["main"],
                      start="2026-03-08", end="2026-03-08", timezone="America/New_York").validate()
        lo, hi = conf.window(datetime(2027, 1, 1, tzinfo=timezone.utc))
        self.assertEqual((hi - lo).total_seconds(), 23 * 3600)

    def test_errors(self):
        for kwargs in ({"workers": 0}, {"rate": 0}, {"threshold": Decimal("1.1")},
                       {"threshold": Decimal("NaN")}, {"file_overlap": Decimal("0")},
                       {"max_wait_seconds": -1}, {"anonymous": "true"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(StatsError) as cm:
                config(**kwargs)
            self.assertEqual(cm.exception.exit_code, 2)

    def test_no_silent_all_or_branch_guess(self):
        for conf in (Config(), Config(all_accounts=True, repos=["o/r"], all_time=True),
                     Config(accounts=["a"], all_accounts=True, repos=["o/r"], base_branches=["main"], all_time=True)):
            with self.assertRaises(StatsError):
                conf.validate()

    def test_legal_dot_repositories_and_bot_accounts(self):
        for repo in ("example/.github", "example/_repo", "example/.meta"):
            conf = Config(accounts=["dependabot[bot]", "github-actions[bot]"], repos=[repo],
                          base_branches=["main"], all_time=True).validate()
            self.assertEqual(conf.repos, [repo])
            self.assertIn("dependabot[bot]", conf.accounts)

    def test_scope_exclusions(self):
        conf = config()
        self.assertTrue(conf.excluded("o/NAMEDEV"))
        self.assertTrue(conf.excluded("o/namebak"))
        self.assertFalse(conf.excluded("o/name"))
        conf.exclude_repo_patterns = []
        self.assertFalse(conf.excluded("o/namebak"))


class SimilarityTests(unittest.TestCase):
    def test_hunk_content_plus_headers_context_and_newline(self):
        f = {"filename": "a", "additions": 2, "deletions": 1,
             "patch": "--- a/a\n+++ b/a\n@@ -1,2 +1,3 @@\n-removed\n+++content\n+  same  \n context\n\\ No newline at end of file"}
        self.assertEqual(added_lines(f), {"++content", "same"})

    def test_truncation(self):
        for patch in (None, "@@ -0,0 +1,2 @@\n+one", "@@ -0,0 +1 @@\n+one\n+two", "not a diff"):
            with self.subTest(patch=patch), self.assertRaises(StatsError) as cm:
                added_lines({"additions": 2, "deletions": 0, "patch": patch})
            self.assertEqual(cm.exception.code, "PATCH_INCOMPLETE")

    def test_f2_exact_threshold_and_no_deduction(self):
        entries = []
        for number, numbers in enumerate((range(1, 20), range(2, 21), range(3, 22)), 1):
            entries.append(({"repo_id": 1, "repo": "o/r", "number": number, "author_id": number},
                            {"files": {"a.py"}, "added": set(numbers)}))
        pairs, counts = compare(entries)
        self.assertEqual({(p["pr_a"], p["pr_b"]) for p in pairs}, {(1, 2), (2, 3)})
        self.assertTrue(all(Decimal(p["line_score"]) == Decimal("0.9") for p in pairs))
        self.assertEqual(counts, {"candidate_pairs": 3, "compared_pairs": 3})
        self.assertEqual(compare(entries, same_author_only=True)[0], [])
        self.assertEqual(jaccard(set(), set()), Decimal(0))

    def test_resource_limits_and_cross_repo(self):
        with self.assertRaises(StatsError) as cm:
            build_signature([file_change("a.py", 4)], b"salt", max_lines=3)
        self.assertEqual(cm.exception.code, "RESOURCE_LIMIT")
        entries = [({"repo_id": i, "repo": f"o/r{i}", "number": 1},
                    {"files": {"a"}, "added": {"x"}}) for i in range(3)]
        self.assertEqual(compare(entries)[0], [])
        for row, _ in entries:
            row["repo_id"] = 1
        with self.assertRaises(StatsError):
            compare(entries, max_candidates=2)


if __name__ == "__main__":
    unittest.main()
